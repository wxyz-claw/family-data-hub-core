"""Atomic one-time redemption around the maintained provider's token exchange.

The provider owns OAuth validation and issuance. Firestore's create precondition
closes the get/delete race between concurrent workers before issuance starts.
"""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timezone
from typing import Any, Protocol
from urllib.parse import parse_qs

from fastmcp.server.auth.providers.google import GoogleProvider
from google.api_core.exceptions import AlreadyExists
from mcp.server.auth.provider import TokenError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class OneTimeClaims(Protocol):
    async def consume(self, kind: str, value: str, expires_at: int | None) -> bool: ...


class FirestoreOneTimeClaims:
    def __init__(self, client: Any, *, collection: str):
        self.client = client
        self.collection = collection

    async def consume(self, kind: str, value: str, expires_at: int | None) -> bool:
        now = time.time()
        if expires_at is not None and expires_at <= now:
            return False
        key = hashlib.sha256((kind + "\0" + value).encode()).hexdigest()
        document = self.client.collection(self.collection).document(key)
        try:
            # create() is atomic and fails if any instance already redeemed this
            # credential. Raw codes/tokens never appear in document keys/values.
            await document.create(
                {
                    "kind": kind,
                    "consumed_at": datetime.now(timezone.utc),
                    "expires_at": datetime.fromtimestamp(
                        expires_at or now + 366 * 86400, timezone.utc
                    ),
                }
            )
        except AlreadyExists:
            return False
        return True


class SingleUseGoogleProvider(GoogleProvider):
    def __init__(self, *, one_time_claims: OneTimeClaims, **kwargs: Any):
        self.one_time_claims = one_time_claims
        super().__init__(**kwargs)

    async def exchange_authorization_code(
        self, client: Any, authorization_code: Any
    ) -> Any:
        # The SDK verifies client binding, redirect URI and PKCE before invoking
        # this hook. Do not consume a code during load/validation.
        if not await self.one_time_claims.consume(
            "authorization-code", authorization_code.code, authorization_code.expires_at
        ):
            raise TokenError(
                "invalid_grant", "Authorization code was already used or expired"
            )
        return await super().exchange_authorization_code(client, authorization_code)

    async def exchange_refresh_token(
        self, client: Any, refresh_token: Any, scopes: list[str]
    ) -> Any:
        if not await self.one_time_claims.consume(
            "refresh-token", refresh_token.token, refresh_token.expires_at
        ):
            raise TokenError(
                "invalid_grant", "Refresh token was already used or expired"
            )
        return await super().exchange_refresh_token(client, refresh_token, scopes)


class OwnerExchange:
    """Place before SingleUseGoogleProvider in the method resolution order.

    The host supplies a fixed profile.client_id and an owner_check returning
    a principal on success or None on failure. Check the owner again at use.
    """

    async def exchange_authorization_code(
        self, client: Any, authorization_code: Any
    ) -> Any:
        # The SDK has checked client, redirect and PKCE. Reject an unrelated
        # Google account before it can receive a downstream grant or leave a
        # long-lived upstream token mapping. Keep the one-time redemption gate.
        code = await self._code_store.get(key=authorization_code.code)
        if (
            code is None
            or code.client_id != self.profile.client_id
            or not self.owner_check
        ):
            raise TokenError("invalid_grant", "Invalid authorization")
        try:
            access = await self._token_validator.verify_token(
                code.idp_tokens["access_token"]
            )
        except Exception:  # noqa: BLE001 -- fail closed without reflecting identity details
            access = None
        if self.owner_check(access) is None:
            await self._code_store.delete(key=authorization_code.code)
            raise TokenError("invalid_grant", "Owner authorization required")
        return await super().exchange_authorization_code(client, authorization_code)

    async def exchange_refresh_token(
        self, client: Any, refresh_token: Any, scopes: list[str]
    ) -> Any:
        if not self.owner_check:
            raise TokenError("invalid_grant", "Owner authorization required")
        result = await super().exchange_refresh_token(client, refresh_token, scopes)
        # Rotation consumes a one-time claim. Retry only the read of the same
        # rotated access token, never the exchange or a confirmed mismatch.
        for _ in range(2):
            try:
                access = await self.load_access_token(result.access_token)
            except Exception:  # noqa: BLE001, S112 -- retry only opaque identity verification once
                continue
            if access is not None:
                if self.owner_check(access) is not None:
                    return result
                break
        raise TokenError("invalid_grant", "Owner authorization required")


class BoundRequest:
    """Check the exact wire values before FastMCP applies URL normalization."""

    def __init__(
        self,
        app: ASGIApp,
        profile: Any,
        resource: str,
        authorize: bool,
        *,
        public_client: bool,
        scopes: tuple[str, ...],
        require_resource: bool,
    ):
        self.app = app
        self.profile = profile
        self.resource = resource
        self.authorize = authorize
        self.public_client = public_client
        self.scopes = scopes
        self.require_resource = require_resource

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        # The application body cap runs before these routes.
        raw = scope["query_string"]
        if request.method == "POST":
            content_type = (
                request.headers.get("content-type", "").partition(";")[0].strip()
            )
            if raw or content_type.lower() != "application/x-www-form-urlencoded":
                await JSONResponse({"error": "invalid_request"}, 400)(
                    scope, receive, send
                )
                return
            raw = await request.body()
            original_receive = receive
            sent = False

            async def replay() -> Message:
                nonlocal sent
                if sent:
                    return await original_receive()
                sent = True
                return {"type": "http.request", "body": raw, "more_body": False}

            receive = replay
        try:
            fields = parse_qs(
                raw.decode("utf-8"), keep_blank_values=True, max_num_fields=64
            )
        except ValueError:
            fields = {}
        # A dedicated issuer has exactly one resource even for clients omitting
        # the optional resource parameter. An explicit resource must match it.
        if self.public_client and (
            "authorization" in request.headers
            or {
                "client_secret",
                "client_assertion",
                "client_assertion_type",
            }.intersection(fields)
            or (
                not self.authorize
                and fields.get("grant_type") == ["authorization_code"]
                and not re.fullmatch(
                    r"[a-zA-Z0-9._~-]{43,128}", fields.get("code_verifier", [""])[0]
                )
            )
            or (
                self.authorize
                and (
                    not fields.get("state", [""])[0]
                    or not re.fullmatch(
                        r"[a-zA-Z0-9_-]{43}", fields.get("code_challenge", [""])[0]
                    )
                )
            )
        ):
            await JSONResponse({"error": "invalid_request"}, 400)(scope, receive, send)
            return
        refresh = not self.authorize and fields.get("grant_type") == ["refresh_token"]
        if (
            any(len(values) != 1 for values in fields.values())
            or fields.get("client_id") != [self.profile.client_id]
            or fields.get("resource", [] if self.require_resource else [self.resource])
            != [self.resource]
            or (not refresh and fields.get("redirect_uri") != [self.profile.redirect])
            or (refresh and "redirect_uri" in fields)
            or (self.authorize and fields.get("code_challenge_method") != ["S256"])
            or (
                "scope" in fields
                and set(fields["scope"][0].split()) != set(self.scopes)
            )
        ):
            await JSONResponse({"error": "invalid_request"}, 400)(scope, receive, send)
            return
        await self.app(scope, receive, send)
