"""모델 호출 다시 보내기와 폴백 테스트 (`app/llm/retry.py`).

여기서 보는 것은 여섯이다.
- 일시적 실패는 다시 보내서 통하면 그 답을 쓴다
- 잔액 소진(429)과 키 문제(401)는 다시 보내지 않는다
- 폴백은 적어 둔 기능에서만, 다시 보내도 안 풀린 일시적 실패일 때만 간다
- 넘어간 호출은 `Usage.provider` 에 답한 제공자가 적힌다 (비용 기록이 거짓이 되지 않는다)
- 폴백 쪽 키가 없으면 원래 실패가 그대로 올라온다
- 폴백으로 못 쓰는 조합은 장애가 나기 전에, 고를 때 거절된다
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app.config import Settings
from app.llm.base import LlmCallError, Provider, Usage, is_transient
from app.llm.providers import guarded
from app.llm.retry import with_fallback, with_retry


def usage(provider: str) -> Usage:
    return Usage(provider, "m", 1, 1, 2, 10)


async def no_sleep(_: float) -> None:
    return None


def flaky(failures: int, *, retryable: bool = True, provider: str = "a") -> Any:
    """앞의 `failures` 번은 실패하고 그 뒤로 답하는 호출."""
    state = {"calls": 0}

    async def call(client: Any, model: str, prompt: str, attempt: int, kind: str, **kw: Any):
        state["calls"] += 1
        if state["calls"] <= failures:
            raise LlmCallError("api_error", "실패", retryable=retryable)
        return "ok", usage(provider)

    call.state = state  # type: ignore[attr-defined]
    return call


@pytest.mark.parametrize(
    ("status", "message", "expected"),
    [
        (503, "unavailable", True),
        (500, "boom", True),
        (None, "connection reset", True),
        (429, "rate limit reached, retry later", True),
        (429, "You exceeded your current quota", False),
        (429, "insufficient credit balance", False),
        (401, "bad key", False),
        (400, "bad request", False),
    ],
)
def test_is_transient(status: object, message: str, expected: bool) -> None:
    assert is_transient(status, message) is expected


async def test_transient_failure_is_retried_until_it_passes() -> None:
    call = flaky(2)
    text, used = await with_retry(call, sleep=no_sleep)(None, "m", "p", 1, "k")
    assert (text, used.provider) == ("ok", "a")
    assert call.state["calls"] == 3


async def test_gives_up_after_the_configured_retries() -> None:
    call = flaky(10)
    with pytest.raises(LlmCallError):
        await with_retry(call, delays=(0.0, 0.0), sleep=no_sleep)(None, "m", "p", 1, "k")
    assert call.state["calls"] == 3


async def test_non_retryable_failure_is_not_retried() -> None:
    call = flaky(10, retryable=False)
    with pytest.raises(LlmCallError):
        await with_retry(call, sleep=no_sleep)(None, "m", "p", 1, "k")
    assert call.state["calls"] == 1


class StubFallback:
    """폴백 제공자 자리. `build_client` 가 불린 횟수를 센다."""

    def __init__(self, call: Any, *, key: bool = True) -> None:
        self.name = "backup"
        self.call_model = call
        self.built = 0
        self._key = key

    def build_client(self, settings: Settings) -> str:
        if not self._key:
            raise LlmCallError("no_api_key", "API 키가 없다")
        self.built += 1
        return "fallback-client"


def fallback_of(primary: Any, backup: StubFallback) -> Any:
    return with_fallback(
        with_retry(primary, delays=(), sleep=no_sleep),
        feature="classify",
        primary_name="a",
        fallback=backup,  # type: ignore[arg-type]
        fallback_model="backup-model",
        settings=Settings(),
        delays=(),
        sleep=no_sleep,
    )


async def test_fallback_answers_and_records_who_answered(
    caplog: pytest.LogCaptureFixture,
) -> None:
    backup = StubFallback(flaky(0, provider="backup"))
    call = fallback_of(flaky(10), backup)
    with caplog.at_level(logging.WARNING):
        text, used = await call("primary-client", "m", "p", 1, "k")
    assert (text, used.provider) == ("ok", "backup")
    assert "backup" in caplog.text and "넘긴다" in caplog.text
    # 폴백에는 첫 제공자의 클라이언트를 넘기지 않는다
    assert backup.built == 1


async def test_fallback_is_skipped_for_non_retryable_failure() -> None:
    backup = StubFallback(flaky(0, provider="backup"))
    call = fallback_of(flaky(10, retryable=False), backup)
    with pytest.raises(LlmCallError):
        await call("primary-client", "m", "p", 1, "k")
    assert backup.built == 0


async def test_missing_fallback_key_raises_the_original_failure() -> None:
    backup = StubFallback(flaky(0, provider="backup"), key=False)
    call = fallback_of(flaky(10), backup)
    with pytest.raises(LlmCallError) as caught:
        await call("primary-client", "m", "p", 1, "k")
    assert caught.value.reason == "api_error"


def test_guarded_does_not_add_a_fallback_unless_configured() -> None:
    settings = Settings(classify_provider="gemini", llm_fallback_providers={})
    provider = guarded("classify", "gemini", "gemini-x", settings)
    assert isinstance(provider, Provider)
    assert provider.name == "gemini"


def test_guarded_rejects_a_fallback_that_cannot_follow_the_schema() -> None:
    # Qwen 은 일부 모델에서만 스키마를 강제한다. 그런 모델을 폴백으로 적으면 고를 때 거절된다
    settings = Settings(
        classify_provider="gemini",
        qwen_model="qwen-plus-without-schema",
        llm_fallback_providers={"classify": "qwen"},
    )
    with pytest.raises(LlmCallError) as caught:
        guarded("classify", "gemini", "gemini-x", settings)
    assert caught.value.reason == "no_schema_support"
