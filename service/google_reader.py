"""Optional fixed-client, owner-only Google reader for isolated qualification."""

import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from hub_google_auth import (
    BoundRequest,
    FirestoreOneTimeClaims,
    OwnerExchange,
    SingleUseGoogleProvider,
)
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import Field, SecretStr
from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse

from service.app import create_app
from service.cloud import FirestoreStore as Snapshots
from service.domain import Datasets, Permissions, Registry, strict_json
from service.oauth import METADATA, SCOPE, _https, challenge


@dataclass(frozen=True)
class PublicClient:
    resource: str
    client_id: str
    redirect: str
    google_audience: str
    owner_subject: str
    readable: tuple[str, ...]
    issued_after: int = 0

    def __post_init__(self):
        if (
            _https(self.resource).path != "/mcp"
            or not _https(self.redirect).hostname
            or not all(
                x and x == x.strip()
                for x in [self.client_id, self.owner_subject, self.google_audience]
            )
            or not self.readable
            or "*" in self.redirect
            or self.issued_after < 0
        ):
            raise ValueError("Invalid fixed client configuration")


class Provider(OwnerExchange, SingleUseGoogleProvider):
    def __init__(self, profile, *, secret, signing, store, claims, http):
        self.profile = profile
        self.origin = profile.resource.removesuffix("/mcp")
        if not all((secret, signing, store, claims, http)):
            raise ValueError("Missing dependencies")
        super().__init__(
            base_url=self.origin,
            resource_base_url=self.origin,
            client_id=profile.google_audience,
            client_secret=secret,
            jwt_signing_key=signing,
            one_time_claims=claims,
            client_storage=store,
            http_client=http,
            require_authorization_consent=True,
            enable_cimd=False,
            forward_resource=False,
            allowed_client_redirect_uris=[profile.redirect],
            required_scopes=["openid"],
            valid_scopes=[SCOPE],
            extra_authorize_params={"scope": "openid"},
            fastmcp_access_token_expiry_seconds=600,
        )
        self.client_registration_options.enabled = False
        self.owner_check = self.check_owner

    def check_owner(self, access):
        if (
            access
            and access.subject == self.profile.owner_subject
            and access.claims.get("sub") == self.profile.owner_subject
            and access.claims.get("aud") == self.profile.google_audience
            and "openid" in access.scopes
            and access.expires_at > time.time()
        ):
            return access
        return None

    @property
    def scopes_supported(self):
        return [SCOPE]

    def _prepare_scopes_for_token_exchange(self, scopes):
        return ["openid"]

    def _prepare_scopes_for_upstream_refresh(self, scopes):
        return ["openid"]

    def _translate_scopes_from_idp(self, scopes):
        if "openid" not in scopes and scopes != [SCOPE]:
            raise ValueError("Missing identity scope")
        return [SCOPE]

    async def load_refresh_token(self, client, refresh_token):
        try:
            fields = self.jwt_issuer.verify_token(
                refresh_token, expected_token_use="refresh"
            )
            if (
                fields["client_id"] != self.profile.client_id
                or fields["iat"] <= self.profile.issued_after
            ):
                return None
        except Exception:  # noqa: BLE001 -- fail closed without reflecting identity details
            return None
        return await super().load_refresh_token(client, refresh_token)

    async def _try_transparent_refresh(self, upstream_token_set):
        raise ValueError("Explicit client refresh required")

    async def get_client(self, client_id):
        if client_id == self.profile.client_id:
            return OAuthClientInformationFull(
                client_id=client_id,
                scope=SCOPE,
                client_name="Dataset reader",
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                redirect_uris=[self.profile.redirect],
                token_endpoint_auth_method="none",
            )
        return None

    async def _handle_idp_callback(self, request):
        def reject():
            return JSONResponse({"error": "invalid_request"}, 400)

        query = request.query_params
        if (
            query.get("error")
            or len(query.getlist("code")) != 1
            or len(query.getlist("state")) != 1
        ):
            return reject()
        key = query["state"]
        record = await self._transaction_store.get(key=key)
        if (
            not record
            or record.created_at <= self.profile.issued_after
            or record.client_id != self.profile.client_id
            or record.client_redirect_uri != self.profile.redirect
            or record.resource != self.profile.resource
        ):
            return reject()
        if not record.consent_token or not self._verify_consent_binding_cookie(
            request, key, record.consent_token
        ):
            return JSONResponse({"error": "access_denied"}, 403)
        if not await self.one_time_claims.consume(
            "idp-callback", key, int(record.created_at) + 600
        ):
            return reject()
        result = await super()._handle_idp_callback(request)
        return result if result.status_code == 302 else reject()


class Reader:
    def __init__(self, provider, data):
        self.provider = provider
        p = provider.profile
        if not set(p.readable) <= set(data.sources):
            raise ValueError("Unbound grants")
        self.permissions = Permissions(read=list(p.readable), publish=[])
        routes = provider.get_routes("/mcp")
        self.routes = [r for r in routes if r.path == METADATA]
        if len(self.routes) != 1:
            raise RuntimeError("Resource discovery unavailable")
        names = {
            "/.well-known/oauth-authorization-server",
            "/authorize",
            "/token",
            "/auth/callback",
            "/consent",
        }
        self.paths = names
        selected = [r for r in routes if r.path in names]
        if {r.path for r in selected} != names:
            raise RuntimeError("Incomplete authorization server")
        for route in selected:
            if route.path in ("/authorize", "/token"):
                route.app = BoundRequest(
                    route.app,
                    p,
                    p.resource,
                    route.path == "/authorize",
                    public_client=True,
                    scopes=(SCOPE,),
                    require_resource=True,
                )
        self.auth = Starlette(routes=selected)
        self.auth.router.redirect_slashes = False
        self.host = _https(p.resource).netloc
        self.app = create_app(data, {self.host}, reader=self)

    def challenge(self, error=None):
        return challenge(self.provider.origin, error)

    async def authenticate(self, scope):
        auth = Request(scope).headers.get("authorization", "")
        if not re.fullmatch(r"(?i:Bearer) [A-Za-z0-9_.-]{16,8192}", auth):
            return None
        token = auth[7:]
        try:
            claims = self.provider.jwt_issuer.verify_token(token)
            if (
                claims["client_id"] != self.provider.profile.client_id
                or claims["aud"] != self.provider.profile.resource
                or claims["scope"] != SCOPE
                or claims["iat"] <= self.provider.profile.issued_after
                or not 0 < claims["exp"] - claims["iat"] <= 600
            ):
                return None
            if (
                self.provider.check_owner(await self.provider.load_access_token(token))
                is not None
            ):
                return self.permissions
        except Exception:  # noqa: BLE001 -- fail closed without reflecting identity details
            return None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in self.paths:
            return await self.app(scope, receive, send)
        req = Request(scope, receive)
        origins = req.headers.getlist("origin")
        if req.headers.getlist("host") != [self.host] or (
            origins and origins != [self.provider.origin]
        ):
            return await JSONResponse({"error": "forbidden"}, 403)(scope, receive, send)
        if len(scope["query_string"]) > 8192:
            return await JSONResponse({"error": "too_long"}, 413)(scope, receive, send)
        if req.method == "POST":
            body = bytearray()
            async for part in req.stream():
                body.extend(part)
                if len(body) > 16384:
                    return await JSONResponse({"error": "too_long"}, 413)(
                        scope, receive, send
                    )

            async def replay():
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            receive = replay

        async def secure(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                # Keep the browser's own Origin on the consent form POST.
                headers["Referrer-Policy"] = (
                    "strict-origin" if req.url.path == "/consent" else "no-referrer"
                )
            await send(message)

        return await self.auth(scope, receive, secure)


class Configuration(Registry):
    resource: str
    client_id: str
    redirect: str
    google_audience: str
    owner_subject: str
    google_secret: SecretStr
    signing_key: SecretStr
    storage_key: SecretStr
    issued_after: int = Field(default=0, ge=0)

    def profile(self):
        from cryptography.fernet import Fernet

        keys = (
            self.google_secret.get_secret_value(),
            self.signing_key.get_secret_value(),
            self.storage_key.get_secret_value(),
        )
        if len(set(keys)) != 3 or len(keys[0]) < 16 or len(keys[1]) < 43:
            raise ValueError("Separate secrets required")
        Fernet(keys[2].encode())
        return PublicClient(
            self.resource,
            self.client_id,
            self.redirect,
            self.google_audience,
            self.owner_subject,
            tuple(d.dataset for d in self.datasets),
            self.issued_after,
        )


def validate(env):
    if (
        env.get("HUB_MODE") != "google-reader"
        or env.get("HUB_STORE") != "firestore"
        or not env.get("K_SERVICE")
        or not env.get("HUB_PROJECT")
        or any(
            k in env
            for k in ("FIRESTORE_EMULATOR_HOST", "GOOGLE_APPLICATION_CREDENTIALS")
        )
    ):
        raise ValueError("Isolated Cloud Run reader required")
    db = env["HUB_DATABASE"]
    auth_db = env["HUB_AUTH_DATABASE"]
    if db == auth_db or not all(
        re.fullmatch(r"[a-z][a-z0-9-]{2,60}[a-z0-9]", k) for k in (db, auth_db)
    ):
        raise ValueError("Choose two distinct named databases")
    cfg = Configuration.model_validate(
        strict_json(Path(env["HUB_CONFIG"]).read_bytes())
    )
    if cfg.profile().resource != "https://" + env["HUB_HOSTS"] + "/mcp":
        raise ValueError("Unexpected resource")
    return cfg


def encrypted_store(state, key):
    """Use a dedicated auth database and keep the data store read-only."""
    from cryptography.fernet import Fernet
    from key_value.aio._utils.sanitization import AlwaysHashStrategy
    from key_value.aio.stores.firestore import FirestoreStore
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
    from key_value.aio.wrappers.prefix_collections import PrefixCollectionsWrapper

    storage = FirestoreStore(
        client=state,
        key_sanitization_strategy=AlwaysHashStrategy(),
        collection_sanitization_strategy=AlwaysHashStrategy(),
    )
    return FernetEncryptionWrapper(
        PrefixCollectionsWrapper(storage, "oauth-v1"),
        fernet=Fernet(key),
    )


def build(env):
    from http.cookiejar import CookieJar, DefaultCookiePolicy

    import httpx2
    from google.cloud.firestore import AsyncClient, Client

    cfg = validate(env)
    profile = cfg.profile()
    client = Client(project=env["HUB_PROJECT"], database=env["HUB_DATABASE"])
    state = AsyncClient(project=env["HUB_PROJECT"], database=env["HUB_AUTH_DATABASE"])
    sealed = encrypted_store(state, cfg.storage_key.get_secret_value().encode())
    http = httpx2.AsyncClient(
        timeout=10,
        trust_env=False,
        follow_redirects=False,
        cookies=CookieJar(DefaultCookiePolicy(allowed_domains=())),
    )
    provider = Provider(
        profile,
        secret=cfg.google_secret.get_secret_value(),
        signing=cfg.signing_key.get_secret_value(),
        store=sealed,
        claims=FirestoreOneTimeClaims(state, collection="redeemed_v1"),
        http=http,
    )
    api = Reader(provider, Datasets(cfg, Snapshots(client)))

    async def app(scope, receive, send):
        if scope["type"] != "lifespan":
            return await api(scope, receive, send)
        try:
            await api(scope, receive, send)
        finally:
            await http.aclose()
            state.close()
            client.close()

    return app


def main():
    import uvicorn

    logging.disable(logging.CRITICAL)
    try:
        api = build(os.environ)
        port = int(os.environ.get("PORT", "8080"))
        if not 0 < port < 65536:
            raise ValueError
    except Exception:  # noqa: BLE001 -- fail closed without reflecting identity details
        raise SystemExit(
            "Invalid reader configuration or unavailable identity"
        ) from None
    uvicorn.run(
        api,
        host="0.0.0.0",
        port=port,
        proxy_headers=False,
        access_log=False,
        ws="none",
        log_level="critical",
        server_header=False,
    )


if __name__ == "__main__":
    main()
