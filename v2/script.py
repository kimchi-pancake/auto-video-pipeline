"""
v2/script.py
=============
시청 지속률 중심 대본 생성. 출력은 JSON(장면별 나레이션 + 시각 자료 지정 + 주장·인용).
검증은 코드가 한다: 형식, 길이, 유도 멘트, 외국어, 숫자 근거, 주장 인용, 시각 자료 다양성.
"""
from __future__ import annotations

import json
import re
from typing import Dict, List

from v2.channels import ChannelProfile
from utils.logger import get_logger
from v2.llm import LLMError, call_json
from v2.research import (norm, numbers_for_prompt, numbers_in, pack_text_for_prompt, photos_for_prompt, source_numbers,
                         ungrounded_numbers, verify_claims)
from v2.sources import worldbank

logger = get_logger(__name__)

CHARS_PER_SEC = 8.4          # 2026-12-24 수퍼토닉 M1 1.15배 실측(342자 → 40.9초)
MIN_CHARS, MAX_CHARS = 80, 370  # 370자 ≈ 44초. 폴백인 Edge 목소리(초당 6.3자)로는 ≈ 59초라 이 이상 늘리지 않는다
VISUAL_TYPES = ("photo", "chart", "stat", "compare", "steps", "text")

_FILLER = re.compile(
    r"구독|좋아요|알림\s*설정|두\s*번\s*(눌|탭)|화면을\s*(두|눌)|도움이\s*되셨|끝까지\s*(보|시청)|"
    r"지금부터(입니다|가\s*진짜)|설명\s*드렸|알아\s*(봤|보았|보겠)|살펴\s*(봤|보았|보겠)|기억해\s*(두세요|두시|야\s*합니다|주세요)|믿기\s*어려운\s*사실|정체는\s*무엇|"
    r"다음\s*(영상|편)에서|댓글로|공유해\s*주세요|여러분\s*(의견|생각)은"
)
_LATIN = re.compile(r"[A-Za-z]")
_CJK = re.compile("[぀-ヿ㐀-䶿一-鿿]")  # 한자·가나는 TTS/자막에서 깨지거나 어색함
_HEDGE = re.compile(r"(해석|분석|전망|가능성|수 있|것으로 (보|여)|라는 (시각|평가|지적)|볼 수|보입니다|추정)")
_BRIDGE = re.compile(r"\?|까요|나요|쉽게\s*말|비유하|마치|처럼|한마디로")  # 근거 없이 둘 수 있는 연결 장면의 표지
MAX_BRIDGES = 2

PROMPT_RULES = """[이야기 만드는 법]
1. 소재에 가장 어울리는 구조 하나를 골라 그 흐름으로 써라(structure에 이름을 적는다). 더 좋은 흐름이 있으면 새로 만들어도 된다.
   - 의외의 사실형: 놀라운 사실 → 배경 → 원리 → 의미
   - 질문 해결형: 궁금증 → 단서 → 설명 → 답
   - 반전형: 예상되는 상황 → 실제 상황 → 차이가 생긴 이유
   - 사건 서사형: 시작 → 갈등과 변화 → 결과
   - 비교형: 두 대상의 차이 → 이유 → 핵심 결론
   - 원리 설명형: 익숙한 현상 → 작동 원리 → 실생활과의 연결
   - 결과 추적형: 현재의 결과 → 과거의 선택 → 결과가 만들어진 과정
2. 첫 장면은 [선택한 훅]의 first_line으로 시작한다(자연스럽게 다듬는 것은 가능). 인사·채널 소개·평범한 배경 설명으로 시작하지 마라.
3. 사실을 나열하지 마라. 각 장면은 앞 장면 때문에 나와야 하고("그런데", "그래서", "문제는"), 다음 장면을 볼 이유를 남겨야 한다. 장면 순서를 바꿔도 말이 되면 잘못 쓴 것이다.
   모든 장면에 새 사실을 넣을 필요는 없다. 앞 내용을 쉬운 비유로 이해시키거나 질문으로 긴장을 올리는 연결 장면을 최대 2개까지 쓸 수 있다.
   같은 내용을 다른 말로 반복하거나 결론을 일부러 늦추는 장면은 지워라.
4. 훅과 제목이 던진 궁금증은 영상 안에서 반드시 정확히 답해라. "왜"라고 물었으면 이유를 말해라. 자료에 답이 없는 질문은 던지지 마라.
5. 마지막 장면은 앞 내용 요약이 아니라, 궁금증의 답이거나 기억에 남을 마지막 사실·의미다. '~라는 해석이 있습니다', '이처럼 ~한 사례입니다', '설명드렸습니다', '~을 기억해 두세요'로 끝내지 마라.
   구독·좋아요·댓글 요청, '끝까지 보세요', 내용 없는 예고는 한 문장도 쓰지 마라. 구독할 이유는 부탁이 아니라 이야기의 만족감으로 만든다.
[문체]
6. 한국어 존댓말. 옆 사람에게 신기한 얘기를 들려주듯 쉽고 짧게, 소리 내어 읽었을 때 자연스럽게 써라. 긴 문장은 나누고 짧은 문장과 조금 긴 문장을 섞어 리듬을 만들어라. 쓸데없는 형용사는 빼라.
   전문용어는 꼭 필요할 때만 쓰고 바로 쉬운 말로 풀어라. 소재의 말투 예시(내용은 베끼지 마라):
   - 나쁨: "소금은 삼투압을 통해 미생물의 수분을 제거하여 부패를 억제합니다."  → 좋음: "소금을 뿌리면 세균 몸에서 물이 빠져나갑니다. 말라 죽으니 음식이 안 상하는 거죠."
   - 나쁨: "해당 정책은 수입업자의 비용 부담을 증가시켰습니다."  → 좋음: "그런데 그 세금, 외국 회사가 낸 게 아닙니다. 물건을 들여온 자국 회사가 냈습니다."
7. 길이는 소재에 맞게 정한다: target_seconds(15~60)를 먼저 정하고 나레이션 전체 글자 수(공백 포함)를 약 target_seconds×6.3자에 맞춰라(25초 ≈ 160자, 35초 ≈ 220자, 50초 ≈ 315자). 360자를 넘으면 탈락이니 넘칠 것 같으면 문장을 줄이지 말고 덜 중요한 장면을 통째로 빼라. 장면은 4~11개. 장면당 글자 수는 억지로 맞추지 말되 100자를 넘기지 마라. 이야기가 짧으면 짧게 끝내라.
8. 나레이션과 화면 문구에는 알파벳·한자를 쓰지 마라(약어도 한글로: 국제통화기금, 엠에스지). 숫자는 아라비아 숫자 사용 가능.
[사실 검증]
9. 숫자·연도·이름·사건·원인·결과는 [근거 자료]에 있는 것만 써라. 자료에 없으면 쓰지 말고, 있는 다른 사실로 채워라. 근거가 부족한 말을 단정하지 마라. 자료가 '설', '추정', '~로 전해진다'라고 하면 나레이션과 제목도 그렇게 말해라.
   각 장면마다 claims를 달아라: 그 장면 나레이션의 핵심 주장 1~2개.
   - kind="fact": 근거 자료에서 그대로 확인되는 사실. source(S1 등)와 quote(근거 자료 원문 일부를 그대로 복사, 10자 이상)를 반드시 쓴다.
   - kind="interpretation": 해석·분석. 나레이션에 '~로 해석됩니다/~라는 분석이 있습니다' 같은 표현을 쓴다.
   - kind="forecast": 전망. '~라면 ~할 수 있습니다'처럼 조건부로만. 가격 예측·투자 권유 금지.
   - 연결 장면(질문이나 '쉽게 말해', '마치 ~처럼' 같은 비유만 있고 새 사실·숫자가 없는 장면)만 claims를 []로 둔다.
[화면]
10. 시각 자료(visual)는 장면 내용에 실제로 맞는 것만 고른다. 맞는 사진이 없으면 stat/steps/compare/text/chart로 표현해라. 무관한 사진을 억지로 쓰지 마라.
   - photo: {"type":"photo","id":"P3"}  — [사용 가능한 사진] 목록의 id만. 같은 사진은 최대 2번.
   - chart: {"type":"chart","indicator":"지표키","countries":["KOR","USA"],"from":1990,"to":2022}  — 세계은행 실제 통계. 장면 나레이션이 그 그래프가 보여주는 내용을 말할 때만.
   - stat: {"type":"stat","big":"큰 숫자/문구(12자 이내)","small":"설명 한 줄(24자 이내)"}  — big의 숫자는 근거 자료에 있어야 한다.
   - compare: {"type":"compare","title":"","a":{"label":"","value":숫자},"b":{"label":"","value":숫자},"unit":"단위"}  — 두 값 모두 근거 자료에 있어야 한다.
   - steps: {"type":"steps","title":"","items":["원인","과정","결과"]}  — 항목 2~4개, 각 14자 이내. 인과 순서.
   - text: {"type":"text","headline":"핵심 문구(20자 이내)","sub":""}
11. 서로 다른 시각 유형을 최소 3종 이상 섞고, 같은 유형이 3장면 연속되지 않게 한다. 첫 장면은 photo 또는 stat 권장. compare의 value에 연도를 넣지 마라(연도는 크기 비교가 아니다).
"""

# 초안을 다시 읽고 고치는 단계(편집자 역할). 사용자 프롬프트의 '최종 검수' 항목을 그대로 쓴다.
REVIEW_RULES = """[할 일] 위 규칙으로 쓴 아래 초안을 냉정한 편집자로서 검수하고, 문제를 고친 최종본을 출력해라.
1. 첫 1~2초 안에 관심을 끄는가? 첫 장면만 봐도 무엇이 흥미로운지 알 수 있는가?
2. 지루하거나 빼도 되는 구간, 같은 말의 반복이 있는가? 있으면 지워라.
3. 장면이 원인과 결과로 이어지는가, 아니면 사실 나열인가? 나열이면 순서와 연결을 다시 짜라.
4. 제목과 훅이 던진 궁금증에 실제로 답하는가? 아니면 답을 넣어라.
5. 마지막에 기억할 만한 사실이나 의미가 남는가? 요약이나 흐린 해석으로 끝나면 바꿔라.
6. 백과사전 같은 문장이 있는가? 소리 내어 읽었을 때 사람이 말하는 것처럼 고쳐라.
7. 숫자·이름·인과관계가 근거 자료와 정확히 같은가? 자료에 없는 내용을 새로 넣지 마라.
이미 좋은 장면은 그대로 둬라. 형식과 규칙은 위와 같고, JSON 객체 하나만 출력한다."""


from v2.textnorm import normalize_narration  # noqa: E402


def _soften_card(v: Dict) -> Dict:
    """대본 내용과 무관한 카드 형식 실수는 버리지 않고 더 단순한 카드로 바꾼다(숫자 근거는 validate가 그대로 검사)."""
    if isinstance(v.get("sub"), str) and (_LATIN.search(v["sub"]) or _CJK.search(v["sub"])):
        v["sub"] = ""  # 부제는 없어도 되는 칸
    def text(*options) -> Dict:
        head = next((str(o).strip() for o in options if o and 2 <= len(str(o).strip()) <= 24), None)
        return {"type": "text", "headline": head, "sub": ""} if head else v
    if v.get("type") == "stat" and (not v.get("big") or not v.get("small") or len(str(v["big"])) > 14):
        return text(v.get("big"), v.get("small"))
    if v.get("type") == "steps":
        items = v.get("items") or []
        if not (2 <= len(items) <= 4) or any(len(str(x)) > 18 for x in items):
            return text(v.get("title"))
    return v


def normalize_script(script: Dict) -> Dict:
    for sc in script.get("scenes", []) if isinstance(script, dict) else []:
        if isinstance(sc.get("narration"), str):
            sc["narration"] = normalize_narration(sc["narration"]).strip()
        v = sc.get("visual") or {}
        for k in ("big", "small", "headline", "sub", "title", "unit"):
            if isinstance(v.get(k), str):
                v[k] = normalize_narration(v[k])
        if isinstance(v.get("items"), list):
            v["items"] = [normalize_narration(str(x)).strip() for x in v["items"]]
        for side in ("a", "b"):
            if isinstance(v.get(side), dict) and isinstance(v[side].get("label"), str):
                v[side]["label"] = normalize_narration(v[side]["label"])
        if v:
            sc["visual"] = _soften_card(v)
    if isinstance(script, dict) and isinstance(script.get("title"), str):
        script["title"] = normalize_narration(script["title"])
    return script


def build_prompt(topic: Dict, pack: Dict, hook: Dict, profile: ChannelProfile, hints: Dict | None = None) -> str:
    hints = hints or {}
    length_hint = {
        "short": "이번 영상은 target_seconds 15~28 범위로 짧고 밀도 있게 만든다.",
        "medium": "이번 영상은 target_seconds 28~42 범위로 만든다.",
        "long": "이번 영상은 target_seconds 42~60 범위로, 정보가 충분할 때만 길게 만든다.",
    }.get(hints.get("length_bucket"), "")
    style_hint = {
        "photo_heavy": "시각 자료는 실제 사진(photo)을 가능한 한 많이 쓰고(절반 이상), 카드·차트는 꼭 필요한 곳에만 써라.",
        "graphic_heavy": "시각 자료는 숫자 카드·차트·비교·단계(stat/chart/compare/steps)를 중심으로 쓰고, 사진은 최대 1~2장만 써라.",
    }.get(hints.get("visual_style"), "")
    chart_block = ""
    if profile.charts_enabled:
        chart_block = f"\n[chart 장면에 쓸 수 있는 세계은행 지표/국가]\n{worldbank.menu_text()}\n"
    return f"""{profile.persona}

{profile.tone_rules}

[주제] {topic['title']} (카테고리: {topic.get('category','')})
[선택한 훅] first_line="{hook['first_line']}" / screen_text="{hook['screen_text']}" / 약속="{hook.get('promise','')}"
{length_hint}
{style_hint}

[근거 자료 — 사실은 여기 있는 것만]
{pack_text_for_prompt(pack)}

[사용 가능한 숫자 — 나레이션과 시각 자료의 두 자리 이상 숫자는 이 목록에서만 골라라]
{numbers_for_prompt(pack)}

[사용 가능한 사진]
{photos_for_prompt(pack)}
{chart_block}
{PROMPT_RULES}
허용 카테고리: {', '.join(profile.categories)}

JSON 객체 하나만 출력(설명·코드펜스 금지):
{{"title":"영상 제목(12~28자, 호기심을 끌되 본문이 실제로 답하는 내용)","structure":"고른 구조 이름","target_seconds":숫자,"category":"허용 카테고리 중 하나","bgm_mood":"calm|tense|bright",
 "scenes":[{{"narration":"장면 나레이션","visual":{{...}},"claims":[{{"text":"주장","kind":"fact|interpretation|forecast","source":"S1","quote":"원문 일부"}}]}}],
 "description":"영상 설명 1~2문장(대본에 나온 내용만)","hashtags":["소재와 직접 관련된 한글 해시태그 3~5개"]}}"""


def validate(script: Dict, pack: Dict, profile: ChannelProfile, hook: Dict) -> None:
    """문제가 있으면 ValueError(메시지는 LLM 재작성 프롬프트에 그대로 쓰인다)."""
    if not isinstance(script, dict) or not isinstance(script.get("scenes"), list):
        raise ValueError("scenes 배열이 없음")
    scenes = script["scenes"]
    if not (4 <= len(scenes) <= 11):
        raise ValueError(f"장면 수 {len(scenes)}개 — 4~11개여야 함")
    if script.get("category") not in profile.categories:
        raise ValueError(f"category는 {profile.categories} 중 하나여야 함")
    chars = 0
    photo_ids = {p["id"] for p in pack["photos"]}
    photo_use: Dict[str, int] = {}
    kinds: List[str] = []
    src_nums = source_numbers(pack)
    nums_extra: List[str] = []
    for i, sc in enumerate(scenes):
        nar = (sc.get("narration") or "").strip()
        if not (8 <= len(nar) <= 120):
            raise ValueError(f"장면 {i+1} 나레이션 길이 {len(nar)}자 — 8~120자여야 함")
        if _FILLER.search(nar):
            raise ValueError(f"장면 {i+1}에 구독/좋아요/예고식 유도 문장이 있음: {nar[:40]}")
        if _CJK.search(nar):
            raise ValueError(f"장면 {i+1} 나레이션에 한자/일본어 문자가 있음(한글로 풀어 쓸 것): {nar[:40]}")
        if _LATIN.search(nar):
            raise ValueError(f"장면 {i+1} 나레이션에 알파벳이 있음(한글로 풀어 쓸 것): {nar[:40]}")
        chars += len(nar)
        v = sc.get("visual") or {}
        t = v.get("type")
        if t not in VISUAL_TYPES:
            raise ValueError(f"장면 {i+1} visual.type 오류: {t}")
        kinds.append(t)
        for k in ("big", "small", "headline", "sub", "title", "unit"):
            if isinstance(v.get(k), str) and (_CJK.search(v[k]) or _LATIN.search(v[k])):
                raise ValueError(f"장면 {i+1} 화면 문구({k})에 한자/알파벳이 있음 — 한글로 써라: {v[k][:30]}")
        for it in v.get("items", []) or []:
            if _CJK.search(str(it)) or _LATIN.search(str(it)):
                raise ValueError(f"장면 {i+1} steps 항목에 한자/알파벳이 있음 — 한글로 써라: {it}")
        if t == "photo":
            if v.get("id") not in photo_ids:
                raise ValueError(f"장면 {i+1}: 없는 사진 id {v.get('id')} (사용 가능: {sorted(photo_ids)})")
            photo_use[v["id"]] = photo_use.get(v["id"], 0) + 1
            if photo_use[v["id"]] > 2:
                raise ValueError(f"사진 {v['id']}을(를) 3번 이상 사용")
        elif t == "chart":
            if not profile.charts_enabled:
                raise ValueError("이 채널은 chart 사용 불가")
            if v.get("indicator") not in worldbank.INDICATORS:
                raise ValueError(f"장면 {i+1}: 지원하지 않는 지표 {v.get('indicator')}")
            cs = [c for c in (v.get("countries") or []) if c in worldbank.COUNTRIES]
            if not cs:
                raise ValueError(f"장면 {i+1}: 지원하지 않는 국가 코드")
            try:
                int(v.get("from")); int(v.get("to"))
            except (TypeError, ValueError):
                raise ValueError(f"장면 {i+1}: chart from/to 연도 필요")
        elif t == "stat":
            if not v.get("big") or not v.get("small") or len(str(v["big"])) > 14:
                raise ValueError(f"장면 {i+1}: stat big(14자 이내)/small 필요")
            nums_extra.append(str(v["big"]))
        elif t == "compare":
            for side in ("a", "b"):
                if not isinstance(v.get(side), dict) or not v[side].get("label") or v[side].get("value") is None:
                    raise ValueError(f"장면 {i+1}: compare {side}.label/value 필요")
                nums_extra.append(str(v[side]["value"]))
            if all(re.fullmatch(r"(1[0-9]|20)\d\d", str(v[s]["value"]).strip()) for s in ("a", "b")) and "년" in f"{v.get('unit') or '년'}{v.get('title') or ''}":
                raise ValueError(f"장면 {i+1}: compare에 연도를 막대로 비교하고 있음 — steps나 text로 바꿔라")
        elif t == "steps":
            items = v.get("items") or []
            if not (2 <= len(items) <= 4) or any(len(str(x)) > 18 for x in items):
                long = [str(x) for x in items if len(str(x)) > 18]
                raise ValueError(f"장면 {i+1}: steps 항목은 2~4개, 각 18자 이내(지금 {len(items)}개"
                                 + (f", 너무 긴 항목: {long}" if long else "") + ") — 더 짧은 말로 줄여라")
        elif t == "text":
            if not v.get("headline") or len(v["headline"]) > 24:
                raise ValueError(f"장면 {i+1}: text.headline 24자 이내 필요")
            nums_extra += [str(v["headline"]), str(v.get("sub") or "")]
    if not (MIN_CHARS <= chars <= MAX_CHARS):
        raise ValueError(f"나레이션 총 {chars}자 — {MIN_CHARS}~{MAX_CHARS}자여야 함. 길면 덜 중요한 장면을 통째로 빼서 350자 이하로 맞춰라")
    if len(set(kinds)) < 3:
        raise ValueError("서로 다른 시각 유형을 3종 이상 써야 함")
    for a, b, c in zip(kinds, kinds[1:], kinds[2:]):
        if a == b == c:
            raise ValueError("같은 시각 유형이 3장면 연속됨")
    first = norm(scenes[0]["narration"])
    fl = norm(hook["first_line"])
    overlap = sum(1 for ch in set(fl) if ch in first) / max(len(set(fl)), 1)
    if overlap < 0.6:
        raise ValueError("첫 장면이 선택한 훅(first_line)으로 시작하지 않음")

    # 숫자 근거: 나레이션/시각 자료의 두 자리 이상 숫자는 근거 자료에 있어야 함(차트 데이터는 렌더 때 따로 검증)
    allowed = set(src_nums)
    for sc in scenes:
        v = sc["visual"]
        if v.get("type") == "chart":
            continue  # 차트 장면의 나레이션은 차트 데이터에서 온 수치일 수 있어 stage 2에서 검증
        bad = ungrounded_numbers(sc["narration"], allowed)
        if bad:
            raise ValueError(f"근거 자료에 없는 숫자 {bad} (나레이션: {sc['narration'][:40]}) — 자료에 있는 사실로 바꿔라")
    for txt in nums_extra:
        bad = ungrounded_numbers(txt, allowed)
        if bad:
            raise ValueError(f"시각 자료의 숫자 {bad}가 근거 자료에 없음")

    # 주장·인용
    by_id = {s["id"]: s for s in pack["sources"]}
    grounded_scenes = 0
    interp = total = bridges = 0
    for i, sc in enumerate(scenes):
        claims = sc.get("claims") or []
        if not claims:
            # 질문·비유로만 된 연결 장면은 근거 없이 허용하되, 사실을 몰래 끼워 넣는 통로가 되지 않게 좁게 연다
            bridges += 1
            if re.search(r"\d", sc["narration"]) or not _BRIDGE.search(sc["narration"]) or len(sc["narration"]) > 70:
                raise ValueError(f"장면 {i+1}에 claims가 없음 — 새 사실이 있으면 claims를 달고, 연결 장면이면 숫자 없이 질문·비유로만 70자 이내로 써라")
            if bridges > MAX_BRIDGES:
                raise ValueError(f"claims 없는 연결 장면이 {MAX_BRIDGES}개를 넘음")
            continue
        ok_scene = False
        for c in claims:
            total += 1
            kind = c.get("kind", "fact")
            if kind in ("interpretation", "forecast"):
                if _HEDGE.search(sc["narration"]):
                    interp += 1
                    continue
                # 해석이라고 표시했지만 나레이션이 단정형이면 '사실 주장'으로 취급해 근거를 요구한다.
                # (모델이 같은 지적을 반복해서 못 고치는 일이 잦아 규칙을 되풀이시키기보다 더 엄격한 쪽으로 판정)
                c["kind"] = "fact"
                c["reclassified"] = "단정형 해석 → 사실로 검증"
            src = by_id.get(c.get("source")) or next(iter(by_id.values()), None)
            if not src:
                raise ValueError(f"장면 {i+1}: claim.source 오류 {c.get('source')}")
            c["source"] = src["id"]
            from v2.research import find_evidence, quote_supported
            if quote_supported(c.get("quote", ""), src["text"]):
                ok_scene = True
            else:
                ev = find_evidence(c.get("text", "") or sc["narration"], pack)
                if ev:
                    c["source"], c["quote"], c["quote_found_by"] = ev[0], ev[1][:200], "code"
                    ok_scene = True
                else:
                    raise ValueError(f"장면 {i+1}: 이 주장을 뒷받침하는 문장을 근거 자료에서 찾지 못함 → '{(c.get('text') or '')[:40]}'. "
                                     "자료에 실제로 있는 사실만 쓰거나, 해석이면 kind를 interpretation으로 하고 '~로 해석됩니다'를 써라")
        grounded_scenes += 1 if ok_scene else 0
    if grounded_scenes / len(scenes) < 0.6:
        raise ValueError("사실 근거(quote)가 확인된 장면이 60% 미만")
    if total and interp / total > 0.4:
        raise ValueError("해석/전망 주장이 40%를 넘음 — 확인된 사실 비중을 늘려라")


def clean_meta(script: Dict) -> None:
    """설명·해시태그는 부가 정보라 형식이 틀려도 대본을 버리지 않고, 쓸 수 없는 값만 뺀다."""
    said = set()
    for s in script["scenes"]:
        said |= set(numbers_in(s["narration"]))
    d = str(script.get("description") or "").strip()
    ok = 10 <= len(d) <= 300 and not _FILLER.search(d) and not (set(numbers_in(d)) - said)
    script["description"] = d if ok else ""
    raw = script.get("hashtags")
    tags = []
    for t in raw if isinstance(raw, list) else []:
        t = re.sub(r"[^0-9A-Za-z가-힣]", "", str(t))
        if 2 <= len(t) <= 15 and t not in tags:
            tags.append(t)
    script["hashtags"] = tags[:5]


def evaluate_script(script: Dict) -> Dict:
    """자동 대본 품질 평가(내부 점검용, 조회수 예측 아님)."""
    narr = [s["narration"] for s in script["scenes"]]
    chars = sum(len(n) for n in narr)
    ents = []
    for n in narr:
        ents.append(len(set(re.findall(r"\d+|[가-힣]{2,}", n))))
    from v2.topics import similarity
    rep = max((similarity(a, b) for i, a in enumerate(narr) for b in narr[i + 1:]), default=0.0)
    kinds = [s["visual"]["type"] for s in script["scenes"]]
    return {
        "chars": chars, "est_seconds": round(chars / CHARS_PER_SEC, 1), "scenes": len(narr),
        "avg_new_tokens_per_scene": round(sum(ents) / len(ents), 1),
        "max_scene_similarity": round(rep, 2),
        "visual_mix": {k: kinds.count(k) for k in set(kinds)},
        "target_seconds_declared": script.get("target_seconds"), "structure": script.get("structure"),
    }


def write(topic: Dict, pack: Dict, hook: Dict, profile: ChannelProfile, hints: Dict | None = None, review: bool = True) -> Dict:
    prompt = build_prompt(topic, pack, hook, profile, hints)
    def _check(d):
        normalize_script(d)
        validate(d, pack, profile, hook)
    script = call_json(prompt, validate=_check, repairs=3, max_tokens=12000)
    draft = [s["narration"] for s in script["scenes"]]
    script["reviewed"] = False
    if review:
        try:
            body = json.dumps({k: v for k, v in script.items() if k != "reviewed"}, ensure_ascii=False)
            final = call_json(f"{prompt}\n\n{REVIEW_RULES}\n\n[초안]\n{body}", validate=_check, repairs=1, max_tokens=12000)
            final["reviewed"], final["draft_narration"] = True, draft
            script = final
        except LLMError as e:  # 검수 실패는 치명적이지 않다 — 이미 검증을 통과한 초안을 쓴다
            logger.warning("대본 검수 단계 실패, 초안 사용: %s", str(e)[:200])
    clean_meta(script)
    script["claims_verified"] = verify_claims(script, pack)
    script["eval"] = evaluate_script(script)
    return script
