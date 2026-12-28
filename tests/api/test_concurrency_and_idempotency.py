"""
tests/test_concurrency_and_idempotency.py — finalized.

Original was not concurrent: sync TestClient calls inside async defs
run sequentially under asyncio.gather. It also accepted the bug it
claimed to catch (<=5 duplicate chats, <=2 duplicate files), patched
get_user_quota to return a copy so quota could never deduct, used a
signing_key fixture defined only in another file, and invented
/api/upload. Rollback duplicate removed (quota rollback is covered
properly in test_ai_logic).

Law here: real threads + barrier, exact counts, idempotency only
where a key/mechanism exists, webhook replay has no second effect.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

pytestmark = pytest.mark.security


@pytest.fixture
def signing_key(monkeypatch):
    monkeypatch.setenv("UPSTASH_QSTASH_CURRENT_SIGNING_KEY", "test-key-xyz")
    monkeypatch.setenv("ENVIRONMENT", "production")
    return "test-key-xyz"


def _sign(body: bytes, key: str) -> str:
    return "sha256=" + base64.b64encode(
        hmac.new(key.encode(), body, hashlib.sha256).digest()).decode()


def _burst(fn, n):
    """Run fn(i) from n threads released simultaneously."""
    barrier = threading.Barrier(n)

    def run(i):
        barrier.wait(timeout=10)
        return fn(i)

    with ThreadPoolExecutor(max_workers=n) as ex:
        return list(ex.map(run, range(n)))


def test_concurrent_chat_creation_all_succeed_distinct(client, authed_headers):
    """Without an idempotency key, N creates = N chats. Duplicates are
    only a bug when the client asked for idempotency (next test)."""
    results = _burst(lambda i: client.post(
        "/api/history", json={"title": f"Concurrent {i}"}, headers=authed_headers), 20)
    assert all(r.status_code in (200, 201) for r in results), [r.status_code for r in results]
    ids = [r.json().get("_id") or r.json().get("id") for r in results]
    assert all(ids) and len(set(ids)) == 20, f"lost or merged creates: {ids}"


def test_idempotency_key_same_key_same_chat(client, authed_headers):
    headers = {**authed_headers, "Idempotency-Key": "test-key-concurrent-1"}
    results = _burst(lambda i: client.post(
        "/api/history", json={"title": "Idempotent Chat"}, headers=headers), 10)
    ok = [r for r in results if r.status_code in (200, 201)]
    assert ok, [r.status_code for r in results]
    ids = {r.json().get("_id") or r.json().get("id") for r in ok}
    assert len(ids) == 1, f"same Idempotency-Key created {len(ids)} chats: {ids}"


def test_concurrent_quota_reservations_exact():
    """Atomicity at the unit that owns it (enhancer quota), exact count."""
    import asyncio

    import api.enhancer as enh
    from api.state import state

    state.db_available = False
    enh._ENHANCER_MEM_QUOTA.clear()
    user = {"_id": "u_conc", "tier": "free"}

    async def main():
        return await asyncio.gather(
            *[enh._try_reserve_enhancer_quota(user) for _ in range(50)])

    results = asyncio.run(main())
    granted = sum(1 for ok, _ in results if ok)
    key = f"enhancer_quota:{user['_id']}"
    assert enh._ENHANCER_MEM_QUOTA[key][0] == granted, "counter != grants (double-spend or leak)"
    assert granted <= 50
    enh._ENHANCER_MEM_QUOTA.clear()


def test_webhook_replay_no_second_effect(client, signing_key, monkeypatch):
    import api.qstash_webhook as wh

    calls = []
    original = getattr(wh, "handle_task", None)
    if original is not None:
        async def counting(payload):
            calls.append(payload)
            return await original(payload)
        monkeypatch.setattr(wh, "handle_task", counting)

    body = b'{"task_id":"test-idempotent","status":"success"}'
    headers = {"upstash-signature": _sign(body, signing_key),
               "Content-Type": "application/json"}
    r1 = client.post("/api/qstash/webhook", content=body, headers=headers)
    r2 = client.post("/api/qstash/webhook", content=body, headers=headers)
    assert r1.status_code == 200, r1.text[:200]
    assert r2.status_code in (200, 409), r2.status_code
    if original is not None:
        assert len(calls) <= 1, f"replayed webhook executed {len(calls)} times"


def test_concurrent_chat_update_last_writer_wins_clean(client, authed_headers):
    r = client.post("/api/history", json={"title": "Race Chat"}, headers=authed_headers)
    chat_id = r.json().get("_id") or r.json().get("id")
    results = _burst(lambda i: client.patch(
        f"/api/history/{chat_id}", json={"title": f"Updated {i}"},
        headers=authed_headers), 10)
    assert all(x.status_code == 200 for x in results), [x.status_code for x in results]
    final = client.get(f"/api/history/{chat_id}", headers=authed_headers)
    assert final.status_code == 200
    assert final.json()["title"] in {f"Updated {i}" for i in range(10)}, final.json()


def test_concurrent_guest_sessions_unique(client):
    results = _burst(lambda i: client.post("/api/guest/session"), 20)
    assert all(r.status_code in (200, 201) for r in results)
    ids = [r.json()["sessionId"] for r in results]
    assert len(set(ids)) == 20, "guest session id collision under concurrency"
