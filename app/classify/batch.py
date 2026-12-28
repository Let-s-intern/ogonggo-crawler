"""분류 실행. 보낼 글이 있고 아직 분류되지 않은 공고를 찾아 돈다.

**수집과 따로 돈다.** 같은 실행에서 이어 돌리면 SK 103건일 때 실행이 9분 가까이 길어지고,
분류가 실패하면 수집까지 실패로 보인다. 수집은 본문까지만 하고, 나누는 것은 여기가 한다
(`.claude/tasks/memos/보류/llm-classify/prd-llm-classify.md`).

**분류 실패는 그 공고에서 끝난다.** 그 공고는 본문만 가진 채로 남고 `job_classifications` 에
행이 생기지 않아서, 다음 실행이 다시 집어 든다. 본문이 `raw_jobs` 에 있으니 몇 번이든 다시
돌릴 수 있다.

**한 번에 도는 건수에 상한이 있다.** 640건을 한 번에 돌리면 약 285만 토큰이 실제로 나가고,
돌기 시작하면 멈출 수가 없다. 상한을 넘겨 부르면 상한으로 깎는다.

진행 상황은 한 프로세스 안의 메모리에 둔다. 재정규화와 같은 이유다 — 이 서비스는 FastAPI
한 프로세스이고, 프로세스가 죽으면 작업도 같이 죽는다 (`app/normalize/backfill.py`).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app import custom_fields, discard, industries, taxonomy
from app.classify import gate, prompt_rules
from app.classify.basics import find_basics
from app.classify.classifier import ClassifyError, chosen, classify_body
from app.classify.schema import FALLBACK_FIELDS, build_classification_model
from app.classify.store import (
    added_by_hand,
    pending_count,
    pending_ids,
    read_current_values,
    read_parts,
    read_source,
    read_title,
    save_classification,
    save_suggestions,
)
from app.config import Settings
from app.deliver.spring import deliver_after_classify, local_now
from app.llm import settings as llm_settings
from app.llm.base import Usage
from app.llm.log import CLASSIFY, record_call
from app.normalize.backfill import ConnectFactory, rewrite_one
from app.normalize.engine import NormalizeError, load_rules
from app.notify import work_report

logger = logging.getLogger(__name__)

# 한 번에 도는 건수. 기본은 보수적으로(적게) 둔다
DEFAULT_LIMIT = 50
# 한 번에 도는 건수의 상한. 이보다 큰 값을 주면 여기로 깎는다
MAX_LIMIT = 200
# 한 실행 안에서 AI 를 함께 부르는 공고 수 (2026-11-17)
CONCURRENCY = 4

# 실패 사유를 몇 건까지 들고 있을지. 전부 쌓으면 키 하나가 틀렸을 때 메모리에 같은 문장이
# 수백 줄 들어찬다
MAX_ERRORS = 20


# 공고 한 건이 어디까지 왔는지. `classify_ids` 가 `on_job` 으로 알린다 (`app/classify/refill.py`)
JOB_RUNNING = "running"
JOB_DONE = "done"
JOB_FAILED = "failed"
OnJob = Callable[[int, str], None]


class ClassifyRunningError(RuntimeError):
    """이미 분류가 돌고 있다. 두 번 돌리지 않는다."""


@dataclass
class ClassifyProgress:
    """대상 건수, 처리 건수, 실패 건수, 그리고 이번 실행이 쓴 토큰."""

    running: bool = False
    total: int = 0
    processed: int = 0
    failed: int = 0
    # 모델이 냈지만 본문에서 찾지 못해 버린 칸의 수. 지어낸 값이 얼마나 나오는지는 세어야 안다
    dropped: int = 0
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    # 품질 검사에 걸려 다시 분류한 횟수 (`app/classify/gate.py`). 처리 건수에는 한 번만 센다
    rechecked: int = 0
    # 분류 뒤 직군이 대상 밖이라 버린 공고 수 (`app/discard.py`)
    discarded: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    errors: list[str] = field(default_factory=list)

    def snapshot(self) -> ClassifyProgress:
        """읽는 쪽에 넘길 복사본. 돌고 있는 작업이 값을 바꿔도 흔들리지 않는다."""
        return ClassifyProgress(**{**vars(self), "errors": list(self.errors)})

    def note(self, message: str) -> None:
        self.failed += 1
        if len(self.errors) < MAX_ERRORS:
            self.errors.append(message)

    def count(self, usage: Usage) -> None:
        self.calls += 1
        self.input_tokens += usage.input_tokens
        self.output_tokens += usage.output_tokens
        self.total_tokens += usage.total_tokens


class ClassifyRun:
    """분류 한 번. 동시에 하나만 돈다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._progress = ClassifyProgress()
        self._thread: threading.Thread | None = None

    def progress(self) -> ClassifyProgress:
        with self._lock:
            return self._progress.snapshot()

    def start(self, connect: ConnectFactory, limit: int = DEFAULT_LIMIT) -> ClassifyProgress:
        """백그라운드로 시작한다. 이미 돌고 있으면 `ClassifyRunningError`."""
        with self._lock:
            if self._progress.running:
                raise ClassifyRunningError("분류가 이미 돌고 있다")
            self._progress = ClassifyProgress(running=True, started_at=_now())
            started = self._progress.snapshot()

        self._thread = threading.Thread(
            target=self._work, args=(connect, bounded(limit)), name="classify", daemon=True
        )
        self._thread.start()
        return started

    def wait(self, timeout: float | None = None) -> bool:
        """작업이 끝날 때까지 기다린다. 끝났으면 True. 테스트와 종료 처리가 쓴다."""
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def claim(self) -> ClassifyProgress:
        """분류 자리만 잡는다. 이미 돌고 있으면 `ClassifyRunningError`.

        원문 다시 수집이 워크플로우 공고를 다시 분류할 때 쓴다 (`app/crawler/recollect.py`).
        잡는 동안 `POST /api/classify` 와 부가 워크플로우의 분류가 물러난다 — 같은 공고에 두 번
        돈을 쓰지 않는다. 돌려주는 진행 상황을 `classify_ids` 에 그대로 넘기고, 끝나면
        `release()` 를 부른다.
        """
        with self._lock:
            if self._progress.running:
                raise ClassifyRunningError("분류가 이미 돌고 있다")
            self._progress = ClassifyProgress(running=True, started_at=_now())
            return self._progress

    def release(self) -> None:
        """`claim()` 으로 잡은 자리를 놓는다."""
        with self._lock:
            self._progress.running = False
            self._progress.finished_at = _now()

    def _work(self, connect: ConnectFactory, limit: int) -> None:
        conn = connect()
        try:
            asyncio.run(classify_pending(conn, self._progress, limit=limit))
        except Exception as exc:
            # 스레드에서 올라온 예외는 아무도 보지 못한다. 진행 상황에 남긴다
            logger.exception("분류가 중단됐다")
            with self._lock:
                self._progress.note(f"분류가 중단됐다: {exc}")
        finally:
            conn.close()
            with self._lock:
                self._progress.running = False
                self._progress.finished_at = _now()
                done = self._progress.snapshot()
            work_report.report_sync(
                "분류",
                [
                    f"대상 {done.total}건: 처리 {done.processed}, 실패 {done.failed}",
                    f"재분류 {done.rechecked}건 · 버림 {done.discarded}건",
                    f"토큰 {done.total_tokens:,}개",
                ],
                ok=not done.failed or bool(done.processed),
            )


def bounded(limit: int) -> int:
    """한 번에 도는 건수를 상한 안으로 깎는다. 거절하지 않고 깎는다."""
    return max(1, min(limit, MAX_LIMIT))


async def classify_pending(
    conn: sqlite3.Connection,
    progress: ClassifyProgress,
    *,
    limit: int = DEFAULT_LIMIT,
    client: Any | None = None,
    settings: Settings | None = None,
) -> ClassifyProgress:
    """원문이나 본문이 있고 아직 분류되지 않은 공고를 상한만큼 돈다. 끝에 품질 검사가 돈다."""
    return await classify_ids(
        conn,
        pending_ids(conn, bounded(limit)),
        progress,
        client=client,
        settings=settings,
        recheck=True,
    )


async def classify_ids(
    conn: sqlite3.Connection,
    raw_job_ids: list[int],
    progress: ClassifyProgress,
    *,
    client: Any | None = None,
    settings: Settings | None = None,
    on_job: OnJob | None = None,
    recheck: bool = False,
    deliver: bool = True,
) -> ClassifyProgress:
    """정해진 공고만 분류한다. 표본 실행이 쓰는 자리이기도 하다.

    한 건이 실패해도 나머지는 계속 간다. 실패한 공고는 `job_classifications` 에 행이 생기지
    않아서 다음 실행이 다시 집어 든다.

    `on_job` 은 공고마다 시작(`JOB_RUNNING`)과 끝(`JOB_DONE`·`JOB_FAILED`)을 받는다. 공고 목록이
    행마다 AI 로 채우는 중인지 보여줄 때 쓴다.

    `recheck` 면 끝난 뒤 품질 검사에 걸린 공고를 한 번 더 분류하고, 그래도 직군이 대상 밖인 공고를
    버린 뒤(`app/discard.py`) 오공고로 보낸다
    (`deliver`). 새 공고를 분류하는 두 길(`classify_pending`, 부가 워크플로우)만 켠다 — 운영자가
    고른 공고를 다시 채우는 길은 이미 사람이 보고 있다. 검사가 다시 분류할 때는 둘 다 끈다.
    """
    notify: OnJob = on_job or (lambda _raw_job_id, _state: None)
    progress.total = len(raw_job_ids)
    # 화면에서 고른 제공자와 모델이 여기서 들어온다. 실행할 때마다 다시 읽으므로 배포 없이
    # 다음 실행부터 바뀐다 (`app/llm/settings.py`)
    resolved = llm_settings.settings_for(conn, CLASSIFY, settings)

    try:
        # 제공자와 모델을 여기서 먼저 읽는다. 실패한 호출도 기록해야 하는데, 그때는
        # 응답이 없어 누가 무엇으로 실패했는지 알 길이 이것뿐이다
        provider, model = chosen(resolved)
        resolved_client = client or _client(resolved)
        rules = load_rules(conn)
        # AI 규칙도 배치마다 한 번 읽는다. 도중에 화면에서 저장해도 이 실행은 시작할 때의 판으로
        # 끝난다 — 한 배치 안에서 판이 섞이면 결과에 남긴 판 번호를 믿을 수 없다
        prompt_version = prompt_rules.current(conn)
    except (ClassifyError, NormalizeError, prompt_rules.RuleSetError) as exc:
        # 클라이언트를 못 만들거나 규칙을 못 읽으면 어떤 건도 처리할 수 없다. 아무것도 쓰지
        # 않고 끝낸다
        progress.note(str(exc))
        return progress

    # 직무 분류 표는 배치 시작 전에 한 번만 읽는다. 공고 640건을 돈다고 표를 640번 읽을
    # 이유가 없다 — 표는 이 실행 도중에는 바뀌지 않는다고 본다
    taxonomy_tree = taxonomy.enabled_tree(conn)
    industry_names = industries.enabled_names(conn)
    response_model = build_classification_model(conn)
    done: list[int] = []

    async def one(raw_job_id: int) -> None:
        notify(raw_job_id, JOB_RUNNING)
        # 원문이 있으면 원문, 없으면 본문이다. 옛 건에는 원문이 없다 (`app/classify/store.py`)
        source = read_source(conn, raw_job_id)
        # 제목은 `position_name` 의 출처다. 본문만 보내면 그 칸이 영원히 빈다
        title = read_title(conn, raw_job_id)
        # company_name·recruitment_end_at·recruitment_start_at 중 수집이 이미 채운 값. 무엇이 채워져
        # 있는지 몰라서는 분류가 원문과 "다르다" 를 말할 수 없다
        current_values = read_current_values(conn, raw_job_id)

        # 이미 나눈 공고는 나눈 목록을 그대로 두고 칸만 다시 채운다 (2026-09-11 결정). 번호에
        # 사람 보정과 전달된 공고 주소가 붙어 있어 개수나 순서가 바뀌면 그 값이 다른 직무로
        # 옮겨 붙는다. 하나로 남은 공고(1번 하나)는 나눌 수 있다 — 긴 공고가 처음에 하나로
        # 읽혔다고 보냈던 줄에 묶어 두면 다시 채워도 영영 하나다 (2026-09-30)
        stored = read_parts(conn, raw_job_id)
        known = stored if len(stored) > 1 else []

        def counted(usage: Usage) -> None:
            # 호출 하나가 행 하나다. 깨진 응답으로 한 번 더 물었으면 두 행이 남는다
            progress.count(usage)
            record_call(conn, feature=CLASSIFY, usage=usage, rules_version=prompt_version.number)

        try:
            result = await classify_body(
                source,
                title=title,
                current_values=current_values,
                taxonomy_tree=taxonomy_tree,
                industries=industry_names,
                response_model=response_model,
                known_parts=[(part.role, part.lines) for part in known],
                settings=resolved,
                client=resolved_client,
                on_call=counted,
                rules=prompt_version.rules,
                outline_first=added_by_hand(conn, raw_job_id),
            )
        except ClassifyError as exc:
            _note_failed_call(conn, provider.name, model, exc, prompt_version.number)
            progress.note(f"raw_jobs {raw_job_id}: {exc}")
            notify(raw_job_id, JOB_FAILED)
            return

        # 회사·모집 시작·모집 마감은 늘 따로 짚어 온다 (모집 기간 2026-10-08, 회사 2026-10-14 결정).
        # 사이트가 읽은 값을 함께 보여 주고 AI 가 고른 값을 쓴다. 공고 한 건 전체의 값이라 나눈
        # 공고마다 같다. 실패해도 분류는 저장한다 — 세 칸은 사이트 값으로 남는다
        # (`app/classify/basics.py`)
        basics: dict[str, str] = {}
        dates_by_ai = False
        try:
            basics = await find_basics(
                source,
                title,
                FALLBACK_FIELDS,
                settings=resolved,
                client=resolved_client,
                on_call=counted,
                site_values={name: current_values.get(name, "") for name in FALLBACK_FIELDS},
            )
            dates_by_ai = bool(basics)
        except ClassifyError as exc:
            progress.note(f"raw_jobs {raw_job_id}: 회사·모집 기간을 짚지 못했다: {exc}")

        # 직무마다 나뉘었으면 번호마다 한 행이다. 나누지 않은 공고는 1번 하나이고 직무 이름을
        # 따로 남기지 않는다 — 그 직무는 제목에서 온 `position_name` 그대로다
        # 목록을 고정한 공고는 직무 이름도 저장된 것을 쓴다
        split = len(known) > 1 if known else result.split
        for part, posting in enumerate(result.postings, start=1):
            role = (
                known[part - 1].role if known else posting.fields.get("position_name", "").strip()
            )
            save_classification(
                conn,
                raw_job_id,
                {**posting.fields, **basics},
                model=result.usage.model,
                dropped=posting.dropped,
                evidence=posting.evidence,
                part=part,
                part_role=(role or None) if split else None,
                part_lines=posting.sent_lines,
                rules_version=prompt_version.number,
                dates_by_ai=dates_by_ai,
            )
            progress.dropped += len(posting.dropped)
            # 같은 호출의 다른 갈래다. 값이 있는 칸에 원문이 다른 값을 낸 것은 여기로 간다 —
            # `normalize/engine.py` 는 이 표를 읽지 않는다 (PRD 6절). 회사명·마감일은 공고 한
            # 건 전체의 값이라 나눈 공고마다 같은 제안이 붙는다
            save_suggestions(
                conn, raw_job_id, result.suggestions, result.suggestion_reasons, part=part
            )
        try:
            # 분류가 채운 칸이 `normalized_jobs` 까지 가야 소비 측이 본다. 규칙 -> 분류 ->
            # 사람 보정 순서는 정규화 경로 하나가 정한다 (`app/normalize/engine.py`)
            rewrite_one(conn, raw_job_id, rules)
        except NormalizeError as exc:
            # 분류는 남았다. 규칙을 고쳐 재정규화하면 그때 반영된다
            progress.note(f"raw_jobs {raw_job_id}: 분류는 저장했으나 정규화가 실패했다: {exc}")
            notify(raw_job_id, JOB_FAILED)
            return
        # 운영자가 화면에서 더한 항목이 켜져 있으면 한 번 더 묻는다. 없으면 호출도 없다.
        # 실패해도 분류는 성공이다 (`app/custom_fields.py`)
        await custom_fields.fill_job(conn, raw_job_id, settings=settings)
        progress.processed += 1
        done.append(raw_job_id)
        notify(raw_job_id, JOB_DONE)

    # 공고를 `CONCURRENCY` 건씩 함께 분류한다 (2026-11-17). 시간 대부분이 AI 응답을 기다리는 것이라
    # 한 건씩 하면 CPU 가 논다. 연결은 자동 커밋이라 공고끼리 쓰기가 한 트랜잭션에 섞이지 않는다
    queue = deque(raw_job_ids)

    async def worker() -> None:
        while queue:
            await one(queue.popleft())

    await asyncio.gather(*(worker() for _ in range(CONCURRENCY)))

    logger.info(
        "분류: 대상 %s건, 처리 %s건, 실패 %s건, 버린 칸 %s개, 호출 %s회, 토큰 %s",
        progress.total,
        progress.processed,
        progress.failed,
        progress.dropped,
        progress.calls,
        progress.total_tokens,
    )
    if recheck and done:
        # 보내기 전에 검사한다. 보낸 공고는 다시 분류해도 오공고에 저절로 가지 않는다
        await recheck_ids(
            conn, done, progress, client=resolved_client, settings=settings, on_job=on_job
        )
        # 재분류까지 끝난 뒤에도 직군이 대상 밖이면 버린다. 다시 수집하지 않는다 (2026-10-22)
        off_target = discard.off_target_ids(conn, done)
        if off_target:
            discard.discard(conn, off_target, reason=discard.OFF_TARGET)
            progress.discarded += len(off_target)
            logger.info("분류: 대상 직군 밖 공고 %s건을 버렸다", len(off_target))
        # 최소 경력이 대상보다 긴 공고도 같다. 확인 필요에 남기지 않는다 (2026-12-13)
        career_over = discard.career_over_ids(conn, [i for i in done if i not in off_target])
        if career_over:
            discard.discard(conn, career_over, reason=discard.CAREER_OVER)
            progress.discarded += len(career_over)
            logger.info("분류: 최소 경력이 대상보다 긴 공고 %s건을 버렸다", len(career_over))
        gone = {*off_target, *career_over}
        senior = discard.senior_ids(conn, [i for i in done if i not in gone])
        if senior:
            discard.discard(conn, senior, reason=discard.SENIOR)
            progress.discarded += len(senior)
            logger.info("분류: 팀장·시니어급 공고 %s건을 버렸다", len(senior))
    if deliver and progress.processed:
        # 분류가 끝난 공고를 오공고로 보낸다 (2026-09-15 결정). 전송이 실패해도 분류는 성공이다
        await deliver_after_classify(conn, settings)
    return progress


async def recheck_ids(
    conn: sqlite3.Connection,
    raw_job_ids: list[int],
    progress: ClassifyProgress,
    *,
    client: Any | None = None,
    settings: Settings | None = None,
    on_job: OnJob | None = None,
) -> list[int]:
    """품질 검사에 걸린 공고를 다시 분류한다. 두 번까지 돌고, 다시 분류한 공고 id 를 돌려준다.

    한 바퀴마다 검사 → 걸린 것만 재분류 → 다시 검사다. 첫 바퀴에 풀린 공고는 둘째 바퀴에 없다.
    고른 공고는 분류 전에 한 번을 센다 — 도중에 죽어도 상한보다 더 돈을 쓰지 않는다. 호출 수와
    토큰은 `progress` 에 더하고, 재분류 건수는 `rechecked` 로 따로 센다 (`app/classify/gate.py`).
    """
    touched: list[int] = []
    current = list(raw_job_ids)
    for _ in range(gate.MAX_RECHECKS):
        picked = gate.pick(conn, current, local_now(settings))
        if not picked:
            break
        gate.record(conn, picked)
        current = list(picked)
        logger.info("품질 검사: %s건을 다시 분류한다", len(current))
        again = await classify_ids(
            conn,
            current,
            ClassifyProgress(),
            client=client,
            settings=settings,
            on_job=on_job,
            recheck=False,
            deliver=False,
        )
        gate.finish(conn, current, local_now(settings))
        progress.rechecked += again.processed
        progress.dropped += again.dropped
        progress.calls += again.calls
        progress.input_tokens += again.input_tokens
        progress.output_tokens += again.output_tokens
        progress.total_tokens += again.total_tokens
        for message in again.errors:
            progress.note(f"품질 검사: {message}")
        touched.extend(raw_job_id for raw_job_id in current if raw_job_id not in touched)
    return touched


def remaining(conn: sqlite3.Connection) -> int:
    """아직 분류되지 않은 공고 수. 화면이 "몇 건 남았나" 로 읽는다."""
    return pending_count(conn)


def _client(settings: Settings) -> Any:
    from app.classify.classifier import build_client

    return build_client(settings)


def _note_failed_call(
    conn: sqlite3.Connection,
    provider: str,
    model: str,
    exc: ClassifyError,
    rules_version: int | None = None,
) -> None:
    """응답을 받지 못한 호출도 남긴다. 토큰은 알 수 없어 0 이다.

    `empty_body` 는 모델을 부르지 않은 것이라 남기지 않는다 — 부르지 않은 호출을 기록하면
    호출 수가 실제보다 많아진다. `parts_mismatch` 는 모델이 답한 뒤의 거절이라 그 호출은 이미
    남았다.
    """
    if exc.reason in ("empty_body", "parts_mismatch"):
        return
    record_call(
        conn,
        feature=CLASSIFY,
        usage=Usage(
            provider=provider,
            model=model,
            input_tokens=0,
            output_tokens=0,
            total_tokens=0,
            latency_ms=0,
        ),
        ok=False,
        error=f"{exc.reason}: {exc}",
        rules_version=rules_version,
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


_run = ClassifyRun()


def get_classify_run() -> ClassifyRun:
    """앱이 쓰는 분류 실행 하나. 테스트는 이 의존성을 갈아끼운다."""
    return _run
