"""멈춘 수집을 코딩 에이전트에게 넘기기 위한 실패 목록과 재현.

셀렉터 자동 수리(`app/api/auto_repair.py`)로 풀리지 않는 실패는 운영자가 목록을 만들어 에이전트에게
넘겨 왔다. 여기가 그 목록을 만들고(`report`), 에이전트가 고친 것이 실제로 도는지 확인하는
길(`reproduce`)이다. 부르는 쪽은 `.github/workflows/self-heal.yml` 이다.

그 워크플로는 매일 수집이 끝나면 서버가 부른다(`trigger`). GitHub 예약으로 돌리면 몇 시간씩 밀려
서버가 꺼진 뒤에 돌았다 (2026-12, 13:05 예약이 18:54~21:53 에 실행).

**HTTP 로 내보내지 않는다.** 운영 서버는 평문 HTTP 라 토큰을 실으면 그대로 보인다. 워크플로가
SSH 로 들어가 CLI(`app/cli.py`)를 부른다.

## 1차 분류는 모델 없이 규칙으로 한다

| 갈래 | 조건 | 뜻 |
|---|---|---|
| `human` | 봇 확인·robots·401·403·429, 또는 접속 실패가 이어짐 | 코드로 풀 일이 아니다 |
| `retry` | 접속 실패·시간 초과, 또는 실패가 아직 한 번 | 다음 수집을 기다린다 |
| `agent` | 그 밖에 두 번 이상 이어진 실패 | 에이전트가 고친다 |

한 번짜리를 넘기지 않는 것은 셀렉터 자동 수리가 먼저 볼 기회를 주기 위해서다.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from app import db
from app.api import crawlers
from app.config import get_settings
from app.crawler.failures import SUCCESS
from app.crawler.playwright import open_source
from app.crawler.runner import consecutive_failures
from app.notify import work_report
from app.selector.cleaner import clean_html

logger = logging.getLogger(__name__)

AGENT = "agent"
RETRY = "retry"
HUMAN = "human"

# 이만큼 이어져야 에이전트에게 넘긴다
AGENT_STREAK = 2
# 접속 실패가 이만큼 이어지면 사이트가 사라졌거나 막은 것으로 보고 사람에게 넘긴다
GONE_STREAK = 3
STREAK_LOOKBACK = 30
SAMPLE_LIMIT = 3

DISPATCH_URL = (
    "https://api.github.com/repos/Let-s-intern/ogonggo-crawler"
    "/actions/workflows/self-heal.yml/dispatches"
)
DISPATCH_TIMEOUT_SECONDS = 15.0

_BLOCKED = re.compile(r"봇 확인|robots\.txt|(?<![\w/.=-])(?:401|403|429)(?![\w/.-])")

# 재현에 필요한 크롤러 설정. 임시 DB 에 그대로 옮겨 담는다
CRAWLER_COLUMNS: tuple[str, ...] = (
    "name",
    "list_url",
    "detail_url",
    "selectors_json",
    "list_mode",
    "detail_mode",
    "api_config_json",
    "default_company",
    "has_affiliates",
)


def triage(status: str, error_class: str | None, message: str, streak: int) -> str:
    """실패 하나를 갈래로. `status` 는 마지막 실행의 종료 상태다."""
    if _BLOCKED.search(message):
        return HUMAN
    if status == "timeout" or error_class == "transport":
        return HUMAN if streak >= GONE_STREAK else RETRY
    return AGENT if streak >= AGENT_STREAK else RETRY


def report(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """마지막 수집이 실패한 사이트. 이어진 실패가 긴 것부터다.

    지운 사이트와 직접 등록(`manual`)은 뺀다. 자동 중지로 멈춘 사이트는 마지막 실행이 실패라
    여기 들어온다 — 그것이 가장 고쳐야 할 것이다. 원문 다시 수집(`recollect`)은 보지 않는다.
    """
    columns = ", ".join(f"c.{name}" for name in CRAWLER_COLUMNS if name != "name")
    rows = conn.execute(
        f"""
        SELECT w.id AS workflow_id, w.name AS name, w.status AS workflow_status,
               c.id AS crawler_id, {columns},
               r.id AS run_id, r.status AS run_status, r.error_class, r.error_message,
               r.started_at AS failed_at
          FROM workflows w
          JOIN crawlers c ON c.id = w.crawler_id
          JOIN crawl_runs r ON r.id = (
                SELECT max(id) FROM crawl_runs
                 WHERE workflow_id = w.id AND status IS NOT NULL
                   AND (trigger IS NULL OR trigger <> 'recollect'))
         WHERE w.kind = 'crawl' AND w.deleted_at IS NULL AND r.status <> ?
        """,
        (SUCCESS,),
    ).fetchall()

    items = []
    for row in rows:
        item = dict(row)
        workflow_id = int(item["workflow_id"])
        message = str(item["error_message"] or "")
        streak = consecutive_failures(conn, workflow_id, STREAK_LOOKBACK)
        samples = _samples(conn, int(item.pop("run_id")))
        item["streak"] = streak
        item["samples"] = samples
        item["last_success_at"] = _last_success(conn, workflow_id)
        item["auto_repair"] = _last_repair(conn, int(item["crawler_id"]))
        item["bucket"] = triage(
            str(item["run_status"]),
            item["error_class"],
            " ".join([message, *(sample["message"] for sample in samples)]),
            streak,
        )
        items.append(item)
    return sorted(items, key=lambda item: (-item["streak"], item["workflow_id"]))


async def trigger(
    conn: sqlite3.Connection, *, transport: httpx.AsyncBaseTransport | None = None
) -> bool:
    """에이전트가 고칠 사이트가 있으면 자가 복구 워크플로를 부른다. 불렀으면 True.

    예외를 올리지 않는다 — 부르는 자리가 매일 수집의 끝이라 뒤에 남은 분류를 막으면 안 된다.
    못 부르면 슬랙으로 알린다. 토큰이 만료된 채 조용히 멈추지 않게 하기 위해서다.
    """
    try:
        token = get_settings().self_heal_github_token.strip()
        if not token:
            logger.info("자가 복구: SELF_HEAL_GITHUB_TOKEN 이 비어 있어 부르지 않는다")
            return False
        targets = sum(item["bucket"] == AGENT for item in report(conn))
        if not targets:
            logger.info("자가 복구: 에이전트에게 넘길 사이트가 없다")
            return False
        async with httpx.AsyncClient(
            timeout=DISPATCH_TIMEOUT_SECONDS, transport=transport
        ) as client:
            response = await client.post(
                DISPATCH_URL,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
                json={"ref": "main", "inputs": {"source": "server"}},
            )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        reason = f"GitHub 이 {exc.response.status_code} 로 거절했다"
    except Exception as exc:
        # 예외 문구에 토큰이 섞일 수 있어 종류만 남긴다
        reason = f"{type(exc).__name__}"
    else:
        logger.info("자가 복구: 워크플로를 불렀다. 대상 %d곳", targets)
        return True
    logger.warning("자가 복구를 부르지 못했다: %s", reason)
    await work_report.report("자가 복구 호출", [f"부르지 못했다: {reason}"], ok=False)
    return False


def _samples(conn: sqlite3.Connection, run_id: int) -> list[dict[str, str]]:
    rows = conn.execute(
        "SELECT title, source_url, message FROM crawl_run_failures WHERE run_id = ?"
        " ORDER BY id LIMIT ?",
        (run_id, SAMPLE_LIMIT),
    ).fetchall()
    return [dict(row) for row in rows]


def _last_success(conn: sqlite3.Connection, workflow_id: int) -> str | None:
    row = conn.execute(
        "SELECT max(started_at) FROM crawl_runs WHERE workflow_id = ? AND status = ?",
        (workflow_id, SUCCESS),
    ).fetchone()
    return None if row[0] is None else str(row[0])


def _last_repair(conn: sqlite3.Connection, crawler_id: int) -> dict[str, str] | None:
    row = conn.execute(
        "SELECT outcome, message, created_at FROM selector_auto_repairs WHERE crawler_id = ?"
        " ORDER BY id DESC LIMIT 1",
        (crawler_id,),
    ).fetchone()
    return None if row is None else dict(row)


async def save_page(url: str, render_mode: str, folder: Path, name: str) -> list[Path]:
    """페이지 하나를 받아 원본과 정제본을 파일로 남긴다. 에이전트가 셀렉터를 고를 때 읽는다.

    정제본은 셀렉터를 만드는 AI 가 보는 것과 같다. 목록이 스크립트 안의 JSON 이면 정제본에는 없고
    원본에만 있다.
    """
    async with open_source(render_mode, crawlers.get_crawl_fetcher()) as source:
        html = (await source.fetch(url)).text
    raw, cleaned = folder / f"{name}.raw.html", folder / f"{name}.html"
    raw.write_text(html, encoding="utf-8")
    cleaned.write_text(clean_html(html).html, encoding="utf-8")
    return [cleaned, raw]


async def reproduce(
    item: dict[str, Any], database_path: str, *, selectors_json: str = "", limit: int = 3
) -> tuple[bool, str]:
    """실패 목록의 한 사이트를 빈 DB 에 옮겨 시험 수집한다. (통과 여부, 사람이 읽을 결과).

    지금 체크아웃된 코드로 돈다. 운영 DB 는 건드리지 않는다. `selectors_json` 을 주면 저장된
    셀렉터 대신 그것으로 돈다 — 코드가 아니라 설정이 원인인지 볼 때 쓴다.
    """
    conn = db.connect(database_path)
    try:
        db.migrate_up(conn)
        values = [item.get(name) for name in CRAWLER_COLUMNS]
        if selectors_json:
            values[CRAWLER_COLUMNS.index("selectors_json")] = selectors_json
        cursor = conn.execute(
            f"INSERT INTO crawlers ({', '.join(CRAWLER_COLUMNS)})"
            f" VALUES ({', '.join('?' * len(CRAWLER_COLUMNS))})",
            values,
        )
        assert cursor.lastrowid is not None
        test = await crawlers.test_run(
            cursor.lastrowid, conn, crawlers.get_crawl_fetcher(), limit, ""
        )
    finally:
        conn.close()
    passed = test.status == SUCCESS and test.success_count > 0
    detail = f"status={test.status} 가져온 공고 {test.success_count}건"
    if test.error_message:
        detail += f" 사유: {test.error_message}"
    return passed, detail
