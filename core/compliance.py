# core/compliance.py
"""
AXELR — Trust & Compliance (master)
====================================
Merged: compliance.py (PII + language) + permissions.py (consent).
One gate before any prompt leaves the device / enters the pipeline:

    §1 Consent     — Permission, UserConsent, ConsentStore (persisted, audited)
    §2 PII         — deterministic regex redaction. Never calls an LLM.
    §3 Language    — script-majority detection. O(n), no network.
    §4 Audit

Honesty notes:
    * PII regex is a safety net, not a guarantee. It deliberately does NOT
      redact bare "$5" amounts or any 32+ char word: the old patterns
      destroyed normal prompts (model names, hashes, prices).
    * Script detection cannot distinguish ar/fa/ur (same block) or
      hi/mr (Devanagari). It returns the script's primary code.
    * Consent defaults now mean something: default_value=True grants
      unless the user explicitly denied. Required always grants.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger("axelr.compliance")
__version__ = "3.0.0"

__all__ = [
    # Consent (ex-permissions.py)
    "Permission", "UserConsent", "ConsentStore", "ConsentAuditEntry",
    "CORE_PERMISSIONS", "PERMISSIONS_BY_ID",
    "get_required_permissions", "get_optional_permissions", "check_permissions",
    # PII
    "sanitize", "found_types", "PIIType",
    # Language
    "detect_language", "detect_language_with_confidence", "is_rtl",
    "compose_language_directive", "extract_lang_tag",
    # Deprecated compat
    "normalize_for_model", "restore_for_user",
    "audit",
]

# ═══════════════════════════════════════════════════════════════════════════
# §1 — Consent (ex-permissions.py, bugs fixed)
# ═══════════════════════════════════════════════════════════════════════════
@dataclass(slots=True, frozen=True)
class Permission:
    id: str
    name: str
    description: str
    required: bool = False
    category: str = "general"  # privacy | security | functionality | analytics
    default_value: bool = False


CORE_PERMISSIONS: tuple[Permission, ...] = (
    Permission("data_processing", "Basic Data Processing",
               "Process your prompts and files to provide AI assistance. Required for core functionality.",
               required=True, category="privacy", default_value=True),
    Permission("local_inference", "Local Model Execution",
               "Run lightweight AI models locally on your device for faster, offline-capable responses.",
               category="functionality", default_value=True),
    Permission("file_analysis", "File & Document Access",
               "Read and analyze files you upload. Only used when you explicitly select files.",
               category="privacy", default_value=True),
    Permission("clipboard_access", "Clipboard Integration",
               "Read from and write to your clipboard for seamless copy/paste workflows.",
               category="functionality", default_value=True),
    Permission("notification_access", "Desktop Notifications",
               "Send desktop alerts when long-running tasks complete or important updates arrive.",
               category="functionality", default_value=False),
    Permission("error_reporting", "Crash & Error Reporting",
               "Send anonymous crash reports to help fix bugs and improve stability.",
               category="security", default_value=True),
    Permission("telemetry", "Anonymous Usage Analytics",
               "Share anonymous usage patterns to prioritize new features. No personal data included.",
               category="analytics", default_value=False),
)
PERMISSIONS_BY_ID: dict[str, Permission] = {p.id: p for p in CORE_PERMISSIONS}


@dataclass(slots=True)
class UserConsent:
    granted: set[str] = field(default_factory=set)
    denied: set[str] = field(default_factory=set)
    granted_at: dict[str, float] = field(default_factory=dict)

    def has_permission(self, perm_id: str) -> bool:
        p = PERMISSIONS_BY_ID.get(perm_id)
        if p is None:
            return False  # unknown permission: fail closed
        if p.required:
            return True
        if perm_id in self.denied:
            return False
        if perm_id in self.granted:
            return True
        return p.default_value

    def grant(self, perm_id: str, timestamp: float | None = None) -> None:
        self.denied.discard(perm_id)
        self.granted.add(perm_id)
        self.granted_at[perm_id] = time.time() if timestamp is None else float(timestamp)

    def deny(self, perm_id: str) -> None:
        self.granted.discard(perm_id)
        self.granted_at.pop(perm_id, None)
        self.denied.add(perm_id)

    def to_dict(self) -> dict[str, Any]:
        return {"granted": sorted(self.granted), "denied": sorted(self.denied),
                "granted_at": dict(self.granted_at)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UserConsent":
        if not isinstance(data, dict):
            return cls()
        known = PERMISSIONS_BY_ID.keys()
        granted = {x for x in data.get("granted", []) if isinstance(x, str) and x in known}
        denied = {x for x in data.get("denied", []) if isinstance(x, str) and x in known}
        granted -= denied  # explicit denial wins on a poisoned/conflicting file
        granted_at: dict[str, float] = {}
        raw_at = data.get("granted_at", {})
        if isinstance(raw_at, dict):
            for k, v in raw_at.items():
                if k in granted and isinstance(v, (int, float)):
                    granted_at[k] = float(v)
        return cls(granted=granted, denied=denied, granted_at=granted_at)


def get_required_permissions() -> list[Permission]:
    return [p for p in CORE_PERMISSIONS if p.required]


def get_optional_permissions() -> list[Permission]:
    return [p for p in CORE_PERMISSIONS if not p.required]


def check_permissions(consent: UserConsent, required: Iterable[str]) -> tuple[bool, list[str]]:
    missing = [pid for pid in required if not consent.has_permission(pid)]
    return not missing, missing


@dataclass(slots=True)
class ConsentAuditEntry:
    ts: float
    perm_id: str
    action: str  # granted | denied


class ConsentStore:
    """Persists UserConsent + append-only audit log.

    Fixes vs old permissions.py: save/load round-trip (consent was lost on
    restart), slots+__dict__ crash, atomic write, one lock for all mutation.
    """
    SCHEMA_VERSION = 1

    def __init__(self, path: Path | None = None) -> None:
        home = Path(os.environ.get("AXELR_HOME", Path.home() / ".axelr"))
        self._path = Path(path) if path else home / "consent.json"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._audit_path = self._path.parent / "consent_audit.jsonl"
        self._lock = threading.Lock()
        self._consent = self._load()

    @property
    def consent(self) -> UserConsent:
        return self._consent

    def _load(self) -> UserConsent:
        if not self._path.exists():
            return UserConsent()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("schema_version") != self.SCHEMA_VERSION:
                return UserConsent()
            return UserConsent.from_dict(raw.get("consent", raw))
        except Exception:
            logger.warning("consent_load_failed path=%s", self._path)
            return UserConsent()

    def _save_locked(self) -> None:
        payload = json.dumps({"schema_version": self.SCHEMA_VERSION,
                              "consent": self._consent.to_dict()})
        # Unique tmp: two processes/threads must not share one staging file.
        tmp = self._path.parent / f".{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with tmp.open("w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(self._path)  # atomic on same filesystem
        finally:
            tmp.unlink(missing_ok=True)

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    def _validate(self, perm_id: str) -> None:
        if perm_id not in PERMISSIONS_BY_ID:
            raise ValueError(f"Unknown permission: {perm_id!r}")

    def grant(self, perm_id: str) -> None:
        self._validate(perm_id)
        with self._lock:
            self._consent.grant(perm_id)
            self._append_audit_locked(perm_id, "granted")
            self._save_locked()

    def deny(self, perm_id: str) -> None:
        self._validate(perm_id)
        if PERMISSIONS_BY_ID[perm_id].required:
            raise ValueError(f"Required permission cannot be denied: {perm_id!r}")
        with self._lock:
            self._consent.deny(perm_id)
            self._append_audit_locked(perm_id, "denied")
            self._save_locked()

    def _append_audit_locked(self, perm_id: str, action: str) -> None:
        entry = ConsentAuditEntry(time.time(), perm_id, action)
        with self._audit_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(entry)) + "\n")

    def has_permission(self, perm_id: str) -> bool:
        return self._consent.has_permission(perm_id)

    def check_graceful(self, required: Iterable[str]) -> tuple[bool, list[str]]:
        return check_permissions(self._consent, required)

    def export_for_gdpr(self) -> dict[str, Any]:
        with self._lock:
            audit: list[Any] = []
            if self._audit_path.exists():
                for line in self._audit_path.read_text(encoding="utf-8").splitlines():
                    try:
                        audit.append(json.loads(line))
                    except Exception:
                        continue
            return {"consent": self._consent.to_dict(), "audit": audit}

    def forget(self) -> None:
        with self._lock:
            self._consent = UserConsent()
            self._path.unlink(missing_ok=True)
            self._audit_path.unlink(missing_ok=True)


# ═══════════════════════════════════════════════════════════════════════════
# §2 — PII Sanitization (validated, low false-positive)
# ═══════════════════════════════════════════════════════════════════════════
PIIType = str

def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = ord(ch) - 48
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


def _cc_repl(m: re.Match) -> str:
    digits = re.sub(r"\D", "", m.group(0))
    return "[REDACTED_CC]" if 13 <= len(digits) <= 19 and _luhn(digits) else m.group(0)


def _ip_repl(m: re.Match) -> str:
    return "[REDACTED_IP]" if all(int(o) <= 255 for o in m.group(0).split(".")) else m.group(0)


# (pattern, type, replacement str-or-callable). Order: secrets first.
_PII_PATTERNS: list[tuple[re.Pattern[str], str, Any]] = [
    (re.compile(r"\b(?:password|passwd|pwd|secret|token|auth)[^\s=:]*\s*[=:]\s*\S{8,}", re.I),
     "credential", "[REDACTED_CREDENTIAL]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|pk_[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|"
                r"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})\b"),
     "api_key", "[REDACTED_API_KEY]"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "email", "[REDACTED_EMAIL]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "ssn", "[REDACTED_SSN]"),
    (re.compile(r"\b(?:\d[ -]?){12,18}\d\b"), "credit_card", _cc_repl),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "ip_address", _ip_repl),
    (re.compile(r"(?<!\d)(?:\+\d{1,3}[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}(?!\d)"),
     "phone", "[REDACTED_PHONE]"),
]

_STATS_LOCK = threading.Lock()
_STATS = {"redacted": 0, "sanitized_calls": 0, "language_calls": 0}


def sanitize(text: str) -> tuple[str, list[str]]:
    """Return (sanitized_text, sorted types found). Never raises."""
    if not text:
        return "", []
    found: set[str] = set()
    out = text
    for rx, pii_type, repl in _PII_PATTERNS:
        try:
            new = rx.sub(repl, out)
            if new != out:
                found.add(pii_type)
                out = new
        except Exception:
            continue
    with _STATS_LOCK:
        _STATS["sanitized_calls"] += 1
        _STATS["redacted"] += len(found)
    return out, sorted(found)


def found_types(text: str) -> list[str]:
    if not text:
        return []
    return sorted(
        {t for rx, t, repl in _PII_PATTERNS
         if any((repl(m) if callable(repl) else repl) != m.group(0) for m in rx.finditer(text))})


# ═══════════════════════════════════════════════════════════════════════════
# §3 — Language Detection (script majority, not first match)
# ═══════════════════════════════════════════════════════════════════════════
_LANG_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hi", re.compile(r"[\u0900-\u097F]")), ("bn", re.compile(r"[\u0980-\u09FF]")),
    ("pa", re.compile(r"[\u0A00-\u0A7F]")), ("gu", re.compile(r"[\u0A80-\u0AFF]")),
    ("or", re.compile(r"[\u0B00-\u0B7F]")), ("ta", re.compile(r"[\u0B80-\u0BFF]")),
    ("te", re.compile(r"[\u0C00-\u0C7F]")), ("kn", re.compile(r"[\u0C80-\u0CFF]")),
    ("ml", re.compile(r"[\u0D00-\u0D7F]")), ("si", re.compile(r"[\u0D80-\u0DFF]")),
    ("th", re.compile(r"[\u0E00-\u0E7F]")), ("lo", re.compile(r"[\u0E80-\u0EFF]")),
    ("my", re.compile(r"[\u1000-\u109F]")), ("ka", re.compile(r"[\u10A0-\u10FF]")),
    ("km", re.compile(r"[\u1780-\u17FF]")), ("he", re.compile(r"[\u0590-\u05FF]")),
    ("ar", re.compile(r"[\u0600-\u06FF\u0750-\u077F]")),
    ("el", re.compile(r"[\u0370-\u03FF]")), ("ru", re.compile(r"[\u0400-\u04FF]")),
    ("hy", re.compile(r"[\u0530-\u058F]")), ("ko", re.compile(r"[\uAC00-\uD7AF]")),
    ("ja", re.compile(r"[\u3040-\u30FF]")),  # kana only; kanji counted as zh below
    ("zh", re.compile(r"[\u4E00-\u9FFF]")),
)
_RTL_LANGS: frozenset[str] = frozenset({"ar", "he", "fa", "ur"})


def detect_language_with_confidence(text: str) -> tuple[str, float]:
    if not text:
        return ("en", 1.0)
    counts = {code: len(rx.findall(text)) for code, rx in _LANG_PATTERNS}
    counts = {k: v for k, v in counts.items() if v}
    latin = len(re.findall(r"[A-Za-z]", text))
    if latin:
        counts["en"] = latin
    if not counts:
        return ("en", 1.0)
    if counts.get("ja"):  # kana present => Japanese, kanji belongs to it
        counts["ja"] += counts.pop("zh", 0)
    total = sum(counts.values())
    code, best = max(counts.items(), key=lambda kv: kv[1])
    return (code, round(best / total, 3))


def detect_language(text: str) -> str:
    with _STATS_LOCK:
        _STATS["language_calls"] += 1
    return detect_language_with_confidence(text)[0]


def is_rtl(lang: str) -> bool:
    return lang in _RTL_LANGS


def compose_language_directive(lang: str) -> str:
    if not lang or lang == "en":
        return ""
    rtl_note = " The user's language is right-to-left." if is_rtl(lang) else ""
    return ("<language_directive>\n"
            f"The user's message is in language code '{lang}'.{rtl_note}\n"
            "Reply in the same language unless the user explicitly asks for English.\n"
            "Preserve all code, identifiers, file paths, and quoted strings\n"
            "exactly as written — do not translate them.\n"
            "</language_directive>")


def extract_lang_tag(text: str) -> tuple[str, str]:
    m = re.match(r"\x00LANG:([a-z]{2})\x00(.*)", text, re.DOTALL)
    return (m.group(1), m.group(2)) if m else ("en", text)


def normalize_for_model(prompt: str, *, target: str = "en") -> str:
    """Deprecated no-op, kept for call-site compatibility."""
    return prompt or ""


def restore_for_user(text: str, *, original_lang: str = "en") -> str:
    """Deprecated no-op, kept for call-site compatibility."""
    return text or ""


def audit() -> dict[str, Any]:
    with _STATS_LOCK:
        stats = dict(_STATS)
    return {"version": __version__, "stats": stats,
            "pii_types_tracked": sorted({t for _, t, _ in _PII_PATTERNS}),
            "scripts_tracked": len(_LANG_PATTERNS),
            "rtl_languages_tracked": sorted(_RTL_LANGS),
            "permissions": [p.id for p in CORE_PERMISSIONS]}
