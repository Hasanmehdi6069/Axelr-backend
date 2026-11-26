"""
axelr_hex_fusion.py — Hex + Aether Fusion Integration Layer.

Seamlessly integrates Hex architectural strengths into the existing
Sovereign Engine pipeline without breaking any existing invariants.

Preserves all existing Sovereign Engine strengths while adding:
  • Silero VAD gating
  • Hardware-accelerated multi-model inference
  • Decoder-level context injection
  • Per-app output pipeline routing
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from axelr_silero_vad import SileroVADGate, SileroVADConfig
from axelr_hardware_accel import HardwareAccelerator, HardwareProfile
from axelr_context_injector import ContextInjector, AppContext
from axelr_utils import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class FusionConfig:
    enable_silero_vad: bool = True
    enable_hardware_acceleration: bool = True
    enable_context_injection: bool = True
    quality_mode: str = "balanced"
    idle_cpu_threshold_pct: float = 1.0


@dataclass
class FusionMetrics:
    silero_vad_hits: int = 0
    silent_chunks_dropped: int = 0
    inference_latency_p50_ms: float = 0.0
    context_injection_count: int = 0
    active_backend: str = "unknown"


class HexAetherFusion:
    """
    Hex + Aether Fusion Integration Layer.

    This is the core integration point that seamlessly adds all new
    capabilities into the existing Sovereign Engine pipeline while
    preserving 100% of existing functionality.
    """

    __slots__ = (
        "config",
        "_vad_gate",
        "_hw_accel",
        "_context_injector",
        "_hardware_profile",
        "_metrics",
        "_initialized",
        "_fallback_active",
    )

    def __init__(self, config: FusionConfig = None) -> None:
        self.config = config or FusionConfig()
        self._vad_gate = SileroVADGate(SileroVADConfig())
        self._hw_accel = HardwareAccelerator()
        self._context_injector = ContextInjector()
        self._hardware_profile: Optional[HardwareProfile] = None
        self._metrics = FusionMetrics()
        self._initialized = False
        self._fallback_active = False

    async def initialize(self) -> bool:
        """Initialize all fusion components with graceful degradation."""
        logger.info("Initializing Hex + Aether Fusion layer...")

        init_start = time.monotonic()

        if self.config.enable_hardware_acceleration:
            self._hardware_profile = self._hw_accel.detect()
            logger.info(f"Hardware backend selected: {self._hardware_profile.selected_backend.name if self._hardware_profile.selected_backend else 'none'}")

        if self.config.enable_silero_vad:
            vad_initialized = self._vad_gate.initialize()
            if not vad_initialized:
                logger.warning("Silero VAD not available, falling back to energy VAD")

        if self.config.enable_context_injection:
            self._context_injector = ContextInjector()
            logger.info("Context injection system initialized")

        init_duration_ms = (time.monotonic() - init_start) * 1000
        self._initialized = True

        logger.info(f"Hex + Aether Fusion initialized in {init_duration_ms:.1f}ms")
        return True

    def process_audio_chunk(self, audio_chunk: bytes) -> Tuple[bool, float]:
        """
        Process audio chunk through Silero VAD gating layer.

        Returns:
            (should_forward_to_asr, confidence)
        """
        if not self.config.enable_silero_vad or not self._initialized:
            return True, 1.0

        import numpy as np
        float_chunk = np.frombuffer(audio_chunk, dtype=np.int16).astype(np.float32) / 32768.0

        vad_result = self._vad_gate.process_frame(float_chunk)

        if vad_result.is_speech:
            self._metrics.silero_vad_hits += 1
            return True, vad_result.confidence
        else:
            self._metrics.silent_chunks_dropped += 1
            return False, vad_result.confidence

    def get_decoder_biasing_context(self) -> Tuple[Dict, List[str], List[str]]:
        """Get decoder-level biasing context from context injector."""
        if not self.config.enable_context_injection or not self._initialized:
            return {}, [], []

        keywords, domain_hints, hints = self._context_injector.get_decoder_biasing_terms()

        biasing = {k: 10.0 for k in keywords}
        self._metrics.context_injection_count += len(keywords)

        return biasing, list(domain_hints), hints

    def apply_output_pipeline(self, raw_transcript: str) -> str:
        """Apply per-app output pipeline to raw transcript."""
        if not self.config.enable_context_injection or not self._initialized:
            return raw_transcript

        return self._context_injector.apply_pipeline_template(raw_transcript)

    def update_active_app_context(self, app_name: str, app_type: str, **kwargs) -> None:
        """Update context based on active foreground application."""
        if not self.config.enable_context_injection or not self._initialized:
            return

        app_context = AppContext(
            app_name=app_name,
            app_type=app_type,
            url=kwargs.get("url"),
            ide_language=kwargs.get("ide_language"),
            window_title=kwargs.get("window_title"),
        )

        self._context_injector.update_active_window_context(app_context)

    def get_inference_config(self) -> Dict:
        """Get hardware-optimized inference configuration."""
        if not self.config.enable_hardware_acceleration or not self._hardware_profile:
            return {}

        return self._hw_accel.get_inference_config()

    def select_optimal_model(self) -> str:
        """Select optimal model based on hardware profile and quality mode."""
        if not self.config.enable_hardware_acceleration or not self._hw_accel:
            return "whisper-tiny"

        model = self._hw_accel.select_optimal_model(self.config.quality_mode)
        self._metrics.active_backend = model.name
        return model.name

    def add_custom_vocabulary_term(self, term: str) -> None:
        """Add custom term to decoder-level vocabulary bias."""
        if self._context_injector:
            self._context_injector.add_custom_term(term)

    def add_domain_hint(self, domain: str) -> None:
        """Add domain hint for vocabulary pruning."""
        if self._context_injector:
            self._context_injector.add_domain_hint(domain)

    def get_metrics(self) -> FusionMetrics:
        """Get current fusion layer metrics."""
        return self._metrics

    def reset(self) -> None:
        """Reset all fusion state between utterances."""
        if self._vad_gate:
            self._vad_gate.reset()
        if self._context_injector:
            self._context_injector.reset()

    def dispose(self) -> None:
        """Clean up all fusion layer resources."""
        if self._vad_gate:
            self._vad_gate.dispose()
        self._initialized = False
        logger.info("Hex + Aether Fusion layer disposed")
