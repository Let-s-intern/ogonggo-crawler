"""원문이 상시 모집이라고 말하는지 글자로 본다 (2026-12-27 결정, 2026-12-28 표현을 넓힘).

마감일이 빈 공고는 정규화가 모두 상시 채용으로 두지만(`settle_fields`), 그중에는 마감일을 읽지 못한
공고가 섞여 있어 품질 검사가 자동 전송을 막는다. 원문에 상시 모집이라고 적힌 공고만 이 마감일
검사를 통과한다 (`app/classify/gate.py`). 날짜 없이 뽑을 때까지 받는 공고(`채용 시 마감`)도 같다.

## 자리에 따라 보는 말이 다르다

| 자리 | 인정하는 말 |
|---|---|
| 제목·본문 (`says`) | 상시모집, 채용 시 마감, open until filled, hiring on a rolling basis |
| 마감일 칸·정보 칸 (`is_deadline_label`) | 위의 말과 상시 접수, 수시채용, 마감일 없음, year-round |

뒤의 말은 칸에 그 말만 적혔을 때만 본다. 본문에서는 `교육비 상시 지원`, 회사 채용 방식을 소개하는
`수시채용` 처럼 다른 뜻으로 쓰인다. `상시`·`수시` 한 단어는 마감일 칸에서만 본다 — 정보 칸에서는
무엇이 상시인지 알 수 없다.

영어로만 적는 공고도 같은 표로 읽는다. 나인하이어 영어 화면은 `상시 모집` 을 `Year-round`, `채용 시
마감` 을 `Open until filled` 로 적는다. `Year-round` 는 본문에서 근무 기간으로, `Open-ended` 는 정보
칸에서도 무기한 계약으로 쓰여 각각 칸과 마감일 칸에서만 본다.

본문의 `채용 시 마감` 과 영어 표현은 같은 줄에 날짜가 있으면 보지 않는다.
`12/31까지 (채용 시 마감)` 은 마감일이 있는 공고다.
"""

from __future__ import annotations

import re

# 개인정보 안내의 `상시 모집 목적의 인재풀 등록` 은 이 공고의 말이 아니다
_ALWAYS = r"상시\s*(?:모집|채용)(?!\s*목적)"
# `채용 시 마감`, `충원시까지`, `모집 완료 시 마감`. `채용 시 마감될 수 있습니다` 는 마감일이 있는
# 공고의 조기 마감 안내이고 `채용 시 마감일` 은 다른 말이다
_FILLED = r"(?:채용|충원|모집|선발)\s*(?:완료\s*)?시\s*(?:까지|마감(?!일|\s*[될할]\s*수))"
_ROLE_EN = r"(?:(?:the|this|all|a)\s+)?(?:(?:open|right|suitable)\s+)?"
_FILLED_EN = (
    rf"until\s+filled|(?:until|when|once)\s+{_ROLE_EN}(?:positions?|roles?|vacanc(?:y|ies))\s+"
    r"(?:(?:is|are|has\s+been|have\s+been)\s+)?filled"
    rf"|until\s+(?:we\s+)?(?:fill|find|hire)\s+{_ROLE_EN}(?:position|role|candidate|person)"
    rf"|until\s+{_ROLE_EN}(?:candidate|person)\s+is\s+(?:found|hired|selected)"
    r"|until\s+(?:the\s+)?(?:recruitment|hiring)\s+is\s+completed?"
)
# 본문에서도 채용 이야기로만 쓰이는 영어
_ALWAYS_EN = (
    r"(?:applica|candidate|hir|recruit)\w*\b[^.\n]{0,60}\bon\s+a\s+rolling\s+basis"
    r"|no\s+(?:(?:fixed|set|specific)\s+)?(?:application\s+deadline|closing\s+date)"
)

_ALWAYS_TEXT = re.compile(
    rf"{_ALWAYS}|(?:서류|지원서|입사\s*지원|원서|이력서)\s*(?:는\s*)?상시\s*접수"
)
_FILLED_TEXT = re.compile(rf"{_FILLED}|{_FILLED_EN}|{_ALWAYS_EN}", re.IGNORECASE)
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_DATE = re.compile(
    rf"\d{{1,4}}\s*[./\-년월]\s*\d{{1,2}}|\b{_MONTH}\s+\d{{1,2}}"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}",
    re.IGNORECASE,
)

_WORDS = (
    rf"(?:{_ALWAYS}|상시\s*(?:접수|지원)|수시\s*(?:모집|채용|접수|지원)|{_FILLED}"
    r"|(?:별도\s*)?마감(?:일|\s*기한)?\s*(?:이\s*)?없음"
    rf"|(?:open\s+)?(?:{_FILLED_EN})|{_ALWAYS_EN}|always\s+(?:open|hiring)"
    # 본문의 `ongoing recruitment` 는 채용 담당자가 맡을 업무일 수 있어 칸에서만 본다
    r"|(?:year[\s-]round|ongoing|continuous|rolling)\s+(?:recruitment|recruiting|hiring)"
    r"|year[\s-]round|(?:(?:open\s+)?on\s+a\s+)?rolling(?:\s+basis)?|until\s+further\s+notice|no\s+deadline)"
)
_NAME = (
    r"(?:(?:(?:모집|접수|지원|채용)?\s*마감일?|(?:모집|접수|지원|채용)\s*기간"
    r"|(?:(?:application|recruitment|hiring)\s+)?(?:deadline|period)|closing\s+date)\s*[:：]?\s*)?"
)
_LABEL = re.compile(
    rf"{_NAME}{_WORDS}(?:\s*\(\s*{_WORDS}\s*\)|\s*[,/·]\s*{_WORDS})?", re.IGNORECASE
)
_BARE = re.compile(rf"{_NAME}(?:상시|수시|open[\s-]ended|ongoing|none)", re.IGNORECASE)
_PERIOD = re.compile(r"\s*[~〜]\s*")

# `normalized_jobs n` 한 행의 수집 원문이 상시 모집이라고 말하는가. 사이트의 마감일 칸·제목·본문을
# 본다. 본문 밖 정보 칸의 말은 수집이 마감일 칸에 넣어 둔다 (`app/crawler/parser.py` 의
# `open_deadline_label`). 페이지 전체 글(`source_text`)은 메뉴의 `상시채용` 이 섞여 보지 않는다.
# 두 함수는 `app/db.py` 가 연결마다 등록한다
ALWAYS_OPEN_SQL = (
    "EXISTS (SELECT 1 FROM raw_jobs r WHERE r.id = n.raw_job_id AND ("
    "open_deadline(json_extract(r.raw_data_json, '$.recruitment_end_at'))"
    " OR says_always_open(json_extract(r.raw_data_json, '$.title'))"
    " OR says_always_open(json_extract(r.raw_data_json, '$.body'))))"
)


def says(text: object) -> bool:
    """글에 상시 모집이라고 적혀 있는가."""
    if not isinstance(text, str):
        return False
    if _ALWAYS_TEXT.search(text):
        return True
    return any(_FILLED_TEXT.search(line) and not _DATE.search(line) for line in text.splitlines())


def is_deadline_label(text: str) -> bool:
    """글자 전체가 마감이 없다는 표기인지 본다."""
    return _LABEL.fullmatch(text.strip()) is not None


def open_deadline(text: object) -> bool:
    """마감일 칸의 값이 마감이 없다는 뜻인가. `2026-12-01 ~ 상시` 처럼 기간이면 뒤쪽을 본다."""
    if not isinstance(text, str):
        return False
    end = _PERIOD.split(text.strip(), maxsplit=1)[-1]
    return (
        is_deadline_label(end)
        or _BARE.fullmatch(end) is not None
        or (says(end) and _DATE.search(end) is None)
    )
