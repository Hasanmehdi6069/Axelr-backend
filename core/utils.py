# core/utils.py
"""
AXELR — Platform & Dictation Utils (master, single file)
==========================================================
Merged: utils/__init__.py + misc_utils.py (generic helpers only)
        + system_utils.py + token_tools.py.
Replaces the core/utils/ package: `from core.utils import mask_key`
keeps working; `core.utils.misc_utils` does not (see MIGRATION).

    §1 Generic helpers   — mask_key, ensure_json_serializable, temp_env,
                           generate_instance_id, validate_config, ChunkedReader
    §2 Dictation text    — TextNormalizer (spoken punctuation, code mode)
    §3 Token biasing     — TokenBiasingConfig/Engine, ContextWindow
    §4 Windows desktop   — ClipboardWindows, SharedMemoryIPC (lazy, Win-only)
    §5 Logging           — setup_logging() explicit; NO import-time effects

Deleted as fluff (were stubs that only logged): NVIDIAInferenceStream,
IsolatedSandbox, FinancialStatePipeline, EdgeCloudOrchestrator, and the
claimed-but-absent Char-CNN. Warmup/prewarm/explainer moved to
orchestration.py, where their lifecycle belongs.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import platform
import re
import sys
import threading
import uuid
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger("axelr.utils")

__all__ = [
    "mask_key", "ensure_json_serializable", "temp_env", "generate_instance_id",
    "validate_config", "ChunkedReader",
    "TextNormalizer", "text_normalizer",
    "TokenBiasingConfig", "ContextWindow", "TokenBiasingEngine", "get_engine",
    "ClipboardWindows", "get_clipboard", "SharedMemoryIPC",
    "setup_logging",
]

# ═══════════════════════════════════════════════════════════════════════════
# §1 — Generic helpers (ex-misc_utils tail + utils/__init__)
# ═══════════════════════════════════════════════════════════════════════════
def mask_key(key: str, reveal_last: int = 4) -> str:
    if not key:
        return "none"
    if reveal_last <= 0 or len(key) <= reveal_last:
        return "*" * len(key)
    return "*" * (len(key) - reveal_last) + key[-reveal_last:]


def ensure_json_serializable(obj: Any, _seen: set[int] | None = None) -> Any:
    if obj is None or isinstance(obj, (str, int, bool)):
        return obj
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (list, tuple, set, frozenset)):
        _seen = _seen or set()
        if id(obj) in _seen:
            return "<circular>"
        _seen.add(id(obj))
        try:
            return [ensure_json_serializable(v, _seen) for v in obj]
        finally:
            _seen.discard(id(obj))
    if isinstance(obj, dict):
        _seen = _seen or set()
        if id(obj) in _seen:
            return "<circular>"
        _seen.add(id(obj))
        try:
            return {str(k): ensure_json_serializable(v, _seen) for k, v in obj.items()}
        finally:
            _seen.discard(id(obj))
    return str(obj)


@contextmanager
def temp_env(**kwargs: str) -> Iterator[None]:
    """Temporarily set env vars. Not thread-safe (os.environ is global)."""
    if not all(isinstance(v, str) for v in kwargs.values()):
        raise TypeError("temp_env values must be str")
    original = {k: os.environ.get(k) for k in kwargs}
    os.environ.update(kwargs)
    try:
        yield
    finally:
        for k, v in original.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def generate_instance_id() -> str:
    return f"axelr-{uuid.uuid4().hex[:12]}"


def validate_config(config: dict, required_keys: list[str]) -> tuple[bool, list[str]]:
    """Missing = absent, None, or empty string. False/0 are valid values."""
    missing = [k for k in required_keys
               if k not in config or config[k] is None or config[k] == ""]
    return not missing, missing


class ChunkedReader:
    """Read exact byte counts from an async byte stream."""

    __slots__ = ("stream", "buffer", "_eof")

    def __init__(self, stream: Any) -> None:
        self.stream = stream
        self.buffer = b""
        self._eof = False

    async def read(self, size: int = -1) -> bytes:
        if size < -1:
            raise ValueError("size must be -1 or >= 0")
        if size == 0:
            return b""
        while not self._eof and (size == -1 or len(self.buffer) < size):
            try:
                chunk = await self.stream.__anext__()
            except StopAsyncIteration:
                self._eof = True
                break
            if not chunk:
                self._eof = True
                break
            self.buffer += bytes(chunk)
        if size == -1:
            result, self.buffer = self.buffer, b""
        else:
            result, self.buffer = self.buffer[:size], self.buffer[size:]
        return result


# ═══════════════════════════════════════════════════════════════════════════
# §2 — Dictation text (ex-system_utils.TextNormalizer, rewritten)
# ═══════════════════════════════════════════════════════════════════════════
class TextNormalizer:
    """Spoken-punctuation normalization for transcribed output.

    Safe commands apply always. Ambiguous single words (at/dot/hash/...)
    apply ONLY in code mode: in prose, "meet at home" must stay prose.
    The old version replaced them everywhere and destroyed newlines.
    """
    SAFE: dict[str, str] = {
        "exclamation mark": "!", "question mark": "?",
        "new paragraph": "\n\n", "new line": "\n", "newline": "\n",
        "period": ".", "comma": ",", "colon": ":", "semicolon": ";",
    }
    CODE_ONLY: dict[str, str] = {
        "left paren": "(", "right paren": ")", "left bracket": "[",
        "right bracket": "]", "left brace": "{", "right brace": "}",
        "single quote": "'", "forward slash": "/", "less than": "<",
        "greater than": ">", "backslash": "\\", "underline": "_",
        "underscore": "_", "ampersand": "&", "asterisk": "*",
        "equals": "=", "plus": "+", "minus": "-", "multiply": "*",
        "divide": "/", "quote": '"', "pipe": "|", "hyphen": "-",
        "dash": "-", "dot": ".", "at": "@", "hash": "#",
        "dollar": "$", "percent": "%", "space": " ",
    }
    # Back-compat aliases
    REPLACEMENTS = {**SAFE, **CODE_ONLY}
    CODE_EXPANSIONS = CODE_ONLY

    _pattern_cache: dict[tuple, re.Pattern[str]] = {}

    @classmethod
    def _pattern(cls, mapping: dict[str, str]) -> re.Pattern[str]:
        key = tuple(sorted(mapping.items()))
        rx = cls._pattern_cache.get(key)
        if rx is None:
            if len(cls._pattern_cache) > 8:
                cls._pattern_cache.clear()
            phrases = sorted(mapping, key=len, reverse=True)  # longest first
            rx = re.compile(r"\b(" + "|".join(re.escape(p) for p in phrases) + r")\b", re.I)
            cls._pattern_cache[key] = rx
        return rx

    def normalize(self, text: str, is_code: bool = False) -> str:
        if not text:
            return ""
        mapping = {**type(self).SAFE, **type(self).CODE_ONLY} if is_code else dict(type(self).SAFE)
        if not mapping:
            return text.strip()
        rx = self._pattern(mapping)
        out = rx.sub(lambda m: mapping[m.group(1).lower()], text)
        out = re.sub(r"[ \t]+([.,!?;:])", r"\1", out)   # no space before punct
        out = re.sub(r"[ \t]{2,}", " ", out)             # collapse, keep \n
        out = re.sub(r"[ \t]+\n", "\n", out)
        out = re.sub(r"\n[ \t]+", "\n", out)
        if is_code:
            if "@" in out:
                out = re.sub(r"\s*([@.])\s*", r"\1", out)
            out = re.sub(r"\s+([)\]}])", r"\1", out)
            out = re.sub(r"([(\[{])\s+", r"\1", out)
            out = re.sub(r"(\w)\s+\(", r"\1(", out)
        return out.strip() if "\n" not in out else out.strip("\n").strip()

    def normalize_code(self, text: str) -> str:
        return self.normalize(text, is_code=True)


text_normalizer = TextNormalizer()

# ═══════════════════════════════════════════════════════════════════════════
# §3 — Token biasing (ex-token_tools, fake adapters deleted)
# ═══════════════════════════════════════════════════════════════════════════
_DEFAULT_BIASING_CONFIG: dict[str, Any] = {
    "programming": {
        "keywords": ["function", "class", "return", "async", "await",
                     "import", "export", "const", "let", "var"],
        "boost": 2.5,
    },
    "domain_specific": {
        "medical": ["diagnosis", "treatment", "patient", "symptom"],
        "legal": ["contract", "agreement", "plaintiff", "defendant"],
        "financial": ["transaction", "payment", "invoice", "ledger"],
        "scientific": ["hypothesis", "experiment", "analysis"],
    },
    "contextual_window_size": 100,
    "confidence_threshold": 0.75,
}


class TokenBiasingConfig:
    __slots__ = ("programming_keywords", "programming_boost", "domain_keywords",
                 "contextual_window_size", "confidence_threshold", "adapters")

    def __init__(self, raw_config: dict[str, Any]) -> None:
        raw = raw_config if isinstance(raw_config, dict) else {}
        prog = raw.get("programming") if isinstance(raw.get("programming"), dict) else {}
        self.programming_keywords = [str(k) for k in prog.get("keywords", [])]
        try:
            self.programming_boost = float(prog.get("boost", 2.5))
        except (TypeError, ValueError):
            self.programming_boost = 2.5
        domain = raw.get("domain_specific") if isinstance(raw.get("domain_specific"), dict) else {}
        self.domain_keywords = {
            str(d): [str(k) for k in v]
            for d, v in domain.items() if isinstance(v, (list, tuple))
        }
        try:
            self.contextual_window_size = max(1, int(raw.get("contextual_window_size", 100)))
        except (TypeError, ValueError):
            self.contextual_window_size = 100
        try:
            self.confidence_threshold = min(1.0, max(0.0, float(raw.get("confidence_threshold", 0.75))))
        except (TypeError, ValueError):
            self.confidence_threshold = 0.75
        # Preserved for config compatibility; adapter stubs were deleted,
        # so this is stored and reported, never executed.
        self.adapters = raw.get("adapters") if isinstance(raw.get("adapters"), dict) else {}
        if self.adapters:
            logger.warning("token_biasing_adapters_ignored: adapter stubs were removed")

    @classmethod
    def load(cls, path: Path | str | None = None) -> "TokenBiasingConfig":
        candidates: list[Path] = []
        if path is not None:
            candidates.append(Path(path))
        if os.getenv("TOKEN_BIASING_MAP"):
            candidates.append(Path(os.environ["TOKEN_BIASING_MAP"]))
        candidates.append(Path(__file__).parent / "axelr-sovereign.engine" / "config" / "token_biasing_maps.json")
        candidates.append(Path(__file__).parent / "token_biasing_maps.json")
        for p in candidates:
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                logger.info("token_biasing_loaded path=%s", p)
                return cls(raw)
            except (OSError, json.JSONDecodeError):
                continue
        logger.warning("token_biasing_using_embedded_default")
        return cls(copy.deepcopy(_DEFAULT_BIASING_CONFIG))


class ContextWindow:
    __slots__ = ("size", "_tokens")

    def __init__(self, size: int = 100) -> None:
        self.size = max(1, int(size))
        self._tokens: deque[str] = deque(maxlen=self.size)

    @property
    def tokens(self) -> list[str]:
        return list(self._tokens)

    @tokens.setter
    def tokens(self, value: list[str]) -> None:
        self._tokens = deque(value, maxlen=self.size)

    def add(self, token: str) -> None:
        self._tokens.append(token)

    def get_context(self) -> list[str]:
        return list(self._tokens)

    def clear(self) -> None:
        self._tokens.clear()


class TokenBiasingEngine:
    """Keyword -> multiplicative boost map. Applying the boost to logits
    is the caller's job; this class never pretended to run inference."""

    __slots__ = ("_config", "_context_window", "_boost_map", "_adapters")

    def __init__(self, config: TokenBiasingConfig) -> None:
        self._config = config
        self._adapters: dict[str, Any] = {}  # stubs deleted; kept for compat
        self._context_window = ContextWindow(config.contextual_window_size)
        self._boost_map: dict[str, float] = {}
        for kw in config.programming_keywords:
            self._boost_map[kw.lower()] = config.programming_boost
        for keywords in config.domain_keywords.values():
            for kw in keywords:
                self._boost_map.setdefault(kw.lower(), 2.0)

    def get_token_boost(self, token: str) -> float:
        return self._boost_map.get(token.lower(), 1.0)

    def boost_map(self) -> dict[str, float]:
        return dict(self._boost_map)

    def add_to_context(self, token: str) -> None:
        self._context_window.add(token)

    def get_context(self) -> list[str]:
        return self._context_window.get_context()


_ENGINE: TokenBiasingEngine | None = None
_ENGINE_LOCK = threading.Lock()


def get_engine(config_path: Path | str | None = None) -> TokenBiasingEngine:
    global _ENGINE
    if _ENGINE is not None:
        return _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            _ENGINE = TokenBiasingEngine(TokenBiasingConfig.load(config_path))
        return _ENGINE


# ═══════════════════════════════════════════════════════════════════════════
# §4 — Windows desktop (ex-system_utils; lazy, never imported on server)
# ═══════════════════════════════════════════════════════════════════════════
_IS_WINDOWS = platform.system() == "Windows"


class ClipboardWindows:
    """Native Win32 clipboard. No-op (False/None) off Windows."""

    @property
    def user32(self) -> Any:  # old public attribute name
        return self._user32

    def __init__(self) -> None:
        self._user32 = self._kernel32 = None
        if not _IS_WINDOWS:
            return
        import ctypes
        import ctypes.wintypes as wt
        self._ctypes, self._wt = ctypes, wt
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._user32.OpenClipboard.argtypes = [wt.HWND]
        self._user32.OpenClipboard.restype = wt.BOOL
        self._user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
        self._user32.SetClipboardData.restype = wt.HANDLE
        self._user32.GetClipboardData.argtypes = [wt.UINT]
        self._user32.GetClipboardData.restype = wt.HANDLE
        self._kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
        self._kernel32.GlobalAlloc.restype = wt.HGLOBAL
        self._kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
        self._kernel32.GlobalLock.restype = ctypes.c_void_p
        self._kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
        self._kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
        self._kernel32.GlobalSize.argtypes = [wt.HGLOBAL]
        self._kernel32.GlobalSize.restype = ctypes.c_size_t

    def set_text(self, text: str) -> bool:
        if not self._user32 or not self._user32.OpenClipboard(None):
            return False
        ctypes = self._ctypes
        try:
            self._user32.EmptyClipboard()
            data = text.encode("utf-16le") + b"\x00\x00"
            h_mem = self._kernel32.GlobalAlloc(0x0042, len(data))  # MOVEABLE|ZEROINIT
            if not h_mem:
                return False
            buf = self._kernel32.GlobalLock(h_mem)
            if not buf:
                self._kernel32.GlobalFree(h_mem)
                return False
            ctypes.memmove(buf, data, len(data))
            self._kernel32.GlobalUnlock(h_mem)
            if not self._user32.SetClipboardData(13, h_mem):  # CF_UNICODETEXT
                self._kernel32.GlobalFree(h_mem)  # ownership transfers only on success
                return False
            return True
        finally:
            self._user32.CloseClipboard()

    def get_text(self) -> str | None:
        if not self._user32 or not self._user32.OpenClipboard(None):
            return None
        ctypes = self._ctypes
        try:
            if not self._user32.IsClipboardFormatAvailable(13):
                return None
            h_mem = self._user32.GetClipboardData(13)
            if not h_mem:
                return None
            buf = self._kernel32.GlobalLock(h_mem)
            if not buf:
                return None
            try:
                size = self._kernel32.GlobalSize(h_mem)
                raw = ctypes.string_at(buf, size) if size else b""
                return raw.decode("utf-16le", errors="ignore").split("\x00")[0]
            finally:
                self._kernel32.GlobalUnlock(h_mem)
        finally:
            self._user32.CloseClipboard()


_CLIPBOARD: ClipboardWindows | None = None


def get_clipboard() -> ClipboardWindows:
    global _CLIPBOARD
    if _CLIPBOARD is None:
        _CLIPBOARD = ClipboardWindows()
    return _CLIPBOARD


def __getattr__(name: str) -> Any:
    # Old system_utils exposed `clipboard` instantiated at import.
    # Lazy equivalent: `from core.utils import clipboard` still works,
    # without paying Win32 setup on every server import.
    if name == "clipboard":
        return get_clipboard()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class SharedMemoryIPC:
    """Windows named shared memory, 4-byte little-endian length + payload.

    Honest limit: no cross-process lock/event. Safe for single-writer /
    single-reader with polling; torn reads are possible otherwise.
    Raises OSError off Windows instead of crashing later on None.
    """

    def __init__(self, name: str, size: int = 1024 * 1024) -> None:
        if not _IS_WINDOWS:
            raise OSError("SharedMemoryIPC requires Windows")
        if not name or size < 64:
            raise ValueError("name required, size must be >= 64")
        import ctypes
        import ctypes.wintypes as wt
        self._ctypes = ctypes
        self.name, self.size = name, int(size)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateFileMappingW.restype = wt.HANDLE
        self._kernel32.MapViewOfFile.restype = ctypes.c_void_p
        self._map_handle = self._kernel32.CreateFileMappingW(
            wt.HANDLE(-1), None, 0x04, 0, self.size, name)  # PAGE_READWRITE
        if not self._map_handle:
            raise OSError(f"CreateFileMappingW failed: {name}")
        self._addr = self._kernel32.MapViewOfFile(self._map_handle, 0xF001F, 0, 0, self.size)
        if not self._addr:
            self._kernel32.CloseHandle(self._map_handle)
            raise OSError(f"MapViewOfFile failed: {name}")

    @property
    def map_handle(self) -> Any:  # old public attribute names
        return self._map_handle

    @property
    def mapped_addr(self) -> Any:
        return self._addr

    @property
    def kernel32(self) -> Any:
        return self._kernel32

    def write(self, data: bytes) -> int:
        if len(data) > self.size - 4:
            raise ValueError("Data too large for shared memory buffer")
        ctypes = self._ctypes
        ctypes.memmove(self._addr + 4, data, len(data))       # payload first
        ctypes.memmove(self._addr, len(data).to_bytes(4, "little"), 4)  # then length
        return len(data)

    def read(self) -> bytes | None:
        ctypes = self._ctypes
        length = int.from_bytes(ctypes.string_at(self._addr, 4), "little")
        if length == 0 or length > self.size - 4:
            return None
        return ctypes.string_at(self._addr + 4, length)

    def close(self) -> None:
        if getattr(self, "_addr", None):
            self._kernel32.UnmapViewOfFile(self._ctypes.c_void_p(self._addr))
            self._addr = None
        if getattr(self, "_map_handle", None):
            self._kernel32.CloseHandle(self._map_handle)
            self._map_handle = None

    def __enter__(self) -> "SharedMemoryIPC":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════════════════
# §5 — Logging (explicit; old file hijacked root logger at import)
# ═══════════════════════════════════════════════════════════════════════════
def setup_logging(level: int = logging.INFO, *, to_file: bool = True,
                  force: bool = False) -> None:
    """Explicit replacement for the old import-time basicConfig.
    force=True replaces existing root handlers (basicConfig semantics)."""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if to_file:
        log_dir = Path.home() / ".axelr" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_dir / "axelr.log", encoding="utf-8"))
    logging.basicConfig(level=level, force=force,
                        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
                        handlers=handlers)
