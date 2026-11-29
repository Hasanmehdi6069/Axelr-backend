# api/limits.py
"""AXELR — unified tier, rate-limit, and quota enforcement.

Single tier table. Redis-Lua atomic limiter. In-process fallback. FastAPI
middleware reads identity straight from the JWT — never from
``request.state.user`` (populated *after* middleware runs).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from .state import state

logger = logging.getLogger("axelr.limits")


# ═══════════════════════════════════════════════════════════════════════
# Tier table — the ONE table
# ═══════════════════════════════════════════════════════════════════════
@dataclass(frozen=True, slots=True)
class TierLimits:
    rpm: int
    rpd_chat: int
    rpd_data: int
    rpd_design: int
    tpm: int
    upload_bytes: int
    file_count_limit: int
    daily_auto_correction: int
    daily_workflows: int
    whisper_quality: str
    hotswap_engines_count: int
    context_window_max_tokens: int
    remote_providers_support: list[str] | str
    models_description: str
    features: list[str]
    guest: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "rpm": self.rpm,
            "rpd_chat": self.rpd_chat,
            "rpd_data": self.rpd_data,
            "rpd_design": self.rpd_design,
            "tpm": self.tpm,
            "upload_bytes": self.upload_bytes,
            "file_count_limit": self.file_count_limit,
            "daily_auto_correction": self.daily_auto_correction,
            "daily_workflows": self.daily_workflows,
            "whisper_quality": self.whisper_quality,
            "hotswap_engines_count": self.hotswap_engines_count,
            "context_window_max_tokens": self.context_window_max_tokens,
            "remote_providers_support": self.remote_providers_support,
            "models_description": self.models_description,
            "features": self.features,
        }


TIERS: dict[str, TierLimits] = {
    "guest": TierLimits(
        rpm=1,
        rpd_chat=1,
        rpd_data=0,
        rpd_design=0,
        tpm=8_000,
        upload_bytes=0,
        file_count_limit=0,
        daily_auto_correction=0,
        daily_workflows=0,
        whisper_quality="base",
        hotswap_engines_count=4,
        context_window_max_tokens=4096,
        remote_providers_support=["gemini", "groq"],
        models_description="Blitz only (4 models)",
        features=[],
        guest=True,
    ),
    "free": TierLimits(
        rpm=1,
        rpd_chat=12,
        rpd_data=10,
        rpd_design=8,
        tpm=12_000,
        upload_bytes=15 * 1024 * 1024,
        file_count_limit=10,
        daily_auto_correction=5,
        daily_workflows=3,
        whisper_quality="base",
        hotswap_engines_count=4,
        context_window_max_tokens=8192,
        remote_providers_support=["gemini", "groq", "cloudflare"],
        models_description="3+ active AI providers with basic engines",
        features=[],
    ),
    "pro": TierLimits(
        rpm=35,
        rpd_chat=60,
        rpd_data=50,
        rpd_design=40,
        tpm=80_000,
        upload_bytes=30 * 1024 * 1024,
        file_count_limit=20,
        daily_auto_correction=30,
        daily_workflows=15,
        whisper_quality="enhanced",
        hotswap_engines_count=12,
        context_window_max_tokens=32768,
        remote_providers_support="All 9+ active providers",
        models_description="Blitz + Fast (12 total) with enhanced whisper",
        features=["Anti-hallucination Pro", "Touch & Fix"],
    ),
    "business": TierLimits(
        rpm=80,
        rpd_chat=180,
        rpd_data=150,
        rpd_design=120,
        tpm=300_000,
        upload_bytes=60 * 1024 * 1024,
        file_count_limit=50,
        daily_auto_correction=100,
        daily_workflows=50,
        whisper_quality="premium",
        hotswap_engines_count=16,
        context_window_max_tokens=131072,
        remote_providers_support="All 40+ providers",
        models_description="20+ advanced hot-swap engines with premium whisper",
        features=["Anti-hallucination Max", "Touch & Fix", "Generate tests with loop"],
    ),
    "elite": TierLimits(
        rpm=200,
        rpd_chat=500,
        rpd_data=400,
        rpd_design=300,
        tpm=1_000_000,
        upload_bytes=200 * 1024 * 1024,
        file_count_limit=100,
        daily_auto_correction=300,
        daily_workflows=150,
        whisper_quality="sovereign",
        hotswap_engines_count=16,
        context_window_max_tokens=524288,
        remote_providers_support="All 40+ providers",
        models_description="Blitz + Fast + Elite Sovereign (16 total) with sovereign whisper",
        features=["Custom orchestration", "Priority failover", "Extended context"],
    ),
}
