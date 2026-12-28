# core/axelr_aether_engine/axelr_pipeline.py
"""axelr_pipeline.py — Aether runtime pipeline owner.

This is the file that was missing from the delivered set. It is separate
from axelr_aether_pipeline.py on purpose:

* axelr_aether_pipeline.py owns VAD + context + hardware + locked-model
  selection (HexAetherFusion, load_registry, production gate).
* axelr_pipeline.py owns runtime orchestration: ring/frame intake,
  endpointing, backpressure, degradation hooks, and calling the injected
  runtime through AetherEngine.transcribe_pcm.

No model list is duplicated here. All 22 locked models come from
aether_registry.json through the engine/fusion owners. No Twin model, no
wllama STT, no mock transcript: if the production gate is closed, speech
frames are counted and transcription raises model_not_production_ready.
"""
from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Sequence

from .axelr_ring import WatermarkState, ZeroCopyRingBuffer
from .axelr_utils import MetricsCollector, get_logger

logger = get_logger(__name__)


class BackpressureState(str, Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    CRITICAL = "critical"


@dataclass(frozen=True)
class PipelineConfig:
    """Runtime pipeline settings. Language/tier are selection inputs only;
    the locked registry remains the model owner."""

    language: str = "en"
    tier: str = "auto"
    sample_rate: int = 16000
    frame_samples: int = 1600
    endpoint_silence_frames: int = 5
    max_utterance_samples: int = 16000 * 60
    enable_structured_repair: bool = True
    enable_rerank: bool = False

    def __post_init__(self) -> None:
        if self.sample_rate not in (8000, 16000, 22050, 24000, 44100, 48000):
            raise ValueError("unsupported sample_rate")
        if self.frame_samples <= 0 or self.endpoint_silence_frames <= 0:
            raise ValueError("frame/endpoint sizes must be positive")
        if self.max_utterance_samples < self.frame_samples:
            raise ValueError("max_utterance_samples too small")


class BackpressureController:
    """Maps ring watermark/queue pressure to a drain sleep. Kept tiny and
    deterministic so the audio path never blocks on policy."""

    def __init__(self, low_s: float = 0.010, normal_s: float = 0.002,
                 high_s: float = 0.0) -> None:
        self.low_s = low_s
        self.normal_s = normal_s
        self.high_s = high_s

    def state_for(self, watermark: Any) -> BackpressureState:
        value = str(getattr(watermark, "value", watermark)).lower()
        if value in ("critical", "full"):
            return BackpressureState.CRITICAL
        if value == WatermarkState.HIGH.value:
            return BackpressureState.HIGH
        if value == WatermarkState.LOW.value:
            return BackpressureState.LOW
        return BackpressureState.NORMAL

    def sleep_for(self, watermark: Any) -> float:
        state = self.state_for(watermark)
        if state in (BackpressureState.HIGH, BackpressureState.CRITICAL):
            return self.high_s
        if state == BackpressureState.LOW:
            return self.low_s
        return self.normal_s


@dataclass
class PipelineResult:
    text: str
    model_id: Optional[str]
    language: str
    final: bool = True
    confidence: Optional[float] = None
    samples: int = 0
    endpoint: bool = False


@dataclass
class _Degradation:
    """Resource-monitor hooks. Degradation sheds optional work only; it
    never swaps in an unapproved model or lowers the production gate."""

    degraded: bool = False
    shed_count: int = 0

    def on_high(self) -> None:
        if not self.degraded:
            self.degraded = True
            self.shed_count += 1
            logger.warning("aether_pipeline_degraded")

    def on_low(self) -> None:
        if self.degraded:
            self.degraded = False
            logger.info("aether_pipeline_recovered")

    def state(self) -> Dict[str, Any]:
        return {"degraded": self.degraded, "shed_count": self.shed_count}


class EnginePipeline:
    """Ring/PCM -> VAD endpointing -> gated Aether runtime -> cleanup.

    engine must provide: fusion, models(), select_model(), and
    transcribe_pcm(). That is axelr_main.AetherEngine. A bare fusion object
    is accepted for VAD/gate inspection, but transcription then raises
    runtime_unavailable instead of pretending to decode.
    """

    def __init__(self, engine: Any,
                 config: Optional[PipelineConfig] = None,
                 transcribe_fn: Optional[Callable[..., Any]] = None) -> None:
        self.engine = engine
        self.config = config or PipelineConfig(
            language=getattr(engine, "language", "en"),
            tier=getattr(engine, "tier", "auto"))
        self.transcribe_fn = transcribe_fn
        self.fusion = getattr(engine, "fusion", engine)
        self.metrics = getattr(engine, "metrics", None) or MetricsCollector()
        self.backpressure = BackpressureController()
        self.degradation = _Degradation()
        self._buffer: List[int] = []
        self._silence_frames = 0
        self._in_speech = False
        self._started = False
        self._endpoint_fired = False
        self._lock = asyncio.Lock()

    # -- locked model surface (registry owner, never duplicated) -------
    def models(self) -> List[Dict[str, Any]]:
        if hasattr(self.engine, "models"):
            return self.engine.models()
        return [{
            "model_id": m.model_id, "name": m.name, "tier": m.tier,
            "lane": m.lane, "role": m.role,
            "production_enabled": m.enabled,
            "gate_reasons": list(m.gate_reasons),
        } for m in self.fusion.model_candidates()]

    def model_ids(self) -> List[str]:
        return [m["model_id"] for m in self.models()]

    def gate(self) -> Dict[str, Any]:
        models = self.models()
        return {
            "locked_models": len(models),
            "production_count": sum(1 for m in models if m["production_enabled"]),
            "production_ready": any(m["production_enabled"] for m in models),
            "model_ids": [m["model_id"] for m in models],
            "models": models,
        }

    def selected_model(self, language: Optional[str] = None) -> Optional[str]:
        lang = language or self.config.language
        if hasattr(self.engine, "select_model"):
            return self.engine.select_model(lang, self.config.tier)
        return self.fusion.select_optimal_model(
            lang, tier_cap=None if self.config.tier == "auto" else self.config.tier)

    # -- lifecycle ------------------------------------------------------
    async def start(self) -> None:
        if hasattr(self.fusion, "initialize"):
            await self.fusion.initialize()
        self._started = True
        logger.info("aether_pipeline_start language=%s tier=%s locked=%d production=%d",
                    self.config.language, self.config.tier,
                    self.gate()["locked_models"], self.gate()["production_count"])

    async def stop(self) -> None:
        self._started = False
        self._buffer.clear()
        self._in_speech = False
        self._silence_frames = 0

    def endpoint_fired(self) -> bool:
        fired = self._endpoint_fired
        self._endpoint_fired = False
        return fired

    # -- transcription --------------------------------------------------
    async def transcribe_pcm(self, pcm: Sequence[int],
                             sample_rate: Optional[int] = None,
                             language: Optional[str] = None,
                             model_id: Optional[str] = None) -> PipelineResult:
        lang = language or self.config.language
        samples = [max(-32768, min(32767, int(x))) for x in pcm]
        if self.transcribe_fn is not None:
            selected = model_id or self.selected_model(lang)
            if selected is None:
                raise RuntimeError("model_not_production_ready")
            result = self.transcribe_fn(samples, sample_rate or self.config.sample_rate,
                                        lang, selected)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, dict):
                text = str(result.get("text") or "")
                confidence = result.get("confidence")
            else:
                text, confidence = str(result or ""), None
        elif hasattr(self.engine, "transcribe_pcm"):
            result = await self.engine.transcribe_pcm(
                samples, sample_rate=sample_rate or self.config.sample_rate,
                language=lang, model_id=model_id)
            text = str(result.get("text") or "")
            confidence = result.get("confidence")
            selected = result.get("model_id")
        else:
            raise RuntimeError("runtime_unavailable")
        if self.config.enable_structured_repair and hasattr(self.fusion, "apply_output_pipeline"):
            text = self.fusion.apply_output_pipeline(text)
        return PipelineResult(text=text, model_id=selected, language=lang,
                              confidence=confidence, samples=len(samples),
                              endpoint=True)

    async def process_pcm(self, pcm: Sequence[int],
                          language: Optional[str] = None) -> Optional[PipelineResult]:
        """Feed one PCM frame. Returns a final result only at endpoint."""
        async with self._lock:
            samples = [max(-32768, min(32767, int(x))) for x in pcm]
            frame = b"".join(int(x).to_bytes(2, "little", signed=True) for x in samples)
            is_speech, _prob = self.fusion.process_audio_chunk(frame)
            if is_speech:
                self._in_speech = True
                self._silence_frames = 0
                self._buffer.extend(samples)
                self.metrics.observe("vad_speech_frame", 1.0)
            elif self._in_speech:
                self._buffer.extend(samples)
                self._silence_frames += 1
            else:
                return None
            endpoint = (
                self._silence_frames >= self.config.endpoint_silence_frames
                or len(self._buffer) >= self.config.max_utterance_samples)
            if not endpoint:
                return None
            utterance = self._buffer[:self.config.max_utterance_samples]
            self._buffer.clear()
            self._in_speech = False
            self._silence_frames = 0
            self._endpoint_fired = True
            return await self.transcribe_pcm(utterance, language=language)

    async def process_frame(self, frame: bytes,
                            language: Optional[str] = None) -> Optional[PipelineResult]:
        if len(frame) % 2:
            raise ValueError("int16 frame has odd byte length")
        samples = [int.from_bytes(frame[i:i + 2], "little", signed=True)
                   for i in range(0, len(frame), 2)]
        return await self.process_pcm(samples, language=language)

    async def process_mel(self, mel: Any) -> PipelineResult:
        """Compatibility guard: locked Aether runtimes in this set take PCM.
        Log-mel is not silently converted or mocked."""
        raise RuntimeError("unsupported_payload:log_mel_use_transcribe_pcm")

    async def drain_ring_once(self, ring: ZeroCopyRingBuffer,
                              language: Optional[str] = None) -> Optional[PipelineResult]:
        frame = ring.read(self.config.frame_samples)
        if frame is None or len(frame) == 0:
            await asyncio.sleep(self.backpressure.sleep_for(ring.watermark()))
            return None
        result = await self.process_pcm([int(x) for x in frame], language=language)
        await asyncio.sleep(self.backpressure.sleep_for(ring.watermark()))
        return result

    def health(self) -> Dict[str, Any]:
        gate = self.gate()
        return {
            "ok": True, "started": self._started,
            "language": self.config.language, "tier": self.config.tier,
            "model_id": self.selected_model(),
            "locked_models": gate["locked_models"],
            "production_count": gate["production_count"],
            "production_ready": gate["production_ready"],
            "buffered_samples": len(self._buffer),
            "in_speech": self._in_speech,
            "degradation": self.degradation.state(),
        }


__all__ = ["PipelineConfig", "PipelineResult", "BackpressureState",
           "BackpressureController", "EnginePipeline"]
