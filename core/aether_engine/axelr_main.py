# core/axelr_aether_engine/axelr_main.py
"""axelr_main.py — Aether entry: preflight · models/gate · health · serve-ipc.

Structure preserved from the original (PreflightChecker, health report,
config loading, drain loop, _run/main). Every import is a finalized file in
this set: hardware/VAD/context live in axelr_aether_pipeline (hardware_accel
+ silero_vad merged there), IPC client+server live in axelr_ipc (ipc_server
merged there), locked models live in aether_registry.json.

Honest contract: no mock ASR. A transcript is produced only by an injected
runtime bound to a production-gated locked model. Until repo/revision/files
+sha256+bytes, resident_peak_mb, license and bench pass are pinned, the gate
stays closed and serve-ipc still answers models/gate/health/correct.
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import signal
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .axelr_aether_pipeline import HexAetherFusion, load_registry
from .axelr_ipc import IPCServer, IPCServerConfig
from .axelr_packmanager import PackManager
from .axelr_resource import ColdStartProfiler, GracefulFeatureLadder
from .axelr_ring import RingBufferConfig, ZeroCopyRingBuffer
from .axelr_telemetry import classify
from .axelr_utils import MetricsCollector, get_logger

logger = get_logger(__name__)
REGISTRY_PATH = Path(__file__).parent / "aether_registry.json"
AETHER_TIERS = ("Layer0", "Nano", "Feather", "Spark", "Prime", "Apex", "Master")


# ═══════════════════════════════════════════════════════════════════════
# AetherEngine — orchestrator over the finalized owners only
# ═══════════════════════════════════════════════════════════════════════
class AetherEngine:
    """One ASR resident at a time. Selection: primary language first,
    resident_peak_mb <= 70% available free RAM, Master never default,
    emergency Whisper last. Runtime callable signature:
    runtime(pcm_int16_list, sample_rate, language, model_id) -> str|dict."""

    def __init__(self, runtime: Optional[Callable[..., Any]] = None,
                 language: str = "en", tier: str = "auto",
                 packs_dir: Optional[Path] = None) -> None:
        if tier != "auto" and tier not in AETHER_TIERS:
            raise ValueError("tier must be auto or one of %s" % (AETHER_TIERS,))
        self.runtime = runtime
        self.language = language
        self.tier = tier
        self.fusion = HexAetherFusion()
        self.packs = PackManager(packs_dir=packs_dir) if packs_dir else PackManager()
        self.ladder = GracefulFeatureLadder()
        self.metrics = MetricsCollector()
        self._selected: Optional[str] = None

    def models(self) -> List[Dict[str, Any]]:
        return [{
            "model_id": m.model_id, "name": m.name, "tier": m.tier,
            "lane": m.lane, "role": m.role, "download_mb": m.download_mb,
            "resident_peak_mb": m.resident_peak_mb,
            "primary_languages": list(m.primary_languages),
            "languages": list(m.languages), "status": m.status,
            "production_enabled": m.enabled,
            "gate_reasons": list(m.gate_reasons),
        } for m in load_registry(REGISTRY_PATH)]

    def production_count(self) -> int:
        return sum(1 for m in self.models() if m["production_enabled"])

    def select_model(self, language: Optional[str] = None,
                     tier: Optional[str] = None,
                     allow_master: bool = False,
                     allow_emergency: bool = False) -> Optional[str]:
        tier = tier or self.tier
        self._selected = self.fusion.select_optimal_model(
            language or self.language,
            tier_cap=None if tier == "auto" else tier,
            allow_master=allow_master, allow_emergency=allow_emergency)
        return self._selected

    def health(self) -> Dict[str, Any]:
        profile = classify()
        model_id = self.select_model()
        return {
            "ok": True, "owner": "aether", "version": "2.2.0",
            "device_tier": profile.tier, "free_ram_mb": profile.free_ram_mb,
            "resident_budget_mb": profile.resident_budget_mb,
            "language": self.language, "tier": self.tier,
            "model_id": model_id, "runtime_ready": self.runtime is not None,
            "production_ready": model_id is not None and self.runtime is not None,
            "production_count": self.production_count(),
            "locked_models": len(self.models()),
        }

    async def transcribe_pcm(self, pcm: List[int], sample_rate: int = 16000,
                             language: Optional[str] = None,
                             model_id: Optional[str] = None) -> Dict[str, Any]:
        lang = language or self.language
        selected = model_id or self.select_model(lang)
        if selected is None:
            raise RuntimeError("model_not_production_ready")
        known = {m["model_id"]: m for m in self.models()}
        if selected not in known or not known[selected]["production_enabled"]:
            raise RuntimeError("model_not_production_ready:%s" % selected)
        if self.runtime is None:
            raise RuntimeError("runtime_unavailable:%s" % selected)
        bound = getattr(self.runtime, "model_id", None)
        if bound is not None and bound != selected:
            raise RuntimeError("runtime_model_mismatch:%s!=%s" % (bound, selected))
        result = self.runtime(pcm, sample_rate, lang, selected)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, dict):
            return {"text": str(result.get("text") or ""), "model_id": selected,
                    "language": lang, "confidence": result.get("confidence"),
                    "final": True}
        return {"text": str(result or ""), "model_id": selected,
                "language": lang, "confidence": None, "final": True}

    def ipc_server(self, host: str = "127.0.0.1", port: int = 8765,
                   **kwargs: Any) -> IPCServer:
        return IPCServer(IPCServerConfig(host=host, port=port, **kwargs),
                         runtime=self.runtime, engine=self)


# ═══════════════════════════════════════════════════════════════════════
# PreflightChecker — verify environment before start
# ═══════════════════════════════════════════════════════════════════════
@dataclass
class PreflightResult:
    ok: bool
    checks: List[Dict[str, Any]] = field(default_factory=list)

    def fail(self, name: str, detail: str) -> None:
        self.checks.append({"name": name, "ok": False, "detail": detail})
        self.ok = False

    def pass_(self, name: str, detail: str = "") -> None:
        self.checks.append({"name": name, "ok": True, "detail": detail})

    def summary(self) -> str:
        lines = ["Preflight checks:"]
        for c in self.checks:
            marker = "✓" if c["ok"] else "✗"
            lines.append(f"  {marker} {c['name']}  {c.get('detail', '')}")
        lines.append(f"Result: {'PASS' if self.ok else 'FAIL'}")
        return "\n".join(lines)


class PreflightChecker:
    """Python/deps/device/locked-registry/gate/env. Gate closed is a FAIL
    for dictation, not a silent pass: that is the honest production state
    until pins + resident + license + bench land."""

    REQUIRED_PY = (3, 9)
    REQUIRED_DEPS = ("numpy",)

    def run(self, tier: Optional[str] = None, language: str = "en") -> PreflightResult:
        result = PreflightResult(ok=True)
        self._check_python(result)
        self._check_deps(result)
        self._check_psutil(result)
        self._check_device(result)
        self._check_registry(result, tier, language)
        self._check_env(result)
        return result

    def _check_device(self, r: PreflightResult) -> None:
        profile = classify()
        r.pass_("device_tier",
                f"{profile.tier} free={profile.free_ram_mb}MB "
                f"resident_budget={profile.resident_budget_mb}MB")

    def _check_python(self, r: PreflightResult) -> None:
        if sys.version_info >= self.REQUIRED_PY:
            r.pass_("python_version", f"{sys.version_info.major}.{sys.version_info.minor}")
        else:
            r.fail("python_version", f"needs {self.REQUIRED_PY}, got {sys.version_info[:2]}")

    def _check_deps(self, r: PreflightResult) -> None:
        for dep in self.REQUIRED_DEPS:
            try:
                __import__(dep)
                r.pass_(f"dep_{dep}", "available")
            except ImportError:
                r.fail(f"dep_{dep}", "missing")

    def _check_psutil(self, r: PreflightResult) -> None:
        try:
            import psutil  # noqa: F401
            r.pass_("psutil", "available")
        except ImportError:
            r.pass_("psutil", "missing (sysconf fallback)")

    def _check_registry(self, r: PreflightResult, tier: Optional[str],
                        language: str) -> None:
        try:
            models = load_registry(REGISTRY_PATH)
        except Exception as e:
            r.fail("aether_registry", str(e)[:120])
            return
        if len(models) != 22:
            r.fail("aether_registry", f"expected 22 locked models, got {len(models)}")
            return
        r.pass_("aether_registry", "22 locked models")
        engine = AetherEngine(language=language, tier=tier or "auto")
        selected = engine.select_model()
        if selected:
            r.pass_("production_gate", f"selected={selected}")
        else:
            r.fail("production_gate",
                   "0 production-enabled; pin repo/revision/files+sha256+bytes, "
                   "measure resident_peak_mb, verify license, pass bench")

    def _check_env(self, r: PreflightResult) -> None:
        home = os.environ.get("AXELR_HOME")
        if home:
            path = Path(home)
            try:
                path.mkdir(parents=True, exist_ok=True)
                r.pass_("axelr_home", str(path))
            except Exception as e:
                r.fail("axelr_home", str(e)[:80])
        else:
            r.pass_("axelr_home", "default")


def print_health_report(engine: AetherEngine,
                        cold_start: Optional[ColdStartProfiler] = None) -> None:
    h = engine.health()
    print("\n" + "=" * 60)
    print("AXELR AETHER HEALTH REPORT")
    print("=" * 60)
    print(f"  Device tier:       {h['device_tier']}")
    print(f"  Free RAM:          {h['free_ram_mb']} MB")
    print(f"  Resident budget:   {h['resident_budget_mb']} MB (70% free)")
    print(f"  Locked models:     {h['locked_models']}")
    print(f"  Production models: {h['production_count']}")
    print(f"  Selected model:    {h['model_id']}")
    print(f"  Runtime ready:     {h['runtime_ready']}")
    print(f"  Production ready:  {h['production_ready']}")
    if cold_start:
        for name, samples in cold_start.stats().items():
            if samples:
                print(f"    {name:20s} {samples[-1]:8.1f} ms")
    print("=" * 60 + "\n")


# ═══════════════════════════════════════════════════════════════════════
# Config loading
# ═══════════════════════════════════════════════════════════════════════
def load_config_file(path: Path) -> Dict[str, Any]:
    if not path.exists():
        logger.warning("config_file_missing path=%s", path)
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        logger.exception("config_file_invalid")
        return {}


# ═══════════════════════════════════════════════════════════════════════
# Drain loop — ring -> VAD gate (pipeline owner), no deleted audio module
# ═══════════════════════════════════════════════════════════════════════
async def _drain_loop(ring: ZeroCopyRingBuffer, engine: AetherEngine,
                      stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        frame = ring.read(1600)
        if frame is None or len(frame) == 0:
            await asyncio.sleep(0.01)
            continue
        is_speech, _prob = engine.fusion.process_audio_chunk(frame.tobytes())
        if is_speech:
            engine.metrics.observe("vad_speech_frame", 1.0)


# ═══════════════════════════════════════════════════════════════════════
# Main runner
# ═══════════════════════════════════════════════════════════════════════
async def _run(mode: str, tier: Optional[str], language: str = "en",
               host: str = "127.0.0.1", port: int = 8765,
               dry_run: bool = False) -> None:
    engine = AetherEngine(language=language, tier=tier or "auto")
    if mode == "models":
        print(json.dumps(engine.models(), indent=2))
        return
    if mode == "gate":
        models = engine.models()
        print(json.dumps({
            "production_ready": any(m["production_enabled"] for m in models),
            "production_count": engine.production_count(),
            "locked_models": len(models), "models": models}, indent=2))
        return
    if mode == "health":
        print_health_report(engine)
        return
    if mode == "browser-only":
        print("Browser lane: ONNX/ggml locked models only after registry pin "
              "+ bench pass. No /models/whisper.wasm placeholder is served.")
        print(json.dumps(engine.health(), indent=2))
        return
    if mode in ("serve-ipc", "both"):
        server = engine.ipc_server(host=host, port=port,
                                   auth_token=os.environ.get("AXELR_IPC_TOKEN") or None)
        print_health_report(engine)
        logger.info("serve_ipc_start tier=%s language=%s", engine.tier, language)
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass
        await server.start()
        try:
            await stop_event.wait()
        finally:
            await server.stop()
        return
    # standalone: honest refusal without a gated runtime
    print_health_report(engine)
    if dry_run:
        logger.info("dry_run_complete")
        return
    if engine.select_model() is None or engine.runtime is None:
        logger.error("no_production_runtime: gate closed or runtime not injected")
        raise SystemExit(3)
    ring = ZeroCopyRingBuffer(RingBufferConfig(capacity_samples=16000 * 30,
                                               sample_rate=16000))
    stop_event = asyncio.Event()
    drain = asyncio.create_task(_drain_loop(ring, engine, stop_event))
    try:
        await stop_event.wait()
    finally:
        drain.cancel()
        ring.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Axelr Aether Engine")
    parser.add_argument("--mode",
                        choices=["standalone", "serve-ipc", "both", "browser-only",
                                 "preflight", "models", "gate", "health"],
                        default="serve-ipc")
    parser.add_argument("--tier", choices=list(AETHER_TIERS) + ["auto"], default="auto")
    parser.add_argument("--language", default="en")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--config", type=Path, default=None)
    args = parser.parse_args()
    if args.config:
        for k, v in load_config_file(args.config).items():
            if k.upper().startswith("AXELR_") and isinstance(v, str):
                os.environ[k.upper()] = v
    try:
        if args.mode == "preflight":
            check = PreflightChecker().run(args.tier, args.language)
            print(check.summary())
            sys.exit(0 if check.ok else 1)
        asyncio.run(_run(args.mode, args.tier, args.language,
                         host=args.host, port=args.port, dry_run=args.dry_run))
    except KeyboardInterrupt:
        logger.info("interrupted")


if __name__ == "__main__":
    main()
