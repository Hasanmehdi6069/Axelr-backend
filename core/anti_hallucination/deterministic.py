"""AXELR AHE — LLM-free deterministic extractor (v1.6).

Runs before the LLM is ever called. Any field it can find verbatim is
returned at zero provider cost, tagged `trivial=True`, and routed through
the deterministic fast path in SkepticAgent.cross_examine.

Covered fields: 34 patterns across 6 categories.

Precision rule: distinctive patterns (UUID, email, URL, ISO date,
currency, percent...) match anywhere. Generic patterns (bare amount,
bare identifier) match ONLY after a field label ("Total: 42.00",
"SKU ABC-123") — a bare number anywhere in a chunk is not evidence
for a money field, and tagging it trivial=True would poison the
Skeptic fast path with the first year/phone/quantity in the text.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Pattern

from .bounding import Chunk
from .schemas import ExtractedClaim

# ── Pattern registry ──────────────────────────────────────────────────────
_PATTERNS: Dict[str, Pattern] = {}
_PATTERN_META: Dict[str, Dict] = {}


def _reg(name: str, pattern: str, *, category: str, description: str, min_len: int = 1) -> None:
    compiled = re.compile(pattern)
    _PATTERNS[name.lower()] = compiled
    _PATTERN_META[name.lower()] = {
        "category": category,
        "description": description,
        "pattern": pattern,
        "min_len": min_len,
    }


# ── Amounts & money ───────────────────────────────────────────────────────
for _f in ("amount", "total", "price", "cost", "fee", "balance", "payment", "subtotal", "tax", "discount"):
    _reg(
        _f,
        r"\b\d{1,3}(?:,\d{3})*(?:\.\d{1,4})?\b",
        category="money",
        description="decimal amount with optional thousands",
        min_len=1,
    )

_reg(
    "currency",
    r"[-+]?[$€£¥₹]\s*\d{1,3}(?:,\d{3})*(?:\.\d{1,4})?",
    category="money",
    description="currency-prefixed amount",
)

# ── Identifiers & codes ───────────────────────────────────────────────────
for _f in ("id", "code", "number", "reference", "ref", "sku", "isbn"):
    _reg(_f, r"\b[A-Z0-9][A-Z0-9_\-/]{2,}\b", category="identifier", description="alphanumeric identifier", min_len=3)

_reg(
    "uuid",
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
    category="identifier",
    description="RFC-4122 UUID",
    min_len=36,
)

# ── Dates & times ─────────────────────────────────────────────────────────
_reg("date", r"\b\d{4}-\d{2}-\d{2}\b", category="datetime", description="ISO 8601 date", min_len=10)
_reg("date_us", r"\b\d{2}/\d{2}/\d{4}\b", category="datetime", description="US date", min_len=10)
_reg(
    "date_long",
    r"\b\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4}\b",
    category="datetime",
    description="long-form date",
    min_len=10,
)
_reg("time", r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\s*[APap]M)?\b", category="datetime", description="clock time", min_len=4)
_reg(
    "timestamp",
    r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b",
    category="datetime",
    description="ISO 8601 timestamp",
    min_len=19,
)

# ── Percentages & ratios ──────────────────────────────────────────────────
_reg("percent", r"\b\d+(?:\.\d+)?\s*%", category="numeric", description="percentage", min_len=2)
_reg("ratio", r"\b\d+(?:\.\d+)?\s*:\s*\d+(?:\.\d+)?\b", category="numeric", description="ratio (N:M)", min_len=3)

# ── Contact & web ─────────────────────────────────────────────────────────
_reg(
    "email",
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
    category="contact",
    description="email address",
    min_len=5,
)
_reg("url", r"https?://\S+", category="contact", description="HTTP(S) URL", min_len=8)
_reg("phone", r"\b\+?\d[\d\s\-().]{6,}\d\b", category="contact", description="phone number", min_len=8)

# ── Measurements ──────────────────────────────────────────────────────────
_reg(
    "dimension",
    r"\b\d+(?:\.\d+)?\s*(?:mm|cm|m|km|in|ft|yd|mi)\b",
    category="measurement",
    description="distance",
    min_len=3,
)
_reg("weight", r"\b\d+(?:\.\d+)?\s*(?:mg|g|kg|oz|lb|t)\b", category="measurement", description="mass", min_len=3)
_reg("volume", r"\b\d+(?:\.\d+)?\s*(?:ml|cl|dl|l|gal|pt|qt)\b", category="measurement", description="volume", min_len=3)
_reg("temperature", r"\b-?\d+(?:\.\d+)?\s*°\s*[CF]\b", category="measurement", description="temperature", min_len=3)
_reg(
    "duration",
    r"\b\d+(?:\.\d+)?\s*(?:ns|us|ms|s|min|h|d|w)\b",
    category="measurement",
    description="time duration",
    min_len=3,
)


def list_patterns() -> Dict[str, Dict]:
    """Machine-readable pattern inventory. Manifesto promise: no magic."""
    return {k: dict(v) for k, v in _PATTERN_META.items()}


def categories() -> List[str]:
    return sorted({m["category"] for m in _PATTERN_META.values()})


# ── Extractor ─────────────────────────────────────────────────────────────
# Generic fields require a label; distinctive fields match anywhere.
_LABEL_GROUPS = {
    **{f: ("amount", "total", "price", "cost", "fee", "balance",
            "payment", "subtotal", "tax", "discount", "sum", "due")
       for f in ("amount", "total", "price", "cost", "fee", "balance",
                 "payment", "subtotal", "tax", "discount")},
    **{f: ("id", "code", "number", "reference", "ref", "sku", "isbn",
            "no", "serial")
       for f in ("id", "code", "number", "reference", "ref", "sku", "isbn")},
}
_LABEL_WINDOW = 48  # chars after the label in which the value must appear


def _valid_value(field: str, value: str) -> bool:
    """Reject pattern-shaped nonsense: 2026-99-99, 99/99/2026, 25:99."""
    import datetime

    try:
        if field == "date":
            datetime.date.fromisoformat(value)
        elif field == "date_us":
            m, d, y = (int(p) for p in value.split("/"))
            datetime.date(y, m, d)
        elif field == "date_long":
            datetime.datetime.strptime(
                re.sub(r"\s+", " ", value), "%d %b %Y") if len(
                value.split()[1]) == 3 else datetime.datetime.strptime(
                re.sub(r"\s+", " ", value), "%d %B %Y")
        elif field == "timestamp":
            datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        elif field == "time":
            core = re.sub(r"\s*[APap]M$", "", value)
            parts = [int(p) for p in core.split(":")]
            if parts[0] > 23 or parts[1] > 59 or (len(parts) > 2 and parts[2] > 59):
                return False
        elif field == "phone":
            digits = re.sub(r"\D", "", value)
            if not 7 <= len(digits) <= 15:
                return False
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
                return False  # a date is not a phone number
    except (ValueError, IndexError):
        return False
    return True


def _clean_value(field: str, value: str) -> str:
    if field == "url":
        return value.rstrip(".,;:!?)\]}>'\"")
    return value.strip()


def _find_values(field: str, text: str):
    """Yield (value, start, end) — label-anchored for generic fields."""
    pattern = _PATTERNS[field]
    meta = _PATTERN_META.get(field, {})
    min_len = meta.get("min_len", 1)
    labels = _LABEL_GROUPS.get(field)
    spans = []
    if labels:
        label_re = re.compile(
            r"\b(?:" + "|".join(re.escape(x) for x in labels) + r")\b\s*[:#=\-]?\s*",
            re.IGNORECASE)
        for lm in label_re.finditer(text):
            window = text[lm.end():lm.end() + _LABEL_WINDOW]
            m = pattern.search(window)
            if m:
                spans.append((lm.end() + m.start(), lm.end() + m.end()))
    else:
        spans = [(m.start(), m.end()) for m in pattern.finditer(text)]
    seen = set()
    for start, end in spans:
        value = _clean_value(field, text[start:end])
        if len(value) < min_len or (start, value) in seen:
            continue
        if not _valid_value(field, value):
            continue
        seen.add((start, value))
        yield value, start, start + len(value)


class DeterministicExtractor:
    """No LLM. No network. Verbatim-only. Safe to call first."""

    def extract(
        self,
        *,
        query: str,
        target_fields: List[str],
        chunks: List[Chunk],
    ) -> List[ExtractedClaim]:
        """One claim per (field, chunk) pair where a match exists.

        raw_snippet IS the matched substring — never reconstructed.
        (Previous code broke after the first chunk overall, contrary
        to this contract; now honours it.)
        """
        out: List[ExtractedClaim] = []
        if not chunks or not target_fields:
            return out
        for field in target_fields:
            key = field.lower()
            if key not in _PATTERNS:
                continue
            for chunk in chunks:
                text = getattr(chunk, "text", "") or ""
                if not text:
                    continue
                for value, _s, _e in _find_values(key, text):
                    out.append(ExtractedClaim(
                        field_name=field, value=value, raw_snippet=value,
                        chunk_id=chunk.chunk_id, trivial=True))
                    break  # one per (field, chunk)
        return out

    def extract_multi(
        self,
        *,
        query: str,
        target_fields: List[str],
        chunks: List[Chunk],
        max_per_field: int = 5,
    ) -> List[ExtractedClaim]:
        """Up to max_per_field per field, same precision rules as extract()."""
        out: List[ExtractedClaim] = []
        if max_per_field < 1:
            return out
        for field in target_fields:
            key = field.lower()
            if key not in _PATTERNS:
                continue
            found = 0
            for chunk in chunks:
                text = getattr(chunk, "text", "") or ""
                for value, _s, _e in _find_values(key, text):
                    out.append(ExtractedClaim(
                        field_name=field, value=value, raw_snippet=value,
                        chunk_id=chunk.chunk_id, trivial=True))
                    found += 1
                    if found >= max_per_field:
                        break
                if found >= max_per_field:
                    break
        return out

    def covers(self, field: str) -> bool:
        return field.lower() in _PATTERNS

    def coverage_report(self, target_fields: Iterable[str]) -> Dict[str, bool]:
        return {f: self.covers(f) for f in target_fields}


__all__ = [
    "DeterministicExtractor",
    "list_patterns",
    "categories",
]
