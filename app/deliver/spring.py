"""정규화한 공고를 오공고(Spring) 관리자 API 로 등록한다 (2026-09-15 결정).

## 새 공고만 등록한다

보낸 공고가 나중에 바뀌는 일은 드물어 러프하게 처리한다. 아직 보내지 않은 공고만
`POST /api/v1/internal/jobs` 로 등록하고, 받은 공고 id 를 `spring_deliveries` 에 적는다
(`migrations/0036_spring_deliveries.sql`). 보낸 뒤 값이 바뀌어도 다시 보내지 않고, 크롤러에서 지운
공고도 오공고에서 지우지 않는다. 직무마다 나뉜 공고는 주소 끝에 `#번호` 가 붙어 새 공고로 등록된다.

이미 등록된 원문 주소라 409 가 오면 `GET ?sourceUrl=` 로 id 를 찾아 보낸 것으로 적는다 — id 를 적기
전에 크롤러가 죽었거나 DB 를 옮긴 경우다.

## 고른 공고는 이미 보냈어도 교체한다 (2026-10-02 결정)

공고 목록에서 골라 보내기는 이미 보낸 공고면 `PUT /api/v1/internal/jobs/{id}` 로 지금 값으로
교체한다. 마감일을 잘못 읽은 공고를 다시 수집·분류한 뒤 오공고에 반영할 길이 없었다. 오공고 id 는
`spring_deliveries.spring_job_id` 에 있고, 없으면 원문 주소로 찾는다. 교체는 관리자 콘솔에서 고친
값도 덮어쓰므로 사람이 고른 공고만 교체한다 — 분류 뒤 자동 전송은 지금처럼 새 공고만 등록한다.

## 보내지 않는 공고

- 오공고가 반드시 받는 칸(회사명·제목·고용 형태·경력 구분·학력·모집 유형·원문 주소)이 빈 공고. 대개
  아직 분류하지 않은 공고이고, 분류가 끝나면 다음 전송에 들어간다
- **자동 전송은 더 깐깐하다** (2026-09-18 결정). 공고 화면의 기본 정보·모집 조건 칸이 다 차야 보낸다
  (`AUTO_FIELDS`). 최소 경력 연수와 모집 인원은 원문에 없는 일이 많아 보지 않는다. 모회사는 없는
  회사가 많아 보지 않고, 모집 마감은 기간 채용일 때만 본다 — 상시 채용에는 마감일이 없다. 칸이 빈
  공고는 사람이 채우거나 골라 보내기로 보낸다. 골라 보내기와 `지금 보내기` 는 필수 칸만 본다
- 아직 보내지 않았는데 마감 일시가 이미 지난 공고
- **품질 검사에 걸린 공고는 자동 전송하지 않는다** (2026-10-21 결정). AI 재분류를 두 번 해도
  직무·마감일·고용 형태·경력 구분이 비었거나(원문에 상시모집·채용 시 마감이라고 적힌 공고는 마감일이
  비어도 된다, 2026-12-27), 공고 내용이 절반 넘게 비었거나, 경력 공고에 최소
  연수는 있는데 경력 상한을 모르면 확인 필요로 간다 (`app/classify/gate.py`). 골라 보내기는 막지
  않는다
- 제목이 인재 풀 등록·인재 추천 접수인 공고 (2027-01-01, LC-3799). 자동 전송과 `지금 보내기` 만
  막는다. 골라 보내기는 사람이 고른 것이라 막지 않는다
- 세 번 실패한 공고. 마지막 거절 사유는 전달 화면에 남는다
- **임시로 직군·연차를 좁힌다** (2026-10-06 결정). 대상 직군이고 인턴~3년차 공고만 자동 전송·
  `지금 보내기` 로 보낸다 (`target_sql`). 대상 직군은 수집과 같은 설정으로, 공고 목록의 직군 칸에서
  켜고 끈다 (`app/crawler/target_fields.py`). 수집이 먼저 거르지만 애매하면 수집하므로 여기서 한 번
  더 막는다. 골라 보내기는 사람이 고른 것이라 좁히지 않는다
- 오공고에서 지운 직무(방송작가, 웹디자인 등 41개, 2026-10-15 LC-3472)의 공고. 오공고도 더 모으지
  않는다 (`EXCLUDED_ROLES_SQL`). 골라 보내면 같은 직군의 "기타" 직무로 간다
- **이미 보낸 공고와 같은 공고** (2026-10-28, LC-3504). 주소가 달라도 회사·사이트 제목·마감
  일시·나눈 직무 이름이 모두 같으면 보내지 않는다 (`DUPLICATE_SQL`). 제목은 AI 가 지은 제목이
  아니라 사이트에서 읽은 제목이다 — AI 제목은 분류할 때마다 달라질 수 있다. 제목을 아예 빼면
  마감이 같은 한 회사의 다른 공고가 다 겹친다(10/28 오공고 4,475건 중 3,468건). 롯데는 목록 위치가
  주소에 들어 같은 공고가 주소만 바꿔 다시 들어왔고, 회사가 같은 공고를 번호만 바꿔 두 번 올리거나
  AI 가 공고를 나누며 같은 직무를 두 번 낸 일도 있었다. 나눈 직무 이름을 함께 보는 것은 한 공고에서
  직무 이름만 다른 공고(응급의학과·안과)를 살리려는 것이다. 제목이 다른 두 페이지에 같은 직무가
  실린 것(현대백화점 권역 공고와 통합 공고)은 가리지 못한다. 회사·제목·마감·직무 비교는 자동
  전송에 적용한다.
  회사·모회사는 `(주)`·`㈜`·`주식회사` 를 걷고 견주고, 주소가 `http`·`https` 와 `www.` 만 다른
  공고는 회사·제목과 상관없이 같은 공고다 (2026-11-18). 이삼오구가 `www.2359.co.kr` 의
  `(주)이삼오구` 와 `2359.co.kr` 의 `이삼오구` 두 사이트로 등록돼 같은 공고가 두 번 갔다.
  같은 회사(오공고에 보이는 이름)의 공고는 도메인만 달라도 경로·쿼리가 같으면 같은 공고다
  (2026-11-18, LC-3645). 바이트랩·더파운더즈·피알앤디가 채용 솔루션 주소와 자체 도메인 두 사이트로
  등록돼 같은 공고 번호가 두 번 갔다. 주소 비교는 자동과 골라 보내기 양쪽의 새 등록에 적용한다.

## 원문 HTML 도 보낸다 (2026-10-13, LC-3456)

본문 영역 HTML(`raw_jobs.raw_data_json` 의 `body_html`)을 정리해 `sourceHtml` 로 함께 보낸다.
오공고가 공고 상세에 원래 공고처럼 그린다. 정리 규칙은 `app/deliver/source_html.py` 에 있다.
HTML 이 없으면(이 결정 전에 모은 공고, 상세가 API 인 사이트) 본문 글자를 문단으로 감싸 보낸다.
직무별로 나뉜 공고는 같은 원문을 받는다. 판정 근거는 보내지 않는다.

처음에는 AI 가 읽는 원문 글자(`source_text`)를 보냈다(2026-10-12). 본문의 부모 영역까지 편 글자라
옆에 붙은 다른 공고 목록이 섞이고 제목·목록·표가 사라져, 사용자에게 보여 줄 수 없었다.

이미 보낸 공고는 `python -m app.cli spring backfill-source-html` 로 원문만 채운다
(`backfill_source_html`). 교체(PUT)는 운영자가 고친 칸까지 덮으므로 원문만 바꾸는 API 를 쓴다.
HTML 이 없는 공고는 원문 다시 수집으로 HTML 을 담은 뒤 다시 돌리면 HTML 로 바뀐다.

## 목록에서 사라진 상시 채용 공고는 오공고에서 마감한다 (2026-10-28 결정)

목록이 다 보이는 사이트에서 사흘 연달아 사라진 상시 채용 공고는 마감으로 본다
(`app/crawler/sightings.py`). 설정의 `마감 보내기` 가 켜져 있으면 그 공고를 오공고
`POST /api/v1/internal/jobs/{jobId}/close` 로 마감한다 (`deliver_closes`). 직무마다 나뉘어 등록된
공고는 번호마다 보낸다. 오공고에서 지워져 404 가 오면 마감할 것이 없는 것이라 끝난 것으로 적는다.
꺼져 있으면 판정만 남는다 — 판정이 맞는지 먼저 지켜보는 자리다.

마감으로 본 공고는 켜기·끄기와 상관없이 자동 전송하지 않는다. 사이트에서 내려간 공고를 새로
등록하지 않는다. 골라 보내기는 사람이 고른 것이라 막지 않는다.

## 시각

크롤러의 모집 일시는 수집한 사이트의 한국 시각 그대로이고, 오공고도 서울 시각 `LocalDateTime` 이다.
오프셋 없이 `YYYY-MM-DDTHH:MM:SS` 로 보낸다. 마감이 지났는지도 표시 시간대의 지금과 견준다.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from app import companies, job_roles, regions
from app.classify.schema import VALUE_LABELS
from app.config import Settings, get_settings
from app.crawler import target_fields
from app.crawler.seniority import SENIOR_SQL
from app.crawler.talent_pool import TALENT_POOL_SQL
from app.deliver import settings as store
from app.deliver.source_html import clean_html, text_html

logger = logging.getLogger(__name__)

JOBS_PATH = "/api/v1/internal/jobs"
SOURCE_HTML_PATH = JOBS_PATH + "/{job_id}/source-html"
CLOSE_PATH = JOBS_PATH + "/{job_id}/close"
API_KEY_HEADER = "X-Internal-Api-Key"
TIMEOUT_SECONDS = 20.0
# 이만큼 실패한 공고는 더 보내지 않는다. 같은 거절을 분류 때마다 되풀이하지 않는다
MAX_ATTEMPTS = 3

SENT = "sent"
FAILED = "failed"

# 오공고가 비어 있으면 받지 않는 칸
REQUIRED: tuple[str, ...] = (
    "companyName",
    "title",
    "employmentType",
    "experienceType",
    "educationLevel",
    "recruitmentType",
    "sourceUrl",
)

# 본문 칸. 크롤러 칸 이름과 오공고 요청 칸 이름의 짝이다
_CONTENT_FIELDS: tuple[tuple[str, str], ...] = (
    ("companyAndTeamIntroduction", "company_and_team_introduction"),
    ("responsibilities", "responsibilities"),
    ("qualifications", "qualifications"),
    ("preferredQualifications", "preferred_qualifications"),
    ("compensation", "compensation"),
    ("benefits", "benefits"),
    ("hiringProcess", "hiring_process"),
    ("recruitmentNotice", "recruitment_notice"),
)

# 원문 HTML 을 만드는 데 쓰는 원본 값 두 칸. 정규화 행 `n` 의 `raw_job_id` 로 원본 행을 찾는다
SOURCE_SQL = """(SELECT json_extract(r.raw_data_json, '$.body_html')
                  FROM raw_jobs r WHERE r.id = n.raw_job_id) AS body_html,
               (SELECT json_extract(r.raw_data_json, '$.body')
                  FROM raw_jobs r WHERE r.id = n.raw_job_id) AS raw_body"""

_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
_INTEGER = re.compile(r"\d{1,9}")

# 테스트가 `httpx.MockTransport` 를 끼우는 자리. 운영에서는 None 이다
transport: httpx.AsyncBaseTransport | None = None

# 분류 끝의 자동 전송과 `지금 보내기` 가 겹치면 같은 공고를 두 번 등록하려 든다. 한 번에 하나만 돈다
_running = threading.Lock()


@dataclass
class DeliveryResult:
    """전송 한 번의 결과.

    `reason` 은 아예 보내지 않은 이유다(꺼짐, 주소·키 없음, 이미 보내는 중).
    """

    sent: int = 0
    failed: int = 0
    # 이미 보낸 공고를 지금 값으로 바꾼 수. 골라 보내기만 교체한다
    replaced: int = 0
    # 후보를 고른 뒤 이미 보낸 공고와 같아 건너뛴 수
    duplicates: int = 0
    reason: str = ""
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Failure:
    source_url: str
    attempts: int
    last_error: str
    updated_at: str


@dataclass(frozen=True)
class Overview:
    """전달 화면에 보이는 숫자와 최근 실패."""

    sent: int
    failed: int
    failures: list[Failure]


def payload(job: Mapping[str, Any] | sqlite3.Row) -> dict[str, Any]:
    """정규화 행 하나를 오공고 등록 요청 본문으로 옮긴다. 빈 글자는 null 이다.

    회사명은 자회사가 있으면 자회사, 없으면 모회사다. 오공고는 `companyName` 을 실제 채용 주체로
    받고 모회사를 따로 받는다. 목록 밖 판정 값(옛 한글 값)은 null 로 보내 필수 칸 검사에서 걸리게
    한다. 근무 지역과 직군·직무도 목록 밖이면 null 이다 — 선택 칸이라 null 이어도 등록된다.
    직군·직무는 한글 이름으로 저장해 두고 여기서 오공고 enum 이름으로 바꾼다 (`app/job_roles.py`).
    """
    company = _text(job["company_name"]) or _text(job["parent_company_name"])
    parent = _text(job["parent_company_name"])
    job_field, job_role = job_roles.enum_names(_text(job["job_field"]), _text(job["job_role"]))
    body: dict[str, Any] = {
        "companyName": company,
        "parentCompanyName": parent if parent and parent != company else None,
        "title": _text(job["title"]),
        "jobField": job_field,
        "jobRole": job_role,
        "industry": _text(job["industry"]),
        "coverImageUrl": _text(job["cover_image_url"]),
        "logoUrl": _text(job["logo_url"]),
        "employmentType": _choice(job, "employment_type"),
        "experienceType": _choice(job, "experience_type"),
        "experienceMinYears": _integer(job["experience_min_years"]),
        "educationLevel": _choice(job, "education_level"),
        "region": _choice(job, "region"),
        "subRegion": _sub_region(job),
        "recruitmentType": _choice(job, "recruitment_type"),
        "recruitmentHeadcount": _integer(job["recruitment_headcount"]),
        "recruitmentStartAt": _datetime(job["recruitment_start_at"]),
        "recruitmentEndAt": _datetime(job["recruitment_end_at"]),
        "closesWhenFilled": _boolean(job["closes_when_filled"]),
        "autoCloseEnabled": _boolean(job["auto_close_enabled"]),
        **{name: _text(job[column]) for name, column in _CONTENT_FIELDS},
        "applicationMethod": _choice(job, "application_method"),
        "applyEmail": _text(job["application_email"]),
        "inquiryEmail": _text(job["inquiry_email"]),
        "sourceUrl": _text(job["source_url"]),
        "sourceHtml": source_html(job),
    }
    if body["recruitmentType"] == "ALWAYS_OPEN":
        # 오공고는 상시 채용에 종료 일시가 있으면 받지 않는다
        body["recruitmentEndAt"] = None
    return body


def with_company_names(conn: sqlite3.Connection, body: dict[str, Any]) -> dict[str, Any]:
    """보내기 직전에 회사명을 대표 이름으로 맞춘다 (LC-3733).

    정규화가 이미 맞추지만, 합치기 전에 정규화한 행과 옛 행은 옛 이름을 갖고 있다.
    """
    name = companies.resolve(conn, body["companyName"] or "")
    parent = companies.resolve(conn, body["parentCompanyName"] or "")
    body["companyName"] = name or None
    body["parentCompanyName"] = parent if parent and parent != name else None
    return body


def source_html(job: Mapping[str, Any] | sqlite3.Row) -> str | None:
    """오공고에 보낼 원문 HTML. 본문 HTML 을 정리하고, 없으면 본문 글자를 문단으로 감싼다.

    정규화 행만 넘긴 호출(화면·테스트)에는 원본 칸이 없어 null 이다. 직무별로 나뉜 공고 주소의
    `#번호` 는 상대 주소를 풀 때 무시된다.
    """
    keys = job.keys()
    if "body_html" not in keys:
        return None
    page_url = str(job["source_url"] or "")
    cleaned = clean_html(job["body_html"], page_url)
    if cleaned is None and "raw_body" in keys:
        cleaned = text_html(job["raw_body"])
    return cleaned


def missing(body: Mapping[str, Any]) -> list[str]:
    """등록 요청에서 빈 필수 칸."""
    return [name for name in REQUIRED if not body.get(name)]


# 아직 보내지 않았거나, 실패했지만 다시 보낼 차례가 남은 공고
_UNSENT = "(d.source_url IS NULL OR (d.status = 'failed' AND d.attempts < ?))"
# 마감 일시가 아직 지나지 않은 공고. 공고 목록의 `확인 필요` 도 같은 조건을 쓴다
OPEN_SQL = "(n.recruitment_end_at IS NULL OR n.recruitment_end_at >= ?)"
_OPEN = OPEN_SQL
# 목록에서 사라져 마감으로 본 상시 채용 공고 (`app/crawler/sightings.py`). 자동 전송에서 뺀다
GONE_SQL = """EXISTS (SELECT 1 FROM job_sightings s JOIN raw_jobs r
                       ON r.workflow_id = s.workflow_id AND r.source_url = s.source_url
                     WHERE r.id = n.raw_job_id AND s.closed_at IS NOT NULL)"""
# 오공고가 반드시 받는 칸이 SQL 로 보기에 차 있다. 목록 밖 값은 보내기 직전에 `missing` 이 거른다.
# 공고 목록의 `필수 칸 빔` 표시도 이 조건을 뒤집어 쓴다
READY_SQL = """(trim(coalesce(n.title, '')) != ''
           AND trim(coalesce(n.company_name, '') || coalesce(n.parent_company_name, '')) != ''
           AND n.employment_type IS NOT NULL
           AND n.experience_type IS NOT NULL
           AND n.education_level IS NOT NULL
           AND n.recruitment_type IS NOT NULL)"""
_READY = READY_SQL

# 이미 보낸 다른 주소의 공고와 회사·사이트 제목·마감 일시·나눈 직무 이름이 모두 같다 (2026-10-28,
# LC-3504). 정규화 행 `n` 을 본다. 회사·마감 비교가 인덱스를 타게 회사 칸을 그대로 견준다
# (`migrations/0066_normalized_company_end_index.sql`). 사이트 제목은 수집 원본의 `title`
# 이고, 그것이 빈 공고는 무엇과도 같다고 보지 않는다
#
# 회사·모회사는 법인 표기를 걷고 견준다 (2026-11-18). 이삼오구가 사이트 이름 `(주)이삼오구` 와
# `이삼오구` 로 두 번 등록돼 같은 공고가 두 번 갔다. 회사 칸은 인덱스를 타게 표기 갈래
# (`app.companies.forms`)로 찾고, 회사 칸이 빈 공고(회사가 하나인 사이트)는 따로 찾는다
_SITE_TITLE = (
    "(SELECT trim(coalesce(json_extract(r.raw_data_json, '$.title'), ''))"
    " FROM raw_jobs r WHERE r.id = {alias}.raw_job_id)"
)
_PART_ROLE = (
    "coalesce((SELECT c.part_role FROM job_classifications c"
    " WHERE c.raw_job_id = {alias}.raw_job_id AND c.part = {alias}.part), '')"
)
_SAME_POSTING = """EXISTS (
    SELECT 1 FROM normalized_jobs s
      JOIN spring_deliveries sd ON sd.source_url = s.source_url AND sd.status = 'sent'
     WHERE {company}
       AND s.recruitment_end_at IS n.recruitment_end_at
       AND company_key(s.parent_company_name) IS company_key(n.parent_company_name)
       AND s.source_url != n.source_url
       AND {title_n} != ''
       AND {title_s} = {title_n}
       AND {role_s} = {role_n})"""


def _same_posting(company: str) -> str:
    return _SAME_POSTING.format(
        company=company,
        title_n=_SITE_TITLE.format(alias="n"),
        title_s=_SITE_TITLE.format(alias="s"),
        role_n=_PART_ROLE.format(alias="n"),
        role_s=_PART_ROLE.format(alias="s"),
    )


# 주소가 `http`·`https` 와 `www.` 만 다른 공고를 이미 보냈다 (2026-11-18). 오공고는 주소 글자가
# 같아야 같은 공고로 본다. 회사·제목이 무엇이든 같은 공고다.
# 갈래는 `app.crawler.canonical.url_forms`
_SAME_URL = """EXISTS (
    SELECT 1 FROM spring_deliveries su
     WHERE su.status = 'sent' AND su.source_url != n.source_url
       AND su.source_url IN (SELECT value FROM json_each(url_forms(n.source_url))))"""

# 주소의 경로(`https://` 뒤 첫 `/` 부터 끝까지, 쿼리·`#번호` 포함). 글자 그대로
# `migrations/0068_delivery_url_path_index.sql` 의 식 인덱스와 같아야 인덱스를 탄다
URL_PATH_SQL = "substr({url}, instr(substr({url}, 9), '/') + 8)"
# 경로가 이보다 짧으면(`/`, `/jobs`) 공고 번호가 없어 견주지 않는다
_MIN_PATH = 8

# 도메인만 다르고 경로가 같은, 같은 회사의 공고를 이미 보냈다 (2026-11-18, LC-3645). 바이트랩은
# `bitelab.ninehire.site` 와 `bitelab.co.kr`, 피알앤디는 `career.heydealer.com` 과 `prnd.co.kr` 두
# 사이트로 등록돼 같은 공고 번호가 두 번 갔다. 피알앤디는 그사이 제목까지 바뀌어 제목은 보지 않는다.
# 전송할 때와 같이 회사명 또는 모회사명의 별칭을 대표 이름으로 바꿔 견준다
_SHOWN_COMPANY = "coalesce(nullif(trim({alias}.company_name), ''), {alias}.parent_company_name)"
_SAME_PATH = f"""EXISTS (
    SELECT 1 FROM spring_deliveries sp
      JOIN normalized_jobs s ON s.source_url = sp.source_url
     WHERE {URL_PATH_SQL.format(url="sp.source_url")} = {URL_PATH_SQL.format(url="n.source_url")}
       AND length({URL_PATH_SQL.format(url="n.source_url")}) >= {_MIN_PATH}
       AND sp.status = 'sent' AND sp.source_url != n.source_url
       AND {companies.resolved_key_sql(_SHOWN_COMPANY.format(alias="s"))}
         = {companies.resolved_key_sql(_SHOWN_COMPANY.format(alias="n"))})"""

_URL_DUPLICATE_SQL = f"({_SAME_URL} OR {_SAME_PATH})"

DUPLICATE_SQL = (
    "("
    + " OR ".join(
        (
            _URL_DUPLICATE_SQL,
            _same_posting("s.company_name IS NULL AND n.company_name IS NULL"),
            _same_posting(
                "s.company_name IN (SELECT value FROM json_each(company_forms(n.company_name)))"
            ),
        )
    )
    + ")"
)

# 자동 전송이 차 있기를 바라는 칸. 공고 화면(`app/api/job_detail.py`)의 기본 정보·모집 조건에서
# 최소 경력 연수·모집 인원·모회사를 뺀 것이다. 회사는 자회사나 모회사 중 하나, 모집 마감은 기간
# 채용만 본다
AUTO_FIELDS: tuple[str, ...] = (
    "company_name",
    "title",
    "industry",
    "job_field",
    "job_role",
    "cover_image_url",
    "employment_type",
    "experience_type",
    "education_level",
    "region",
    "recruitment_type",
    "application_method",
    "recruitment_start_at",
    "recruitment_end_at",
    "closes_when_filled",
    "auto_close_enabled",
)
_COMPANY = "company_name"
_END = "recruitment_end_at"


def _filled_sql(name: str) -> str:
    if name == _COMPANY:
        return "trim(coalesce(n.company_name, '') || coalesce(n.parent_company_name, '')) != ''"
    if name == _END:
        return "(n.recruitment_type != 'PERIOD' OR trim(coalesce(n.recruitment_end_at, '')) != '')"
    return f"trim(coalesce(n.{name}, '')) != ''"


# 자동 전송 조건. 필수 칸 조건에 `AUTO_FIELDS` 가 다 찼는지를 더한다
COMPLETE_SQL = "(" + " AND ".join([READY_SQL, *(_filled_sql(name) for name in AUTO_FIELDS)]) + ")"


def auto_missing(job: Mapping[str, Any] | sqlite3.Row) -> list[str]:
    """자동 전송을 막는 빈 칸 이름. `COMPLETE_SQL` 과 같은 판정을 파이썬으로 한다. 화면이 읽는다."""

    def filled(name: str) -> bool:
        return bool(str(job[name] or "").strip())

    empty: list[str] = []
    for name in AUTO_FIELDS:
        if name == _COMPANY:
            ok = filled("company_name") or filled("parent_company_name")
        elif name == _END:
            ok = job["recruitment_type"] != "PERIOD" or filled(_END)
        else:
            ok = filled(name)
        if not ok:
            empty.append(name)
    return empty


# 최소 경력 2년까지. 최소 경력 연수는 경력 공고에서 원문이 말할 때만 차므로, 비었으면 보낸다.
# 신입·인턴은 정규화가 0 으로 채운다. 공고 목록의 경력 조건 `2년 이하` 도 이 조건이다
# (`app/api/review_filter.py`)
TARGET_MAX_YEARS = target_fields.MAX_MIN_CAREER_YEARS
TARGET_YEARS_SQL = (
    "(trim(coalesce(n.experience_min_years, '')) = ''"
    f" OR CAST(n.experience_min_years AS INTEGER) <= {TARGET_MAX_YEARS})"
)
# 오공고에서 지운 직무의 공고는 보내지 않는다 (2026-10-15, LC-3472). 오공고도 더 모으지 않는다
EXCLUDED_ROLES_SQL = (
    "(n.job_field, coalesce(n.job_role, '')) NOT IN (VALUES "
    + ", ".join(f"('{field}', '{role}')" for field, role in job_roles.excluded_labels())
    + ")"
)


def target_sql(conn: sqlite3.Connection) -> str:
    """임시 직군·연차 조건과 지운 직무·직급 조건. 대상 직군을 모두 켜 두었으면 직군은 보지 않는다.

    직군 이름은 오공고 직군 목록에 든 것만 저장되므로(`app/crawler/target_fields.py`) 글자로 박아도
    된다. 따옴표만 겹쳐 둔다.
    """
    # 팀장·시니어급 공고는 보내지 않는다 (2026-12-28, `app/crawler/seniority.py`)
    # 인재 풀 등록·인재 추천 접수도 보내지 않는다 (2027-01-01, `app/crawler/talent_pool.py`)
    always = (
        f"{TARGET_YEARS_SQL} AND {EXCLUDED_ROLES_SQL}"
        f" AND NOT {SENIOR_SQL} AND NOT {TALENT_POOL_SQL}"
    )
    fields = target_fields.filtering_fields(conn)
    if not fields:
        return f"({always})"
    listed = ", ".join("'" + name.replace("'", "''") + "'" for name in fields)
    return f"(n.job_field IN ({listed}) AND {always})"


def _auto_sql() -> str:
    """자동 전송 조건. 칸이 다 찼고 품질 검사에 걸리지 않았다 (2026-10-21)."""
    # 품질 검사가 이 모듈의 마감 조건을 읽는다
    from app.classify import gate

    return f"({COMPLETE_SQL} AND NOT {gate.blocked_sql()})"


def pending(
    conn: sqlite3.Connection, limit: int, now: str, *, complete: bool = True
) -> list[sqlite3.Row]:
    """보낼 공고. 아직 보내지 않은 것이 먼저이고, 실패한 것은 `MAX_ATTEMPTS` 전까지 다시 고른다.

    `complete` 면 자동 전송 조건(`COMPLETE_SQL`)과 품질 검사(`app/classify/gate.py`)를, 아니면 필수
    칸만(`READY_SQL`) 본다. 어느 쪽이든 임시 직군·연차 조건(`target_sql`)을 건다.

    필수 칸이 빈 공고는 여기서 빼 1회 상한을 차지하지 않게 한다 — 분류 전 공고가 수백 건 쌓여 있으면
    그것들이 매번 앞자리를 먹는다. 목록 밖 값처럼 SQL 로 가를 수 없는 것은 보내기 전에 걸러 실패로
    적는다.
    """
    return conn.execute(
        f"""
        SELECT n.*, {SOURCE_SQL} FROM normalized_jobs n
          LEFT JOIN spring_deliveries d ON d.source_url = n.source_url
         WHERE {_UNSENT} AND {_OPEN} AND NOT {GONE_SQL} AND {target_sql(conn)}
           AND {_auto_sql() if complete else _READY} AND NOT {DUPLICATE_SQL}
         ORDER BY d.source_url IS NOT NULL, n.id
         LIMIT ?
        """,
        (MAX_ATTEMPTS, now, limit),
    ).fetchall()


def pending_count(conn: sqlite3.Connection, now: str) -> int:
    """자동 전송을 기다리는 공고 수. 자동 전송의 `pending` 과 같은 조건이다. 대시보드가 읽는다."""
    row = conn.execute(
        f"""
        SELECT count(*) AS n FROM normalized_jobs n
          LEFT JOIN spring_deliveries d ON d.source_url = n.source_url
         WHERE {_UNSENT} AND {_OPEN} AND NOT {GONE_SQL} AND {target_sql(conn)}
           AND {_auto_sql()} AND NOT {DUPLICATE_SQL}
        """,
        (MAX_ATTEMPTS, now),
    ).fetchone()
    return int(row["n"])


def unready_count(conn: sqlite3.Connection, now: str) -> int:
    """분류는 끝났는데 필수 칸이 비어 보내지 못하는 공고 수. 대시보드가 확인할 것으로 알린다.

    아직 분류하지 않은 공고는 세지 않는다 — 그 공고는 분류 대기이지 칸이 빈 것이 아니다.
    """
    row = conn.execute(
        f"""
        SELECT count(*) AS n FROM normalized_jobs n
          LEFT JOIN spring_deliveries d ON d.source_url = n.source_url
         WHERE d.source_url IS NULL AND {_OPEN} AND NOT {GONE_SQL} AND {target_sql(conn)}
           AND NOT {_READY}
           AND EXISTS (SELECT 1 FROM job_classifications c WHERE c.raw_job_id = n.raw_job_id)
        """,
        (now,),
    ).fetchone()
    return int(row["n"])


async def deliver_pending(
    conn: sqlite3.Connection,
    *,
    settings: Settings | None = None,
    force: bool = False,
) -> DeliveryResult:
    """보낼 공고를 1회 상한만큼 오공고에 등록한다. `force` 면 꺼져 있어도 보낸다(`지금 보내기`)."""
    resolved = settings or get_settings()
    config = store.read_config(conn)
    key = resolved.ogonggo_internal_api_key.strip()
    if not config.enabled and not force:
        return DeliveryResult(reason="분류 뒤 전송이 꺼져 있다")
    if not config.configured:
        return DeliveryResult(reason="오공고 주소가 비어 있다")
    if not key:
        return DeliveryResult(reason="OGONGGO_INTERNAL_API_KEY 가 비어 있다. 크롤러 .env 에 넣는다")
    if not _running.acquire(blocking=False):
        return DeliveryResult(reason="이미 보내는 중이다")
    try:
        result = DeliveryResult()
        # 자동 전송(분류 뒤)은 칸이 다 찬 공고만, 사람이 누른 `지금 보내기` 는 필수 칸만 본다
        rows = pending(conn, config.batch_size, _now(resolved), complete=not force)
        if not rows:
            return result
        async with httpx.AsyncClient(
            base_url=config.url.strip().rstrip("/"),
            headers={API_KEY_HEADER: key},
            timeout=TIMEOUT_SECONDS,
            transport=transport,
        ) as client:
            for row in rows:
                # 같은 공고 둘이 한 번에 골라졌으면 앞의 것이 보내진 뒤 뒤의 것이 중복이 된다
                if _duplicate(conn, int(row["id"])):
                    result.duplicates += 1
                    continue
                await _deliver_one(conn, client, row, result)
        logger.info(
            "오공고 전송: 등록 %s건, 실패 %s건, 중복 %s건",
            result.sent,
            result.failed,
            result.duplicates,
        )
        return result
    finally:
        _running.release()


async def deliver_ids(
    conn: sqlite3.Connection,
    normalized_ids: Sequence[int],
    *,
    settings: Settings | None = None,
) -> DeliveryResult:
    """운영자가 고른 공고를 지금 보낸다 — 공고 목록의 `오공고로 보내기` (2026-09-17, LC-3344).

    사람이 골라 누른 것이라 켜기·끄기, 시도 상한, 마감 여부를 보지 않는다. 오공고가 마감을
    거절하면 그 사유가 실패로 남는다. 이미 보낸 공고는 지금 값으로 교체한다 (2026-10-02 결정).
    새로 등록할 때는 이미 보낸 원문과 주소를 비교해 중복을 건너뛴다.
    """
    resolved = settings or get_settings()
    config = store.read_config(conn)
    key = resolved.ogonggo_internal_api_key.strip()
    if not config.configured:
        return DeliveryResult(reason="오공고 주소가 비어 있다. 설정 > 오공고 전송에서 넣는다")
    if not key:
        return DeliveryResult(reason="OGONGGO_INTERNAL_API_KEY 가 비어 있다. 크롤러 .env 에 넣는다")
    wanted = list(dict.fromkeys(int(value) for value in normalized_ids))
    if not wanted:
        return DeliveryResult(reason="고른 공고가 없다")
    if not _running.acquire(blocking=False):
        return DeliveryResult(reason="이미 보내는 중이다. 잠시 뒤 다시 누른다")
    try:
        result = DeliveryResult()
        marks = ",".join("?" for _ in wanted)
        rows = conn.execute(
            f"""
            SELECT n.*, {SOURCE_SQL},
                   (SELECT d.spring_job_id FROM spring_deliveries d
                     WHERE d.source_url = n.source_url AND d.status = 'sent') AS sent_job_id
              FROM normalized_jobs n
             WHERE n.id IN ({marks})
             ORDER BY n.id
            """,
            wanted,
        ).fetchall()
        if not rows:
            return result
        async with httpx.AsyncClient(
            base_url=config.url.strip().rstrip("/"),
            headers={API_KEY_HEADER: key},
            timeout=TIMEOUT_SECONDS,
            transport=transport,
        ) as client:
            for row in rows:
                if row["sent_job_id"] is None and _duplicate(conn, int(row["id"]), url_only=True):
                    result.duplicates += 1
                    continue
                await _deliver_one(conn, client, row, result, replace=True)
        logger.info(
            "오공고 전송(골라 보냄): 등록 %s건, 교체 %s건, 실패 %s건, 중복 %s건",
            result.sent,
            result.replaced,
            result.failed,
            result.duplicates,
        )
        return result
    finally:
        _running.release()


@dataclass
class BackfillResult:
    """원문 채우기 한 번의 결과. `missing` 은 오공고에서 지워져 404 가 온 공고다."""

    sent: int = 0
    empty: int = 0
    missing: int = 0
    failed: int = 0
    reason: str = ""
    errors: list[str] = field(default_factory=list)


async def backfill_source_html(
    conn: sqlite3.Connection,
    *,
    settings: Settings | None = None,
    after_job_id: int = 0,
    raw_job_id: int | None = None,
) -> BackfillResult:
    """이미 보낸 공고에 원문만 채운다 (LC-3456). 원문 저장 전에 보낸 공고에 한 번 돌린다.

    `spring_deliveries` 에 오공고 id 가 있는 공고를 id 순으로 돈다. 같은 원문을 다시 보내도 결과가
    같아 중간에 끊겨도 처음부터 다시 돌리면 된다. `after_job_id` 를 주면 그 id 다음부터 돈다.
    원문도 본문도 없는 공고는 건너뛴다. 켜기·끄기는 보지 않는다 — 사람이 직접 돌리는 명령이다.

    `raw_job_id` 를 주면 그 수집 건의 공고만 보낸다. 직접 넣은 공고의 원문 이미지를 바꾼 뒤 곧바로
    오공고에 반영할 때 쓴다 (`app/api/review_actions.py`).
    """
    resolved = settings or get_settings()
    config = store.read_config(conn)
    key = resolved.ogonggo_internal_api_key.strip()
    if not config.configured:
        return BackfillResult(reason="오공고 주소가 비어 있다. 설정 > 오공고 전송에서 넣는다")
    if not key:
        return BackfillResult(reason="OGONGGO_INTERNAL_API_KEY 가 비어 있다. 크롤러 .env 에 넣는다")
    rows = conn.execute(
        f"""
        SELECT d.spring_job_id, n.source_url, {SOURCE_SQL}
          FROM spring_deliveries d
          JOIN normalized_jobs n ON n.source_url = d.source_url
         WHERE d.status = 'sent' AND d.spring_job_id > ?
           AND (? IS NULL OR n.raw_job_id = ?)
         ORDER BY d.spring_job_id
        """,
        (after_job_id, raw_job_id, raw_job_id),
    ).fetchall()
    result = BackfillResult()
    async with httpx.AsyncClient(
        base_url=config.url.strip().rstrip("/"),
        headers={API_KEY_HEADER: key},
        timeout=TIMEOUT_SECONDS,
        transport=transport,
    ) as client:
        for row in rows:
            job_id = int(row["spring_job_id"])
            text = source_html(row)
            if text is None:
                result.empty += 1
                continue
            try:
                response = await client.put(
                    SOURCE_HTML_PATH.format(job_id=job_id), json={"sourceHtml": text}
                )
            except httpx.HTTPError as exc:
                error = f"{type(exc).__name__}: {exc}"
            else:
                if response.status_code == 200:
                    result.sent += 1
                    continue
                if response.status_code == 404:
                    result.missing += 1
                    continue
                error = f"{response.status_code} {_message(response)}"
            logger.warning(
                "오공고 공고 %s 에 원문을 채우지 못했다 %s: %s", job_id, row["source_url"], error
            )
            result.failed += 1
            result.errors.append(f"{job_id} {row['source_url']}: {error}")
    logger.info(
        "오공고 원문 채우기: 보냄 %s건, 원문 없음 %s건, 오공고에 없음 %s건, 실패 %s건",
        result.sent,
        result.empty,
        result.missing,
        result.failed,
    )
    return result


@dataclass
class CloseResult:
    """마감 보내기 한 번의 결과. 건수는 크롤러 공고 단위이고, 나뉜 공고도 한 건이다.

    `unsent` 는 오공고에 등록한 적이 없어 마감할 것이 없던 공고, `missing` 은 오공고에서 지워져
    404 가 온 공고다. 둘 다 끝난 것으로 적고 다시 보내지 않는다.
    """

    closed: int = 0
    unsent: int = 0
    missing: int = 0
    failed: int = 0
    reason: str = ""
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CloseOverview:
    """전달 화면의 마감 보내기 숫자."""

    judged: int
    sent: int
    waiting: int
    failed: int


async def deliver_closes(
    conn: sqlite3.Connection, *, settings: Settings | None = None
) -> CloseResult:
    """마감으로 본 상시 채용 공고를 오공고에서 마감한다. `마감 보내기` 가 꺼져 있으면 보내지 않는다.

    보내지 못한 공고는 `MAX_ATTEMPTS` 번까지 다음 부름에 다시 고른다. 오공고의 마감은 반복해도 처음
    마감 일시를 지키므로 다시 보내도 결과가 같다.
    """
    resolved = settings or get_settings()
    config = store.read_config(conn)
    key = resolved.ogonggo_internal_api_key.strip()
    if not config.close_send:
        return CloseResult(reason="마감 보내기가 꺼져 있다")
    if not config.configured:
        return CloseResult(reason="오공고 주소가 비어 있다")
    if not key:
        return CloseResult(reason="OGONGGO_INTERNAL_API_KEY 가 비어 있다. 크롤러 .env 에 넣는다")
    rows = conn.execute(
        """
        SELECT workflow_id, source_url FROM job_sightings
         WHERE closed_at IS NOT NULL AND close_sent_at IS NULL AND close_attempts < ?
         ORDER BY closed_at, source_url
        """,
        (MAX_ATTEMPTS,),
    ).fetchall()
    result = CloseResult()
    if not rows:
        return result
    async with httpx.AsyncClient(
        base_url=config.url.strip().rstrip("/"),
        headers={API_KEY_HEADER: key},
        timeout=TIMEOUT_SECONDS,
        transport=transport,
    ) as client:
        for row in rows:
            await _close_one(conn, client, int(row["workflow_id"]), str(row["source_url"]), result)
    logger.info(
        "오공고 마감: 마감 %s건, 보낸 적 없음 %s건, 오공고에 없음 %s건, 실패 %s건",
        result.closed,
        result.unsent,
        result.missing,
        result.failed,
    )
    return result


async def _close_one(
    conn: sqlite3.Connection,
    client: httpx.AsyncClient,
    workflow_id: int,
    source_url: str,
    result: CloseResult,
) -> None:
    """공고 하나를 마감한다. 직무마다 나뉜 공고는 `원문 주소#번호` 로 등록돼 번호마다 보낸다."""
    job_ids = [
        int(row["spring_job_id"])
        for row in conn.execute(
            """
            SELECT spring_job_id FROM spring_deliveries
             WHERE status = 'sent' AND spring_job_id IS NOT NULL
               AND (source_url = ? OR substr(source_url, 1, ?) = ?)
             ORDER BY spring_job_id
            """,
            (source_url, len(source_url) + 1, source_url + "#"),
        )
    ]
    if not job_ids:
        result.unsent += 1
        _close_done(conn, workflow_id, source_url, "오공고에 보낸 적이 없어 마감할 것이 없다")
        return

    missing = False
    error = ""
    for job_id in job_ids:
        try:
            response = await client.post(CLOSE_PATH.format(job_id=job_id))
        except httpx.HTTPError as exc:
            error = f"{job_id}: {type(exc).__name__}: {exc}"
            continue
        if response.status_code == 200:
            continue
        if response.status_code == 404:
            missing = True
            continue
        error = f"{job_id}: {response.status_code} {_message(response)}"

    if error:
        logger.warning("오공고에서 공고를 마감하지 못했다 %s: %s", source_url, error)
        result.failed += 1
        result.errors.append(f"{source_url}: {error}")
        conn.execute(
            """
            UPDATE job_sightings
               SET close_attempts = close_attempts + 1, close_error = ?,
                   updated_at = datetime('now')
             WHERE workflow_id = ? AND source_url = ?
            """,
            (error[:500], workflow_id, source_url),
        )
        return
    if missing:
        result.missing += 1
        _close_done(conn, workflow_id, source_url, "오공고에서 지워진 공고가 있었다")
        return
    result.closed += 1
    _close_done(conn, workflow_id, source_url, None)


def _close_done(
    conn: sqlite3.Connection, workflow_id: int, source_url: str, note: str | None
) -> None:
    conn.execute(
        """
        UPDATE job_sightings
           SET close_sent_at = datetime('now'), close_error = ?, updated_at = datetime('now')
         WHERE workflow_id = ? AND source_url = ?
        """,
        (note, workflow_id, source_url),
    )


async def deliver_closes_after_run(conn: sqlite3.Connection, settings: Settings | None) -> None:
    """수집 실행 뒤 마감을 보낸다. 보내기가 실패해도 수집은 성공이다 — 예외를 올리지 않는다."""
    try:
        result = await deliver_closes(conn, settings=settings)
    except Exception:
        logger.exception("수집 뒤 오공고 마감 보내기가 예외로 끝났다")
        return
    if result.reason and result.reason != "마감 보내기가 꺼져 있다":
        logger.info("수집 뒤 오공고 마감을 보내지 않았다: %s", result.reason)


def close_overview(conn: sqlite3.Connection) -> CloseOverview:
    """마감으로 본 공고 수와 보낸 수·기다리는 수·더 보내지 않는 실패 수. 읽기 전용이다."""
    row = conn.execute(
        """
        SELECT count(*) AS judged,
               coalesce(sum(close_sent_at IS NOT NULL), 0) AS sent,
               coalesce(sum(close_sent_at IS NULL AND close_attempts < ?), 0) AS waiting,
               coalesce(sum(close_sent_at IS NULL AND close_attempts >= ?), 0) AS failed
          FROM job_sightings WHERE closed_at IS NOT NULL
        """,
        (MAX_ATTEMPTS, MAX_ATTEMPTS),
    ).fetchone()
    return CloseOverview(
        judged=int(row["judged"]),
        sent=int(row["sent"]),
        waiting=int(row["waiting"]),
        failed=int(row["failed"]),
    )


async def deliver_after_classify(conn: sqlite3.Connection, settings: Settings | None) -> None:
    """분류 배치가 끝난 뒤 보낸다. 전송이 실패해도 분류는 성공이다 — 예외를 올리지 않는다."""
    try:
        result = await deliver_pending(conn, settings=settings)
    except Exception:
        logger.exception("분류 뒤 오공고 전송이 예외로 끝났다")
        return
    if result.reason:
        logger.info("분류 뒤 오공고로 보내지 않았다: %s", result.reason)


def overview(conn: sqlite3.Connection, limit: int = 20) -> Overview:
    """보낸 수·실패 수와 최근 실패. 읽기 전용이다."""
    counts = {
        str(row["status"]): int(row["n"])
        for row in conn.execute(
            "SELECT status, count(*) AS n FROM spring_deliveries GROUP BY status"
        )
    }
    failures = [
        Failure(
            str(row["source_url"]),
            int(row["attempts"]),
            str(row["last_error"]),
            str(row["updated_at"]),
        )
        for row in conn.execute(
            "SELECT source_url, attempts, last_error, updated_at FROM spring_deliveries"
            " WHERE status = 'failed' ORDER BY updated_at DESC, source_url LIMIT ?",
            (limit,),
        )
    ]
    return Overview(counts.get(SENT, 0), counts.get(FAILED, 0), failures)


async def _deliver_one(
    conn: sqlite3.Connection,
    client: httpx.AsyncClient,
    row: sqlite3.Row,
    result: DeliveryResult,
    *,
    replace: bool = False,
) -> None:
    """한 건을 등록한다. `replace` 면 이미 오공고에 있는 공고를 지금 값으로 교체한다."""
    source_url = str(row["source_url"])
    body = with_company_names(conn, payload(row))
    lacking = missing(body)
    if lacking:
        _fail(conn, source_url, f"필수 칸이 비었거나 목록 밖 값이다: {', '.join(lacking)}", result)
        return
    known = row["sent_job_id"] if replace and "sent_job_id" in row.keys() else None
    try:
        if known is not None:
            await _replace(conn, client, int(known), body, result)
            return
        response = await client.post(JOBS_PATH, json=body)
        if response.status_code == 409:
            response = await client.get(JOBS_PATH, params={"sourceUrl": source_url})
            if replace and response.status_code == 200:
                # 크롤러는 모르지만 오공고에는 이미 있다. 찾은 공고를 지금 값으로 바꾼다
                await _replace(conn, client, int(response.json()["data"]["jobId"]), body, result)
                return
        if response.status_code in (200, 201):
            job_id = int(response.json()["data"]["jobId"])
            _record(conn, source_url, job_id, SENT, "")
            result.sent += 1
            return
        error = f"{response.status_code} {_message(response)}"
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    _fail(conn, source_url, error, result)


async def _replace(
    conn: sqlite3.Connection,
    client: httpx.AsyncClient,
    job_id: int,
    body: dict[str, Any],
    result: DeliveryResult,
) -> None:
    """오공고 공고 하나를 지금 값으로 바꾼다. 태그는 교체가 받지 않는다."""
    source_url = str(body["sourceUrl"])
    replaced = {name: value for name, value in body.items() if name != "tags"}
    response = await client.put(f"{JOBS_PATH}/{job_id}", json=replaced)
    if response.status_code == 200:
        _record(conn, source_url, job_id, SENT, "")
        result.replaced += 1
        return
    # 교체가 거절돼도 이미 오공고에 있는 공고다. 보낸 표시는 두고 사유만 남긴다
    error = f"교체 거절 {response.status_code} {_message(response)}"
    logger.warning("오공고 공고 %s 를 교체하지 못했다 %s: %s", job_id, source_url, error)
    result.failed += 1
    result.errors.append(f"{source_url}: {error}")


def _duplicate(conn: sqlite3.Connection, normalized_id: int, *, url_only: bool = False) -> bool:
    condition = _URL_DUPLICATE_SQL if url_only else DUPLICATE_SQL
    row = conn.execute(
        f"SELECT {condition} AS duplicate FROM normalized_jobs n WHERE n.id = ?",
        (normalized_id,),
    ).fetchone()
    return bool(row and row["duplicate"])


def _fail(conn: sqlite3.Connection, source_url: str, error: str, result: DeliveryResult) -> None:
    logger.warning("오공고로 보내지 못했다 %s: %s", source_url, error)
    _record(conn, source_url, None, FAILED, error)
    result.failed += 1
    result.errors.append(f"{source_url}: {error}")


def _record(
    conn: sqlite3.Connection, source_url: str, job_id: int | None, status: str, error: str
) -> None:
    conn.execute(
        """
        INSERT INTO spring_deliveries (source_url, spring_job_id, status, attempts, last_error,
                                       sent_at)
        VALUES (?, ?, ?, 1, ?, CASE WHEN ? = 'sent' THEN datetime('now') END)
        ON CONFLICT (source_url) DO UPDATE
           SET spring_job_id = coalesce(excluded.spring_job_id, spring_job_id),
               status = excluded.status,
               attempts = attempts + 1,
               last_error = excluded.last_error,
               sent_at = coalesce(excluded.sent_at, sent_at),
               updated_at = datetime('now')
        """,
        (source_url, job_id, status, error[:500], status),
    )


def _message(response: httpx.Response) -> str:
    """오공고 오류 응답의 `message`. 읽지 못하면 본문 앞부분이다."""
    try:
        data = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(data, dict) and isinstance(data.get("message"), str):
        return str(data["message"])
    return response.text[:200]


def local_now(settings: Settings | None = None) -> str:
    """마감 일시와 견줄 지금. 표시 시간대의 시각이다. 분류 뒤 품질 검사가 쓴다."""
    return _now(settings or get_settings())


def _now(settings: Settings) -> str:
    try:
        zone: Any = ZoneInfo(settings.display_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = UTC
    return datetime.now(zone).strftime("%Y-%m-%d %H:%M:%S")


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _choice(job: Mapping[str, Any] | sqlite3.Row, name: str) -> str | None:
    value = _text(job[name])
    return value if value in VALUE_LABELS[name] else None


def _sub_region(job: Mapping[str, Any] | sqlite3.Row) -> str | None:
    """시·군·구. 함께 보내는 시·도 안에 없으면 null 이다 — 오공고가 등록을 400 으로 거절한다."""
    value = _choice(job, "sub_region")
    region = _choice(job, "region")
    return value if value and region and regions.fits(region, value) else None


def _integer(value: Any) -> int | None:
    text = _text(value)
    if text is None or not _INTEGER.fullmatch(text):
        return None
    number = int(text)
    return number if number >= 1 else None


def _boolean(value: Any) -> bool | None:
    text = _text(value)
    if text == "true":
        return True
    if text == "false":
        return False
    return None


def _datetime(value: Any) -> str | None:
    text = _text(value)
    if text is None or not _DATETIME.fullmatch(text):
        return None
    return text.replace(" ", "T")
