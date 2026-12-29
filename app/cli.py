"""운영 명령. 마이그레이션, 오공고에 이미 보낸 공고의 원문 채우기, 밀린 공고의 품질 검사와 짧은
본문 다시 읽기가 있다.

python -m app.cli migrate up
python -m app.cli migrate down --steps 1
python -m app.cli migrate status
python -m app.cli spring backfill-source-html [--after-job-id 0]
python -m app.cli gate backlog [--run] [--limit 50]
python -m app.cli enrich backlog [--run] [--limit 30]
python -m app.cli discard off-target [--run]
python -m app.cli discard career-over [--run]
python -m app.cli discard senior [--run]
python -m app.cli failures report [--bucket agent] [--limit 5]
python -m app.cli failures try --report r.json --workflow-id 3 [--selectors new.json] [--render]
python -m app.cli failures page --report r.json --workflow-id 3 [--render] [--url 상세주소]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from app import db, discard
from app.classify import gate
from app.classify.batch import ClassifyProgress, classify_ids, recheck_ids
from app.crawler import enrich
from app.deliver import spring


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.cli")
    sub = parser.add_subparsers(dest="group", required=True)
    migrate = sub.add_parser("migrate", help="스키마 마이그레이션")
    migrate_sub = migrate.add_subparsers(dest="action", required=True)
    migrate_sub.add_parser("up", help="미적용 마이그레이션을 전부 적용")
    down = migrate_sub.add_parser("down", help="마지막 마이그레이션부터 역적용")
    down.add_argument("--steps", type=int, default=1)
    migrate_sub.add_parser("status", help="버전별 적용 여부")
    spring_parser = sub.add_parser("spring", help="오공고 전송")
    spring_sub = spring_parser.add_subparsers(dest="action", required=True)
    backfill = spring_sub.add_parser(
        "backfill-source-html", help="이미 보낸 공고에 원문만 채운다 (LC-3456)"
    )
    backfill.add_argument("--after-job-id", type=int, default=0, help="이 오공고 id 다음부터")
    gate_parser = sub.add_parser("gate", help="품질 검사 (app/classify/gate.py)")
    gate_sub = gate_parser.add_subparsers(dest="action", required=True)
    pending = gate_sub.add_parser(
        "backlog", help="이미 분류된 공고 중 검사에 걸리는 것을 센다. --run 이면 다시 분류한다"
    )
    pending.add_argument("--run", action="store_true", help="세기만 하지 않고 다시 분류한다")
    pending.add_argument("--limit", type=int, default=50, help="--run 이 한 번에 도는 공고 수")
    enrich_parser = sub.add_parser("enrich", help="짧은 본문 다시 읽기 (app/crawler/enrich.py)")
    enrich_sub = enrich_parser.add_subparsers(dest="action", required=True)
    short = enrich_sub.add_parser(
        "backlog", help="본문이 짧은 공고를 센다. --run 이면 다시 읽고 다시 분류한다"
    )
    short.add_argument("--run", action="store_true", help="세기만 하지 않고 다시 읽는다")
    short.add_argument("--limit", type=int, default=30, help="--run 이 한 번에 여는 공고 수")
    discard_parser = sub.add_parser("discard", help="공고 폐기 (app/discard.py)")
    discard_sub = discard_parser.add_subparsers(dest="action", required=True)
    off = discard_sub.add_parser(
        "off-target", help="분류가 직군을 대상 밖으로 정한 공고를 센다. --run 이면 폐기한다"
    )
    off.add_argument("--run", action="store_true", help="세기만 하지 않고 폐기한다")
    career = discard_sub.add_parser(
        "career-over", help="최소 경력이 대상보다 긴 공고를 센다. --run 이면 폐기한다"
    )
    career.add_argument("--run", action="store_true", help="세기만 하지 않고 폐기한다")
    senior = discard_sub.add_parser(
        "senior", help="제목이 팀장·시니어급인 공고를 센다. --run 이면 폐기한다"
    )
    senior.add_argument("--run", action="store_true", help="세기만 하지 않고 폐기한다")
    check_parser = sub.add_parser(
        "source-check", help="상시 채용 마감 여부 확인 (app/source_check/)"
    )
    check_sub = check_parser.add_subparsers(dest="action", required=True)
    check_run = check_sub.add_parser(
        "run",
        help="원문을 열어 판정만 보여 준다. --close 면 마감으로 나온 공고를 오공고에서 마감한다",
    )
    check_run.add_argument("--close", action="store_true", help="판정만 하지 않고 마감한다")
    check_run.add_argument("--limit", type=int, default=20, help="볼 공고 수 (기본 20)")
    failures = sub.add_parser("failures", help="멈춘 수집 목록과 재현 (app/self_heal.py)")
    failures_sub = failures.add_subparsers(dest="action", required=True)
    listed = failures_sub.add_parser("report", help="마지막 수집이 실패한 사이트를 JSON 으로 낸다")
    listed.add_argument("--bucket", choices=["agent", "retry", "human"], default=None)
    listed.add_argument("--limit", type=int, default=0, help="0 이면 전부")
    attempt = failures_sub.add_parser(
        "try", help="목록의 사이트 하나를 빈 DB 에서 시험 수집한다. 운영 DB 는 건드리지 않는다"
    )
    attempt.add_argument("--report", required=True, help="failures report 가 낸 JSON 파일")
    attempt.add_argument("--workflow-id", type=int, required=True)
    attempt.add_argument("--selectors", default="", help="저장된 것 대신 쓸 셀렉터 JSON 파일")
    attempt.add_argument("--render", action="store_true", help="목록과 상세를 브라우저로 읽는다")
    page = failures_sub.add_parser(
        "page", help="그 사이트의 목록(또는 --url) 페이지를 받아 --report 옆에 HTML 로 남긴다"
    )
    page.add_argument("--report", required=True, help="failures report 가 낸 JSON 파일")
    page.add_argument("--workflow-id", type=int, required=True)
    page.add_argument("--render", action="store_true", help="브라우저로 그린 HTML 을 받는다")
    page.add_argument("--url", default="", help="비우면 목록 주소")
    parser.add_argument("--database", default=None, help="기본값은 DATABASE_PATH")

    args = parser.parse_args(argv)
    if args.group == "failures" and args.action == "try":
        return _failure_try(args.report, args.workflow_id, args.selectors, render=args.render)
    if args.group == "failures" and args.action == "page":
        return _failure_page(args.report, args.workflow_id, render=args.render, url=args.url)
    conn = db.connect(args.database)
    try:
        if args.group == "spring":
            return _backfill(conn, args.after_job_id)
        if args.group == "gate":
            return _gate_backlog(conn, run=args.run, limit=args.limit)
        if args.group == "enrich":
            return _enrich_backlog(conn, run=args.run, limit=args.limit)
        if args.group == "discard":
            if args.action == "career-over":
                return _discard_career_over(conn, run=args.run)
            if args.action == "senior":
                return _discard_senior(conn, run=args.run)
            return _discard_off_target(conn, run=args.run)
        if args.group == "source-check":
            return _source_check(conn, close=args.close, limit=args.limit)
        if args.group == "failures":
            return _failure_report(conn, bucket=args.bucket, limit=args.limit)
        if args.action == "up":
            applied = db.migrate_up(conn)
            print("적용됨: " + (", ".join(applied) if applied else "없음 (이미 최신)"))
        elif args.action == "down":
            reverted = db.migrate_down(conn, steps=args.steps)
            print("역적용됨: " + (", ".join(reverted) if reverted else "없음"))
        else:
            for version, state in db.migration_status(conn):
                print(f"{version}\t{state}")
    finally:
        conn.close()
    return 0


def _backfill(conn: sqlite3.Connection, after_job_id: int) -> int:
    result = asyncio.run(spring.backfill_source_html(conn, after_job_id=after_job_id))
    if result.reason:
        print(result.reason)
        return 1
    print(
        f"보냄 {result.sent}건, 원문 없음 {result.empty}건, 오공고에 없음 {result.missing}건,"
        f" 실패 {result.failed}건"
    )
    for error in result.errors:
        print(error)
    return 1 if result.failed else 0


def _gate_backlog(conn: sqlite3.Connection, *, run: bool, limit: int) -> int:
    """쌓인 공고를 검사한다. 처음 켤 때 밀린 공고용이다 — 새 공고는 분류 끝에서 검사가 돈다.

    서버의 분류 자리(`ClassifyRun`)는 다른 프로세스라 잡지 못한다. 서버가 분류하는 동안 돌리면
    같은 공고를 두 번 분류할 수 있다.
    """
    picked = gate.backlog(conn, spring.local_now())
    print(f"검사에 걸린 공고 {len(picked)}건")
    for name, label in gate.REASONS.items():
        print(f"  {label}: {sum(name in hit for hit in picked.values())}건")
    if not run or not picked:
        return 0
    progress = ClassifyProgress()
    targets = asyncio.run(recheck_ids(conn, list(picked)[: max(1, limit)], progress))
    asyncio.run(spring.deliver_after_classify(conn, None))
    print(
        f"다시 분류 {progress.rechecked}/{len(targets)}건, 실패 {progress.failed}건,"
        f" 호출 {progress.calls}회, 토큰 {progress.total_tokens}"
    )
    for error in progress.errors:
        print(error)
    return 1 if progress.failed else 0


def _enrich_backlog(conn: sqlite3.Connection, *, run: bool, limit: int) -> int:
    """쌓인 짧은 공고를 다시 읽고, 갈아 끼운 공고를 다시 분류한다. 새 공고는 매일 수집이 본다.

    다시 분류는 새 공고와 같은 길이다 — 끝에 품질 검사가 돌고 통과한 공고를 보낸다. 서버의 분류
    자리(`ClassifyRun`)는 다른 프로세스라 잡지 못한다. 서버가 분류하는 동안 돌리면 같은 공고를 두
    번 분류할 수 있다.
    """
    picked = enrich.short_ids(conn)
    print(f"본문이 짧은 공고 {len(picked)}건")
    if not run or not picked:
        return 0
    results = asyncio.run(enrich.enrich_ids(conn, picked[: max(1, limit)]))
    for outcome in (enrich.ENRICHED, enrich.UNCHANGED, enrich.ERROR):
        print(f"  {outcome}: {sum(result.outcome == outcome for result in results)}건")
    enriched = [result.raw_job_id for result in results if result.outcome == enrich.ENRICHED]
    if not enriched:
        return 0
    progress = asyncio.run(classify_ids(conn, enriched, ClassifyProgress(), recheck=True))
    print(f"다시 분류 {progress.processed}/{len(enriched)}건, 실패 {progress.failed}건")
    for error in progress.errors:
        print(error)
    return 1 if progress.failed else 0


def _discard_career_over(conn: sqlite3.Connection, *, run: bool) -> int:
    """쌓인 공고 중 최소 경력이 대상보다 긴 것을 폐기한다. 새 공고는 분류 끝에서 버린다."""
    picked = discard.career_over_ids(conn)
    print(f"최소 경력이 대상보다 긴 공고 {len(picked)}건")
    if not run or not picked:
        return 0
    raw, normalized, _ = discard.discard(conn, picked, reason=discard.CAREER_OVER)
    print(f"폐기: 수집 건 {raw}건, 정규화 행 {normalized}건")
    return 0


def _discard_senior(conn: sqlite3.Connection, *, run: bool) -> int:
    """쌓인 공고 중 제목이 팀장·시니어급인 것을 폐기한다. 새 공고는 수집에서 거른다."""
    picked = discard.senior_ids(conn)
    print(f"팀장·시니어급 공고 {len(picked)}건")
    if not run or not picked:
        return 0
    raw, normalized, _ = discard.discard(conn, picked, reason=discard.SENIOR)
    print(f"폐기: 수집 건 {raw}건, 정규화 행 {normalized}건")
    return 0


def _discard_off_target(conn: sqlite3.Connection, *, run: bool) -> int:
    """쌓인 공고 중 분류가 직군을 대상 밖으로 정한 것을 폐기한다. 새 공고는 분류 끝에서 버린다.

    폐기한 공고는 다시 수집되지 않는다. 대상 직군을 바꾼 직후라면 먼저 세어 보고 돌린다.
    """
    picked = discard.off_target_ids(conn)
    print(f"대상 직군 밖 공고 {len(picked)}건")
    if not run or not picked:
        return 0
    raw, normalized, _ = discard.discard(conn, picked, reason=discard.OFF_TARGET)
    print(f"폐기: 수집 건 {raw}건, 정규화 행 {normalized}건")
    return 0


def _source_check(conn: sqlite3.Connection, *, close: bool, limit: int) -> int:
    from app.source_check import runner

    result = asyncio.run(runner.run_once(conn, close=close, limit=limit, report=False))
    for item in result.checked:
        mark = " (마감 실패: " + item.close_error + ")" if item.close_error else ""
        print(
            f"{item.verdict.status}\t{item.target.job_id}\t{item.target.source}"
            f"\t{item.target.source_url}\t{item.verdict.reason}{mark}"
        )
    print("\n".join(runner.report_lines(result)))
    return 1 if result.reason else 0


def _failure_report(conn: sqlite3.Connection, *, bucket: str | None, limit: int) -> int:
    from app import self_heal

    items = self_heal.report(conn)
    if bucket:
        items = [item for item in items if item["bucket"] == bucket]
    if limit > 0:
        items = items[:limit]
    print(json.dumps(items, ensure_ascii=False, indent=2))
    return 0


def _reported(report_path: str, workflow_id: int) -> dict[str, Any] | None:
    items = json.loads(Path(report_path).read_text(encoding="utf-8"))
    for item in items:
        if item["workflow_id"] == workflow_id:
            return dict(item)
    print(f"목록에 workflow {workflow_id} 가 없다")
    return None


def _failure_page(report_path: str, workflow_id: int, *, render: bool, url: str) -> int:
    from app import self_heal
    from app.crawler.fetcher import FetchError
    from app.crawler.playwright import PLAYWRIGHT, STATIC

    item = _reported(report_path, workflow_id)
    if item is None:
        return 2
    name = f"page-{workflow_id}-{'detail' if url else 'list'}{'-render' if render else ''}"
    try:
        paths = asyncio.run(
            self_heal.save_page(
                url or str(item["list_url"]),
                PLAYWRIGHT if render else STATIC,
                Path(report_path).parent,
                name,
            )
        )
    except FetchError as exc:
        print(f"받지 못했다: {exc}")
        return 1
    for path in paths:
        print(f"{path} {path.stat().st_size}바이트")
    return 0


def _failure_try(
    report_path: str, workflow_id: int, selectors_path: str, *, render: bool = False
) -> int:
    from app import self_heal
    from app.crawler.playwright import PLAYWRIGHT

    item = _reported(report_path, workflow_id)
    if item is None:
        return 2
    if render:
        item.update(list_mode=PLAYWRIGHT, detail_mode=PLAYWRIGHT)
    selectors = Path(selectors_path).read_text(encoding="utf-8") if selectors_path else ""
    with tempfile.TemporaryDirectory() as folder:
        passed, detail = asyncio.run(
            self_heal.reproduce(item, str(Path(folder) / "try.db"), selectors_json=selectors)
        )
    print(("통과 " if passed else "실패 ") + detail)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
