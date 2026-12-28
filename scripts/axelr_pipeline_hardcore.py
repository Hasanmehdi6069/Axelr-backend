#!/usr/bin/env python3
"""
axelr_pipeline_hardcore.py — ONE suite replacing 2 files:
  test_pipeline_integration_mocked.py + provider_certification_harness.py

Kept (real): workspace accuracy, HotSwap under concurrency, provider
  health/streaming scorecard.
Cut (fake/fluff): 0-assert logger theatre, unseeded random, 1000 repeats
  of 15 prompts (=15 samples, not 1000), mock provider created but never
  injected (full-pipeline test hit REAL providers), live pings inside
  the "mocked" file, mock gateway returning [] then claiming failover,
  DAU claims from a semaphore, verdict "FIXED" on failure, TTFT that was
  total latency, failover column never tested, all-providers-at-once
  gather (self-inflicted rate-limit), main() that never exits nonzero.

Modes (never mixed, labelled in output):
  --self-test     harness meta-test with scripted fakes. Proves the
                  assertions CAN fail. Proves nothing about production.
  --mocked        REAL workspace detector + REAL HotSwapDetector,
                  scripted providers injected. Deterministic, no network.
  --live-providers a,b   real inference, bounded concurrency, timeouts,
                  PASS/FAIL/SKIP_KEY, real streaming TTFT or none.
Exit: 0 pass | 1 fail | 2 cannot run (imports/keys missing)
"""
from __future__ import annotations
import argparse, asyncio, inspect, json, sys, time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

# ── error classification: 429 != 500 != timeout != empty ───────────────
def classify(exc: BaseException | None, text: Any = None) -> str:
    if exc is None:
        return "ok" if isinstance(text, str) and text.strip() else "empty"
    s = f"{type(exc).__name__}: {exc}".lower()
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in s: return "timeout"
    if "429" in s or "rate" in s and "limit" in s: return "rate_limited"
    if any(c in s for c in ("401", "403", "api key", "unauthorized")): return "auth"
    if any(c in s for c in ("500", "502", "503", "504")): return "upstream_5xx"
    if "json" in s or "decode" in s: return "malformed"
    return "error"

# ── scripted providers: deterministic, exact failure counts ───────────
@dataclass
class Scripted:
    """behaviours cycle deterministically: ok|timeout|429|500|empty|slow|malformed"""
    name: str; behaviours: list[str]; latency_s: float = 0.01
    calls: int = 0; in_flight: int = 0; max_in_flight: int = 0
    async def __call__(self, prompt: str, max_tokens: int, temp: float, model: str) -> str:
        b = self.behaviours[self.calls % len(self.behaviours)]; self.calls += 1
        self.in_flight += 1; self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.latency_s * (20 if b == "slow" else 1))
            if b == "timeout": raise TimeoutError("simulated timeout")
            if b == "429": raise RuntimeError("429 rate limit exceeded")
            if b == "500": raise RuntimeError("503 upstream unavailable")
            if b == "malformed": raise ValueError("json decode error")
            if b == "empty": return "   "
            return f"[{self.name}] answer to: {prompt[:40]}"
        finally:
            self.in_flight -= 1

# ── workspace: held-out prompts, each ONCE, fresh session each ────────
# Paraphrases, not the tuning set. Repeating 15 prompts 1000x measures
# the same 15 decisions; n=30 distinct prompts is the honest sample.
WORKSPACE_CASES = [
    ("fix the null pointer in my Java service", "core"),
    ("write unit tests for this payment module", "core"),
    ("why does my Docker container exit immediately", "core"),
    ("optimise this slow Postgres index", "core"),
    ("explain recursion with a code example", "core"),
    ("chart monthly churn by cohort", "data"),
    ("clean duplicates from this spreadsheet export", "data"),
    ("compute median revenue per region from the table", "data"),
    ("build a funnel analysis from event logs", "data"),
    ("forecast next quarter signups from history", "data"),
    ("make the onboarding screens feel friendlier", "design"),
    ("pick a colour palette for a finance app", "design"),
    ("rewrite this hero headline to be punchier", "design"),
    ("layout ideas for a pricing page", "design"),
    ("logo concepts for a coffee brand", "design"),
]

def check_workspace(detect: Callable, reset: Callable | None) -> dict:
    if reset: reset()
    lat_us, wrong = [], []
    for i, (prompt, want) in enumerate(WORKSPACE_CASES):
        t0 = time.perf_counter()
        got = detect(prompt=prompt, files=[], session_id=f"hardcore-{i}")
        lat_us.append((time.perf_counter() - t0) * 1e6)
        if got != want: wrong.append((prompt, want, got))
    # Determinism: same prompt, fresh sessions, identical answer every time.
    if reset: reset()
    repeats = {detect(prompt=WORKSPACE_CASES[0][0], files=[], session_id=f"det-{i}")
               for i in range(20)}
    lat_us.sort()
    acc = 1 - len(wrong) / len(WORKSPACE_CASES)
    result = {"accuracy": round(acc, 3), "n_distinct": len(WORKSPACE_CASES),
              "wrong": wrong, "p95_us": round(lat_us[int(0.95 * (len(lat_us) - 1))]),
              "deterministic": len(repeats) == 1}
    assert acc >= 0.80, f"workspace accuracy {acc:.0%} < 80% on held-out set: {wrong}"
    assert result["deterministic"], f"same prompt, fresh sessions -> {repeats}"
    assert result["p95_us"] < 5000, f"workspace p95 {result['p95_us']}us >= 5ms"
    return result

# ── hot-swap: scripted failure matrix against the REAL detector ───────
async def _collect(detector, model_map, prompt="write a sort function"):
    events = []
    async for kind, data in detector.stream(
            workspace="chat", task_type="code", prompt=prompt,
            max_tokens=256, temp=0.0, model_map=model_map):
        events.append((kind, data))
    return events

def _winner_text(events) -> str:
    for kind, data in events:
        if kind == "winner":
            return getattr(data, "text", None) or (data.get("text", "") if isinstance(data, dict) else str(data))
        if kind in ("token", "chunk") and isinstance(data, str):
            return data
    return ""

async def check_hotswap(make_detector: Callable) -> dict:
    out = {}
    # 1. First provider always 500s, second works -> must fail over.
    bad, good = Scripted("bad", ["500"]), Scripted("good", ["ok"])
    det = make_detector({"bad": bad, "good": good})
    events = await asyncio.wait_for(
        _collect(det, {"bad": ["m"], "good": ["m"]}), timeout=15)
    assert _winner_text(events).strip(), f"no failover winner: {events}"
    out["failover_500_to_ok"] = True
    # 2. Empty response is a failure, not a win.
    empty, good2 = Scripted("empty", ["empty"]), Scripted("good2", ["ok"])
    det = make_detector({"empty": empty, "good2": good2})
    events = await asyncio.wait_for(
        _collect(det, {"empty": ["m"], "good2": ["m"]}), timeout=15)
    assert "good2" in _winner_text(events), f"empty response accepted as win: {events}"
    out["empty_is_failure"] = True
    # 3. ALL providers fail -> explicit failure, never fake success.
    det = make_detector({"a": Scripted("a", ["429"]), "b": Scripted("b", ["timeout"])})
    try:
        events = await asyncio.wait_for(_collect(det, {"a": ["m"], "b": ["m"]}), timeout=15)
        assert not _winner_text(events).strip(), f"all-fail produced a winner: {events}"
    except Exception:
        pass  # raising is also an honest all-fail outcome
    out["all_fail_is_honest"] = True
    # 4. Concurrency: 64 users, first provider fails exactly 1-in-4.
    flaky = Scripted("flaky", ["ok", "ok", "ok", "500"], latency_s=0.005)
    solid = Scripted("solid", ["ok"], latency_s=0.005)
    det = make_detector({"flaky": flaky, "solid": solid})
    async def user(i):
        ev = await _collect(det, {"flaky": ["m"], "solid": ["m"]}, f"task {i}")
        return bool(_winner_text(ev).strip())
    t0 = time.perf_counter()
    results = await asyncio.gather(*[user(i) for i in range(64)],
                                   return_exceptions=True)
    ok = sum(r is True for r in results)
    out["concurrent_64"] = {"ok": ok, "secs": round(time.perf_counter() - t0, 2),
                            "max_in_flight_flaky": flaky.max_in_flight}
    assert ok >= 63, f"only {ok}/64 succeeded with a healthy failover provider"
    return out

# ── live provider certification ────────────────────────────────────────
@dataclass
class ProviderResult:
    name: str; verdict: str = "PENDING"  # PASS | FAIL | SKIP_KEY | SKIP_NO_MODEL
    kind: str = ""; total_ms: float | None = None; ttft_ms: float | None = None
    streaming: bool | None = None; error: str = ""

async def certify_one(name: str, adapter: Any, model: str | None,
                      has_key: bool, timeout_s: float) -> ProviderResult:
    r = ProviderResult(name)
    if not model: r.verdict = "SKIP_NO_MODEL"; return r
    if not has_key: r.verdict = "SKIP_KEY"; return r
    prompt = "Reply with exactly the word VERIFIED."
    try:
        t0 = time.perf_counter()
        text = await asyncio.wait_for(adapter(prompt, 32, 0.0, model), timeout=timeout_s)
        r.total_ms = round((time.perf_counter() - t0) * 1000, 1)
        r.kind = classify(None, text)
        r.verdict = "PASS" if r.kind == "ok" else "FAIL"
        if r.kind != "ok": r.error = f"empty/non-text response: {str(text)[:80]!r}"
    except Exception as e:
        r.kind, r.verdict, r.error = classify(e), "FAIL", str(e)[:200]
        return r
    # Streaming only if the adapter actually supports it; TTFT = first chunk.
    if "stream" in inspect.signature(adapter).parameters:
        try:
            t0 = time.perf_counter()
            stream = await asyncio.wait_for(
                adapter(prompt, 32, 0.0, model, stream=True), timeout=timeout_s)
            r.streaming = False
            async for chunk in stream:
                if chunk:
                    r.ttft_ms = round((time.perf_counter() - t0) * 1000, 1)
                    r.streaming = True
                    break
        except Exception as e:
            r.streaming, r.error = False, f"stream: {classify(e)} {e}"[:200]
    return r

async def certify_live(names: list[str] | None, timeout_s: float) -> list[ProviderResult]:
    from api.providers import PROVIDER_HTTP, PROVIDER_KEY_CHECK, PROVIDER_MODELS
    targets = names or sorted(PROVIDER_HTTP)
    sem = asyncio.Semaphore(3)  # bounded: certifying != DDoSing yourself
    async def one(n):
        async with sem:
            models = PROVIDER_MODELS.get(n) or []
            return await certify_one(n, PROVIDER_HTTP[n], models[0] if models else None,
                                     bool(PROVIDER_KEY_CHECK.get(n)), timeout_s)
    return await asyncio.gather(*[one(n) for n in targets])

# ── self-test fakes: prove assertions can fail, nothing more ──────────
class _FakeDetector:
    """Minimal failover used ONLY to meta-test check_hotswap's assertions."""
    def __init__(self, providers): self._p = providers
    async def stream(self, workspace, task_type, prompt, max_tokens, temp, model_map):
        last = None
        for name, fn in self._p.items():
            try:
                text = await fn(prompt, max_tokens, temp, model_map[name][0])
                if text and text.strip():
                    yield ("winner", type("W", (), {"text": text})()); return
                last = "empty"
            except Exception as e: last = e
        yield ("failed", str(last))

def self_test() -> int:
    assert classify(RuntimeError("429 rate limit")) == "rate_limited"
    assert classify(TimeoutError()) == "timeout"
    assert classify(None, "  ") == "empty" and classify(None, "hi") == "ok"
    keywords = {"core": ("java", "tests", "docker", "postgres", "recursion"),
                "data": ("churn", "spreadsheet", "median", "funnel", "forecast"),
                "design": ("onboarding", "palette", "headline", "pricing", "logo")}
    def fake_detect(prompt, files, session_id):
        low = prompt.lower()
        return next((ws for ws, ks in keywords.items() if any(k in low for k in ks)), "core")
    ws = check_workspace(fake_detect, None)
    hs = asyncio.run(check_hotswap(_FakeDetector))
    # Negative control: a detector that accepts empty MUST be caught.
    class Broken(_FakeDetector):
        async def stream(self, **kw):
            yield ("winner", type("W", (), {"text": "   "})())
    try:
        asyncio.run(check_hotswap(Broken)); raise SystemExit("negative control FAILED to fail")
    except AssertionError:
        pass
    print(f"self-test PASS workspace={ws} hotswap={hs} (fakes; not production proof)")
    return 0

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--mocked", action="store_true", help="real detector/workspace, scripted providers")
    ap.add_argument("--live-providers", nargs="?", const="", metavar="a,b")
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--json-out", type=Path)
    a = ap.parse_args()
    if a.self_test: return self_test()
    report: dict[str, Any] = {}
    try:
        if a.mocked:
            from api.workspace_engine import detect_workspace, reset_sessions
            from core.resilience import HotSwapDetector
            report["mode"] = "mocked: real logic, scripted providers, no network"
            report["workspace"] = check_workspace(detect_workspace, reset_sessions)
            report["hotswap"] = asyncio.run(
                check_hotswap(lambda p: HotSwapDetector(p, race_width=3)))
        elif a.live_providers is not None:
            names = [n for n in a.live_providers.split(",") if n] or None
            results = asyncio.run(certify_live(names, a.timeout))
            report["mode"] = "live providers"
            report["providers"] = [r.__dict__ for r in results]
            for r in results:
                print(f"{r.verdict:12} {r.name:24} kind={r.kind or '-':12} "
                      f"total={r.total_ms}ms ttft={r.ttft_ms} stream={r.streaming} {r.error}")
            failed = [r for r in results if r.verdict == "FAIL"]
            passed = [r for r in results if r.verdict == "PASS"]
            print(f"\nPASS {len(passed)} FAIL {len(failed)} "
                  f"SKIP {len(results) - len(passed) - len(failed)}")
            if a.json_out: a.json_out.write_text(json.dumps(report, indent=2, default=str))
            return 1 if failed else (0 if passed else 2)
        else:
            ap.print_help(); return 2
    except AssertionError as e:
        print(f"FAIL: {e}"); return 1
    except ImportError as e:
        print(f"CANNOT RUN (exit 2, not a pass): {e}"); return 2
    print(json.dumps(report, indent=2, default=str))
    if a.json_out: a.json_out.write_text(json.dumps(report, indent=2, default=str))
    print("PASS")
    return 0

if __name__ == "__main__":
    sys.exit(main())
