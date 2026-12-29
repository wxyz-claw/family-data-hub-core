"""All signing keys, grants and callbacks are synthetic and process-local."""

import asyncio
import base64
import hashlib
import json
import secrets
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from dataset_pointer_core import MemoryStore
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
)

from service.__main__ import build
from service.app import Upload, create_app
from service.domain import Batch, Datasets, Permissions
from service.oauth import METADATA, SCOPE, OwnerReader, ReaderConfig

HOST = "reader.example.invalid"
URL = "https://" + HOST
RESOURCE = URL + "/mcp"
ISSUER = "https://login.example.invalid/realm"
REDIRECT = "https://client.example.invalid/return"
CLIENT = "example-client"


@asynccontextmanager
async def running(app):
    requests = asyncio.Queue()
    replies = asyncio.Queue()

    async def phase(name):
        await requests.put({"type": "lifespan." + name})
        reply = await asyncio.wait_for(replies.get(), 5)
        assert reply["type"] == "lifespan." + name + ".complete"

    task = asyncio.create_task(
        app({"type": "lifespan", "state": {}}, requests.get, replies.put)
    )
    await phase("startup")
    try:
        yield httpx2.ASGITransport(app=app)
    finally:
        await phase("shutdown")
        await task


class FakeAuthorizationServer:
    """A closed mock of an independently operated issuer, with no dynamic registration."""

    def __init__(self, sign):
        self.sign = sign
        self.tokens = None
        self.info = OAuthClientInformationFull(
            client_id=CLIENT,
            redirect_uris=[REDIRECT],
            issuer=ISSUER,
            token_endpoint_auth_method="none",
        )
        self.events = []
        self.refresh = None

    async def get_client_info(self):
        return self.info

    async def set_client_info(self, info):
        raise AssertionError("Unexpected registration")

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def redirect(self, url):
        self.events.append("consent")
        assert url.partition("?")[0] == ISSUER + "/authorize"
        q = parse_qs(urlsplit(url).query)
        assert q["client_id"] == [CLIENT] and q["redirect_uri"] == [REDIRECT]
        assert q["resource"] == [RESOURCE] and q["scope"] == [SCOPE]
        assert q["code_challenge_method"] == ["S256"] and q["response_type"] == ["code"]
        self.state = q["state"][0]
        self.challenge = q["code_challenge"][0]
        self.code = secrets.token_urlsafe()

    async def callback(self):
        return AuthorizationCodeResult(state=self.state, code=self.code, iss=ISSUER)

    async def handle(self, request):
        assert request.url.host == "login.example.invalid"
        if request.method == "GET":
            assert request.url.path == "/.well-known/oauth-authorization-server/realm"
            self.events.append("discovery")
            return httpx2.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": ISSUER + "/authorize",
                    "token_endpoint": ISSUER + "/token",
                    "response_types_supported": ["code"],
                    "code_challenge_methods_supported": ["S256"],
                    "scopes_supported": [SCOPE],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "authorization_response_iss_parameter_supported": True,
                    "token_endpoint_auth_methods_supported": ["none"],
                },
            )
        assert str(request.url) == ISSUER + "/token"
        form = parse_qs(request.content.decode())
        assert form["client_id"] == [CLIENT] and form["resource"] == [RESOURCE]
        grant = form["grant_type"][0]
        self.events.append(grant)
        if grant == "authorization_code":
            assert form["code"] == [self.code] and form["redirect_uri"] == [REDIRECT]
            self.code = None
            digest = hashlib.sha256(form["code_verifier"][0].encode()).digest()
            assert (
                base64.urlsafe_b64encode(digest).decode().rstrip("=") == self.challenge
            )
        else:
            assert grant == "refresh_token" and form["refresh_token"] == [self.refresh]
        self.refresh = secrets.token_urlsafe()
        return httpx2.Response(
            200,
            json={
                "access_token": self.sign(),
                "token_type": "Bearer",
                "expires_in": 300,
                "scope": SCOPE,
                "refresh_token": self.refresh,
            },
        )


class OAuthTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.rotation = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def sign(self, *, key=None, kid="first", typ="at+jwt", **overrides):
        now = int(time.time())
        claims = dict(
            iss=ISSUER,
            aud=RESOURCE,
            sub="synthetic-owner",
            client_id=CLIENT,
            scope=SCOPE,
            iat=now - 1,
            exp=now + 300,
            jti=secrets.token_urlsafe(),
        )
        claims.update(overrides)
        return jwt.encode(
            claims, key or self.key, algorithm="RS256", headers={"kid": kid, "typ": typ}
        )

    def jwk(self, key, kid):
        return {
            **json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())),
            "kid": kid,
            "use": "sig",
            "alg": "RS256",
        }

    def setup_config(self, **patch):
        return ReaderConfig.model_validate(
            {
                "datasets": json.loads(Path("deploy/registry.json").read_bytes()),
                "oauth": {
                    "resource": RESOURCE,
                    "issuer": ISSUER,
                    "owner_subject": "synthetic-owner",
                    "clients": {CLIENT: ["rain_lab"]},
                    "keys": [self.jwk(self.key, "first")],
                    "revoked_ids": ["revoked"],
                    **patch,
                },
            }
        )

    def make(self, **patch):
        cfg = self.setup_config(**patch)
        reader = OwnerReader(cfg, {HOST})
        data = Datasets(cfg, MemoryStore())
        data.ingest(
            Permissions(read=[], publish=["rain_lab"]),
            "rain_lab",
            Upload(Batch("text/csv", Path("deploy/rain.csv").read_bytes(), 1)),
            None,
        )
        return create_app(data, {HOST}, reader=reader)

    async def test_sdk_discovery_consent_pkce_and_refresh(self):
        for mode in ("legacy", "auto"):
            with self.subTest(mode=mode):
                await self.exercise_sdk(mode)

    async def exercise_sdk(self, mode):
        fake = FakeAuthorizationServer(self.sign)
        auth = OAuthClientProvider(
            RESOURCE,
            OAuthClientMetadata(
                redirect_uris=[REDIRECT], token_endpoint_auth_method="none", scope=SCOPE
            ),
            fake,
            redirect_handler=fake.redirect,
            callback_handler=fake.callback,
        )
        async with running(self.make()) as transport:
            async with httpx2.AsyncClient(
                auth=auth,
                transport=transport,
                trust_env=False,
                mounts={
                    "https://login.example.invalid": httpx2.MockTransport(fake.handle)
                },
            ) as h:
                async with Client(
                    streamable_http_client(RESOURCE, http_client=h),
                    mode=mode,
                    cache=None,
                ) as c:
                    self.assertEqual(len((await c.list_tools()).tools), 4)
                    before = fake.refresh
                    auth.context.token_expiry_time = time.time() - 1
                    result = await c.call_tool(
                        "query_dataset",
                        {"dataset": "rain_lab", "table": "rows", "limit": 1},
                    )
                    self.assertFalse(result.is_error)
                    self.assertEqual(result.structured_content["items"][0]["mm"], 7)
                    self.assertNotEqual(before, fake.refresh)
        self.assertEqual(
            fake.events, ["discovery", "consent", "authorization_code", "refresh_token"]
        )

    async def test_discovery_only_no_rest_no_key_fallback(self):
        async with (
            running(self.make()) as transport,
            httpx2.AsyncClient(base_url=URL, transport=transport, trust_env=False) as h,
        ):
            self.assertEqual((await h.post("/mcp")).status_code, 401)
            meta = (await h.get(METADATA)).json()
            self.assertEqual(meta["resource"], RESOURCE)
            self.assertEqual(meta["authorization_servers"], [ISSUER])
            self.assertEqual(meta["scopes_supported"], [SCOPE])
            self.assertEqual((await h.get("/health")).status_code, 404)
            headers = {"Authorization": "Bearer " + self.sign()}
            self.assertEqual(
                (await h.get("/v1/datasets", headers=headers)).status_code, 404
            )
            self.assertEqual(
                (
                    await h.put("/v1/datasets/rain_lab/snapshot", headers=headers)
                ).status_code,
                404,
            )
            self.assertEqual(
                (
                    await h.get(
                        "/mcp",
                        headers={"Authorization": "Bearer " + secrets.token_urlsafe()},
                    )
                ).status_code,
                401,
            )
            self.assertEqual(
                (
                    await h.get("/mcp", headers=[*headers.items(), *headers.items()])
                ).status_code,
                401,
            )

    async def test_claims_expiry_revocation_and_scope(self):
        async with (
            running(self.make()) as transport,
            httpx2.AsyncClient(base_url=URL, transport=transport, trust_env=False) as h,
        ):
            for changes in (
                {"iss": URL},
                {"aud": URL},
                {"aud": [URL, RESOURCE]},
                {"sub": "other"},
                {"client_id": "other"},
                {"azp": "other"},
                {"jti": "revoked"},
                {"exp": 1},
                {"exp": int(time.time()) + 3601},
                {"typ": "JWT"},
                {"key": self.rotation},
                {"kid": "unknown"},
            ):
                response = await h.post(
                    "/mcp", headers={"Authorization": "Bearer " + self.sign(**changes)}
                )
                self.assertEqual(response.status_code, 401)
                self.assertIn(
                    'error="invalid_token"', response.headers["www-authenticate"]
                )
            response = await h.post(
                "/mcp",
                headers={"Authorization": "Bearer " + self.sign(scope="elsewhere")},
            )
            self.assertEqual(response.status_code, 403)
            self.assertIn(
                'error="insufficient_scope"', response.headers["www-authenticate"]
            )

    async def test_rotation_cutoff_and_client_binding(self):
        keys = [self.jwk(self.key, "first"), self.jwk(self.rotation, "second")]
        verifier = OwnerReader(self.setup_config(keys=keys), {HOST})
        for token in [self.sign(), self.sign(key=self.rotation, kid="second")]:
            self.assertIsNotNone(await verifier.verify_token(token))
        self.assertIsNone(
            await OwnerReader(self.setup_config(keys=keys[1:]), {HOST}).verify_token(
                self.sign()
            )
        )
        self.assertIsNone(
            await OwnerReader(
                self.setup_config(issued_after=int(time.time())), {HOST}
            ).verify_token(self.sign())
        )

    async def test_keycloak_profile_and_distinct_client_visibility(self):
        cfg = self.setup_config(clients={CLIENT: ["rain_lab"], "second": ["garden"]})
        cfg.datasets.append(
            cfg.datasets[0].model_copy(update={"dataset": "garden", "feed": "tray"})
        )
        reader = OwnerReader(cfg, {HOST})
        app = create_app(Datasets(cfg, MemoryStore()), {HOST}, reader=reader)

        def keycloak(client):
            now = int(time.time())
            return jwt.encode(
                dict(
                    iss=ISSUER,
                    aud=[RESOURCE],
                    sub="synthetic-owner",
                    azp=client,
                    typ="Bearer",
                    scope=SCOPE,
                    iat=now - 1,
                    exp=now + 300,
                    jti=secrets.token_urlsafe(),
                ),
                self.key,
                algorithm="RS256",
                headers={"kid": "first", "typ": "JWT"},
            )

        async with running(app) as transport:

            async def exercise(client, allowed, denied):
                async with httpx2.AsyncClient(
                    transport=transport,
                    trust_env=False,
                    headers={"Authorization": "Bearer " + keycloak(client)},
                ) as h:
                    async with Client(
                        streamable_http_client(RESOURCE, http_client=h), cache=None
                    ) as c:
                        response = await c.call_tool("list_datasets", {})
                        self.assertEqual(
                            [d["id"] for d in response.structured_content["datasets"]],
                            [allowed],
                        )
                        self.assertTrue(
                            (
                                await c.call_tool("get_dataset", {"dataset": denied})
                            ).is_error
                        )

            await asyncio.gather(
                exercise(CLIENT, "rain_lab", "garden"),
                exercise("second", "garden", "rain_lab"),
            )

    async def test_fail_closed_config(self):
        for changes in (
            {"resource": URL + "/other"},
            {"resource": "http://" + HOST + "/mcp"},
            {"resource": ISSUER + "/mcp"},
            {"issuer": "http://example.invalid"},
            {"clients": {CLIENT: ["unknown"]}},
            {"clients": {CLIENT: []}},
            {"keys": []},
            {"owner_subject": ""},
        ):
            with self.assertRaises(ValueError):
                self.make(**changes)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            config = self.setup_config()
            path.write_text(config.model_dump_json())
            env = dict(
                HUB_STORE="firestore",
                HUB_HOSTS=HOST,
                HUB_CONFIG=str(path),
                K_SERVICE="example",
                HUB_PROJECT="demo-test",
                HUB_DATABASE="demo-db",
            )
            for mode in ["private", "unrecognized"]:
                with self.assertRaises(ValueError):
                    build({**env, "HUB_MODE": mode})
            from unittest.mock import patch

            with patch("google.cloud.firestore.Client"):
                app, host, port = build({**env, "HUB_MODE": "oauth-reader"})
                self.assertEqual((host, port), ("0.0.0.0", 8080))
                async with (
                    running(app) as transport,
                    httpx2.AsyncClient(
                        base_url=URL, transport=transport, trust_env=False
                    ) as h,
                ):
                    self.assertEqual((await h.get("/v1/datasets")).status_code, 404)
