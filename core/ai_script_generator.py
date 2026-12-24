"""
core/ai_script_generator.py
============================
Claude API를 직접 호출해서 대본을 생성하고 story.txt로 저장합니다.
gui/claude_panel.py의 수동(웹뷰에 붙여넣고 복사해오는) 플로우와 완전히 별개의,
API 키 기반 자동 생성 경로입니다.

API 키는 프로젝트 루트의 .env 파일(ANTHROPIC_API_KEY=..., OPENROUTER_API_KEY=...)에서
읽습니다.
2026-08-19: 대본 생성 전체를 Claude에서 NVIDIA(build.nvidia.com, OpenAI 호환
API)의 nvidia/nemotron-3-super-120b-a12b로 옮겼습니다.
2026-08-24: 위 nemotron 모델로 실제 하루치 물량을 뽑아보니 프롬프트 안 예시
문구("근데 사실 제일 중요한 건 지금부터입니다" 등)를 토씨 하나 안 틀리고 그대로
베껴 쓰는 문제가 반복 확인됨(퀄리티 저하 원인) — 형식은 지키지만 내용이 매번
비슷하고 진짜 정보가 빈약함. moonshotai/kimi-k3(NVIDIA 카탈로그)로 같은
프롬프트를 비교 테스트한 결과, 예시 문구를 그대로 베끼지 않고 실제 근거 있는
디테일(예: 라면 스프를 안 넣어도 면 반죽 자체에 소금이 들어가 짜다는 사실, WHO
나트륨 권장량 수치 등)을 채워 넣어 훨씬 나은 퀄리티가 나와 이 모델로 교체했었음.
2026-08-26: 그럼에도 사용자 피드백으로 대본 퀄리티가 여전히 부족하다고 판단돼,
NVIDIA 카탈로그를 벗어나 OpenRouter(openrouter.ai, OpenAI 호환 API)의
qwen/qwen3-235b-a22b-2507(Qwen3 235B A22B Instruct 2507)로 다시 교체함 —
사용자가 직접 발급받은 OpenRouter 키로 테스트를 지시함. max_tokens은 여전히
넉넉히(16000) 줍니다. 응답이 길 수 있어 스트리밍 호출은 유지합니다(NVIDIA
게이트웨이의 논스트리밍 연결 끊김 문제가 OpenRouter에도 있는지는 확인 안 됐지만,
안전하게 유지).
2026-09-23: OpenRouter 무료 체험 크레딧이 소진돼 9/20~22 사흘간 대본이 0개
생성되고 업로드도 0건이 된 사고가 있었음 — 잔액이 없을 때(402) 무료 모델로
자동 폴백하도록 FALLBACK_MODELS를 추가함. 크레딧을 채우면 다시 MODEL이 쓰임.
2026-09-28: 그 무료 폴백 모델들이 형식 붕괴(CAST에 없는 화자를 즉석으로 만듦),
예시 문구 베끼기 등 품질 문제를 계속 일으켜서(OpenRouter 크레딧이 여전히 0원이라
매번 폴백만 타고 있었음), .env에 남아있던 ANTHROPIC_API_KEY(이 프로젝트가 원래
Claude API로 시작했을 때 쓰던 키, 크레딧 확인됨)로 1순위를 되돌림 — 이제
_call_claude()가 먼저 진짜 Anthropic API(claude-sonnet-5)를 부르고, 그게 어떤
이유로든 실패할 때만 기존 OpenRouter 체인(_call_openrouter)으로 넘어감.

전체 생성 파이프라인(generate_and_save):
  주제 선정(또는 custom_topic 그대로 사용)
    → 제목 후보 10개 생성 + 자체 평가 → 최고 점수 제목 선택
    → 그 제목을 강제한 채 콤보(롱폼+쇼츠) 대본 생성
    → 자동 검수(후킹/감정/결말 점수) → 기준 미달이면 재생성(최대 2회)
    → story.txt로 저장

generate_daily_batch()가 채널당 하루치 물량(기본 롱폼 1개 + 쇼츠 2개)을 한 번에
뽑습니다 — 위 파이프라인 1번으로 롱폼 1개 + 쇼츠 1개를 만들고, 나머지 쇼츠
1개는 (비용 절감을 위해 제목 최적화 없이) 쇼츠 전용 호출로 채웁니다.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from dotenv import load_dotenv

from core.script_prompts import (
    SPLIT_DELIMITER,
    combo_script_prompt,
    shorts_script_prompt,
    extend_long_script_prompt,
    fix_foreign_lines_prompt,
    title_candidates_prompt,
    topic_idea_prompt,
    random_topic_seed,
    banned_topics,
    BANNED_TOPICS,
)
from utils.logger import get_logger

logger = get_logger(__name__)

_ENV_PATH = Path(__file__).parent.parent / ".env"

# OpenRouter(openrouter.ai) 모델. 2026-08-26 사용자 지시로 NVIDIA 카탈로그에서
# OpenRouter로 공급자 자체를 교체 — kimi-k3(NVIDIA)로도 여전히 대본 퀄리티가
# 부족하다는 피드백에 따름. 실측(shorts_script_prompt, 29초/1059자)에서 형식
# 준수와 문장 구체성 모두 양호했음. OpenRouter는 NVIDIA 카탈로그가 아니므로
# BASE_URL도 함께 바뀝니다(아래 _call_claude 참고).
BASE_URL = "https://openrouter.ai/api/v1"
MODEL = "qwen/qwen3-235b-a22b-2507"  # 유료 — 크레딧이 0이라 2026-12-05부터 체인에서 뺐다(아래 참고)

# 2026-12-05: OpenRouter 크레딧이 계속 0원이라 유료 qwen3-235b는 매번 402로 실패만 하고
# 넘어갔다. 사용자 지시로 OpenRouter는 무료(:free) 모델로 돌린다. 무료 모델은 예고 없이
# 내려가는 일이 잦아서(2026-09-26 z-ai/glm-5.2:free 404) 고정 id를 박아두지 않고, 호출할 때
# OpenRouter 모델 목록(/models, 키 없이 조회 가능)에서 지금 살아있는 :free 모델을 골라 쓴다.
# 아래 선호 목록에 걸리는 것부터(앞쪽일수록 우선), 그다음 컨텍스트 긴 순서로 최대
# OPENROUTER_FREE_MAX개. 목록 조회가 실패하면 OPENROUTER_FREE_FALLBACK을 그대로 쓴다.
# 다 실패해도 기존처럼 NVIDIA 직접 호출(NVIDIA_MODELS)로 넘어간다.
USE_PAID_OPENROUTER = False  # 크레딧을 충전하면 True로 바꾸면 qwen3-235b를 다시 1순위로 쓴다
OPENROUTER_FREE_PREFERRED = [
    "particle-ai/particle",
    "qwen/qwen3", "deepseek/deepseek", "moonshotai/kimi", "z-ai/glm", "meta-llama/llama-4",
    "google/gemma", "openai/gpt-oss", "mistralai/mistral",
]
OPENROUTER_FREE_MAX = 3
OPENROUTER_FREE_MIN_CONTEXT = 32000
OPENROUTER_FREE_FALLBACK = [
    "deepseek/deepseek-chat-v3-0324:free",
    "qwen/qwen3-235b-a22b:free",
    "meta-llama/llama-4-maverick:free",
]
_free_models_cache: list[str] | None = None


def _openrouter_free_models() -> list[str]:
    """지금 OpenRouter에서 쓸 수 있는 무료(:free) 텍스트 모델 id를 우선순위대로 돌려준다."""
    global _free_models_cache
    if _free_models_cache is not None:
        return _free_models_cache
    try:
        import urllib.request

        with urllib.request.urlopen(f"{BASE_URL}/models", timeout=20) as resp:
            models = json.loads(resp.read().decode("utf-8")).get("data", [])
    except Exception as e:  # noqa: BLE001 — 목록 조회 실패는 고정 목록으로 대체
        logger.warning("OpenRouter 무료 모델 목록 조회 실패(%s) — 고정 목록을 씁니다.", e)
        _free_models_cache = list(OPENROUTER_FREE_FALLBACK)
        return _free_models_cache
    _free_models_cache = pick_free_models(models)
    if not _free_models_cache:
        logger.warning("OpenRouter에 조건에 맞는 무료 모델이 없습니다 — 고정 목록을 씁니다.")
        _free_models_cache = list(OPENROUTER_FREE_FALLBACK)
    logger.info("OpenRouter 무료 모델 후보: %s", ", ".join(_free_models_cache))
    return _free_models_cache


# 2026-12-05 사용자 지시 "더 나은 모델 우선": 공급자(OpenRouter 무료/NVIDIA)와 상관없이 강한
# 모델부터 시도한다. 벤치 점수는 API로 얻을 수 없어서 모델 크기로 근사한다 —
# 점수 = sqrt(전체 파라미터 × 활성 파라미터)(B 단위, MoE와 dense를 같이 비교하는 흔한 근사).
# 이름에 크기가 없는 모델은 아래 표로 보충. 이 순서는 2026-11-18 실측 순서
# (nemotron-3-ultra > nemotron-3.5-super-vl > gemma-4-31b)와도 일치한다.
# 크기가 품질을 완벽히 대변하진 않으니, 실측으로 뒤집히면 MODEL_SCORE_OVERRIDE에 점수를 직접 넣으면 된다.
_KNOWN_SIZES = {  # 이름 일부: (전체B, 활성B)
    "deepseek": (671, 37), "kimi-k2": (1000, 32), "glm-4.5-air": (106, 12), "glm-4.5": (355, 32),
    "glm-4.6": (355, 32), "glm-5": (744, 40), "llama-4-maverick": (400, 17), "llama-4-scout": (109, 17),
    "gpt-oss-120b": (117, 5.1), "gpt-oss-20b": (21, 3.6),
}
# 2026-12-24 실측(비빔밥 훅 프롬프트): particle-1:free는 28초에 근거가 맞는 후보를 냈다. 같은 날 nemotron-3-ultra는 404,
# NVIDIA의 kimi-k3.1-pro·glm-5.3-flash·step-5·minimax-m3.1은 전부 5분 뒤 504였다.
MODEL_SCORE_OVERRIDE: dict[str, float] = {"particle-ai/particle-1:free": 400.0}
_UNKNOWN_MODEL_SCORE = 20.0


def model_score(model_id: str) -> float:
    """모델 id에서 대략적인 '강함' 점수를 계산한다(클수록 먼저 시도)."""
    if model_id in MODEL_SCORE_OVERRIDE:
        return MODEL_SCORE_OVERRIDE[model_id]
    mid = model_id.lower().split("/", 1)[-1].removesuffix(":free")
    for key, (total, active) in _KNOWN_SIZES.items():
        if key in mid:
            return (total * active) ** 0.5
    active_m = re.search(r"(?:^|[-_])a(\d+(?:\.\d+)?)b(?=$|[-_])", mid)
    sizes = [float(x) for x in re.findall(r"(?:^|[-_])(\d+(?:\.\d+)?)b(?=$|[-_])", mid)]
    if not sizes:
        return _UNKNOWN_MODEL_SCORE
    total = max(sizes)
    active = float(active_m.group(1)) if active_m else total
    return (total * active) ** 0.5


def pick_free_models(models: list[dict]) -> list[str]:
    """/models 응답의 data 배열에서 무료 텍스트 모델을 골라 우선순위대로 정렬한다."""
    # 2026-12-05 첫 실행에서 가격 0원 조건으로 google/lyria-3-clip-preview(음악 생성 모델)가
    # 끼어 들어와 400/오류만 냈다. :free 접미사가 붙은 것만, 출력이 텍스트뿐인 것만 쓴다.
    def is_free(m: dict) -> bool:
        return str(m.get("id", "")).endswith(":free")

    def text_out(m: dict) -> bool:
        arch = m.get("architecture") or {}
        outs = arch.get("output_modalities") or ["text"]
        ins = arch.get("input_modalities") or ["text"]
        return set(outs) == {"text"} and "text" in ins

    def rank(m: dict) -> tuple:
        mid = m["id"]
        pref = next((i for i, p in enumerate(OPENROUTER_FREE_PREFERRED) if mid.startswith(p)), len(OPENROUTER_FREE_PREFERRED))
        return (-model_score(mid), pref, -(m.get("context_length") or 0), mid)

    cands = [m for m in models if m.get("id") and m["id"] != "openrouter/auto" and is_free(m) and text_out(m)
             and (m.get("context_length") or 0) >= OPENROUTER_FREE_MIN_CONTEXT]
    return [m["id"] for m in sorted(cands, key=rank)[:OPENROUTER_FREE_MAX]]

# 2026-09-28: 대본 품질 불만(형식 붕괴, 문장이 이상하게 끊김, 예시 문구를 그대로
# 베끼는 등)이 계속돼서 원인을 보니 OpenRouter 크레딧이 9/20부터 계속 0원이라
# 매번 무료 폴백 모델(위 FALLBACK_MODELS)로만 돌아가고 있었음 — 무료 모델은
# 안전망일 뿐 원래 품질을 못 낸다. .env에 이미 크레딧이 남아있는
# ANTHROPIC_API_KEY가 있는 걸 확인해서(이 프로젝트가 2026-07월에 Claude API로
# 시작했던 그 키), 대본 생성 1순위를 다시 Claude API로 되돌림 — OpenRouter는
# Anthropic 호출이 어떤 이유로든(키 만료, 크레딧 소진, 장애) 실패할 때만
# 자동으로 넘어가는 백업으로 남겨둠(_call_claude 참고).
ANTHROPIC_MODEL = "claude-sonnet-5"

# 2026-09-29: OpenRouter 계정도 Anthropic 계정도 둘 다 잔액이 0이 됨(전자는
# 9/20부터 계속, 후자는 이 파일의 Anthropic 우선 전환 이후 며칠 만에 테스트
# 호출들로 소진) — 사용자가 "무료 모델 쓰고 Claude는 쓰지 마"라고 명시적으로
# 지시함. OpenRouter의 무료 모델 풀은 공용 풀이라 순간 포화로 429가 잦고
# (2026-09-23 실측), 한 번 검증했던 z-ai/glm-5.2:free도 예고 없이 카탈로그에서
# 내려간 전례가 있어(2026-09-26, 404) 안정성이 떨어짐. 그래서 폴백 모델은
# OpenRouter가 아니라 NVIDIA API(build.nvidia.com, NVIDIA_API_KEY — AI 이미지
# 생성에 쓰는 것과 같은 계정)에 직접 붙임. 같은 모델을 OpenRouter 경유로 부를
# 때보다 훨씬 안정적으로 성공함(직접 호출 실측: nemotron-3-super 49초 만에
# 깨끗하게 성공, OpenRouter 경유는 429/추론토큰낭비 등으로 훨씬 불안정했음).
# NVIDIA 카탈로그의 다른 후보들(2026-09-29 실측)은 이 계정에 아예 권한이 없거나
# (kimi-k3, glm-5.3, palmyra-creative-122b, llama-3.1-nemotron-70b,
# mistral-large-2 전부 404 "not found for account") 너무 느려서(deepseek-v4.1
# -flash — 쇼츠 344초, 롱폼 콤보는 19분 스트리밍해도 토큰 0개, 완전 탈락) 못 씀.
NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
# 2026-10-16 재선정: 무료 후보 벤치(같은 롱폼 프롬프트, 실측)에서 openai/gpt-oss-20b가
# 씬 28개·외국어 0줄·형식 정상으로 가장 나았다(235초). nemotron-3.5-super-vl은 빠르지만
# (17초) 씬 21개·대사 1860자로 짧고 외국어 1줄. nemotron-3-super/ultra는 추론을 끄면
# 본문이 나오지만 외국어가 잦았다. 그래서 gpt-oss를 1순위, super-vl(추론 끔)을 백업으로 둔다.
# 2026-11-18: openai/gpt-oss-20b가 서비스 종료(410 Gone)돼서 목록에서 뺐다. 같은 날 이 키로 실측:
# nemotron-3-ultra(9초)·nemotron-3.5-super-vl(1초)·gemma-4-31b-it(17초) 정상 응답, kimi-k3.1-pro/
# mistral-large-4/minimax는 본문이 비어 있었고 glm-5.3-flash는 타임아웃이라 제외.
NVIDIA_MODELS = [
    "nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "google/gemma-4-31b-it",
]

# 429(요청 한도)는 대개 몇십 초 뒤면 풀리는 일시적 상태라, 모델을 바로 갈아타기
# 전에 같은 모델로 몇 번 더 두드려 봅니다. 대기는 20초 → 40초로 늘려 잡습니다.
MAX_RATE_LIMIT_RETRIES = 3
RATE_LIMIT_BACKOFF_SEC = 20

# 모델별로 덧붙일 요청 파라미터. 한때 폴백 1순위였던 z-ai/glm-5.2:free가 하이브리드
# 추론 모델이라 여기서 reasoning을 꺼야 했는데(2026-09-26 그 모델 자체는 무료
# 카탈로그에서 내려감), 지금 쓰는 nemotron 계열도 똑같이 기본으로 추론을 켜고
# 나옵니다 — 콤보(롱폼+쇼츠) 프롬프트로 실측(2026-09-28)해보니 16000 토큰 중
# reasoning_tokens=16354(!)를 추론에 다 쓰고 본문 2752자에서 잘림(finish_reason=
# length, extend 기회도 없이 그대로 실패). reasoning.enabled=false를 주면 같은
# 호출이 4064 토큰에 깔끔히 끝나고 본문도 8134자로 늘어남.
MODEL_EXTRA_BODY: dict[str, dict] = {
    "nvidia/nemotron-3-super-120b-a12b": {"reasoning": {"enabled": False}},
    "nvidia/nemotron-3-ultra-550b-a55b": {"reasoning": {"enabled": False}},
    "nvidia/nemotron-3.5-super-vl-120b-a12b": {"reasoning": {"enabled": False}},
    "z-ai/glm-5.3:free": {"reasoning": {"effort": "low"}},  # 추론을 끄면 400(필수 모델)
    "particle-ai/particle-1:free": {"reasoning": {"enabled": True}},  # 켜면 대본당 약 7분이지만 3편 중 3편 통과(끄면 1편)
}

# 롱폼 분량이 목표에 못 미칠 때 "처음부터 다시 굴리기(full regen)" 대신 "지금
# 대본을 살린 채 부족한 만큼만 늘려 쓰기(extend)"를 시도할 최대 횟수.
# 실측 로그(2026-07-19~22 daily.yml)상 Haiku 첫 초안은 거의 항상 2600~3800자에
# 그쳐서 목표(5600자/28씬)에 못 미쳤는데, 처음부터 다시 쓰게 하면 (1) 방금 나온
# 괜찮은 내용을 통째로 버리고 (2) 또 같은 짧은 분량이 나와 재생성만 반복됐음.
# 확장은 이미 써둔 3000자쯤을 기반으로 몇 씬만 더 붙이면 되니 목표를 한 번에
# 채울 확률이 훨씬 높고, 쇼츠는 다시 안 받으니 토큰도 덜 듦.
MAX_EXTEND_ATTEMPTS = 2

# 외국어 혼입(_foreign_word_violations)이 감지됐을 때 "그 줄만 고쳐 써라"를
# 재시도할 최대 횟수. 완전히 못 잡을 수도 있는 모델 자체의 한계라(위 주석
# 참고) 무한정 재시도하지 않고, 한 번 더 고쳐본 뒤에도 남아있으면 그냥 진행
# 합니다 — 영상이 아예 안 나가는 것보다는 약간의 흠이 있어도 나가는 게 낫다는
# 이 프로젝트의 기존 원칙과 동일.
MAX_LANGUAGE_CLEANUP_ATTEMPTS = 2

# 롱폼이 "쓸 만한 응답"인지 보는 최소 씬 수와, 그게 안 될 때 처음부터 다시 생성할 최대
# 횟수(generate_optimized_script 주석 참고). 길이 목표(MIN_LONG_SCENES)와 달리 이건
# "확장으로 고칠 수 있는 대본인가"를 가르는 하한이라 훨씬 낮게 잡는다.
MIN_VALID_LONG_SCENES = 8
MAX_COMBO_REGEN_ATTEMPTS = 3

# (과거엔 hook/emotion/ending을 Claude로 채점하는 자동 검수(score_script)가 있었지만,
#  실제로 판단에 쓰이는 값은 hook/ending 2개뿐이고 그마저 재생성이 거의 안 걸렸던 반면
#  채점 호출은 입력 수천 토큰을 매번 먹어서, 토큰 대비 실효성이 없어 통째로 제거함.
#  대본 품질은 프롬프트(사이다 구조/시청 유지 장치)와 아래 분량 검사로 담보함.)

# 분량 검사: 점수와 무관하게 "너무 짧게 써서 10분 목표를 못 채우는" 경우를 잡습니다 —
# 씬이 많아도 대사가 얼마 없어 낭독 시간이 한참 모자란 롱폼을 걸러내려고
# 실제 대사 글자수/씬 개수를 직접 셉니다.
# 목표치는 LONG_SCRIPT_PROMPT 요구치(28씬/5600자)에 가깝게 높게 잡되(extend로
# 채우니까 낮출 필요 없음), 확장 결과가 목표에 살짝 못 미쳐도 한 번 더
# 확장하느라 토큰을 더 쓰지 않도록 "수용 기준"은 살짝 아래(25씬/5000자)에 둠 —
# 5000자면 실제 낭독 약 8~9분으로, 과거 사고 사례(2100자짜리 99초 영상)와는 확실히
# 격이 다르게 충분한 분량임. 대사 글자수는 [SCENE:...] 영어 묘사를 뺀 실제 낭독
# 텍스트만 셉니다(전체 4200자인데 실제 대사는 2100자뿐이라 99초밖에 안 나온
# 사례가 있어서 이렇게 셈).
_SHORTS_BATCH_BUDGET_SEC = 45 * 60
MIN_LONG_SCENES = 25
MIN_LONG_DIALOGUE_CHARS = 5000

# ProgressCallback(done, total) — generate_daily_batch()가 API 호출 하나 끝날
# 때마다 부릅니다. GUI에서 진행 상태 표시에 씁니다.
ProgressCallback = Callable[[int, int], None]


class ScriptGenerationError(Exception):
    """API 키 누락, 네트워크 오류, 거부 응답 등 생성 실패 시 던집니다."""


_ROLE_KEYS = ("나레이터", "남자1", "여자1", "남자2", "여자2")


def _normalize_speaker_tags(text: str) -> str:
    """대본의 화자 태그를 CAST의 역할 키(나레이터/남자1/여자1/남자2/여자2)로 교정합니다.

    2026-10-12: 프롬프트로 "역할 키만 써라"라고 못박았는데도 무료 모델이 가끔
    CAST에 등록된 *이름*("수진:")이나 "남자1: 지훈: 대사"처럼 이름을 한 번 더 붙여
    써서, story_parser가 그 줄을 화자 없는 이어쓰기 줄로 취급하거나(CAST에 없는
    키라) 이름까지 TTS가 그대로 읽는 문제가 실측으로 확인됨(9~10월 업로드분).
    콤보(롱폼 + 쇼츠)면 각 편마다 CAST가 따로 있으니 편별로 처리합니다."""
    parts = text.split(SPLIT_DELIMITER)
    fixed_parts = [_normalize_one_script(p) for p in parts]
    return SPLIT_DELIMITER.join(fixed_parts)


def _normalize_one_script(script: str) -> str:
    lines = script.splitlines()
    name_to_key: dict[str, str] = {}
    in_cast = False
    for ln in lines:
        s = ln.strip()
        if s.upper() == "CAST:":
            in_cast = True
            continue
        if in_cast:
            if not s or s.endswith(":") or s.startswith("[SCENE"):
                break
            m = re.match(r"^([^\s:：]+)\s*[:：]\s*(.+)$", s)
            if m and m.group(1) in _ROLE_KEYS:
                name = re.split(r"[\s(（]", m.group(2).strip())[0]
                if name and name != m.group(1):
                    name_to_key[name] = m.group(1)
    if not name_to_key:
        return script

    out: list[str] = []
    in_scene = False
    for ln in lines:
        s = ln.strip()
        if s.startswith("[SCENE"):
            in_scene = True
        if in_scene:
            m = re.match(r"^([^\s:：\[]+)\s*[:：]\s*(.*)$", s)
            if m:
                speaker, rest = m.group(1), m.group(2)
                if speaker in name_to_key:
                    # 이름을 화자로 쓴 줄 → 역할 키로 교체
                    ln = f"{name_to_key[speaker]}: {rest}"
                elif speaker in _ROLE_KEYS:
                    # "남자1: 지훈: 대사" 처럼 이름을 한 번 더 붙인 경우 → 중복 이름 제거
                    m2 = re.match(r"^([^\s:：]+)\s*[:：]\s*(.*)$", rest)
                    if m2 and m2.group(1) in name_to_key:
                        ln = f"{speaker}: {m2.group(2)}"
        out.append(ln)
    # splitlines/join이 문서 끝의 빈 줄을 줄이므로 원래 끝 공백을 그대로 복원
    return chr(10).join(out) + script[len(script.rstrip()):]


def _stream_once(client, model: str, prompt: str, max_tokens: int = 16000) -> tuple[str, str | None]:
    """모델 하나로 스트리밍 호출을 한 번 끝내고 (응답 원문, finish_reason)을 돌려줍니다.

    스트리밍(stream=True)으로 호출합니다 — NVIDIA 게이트웨이는 논스트리밍
    호출에서 응답이 긴 경우 도중에 연결을 끊는 문제가 있었는데(2026-08-24
    실측), OpenRouter도 같은 문제가 있는지 확인 안 된 상태라 안전하게
    스트리밍을 유지합니다.

    max_tokens 기본값 16000은 보통 생성에는 충분하지만, extend_long_script_prompt/
    clean_foreign_words_prompt처럼 이미 1만자 안팎인 기존 대본 전체를 그대로
    재출력해야 하는 호출에는 부족합니다 — 2026-09-30 실측으로 NVIDIA 폴백
    경로에서 이 한도에 걸려 확장이 매번 실패하고 롱폼이 통째로 빠진 채 쇼츠만
    저장되는 사고가 있었음(Anthropic 쪽은 9/28에 이미 32000으로 올려뒀었는데
    NVIDIA 폴백 쪽엔 안 옮겨놨던 것). 그런 호출은 _call_claude에 더 큰
    max_tokens를 넘겨서 씁니다."""
    # 총 경과 시간 상한(2026-11-01): httpx의 read 타임아웃은 "바이트가 올 때마다" 초기화돼서,
    # NVIDIA 무료 엔드포인트가 keepalive만 보내며 멈춘 경우 15분 넘게 기다린 끝에 504가
    # 나왔다(대본 한 편에 87분). 토큰 한도에 비례한 총 시간(16000토큰=5분)을 넘기면 끊는다.
    import threading
    import openai

    deadline = max(240.0, 300.0 * max_tokens / 16000)
    box: dict = {}

    def _run() -> None:
        try:
            stream = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.9,
                top_p=0.95,
                max_tokens=max_tokens,
                stream=True,
                extra_body=MODEL_EXTRA_BODY.get(model) or None,
            )
            box["stream"] = stream
            chunks: list[str] = []
            finish_reason = None
            for event in stream:
                if not event.choices:
                    continue
                delta = event.choices[0].delta
                if delta and delta.content:
                    chunks.append(delta.content)
                if event.choices[0].finish_reason:
                    finish_reason = event.choices[0].finish_reason
            box["result"] = ("".join(chunks).strip(), finish_reason)
        except BaseException as e:  # noqa: BLE001 — 호출한 스레드로 그대로 전달
            box["error"] = e

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout=deadline)
    if worker.is_alive():
        try:
            if box.get("stream") is not None:
                box["stream"].close()
        except Exception:  # noqa: BLE001
            pass
        # 최신 openai/anthropic은 httpx 대신 httpx2를 깔아서 `import httpx`가 러너에서 터진다
        # (2026-11-03부터 대본 생성 전부 실패). 어느 쪽이든 SDK가 쓰는 클라이언트에서 request를 만든다.
        raise openai.APITimeoutError(
            request=client._client.build_request("POST", "https://stream-deadline.invalid")
        )
    if "error" in box:
        raise box["error"]
    return box["result"]


def _call_anthropic(prompt: str, max_tokens: int = 32000) -> str:
    """Anthropic API(claude-sonnet-5)를 한 번 호출해서 응답 원문을 반환합니다.
    실패하면(키 없음/인증/한도/네트워크/그 외 오류 전부) ScriptGenerationError를
    던져서, 호출부(_call_claude)가 OpenRouter로 넘어가게 합니다.

    스트리밍으로 호출합니다 — 다른 제공사(NVIDIA/OpenRouter)에서 긴 응답이
    논스트리밍 호출 도중 끊기는 문제를 겪었던 전례가 있어(위 주석 참고),
    안전하게 스트리밍을 씁니다."""
    import anthropic  # 지연 임포트: 키 미설정 상태에서도 이 모듈 자체는 import 가능하게

    load_dotenv(_ENV_PATH)
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise ScriptGenerationError("ANTHROPIC_API_KEY가 .env에 없습니다.")

    client = anthropic.Anthropic(api_key=key, timeout=600.0)
    try:
        with client.messages.stream(
            model=ANTHROPIC_MODEL,
            # extend_long_script_prompt는 이미 12000자 넘는 기존 대본 전체를 그대로
            # 재출력하면서 씬을 더 붙여야 해서, 16000으로는 부족해 실측으로
            # max_tokens 잘림(finish_reason=length)이 났음(2026-09-28) — 기본값을
            # 32000으로 올림(사전 확인: claude-sonnet-5가 이 값을 그대로 받아들이는
            # 것 확인). _call_claude가 호출부별로 다른 값을 넘기면 그걸 씀.
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            text = "".join(stream.text_stream)
            finish_reason = stream.get_final_message().stop_reason
    except anthropic.AuthenticationError as e:
        raise ScriptGenerationError(f"Anthropic API 키가 유효하지 않습니다: {e}") from e
    except anthropic.APIError as e:
        # RateLimitError/APIConnectionError/APIStatusError 등 anthropic의 모든
        # 오류가 APIError를 상속하므로 여기 하나로 다 잡습니다 — OpenRouter처럼
        # 오류 종류별로 재시도·모델전환을 세분화할 필요가 없습니다(여기서 실패하면
        # 바로 OpenRouter 체인 전체로 넘어가니까).
        raise ScriptGenerationError(f"Anthropic API 오류: {e}") from e

    if finish_reason == "max_tokens":
        raise ScriptGenerationError("Anthropic 응답이 토큰 한도에 걸려 끝까지 안 끝났습니다.")
    text = text.strip()
    if not text:
        raise ScriptGenerationError("Anthropic에서 빈 응답을 받았습니다.")

    logger.info("Anthropic API 호출 완료 (model=%s, output=%s자)", ANTHROPIC_MODEL, len(text))
    return text


def _call_claude(prompt: str, max_tokens: int = 16000) -> str:
    """대본 생성 함수들의 공통 진입점 — 함수 이름은 예전 그대로 남겨뒀습니다
    (호출부 여러 곳을 다 바꾸는 것보다 안전, 원래 Claude API 직접 호출이었던
    시절 이름).

    2026-09-29: 사용자가 "무료 모델 쓰고 Claude는 쓰지 마"라고 명시적으로
    지시해서, 기본 경로에서 Anthropic 호출을 뺐습니다 — _call_anthropic()
    함수 자체는 남겨뒀으니(나중에 Anthropic 크레딧을 다시 채우고 싶다고 하면)
    여기서 다시 한 줄만 바꾸면 됩니다. 지금은 곧장 _call_openrouter()로 갑니다
    (qwen3-235b(유료, 지금은 잔액 0이라 바로 실패) → NVIDIA 직접 호출 무료
    모델까지 자체적으로 폴백함)."""
    return _call_openrouter(prompt, max_tokens=max_tokens)


# 한 번 402/404/5xx/시간초과로 실패한 모델은 일정 시간 건너뜁니다(2026-11-01: gpt-oss-20b가
# 긴 출력에서 매번 504로 끝나, 대본 한 편을 만드는 동안 호출마다 7~10분씩 헛기다려서
# 총 87분이 걸렸음 — 배치 제한 60분을 넘음). 프로세스 단위라 다음 배치에는 다시 시도한다.
_MODEL_COOLDOWN_SEC = 45 * 60
_model_cooldown_until: dict[str, float] = {}


# 2026-12-24: particle-1:free의 429는 대부분 몇 분 안에 풀리는 공급자 혼잡이었다. 3번(1분)만 해보고 45분을 막아 두는 바람에
# 대본 대부분을 약한 폴백 모델이 썼다. 이 모델은 더 오래 기다리되, 한 실행에서 기다리는 총 시간은 제한한다(배치 제한 90분).
PATIENT_MODELS = {"particle-ai/particle-1:free"}
PATIENT_WAIT_SEC = 40
PATIENT_COOLDOWN_SEC = 4 * 60
_patience_left = 25 * 60.0


def _wait_patiently(model: str, err: Exception) -> bool:
    """참을성 있게 기다릴 모델이면 잠깐 쉬고 True. 하루 한도 소진(per-day)이거나 대기 예산을 다 썼으면 False."""
    global _patience_left
    import time
    if model not in PATIENT_MODELS or "per-day" in str(err).lower() or _patience_left < PATIENT_WAIT_SEC:
        return False
    _patience_left -= PATIENT_WAIT_SEC
    logger.info("%s 혼잡(429) — %s초 대기(남은 대기 예산 %.0f초): %s", model, PATIENT_WAIT_SEC, _patience_left, str(err)[:160])
    time.sleep(PATIENT_WAIT_SEC)
    return True


def _cooling_down(model: str) -> bool:
    import time
    return _model_cooldown_until.get(model, 0.0) > time.time()


def _start_cooldown(model: str, seconds: float = _MODEL_COOLDOWN_SEC) -> None:
    import time
    _model_cooldown_until[model] = time.time() + seconds


def _call_openrouter(prompt: str, max_tokens: int = 16000) -> str:
    """1차로 OpenRouter 무료 모델(_openrouter_free_models, 2026-12-05부터 — 그 전엔 유료 qwen3-235b)을 시도하고, 크레딧 부족(402)이나 그
    모델이 내려간 경우(404)는 NVIDIA API(NVIDIA_MODELS, NVIDIA_API_KEY로 직접
    호출 — OpenRouter를 거치지 않음)로 넘어갑니다. 429(요청 한도)는 같은
    모델로 몇 번 재시도한 뒤에야 다음으로 넘어갑니다.

    2026-09-29: 폴백 대상을 OpenRouter 경유 무료 모델에서 NVIDIA 직접 호출로
    바꿨습니다 — 위 NVIDIA_MODELS 주석 참고."""
    import openai  # 지연 임포트: API 키 미설정 상태에서도 이 모듈 자체는 import 가능하게
    import time

    load_dotenv(_ENV_PATH)
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    nvidia_key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if not openrouter_key and not nvidia_key:
        raise ScriptGenerationError(
            f".env 파일에 API 키가 없습니다.\n{_ENV_PATH}\n"
            "OPENROUTER_API_KEY 또는 NVIDIA_API_KEY 중 하나는 있어야 합니다."
        )

    # (label, client, model) 튜플 목록 — 앞에서부터 순서대로 시도합니다.
    # OpenRouter 키가 없으면 qwen3-235b 단계를 통째로 건너뛰고 바로 NVIDIA로,
    # NVIDIA 키가 없으면 그 반대로 건너뜁니다(둘 중 하나만 있어도 동작하게).
    attempts: list[tuple[str, "openai.OpenAI", str]] = []
    if openrouter_key:
        openrouter_client = openai.OpenAI(base_url=BASE_URL, api_key=openrouter_key, timeout=600.0)
        if USE_PAID_OPENROUTER:
            attempts.append(("OpenRouter", openrouter_client, MODEL))
        attempts.extend(("OpenRouter", openrouter_client, m) for m in _openrouter_free_models())
    if nvidia_key:
        nvidia_client = openai.OpenAI(base_url=NVIDIA_BASE_URL, api_key=nvidia_key, timeout=420.0)
        attempts.extend(("NVIDIA", nvidia_client, m) for m in NVIDIA_MODELS)
    # 강한 모델부터(공급자 무관). 점수가 같으면 하루 한도가 없는 NVIDIA를 먼저 — 같은 모델이
    # 양쪽에 있으면(gemma-4-31b) NVIDIA 쪽이 먼저 걸린다. 유료 qwen(USE_PAID_OPENROUTER)은 맨 앞 유지.
    paid = [a for a in attempts if a[2] == MODEL and USE_PAID_OPENROUTER]
    rest = [a for a in attempts if a not in paid]
    rest.sort(key=lambda a: (-model_score(a[2]), 0 if a[0] == "NVIDIA" else 1))
    attempts = paid + rest
    logger.info("모델 시도 순서: %s", " → ".join(f"{m}({model_score(m):.0f})" for _, _, m in attempts))

    for idx, (label, client, model) in enumerate(attempts):
        next_model = attempts[idx + 1][2] if idx + 1 < len(attempts) else None
        if next_model and _cooling_down(model):
            logger.info("%s는 최근 실패해서 건너뜁니다.", model)
            continue

        patient_tries = 0
        attempt = 0
        while attempt < MAX_RATE_LIMIT_RETRIES:
            attempt += 1
            try:
                text, finish_reason = _stream_once(client, model, prompt, max_tokens=max_tokens)
            except openai.AuthenticationError as e:
                raise ScriptGenerationError("API 키가 유효하지 않습니다. .env 파일의 키를 다시 확인하세요.") from e
            except openai.APITimeoutError as e:
                # 응답이 제한 시간 안에 안 옴(NVIDIA 무료 엔드포인트가 긴 출력에서 멈추는 경우) —
                # 같은 모델을 또 기다리지 말고 다음 모델로 넘어간다. 마지막 모델이면 실패.
                if next_model:
                    logger.warning("%s 응답 시간 초과 — 다음 모델 %s로 넘어갑니다.", model, next_model)
                    _start_cooldown(model)
                    break
                raise ScriptGenerationError("응답 시간이 초과됐습니다. 잠시 후 다시 시도하세요.") from e
            except openai.APIConnectionError as e:
                raise ScriptGenerationError("네트워크 연결에 실패했습니다. 인터넷 연결을 확인하세요.") from e
            except openai.RateLimitError as e:
                if patient_tries < 8 and _wait_patiently(model, e):
                    patient_tries += 1
                    attempt -= 1
                    continue
                if model in PATIENT_MODELS and next_model:
                    daily = "per-day" in str(e).lower()
                    logger.warning("%s가 계속 429 — 다음 모델 %s로 넘어갑니다. (%s)", model, next_model, str(e)[:160])
                    _start_cooldown(model, _MODEL_COOLDOWN_SEC if daily else PATIENT_COOLDOWN_SEC)
                    break
                if attempt < MAX_RATE_LIMIT_RETRIES:
                    wait = RATE_LIMIT_BACKOFF_SEC * attempt
                    logger.warning(
                        "%s 요청 한도(429) — %s초 뒤 재시도합니다 (%s/%s).",
                        model, wait, attempt, MAX_RATE_LIMIT_RETRIES,
                    )
                    time.sleep(wait)
                    continue
                if next_model:
                    # 2026-12-05: 무료 모델의 429는 하루 한도 소진이라 몇 분 지나도 안 풀린다. 쿨다운을
                    # 안 걸었더니 호출마다 2분씩 재시도하며 헛기다렸다(한 실행에서 15번 이상).
                    logger.warning("%s가 계속 429 — 다음 모델 %s로 넘어갑니다.", model, next_model)
                    _start_cooldown(model)
                    break
                raise ScriptGenerationError("요청 한도를 초과했습니다. 잠시 후 다시 시도하세요.") from e
            except openai.APIStatusError as e:
                # 402=크레딧 부족, 404=그 모델이 카탈로그에서 내려감(무료 모델은
                # 제공사가 예고 없이 뺄 수 있음 — 2026-09-26 z-ai/glm-5.2:free가
                # 이걸로 내려가서 404가 그대로 안 잡히고 3일간 전체 실패했음).
                # 둘 다 "이 모델을 못 쓴다"는 뜻이므로 동일하게 다음 모델로 넘어감.
                # 5xx(예: 504 게이트웨이 타임아웃 — 2026-11-01 gpt-oss-20b가 긴 출력에서
                # 10분 뒤 504로 끊겨 다음 모델로 안 넘어가고 전체가 실패함)도 같은 취급.
                # 410=Gone: 2026-11-18 openai/gpt-oss-20b가 서비스 종료되면서 이 코드로 응답했는데
                # 위 목록에 없어서 다음 모델로 안 넘어가고 전체가 죽을 뻔했다. 404와 같은 취급.
                # 400/403: 무료 모델마다 지원 파라미터·제공사 정책이 달라서 특정 모델만 거부하는
                # 경우가 있다(2026-12-05 무료 모델 자동 선택 도입). 다음 모델로 넘긴다.
                if (e.status_code in (400, 402, 403, 404, 410) or e.status_code >= 500) and next_model:
                    reason = (
                        "요청이 거부됐습니다" if e.status_code in (400, 403)
                        else "크레딧이 부족합니다" if e.status_code == 402
                        else "이 모델을 더 이상 쓸 수 없습니다" if e.status_code in (404, 410)
                        else "서버 오류가 났습니다"
                    )
                    _start_cooldown(model)
                    logger.warning(
                        "%s에서 %s(%s) — %s 대신 %s로 넘어갑니다.",
                        label, reason, e.status_code, model, next_model,
                    )
                    break
                raise ScriptGenerationError(f"API 오류 (상태코드 {e.status_code}): {e.message}") from e
            except openai.APIError as e:
                # 위의 APIStatusError보다 상위 클래스라 여기엔 "HTTP 상태코드가 없는"
                # 오류만 걸러집니다 — 스트리밍 도중 서버가 SSE로 보내는 일시적 오류가
                # 이 케이스입니다(2026-09-28 실측: nemotron 폴백 호출 중
                # "Upstream error from Nvidia: Service temporarily overloaded"가 이
                # 형태로 왔고, 이걸 안 잡으면 그대로 튕겨서 배치 전체가 죽음).
                # 단, 크레딧 부족("requires more credits ... can only afford")은 기다려도
                # 안 풀리는데 max_tokens가 작은 호출에서는 402가 상태코드 없이 이 경로로
                # 들어와서(2026-10-13 실측) 20초+40초를 헛기다린 뒤에야 폴백됐다 — 바로
                # 다음 모델로 넘어간다.
                if next_model and "credits" in str(e).lower():
                    logger.warning("%s 크레딧 부족 — 바로 %s로 넘어갑니다.", model, next_model)
                    break
                # 429와 동일하게 같은 모델 재시도 → 그래도 안 되면 다음 모델로.
                if attempt < MAX_RATE_LIMIT_RETRIES:
                    wait = RATE_LIMIT_BACKOFF_SEC * attempt
                    logger.warning(
                        "%s 일시적 오류(%s) — %s초 뒤 재시도합니다 (%s/%s).",
                        model, e, wait, attempt, MAX_RATE_LIMIT_RETRIES,
                    )
                    time.sleep(wait)
                    continue
                if next_model:
                    logger.warning("%s가 계속 일시적 오류 — 다음 모델 %s로 넘어갑니다.", model, next_model)
                    break
                raise ScriptGenerationError(f"API 오류: {e}") from e

            if finish_reason == "length" and next_model:
                # 추론형 무료 모델이 토큰을 생각에 다 쓰고 끊기는 경우(2026-12-24 glm-5.3:free) — 전체를 실패시키지 말고 넘어간다
                logger.warning("%s 응답이 토큰 한도에서 잘림 — 다음 모델 %s로 넘어갑니다.", model, next_model)
                _start_cooldown(model)
                break
            if finish_reason == "length":
                raise ScriptGenerationError(
                    "모델 응답이 토큰 한도에 걸려 끝까지 안 끝났습니다. 다시 시도해보세요."
                )
            if not text:
                raise ScriptGenerationError("빈 응답을 받았습니다. 다시 시도해주세요.")

            logger.info("%s API 호출 완료 (model=%s, output=%s자)", label, model, len(text))
            return text

    raise ScriptGenerationError("호출할 모델이 없습니다.")  # attempts가 빈 경우 방어용


def _parse_json_response(text: str):
    """Claude 응답에서 JSON을 파싱합니다. ```json 코드블록으로 감싸서 오는
    경우가 종종 있어 그것부터 벗겨냅니다."""
    cleaned = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)\s*```", cleaned, re.DOTALL)
    if m:
        cleaned = m.group(1).strip()
    return json.loads(cleaned)


# ─────────────────────────────────────────────
# 1. 주제 선정
# ─────────────────────────────────────────────

def generate_topic_idea(performance_summary: str = "", recent_titles: list[str] | None = None) -> tuple[str, str]:
    """주제 하나(topic)와 카테고리를 골라 (topic, category)로 반환합니다."""
    seed_hint = random_topic_seed()
    logger.info("Claude API 주제 선정 요청 (강제 조건: %s)", seed_hint)
    text = _call_claude(topic_idea_prompt(performance_summary, recent_titles, seed_hint=seed_hint))
    category = ""
    topic = ""
    for line in text.splitlines():
        line = line.strip()
        if line.upper().startswith("CATEGORY:"):
            category = line.split(":", 1)[1].strip()
        elif line.upper().startswith("TOPIC:"):
            topic = line.split(":", 1)[1].strip()
    if not topic:
        raise ScriptGenerationError(f"주제 선정 응답을 파싱하지 못했습니다: {text[:200]}")
    return topic, category


# ─────────────────────────────────────────────
# 2. 제목 후보 생성 + 평가
# ─────────────────────────────────────────────

def generate_title_candidates(topic: str, n: int = 10) -> list[dict]:
    """[{"title": ..., "hook_score": int}, ...] 목록을 반환합니다."""
    logger.info("Claude API 제목 후보 %d개 생성 요청", n)
    text = _call_claude(title_candidates_prompt(topic, n))
    try:
        candidates = _parse_json_response(text)
    except (json.JSONDecodeError, ValueError) as e:
        raise ScriptGenerationError(f"제목 후보 응답 파싱 실패: {e}\n{text[:300]}") from e
    if not isinstance(candidates, list) or not candidates:
        raise ScriptGenerationError(f"제목 후보 응답 형식이 예상과 다릅니다: {text[:300]}")
    return candidates


def pick_best_title(topic: str, n: int = 10) -> tuple[str, list[dict]]:
    """제목 후보를 생성해서 가장 높은 hook_score를 받은 제목을 고릅니다."""
    candidates = generate_title_candidates(topic, n)
    best = max(candidates, key=lambda c: c.get("hook_score", 0))
    logger.info("제목 선정: \"%s\" (hook_score=%s, 후보 %d개 중)", best.get("title"), best.get("hook_score"), len(candidates))
    return best.get("title", topic), candidates


# ─────────────────────────────────────────────
# 3. 대본 생성 (제목 강제 + CTA 반영)
# ─────────────────────────────────────────────

def generate_combo_script(
    custom_topic: str | None = None,
    forced_title: str | None = None,
    cta_settings: dict | None = None,
) -> str:
    """Claude API를 호출해서 롱폼+쇼츠 통합 대본 원문을 반환합니다."""
    logger.info(
        "Claude API 콤보(롱폼+쇼츠) 대본 생성 요청 (topic=%s, title=%s)",
        custom_topic or "자동", forced_title or "자동",
    )
    return _call_claude(combo_script_prompt(custom_topic, forced_title, cta_settings))


def generate_shorts_only(
    cta_settings: dict | None = None,
    avoid_titles: list[str] | None = None,
    profile: str | None = None,
) -> str:
    """Claude API를 호출해서 쇼츠 단독 대본 원문 하나만 반환하고, 외국어 혼입도
    검사해서 고칩니다(2026-09-29 — 이 검사가 원래 콤보의 롱폼 부분에만 걸려
    있어서 standalone shorts에서 "lotte카드" 같은 혼입이 그냥 나가는 걸
    실측으로 확인한 뒤 추가함)."""
    logger.info("Claude API 쇼츠 단독 대본 생성 요청 시작")
    # 쇼츠 단독 호출은 주제 선정 단계(generate_topic_idea)를 안 거치므로, 여기서도
    # 같은 방식으로 무작위 소재 조건을 프롬프트 끝에 붙여 소재가 한쪽으로
    # 수렴하지 않게 한다(2026-10-12, random_topic_seed 주석 참고).
    seed_hint = random_topic_seed(profile=profile)
    logger.info("쇼츠 소재 조건: %s", seed_hint)
    # 2026-11-08: 쇼츠에는 구독/좋아요 유도 지시(cta_settings)를 더 이상 붙이지 않는다 —
    # 30초짜리에서 유도 멘트가 절반을 먹는다는 사용자 지적. 인자는 호환용으로만 남김.
    prompt = chr(10).join([
        shorts_script_prompt(None, profile=profile),
        "",
        "[이번 소재 필수 조건 — 반드시 따라라]",
        f"{seed_hint}.",
        f"아래 소재는 다루지 마라: {banned_topics(profile)}.",
    ])
    if avoid_titles:
        # 하루에 쇼츠를 여러 편 만들 때(2026-11-01부터 7편) 같은 날 만든 것끼리 겹치지 않게.
        prompt += chr(10) + chr(10).join(
            ["", "[오늘 이미 만든 쇼츠 제목 — 아래와 같거나 비슷한 소재는 절대 쓰지 마라]"]
            + [f"- {t}" for t in avoid_titles]
        )
    last_reason = ""
    for attempt in range(1, 3):
        text = _call_claude(prompt)
        text, _ = _clean_language_if_needed(text, is_shorts=True)
        text = _postprocess_script(text)
        text, removed = _strip_filler(text)
        if removed:
            logger.info("쇼츠 유도 멘트/하트 씬 %d개 제거", removed)
        last_reason = _shorts_too_thin(text) or ""
        if not last_reason:
            return text
        logger.warning("쇼츠 대본이 빈약함(%s) — 다시 생성 (%d/2)", last_reason, attempt)
    raise ScriptGenerationError(f"쇼츠 대본이 두 번 다 빈약함: {last_reason}")


def extend_long_script(current_long: str, reason: str) -> str:
    """분량 미달인 롱폼 대본을 처음부터 다시 쓰지 않고, 지금 내용을 살린 채
    부족한 만큼만 늘려서 다시 받아옵니다(쇼츠는 건드리지 않음).

    기존 대본 전체(1만자 안팎)를 그대로 재출력하면서 씬을 더 붙여야 해서
    기본 16000 토큰으로는 부족합니다 — 2026-09-30 실측(NVIDIA 폴백 경로)으로
    토큰 한도에 걸려 매번 실패하고 롱폼이 통째로 빠지는 사고가 있었음.
    32000으로 올림(_stream_once 주석 참고)."""
    logger.info("Claude API 롱폼 대본 확장 요청 (사유=%s)", reason)
    return _call_claude(extend_long_script_prompt(current_long, reason), max_tokens=32000)


def _clean_language_if_needed(text: str, is_shorts: bool = False) -> tuple[str, int]:
    """text(쇼츠 단독 대본, 또는 롱폼처럼 이미 분리된 한 편)의 외국어 혼입을
    제거합니다. (고친 텍스트, LLM 수정 라운드 수)를 반환합니다. 구현은
    _purge_foreign_words 참고."""
    return _purge_foreign_words(text)


# ─────────────────────────────────────────────
# 외국어 혼입 제거 (줄 단위 수정 + 결정적 제거)
# ─────────────────────────────────────────────
# 2026-10-13: 예전 방식(대본 전체를 다시 쓰게 해서 오염된 줄을 고치게 함)은 실측에서
# 2번을 시도해도 15줄이 남았다 — 전체를 다시 쓰는 동안 다른 줄에 새 외국어가 또
# 생겨서 두더지잡기가 됐다. 그래서 (1) 오염된 줄"만" 번호 붙여 보내 그 줄만
# 한국어로 고쳐 받고(출력이 짧아 표류도 적음, 코드가 해당 줄만 교체), (2) 그래도
# 남은 줄은 코드가 외국어 토큰을 직접 지워서 TTS가 이탈리아어를 읽는 일이 아예
# 없게 보장한다(문장에 구멍이 생길 수는 있어도 외국어 낭독보다는 낫다).
_RE_FOREIGN_RUN = re.compile(
    r"[A-Za-zÀ-ɏ぀-ヿ一-鿿Ѐ-ӿ]+"
)


def _line_has_foreign(s: str) -> bool:
    if _RE_OTHER_SCRIPT.search(s):
        return True
    return any(not _ALLOWED_ACRONYM_RE.match(t) for t in _RE_LATIN_TOKEN.findall(s))


def _foreign_line_indices(text: str) -> list[int]:
    """외국어가 섞인 "물리적 줄" 번호 목록. 검사 대상은 [SCENE] 뒤의 대사/이어쓰기
    줄과 THUMBNAIL_LONG/SHORTS 제목 줄이고, [SCENE: ...] 장면 묘사(영어가 정상)와
    헤더는 건너뜁니다(장면 묘사가 여러 줄로 줄바꿈된 경우도 ']'까지 건너뜀)."""
    idx: list[int] = []
    in_scene = False
    in_header = False
    expect_title = False
    for i, raw in enumerate(text.splitlines()):
        s = raw.strip()
        if not s:
            continue
        if in_header:
            if "]" in s:
                in_header = False
            continue
        if s.upper() in ("THUMBNAIL_LONG:", "THUMBNAIL_SHORTS:"):
            expect_title = True
            continue
        if expect_title:
            expect_title = False
            if _line_has_foreign(s):
                idx.append(i)
            continue
        if s.startswith("[SCENE"):
            in_scene = True
            in_header = "]" not in s
            continue
        if in_scene and _line_has_foreign(s):
            idx.append(i)
    return idx


def _strip_foreign_tokens(line: str) -> str:
    """외국어 토큰(소문자 섞인 라틴 단어, 억양부호 문자, 일본어/한자/키릴 문자열)을
    지웁니다. 대문자 약어(USB, CCTV 등)는 남깁니다."""
    out = _RE_FOREIGN_RUN.sub(
        lambda m: m.group(0) if _ALLOWED_ACRONYM_RE.match(m.group(0)) else "", line
    )
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\s+([,.!?…&])", r"\1", out)
    return out.strip()


def _same_speaker_prefix(old: str, new: str) -> bool:
    m = re.match(r"^\s*([^\s:：\[]+)\s*[:：]", old)
    if m:
        return new.lstrip().startswith(m.group(1))
    return bool(new.strip()) and not new.lstrip().startswith("[")


def _fix_lines_via_llm(lines: list[str]) -> dict[int, str]:
    """오염된 줄들만 보내 {입력 인덱스: 고친 줄}을 받아옵니다."""
    logger.info("외국어 혼입 줄 %d개만 골라 수정 요청", len(lines))
    reply = _call_claude(fix_foreign_lines_prompt([ln.strip() for ln in lines]), max_tokens=8000)
    fixed: dict[int, str] = {}
    for ln in reply.splitlines():
        m = re.match(r"^\s*(\d+)\s*[|]\s*(.+)$", ln)
        if m:
            n = int(m.group(1)) - 1
            if 0 <= n < len(lines):
                fixed[n] = m.group(2).strip()
    return fixed


def _purge_foreign_words(text: str, max_rounds: int | None = None) -> tuple[str, int]:
    """외국어가 섞인 줄을 LLM으로 줄 단위 수정(최대 max_rounds번)한 뒤, 그래도 남은
    줄은 외국어 토큰을 코드로 직접 지웁니다. (결과 텍스트, LLM 수정 라운드 수)."""
    if max_rounds is None:
        max_rounds = MAX_LANGUAGE_CLEANUP_ATTEMPTS
    trailing = text[len(text.rstrip()):]
    lines = text.splitlines()
    rounds = 0
    while rounds < max_rounds:
        idxs = _foreign_line_indices(chr(10).join(lines))
        if not idxs:
            break
        batch = idxs[:25]
        logger.warning("외국어 혼입 %d줄 감지 — 줄 단위 수정 %d/%d", len(idxs), rounds + 1, max_rounds)
        try:
            fixed = _fix_lines_via_llm([lines[i] for i in batch])
        except ScriptGenerationError as e:
            logger.warning("외국어 줄 수정 호출 실패(%s) — 코드로 직접 지우는 단계로 넘어갑니다.", e)
            break
        for n, i in enumerate(batch):
            new = fixed.get(n)
            if new and _same_speaker_prefix(lines[i], new):
                lines[i] = new
        rounds += 1

    leftover = _foreign_line_indices(chr(10).join(lines))
    if leftover:
        logger.warning("LLM 수정 후에도 외국어가 남은 %d줄은 코드로 직접 지웁니다.", len(leftover))
        for i in leftover:
            lines[i] = _strip_foreign_tokens(lines[i])
    return chr(10).join(lines) + trailing, rounds


_RE_SPEAKER_LINE = re.compile(r"^(나레이터|여자1|여자2|남자1|남자2)\s*:\s*(.*)$")


def _ensure_sentence_breaks(text: str) -> str:
    """대사 줄에서 문장이 끝나는 곳(. ? ! … 뒤 공백)에 & 를 넣어 자막/TTS가 문장
    단위로 끊기게 합니다. 모델이 & 대신 마침표만 쓰면(2026-10-12 실측: 자리표시자
    형식으로 바꾼 직후 & 가 사라짐) story_parser의 글자수 기준 줄바꿈이 문장
    중간을 뚝뚝 자르기 때문. 이미 & 로 끊긴 줄은 그 안에서 한 번 더 확인만 합니다."""
    out: list[str] = []
    in_scene = False
    in_header = False
    for raw in text.splitlines():
        s = raw.strip()
        if in_header:
            in_header = "]" not in s
            out.append(raw)
            continue
        if s.startswith("[SCENE"):
            in_scene = True
            in_header = "]" not in s
            out.append(raw)
            continue
        m = _RE_SPEAKER_LINE.match(s) if in_scene else None
        if m:
            pieces = [
                re.sub(r"(?<=[.?!…])\s+(?=[^\s&])", "&", p.strip())
                for p in m.group(2).split("&")
            ]
            raw = f"{m.group(1)}: " + "&".join(p for p in pieces if p)
        out.append(raw)
    return chr(10).join(out) + text[len(text.rstrip()):]


def _clean_scene_headers(text: str) -> str:
    """[SCENE: ...] 머리글에 템플릿 괄호가 남아 나오는 것을 지운다.
    2026-10-16 실측: 프롬프트의 "(장면 묘사)" 자리표시자 괄호를 모델이 그대로 복사해
    "[SCENE:(a Korean ...), (she sits ...), 1920x1080]" 처럼 나왔다. 이미지 검색/생성
    프롬프트에 괄호가 섞이는 것을 막는다."""
    out: list[str] = []
    for raw in text.splitlines():
        if raw.strip().startswith("[SCENE:") and raw.strip().endswith("]"):
            raw = raw.replace("(", "").replace(")", "")
            raw = re.sub(r"\s+,", ",", raw)
        out.append(raw)
    return chr(10).join(out) + text[len(text.rstrip()):]


def _postprocess_script(text: str) -> str:
    """생성된 대본의 형식을 코드로 바로잡는 마지막 단계(화자 태그 → 역할 키,
    문장 단위 & 구분, 장면 머리글 괄호 제거)."""
    # 무료 모델이 헤더를 THUMBNAIL_SHORT:(S 빠짐) 로 쓰는 일이 있어(2026-11-01 실측) 바로잡는다.
    text = re.sub(r"(?im)^THUMBNAIL_SHORT:", "THUMBNAIL_SHORTS:", text)
    return _clean_scene_headers(_ensure_sentence_breaks(_normalize_speaker_tags(text)))


# ─────────────────────────────────────────────
# 쇼츠 유도 멘트 제거 + 최소 분량 검사 (2026-11-08)
# ─────────────────────────────────────────────
# 프롬프트로 금지해도 무료 모델이 습관적으로 "구독과 좋아요", "두 번 눌러 확인하세요",
# "그런데 진짜 놀라운 건 지금부터입니다"를 넣는다. 사용자가 "유도 멘트가 영상의 반"이라고
# 지적해서, 그런 문장은 코드가 문장 단위로 지우고 하트/좋아요 버튼 씬은 통째로 지운다.
_FILLER_SENTENCE_RE = re.compile(
    r"구독|좋아요|알림\s*설정|두\s*번\s*(눌|탭|터치|톡)|화면을\s*(두|톡|눌)|더블\s*탭|"
    r"응원(해|부탁|을\s*부탁)|도움이\s*되셨|끝까지\s*(보|시청|함께)|"
    r"지금부터(입니다|가\s*진짜|가\s*핵심)|놀라운\s*(건|것은|점은)\s*(이제|지금|바로\s*이\s*다음|다음)|"
    r"다음\s*(영상|이야기|편)에서|댓글로\s*(남겨|알려)|공유해\s*주세요"
)
_FILLER_SCENE_RE = re.compile(r"heart\s*icon|like\s*button|thumbs?\s*up|subscribe|bell\s*icon", re.IGNORECASE)
_SHORTS_MIN_SCENES = 4
_SHORTS_MIN_CHARS = 170  # 대사 합계가 이보다 짧으면(약 25초 미만) 내용이 빈약한 것으로 보고 다시 만든다


def _strip_filler(text: str) -> tuple[str, int]:
    """쇼츠 대본에서 유도 멘트 문장과 하트 씬을 지웁니다. (고친 대본, 지운 문장/씬 수)."""
    lines = text.splitlines()
    head: list[str] = []
    blocks: list[list[str]] = []
    for line in lines:
        if line.lstrip().startswith("[SCENE"):
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
        else:
            head.append(line)

    removed = 0
    kept_blocks: list[list[str]] = []
    for block in blocks:
        if _FILLER_SCENE_RE.search(block[0]):
            removed += 1
            continue
        new_block = [block[0]]
        has_dialogue = False
        for line in block[1:]:
            m = re.match(r"^(\s*[^\s:：\[]+[:：]\s*)(.*)$", line)
            if not m:
                new_block.append(line)
                continue
            sentences = [s for s in m.group(2).split("&")]
            kept = [s for s in sentences if s.strip() and not _FILLER_SENTENCE_RE.search(s)]
            removed += len([s for s in sentences if s.strip()]) - len(kept)
            if kept:
                new_block.append(m.group(1) + "&".join(s.strip() for s in kept))
                has_dialogue = True
        if has_dialogue:
            kept_blocks.append(new_block)
        else:
            removed += 1

    out = head + [l for b in kept_blocks for l in b]
    return "\n".join(out), removed


def _shorts_too_thin(text: str) -> str | None:
    """유도 멘트를 지운 뒤 남은 쇼츠가 너무 빈약하면 사유를, 괜찮으면 None을 반환."""
    scenes = len(re.findall(r"(?m)^\s*\[SCENE", text))
    if scenes < _SHORTS_MIN_SCENES:
        return f"씬 {scenes}개(최소 {_SHORTS_MIN_SCENES})"
    chars = _dialogue_char_count(text)
    if chars < _SHORTS_MIN_CHARS:
        return f"대사 {chars}자(최소 {_SHORTS_MIN_CHARS})"
    return None


_RE_THUMBNAIL_LINE = re.compile(
    r"(?im)^(THUMBNAIL_LONG|THUMBNAIL_SHORTS):[ \t]*\r?\n[^\r\n]*"
)


def _force_thumbnail_titles(text: str, title: str) -> str:
    """THUMBNAIL_LONG/THUMBNAIL_SHORTS 첫 줄을 무조건 확정된 title로
    덮어씁니다. 프롬프트로 "정확히 이 제목 그대로 써라" 라고 지시해도
    AI가 그 지시문 문장 자체를 값으로 베껴 쓰는 경우가 있어서, 이미
    확정돼 있는 title을 신뢰하고 후처리로 강제합니다."""
    return _RE_THUMBNAIL_LINE.sub(lambda m: f"{m.group(1)}:\n{title}", text)


# ─────────────────────────────────────────────
# 4. 자동 검수
# ─────────────────────────────────────────────

_RE_DIALOGUE_LINE = re.compile(r"^[^\s:：]+[:：]\s*(.+)$")


def _dialogue_char_count(long_part: str) -> int:
    """실제 낭독되는 대사 글자수만 셉니다 — [SCENE:...] 영어 장면 묘사나
    RESOLUTION:/CATEGORY:/CAST: 같은 섹션 헤더까지 같이 세면 실제 낭독 시간과
    무관하게 부풀려져서, 씬 개수/전체 글자수만으로는 "10분 목표"를 제대로
    검증할 수 없습니다(실제로 씬 25개·전체 4200자인데 대사는 2100자뿐이라
    TTS 낭독시간이 99초밖에 안 나온 사례로 확인됨).

    parser/story_parser.py와 동일한 규칙을 씁니다: 첫 [SCENE 이전 섹션(CAST:
    등)은 세지 않고("나레이터: 나레이터" 같은 CAST 매핑 줄이 대사로 오카운트
    되는 걸 방지), "화자:" 표시 없이 이어지는 줄은 직전 대사의 줄바꿈
    연속으로 보고 같이 셉니다(안 그러면 여러 줄로 줄바꿈된 대사의 뒷부분이
    카운트에서 통째로 빠짐)."""
    total = 0
    in_scene = False
    have_dialogue = False
    for line in long_part.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("[SCENE"):
            in_scene = True
            have_dialogue = False
            continue
        if not in_scene:
            continue
        m = _RE_DIALOGUE_LINE.match(line)
        if m:
            total += len(m.group(1))
            have_dialogue = True
        elif have_dialogue:
            total += len(line)
    return total


# 2026-09-29: nemotron 계열 무료 모델이 롱폼처럼 긴 대사를 쓸 때 한국어 문장
# 중간에 뜬금없이 외국어 단어를 섞어 쓰는 것을 실측으로 확인함(예: "손은 già
# 떨리고", "silenziosamente 받아들였습니다", "이제는それに 사로잡히지 않습니다",
# "우연히 встре쳤습니다") — 프롬프트에 "섞지 마라" 규칙을 넣어도 쇼츠(짧은 생성)
# 에는 먹히는데 롱폼(긴 생성)에는 잘 안 먹힘. 완전히 못 막으니, 생성 후 스캔해서
# 걸리면 한 번 더 "이 단어들만 한국어로 고쳐써라" 요청을 넣는 안전망을 둠(사용자
# 확인: 완벽한 해결책이 아니어도, 확률을 낮추는 정도면 시간이 더 걸려도 된다).
# "USB", "CCTV" 같은 대문자 약어는 실제 한국 방송에서도 흔히 그대로 쓰니 허용.
_ALLOWED_ACRONYM_RE = re.compile(r"^[A-Z0-9]{1,8}$")
_RE_LATIN_TOKEN = re.compile(r"[A-Za-z]+")
# 히라가나/가타카나, CJK 한자, 키릴 문자, 라틴 확장(억양부호 달린 유럽어 문자,
# 예: à, ü, ß)까지 — 한글도 영어 약어도 아닌 문자는 전부 의심 대상으로 봄.
_RE_OTHER_SCRIPT = re.compile(r"[぀-ヿ一-鿿Ѐ-ӿÀ-ɏ]")


def _foreign_word_violations(long_part: str) -> list[str]:
    """롱폼 대사(나레이터·등장인물 대사, [SCENE] 영어 묘사는 제외)와
    THUMBNAIL_LONG/THUMBNAIL_SHORTS 제목 줄에서 외국어가 섞인 줄을 찾아 그대로
    반환합니다(중복 제거, 최대 15개). 비어 있으면 문제 없는 것.

    2026-09-30: 이 검사가 대사만 보고 있어서, 실제 업로드된 제목에 "그날 밤
    들린 knock는…"처럼 영어가 섞여 나온 걸 못 잡았던 사고가 있었음 — 제목도
    같이 스캔하게 넓힘(썸네일에 그대로 노출되는 텍스트라 대사보다도 눈에 잘
    띄는 문제)."""
    violations: list[str] = []
    seen: set[str] = set()
    in_scene = False
    have_dialogue = False
    dialogue_lines: list[str] = []
    expect_title = False
    for line in long_part.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.upper() in ("THUMBNAIL_LONG:", "THUMBNAIL_SHORTS:"):
            expect_title = True
            continue
        if expect_title:
            dialogue_lines.append(stripped)
            expect_title = False
            continue
        if stripped.startswith("[SCENE"):
            in_scene = True
            have_dialogue = False
            continue
        if not in_scene:
            continue
        m = _RE_DIALOGUE_LINE.match(stripped)
        if m:
            dialogue_lines.append(stripped)
            have_dialogue = True
        elif have_dialogue:
            dialogue_lines[-1] = f"{dialogue_lines[-1]} {stripped}"

    for line in dialogue_lines:
        if line in seen:
            continue
        is_bad = _RE_OTHER_SCRIPT.search(line) is not None
        if not is_bad:
            for tok in _RE_LATIN_TOKEN.findall(line):
                if not _ALLOWED_ACRONYM_RE.match(tok):
                    is_bad = True
                    break
        if is_bad:
            seen.add(line)
            violations.append(line)
            if len(violations) >= 15:
                break
    return violations


def _split_long_part(text: str) -> str:
    """콤보 응답에서 롱폼 부분만 잘라냅니다(쇼츠 부분 제외)."""
    return text.split(SPLIT_DELIMITER, 1)[0] if SPLIT_DELIMITER in text else text


def _split_combo(text: str) -> tuple[str, str]:
    """콤보 응답을 (롱폼, 쇼츠꼬리) 로 나눕니다. 쇼츠꼬리는 구분선 이후 전체를
    구분선 포함해서 그대로 담고 있어서, 롱폼만 확장한 뒤 다시 이어붙이면 원래
    콤보 형식이 그대로 복원됩니다. 구분선이 없으면 쇼츠꼬리는 빈 문자열."""
    if SPLIT_DELIMITER in text:
        long_part, _, shorts_rest = text.partition(SPLIT_DELIMITER)
        return long_part.rstrip(), SPLIT_DELIMITER + shorts_rest
    return text, ""


def _stitch_combo(long_part: str, shorts_tail: str) -> str:
    """확장된 롱폼과 원래 쇼츠꼬리를 다시 콤보 형식으로 붙입니다."""
    if not shorts_tail:
        return long_part
    return f"{long_part.rstrip()}\n\n{shorts_tail}"


def _long_form_length_ok(text: str) -> tuple[bool, str]:
    """콤보 응답의 롱폼 부분이 최소 분량(씬 개수/실제 대사 글자수)을 채웠는지
    확인합니다. 부족하면 (False, 이유)를 반환 — "너무 짧게 써서 10분 목표를 못
    채우는" 케이스를 잡아내기 위한 검사입니다."""
    long_part = _split_long_part(text)
    scene_count = long_part.count("[SCENE:")
    dialogue_chars = _dialogue_char_count(long_part)
    if scene_count < MIN_LONG_SCENES:
        return False, f"씬 {scene_count}개 (최소 {MIN_LONG_SCENES}개 필요)"
    if dialogue_chars < MIN_LONG_DIALOGUE_CHARS:
        return False, f"대사 {dialogue_chars}자 (최소 {MIN_LONG_DIALOGUE_CHARS}자 필요)"
    return True, ""




# ─────────────────────────────────────────────
# 저장
# ─────────────────────────────────────────────

def save_combo_script(text: str, input_dir: Path) -> list[Path]:
    """콤보 응답을 롱폼/쇼츠로 쪼개서 story.txt로 저장하고 저장된 경로 목록을 반환합니다."""
    input_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    saved: list[Path] = []

    if SPLIT_DELIMITER in text:
        long_part, _, shorts_part = text.partition(SPLIT_DELIMITER)
        long_part = long_part.strip()
        shorts_part = shorts_part.strip()
        if long_part:
            saved.append(save_story(input_dir, f"claude_{ts}_long.txt", long_part))
        if shorts_part:
            saved.append(save_story(input_dir, f"claude_{ts}_shorts.txt", shorts_part))
    else:
        saved.append(save_story(input_dir, f"claude_{ts}.txt", text))

    if not saved:
        raise ScriptGenerationError("응답에서 저장할 내용을 찾지 못했습니다.")
    return saved


def save_story(input_dir: Path, base_filename: str, content: str) -> Path:
    """파일명이 겹치면 뒤에 번호를 붙여가며 저장합니다. (수동 가져오기와 동일 로직)

    저장하는 김에 RUN_ID: 헤더를 맨 앞에 박아 넣고, 그 자리에서 바로 Worker에
    AI 이미지 생성을 요청합니다(image/ai_image_kickoff.py) — 대본이 만들어진
    시점(합성보다 몇 시간 전일 수도 있음)에 최대한 빨리 던져둬야 Worker가
    그림을 다 그릴 시간을 벌 수 있습니다. run_id는 파일명 그대로 써서 나중에
    Pipeline이 같은 story.txt를 열어보면 어떤 run_id로 요청해뒀는지 바로
    알 수 있게 합니다(2026-08-04)."""
    dest = input_dir / base_filename
    stem, suffix = dest.stem, dest.suffix
    n = 1
    while dest.exists():
        dest = input_dir / f"{stem}_{n}{suffix}"
        n += 1
    run_id = dest.stem
    dest.write_text(f"RUN_ID:\n{run_id}\n\n{content}", encoding="utf-8")
    _kickoff_ai_images_for_story(dest, run_id)
    return dest


def _kickoff_ai_images_for_story(path: Path, run_id: str) -> None:
    """방금 저장한 story.txt를 다시 파싱해 씬 프롬프트를 뽑고, Worker에 AI
    이미지 생성을 비동기로 요청합니다. 실패해도 무시합니다 — 합성 단계
    (core/pipeline.py)에 Pixabay 폴백이 항상 있어서 이 킥오프가 파이프라인을
    막으면 안 됩니다."""
    try:
        from image.ai_image_kickoff import kickoff_ai_images
        from parser.story_parser import StoryParser
        story = StoryParser(path).parse()
        kickoff_ai_images(run_id, story.scenes)
    except Exception as e:
        logger.warning("대본 저장 직후 AI 이미지 킥오프 실패(무시): %s", e)


# ─────────────────────────────────────────────
# 전체 오케스트레이션
# ─────────────────────────────────────────────

def generate_optimized_script(
    custom_topic: str | None = None,
    channel: str | None = None,
) -> tuple[str, dict]:
    """주제 선정(필요시) → 제목 후보/평가 → 대본 생성 → 자동 검수(미달시 재생성)
    까지 전부 처리하고 (대본 원문, 메타데이터)를 반환합니다."""
    from core.performance_analysis import summarize_for_prompt, recent_titles as _recent_titles
    from core.cta_settings import get_settings as get_cta_settings

    topic = custom_topic
    category_hint = None
    if not topic:
        perf_summary = summarize_for_prompt(channel)
        recent = _recent_titles(channel)
        topic, category_hint = generate_topic_idea(perf_summary, recent)

    best_title, candidates = pick_best_title(topic)
    cta = get_cta_settings(channel) if channel else None

    # 콤보 생성 → 롱폼이 짧으면 "처음부터 다시"가 아니라 "지금 걸 늘려서" 목표
    # 분량을 채웁니다(extend). 쇼츠 부분은 건드리지 않고 롱폼만 확장.
    # (품질 채점(score_script)은 토큰 대비 실효성이 없어 제거 — 대본 품질은
    #  프롬프트와 이 분량 검사로 담보하고, Claude 추가 호출은 하지 않습니다.)
    # 무료 모델은 가끔 롱폼이 비어 있거나 형식이 깨진 응답을 냅니다(2026-10-13 실측:
    # 롱폼 씬 0개 → 그 빈 대본을 확장 프롬프트에 넣었더니 "원본이 없어서 못 합니다"라는
    # 거절 문구가 대본으로 나옴). 확장은 "있는 대본을 늘리는" 작업이라 빈 입력으로는
    # 못 고치므로, 첫 응답이 쓸 만한지(롱폼 씬 MIN_VALID_LONG_SCENES개 이상) 먼저
    # 확인하고 아니면 처음부터 다시 생성합니다.
    combo = ""
    for attempt in range(1, MAX_COMBO_REGEN_ATTEMPTS + 1):
        combo = generate_combo_script(custom_topic=topic, forced_title=best_title, cta_settings=cta)
        scenes = _split_long_part(combo).count("[SCENE")
        if scenes >= MIN_VALID_LONG_SCENES:
            break
        logger.warning(
            "콤보 응답의 롱폼이 비정상입니다(씬 %d개) — 처음부터 재생성 %d/%d",
            scenes, attempt, MAX_COMBO_REGEN_ATTEMPTS,
        )
    else:
        raise ScriptGenerationError(
            f"롱폼이 비어 있거나 깨진 응답이 {MAX_COMBO_REGEN_ATTEMPTS}번 연속 나왔습니다."
        )

    text, long_part, length_ok, length_reason, extends, language_cleanups = _extend_to_length(
        combo,
        best_title,
    )

    meta = {
        "topic": topic,
        "category_hint": category_hint,
        "title": best_title,
        "title_candidates": candidates,
        "extends": extends,
        "language_cleanups": language_cleanups,
        "length_ok": length_ok,
    }
    text = _postprocess_script(text)
    return text, meta


def _first_long_title(text: str) -> str:
    """THUMBNAIL_LONG: 바로 다음 줄(제목)을 돌려줍니다. 없으면 빈 문자열."""
    lines = text.splitlines()
    for i, ln in enumerate(lines[:-1]):
        if ln.strip().upper() == "THUMBNAIL_LONG:":
            return lines[i + 1].strip()
    return ""


def _extend_to_length(text: str, best_title: str) -> tuple[str, str, bool, str, int, int]:
    """콤보 응답을 받아 제목을 강제 교정하고, 롱폼이 분량 미달이면 목표를
    채울 때까지(또는 MAX_EXTEND_ATTEMPTS 도달까지) 롱폼만 확장한 뒤, 외국어
    혼입이 있으면 그것도 고쳐봅니다(MAX_LANGUAGE_CLEANUP_ATTEMPTS까지).
    (재조립된 콤보 텍스트, 롱폼 부분, 분량통과여부, 미달사유, 확장횟수,
    외국어수정횟수)를 반환합니다."""
    text = _force_thumbnail_titles(text, best_title)
    long_part, shorts_tail = _split_combo(text)
    length_ok, reason = _long_form_length_ok(long_part)
    extends = 0
    while not length_ok and extends < MAX_EXTEND_ATTEMPTS:
        logger.warning("롱폼 분량 미달(%s) — 확장 %d/%d", reason, extends + 1, MAX_EXTEND_ATTEMPTS)
        extended = _force_thumbnail_titles(extend_long_script(long_part, reason), best_title)
        # 확장 응답이 거절 문구·잘린 응답이라 오히려 씬이 줄었으면 버리고 직전 대본을 유지한다
        # (2026-10-13: 빈 입력에 "원본이 없어서 못 합니다"가 대본으로 저장될 뻔했음).
        if extended.count("[SCENE") < long_part.count("[SCENE") * 0.8:
            logger.warning(
                "확장 응답이 비정상입니다(씬 %d → %d개) — 버리고 직전 대본을 유지합니다.",
                long_part.count("[SCENE"), extended.count("[SCENE"),
            )
            extends += 1
            continue
        long_part = extended
        length_ok, reason = _long_form_length_ok(long_part)
        extends += 1

    # 외국어 혼입 제거(줄 단위 LLM 수정 → 남으면 코드로 직접 제거). 롱폼과 쇼츠
    # 꼬리를 합친 전체 텍스트에 한 번에 적용한다 — 제목(THUMBNAIL_*)과 쇼츠 대사에도
    # 같은 오염이 생기기 때문(2026-10-13, "그날 밤 들린 knock는…" 제목 사례).
    # LLM 호출이 실패해도 이미 분량을 통과한 대본을 버리지 않는다(_purge_foreign_words가
    # 실패를 삼키고 코드 제거 단계로 넘어감).
    combined, cleanups = _purge_foreign_words(_stitch_combo(long_part, shorts_tail))
    long_part, shorts_tail = _split_combo(combined)
    final_title = _first_long_title(long_part) or best_title
    combined = _force_thumbnail_titles(combined, final_title)
    long_part, _ = _split_combo(combined)

    return combined, long_part, length_ok, reason, extends, cleanups


def generate_and_save(
    input_dir: Path,
    custom_topic: str | None = None,
    channel: str | None = None,
    meta_out: Optional[dict] = None,
) -> list[Path]:
    """전체 파이프라인(주제→제목→대본→검수) 1회분 생성부터 저장까지.
    meta_out 딕셔너리를 넘기면 topic/title/scores 등 상세 정보를 채워 넣습니다."""
    text, meta = generate_optimized_script(custom_topic=custom_topic, channel=channel)
    if meta_out is not None:
        meta_out.update(meta)
    return save_combo_script(text, input_dir)


def generate_daily_batch(
    input_dir: Path,
    long_count: int = 1,
    extra_shorts_count: int = 1,
    progress_cb: Optional[ProgressCallback] = None,
    custom_topic: str | None = None,
    channel: str | None = None,
    meta_out: Optional[list[dict]] = None,
    profile: str | None = None,
) -> list[Path]:
    """
    채널 하루치 물량을 생성합니다. profile은 채널의 content_profile(예: "world_econ") —
    쇼츠 단독 생성에만 적용되고, 롱폼 콤보는 아직 국뽕 프롬프트 하나뿐이다. 기본값(long_count=1, extra_shorts_count=1)이면
    전체 파이프라인(주제→제목→대본→검수) 1번(롱폼 1개 + 쇼츠 1개) + 쇼츠 단독
    호출 1번(비용 절감을 위해 제목 최적화 생략) = 롱폼 1개 + 쇼츠 2개 (하루 3개).
    custom_topic이 있으면 메인 콤보에만 그 주제를 강제로 씁니다 — 디스코드로
    예약된 주제가 있을 때 그날의 메인 영상에 반영하는 용도입니다.
    meta_out 리스트를 넘기면 각 콤보 생성의 메타데이터(topic/title/scores)를
    append합니다.
    실패한 개별 호출은 건너뛰고 계속 진행하며, 하나도 성공 못 하면 예외를 던집니다.
    """
    from core.cta_settings import get_settings as get_cta_settings

    total = long_count + extra_shorts_count
    done = 0
    saved: list[Path] = []
    errors: list[str] = []

    for i in range(long_count):
        try:
            meta: dict = {}
            saved.extend(generate_and_save(input_dir, custom_topic=custom_topic, channel=channel, meta_out=meta))
            if meta_out is not None:
                meta_out.append(meta)
        except ScriptGenerationError as e:
            logger.warning("일괄 생성 중 콤보 %d/%d 실패: %s", i + 1, long_count, e)
            errors.append(str(e))
        done += 1
        if progress_cb:
            progress_cb(done, total)

    cta = get_cta_settings(channel) if channel else None
    made_titles: list[str] = []
    # 모델이 줄줄이 멈추는 최악의 날에도 워크플로우 시간 제한(daily.yml 90분)에 걸려
    # 이미 만든 대본까지 못 커밋하는 일이 없도록, 쇼츠 생성에 예산을 두고 넘으면 남은 건 포기한다.
    batch_start = time.monotonic()
    for i in range(extra_shorts_count):
        if saved and time.monotonic() - batch_start > _SHORTS_BATCH_BUDGET_SEC:
            logger.warning("쇼츠 생성 시간 예산(%d초) 초과 — 남은 %d개는 건너뜀", _SHORTS_BATCH_BUDGET_SEC, extra_shorts_count - i)
            break
        try:
            text = generate_shorts_only(avoid_titles=made_titles, profile=profile)
            m = re.search(r"THUMBNAIL_SHORTS:[ \t]*\r?\n[ \t]*(.+)", text)
            if m:
                made_titles.append(m.group(1).strip())
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            # 파일명이 곧 run_id가 된다 — "_econ"(다큐 사진)/"_photo"(실사 시네마틱)는
            # image/nvidia_direct.py가 Worker를 건너뛰고 화풍을 고르는 표식.
            tag = "_econ" if profile == "world_econ" else "_photo"
            saved.append(save_story(input_dir, f"claude_{ts}_{i + 1:02d}{tag}_shorts.txt", text))
        except ScriptGenerationError as e:
            logger.warning("일괄 생성 중 쇼츠 %d/%d 실패: %s", i + 1, extra_shorts_count, e)
            errors.append(str(e))
        done += 1
        if progress_cb:
            progress_cb(done, total)

    if not saved:
        raise ScriptGenerationError("전부 실패했습니다:\n" + "\n".join(errors))
    if errors:
        logger.warning("일괄 생성 부분 실패 (%d개 성공, %d개 실패)", len(saved), len(errors))
    return saved
