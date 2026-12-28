# api/routes_memory.py
"""
AXELR — SQLite Memory & Custom Instructions Endpoints
=====================================================
Dual-layer SQLite FTS5 memory system with:
- Custom instructions CRUD
- Activity memory search
- File section indexing
- Semantic cache lookup
"""

from typing import Any, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from core.sqlite_memory import get_memory_engine, CustomInstruction, ActivityMemory
from .auth import get_current_user

router = APIRouter(tags=["Memory"])


class SaveInstructionsRequest(BaseModel):
    content: str
    priority: int = 100
    category: str = "general"


class SearchMemoryRequest(BaseModel):
    query: str
    limit: int = 3


@router.get("/api/memory/instructions")
async def get_instructions(user: dict = Depends(get_current_user)):
    engine = get_memory_engine()
    user_id = str(user.get("_id", "default"))
    instructions = engine.get_custom_instructions(user_id=user_id)
    return {
        "success": True,
        "instructions": [
            {
                "id": str(i.id),
                "content": i.content,
                "priority": i.priority,
                "category": i.category,
                "created_at": i.created_at.isoformat() if i.created_at else None,
            }
            for i in instructions
        ]
    }


@router.post("/api/memory/instructions")
async def save_instruction(req: SaveInstructionsRequest, user: dict = Depends(get_current_user)):
    engine = get_memory_engine()
    user_id = str(user.get("_id", "default"))
    instruction_id = engine.add_custom_instruction(
        user_id=user_id,
        content=req.content,
        priority=req.priority,
        category=req.category
    )
    return {"success": True, "id": str(instruction_id)}


@router.post("/api/memory/search")
async def search_memory(req: SearchMemoryRequest, user: dict = Depends(get_current_user)):
    engine = get_memory_engine()
    user_id = str(user.get("_id", "default"))
    results = engine.search_activity_memory(
        user_id=user_id,
        query=req.query,
        limit=req.limit
    )
    return {
        "success": True,
        "results": [
            {
                "id": str(r.id),
                "content": r.content,
                "relevance": 1.0,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in results
        ]
    }


@router.post("/api/memory/activity")
async def log_activity(content: str, metadata: dict[str, Any] = None, user: dict = Depends(get_current_user)):
    engine = get_memory_engine()
    user_id = str(user.get("_id", "default"))
    activity_id = engine.add_activity_memory(
        user_id=user_id,
        chat_id="",
        content=content,
        metadata=metadata or {}
    )
    return {"success": True, "id": str(activity_id)}
