"""
axelr_hardware_accel.py — Hardware Acceleration Layer for Sovereign Engine.

Automatic detection and configuration of GPU acceleration backends:
  • Metal (Apple Silicon)
  • CUDA (NVIDIA)
  • Vulkan (Cross-platform)
  • CPU (fallback with optimized int8 quantization)

Key features:
  • Zero-runtime overhead detection on startup
  • Automatic backend selection based on device profile
  • Memory budget calculation for available VRAM
  • Shared Hugging Face cache detection
  • Graceful degradation chain
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from axelr_utils import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class HardwareBackend:
    name: str
    available: bool
    compute_type: str
    memory_budget_mb: int
    priority: int
    device_id: int = 0


@dataclass(frozen=True, slots=True)
class ModelCandidate:
    name: str
    repo_id: str
    filename: str
    required_memory_mb: int
    supported_backends: List[str]
    quality_rank: int
    speed_rank: int


@dataclass
class HardwareProfile:
    backends: List[HardwareBackend] = field(default_factory=list)
    selected_backend: Optional[HardwareBackend] = None
    available_memory_mb: int = 0
    cpu_cores: int = 0
    is_mobile: bool = False


class HardwareAccelerator:
    """
    Hardware acceleration detection and configuration layer.

    Automatically detects available GPU backends, calculates memory budgets,
    selects optimal inference backend, and provides graceful degradation paths.
    """

    __slots__ = ("_profile", "_cache_dir", "_model_registry")

    def __init__(self) -> None:
        self._profile = HardwareProfile()
        self._cache_dir = Path.home() / ".cache" / "huggingface" / "hub"
        self._model_registry = self._build_model_registry()

    def detect(self) -> HardwareProfile:
        """Run full hardware detection chain and return optimal profile."""
        backends = []

        metal_backend = self._detect_metal()
        if metal_backend.available:
            backends.append(metal_backend)

        cuda_backend = self._detect_cuda()
        if cuda_backend.available:
            backends.append(cuda_backend)

        vulkan_backend = self._detect_vulkan()
        if vulkan_backend.available:
            backends.append(vulkan_backend)

        cpu_backend = self._detect_cpu()
        backends.append(cpu_backend)

        backends.sort(key=lambda b: b.priority, reverse=True)

        self._profile = HardwareProfile(
            backends=backends,
            selected_backend=backends[0] if backends else None,
            available_memory_mb=self._get_total_available_memory(),
            cpu_cores=os.cpu_count() or 2,
        )

        logger.info(f"Hardware detection complete: selected backend={self._profile.selected_backend.name if self._profile.selected_backend else 'none'}")
        return self._profile

    def _detect_metal(self) -> HardwareBackend:
        """Detect Apple Silicon Metal acceleration."""
        try:
            import torch
            if torch.backends.mps.is_available():
                return HardwareBackend(
                    name="metal",
                    available=True,
                    compute_type="float16",
                    memory_budget_mb=int(torch.mps.driver_allocated_memory() / (1024 * 1024)) if torch.mps.is_available() else 8192,
                    priority=100,
                )
        except Exception:
            pass
        return HardwareBackend(name="metal", available=False, compute_type="", memory_budget_mb=0, priority=0)

    def _detect_cuda(self) -> HardwareBackend:
        """Detect NVIDIA CUDA acceleration."""
        try:
            import torch
            if torch.cuda.is_available():
                device_props = torch.cuda.get_device_properties(0)
                return HardwareBackend(
                    name="cuda",
                    available=True,
                    compute_type="float16" if device_props.major >= 7 else "int8",
                    memory_budget_mb=int(device_props.total_memory / (1024 * 1024)),
                    priority=90,
                    device_id=0,
                )
        except Exception:
            pass
        return HardwareBackend(name="cuda", available=False, compute_type="", memory_budget_mb=0, priority=0)

    def _detect_vulkan(self) -> HardwareBackend:
        """Detect Vulkan cross-platform acceleration."""
        try:
            import onnxruntime
            providers = onnxruntime.get_available_providers()
            if "VulkanExecutionProvider" in providers:
                return HardwareBackend(
                    name="vulkan",
                    available=True,
                    compute_type="int8",
                    memory_budget_mb=4096,
                    priority=80,
                )
        except Exception:
            pass
        return HardwareBackend(name="vulkan", available=False, compute_type="", memory_budget_mb=0, priority=0)

    def _detect_cpu(self) -> HardwareBackend:
        """Detect CPU capabilities and set int8 fallback."""
        return HardwareBackend(
            name="cpu",
            available=True,
            compute_type="int8",
            memory_budget_mb=2048,
            priority=10,
        )

    def _get_total_available_memory(self) -> int:
        """Get total available system memory in MB."""
        try:
            import psutil
            return int(psutil.virtual_memory().available / (1024 * 1024))
        except Exception:
            return 4096

    def _build_model_registry(self) -> List[ModelCandidate]:
        """Build registry of supported ASR models with requirements."""
        return [
            ModelCandidate(
                name="parakeet-v3",
                repo_id="nvidia/parakeet-rnnt-0.6b",
                filename="model.onnx",
                required_memory_mb=1200,
                supported_backends=["cuda", "metal", "vulkan"],
                quality_rank=10,
                speed_rank=10,
            ),
            ModelCandidate(
                name="whisper-large-v3-turbo",
                repo_id="openai/whisper-large-v3-turbo",
                filename="model.bin",
                required_memory_mb=800,
                supported_backends=["cuda", "metal", "vulkan", "cpu"],
                quality_rank=9,
                speed_rank=9,
            ),
            ModelCandidate(
                name="qwen3-asr",
                repo_id="Qwen/Qwen3-ASR-0.5B",
                filename="model.safetensors",
                required_memory_mb=600,
                supported_backends=["cuda", "metal", "vulkan", "cpu"],
                quality_rank=8,
                speed_rank=8,
            ),
            ModelCandidate(
                name="sensevoice",
                repo_id="FunAudioLLM/SenseVoiceSmall",
                filename="model.onnx",
                required_memory_mb=300,
                supported_backends=["cuda", "metal", "vulkan", "cpu"],
                quality_rank=7,
                speed_rank=10,
            ),
            ModelCandidate(
                name="whisper-tiny",
                repo_id="openai/whisper-tiny",
                filename="model.bin",
                required_memory_mb=100,
                supported_backends=["cuda", "metal", "vulkan", "cpu"],
                quality_rank=5,
                speed_rank=10,
            ),
        ]

    def find_cached_models(self) -> List[ModelCandidate]:
        """Scan Hugging Face cache for already downloaded models."""
        cached = []
        if not self._cache_dir.exists():
            return cached

        for model in self._model_registry:
            repo_path = self._cache_dir / "models--" + model.repo_id.replace("/", "--")
            if repo_path.exists():
                cached.append(model)
                logger.info(f"Found cached model: {model.name}")

        return cached

    def select_optimal_model(self, quality_mode: str = "balanced") -> ModelCandidate:
        """Select optimal model based on hardware profile and quality mode."""
        cached = self.find_cached_models()
        available = cached if cached else self._model_registry
        backend = self._profile.selected_backend

        if not backend:
            return available[-1]

        capable = [
            m for m in available
            if m.required_memory_mb <= backend.memory_budget_mb
            and backend.name in m.supported_backends
        ]

        if not capable:
            capable = [available[-1]]

        if quality_mode == "max_quality":
            capable.sort(key=lambda m: m.quality_rank, reverse=True)
        elif quality_mode == "max_speed":
            capable.sort(key=lambda m: m.speed_rank, reverse=True)
        else:
            capable.sort(key=lambda m: (m.quality_rank + m.speed_rank) / 2, reverse=True)

        selected = capable[0]
        logger.info(f"Selected optimal model: {selected.name} (quality_rank={selected.quality_rank}, speed_rank={selected.speed_rank})")
        return selected

    def get_inference_config(self) -> Dict:
        """Get inference configuration parameters for selected backend."""
        backend = self._profile.selected_backend
        if not backend:
            return {}

        return {
            "device": backend.name,
            "compute_type": backend.compute_type,
            "cpu_threads": max(2, self._profile.cpu_cores // 2),
            "num_workers": 1,
            "batch_size": 1,
        }
