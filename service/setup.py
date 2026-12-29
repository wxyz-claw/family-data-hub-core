"""Create a new single-owner configuration outside the source tree."""

import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

from dataset_pointer_core import MemoryStore

from reference.sqlite_store import SQLiteStore

from .domain import Config, Datasets, strict_json


def provision(registry, directory):
    directory = directory.resolve()
    if directory.is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("Keep state outside the source tree")
    datasets = strict_json(registry.read_bytes())
    names = [item["dataset"] for item in datasets]
    keys = {role: secrets.token_urlsafe(32) for role in ["read", "publish"]}
    access = [
        {
            "sha256": hashlib.sha256(key.encode()).hexdigest(),
            "read": names if role == "read" else [],
            "publish": names if role == "publish" else [],
        }
        for role, key in keys.items()
    ]
    cfg = Config.model_validate({"datasets": datasets, "access": access})
    Datasets(cfg, MemoryStore())
    directory.mkdir(mode=0o700)
    for name, content in {**keys, "config.json": json.dumps(cfg.model_dump())}.items():
        with os.fdopen(
            os.open(directory / name, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w"
        ) as f:
            f.write(content)
    SQLiteStore.create(directory)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Usage: python -m service.setup REGISTRY NEW_DIRECTORY")
    try:
        provision(Path(sys.argv[1]), Path(sys.argv[2]))
    except Exception:
        raise SystemExit(
            "Initialization failed. Check schema and use a new private directory."
        ) from None
