"""같은 회사의 이름이 하나로 나가는가 (LC-3733)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app import companies, db
from app.deliver.spring import with_company_names


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    connection = db.connect(tmp_path / "jobs.db")
    db.migrate_up(connection)
    return connection


def test_legal_form_and_spacing_resolve_to_one_name(conn: sqlite3.Connection) -> None:
    assert companies.register(conn, None, "(주)이삼오구") == "이삼오구"
    assert companies.resolve(conn, "이삼 오구 주식회사") == "이삼오구"
    assert [one.name for one in companies.list_all(conn)] == ["이삼오구"]


def test_merge_keeps_alias_and_moves_logo(conn: sqlite3.Connection) -> None:
    companies.ensure(conn, "클래스101")
    companies.ensure(conn, "class101")
    companies.set_logo_url(conn, "class101", "https://logo.test/a.png")

    assert companies.merge(conn, "class101", "클래스101") == "클래스101"

    assert companies.resolve(conn, "(주)CLASS101") == "클래스101"
    assert companies.logo_of(conn, "Class 101") == "https://logo.test/a.png"
    assert [one.name for one in companies.list_all(conn)] == ["클래스101"]


def test_merge_back_does_not_loop(conn: sqlite3.Connection) -> None:
    companies.ensure(conn, "클래스101")
    companies.ensure(conn, "class101")
    companies.merge(conn, "class101", "클래스101")

    companies.merge(conn, "클래스101", "class101")

    assert companies.resolve(conn, "클래스101") == "class101"
    assert companies.resolve(conn, "class101") == "class101"


def test_legacy_rows_are_listed_as_lookalikes(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO companies (name) VALUES ('(주)이삼오구')")
    conn.execute("INSERT INTO companies (name) VALUES ('이삼오구')")

    assert companies.lookalikes(conn) == {"(주)이삼오구": "이삼오구"}


def test_delivery_body_uses_resolved_names(conn: sqlite3.Connection) -> None:
    companies.ensure(conn, "이삼오구")

    body = with_company_names(
        conn, {"companyName": "(주)이삼오구", "parentCompanyName": "이삼오구"}
    )

    assert body == {"companyName": "이삼오구", "parentCompanyName": None}
