"""Export only reviewed production build inputs into a new directory."""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "Dockerfile",
    "LICENSE",
    "packages/dataset-pointer-core/src/dataset_pointer_core/__init__.py",
    "packages/dataset-hub-preview/src/dataset_hub_preview/__init__.py",
    "reference/__init__.py",
    "reference/sqlite_store.py",
    "service/requirements.txt",
    "service/__init__.py",
    "service/__main__.py",
    "service/app.py",
    "service/domain.py",
    "service/oauth.py",
    "service/cloud.py",
)


def export(out):
    if out.resolve().is_relative_to(ROOT):
        raise ValueError("Use a new directory outside the source tree")
    manifest = json.loads((ROOT / "release-inputs.json").read_bytes())["sources"]
    out.mkdir(mode=0o700)
    for name in FILES:
        src = ROOT / name
        if src.resolve() != src or not src.is_file() or src.stat().st_nlink != 1:
            raise ValueError(name)
        raw = src.read_bytes()
        if hashlib.sha256(raw).hexdigest() != manifest[name]:
            raise ValueError(name)
        dest = out / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    print(f"Exported {len(FILES)} runtime build inputs")


if __name__ == "__main__":
    export(Path(sys.argv[1]))
