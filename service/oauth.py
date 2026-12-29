"""An opt-in, read-only OAuth protected resource with pinned verification keys.

The external authorization server owns login, consent, PKCE, grants and refresh.
No issuer, client or verification key is selected from request metadata.
"""

import re
from typing import Literal
from urllib.parse import urlsplit

import jwt
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.routes import create_protected_resource_routes
from pydantic import AnyHttpUrl, Field
from starlette.requests import HTTPConnection

from .domain import Permissions, Registry, Strict

SCOPE = "datasets:read"
METADATA = "/.well-known/oauth-protected-resource/mcp"


class SigningKey(Strict):
    kid: str = Field(min_length=1, max_length=256)
    kty: Literal["RSA"]
    alg: Literal["RS256"]
    use: Literal["sig"]
    key_ops: list[Literal["verify"]] = Field(
        default_factory=lambda: ["verify"], min_length=1, max_length=1
    )
    n: str = Field(pattern="^[A-Za-z0-9_-]{342,1366}$")
    e: str = Field(pattern="^[A-Za-z0-9_-]{1,12}$")


class Policy(Strict):
    resource: str
    issuer: str
    owner_subject: str = Field(min_length=1, max_length=255)
    clients: dict[str, list[str]] = Field(min_length=1, max_length=32)
    keys: list[SigningKey] = Field(min_length=1, max_length=8)
    max_access_seconds: int = Field(default=600, ge=60, le=3600)
    issued_after: int = Field(default=0, ge=0)
    revoked_ids: list[str] = Field(default_factory=list, max_length=256)


class ReaderConfig(Registry):
    oauth: Policy


def _https(value):
    # Exact HTTPS endpoints, including the issuer path. Do not normalize aliases.
    if not re.fullmatch(
        r"https://[a-z0-9.-]+(?::[1-9][0-9]{0,4})?(?:/|(?:/[A-Za-z0-9_.~-]+)+)", value
    ):
        raise ValueError("Expected a canonical HTTPS endpoint")
    url = urlsplit(value)
    if any(part in (".", "..") for part in url.path.split("/")):
        raise ValueError("Unexpected path")
    if str(AnyHttpUrl(value)) != value:
        raise ValueError("Non-canonical endpoint")
    return url


def challenge(origin, error=None):
    value = f'Bearer resource_metadata="{origin}{METADATA}", scope="{SCOPE}"'
    if error:
        value += f', error="{error}"'
    return {"WWW-Authenticate": value, "Cache-Control": "no-store"}


class OwnerReader:
    def __init__(self, config: ReaderConfig, hosts: set[str]):
        self.policy = p = config.oauth
        resource = _https(p.resource)
        _https(p.issuer)
        if resource.path != "/mcp" or {resource.netloc} != hosts:
            raise ValueError("Resource must match the single configured host")
        self.origin = "https://" + resource.netloc
        if p.issuer.rstrip("/") == self.origin:
            raise ValueError("Use an independent authorization server")
        self.keys = {}
        for item in p.keys:
            key = jwt.PyJWK.from_dict(item.model_dump(), algorithm="RS256").key
            if key.key_size < 2048 or item.kid in self.keys:
                raise ValueError("Invalid signing key")
            self.keys[item.kid] = key
        names = {entry.dataset for entry in config.datasets}
        self.grants = {}
        for client, allowed in p.clients.items():
            if not client.strip() or not allowed or not set(allowed) <= names:
                raise ValueError("Unbound reader")
            self.grants[client] = Permissions(read=allowed, publish=[])
        self.backend = BearerAuthBackend(
            self, resource_server_url=AnyHttpUrl(p.resource)
        )
        self.routes = create_protected_resource_routes(
            AnyHttpUrl(p.resource),
            [AnyHttpUrl(p.issuer)],
            scopes_supported=[SCOPE],
            resource_name="Dataset reader",
        )

    def challenge(self, error=None):
        return challenge(self.origin, error)

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token or len(token) > 16384:
            return None
        p = self.policy
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or any(
                k in header for k in ("crit", "jku", "jwk", "x5u")
            ):
                return None
            key = self.keys[header["kid"]]
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=p.issuer,
                audience=p.resource,
                options={"require": ["exp", "iat", "iss", "aud", "sub", "jti"]},
            )
            kind = header.get("typ", "").lower()
            if kind not in ("at+jwt", "application/at+jwt") and not (
                kind == "jwt" and claims.get("typ") == "Bearer"
            ):
                return None
            if (
                claims["aud"] not in (p.resource, [p.resource])
                or claims["sub"] != p.owner_subject
            ):
                return None
            if kind != "jwt" and "client_id" not in claims:
                return None
            client = claims.get("client_id", claims.get("azp"))
            if client not in self.grants or claims.get("azp", client) != client:
                return None
            if not claims["jti"] or claims["jti"] in p.revoked_ids:
                return None
            if any(type(claims[k]) is not int for k in ("iat", "exp")):
                return None
            if (
                claims["iat"] <= p.issued_after
                or not 0 < claims["exp"] - claims["iat"] <= p.max_access_seconds
            ):
                return None
            scopes = claims.get("scope", "")
            if not isinstance(scopes, str):
                return None
            return AccessToken(
                token=token,
                client_id=client,
                resource=p.resource,
                scopes=scopes.split(" "),
                expires_at=claims["exp"],
                subject=p.owner_subject,
            )
        except (
            jwt.PyJWTError,
            KeyError,
            ValueError,
            TypeError,
            AttributeError,
            OverflowError,
            RecursionError,
        ):
            return None

    async def authenticate(self, scope) -> Permissions | None:
        result = await self.backend.authenticate(HTTPConnection(scope))
        if result is None:
            return None
        credentials, user = result
        if SCOPE not in credentials.scopes:
            raise PermissionError("Insufficient scope")
        return self.grants[user.access_token.client_id]
