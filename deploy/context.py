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


GOOGLE_FILES = (
    "deploy/google.Dockerfile",
    "LICENSE",
    "packages/dataset-pointer-core/src/dataset_pointer_core/__init__.py",
    "packages/dataset-hub-preview/src/dataset_hub_preview/__init__.py",
    "packages/hub-google-auth/src/hub_google_auth/__init__.py",
    "service/google-requirements.txt",
    "service/__init__.py",
    "service/app.py",
    "service/domain.py",
    "service/cloud.py",
    "service/oauth.py",
    "service/google_reader.py",
)


def export(out, *, google=False):
    files = GOOGLE_FILES if google else FILES
    if out.resolve().is_relative_to(ROOT):
        raise ValueError("Use a new directory outside the source tree")
    manifest = json.loads((ROOT / "release-inputs.json").read_bytes())["sources"]
    out.mkdir(mode=0o700)
    for name in files:
        src = ROOT / name
        if src.resolve() != src or not src.is_file() or src.stat().st_nlink != 1:
            raise ValueError(name)
        raw = src.read_bytes()
        if hashlib.sha256(raw).hexdigest() != manifest[name]:
            raise ValueError(name)
        dest = out / ("Dockerfile" if name == "deploy/google.Dockerfile" else name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    print(f"Exported {len(files)} runtime build inputs")


if __name__ == "__main__":
    if len(sys.argv) == 2:
        export(Path(sys.argv[1]))
    elif len(sys.argv) == 3 and sys.argv[1] == "--google-reader":
        export(Path(sys.argv[2]), google=True)
    else:
        raise SystemExit("Usage: context.py [--google-reader] NEW_DIRECTORY")
