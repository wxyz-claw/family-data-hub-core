"""In-process test only, no network, no external credentials."""

import base64
import hashlib
import json
import logging
import re
import secrets
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx2
import hub_google_auth as core
from cryptography.fernet import Fernet
from dataset_pointer_core import MemoryStore
from google.api_core.exceptions import AlreadyExists
from key_value.aio.stores.memory import MemoryStore as Tokens
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
)
from starlette.testclient import TestClient

import service
from service.app import Upload
from service.demo import inspect as inspect_mcp
from service.domain import Batch, Datasets, Permissions, Registry
from service.google_reader import METADATA, SCOPE, Provider, PublicClient, Reader

BASE = "https://hub.example.invalid"
URL = BASE + "/mcp"
REDIRECT = "https://client.example.invalid/done"
GOOGLE = "mock.apps.example.invalid"
CLIENT = "test-reader"
OWNER = "invented-subject"
profile = PublicClient(URL, CLIENT, REDIRECT, GOOGLE, OWNER, ("rain_lab",))

sample = Path(service.__file__).resolve().parents[1] / "deploy"
data = Datasets(
    Registry(datasets=json.loads((sample / "registry.json").read_bytes())),
    MemoryStore(),
)
meta = data.ingest(
    Permissions(read=[], publish=["rain_lab"]),
    "rain_lab",
    Upload(Batch("text/csv", (sample / "rain.csv").read_bytes(), 1)),
    None,
)


class Atomic:
    def __init__(self):
        self.entries = set()

    def collection(self, name):
        assert name == "test_claims"
        return self

    def document(self, key):
        async def create(fields):
            assert re.fullmatch("[a-f0-9]{64}", key) and set(fields) == {
                "kind",
                "consumed_at",
                "expires_at",
            }
            if key in self.entries:
                raise AlreadyExists("already redeemed")
            self.entries.add(key)

        return SimpleNamespace(create=create)


db = Atomic()
tokens = Tokens()
key = Fernet.generate_key()


def store():
    return FernetEncryptionWrapper(tokens, fernet=Fernet(key))


sign = secrets.token_urlsafe(48)
stub = {"owner": OWNER, "aud": GOOGLE, "exchange": 0, "refresh": 0}


def validator(req):
    if req.url.path == "/tokeninfo":
        return httpx2.Response(
            200,
            json={
                "aud": stub["aud"],
                "sub": stub["owner"],
                "scope": "openid",
                "expires_in": 3600,
            },
        )
    if req.url.path == "/oauth2/v2/userinfo":
        return httpx2.Response(200, json={"id": stub["owner"]})
    raise AssertionError


class MockGoogle:
    async def fetch_token(self, **kwargs):
        assert kwargs["redirect_uri"] == BASE + "/auth/callback"
        assert (
            kwargs["code"] == "mock-code"
            and kwargs["code_verifier"]
            and kwargs["scope"] == "openid"
        )
        stub["exchange"] += 1
        return {
            "access_token": "mock-upstream",
            **(
                {"refresh_token": "mock-long-lived"}
                if stub.get("offline", True)
                else {}
            ),
            "expires_in": 3600,
            "scope": "openid",
        }

    async def refresh_token(self, **kwargs):
        assert (
            kwargs["refresh_token"] == "mock-long-lived" and kwargs["scope"] == "openid"
        )
        stub["refresh"] += 1
        return {"access_token": "mock-renewed", "expires_in": 3600, "scope": "openid"}


@asynccontextmanager
async def upstream():
    yield MockGoogle()


def make(signing):
    provider = Provider(
        profile,
        secret=secrets.token_urlsafe(40),
        signing=signing,
        store=store(),
        claims=core.FirestoreOneTimeClaims(db, collection="test_claims"),
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(validator)),
    )
    provider._upstream_oauth_client = upstream
    return Reader(provider, data)


def session(app):
    return TestClient(app, base_url=BASE, follow_redirects=False)


def expect(response, *statuses):
    if response.status_code not in statuses:
        print("unexpected", response.status_code, "expected", statuses)
        raise AssertionError
    return response


def authorize(c):
    proof = secrets.token_urlsafe(48)
    digest = (
        base64.urlsafe_b64encode(hashlib.sha256(proof.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    req = {
        "response_type": "code",
        "client_id": CLIENT,
        "resource": URL,
        "code_challenge": digest,
        "code_challenge_method": "S256",
        "state": "test-state",
        "scope": SCOPE,
        "redirect_uri": REDIRECT,
    }
    for k, v in [
        ("client_id", "other"),
        ("resource", BASE + "/wrong"),
        ("redirect_uri", REDIRECT + "/wrong"),
        ("code_challenge_method", "plain"),
        ("scope", "datasets:write"),
    ]:
        expect(c.get("/authorize", params={**req, k: v}), 400)
    expect(
        c.get("/authorize", params={k: v for k, v in req.items() if k != "resource"}),
        400,
    )
    response = expect(c.get("/authorize", params=req), 302)
    consent = expect(c.get(response.headers["location"]), 200)
    assert consent.headers["referrer-policy"] == "strict-origin"
    expect(c.post("/consent", headers={"Origin": "null"}), 403)
    expect(c.post("/consent", headers={"Origin": "https://other.example.invalid"}), 403)
    fields = dict(re.findall('name="([^"]+)"[^>]*value="([^"]*)"', consent.text))
    grant = expect(
        c.post(
            "/consent",
            headers={"Origin": BASE},
            data={
                "txn_id": fields["txn_id"],
                "csrf_token": fields["csrf_token"],
                "action": "approve",
            },
        ),
        302,
    )
    dest = urlsplit(grant.headers["location"])
    assert dest.hostname == "accounts.google.com"
    params = parse_qs(dest.query)
    assert (
        params["scope"] == ["openid"]
        and params["access_type"] == ["offline"]
        and "resource" not in params
        and params["code_challenge_method"] == ["S256"]
    )
    assert params["redirect_uri"] == [BASE + "/auth/callback"]
    query = {"code": "mock-code", "state": params["state"][0]}
    expect(c.get("/auth/callback", params=query, headers={"cookie": ""}), 403)
    done = expect(c.get("/auth/callback", params=query), 302)
    callback = urlsplit(done.headers["location"])
    assert done.headers["location"].split("?")[0] == REDIRECT
    ret = parse_qs(callback.query)
    assert ret["state"] == ["test-state"]
    expect(c.get("/auth/callback", params=query), 400)
    return {
        "grant_type": "authorization_code",
        "client_id": CLIENT,
        "redirect_uri": REDIRECT,
        "code_verifier": proof,
        "code": ret["code"][0],
        "resource": URL,
    }


def bearer(value):
    return {"Authorization": "Bearer " + value}


async def inspect(app, tok):
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), headers=bearer(tok), trust_env=False
    ) as http:
        result = await inspect_mcp(http, BASE)
        assert (
            result["items"] == [{"sample": "A", "mm": 7}]
            and result["dataset_version"] == meta["version"]
        )


def config_cases():
    import json
    import tempfile
    from unittest.mock import patch

    from google.auth.credentials import AnonymousCredentials
    from starlette.testclient import TestClient

    from service.google_reader import build, validate

    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / "registry.json"
        env = {
            "K_SERVICE": "example",
            "HUB_MODE": "google-reader",
            "HUB_STORE": "firestore",
            "HUB_PROJECT": "synthetic-example",
            "HUB_DATABASE": "datasets-test",
            "HUB_AUTH_DATABASE": "oauth-test",
            "HUB_HOSTS": "hub.example.invalid",
            "HUB_CONFIG": str(config),
        }
        body = {
            "datasets": json.loads((sample / "registry.json").read_bytes()),
            "resource": URL,
            "client_id": CLIENT,
            "redirect": REDIRECT,
            "google_audience": GOOGLE,
            "owner_subject": OWNER,
            "google_secret": secrets.token_urlsafe(32),
            "storage_key": Fernet.generate_key().decode(),
            "signing_key": secrets.token_urlsafe(48),
        }

        def should_fail(test):
            try:
                validate(test)
            except (ValueError, KeyError):
                return
            raise AssertionError("Unexpected configuration acceptance")

        for updates in (
            {"access": []},
            {"oauth": {}},
            {"owner_subject": ""},
            {"redirect": "https://client.example.invalid/*"},
            {"storage_key": body["signing_key"]},
            {"client_id": ""},
        ):
            config.write_text(json.dumps({**body, **updates}))
            should_fail(env)
        config.write_text(json.dumps(body))
        for updates in (
            {"HUB_AUTH_DATABASE": env["HUB_DATABASE"]},
            {"HUB_MODE": "private"},
            {"HUB_HOSTS": "mistake.example.invalid"},
            {"FIRESTORE_EMULATOR_HOST": "fake"},
            {"GOOGLE_APPLICATION_CREDENTIALS": "fake"},
            {"HUB_DATABASE": "(default)"},
        ):
            should_fail({**env, **updates})
        assert validate(env).profile() == profile
        with (
            patch(
                "google.auth.default",
                return_value=(AnonymousCredentials(), env["HUB_PROJECT"]),
            ),
            TestClient(build(env), base_url=BASE) as boot,
        ):
            expect(boot.post("/mcp"), 401)
            expect(boot.get(METADATA), 200)
        print(
            "offline boot with anonymous test double and 12 configuration denials passed"
        )


def exercise():
    stub.update(owner=OWNER, aud=GOOGLE, exchange=0, refresh=0)
    config_cases()
    first = make(sign)
    assert (
        first.provider.exchange_authorization_code.__func__
        is core.OwnerExchange.exchange_authorization_code
    )
    with session(first) as c:
        expect(c.post("/mcp"), 401)
        expect(c.get("/health"), 404)
        expect(c.post("/register"), 404)
        res = expect(c.get(METADATA), 200).json()
        assert res["resource"] == URL and res["scopes_supported"] == [SCOPE]
        server = expect(c.get("/.well-known/oauth-authorization-server"), 200).json()
        assert (
            "registration_endpoint" not in server
            and server["scopes_supported"] == [SCOPE]
            and server["token_endpoint_auth_methods_supported"] == ["none"]
        )
        print(
            "discovery: fixed client, no anonymous registration, correct reader scope"
        )
        form = authorize(c)
        expect(
            c.post("/token", data={**form, "code_verifier": secrets.token_urlsafe(48)}),
            400,
            401,
        )
        expect(c.post("/token", data={**form, "resource": BASE + "/wrong"}), 400)
        access = expect(c.post("/token", data=form), 200).json()
        assert access["scope"] == SCOPE
        expect(c.post("/token", data=form), 400, 401)
        assert stub["exchange"] == 1
        print(
            "PKCE, exact redirect, resource, consent cookie, callback, code single use and scope separation passed"
        )
    second = make(sign)
    with session(second) as c:
        c.portal.call(inspect, second, access["access_token"])
        expect(
            c.put(
                "/v1/datasets/rain_lab/snapshot", headers=bearer(access["access_token"])
            ),
            404,
        )
        for tok in ["mock-upstream", access["refresh_token"]]:
            denied = expect(c.post("/mcp", headers=bearer(tok)), 401)
            assert 'error="invalid_token"' in denied.headers["www-authenticate"]
        for k, good in [("owner", OWNER), ("aud", GOOGLE)]:
            stub[k] = "wrong"
            expect(c.post("/mcp", headers=bearer(access["access_token"])), 401)
            stub[k] = good
        print(
            "new worker: official MCP client query, owner, audience and no writer endpoint passed"
        )
        refresh = {
            "grant_type": "refresh_token",
            "client_id": CLIENT,
            "resource": URL,
            "refresh_token": access["refresh_token"],
        }
        expect(c.post("/token", data={**refresh, "resource": BASE + "/wrong"}), 400)
        new = expect(c.post("/token", data=refresh), 200).json()
        assert (
            new["refresh_token"] != refresh["refresh_token"] and new["scope"] == SCOPE
        )
        expect(c.post("/token", data=refresh), 400, 401)
        assert stub["refresh"] == 1
        c.portal.call(inspect, second, new["access_token"])
        import dataclasses
        import time

        second.provider.profile = dataclasses.replace(
            profile, issued_after=int(time.time())
        )
        expect(c.post("/mcp", headers=bearer(new["access_token"])), 401)
        expect(
            c.post("/token", data={**refresh, "refresh_token": new["refresh_token"]}),
            400,
            401,
        )
        second.provider.profile = profile
        current = c.portal.call(second.provider.get_client, CLIENT)
        grant = c.portal.call(
            second.provider.load_refresh_token, current, new["refresh_token"]
        )
        c.portal.call(second.provider.revoke_token, grant)
        expect(
            c.post("/token", data={**refresh, "refresh_token": new["refresh_token"]}),
            400,
            401,
        )
        print(
            "explicit refresh rotation, single use, local grant revocation and second query passed"
        )
    third = make(secrets.token_urlsafe(48))
    with session(third) as c:
        expect(c.post("/mcp", headers=bearer(new["access_token"])), 401)
        form = authorize(c)
        stub["owner"] = "wrong"
        denied = expect(c.post("/token", data=form), 400, 401)
        assert "access_token" not in denied.json()
        print(
            "rotated signing key rejected prior grants, wrong owner denied before issue"
        )


class DemoClient:
    """Pre-registered public client. Browser redirects end in this process."""

    def __init__(self, browser):
        self.browser = browser
        self.tokens = None
        self.info = OAuthClientInformationFull(
            client_id=CLIENT,
            redirect_uris=[REDIRECT],
            issuer=BASE + "/",
            token_endpoint_auth_method="none",
            scope=SCOPE,
        )

    async def get_client_info(self):
        return self.info

    async def set_client_info(self, info):
        raise AssertionError("Registration disabled")

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def redirect(self, url):
        assert url.partition("?")[0] == BASE + "/authorize"
        req = parse_qs(urlsplit(url).query)
        assert all(len(v) == 1 for v in req.values())
        self.result = await self.consent(url, req["state"][0])

    async def consent(self, url, state):
        response = expect(await self.browser.get(url), 302)
        consent = expect(await self.browser.get(response.headers["location"]), 200)
        fields = dict(re.findall('name="([^"]+)"[^>]*value="([^"]*)"', consent.text))
        approved = expect(
            await self.browser.post(
                "/consent",
                headers={"Origin": BASE},
                data={
                    "txn_id": fields["txn_id"],
                    "csrf_token": fields["csrf_token"],
                    "action": "approve",
                },
            ),
            302,
        )
        google = urlsplit(approved.headers["location"])
        assert google.hostname == "accounts.google.com"
        q = parse_qs(google.query)
        assert q["access_type"] == ["offline"] and q["scope"] == ["openid"]
        completed = expect(
            await self.browser.get(
                "/auth/callback", params={"state": q["state"][0], "code": "mock-code"}
            ),
            302,
        )
        assert completed.headers["location"].partition("?")[0] == REDIRECT
        values = parse_qs(urlsplit(completed.headers["location"]).query)
        assert values["state"] == [state]
        return AuthorizationCodeResult(
            state=state, code=values["code"][0], iss=values["iss"][0]
        )

    async def callback(self):
        return self.result


async def renew(app):
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(
        transport=transport, base_url=BASE, trust_env=False
    ) as browser:
        demo = DemoClient(browser)
        auth = OAuthClientProvider(
            URL,
            OAuthClientMetadata(
                redirect_uris=[REDIRECT], token_endpoint_auth_method="none", scope=SCOPE
            ),
            demo,
            redirect_handler=demo.redirect,
            callback_handler=demo.callback,
        )
        async with httpx2.AsyncClient(
            transport=transport, trust_env=False, auth=auth
        ) as h:
            async with Client(
                streamable_http_client(URL, http_client=h), cache=None
            ) as client:
                assert len((await client.list_tools()).tools) == 4
                before = demo.tokens.refresh_token
                assert before
                auth.context.token_expiry_time = time.time() - 1
                result = await client.call_tool(
                    "query_dataset",
                    {"dataset": "rain_lab", "table": "rows", "limit": 1},
                )
                assert result.structured_content["items"][0]["mm"] == 7
                assert demo.tokens.refresh_token and demo.tokens.refresh_token != before


class DirectLoginTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.CRITICAL)

    def test_google_without_refresh_requires_reauthorization(self):
        stub.update(owner=OWNER, aud=GOOGLE, exchange=0, refresh=0, offline=False)
        self.addCleanup(stub.pop, "offline")
        with session(make(sign)) as c:
            issued = expect(c.post("/token", data=authorize(c)), 200).json()
            self.assertFalse(issued.get("refresh_token"))
            self.assertLessEqual(issued["expires_in"], 600)

    def test_browser_and_refresh(self):
        with self.subTest("direct owner login"):
            exercise()

    def test_automatic_mcp_renewal(self):
        stub.update(owner=OWNER, aud=GOOGLE, exchange=0, refresh=0)
        app = make(sign)
        with session(app) as c:
            c.portal.call(renew, app)
        assert stub["exchange"] == 1 and stub["refresh"] == 1
