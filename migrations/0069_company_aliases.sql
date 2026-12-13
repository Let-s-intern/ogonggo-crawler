-- 같은 회사를 다르게 적는 이름 (2026-12-13, LC-3733). `클래스101` 과 `class101` 처럼 글자가 달라
-- 법인 표기·띄어쓰기를 걷어도 못 잇는 이름을 운영자가 회사 화면에서 합치면 여기에 남는다.
-- 견주는 값은 `app.companies.name_key` 이고, 읽고 쓰는 곳은 `app/companies.py` 하나다.

-- migrate:up
CREATE TABLE company_aliases (
    alias_key  TEXT PRIMARY KEY,
    alias      TEXT NOT NULL,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- migrate:down
DROP TABLE company_aliases;
