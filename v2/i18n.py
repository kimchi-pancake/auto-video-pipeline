"""
v2/i18n.py — 영어 자막·제목·설명.

한국어 영상은 그대로 두고, 대본을 무료 LLM으로 번역해 유튜브 영어 자막 트랙(captions.insert)과
영어 제목·설명(localizations)으로 올린다. 번역이 원문에 없는 숫자를 만들면(또는 한글이 남으면) 다시 쓰게 하고,
끝내 통과 못 하면 영어 자막은 올리지 않는다(틀린 번역보다 없는 게 낫다).
문장 타이밍은 렌더 때 저장해 둔 cues(문장별 시작·끝)를 쓴다.
"""
from __future__ import annotations

import re
import textwrap
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from utils.logger import get_logger
from v2.llm import LLMValidationError, call_json

logger = get_logger(__name__)

_HANGUL = re.compile(r"[가-힣ㄱ-ㅎㅏ-ㅣ]")
_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")
_KO_UNIT = {"만": 1e4, "억": 1e8, "조": 1e12}
_EN_UNIT = {"thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12, "k": 1e3, "m": 1e6, "b": 1e9}


_KO_RUN = re.compile(r"\d[\d,]*(?:\.\d+)?\s*[조억만천백]?(?:\s*(?:\d[\d,]*(?:\.\d+)?\s*)?[조억만천백])*")
_KO_TOK = re.compile(r"(\d[\d,]*(?:\.\d+)?)?\s*([조억만천백])?")
_UV = {"조": 1e12, "억": 1e8, "만": 1e4, "천": 1e3, "백": 1e2}


def ko_numbers(text: str) -> List[float]:
    """'1억 4천만' → 140000000, '5080만' → 50800000, '300' → 300. 월(10월)은 날짜라 제외."""
    out = []
    for m in _KO_RUN.finditer(text):
        run = m.group(0)
        if text[m.end():m.end() + 1] == "월":
            continue
        total = block = 0.0
        for t in _KO_TOK.finditer(run):
            num, unit = t.group(1), t.group(2)
            if not num and not unit:
                continue
            n = float(num.replace(",", "")) if num else None
            if unit is None:
                total += n
            elif unit in "천백":
                block += (n if n is not None else 1) * _UV[unit]
            else:
                total += ((block + n) if n is not None else (block or 1)) * _UV[unit]
                block = 0.0
        total += block
        out.append(total)
    return out


_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
          "twelve": 12, "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9,
          "tenth": 10, "twice": 2, "half": 0.5, "hundred": 100, "thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12}


def _en_values(text: str) -> List[float]:
    out = []
    low = text.lower()
    for w, v in _WORDS.items():
        if re.search(r"\b" + w + r"\b", low):
            out.append(float(v))
    # 'hundred million' 같은 조합
    for m in re.finditer(r"\b(?:(a|one)\s+)?(hundred|thousand)\s+(thousand|million|billion|trillion)\b", low):
        out.append(_WORDS[m.group(2)] * _WORDS[m.group(3)])
    for m in re.finditer(r"(\d[\d,]*(?:\.\d+)?)(?:\s*(thousand|million|billion|trillion|k|m|b)\b)?", text, re.I):
        v = float(m.group(1).replace(",", ""))
        out.append(v * _EN_UNIT.get((m.group(2) or "").lower(), 1))
        out.append(v)
    return out


def _has(values: List[float], target: float) -> bool:
    return any(abs(v - target) <= max(1e-6, abs(target) * 1e-3) for v in values)


def check_numbers(ko: str, en: str) -> Optional[str]:
    """한국어에 있는 숫자는 영어에도 같은 값으로 있어야 한다(순위·연도·퍼센트·금액)."""
    en_vals = _en_values(en)
    for val in ko_numbers(ko):
        if val == 1:  # '1온스·1위·제1차'는 영어에서 a/per/top/first 로 흡수되는 경우가 많아 검사하지 않는다
            continue
        if not _has(en_vals, val):
            return f"숫자 {val:g} 가 영어에 없음"
    return None


def _prompt(title: str, summary: str, sentences: List[str]) -> str:
    numbered = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(sentences))
    return f"""한국어 유튜브 쇼츠 대본을 영어 자막용으로 번역해라.

제목: {title}
요약 문장: {summary}
문장(번호 순서 그대로):
{numbered}

규칙:
- 문장 개수는 정확히 {len(sentences)}개. 합치거나 쪼개지 말고 번호 순서대로 1:1 번역.
- 자막이므로 짧고 자연스러운 현대 영어. 문장당 가능하면 90자 이내.
- 원문에 없는 사실·숫자·평가를 더하지 마라. 숫자·연도·퍼센트·순위는 원문과 같은 값으로, 아라비아 숫자로 써라(5080만 달러 = $50.8 million, 1억 = 100 million, 1위 = No. 1 또는 1st; one/first 같은 낱말 금지).
- 사람·회사·지명은 영어권에서 통용되는 표기(없으면 로마자). 한글 문자를 남기지 마라.
- 제목은 영어 쇼츠 제목답게 70자 이내, 낚시·과장 금지. 끝에 #Shorts는 붙이지 마라.

JSON만 출력: {{"title":"...","summary":"...","sentences":["...", "..."]}}"""


def translate(title: str, summary: str, sentences: List[str]) -> Dict:
    def validate(d):
        if not isinstance(d, dict) or not isinstance(d.get("sentences"), list):
            raise ValueError("sentences 배열이 없음")
        if len(d["sentences"]) != len(sentences):
            raise ValueError(f"문장 수가 {len(sentences)}개여야 하는데 {len(d['sentences'])}개")
        for k in ("title", "summary"):
            if not isinstance(d.get(k), str) or not d[k].strip():
                raise ValueError(f"{k} 가 비어 있음")
        for i, (ko, en) in enumerate(zip(sentences, d["sentences"]), 1):
            if not isinstance(en, str) or not en.strip():
                raise ValueError(f"{i}번 문장이 비어 있음")
            if _HANGUL.search(en):
                raise ValueError(f"{i}번 문장에 한글이 남음")
            bad = check_numbers(ko, en)
            if bad:
                raise ValueError(f"{i}번 문장: {bad}")
        if _HANGUL.search(d["title"] + d["summary"]):
            raise ValueError("제목/요약에 한글이 남음")
        bad = check_numbers(title, d["title"])
        if bad:
            raise ValueError(f"제목: {bad}")

    d = call_json(_prompt(title, summary, sentences), validate=validate, max_tokens=6000, repairs=3)
    d["title"] = d["title"].strip()[:95]
    return d


def sentences_of(job: Dict) -> List[str]:
    from v2.render import _segments
    out: List[str] = []
    for sc in job["script"]["scenes"]:
        out += _segments(sc["narration"])
    return out


def ensure_english(job: Dict) -> Optional[Dict]:
    """job['i18n']['en'] 에 번역을 저장(이미 있으면 재사용). 실패하면 None."""
    i18n = job.setdefault("i18n", {})
    if i18n.get("en"):
        return i18n["en"]
    sents = sentences_of(job)
    summary = job["script"]["scenes"][-1]["narration"]
    try:
        en = translate(job["script"]["title"], summary, sents)
    except LLMValidationError as e:
        logger.warning("영어 번역 검증 실패(자막 생략): %s", e)
        return None
    except Exception as e:  # noqa: BLE001  (모델 장애 등 — 다음 실행에서 재시도)
        logger.warning("영어 번역 실패(나중에 재시도): %s", e)
        return None
    i18n["en"] = en
    return en


# ── SRT ─────────────────────────────────────────────────

def _t(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_srt(path: Path) -> List[Tuple[float, float, str]]:
    txt = Path(path).read_text(encoding="utf-8-sig")
    out = []
    for block in re.split(r"\n\s*\n", txt.strip()):
        lines = [l for l in block.splitlines() if l.strip()]
        if len(lines) < 3:
            continue
        m = re.match(r"(\d+):(\d+):(\d+),(\d+)\s*-->\s*(\d+):(\d+):(\d+),(\d+)", lines[1])
        if not m:
            continue
        a = [int(x) for x in m.groups()]
        out.append((a[0] * 3600 + a[1] * 60 + a[2] + a[3] / 1000, a[4] * 3600 + a[5] * 60 + a[6] + a[7] / 1000, " ".join(lines[2:])))
    return out


def build_srt(cues: List[List[float]], sentences: List[str]) -> str:
    assert len(cues) == len(sentences)
    blocks = []
    for i, ((s, e), text) in enumerate(zip(cues, sentences), 1):
        wrapped = "\n".join(textwrap.wrap(text.strip(), width=42, break_long_words=False)[:3])
        blocks.append(f"{i}\n{_t(s)} --> {_t(e)}\n{wrapped}\n")
    return "\n".join(blocks)


# ── 설명란 ──────────────────────────────────────────────

def build_description_en(job: Dict, en: Dict) -> str:
    from v2.publish import build_description
    ko = build_description(job).splitlines()
    lines = [en["title"], "", en["summary"], ""]
    started = False
    for l in ko:
        if l.startswith("[출처]"):
            lines.append("[Sources]")
            started = True
        elif not started:
            continue
        elif l.startswith("[사진 출처]"):
            lines.append("[Photo credits] (resized, zoomed and background-blurred for this video)")
        elif l.startswith("이 영상은 위 자료를"):
            lines.append("This video was made from the sources above using AI tools (script drafting and synthetic voice).")
        else:
            lines.append(l.replace("확인일", "checked").replace("작성자 미상", "unknown author"))
    return "\n".join(lines)[:4900]
