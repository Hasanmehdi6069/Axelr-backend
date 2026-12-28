"""
tests/test_live_hardcore.py: live HTTP integration ONLY.

Split out of test_integration.py, whose module-level skipif also skipped
the in-process Sentinel tests its docstring claimed would run. Those now
live in test_axelr_hardcore.py.

Rules here:
  - opt in with PYTEST_LIVE=1; once opted in, missing token is a FAILURE,
    not a skip (a live run that skips everything is not a pass)
  - 502/503/404 are failures, not accepted outcomes
  - destructive real provisioning needs a second explicit gate
Run: PYTEST_LIVE=1 AXELR_TOKEN=... pytest tests/test_live_hardcore.py -v
"""
from __future__ import annotations

import os
import time

import httpx
import pytest

BASE = os.getenv("AXELR_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
TOKEN = os.getenv("AXELR_TOKEN", "")
LIVE = os.getenv("PYTEST_LIVE") == "1"

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not LIVE, reason="PYTEST_LIVE!=1")]


@pytest.fixture(scope="module", autouse=True)
def _live_preconditions():
    if LIVE and not TOKEN:
        pytest.fail("PYTEST_LIVE=1 but AXELR_TOKEN missing: refusing skip-green")


@pytest.fixture()  # asyncio_mode=auto
async def client():
    async with httpx.AsyncClient(
            base_url=BASE, timeout=60.0,
            headers={"authorization": f"Bearer {TOKEN}"}) as c:
        yield c


async def test_health_must_be_healthy(client):
    r = await client.get("/vultr/health")
    assert r.status_code == 200, f"health {r.status_code}: {r.text[:200]}"
    body = r.json()
    assert body["healthy"] is True and "version" in body


async def test_metrics_endpoint(client):
    r = await client.get("/vultr/metrics")
    assert r.status_code == 200, r.text[:200]
    body = r.json()
    assert "requests_total" in body["metrics"] and "spend" in body


async def test_requires_auth():
    async with httpx.AsyncClient(base_url=BASE, timeout=10.0) as anon:
        r = await anon.post("/vultr/instances", json={"blueprint": "web_node"})
        assert r.status_code == 401
        r = await anon.get("/vultr/metrics")
        assert r.status_code == 401


@pytest.mark.parametrize("path,key", [
    ("/vultr/blueprints", "blueprints"),
    ("/vultr/quotas", "quota"),
    ("/vultr/spend", "summary"),
])
async def test_read_endpoints(client, path, key):
    r = await client.get(path)
    assert r.status_code == 200, f"{path} {r.status_code}: {r.text[:200]}"
    assert key in r.json()


async def test_unique_request_ids(client):
    """Trace correlation only. This is NOT idempotency; retry safety
    still needs a caller Idempotency-Key, which remains unimplemented."""
    payload = {"blueprint": "web_node", "dry_run": True}
    ids = []
    for _ in range(3):
        r = await client.post("/vultr/instances", json=payload)
        assert r.status_code == 201, r.text[:200]
        assert r.headers.get("X-Request-Id") == r.json()["request_id"]
        ids.append(r.json()["request_id"])
    assert len(set(ids)) == 3


async def test_provision_dry_run(client):
    r = await client.post("/vultr/instances",
                          json={"blueprint": "database", "dry_run": True})
    assert r.status_code == 201, r.text[:200]
    body = r.json()
    assert body["success"] and body["dry_run"]
    assert body["instance"]["id"].startswith("dry-")


async def test_unknown_blueprint_rejected(client):
    r = await client.post("/vultr/instances", json={"blueprint": "not_a_blueprint"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] in ("UNKNOWN_BLUEPRINT", "VALIDATION")


async def test_destroy_requires_confirm(client):
    r = await client.delete("/vultr/instances/FAKE-ID")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "CONFIRM_REQUIRED"


@pytest.mark.skipif(os.getenv("RUN_LIVE_VULTR") != "1"
                    or os.getenv("AXELR_ALLOW_DESTRUCTIVE") != "1",
                    reason="needs RUN_LIVE_VULTR=1 and AXELR_ALLOW_DESTRUCTIVE=1")
async def test_live_provision_destroy(client):
    """Real money. Labelled, always cleaned up, cleanup asserted."""
    r = await client.post("/vultr/instances", json={
        "blueprint": "web_node", "dry_run": False,
        "label": "axelr-itest-" + str(int(time.time()))})
    assert r.status_code == 201, r.text[:400]
    iid = r.json()["instance"]["id"]
    try:
        w = await client.post(f"/vultr/instances/{iid}/wait?timeout_s=240")
        assert w.status_code == 200, w.text[:200]
    finally:
        d = await client.delete(f"/vultr/instances/{iid}?confirm=true")
        assert d.status_code == 200, f"CLEANUP FAILED, instance {iid} may bill"


async def test_sentinel_router_mounted(client):
    r = await client.get("/sentinel/health")
    assert r.status_code == 200, \
        f"/sentinel/health {r.status_code}: router not mounted is a failure live"
    assert "healthy" in r.json()


@pytest.mark.skipif(os.getenv("RUN_LIVE_ATLASSIAN") != "1",
                    reason="RUN_LIVE_ATLASSIAN!=1")
async def test_live_propose_actions(client):
    r = await client.post("/sentinel/propose", json={"max_pages": 3, "queue": True})
    assert r.status_code == 200, f"Atlassian path broken: {r.text[:200]}"
    assert "proposals" in r.json()
