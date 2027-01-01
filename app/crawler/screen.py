"""대상 직군 밖 공고와 대상 경력 밖 공고를 수집에서 거른다 (2026-10-08 결정, LC-3444).

오공고에는 공고 목록에서 켜 둔 직군의 공고만 올린다 (`app/crawler/target_fields.py`). 경력도
인턴~3년차 공고만 올린다(`target_fields.MAX_CAREER_YEARS`). 처음에는 경력을 전송에서만 걸렀는데
4년 이상 공고도 상세를 열고 분류해 비용이 나가, 2026-10-19 수집에서 같이 거른다.

수집의 경력 기준은 최소가 아니라 **최대** 경력이다 (2026-10-19 결정). "2~10년" 은 2년차도 지원할
수 있지만 뽑힐 가능성이 낮아 거른다. 위가 닫힌 범위는 상한이 3년 이하일 때, "N년 이상" 처럼 위가
열린 범위는 N 이 2년 이하일 때만 대상이다. 전송(`app/deliver/spring.py`)은 여전히 최소 경력만
본다 — 최대 경력을 담는 칸이 없다. 직군과 경력은
본문을 분류해야 확실히 알지만, 대상 밖 공고까지 상세를 열고 분류하면 그 비용이 그대로 나간다. 그래서
두 번 거른다.

| 단계 | 언제 | 거르는 것 |
|---|---|---|
| 제목 | 목록을 읽은 뒤, 상세 전. 새 공고 제목을 한꺼번에 | 직무가 대상 밖, 제목의 경력이 대상 밖 |
| 본문 | 상세를 연 뒤, `raw_jobs` 에 넣기 전 | 대상 직군 자리 없음, 모든 자리가 경력 대상 밖 |

직군을 모두 켜 두었으면 경력과 직급만 본다.

팀장·시니어급 자리도 거른다 (2026-12-28 결정). 그런 공고는 연차를 적지 않는 일이 많아 경력 조건을
빠져나갔다. 뜻이 분명한 제목은 규칙이 AI 보다 먼저 거르고(`app/crawler/seniority.py`), `lead` 처럼
마케팅 용어이기도 한 말은 두 단계의 AI 가 뜻으로 가른다.

인재 추천 접수도 거른다 (2027-01-01 결정, LC-3799). 지인을 추천받는 글이지 지원하는 공고가 아니다.
분명한 제목은 규칙이 먼저 거르고(`app/crawler/talent_pool.py`), 나머지는 두 단계의 AI 가 가른다.

"2026년 BNK캐피탈 신입사원 채용" 처럼 제목으로 모르는 공고는 제목 단계에서 `unknown` 이 되어 본문
단계로 간다. 제목 단계에서 `in` 이어도 본문 단계를 거친다 — 제목에는 경력이 거의 적혀 있지 않아,
건너뛰면 "백엔드 개발자" 같은 제목의 경력 5년 이상 공고가 그대로 들어온다 (2026-10-20). 제목
단계는 상세를 열기 전에 확실히 대상 밖인 공고를 덜어 내는 데만 쓴다.

**애매하면 수집한다.** 대상 공고를 놓치는 쪽이 대상 밖 공고가 섞이는 쪽보다 나쁘다. 섞인 공고는
전송의 직군 조건(`app/deliver/spring.py`)이 한 번 더 막고, 그래도 올라간 것은 오공고 어드민에서
비활성화한다. AI 호출이 실패해도 수집한다.

거른 공고는 `screened_jobs` 에 남고 수집은 그 주소를 아는 공고로 본다
(`migrations/0055_screened_jobs.sql`).

제공자와 모델은 설정 > AI 의 '본문 분류' 가 고른 것을 쓴다. 비용은 `collect_screen` 으로 따로 센다.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from app import job_roles
from app.config import Settings
from app.crawler import target_fields
from app.llm import settings as llm_settings
from app.llm.base import LlmCallError, Usage
from app.llm.log import CLASSIFY, record_call
from app.llm.providers import for_feature

# `llm_calls.feature` 에 남는 이름. 제공자를 고르는 기능은 아니라 `FEATURES` 에 넣지 않는다
COLLECT_SCREEN = "collect_screen"

TITLE = "title"
BODY = "body"

IN = "in"
OUT = "out"
UNKNOWN = "unknown"

# 한 호출에 싣는 제목 수. 첫 실행은 수백 건이 한꺼번에 온다
TITLE_BATCH = 100
logger = logging.getLogger(__name__)

# 본문 단계에 싣는 본문 길이. 직무 이름은 대개 앞쪽에 있고, 긴 공고 하나가 호출을 키우지 않게 한다
MAX_BODY_CHARS = 8000
# `screened_jobs.reason` 에 남기는 길이
MAX_REASON_CHARS = 300

INSTRUCTION = (
    "너는 글이 지원할 수 있는 채용공고이고 정해진 직군·경력·직급 조건에 드는지 가른다. "
    "정해진 모양으로만 답한다. "
    "확실하지 않으면 대상 밖이라고 답하지 않는다."
)

_TITLE_TASK = """# 할 일

아래 채용공고 제목마다 verdict 를 하나 고른다. index 는 제목 앞 번호 그대로다.

- out: 제목에 드러난 직무가 분명히 대상 직군 밖이거나, 제목에 적힌 경력 조건이 분명히 대상 경력
  밖이다 ("경력 5년 이상", "시니어 7년↑", "경력 3년 이상", "경력 2~10년"). 제목이
  팀장·시니어급 자리만 뽑거나 인재 추천 접수여도 out 이다
- in: 제목에 드러난 직무가 대상 직군에 들고, out 의 경력·직급 조건에 걸리지 않는다
- unknown: 제목만으로 직무를 알 수 없다. "신입사원 채용", "공개채용", "경력직 수시채용" 처럼 직무가
  없거나, 여러 직무를 한꺼번에 뽑는 공고다. 대상 직군이 하나라도 섞였을 수 있으면 unknown 이다

헷갈리면 out 을 고르지 않는다.
"""

_BODY_TASK = """# 할 일

아래 채용공고가 대상 직군이면서 대상 경력·직급인 자리를 하나라도 뽑는지 가른다.

- in: 대상 직군이면서 대상 경력·직급인 자리를 하나라도 뽑는다. 여러 자리 중 하나만 맞아도 in 이다
- out: 뽑는 자리가 전부 분명히 대상 직군 밖이거나, 전부 분명히 대상 경력이나 대상 직급 밖이다.
  글이 분명히 인재 추천 접수여도 out 이다. 대상 직군의 자리를 나열해도 그렇다

본문으로도 직무나 경력, 직급을 알 수 없으면 in 이다. fields 에는 공고가 뽑는 직무의 직군 이름을
적는다. reason 에는 그렇게 판단한 근거를 한 문장으로 적는다.
"""


_LEVEL_TEXT = """# 대상 직급

팀장·리더·시니어급 자리는 연차가 적혀 있지 않거나 낮게 적혀 있어도 대상 밖이다. 말이 아니라 뽑는
사람의 직급으로 가른다. 어느 언어로 적혀 있어도 같다.

- 대상 밖: 팀장, 파트장, 실장, 본부장, 임원, 팀 리더, 테크 리드, 시니어, 수석, 책임급, Senior,
  Team Lead, Tech Lead, Marketing Lead, Head of, Director, Principal, Staff Engineer, C-level 과
  이와 같은 뜻의 자리. 팀을 맡아 이끌고 팀원을 관리·평가하는 자리
- 대상: 잠재 고객을 뜻하는 lead·리드를 다루는 자리 (Lead Generation, 리드 발굴, 리드 매니지먼트,
  리드 너처링, 리드 마케터). 고령층을 뜻하는 시니어를 다루는 자리 (시니어 케어, 시니어 사업).
  직급이 아니라 직무 이름인 말 (상담실장, 일반 직원을 뜻하는 스태프, 디자인 직무인 아트 디렉터).
  마케팅·사업·제품·개발 디렉터는 직급이라 대상 밖이다
- 대상: 신입·주니어와 시니어를 함께 뽑는 공고, 미래의 리더로 키울 신입을 뽑는 공고

"팀장에게 보고", "시니어 개발자와 함께 일함", "프로젝트를 리드한 경험 우대", "리더십" 처럼 함께
일할 사람이나 우대 조건, 역량을 설명하는 말은 뽑는 자리의 직급이 아니다.
"""

_REFERRAL_TEXT = """# 인재 추천 접수

지원자가 지원하는 채용공고가 아니라 지인을 추천받는 글은 대상 밖이다.

- 대상 밖: 추천인이 후보자 정보를 적어 내는 글, 사외·사내 추천 제도나 추천 보상금을 안내하는 글,
  추천받은 사람만 지원할 수 있고 일반 지원은 받지 않는 글
- 대상: 누구나 지원하는 채용공고에 추천 제도나 추천 보상금 안내가 덧붙은 글. 추천서 제출이나
  추천인 기재를 받는 공고
- 대상: 상품·콘텐츠를 추천하는 기능을 만들거나 운영하는 자리 (추천 개발 엔지니어, 추천 시스템
  개발자, 음악 추천 서비스 운영). 제목의 `추천` 이 사람을 추천받는다는 뜻인지 분명하지 않으면 인재
  추천 접수로 보지 않는다
"""


class TitleVerdict(BaseModel):
    index: int
    verdict: Literal["in", "out", "unknown"]


class TitleAnswer(BaseModel):
    items: list[TitleVerdict]


class BodyAnswer(BaseModel):
    verdict: Literal["in", "out"]
    fields: list[str]
    reason: str


class ScreenError(RuntimeError):
    """판정하지 못했다. 부르는 쪽은 공고를 그대로 수집한다."""


@dataclass(frozen=True)
class BodyVerdict:
    verdict: str
    reason: str


def targets_text(fields: Sequence[str]) -> str:
    """프롬프트에 싣는 대상 직군과 경력, 직급. 직군마다 딸린 직무를 같이 적어 경계를 보인다.

    직군을 모두 켜 두었으면(`fields` 가 빔) 모든 직군이 대상이라고 적는다.
    """
    if fields:
        lines = [f"- {name}: {', '.join(job_roles.role_labels(name))}" for name in fields]
        field_text = "\n".join(lines)
    else:
        field_text = "모든 직군이 대상이다. 직군으로는 거르지 않는다."
    years = target_fields.MAX_CAREER_YEARS
    least = target_fields.MAX_MIN_CAREER_YEARS
    career_text = (
        f"요구 경력의 위가 {years}년 이하인 자리가 대상이다. 신입, 인턴, 경력 무관, "
        f'"1~{years}년", "{years}년 이하" 처럼 범위의 위가 {years}년 이하인 자리는 대상이다. '
        f'"2~10년", "{years}~5년" 처럼 범위의 위가 {years}년을 넘으면 아래가 낮아도 대상 밖이다. '
        f"요구하는 최소 경력이 {least + 1}년 이상인 자리는 범위와 상관없이 대상 밖이다. "
        f'"경력 {least}년 이상" 은 대상이고, "경력 {least + 1}년", "{least + 1}년 이상", '
        f'"{least + 1}~{years}년", "7년 이상" 은 대상 밖이다. "5년 이상 우대" 처럼 우대일 '
        "뿐인 조건은 경력 조건으로 보지 않는다."
    )
    return (
        f"# 대상 직군\n\n{field_text}\n\n# 대상 경력\n\n{career_text}\n\n"
        f"{_LEVEL_TEXT}\n{_REFERRAL_TEXT}"
    )


def title_prompt(fields: Sequence[str], titles: Sequence[str]) -> str:
    listed = "\n".join(f"{index}. {title.strip()}" for index, title in enumerate(titles))
    return f"{targets_text(fields)}\n{_TITLE_TASK}\n# 제목\n\n{listed}\n"


def body_prompt(fields: Sequence[str], title: str, body: str) -> str:
    if len(body) > MAX_BODY_CHARS:
        logger.warning("직군 거르기에 보낸 글이 %d자라 앞 %d자만 보냈다", len(body), MAX_BODY_CHARS)
    clipped = body[:MAX_BODY_CHARS]
    return f"{targets_text(fields)}\n{_BODY_TASK}\n# 공고\n\n제목: {title.strip()}\n\n{clipped}\n"


class Screener:
    """대상 직군으로 공고를 가른다. 호출은 성공·실패 모두 `llm_calls` 에 남긴다."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        fields: Sequence[str],
        *,
        settings: Settings | None = None,
        client: Any | None = None,
    ) -> None:
        self._conn = conn
        self.fields = tuple(fields)
        self._settings = settings
        self._client = client

    async def titles(self, titles: Sequence[str]) -> list[str]:
        """제목마다 `in`/`out`/`unknown`. 답에 빠진 제목은 `unknown` 이다."""
        verdicts: list[str] = []
        for start in range(0, len(titles), TITLE_BATCH):
            chunk = titles[start : start + TITLE_BATCH]
            text = await self._call(title_prompt(self.fields, chunk), TitleAnswer, "제목 거르기")
            try:
                answer = TitleAnswer.model_validate_json(text)
            except ValidationError as exc:
                raise ScreenError(f"제목 거르기 답을 읽을 수 없다: {exc}") from exc
            by_index = {item.index: item.verdict for item in answer.items}
            verdicts.extend(by_index.get(index, UNKNOWN) for index in range(len(chunk)))
        return verdicts

    async def body(self, title: str, body: str) -> BodyVerdict:
        """공고 하나가 대상 직군을 하나라도 뽑는가."""
        text = await self._call(body_prompt(self.fields, title, body), BodyAnswer, "본문 거르기")
        try:
            answer = BodyAnswer.model_validate_json(text)
        except ValidationError as exc:
            raise ScreenError(f"본문 거르기 답을 읽을 수 없다: {exc}") from exc
        fields = ", ".join(answer.fields)
        reason = f"{answer.reason.strip()} ({fields})" if fields else answer.reason.strip()
        return BodyVerdict(verdict=answer.verdict, reason=reason[:MAX_REASON_CHARS])

    async def _call(self, prompt: str, schema: type[BaseModel], kind: str) -> str:
        # 화면에서 고른 제공자와 모델을 부를 때마다 다시 읽는다 (`app/llm/settings.py`)
        try:
            resolved = llm_settings.settings_for(self._conn, CLASSIFY, self._settings)
            provider, model = for_feature(CLASSIFY, resolved)
            client = self._client or provider.build_client(resolved)
        except LlmCallError as exc:
            raise ScreenError(f"AI 를 부를 수 없다: {exc}") from exc
        try:
            text, usage = await provider.call_model(
                client,
                model,
                prompt,
                1,
                kind,
                response_schema=schema,
                system_instruction=INSTRUCTION,
            )
        except LlmCallError as exc:
            # 응답을 받지 못한 호출도 남긴다. 토큰은 알 수 없어 0 이다
            failed = Usage(
                provider=provider.name,
                model=model,
                input_tokens=0,
                output_tokens=0,
                total_tokens=0,
                latency_ms=0,
            )
            record_call(
                self._conn,
                feature=COLLECT_SCREEN,
                usage=failed,
                ok=False,
                error=f"{exc.reason}: {exc}",
            )
            raise ScreenError(f"AI 호출이 실패했다: {exc}") from exc
        record_call(self._conn, feature=COLLECT_SCREEN, usage=usage)
        return text


def make_screener(conn: sqlite3.Connection) -> Screener | None:
    """이 실행이 쓸 거르개. 직군을 모두 켜 두어도 경력은 거른다."""
    return Screener(conn, target_fields.filtering_fields(conn))


def record_screened(
    conn: sqlite3.Connection, workflow_id: int, source_url: str, title: str, stage: str, reason: str
) -> None:
    """거른 공고를 남긴다. 같은 주소가 이미 있으면 그대로 둔다."""
    conn.execute(
        "INSERT OR IGNORE INTO screened_jobs (workflow_id, source_url, title, stage, reason)"
        " VALUES (?, ?, ?, ?, ?)",
        (workflow_id, source_url, title, stage, reason[:MAX_REASON_CHARS]),
    )


def is_screened(conn: sqlite3.Connection, workflow_id: int, source_url: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM screened_jobs WHERE workflow_id = ? AND source_url = ? LIMIT 1",
        (workflow_id, source_url),
    ).fetchone()
    return row is not None
