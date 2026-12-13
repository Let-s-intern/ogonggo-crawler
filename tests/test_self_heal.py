"""멈춘 수집 목록과 1차 분류 테스트 (`app/self_heal.py`)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from app import cli, db, self_heal
from app.api import crawlers
from tests.test_api_test_run import LIST_URL, SELECTORS, stub_fetcher


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = db.connect(tmp_path / "jobs.db")
    db.migrate_up(connection)
    yield connection
    connection.close()


def add_site(conn: sqlite3.Connection, name: str, *runs: tuple[str, str | None, str]) -> int:
    """사이트 하나와 실행 기록. `runs` 는 오래된 것부터 (status, error_class, message)."""
    crawler_id = conn.execute(
        "INSERT INTO crawlers (name, list_url) VALUES (?, ?)", (name, f"https://{name}.test/jobs")
    ).lastrowid
    workflow_id = conn.execute(
        "INSERT INTO workflows (crawler_id, name) VALUES (?, ?)", (crawler_id, name)
    ).lastrowid
    for status, error_class, message in runs:
        conn.execute(
            "INSERT INTO crawl_runs (workflow_id, status, error_class, error_message)"
            " VALUES (?, ?, ?, ?)",
            (workflow_id, status, error_class, message),
        )
    assert workflow_id is not None
    return workflow_id


OK = ("success", None, "")
MISS = ("failed", "selector_miss", "item 0개")


@pytest.mark.parametrize(
    ("status", "error_class", "message", "streak", "expected"),
    [
        ("failed", "selector_miss", "item 0개", 2, "agent"),
        ("failed", "selector_miss", "item 0개", 1, "retry"),
        ("failed", None, "KeyError", 4, "agent"),
        ("failed", "transport", "연결 끊김", 1, "retry"),
        ("timeout", None, "시간 초과", 3, "human"),
        ("failed", "parse", "봇 확인에 막힘 403: https://a.test", 2, "human"),
        ("failed", None, "robots.txt 가 막은 경로다: https://a.test", 5, "human"),
        ("failed", None, "응답 401", 2, "human"),
        # 주소 속 숫자는 상태 코드가 아니다
        ("failed", "parse", "https://a.test/jobs/403 에서 제목을 못 읽었다", 2, "agent"),
    ],
)
def test_triage(
    status: str, error_class: str | None, message: str, streak: int, expected: str
) -> None:
    assert self_heal.triage(status, error_class, message, streak) == expected


def test_report_lists_only_sites_whose_last_run_failed(conn: sqlite3.Connection) -> None:
    broken = add_site(conn, "broken", OK, MISS, MISS)
    add_site(conn, "recovered", MISS, OK)
    add_site(conn, "never-ran")
    worse = add_site(conn, "worse", MISS, MISS, MISS)

    items = self_heal.report(conn)

    assert [item["workflow_id"] for item in items] == [worse, broken]
    assert items[1]["streak"] == 2
    assert items[1]["bucket"] == "agent"
    assert items[1]["last_success_at"]
    assert items[1]["list_url"] == "https://broken.test/jobs"


def test_report_skips_deleted_sites(conn: sqlite3.Connection) -> None:
    gone = add_site(conn, "gone", MISS, MISS)
    conn.execute("UPDATE workflows SET deleted_at = datetime('now') WHERE id = ?", (gone,))
    assert self_heal.report(conn) == []


def test_cli_report_filters_and_limits(
    conn: sqlite3.Connection, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_site(conn, "once", MISS)
    add_site(conn, "a", MISS, MISS)
    add_site(conn, "b", MISS, MISS)

    database = str(tmp_path / "jobs.db")
    args = ["--database", database, "failures", "report", "--bucket", "agent", "--limit", "1"]

    assert cli.main(args) == 0
    assert [item["name"] for item in json.loads(capsys.readouterr().out)] == ["a"]


def test_cli_try_rejects_an_unknown_workflow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "report.json"
    report.write_text("[]", encoding="utf-8")
    assert cli.main(["failures", "try", "--report", str(report), "--workflow-id", "7"]) == 2
    assert "없다" in capsys.readouterr().out


async def test_reproduce_runs_the_saved_selectors_in_an_empty_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(crawlers, "get_crawl_fetcher", stub_fetcher)
    item = {
        "name": "python.org",
        "list_url": LIST_URL,
        "selectors_json": json.dumps(SELECTORS),
        "list_mode": "static",
        "detail_mode": "static",
        "has_affiliates": 0,
    }

    passed, detail = await self_heal.reproduce(item, str(tmp_path / "try.db"))
    assert passed, detail

    broken = json.dumps({**SELECTORS, "list": {**SELECTORS["list"], "item": "div.nothing"}})
    passed, detail = await self_heal.reproduce(
        item, str(tmp_path / "try2.db"), selectors_json=broken
    )
    assert not passed, detail
