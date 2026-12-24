"""
v2/hooks.py
============
제목·훅 후보를 여러 개 만들고 규칙 기반으로 평가한다.
평가 점수는 "내부 점검용"이다 — 실제 조회수를 보장하거나 예측하지 않는다.
"""
from __future__ import annotations

import re
from typing import Dict, List

from v2.channels import ChannelProfile
from v2.llm import call_json
from v2.research import norm, pack_text_for_prompt, quote_supported
from v2.topics import similarity

HOOK_TYPES = {
    "surprising_fact": "의외의 사실을 먼저 제시",
    "contrary_result": "상식과 다른 결과",
    "comparison": "두 대상 사이의 흥미로운 비교",
    "who_wins": "손익 구조(누가 얻고 누가 잃나)에 대한 궁금증",
    "result_first": "결과를 먼저 보여주고 원인을 설명",
    "hidden_tech": "익숙한 것에 숨은 기술/역사",
    "number_gap": "실제 수치가 만드는 놀라운 차이",
    "problem_solution": "흥미로운 문제를 제기하고 해결 과정 공개",
}
EMPTY = re.compile(r"(정체는\s*무엇|믿기\s*어려운|아시나요|알고\s*계[셨시]|놀라운\s*사실|비밀이\s*있)")  # 내용 없는 훅
HYPE = re.compile(r"(충격|역대급|전\s*세계가\s*(놀란|경악)|소름|미쳤|난리|경악|대박|발칵|초토화)")


def prompt(topic: Dict, pack: Dict, profile: ChannelProfile, recent_hooks: List[str]) -> str:
    types = "\n".join(f"  - {k}: {v}" for k, v in HOOK_TYPES.items())
    recent = "\n".join(f"- {h}" for h in recent_hooks[:12]) or "(없음)"
    return f"""{profile.persona}

[주제] {topic['title']}  (카테고리: {topic.get('category','')})
{('[시청자가 궁금해할 점 — 참고용. 근거 자료로 답할 수 없으면 버려라] ' + topic['angle']) if topic.get('angle') else ''}

아래 [근거 자료]만 사실의 근거로 쓸 수 있다.

{pack_text_for_prompt(pack)}

[할 일] 이 주제로 쇼츠 영상의 제목·훅 후보를 서로 다른 유형으로 6개 만들어라. 유형 목록:
{types}

[규칙]
- first_line: 영상 첫 대사(한국어 존댓말, 30자 이내, 인사·소개·배경 설명 금지). 첫 대사만 들어도 소재가 무엇이고 뭐가 흥미로운지 알 수 있어야 한다.
  예상과 다른 사실, 결과 먼저, 시청자가 겪어봤을 상황에 대한 질문, 상식과 반대되는 주장, 규모 차이가 한눈에 보이는 비교 중 하나로 써라.
  '이것의 정체는 무엇일까요?', '믿기 어려운 사실입니다'처럼 내용 없는 문구는 금지. 전문용어 대신 누구나 아는 말로 써라.
- 후보 6개는 표현만 다른 같은 훅이 아니라 접근 방식이 서로 달라야 한다.
- screen_text: 화면 맨 위에 영상 내내 아주 크게 떠 있는 제목(7~16자, 두 줄로 나뉨). 중간부터 본 사람도 이것만 읽고 무슨 얘기인지 알 수 있게 소재 이름이나 핵심 대상을 꼭 넣어라(나쁜 예: "금속과 정반대", 좋은 예: "뜨거울수록 통하는 반도체").
- title: 영상 제목(12~28자). 호기심을 끌되 본문이 실제로 답하는 내용만 쓴다. '왜'를 쓰면 이유가 근거 자료에 있어야 한다. 낚시 금지.
- 근거 자료가 '설', '추정', '~로 전해진다'라고 한 내용을 확정된 사실처럼 쓰지 마라. 사람·나라 이름은 자료의 표기 그대로 써라.
- promise: 시청자가 끝까지 보면 얻는 정보 한 줄.
- evidence_quote: 이 훅이 말하는 사실이 들어 있는 [근거 자료]의 원문 문장 일부(그대로 복사, 10자 이상).
- 훅은 시청자의 손익·위기감·호기심을 정면으로 건드려라(예: 누가 얼마를 잃었나, 왜 아무도 못 막았나, 겉으로는 성공인데 실제로는?). 단 본문이 실제로 답할 수 있는 것만 — 허위·과장·공포 조장·특정인 비방·낚시는 금지.
- 훅은 소재의 핵심 매력(원리·역사·성과·반전)에서 뽑아라. 정치·남북관계·논란·사건사고·소송 같은 곁가지를 중심 훅으로 삼지 마라.
- '충격', '역대급', '전 세계가 놀란', '소름' 같은 과장어는 쓰지 마라.
- 최근 훅과 비슷한 문장 구조·유형을 피해라:
{recent}

JSON 배열만 출력:
[{{"type":"유형키","first_line":"","screen_text":"","title":"","promise":"","evidence_quote":""}}]"""


def evaluate(c: Dict, pack: Dict, recent_hooks: List[str], recent_types: List[str]) -> Dict:
    src_text = " ".join(s["text"] for s in pack["sources"])
    fl, title = c.get("first_line", ""), c.get("title", "")
    comp = {}
    comp["grounded"] = 1.0 if quote_supported(c.get("evidence_quote", ""), src_text) else 0.0
    comp["first_line_len"] = 1.0 if 8 <= len(fl) <= 30 else (0.5 if len(fl) <= 38 else 0.0)
    comp["title_len"] = 1.0 if 12 <= len(title) <= 28 else (0.5 if 8 <= len(title) <= 32 else 0.0)
    comp["specific"] = 1.0 if (re.search(r"\d", fl + title) or any(norm(w) in norm(src_text) for w in re.findall(r"[가-힣A-Za-z]{2,}", title)[:3])) else 0.4
    comp["no_hype"] = 0.0 if HYPE.search(fl + title + c.get("screen_text", "")) or EMPTY.search(fl) else 1.0
    comp["stakes"] = 1.0 if re.search(r"(왜|누가|얼마|잃|손해|이득|사라|못 |비밀|숨|진짜 이유|반전|\?|거부|불가능|반대|아무도|모두가|없다고|포기|오히려|뒤집|비웃|무시|외면|꼴찌|\d+위)", fl + title) else 0.3
    comp["no_greeting"] = 0.0 if re.match(r"^(안녕|오늘은|여러분|지금부터)", fl.strip()) else 1.0
    sim = max((similarity(fl, h) for h in recent_hooks), default=0.0)
    comp["novel"] = 1.0 - sim
    comp["type_variety"] = 0.3 if c.get("type") in recent_types[:3] else 1.0
    w = {"grounded": 0.26, "first_line_len": 0.06, "title_len": 0.06, "specific": 0.12, "no_hype": 0.12, "no_greeting": 0.08, "novel": 0.10, "type_variety": 0.08, "stakes": 0.12}
    total = sum(w[k] * comp[k] for k in w)
    if comp["grounded"] == 0.0:
        total *= 0.5  # 근거 없는 훅은 크게 감점
    return {"score": round(total, 4), "components": {k: round(v, 2) for k, v in comp.items()}}


def generate(topic: Dict, pack: Dict, profile: ChannelProfile, recent_hooks: List[str], recent_types: List[str], prefer_type: str | None = None) -> Dict:
    def _validate(data):
        if not isinstance(data, list) or len(data) < 3:
            raise ValueError("훅 후보가 3개 미만")
        for d in data:
            for k in ("first_line", "title", "screen_text", "type"):
                if not d.get(k):
                    raise ValueError(f"{k} 누락")
    cands = call_json(prompt(topic, pack, profile, recent_hooks), validate=_validate, max_tokens=6000)
    for c in cands:
        c["eval"] = evaluate(c, pack, recent_hooks, recent_types)
        if prefer_type and c.get("type") == prefer_type:
            # 실험 변수(훅 유형 선호): 점수에 작은 가산만 준다(근거 없는 훅이 뽑히지는 않게)
            c["eval"]["score"] = round(c["eval"]["score"] + 0.12, 4)
            c["eval"]["experiment_bonus"] = 0.12
    cands.sort(key=lambda c: c["eval"]["score"], reverse=True)
    return {"chosen": cands[0], "candidates": cands}
