"""회사 행을 읽고 쓴다. `companies` 하나만 건드린다.

`app/settings.py` 와 같은 자리의 모듈이다 — 표 하나를 가진 저장소이고, 그 표에 쓰는 코드는
여기 말고 없다. 정규화도 화면도 이 함수들을 지나간다.

## 이름이 신원이다

로고를 공고에 잇는 값은 `normalized_jobs.company_name` 와 이 표의 `name` 이다. 그래서 이름이
유일하고(`migrations/0020_companies.sql`), 함수도 전부 이름으로 한 건을 찾는다. id 로 찾는
길을 따로 두면 같은 회사를 가리키는 방법이 둘이 되고, 화면과 정규화가 서로 다른 쪽을 쓴다.

`삼성전기` 와 `삼성전기(주)` 는 DB 가 다른 이름으로 본다. 그 둘을 같은 이름으로 만드는 것은
`resolve` 다 (LC-3733). 글자가 다른 이름은 `company_aliases` 가 잇는다.

## 행은 정규화가 만든다

`register` 를 부르는 자리는 `app/normalize/engine.py` 의 `insert_normalized` 하나다. 공고가
`normalized_jobs` 에 들어갈 때 그 회사의 행이 없으면 로고가 빈 행이 생긴다. 자동으로 만들지
않으면 운영자가 회사명을 화면에서 손으로 다시 치게 되고, 오타 하나면 그 로고는 어느 공고에도
붙지 않는다 (`.claude/tasks/todo/prd-fields-and-logo.md` 4장).

## 지우는 함수가 없다

합치기(`merge`)가 합쳐진 쪽 행을 지우는 것만 예외다.

공고가 다 사라진 회사도 행이 남는다. 지우는 것은 운영자가 한다 —
`.claude/tasks/todo/prd-fields-and-logo.md` 4장의 결정이다. 자동으로 지우면 목록이 잠깐 빈
사이에 운영자가 올려 둔 로고 주소가 함께 사라지고, 그 파일은 저장소에 남아 아무도 찾지 못한다.

## 로고를 여기서 검사하지 않는다

`set_logo_url` 은 받은 주소를 그대로 적는다. 무엇을 받을지(파일 형식과 크기 상한)는 올리는
화면이 정한다. 빈 값은 NULL 이다 — 로고를 지우는 길이 그것 하나여야 화면이 "지움" 을 따로
만들지 않는다.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass


class CompanyNotFoundError(LookupError):
    """그 이름의 회사 행이 없다. 만드는 것은 정규화가 하고, 쓰기는 있는 행에만 한다."""


class CompanyNameError(ValueError):
    """이름이 비어 있다. 이름 없는 회사 행은 어느 공고와도 이어지지 않는다."""


@dataclass(frozen=True)
class Company:
    """회사 한 행. 화면이 그리는 값 전부다."""

    id: int
    name: str
    # 그 회사의 모회사. 이름이 곧 모회사면 NULL 이다 — 자기 자신을 모회사로 적지 않는다
    parent_name: str | None = None
    # 운영자가 올린 로고의 공개 주소. 행이 만들어질 때는 비어 있다
    logo_url: str | None = None


def ensure(conn: sqlite3.Connection, name: str, parent_name: str | None = None) -> bool:
    """그 이름의 행이 있게 한다. 새로 만들었으면 참이다.

    이미 있으면 한 글자도 고치지 않는다. 정규화는 공고를 넣을 때마다 이 함수를 부르므로,
    있는 행을 덮게 두면 운영자가 화면에서 고친 모회사 이름이 다음 수집에 도로 덮인다.
    """
    cleaned = resolve(conn, name)
    if not cleaned:
        raise CompanyNameError("회사명이 비어 있다")
    parent = resolve(conn, parent_name or "")
    cursor = conn.execute(
        """
        INSERT INTO companies (name, parent_name) VALUES (?, ?)
        ON CONFLICT (name) DO NOTHING
        """,
        (cleaned, parent or None),
    )
    return cursor.rowcount == 1


def register(
    conn: sqlite3.Connection, company_name: str | None, parent_company_name: str | None
) -> str | None:
    """정규화가 확정한 두 칸으로 회사 행을 보장한다. 공고가 이어질 이름을 돌려준다.

    **공고가 이어지는 이름은 자회사가 있으면 자회사, 없으면 모회사다.** 로고는 공고에 나오는
    회사에 붙어야 하고, 삼성 채용 사이트에서 삼성SDS 공고에 붙을 로고는 삼성SDS 의 것이다.
    자회사를 말하지 않는 사이트(토스·우아한형제들)는 모회사가 곧 그 회사라 그 이름으로
    행이 생긴다. 돌려주는 값이 이것이다 — 정규화가 `normalized_jobs.company_name` 를 채울 이름은
    이 값이 아니라 여전히 자회사 칸 그대로다(호출부를 본다).

    **모회사도 자회사와 별개로 자기 행을 갖는다.** 자회사가 있어도 모회사 이름의 행을 함께
    보장한다 — 안 그러면 삼성전기·삼성SDS 처럼 자회사만 계속 등록되는 사이트에서 "삼성" 이라는
    이름의 행이 영영 생기지 않고, 회사 화면에서 모회사 로고를 걸 자리가 없다
    (2026-08-29 결정). 모회사 행의 `parent_name` 은 항상 비운다 — 모회사 위에 또 모회사를
    적을 자리가 아니다.

    둘 다 비어 있으면 아무것도 만들지 않고 None 이다. 이름 없는 회사 행은 어느 공고와도
    이어지지 않는다.
    """
    subsidiary = resolve(conn, company_name or "")
    parent = resolve(conn, parent_company_name or "")
    name = subsidiary or parent
    if not name:
        return None
    if parent and parent != subsidiary:
        # 자회사 행보다 먼저 만든다. 순서가 결과를 바꾸지는 않지만, 모회사가 먼저 있어야
        # 화면에서 "이 자회사의 모회사가 실제로 존재한다" 는 것이 항상 참이 된다
        ensure(conn, parent, None)
    ensure(conn, name, None if parent == name else parent or None)
    return name


# 같은 회사를 다르게 적는 말. 걷어내고 견준다
# 전각 괄호(`（주）`)는 고용24 회사명에 자주 나온다 (2026-11-18)
_LEGAL_FORMS = ("주식회사", "유한회사", "(주)", "（주）", "㈜", "(유)", "（유）")


def name_key(name: str) -> str:
    """표기 차이를 걷어낸 이름. `삼성전기(주)` 와 `삼성 전기` 가 같은 값이 된다."""
    text = name.casefold()
    for form in _LEGAL_FORMS:
        text = text.replace(form, "")
    return "".join(char for char in text if char.isalnum())


def resolved_key_sql(name_sql: str) -> str:
    """회사명을 읽는 SQL 식을 대표 이름의 비교 키로 바꾼다. 빈 이름의 키는 NULL이다."""
    key = f"nullif(company_key({name_sql}), '')"
    return (
        "coalesce((SELECT company_key(ca.name) FROM company_aliases ca"
        f" WHERE ca.alias_key = {key}), {key})"
    )


def resolve(conn: sqlite3.Connection, name: str) -> str:
    """입력된 이름의 대표 이름. 오공고로 나가는 회사명은 모두 이 함수를 지난다 (LC-3733).

    2026-12-13 결정. 같은 회사가 `클래스101`·`(주)클래스101`, `이삼오구`·`(주)이삼오구` 처럼 갈려
    나갔다. 사이트 등록·공고 직접 입력·사람 보정·계열사 판독이 저마다 손으로 친 글자였다.

    1. 운영자가 합친 이름(`company_aliases`)이면 합친 회사다
    2. 법인 표기·띄어쓰기·대소문자·기호만 다른 회사 행이 있으면 그 이름이다. 먼저 등록된 것이 이긴다
    3. 없으면 받은 이름이다

    어느 쪽이든 법인 표기는 뗀다. 읽기 전용이다.
    """
    cleaned = name.strip()
    key = name_key(cleaned)
    if not key:
        return cleaned
    alias = conn.execute("SELECT name FROM company_aliases WHERE alias_key = ?", (key,)).fetchone()
    if alias is not None:
        return str(alias["name"])
    return _pick(_same_key(conn, key), cleaned)


def _pick(same: list[str], typed: str) -> str:
    """같은 회사 행 중 대표 이름. 법인 표기가 없는 것이 먼저이고 그다음은 먼저 등록된 것이다."""
    plain = next((one for one in same if not _has_legal_form(one)), None)
    return plain or _strip_legal_form(same[0] if same else typed)


def _same_key(conn: sqlite3.Connection, key: str) -> list[str]:
    """견주는 값이 같은 회사 행의 이름. 먼저 등록된 순이다."""
    rows = conn.execute("SELECT name FROM companies ORDER BY id").fetchall()
    return [str(row["name"]) for row in rows if name_key(str(row["name"])) == key]


def _has_legal_form(name: str) -> bool:
    return any(form in name for form in _LEGAL_FORMS)


def _strip_legal_form(name: str) -> str:
    text = name
    for form in _LEGAL_FORMS:
        text = text.replace(form, " ")
    return " ".join(text.split()) or name


def logo_of(conn: sqlite3.Connection, name: str) -> str | None:
    """그 회사의 로고. 표기만 다른 옛 행에 올려 둔 로고도 찾는다. 없으면 None 이다.

    읽기 전용이다.
    """
    wanted = resolve(conn, name)
    key = name_key(wanted)
    if not key:
        return None
    for one in (wanted, *_same_key(conn, key)):
        found = read(conn, one)
        if found is not None and found.logo_url:
            return found.logo_url
    return None


def merge(conn: sqlite3.Connection, source: str, target: str) -> str:
    """`source` 를 `target` 회사에 합친다. 합친 회사의 이름을 돌려준다.

    `source` 는 별칭으로 남아 그 뒤에 들어오는 같은 이름도 `target` 이 된다. 회사 행을 지우는 길은
    이것 하나다 — 남겨 두면 공고 0건인 같은 회사가 목록에 둘로 보인다. 로고는 `target` 에 없을 때
    옮긴다. 사이트의 회사 이름과 계열사의 모회사 이름도 함께 바꾼다. 공고를 다시 정규화하는 것은
    부른 쪽의 일이다.
    """
    old = read(conn, source)
    if old is None:
        raise CompanyNotFoundError(f"회사 행이 없다: {source.strip()!r}")
    wanted = target.strip()
    if not name_key(wanted):
        raise CompanyNameError("합칠 회사명이 비어 있다")
    new = read(conn, wanted)
    into = new.name if new is not None else resolve(conn, wanted)
    if into == old.name and name_key(wanted) != name_key(old.name):
        # 전에 이 회사에 합친 이름으로 거꾸로 합친다. 별칭을 풀고 적은 이름을 쓴다
        into = _strip_legal_form(wanted)
    if into == old.name:
        raise CompanyNameError("같은 회사다")
    conn.execute(
        "INSERT OR IGNORE INTO companies (name, parent_name) VALUES (?, ?)",
        (into, None if old.parent_name == into else old.parent_name),
    )
    conn.execute("UPDATE company_aliases SET name = ? WHERE name = ?", (into, old.name))
    # 합친 쪽을 가리키던 옛 별칭이 있으면 되돌아가지 않게 지운다
    conn.execute("DELETE FROM company_aliases WHERE alias_key = ?", (name_key(into),))
    conn.execute(
        """
        INSERT INTO company_aliases (alias_key, alias, name) VALUES (?, ?, ?)
        ON CONFLICT (alias_key) DO UPDATE SET alias = excluded.alias, name = excluded.name
        """,
        (name_key(old.name), old.name, into),
    )
    if old.logo_url:
        conn.execute(
            "UPDATE companies SET logo_url = ? WHERE name = ? AND coalesce(logo_url, '') = ''",
            (old.logo_url, into),
        )
    conn.execute("UPDATE companies SET parent_name = ? WHERE parent_name = ?", (into, old.name))
    conn.execute("UPDATE companies SET parent_name = NULL WHERE parent_name = name")
    conn.execute(
        "UPDATE crawlers SET default_company = ? WHERE default_company = ?", (into, old.name)
    )
    conn.execute("DELETE FROM companies WHERE name = ?", (old.name,))
    return into


def lookalikes(conn: sqlite3.Connection) -> dict[str, str]:
    """대표 이름이 자기와 다른 회사 행. 이름 → 합칠 대상 이름이다. 읽기 전용이다.

    `resolve` 를 행마다 부르면 행 수의 제곱만큼 견주므로 한 번에 묶는다.
    """
    groups: dict[str, list[str]] = {}
    for row in conn.execute("SELECT name FROM companies ORDER BY id"):
        groups.setdefault(name_key(str(row["name"])), []).append(str(row["name"]))
    found: dict[str, str] = {}
    for key, names in groups.items():
        into = _pick(names, names[0])
        if key and len(names) > 1:
            found.update({name: into for name in names if name != into})
    return found


def list_all(conn: sqlite3.Connection) -> list[Company]:
    """모든 회사. 이름 순이다. 읽기 전용이다.

    공고 수로 줄 세우는 것은 화면이 한다. 그 셈은 `normalized_jobs` 를 함께 읽어야 하는데,
    이 모듈이 그 표를 읽기 시작하면 회사 하나를 고치는 일과 공고를 세는 일이 한 자리에 섞인다.
    """
    rows = conn.execute(
        "SELECT id, name, parent_name, logo_url FROM companies ORDER BY name"
    ).fetchall()
    return [_from_row(row) for row in rows]


def read(conn: sqlite3.Connection, name: str) -> Company | None:
    """그 이름의 회사. 없으면 None 이다. 읽는 김에 만들지 않는다."""
    row = conn.execute(
        "SELECT id, name, parent_name, logo_url FROM companies WHERE name = ?", (name.strip(),)
    ).fetchone()
    return None if row is None else _from_row(row)


def set_logo_url(conn: sqlite3.Connection, name: str, logo_url: str | None) -> Company:
    """로고 주소를 적는다. 빈 값이면 지운다. 행이 없으면 `CompanyNotFoundError` 다."""
    return _update(conn, name, "logo_url", (logo_url or "").strip() or None)


def set_parent_name(conn: sqlite3.Connection, name: str, parent_name: str | None) -> Company:
    """모회사 이름을 적는다. 빈 값이면 지운다. 행이 없으면 `CompanyNotFoundError` 다."""
    return _update(conn, name, "parent_name", (parent_name or "").strip() or None)


def _update(conn: sqlite3.Connection, name: str, column: str, value: str | None) -> Company:
    """칸 하나를 고치고 갱신 시각을 적는다. 컬럼 이름은 이 모듈 안에서만 온다."""
    cleaned = name.strip()
    cursor = conn.execute(
        f"UPDATE companies SET {column} = ?, updated_at = datetime('now') WHERE name = ?",
        (value, cleaned),
    )
    if cursor.rowcount == 0:
        raise CompanyNotFoundError(f"회사 행이 없다: {cleaned!r}")
    updated = read(conn, cleaned)
    if updated is None:  # pragma: no cover - 방금 고친 행이 사라지는 경로는 없다
        raise CompanyNotFoundError(f"회사 행이 없다: {cleaned!r}")
    return updated


def _from_row(row: sqlite3.Row) -> Company:
    return Company(
        id=int(row["id"]),
        name=str(row["name"]),
        parent_name=None if row["parent_name"] is None else str(row["parent_name"]),
        logo_url=None if row["logo_url"] is None else str(row["logo_url"]),
    )


def forms(name: str) -> list[str]:
    """법인 표기만 다른 같은 회사 이름들. 받은 이름이 맨 앞이다.

    2026-11-18 결정. 오공고 전송의 중복 판정(`app/deliver/spring.py` 의 `DUPLICATE_SQL`)이 회사
    칸 인덱스를 타고 `이삼오구` 와 `(주)이삼오구` 를 같은 회사로 찾게 한다. `name_key` 로 견주면
    모든 행을 읽어야 해서 이름을 늘어놓는다. 띄어쓰기가 다른 이름(`삼성 전기`)은 여기 없다.
    """
    cleaned = name.strip()
    core = cleaned
    for form in _LEGAL_FORMS:
        core = core.replace(form, "")
    core = core.strip()
    if not core:
        return [cleaned]
    spelled = [cleaned, core]
    for form in ("(주)", "（주）", "㈜", "주식회사"):
        spelled += [f"{form}{core}", f"{form} {core}", f"{core}{form}", f"{core} {form}"]
    return list(dict.fromkeys(spelled))
