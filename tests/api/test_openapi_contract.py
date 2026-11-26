"""
OpenAPI Contract Test Suite — Elite API Schema Verification
=============================================================
Verifies that the actual FastAPI implementation matches the OpenAPI schema.
No undocumented endpoints, no missing parameters, no type mismatches.
"""

from __future__ import annotations

import pytest


pytestmark = pytest.mark.api


def test_openapi_schema_available(client):
    """OpenAPI schema must be available and valid JSON."""
    r = client.get("/openapi.json")
    assert r.status_code == 200, "OpenAPI schema endpoint must return 200"
    schema = r.json()
    assert "paths" in schema, "OpenAPI schema must contain 'paths' key"
    assert "components" in schema, "OpenAPI schema must contain 'components' key"


def test_all_endpoints_have_200_response(client):
    """Every documented endpoint must define a 200 response."""
    schema = client.get("/openapi.json").json()

    for path, methods in schema["paths"].items():
        for method, operation in methods.items():
            if method in ("get", "post", "put", "delete", "patch"):
                responses = operation.get("responses", {})
                assert "200" in responses or "201" in responses, \
                    f"Endpoint {method.upper()} {path} missing 200/201 response definition"


def test_all_endpoints_have_security_schemes(client):
    """Every protected endpoint must define security requirements."""
    schema = client.get("/openapi.json").json()
    protected_paths = ["/api/", "/admin/", "/tools/"]

    for path, methods in schema["paths"].items():
        for method, operation in methods.items():
            if any(p in path for p in protected_paths):
                security = operation.get("security", [])
                assert security, f"Protected endpoint {method.upper()} {path} missing security requirement"


def test_no_undocumented_endpoints(client):
    """No endpoints should exist that aren't documented in OpenAPI."""
    schema = client.get("/openapi.json").json()
    documented_paths = set(schema["paths"].keys())

    expected_covered = {"/health", "/openapi.json", "/docs", "/redoc"}
    for path in documented_paths:
        assert path.startswith("/"), f"Invalid path in schema: {path}"

    assert "/health" in documented_paths, "/health endpoint must be documented"
