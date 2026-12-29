"""멈춘 수집 목록과 1차 분류 테스트 (`app/self_heal.py`)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import httpx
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


@pytest.fixture
def reports(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """토큰을 채우고 슬랙으로 나갈 글을 모은다."""
    monkeypatch.setattr(
        self_heal, "get_settings", lambda: SimpleNamespace(self_heal_github_token="gh-secret")
    )
    sent: list[str] = []

    async def report(name: str, lines: list[str], *, ok: bool = True) -> None:
        sent.append(" ".join([name, *lines]))

    monkeypatch.setattr(self_heal.work_report, "report", report)
    return sent


async def test_trigger_dispatches_when_a_site_needs_the_agent(
    conn: sqlite3.Connection, reports: list[str]
) -> None:
    add_site(conn, "broken", MISS, MISS)
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    assert await self_heal.trigger(conn, transport=httpx.MockTransport(handle))
    assert str(seen[0].url) == self_heal.DISPATCH_URL
    assert seen[0].headers["authorization"] == "Bearer gh-secret"
    # 이 값이 있어야 워크플로가 SELF_HEAL_ENABLED 스위치를 본다
    assert json.loads(seen[0].content) == {"ref": "main", "inputs": {"source": "server"}}
    assert reports == []


async def test_trigger_stays_quiet_without_targets_or_token(
    conn: sqlite3.Connection, reports: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise AssertionError("부르면 안 된다")

    transport = httpx.MockTransport(handle)
    add_site(conn, "once", MISS)
    assert not await self_heal.trigger(conn, transport=transport)

    add_site(conn, "broken", MISS, MISS)
    monkeypatch.setattr(
        self_heal, "get_settings", lambda: SimpleNamespace(self_heal_github_token="")
    )
    assert not await self_heal.trigger(conn, transport=transport)
    assert reports == []


@pytest.mark.parametrize("status", [401, None])
async def test_trigger_reports_a_failed_call_without_the_token(
    conn: sqlite3.Connection, reports: list[str], status: int | None
) -> None:
    add_site(conn, "broken", MISS, MISS)

    def handle(request: httpx.Request) -> httpx.Response:
        if status is None:
            raise httpx.ConnectError("gh-secret")
        return httpx.Response(status)

    assert not await self_heal.trigger(conn, transport=httpx.MockTransport(handle))
    assert len(reports) == 1
    assert "부르지 못했다" in reports[0]
    assert "gh-secret" not in reports[0]


def test_cli_page_saves_the_list_page_next_to_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(crawlers, "get_crawl_fetcher", stub_fetcher)
    report = tmp_path / "report.json"
    report.write_text(json.dumps([{"workflow_id": 7, "list_url": LIST_URL}]), encoding="utf-8")

    assert cli.main(["failures", "page", "--report", str(report), "--workflow-id", "7"]) == 0
    assert "<" in (tmp_path / "page-7-list.html").read_text(encoding="utf-8")
    assert (tmp_path / "page-7-list.raw.html").exists()
    assert "page-7-list.html" in capsys.readouterr().out


FAKE_AGENT = """#!/bin/bash
# 1 은 고치고 끝낸다. 2 는 고치다가 예산이 끝난다. 3 은 설정만 제안한다
case "$2" in
  *"id 1 하나"*) echo fixed > app/a.py; echo new > app/new.py
             echo "원인 하나" > .self-heal/result-1.md ;;
  *"id 2 하나"*) echo half > app/a.py; echo half > app/half.py; echo "짐작" > .self-heal/result-2.md
             echo '{"subtype":"error_max_budget_usd"}'; exit 1 ;;
  *"id 3 하나"*) echo "주소를 바꾼다" > .self-heal/result-3.md ;;
esac
echo '{"subtype":"success","num_turns":1}'
"""


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq 가 없다")
def test_agent_runner_keeps_finished_sites_and_drops_half_done_code(tmp_path: Path) -> None:
    root = Path(__file__).parent.parent
    repo, tools = tmp_path / "repo", tmp_path / "bin"
    for folder in (repo / "app", repo / "tests", repo / ".self-heal", tools):
        folder.mkdir(parents=True)
    shutil.copytree(root / ".github/self-heal", repo / ".github/self-heal")
    (repo / "app/a.py").write_text("old\n")
    (repo / "tests/t.py").write_text("t\n")
    (repo / ".self-heal/report.json").write_text(
        json.dumps([{"workflow_id": number, "name": f"곳{number}"} for number in (1, 2, 3)])
    )
    for name, body in (("claude", FAKE_AGENT), ("timeout", '#!/bin/bash\nshift\nexec "$@"\n')):
        (tools / name).write_text(body)
        (tools / name).chmod(0o755)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t.test"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "app", "tests", ".github"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-qm", "x"], cwd=repo, check=True)

    ran = subprocess.run(
        ["bash", ".github/self-heal/run.sh"],
        cwd=repo,
        env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "MAX_USD": "1"},
        capture_output=True,
        text=True,
    )

    assert ran.returncode == 0, ran.stderr
    assert (repo / "app/a.py").read_text() == "fixed\n"
    assert (repo / "app/new.py").exists()
    assert not (repo / "app/half.py").exists()
    assert json.loads((repo / ".self-heal/fixed.json").read_text()) == [1]
    result = (repo / ".self-heal/result.md").read_text()
    assert "원인 하나" in result
    assert "짐작" in result and "끝까지 돌지 못했다" in result
    assert "주소를 바꾼다" in result
