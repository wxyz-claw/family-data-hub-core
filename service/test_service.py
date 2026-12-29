"""Synthetic HTTP and official SDK acceptance. Never reads credentials from the host."""

import asyncio
import hashlib
import json
import socket
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import httpx2
import uvicorn
from dataset_pointer_core import MemoryStore
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from reference.sqlite_store import SQLiteStore
from service.__main__ import build
from service.app import create_app
from service.demo import inspect
from service.domain import Config, Datasets, strict_json
from service.setup import provision


@contextmanager
def serve(data):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host = "127.0.0.1:" + str(sock.getsockname()[1])
        config = uvicorn.Config(
            create_app(data, {host}),
            access_log=False,
            log_level="error",
            proxy_headers=False,
            ws="none",
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.02)
            if not server.started:
                raise RuntimeError("Startup failed")
            yield "http://" + host
        finally:
            server.should_exit = True
            thread.join(4)
            if thread.is_alive():
                raise RuntimeError("Shutdown failed")


def config(directory):
    return Config.model_validate(strict_json((directory / "config.json").read_bytes()))


def make_config(directory):
    provision(Path("deploy/registry.json"), directory)
    cfg = config(directory)
    other = cfg.datasets[0].model_copy(update={"dataset": "other", "feed": "second"})
    import secrets

    secret = secrets.token_urlsafe(32)
    only_other = cfg.access[0].model_copy(
        update={
            "read": ["other"],
            "sha256": hashlib.sha256(secret.encode()).hexdigest(),
        }
    )
    cfg.datasets.append(other)
    cfg.access.append(only_other)
    return cfg, secret


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "new"
        self.cfg, other = make_config(self.root)
        self.data = Datasets(self.cfg, SQLiteStore(self.root))
        self.read = {"Authorization": "Bearer " + (self.root / "read").read_text()}
        self.write = {"Authorization": "Bearer " + (self.root / "publish").read_text()}
        self.other = {"Authorization": "Bearer " + other}
        self.put = {
            **self.write,
            "Content-Type": "text/csv",
            "If-None-Match": "*",
            "X-Sequence": "1",
        }
        self.raw = Path("deploy/rain.csv").read_bytes()
        self.base = "/v1/datasets/rain_lab"

    def test_fail_closed_configuration(self):
        with self.assertRaises(ValueError):
            strict_json(b'{"read": [], "read": ["other"]}')
        with self.assertRaises(ValueError):
            Datasets(
                self.cfg.model_copy(update={"access": self.cfg.access * 2}),
                MemoryStore(),
            )
        for change in [{"read": ["unregistered"]}, {"read": []}]:
            with self.assertRaises(ValueError):
                Datasets(
                    self.cfg.model_copy(
                        update={
                            "access": [self.cfg.access[0].model_copy(update=change)]
                        }
                    ),
                    MemoryStore(),
                )
        for store in ("sqlite", "unknown", "firestore"):
            with self.assertRaises(ValueError):
                build(
                    {
                        "K_SERVICE": "demo",
                        "HUB_STORE": store,
                        "HUB_CONFIG": str(self.root / "config.json"),
                        "HUB_DATABASE": "(default)",
                        "HUB_PROJECT": "demo-example",
                    }
                )
        with self.assertRaises(ValueError):
            create_app(self.data, {"*"})
        with self.assertRaises(FileExistsError):
            provision(Path("deploy/registry.json"), self.root)

    def test_provider_denial_before_fetch(self):
        provider = Mock()
        with self.assertRaises(PermissionError):
            self.data.ingest(self.cfg.access[0], "rain_lab", provider, None)
        provider.fetch.assert_not_called()

    def test_cloud_run_startup_and_identity_boundary(self):
        from unittest.mock import patch

        env = {
            "K_SERVICE": "demo",
            "HUB_STORE": "firestore",
            "HUB_CONFIG": str(self.root / "config.json"),
            "HUB_DATABASE": "demo-snapshots",
            "HUB_PROJECT": "demo-example",
            "HUB_HOSTS": "hub.example.invalid,candidate---hub.example.invalid",
            "PORT": "8090",
        }
        with patch("google.cloud.firestore.Client") as client:
            for forbidden in (
                "FIRESTORE_EMULATOR_HOST",
                "GOOGLE_APPLICATION_CREDENTIALS",
            ):
                with self.assertRaises(ValueError):
                    build({**env, forbidden: "disabled"})
            client.assert_not_called()
            _, bind, port = build(env)
            self.assertEqual((bind, port), ("0.0.0.0", 8090))
            client.assert_called_once_with(
                project=env["HUB_PROJECT"], database=env["HUB_DATABASE"]
            )
        # Only the platform verifies its own header. Never infer an app grant from it.
        with serve(self.data) as url, httpx2.Client(base_url=url, trust_env=False) as h:
            platform = {"X-Serverless-Authorization": "Bearer synthetic"}
            self.assertEqual(h.post("/mcp", headers=platform).status_code, 401)
            self.assertEqual(
                h.get(self.base, headers={**platform, **self.read}).status_code, 200
            )
            self.assertEqual(
                h.put(
                    self.base + "/snapshot", headers={**platform, **self.read}
                ).status_code,
                403,
            )

    def test_storage_errors_are_sanitized(self):
        from unittest.mock import patch

        with patch.object(
            self.data.hub.store.raw,
            "current",
            side_effect=RuntimeError("synthetic diagnostic"),
        ):
            with (
                serve(self.data) as url,
                httpx2.Client(base_url=url, trust_env=False) as h,
            ):
                reply = h.get(self.base, headers=self.read)
                self.assertEqual(reply.status_code, 503)
                self.assertEqual(reply.json(), {"error": "Store unavailable"})

    def test_auth_boundary(self):
        with serve(self.data) as url, httpx2.Client(base_url=url, trust_env=False) as h:
            self.assertEqual(h.get("/health").json(), {"ok": True})
            for path in ("/mcp", "/v1/datasets", self.base, self.base + "/version"):
                for headers in (
                    {},
                    {"Authorization": "Bearer invalid"},
                    [*self.read.items(), *self.write.items()],
                ):
                    self.assertEqual(h.get(path, headers=headers).status_code, 401)
            for bad in (
                {"Origin": "https://example.invalid"},
                {"Host": "example.invalid"},
            ):
                self.assertEqual(
                    h.get("/mcp", headers={**self.read, **bad}).status_code, 403
                )
            self.assertEqual(h.post("/mcp", headers=self.write).status_code, 403)
            self.assertEqual(h.get(self.base, headers=self.other).status_code, 403)
            self.assertEqual(h.get(self.base, headers=self.write).status_code, 403)
            self.assertEqual(
                h.put(self.base + "/snapshot", headers=self.read).status_code, 403
            )
            self.assertEqual(
                h.get(self.base, headers=self.read).json()["current_version"], None
            )

    def test_atomic_publication_replay_query_and_stale_cursor(self):
        with serve(self.data) as url, httpx2.Client(base_url=url, trust_env=False) as h:
            path = self.base + "/snapshot"
            table = self.base + "/tables/rows"
            self.assertEqual(h.put(path, headers=self.write).status_code, 428)
            self.assertEqual(h.get(table, headers=self.read).status_code, 404)
            first = h.put(path, headers=self.put, content=self.raw)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.json()["count"], 3)
            etag = first.headers["etag"]
            packet = json.loads(self.data.hub.store.raw.current("rain_lab").payload)
            headers = {
                **self.write,
                "If-None-Match": "*",
                "Content-Type": "application/json",
            }
            self.assertEqual(
                h.put(path, headers=headers, json=packet).json(), first.json()
            )
            headers.pop("If-None-Match")
            headers["If-Match"] = etag
            for bad in [
                json.dumps(packet | {"provider": "other"}).encode(),
                b'{"sequence":1,"sequence":2}',
                b"{}",
                b"[" * 1200,
            ]:
                self.assertEqual(
                    h.put(path, headers=headers, content=bad).status_code, 400
                )
            self.assertEqual(
                h.put(path, headers=headers, content=b"x" * 131073).status_code, 413
            )
            csv = {
                **self.write,
                "Content-Type": "text/csv",
                "X-Sequence": "2",
                "If-Match": etag,
            }
            self.assertEqual(
                h.put(path, headers=csv, content=self.raw + b"A,9,east\n").status_code,
                400,
            )
            self.assertEqual(
                h.get(self.base + "/version", headers=self.read).json()[
                    "current_version"
                ],
                etag.strip('"'),
            )
            first_page = h.get(table + "?limit=2", headers=self.read)
            self.assertIn("no-store", first_page.headers["cache-control"])
            cursor = first_page.json()["next_cursor"]
            self.assertEqual(
                h.get(table, params={"cursor": cursor}, headers=self.read).json()[
                    "items"
                ][0]["sample"],
                "C",
            )
            for bad in [
                dict(limit=True),
                dict(limit=101),
                dict(select=["missing"]),
                dict(where={"mm": "7"}),
                dict(where={"unknown": "z"}),
                dict(cursor="bad"),
                dict(select=["zone", "zone"]),
            ]:
                self.assertEqual(
                    h.post(table, json=bad, headers=self.read).status_code, 400
                )
            for extra in [dict(select=["sample"]), dict(where={"mm": 7})]:
                self.assertEqual(
                    h.post(
                        table, json={"cursor": cursor, **extra}, headers=self.read
                    ).status_code,
                    409,
                )
            self.assertEqual(
                h.post(
                    table,
                    headers=self.read,
                    json={"where": {"mm": 7}, "select": ["zone"]},
                ).json()["items"],
                [{"zone": "north"}],
            )
            changed = h.put(path, headers=headers, json=packet | {"sequence": 2})
            self.assertEqual(changed.status_code, 200)
            self.assertEqual(
                h.put(path, headers=headers, json=packet | {"sequence": 3}).status_code,
                409,
            )
            self.assertEqual(
                h.get(table, params={"cursor": cursor}, headers=self.read).status_code,
                409,
            )
        after = Datasets(self.cfg, SQLiteStore(self.root))
        self.assertEqual(
            after.version(self.cfg.access[0], "rain_lab")["current_version"],
            changed.json()["version"],
        )

    def test_sdk_two_modes_distinct_grants(self):
        async def go(url):
            async with httpx2.AsyncClient(headers=self.read, trust_env=False) as h:
                for mode in ("auto", "legacy"):
                    page = await inspect(h, url, mode)
                    self.assertEqual(page["items"], [{"sample": "A", "mm": 7}])

            async def check(reader, expected):
                async with httpx2.AsyncClient(headers=reader, trust_env=False) as h:
                    async with Client(
                        streamable_http_client(url + "/mcp", http_client=h), cache=None
                    ) as c:
                        tools = (await c.list_tools()).tools
                        self.assertTrue(
                            all(t.annotations.read_only_hint for t in tools)
                        )
                        for name in ["rain_lab", "other"]:
                            for op in ["get_dataset_version", "get_dataset"]:
                                result = await c.call_tool(op, {"dataset": name})
                                self.assertEqual(result.is_error, name != expected)
                        catalog = (
                            await c.call_tool("list_datasets", {})
                        ).structured_content
                        self.assertEqual(
                            [d["id"] for d in catalog["datasets"]], [expected]
                        )
                        forbidden = await c.call_tool(
                            "query_dataset",
                            {"dataset": "rain_lab", "table": "rows", "limit": 101},
                        )
                        self.assertTrue(forbidden.is_error)

            await asyncio.gather(
                check(self.read, "rain_lab"), check(self.other, "other")
            )

        with serve(self.data) as url:
            with httpx2.Client(base_url=url, trust_env=False) as h:
                self.assertEqual(
                    h.put(
                        self.base + "/snapshot", headers=self.put, content=self.raw
                    ).status_code,
                    200,
                )
            asyncio.run(go(url))


if __name__ == "__main__":
    unittest.main()
