"""
tests/test_openapi_contract.py — finalized.

Original: 4 tests, and test_no_undocumented_endpoints never looked at
the app. This version cross-checks schema against live routes both
ways, operationId uniqueness, path-param declaration, security or
explicit public allowlist, and success+error responses on mutating ops.
"""
from __future__ import annotations

import importlib
import re

import pytest

pytestmark = pytest.mark.api

PUBLIC_PATHS = {
    "/", "/ping", "/api/health", "/api/health/detailed", "/metrics",
    "/openapi.json", "/docs", "/redoc", "/api/auth/login",
    "/api/auth/register", "/api/auth/google", "/api/qstash/webhook",
    "/api/qstash/dlq", "/api/guest/session",
}
METHODS = ("get", "post", "put", "delete", "patch")


def _schema(client):
    r = client.get("/openapi.json")
    assert r.status_code == 200, "OpenAPI schema endpoint must return 200"
    schema = r.json()
    assert schema.get("openapi", "").startswith("3."), schema.get("openapi")
    assert "paths" in schema and "components" in schema
    return schema


def _app():
    for candidate in ("api.main", "api._boot", "api.server", "main", "app"):
        try:
            mod = importlib.import_module(candidate)
        except Exception:
            continue
        app = getattr(mod, "app", None)
        if app is not None and hasattr(app, "routes"):
            return app
    pytest.fail("could not discover FastAPI app")


def test_openapi_schema_available(client):
    _schema(client)


def test_no_undocumented_endpoints(client):
    """Live routes and schema must agree in both directions."""
    schema = _schema(client)
    documented = {
        (method.upper(), path)
        for path, ops in schema["paths"].items()
        for method in ops if method in METHODS
    }
    live = set()
    for route in _app().routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or set()
        if not path or path in ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"):
            continue
        for method in methods & {"GET", "POST", "PUT", "DELETE", "PATCH"}:
            live.add((method, path))
    undocumented = live - documented
    phantom = documented - live
    assert not undocumented, f"live routes missing from OpenAPI: {sorted(undocumented)}"
    assert not phantom, f"OpenAPI routes that do not exist: {sorted(phantom)}"


def test_operation_ids_unique(client):
    schema = _schema(client)
    seen, dupes = {}, []
    for path, ops in schema["paths"].items():
        for method, op in ops.items():
            if method not in METHODS:
                continue
            oid = op.get("operationId")
            if oid in seen:
                dupes.append((oid, seen[oid], f"{method} {path}"))
            seen[oid] = f"{method} {path}"
    assert not dupes, f"duplicate operationIds: {dupes}"


def test_path_params_declared(client):
    schema = _schema(client)
    problems = []
    for path, ops in schema["paths"].items():
        in_path = set(re.findall(r"\{([^}]+)\}", path))
        for method, op in ops.items():
            if method not in METHODS:
                continue
            declared = {p["name"] for p in op.get("parameters", []) if p.get("in") == "path"}
            if in_path != declared:
                problems.append(f"{method} {path}: path params {in_path} != declared {declared}")
    assert not problems, "\n".join(problems)


def test_security_or_explicitly_public(client):
    schema = _schema(client)
    unprotected = []
    for path, ops in schema["paths"].items():
        if path in PUBLIC_PATHS or path.startswith("/api/guest/"):
            continue
        for method, op in ops.items():
            if method in METHODS and not op.get("security"):
                unprotected.append(f"{method.upper()} {path}")
    assert not unprotected, (
        "operations with no security requirement and not in PUBLIC_PATHS "
        f"(add security or allowlist deliberately): {unprotected}"
    )


def test_mutating_ops_document_success_and_error(client):
    schema = _schema(client)
    problems = []
    for path, ops in schema["paths"].items():
        for method, op in ops.items():
            if method not in ("post", "put", "patch", "delete"):
                continue
            responses = set(op.get("responses", {}))
            if not responses & {"200", "201", "202", "204"}:
                problems.append(f"{method} {path}: no success response {responses}")
            if not responses & {"400", "401", "403", "404", "409", "422", "default"}:
                problems.append(f"{method} {path}: no error response {responses}")
    assert not problems, "\n".join(problems)
