"""Exercise abrupt writer termination on one new temporary database only."""

import subprocess
import sys
import tempfile
from pathlib import Path

if not (
    sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode and __debug__
):
    raise RuntimeError("Use python3.12 -ISB verify_recovery.py")

ROOT = Path(__file__).resolve().parent
BOOT = """
from pathlib import Path
import sys
def deny(event, args):
    if event.startswith(("socket.", "subprocess.", "os.exec", "os.spawn", "os.system")):
        raise AssertionError("External access disabled")
sys.addaudithook(deny)
root = Path.cwd()
sys.path[:0] = [str(root), str(root/"packages/dataset-pointer-core/src"),
                str(root/"packages/dataset-hub-preview/src")]
from dataset_hub_preview import Catalog, Definition, Hub, Source
from dataset_pointer_core import Grant
from reference.sqlite_store import SQLiteStore
directory = Path(sys.argv[1])
feed = Source("garden", "seed_club", "tray_a")
catalog = Catalog((Definition("garden", "plot", (("plot", str), ("sprouts", int))),), (feed,))
grant = Grant("garden", frozenset({"publish", "read"}))
csv = b"plot,sprouts\\n001,7\\n"
"""
FIRST = """
hub = Hub(catalog, SQLiteStore.create(directory))
first = hub.ingest(grant, feed, csv, sequence=1, expected=None)
print(first.version)
"""
INTERRUPT = """
import os, sqlite3
from unittest.mock import patch
hub = Hub(catalog, SQLiteStore(directory))
first = hub.read(grant, "garden")
real = sqlite3.connect
def connection(*args, **kwargs):
    db = real(*args, **kwargs)
    db.execute("PRAGMA cache_size=2")
    def authorization(action, op, *_):
        if action == sqlite3.SQLITE_TRANSACTION and op == "COMMIT":
            os._exit(73)
        return sqlite3.SQLITE_OK
    db.set_authorizer(authorization)
    return db
with patch("sqlite3.connect", side_effect=connection):
    change = b"plot,sprouts\\n" + b"z" * 60000 + b",8\\n"
    hub.ingest(grant, feed, change, sequence=2, expected=first.version)
raise AssertionError("Expected child process interruption before commit")
"""
RESUME = """
hub = Hub(catalog, SQLiteStore(directory))
current = hub.read(grant, "garden")
assert current.sequence == 1
assert hub.ingest(grant, feed, csv, sequence=1, expected=None) == current
second = hub.ingest(grant, feed, csv, sequence=2, expected=current.version)
assert Hub(catalog, SQLiteStore(directory)).read(grant, "garden") == second
print(current.version)
"""


def run(directory, program, code=0):
    result = subprocess.run(
        [sys.executable, "-ISB", "-c", BOOT + program, str(directory)],
        cwd=ROOT,
        env={"HOME": str(directory), "PATH": "/usr/bin:/bin"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
    )
    if result.returncode != code:
        raise RuntimeError(f"Unexpected child exit {result.returncode}, wanted {code}")
    return result.stdout.strip()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        first = run(root, FIRST)
        run(root, INTERRUPT, 73)
        recovered = run(root, RESUME)
        assert len(first) == 64 and first == recovered
        print(
            "Abrupt exit before commit retained version one. Restart and version two passed."
        )
