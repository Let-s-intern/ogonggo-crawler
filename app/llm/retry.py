"""모델 호출을 다시 보내고, 정해 둔 경우에만 다른 제공자로 넘긴다.

두 가지가 다른 일이라 따로 쓴다.

**다시 보내기는 늘 켜져 있다.** 속도 제한(429)·서버 오류(5xx)·연결 끊김은 잠시 뒤 같은 제공자에
다시 보내면 통하는 일이 많다. 그것으로 공고 하나의 분류를 통째로 잃을 이유가 없다. 기다리는
시간은 점점 늘리고(`RETRY_DELAYS`), 잔액·한도 소진과 키·요청 모양 문제는 다시 보내지 않는다
(`app/llm/base.py` 의 `is_transient`) — 기다려도 같은 답이 온다.

**다른 제공자로 넘기기는 꺼져 있다.** 제공자가 조용히 바뀌면 비용 기록이 거짓이 되고, 크레딧이
떨어진 것을 아무도 모르는 채로 다른 계정에서 돈이 나간다 (`app/llm/providers.py`). 그래서
`Settings.llm_fallback_providers` 에 **기능 이름과 제공자 이름을 적어 둔 기능만** 넘기고, 넘길
때마다 경고 로그를 남긴다. 기록은 거짓이 되지 않는다 — `Usage.provider` 는 답한 제공자가
적는다. 다시 보내도 안 풀린 **일시적 실패일 때만** 넘긴다. 잔액 소진은 넘기지 않고 그대로 올린다.

넘기는 쪽은 스키마를 강제하고 이미지를 받는지를 처음 부를 때가 아니라 **고를 때** 확인한다
(`app/llm/providers.py` 의 `for_feature`). 못 지키는 제공자를 폴백으로 적어 두면 장애가 난
그날에야 알게 되기 때문이다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.config import Settings
from app.llm.base import CallModel, LlmCallError, Provider

logger = logging.getLogger(__name__)

# 첫 호출이 실패한 뒤 기다리는 초. 길이가 곧 재시도 횟수다 (두 번)
RETRY_DELAYS: tuple[float, ...] = (1.0, 4.0)

Sleep = Callable[[float], Awaitable[None]]


def with_retry(
    call_model: CallModel,
    *,
    delays: tuple[float, ...] = RETRY_DELAYS,
    sleep: Sleep = asyncio.sleep,
    label: str = "",
) -> CallModel:
    """`retryable` 인 `LlmCallError` 만 `delays` 만큼 기다리며 다시 보낸다."""

    async def call(client: Any, model: str, prompt: str, attempt: int, kind: str, **kwargs: Any):  # type: ignore[no-untyped-def]
        for waited, delay in enumerate((*delays, None)):
            try:
                return await call_model(client, model, prompt, attempt, kind, **kwargs)
            except LlmCallError as exc:
                if not exc.retryable or delay is None:
                    raise
                logger.warning(
                    "모델 호출을 다시 보낸다 %s model=%s %d/%d회 %.0f초 뒤: %s",
                    label,
                    model,
                    waited + 1,
                    len(delays),
                    delay,
                    exc,
                )
                await sleep(delay)

    return call


def with_fallback(
    call_model: CallModel,
    *,
    feature: str,
    primary_name: str,
    fallback: Provider,
    fallback_model: str,
    settings: Settings,
    delays: tuple[float, ...] = RETRY_DELAYS,
    sleep: Sleep = asyncio.sleep,
) -> CallModel:
    """`call_model` 이 다시 보내도 일시적으로 실패하면 `fallback` 으로 한 번 부른다.

    넘긴 호출의 `Usage.provider` 는 `fallback.name` 이다. 호출하는 쪽이 만든 `client` 는 첫
    제공자 것이라 쓰지 않고, 넘길 때 처음 한 번만 `fallback` 의 것을 만든다.
    """
    retrying_fallback = with_retry(
        fallback.call_model, delays=delays, sleep=sleep, label=f"{feature}(폴백)"
    )
    fallback_client: list[Any] = []

    async def call(client: Any, model: str, prompt: str, attempt: int, kind: str, **kwargs: Any):  # type: ignore[no-untyped-def]
        try:
            return await call_model(client, model, prompt, attempt, kind, **kwargs)
        except LlmCallError as exc:
            if not exc.retryable:
                raise
            try:
                if not fallback_client:
                    fallback_client.append(fallback.build_client(settings))
            except LlmCallError as build_error:
                # 폴백 쪽 키가 없다. 원래 실패가 원인이라 그것을 올리고, 폴백이 막힌 이유만 남긴다
                logger.error(
                    "%s: 폴백 제공자 `%s` 를 쓸 수 없어 넘기지 못했다: %s",
                    feature,
                    fallback.name,
                    build_error,
                )
                raise exc from build_error
            logger.warning(
                "%s: `%s` 가 일시적으로 실패해 `%s`(%s) 로 넘긴다: %s",
                feature,
                primary_name,
                fallback.name,
                fallback_model,
                exc,
            )
            return await retrying_fallback(
                fallback_client[0], fallback_model, prompt, attempt, kind, **kwargs
            )

    return call
