"""등록 순서 하나로 묶은 것 테스트.

세 경로(정적·렌더·클릭)를 픽스처로 각각 돌리고, 판정과 **근거 문장**이 서로 다른지 본다.
실사이트에 나가지 않는다 — 목록은 `httpx.MockTransport`, 브라우저는 스텁이다.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.crawler.click_probe import DETAIL_UNREACHABLE
from app.crawler.collect import API
from app.crawler.failures import LIST_EMPTY
from app.crawler.fetcher import Fetcher
from app.crawler.playwright import PLAYWRIGHT, STATIC, ProbeSession, RequestLog
from app.llm.base import Usage
from app.selector.discovery import discover_detail_path
from app.selector.path_proposal import PathAnswer
from app.selector.schema import parse_selectors

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
ROBOTS = "User-agent: *\nAllow: /\n"

LIST_URL = "https://example.test/jobs"
SAMSUNG_DETAIL_URL = "https://www.samsungcareers.com/recruit/detail.data?seqno=22878&strCode="
SAMSUNG_BODY = (FIXTURES / "samsung-detail-20260825.json").read_text(encoding="utf-8")

# 정적으로 항목과 상세 주소가 다 있는 목록. 여기서 끝나면 브라우저를 띄우지 않는다
STATIC_LIST = """
<html><body><ul>
  <li class="item"><a href="/jobs/21931885">롯데케미칼 신입 채용</a><span>2026.08.20</span></li>
  <li class="item"><a href="/jobs/21931886">롯데정밀화학 채용</a><span>2026.08.21</span></li>
</ul></body></html>
"""

# 껍데기만 오는 목록. 항목이 없어 렌더로 넘어간다
SHELL = "<html><body><div id='root'></div></body></html>"

# 렌더하면 항목이 생기고 상세 주소도 있는 목록
RENDERED_WITH_LINKS = """
<html><body><ul>
  <li class="item"><a href="https://example.test/jobs/1002099">보건관리자 채용</a></li>
  <li class="item"><a href="https://example.test/jobs/1002100">네트워크 엔지니어</a></li>
</ul></body></html>
"""

# 렌더해도 상세 주소가 없는 목록. 삼성이 이 모양이다
RENDERED_WITHOUT_LINKS = """
<html><body><ul>
  <li class="item"><a href="/#none" data-value="22,878"><p class="tit">2026년 채용</p></a></li>
  <li class="item"><a href="/#none" data-value="22,879"><p class="tit">경력 채용</p></a></li>
</ul></body></html>
"""

LINKED_SELECTORS = parse_selectors(
    json.dumps(
        {
            "list": {"item": "li.item", "title": "a", "link": "a", "date": "span"},
            "detail": {
                "title": "h1",
                "body": "div.body",
                "qualifications": "",
                "recruitment_end_at": "",
                "department": "",
            },
        }
    )
)

# 상세 링크가 없다고 모델이 답한 셀렉터. 클릭으로 알아내야 하는 사이트다
LINKLESS_SELECTORS = parse_selectors(
    json.dumps(
        {
            "list": {"item": "li.item", "title": "p.tit", "link": "", "date": "span.date"},
            "detail": {
                "title": "h1",
                "body": "div.body",
                "qualifications": "",
                "recruitment_end_at": "",
                "department": "",
            },
        }
    )
)


def settings() -> Settings:
    return Settings(crawl_delay_seconds=0.0, crawl_max_retries=1)


def fetcher_for(handler: Any, *, respect_robots: bool = False) -> Fetcher:
    return Fetcher(
        settings=settings().model_copy(update={"crawl_respect_robots": respect_robots}),
        transport=httpx.MockTransport(handler),
    )


def handler_for(pages: dict[str, str], seen: list[str] | None = None) -> Any:
    """주소마다 정해 둔 응답을 준다. 없는 주소는 404 다."""

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS)
        if seen is not None:
            seen.append(url)
        if url in pages:
            return httpx.Response(
                200, text=pages[url], headers={"content-type": "text/html;charset=utf-8"}
            )
        return httpx.Response(404, text="not found")

    return handle


class StubElement:
    def __init__(self, *, action: Any = None) -> None:
        self.action = action
        self.clicks = 0

    async def get_attribute(self, name: str) -> str | None:
        return None

    async def query_selector_all(self, selector: str) -> list[StubElement]:
        return []

    async def click(self, **kwargs: Any) -> None:
        self.clicks += 1
        if self.action is not None:
            self.action()


class StubPage:
    def __init__(self, html: str, items: list[StubElement]) -> None:
        self.url = LIST_URL
        self.html = html
        self.items = items

    async def query_selector_all(self, selector: str) -> list[StubElement]:
        return list(self.items)

    async def content(self) -> str:
        return self.html


class StubContext:
    def __init__(self, page: StubPage) -> None:
        self.pages = [page]


class StubResponse:
    """브라우저가 받은 응답 하나. 본문은 관찰하는 쪽이 읽어 간다."""

    def __init__(self, url: str, body: str, headers: dict[str, str] | None = None) -> None:
        self.url = url
        self.status = 200
        self.headers = {"content-type": "application/json"}
        self.request = type(
            "StubRequest",
            (),
            {"method": "GET", "post_data": None, "headers": headers or {}},
        )()
        self._body = body

    async def text(self) -> str:
        return self._body


class StubEmitter:
    """클릭 뒤 나가는 요청을 흘려보낸다."""

    def __init__(self) -> None:
        self.handlers: list[Any] = []

    def on(self, event: str, handler: Any) -> None:
        if event == "response":
            self.handlers.append(handler)

    def emit(self, url: str, body: str, headers: dict[str, str] | None = None) -> None:
        for handler in self.handlers:
            handler(StubResponse(url, body, headers))


async def nosleep(seconds: float) -> None:
    """클릭 뒤 기다리는 척만 한다. 판정에 실제 대기 시간이 필요하지 않다."""
    return None


def opener(session: ProbeSession, opened: list[str]) -> Any:
    @asynccontextmanager
    async def open_probe(url: str) -> Any:
        opened.append(url)
        yield session

    return open_probe


def session_for(html: str, items: list[StubElement], log: RequestLog | None = None) -> ProbeSession:
    page = StubPage(html, items)
    return ProbeSession(
        page=page,
        context=StubContext(page),
        log=log or RequestLog(),
        html=html,
        url=LIST_URL,
    )


@pytest.mark.asyncio
async def test_정적으로_되면_브라우저를_띄우지_않는다() -> None:
    opened: list[str] = []
    client = fetcher_for(handler_for({LIST_URL: STATIC_LIST}))
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session_for(STATIC_LIST, []), opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is True
    assert discovery.list_mode == STATIC
    assert discovery.detail_mode == STATIC
    assert opened == []
    assert (
        discovery.evidence
        == "정적 목록에서 항목 2건과 상세 주소를 찾았다. 브라우저를 띄우지 않았다"
    )


@pytest.mark.asyncio
async def test_렌더해서_상세_주소를_얻으면_클릭하지_않는다() -> None:
    opened: list[str] = []
    item = StubElement()
    client = fetcher_for(
        handler_for(
            {
                LIST_URL: SHELL,
                "https://example.test/jobs/1002099": (
                    "<html><body><h1>보건관리자 채용</h1></body></html>"
                ),
            }
        )
    )
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session_for(RENDERED_WITH_LINKS, [item]), opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is True
    assert discovery.list_mode == PLAYWRIGHT
    assert discovery.detail_mode == STATIC
    assert opened == [LIST_URL]
    assert item.clicks == 0
    assert "정적 목록에 항목 0건, 렌더 후 2건" in discovery.evidence
    assert "클릭하지 않았다" in discovery.evidence


@pytest.mark.asyncio
async def test_클릭이_상세_API_를_알려_주면_다시_불러_확인하고_채택한다() -> None:
    """삼성. 주소가 그대로여서 요청을 보지 않으면 실패로 읽힌다."""
    opened: list[str] = []
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)

    def open_modal() -> None:
        emitter.emit(SAMSUNG_DETAIL_URL, SAMSUNG_BODY)

    session = session_for(RENDERED_WITHOUT_LINKS, [StubElement(action=open_modal)], log)
    client = fetcher_for(handler_for({LIST_URL: SHELL, SAMSUNG_DETAIL_URL: SAMSUNG_BODY}))
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session, opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is True
    assert discovery.detail_mode == API
    assert discovery.detail is not None
    assert discovery.detail.api is not None
    detail = discovery.detail.api.detail
    assert detail is not None
    assert detail.url == "https://www.samsungcareers.com/recruit/detail.data?seqno={id}&strCode="
    assert "클릭했다" in discovery.evidence
    assert "상세 API 를 알려 줬고" in discovery.evidence


@pytest.mark.asyncio
async def test_세_경로가_서로_다른_근거를_남긴다() -> None:
    """판정만 남기면 다음 사람이 왜 그렇게 정해졌는지 알 수 없다."""
    opened: list[str] = []
    static_client = fetcher_for(handler_for({LIST_URL: STATIC_LIST}))
    render_client = fetcher_for(
        handler_for(
            {
                LIST_URL: SHELL,
                "https://example.test/jobs/1002099": (
                    "<html><body><h1>보건관리자 채용</h1></body></html>"
                ),
            }
        )
    )
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    click_client = fetcher_for(handler_for({LIST_URL: SHELL, SAMSUNG_DETAIL_URL: SAMSUNG_BODY}))

    try:
        static = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=static_client,
            sleep=nosleep,
            open_probe=opener(session_for(STATIC_LIST, []), opened),
        )
        rendered = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=render_client,
            sleep=nosleep,
            open_probe=opener(session_for(RENDERED_WITH_LINKS, [StubElement()]), opened),
        )
        clicked = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=click_client,
            sleep=nosleep,
            open_probe=opener(
                session_for(
                    RENDERED_WITHOUT_LINKS,
                    [StubElement(action=lambda: emitter.emit(SAMSUNG_DETAIL_URL, SAMSUNG_BODY))],
                    log,
                ),
                opened,
            ),
        )
    finally:
        await static_client.aclose()
        await render_client.aclose()
        await click_client.aclose()

    evidences = {static.evidence, rendered.evidence, clicked.evidence}
    assert len(evidences) == 3
    assert all(evidence for evidence in evidences)


@pytest.mark.asyncio
async def test_클릭해도_아무_일도_없으면_상세_도달_실패다() -> None:
    opened: list[str] = []
    client = fetcher_for(handler_for({LIST_URL: SHELL}))
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session_for(RENDERED_WITHOUT_LINKS, [StubElement()]), opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is False
    assert discovery.failure == "detail_unreachable"
    assert "클릭했다" in discovery.evidence


@pytest.mark.asyncio
async def test_렌더해도_항목이_0건이면_list_empty_다() -> None:
    opened: list[str] = []
    client = fetcher_for(handler_for({LIST_URL: SHELL}))
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session_for(SHELL, []), opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is False
    assert discovery.failure == LIST_EMPTY
    assert "렌더 후에도 0건" in discovery.evidence


@pytest.mark.asyncio
async def test_다시_불러_확인되지_않으면_채택하지_않는다() -> None:
    """브라우저에서만 되는 요청을 저장하면 이후 실행이 전부 실패한다."""
    opened: list[str] = []
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    session = session_for(
        RENDERED_WITHOUT_LINKS,
        [StubElement(action=lambda: emitter.emit(SAMSUNG_DETAIL_URL, SAMSUNG_BODY))],
        log,
    )
    # 다시 부르면 로그인 페이지가 200 으로 온다
    client = fetcher_for(
        handler_for({LIST_URL: SHELL, SAMSUNG_DETAIL_URL: "<html>로그인이 필요합니다</html>"})
    )
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session, opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is False
    assert discovery.detail_mode == ""
    assert "다시 불러 확인하지 못했다" in discovery.reason


@pytest.mark.asyncio
async def test_브라우저를_열_수_없으면_사유를_남긴다() -> None:
    client = fetcher_for(handler_for({LIST_URL: SHELL}))
    try:
        discovery = await discover_detail_path(LIST_URL, LINKED_SELECTORS, fetcher=client)
    finally:
        await client.aclose()

    assert discovery.ok is False
    assert discovery.failure == LIST_EMPTY
    assert "브라우저를 열 수 없다" in discovery.reason


# 렌더 중 페이지가 목록을 JSON 으로 받아 그린 경우. 카카오·우아한형제들이 이 모양이다
LIST_API_URL = "https://example.test/api/job-list?page=1"
LIST_API_BODY = json.dumps(
    {
        "data": {
            "list": [
                {"jobId": "1002099", "name": "보건관리자 채용"},
                {"jobId": "1002100", "name": "네트워크 엔지니어"},
            ]
        }
    },
    ensure_ascii=False,
)


@pytest.mark.asyncio
async def test_렌더_중_관찰한_목록_API_를_다시_불러_확인하고_채택한다() -> None:
    """목록이 API 로 오면 실행마다 브라우저를 띄우지 않는다."""
    opened: list[str] = []
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    emitter.emit(LIST_API_URL, LIST_API_BODY)
    # 실제 경로에서는 `open_probe` 가 페이지를 넘기기 전에 본문 읽기를 기다린다
    await log.drain()

    client = fetcher_for(
        handler_for(
            {
                LIST_URL: SHELL,
                LIST_API_URL: LIST_API_BODY,
                "https://example.test/jobs/1002099": (
                    "<html><body><h1>보건관리자 채용</h1></body></html>"
                ),
            }
        )
    )
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session_for(RENDERED_WITH_LINKS, [StubElement()], log), opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is True
    assert discovery.list_mode == API
    assert discovery.detail_mode == STATIC
    assert discovery.list_adopted is True
    assert discovery.list is not None
    config = discovery.list.config()
    assert config.items_path == "data.list"
    assert config.fields["title"] == "name"
    assert config.id_field == "jobId"
    assert config.link_template == "https://example.test/jobs/{id}"
    assert "목록은 https://example.test/api/job-list?page=1 의 `data.list` 로 온다" in (
        discovery.evidence
    )


@pytest.mark.asyncio
async def test_목록_API_가_없으면_렌더_그대로_남는다() -> None:
    """토스. 공고는 초기 HTML 에 있고 렌더 중 나간 JSON 에는 목록이 없다."""
    opened: list[str] = []
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    emitter.emit("https://example.test/api/banner", json.dumps({"items": [{"title": "배너"}]}))
    await log.drain()

    client = fetcher_for(
        handler_for(
            {
                LIST_URL: SHELL,
                "https://example.test/jobs/1002099": (
                    "<html><body><h1>보건관리자 채용</h1></body></html>"
                ),
            }
        )
    )
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session_for(RENDERED_WITH_LINKS, [StubElement()], log), opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is True
    assert discovery.list_mode == PLAYWRIGHT
    assert discovery.list_adopted is False
    assert "목록 API 는 찾지 못했다" in discovery.evidence


@pytest.mark.asyncio
async def test_브라우저에서만_되는_목록_API_는_채택하지_않는다() -> None:
    """다시 불러 확인되지 않으면 렌더 경로로 남는다. 저장하면 이후 실행이 전부 실패한다."""
    opened: list[str] = []
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    emitter.emit(LIST_API_URL, LIST_API_BODY)
    # 실제 경로에서는 `open_probe` 가 페이지를 넘기기 전에 본문 읽기를 기다린다
    await log.drain()

    client = fetcher_for(
        handler_for(
            {
                LIST_URL: SHELL,
                # 목록 API 주소는 응답하지 않는다. 브라우저에서만 되는 요청과 같은 모양이다
                "https://example.test/jobs/1002099": (
                    "<html><body><h1>보건관리자 채용</h1></body></html>"
                ),
            }
        )
    )
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session_for(RENDERED_WITH_LINKS, [StubElement()], log), opened),
        )
    finally:
        await client.aclose()

    assert discovery.list_mode == PLAYWRIGHT
    assert discovery.list_adopted is False
    assert "채택하지 않았다" in discovery.evidence


# 항목에 `href` 가 없고 공고 번호가 `onclick` 인자에만 있는 목록. 두산·네이버가 이 모양이다
ONCLICK_LIST = """
<html><body><ul>
  <li class="item"><a class="tit" href="javascript:void(0);" onclick="show('30005276')">
    <p class="tit">온보딩 프로그램 운영 지원</p></a></li>
  <li class="item"><a class="tit" href="javascript:void(0);" onclick="show('30005281')">
    <p class="tit">재무회계 담당</p></a></li>
</ul></body></html>
"""
VIEW_URL = "https://example.test/rcrt/view.do?annoId=30005276&lang=ko"


@pytest.mark.asyncio
async def test_클릭이_데려간_주소를_공고마다_다른_형식으로_저장한다() -> None:
    """주소 하나만 저장하면 공고가 몇 건이든 같은 상세를 가져온다."""
    opened: list[str] = []
    page_html = "<html><body><h1>온보딩 프로그램 운영 지원</h1></body></html>"
    second = "<html><body><h1>재무회계 담당</h1></body></html>"

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS)
        if request.url.path == "/jobs":
            return httpx.Response(200, text=SHELL)
        anno = request.url.params.get("annoId", "")
        text = page_html if anno == "30005276" else second
        return httpx.Response(200, text=text)

    client = fetcher_for(handle)
    element = StubElement()
    session = session_for(ONCLICK_LIST, [element])
    # 클릭이 상세 주소로 데려갔다
    element.action = lambda: setattr(session.page, "url", VIEW_URL)
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session, opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is True
    assert discovery.detail_mode == STATIC
    assert discovery.link is not None
    assert discovery.link.selector == "a.tit"
    assert (
        discovery.link.template == "https://example.test/rcrt/view.do?annoId={onclick|arg1}&lang=ko"
    )
    assert (discovery.link.resolved, discovery.link.count) == (2, 2)
    # 상세 셀렉터를 만들 때 볼 페이지다. 클릭해도 주소가 그대로인 사이트에서도 이 값은
    # 공고 하나의 주소다
    assert discovery.link.sample == "https://example.test/rcrt/view.do?annoId=30005276&lang=ko"
    assert discovery.detail is not None
    assert discovery.detail.url == discovery.link.sample
    assert "공고마다 다른 상세 주소 형식을 얻었다" in discovery.evidence


@pytest.mark.asyncio
async def test_모델이_따라갈_수_없는_링크를_골라도_눌러서_상세_주소를_찾는다() -> None:
    """네이버 실측(2026-09-17): 모델이 고른 링크의 href 가 `javascript:` 라 항목이 전부 버려졌고,
    판정이 "항목 0건" 으로 끝나 클릭하지 않았다. 제목이 잡히면 링크 없이 받아 누른다.
    """
    opened: list[str] = []
    pages = {
        "30005276": "<html><body><h1>온보딩 프로그램 운영 지원</h1></body></html>",
        "30005281": "<html><body><h1>재무회계 담당</h1></body></html>",
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS)
        if request.url.path == "/jobs":
            return httpx.Response(200, text=SHELL)
        return httpx.Response(200, text=pages.get(request.url.params.get("annoId", ""), ""))

    selectors = parse_selectors(
        json.dumps(
            {
                "list": {"item": "li.item", "title": "p.tit", "link": "a.tit", "date": ""},
                "detail": {
                    "title": "h1",
                    "body": "div.body",
                    "qualifications": "",
                    "recruitment_end_at": "",
                    "department": "",
                },
            }
        )
    )
    client = fetcher_for(handle)
    element = StubElement()
    session = session_for(ONCLICK_LIST, [element])
    element.action = lambda: setattr(session.page, "url", VIEW_URL)
    try:
        discovery = await discover_detail_path(
            LIST_URL, selectors, fetcher=client, sleep=nosleep, open_probe=opener(session, opened)
        )
    finally:
        await client.aclose()

    assert element.clicks == 1
    assert discovery.ok is True
    assert discovery.link is not None
    assert discovery.link.template == (
        "https://example.test/rcrt/view.do?annoId={onclick|arg1}&lang=ko"
    )


@pytest.mark.asyncio
async def test_확인되지_않는_주소_형식은_채택하지_않는다() -> None:
    """두 번째 항목이 첫 항목과 같은 페이지를 주면 그 형식은 공고를 가르지 못한다."""
    opened: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS)
        if request.url.path == "/jobs":
            return httpx.Response(200, text=SHELL)
        return httpx.Response(200, text="<html><h1>온보딩 프로그램 운영 지원</h1></html>")

    client = fetcher_for(handle)
    element = StubElement()
    session = session_for(ONCLICK_LIST, [element])
    element.action = lambda: setattr(session.page, "url", VIEW_URL)
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session, opened),
        )
    finally:
        await client.aclose()

    assert discovery.link is None
    assert "채택하지 않았다" in discovery.evidence


def guarded_opener(client: Fetcher, session: ProbeSession, opened: list[str]) -> Any:
    """실제 렌더러처럼 호스트 잠금을 잡은 채로 페이지를 내주는 opener.

    `Renderer.open_probe` 가 `Fetcher.guard()` 안에서 페이지를 연다. 그 안에서 같은 호스트로
    정적 요청을 내면 자기 잠금을 기다리게 되므로, 확인은 브라우저를 닫은 뒤에 해야 한다.
    """

    @asynccontextmanager
    async def open_probe(url: str) -> Any:
        opened.append(url)
        async with client.guard(url):
            yield session

    return open_probe


@pytest.mark.asyncio
async def test_확인은_브라우저를_닫은_뒤에_한다() -> None:
    """렌더가 호스트 잠금을 잡은 채로 같은 호스트를 다시 부르면 영영 멈춘다."""
    opened: list[str] = []
    client = fetcher_for(
        handler_for(
            {
                LIST_URL: SHELL,
                "https://example.test/jobs/1002099": (
                    "<html><body><h1>보건관리자 채용</h1></body></html>"
                ),
            }
        )
    )
    try:
        async with asyncio.timeout(5):
            discovery = await discover_detail_path(
                LIST_URL,
                LINKED_SELECTORS,
                fetcher=client,
                sleep=nosleep,
                open_probe=guarded_opener(
                    client, session_for(RENDERED_WITH_LINKS, [StubElement()]), opened
                ),
            )
    finally:
        await client.aclose()

    assert discovery.ok is True
    assert discovery.detail_mode == STATIC
    assert opened == [LIST_URL]


@pytest.mark.asyncio
async def test_주소_형식을_알고_나면_목록을_정적으로_둔다() -> None:
    """두산·네이버. 항목은 정적으로 다 있고 상세 주소만 `onclick` 에 있었다."""
    opened: list[str] = []
    page_html = "<html><body><h1>온보딩 프로그램 운영 지원</h1></body></html>"
    second = "<html><body><h1>재무회계 담당</h1></body></html>"

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS)
        if request.url.path == "/jobs":
            # 정적으로도 목록이 다 온다. 없던 것은 상세 주소뿐이다
            return httpx.Response(200, text=ONCLICK_LIST)
        anno = request.url.params.get("annoId", "")
        return httpx.Response(200, text=page_html if anno == "30005276" else second)

    client = fetcher_for(handle)
    element = StubElement()
    session = session_for(ONCLICK_LIST, [element])
    element.action = lambda: setattr(session.page, "url", VIEW_URL)
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session, opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is True
    assert discovery.list_mode == STATIC
    assert discovery.detail_mode == STATIC
    assert "목록을 정적으로 둔다" in discovery.evidence


# HD현대 실측(2026-09-21). 목록 API 는 `x-user-role` 이 없으면 500 이고, 끝난 공고까지 본문째로
# 담아 1.4MB 라 관찰 상한에 잘린다. 둘 중 하나만 걸려도 "목록 API 가 없는 사이트" 로 판정됐다
HD_API_BODY = json.dumps(
    {
        "data": [
            {"recruitNoticeSn": "1002099", "recruitNoticeName": "보건관리자 채용"},
            {"recruitNoticeSn": "1002100", "recruitNoticeName": "네트워크 엔지니어"},
        ]
    },
    ensure_ascii=False,
)


def header_gated(pages: dict[str, str], api_url: str, seen: list[str]) -> Any:
    """`x-user-role` 이 있어야 목록 API 가 답하는 서버. 나머지는 `handler_for` 와 같다."""
    inner = handler_for(pages)

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == api_url:
            role = request.headers.get("x-user-role", "")
            seen.append(role)
            if not role:
                return httpx.Response(500, text='{"code":500,"message":"권한 없음"}')
            return httpx.Response(
                200, text=HD_API_BODY, headers={"content-type": "application/json"}
            )
        return inner(request)

    return handle


@pytest.mark.asyncio
async def test_잘린_응답과_요구_헤더를_함께_넘기고_목록_API_를_채택한다() -> None:
    opened: list[str] = []
    seen: list[str] = []
    emitter = StubEmitter()
    # 관찰 상한을 넘겨 본문이 잘린 상태를 만든다. 실제로는 1.4MB 가 200,000자에 잘린다
    log = RequestLog(body_limit=20)
    log.attach(emitter)
    emitter.emit(LIST_API_URL, HD_API_BODY, {"x-user-role": "FRONT", "cookie": "SESSION=abc"})
    await log.drain()

    assert log.requests[0].truncated is True

    client = fetcher_for(
        header_gated(
            {
                LIST_URL: SHELL,
                "https://example.test/jobs/1002099": (
                    "<html><body><h1>보건관리자 채용</h1></body></html>"
                ),
            },
            LIST_API_URL,
            seen,
        )
    )
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session_for(RENDERED_WITH_LINKS, [StubElement()], log), opened),
        )
    finally:
        await client.aclose()

    assert discovery.list_mode == API
    assert discovery.list_adopted is True
    assert discovery.list is not None
    config = discovery.list.config()
    assert config.id_field == "recruitNoticeSn"
    # 저장되는 것도 같은 헤더다. 쿠키는 그 브라우저 한 번의 신원이라 담지 않는다
    assert config.headers == {"x-user-role": "FRONT"}
    # 잘린 응답을 다시 받을 때 한 번, 확인할 때 한 번. 둘 다 헤더를 달고 나갔다
    assert seen == ["FRONT", "FRONT"]


@pytest.mark.asyncio
async def test_목록에서_마감일을_못_읽으면_근거에_적는다() -> None:
    """마감일을 모르면 끝난 공고의 상세까지 매 실행 연다. 실행 시간으로만 나타나면 못 찾는다."""
    opened: list[str] = []
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    emitter.emit(LIST_API_URL, LIST_API_BODY)
    await log.drain()

    client = fetcher_for(
        handler_for(
            {
                LIST_URL: SHELL,
                LIST_API_URL: LIST_API_BODY,
                "https://example.test/jobs/1002099": (
                    "<html><body><h1>보건관리자 채용</h1></body></html>"
                ),
            }
        )
    )
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session_for(RENDERED_WITH_LINKS, [StubElement()], log), opened),
        )
    finally:
        await client.aclose()

    assert discovery.list_adopted is True
    assert discovery.list is not None
    assert "date" in discovery.list.missing
    assert "date_is_deadline" in discovery.evidence


# 항목이 링크도 `data-` 속성도 `onclick` 도 없는 `li`. 누르면 새 탭으로 상세가 열린다.
# 동원 실측(2026-09-21): 목록 API 가 있었지만 robots 가 `page=` 를 막아 채택되지 않았다
BARE_LIST = """
<html><body><ul>
  <li class="item"><p class="tit">전기 견적 경력직 모집</p></li>
  <li class="item"><p class="tit">기계 견적 경력직 모집</p></li>
</ul></body></html>
"""
BARE_DETAIL_URL = "https://example.test/job_posting/rCL5Co3V"
BARE_DETAIL = (
    "<html><body><h1>전기 견적 경력직 모집</h1><div class='body'>자격요건</div></body></html>"
)


def bare_session(log: RequestLog | None = None) -> ProbeSession:
    element = StubElement()
    session = session_for(BARE_LIST, [element], log)
    element.action = lambda: setattr(session.page, "url", BARE_DETAIL_URL)
    return session


@pytest.mark.asyncio
async def test_공고_한_건만_열고_나머지로_갈_길이_없으면_실패로_끝낸다() -> None:
    """`ok` 를 주면 링크 없는 셀렉터가 저장되고 실행마다 전 건이 실패한다 (HD현대·동원)."""
    opened: list[str] = []
    client = fetcher_for(handler_for({LIST_URL: SHELL, BARE_DETAIL_URL: BARE_DETAIL}))
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(bare_session(), opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is False
    assert discovery.failure == DETAIL_UNREACHABLE
    assert discovery.link is None
    assert discovery.list_adopted is False
    assert "공고마다 다른 상세 주소를 만들 재료가 없다" in discovery.reason
    # 연 페이지는 남긴다. 운영자가 목록 경로를 손으로 채울 때 상세 셀렉터를 만들 대상이다
    assert discovery.detail is not None
    assert discovery.detail.url == BARE_DETAIL_URL
    assert discovery.detail_mode == STATIC


@pytest.mark.asyncio
async def test_목록_API_가_공고마다_주소를_주면_같은_경우도_성공이다() -> None:
    """HD현대. 항목에 주소가 없어도 목록 API 의 id 로 공고마다 주소가 나온다."""
    opened: list[str] = []
    body = json.dumps(
        {
            "data": [
                {"sn": "rCL5Co3V", "name": "전기 견적 경력직 모집"},
                {"sn": "RdAkTmTg", "name": "기계 견적 경력직 모집"},
            ]
        },
        ensure_ascii=False,
    )
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    emitter.emit(LIST_API_URL, body)
    await log.drain()

    client = fetcher_for(
        handler_for({LIST_URL: SHELL, LIST_API_URL: body, BARE_DETAIL_URL: BARE_DETAIL})
    )
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(bare_session(log), opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is True
    assert discovery.list_adopted is True
    assert discovery.list is not None
    assert discovery.list.config().link_template == "https://example.test/job_posting/{id}"


@pytest.mark.asyncio
async def test_robots_가_막은_목록_API_는_헤더_문제라고_하지_않는다() -> None:
    """동원 robots 의 `/*?*page=`. 헤더를 붙여도 풀리지 않는다."""
    opened: list[str] = []
    paged_url = "https://example.test/api/job-list?page=1"
    body = json.dumps(
        {
            "data": [
                {"sn": "rCL5Co3V", "name": "전기 견적 경력직 모집"},
                {"sn": "RdAkTmTg", "name": "기계 견적 경력직 모집"},
            ]
        },
        ensure_ascii=False,
    )
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    emitter.emit(paged_url, body)
    await log.drain()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            # `/*?*page=` 는 파이썬 3.12 가 읽지 못한다. 경로 앞부분으로 같은 주소를 막는다
            return httpx.Response(200, text="User-agent: *\nDisallow: /api/job-list?page=\n")
        return handler_for({LIST_URL: SHELL, BARE_DETAIL_URL: BARE_DETAIL})(request)

    # robots 를 따르기로 켰을 때의 안내다
    client = fetcher_for(handle, respect_robots=True)
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(bare_session(log), opened),
        )
    finally:
        await client.aclose()

    assert discovery.failure == DETAIL_UNREACHABLE
    assert "robots.txt 가 막은 경로다" in discovery.evidence
    assert "헤더 문제가 아니다" in discovery.evidence
    assert "헤더가 필요하다" not in discovery.evidence


# 판정이 막힌 자리에서 AI 에게 묻는 것. 모델 대신 정해 둔 답을 돌려준다
AI_USAGE = Usage(
    provider="deepseek",
    model="deepseek-flash",
    input_tokens=2400,
    output_tokens=650,
    total_tokens=3050,
    latency_ms=2900,
)


def asking(reply: PathAnswer, asked: list[str]) -> Any:
    async def ask(prompt: str) -> tuple[PathAnswer, Usage | None]:
        asked.append(prompt)
        return reply, AI_USAGE

    return ask


def never_ask(prompt: str) -> Any:
    raise AssertionError("규칙으로 풀린 판정에서 AI 를 불렀다")


def path_answer(**overrides: Any) -> PathAnswer:
    values: dict[str, Any] = {
        "found": True,
        "url": "https://example.test/api/job-list?countPerPage=100",
        "method": "GET",
        "body_json": "",
        "items_path": "data",
        "title_field": "name",
        "date_field": "",
        "date_is_deadline": False,
        "company_field": "",
        "id_field": "sn",
        "link_template": "https://example.test/job_posting/{id}",
        "headers": [],
        "reason": "page 를 빼고 한 번에 받는다",
    }
    values.update(overrides)
    return PathAnswer(**values)


@pytest.mark.asyncio
async def test_규칙으로_막히면_AI_제안을_확인해_채택한다() -> None:
    """동원. 브라우저가 부른 `page=1` 은 robots 가 막고, 빼고 부르면 된다."""
    opened: list[str] = []
    asked: list[str] = []
    paged_url = "https://example.test/api/job-list?page=1"
    whole_url = "https://example.test/api/job-list?countPerPage=100"
    body = json.dumps(
        {
            "data": [
                {"sn": "rCL5Co3V", "name": "전기 견적 경력직 모집"},
                {"sn": "RdAkTmTg", "name": "기계 견적 경력직 모집"},
            ]
        },
        ensure_ascii=False,
    )
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    emitter.emit(paged_url, body)
    await log.drain()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            # `/*?*page=` 는 파이썬 3.12 가 읽지 못한다. 경로 앞부분으로 같은 주소를 막는다
            return httpx.Response(200, text="User-agent: *\nDisallow: /api/job-list?page=\n")
        return handler_for({LIST_URL: SHELL, BARE_DETAIL_URL: BARE_DETAIL, whole_url: body})(
            request
        )

    client = fetcher_for(handle)
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(bare_session(log), opened),
            ask=asking(path_answer(), asked),
        )
    finally:
        await client.aclose()

    assert len(asked) == 1
    # robots 와 누른 공고 주소가 AI 에게 보인다. 그것이 판단의 근거다
    assert "Disallow: /api/job-list?page=" in asked[0]
    assert BARE_DETAIL_URL in asked[0]
    assert discovery.ok is True
    assert discovery.list_mode == API
    assert discovery.detail_mode == STATIC
    assert discovery.list is not None
    assert discovery.list.config().url == whole_url
    assert discovery.ai_usage == AI_USAGE
    assert "AI 제안을 확인해 채택했다" in discovery.evidence


@pytest.mark.asyncio
async def test_AI_제안이_확인되지_않으면_실패는_그대로다() -> None:
    """제안한 주소가 목록을 주지 않는다. 지어낸 설정은 저장되지 않는다."""
    opened: list[str] = []
    asked: list[str] = []
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    emitter.emit(
        "https://example.test/api/job-list?page=1",
        json.dumps({"data": [{"sn": "rCL5Co3V", "name": "전기 견적 경력직 모집"}]}),
    )
    await log.drain()

    client = fetcher_for(handler_for({LIST_URL: SHELL, BARE_DETAIL_URL: BARE_DETAIL}))
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(bare_session(log), opened),
            ask=asking(path_answer(), asked),
        )
    finally:
        await client.aclose()

    assert discovery.failure == DETAIL_UNREACHABLE
    assert "확인되지 않아 버렸다" in discovery.evidence
    # 버린 제안에도 돈은 나갔다. 기록은 남아야 한다
    assert discovery.ai_usage == AI_USAGE


@pytest.mark.asyncio
async def test_목록_API_에서_마감일을_못_읽으면_AI_에게_묻는다() -> None:
    """HD현대. 목록 API 는 규칙으로 채택됐지만 마감일 칸을 사람이 정해야 했다.

    키 이름이 마감을 뜻하지 않아(`dueYmd`) 이름으로도 찾지 못하는 경우다. `endDate` 처럼 이름이
    말해 주면 규칙이 먼저 찾고 AI 를 부르지 않는다 (아래 시험).
    """
    opened: list[str] = []
    asked: list[str] = []
    body = json.dumps(
        {
            "data": {
                "list": [
                    {"jobId": "1002099", "name": "보건관리자 채용", "dueYmd": "2099-12-31"},
                    {"jobId": "1002100", "name": "네트워크 엔지니어", "dueYmd": "2099-12-30"},
                ]
            }
        },
        ensure_ascii=False,
    )
    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    emitter.emit(LIST_API_URL, body)
    await log.drain()

    client = fetcher_for(
        handler_for(
            {
                LIST_URL: SHELL,
                LIST_API_URL: body,
                "https://example.test/jobs/1002099": (
                    "<html><body><h1>보건관리자 채용</h1></body></html>"
                ),
            }
        )
    )
    reply = path_answer(
        url=LIST_API_URL,
        items_path="data.list",
        date_field="dueYmd",
        date_is_deadline=True,
        id_field="jobId",
        link_template="https://example.test/jobs/{id}",
    )
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session_for(RENDERED_WITH_LINKS, [StubElement()], log), opened),
            ask=asking(reply, asked),
        )
    finally:
        await client.aclose()

    assert len(asked) == 1
    assert discovery.list is not None
    config = discovery.list.config()
    assert config.fields["date"] == "dueYmd"
    assert config.date_is_deadline is True
    # 마감일을 채웠으니 운영자에게 채우라는 말은 남지 않는다
    assert "date_is_deadline` 을 적는다" not in discovery.evidence


@pytest.mark.asyncio
async def test_규칙으로_풀린_판정은_AI_를_부르지_않는다() -> None:
    opened: list[str] = []
    client = fetcher_for(handler_for({LIST_URL: STATIC_LIST}))
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKED_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session_for(RENDERED_WITH_LINKS, [StubElement()]), opened),
            ask=never_ask,
        )
    finally:
        await client.aclose()

    assert discovery.ok is True
    assert discovery.ai_usage is None


@pytest.mark.asyncio
async def test_관찰한_JSON_응답이_없으면_AI_에게_묻지_않는다() -> None:
    """근거도 확인할 기준도 없는 호출이다. 돈만 나간다."""
    opened: list[str] = []
    client = fetcher_for(handler_for({LIST_URL: SHELL, BARE_DETAIL_URL: BARE_DETAIL}))
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(bare_session(), opened),
            ask=never_ask,
        )
    finally:
        await client.aclose()

    assert discovery.failure == DETAIL_UNREACHABLE
    assert discovery.ai_usage is None


# 공고 번호가 `data-` 속성 두 개에 나뉘어 있고, 누르면 그 둘로 만든 상세 문서로 이동한다.
# 현대백화점그룹 채용이 이 모양이다 (2026-10-19)
DATA_ATTR_LIST = """
<html><body><div class="employ-list">
  <li class="item"><a class="listView" href="javascript:" data-hire-id="2026605"
    data-reg-co-cd="HDHCN"><p class="tit">현장 안전관리자 채용</p></a></li>
  <li class="item"><a class="listView" href="javascript:" data-hire-id="2026590"
    data-reg-co-cd="HDGF"><p class="tit">급식 영양사 채용</p></a></li>
</div></body></html>
"""
HYUNDAI_VIEW_URL = "https://example.test/announcement/view.nhd?hireId=2026605&regCoCd=HDHCN"


class HtmlResponse(StubResponse):
    """클릭이 연 상세 문서 자체의 응답. 공고 번호가 주소에 들어 있지만 JSON 이 아니다."""

    def __init__(self, url: str, body: str) -> None:
        super().__init__(url, body)
        self.headers = {"content-type": "text/html; charset=utf-8"}


@pytest.mark.asyncio
async def test_클릭이_연_HTML_문서는_상세_API_가_아니라_주소_형식으로_옮긴다() -> None:
    """공고 번호를 담은 HTML 요청을 상세 API 후보로 집어 거기서 끝내면 안 된다."""
    opened: list[str] = []
    pages = {
        ("2026605", "HDHCN"): "<html><body><h1>현장 안전관리자 채용</h1></body></html>",
        ("2026590", "HDGF"): "<html><body><h1>급식 영양사 채용</h1></body></html>",
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS)
        if request.url.path == "/jobs":
            return httpx.Response(200, text=SHELL)
        key = (request.url.params.get("hireId", ""), request.url.params.get("regCoCd", ""))
        if key in pages:
            return httpx.Response(200, text=pages[key])
        return httpx.Response(404, text="not found")

    emitter = StubEmitter()
    log = RequestLog()
    log.attach(emitter)
    session = session_for(DATA_ATTR_LIST, [], log)

    def navigate() -> None:
        session.page.url = HYUNDAI_VIEW_URL
        for handler in emitter.handlers:
            handler(HtmlResponse(HYUNDAI_VIEW_URL, pages[("2026605", "HDHCN")]))

    session.page.items.append(StubElement(action=navigate))
    client = fetcher_for(handle)
    try:
        discovery = await discover_detail_path(
            LIST_URL,
            LINKLESS_SELECTORS,
            fetcher=client,
            sleep=nosleep,
            open_probe=opener(session, opened),
        )
    finally:
        await client.aclose()

    assert discovery.ok is True, discovery.reason
    assert discovery.detail_mode == STATIC
    assert discovery.link is not None
    assert "2026605" not in discovery.link.template
    assert "HDHCN" not in discovery.link.template
    assert (discovery.link.resolved, discovery.link.count) == (2, 2)
    assert "공고마다 다른 상세 주소 형식을 얻었다" in discovery.evidence
