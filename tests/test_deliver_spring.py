"""정규화한 공고를 오공고(Spring)에 등록한다 (2026-09-15 결정).

오공고를 실제로 부르지 않는다. `httpx.MockTransport` 가 오공고 관리자 API 인 척 답한다.

| 확인 | 깨지면 |
|---|---|
| 정규화 행을 오공고 요청 칸으로 옮긴다 | 오공고가 400 으로 거절하거나 값이 엉뚱한 칸에 들어간다 |
| 새 공고를 등록하고 받은 id 를 적고, 두 번 보내지 않는다 | 분류 때마다 같은 공고가 쌓인다 |
| 409 면 원문 주소로 id 를 찾아 보낸 것으로 적는다 | id 를 잃은 공고를 영영 못 보낸다 |
| 거절되면 사유를 남기고 세 번까지만 다시 보낸다 | 같은 거절을 끝없이 되풀이한다 |
| 필수 칸이 빈 공고와 마감이 지난 공고는 보내지 않는다 | 끝난 공고가 검수 목록에 쌓인다 |
| 꺼져 있거나 주소·키가 없으면 보내지 않고, 지금 보내기는 꺼져 있어도 보낸다 | 설정 전에 보낸다 |
| 분류 배치가 끝나면 보낸다 | 켜 두어도 아무것도 가지 않는다 |
| 본문 HTML 을 정리해 보내고, 없으면 본문 글자를 문단으로 보낸다 | 원문에 다른 공고가 섞인다 |
| 이미 보낸 공고에 원문만 채운다 | 원문 저장 전에 보낸 공고는 원문이 영영 비어 있다 |
| 주소가 달라도 이미 보낸 공고와 같은 공고는 보내지 않는다 | 같은 공고가 오공고에 여러 번 들어간다 |
| 같은 공고인지는 AI 제목이 아니라 사이트 제목으로 본다 | 다시 분류하면 같은 공고가 새 공고가 된다 |
"""

from __future__ import annotations

import json
import pathlib
import sqlite3
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from app import companies, db
from app.classify import gate
from app.classify.batch import ClassifyProgress, classify_pending
from app.config import Settings
from app.deliver import spring
from app.deliver.settings import DeliverConfig, write_config
from tests.classify_fakes import response
from tests.test_classify_run import _seed
from tests.test_selector_generator import FakeClient

KEY = "test-internal-key"
SETTINGS = Settings(gemini_api_key="테스트키", ogonggo_internal_api_key=KEY)
FUTURE = "2099-12-31 23:59:59"


@pytest.fixture
def conn(tmp_path: pathlib.Path) -> Iterator[sqlite3.Connection]:
    connection = db.connect(tmp_path / "jobs.db")
    db.migrate_up(connection)
    connection.execute("INSERT INTO crawlers (id, name, list_url) VALUES (1, '예시', 'https://x')")
    connection.execute("INSERT INTO workflows (id, crawler_id, name) VALUES (1, 1, '예시')")
    write_config(connection, DeliverConfig(url="https://ogonggo.test/", enabled=True))
    try:
        yield connection
    finally:
        connection.close()


def add_job(
    conn: sqlite3.Connection, seq: int, *, site_title: str | None = None, **values: Any
) -> str:
    """자동 전송할 수 있는 정규화 행 하나. 기본 정보·모집 조건이 다 차 있다. 원문 주소를 준다.

    `site_title` 은 사이트에서 읽은 제목이다. 주지 않으면 정규화 제목과 같다.
    """
    source_url = f"https://x/{seq}"
    title = site_title or values.get("title") or f"공고 {seq}"
    conn.execute(
        "INSERT INTO raw_jobs (id, workflow_id, source_url, raw_data_json, content_hash)"
        " VALUES (?, 1, ?, ?, ?)",
        (seq, source_url, json.dumps({"title": title}, ensure_ascii=False), f"hash-{seq}"),
    )
    row = {
        "raw_job_id": seq,
        "source_url": source_url,
        "company_name": "예시",
        "title": f"공고 {seq}",
        "employment_type": "FULL_TIME",
        "experience_type": "EXPERIENCED",
        "education_level": "BACHELOR",
        "recruitment_type": "PERIOD",
        "recruitment_end_at": FUTURE,
        "industry": "IT·정보통신업",
        "job_field": "IT·개발",
        "job_role": "서버·백엔드",
        "cover_image_url": "https://x/og.png",
        "logo_url": "https://x/logo.png",
        "region": "서울",
        "application_method": "EXTERNAL_PAGE",
        "recruitment_start_at": "2026-09-01 00:00:00",
        "closes_when_filled": "false",
        "auto_close_enabled": "true",
        # 품질 검사를 통과한다 (`app/classify/gate.py`) — 공고 내용이 다 차 있고 경력 상한을 안다
        **{name: f"{name} 내용" for name in gate.CONTENT_FIELDS},
        "experience_max_years": "5",
        **values,
    }
    conn.execute(
        f"INSERT INTO normalized_jobs ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )
    return source_url


def mock(
    handle: Callable[[httpx.Request], httpx.Response], monkeypatch: pytest.MonkeyPatch
) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handle(request)

    monkeypatch.setattr(spring, "transport", httpx.MockTransport(record))
    return seen


def created(job_id: int) -> httpx.Response:
    return httpx.Response(
        201, json={"status": 201, "message": "요청이 성공했습니다.", "data": {"jobId": job_id}}
    )


def delivery(conn: sqlite3.Connection, source_url: str) -> sqlite3.Row:
    return conn.execute(
        "SELECT * FROM spring_deliveries WHERE source_url = ?", (source_url,)
    ).fetchone()


def job_row(**values: Any) -> dict[str, Any]:
    columns = (
        "company_name parent_company_name title job_field job_role industry cover_image_url"
        " logo_url"
        " employment_type experience_type experience_min_years education_level region sub_region"
        " recruitment_type recruitment_headcount recruitment_start_at recruitment_end_at"
        " closes_when_filled auto_close_enabled company_and_team_introduction responsibilities"
        " qualifications preferred_qualifications compensation benefits hiring_process"
        " recruitment_notice application_method application_email inquiry_email source_url"
    ).split()
    return {**dict.fromkeys(columns), **values}


def test_정규화_행을_오공고_요청_칸으로_옮긴다() -> None:
    body = spring.payload(
        job_row(
            company_name="삼성전기",
            parent_company_name="삼성",
            title="회로 설계",
            employment_type="FULL_TIME",
            experience_type="EXPERIENCED",
            experience_min_years="3",
            education_level="BACHELOR",
            recruitment_type="PERIOD",
            recruitment_headcount="2",
            recruitment_start_at="2026-09-01 00:00:00",
            recruitment_end_at="2026-09-30 23:59:59",
            closes_when_filled="true",
            auto_close_enabled="false",
            responsibilities="회로를 설계합니다",
            benefits="  ",
            application_method="EMAIL",
            application_email="recruit@ogonggo.com",
            cover_image_url="https://x/og.png",
            logo_url="https://x/logo.png",
            source_url="https://x/1#2",
        )
    )

    assert body["companyName"] == "삼성전기"
    assert body["parentCompanyName"] == "삼성"
    assert (body["experienceMinYears"], body["recruitmentHeadcount"]) == (3, 2)
    assert body["recruitmentStartAt"] == "2026-09-01T00:00:00"
    assert body["recruitmentEndAt"] == "2026-09-30T23:59:59"
    assert (body["closesWhenFilled"], body["autoCloseEnabled"]) == (True, False)
    assert body["benefits"] is None
    assert body["applicationMethod"] == "EMAIL"
    # 0043. 빈 칸은 null 이다
    assert (body["applyEmail"], body["inquiryEmail"]) == ("recruit@ogonggo.com", None)
    # 0045. 대표 이미지와 로고는 따로 간다
    assert (body["coverImageUrl"], body["logoUrl"]) == ("https://x/og.png", "https://x/logo.png")
    assert body["sourceUrl"] == "https://x/1#2"
    assert "body" not in body
    assert spring.missing(body) == []


def test_직군_직무는_오공고_enum_이름으로_보낸다() -> None:
    body = spring.payload(job_row(job_field="IT·개발", job_role="백엔드"))
    assert (body["jobField"], body["jobRole"]) == ("IT_DEVELOPMENT", "IT_BACKEND")

    # 직군에 속하지 않는 직무나 목록 밖 직군은 보내지 않는다. 오공고가 400 으로 거절한다
    body = spring.payload(job_row(job_field="기획·전략", job_role="백엔드"))
    assert (body["jobField"], body["jobRole"]) == ("PLANNING_STRATEGY", None)
    body = spring.payload(job_row(job_field="없는 직군", job_role="백엔드"))
    assert (body["jobField"], body["jobRole"]) == (None, None)


def test_회사명이_모회사뿐이면_모회사가_회사명이고_상시채용은_마감일이_없다() -> None:
    body = spring.payload(
        job_row(
            parent_company_name="토스",
            title="백엔드",
            employment_type="정규직",
            recruitment_type="ALWAYS_OPEN",
            recruitment_end_at="2026-09-30 23:59:59",
        )
    )

    assert (body["companyName"], body["parentCompanyName"]) == ("토스", None)
    assert body["recruitmentEndAt"] is None
    # 목록 밖 옛 한글 값은 비어 있는 것으로 본다
    assert body["employmentType"] is None
    assert "employmentType" in spring.missing(body)


async def test_새_공고를_등록하고_받은_id를_적고_두_번_보내지_않는다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_url = add_job(conn, 1)
    seen = mock(lambda request: created(42), monkeypatch)

    first = await spring.deliver_pending(conn, settings=SETTINGS)
    second = await spring.deliver_pending(conn, settings=SETTINGS)

    assert (first.sent, first.failed, second.sent) == (1, 0, 0)
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert str(seen[0].url) == "https://ogonggo.test/api/v1/internal/jobs"
    assert seen[0].headers[spring.API_KEY_HEADER] == KEY
    assert json.loads(seen[0].content)["sourceUrl"] == source_url
    row = delivery(conn, source_url)
    assert (row["status"], row["spring_job_id"]) == ("sent", 42)


async def test_409면_원문_주소로_id를_찾아_보낸_것으로_적는다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_url = add_job(conn, 1)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(409, json={"status": 409, "code": "C", "message": "이미 있다"})
        return httpx.Response(200, json={"status": 200, "message": "성공", "data": {"jobId": 7}})

    seen = mock(handle, monkeypatch)

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert result.sent == 1
    assert seen[1].method == "GET"
    assert seen[1].url.params["sourceUrl"] == source_url
    assert delivery(conn, source_url)["spring_job_id"] == 7


async def test_거절되면_사유를_남기고_세_번까지만_다시_보낸다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_url = add_job(conn, 1)
    seen = mock(
        lambda request: httpx.Response(
            400, json={"status": 400, "code": "C", "message": "자회사명은 150자 이하여야 합니다."}
        ),
        monkeypatch,
    )

    for _ in range(spring.MAX_ATTEMPTS + 1):
        await spring.deliver_pending(conn, settings=SETTINGS)

    assert len(seen) == spring.MAX_ATTEMPTS
    row = delivery(conn, source_url)
    assert (row["status"], row["attempts"]) == ("failed", spring.MAX_ATTEMPTS)
    assert row["last_error"] == "400 자회사명은 150자 이하여야 합니다."
    assert spring.overview(conn).failures[0].source_url == source_url


async def test_필수_칸이_빈_공고와_마감이_지난_공고는_보내지_않는다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_job(conn, 1, employment_type=None)
    add_job(conn, 2, recruitment_end_at="2000-01-01 23:59:59")
    sendable = add_job(conn, 3)
    seen = mock(lambda request: created(3), monkeypatch)

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert result.sent == 1
    assert [json.loads(request.content)["sourceUrl"] for request in seen] == [sendable]


async def test_꺼져_있거나_키가_없으면_보내지_않고_지금_보내기는_보낸다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_job(conn, 1)
    seen = mock(lambda request: created(1), monkeypatch)
    no_key = Settings(gemini_api_key="테스트키", ogonggo_internal_api_key="")

    missing_key = await spring.deliver_pending(conn, settings=no_key)
    write_config(conn, DeliverConfig(url="https://ogonggo.test", enabled=False))
    turned_off = await spring.deliver_pending(conn, settings=SETTINGS)
    forced = await spring.deliver_pending(conn, settings=SETTINGS, force=True)

    assert "OGONGGO_INTERNAL_API_KEY" in missing_key.reason
    assert "꺼져" in turned_off.reason
    assert (forced.reason, forced.sent) == ("", 1)
    assert len(seen) == 1


async def test_자동_전송은_기본_정보와_모집_조건이_다_찬_공고만_보낸다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-09-18 결정. 최소 경력 연수·모집 인원·모회사는 비어도 된다.

    마감일이 빈 공고는 품질 검사에 걸려 확인 필요로 간다 (2026-10-21, `app/classify/gate.py`).
    사람이 골라 보낸다.
    """
    add_job(conn, 1, industry=None)
    add_job(conn, 2, region="")
    optional_empty = add_job(conn, 3, experience_min_years=None, recruitment_headcount=None)
    add_job(conn, 4, recruitment_type="ALWAYS_OPEN", recruitment_end_at=None)
    seen = mock(lambda request: created(1), monkeypatch)

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert result.sent == 1
    assert [json.loads(request.content)["sourceUrl"] for request in seen] == [optional_empty]


async def test_원문에_상시모집이라고_적힌_공고는_마감일이_없어도_자동으로_보낸다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-27 결정. 오공고는 상시 채용에 마감 일시가 있으면 받지 않는다."""
    empty = {
        "recruitment_type": "ALWAYS_OPEN",
        "recruitment_end_at": None,
        "auto_close_enabled": "false",
    }
    always_open = add_job(conn, 1, site_title="[상시모집] 백엔드 개발자", **empty)
    add_job(conn, 2, **empty)
    seen = mock(lambda request: created(1), monkeypatch)

    assert spring.pending_count(conn, spring.local_now(SETTINGS)) == 1
    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert result.sent == 1
    [body] = [json.loads(request.content) for request in seen]
    assert (body["sourceUrl"], body["recruitmentType"]) == (always_open, "ALWAYS_OPEN")
    assert body.get("recruitmentEndAt") is None


async def test_지금_보내기는_필수_칸만_본다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_job(conn, 1, industry=None, region=None)
    mock(lambda request: created(1), monkeypatch)

    automatic = await spring.deliver_pending(conn, settings=SETTINGS)
    forced = await spring.deliver_pending(conn, settings=SETTINGS, force=True)

    assert (automatic.sent, forced.sent) == (0, 1)


async def test_임시로_정한_직군과_최소_2년까지만_보낸다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-10-06 결정. 연수는 원문에 있을 때만 차므로 비면 보낸다. 지금 보내기도 같다.

    2026-10-12 오공고가 합친 직군의 직무(온라인MD, 데이터엔지니어 등)도 합친 직군으로 보낸다.
    """
    marketing = add_job(conn, 1, job_field="마케팅·광고", job_role="퍼포먼스마케팅")
    md = add_job(conn, 2, job_field="기획·전략", job_role="온라인MD", experience_min_years="2")
    design = add_job(conn, 3, job_field="기획·전략", job_role="UXUI·프로덕트디자인")
    add_job(conn, 4, job_field="영업", job_role="B2B영업", experience_min_years="3")
    data = add_job(conn, 5, job_field="IT·개발", job_role="데이터엔지니어")
    seen = mock(lambda request: created(1), monkeypatch)

    assert spring.pending_count(conn, "2026-09-01 00:00:00") == 4
    automatic = await spring.deliver_pending(conn, settings=SETTINGS)
    add_job(conn, 6, job_field="교육", job_role="입시학원강사", industry=None)
    forced = await spring.deliver_pending(conn, settings=SETTINGS, force=True)

    assert (automatic.sent, forced.sent) == (4, 0)
    assert [json.loads(request.content)["sourceUrl"] for request in seen] == [
        marketing,
        md,
        design,
        data,
    ]


async def test_오공고에서_지운_직무의_공고는_자동으로_보내지_않는다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-10-15 오공고가 방송작가·웹디자인 같은 직무를 지우고 더 모으지 않기로 했다(LC-3472).

    0054 가 분류표를 옮긴 뒤에는 합친 직군 아래에 있고, 옮기기 전 이름도 막는다.
    """
    add_job(conn, 1, job_field="마케팅·광고", job_role="방송작가")
    add_job(conn, 2, job_field="기획·전략", job_role="웹디자인")
    add_job(conn, 4, job_field="HR·총무", job_role="리크루터·헤드헌터")
    add_job(conn, 5, job_field="디자인", job_role="웹디자인")
    kept = add_job(conn, 3, job_field="마케팅·광고", job_role="영상편집")
    seen = mock(lambda request: created(1), monkeypatch)

    assert spring.pending_count(conn, "2026-09-01 00:00:00") == 1
    automatic = await spring.deliver_pending(conn, settings=SETTINGS)
    forced = await spring.deliver_pending(conn, settings=SETTINGS, force=True)

    assert (automatic.sent, forced.sent) == (1, 0)
    assert [json.loads(request.content)["sourceUrl"] for request in seen] == [kept]


async def test_골라_보내기는_직군과_연차를_보지_않는다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_job(conn, 1, job_field="기획·전략", job_role="웹디자인", experience_min_years="7")
    job_id = conn.execute("SELECT id FROM normalized_jobs").fetchone()["id"]
    mock(lambda request: created(1), monkeypatch)

    result = await spring.deliver_ids(conn, [job_id], settings=SETTINGS)

    assert result.sent == 1


def test_자동_전송을_막는_빈_칸을_가린다() -> None:
    full = job_row(**{**{name: "값" for name in spring.AUTO_FIELDS}, "recruitment_type": "PERIOD"})
    assert spring.auto_missing(full) == []
    assert spring.auto_missing({**full, "industry": None, "region": " "}) == ["industry", "region"]
    # 회사는 모회사만 있어도 된다. 상시 채용은 마감일이 없어도 된다
    assert (
        spring.auto_missing({**full, "company_name": None, "parent_company_name": "모회사"}) == []
    )
    assert (
        spring.auto_missing({**full, "recruitment_type": "ALWAYS_OPEN", "recruitment_end_at": None})
        == []
    )
    assert spring.auto_missing({**full, "recruitment_end_at": None}) == ["recruitment_end_at"]


async def test_분류_배치가_끝나면_칸이_빈_공고는_자동으로_보내지_않는다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """산업·직군·근무 지역 같은 칸이 빈 공고다. 필수 칸이 다 찼어도 자동으로는 보내지 않는다."""
    conn.execute("DELETE FROM workflows")
    conn.execute("DELETE FROM crawlers")
    _seed(conn, count=1)
    seen = mock(lambda request: created(9), monkeypatch)
    text = response(
        responsibilities="제휴사 데이터 연동 구조 기획",
        employment_type="FULL_TIME",
        experience_type="EXPERIENCED",
        education_level="BACHELOR",
        closes_when_filled="false",
        application_method="EXTERNAL_PAGE",
    )

    await classify_pending(conn, ClassifyProgress(), client=FakeClient(text), settings=SETTINGS)

    assert seen == []


async def test_분류_배치가_끝나면_보낸다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn.execute("DELETE FROM workflows")
    conn.execute("DELETE FROM crawlers")
    _seed(conn, count=1)
    # 분류 배치 끝의 전송 경로만 본다. 칸이 다 찼는지, 품질 검사, 직군·연차는 위 테스트들이 본다
    monkeypatch.setattr(spring, "_auto_sql", lambda: spring.READY_SQL)
    monkeypatch.setattr(spring, "target_sql", lambda conn: "1")
    seen = mock(lambda request: created(9), monkeypatch)
    text = response(
        responsibilities="제휴사 데이터 연동 구조 기획",
        employment_type="FULL_TIME",
        experience_type="EXPERIENCED",
        education_level="BACHELOR",
        closes_when_filled="false",
        application_method="EXTERNAL_PAGE",
    )

    await classify_pending(conn, ClassifyProgress(), client=FakeClient(text), settings=SETTINGS)

    assert len(seen) == 1
    body = json.loads(seen[0].content)
    assert (body["companyName"], body["recruitmentType"]) == ("테스트회사", "ALWAYS_OPEN")
    assert delivery(conn, body["sourceUrl"])["spring_job_id"] == 9


def set_raw(conn: sqlite3.Connection, seq: int, **values: str) -> None:
    conn.execute("UPDATE raw_jobs SET raw_data_json = ? WHERE id = ?", (json.dumps(values), seq))


async def test_본문_HTML을_정리해_보내고_없으면_본문_글자를_문단으로_보낸다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_job(conn, 1)
    set_raw(
        conn,
        1,
        body="주요 업무",
        source_text="다른 공고 목록까지 섞인 원문",
        body_html='<div class="x"><h3 style="color:red">주요 업무</h3><script>x()</script></div>',
    )
    add_job(conn, 2)
    set_raw(conn, 2, body="첫 줄\n둘째 줄\n\n\n<다음 문단>")
    add_job(conn, 3)
    seen = mock(lambda request: created(40 + len(seen)), monkeypatch)

    await spring.deliver_pending(conn, settings=SETTINGS)

    sent = [json.loads(request.content)["sourceHtml"] for request in seen]
    assert sent == [
        "<div><h3>주요 업무</h3></div>",
        "<p>첫 줄<br>둘째 줄</p><p>&lt;다음 문단&gt;</p>",
        None,
    ]
    assert "sourceText" not in json.loads(seen[0].content)


async def test_골라_보내기로_교체할_때도_원문을_보낸다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_url = add_job(conn, 1)
    set_raw(conn, 1, body_html="<p>원문</p>")
    conn.execute(
        "INSERT INTO spring_deliveries (source_url, spring_job_id, status) VALUES (?, 9, 'sent')",
        (source_url,),
    )
    conn.execute(
        "INSERT INTO spring_deliveries (source_url, spring_job_id, status)"
        " VALUES ('https://www.x/1', 8, 'sent')"
    )
    seen = mock(
        lambda request: httpx.Response(200, json={"status": 200, "data": None}), monkeypatch
    )

    result = await spring.deliver_ids(conn, [1], settings=SETTINGS)

    assert result.replaced == 1
    assert seen[0].method == "PUT"
    assert seen[0].url.path == "/api/v1/internal/jobs/9"
    assert json.loads(seen[0].content)["sourceHtml"] == "<p>원문</p>"


async def test_이미_보낸_공고에_원문만_채운다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    for seq, job_id in ((1, 11), (2, 12), (3, 13), (4, 14)):
        source_url = add_job(conn, seq)
        conn.execute(
            "INSERT INTO spring_deliveries (source_url, spring_job_id, status)"
            " VALUES (?, ?, 'sent')",
            (source_url, job_id),
        )
    set_raw(conn, 1, body_html="<p>원문 하나</p>")
    set_raw(conn, 2, body="본문 둘")
    set_raw(conn, 4, body_html="<p>지워진 공고</p>")

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/14/source-html"):
            return httpx.Response(404, json={"status": 404, "code": "C", "message": "없다"})
        return httpx.Response(200, json={"status": 200, "data": None})

    seen = mock(handle, monkeypatch)

    result = await spring.backfill_source_html(conn, settings=SETTINGS)

    assert (result.sent, result.empty, result.missing, result.failed) == (2, 1, 1, 0)
    assert [request.method for request in seen] == ["PUT", "PUT", "PUT"]
    assert seen[0].url.path == "/api/v1/internal/jobs/11/source-html"
    assert [json.loads(request.content)["sourceHtml"] for request in seen[:2]] == [
        "<p>원문 하나</p>",
        "<p>본문 둘</p>",
    ]

    again = await spring.backfill_source_html(conn, settings=SETTINGS, after_job_id=12)
    assert (again.sent, again.missing) == (0, 1)


async def test_원문_채우기는_한_수집_건만_고를_수_있다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    for seq, job_id in ((1, 11), (2, 12)):
        source_url = add_job(conn, seq)
        set_raw(conn, seq, body_html=f"<p>원문 {seq}</p>")
        conn.execute(
            "INSERT INTO spring_deliveries (source_url, spring_job_id, status)"
            " VALUES (?, ?, 'sent')",
            (source_url, job_id),
        )
    seen = mock(
        lambda request: httpx.Response(200, json={"status": 200, "data": None}), monkeypatch
    )

    result = await spring.backfill_source_html(conn, settings=SETTINGS, raw_job_id=2)

    assert result.sent == 1
    assert [request.url.path for request in seen] == ["/api/v1/internal/jobs/12/source-html"]


async def test_품질_검사에_걸린_공고는_자동으로_보내지_않고_골라_보내기는_된다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-10-21 결정. 재분류로도 못 푼 공고는 확인 필요로 가고, 사람이 골라 보낸다."""
    thin = add_job(conn, 1, **{name: None for name in gate.CONTENT_FIELDS[:4]})
    no_cap = add_job(conn, 2, experience_min_years="1", experience_max_years=None)
    seen = mock(lambda request: created(1), monkeypatch)

    automatic = await spring.deliver_pending(conn, settings=SETTINGS)
    picked = await spring.deliver_ids(conn, [1, 2], settings=SETTINGS)

    assert automatic.sent == 0
    assert picked.sent == 2
    assert {json.loads(request.content)["sourceUrl"] for request in seen} == {thin, no_cap}


def split_role(conn: sqlite3.Connection, raw_job_id: int, part: int, role: str) -> None:
    """나눈 공고의 번호와 직무 이름. 분류가 적는 자리다."""
    conn.execute("UPDATE normalized_jobs SET part = ? WHERE raw_job_id = ?", (part, raw_job_id))
    conn.execute(
        "INSERT INTO job_classifications (raw_job_id, part, part_role, model, evidence_json,"
        " dropped_fields) VALUES (?, ?, ?, 'm', '{}', '')",
        (raw_job_id, part, role),
    )


async def test_주소가_달라도_이미_보낸_공고와_같은_공고는_보내지_않는다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """롯데처럼 같은 공고가 주소만 바꿔 다시 들어왔다 (2026-10-28, LC-3504)."""
    add_job(conn, 1, title="영업 신입")
    seen = mock(lambda request: created(1), monkeypatch)
    await spring.deliver_pending(conn, settings=SETTINGS)
    again = add_job(conn, 2, title="영업 신입")

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert (result.sent, result.failed) == (0, 0)
    assert len(seen) == 1
    assert delivery(conn, again) is None
    assert spring.pending_count(conn, spring.local_now(SETTINGS)) == 0


async def test_한_번에_고른_같은_공고는_하나만_보낸다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_job(conn, 1, title="영업 신입")
    add_job(conn, 2, title="영업 신입")
    seen = mock(lambda request: created(1), monkeypatch)

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert (result.sent, result.duplicates) == (1, 1)
    assert len(seen) == 1


async def test_AI_제목이_달라도_사이트_제목이_같으면_같은_공고다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AI 가 지은 제목은 분류할 때마다 달라질 수 있다. 사이트에서 읽은 제목으로 견준다."""
    add_job(conn, 1, title="롯데e커머스 영업 신입", site_title="2026년 10월 롯데e커머스 채용")
    seen = mock(lambda request: created(1), monkeypatch)
    await spring.deliver_pending(conn, settings=SETTINGS)
    add_job(conn, 2, title="롯데e커머스 영업 신입사원", site_title="2026년 10월 롯데e커머스 채용")

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert result.sent == 0
    assert len(seen) == 1


@pytest.mark.parametrize(
    "changed",
    [
        {"company_name": "다른 회사"},
        {"recruitment_end_at": "2099-11-30 23:59:59"},
        {"title": "영업 경력"},
    ],
)
async def test_회사_마감_사이트_제목_중_하나라도_다르면_다른_공고다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, changed: dict[str, str]
) -> None:
    add_job(conn, 1, title="영업 신입")
    mock(lambda request: created(1), monkeypatch)
    await spring.deliver_pending(conn, settings=SETTINGS)
    add_job(conn, 2, **{"title": "영업 신입", **changed})

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert result.sent == 1


def move_url(conn: sqlite3.Connection, raw_job_id: int, source_url: str) -> str:
    conn.execute("UPDATE raw_jobs SET source_url = ? WHERE id = ?", (source_url, raw_job_id))
    conn.execute(
        "UPDATE normalized_jobs SET source_url = ? WHERE raw_job_id = ?", (source_url, raw_job_id)
    )
    return source_url


@pytest.mark.parametrize(
    ("sent", "later"),
    [
        ({"company_name": "(주)이삼오구"}, {"company_name": "이삼오구"}),
        ({"company_name": "㈜이삼오구"}, {"company_name": "이삼오구 주식회사"}),
        # 회사가 하나인 사이트는 회사 칸을 비우고 사이트 이름을 모회사 칸에 둔다
        (
            {"company_name": None, "parent_company_name": "(주)이삼오구"},
            {"company_name": None, "parent_company_name": "이삼오구"},
        ),
    ],
)
async def test_법인_표기만_다른_회사의_같은_공고는_보내지_않는다(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    sent: dict[str, str | None],
    later: dict[str, str | None],
) -> None:
    """`(주)이삼오구` 와 `이삼오구` 두 사이트로 등록돼 같은 공고가 두 번 갔다 (2026-11-18)."""
    add_job(conn, 1, title="커머스 마케터 인턴", **sent)
    seen = mock(lambda request: created(1), monkeypatch)
    await spring.deliver_pending(conn, settings=SETTINGS)
    add_job(conn, 2, title="커머스 마케터 인턴", **later)

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert result.sent == 0
    assert len(seen) == 1
    assert spring.pending_count(conn, spring.local_now(SETTINGS)) == 0


async def test_www_만_다른_주소의_공고는_회사가_달라도_보내지_않는다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """오공고는 주소 글자가 같아야 같은 공고로 본다. `www.` 차이로 두 번 갔다 (2026-11-18)."""
    add_job(conn, 1, title="커머스 마케터 인턴", company_name="(주)이삼오구")
    move_url(conn, 1, "https://www.2359.co.kr/job_posting/ctDlYC8f")
    seen = mock(lambda request: created(1), monkeypatch)
    await spring.deliver_pending(conn, settings=SETTINGS)
    add_job(conn, 2, title="(북미) 커머스 마케터 인턴", company_name="이삼오구 코리아")
    again = move_url(conn, 2, "http://2359.co.kr/job_posting/ctDlYC8f")

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert result.sent == 0
    assert len(seen) == 1
    assert delivery(conn, again) is None


@pytest.mark.parametrize(
    ("source_url", "duplicate_url", "company", "duplicate_company"),
    [
        (
            "https://www.2359.co.kr/job_posting/QOGnT54y",
            "https://2359.co.kr/job_posting/QOGnT54y",
            "(주)이삼오구",
            "이삼오구 코리아",
        ),
        (
            "https://thefounders.kr/job_posting/JvSCU257",
            "https://thefounders.careers/job_posting/JvSCU257",
            "더파운더즈",
            "THE FOUNDERS",
        ),
    ],
)
@pytest.mark.parametrize("previously_sent", [False, True])
async def test_골라_보내기는_주소만_다른_중복을_등록하지_않는다(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    source_url: str,
    duplicate_url: str,
    company: str,
    duplicate_company: str,
    previously_sent: bool,
) -> None:
    companies.ensure(conn, "THE FOUNDERS", None)
    companies.merge(conn, "THE FOUNDERS", "더파운더즈")
    add_job(conn, 1, company_name=company)
    move_url(conn, 1, source_url)
    add_job(conn, 2, company_name=duplicate_company)
    move_url(conn, 2, duplicate_url)
    seen = mock(lambda request: created(1), monkeypatch)
    if previously_sent:
        await spring.deliver_ids(conn, [1], settings=SETTINGS)

    result = await spring.deliver_ids(conn, [2] if previously_sent else [1, 2], settings=SETTINGS)

    assert (result.sent, result.duplicates) == (int(not previously_sent), 1)
    assert [(request.method, json.loads(request.content)["sourceUrl"]) for request in seen] == [
        ("POST", source_url)
    ]
    assert delivery(conn, duplicate_url) is None


@pytest.mark.parametrize(
    ("sent_url", "later_url", "later", "duplicate"),
    [
        # 피알앤디: 같은 공고 번호인데 그사이 제목이 바뀌었다
        (
            "https://www.prnd.co.kr/ko/o/149165",
            "https://career.heydealer.com/ko/o/149165",
            {"company_name": "피알앤디컴퍼니", "title": "현장 총무 (신입)"},
            True,
        ),
        # 회사가 하나인 사이트는 모회사 칸의 사이트 이름으로 견준다
        (
            "https://www.bitelab.co.kr/job_posting/l4DA3mIs",
            "https://bitelab.ninehire.site/job_posting/l4DA3mIs",
            {"company_name": None, "parent_company_name": "(주)피알앤디컴퍼니"},
            True,
        ),
        (
            "https://www.prnd.co.kr/ko/o/149165",
            "https://career.other.com/ko/o/149165",
            {"company_name": "다른 회사"},
            False,
        ),
        # 공고 번호가 없는 짧은 경로는 견주지 않는다
        ("https://a.example.com/jobs", "https://b.example.com/jobs", {}, False),
    ],
)
async def test_같은_회사의_공고는_도메인만_다르고_경로가_같으면_같은_공고다(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    sent_url: str,
    later_url: str,
    later: dict[str, str | None],
    duplicate: bool,
) -> None:
    """채용 솔루션 주소와 자체 도메인 두 사이트로 등록됐다 (2026-11-18, LC-3645)."""
    add_job(conn, 1, title="테크베이 총무 팀원 (인천)", company_name="피알앤디컴퍼니")
    move_url(conn, 1, sent_url)
    mock(lambda request: created(1), monkeypatch)
    await spring.deliver_pending(conn, settings=SETTINGS)
    add_job(conn, 2, **{"title": "다른 제목", "company_name": "피알앤디컴퍼니", **later})
    move_url(conn, 2, later_url)

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert result.sent == (0 if duplicate else 1)


def test_경로_판정은_보낸_주소의_경로_인덱스를_탄다(conn: sqlite3.Connection) -> None:
    """판정 SQL 의 경로 식이 0068 의 식 인덱스와 글자 하나라도 다르면 보낸 공고를 다 읽는다."""
    plan = conn.execute(
        f"EXPLAIN QUERY PLAN SELECT {spring.DUPLICATE_SQL} FROM normalized_jobs n"
    ).fetchall()

    assert any("idx_spring_deliveries_url_path" in str(row["detail"]) for row in plan)


async def test_www_만_달라도_나눈_번호가_다르면_다른_공고다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_job(conn, 1, title="공고 하나", company_name="가")
    move_url(conn, 1, "https://www.2359.co.kr/job_posting/a#1")
    mock(lambda request: created(1), monkeypatch)
    await spring.deliver_pending(conn, settings=SETTINGS)
    add_job(conn, 2, title="공고 둘", company_name="나")
    move_url(conn, 2, "https://2359.co.kr/job_posting/a#2")

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert result.sent == 1


async def test_나눈_직무_이름이_다르면_제목이_같아도_다른_공고다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """한 공고를 응급의학과·안과로 나눴는데 제목과 직무 분류가 같았다 (SK hynix)."""
    add_job(conn, 1, title="부속의원 전문의")
    split_role(conn, 1, 1, "응급의학과")
    mock(lambda request: created(1), monkeypatch)
    await spring.deliver_pending(conn, settings=SETTINGS)
    add_job(conn, 2, title="부속의원 전문의")
    split_role(conn, 2, 2, "안과")
    add_job(conn, 3, title="부속의원 전문의")
    split_role(conn, 3, 1, "응급의학과")

    result = await spring.deliver_pending(conn, settings=SETTINGS)

    assert (result.sent, result.duplicates) == (1, 0)
    assert delivery(conn, "https://x/2")["status"] == "sent"
    assert delivery(conn, "https://x/3") is None


async def test_골라_보내기는_같은_공고여도_보낸다(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_job(conn, 1, title="영업 신입")
    mock(lambda request: created(1), monkeypatch)
    await spring.deliver_pending(conn, settings=SETTINGS)
    add_job(conn, 2, title="영업 신입")
    job_id = conn.execute("SELECT id FROM normalized_jobs WHERE raw_job_id = 2").fetchone()["id"]

    result = await spring.deliver_ids(conn, [job_id], settings=SETTINGS)

    assert result.sent == 1
