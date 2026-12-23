"""공고 목록에서 고치기·오공고로 보내기·AI 로 다시 채우기 (2026-09-17, LC-3344).

오공고를 실제로 부르지 않는다. `httpx.MockTransport` 가 오공고 관리자 API 인 척 답한다. AI 도
부르지 않는다 — 키가 없는 상태에서 실패 사유가 패널에 적히는지만 본다.

| 확인 | 깨지면 |
|---|---|
| 고친 칸만 사람 보정으로 남고 다시 정규화된다 | 누르지 않은 칸까지 굳거나 고친 값이 안 보인다 |
| 고친 칸은 출처가 `직접 수정` 이다 | AI 값과 사람 값을 가를 수 없다 |
| 목록 밖 값은 받지 않는다 | 오공고가 거절할 값이 보정으로 굳는다 |
| 패널의 보내기와 표의 골라 보내기가 오공고에 등록한다 | 실패한 공고를 손으로 보낼 길이 없다 |
| 이미 보낸 공고는 오공고 id 로 교체한다 | 다시 수집한 값이 오공고에 가지 않는다 |
| AI 로 다시 채우지 못하면 사유를 적는다 | 눌러도 아무 일이 없는 것처럼 보인다 |
| 다시 채우는 동안 대기 문구를 띄우고, 끝나면 바뀐 칸을 적는다 | 되고 있는지 모른다 |
| 조건 전체를 한꺼번에 보낸다 | 오늘 들어온 공고를 한 페이지씩 골라 보내야 한다 |
| 조건 전체는 보기(`view`)까지 지킨다 | 오늘 들어옴에서 고른 전체가 모든 공고가 된다 |
| 확인 필요 전체를 AI 로 다시 채우고 행마다 대기·채우는 중·끝을 보인다 | 되고 있는지 모른다 |
"""

from __future__ import annotations

import json
import pathlib
import sqlite3
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import MultiDict

from app import db
from app.api import crawlers as crawlers_api
from app.api import review_actions
from app.api.review_filter import form_raw_ids
from app.api.rules import get_connect_factory
from app.classify import refill
from app.classify.batch import ClassifyRun, get_classify_run
from app.config import Settings
from app.deliver import spring
from app.deliver.settings import DeliverConfig, write_config
from app.main import app

KEY = "test-internal-key"


@pytest.fixture
def conn(tmp_path: pathlib.Path) -> Iterator[sqlite3.Connection]:
    connection = db.connect(tmp_path / "jobs.db")
    db.migrate_up(connection)
    connection.execute(
        "INSERT INTO crawlers (id, name, list_url, default_company)"
        " VALUES (1, '예시', 'https://x', '예시그룹')"
    )
    connection.execute("INSERT INTO workflows (id, crawler_id, name) VALUES (1, 1, '예시')")
    write_config(connection, DeliverConfig(url="https://ogonggo.test/", enabled=False))
    for seq, title in ((1, "백엔드 개발자"), (2, "보낸 공고")):
        source_url = f"https://x/{seq}"
        raw = {"title": title, "company_name": "예시전자", "body": "주요 업무\n서버 개발"}
        connection.execute(
            "INSERT INTO raw_jobs (id, workflow_id, source_url, raw_data_json, content_hash)"
            " VALUES (?, 1, ?, ?, ?)",
            (seq, source_url, json.dumps(raw, ensure_ascii=False), f"hash-{seq}"),
        )
        connection.execute(
            """
            INSERT INTO normalized_jobs (id, raw_job_id, source_url, company_name,
                                         parent_company_name, title, body, employment_type,
                                         experience_type, education_level, recruitment_type,
                                         recruitment_end_at)
            VALUES (?, ?, ?, '예시전자', '예시그룹', ?, '주요 업무 서버 개발', 'FULL_TIME',
                    'EXPERIENCED', 'BACHELOR', 'PERIOD', '2099-12-31 23:59:59')
            """,
            (seq, seq, source_url, title),
        )
        # 다시 정규화하면 판정 칸은 분류 결과에서 온다. 분류 행이 없으면 그 칸이 비어 보낼 수 없다
        connection.execute(
            "INSERT INTO job_classifications (raw_job_id, model, employment_type,"
            " experience_type, education_level) VALUES (?, 'test', 'FULL_TIME', 'EXPERIENCED',"
            " 'BACHELOR')",
            (seq,),
        )
    connection.execute(
        "INSERT INTO spring_deliveries (source_url, spring_job_id, status, sent_at)"
        " VALUES ('https://x/2', 7, 'sent', datetime('now'))"
    )
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def client(
    tmp_path: pathlib.Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    def request_connection() -> Iterator[sqlite3.Connection]:
        connection = db.connect(tmp_path / "jobs.db")
        try:
            yield connection
        finally:
            connection.close()

    monkeypatch.setattr(spring, "get_settings", lambda: Settings(ogonggo_internal_api_key=KEY))
    app.dependency_overrides[crawlers_api.get_connection] = request_connection
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def oggonggo(monkeypatch: pytest.MonkeyPatch, status: int = 201) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "PUT":
            return httpx.Response(status if status != 201 else 200, json={"data": None})
        if status == 201:
            return httpx.Response(201, json={"data": {"jobId": 42}})
        return httpx.Response(status, json={"message": "모집 마감일이 지났습니다"})

    monkeypatch.setattr(spring, "transport", httpx.MockTransport(handle))
    return seen


def overrides(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        str(row["field_name"]): str(row["value"])
        for row in conn.execute("SELECT field_name, value FROM job_field_overrides")
    }


def test_고치기_모드는_칸을_입력으로_바꾼다(client: TestClient) -> None:
    html = client.get("/ui/review/jobs/1/edit").text

    assert 'name="region"' in html
    assert '<select name="employment_type"' in html
    assert "저장하고 오공고로 보내기" in html
    # 모회사는 크롤러 설정에서 오는 값이라 여기서 고치지 않는다
    assert 'name="parent_company_name"' not in html


def test_고친_칸만_사람_보정으로_남고_다시_정규화된다(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    html = client.post(
        "/ui/review/jobs/1/edit",
        data={
            "title": "백엔드 개발자",  # 그대로
            "region": "SEOUL",
            "employment_type": "CONTRACT",
            "responsibilities": "결제 서버를 만든다",
        },
    ).text

    assert overrides(conn) == {
        "region": "SEOUL",
        "employment_type": "CONTRACT",
        "responsibilities": "결제 서버를 만든다",
    }
    row = conn.execute(
        "SELECT region, employment_type FROM normalized_jobs WHERE id = 1"
    ).fetchone()
    assert (row["region"], row["employment_type"]) == ("SEOUL", "CONTRACT")
    assert "3칸을 고쳤다" in html
    assert "직접 수정" in html


def test_목록_밖_값은_받지_않는다(client: TestClient, conn: sqlite3.Connection) -> None:
    html = client.post("/ui/review/jobs/1/edit", data={"employment_type": "WHATEVER"}).text

    assert "목록 밖 값" in html
    assert overrides(conn) == {}


def test_저장하고_보내기는_고친_뒤_오공고에_등록한다(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = oggonggo(monkeypatch)

    html = client.post("/ui/review/jobs/1/edit", data={"region": "GYEONGGI", "send": "1"}).text

    assert len(seen) == 1
    assert json.loads(seen[0].content)["region"] == "GYEONGGI"
    assert "오공고로 보냈다" in html
    status = conn.execute("SELECT status FROM spring_deliveries WHERE source_url = 'https://x/1'")
    assert status.fetchone()["status"] == "sent"


def test_패널의_보내기는_꺼져_있어도_보내고_거절_사유를_적는다(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    oggonggo(monkeypatch, status=400)

    html = client.post("/ui/review/jobs/1/send").text

    assert "오공고가 거절했다" in html
    assert "모집 마감일이 지났습니다" in html
    assert "오공고가 거절했어요" in html  # 패널 위 실패 상자


def test_이미_보낸_공고는_오공고_id_로_교체한다(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-10-02 결정. 다시 수집·분류한 값을 오공고에 반영한다. 태그는 교체가 받지 않는다."""
    seen = oggonggo(monkeypatch)
    panel = client.get("/ui/review/jobs/2/panel").text
    assert "오공고 값 바꾸기" in panel

    html = client.post("/ui/review/jobs/2/send").text

    assert [(request.method, request.url.path) for request in seen] == [
        ("PUT", "/api/v1/internal/jobs/7")
    ]
    assert "tags" not in json.loads(seen[0].content)
    assert "지금 값으로 바꿨다" in html
    row = conn.execute(
        "SELECT status, spring_job_id FROM spring_deliveries WHERE source_url = ?", ("https://x/2",)
    ).fetchone()
    assert (row["status"], row["spring_job_id"]) == ("sent", 7)


def test_중복_원문을_건너뛴_결과를_패널과_일괄_전송_화면에_표시한다(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn.execute("UPDATE normalized_jobs SET source_url = 'https://www.x/2' WHERE id = 1")
    seen = oggonggo(monkeypatch)

    panel = client.post("/ui/review/jobs/1/send")
    batch = client.post("/ui/review/send", data={"raw_job_id": ["1", "2"]})

    assert "같은 원문 공고를 이미 보내서 건너뛰었다" in panel.text
    assert "1건 중복으로 건너뜀" in batch.text
    assert [(request.method, request.url.path) for request in seen] == [
        ("PUT", "/api/v1/internal/jobs/7")
    ]


def test_크롤러가_모르는_오공고_공고는_원문_주소로_찾아_교체한다(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(409, json={"message": "이미 있다"})
        if request.method == "GET":
            return httpx.Response(200, json={"data": {"jobId": 99}})
        return httpx.Response(200, json={"data": None})

    monkeypatch.setattr(spring, "transport", httpx.MockTransport(handle))

    html = client.post("/ui/review/jobs/1/send").text

    assert [request.method for request in seen] == ["POST", "GET", "PUT"]
    assert seen[-1].url.path == "/api/v1/internal/jobs/99"
    assert "지금 값으로 바꿨다" in html


def test_표에서_고른_공고를_한꺼번에_보낸다(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = oggonggo(monkeypatch)

    response = client.post("/ui/review/send", data={"raw_job_id": ["1", "2"]})

    assert [request.method for request in seen] == ["POST", "PUT"]
    assert "1건 새로 보냄" in response.text
    assert "1건 오공고 값 바꿈" in response.text
    assert response.headers["HX-Trigger"] == "jobs-deleted"


def test_주소가_없으면_보내지_않고_사유를_적는다(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = oggonggo(monkeypatch)
    write_config(conn, DeliverConfig(url="", enabled=False))

    html = client.post("/ui/review/jobs/1/send").text

    assert seen == []
    assert "오공고 주소가 비어 있다" in html


def test_AI로_다시_채우지_못하면_사유를_적는다(client: TestClient) -> None:
    """테스트 환경에는 AI 키가 없다. 호출 전에 실패하고, 그 사유가 패널에 남는다."""
    html = client.post("/ui/review/jobs/1/reclassify").text

    assert "AI로 다시 채우지 못했어요" in html


def test_AI로_다시_채우기는_도는_동안_단추를_막고_끝나면_바뀐_칸을_적는다(
    client: TestClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = client.get("/ui/review/jobs/1/panel").text
    assert 'hx-indicator="#job-reclassify-wait"' in panel
    assert 'hx-disabled-elt="#job-actions button"' in panel
    assert "AI가 공고를 다시 읽고 있어요" in panel

    async def fake_classify(
        conn: sqlite3.Connection, ids: list[int], progress: Any, **_: Any
    ) -> Any:
        conn.execute("UPDATE normalized_jobs SET company_name = '에이피알' WHERE id = 1")
        progress.processed = 1
        return progress

    monkeypatch.setattr(review_actions, "classify_ids", fake_classify)

    html = client.post("/ui/review/jobs/1/reclassify").text

    assert "AI로 다시 채웠어요. 바뀐 칸: 회사" in html


def test_조건_전체를_한꺼번에_보낸다(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = oggonggo(monkeypatch)

    response = client.post("/ui/review/send", data={"all_filtered": "1", "view": "all"})

    assert len(seen) == 2
    assert "고른 공고 2건 중" in response.text
    assert "1건 오공고 값 바꿈" in response.text


def test_조건_전체는_보기까지_지킨다(conn: sqlite3.Connection) -> None:
    """2026-09-30 전에는 폼이 `view` 를 싣지 않아 보기와 상관없이 전체가 걸렸다."""
    form = MultiDict({"all_filtered": "1", "view": "sent"})

    assert form_raw_ids(conn, form) == [2]
    assert form_raw_ids(
        conn, MultiDict([("raw_job_id", "2"), ("raw_job_id", "1"), ("raw_job_id", "2")])
    ) == [1, 2]


def test_확인_필요_보기에만_전체_다시_채우기_단추가_있다(client: TestClient) -> None:
    assert "전체 AI로 다시 채우기" in client.get("/ui/review?view=check").text
    assert "전체 AI로 다시 채우기" not in client.get("/ui/review?view=all").text


def test_전체_다시_채우기는_행마다_대기_채우는_중_끝을_보인다(
    client: TestClient, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = refill.RefillBoard()
    monkeypatch.setattr(refill, "_board", board)
    app.dependency_overrides[get_classify_run] = ClassifyRun
    app.dependency_overrides[get_connect_factory] = lambda: lambda: db.connect(tmp_path / "jobs.db")
    during: list[str] = []

    async def fake_classify(
        conn: sqlite3.Connection, ids: list[int], progress: Any, on_job: Any = None
    ) -> Any:
        on_job(ids[0], "running")
        # 첫 건이 도는 동안 둘째 건은 아직 시작 전이다
        during.append(client.get(f"/ui/review/refill/{ids[1]}").text)
        during.append(client.get(f"/ui/review/refill/{ids[0]}").text)
        on_job(ids[0], "done")
        on_job(ids[1], "running")
        return progress

    monkeypatch.setattr(refill, "classify_ids", fake_classify)

    response = client.post("/ui/review/reclassify", data={"all_filtered": "1", "view": "all"})
    assert board.wait(5)

    assert "2건</span>을 AI로 다시 채우기 시작했다" in response.text
    assert response.headers["HX-Trigger"] == "jobs-deleted"
    assert "AI 대기" in during[0] and 'hx-trigger="every 3s"' in during[0]
    assert "AI 채우는 중" in during[1]
    done = client.get("/ui/review/refill/1").text
    assert "AI 다시 채움" in done and "hx-trigger" not in done
    # 끝나지 못한 건은 대기로 남기지 않고 실패로 적는다
    assert "AI 채우기 실패" in client.get("/ui/review/refill/2").text
    assert "AI 다시 채움" in client.get("/ui/review?view=all").text


def test_분류가_돌고_있으면_전체_다시_채우기를_시작하지_않는다(
    client: TestClient, tmp_path: pathlib.Path
) -> None:
    run = ClassifyRun()
    run.claim()
    app.dependency_overrides[get_classify_run] = lambda: run
    app.dependency_overrides[get_connect_factory] = lambda: lambda: db.connect(tmp_path / "jobs.db")

    html = client.post("/ui/review/reclassify", data={"all_filtered": "1"}).text

    assert "시작하지 못했다" in html


def _suggest_end(conn: sqlite3.Connection, value: str) -> None:
    conn.execute(
        "INSERT INTO job_field_suggestions (raw_job_id, part, field_name, value)"
        " VALUES (1, 1, 'recruitment_end_at', ?)",
        (value,),
    )


def test_AI_마감일이_저장된_마감일과_다른_날이면_확인_필요에_띄운다(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    """2026-10-02 결정. 저장된 마감일은 2099-12-31 이다."""
    _suggest_end(conn, "2026.10.15 오후 11:59")

    html = client.get("/ui/review?view=check").text

    assert "AI가 읽은 마감일과 다름" in html
    assert "백엔드 개발자" in html


@pytest.mark.parametrize("value", ["2099.12.31 오후 11:59", "마감일까지 접수"])
def test_같은_날이거나_날짜가_아닌_제안은_띄우지_않는다(
    client: TestClient, conn: sqlite3.Connection, value: str
) -> None:
    _suggest_end(conn, value)

    assert "AI가 읽은 마감일과 다름" not in client.get("/ui/review?view=all").text


def test_사람이_마감일을_고쳤으면_띄우지_않는다(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    _suggest_end(conn, "2026.10.15")
    conn.execute(
        "INSERT INTO job_field_overrides (raw_job_id, part, field_name, value)"
        " VALUES (1, 1, 'recruitment_end_at', '2099-12-31')"
    )

    assert "AI가 읽은 마감일과 다름" not in client.get("/ui/review?view=all").text


def test_어느_보기에서나_고른_공고_다시_채우기_단추가_있다(client: TestClient) -> None:
    for view in ("all", "sent", "today"):
        html = client.get(f"/ui/review?view={view}").text
        assert 'id="review-refill-open"' in html
        assert "고른 공고 AI로 다시 채우기" in html


def test_고른_공고만_다시_채운다(
    client: TestClient, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = refill.RefillBoard()
    monkeypatch.setattr(refill, "_board", board)
    app.dependency_overrides[get_classify_run] = ClassifyRun
    app.dependency_overrides[get_connect_factory] = lambda: lambda: db.connect(tmp_path / "jobs.db")
    seen: list[list[int]] = []

    async def fake_classify(
        conn: sqlite3.Connection, ids: list[int], progress: Any, on_job: Any = None
    ) -> Any:
        seen.append(list(ids))
        for raw_job_id in ids:
            on_job(raw_job_id, "done")
        return progress

    monkeypatch.setattr(refill, "classify_ids", fake_classify)

    response = client.post("/ui/review/reclassify", data={"raw_job_id": "2", "view": "all"})
    assert board.wait(5)

    assert "1건</span>을 AI로 다시 채우기 시작했다" in response.text
    assert seen == [[2]]
