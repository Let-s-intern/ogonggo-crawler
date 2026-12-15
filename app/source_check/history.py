"""공고별 마지막 판정 (`source_check_results`, LC-3756).

'모르겠음' 은 마감하지 않으니 그 공고는 다음 바퀴에 다시 대상이 된다. 판정을 남기지 않으면 매일
보고되는 '모르겠음' 이 어제와 같은 공고인지 새로 생긴 것인지 알 수 없다. 그래서 공고마다 마지막
판정과 '모르겠음' 이 몇 번째 이어지는지를 남긴다. 시각은 UTC(`datetime('now')`) 다.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from app.source_check.judge import UNKNOWN, Verdict


@dataclass(frozen=True)
class Streak:
    """'모르겠음' 이 이어진 횟수와 이어진 날수. 다른 판정이면 둘 다 0 이다."""

    count: int
    days: float


def record(conn: sqlite3.Connection, job_id: int, source_url: str, verdict: Verdict) -> Streak:
    """판정 하나를 남기고, 그 공고의 '모르겠음' 연속 횟수를 돌려준다."""
    if verdict.status == UNKNOWN:
        conn.execute(
            """
            INSERT INTO source_check_results
                (job_id, source_url, status, reason, unknown_count, unknown_since)
            VALUES (?, ?, ?, ?, 1, datetime('now'))
            ON CONFLICT (job_id) DO UPDATE SET
                source_url = excluded.source_url,
                reason = excluded.reason,
                unknown_count = CASE WHEN status = ? THEN unknown_count + 1 ELSE 1 END,
                unknown_since = CASE WHEN status = ? THEN unknown_since ELSE datetime('now') END,
                status = excluded.status,
                checked_at = datetime('now')
            """,
            (job_id, source_url, verdict.status, verdict.reason, UNKNOWN, UNKNOWN),
        )
    else:
        conn.execute(
            """
            INSERT INTO source_check_results (job_id, source_url, status, reason)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (job_id) DO UPDATE SET
                source_url = excluded.source_url,
                status = excluded.status,
                reason = excluded.reason,
                unknown_count = 0,
                unknown_since = NULL,
                checked_at = datetime('now')
            """,
            (job_id, source_url, verdict.status, verdict.reason),
        )
    conn.commit()
    row = conn.execute(
        "SELECT unknown_count, julianday('now') - julianday(unknown_since)"
        " FROM source_check_results WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    return Streak(int(row[0]), float(row[1] or 0))
