-- 상시 채용 마감 여부 확인의 공고별 마지막 판정 (2026-12-15, LC-3756). 판정을 남기지 않아 '모르겠음'
-- 공고가 매일 같은 이유로 다시 잡히는지, 새로 생긴 것인지 가릴 수 없었다. 공고마다 한 줄이고 확인할
-- 때마다 덮어쓴다. `unknown_since` 는 '모르겠음' 이 이어지기 시작한 때이고 다른 판정이 나오면 비운다.
-- 읽고 쓰는 곳은 `app/source_check/history.py` 하나다.

-- migrate:up
CREATE TABLE source_check_results (
    job_id        INTEGER PRIMARY KEY,
    source_url    TEXT NOT NULL,
    status        TEXT NOT NULL,
    reason        TEXT NOT NULL,
    unknown_count INTEGER NOT NULL DEFAULT 0,
    unknown_since TEXT,
    checked_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- migrate:down
DROP TABLE source_check_results;
