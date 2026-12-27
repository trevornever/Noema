"""Fail-closed Keycloak-compatible OAuth token introspection and session scoping."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException, Request

from .config import Settings

_MAX_TOKEN_LENGTH = 16384
_MAX_RESPONSE_BYTES = 65536
_BEARER = re.compile(r"(?i:Bearer) ([A-Za-z0-9._~+/-]+=*)", re.ASCII)


def _https_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return (
            url.scheme == "https" and bool(url.hostname)
            and url.username is None and url.password is None
            and (url.port is None or 1 <= url.port <= 65535)
            and not url.query and not url.fragment
            and not any(ch.isspace() for ch in value)
        )
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class AuthConfig:
    issuer: str
    introspection_url: str
    client_id: str
    client_secret: str = field(repr=False)
    audience: str

    @classmethod
    def from_settings(cls, settings: Settings) -> AuthConfig | None:
        values = (
            settings.auth_issuer, settings.auth_introspection_url,
            settings.auth_client_id, settings.auth_client_secret,
            settings.auth_audience,
        )
        if settings.auth_mode == "local":
            if any(values):
                raise ValueError("OIDC settings require NOEMA_AUTH_MODE=oidc")
            return None
        if settings.auth_mode != "oidc":
            raise ValueError("NOEMA_AUTH_MODE must be local or oidc")
        if not all(value and value.strip() == value for value in values):
            raise ValueError("OIDC mode requires issuer, introspection URL, client ID, secret and audience")
        if not _https_url(values[0]) or not _https_url(values[1]):
            raise ValueError("OIDC issuer and introspection URL must be HTTPS URLs without credentials, query or fragment")
        return cls(*values)


@dataclass(frozen=True, slots=True)
class Principal:
    issuer: str
    subject: str

    def storage_session_id(self, public_id: str) -> str:
        # The colon is intentionally outside ID_PATTERN. No unauthenticated API
        # client can request or create this namespace, even by guessing its hash.
        # JSON framing avoids ambiguity between issuer, subject and public ID.
        material = json.dumps(
            ["noema:oidc:v1", self.issuer, self.subject, public_id],
            ensure_ascii=True, separators=(",", ":"),
        ).encode("ascii")
        return "oidc:" + hashlib.sha256(material).hexdigest()


def storage_session_id(principal: Principal | None, public_id: str) -> str:
    return public_id if principal is None else principal.storage_session_id(public_id)


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401, detail="Valid access token required",
        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
    )


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=503, detail="Identity provider unavailable",
        headers={"Cache-Control": "no-store"},
    )


async def authenticate(
    request: Request, config: AuthConfig, client: httpx.AsyncClient
) -> Principal:
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or len(headers[0]) > _MAX_TOKEN_LENGTH + 7:
        raise _unauthorized()
    match = _BEARER.fullmatch(headers[0])
    if match is None:
        raise _unauthorized()
    token = match.group(1)
    try:
        async with asyncio.timeout(6.0):
            async with client.stream(
                "POST", config.introspection_url,
                data={
                    "token": token, "token_type_hint": "access_token",
                    "client_id": config.client_id, "client_secret": config.client_secret,
                },
                headers={"Accept": "application/json"},
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise _unavailable()
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > _MAX_RESPONSE_BYTES:
                        raise _unavailable()
                    raw.extend(chunk)
        claims = json.loads(raw)
    except (TimeoutError, httpx.HTTPError, ValueError, RecursionError):
        # Never log tokens, credentials, response bodies, or URLs supplied by
        # an upstream error. A failed identity service cannot authorize a call.
        raise _unavailable() from None

    if not isinstance(claims, dict) or claims.get("active") is not True:
        raise _unauthorized()
    subject = claims.get("sub")
    audience = claims.get("aud")
    expires = claims.get("exp")
    not_before = claims.get("nbf", 0)
    now = time.time()
    # Keycloak introspects refresh tokens too. Require the explicit access-token
    # type, audience, issuer, stable subject, and valid lifetime.
    if (
        claims.get("typ") != "Bearer"
        or claims.get("iss") != config.issuer
        or not isinstance(subject, str) or not subject.strip() or len(subject) > 1024
        or not (
            audience == config.audience
            or isinstance(audience, list)
            and all(isinstance(item, str) for item in audience)
            and config.audience in audience
        )
        or type(expires) is not int or expires <= now
        or type(not_before) is not int or not_before > now
    ):
        raise _unauthorized()
    return Principal(config.issuer, subject)
