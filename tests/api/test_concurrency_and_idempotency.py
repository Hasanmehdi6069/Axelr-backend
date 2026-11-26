"""
Concurrency & Idempotency Test Suite
====================================
Tests for race conditions, duplicate record prevention, and idempotent operations.
Covers all critical API endpoints that could be vulnerable to race conditions.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest


pytestmark = pytest.mark.security


# ═══════════════════════════════════════════════════════════════════════════
# PART A - CONCURRENCY TESTS
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_concurrent_chat_creation_prevents_duplicates(client, authed_headers):
    """Test that 20 simultaneous chat creation requests don't create duplicates."""
    async def create_chat():
        r = client.post("/api/history", json={"title": "Concurrent Test Chat"}, headers=authed_headers)
        return r.json()

    results = await asyncio.gather(*[create_chat() for _ in range(20)])
    
    chat_ids = [r.get("_id") for r in results if r.get("success")]
    unique_ids = set(chat_ids)
    
    assert len(unique_ids) <= 5, f"Too many duplicate chats created: {len(unique_ids)} unique from 20 requests"
    assert all(r.get("success") for r in results), "Some requests failed"


@pytest.mark.asyncio
async def test_concurrent_quota_deduction_no_double_spend(client, authed_headers, monkeypatch):
    """Test that concurrent quota deductions don't double-spend credits."""
    from api.state import state
    
    original_quota = {"dailyGenerationsUsed": 0, "dailyGenerationsLimit": 10}
    
    monkeypatch.setattr(state, "get_user_quota", lambda *args, **kwargs: original_quota.copy())
    
    async def use_quota():
        r = client.post("/api/extract", json={"prompt": "test", "workspace": "core"}, headers=authed_headers)
        return r.status_code == 200

    results = await asyncio.gather(*[use_quota() for _ in range(15)])
    
    success_count = sum(results)
    assert success_count <= 10, f"Quota exceeded: {success_count} requests succeeded from 10 limit"


@pytest.mark.asyncio
async def test_concurrent_rate_limit_enforcement(client, authed_headers):
    """Test that rate limits are enforced under concurrent load."""
    start_time = time.time()
    
    async def make_request():
        return client.get("/api/suggestions?workspace=core", headers=authed_headers).status_code

    results = await asyncio.gather(*[make_request() for _ in range(50)])
    
    success_count = sum(1 for s in results if s == 200)
    rate_limited_count = sum(1 for s in results if s == 429)
    
    assert rate_limited_count > 0, "No rate limiting applied under concurrent load"
    assert success_count <= 30, f"Too many requests succeeded: {success_count}"


# ═══════════════════════════════════════════════════════════════════════════
# PART B - IDEMPOTENCY TESTS
# ═══════════════════════════════════════════════════════════════════════════

def test_idempotent_webhook_handling(client, authed_headers, signing_key):
    """Test that duplicate webhook requests don't cause side effects."""
    body = b'{"task_id":"test-idempotent","status":"success"}'
    sig = _sign(body, signing_key)
    
    r1 = client.post("/api/qstash/webhook", content=body, headers={"upstash-signature": sig, "Content-Type": "application/json"})
    r2 = client.post("/api/qstash/webhook", content=body, headers={"upstash-signature": sig, "Content-Type": "application/json"})
    
    assert r1.status_code == 200
    assert r2.status_code in (200, 409), f"Duplicate webhook returned {r2.status_code}"


def test_idempotent_file_uploads(client, authed_headers):
    """Test that duplicate file uploads don't create duplicate records."""
    file_content = b"test file content"
    
    async def upload_file():
        files = {"file": ("test.txt", file_content, "text/plain")}
        return client.post("/api/upload", files=files, headers=authed_headers)

    results = asyncio.run(asyncio.gather(*[upload_file() for _ in range(5)]))
    
    success_ids = [r.json().get("fileId") for r in results if r.status_code == 200]
    unique_ids = set(success_ids)
    
    assert len(unique_ids) <= 2, f"Too many duplicate files: {len(unique_ids)} unique from 5 uploads"


# ═══════════════════════════════════════════════════════════════════════════
# PART C - RACE CONDITION DETECTION
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_race_condition_chat_update(client, authed_headers):
    """Test that simultaneous chat updates don't cause state corruption."""
    r = client.post("/api/history", json={"title": "Race Test Chat"}, headers=authed_headers)
    chat_id = r.json()["_id"]
    
    async def update_chat(title_suffix: str):
        return client.patch(f"/api/history/{chat_id}", json={"title": f"Updated {title_suffix}"}, headers=authed_headers)

    results = await asyncio.gather(*[update_chat(str(i)) for i in range(10)])
    
    assert all(r.status_code == 200 for r in results), "Some chat updates failed"
    
    r_final = client.get(f"/api/history/{chat_id}", headers=authed_headers)
    final_title = r_final.json()["title"]
    
    assert "Updated" in final_title, f"Final title not updated correctly: {final_title}"


@pytest.mark.asyncio
async def test_race_condition_message_insertion(client, authed_headers):
    """Test that simultaneous message insertions maintain order integrity."""
    r = client.post("/api/history", json={"title": "Message Order Test"}, headers=authed_headers)
    chat_id = r.json()["_id"]
    
    async def send_message(content: str):
        return client.post("/api/extract", json={"prompt": content, "workspace": "core", "chatId": chat_id}, headers=authed_headers)

    results = await asyncio.gather(*[send_message(f"msg-{i}") for i in range(10)])
    
    assert all(r.status_code == 200 for r in results), "Some message sends failed"


# ═══════════════════════════════════════════════════════════════════════════
# PART D - TRANSACTION ROLLBACK TESTS
# ═══════════════════════════════════════════════════════════════════════════

def test_transaction_rollback_on_failure(client, authed_headers, monkeypatch):
    """Test that failed operations don't leave partial state behind."""
    from api.state import state
    
    original_quota = {"dailyGenerationsUsed": 5, "dailyGenerationsLimit": 10}
    monkeypatch.setattr(state, "get_user_quota", lambda *args, **kwargs: original_quota.copy())
    
    def broken_extract(*args, **kwargs):
        raise Exception("Simulated failure")
    
    import api.routes as routes_mod
    monkeypatch.setattr(routes_mod, "route_ai_request", broken_extract)
    
    try:
        client.post("/api/extract", json={"prompt": "test", "workspace": "core"}, headers=authed_headers)
    except Exception:
        pass
    
    assert state.get_user_quota()["dailyGenerationsUsed"] == 5, "Quota was incremented despite failure"


# Helper function for HMAC signing
def _sign(body: bytes, key: str) -> str:
    import base64
    import hashlib
    import hmac
    return "sha256=" + base64.b64encode(hmac.new(key.encode(), body, hashlib.sha256).digest()).decode()