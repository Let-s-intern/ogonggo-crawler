"""셀렉터 JSON 을 HTML 에 적용해 목록 항목과 상세 필드를 뽑는다.

여기서 하는 것은 "셀렉터가 잡은 노드에서 값을 꺼내는 것"까지다. 꺼낸 텍스트는 손대지 않는다 —
앞뒤 공백, 줄바꿈, 사이에 낀 광고 문구를 여기서 지우면 지저분한 값 하나 때문에 셀렉터가
사이트 구조가 아니라 그 사이트의 텍스트에 묶인다. 정제는 정규화 규칙의 몫이다 (`CLAUDE.md`).

이 모듈은 네트워크를 모른다. HTML 문자열을 받아서 결과나 예외를 돌려줄 뿐이고, 가져오는 일은
`app/crawler/fetcher.py` 가 한다.

실패는 두 가지로 나뉘고, 조치가 다르다 (`.claude/rules/crawling.md`).

| 예외 | 뜻 | 조치 |
|---|---|---|
| `SelectorMissError` | 가져오기는 됐는데 item 셀렉터가 0개 매칭 | 재시도 금지. 셀렉터 재작성 |
| `FieldParseError` | 매칭은 됐는데 필요한 필드를 못 읽음 | 그 필드만 보정 |

목록 항목 0건은 실패다. 신규 0건인 정상 실행과 같은 결과로 남기지 않는다. 페이지가 빈 목록이라고
직접 말하면 `EmptyListError` 이고, 러너는 그것을 `공고 없음` 으로
남긴다 (`app/crawler/empty_list.py`).

상세 링크를 어디서 뽑는지는 `app/selector/link.py` 가 정한다. `href` 를 읽는 것이 기본이고,
`list.link_template` 이 있으면 항목의 속성값으로 URL 을 만든다. 어느 쪽이든 여기서는 목록
URL 과 합쳐 절대 URL 로 만들 뿐이고, 따라가도 되는 URL 인지는 공용 fetch 클라이언트가 다시
본다.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from html import escape
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from bs4.element import Tag
from soupsieve import SelectorSyntaxError

from app.crawler.canonical import canonical_url
from app.crawler.empty_list import empty_notice
from app.normalize import always_open
from app.selector.link import LinkResult, resolve_link
from app.selector.schema import DETAIL_FIELDS, DetailSelectors, ListSelectors

# 이 값이 없으면 공고를 식별할 수도, 상세로 따라갈 수도 없다. 나머지는 비어도 항목이 남는다.
REQUIRED_LIST_FIELDS: tuple[str, ...] = ("title", "link")

# 상세에서 이 둘이 비면 적재할 내용이 없다. 나머지는 사이트에 항목 자체가 없을 수 있다.
REQUIRED_DETAIL_FIELDS: tuple[str, ...] = ("title", "body")


class CrawlDataError(Exception):
    """가져오기는 성공한 뒤에 생긴 실패. `error_class` 는 `crawl_runs.error_class` 로 간다."""

    error_class = "parse"


class SelectorMissError(CrawlDataError):
    """item 셀렉터가 0개 매칭. 사이트 구조가 바뀌었거나 JS 렌더링이다."""

    error_class = "selector_miss"


class EmptyListError(SelectorMissError):
    """0개 매칭인데 페이지가 빈 목록이라고 말한다 (`app/crawler/empty_list.py`).

    러너는 이것을 실패가 아니라 `공고 없음` 으로 남긴다. 사이트를 찾는 경로는 하위 클래스인 줄
    모르고 `SelectorMissError` 로 받는다 — 빈 목록을 맞은 셀렉터로 저장하지 않게 한다.
    """

    def __init__(self, message: str, notice: str) -> None:
        super().__init__(message)
        self.notice = notice


class FieldParseError(CrawlDataError):
    """노드는 잡았는데 필드를 읽지 못했다."""

    error_class = "parse"


@dataclass(frozen=True)
class FieldFailure:
    """항목 하나에서 실패한 필드 하나. `index` 는 목록에서의 순번이다."""

    index: int
    field: str
    message: str


@dataclass(frozen=True)
class ListItem:
    """목록에서 뽑은 항목 하나. `link` 만 절대 URL 로 만들고 나머지는 원문 그대로다."""

    index: int
    title: str
    link: str
    date: str
    # 셀렉터가 없거나 못 찾으면 빈 문자열이다. 회사명이 없는 사이트가 흔하다
    company_name: str = ""
    # 상세 페이지가 없는 사이트다. 실행이 상세를 따라가지 않는다
    detail_absent: bool = False
    # 상세 API 에 넘길 공고 id. 목록이 API 면 응답의 `id_field` 값이고, HTML 이면 상세
    # 링크의 마지막 경로 조각이다. 상세가 API 가 아니면 아무도 읽지 않는다
    detail_key: str = ""
    # 목록 응답이 상세 칸의 값까지 들고 있을 때 그 값들. 키는 상세 필드 이름 그대로다.
    #
    # 카카오 목록 API 는 직군·근무지·모집인원·주요 업무·전형 절차를 항목마다 담아 주는데
    # 상세 문서에는 그것들이 한 덩어리로만 있다. 여기 싣지 않으면 그 값들은 수집 단계에서
    # 사라지고, 매핑하지 않은 값은 저장되지 않으므로 다시 얻을 길이 없다
    # (`.claude/tasks/memos/보류/split-body/prd-split-body.md`).
    #
    # 상세에서 읽은 값이 있으면 그쪽이 이긴다. 이것은 상세가 비었을 때만 쓰는 값이다
    # (`app/crawler/runner.py` 의 `_record`).
    extra: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ListParseResult:
    matched: int
    items: list[ListItem]
    failures: list[FieldFailure]


@dataclass(frozen=True)
class DetailParseResult:
    """`fields` 는 상세 셀렉터 이름 그대로다. `missing` 은 셀렉터는 있는데 0개 매칭인 선택 필드.

    `source_text` 는 상세 컨테이너를 가공 없이 편 글자다. 페이지에 검색엔진용 `JobPosting`
    데이터가 있으면 컨테이너에 없는 값을 뒤에 붙인다 (`structured_text`). 뽑지 못하면 빈
    문자열이고, 그 건은
    지금까지와 같은 모양으로 적재된다 (`app/crawler/runner.py` 의 `_record`). API 상세는
    응답 전체를 편다 (`app/crawler/api_source.py` 의 `payload_source_text`).
    """

    fields: dict[str, str]
    missing: list[str]
    source_text: str = ""
    # 본문 셀렉터가 잡은 영역의 HTML 그대로. 오공고 공고 상세에 원문으로 보여 준다 (LC-3456,
    # `app/deliver/source_html.py`). 상세가 API 인 사이트는 비어 있다
    body_html: str = ""
    # 원문 영역 안의 이미지 주소. 적힌 그대로라 상대 주소일 수 있다 (`app/crawler/images.py`)
    images: tuple[str, ...] = ()
    # 페이지의 대표 이미지(`og:image`). 적힌 그대로라 상대 주소일 수 있다 (`app/crawler/runner.py`)
    cover_image: str = ""
    # 사이트 아이콘. 회사 로고를 등록하지 않았을 때 로고로 쓴다. 적힌 그대로라 상대 주소일 수 있다
    site_icon: str = ""
    # 본문 밖 정보 칸에 적힌 `상시 모집`·`채용 시 마감`. 마감 날짜를 어디서도 못 읽었을 때만 마감일
    # 칸에 들어간다 (`app/crawler/runner.py` 의 `_record`)
    open_label: str = ""
    # 공고는 적재하지만 실행 기록에 남길 일. 이미지를 읽지 못한 것이 그렇다
    notes: tuple[str, ...] = ()


def list_only(selectors: ListSelectors) -> bool:
    """상세로 갈 길이 아예 없는 사이트인가.

    `link` 와 `link_template` 이 둘 다 비어 있으면 모델이 "이 목록에는 상세 링크가 없다" 고
    답한 것이다. 삼성처럼 상세를 JS 로 그려 별도 주소가 없는 사이트가 그렇다.

    셀렉터가 비어 있는 것과, 셀렉터가 있는데 0개 매칭인 것은 다르다. 앞의 것은 없는 것이고
    뒤의 것은 실패다 — 화면의 `건너뜀` / `실패` 구분과 같은 기준이다.
    """
    return not selectors.link.strip() and not selectors.link_template.strip()


def parse_list(html: str, selectors: ListSelectors, base_url: str) -> ListParseResult:
    """목록 페이지에서 항목을 뽑는다. 0개 매칭은 `SelectorMissError` 다.

    상세 링크가 없는 사이트는 목록에서 읽은 것만으로 항목을 만든다. `link` 는 목록 페이지
    주소가 되고, 상세는 따라가지 않는다.
    """
    soup = BeautifulSoup(html, "html.parser")
    nodes = select_nodes(soup, selectors.item, "list.item")
    if not nodes:
        message = f"list.item `{selectors.item}` 이 0개 매칭됐다"
        notice = empty_notice(html)
        if notice:
            raise EmptyListError(f"{message}. 페이지에 공고가 없다고 나온다: {notice}", notice)
        raise SelectorMissError(f"{message}. 사이트 구조가 바뀌었거나 JS 렌더링이다")

    items: list[ListItem] = []
    failures: list[FieldFailure] = []
    link_absent = list_only(selectors)

    for index, node in enumerate(nodes):
        title = field_text(node, selectors.title, f"list.title[{index}]")
        link = _link(node, selectors, index)
        date = _date_text(node, selectors.date, f"list.date[{index}]")
        company_name = (
            field_text(node, selectors.company_name, f"list.company_name[{index}]")
            if selectors.company_name
            else ""
        )

        problems: list[FieldFailure] = []
        if not title:
            problems.append(
                FieldFailure(
                    index=index, field="title", message="셀렉터가 항목 안에서 값을 찾지 못했다"
                )
            )
        if not link.ok and not link_absent:
            # 링크는 왜 못 뽑았는지가 조치를 가른다. href 가 없는 것과 속성이 없는 것은
            # 다른 문제다 (`app/selector/link.py`)
            problems.append(FieldFailure(index=index, field="link", message=link.reason))
        if problems:
            failures.extend(problems)
            continue

        items.append(
            ListItem(
                index=index,
                title=title,
                # 상세로 갈 길이 없으면 목록 주소를 남긴다. 공고를 가리키는 주소는 그것뿐이고,
                # 같은 값이어도 content_hash 는 title·recruitment_end_at·body 로 공고를 가른다.
                # 목록 위치처럼 실행마다 바뀌는 조각은 뗀다 (`app/crawler/canonical.py`)
                link=base_url if link_absent else canonical_url(urljoin(base_url, link.url)),
                date=date,
                company_name=company_name,
                detail_absent=link_absent,
            )
        )

    if not items:
        # 실제로 못 읽은 필드만 적는다. 필수 필드 이름을 통째로 적으면 title 은 멀쩡한데
        # link 만 없는 사이트에서 운영자가 두 필드를 다 뒤지게 된다
        unread = [name for name in REQUIRED_LIST_FIELDS if any(f.field == name for f in failures)]
        # 첫 항목의 사유까지 붙인다. 이 문구가 crawl_runs.error_message 로 남아서, 다음
        # 사람이 실행을 다시 돌리지 않고도 무엇이 없었는지 알게 된다
        raise FieldParseError(
            f"item {len(nodes)}건을 잡았지만 어느 항목에서도 {', '.join(unread)} 를 "
            f"읽지 못했다: {failures[0].message}"
        )

    return ListParseResult(matched=len(nodes), items=items, failures=failures)


def parse_detail(html: str, selectors: DetailSelectors) -> DetailParseResult:
    """상세 페이지에서 필드를 뽑는다. 필수 필드를 못 읽으면 `FieldParseError` 다."""
    soup = BeautifulSoup(html, "html.parser")
    fields: dict[str, str] = {}
    missing: list[str] = []

    for name in DETAIL_FIELDS:
        selector = getattr(selectors, name)
        if not selector:
            # 사이트에 그 항목이 없다는 응답이다. 빈 값이지 실패가 아니다.
            fields[name] = ""
            continue

        if name in DATE_FIELDS:
            value = _date_text(soup, selector, f"detail.{name}")
        elif name == "body":
            # 본문 셀렉터는 섹션마다 하나씩 잡기도 한다. 첫 노드만 읽으면 첫 섹션만 본문이 된다
            value = "\n".join(block_text(node) for node in body_nodes(soup, selector))
        else:
            value = field_text(soup, selector, f"detail.{name}")
        fields[name] = value
        if not value:
            missing.append(name)

    end = fields.get(DEADLINE, "")
    labeled = labeled_deadline(soup)
    if not _HAS_DATE.search(end) or _OPEN_PERIOD.search(end.strip()):
        # 셀렉터가 마감일을 못 잡았다. 페이지의 `마감일` 라벨 옆 날짜를 읽는다 — 사이트마다 셀렉터를
        # 고치지 않아도 되게 (GS리테일 실측, 2026-10-02)
        if labeled:
            fields[DEADLINE] = labeled
            if DEADLINE in missing:
                missing.remove(DEADLINE)

    images = source_images(soup, selectors.body)
    unreadable = [name for name in REQUIRED_DETAIL_FIELDS if not fields[name]]
    # 본문 자리에 글자 없이 이미지만 있는 공고는 여기서 버리지 않는다. 이미지를 읽어 본문으로
    # 쓴다 (`app/crawler/images.py`). KT 실측(2026-09-17): 본문 셀렉터는 맞는데 그 안이 공고
    # 이미지 한 장이라 필수 칸 실패로 끝났다
    if "body" in unreadable and images:
        unreadable.remove("body")
    fallback: Tag | None = None
    if "body" in unreadable and fields["title"]:
        # 본문 셀렉터가 아무것도 잡지 못했다. 한 사이트에 상세 모양이 둘 이상인 경우다 — 셀렉터는
        # 등록할 때 본 한 건의 모양으로 만들어진다. 제목에서 위로 올라가 글이 충분한 영역을 본문으로
        # 쓴다. 한화 실측(2026-09-22): 에디터형 공고로 만든 본문 셀렉터가 표로 된 공고에서 0개였다
        fallback = _body_near_title(soup, selectors.title)
        if fallback is not None:
            fields["body"] = block_text(fallback)
            images = _images_in(fallback)
            unreadable.remove("body")
    if unreadable:
        raise FieldParseError(f"상세에서 필수 필드를 읽지 못했다: {', '.join(unreadable)}")

    matched = [fallback] if fallback is not None else body_nodes(soup, selectors.body)
    if len(matched) > 1:
        # 섹션마다 잡힌 본문은 섹션 제목(`담당업무`)이 노드 밖에 있다. 원문 HTML 도 원문 영역이다
        matched = [_shared_container(soup, matched)]
    container = block_text(fallback) if fallback is not None else source_text(soup, selectors.body)
    structured = structured_text(soup, container) if container.strip() else ""
    source = f"{container}\n{structured}" if structured else container
    info = labeled_info(soup, source)
    if info:
        source = "\n".join([source, *(f"{label}: {value}" for label, value in info)])
    if labeled and labeled not in " ".join(source.split()):
        # 마감일이 본문 밖 상자에 있으면 AI 가 읽는 원문에 없다. 한 줄로 붙여 AI 도 마감일을 짚게
        # 한다 — GS리테일은 "마감일까지 접수" 문장만 짚었다 (2026-10-02)
        source = f"{source}\n마감일: {labeled}"
    open_label = open_deadline_label(soup, selectors)
    if open_label and open_label not in " ".join(source.split()):
        source = f"{source}\n마감: {open_label}"
    body_html = "".join(str(node) for node in matched)
    return DetailParseResult(
        fields=fields,
        missing=missing,
        source_text=source,
        body_html=_with_info_html(soup, matched, body_html, labeled),
        images=images,
        cover_image=og_image(soup),
        site_icon=site_icon(soup),
        open_label=open_label,
        notes=(FALLBACK_NOTE,) if fallback is not None else (),
    )


# 누르는 글자와 화면에 없는 글자. 다른 공고 카드(`a`)와 목록 필터(`button`·`option`)가 여기 든다
_NOT_INFO = "a, button, select, label, nav, footer, script, style, noscript, template"


def open_deadline_label(soup: BeautifulSoup, selectors: DetailSelectors) -> str:
    """제목과 본문 사이 정보 칸에 따로 적힌 `상시 모집`·`채용 시 마감` (2026-12-28).

    나인하이어(페이타랩) 실측: 제목 아래에 `정규직 | 상시 모집` 으로 적고 본문에는 쓰지 않아,
    본문만 읽으면 마감일을 모르는 공고가 됐다. 칸의 글자 전체가 그 말일 때만 본다. 제목 앞의 목록
    필터와 본문 뒤의 다른 공고 목록은 보지 않는다.
    """
    if not selectors.title.strip() or not selectors.body.strip():
        return ""
    titles = select_nodes(soup, selectors.title, "detail.title")
    bodies = select_nodes(soup, selectors.body, "detail.body")
    if not titles or not bodies:
        return ""
    found = ""
    for text in titles[0].find_all_next(string=True):
        parent = text.parent
        if any(node is bodies[0] for node in text.parents):
            return found
        label = " ".join(text.split())
        if found or parent is None or not always_open.is_deadline_label(label):
            continue
        if parent.css.closest(_NOT_INFO) is None:
            found = label
    # 본문이 제목보다 앞에 있다. 어디까지가 이 공고의 칸인지 알 수 없다
    return ""


FALLBACK_NOTE = (
    "본문 셀렉터가 아무것도 잡지 못해 제목 근처의 글을 본문으로 썼다. 본문 셀렉터를 확인한다"
)

# 본문 셀렉터가 빗나갔을 때 제목 위에서 찾을 본문의 최소 글자 수(제목 글자는 뺀다)와 올라갈 단계
MIN_FALLBACK_BODY = 300
FALLBACK_LEVELS = 6


def _body_near_title(soup: BeautifulSoup, title_selector: str) -> Tag | None:
    """제목 노드의 조상 중 페이지 부속을 빼고도 글이 충분한 가장 가까운 것. 없으면 None.

    `body` 까지는 올라가지 않는다. 페이지 전체가 본문이 되면 메뉴와 푸터가 통째로 들어온다.
    """
    nodes = select_nodes(soup, title_selector, "detail.title")
    if not nodes:
        return None
    title_chars = len(nodes[0].get_text(strip=True))
    for depth, parent in enumerate(nodes[0].parents):
        if depth >= FALLBACK_LEVELS or parent.name in ("body", "html", "[document]"):
            return None
        cleaned = copy.copy(parent)
        for furniture in cleaned.select(PAGE_FURNITURE):
            furniture.decompose()
        if len(cleaned.get_text(strip=True)) - title_chars >= MIN_FALLBACK_BODY:
            return cleaned
        pictures = [one for one in _images_in(cleaned) if not one.lower().endswith(".svg")]
        if pictures:
            # 글은 짧아도 공고 이미지가 있다. 이미지를 읽어 본문으로 쓴다 (`app/crawler/images.py`).
            # 한화 실측(2026-09-22): 에디터 본문이 이미지 두 장뿐이었다
            return cleaned
    return None


def select_nodes(scope: BeautifulSoup | Tag, selector: str, name: str) -> list[Tag]:
    """셀렉터가 잡은 노드들. 문법 오류는 어느 필드였는지를 붙여 올린다.

    JSON API 경로도 이 함수를 쓴다. 삼성 목록은 API 로 물어보는데 응답이 HTML 조각이라,
    같은 판정과 같은 오류 문구를 지나야 한다 (`app/crawler/api_source.py`).
    """
    try:
        return list(scope.select(selector))
    except SelectorSyntaxError as exc:
        raise FieldParseError(f"{name} 셀렉터 문법 오류: {exc}") from exc


# 줄이 바뀌어야 하는 태그. 이 목록에 없는 것(strong, span, a 같은 인라인)은 앞뒤 글자와
# 이어져야 한다 — 거기까지 줄을 넣으면 문장 하나가 여러 줄로 쪼개진다.
BLOCK_TAGS: frozenset[str] = frozenset(
    {
        "address",
        "article",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "li",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
)


def field_text(scope: BeautifulSoup | Tag, selector: str, name: str) -> str:
    """첫 매칭 노드의 텍스트. 매칭이 없으면 빈 문자열이다.

    블록 태그 경계에 줄바꿈을 넣고 뽑는다. `get_text()` 를 그냥 부르면 `<h3>조직소개</h3>`
    와 뒤따르는 `<p>` 가 한 줄로 이어붙어, 본문 전체가 한 문단처럼 보인다. 실제로
    현대자동차 공고 본문 1,955자가 그렇게 들어왔다.

    이것을 정규화로는 고칠 수 없다. 정규화가 값을 받는 시점에는 어디가 문단 경계였는지가
    이미 사라진 뒤다. 구조를 아는 것은 여기뿐이다.

    남는 빈 줄은 여기서 정리하지 않는다. `\n{3,}` 를 줄이는 것은 정규화 규칙의 일이다.
    """
    if not selector.strip():
        # 셀렉터가 비어 있다. 모델이 "사이트에 그 항목이 없다" 고 답한 자리이고 문법 오류가
        # 아니다. 빈 값으로 두지 않고 오류로 만들면 목록 전체를 못 읽게 된다 —
        # 네이버 등록이 `list.date` 하나가 비었다는 이유로 항목 0건이 됐다
        return ""

    nodes = select_nodes(scope, selector, name)
    if not nodes:
        return ""
    return block_text(nodes[0])


# 날짜를 담는 상세 칸. 셀렉터가 여러 노드를 잡으면 날짜가 든 첫 노드를 쓴다 (`_date_text`)
DATE_FIELDS: tuple[str, ...] = ("recruitment_end_at", "recruitment_start_at")
_HAS_DATE = re.compile(r"\d{2,4}\s*[.\-/년]\s*\d{1,2}\s*[.\-/월]\s*\d{1,2}")
# 기간의 앞쪽만 적고 끝난 글자. `2026.09.30 ~`
_OPEN_PERIOD = re.compile(r"[~〜]\s*$")


def _date_text(scope: BeautifulSoup | Tag, selector: str, name: str) -> str:
    """날짜 칸의 텍스트. 날짜가 든 첫 매칭 노드이고, 없으면 첫 매칭 노드다.

    LX MMA 실측(2026-09-22): 마감일 셀렉터가 표의 값 칸 네 개(`수시`·`일반채용`·`신입/경력`·
    `2026.09.27 오후 11:59`)를 모두 잡아 첫 칸 `수시` 가 마감일로 들어갔다. 날짜가 없는 값
    (`상시채용`)은 그 자체로 뜻이 있으므로, 날짜 든 노드가 없으면 전처럼 첫 노드를 쓴다.

    날짜 든 노드가 기간의 앞쪽에서 끝나면(`2026.09.30 ~`) 날짜 든 다음 노드를 이어 붙인다. GS리테일
    실측(2026-10-01): 목록이 기간을 `<p>2026.09.30 ~</p><p>2026.10.13 23:59</p>` 로 나눠 적어
    시작일이 마감일로 들어갔다. 목록의 날짜 칸(`list.date`)도 이 함수로 읽는다.
    """
    if not selector.strip():
        return ""
    nodes = select_nodes(scope, selector, name)
    texts = [block_text(node) for node in nodes]
    for index, text in enumerate(texts):
        if not _HAS_DATE.search(text):
            continue
        if _OPEN_PERIOD.search(text.strip()):
            after = next((one for one in texts[index + 1 :] if _HAS_DATE.search(one)), "")
            if after:
                return f"{text.strip()} {after.strip()}"
        return text
    return texts[0] if texts else ""


DEADLINE = "recruitment_end_at"
# 마감일을 말하는 라벨. 칸이 이 라벨로 시작하고 값이 날짜로 시작해야 한다 — `마감일순` 단추는
# 값이 없어 걸리지 않는다. 마감 라벨이 먼저고 기간 라벨(`접수기간: 10.02 ~ 10.15`)은 그다음이다.
# 기간은 정규화가 앞뒤로 나눈다
_DEADLINE_LABELS = (
    re.compile(r"(?:서류\s*)?(?:접수|지원|모집|채용)?\s*마감\s*(?:일|일시|기한|날짜)?"),
    re.compile(r"(?:서류\s*)?(?:접수|지원|모집|채용)\s*기간"),
)
_LABEL_TRIM = " :：\u00a0\t\n"
# 라벨 뒤 값에서 읽는 자리. 날짜 하나(요일·시각이 붙을 수 있다)나 `날짜 ~ 날짜` 기간이다
_ONE_DATE = (
    r"\d{2,4}\s*[.\-/년]\s*\d{1,2}\s*[.\-/월]\s*\d{1,2}\s*일?\.?"
    r"(?:\s*\(\s*[월화수목금토일]\s*\))?"
    r"(?:\s*\(?\s*(?:오전|오후|AM|PM)?\s*\d{1,2}\s*[:시]\s*(?:\d{2})?\s*분?\s*\)?)?"
)
_DATE_SPAN = re.compile(rf"{_ONE_DATE}(?:\s*[~〜\-]\s*{_ONE_DATE})?")


def labeled_deadline(soup: BeautifulSoup) -> str:
    """페이지에서 마감일 라벨 바로 옆의 날짜. 없으면 빈 문자열이다.

    상세 마감일 셀렉터가 못 잡을 때 쓴다. recruiter.co.kr 상세는 공고 본문 옆 상자에
    `<div>마감일</div><div>2026.10.15 오후 11:59</div>` 로 적는다. 클래스 이름이 빌드 해시
    (`JDProcess_text__x6Abn`)라 사이트가 배포할 때마다 셀렉터가 깨지고, 그러면 목록의 시작일
    (`2026.10.02 ~`)이 마감일 자리에 들어갔다. 라벨은 바뀌지 않는다.

    값은 라벨의 다음 형제 칸(`th`→`td`, `dt`→`dd` 도 같다)이고, 라벨과 값이 한 칸에 있으면
    (`마감일 : 2026.10.15`) 라벨 뒤 글자다. 머리말·꼬리말·옆 목록 안의 라벨은 보지 않는다.
    """
    furniture = {id(node) for node in soup.select(PAGE_FURNITURE)}
    for pattern in _DEADLINE_LABELS:
        for text_node in soup.find_all(string=True):
            parent = text_node.parent
            if parent is None or parent.name in ("script", "style", "option", "button"):
                continue
            label = parent.get_text(" ", strip=True)
            value = _labeled_value(parent, label, pattern)
            if not value or any(id(up) in furniture for up in parent.parents):
                continue
            return value
    return ""


# 공고 정보 상자의 라벨. 칸 글자가 이 라벨과 똑같아야 한다 — 본문 문장은 걸리지 않는다. 마감일은
# `labeled_deadline` 이 따로 읽는다
_INFO_LABELS = frozenset(
    {
        "직군",
        "직무",
        "직종",
        "모집분야",
        "모집부문",
        "모집직무",
        "경력",
        "경력사항",
        "경력구분",
        "신입/경력",
        "학력",
        "학력사항",
        "근무지",
        "근무지역",
        "근무장소",
        "근무위치",
        "고용형태",
        "근무형태",
        "채용형태",
        "고용구분",
        "모집인원",
        "채용인원",
    }
)
# 라벨 옆 값이 이보다 길면 정보 칸이 아니라 본문 덩어리다
_INFO_VALUE_MAX = 200
_NO_SPACE = re.compile(r"[\s\u200b]+")


def labeled_info(soup: BeautifulSoup, known: str) -> list[tuple[str, str]]:
    """본문 밖 정보 상자의 `(라벨, 값)`. 글(`known`)에 이미 있는 칸은 뺀다.

    그리팅 상세는 직군·경력사항·근무지를 본문 옆 상자에 `<span>직군</span><div>정보보안</div>`
    로 적는다. 원문은 본문 셀렉터의 부모까지라 이 상자가 빠졌다 — SK쉴더스 실측(2026-10-14).
    마감일과 같은 방식으로 라벨 다음 형제 칸을 값으로 읽는다. 머리말·꼬리말·옆 목록은 보지 않는다.

    이미 있는지는 라벨과 값을 이어 공백 없이 본다. 값만 보면 `정보보안` 이 본문의 `정보보안 관련
    실무 경력` 에 걸려 직군이 빠진다.
    """
    furniture = {id(node) for node in soup.select(PAGE_FURNITURE)}
    seen = _NO_SPACE.sub("", known)
    lines: dict[str, str] = {}
    for text_node in soup.find_all(string=True):
        label = " ".join(text_node.split()).strip(_LABEL_TRIM)
        parent = text_node.parent
        if label not in _INFO_LABELS or label in lines or parent is None:
            continue
        if parent.get_text(" ", strip=True).strip(_LABEL_TRIM) != label:
            continue
        if any(id(up) in furniture for up in parent.parents):
            continue
        sibling = _value_cell(parent, label)
        value = sibling.get_text(" ", strip=True) if sibling is not None else ""
        value = " ".join(value.split())
        if not value or len(value) > _INFO_VALUE_MAX or _NO_SPACE.sub("", label + value) in seen:
            continue
        lines[label] = value
    return list(lines.items())


def _with_info_html(soup: BeautifulSoup, nodes: list[Tag], body_html: str, deadline: str) -> str:
    """본문 HTML 앞에 본문 밖 정보 상자를 `dl` 로 붙인다. 오공고 원문 화면이 이 HTML 을 그린다.

    본문 HTML 은 본문 셀렉터가 잡은 노드뿐이라 원문 글자보다 좁다. 본문에 이미 있는 칸은 뺀다.
    """
    if not body_html:
        return body_html
    known = "\n".join(block_text(node) for node in nodes)
    pairs = labeled_info(soup, known)
    if deadline and _NO_SPACE.sub("", deadline) not in _NO_SPACE.sub("", known):
        pairs.append(("마감일", deadline))
    if not pairs:
        return body_html
    items = "".join(f"<dt>{escape(label)}</dt><dd>{escape(value)}</dd>" for label, value in pairs)
    return f"<dl>{items}</dl>{body_html}"


def _value_cell(node: Tag, label: str) -> Tag | None:
    """라벨 칸 옆의 값 칸. 라벨만 담은 조상까지 올라가 그 다음 형제를 본다.

    그리팅은 라벨을 한 겹 더 싼다 — `<div><span>마감기한</span></div><span>2026년…</span>`. 라벨
    `span` 에는 형제가 없어 값을 못 읽었다 (SK쉴더스 실측, 2026-10-14).
    """
    cell = node
    while cell.find_next_sibling() is None:
        up = cell.parent
        if up is None or up.get_text(" ", strip=True).strip(_LABEL_TRIM) != label:
            return None
        cell = up
    return cell.find_next_sibling()


def _labeled_value(node: Tag, label: str, pattern: re.Pattern[str]) -> str:
    """이 칸이 라벨이면 그 값. 라벨이 아니거나 값에 날짜가 없으면 빈 문자열이다."""
    head = pattern.match(label.strip(_LABEL_TRIM))
    if head is None:
        return ""
    rest = label.strip(_LABEL_TRIM)[head.end() :].strip(_LABEL_TRIM)
    if not rest:
        sibling = _value_cell(node, label)
        rest = block_text(sibling).strip() if sibling is not None else ""
    # 값은 날짜로 시작해야 한다. `마감 후 2026.10.20 발표` 같은 본문 문장은 라벨이 아니다. 날짜와
    # 시각, 기간이면 끝 날짜까지만 쓴다 — 라벨과 값이 한 칸이면 뒤 글(`접수방법 : ...`)이 딸려 온다
    found = _DATE_SPAN.match(" ".join(rest.split()))
    return found.group(0).strip() if found else ""


def block_text(node: Tag) -> str:
    """블록 태그 경계에 줄바꿈을 넣고 뽑은 텍스트.

    원본을 복사해서 손댄다. 같은 트리에서 다른 필드도 뽑으므로 트리를 바꾸면 안 된다.
    """
    copied = copy.copy(node)
    for tag in copied.find_all(BLOCK_TAGS):
        tag.insert_before("\n")
        tag.insert_after("\n")
    return copied.get_text()


# 상세 컨테이너 안에 남아 있어도 이 공고의 내용이 아닌 것. 카카오 상세의 `div.aside_board`
# 가 같은 직군의 다른 공고 열한 건을 담고 있었고, 그것이 열한 픽스처에서 이 목록이 걸린
# 유일한 자리다 (`.claude/site-recipes/source-text-container.md`).
PAGE_FURNITURE: str = "header, nav, footer, aside, [class*=aside], [class*=footer], [class*=gnb]"


def source_text(soup: BeautifulSoup, body_selector: str) -> str:
    """상세 원문. 본문 셀렉터가 잡은 노드의 **부모**를 가공 없이 편 글자다.

    본문만 담으면 이름표로 붙은 값(회사·마감·근무지·경력)이 원문 밖에 남고, 조상을 더
    올리면 목록 화면의 필터와 다른 공고가 섞인다 — 네이버는 조상 3단계에서 3,880자가
    6,797자가 됐다. 열한 픽스처를 재고 부모 한 단계로 정했다
    (`.claude/site-recipes/source-text-container.md`).

    페이지 부속은 뺀다. 원문은 근거 검사가 "이 글자가 있나" 로 읽는 값이라, 푸터의 회사
    주소나 옆에 붙은 다른 공고의 근무지가 이 공고의 값으로 통과하면 안 된다
    (`.claude/tasks/todo/prd-side-workflows.md` 4절).

    부모가 `body` 나 `html` 이면 본문 노드를 그대로 쓴다. 페이지 전체가 원문이 되면 GNB 와
    푸터가 통째로 들어온다 — 잰 일곱 곳에서 그 글자가 730자에서 5,456자였다.

    뽑지 못하면 빈 문자열이다. 원문이 없다고 공고를 버리지 않는다.
    """
    container = _source_container(soup, body_selector)
    return "" if container is None else block_text(container)


def source_images(soup: BeautifulSoup, body_selector: str) -> tuple[str, ...]:
    """원문 영역 안의 이미지 주소. 원문과 같은 영역을 본다. 같은 주소는 한 번만 담는다.

    `src` 가 없고 `data-src` 에만 주소를 둔 지연 로딩 이미지도 담는다. `data:` 로 박힌 이미지는
    받을 주소가 아니고 대개 아이콘이라 뺀다.
    """
    container = _source_container(soup, body_selector)
    if container is None:
        return ()
    return _images_in(container)


def _images_in(container: Tag) -> tuple[str, ...]:
    """영역 안의 이미지 주소. `data:` 로 박힌 것은 뺀다. 같은 주소는 한 번만 담는다."""
    found: dict[str, None] = {}
    for image in container.find_all("img"):
        raw = image.get("src") or image.get("data-src") or ""
        source = (" ".join(raw) if isinstance(raw, list) else str(raw)).strip()
        if source and not source.startswith("data:"):
            found[source] = None
    return tuple(found)


def og_image(soup: BeautifulSoup) -> str:
    """페이지의 대표 이미지 주소(`og:image`). 없으면 빈 문자열이다 (2026-09-15 결정).

    공고의 대표 이미지로 쓴다. 없을 때만 회사 로고가 대신한다 (2026-09-28 결정,
    `app/normalize/engine.py` 의 `cover_image`).
    `data:` 로 박힌 값은 받을 주소가 아니라 뺀다. `property` 가 표준이지만 `name` 으로 적는 사이트도
    받는다.
    """
    for attribute in ("property", "name"):
        meta = soup.find("meta", attrs={attribute: "og:image"})
        if not isinstance(meta, Tag):
            continue
        raw = meta.get("content") or ""
        value = (" ".join(raw) if isinstance(raw, list) else str(raw)).strip()
        if value and not value.startswith("data:"):
            return value
    return ""


# 애플 터치 아이콘은 180px 안팎이라 16px 파비콘보다 로고에 가깝다
_APPLE_ICON_RELS = frozenset({"apple-touch-icon", "apple-touch-icon-precomposed"})
_ICON_SIZE = re.compile(r"(\d+)\s*[xX]\s*\d+")


def site_icon(soup: BeautifulSoup) -> str:
    """사이트 아이콘 주소. 없으면 빈 문자열이다 (2026-09-28 결정).

    회사 로고를 등록하지 않은 공고의 로고로 쓴다 (`app/normalize/engine.py` 의 `logo_image`).
    애플 터치 아이콘을 먼저 보고, 없으면 일반 아이콘이다. 같은 종류가 여럿이면 `sizes` 가 가장 큰
    것이다. `/favicon.ico` 를 짐작해 적지 않는다 — 있는지 모르는 주소가 로고로 나간다.
    """
    best: tuple[int, int] | None = None
    found = ""
    for link in soup.find_all("link", href=True):
        if not isinstance(link, Tag):
            continue
        rels = {str(rel).lower() for rel in (link.get("rel") or [])}
        href = str(link.get("href") or "").strip()
        if not href or href.startswith("data:"):
            continue
        if rels & _APPLE_ICON_RELS:
            kind = 0
        elif "icon" in rels:
            kind = 1
        else:
            continue
        sizes = _ICON_SIZE.findall(str(link.get("sizes") or ""))
        key = (kind, -max((int(value) for value in sizes), default=0))
        if best is None or key < best:
            best, found = key, href
    return found


def _source_container(soup: BeautifulSoup, body_selector: str) -> Tag | None:
    """원문을 뽑는 노드. 본문 노드의 부모에서 페이지 부속을 뺀 사본이다. 못 잡으면 None 이다."""
    if not body_selector.strip():
        return None

    nodes = body_nodes(soup, body_selector)
    if not nodes:
        return None
    if len(nodes) > 1:
        return _shared_container(soup, nodes)

    body = nodes[0]
    parent = body.parent
    if parent is None or parent.name in ("body", "html", "[document]"):
        return body

    container = copy.copy(parent)
    for tag in container.select(PAGE_FURNITURE):
        tag.decompose()
    return container


def body_nodes(soup: BeautifulSoup, body_selector: str) -> list[Tag]:
    """본문 셀렉터가 잡은 노드. 같은 글을 두 번 담지 않는다.

    다른 매칭 노드 안에 든 것과, 앞 노드와 글이 같은 것은 뺀다. 그리팅(greetinghr) 공고 페이지는
    PC 와 모바일 화면에 같은 본문(`div.ql-editor`)을 한 벌씩 두어 셀렉터가 둘을 잡는다. 둘 다
    섹션으로 보면 두 벌을 감싸는 페이지 영역이 원문이 되어, 본문이 두 번 나오고 공유하기 버튼
    글자까지 섞였다 (하이브·리터니티 실측, 2026-10-16). 글이 없는 노드도 뺀다.
    """
    nodes = select_nodes(soup, body_selector, "detail.body")
    matched = {id(node) for node in nodes}
    seen: set[str] = set()
    kept: list[Tag] = []
    for node in nodes:
        if any(id(up) in matched for up in node.parents):
            continue
        text = _NO_SPACE.sub("", node.get_text())
        images = tuple(_images_in(node))
        key = text or "|".join(images)
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(node)
    return kept


def _shared_container(soup: BeautifulSoup, nodes: list[Tag]) -> Tag:
    """본문 노드가 여럿일 때의 원문 영역. 노드들을 모두 담는 가장 가까운 조상에서 부속을 뺀 사본.

    스마일게이트 실측(2026-10-14): 담당업무·자격요건·우대사항이 섹션마다 `div.editor_con` 이라 본문
    셀렉터가 아홉 개를 잡았고, 첫 노드의 부모만 원문이 되어 담당업무만 남았다. 공통 조상이 `body`
    까지 올라가면 메뉴와 푸터가 섞이므로 노드들만 이어 담는다.
    """
    first = nodes[0]
    shared = next(
        (up for up in first.parents if all(any(a is up for a in n.parents) for n in nodes[1:])),
        None,
    )
    if shared is not None and shared.name not in ("body", "html", "[document]"):
        container = copy.copy(shared)
        for tag in container.select(PAGE_FURNITURE):
            tag.decompose()
        return container
    joined = soup.new_tag("div")
    for node in nodes:
        joined.append(copy.copy(node))
    return joined


def _link(node: Tag, selectors: ListSelectors, index: int) -> LinkResult:
    """상세 링크. 뽑는 방식과 실패 사유는 `app/selector/link.py` 가 정한다."""
    try:
        return resolve_link(node, selectors)
    except SelectorSyntaxError as exc:
        raise FieldParseError(f"list.link[{index}] 셀렉터 문법 오류: {exc}") from exc


# 검색엔진이 읽는 표준 채용공고 데이터의 형 이름 (schema.org)
_JOB_POSTING = "JobPosting"
_SPACES = re.compile(r"\s+")


def structured_text(soup: BeautifulSoup, known: str) -> str:
    """페이지의 JSON-LD `JobPosting` 값을 `키: 값` 줄로 편 글자. 붙일 것이 없으면 빈 문자열이다.

    화면 글자에는 없고 이 데이터에만 있는 값이 있다 — 네이버는 근무지 주소(`streetAddress`)와
    고용형태(`employmentType: INTERN`)가 그렇다. 원문 컨테이너를 조상으로 넓히는 대신 이것을
    붙인다. 일곱 픽스처에서 조상으로 올라가면 메뉴·검색 필터·푸터만 늘었다 (2026-09-12 측정).

    `@` 로 시작하는 키(`@type`, `@context`)는 스키마의 표시라 빼고, `known`(컨테이너 원문)에 이미
    있는 값은 다시 적지 않는다 — 제목과 본문을 되풀이한 `description` 이 그렇다. 코드값은 거르지
    않는다. 고용형태가 `INTERN` 같은 대문자 코드로 온다. 읽지 못하는 JSON 은 건너뛴다.
    """
    seen = _compact(known)
    added: set[str] = set()
    lines: list[str] = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.get_text())
        except ValueError:
            continue
        for posting in _job_postings(data):
            for key, value in _structured_leaves(posting):
                text = BeautifulSoup(value, "html.parser").get_text("\n") if "<" in value else value
                for raw in text.splitlines():
                    line = raw.strip()
                    compact = _compact(line)
                    if not compact or compact in seen or compact in added:
                        continue
                    added.add(compact)
                    lines.append(f"{key}: {line}")
    return "\n".join(lines)


def _job_postings(data: Any) -> Iterator[Mapping[str, Any]]:
    """JSON-LD 안의 `JobPosting` 객체들. 목록이나 `@graph` 안에 들어 있기도 하다."""
    if isinstance(data, list):
        for item in data:
            yield from _job_postings(item)
    elif isinstance(data, Mapping):
        kinds = data.get("@type")
        if kinds == _JOB_POSTING or (isinstance(kinds, list) and _JOB_POSTING in kinds):
            yield data
        yield from _job_postings(data.get("@graph", []))


def _structured_leaves(value: Any, key: str = "") -> Iterator[tuple[str, str]]:
    """값을 차례대로. 값마다 바로 위 키 이름이 붙는다. `@` 키와 빈 값은 건너뛴다."""
    if isinstance(value, Mapping):
        for name, inner in value.items():
            if not str(name).startswith("@"):
                yield from _structured_leaves(inner, str(name))
    elif isinstance(value, list):
        for inner in value:
            yield from _structured_leaves(inner, key)
    elif isinstance(value, str | int | float) and not isinstance(value, bool):
        text = str(value).strip()
        if text:
            yield key, text


def _compact(text: str) -> str:
    """공백과 대소문자를 뺀 글자. 이미 원문에 있는 값인지 볼 때만 쓴다."""
    return _SPACES.sub("", text).casefold()
