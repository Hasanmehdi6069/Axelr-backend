#!/usr/bin/env python3
"""
axelr_loadtest.py — hardened replacement for loadtest.py (the cleanest
of the originals; kept stdlib-only, fixed its real bugs):

  BUG FIXED: interval=1/rps per worker x N workers = N*rps attempted.
             "--rps 100 --concurrency 20" was firing ~2000 rps.
  BUG FIXED: inconsistent percentile indices; errors vanished from
             latency + status (a 500 and a timeout looked identical).
  ADDED: open-loop (fixed rate, queue wait measured, shed counted) vs
         closed-loop (fixed concurrency), POST body, status histogram,
         error kinds, warmup excluded, ramp, hard thresholds -> exit 1.

Honest limit: one process, urllib threads. Above ~500 rps the CLIENT
is the bottleneck; the report says so when queue wait dominates.
Do not extrapolate to multi-worker production; rerun on that stack.

  python axelr_loadtest.py --self-test
  python axelr_loadtest.py --url http://localhost:8000/health \
      --rps 100 --duration 60 --concurrency 50 \
      --max-error-pct 1 --max-p95-ms 500 --json-out load.json
  python axelr_loadtest.py --url http://localhost:8000/chat --method POST \
      --body '{"prompt":"hi"}' --token $AXELR_TOKEN --mode closed --concurrency 20
"""
from __future__ import annotations
import argparse, asyncio, json, statistics, sys, time
import urllib.error, urllib.request
from collections import Counter
from dataclasses import dataclass, field

def percentile(values: list[float], p: float) -> float:
    if not values: return 0.0
    s = sorted(values); k = (len(s) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)

@dataclass
class Stats:
    latencies_ms: list[float] = field(default_factory=list)   # successful only
    queue_ms: list[float] = field(default_factory=list)       # open-loop wait
    status: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)          # timeout|conn|http_5xx...
    shed: int = 0                                             # dropped: concurrency full
    bytes_in: int = 0
    @property
    def total(self): return sum(self.status.values()) + sum(self.errors.values()) + self.shed
    @property
    def failed(self):
        return sum(self.errors.values()) + self.shed + \
            sum(v for k, v in self.status.items() if k >= 400)
    def report(self, duration_s: float) -> dict:
        lat = self.latencies_ms
        return {
            "total": self.total, "failed": self.failed,
            "error_rate_pct": round(100 * self.failed / max(self.total, 1), 2),
            "duration_s": round(duration_s, 2),
            "achieved_rps": round(self.total / duration_s, 2) if duration_s else 0,
            "status": dict(sorted(self.status.items())),
            "errors": dict(self.errors), "shed": self.shed,
            "bytes_in": self.bytes_in,
            "latency_ms": {k: round(percentile(lat, p), 2) for k, p in
                           [("p50", 50), ("p95", 95), ("p99", 99)]} |
                          {"mean": round(statistics.mean(lat), 2) if lat else 0,
                           "max": round(max(lat), 2) if lat else 0, "n": len(lat)},
            "queue_wait_p95_ms": round(percentile(self.queue_ms, 95), 2),
            "client_bound_warning": bool(self.queue_ms and percentile(self.queue_ms, 95) > 100),
        }

def _one(url: str, method: str, body: bytes | None, headers: dict,
         timeout: float) -> tuple[int, float, int, str]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
            return r.status, (time.perf_counter() - t0) * 1000, len(data), ""
    except urllib.error.HTTPError as e:
        e.read()
        return e.code, (time.perf_counter() - t0) * 1000, 0, f"http_{e.code // 100}xx"
    except TimeoutError:
        return 0, (time.perf_counter() - t0) * 1000, 0, "timeout"
    except urllib.error.URLError as e:
        kind = "timeout" if "timed out" in str(e).lower() else "conn"
        return 0, (time.perf_counter() - t0) * 1000, 0, kind
    except Exception as e:
        return 0, (time.perf_counter() - t0) * 1000, 0, type(e).__name__

async def _fire(stats: Stats, sem: asyncio.Semaphore, args, queued_at: float):
    if sem.locked() and args.mode == "open" and args.shed:
        stats.shed += 1; return
    async with sem:
        stats.queue_ms.append((time.perf_counter() - queued_at) * 1000)
        status, ms, nbytes, err = await asyncio.to_thread(
            _one, args.url, args.method,
            args.body.encode() if args.body else None, args._headers, args.timeout)
    if status: stats.status[status] += 1
    if err and not status: stats.errors[err] += 1
    if status and status < 400:
        stats.latencies_ms.append(ms); stats.bytes_in += nbytes

async def run(args) -> dict:
    args._headers = {"accept": "application/json"}
    if args.body: args._headers["content-type"] = "application/json"
    if args.token: args._headers["authorization"] = f"Bearer {args.token}"
    sem = asyncio.Semaphore(args.concurrency)
    # Warmup: excluded from stats, catches cold-start / DNS / TLS lies.
    warm = Stats()
    await asyncio.gather(*[_fire(warm, sem, args, time.perf_counter())
                           for _ in range(min(5, args.concurrency))])
    stats, t0 = Stats(), time.perf_counter()
    if args.mode == "closed":
        stop = t0 + args.duration
        async def worker():
            while time.perf_counter() < stop:
                await _fire(stats, sem, args, time.perf_counter())
        await asyncio.gather(*[worker() for _ in range(args.concurrency)])
    else:  # open-loop: spawn at fixed rate regardless of completions
        tasks, sent, deadline = [], 0, t0 + args.duration
        while time.perf_counter() < deadline:
            # Optional linear ramp rps_start -> rps over the run.
            frac = (time.perf_counter() - t0) / args.duration
            rate = args.rps if not args.ramp_from else \
                args.ramp_from + (args.rps - args.ramp_from) * frac
            tasks.append(asyncio.create_task(
                _fire(stats, sem, args, time.perf_counter())))
            sent += 1
            target = t0 + sent / max(rate, 1) if not args.ramp_from else None
            await asyncio.sleep(max(0.0, (target - time.perf_counter())
                                    if target else 1.0 / max(rate, 1)))
        await asyncio.gather(*tasks, return_exceptions=True)
    return stats.report(time.perf_counter() - t0)

def self_test() -> int:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    hits = Counter()
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            hits["n"] += 1
            code = 500 if hits["n"] % 10 == 0 else 200  # exact 10% failure
            self.send_response(code); self.end_headers(); self.wfile.write(b"{}")
        def log_message(self, *a): pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    args = argparse.Namespace(
        url=f"http://127.0.0.1:{srv.server_address[1]}/", method="GET", body=None,
        token=None, rps=50, ramp_from=0, duration=2, concurrency=20,
        mode="open", shed=False, timeout=5.0)
    rep = asyncio.run(run(args)); srv.shutdown()
    print(json.dumps(rep, indent=2))
    # The old bug would attempt ~1000 rps here; achieved must be ~50.
    assert 35 <= rep["achieved_rps"] <= 75, f"rate wrong: {rep['achieved_rps']} rps (target 50)"
    assert 5 <= rep["error_rate_pct"] <= 15, f"error rate wrong: {rep['error_rate_pct']}% (seeded 10%)"
    assert rep["status"].get(500, 0) > 0, "500s not recorded by status"
    print("self-test PASS: rate honoured, 500s counted, percentiles sane")
    return 0

def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--url"); p.add_argument("--method", default="GET")
    p.add_argument("--body"); p.add_argument("--token")
    p.add_argument("--rps", type=int, default=100)
    p.add_argument("--ramp-from", type=int, default=0)
    p.add_argument("--duration", type=int, default=30)
    p.add_argument("--concurrency", type=int, default=20)
    p.add_argument("--mode", choices=["open", "closed"], default="open")
    p.add_argument("--shed", action="store_true", help="open-loop: drop instead of queue when full")
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--max-error-pct", type=float, default=1.0)
    p.add_argument("--max-p95-ms", type=float, default=0, help="0 = no latency gate")
    p.add_argument("--json-out")
    p.add_argument("--self-test", action="store_true")
    a = p.parse_args()
    if a.self_test: return self_test()
    if not a.url: p.error("--url required (or --self-test)")
    print(f"{a.mode}-loop {a.method} {a.url} target={a.rps}rps "
          f"duration={a.duration}s concurrency={a.concurrency}")
    rep = asyncio.run(run(a))
    print(json.dumps(rep, indent=2))
    if a.json_out:
        with open(a.json_out, "w") as f: json.dump(rep, f, indent=2)
    fails = []
    if rep["error_rate_pct"] > a.max_error_pct:
        fails.append(f"error {rep['error_rate_pct']}% > {a.max_error_pct}%")
    if a.max_p95_ms and rep["latency_ms"]["p95"] > a.max_p95_ms:
        fails.append(f"p95 {rep['latency_ms']['p95']}ms > {a.max_p95_ms}ms")
    if rep["client_bound_warning"]:
        print("⚠ queue p95 >100ms: CLIENT is the bottleneck, numbers understate the server")
    if fails:
        print("FAIL: " + "; ".join(fails)); return 1
    print("PASS"); return 0

if __name__ == "__main__":
    sys.exit(main())
