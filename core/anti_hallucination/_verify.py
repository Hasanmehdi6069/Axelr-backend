"""_verify — verification orchestration + primitive re-exports.

Expanded from a shim into a substantive module: the primitives stay
re-exported for backward compatibility, but higher-level verification
utilities (payload audit, coordinate validation, shape summary,
provenance completeness) live here.
"""

from __future__ import annotations

from typing import Any, Dict, List, Sequence, Tuple

from .primitives import (  # noqa: F401 — re-exports for backward compat
    REASON_CHUNK_NOT_FOUND,
    REASON_DETERMINISTIC,
    REASON_EMPTY_SNIPPET,
    REASON_NEGATED,
    REASON_NOT_SUBSTRING,
    REASON_OK,
    REASON_QUERY_ECHO,
    REASON_QUERY_SIMILAR,
    REASON_SHAPE_MISMATCH,
    REASON_SHORT_SNIPPET,
    REASON_STRICT_THRESHOLD,
    REASON_VALUE_NOT_DERIVABLE,
    REASON_VERBATIM,
    REASON_WEAK_VALUE,
    ByteTokenizer,
    LineageIndex,
    MinimalPerfectHash,
    balance_tags,
    check_arithmetic,
    chunk_hash,
    contradiction,
    cross_language_leak,
    json_fsa_valid,
    matches_shape,
    negation_window,
    pda_balanced,
    project_budget,
    py_undefined_names,
    replay_key,
    request_fingerprint,
    sign_root,
    stable_tie_break,
    verify_invariants,
)


# ═══════════════════════════════════════════════════════════════════════════
# Payload-level verification (v1.7 additions)
# ═══════════════════════════════════════════════════════════════════════════
def verify_payload_invariants(payload) -> List[str]:
    """Comprehensive invariant check. Returns list of violations (empty=ok)."""
    violations: List[str] = []
    claims = getattr(payload, "claims", None)
    if not isinstance(claims, (list, tuple)):
        return ["payload.claims missing or not a list"]
    for i, c in enumerate(claims):
        coord = getattr(c, "coordinate", None)
        start = getattr(coord, "char_start", None)
        end = getattr(coord, "char_end", None)
        if not isinstance(start, int) or not isinstance(end, int):
            violations.append(f"claims[{i}]: coordinate offsets missing/non-int")
        else:
            if end <= start:
                violations.append(f"claims[{i}]: empty/inverted span [{start}, {end}]")
            if start < 0:
                violations.append(f"claims[{i}]: negative char_start")
        if not getattr(getattr(c, "verification", None), "verified", False):
            violations.append(f"claims[{i}]: unverified claim in verified payload")
        if not getattr(coord, "chunk_id", None):
            violations.append(f"claims[{i}]: empty chunk_id")
        if not getattr(c, "field_name", None):
            violations.append(f"claims[{i}]: empty field_name")
    score = getattr(payload, "conformance_score", None)
    if not isinstance(score, (int, float)) or score < 0 or score > 100:
        violations.append("conformance_score missing or out of [0, 100]")
    try:
        violations.extend(verify_invariants(payload))
    except Exception as exc:  # malformed payload is a violation, not a crash
        violations.append(f"verify_invariants raised: {type(exc).__name__}")
    return violations


def audit_payload_consistency(payload) -> Dict[str, bool]:
    """Cross-check audit fields for internal consistency."""
    from .schemas import compute_audit_hash

    def _present(attr: str) -> bool:
        return bool(getattr(payload, attr, None))

    checks: Dict[str, bool] = {}
    checks["audit_hash_present"] = _present("audit_hash")
    try:
        checks["audit_hash_matches"] = bool(
            payload.audit_hash and payload.audit_hash == compute_audit_hash(payload))
    except Exception:
        checks["audit_hash_matches"] = False
    checks["merkle_root_present"] = _present("merkle_root")
    checks["signature_present"] = _present("signature")
    checks["fingerprint_present"] = _present("request_fingerprint")
    checks["replay_key_present"] = _present("replay_key")
    checks["timestamps_present"] = _present("asserted_at") and _present("finalized_at")
    claims = getattr(payload, "claims", []) or []
    try:
        checks["claims_sorted"] = _is_sorted(claims)
    except Exception:
        checks["claims_sorted"] = False
    checks["all_verified"] = all(
        getattr(getattr(c, "verification", None), "verified", False) for c in claims)
    return checks


def _is_sorted(claims) -> bool:
    key = lambda c: (
        c.field_name,
        c.coordinate.char_start,
        c.coordinate.char_end,
        str(c.value),  # mixed value types must not crash the sort check
    )
    return all(key(claims[i]) <= key(claims[i + 1]) for i in range(len(claims) - 1))


def provenance_completeness(payload) -> Tuple[int, int, float]:
    """Return (with_provenance, total, ratio)."""
    claims = getattr(payload, "claims", []) or []
    total = len(claims)
    if total == 0:
        return 0, 0, 1.0  # vacuously complete, same convention as shape ratio
    with_prov = sum(1 for c in claims if getattr(c, "provenance", None))
    return with_prov, total, with_prov / total


# ═══════════════════════════════════════════════════════════════════════════
# Coordinate validation against chunks
# ═══════════════════════════════════════════════════════════════════════════
def validate_coordinates(
    claims: Sequence[Any],
    chunk_map: Dict[str, Any],
) -> List[str]:
    """Validate each claim's coordinates fall within its chunk."""
    errors: List[str] = []
    for i, c in enumerate(claims):
        ch = chunk_map.get(c.coordinate.chunk_id)
        if ch is None:
            errors.append(f"claims[{i}]: chunk {c.coordinate.chunk_id!r} unknown")
            continue
        origin = getattr(ch, "origin_offset", 0) or 0
        lo = c.coordinate.char_start - origin
        hi = c.coordinate.char_end - origin
        if lo < 0 or hi > len(getattr(ch, "text", "") or "") or hi <= lo:
            errors.append(f"claims[{i}]: span [{lo}, {hi}] outside chunk (len={len(getattr(ch, 'text', '') or '')})")
    return errors


# ═══════════════════════════════════════════════════════════════════════════
# Shape validation summary
# ═══════════════════════════════════════════════════════════════════════════
def shape_validation_summary(
    claims: Sequence[Any],
    shapes: Dict[str, str],
) -> Dict[str, Any]:
    """Report shape conformance per field."""
    out: Dict[str, Any] = {"total": 0, "passed": 0, "failed": []}
    for c in claims:
        shape = shapes.get(c.field_name)
        if not shape:
            continue
        out["total"] += 1
        if matches_shape(c.value, shape):
            out["passed"] += 1
        else:
            out["failed"].append(
                {
                    "field": c.field_name,
                    "value": c.value,
                    "expected_shape": shape,
                }
            )
    if out["total"] > 0:
        out["ratio"] = out["passed"] / out["total"]
    else:
        out["ratio"] = 1.0
    return out


# ═══════════════════════════════════════════════════════════════════════════
# Canonical equality
# ═══════════════════════════════════════════════════════════════════════════
def claim_canonical_equality(a: str, b: str) -> bool:
    """True iff canonical forms match."""
    from .bounding import canonicalize

    return canonicalize(a)[0] == canonicalize(b)[0]


def canonical_form(text: str) -> str:
    from .bounding import canonicalize

    return canonicalize(text)[0]


# ═══════════════════════════════════════════════════════════════════════════
# Negation safety
# ═══════════════════════════════════════════════════════════════════════════
def negation_safe(claim_value: str, source_window: str) -> bool:
    """True iff claim is compatible with source polarity."""
    c = contradiction(claim_value, source_window)
    return c is None


__all__ = [  # re-exports + new utilities
    "balance_tags",
    "ByteTokenizer",
    "matches_shape",
    "pda_balanced",
    "json_fsa_valid",
    "py_undefined_names",
    "cross_language_leak",
    "check_arithmetic",
    "negation_window",
    "contradiction",
    "request_fingerprint",
    "replay_key",
    "chunk_hash",
    "sign_root",
    "project_budget",
    "stable_tie_break",
    "verify_invariants",
    "LineageIndex",
    "MinimalPerfectHash",
    "REASON_OK",
    "REASON_CHUNK_NOT_FOUND",
    "REASON_EMPTY_SNIPPET",
    "REASON_SHORT_SNIPPET",
    "REASON_NOT_SUBSTRING",
    "REASON_VALUE_NOT_DERIVABLE",
    "REASON_STRICT_THRESHOLD",
    "REASON_WEAK_VALUE",
    "REASON_QUERY_ECHO",
    "REASON_QUERY_SIMILAR",
    "REASON_NEGATED",
    "REASON_DETERMINISTIC",
    "REASON_VERBATIM",
    "REASON_SHAPE_MISMATCH",
    # v1.7 additions
    "verify_payload_invariants",
    "audit_payload_consistency",
    "provenance_completeness",
    "validate_coordinates",
    "shape_validation_summary",
    "claim_canonical_equality",
    "canonical_form",
    "negation_safe",
]
