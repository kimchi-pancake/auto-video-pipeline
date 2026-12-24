"""
tts/tts_engine.py
=================
Edge-TTS 또는 OpenAI TTS를 사용한 음성 합성 엔진(config의 tts.provider로 선택).
캐릭터별 보이스, 속도, 피치, 볼륨 설정 지원.
병렬 생성 + 자동 재시도 지원.

2026-09-14: Edge-TTS(무료)의 부자연스러움 때문에 tts.provider="openai"를
추가했습니다 — OPENAI_API_KEY(.env)가 필요합니다. OpenAI TTS API는
pitch/volume 파라미터가 없어서(속도만 조절 가능), rate("+20%" 같은 edge-tts
표기)를 speed(0.25~4.0 배율)로 환산해서 씁니다.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import edge_tts
from dotenv import load_dotenv
from openai import AsyncOpenAI

from utils.logger import get_logger

logger = get_logger(__name__)

# 문장 앞뒤에 남기는 무음. 뒤쪽이 곧 문장 사이 쉼이 된다.
SUPERTONIC_LEAD_SEC, SUPERTONIC_TAIL_SEC = 0.05, 0.28

_ENV_PATH = Path(__file__).parent.parent / ".env"


# ─────────────────────────────────────────────
# 데이터 클래스
# ─────────────────────────────────────────────

@dataclass
class TTSRequest:
    """TTS 생성 요청 단위."""
    request_id: str          # 고유 식별자 (예: "scene_0_dial_0_seg_0")
    speaker: str             # 화자 키
    text: str                # 생성할 텍스트
    output_path: str         # 저장할 MP3 경로
    voice: str = "ko-KR-SunHiNeural"
    rate: str = "+0%"
    pitch: str = "+0Hz"
    volume: str = "+0%"


@dataclass
class TTSResult:
    """TTS 생성 결과."""
    request_id: str
    output_path: str
    duration: float          # 오디오 길이 (초), 실패 시 0.0
    success: bool
    error: Optional[str] = None
    elapsed: float = 0.0     # 생성 소요 시간 (초)
    # 단어(어절)별 타이밍 [(시작초, 끝초, 단어)] — 자막을 말하는 속도에 맞춰
    # 2~3어절씩 끊어 띄우는 데 씁니다. Edge-TTS만 제공하고, OpenAI TTS면 빈 리스트
    # (자막 쪽이 글자 수 비례로 추정).
    words: Optional[List[Tuple[float, float, str]]] = None


def estimate_words(text: str, x, rate: int) -> List[Tuple[float, float, str]]:
    """어절별 (시작, 끝) 추정: 실제로 읽는 글자 수에 비례해 나누되, 쉼표 자리는 소리에서 찾은 쉼에 맞춘다."""
    import numpy as np
    from tts.numerals import spoken_length

    tokens = text.split()
    if not tokens:
        return []
    start, end = SUPERTONIC_LEAD_SEC, max(x.size / rate - SUPERTONIC_TAIL_SEC, SUPERTONIC_LEAD_SEC + 0.1)
    # 10ms 단위 크기로 문장 안의 쉼(0.09초 이상 조용한 구간)을 찾는다
    hop = max(1, rate // 100)
    n = x.size // hop
    level = np.abs(x[: n * hop]).reshape(n, hop).max(axis=1)
    quiet = level < 0.04 * float(np.abs(x).max())
    gaps, i = [], 0
    while i < n:
        j = i
        while j < n and quiet[j]:
            j += 1
        if j - i >= 9 and i / 100 > start + 0.2 and j / 100 < end - 0.2:
            gaps.append((i / 100, j / 100))
        i = max(j, i + 1)

    cum = np.cumsum([0.0] + [spoken_length(t) for t in tokens])
    # (어절 경계 번호, 앞 어절이 끝나는 시각, 뒤 어절이 시작하는 시각)
    marks = [(0, start, start)]
    for k, t in enumerate(tokens[:-1], 1):
        if t[-1] in ",·;:" and gaps:
            k0, _, t0 = marks[-1]
            guess = t0 + (end - t0) * (cum[k] - cum[k0]) / (cum[-1] - cum[k0])
            near = min((g for g in gaps if g[0] > t0), key=lambda g: abs((g[0] + g[1]) / 2 - guess), default=None)
            if near and abs((near[0] + near[1]) / 2 - guess) < 0.6:
                marks.append((k, near[0], near[1]))
    marks.append((len(tokens), end, end))
    out: List[Tuple[float, float, str]] = []
    for (k0, _, t0), (k1, t1, _) in zip(marks, marks[1:]):
        for k in range(k0, k1):
            f = lambda c: t0 + (t1 - t0) * (c - cum[k0]) / (cum[k1] - cum[k0])  # noqa: E731
            out.append((round(float(f(cum[k])), 3), round(float(f(cum[k + 1])), 3), tokens[k]))
    return out


# ─────────────────────────────────────────────
# TTS 엔진
# ─────────────────────────────────────────────

class TTSEngine:
    """
    Edge-TTS 기반 음성 합성 엔진.

    사용 예:
        engine = TTSEngine(config)
        results = engine.generate_all(requests)
    """

    def __init__(self, config: dict, progress_callback: Optional[Callable] = None):
        """
        Args:
            config: config.json 의 "tts" 섹션 딕셔너리
            progress_callback: (completed, total, request_id) → None
        """
        self._cfg = config
        self._voices: Dict[str, dict] = config.get("voices", {})
        self._default_voice = config.get("default_voice", "ko-KR-SunHiNeural")
        self._default_rate = config.get("default_rate", "+0%")
        self._default_pitch = config.get("default_pitch", "+0Hz")
        self._default_volume = config.get("default_volume", "+0%")
        self._retry_count = config.get("retry_count", 3)
        self._retry_delay = config.get("retry_delay", 2)
        self._max_workers = config.get("max_workers", 4)
        self._progress_callback = progress_callback

        self._provider = config.get("provider", "edge")
        self._openai_model = config.get("openai_model", "gpt-4o-mini-tts")
        self._openai_default_voice = config.get("openai_default_voice", "onyx")
        self._openai_client: Optional[AsyncOpenAI] = None
        self._ffmpeg = config.get("ffmpeg_path", "ffmpeg")
        self._supertonic_steps = int(config.get("supertonic_steps", 10))
        if self._provider == "openai":
            load_dotenv(_ENV_PATH)
            api_key = os.environ.get("OPENAI_API_KEY", "").strip()
            if not api_key:
                # 키가 없다고 영상 생성 전체를 멈추면 안 됨(이 파이프라인의 기존
                # 원칙 — AI 이미지도 NVIDIA가 죽으면 Pixabay로 조용히 폴백함) —
                # Edge-TTS(무료, 키 불필요)로 조용히 내려가고 경고만 남깁니다.
                logger.warning(
                    "tts.provider=openai인데 OPENAI_API_KEY(.env)가 없습니다 — "
                    "Edge-TTS로 폴백합니다."
                )
                self._provider = "edge"
            else:
                self._openai_client = AsyncOpenAI(api_key=api_key)

    def build_request(
        self,
        request_id: str,
        speaker: str,
        text: str,
        output_path: str,
    ) -> TTSRequest:
        """화자 설정을 config에서 조회하여 TTSRequest를 생성합니다."""
        voice_cfg = self._voices.get(speaker, {})
        if self._provider == "openai":
            voice = voice_cfg.get("openai_voice", self._openai_default_voice)
        else:  # supertonic도 여기서는 Edge 목소리를 담아 둔다 — 실패하면 이 목소리로 폴백
            voice = voice_cfg.get("voice", self._default_voice)
        return TTSRequest(
            request_id=request_id,
            speaker=speaker,
            text=text,
            output_path=output_path,
            voice=voice,
            rate=voice_cfg.get("rate", self._default_rate),
            pitch=voice_cfg.get("pitch", self._default_pitch),
            volume=voice_cfg.get("volume", self._default_volume),
        )

    def generate_all(self, requests: List[TTSRequest]) -> List[TTSResult]:
        """
        요청 목록을 병렬로 처리하여 결과를 반환합니다.
        순서는 입력 순서대로 보장됩니다.
        """
        if not requests:
            return []

        logger.info("Starting TTS generation: %d requests", len(requests))
        if self._provider == "supertonic":
            try:
                return self._run_supertonic(requests)
            except Exception as e:  # noqa: BLE001 — 한 영상 안에서 목소리가 섞이지 않게 전부 Edge로 다시 만든다
                logger.warning("Supertonic 실패 — 이 영상은 Edge-TTS로 만듭니다: %s", e)
                self._provider = "edge"
        results = asyncio.run(self._run_all(requests))

        success = sum(1 for r in results if r.success)
        logger.info(
            "TTS complete: %d/%d succeeded", success, len(results)
        )
        return results

    @property
    def provider(self) -> str:
        """실제로 쓰인 provider(폴백했으면 "edge")."""
        return self._provider

    def _run_supertonic(self, requests: List[TTSRequest]) -> List[TTSResult]:
        """로컬 ONNX 모델(supertonic-3)로 문장을 차례로 만든다. 어절 타이밍은 모델이 안 줘서 estimate_words로 추정한다."""
        from supertonic import TTS
        from tts.numerals import spell_hard_numbers

        # 스레드를 제한하지 않으면 메모리가 작은 PC에서 오히려 수십 배 느려진다(2026-12-24 실측)
        model = TTS(auto_download=True, intra_op_num_threads=min(4, os.cpu_count() or 4), inter_op_num_threads=1)
        styles: Dict[str, object] = {}
        results: List[TTSResult] = []
        for n, req in enumerate(requests, 1):
            start = time.time()
            vc = self._voices.get(req.speaker, {})
            name = vc.get("supertonic_voice", "M1")
            if name not in styles:
                styles[name] = model.get_voice_style(voice_name=name)
            wav, _ = model.synthesize(spell_hard_numbers(req.text), voice_style=styles[name], total_steps=self._supertonic_steps,
                                      speed=float(vc.get("supertonic_speed", 1.15)), lang="ko")
            x = self._save_trimmed(wav, model.sample_rate, req.output_path)
            duration = x.size / model.sample_rate
            results.append(TTSResult(request_id=req.request_id, output_path=req.output_path, duration=duration, success=True,
                                     elapsed=time.time() - start, words=estimate_words(req.text, x, model.sample_rate)))
            if self._progress_callback:
                try:
                    self._progress_callback(n, len(requests), req.request_id)
                except Exception:
                    pass
        logger.info("Supertonic 완료: %d문장, %.1f초", len(results), sum(r.duration for r in results))
        return results

    def _save_trimmed(self, wav, rate: int, path: str):
        """앞뒤 무음(문장마다 약 0.5초씩)을 줄여 mp3로 저장하고 잘라낸 파형을 돌려준다. 소리가 없으면 예외."""
        import wave
        import numpy as np

        x = np.asarray(wav, dtype=np.float32).ravel()
        peak = float(np.abs(x).max()) if x.size else 0.0
        if peak < 0.01:
            raise RuntimeError("Supertonic이 소리를 만들지 못했습니다.")
        loud = np.flatnonzero(np.abs(x) > 0.02 * peak)
        a = max(0, int(loud[0] - SUPERTONIC_LEAD_SEC * rate))
        b = int(loud[-1] + SUPERTONIC_TAIL_SEC * rate)
        x = x[a:b]
        x = np.pad(x, (0, max(0, (b - a) - x.size)))
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=".wav", dir=str(Path(path).parent))
        os.close(fd)
        try:
            with wave.open(tmp, "wb") as f:
                f.setnchannels(1)
                f.setsampwidth(2)
                f.setframerate(rate)
                f.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
            subprocess.run([self._ffmpeg, "-y", "-loglevel", "error", "-i", tmp, "-c:a", "libmp3lame", "-b:a", "160k", str(path)],
                           check=True, capture_output=True, timeout=60)
        finally:
            os.unlink(tmp)
        return x

    # ─────────────────────────────────────────
    # 비동기 내부 구현
    # ─────────────────────────────────────────

    async def _run_all(self, requests: List[TTSRequest]) -> List[TTSResult]:
        semaphore = asyncio.Semaphore(self._max_workers)
        completed = 0
        total = len(requests)
        results: List[Optional[TTSResult]] = [None] * total

        async def worker(index: int, req: TTSRequest):
            nonlocal completed
            async with semaphore:
                result = await self._generate_with_retry(req)
                results[index] = result
                completed += 1
                if self._progress_callback:
                    try:
                        self._progress_callback(completed, total, req.request_id)
                    except Exception:
                        pass

        tasks = [worker(i, req) for i, req in enumerate(requests)]
        await asyncio.gather(*tasks)
        return results  # type: ignore

    async def _generate_with_retry(self, req: TTSRequest) -> TTSResult:
        """재시도 로직 포함 TTS 생성."""
        Path(req.output_path).parent.mkdir(parents=True, exist_ok=True)

        last_error = ""
        for attempt in range(1, self._retry_count + 1):
            try:
                start = time.time()
                words = await self._generate_once(req)
                elapsed = time.time() - start

                duration = self._get_audio_duration(req.output_path)
                logger.debug(
                    "[TTS] %s → %.2fs (attempt %d)", req.request_id, duration, attempt
                )
                return TTSResult(
                    request_id=req.request_id,
                    output_path=req.output_path,
                    duration=duration,
                    success=True,
                    elapsed=elapsed,
                    words=words or [],
                )
            except Exception as e:
                last_error = str(e)
                logger.warning(
                    "[TTS] %s failed (attempt %d/%d): %s",
                    req.request_id, attempt, self._retry_count, e,
                )
                if attempt < self._retry_count:
                    await asyncio.sleep(self._retry_delay * attempt)

        logger.error("[TTS] %s permanently failed: %s", req.request_id, last_error)
        return TTSResult(
            request_id=req.request_id,
            output_path=req.output_path,
            duration=0.0,
            success=False,
            error=last_error,
        )

    async def _generate_once(self, req: TTSRequest) -> List[Tuple[float, float, str]]:
        """설정된 provider로 한 번 생성하고, 알 수 있으면 단어 타이밍을 반환합니다."""
        if self._provider == "openai":
            await self._generate_once_openai(req)
            return []
        return await self._generate_once_edge(req)

    async def _generate_once_edge(self, req: TTSRequest) -> List[Tuple[float, float, str]]:
        """Edge-TTS로 한 번 생성하면서 WordBoundary(어절별 타이밍)도 받아옵니다.
        edge-tts 7.x는 기본이 SentenceBoundary라 boundary 인자를 명시해야 하고,
        6.x는 인자가 없지만 기본이 WordBoundary입니다."""
        kwargs = dict(text=req.text, voice=req.voice, rate=req.rate, pitch=req.pitch, volume=req.volume)
        try:
            communicate = edge_tts.Communicate(boundary="WordBoundary", **kwargs)
        except TypeError:
            communicate = edge_tts.Communicate(**kwargs)
        words: List[Tuple[float, float, str]] = []
        got_audio = False
        with open(req.output_path, "wb") as f:
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    f.write(chunk["data"])
                    got_audio = True
                elif chunk["type"] == "WordBoundary":
                    st = chunk["offset"] / 1e7
                    words.append((st, st + chunk["duration"] / 1e7, chunk["text"]))
        if not got_audio:
            raise RuntimeError("Edge-TTS가 오디오를 하나도 보내지 않았습니다.")
        return words

    async def _generate_once_openai(self, req: TTSRequest) -> None:
        """OpenAI TTS API로 한 번 생성합니다. pitch/volume은 이 API에 없어서
        무시되고, rate만 speed로 환산해서 반영됩니다."""
        speed = self._rate_to_speed(req.rate)
        async with self._openai_client.audio.speech.with_streaming_response.create(
            model=self._openai_model,
            voice=req.voice,
            input=req.text,
            response_format="mp3",
            speed=speed,
        ) as response:
            await response.stream_to_file(req.output_path)

    @staticmethod
    def _rate_to_speed(rate: str) -> float:
        """edge-tts 스타일 rate 문자열("+20%")을 OpenAI TTS의 speed(0.25~4.0)로
        환산합니다."""
        try:
            pct = float(rate.strip().rstrip("%"))
        except (ValueError, AttributeError):
            pct = 0.0
        return max(0.25, min(4.0, 1.0 + pct / 100.0))

    @staticmethod
    def _get_audio_duration(path: str) -> float:
        """
        MP3 파일의 길이를 반환합니다.
        ffprobe 없이 간단히 파일 크기 기반 추정 (128kbps 기준).
        정확도를 위해 FFmpeg 래퍼에서 덮어쓸 수 있습니다.
        """
        try:
            size_bytes = os.path.getsize(path)
            # 128 kbps = 16000 bytes/sec
            return size_bytes / 16000.0
        except Exception:
            return 3.0  # fallback
