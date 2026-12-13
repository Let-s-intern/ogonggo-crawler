"""잘림 표시 테스트. 고치지 않고 남기기만 한다.

- 응답이 길이 상한에서 잘렸으면 제공자와 상관없이 경고가 남는다 (`app/llm/base.py` 의 `log_usage`)
- 모델에 보내는 글을 상한에서 자르는 곳은 자른 사실을 남긴다
  (회사·모집 기간, 추가 항목, 직군 거르기)
"""

from __future__ import annotations

import logging

import pytest

from app.classify import basics
from app.crawler import screen
from app.llm.base import Usage, is_truncated, log_usage

USAGE = Usage("claude", "m", 10, 8192, 8202, 100)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("max_tokens", True),
        ("length", True),
        ("MAX_TOKENS", True),
        ("FinishReason.MAX_TOKENS", True),
        ("end_turn", False),
        ("stop", False),
        ("FinishReason.STOP", False),
        ("없음", False),
    ],
)
def test_is_truncated(reason: str, expected: bool) -> None:
    assert is_truncated(reason) is expected


def test_truncated_response_leaves_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    log = logging.getLogger("test.provider")
    with caplog.at_level(logging.INFO):
        log_usage(log, "본문 분류", 1, USAGE, "max_tokens")
    assert "길이 상한에서 잘렸다" in caplog.text


def test_complete_response_leaves_no_truncation_warning(caplog: pytest.LogCaptureFixture) -> None:
    log = logging.getLogger("test.provider")
    with caplog.at_level(logging.INFO):
        log_usage(log, "본문 분류", 1, USAGE, "end_turn")
    assert "잘렸다" not in caplog.text


def test_basics_marks_a_clipped_body(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        lines = basics.numbered("가" * (basics.MAX_CHARS + 1), "제목", {})
    assert "앞 12000자만 보냈다" in caplog.text
    # 보낸 줄은 그대로다. 표시만 하고 동작은 바꾸지 않는다
    assert len(lines[1]) <= basics.MAX_CHARS + 20


def test_basics_stays_quiet_for_a_short_body(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        basics.numbered("짧은 본문", "제목", {})
    assert caplog.text == ""


def test_screen_marks_a_clipped_body(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        screen.body_prompt(["개발·IT"], "제목", "가" * (screen.MAX_BODY_CHARS + 1))
    assert "앞 8000자만 보냈다" in caplog.text
