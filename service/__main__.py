"""Explicit local or cloud configuration. Missing settings prevent startup."""

import logging
import os
from pathlib import Path

import uvicorn

from .app import create_app
from .domain import Config, Datasets, strict_json


def build(env):
    mode = env["HUB_STORE"]
    port = int(env.get("PORT", "8080"))
    if not 1 <= port <= 65535:
        raise ValueError
    cloud = "K_SERVICE" in env
    profile = env.get("HUB_MODE", "private")
    raw = strict_json(Path(env["HUB_CONFIG"]).read_bytes())
    reader = None
    if profile == "oauth-reader":
        from .oauth import OwnerReader, ReaderConfig

        config = ReaderConfig.model_validate(raw)
        reader = OwnerReader(config, set(env["HUB_HOSTS"].split(",")))
    elif profile == "private":
        config = Config.model_validate(raw)
    else:
        raise ValueError("Unrecognized service mode")
    if mode == "sqlite" and not cloud:
        from reference.sqlite_store import SQLiteStore

        store = SQLiteStore(Path(env["HUB_DIR"]))
    elif mode == "firestore":
        from google.cloud import firestore

        from .cloud import FirestoreStore

        database = env["HUB_DATABASE"]
        project = env["HUB_PROJECT"]
        if not project or not database or database == "(default)":
            raise ValueError
        if cloud and (
            "FIRESTORE_EMULATOR_HOST" in env or "GOOGLE_APPLICATION_CREDENTIALS" in env
        ):
            raise ValueError
        store = FirestoreStore(firestore.Client(project=project, database=database))
    else:
        raise ValueError
    hosts = set(env["HUB_HOSTS"].split(","))
    bind = "0.0.0.0" if cloud or env.get("HUB_CONTAINER") == "1" else "127.0.0.1"
    return create_app(Datasets(config, store), hosts, reader=reader), bind, port


def main():
    try:
        app, host, port = build(os.environ)
    except Exception:
        raise SystemExit("Invalid configuration or unavailable storage") from None
    logging.disable(logging.WARNING)
    uvicorn.run(
        app,
        host=host,
        port=port,
        proxy_headers=False,
        access_log=False,
        ws="none",
        log_level="error",
        server_header=False,
    )


if __name__ == "__main__":
    main()
