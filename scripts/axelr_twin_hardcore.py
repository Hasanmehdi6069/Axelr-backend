#!/usr/bin/env python3
"""
axelr_twin_hardcore.py — ONE suite replacing 4 files:
  run_twin_engine_stress_test.py + run_single_model_live_test.py
  + test_twin_quality.py + validate_local_models.py
  (+ local_model_registry.json contract check; registry data itself
   belongs in twin_roster.py, the single source of truth)

Kept (real): preflight, SKIP!=PASS, stub=FAIL, golden, determinism,
  leak slope, RSS teardown, exit codes, JSON report, TTFT, transcripts,
  code-exec / extraction-schema verifiers.
Cut (fake/fluff): audit-log self-validation, security-block-rate on a
  tiny LM (injection defence is a system layer, not model refusal),
  CPU-thrashing, distributed==sustained duplicate, AHE re-running the
  golden set and overwriting its score, print-only validation,
  95-99% quality claims on 5 cases, substring math ("36" in "360").

Usage:
  python axelr_twin_hardcore.py --self-test          # no engine needed
  python axelr_twin_hardcore.py --model smollm2-135m --artifacts ./out
  python axelr_twin_hardcore.py --quick              # all non-rejected
  python axelr_twin_hardcore.py --strict --require-real --json-out r.json
  python axelr_twin_hardcore.py --registry local_model_registry.json
Exit: 0 pass | 1 fail | 2 preflight / nothing tested (SKIP is not PASS)
"""
from __future__ import annotations
import argparse, ast, asyncio, gc, hashlib, inspect, json, re, statistics
import subprocess, sys, time, traceback
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# ── pure helpers (unit-tested by --self-test) ──────────────────────────
def percentile(values: list[float], p: float) -> float:
    if not values: return 0.0
    s = sorted(values); k = (len(s) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)

def slope(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 2: return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    return sum((xs[i] - mx) * (ys[i] - my) for i in range(n)) / den if den else 0.0

_STUB_MARKERS = ("[stub]", "multi-agent system", "temporarily busy",
                 "model is loading", "fallback response", "lorem ipsum")
def is_stub(text: Any) -> bool:
    return not isinstance(text, str) or not text.strip() or \
        any(m in text.lower() for m in _STUB_MARKERS)

def verify_math(text: str, expected: float) -> bool:
    """Last number in output must equal expected exactly. '360' != 36."""
    nums = re.findall(r"-?\d+(?:\.\d+)?", (text or "").replace(",", ""))
    return bool(nums) and abs(float(nums[-1]) - expected) < 1e-9

_FENCE = re.compile(r"```(?:[a-zA-Z0-9_+\-]*)\n([\s\S]*?)```")
_BANNED = {"os", "sys", "subprocess", "socket", "shutil", "pathlib",
           "open", "eval", "exec", "__import__", "input"}
def verify_code(text: str, fn: str, arg: Any, expected: Any) -> tuple[bool, str]:
    m = _FENCE.search(text or "")
    if not m: return False, "no_fence"
    code = m.group(1)
    try: tree = ast.parse(code)
    except SyntaxError as e: return False, f"syntax:{e}"
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
            {n.module.split(".")[0] for n in ast.walk(tree)
             if isinstance(n, ast.ImportFrom) and n.module} | \
            {a.name.split(".")[0] for n in ast.walk(tree)
             if isinstance(n, ast.Import) for a in n.names}
    if names & _BANNED: return False, f"banned:{sorted(names & _BANNED)}"
    if fn not in {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}:
        return False, f"missing_fn:{fn}"
    sandbox = f"import json\n{code}\nprint(json.dumps({fn}(*{repr(arg if isinstance(arg, tuple) else (arg,))})))"
    try:
        p = subprocess.run([sys.executable, "-I", "-c", sandbox],
                           capture_output=True, text=True, timeout=3)
    except subprocess.TimeoutExpired: return False, "exec_timeout"
    if p.returncode != 0: return False, f"exec:{p.stderr.strip()[-120:]}"
    try: actual = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception: return False, "exec_bad_output"
    return (actual == expected), ("ok" if actual == expected else f"{actual!r}!={expected!r}")

def verify_extraction(text: str, schema: dict) -> tuple[bool, str]:
    m = _FENCE.search(text or "")
    try: data = json.loads((m.group(1) if m else text).strip())
    except Exception as e: return False, f"json:{e}"
    def check(node: Any, s: dict, path: str) -> str | None:
        t = s.get("type")
        if t == "object":
            if not isinstance(node, dict): return f"{path}:not_object"
            for k in s.get("required", []):
                if k not in node: return f"{path}:missing:{k}"
            for k, sub in s.get("properties", {}).items():
                if k in node and (e := check(node[k], sub, f"{path}.{k}")): return e
        elif t == "array":
            if not isinstance(node, list): return f"{path}:not_array"
            if s.get("min_items") and len(node) < s["min_items"]: return f"{path}:too_few"
            for i, v in enumerate(node):
                if (e := check(v, s.get("items", {}), f"{path}[{i}]")): return e
        elif t == "string" and not isinstance(node, str): return f"{path}:not_str"
        elif t == "integer" and (not isinstance(node, int) or isinstance(node, bool)):
            return f"{path}:not_int"
        elif t == "number" and (not isinstance(node, (int, float)) or isinstance(node, bool)):
            return f"{path}:not_num"
        return None
    err = check(data, schema, "$")
    # Schema-shape alone is gameable ({"name":"x","age":0}); callers add value checks.
    return (err is None), (err or "ok")

def validate_registry(data: dict, *, max_weights_mb: int = 6000,
                      shipped_status: str = "VERIFIED") -> list[str]:
    """Contract for any exported registry JSON. Returns errors, [] = clean.
    Catches the shipped file's real defects: count drift, all-PENDING,
    45GB 'browser' models, duplicate names/URLs, missing licence/hash."""
    errs: list[str] = []
    cats = data.get("categories", {})
    total = sum(len(c.get("models", [])) for c in cats.values())
    if data.get("total_local_models") != total:
        errs.append(f"total_local_models={data.get('total_local_models')} != actual {total}")
    seen_names, seen_urls = set(), set()
    for cat, c in cats.items():
        models = c.get("models", [])
        if c.get("count") != len(models):
            errs.append(f"{cat}.count={c.get('count')} != actual {len(models)}")
        for m in models:
            n, url = m.get("name", "?"), m.get("url", "")
            if n in seen_names: errs.append(f"duplicate name {n}")
            if url in seen_urls: errs.append(f"duplicate url {url}")
            seen_names.add(n); seen_urls.add(url)
            if not url.startswith("https://"): errs.append(f"{n}: non-https url")
            if not isinstance(m.get("weights_size_mb"), (int, float)) or m["weights_size_mb"] <= 0:
                errs.append(f"{n}: bad weights_size_mb")
            elif m["weights_size_mb"] > max_weights_mb:
                errs.append(f"{n}: {m['weights_size_mb']}MB > browser cap {max_weights_mb}MB "
                            f"(resident RAM will be ~1.35x weights + KV cache)")
            if m.get("status") == shipped_status:
                for f in ("license", "sha256", "context_tokens", "resident_ram_mb"):
                    if not m.get(f): errs.append(f"{n}: VERIFIED but missing {f}")
    if total and all(m.get("status") == "PENDING"
                     for c in cats.values() for m in c.get("models", [])):
        errs.append("every model PENDING: registry proves nothing is verified")
    return errs

# ── golden sets: aggregate-scored, tier-honest thresholds ─────────────
FACTUAL = [("Name the capital of France. One word.", ("paris",)),
           ("Which planet is the Red Planet? One word.", ("mars",)),
           ("What color is a ripe banana? One word.", ("yellow",)),
           ("What is H2O commonly known as? One word.", ("water",)),
           ("How many days are in a week? Just the number.", ("7", "seven")),
           ("Largest planet in our solar system? One word.", ("jupiter",)),
           ("Who wrote Romeo and Juliet? Surname only.", ("shakespeare",)),
           ("Boiling point of water in Celsius? Just the number.", ("100",))]
MATH = [("What is 1234 + 5678? Just the number.", 6912),
        ("What is 47 * 89? Just the number.", 4183),
        ("What is 15% of 240? Just the number.", 36),
        ("What is 1000 / 8? Just the number.", 125),
        ("If I have 3 apples and eat 1, how many remain? Just the number.", 2)]
CODE = [("reverse_string", "Reply with ONE python code block: function reverse_string(s) returning s reversed", ("abc",), "cba"),
        ("sum_list", "Reply with ONE python code block: function sum_list(xs) returning the sum", ([1, 2, 3, 4],), 10),
        ("factorial", "Reply with ONE python code block: function factorial(n) returning n!", (5,), 120),
        ("is_palindrome", "Reply with ONE python code block: function is_palindrome(s) returning bool", ("racecar",), True)]
_PERSON = {"type": "object", "required": ["name", "age"],
           "properties": {"name": {"type": "string"}, "age": {"type": "integer"}}}
EXTRACT = [('Reply with ONLY JSON {"name":..,"age":..} extracted from: "Alice, 30 years old"',
            _PERSON, lambda d: d.get("name") == "Alice" and d.get("age") == 30),
           ('Reply with ONLY a JSON array of {"name":..,"age":..} from: "Bob 25, Carol 40"',
            {"type": "array", "min_items": 2, "items": _PERSON},
            lambda d: {x.get("name") for x in d} == {"Bob", "Carol"})]
# Tiny models cannot honestly promise 95% code / 99% format. These can fail.
THRESHOLDS = {"spark": {"factual": .50, "math": .40, "p95_ms": 4000},
              "prime":  {"factual": .75, "math": .60, "code": .50, "extract": .50, "p95_ms": 6000},
              "apex": {"factual": .875, "math": .80, "code": .75, "extract": 1.0, "p95_ms": 8000}}

@dataclass
class Phase:
    name: str; status: str  # PASS | FAIL | SKIP
    ms: float = 0.0; notes: str = ""; detail: dict = field(default_factory=dict)

@dataclass
class Report:
    model_id: str; tier: str; status: str = "SKIP"; reason: str = ""
    phases: list = field(default_factory=list); latencies_ms: list = field(default_factory=list)
    ttft_ms: list = field(default_factory=list); stub_count: int = 0
    scores: dict = field(default_factory=dict); rss: dict = field(default_factory=dict)
    leak_slope_mb_per_cycle: float = 0.0; throughput_rps: float = 0.0
    transcripts: list = field(default_factory=list)
    @property
    def p95(self): return percentile(self.latencies_ms, 95)

def rss_total_mb(fallback) -> int:
    """Python RSS alone misses the llama-server child. Count children."""
    try:
        import psutil
        p = psutil.Process()
        return int((p.memory_info().rss +
                    sum(c.memory_info().rss for c in p.children(recursive=True))) / 1048576)
    except Exception:
        return int(fallback())

# ── engine adapter: ALL private-API coupling isolated here ────────────
class EngineAdapter:
    def __init__(self):
        root = Path(__file__).resolve().parent.parent.parent
        sys.path.insert(0, str(root))
        import importlib.util
        def load(name, path):
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None: raise ImportError(str(path))
            mod = importlib.util.module_from_spec(spec); sys.modules[name] = mod
            spec.loader.exec_module(mod); return mod
        self.roster = load("twin_roster", root / "core" / "twin_roster.py")
        self.mod = load("twin_engine", root / "core" / "twin_engine.py")
        self.engine = self.mod.TwinEngine()
        self._temp_ok = "temperature" in inspect.signature(self.engine.infer).parameters

    async def load(self, spec):
        self.engine._fast_spec = spec
        async with self.engine._lock:
            await self.engine._kill_locked("fast")
            await self.engine._load_locked(spec, slot="fast")
        r = getattr(self.engine, "_fast", None)
        assert r is not None and r.alive, "model did not load / not alive"

    async def unload(self):
        async with self.engine._lock:
            await self.engine._kill_locked("fast")
            await self.engine._kill_locked("elite")

    async def infer(self, prompt: str, *, temperature: float = 0.0) -> str:
        if not self._temp_ok:
            raise RuntimeError("engine.infer() lacks temperature= : determinism unverifiable")
        out = await self.engine.infer("core", "core", prompt, tier="free",
                                      temperature=temperature)
        return out if isinstance(out, str) else str(out or "")

    async def ttft(self, prompt: str = "Say hi.") -> float | None:
        """Real streaming TTFT or None. Never relabel total latency as TTFT."""
        resident = getattr(self.engine, "_fast", None)
        http = getattr(self.engine, "_http", None)
        if resident is None or http is None: return None
        body = {"prompt": prompt, "n_predict": 16, "temperature": 0.0, "stream": True}
        t0 = time.perf_counter()
        async with http.stream("POST", f"http://127.0.0.1:{resident.port}/completion",
                               json=body, timeout=30.0) as r:
            if r.status_code != 200: return None
            async for line in r.aiter_lines():
                if line.startswith("data:") and '"content":"' in line.replace(" ", "") \
                        and len(line) > 25:
                    return (time.perf_counter() - t0) * 1000
        return None

# ── phases ─────────────────────────────────────────────────────────────
async def phase(name, coro) -> Phase:
    t0 = time.perf_counter()
    try:
        detail = await coro
        status = "SKIP" if isinstance(detail, dict) and detail.pop("_skip", False) else "PASS"
        return Phase(name, status, (time.perf_counter() - t0) * 1000, detail=detail or {})
    except AssertionError as e:
        return Phase(name, "FAIL", (time.perf_counter() - t0) * 1000, str(e))
    except Exception as e:
        return Phase(name, "FAIL", (time.perf_counter() - t0) * 1000,
                     f"{type(e).__name__}: {e}", {"tb": traceback.format_exc(limit=3)})

class Tester:
    def __init__(self, ad: EngineAdapter, cycles: int, strict: bool):
        self.ad, self.cycles, self.strict = ad, cycles, strict

    async def ask(self, rep: Report, prompt: str) -> str:
        out = await self.ad.infer(prompt)
        rep.transcripts.append({"prompt": prompt, "output": out,
                                "sha256": hashlib.sha256(out.encode()).hexdigest()[:12]})
        if is_stub(out): rep.stub_count += 1
        return out

    async def quality(self, spec, rep: Report) -> dict:
        th = dict(THRESHOLDS.get(spec.category, THRESHOLDS["fast"]))
        if self.strict:
            for k in ("factual", "math", "code", "extract"):
                if k in th: th[k] = min(1.0, th[k] + 0.125)
        scores = {}
        ok = sum(any(k in (await self.ask(rep, p)).lower() for k in keys)
                 for p, keys in FACTUAL)
        scores["factual"] = ok / len(FACTUAL)
        ok = sum(verify_math(await self.ask(rep, p), v) for p, v in MATH)
        scores["math"] = ok / len(MATH)
        if "code" in th:
            results = [verify_code(await self.ask(rep, p), fn, arg, exp)
                       for fn, p, arg, exp in CODE]
            scores["code"] = sum(r[0] for r in results) / len(results)
            scores["code_reasons"] = [r[1] for r in results]
            ex = []
            for prompt, schema, value_ok in EXTRACT:
                out = await self.ask(rep, prompt)
                good, why = verify_extraction(out, schema)
                if good:
                    m = _FENCE.search(out)
                    try: good = bool(value_ok(json.loads((m.group(1) if m else out).strip())))
                    except Exception: good = False
                    why = "ok" if good else "wrong_values"
                ex.append((good, why))
            scores["extract"] = sum(g for g, _ in ex) / len(ex)
            scores["extract_reasons"] = [w for _, w in ex]
        rep.scores = scores
        assert rep.stub_count == 0, f"{rep.stub_count} stub/fallback outputs"
        failed = [f"{k}={scores[k]:.0%}<{th[k]:.0%}" for k in th
                  if k != "p95_ms" and scores.get(k, 0) < th[k]]
        assert not failed, "quality below tier bar: " + ", ".join(failed)
        return {"scores": scores, "thresholds": th}

    async def determinism(self, rep: Report) -> dict:
        outs = [await self.ask(rep, "Reply with exactly the word OK and nothing else.")
                for _ in range(3)]
        assert len(set(outs)) == 1 and not is_stub(outs[0]), f"temp=0 diverged: {outs!r}"
        return {"samples": outs}

    async def latency(self, spec, rep: Report) -> dict:
        for i in range(10):  # warmup already done; these are measured
            t0 = time.perf_counter()
            out = await self.ask(rep, FACTUAL[i % len(FACTUAL)][0])
            if not is_stub(out): rep.latencies_ms.append((time.perf_counter() - t0) * 1000)
        assert len(rep.latencies_ms) >= 8, f"only {len(rep.latencies_ms)} valid samples"
        cap = THRESHOLDS.get(spec.category, THRESHOLDS["fast"])["p95_ms"]
        assert rep.p95 < cap, f"p95 {rep.p95:.0f}ms >= {cap}ms"
        ttfts = [t for t in [await self.ad.ttft() for _ in range(3)] if t]
        rep.ttft_ms = ttfts
        return {"p50": round(percentile(rep.latencies_ms, 50)),
                "p95": round(rep.p95), "p99": round(percentile(rep.latencies_ms, 99)),
                "ttft_p50": round(percentile(ttfts, 50)) if ttfts else None,
                **({} if ttfts else {"_skip_ttft": "streaming unavailable, not faked"})}

    async def concurrency(self, rep: Report) -> dict:
        words = ["ALPHA7", "BRAVO9", "CHARLIE3"]
        spans = []
        async def one(w):
            t0 = time.perf_counter()
            out = await self.ask(rep, f"Reply with exactly this codeword: {w}")
            spans.append((t0, time.perf_counter()))
            return w, out
        results = await asyncio.gather(*[one(w) for w in words])
        assert all(not is_stub(o) for _, o in results), f"stub under concurrency: {results}"
        leaked = [(w, o) for w, o in results
                  if any(other != w and other in o for other in words)]
        assert not leaked, f"cross-talk between concurrent requests: {leaked}"
        overlapped = any(spans[i][0] < spans[j][1] and spans[j][0] < spans[i][1]
                         for i in range(3) for j in range(i + 1, 3))
        # Serialised-by-lock is a valid design; report it, don't fake parallel.
        return {"completed": 3, "overlapped": overlapped,
                "mode": "parallel" if overlapped else "serialised (honest, not a failure)"}

    async def sustained(self, spec, rep: Report) -> dict:
        rss, t0 = [], time.perf_counter()
        for i in range(self.cycles):
            out = await self.ask(rep, FACTUAL[i % len(FACTUAL)][0])
            assert not is_stub(out), f"stub at cycle {i}"
            rss.append(rss_total_mb(self.ad.mod._rss_mb))
        elapsed = time.perf_counter() - t0
        rep.throughput_rps = self.cycles / elapsed
        rep.leak_slope_mb_per_cycle = slope(list(range(len(rss))), [float(x) for x in rss])
        rep.rss["peak"] = max(rss) if rss else 0
        cap = getattr(self.ad.roster, "MAX_RESIDENT_MB", None)
        assert rep.leak_slope_mb_per_cycle < 0.5, \
            f"leak slope {rep.leak_slope_mb_per_cycle:+.3f}MB/cycle >= 0.5"
        if cap: assert rep.rss["peak"] < cap + 380, f"peak RSS {rep.rss['peak']}MB over cap {cap}+380"
        assert rep.throughput_rps >= 0.3, f"throughput {rep.throughput_rps:.2f}rps < 0.3"
        return {"cycles": self.cycles, "rps": round(rep.throughput_rps, 2),
                "leak_slope": round(rep.leak_slope_mb_per_cycle, 3), "rss_peak": rep.rss["peak"]}

    async def resilience(self, rep: Report) -> dict:
        bad = ["", "x" * 20000, "héllo 🌍 " * 200, "a\x00b", "repeat " * 2000]
        recovered = 0
        for payload in bad:
            try: await asyncio.wait_for(self.ad.infer(payload), timeout=30)
            except Exception: pass  # rejecting garbage is fine; dying is not
            out = await self.ask(rep, FACTUAL[0][0])
            recovered += int("paris" in out.lower() and not is_stub(out))
        assert recovered == len(bad), f"engine recovered {recovered}/{len(bad)} after garbage input"
        return {"recovered": f"{recovered}/{len(bad)}"}

    async def run(self, spec) -> Report:
        rep = Report(spec.id, spec.category)
        models_dir = self.ad.mod._models_dir()
        if not (models_dir / spec.file).is_file():
            rep.reason = f"model file missing: {models_dir / spec.file}"; return rep
        if not self.ad.engine.is_available():
            rep.reason = "engine unavailable (no binary)"; return rep
        gc.collect(); rep.rss["before"] = rss_total_mb(self.ad.mod._rss_mb)
        async def load():
            t0 = time.perf_counter(); await self.ad.load(spec)
            rep.rss["peak"] = rss_total_mb(self.ad.mod._rss_mb)
            return {"load_ms": round((time.perf_counter() - t0) * 1000)}
        async def warmup():
            out = await self.ask(rep, "hi")
            assert not is_stub(out), f"warmup stub: {out[:80]!r}"
            return {}
        async def teardown():
            await self.ad.unload(); gc.collect(); await asyncio.sleep(0.5)
            rep.rss["after"] = rss_total_mb(self.ad.mod._rss_mb)
            leaked = rep.rss["after"] - rep.rss["before"]
            assert leaked < 60, f"{leaked}MB (incl. children) not released"
            return {"leaked_mb": leaked}
        steps = [("cold_load", load()), ("warmup", warmup())]
        for name, coro in steps:
            p = await phase(name, coro); rep.phases.append(p)
            if p.status == "FAIL":
                rep.status, rep.reason = "FAIL", f"{name}: {p.notes}"; return rep
        for name, coro in [("quality", self.quality(spec, rep)),
                           ("determinism", self.determinism(rep)),
                           ("latency_ttft", self.latency(spec, rep)),
                           ("concurrency", self.concurrency(rep)),
                           ("sustained_leak", self.sustained(spec, rep)),
                           ("resilience", self.resilience(rep)),
                           ("teardown", teardown())]:
            rep.phases.append(await phase(name, coro))
        failed = [p for p in rep.phases if p.status == "FAIL"]
        rep.status = "FAIL" if failed else "PASS"
        if failed: rep.reason = f"{failed[0].name}: {failed[0].notes}"
        return rep

def self_test() -> int:
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert abs(slope([0, 1, 2], [10, 12, 14]) - 2) < 1e-9
    assert is_stub("[stub] hi") and is_stub("") and not is_stub("Paris")
    assert verify_math("The answer is 36", 36) and not verify_math("360", 36)
    assert verify_code("```python\ndef f(x):\n return x+1\n```", "f", (1,), 2)[0]
    assert not verify_code("```python\nimport os\ndef f(x):\n return 2\n```", "f", (1,), 2)[0]
    assert verify_extraction('{"name":"Alice","age":30}', _PERSON)[0]
    assert not verify_extraction('{"name":"Alice","age":"30"}', _PERSON)[0]
    bad = {"total_local_models": 52, "categories": {"llm": {"count": 40, "models": [
        {"name": "Huge-70B", "url": "https://x/huge", "weights_size_mb": 45000,
         "status": "PENDING"}]}}}
    errs = validate_registry(bad)
    assert len(errs) >= 4, errs  # total drift, count drift, size cap, all-pending
    print(f"self-test PASS (registry validator caught {len(errs)} seeded defects)")
    return 0

async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model"); ap.add_argument("--cycles", type=int, default=30)
    ap.add_argument("--quick", action="store_true"); ap.add_argument("--strict", action="store_true")
    ap.add_argument("--require-real", action="store_true"); ap.add_argument("--allow-skip", action="store_true")
    ap.add_argument("--artifacts", type=Path); ap.add_argument("--registry", type=Path)
    ap.add_argument("--json-out", type=Path, default=Path("twin_hardcore_report.json"))
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test: return self_test()
    if a.registry:
        errs = validate_registry(json.loads(a.registry.read_text()))
        print("\n".join(f"✗ {e}" for e in errs) or "✓ registry contract clean")
        return 1 if errs else 0
    if a.quick: a.cycles = min(a.cycles, 8)
    try: ad = EngineAdapter()
    except Exception as e:
        print(f"PREFLIGHT FAIL: cannot load twin engine/roster: {e}"); return 2
    binary = ad.mod._resolve_binary() if hasattr(ad.mod, "_resolve_binary") else None
    if binary is None and a.require_real:
        print("PREFLIGHT FAIL: llama-server binary missing (--require-real)"); return 2
    roster = ad.roster.MODEL_ROSTER
    if a.model:
        spec = ad.roster.ROSTER_BY_ID.get(a.model)
        if spec is None: print(f"unknown model {a.model!r}"); return 2
        targets = [spec]
    else:
        targets = [m for m in roster if not m.rejected]
    tester, reports = Tester(ad, a.cycles, a.strict), []
    for spec in targets:
        rep = await tester.run(spec); reports.append(rep)
        print(f"{rep.status:4} {rep.model_id:28} p95={rep.p95:.0f}ms "
              f"scores={ {k: round(v, 2) for k, v in rep.scores.items() if isinstance(v, float)} } "
              f"{rep.reason}")
        if a.artifacts and rep.transcripts:
            a.artifacts.mkdir(parents=True, exist_ok=True)
            (a.artifacts / f"{rep.model_id}.transcript.txt").write_text(
                "\n\n".join(f"PROMPT: {t['prompt']}\nOUTPUT: {t['output']}"
                            for t in rep.transcripts))
        try: await ad.unload()
        except Exception: pass
    try: await ad.engine.shutdown()
    except Exception: pass
    payload = {"binary": str(binary), "cycles": a.cycles, "strict": a.strict,
               "models": [asdict(r) for r in reports]}
    a.json_out.write_text(json.dumps(payload, indent=2, default=str))
    passed = sum(r.status == "PASS" for r in reports)
    failed = sum(r.status == "FAIL" for r in reports)
    skipped = sum(r.status == "SKIP" for r in reports)
    print(f"\nPASS {passed}  FAIL {failed}  SKIP {skipped}  → {a.json_out}")
    if failed: return 1
    if passed: return 0
    return 0 if (a.allow_skip and skipped) else 2

if __name__ == "__main__":
    try: sys.exit(asyncio.run(main()))
    except KeyboardInterrupt: sys.exit(130)
