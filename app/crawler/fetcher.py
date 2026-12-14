"""공용 fetch 클라이언트. 이 레포에서 밖으로 나가는 요청은 전부 여기를 지난다.

`.claude/rules/crawling.md` 가 정한 것을 그대로 담는다.

- User-Agent 는 설정값 그대로 쓴다. 브라우저 위장은 하지 않는다. 사이트 앞단의 봇 확인에
  막히면 `BotChallengeError` 로 알리고, 그 사이트는 렌더 경로가 브라우저로 연다
  (`app/crawler/playwright.py`)
- 같은 호스트로 가는 요청 사이에 최소 딜레이를 실제로 기다린다
- robots.txt 는 기본으로 보지 않는다 (`Settings.crawl_respect_robots`). 켜면 첫 요청 전에
  robots.txt 를 확인하고, disallow 면 대상 요청을 보내지 않고 실패한다
- transport 실패(타임아웃, 연결 끊김, 5xx)만 백오프 재시도한다. 4xx 는 재시도하지 않는다

호스트별 딜레이는 인스턴스가 하나일 때만 사실이다. 호출부는 `get_fetcher()` 를 쓴다.

리다이렉트는 따라간다. 리다이렉트로 다른 호스트에 도착한 경우의 robots 재확인은 하지 않는다 —
지금 필요한 곳이 없다.
"""

from __future__ import annotations

import asyncio
import codecs
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from app.config import Settings, get_settings

_BACKOFF_BASE_SECONDS = 1.0
_ROBOTS_PATH = "/robots.txt"

# 연락처를 채우지 않았을 때 나가는 이름. 이 값이 보이면 `CRAWL_USER_AGENT` 가 비어 있다
UNSET_USER_AGENT = "ogonggo-ai (contact: unset)"


class FetchError(Exception):
    """fetch 실패의 공통 타입.

    `error_class` 는 `crawl_runs.error_class` 에 그대로 들어간다. 이 모듈에서 나올 수 있는 값은
    `transport` 뿐이다. `selector_miss` 와 `parse` 는 파서가 판정한다.
    """

    error_class: str | None = "transport"


class TransportError(FetchError):
    """타임아웃, 연결 끊김, 5xx. 재시도를 다 쓰고도 실패한 것만 올라온다."""


class ResponseStatusError(FetchError):
    """재시도하지 않는 응답 상태(4xx). 4초 뒤에 다시 물어도 같은 답이 온다."""

    def __init__(self, message: str, status_code: int, url: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        # 어느 주소가 이 답을 줬는가. 목록과 예시 공고 중 어느 쪽이 404 인지 가르는 데 쓴다
        self.url = url


class BotChallengeError(ResponseStatusError):
    """사이트 앞단의 봇 확인(Vercel·Cloudflare 챌린지)이 막았다.

    주소가 틀린 것도, 사이트가 멈춘 것도 아니다. JS 를 돌리는 브라우저만 지나가는 문이라
    정적 요청은 몇 번을 다시 해도 같은 답을 받는다. 클래스101 실측(2026-10-28): 목록과
    robots.txt 가 모두 `429` 에 `x-vercel-mitigated: challenge` 였다.
    """


# 챌린지를 걸었다고 알리는 응답 헤더. 값이 `challenge` 일 때만 본다
_CHALLENGE_HEADERS = ("x-vercel-mitigated", "cf-mitigated")


def is_challenge(headers: Mapping[str, str]) -> bool:
    """봇 확인 화면을 돌려준 응답인가. httpx 와 Playwright 응답 헤더를 둘 다 받는다."""
    return any(
        str(headers.get(name, "")).strip().lower() == "challenge" for name in _CHALLENGE_HEADERS
    )


class RobotsDisallowedError(FetchError):
    """robots.txt 가 막은 경로. 대상 URL 로는 요청이 나가지 않았다."""


@dataclass(frozen=True)
class FetchResult:
    url: str
    status_code: int
    text: str
    # 응답 바이트. 이미지처럼 글자가 아닌 응답을 읽는 자리가 쓴다 (`app/crawler/images.py`)
    content: bytes = b""


class PageSource(Protocol):
    """URL 하나를 HTML 로 바꿔 주는 것. `Fetcher` 와 렌더러가 둘 다 이 모양이다.

    실행 경로가 정적인지 렌더인지는 `crawlers.list_mode` 와 `detail_mode` 가 정하고, 그 뒤로는
    같은 코드가 돈다. 파서와 러너는 어느 쪽이 왔는지 알 필요가 없다.
    """

    async def fetch(self, url: str) -> FetchResult: ...


class FetchPolicy(PageSource, Protocol):
    """정책을 들고 있는 쪽. 렌더 경로가 이것을 받아 같은 robots·딜레이·이름 아래에서 돈다.

    `request()` 도 여기 있다. JSON API 는 본문을 실은 POST 로 물어보는데, 그것도 밖으로 나가는
    요청이라 같은 robots·딜레이·User-Agent 아래에서 돌아야 한다. API 경로가 `httpx` 를 직접
    부르면 이 레포의 어떤 rate limit 도 사실이 아니게 된다 (`.claude/rules/crawling.md`).
    """

    @property
    def user_agent(self) -> str: ...

    def guard(self, url: str) -> AbstractAsyncContextManager[None]: ...

    async def request(
        self,
        url: str,
        *,
        method: str = "GET",
        json_body: Mapping[str, Any] | None = None,
        form_body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> FetchResult: ...


class Fetcher:
    """유일한 외부 요청 경로.

    `clock` 과 `sleep` 은 테스트가 실제로 기다리지 않게 하려고 주입 가능하다. 운영에서는
    `time.monotonic` 과 `asyncio.sleep` 을 쓴다.
    """

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        resolved = settings or get_settings()
        # 빈 값은 설정하지 않은 것으로 본다. compose 는 변수를 넣지 않아도 `""` 를 채워
        # 넘기는데, 그대로 두면 이름 없이 요청이 나간다 — 정직하게 밝히라는 규칙과 정반대다
        # (`.claude/rules/crawling.md`). `app/api/auth.py` 가 비밀번호에 쓴 것과 같은 방식이다
        self._user_agent = resolved.crawl_user_agent.strip() or UNSET_USER_AGENT
        self._delay_seconds = resolved.crawl_delay_seconds
        self._max_retries = resolved.crawl_max_retries
        self._clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(resolved.crawl_timeout_seconds),
            headers={"User-Agent": self._user_agent},
            follow_redirects=True,
        )
        # 인증서를 검사하지 않는 호스트만 이 클라이언트로 간다
        # (`Settings.crawl_tls_unverified_hosts`)
        self._unverified_hosts = _hosts(resolved.crawl_tls_unverified_hosts)
        self._unverified_client = (
            httpx.AsyncClient(
                transport=transport,
                timeout=httpx.Timeout(resolved.crawl_timeout_seconds),
                headers={"User-Agent": self._user_agent},
                follow_redirects=True,
                verify=False,
            )
            if self._unverified_hosts
            else None
        )
        self._last_request_at: dict[str, float] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._robots: dict[str, RobotFileParser | None] = {}
        self._respect_robots = resolved.crawl_respect_robots
        self._robots_ignored = _hosts(resolved.crawl_robots_ignore_hosts)

    async def fetch(self, url: str) -> FetchResult:
        """robots 확인을 통과한 URL 만 가져온다. 실패는 `FetchError` 로 올라온다."""
        return await self.request(url)

    async def request(
        self,
        url: str,
        *,
        method: str = "GET",
        json_body: Mapping[str, Any] | None = None,
        form_body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> FetchResult:
        """메서드와 본문을 정해서 보낸다. `fetch()` 는 이것의 GET 판이다.

        JSON API 를 물어보는 경로가 쓴다. robots 확인, 호스트 잠금, 딜레이, 재시도가 전부
        `fetch()` 와 같은 순서로 돈다 — 여기가 두 번째 요청 경로가 되면 안 된다.

        `json_body` 는 있으면 그대로 JSON 본문으로 나간다. GET 에 본문을 싣는 API 는 아직
        만난 적이 없으므로 보내는 쪽이 POST 를 고른다.

        `form_body` 는 `application/x-www-form-urlencoded` 로 나간다. 삼성과 SK 목록이 폼이
        아니면 답하지 않는다. 둘 중 하나만 준다.

        `headers` 는 사이트가 요구하는 기능성 헤더다. 현대는 `x-hkmc-service` 가 없으면 400 을
        준다. **브라우저 위장에 쓰지 않는다** — User-Agent 는 이 클라이언트가 정하고 여기서
        덮을 수 없다 (`.claude/rules/crawling.md`, `app/selector/api_schema.py`).
        """
        await self._ensure_allowed(url)
        return await self._send(
            url, method=method, json_body=json_body, form_body=form_body, headers=headers
        )

    @property
    def user_agent(self) -> str:
        """렌더 경로가 같은 이름으로 나가기 위해 읽는다. 브라우저 위장은 하지 않는다."""
        return self._user_agent

    @asynccontextmanager
    async def guard(self, url: str) -> AsyncIterator[None]:
        """httpx 로 가져오지 않는 요청에 같은 정책을 씌운다. 렌더 경로가 쓴다.

        `fetch()` 와 순서가 같다 — robots 확인, 호스트 잠금, 딜레이. 잠금은 렌더가 끝날 때까지
        잡고 있는다. 렌더 중에 같은 호스트로 정적 요청이 나가면 딜레이가 사실이 아니게 된다.

        브라우저는 페이지 하나를 그리며 같은 호스트로 여러 요청을 낸다. 그래서 다음 요청까지의
        간격은 렌더가 시작한 시점이 아니라 끝난 시점부터 센다.
        """
        await self._ensure_allowed(url)
        host = urlsplit(url).netloc
        async with self._lock_for(host):
            await self._respect_delay(host)
            try:
                yield
            finally:
                self._last_request_at[host] = self._clock()

    async def aclose(self) -> None:
        await self._client.aclose()
        if self._unverified_client is not None:
            await self._unverified_client.aclose()

    async def _ensure_allowed(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise FetchError(f"가져올 수 없는 URL 이다: {url}")

        if not self._respect_robots:
            # 기본은 robots 를 보지 않는다 (`Settings.crawl_respect_robots`)
            return
        if parts.netloc.lower() in self._robots_ignored:
            # 운영자가 robots 를 보지 않기로 한 호스트다 (`Settings.crawl_robots_ignore_hosts`)
            return
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            # 판정을 얻지 못하면 캐시하지 않는다. robots 를 모르는 채로 대상에 요청하지 않는다.
            self._robots[origin] = await self._load_robots(origin)

        rules = self._robots[origin]
        if rules is not None and not rules.can_fetch(self._user_agent, url):
            raise RobotsDisallowedError(f"robots.txt 가 막은 경로다: {url}")

    async def _load_robots(self, origin: str) -> RobotFileParser | None:
        """robots.txt 를 읽어 파서를 만든다. 4xx(없음·차단)면 규칙 없음으로 본다.

        가져오지 못한 경우(transport 실패)는 `TransportError` 가 그대로 올라간다. 확인하지 못한
        것을 허용으로 바꿔 읽지 않는다.
        """
        try:
            result = await self._send(origin + _ROBOTS_PATH)
        except ResponseStatusError:
            return None

        rules = RobotFileParser()
        rules.parse(result.text.splitlines())
        return rules

    async def _send(
        self,
        url: str,
        *,
        method: str = "GET",
        json_body: Mapping[str, Any] | None = None,
        form_body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> FetchResult:
        host = urlsplit(url).netloc
        last_error: FetchError | None = None
        # 클라이언트가 들고 있는 User-Agent 위에 얹는다. 같은 이름의 헤더는 설정에서 막혀 있어
        # 여기까지 오지 않는다
        extra = dict(headers) if headers else None
        client = (
            self._unverified_client
            if self._unverified_client is not None and host.lower() in self._unverified_hosts
            else self._client
        )

        async with self._lock_for(host):
            for attempt in range(self._max_retries + 1):
                if attempt:
                    await self._sleep(_BACKOFF_BASE_SECONDS * 2 ** (attempt - 1))
                await self._respect_delay(host)

                try:
                    response = await client.request(
                        method,
                        url,
                        json=None if json_body is None else dict(json_body),
                        data=None if form_body is None else dict(form_body),
                        headers=extra,
                    )
                except httpx.TransportError as exc:
                    last_error = TransportError(f"전송 실패({type(exc).__name__}): {url}")
                    continue

                if response.status_code < 400:
                    return FetchResult(
                        url=str(response.url),
                        status_code=response.status_code,
                        text=_decoded(response),
                        content=response.content,
                    )
                if is_challenge(response.headers):
                    raise BotChallengeError(
                        f"봇 확인에 막힘 {response.status_code}: {url}", response.status_code, url
                    )
                if response.status_code < 500:
                    raise ResponseStatusError(
                        f"응답 {response.status_code}: {url}", response.status_code, url
                    )
                last_error = TransportError(f"서버 오류 {response.status_code}: {url}")

        assert last_error is not None  # 루프는 최소 한 번 돈다
        raise last_error

    async def _respect_delay(self, host: str) -> None:
        """같은 호스트로 가는 직전 요청과의 간격을 `CRAWL_DELAY_SECONDS` 이상으로 만든다."""
        now = self._clock()
        last = self._last_request_at.get(host)
        if last is not None:
            remaining = self._delay_seconds - (now - last)
            if remaining > 0:
                await self._sleep(remaining)
                now = self._clock()
        self._last_request_at[host] = now

    def _lock_for(self, host: str) -> asyncio.Lock:
        """호스트당 잠금 하나. 동시 실행이 같은 호스트의 딜레이를 건너뛰지 못하게 한다."""
        lock = self._host_locks.get(host)
        if lock is None:
            lock = asyncio.Lock()
            self._host_locks[host] = lock
        return lock


def _hosts(value: str) -> frozenset[str]:
    """쉼표로 이은 호스트 설정을 소문자 집합으로."""
    return frozenset(host.strip().lower() for host in value.split(",") if host.strip())


_fetcher: Fetcher | None = None


def get_fetcher() -> Fetcher:
    """공용 인스턴스. 호스트별 딜레이는 모두가 이것을 공유할 때만 지켜진다."""
    global _fetcher
    if _fetcher is None:
        _fetcher = Fetcher()
    return _fetcher


async def close_fetcher() -> None:
    """앱 종료 시 공용 인스턴스를 닫는다."""
    global _fetcher
    if _fetcher is not None:
        await _fetcher.aclose()
        _fetcher = None


# 문서 앞부분의 `<meta charset>` 또는 `<meta http-equiv="Content-Type" content="...charset=...">`
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""", re.IGNORECASE)
# 문자셋 선언을 찾을 앞부분의 길이. 선언은 `<head>` 첫머리에 있다
_SNIFF_BYTES = 4096


def _decoded(response: httpx.Response) -> str:
    """응답 본문을 글자로. 헤더에 문자셋이 없으면 문서의 `<meta>` 선언을 따른다.

    httpx 는 헤더에 문자셋이 없으면 UTF-8 로 읽는다. 카페스 실측(2026-09-22): 헤더는
    `text/html` 뿐이고 `<meta>` 에 `euc-kr` 이 있었다. UTF-8 로 읽어 제목이 전부 깨졌다.
    """
    if response.charset_encoding:
        return response.text
    found = _META_CHARSET.search(response.content[:_SNIFF_BYTES])
    if found is None:
        return response.text
    name = found.group(1).decode("ascii", "ignore")
    try:
        codecs.lookup(name)
    except LookupError:
        return response.text
    # EUC-KR 로 선언하고 확장 한글(CP949)을 쓰는 사이트가 흔하다. CP949 가 EUC-KR 을 포함한다
    if name.lower().replace("_", "-") in ("euc-kr", "ks-c-5601-1987", "ksc5601"):
        name = "cp949"
    return response.content.decode(name, errors="replace")
