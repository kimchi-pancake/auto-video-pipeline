"""
tts/numerals.py — 음성 모델이 잘못 읽기 쉬운 숫자(쉼표·소수점·퍼센트)만 한글 읽기로 풀어 준다.
자막에는 원래 숫자가 그대로 나온다. 단순한 정수는 모델이 문맥(세 명/삼 년)에 맞게 읽으므로 건드리지 않는다.
"""
from __future__ import annotations

import re

_D = "영일이삼사오육칠팔구"
_BIG = ["", "만", "억", "조", "경"]
_HARD = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(\s*%)?(?![\d])")


def sino(n: int) -> str:
    """5048 → 오천사십팔"""
    if n == 0:
        return "영"
    groups = []
    while n:
        n, r = divmod(n, 10000)
        groups.append(r)
    out = ""
    for i in range(len(groups) - 1, -1, -1):
        g, s = groups[i], ""
        for unit, name in ((1000, "천"), (100, "백"), (10, "십"), (1, "")):
            d, g = divmod(g, unit)
            if d:
                s += ("" if d == 1 and name else _D[d]) + name
        if s:
            out += ("" if s == "일" and i == 1 else s) + _BIG[i]
    return out


def spell_hard_numbers(text: str) -> str:
    def rep(m: "re.Match[str]") -> str:
        whole, frac, pct = m.groups()
        if "," not in whole and not frac and not pct:
            return m.group(0)
        s = sino(int(whole.replace(",", "")))
        if frac:
            s += " 점 " + "".join(_D[int(c)] for c in frac)
        return s + (" 퍼센트" if pct else "")
    return _HARD.sub(rep, text)


def spoken_length(token: str) -> float:
    """어절을 소리 내어 읽을 때의 대략적인 길이(글자 수). 숫자는 한글로 읽은 길이로 센다."""
    s = re.sub(r"\d+", lambda m: sino(int(m.group(0))), spell_hard_numbers(token))
    return len(re.sub(r"[^가-힣A-Za-z]", "", s)) + 0.5
