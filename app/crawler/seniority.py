"""제목만으로 팀장·시니어급을 뽑는 공고인지 본다 (2026-12-28 결정).

오공고는 인턴~3년차 공고만 올린다(`app/crawler/target_fields.py`). 팀장·시니어급 공고는 연차를 적지
않는 일이 많아 경력 조건만으로는 걸러지지 않는다.

**뜻이 분명한 말만 여기서 본다.** 애매한 말은 AI 가 제목과 본문을 읽고 가른다
(`app/crawler/screen.py`). `lead` 는 잠재 고객이라는 마케팅 용어(`Lead Generation`)이기도 하고,
`시니어` 는 고령층(`시니어 케어`)이기도 하고, `실장`·`디렉터`·`총괄` 은 직급이 아닌 직무 이름으로도
쓰인다. 신입·주니어를 함께 적은 제목도 섞어 뽑는 공고일 수 있어 AI 에게 넘긴다.
"""

from __future__ import annotations

import re

# `시니어 케어` 처럼 고령층을 가리키는 말이 뒤에 온다
_ELDERLY = (
    r"(?:케어|돌봄|사업|타운|하우|주택|주거|라이프|레지던스|플랫폼|세대|고객|복지|헬스|커뮤니티|산업"
    r"|시설|비즈|마케팅|교육|프로그램|클럽|푸드|스포츠|모델|시장|여가|금융|일자리|센터|서비스)"
)
_ELDERLY_EN = r"(?:care|living|home|housing|citizens?|center|centre|community|health|market)"
_TEAM = (
    r"(?:팀|파트|그룹|셀|스쿼드|챕터|테크|개발|엔지니어링|프론트엔드|백엔드|디자인|기획|프로덕트)"
)
_TEAM_EN = r"(?:team|tech(?:nical)?|part|squad|chapter|engineering|group)"

_SENIOR = re.compile(
    "|".join(
        (
            rf"시니어(?!\s*{_ELDERLY})",
            rf"\bsenior\b(?!\s+{_ELDERLY_EN}\b)",
            # `SR` 은 회사 이름(수서고속철도)이라 점이 있거나 영어 직무가 이어질 때만 본다
            r"\bsr\.|(?-i:\bSr\s+(?=[A-Z]))",
            # `팀장기 계약직`, `팀장 비서`, `본부장 직속` 은 그 사람을 뽑는 공고가 아니다
            r"(?:팀|파트|본부|그룹|부문|부서)장(?!님|기\s*(?:간|계약|근속)|\s*(?:비서|보좌|직속|수행))",
            rf"{_TEAM}\s*리더(?!십|스|보드)",
            rf"{_TEAM}\s*리드(?!\s*[가-힣])",
            r"리더급|시니어급|임원급|수석\s*(?:연구원|엔지니어|매니저|컨설턴트|급)",
            r"책임\s*(?:연구원|엔지니어|급)",
            rf"\b{_TEAM_EN}[\s-]*lead(?:er)?\b(?!\s*(?:gen|nurtur|manag))",
            r"\bhead\s+of\b|\bprincipal\b|\bvice\s+president\b",
        )
    ),
    re.IGNORECASE,
)
# 낮은 연차도 함께 뽑는다고 적었다
_JUNIOR = re.compile(
    r"신입|인턴|주니어|경력\s*무관|\bjunior\b|\bjr\b|\bintern(?:ship)?\b|\bentry\b|new\s*grad",
    re.IGNORECASE,
)

REASON = "제목이 팀장·시니어급"

# `normalized_jobs n` 한 행이 팀장·시니어급인가. 분류가 지은 제목과, 직무로 나누지 않은 공고면
# 사이트 제목도 본다. `is_senior_title` 은 `app/db.py` 가 연결마다 등록한다
SENIOR_SQL = """(is_senior_title(n.title)
    OR (NOT EXISTS (SELECT 1 FROM normalized_jobs o
                     WHERE o.raw_job_id = n.raw_job_id AND o.part != n.part)
        AND is_senior_title((SELECT json_extract(r.raw_data_json, '$.title')
                               FROM raw_jobs r WHERE r.id = n.raw_job_id))))"""


def is_senior_title(title: object) -> bool:
    """제목이 팀장·시니어급만 뽑는다고 분명히 말하는가. 애매하면 False 다."""
    if not isinstance(title, str):
        return False
    return _SENIOR.search(title) is not None and _JUNIOR.search(title) is None
