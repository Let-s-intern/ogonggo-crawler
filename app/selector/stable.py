"""배포마다 바뀌는 클래스 이름을 셀렉터에서 걷어낸다.

그리팅(greetinghr) 같은 곳은 styled-components 와 emotion 이 클래스를 만든다.

- `opening-list__OpeningItemContainer-sc-ece8b094-2` : 끝의 `-sc-해시-번호` 는 배포마다, 번호는
  컴포넌트가 하나 늘 때마다 달라진다. 코르트(2026-12-09)는 `-2` 가 `-1` 이 되어 목록이 0개 잡혔다
- `hfouPZ`, `nGLLu`, `gxoss` : 스타일 조합에서 나온 해시. 사이트마다 다르고 자주 바뀐다
- `sc-aYaIB` : 이름 없는 styled 컴포넌트 아이디

모델이 만든 셀렉터도, 운영자가 저장해 둔 셀렉터도 이 이름을 그대로 들고 있어서 사이트가 한 번
배포되면 한꺼번에 0개 매칭이 된다. 여기서는 이름만 걷어낸다.

- `.Name-sc-해시-N` → `[class*="Name"]` (이름 앞부분만 본다)
- 해시 클래스 `.hfouPZ`, `.sc-aYaIB` → 뺀다
- 그리팅 목록 항목 앞에 붙은 `ul.해시 >` → 뺀다 (`a[data-testid="공고_아이템"]` 만으로 잡힌다)

이름 없는 요소를 대신 가리킬 자리는 여기서 짐작하지 않는다. 그리팅 공고 상세 제목은 `sc-aYaIB`
하나뿐이라 걷어내면 아무 span 이나 잡히므로, 제목 전용 셀렉터(`GREETING_DETAIL_TITLE`)로 바꾼다.
"""

from __future__ import annotations

import re

from app.selector.schema import SelectorSet

# 이름 있는 styled-components 클래스: `.Name-sc-ece8b094-2`, 앞에 점이 없는 잘못 적힌 것도 받는다
_STYLED_DOT = re.compile(r"\.([A-Za-z][\w-]*?)-sc-[0-9a-f]{6,8}-\d+")
_STYLED_BARE = re.compile(r"(?:^|(?<=[\s>+~,]))([A-Za-z][\w-]*?)-sc-[0-9a-f]{6,8}-\d+")
# 이름 없는 styled 아이디 `.sc-aYaIB`
_ANON_STYLED = re.compile(r"\.sc-[A-Za-z]{5,6}(?![\w-])")
# 대소문자가 섞인 5~7자 해시 `.hfouPZ`. 의미 있는 이름(`ql-editor`, `desktop`)은 대문자가 없다
_HASH_CLASS = re.compile(r"\.(?=[A-Za-z0-9]*[a-z])(?=[A-Za-z0-9]*[A-Z])[A-Za-z0-9]{5,7}(?![\w-])")
# 그리팅 목록 항목 앞의 `ul` (해시 클래스를 뺀 뒤 남는다)
_UL_BEFORE_ITEM = re.compile(r"^ul(?:\.[a-z]{5,6})?\s*(?:>\s*)?(?=a\[)")
_BARE_UL_ITEM = re.compile(r"^ul(?:\.[a-z]{5,6})?\s*>\s*a$")
_GREETING_ITEM = 'a[data-testid="공고_아이템"]'

# 그리팅 공고 상세 제목. PC 판은 한 칸 더 들어가 있고 모바일 판은 바로 아래다. 둘 다 같은 글이다
GREETING_DETAIL_TITLE = (
    '[data-testid="공고_상세_모바일"] > span:first-child, '
    '[data-testid="공고_상세_PC"] > div > span:first-child'
)


GREETING_SUMMARY_VALUE = '[data-testid="공고_요약_컴포넌트_내용"]'


def stabilize(selector: str) -> str:
    """셀렉터 한 개에서 배포마다 바뀌는 이름을 걷어낸다. 바꿀 것이 없으면 그대로 돌려준다."""
    if not selector:
        return selector
    out = _STYLED_DOT.sub(lambda m: f'[class*="{m.group(1)}"]', selector)
    out = _STYLED_BARE.sub(lambda m: f'[class*="{m.group(1)}"]', out)
    out = _ANON_STYLED.sub("", out)
    out = _HASH_CLASS.sub("", out)
    out = " ".join(out.split())
    if _BARE_UL_ITEM.match(out):
        return _GREETING_ITEM
    return _UL_BEFORE_ITEM.sub("", out)


def stabilize_detail_title(selector: str) -> str:
    """상세 제목. 그리팅의 이름 없는 span 이었으면 제목 전용 셀렉터로 바꾼다."""
    if re.search(r"sc-aYaIB|\.(?:hfouPZ|nGLLu)\b|^span\.(?:hfouPZ|nGLLu)", selector or ""):
        return GREETING_DETAIL_TITLE
    return stabilize(selector)


def stabilize_selectors(data: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    """저장 모양(`{"list": {...}, "detail": {...}}`)의 셀렉터 값을 전부 안정화한 새 사전.

    `list.link_template` 은 셀렉터가 아니라 주소 형식이라 건드리지 않는다.
    """
    result: dict[str, dict[str, str]] = {}
    for section, fields in data.items():
        result[section] = {}
        for name, value in fields.items():
            if not isinstance(value, str) or (section == "list" and name == "link_template"):
                result[section][name] = value
            elif section == "detail" and name == "title":
                result[section][name] = stabilize_detail_title(value)
            else:
                new = stabilize(value)
                # 이름 없는 span 하나만 남으면 아무 span 이나 잡힌다. 요약 칸의 값 span 으로 둔다
                result[section][name] = GREETING_SUMMARY_VALUE if new == "span" else new
    return result


def stabilize_set(selectors: SelectorSet) -> SelectorSet:
    """`SelectorSet` 판. 모델이 만든 셀렉터를 저장 전에 안정화한다."""
    return SelectorSet.model_validate(stabilize_selectors(selectors.model_dump()))
