"""상시 인재 풀 등록과 인재 추천 접수는 채용 공고가 아니다. 제목으로 알아본다.

목록 제목이 그러면 상세를 열지 않고, 상세 제목에서 드러나면 저장하지 않는다. 전송도 한 번 더 막는다
(`TALENT_POOL_SQL`).

2026-09-17 결정. LG 목록에 "[본사] 상시 인재 Pool 등록", "LG화학 상시 인재등록 공고",
"인재 상시 DB 등록용" 같은 항목이 섞여 들어와 공고로 쌓였다. 뽑는 자리가 정해지지 않은 이력서
접수라 오공고에 올리지 않는다.

띄어쓰기·대소문자를 지우고 글자 조각으로 본다. "인재 채용" 처럼 흔한 말은 넣지 않는다 — 진짜
공고가 빠지는 쪽이 인재 풀이 한 건 섞이는 쪽보다 나쁘다.

2027-01-01 결정(LC-3799). "인재 추천 안내 및 신청"(알엑스), "사외추천제도 안내&신청"(모두싸인) 처럼
지인을 추천받는 글도 거른다. 지원자가 지원하는 공고가 아니다. `추천` 만으로는 거르지 않는다 —
"추천 개발 엔지니어", "음악 추천 서비스 운영" 은 진짜 공고다. 제목에 드러나지 않는 추천 접수는
본문을 보는 AI 가 가른다 (`app/crawler/screen.py`).
"""

from __future__ import annotations

import re

MARKERS: tuple[str, ...] = (
    "인재pool",
    "인재풀",
    "talentpool",
    "인재등록",
    "인재db",
    "db등록",
    "상시등록",
)

# 지인을 추천받는 글. "인재추천 알고리즘 개발자" 처럼 추천 기능을 만드는 자리는 뺀다
_REFERRAL = re.compile(
    r"(?:인재|사외|사내)추천"
    r"(?!(?:ai|서비스|시스템|알고리즘|솔루션|플랫폼|엔진|모델|로직|기능))"
)

REASON = "제목이 인재 풀 등록·인재 추천 접수"

# `normalized_jobs n` 한 행이 인재 풀·인재 추천 접수인가. 분류가 지은 제목에서 그 말이 빠져도 알도록
# 사이트 제목도 본다. 접수 글 하나를 직무로 나눈 것이면 모든 번호가 그렇다. `is_talent_pool` 은
# `app/db.py` 가 연결마다 등록한다
TALENT_POOL_SQL = """(is_talent_pool(n.title)
    OR is_talent_pool((SELECT json_extract(r.raw_data_json, '$.title')
                         FROM raw_jobs r WHERE r.id = n.raw_job_id)))"""


def is_talent_pool(title: object) -> bool:
    """제목이 인재 풀·인재 등록·인재 추천 접수인가. 제목이 비면 모른다 — 공고로 본다."""
    if not isinstance(title, str):
        return False
    squashed = re.sub(r"\s+", "", title).lower()
    return any(marker in squashed for marker in MARKERS) or _REFERRAL.search(squashed) is not None
