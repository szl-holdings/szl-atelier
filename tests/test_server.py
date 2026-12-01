import asyncio
import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from server import MAX_BODY_BYTES, app, verify_frontier_receipt

client = TestClient(app)


def test_health_and_security_headers():
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "szl-atelier-api",
        "backend": "python-fastapi",
    }
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-szl-backend"] == "python-fastapi"


def test_readiness_requires_full_catalog():
    response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    assert response.json()["catalog_records"] == 40
    assert response.json()["errors"] == []


def test_catalog_and_build_info_are_runtime_observable():
    catalog = client.get("/api/catalog")
    build = client.get("/api/build-info")
    assert catalog.status_code == 200
    assert build.status_code == 200
    assert build.json()["status"] == "RUNTIME_OBSERVED"
    assert build.json()["catalog_records"] == 40
    assert len(build.json()["release_manifest_sha256"]) == 64
    assert build.json()["receipt_persistence"] == "NOT_CONFIGURED"


def test_frontier_receipt_scope_is_fail_closed():
    valid = client.post(
        "/api/frontier/verify",
        json={
            "receipt": {
                "status": "MEASURED_LOCAL",
                "limitations": ["Browser experiment; no production claim."],
                "metrics": {"coverage": 0.5},
            }
        },
    )
    assert valid.status_code == 200
    assert valid.json()["verification_status"] == "VERIFIED_STRUCTURE"
    assert valid.json()["persistence"] == "NOT_PERSISTED"

    overclaim = client.post(
        "/api/frontier/verify",
        json={"status": "PRODUCTION_PROVEN", "limitations": ["none"]},
    )
    assert overclaim.status_code == 422
    assert overclaim.json()["detail"] == "STATUS_MUST_BE_MEASURED_LOCAL"


def test_only_allowlisted_static_assets_are_served():
    index = client.get("/")
    assert index.status_code == 200
    assert "backend-status.js" in index.text
    assert client.get("/frontier-worker.js").status_code == 200
    assert client.get("/server.py").status_code == 404
    assert client.get("/.git/config").status_code == 404


def test_frontier_receipt_rejects_ambiguous_json_numbers_and_keys():
    ambiguous = (
        '{"receipt":{"status":"PRODUCTION_PROVEN","status":"MEASURED_LOCAL","limitations":["bounded"]}}',
        '{"receipt":{"status":"MEASURED_LOCAL","limitations":["bounded"],"metrics":{"score":NaN}}}',
        '{"receipt":{"status":"MEASURED_LOCAL","limitations":["bounded"],"metrics":{"score":Infinity}}}',
        '{"receipt":{"status":"MEASURED_LOCAL","limitations":["bounded"],"metrics":{"score":-Infinity}}}',
        '{"receipt":{"status":"MEASURED_LOCAL","limitations":["bounded"],"metrics":{"score":1e999}}}',
    )
    for body in ambiguous:
        response = client.post(
            "/api/frontier/verify",
            content=body,
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "INVALID_JSON"


def test_frontier_receipt_retains_finite_json_numbers():
    response = client.post(
        "/api/frontier/verify",
        content='{"receipt":{"status":"MEASURED_LOCAL","limitations":["bounded"],"metrics":{"score":1e3}}}',
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 200
    assert response.json()["verification_status"] == "VERIFIED_STRUCTURE"


def test_frontier_receipt_stream_stops_at_limit_without_consuming_tail():
    class ChunkedRequest:
        async def stream(self):
            yield b"x" * MAX_BODY_BYTES
            yield b"x"
            raise AssertionError("oversized stream must stop before reading its tail")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(verify_frontier_receipt(ChunkedRequest()))
    assert exc.value.status_code == 413
    assert exc.value.detail == "REQUEST_BODY_TOO_LARGE"


def test_frontier_receipt_stream_accepts_exact_limit():
    payload = json.dumps({"status": "MEASURED_LOCAL", "limitations": ["bounded"]}).encode()
    payload += b" " * (MAX_BODY_BYTES - len(payload))

    class ChunkedRequest:
        async def stream(self):
            yield payload[:17]
            yield payload[17:]

    result = asyncio.run(verify_frontier_receipt(ChunkedRequest()))
    assert result["verification_status"] == "VERIFIED_STRUCTURE"
