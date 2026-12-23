"""공고 목록에서 공고를 고치고, AI 로 다시 채우고, 오공고로 보낸다 (2026-09-17 결정, LC-3344).

패널 보기는 `app/api/review.py` 다. 여기 있는 동작은 모두 끝나면 같은 패널을 다시 그린다 — 무엇이
바뀌었는지 운영자가 그 자리에서 본다.

## 고치기는 사람 보정으로 남긴다

값을 `normalized_jobs` 에 바로 쓰지 않는다. `job_field_overrides` 에 적고 그 공고를 다시
정규화한다. 정규화 순서가 규칙 → 분류 → 사람 보정이라(`app/normalize/engine.py`), 이렇게 해야
나중에 AI 로 다시 채워도 사람이 고친 칸이 남는다. 지금 값과 같은 칸은 적지 않는다 — 누르지 않은
칸까지 보정으로 굳으면 AI 가 더 나은 값을 내도 반영되지 않는다.

이미 오공고로 보낸 공고는 고친 뒤 `오공고 값 바꾸기` 를 누르면 지금 값으로 교체된다 (2026-10-02,
`app/deliver/spring.py`). 고치기만 하면 오공고에는 가지 않는다.

## 한꺼번에 하기 (2026-09-30 결정, LC-3394)

보내기와 AI 다시 채우기는 표에서 고른 행이나 `조건 전체` 를 받는다. 지우기와 같은 폼을 읽으니
표가 센 건수와 보내는 공고가 같다. 한꺼번에 다시 채우기는 백그라운드로 돌고, 행마다 어디까지
왔는지는 `app/classify/refill.py` 가 들고 있다.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse
from starlette.datastructures import FormData

from app import regions
from app.api import crawlers, job_detail
from app.api.review import render_panel
from app.api.review_filter import form_raw_ids
from app.api.rules import get_connect_factory
from app.api.ui import render
from app.classify import refill
from app.classify.batch import (
    ClassifyProgress,
    ClassifyRun,
    ClassifyRunningError,
    classify_ids,
    get_classify_run,
)
from app.crawler.fetcher import get_fetcher
from app.crawler.images import LlmImageReader
from app.crawler.manual import ManualAddError, replace_source, set_source_images
from app.deliver import spring
from app.normalize.backfill import ConnectFactory, rewrite_one
from app.normalize.engine import NormalizeError, load_rules
from app.side import runner as side_runner

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ui"], include_in_schema=False)


def _job(conn: sqlite3.Connection, normalized_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT n.*, EXISTS (SELECT 1 FROM spring_deliveries d WHERE d.source_url = n.source_url"
        " AND d.status = 'sent') AS sent FROM normalized_jobs n WHERE n.id = ?",
        (normalized_id,),
    ).fetchone()


def _sent_words(result: spring.DeliveryResult) -> str:
    """전송 결과 한 줄."""
    if result.reason:
        return f"오공고로 보내지 못했다: {result.reason}"
    if result.replaced:
        return "오공고의 공고를 지금 값으로 바꿨다"
    if result.sent:
        return "오공고로 보냈다"
    if result.failed:
        return "오공고가 거절했다: " + "; ".join(
            error.split(": ", 1)[-1] for error in result.errors
        )
    if result.duplicates:
        return "같은 원문 공고를 이미 보내서 건너뛰었다"
    return "보낼 공고가 없다. 이미 보낸 공고다"


@router.get("/ui/review/jobs/{normalized_id}/edit", response_class=HTMLResponse)
def job_edit_form(
    request: Request,
    normalized_id: int,
    conn: Annotated[sqlite3.Connection, Depends(crawlers.get_connection)],
) -> HTMLResponse:
    """패널을 고치기 모드로. 칸이 입력이 된다."""
    return render_panel(request, conn, normalized_id, editing=True)


@router.post("/ui/review/jobs/{normalized_id}/edit", response_class=HTMLResponse)
async def job_edit_submit(
    request: Request,
    normalized_id: int,
    conn: Annotated[sqlite3.Connection, Depends(crawlers.get_connection)],
) -> HTMLResponse:
    """고친 칸을 사람 보정으로 적고 그 공고를 다시 정규화한다. `send` 면 이어서 보낸다."""
    job = _job(conn, normalized_id)
    if job is None:
        return render_panel(request, conn, normalized_id)
    form = await request.form()
    raw_job_id, part = int(job["raw_job_id"]), int(job["part"])

    # 직군·직무·산업은 목록 안에서만 받는다. 직무는 고친 뒤의 직군 아래에 있어야 한다
    def picked(name: str) -> str:
        return str(form[name]).strip() if name in form else str(job[name] or "").strip()

    wrong = job_detail.list_choices(conn).check(
        picked("job_field"), picked("job_role"), picked("industry")
    )
    # 시·군·구는 고친 뒤의 시·도 안에 있어야 한다. 오공고가 맞지 않는 둘을 거절한다
    if not wrong and not regions.fits(picked("region"), picked("sub_region")):
        wrong = "근무 시·군·구가 고른 시·도 안에 없다. 시·도를 먼저 고른다"
    if wrong:
        return render_panel(request, conn, normalized_id, editing=True, message=wrong)

    changed: list[str] = []
    for field in job_detail.EDITABLE_FIELDS:
        if field.name not in form:
            continue
        value = str(form[field.name]).strip()
        if value == str(job[field.name] or "").strip():
            continue
        if field.kind == job_detail.KIND_CHOICE and value and value not in field.choices:
            return render_panel(
                request,
                conn,
                normalized_id,
                editing=True,
                message=f"{field.label} 에 목록 밖 값이 왔다. 화면을 다시 불러 고른다",
            )
        conn.execute(
            """
            INSERT INTO job_field_overrides (raw_job_id, part, field_name, value)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (raw_job_id, part, field_name)
            DO UPDATE SET value = excluded.value, updated_at = datetime('now')
            """,
            (raw_job_id, part, field.name, value),
        )
        changed.append(field.label)

    if changed:
        try:
            rewrite_one(conn, raw_job_id, load_rules(conn))
        except NormalizeError as exc:
            return render_panel(
                request,
                conn,
                normalized_id,
                message=f"고친 값은 적었지만 다시 정규화하지 못했다: {exc}",
            )
        logger.info("공고 %s 를 고쳤다: %s", normalized_id, ", ".join(changed))
        message = f"{len(changed)}칸을 고쳤다: {', '.join(changed)}"
        if job["sent"] and not form.get("send"):
            message += ". 이미 보낸 공고라 `오공고 값 바꾸기` 를 눌러야 오공고에 반영된다"
    else:
        message = "바뀐 칸이 없다"

    if form.get("send"):
        result = await spring.deliver_ids(conn, [normalized_id])
        message = f"{message}. {_sent_words(result)}"
    return render_panel(request, conn, normalized_id, message=message)


@router.post("/ui/review/jobs/{normalized_id}/send", response_class=HTMLResponse)
async def job_send(
    request: Request,
    normalized_id: int,
    conn: Annotated[sqlite3.Connection, Depends(crawlers.get_connection)],
) -> HTMLResponse:
    """이 공고 하나를 지금 오공고로 보낸다."""
    result = await spring.deliver_ids(conn, [normalized_id])
    return render_panel(request, conn, normalized_id, message=_sent_words(result))


@router.post("/ui/review/jobs/{normalized_id}/reclassify", response_class=HTMLResponse)
async def job_reclassify(
    request: Request,
    normalized_id: int,
    conn: Annotated[sqlite3.Connection, Depends(crawlers.get_connection)],
) -> HTMLResponse:
    """본문을 AI 로 다시 읽어 칸을 채운다. 사람이 고친 칸은 정규화 순서상 그대로 남는다."""
    job = _job(conn, normalized_id)
    if job is None:
        return render_panel(request, conn, normalized_id)
    busy = side_runner.classify_running(conn) or (
        "분류 실행이 아직 돌고 있다" if get_classify_run().progress().running else None
    )
    if busy:
        return render_panel(
            request, conn, normalized_id, message=f"지금은 다시 채울 수 없다: {busy}"
        )
    before = dict(job)
    board = refill.get_refill_board()
    progress = await classify_ids(
        conn, [int(job["raw_job_id"])], ClassifyProgress(), on_job=board.mark
    )
    if not progress.processed:
        message = "AI로 다시 채우지 못했어요: " + ("; ".join(progress.errors) or "사유 없음")
        return render_panel(request, conn, normalized_id, message=message)
    after = _job(conn, normalized_id)
    # 무엇이 바뀌었는지 적는다. "다시 채웠다" 만으로는 누른 보람이 있었는지 알 수 없다
    changed = [
        field.label
        for field in job_detail.FIELDS
        if after is not None and (before.get(field.name) or "") != (after[field.name] or "")
    ]
    message = (
        f"AI로 다시 채웠어요. 바뀐 칸: {', '.join(changed)}"
        if changed
        else "AI로 다시 읽었지만 바뀐 칸은 없어요"
    )
    return render_panel(request, conn, normalized_id, message=message)


@router.post("/ui/review/jobs/{normalized_id}/replace-source", response_class=HTMLResponse)
async def job_replace_source(
    request: Request,
    normalized_id: int,
    conn: Annotated[sqlite3.Connection, Depends(crawlers.get_connection)],
    text: Annotated[str, Form()] = "",
    # 파일을 고르지 않으면 브라우저는 이름 없는 빈 칸을 보내고, 그것은 파일이 아니라 글자로 온다
    images: Annotated[list[UploadFile | str] | None, File()] = None,
    image_urls: Annotated[str, Form()] = "",
) -> HTMLResponse:
    """직접 넣은 공고의 원문을 새 이미지·글로 바꾸고 곧바로 AI 로 다시 채운다.

    이미지 주소만 넣으면 원문 글과 분류는 그대로 두고 오공고에 보일 원문 이미지만 바꾼다
    (`set_source_images`). 어느 쪽이든 이미 보낸 공고면 원문을 곧바로 오공고에 다시 보낸다.

    지금 원문은 이력에 남는다 (`app/crawler/manual.py` 의 `replace_source`). 다시 채우기는 패널의
    `AI로 다시 채우기` 와 같아서, 사람이 고친 칸은 남고 다른 분류가 돌고 있으면 바꾸지 않는다.
    """
    job = _job(conn, normalized_id)
    if job is None:
        return render_panel(request, conn, normalized_id)
    busy = side_runner.classify_running(conn) or (
        "분류 실행이 아직 돌고 있다" if get_classify_run().progress().running else None
    )
    if busy:
        return render_panel(request, conn, normalized_id, message=f"지금은 바꿀 수 없다: {busy}")
    files = [image for image in images or [] if not isinstance(image, str)]
    uploaded = [data for data in [await image.read() for image in files] if data]
    raw_job_id = int(job["raw_job_id"])
    if image_urls.strip() and not text.strip() and not uploaded:
        try:
            set_source_images(conn, raw_job_id, [image_urls])
        except ManualAddError as exc:
            return render_panel(
                request, conn, normalized_id, message=f"원문 이미지를 바꾸지 못했어요: {exc}"
            )
        sent = await _resend_source(conn, raw_job_id)
        return render_panel(
            request, conn, normalized_id, message=f"오공고에 보일 원문 이미지를 바꿨어요. {sent}"
        )
    try:
        notes = await replace_source(
            conn,
            raw_job_id,
            text=text,
            images=uploaded,
            reader=LlmImageReader(conn),
            image_urls=[image_urls] if image_urls.strip() else [],
            fetcher=get_fetcher(),
        )
    except ManualAddError as exc:
        return render_panel(request, conn, normalized_id, message=f"원문을 바꾸지 못했어요: {exc}")
    progress = await classify_ids(
        conn, [raw_job_id], ClassifyProgress(), on_job=refill.get_refill_board().mark
    )
    # 나뉜 공고였다면 번호가 달라질 수 있다. 같은 수집 건의 첫 공고를 연다
    first = conn.execute(
        "SELECT id FROM normalized_jobs WHERE raw_job_id = ? ORDER BY part LIMIT 1", (raw_job_id,)
    ).fetchone()
    shown = int(first["id"]) if first is not None else normalized_id
    if not progress.processed:
        reason = "; ".join(progress.errors) or "사유 없음"
        message = f"원문은 바꿨지만 AI로 다시 채우지 못했어요: {reason}"
    else:
        message = "원문을 바꾸고 AI로 다시 채웠어요"
    if notes:
        message = f"{message}. {' '.join(notes)}"
    if image_urls.strip():
        message = f"{message} {await _resend_source(conn, raw_job_id)}"
    return render_panel(request, conn, shown, message=message)


async def _resend_source(conn: sqlite3.Connection, raw_job_id: int) -> str:
    """이미 보낸 공고면 원문만 오공고에 다시 보낸다. 결과를 한 문장으로 돌려준다."""
    try:
        result = await spring.backfill_source_html(conn, raw_job_id=raw_job_id)
    except Exception as exc:
        logger.exception("원문을 오공고에 다시 보내지 못했다 raw_job_id=%s", raw_job_id)
        return f"오공고에 원문을 다시 보내지 못했어요: {exc}"
    if result.reason:
        return f"오공고에는 보내지 않았어요: {result.reason}"
    if result.failed:
        return f"오공고에 원문을 다시 보내지 못했어요: {'; '.join(result.errors)}"
    if result.sent:
        return "오공고 원문에도 반영했어요"
    return "아직 오공고에 보내지 않은 공고라 보낼 때 함께 가요"


@router.post("/ui/review/send", response_class=HTMLResponse)
async def jobs_send(
    request: Request,
    conn: Annotated[sqlite3.Connection, Depends(crawlers.get_connection)],
) -> HTMLResponse:
    """표에서 고른 공고나 조건에 걸린 전부를 한꺼번에 보낸다. 결과는 확인 창에 적는다.

    표의 체크박스는 수집 건 번호다. 한 수집 건이 여러 공고로 나뉘었으면 그 공고 전부를 보낸다.
    """
    form: FormData = await request.form()
    wanted = form_raw_ids(conn, form)
    ids: list[int] = []
    for start in range(0, len(wanted), 500):
        part = wanted[start : start + 500]
        marks = ",".join("?" for _ in part)
        ids.extend(
            int(row["id"])
            for row in conn.execute(
                f"SELECT id FROM normalized_jobs WHERE raw_job_id IN ({marks})", part
            )
        )
    result = await spring.deliver_ids(conn, ids)
    response = render(
        request,
        "fragments/review_send_result.html",
        picked=len(ids),
        result=result,
    )
    # 표와 숫자 카드를 다시 부르게 한다. 지우기와 같은 이벤트다
    response.headers["HX-Trigger"] = "jobs-deleted"
    return response


@router.post("/ui/review/reclassify", response_class=HTMLResponse)
async def jobs_reclassify(
    request: Request,
    conn: Annotated[sqlite3.Connection, Depends(crawlers.get_connection)],
    run: Annotated[ClassifyRun, Depends(get_classify_run)],
    connect: Annotated[ConnectFactory, Depends(get_connect_factory)],
) -> HTMLResponse:
    """고른 공고나 조건에 걸린 전부를 AI 로 다시 채운다. 백그라운드로 돌고 결과는 행마다 뜬다."""
    wanted = form_raw_ids(conn, await request.form())
    board = refill.get_refill_board()
    busy = side_runner.classify_running(conn)
    started = 0
    going = board.run()
    if not wanted:
        busy = "고른 공고가 없다"
    elif going is not None and going.running:
        busy = (
            f"AI 다시 채우기가 이미 돌고 있다({going.total}건 중 "
            f"{going.done + going.failed}건 처리). 목록 위에서 진행을 보고, 끝난 뒤 다시 건다"
        )
    elif not busy:
        try:
            started = board.start(connect, run, wanted)
        except ClassifyRunningError:
            busy = "분류 실행이 아직 돌고 있다"
    if started:
        logger.info("공고 %s건을 AI 로 다시 채우기 시작했다", started)
    response = render(
        request,
        "fragments/review_refill_result.html",
        picked=len(wanted),
        started=started,
        busy=busy,
    )
    if started:
        # 표가 다시 그려져야 행마다 `AI 대기` 가 붙는다
        response.headers["HX-Trigger"] = "jobs-deleted"
    return response


@router.get("/ui/review/refill-status", response_class=HTMLResponse)
def refill_status(request: Request, polling: str = "") -> HTMLResponse:
    """목록 위 진행 막대와 결과 요약. 다시 채우기가 없었으면 빈 조각이다.

    도는 동안 막대가 스스로 부를 때는 `polling` 이 붙는다. 그 응답에서 끝났으면 표와 숫자 카드를
    다시 부르게 한다 — 행마다 붙은 표시가 제 폴링을 놓쳐 `AI 채우는 중` 에 남는 일이 있었다.
    """
    response = _refill_status(request)
    run = refill.get_refill_board().run()
    if polling and run is not None and not run.running:
        response.headers["HX-Trigger"] = "jobs-deleted"
    return response


@router.post("/ui/review/refill-status/stop", response_class=HTMLResponse)
def refill_stop(request: Request) -> HTMLResponse:
    """지금 묶음을 끝내고 멈춘다. 이미 도는 공고 몇 건은 끝까지 간다."""
    if refill.get_refill_board().stop():
        logger.info("AI 다시 채우기 멈추기를 눌렀다")
    return _refill_status(request)


@router.post("/ui/review/refill-status/dismiss", response_class=HTMLResponse)
def refill_dismiss(request: Request) -> HTMLResponse:
    refill.get_refill_board().dismiss()
    return _refill_status(request)


def _refill_status(request: Request) -> HTMLResponse:
    return render(
        request,
        "fragments/review_refill_status.html",
        run=refill.get_refill_board().run(),
        chunk=refill.CHUNK,
    )


@router.get("/ui/review/refill/{raw_job_id}", response_class=HTMLResponse)
def job_refill_state(request: Request, raw_job_id: int) -> HTMLResponse:
    """행 하나의 AI 다시 채우기 표시. 끝나기 전까지 표시가 스스로 이 주소를 다시 부른다."""
    return render(
        request,
        "fragments/refill_chip.html",
        raw_job_id=raw_job_id,
        state=refill.get_refill_board().state(raw_job_id),
        labels=refill.LABELS,
        pending=refill.PENDING,
    )
