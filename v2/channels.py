"""
v2/channels.py
===============
채널별 프로필. 인프라는 공유하되 소재·어조·화면·음성은 분리한다.
채널 이름·인증파일은 기존 config.json(youtube.channels[])에서 읽는다 — 인증 정보는 건드리지 않는다.
"""
from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from v2 import ROOT

V2_CONFIG_PATH = ROOT / "config" / "v2.json"

DEFAULT_V2_CONFIG = {
    # review: 비공개 업로드까지만 하고 사람이 승인해야 예약공개. scheduled: 승인 없이 예약공개.
    "publish_mode": "review",
    "posts_per_day": {"도개": 1, "웃짬": 1},
    "publish_hour_kst": 20,
    "publish_minute_kst": 0,
    "contains_synthetic_media": False,
    "min_article_chars": 1500,
    "min_free_photos": 1,
    "exploration_c": 0.35,
    "metrics_ages_hours": [1, 6, 24, 72, 168, 672],
}


def load_v2_config() -> dict:
    cfg = dict(DEFAULT_V2_CONFIG)
    if V2_CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(V2_CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


@dataclass
class ChannelProfile:
    key: str                      # "dogae" | "ujjjam"
    name: str                     # config.json의 채널명 (한글)
    kind: str                     # "kukbong" | "world_econ"
    credentials_file: str = ""
    voice: str = "ko-KR-HyunsuMultilingualNeural"
    voice_rate: str = "+14%"
    voice_pitch: str = "+0Hz"
    # 2026-12-24 사용자가 샘플 5번(수퍼토닉 남자 M1)을 고름. 위 voice는 수퍼토닉이 실패했을 때만 쓰는 Edge 목소리.
    tts_provider: str = "supertonic"
    supertonic_voice: str = "M1"
    supertonic_speed: float = 1.15
    categories: List[str] = field(default_factory=list)
    persona: str = ""
    tone_rules: str = ""
    charts_enabled: bool = True
    bgm_choices: List[str] = field(default_factory=list)
    accent_color: str = "#FFE500"
    palette_bg: str = "#0E1420"


DOGAE_CATEGORIES = ["첨단기술", "제조산업", "우주과학", "역사유산", "음식문화", "대중문화", "스포츠", "생활편의", "의료복지", "세계최초"]
UJJJAM_CATEGORIES = ["국제정세", "무역제재", "에너지자원", "금융위기", "물가금리", "환율달러", "국가부채", "산업패권", "공급망", "경제사", "빈부격차"]

# 두 채널 공통 역할(2026-12-24 사용자 제공 프롬프트 기준). 채널별 정체성은 아래 persona에서 덧붙인다.
_WRITER_ROLE = (
    "너는 유튜브 쇼츠 전문 콘텐츠 기획자이자 대본 작가다. 최우선 목표는 조회수와 구독자 증가다. "
    "정보를 정확히 전달하는 데 그치지 말고, 시청자가 스크롤을 멈추고(도달), 중간에 나가지 않고(시청 지속), "
    "이 채널의 다른 영상도 보고 싶어지게(구독 전환) 만들어라.\n"
    "흥미가 정확성보다 우선하지 않는다. 정확성을 지키면서 가장 흥미로운 표현을 찾아라. "
    "보고 나서 속았다고 느끼게 하면 실패다. 특정 집단 혐오·비하, 근거 없는 음모론, 있지도 않은 위기감 조성은 금지."
)
_DOGAE_PERSONA = _WRITER_ROLE + (
    "\n\n[채널 정체성: 도개] 한국의 기술·산업·역사·문화 속에서 \"이건 몰랐다\" 싶은 이야기를 들려주는 채널이다. "
    "찬양이나 구호가 아니라 구체적인 사실과 과정으로 놀라움을 만든다."
)
_DOGAE_TONE = (
    "[채널 말투]\n"
    "- 기술은 직관적으로, 역사와 인물은 이야기로 풀어라.\n"
    "- '세계 최고', '압도적' 같은 말은 근거 자료가 직접 말해줄 때만 쓴다. 다른 나라를 깎아내리지 않는다.\n"
    "- 소재 자체의 매력(어떻게 만들어졌나, 왜 특별한가, 무엇이 뒤집혔나)에 집중한다. "
    "남북관계·정치·외교 갈등·소송·표절 논란·사건사고 같은 곁가지는 중심으로 삼지 않는다."
)
_UJJJAM_PERSONA = _WRITER_ROLE + (
    "\n\n[채널 정체성: 웃짬] 세계 경제와 국제 정세 뒤에서 누가 이득을 보고 누가 손해를 보는지, 왜 그렇게 됐는지 들려주는 채널이다. "
    "차분하지만 날카롭고 약간 비판적이다. 특정 인물·국민·정당이 아니라 구조와 제도를 겨눈다."
)
_UJJJAM_TONE = (
    "[채널 말투]\n"
    "- 경제 용어는 월급·장보기·은행 같은 일상 말로 바꿔 설명하고, 사건은 몰입감 있게 풀어라.\n"
    "- 사실과 해석을 섞지 마라. 해석은 '~로 해석됩니다', 전망은 '~라면 ~할 수 있습니다'로만 말한다. 가격 예측·투자 권유 금지.\n"
    "- 근거 자료에 없는 최신 수치·사건을 아는 척하지 않는다."
)


def default_profiles() -> Dict[str, ChannelProfile]:
    return {
        "dogae": ChannelProfile(
            key="dogae", name="도개", kind="kukbong",
            voice="ko-KR-HyunsuMultilingualNeural", voice_rate="+0%", voice_pitch="+0Hz",
            categories=DOGAE_CATEGORIES, persona=_DOGAE_PERSONA, tone_rules=_DOGAE_TONE,
            bgm_choices=["lovely.mp3", "simple.mp3", "happy.mp3"],
            accent_color="#FFE500", palette_bg="#0E1420",
        ),
        "ujjjam": ChannelProfile(
            key="ujjjam", name="웃짬", kind="world_econ",
            voice="ko-KR-HyunsuMultilingualNeural", voice_rate="+0%", voice_pitch="+0Hz",
            categories=UJJJAM_CATEGORIES, persona=_UJJJAM_PERSONA, tone_rules=_UJJJAM_TONE,
            bgm_choices=["lovely.mp3", "simple.mp3", "happy.mp3"],
            accent_color="#FF6B3D", palette_bg="#0B0F17",
        ),
    }


def load_profiles(config_channels: Optional[list] = None) -> Dict[str, ChannelProfile]:
    """config.json의 채널 목록과 프로필을 연결한다. content_profile == world_econ 이면 웃짬, 아니면 도개."""
    profiles = default_profiles()
    if config_channels is None:
        try:
            cfg = json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8-sig"))
            config_channels = cfg.get("youtube", {}).get("channels", [])
        except Exception:
            config_channels = []
    for ch in config_channels or []:
        key = "ujjjam" if ch.get("content_profile") == "world_econ" else "dogae"
        p = profiles[key]
        p.name = nfc(ch.get("name", p.name))
        p.credentials_file = ch.get("credentials_file", "")
        if ch.get("paused"):
            p.key = key + ":paused"
    return profiles


def active_profiles(config_channels: Optional[list] = None) -> List[ChannelProfile]:
    return [p for p in load_profiles(config_channels).values() if not p.key.endswith(":paused")]
