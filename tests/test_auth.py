from __future__ import annotations

import os
import time
import uuid
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from noema.app import create_app
from noema.auth import Principal
from noema.config import Settings

ISSUER = "https://identity.example/realms/noema"
AUDIENCE = "noema-api"
ENDPOINT = ISSUER + "/protocol/openid-connect/token/introspect"
ALICE = {"Authorization": "Bearer alice-token"}
BOB = {"Authorization": "Bearer bob-token"}


def local_settings(path: Path, dsn: str = "") -> Settings:
    return Settings(
        db_path=str(path), database_url=dsn, auth_mode="local",
        auth_issuer="", auth_introspection_url="", auth_client_id="",
        auth_client_secret="", auth_audience="", llm_api_key="", llm_mock_mode=True,
        image_api_key="", mock_token_delay_cocreate=0, mock_token_delay_synthesis=0,
        mock_image_delay_cocreate=0, mock_image_delay_synthesis=0, keepalive_s=0.05,
    )


def oidc_settings(path: Path, dsn: str = "") -> Settings:
    return replace(
        local_settings(path, dsn), auth_mode="oidc", auth_issuer=ISSUER,
        auth_introspection_url=ENDPOINT, auth_client_id="noema-api",
        auth_client_secret="test-secret", auth_audience=AUDIENCE,
    )


def claims(subject: str, **overrides: object) -> dict[str, object]:
    return {
        "active": True, "iss": ISSUER, "sub": subject, "typ": "Bearer",
        "aud": [AUDIENCE], "exp": int(time.time()) + 300, **overrides,
    }


def identity(req: httpx.Request) -> httpx.Response:
    assert req.url == ENDPOINT and req.method == "POST"
    form = parse_qs(req.content.decode())
    assert form["client_id"] == ["noema-api"]
    assert form["client_secret"] == ["test-secret"]
    assert form["token_type_hint"] == ["access_token"]
    token = form["token"][0]
    if token in {"alice-token", "alice-renewed-token"}:
        return httpx.Response(200, json=claims("alice"))
    if token == "bob-token":
        return httpx.Response(200, json=claims("bob"))
    return httpx.Response(200, json={"active": False})


def turn(
    client: TestClient, session: str, prompt: str, headers: dict[str, str],
    parent: str | None = None,
) -> str:
    response = client.post(
        "/api/v1/stream", headers=headers, json={
            "session_id": session, "mode": "cocreate", "prompt": prompt, "parent_id": parent,
        },
    )
    assert response.status_code == 200, response.text
    from json import loads
    meta = loads(response.text.splitlines()[1].removeprefix("data: "))
    assert meta["session_id"] == session
    assert "event: done" in response.text
    return meta["node_id"]


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_sessions_are_isolated_across_users_and_local_mode(tmp_path: Path, backend: str) -> None:
    dsn = os.getenv("TEST_POSTGRES_DSN", "") if backend == "postgres" else ""
    if backend == "postgres" and not dsn:
        pytest.skip("TEST_POSTGRES_DSN not configured")
    db = tmp_path / "noema.db"
    session = "test_" + uuid.uuid4().hex
    tree = f"/api/v1/sessions/{session}/tree"
    export = f"/api/v1/sessions/{session}/export"
    with TestClient(create_app(local_settings(db, dsn))) as client:
        legacy = turn(client, session, "legacy-private", {})
    with TestClient(create_app(oidc_settings(db, dsn), auth_transport=httpx.MockTransport(identity))) as client:
        assert client.get("/").status_code == 403
        assert set(client.get("/api/v1/health").json()) == {"status", "version", "db"}
        assert client.get(tree).status_code == 401
        assert client.get(export).status_code == 401
        assert client.post("/api/v1/stream", json={"mode": "cocreate", "prompt": "x"}).status_code == 401
        assert client.get(tree, headers=ALICE).json()["node_count"] == 0
        assert client.get(export, headers=ALICE).status_code == 404
        alice = turn(client, session, "alice-private", ALICE)
        assert client.get(tree, headers=BOB).json()["node_count"] == 0
        assert client.get(export, headers=BOB).status_code == 404
        for prohibited_parent, headers in [(alice, BOB), (legacy, ALICE)]:
            assert client.post("/api/v1/stream", headers=headers, json={
                "session_id": session, "parent_id": prohibited_parent,
                "mode": "cocreate", "prompt": "forbidden",
            }).status_code == 404
        bob = turn(client, session, "bob-private", BOB)
        alice_child = turn(client, session, "alice-child", ALICE, alice)
        alice_tree = client.get(tree, headers=ALICE)
        assert alice_tree.headers["Cache-Control"] == "no-store"
        assert {n["node_id"] for n in alice_tree.json()["nodes"]} == {alice, alice_child}
        assert all(n["session_id"] == session for n in alice_tree.json()["nodes"])
        assert [n["node_id"] for n in client.get(tree, headers=BOB).json()["nodes"]] == [bob]
        assert "alice-private" in client.get(export, headers=ALICE).text
        assert "alice-private" not in client.get(export, headers=BOB).text
        assert "legacy-private" not in client.get(export, headers=ALICE).text
        assert client.get(tree, headers={"Authorization": "Bearer alice-renewed-token"}).json()["node_count"] == 2
    with TestClient(create_app(oidc_settings(db, dsn), auth_transport=httpx.MockTransport(identity))) as client:
        assert client.get(tree, headers=ALICE).json()["node_count"] == 2
    with TestClient(create_app(local_settings(db, dsn))) as client:
        assert [n["node_id"] for n in client.get(tree).json()["nodes"]] == [legacy]
        internal = Principal(ISSUER, "alice").storage_session_id(session)
        assert client.get(f"/api/v1/sessions/{internal}/tree").status_code == 422
        assert client.post("/api/v1/stream", json={
            "session_id": internal, "mode": "cocreate", "prompt": "forbidden",
        }).status_code == 422


@pytest.mark.parametrize("override", [
    {"active": False}, {"active": 1}, {"iss": "https://wrong.example"},
    {"sub": ""}, {"sub": 1}, {"aud": ["other-api"]}, {"aud": [AUDIENCE, 7]},
    {"typ": "Refresh"}, {"typ": "ID"}, {"typ": None},
    {"exp": 0}, {"exp": True}, {"exp": float("inf")}, {"nbf": 2**62},
])
def test_invalid_claims_are_rejected(tmp_path: Path, override: dict[str, object]) -> None:
    # Direct encoding permits a non-finite claim to exercise strict type checks.
    import json
    def upstream(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(claims("alice", **override)))
    with TestClient(create_app(oidc_settings(tmp_path / "db"), auth_transport=httpx.MockTransport(upstream))) as client:
        response = client.get("/api/v1/sessions/s/tree", headers=ALICE)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("status, body", [
    (302, b""), (401, b""), (500, b""), (200, b"not json"), (200, b"x" * 65537),
])
def test_provider_failure_fails_closed(tmp_path: Path, status: int, body: bytes) -> None:
    def upstream(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=body)
    with TestClient(create_app(oidc_settings(tmp_path / "db"), auth_transport=httpx.MockTransport(upstream))) as client:
        assert client.get("/api/v1/sessions/s/tree", headers=ALICE).status_code == 503


def test_malformed_headers_never_contact_identity_provider(tmp_path: Path) -> None:
    def upstream(_: httpx.Request) -> httpx.Response:
        pytest.fail("Malformed authorization reached identity provider")
    with TestClient(create_app(oidc_settings(tmp_path / "db"), auth_transport=httpx.MockTransport(upstream))) as client:
        for headers in [
            [], [("Authorization", "Basic abc")], [("Authorization", "Bearer")],
            [("Authorization", "Bearer x"), ("Authorization", "Bearer y")],
            [("Authorization", "Bearer " + "x" * 16385)],
        ]:
            assert client.get("/api/v1/sessions/s/tree", headers=headers).status_code == 401


def test_partial_or_insecure_configuration_fails_at_startup(tmp_path: Path) -> None:
    base = oidc_settings(tmp_path / "db")
    for invalid in [
        replace(base, auth_mode="local"), replace(base, auth_mode="invalid"),
        replace(base, auth_client_secret=""), replace(base, auth_introspection_url="http://identity.example"),
        replace(base, auth_issuer="https://user:pass@identity.example"),
    ]:
        with pytest.raises(ValueError):
            create_app(invalid)
    assert "test-secret" not in repr(base)


def test_blank_mock_mode_keeps_automatic_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MOCK_MODE", " ")
    assert Settings().llm_mock_mode is None
