from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncGenerator, List, Optional, Tuple

logger = logging.getLogger("axelr.sqlite_memory")

DB_PATH = os.getenv("AXELR_SQLITE_PATH", "axelr_memory.db")
CONNECTION_POOL_SIZE = 5

@dataclass(slots=True)
class CustomInstruction:
    id: str
    user_id: str
    content: str
    compressed: str
    token_count: int
    priority: int = 1
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

@dataclass(slots=True)
class ActivityMemory:
    id: str
    user_id: str
    chat_id: str
    content: str
    factual_summary: str
    keywords: List[str]
    token_count: int
    created_at: float = field(default_factory=time.time)
    expire_at: float = field(default_factory=lambda: time.time() + 86400 * 7)

@dataclass(slots=True)
class FileSection:
    id: str
    user_id: str
    file_id: str
    file_name: str
    section_index: int
    section_title: str
    content: str
    line_start: int
    line_end: int
    token_count: int
    created_at: float = field(default_factory=time.time)

@dataclass(slots=True)
class SemanticCacheEntry:
    id: str
    prompt_hash: str
    context_hash: str
    response: str
    token_count: int
    created_at: float = field(default_factory=time.time)
    access_count: int = 0

class SQLiteMemoryEngine:
    __slots__ = ("_db_path", "_pool", "_lock", "_initialized")

    def __init__(self, db_path: str = DB_PATH) -> None:
        self._db_path = db_path
        self._pool: List[sqlite3.Connection] = []
        self._lock = asyncio.Lock()
        self._initialized = False

    async def initialize(self) -> None:
        if self._initialized:
            return
        await self._run_migrations()
        self._initialized = True
        logger.info("sqlite_memory.initialized path=%s", self._db_path)

    @asynccontextmanager
    async def _get_conn(self) -> AsyncGenerator[sqlite3.Connection, None]:
        async with self._lock:
            if self._pool:
                conn = self._pool.pop()
            else:
                conn = sqlite3.connect(self._db_path, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA cache_size=-20000")
        try:
            yield conn
        finally:
            async with self._lock:
                if len(self._pool) < CONNECTION_POOL_SIZE:
                    self._pool.append(conn)
                else:
                    conn.close()

    async def _run_migrations(self) -> None:
        async with self._get_conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS custom_instructions (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    compressed TEXT NOT NULL,
                    token_count INTEGER NOT NULL DEFAULT 0,
                    priority INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS custom_instructions_fts USING fts5(
                    content, compressed, user_id,
                    content='custom_instructions',
                    tokenize='porter'
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS activity_memory (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    factual_summary TEXT NOT NULL,
                    keywords TEXT NOT NULL,
                    token_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    expire_at REAL NOT NULL,
                    FOREIGN KEY(chat_id) REFERENCES sessions(id) ON DELETE CASCADE
                )
            """)
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS activity_memory_fts USING fts5(
                    factual_summary, keywords, user_id, chat_id,
                    content='activity_memory',
                    tokenize='porter'
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS file_sections (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    section_index INTEGER NOT NULL,
                    section_title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    line_start INTEGER NOT NULL,
                    line_end INTEGER NOT NULL,
                    token_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS file_sections_fts USING fts5(
                    section_title, content, file_name,
                    content='file_sections',
                    tokenize='porter'
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS semantic_cache (
                    id TEXT PRIMARY KEY,
                    prompt_hash TEXT NOT NULL UNIQUE,
                    context_hash TEXT NOT NULL,
                    response TEXT NOT NULL,
                    token_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    access_count INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_custom_instructions_user ON custom_instructions(user_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_memory_user ON activity_memory(user_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_memory_expire ON activity_memory(expire_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_file_sections_file ON file_sections(file_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_semantic_cache_hash ON semantic_cache(prompt_hash)")
            conn.commit()

    async def save_custom_instruction(self, instruction: CustomInstruction) -> str:
        instruction.updated_at = time.time()
        async with self._get_conn() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO custom_instructions
                (id, user_id, content, compressed, token_count, priority, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                instruction.id, instruction.user_id, instruction.content,
                instruction.compressed, instruction.token_count, instruction.priority,
                instruction.created_at, instruction.updated_at
            ))
            conn.execute("DELETE FROM custom_instructions_fts WHERE rowid IN (SELECT rowid FROM custom_instructions WHERE id = ?)", (instruction.id,))
            conn.execute("""
                INSERT INTO custom_instructions_fts (content, compressed, user_id)
                VALUES (?, ?, ?)
            """, (instruction.content, instruction.compressed, instruction.user_id))
            conn.commit()
        return instruction.id

    async def search_custom_instructions(self, user_id: str, query: str, limit: int = 3) -> List[CustomInstruction]:
        results: List[CustomInstruction] = []
        async with self._get_conn() as conn:
            cursor = conn.execute("""
                SELECT ci.* FROM custom_instructions ci
                JOIN custom_instructions_fts fts ON fts.rowid = ci.rowid
                WHERE ci.user_id = ? AND fts MATCH ?
                ORDER BY rank DESC, ci.priority DESC
                LIMIT ?
            """, (user_id, query, limit))
            for row in cursor:
                results.append(CustomInstruction(
                    id=row["id"], user_id=row["user_id"], content=row["content"],
                    compressed=row["compressed"], token_count=row["token_count"],
                    priority=row["priority"], created_at=row["created_at"], updated_at=row["updated_at"]
                ))
        return results

    async def save_activity_memory(self, memory: ActivityMemory) -> str:
        async with self._get_conn() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO activity_memory
                (id, user_id, chat_id, content, factual_summary, keywords, token_count, created_at, expire_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                memory.id, memory.user_id, memory.chat_id, memory.content,
                memory.factual_summary, json.dumps(memory.keywords), memory.token_count,
                memory.created_at, memory.expire_at
            ))
            conn.execute("DELETE FROM activity_memory_fts WHERE rowid IN (SELECT rowid FROM activity_memory WHERE id = ?)", (memory.id,))
            conn.execute("""
                INSERT INTO activity_memory_fts (factual_summary, keywords, user_id, chat_id)
                VALUES (?, ?, ?, ?)
            """, (memory.factual_summary, " ".join(memory.keywords), memory.user_id, memory.chat_id))
            conn.commit()
        return memory.id

    async def search_activity_memory(self, user_id: str, query: str, limit: int = 3) -> List[ActivityMemory]:
        results: List[ActivityMemory] = []
        async with self._get_conn() as conn:
            cursor = conn.execute("""
                SELECT am.* FROM activity_memory am
                JOIN activity_memory_fts fts ON fts.rowid = am.rowid
                WHERE am.user_id = ? AND fts MATCH ? AND am.expire_at > ?
                ORDER BY rank DESC, am.created_at DESC
                LIMIT ?
            """, (user_id, query, time.time(), limit))
            for row in cursor:
                results.append(ActivityMemory(
                    id=row["id"], user_id=row["user_id"], chat_id=row["chat_id"],
                    content=row["content"], factual_summary=row["factual_summary"],
                    keywords=json.loads(row["keywords"]), token_count=row["token_count"],
                    created_at=row["created_at"], expire_at=row["expire_at"]
                ))
        return results

    async def purge_expired_memory(self) -> int:
        async with self._get_conn() as conn:
            cursor = conn.execute("DELETE FROM activity_memory WHERE expire_at < ?", (time.time(),))
            deleted = cursor.rowcount
            conn.commit()
        return deleted

    async def save_file_section(self, section: FileSection) -> str:
        async with self._get_conn() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO file_sections
                (id, user_id, file_id, file_name, section_index, section_title, content, line_start, line_end, token_count, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                section.id, section.user_id, section.file_id, section.file_name,
                section.section_index, section.section_title, section.content,
                section.line_start, section.line_end, section.token_count, section.created_at
            ))
            conn.execute("DELETE FROM file_sections_fts WHERE rowid IN (SELECT rowid FROM file_sections WHERE id = ?)", (section.id,))
            conn.execute("""
                INSERT INTO file_sections_fts (section_title, content, file_name)
                VALUES (?, ?, ?)
            """, (section.section_title, section.content, section.file_name))
            conn.commit()
        return section.id

    async def get_file_toc(self, file_id: str, user_id: str) -> List[dict]:
        results: List[dict] = []
        async with self._get_conn() as conn:
            cursor = conn.execute("""
                SELECT section_index, section_title, line_start, line_end, token_count
                FROM file_sections WHERE file_id = ? AND user_id = ?
                ORDER BY section_index ASC
            """, (file_id, user_id))
            for row in cursor:
                results.append({
                    "section_index": row["section_index"],
                    "section_title": row["section_title"],
                    "line_start": row["line_start"],
                    "line_end": row["line_end"],
                    "token_count": row["token_count"]
                })
        return results

    async def fetch_file_section(self, file_id: str, section_index: int, user_id: str) -> Optional[FileSection]:
        async with self._get_conn() as conn:
            cursor = conn.execute("""
                SELECT * FROM file_sections WHERE file_id = ? AND section_index = ? AND user_id = ?
                LIMIT 1
            """, (file_id, section_index, user_id))
            row = cursor.fetchone()
            if row:
                return FileSection(
                    id=row["id"], user_id=row["user_id"], file_id=row["file_id"],
                    file_name=row["file_name"], section_index=row["section_index"],
                    section_title=row["section_title"], content=row["content"],
                    line_start=row["line_start"], line_end=row["line_end"],
                    token_count=row["token_count"], created_at=row["created_at"]
                )
        return None

    async def get_cached_response(self, prompt_hash: str, context_hash: str) -> Optional[SemanticCacheEntry]:
        async with self._get_conn() as conn:
            cursor = conn.execute("""
                SELECT * FROM semantic_cache WHERE prompt_hash = ? AND context_hash = ?
                LIMIT 1
            """, (prompt_hash, context_hash))
            row = cursor.fetchone()
            if row:
                conn.execute("UPDATE semantic_cache SET access_count = access_count + 1 WHERE id = ?", (row["id"],))
                conn.commit()
                return SemanticCacheEntry(
                    id=row["id"], prompt_hash=row["prompt_hash"], context_hash=row["context_hash"],
                    response=row["response"], token_count=row["token_count"],
                    created_at=row["created_at"], access_count=row["access_count"] + 1
                )
        return None

    async def save_cached_response(self, entry: SemanticCacheEntry) -> str:
        async with self._get_conn() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO semantic_cache
                (id, prompt_hash, context_hash, response, token_count, created_at, access_count)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                entry.id, entry.prompt_hash, entry.context_hash, entry.response,
                entry.token_count, entry.created_at, entry.access_count
            ))
            conn.commit()
        return entry.id

_sqlite_engine: Optional[SQLiteMemoryEngine] = None

async def get_sqlite_memory() -> SQLiteMemoryEngine:
    global _sqlite_engine
    if _sqlite_engine is None:
        _sqlite_engine = SQLiteMemoryEngine()
        await _sqlite_engine.initialize()
    return _sqlite_engine

def get_memory_engine() -> SQLiteMemoryEngine:
    import asyncio
    if _sqlite_engine is None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _sqlite_engine = loop.run_until_complete(SQLiteMemoryEngine().initialize())
        loop.close()
    return _sqlite_engine
