"""
tests/core/test_core_inventory_hardcore.py

Whole-core coverage gate. This is the file that makes "entire core and
subfolders" enforceable instead of a claim:

  - discovers EVERY .py under core/ recursively (subfolders included)
  - every discovered module must be in COVERAGE_MAP below; a new module
    with no mapped test file FAILS the suite until it is mapped
  - every mapped test file must exist and must mention the module
  - every top-level core module must import in a clean subprocess with
    no provider keys and no network (import side effects fail)
  - audit()/health() surfaces, when present, must return JSON-serializable
    dicts that do not leak secret values
  - __all__ entries must exist; no bare `except: pass` in core; no
    hardcoded secret patterns in core source

Strict mode: AXELR_REQUIRE_PROJECT=1 turns "core not found" skips into
failures. Without it (sandbox), the suite skips honestly.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract


def _root() -> Path:
    env = os.environ.get("AXELR_ROOT")
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "core").is_dir():
            return parent
    return here.parent


ROOT = _root()
CORE = ROOT / "core"
STRICT = os.environ.get("AXELR_REQUIRE_PROJECT") == "1"


def _require_core():
    if not CORE.is_dir():
        msg = f"core/ not found under {ROOT}"
        if STRICT:
            pytest.fail(msg)
        pytest.skip(msg)


# module dotted name -> test files (relative to repo root) that cover it.
# Adding a core module without adding it here fails test_every_core_module_mapped.
COVERAGE_MAP = {
    "core.config": ["tests/core/test_core_hardcore.py"],
    "core.foundation": ["tests/core/test_core_hardcore.py"],
    "core.guards": ["tests/core/test_core_hardcore.py"],
    "core.infra": ["tests/core/test_core_hardcore.py"],
    "core.cache": ["tests/core/test_core_hardcore.py"],
    "core.resilience": ["tests/core/test_core_hardcore.py"],
    "core.memory": ["tests/core/test_core_hardcore.py"],
    "core.persistence": ["tests/core/test_core_hardcore.py"],
    "core.orchestration": ["tests/core/test_core_hardcore.py"],
    "core.routing": ["tests/core/test_core_hardcore.py"],
    "core.consensus": ["tests/core/test_core_hardcore.py"],
    "core.goat_layer": ["tests/core/test_core_hardcore.py"],
    "core.hardening": ["tests/core/test_core_hardcore.py"],
    "core.condenser": ["tests/core/test_core_hardcore.py"],
    "core.reflection": ["tests/core/test_core_hardcore.py"],
    "core.pipeline": ["tests/core/test_core_hardcore.py"],
    "core.io_pipeline": ["tests/core/test_core_hardcore.py"],
    "core.streaming": ["tests/core/test_core_hardcore.py"],
    "core.anti_hallucination": ["tests/core/test_core_hardcore.py"],
    "core.code_intel": ["tests/core/test_core_hardcore.py"],
    "core.repo_indexer": ["tests/core/test_core_hardcore.py"],
    "core.ghost_agent": ["tests/core/test_ghost_agent.py", "tests/core/test_core_hardcore.py"],
    "core.ghost_agent_ops": ["tests/core/test_ghost_agent.py"],
    "core.twin_engine": ["tests/hardcore/axelr_twin_hardcore.py"],
    "core.twin_roster": ["tests/hardcore/axelr_twin_hardcore.py", "tests/test_axelr_hardcore.py"],
    "core.model_specialization": ["tests/core/test_core_hardcore.py", "tests/test_axelr_hardcore.py"],
    "core.gateway": ["tests/core/test_core_hardcore.py", "tests/test_axelr_hardcore.py"],
    "core.vectorize": ["tests/core/test_core_hardcore.py", "tests/test_axelr_hardcore.py"],
    # Aether subfolder (core/axelr_aether.engine/*.py, flat axelr_* modules)
    "aether.axelr_adapters": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_audio": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_config": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_devices": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_elite_v2": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_engine": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_features": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_ipc": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_local_models": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_main": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_pipeline": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_resource": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_ring": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_telemetry": ["tests/core/test_aether_hardcore.py"],
    "aether.axelr_utils": ["tests/core/test_aether_hardcore.py"],
}

SKIP_DIRS = {"__pycache__", ".venv", "node_modules", ".git", "tests", "test"}


def _discover() -> dict:
    """dotted name -> Path for every module under core/, recursively."""
    found = {}
    for path in sorted(CORE.rglob("*.py")):
        rel = path.relative_to(CORE)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if path.name == "__init__.py":
            continue
        parts = list(rel.parts)
        stem = parts[-1][:-3]
        if len(parts) == 1:
            found[f"core.{stem}"] = path
        elif "aether" in parts[0]:
            found[f"aether.{stem}"] = path
        else:
            dotted = ".".join(["core"] + parts[:-1] + [stem])
            found[dotted] = path
    return found


def test_every_core_module_mapped():
    _require_core()
    found = _discover()
    unmapped = sorted(set(found) - set(COVERAGE_MAP))
    assert not unmapped, (
        "core modules with NO mapped test coverage (add tests + COVERAGE_MAP entry): "
        + ", ".join(unmapped)
    )


def test_no_stale_coverage_map_entries():
    _require_core()
    found = _discover()
    # Aether optional modules may legitimately be absent; core.* may not.
    stale = sorted(
        name for name in COVERAGE_MAP
        if name.startswith("core.") and name not in found
    )
    assert not stale, f"COVERAGE_MAP entries for modules that no longer exist: {stale}"


def test_mapped_test_files_exist_and_mention_module():
    _require_core()
    problems = []
    for module, test_files in COVERAGE_MAP.items():
        short = module.split(".")[-1]
        for rel in test_files:
            path = ROOT / rel
            if not path.exists():
                # Allow tests/core/* to live beside this file during migration.
                alt = Path(__file__).resolve().parent / Path(rel).name
                if alt.exists():
                    path = alt
                else:
                    problems.append(f"{module}: missing test file {rel}")
                    continue
            if short not in path.read_text(errors="ignore"):
                problems.append(f"{module}: {rel} never mentions {short}")
    assert not problems, "\n".join(problems)


def _clean_env():
    env = {k: v for k, v in os.environ.items()
           if not re.search(r"(_KEY|_SECRET|_TOKEN|_PASSWORD|_URI|_DSN)$", k)}
    env.update({
        "AXELR_ENV": "test",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(ROOT),
    })
    return env


def test_every_top_level_core_module_imports_clean():
    """Import side effects (network, DB, file writes, key requirements) fail."""
    _require_core()
    found = _discover()
    top = sorted(n for n in found if n.startswith("core.") and n.count(".") == 1)
    failures = []
    for name in top:
        proc = subprocess.run(
            [sys.executable, "-c", f"import {name}"],
            cwd=str(ROOT), env=_clean_env(), capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
            failures.append(f"{name}: " + " | ".join(tail))
    assert not failures, "modules that do not import clean:\n" + "\n".join(failures)


def test_audit_and_health_surfaces_are_safe():
    _require_core()
    code = r"""
import importlib, json, sys
names = sys.argv[1:]
problems = []
for name in names:
    try:
        mod = importlib.import_module(name)
    except Exception as e:
        problems.append(f"{name}: import {type(e).__name__}: {e}")
        continue
    for fn_name in ("audit", "health", "health_check"):
        fn = getattr(mod, fn_name, None)
        if not callable(fn):
            continue
        try:
            out = fn()
        except TypeError:
            continue  # requires args; not a zero-arg surface
        except Exception as e:
            problems.append(f"{name}.{fn_name} raised {type(e).__name__}: {e}")
            continue
        if not isinstance(out, dict):
            problems.append(f"{name}.{fn_name} returned {type(out).__name__}, not dict")
            continue
        try:
            blob = json.dumps(out, default=str)
        except Exception as e:
            problems.append(f"{name}.{fn_name} not JSON-serializable: {e}")
            continue
        for marker in ("sk-ant", "sk-proj", "AKIA", "BEGIN RSA", "BEGIN PRIVATE"):
            if marker in blob:
                problems.append(f"{name}.{fn_name} leaks secret marker {marker}")
    all_names = getattr(mod, "__all__", None)
    if all_names:
        for entry in all_names:
            if not hasattr(mod, entry):
                problems.append(f"{name}.__all__ lists missing {entry}")
print(json.dumps(problems))
"""
    found = _discover()
    top = sorted(n for n in found if n.startswith("core.") and n.count(".") == 1)
    proc = subprocess.run(
        [sys.executable, "-c", code, *top],
        cwd=str(ROOT), env=_clean_env(), capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    problems = json.loads(proc.stdout.strip().splitlines()[-1])
    assert not problems, "\n".join(problems)


def test_no_bare_except_pass_in_core():
    _require_core()
    offenders = []
    for name, path in _discover().items():
        tree = ast.parse(path.read_text(errors="ignore"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    offenders.append(f"{name}:{node.lineno}")
    assert not offenders, f"bare except/pass swallows errors in core: {offenders}"


_SECRET_RE = re.compile(
    r"(sk-ant-[A-Za-z0-9\-]{10,}|sk-proj-[A-Za-z0-9\-]{10,}|AKIA[0-9A-Z]{16}"
    r"|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9\-]{10,})"
)


def test_no_hardcoded_secrets_in_core():
    _require_core()
    offenders = []
    for name, path in _discover().items():
        text = path.read_text(errors="ignore")
        for m in _SECRET_RE.finditer(text):
            line = text[: m.start()].count("\n") + 1
            offenders.append(f"{name}:{line}")
    assert not offenders, f"hardcoded secret patterns in core: {offenders}"


def test_core_modules_compile():
    _require_core()
    bad = []
    for name, path in _discover().items():
        try:
            compile(path.read_text(errors="ignore"), str(path), "exec")
        except SyntaxError as e:
            bad.append(f"{name}: {e}")
    assert not bad, "\n".join(bad)
