"""배포마다 바뀌는 클래스 이름을 걷어내는 변환 (`app/selector/stable.py`)."""

import pytest
from bs4 import BeautifulSoup

from app.selector.stable import GREETING_DETAIL_TITLE, stabilize, stabilize_selectors


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "li.opening-list__OpeningItemContainer-sc-ece8b094-2",
            'li[class*="opening-list__OpeningItemContainer"]',
        ),
        (".opening-list__DueDateText-sc-ece8b094-6", '[class*="opening-list__DueDateText"]'),
        ('ul.gxoss > a[data-testid="공고_아이템"]', 'a[data-testid="공고_아이템"]'),
        ("ul.gxoss > a", 'a[data-testid="공고_아이템"]'),
        (
            "div.category-and-due-date__Content-sc-f6eb8939-0.dkeQGe",
            'div[class*="category-and-due-date__Content"]',
        ),
        ("footer__Wrapper-sc-ece516ab-1 .footer-title", '[class*="footer__Wrapper"] .footer-title'),
        ("div.detail div.ql-editor", "div.detail div.ql-editor"),
        ("", ""),
    ],
)
def test_stabilize(old: str, new: str) -> None:
    assert stabilize(old) == new


def test_anonymous_detail_title_uses_the_testid_selector() -> None:
    out = stabilize_selectors(
        {"list": {"link_template": "https://x{href}"}, "detail": {"title": "span.sc-aYaIB.hfouPZ"}}
    )
    assert out["detail"]["title"] == GREETING_DETAIL_TITLE
    assert out["list"]["link_template"] == "https://x{href}"


def test_title_selector_reads_the_title_on_both_layouts() -> None:
    mobile = '<div data-testid="공고_상세_모바일"><span>제목</span></div>'
    pc = '<div data-testid="공고_상세_PC"><div><span>제목</span></div></div>'
    for html in (mobile, pc):
        assert BeautifulSoup(html, "html.parser").select_one(GREETING_DETAIL_TITLE).text == "제목"
