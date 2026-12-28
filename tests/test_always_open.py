"""상시 모집과 뜻이 같은 말을 자리에 따라 읽는다 (`app/normalize/always_open.py`)."""

from __future__ import annotations

import dataclasses

import pytest

from app.crawler.parser import DetailParseResult, ListItem, parse_detail
from app.crawler.runner import raw_record
from app.normalize import always_open
from app.selector.schema import DetailSelectors

SELECTORS = DetailSelectors(
    title="h1", body="div.body", qualifications="", recruitment_end_at="", department=""
)


@pytest.mark.parametrize(
    "text",
    [
        "상시모집",
        "[상시 채용] 백엔드",
        "서류 상시 접수",
        "모집 기간: 채용 시까지",
        "채용시마감",
        "적임자 채용 시 마감됩니다",
        "충원 시 마감",
        "모집 완료 시 마감",
        "Open until filled",
        "until the position is filled",
        "This posting closes once the role has been filled.",
        "We accept applications until we find the right candidate.",
        "Applications are reviewed on a rolling basis.",
        "We hire Engineering talent on a rolling basis.",
        "There is no closing date for this role.",
    ],
)
def test_제목과_본문에서_읽는_말(text: str) -> None:
    assert always_open.says(text)


@pytest.mark.parametrize(
    "text",
    [
        "상시 근로자 50인 이상",
        "교육비 상시 지원",
        "고객 문의 상시 접수",
        "수시채용으로 전환했습니다",
        "우수 인재 채용 시 조기 마감",
        "채용 시 마감될 수 있습니다",
        "채용 시 마감일은 공지합니다",
        "2026.12.31 (채용 시 마감)",
        "~ 12/31, 충원 시 마감",
        "상시 모집 목적의 인재풀(DB) 등록",
        "Apply by Dec 31, 2026 or until filled",
        "Open until 31 January or until the position is filled",
        "Support customers year-round",
        "Lead ongoing recruitment for the sales team",
        "Open-ended contract",
        "Submit the forms once filled",
        "Ship releases on a rolling basis",
        "No deadline pressure",
    ],
)
def test_제목과_본문에서_읽지_않는_말(text: str) -> None:
    assert not always_open.says(text)


@pytest.mark.parametrize(
    "text",
    ["상시 지원", "상시 접수", "수시채용", "마감일 없음", "채용 시 마감", "상시채용 (채용 시 마감)"]
    + ["마감일: 상시 모집", "Year-round", "Open until filled", "OPEN UNTIL FILLED", "Rolling basis"]
    + ["Deadline: until filled", "Always open", "Ongoing recruitment", "No deadline"],
)
def test_칸에_그_말만_적히면_읽는다(text: str) -> None:
    assert always_open.is_deadline_label(text)
    assert always_open.open_deadline(text)


def test_상시_한_단어는_마감일_칸에서만_읽는다() -> None:
    for word in ("상시", "Open-ended", "Ongoing"):
        assert not always_open.is_deadline_label(word)
        assert always_open.open_deadline(word)
    assert always_open.open_deadline("상시")
    assert always_open.open_deadline("2026-12-01 ~ 상시")
    assert not always_open.open_deadline("2026-12-31 상시채용")
    assert not always_open.open_deadline("Dec 31, 2026 (open until filled)")
    assert not always_open.open_deadline("")


def page(info: str, after: str = "") -> DetailParseResult:
    html = (
        "<nav><span>상시채용</span></nav><div><span>상시채용</span></div>"
        f"<div><h1>개발자</h1><div>{info}</div></div>"
        f'<div class="body"><p>API 서버를 만듭니다.</p></div>{after}'
    )
    return parse_detail(html, SELECTORS)


def record(detail: DetailParseResult, date: str = "") -> dict[str, str]:
    return raw_record(ListItem(index=0, title="개발자", link="https://x/1", date=date), detail)


@pytest.mark.parametrize("label", ["상시 모집", "채용 시 마감", "Year-round", "Open until filled"])
def test_본문_밖_정보_칸의_말을_마감일_칸에_싣는다(label: str) -> None:
    detail = page(f"<span>정규직</span><span>{label}</span>")

    assert record(detail)["recruitment_end_at"] == label
    # 분류 AI 도 읽는다. 본문은 그대로다
    assert f"마감: {label}" in detail.source_text
    assert label not in detail.fields["body"]


def test_마감_날짜가_있으면_날짜가_이긴다() -> None:
    detail = page("<span>상시 모집</span>")

    assert record(detail, date="2026.12.31")["recruitment_end_at"] == "2026.12.31"
    assert record(detail, date="D-10")["recruitment_end_at"] == "D-10"
    read = dataclasses.replace(detail, fields={**detail.fields, "recruitment_end_at": "2027-01-15"})
    assert record(read)["recruitment_end_at"] == "2027-01-15"


def test_메뉴와_단추와_다른_공고의_말은_읽지_않는다() -> None:
    info = '<a href="/2">상시 모집</a><button>수시채용</button><span>정규직</span>'

    assert page(info, after="<ul><li>상시 모집</li></ul>").open_label == ""
