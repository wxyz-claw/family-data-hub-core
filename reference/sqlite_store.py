"""Local SQLite adapter for a trusted host. Send client requests through Hub."""

import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

from dataset_pointer_core import Conflict, Snapshot


class StoreBusy(TimeoutError):
    """Another connection holds the database lock. Reread before retrying."""


_APP_ID = 0x44485542
_FORMAT = 1
_TABLE = """CREATE TABLE snapshots (
    dataset TEXT PRIMARY KEY NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    version TEXT NOT NULL,
    payload BLOB NOT NULL
) STRICT"""


def _private(path: Path, directory: bool) -> None:
    info = path.lstat()
    kind_ok = (
        stat.S_ISDIR(info.st_mode)
        if directory
        else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    )
    if not kind_ok or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Expected a dedicated, owner-only storage path")


def _file(root: Path) -> Path:
    if os.name != "posix" or sqlite3.sqlite_version_info < (3, 37, 0):
        raise RuntimeError("Requires a POSIX filesystem and SQLite 3.37 or newer")
    root = Path(root).absolute()
    _private(root, True)
    return root / "snapshots.db"


@contextmanager
def _open(path: Path):
    _private(path.parent, True)
    _private(path, False)
    # Existing files only. Losing a store must never silently create an empty one.
    try:
        with closing(
            sqlite3.connect(
                path.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=0.25
            )
        ) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            yield db
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise StoreBusy("Database busy") from exc
        raise


def _check(db: sqlite3.Connection) -> None:
    identity = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    objects = db.execute(
        "SELECT sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
    ).fetchall()
    if (identity, version, objects) != (_APP_ID, _FORMAT, [(_TABLE,)]):
        raise ValueError("Unknown or incomplete store format")


class SQLiteStore:
    """One trusted owner per directory. Each dataset keeps its current snapshot."""

    @classmethod
    def create(cls, directory: Path):
        path = _file(directory)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        # Leave a failed initialization for explicit inspection. Never overwrite it.
        with _open(path) as db, db:
            db.execute("BEGIN EXCLUSIVE")
            db.execute(f"PRAGMA application_id={_APP_ID}")
            db.execute(f"PRAGMA user_version={_FORMAT}")
            db.execute(_TABLE)
        return cls(directory)

    def __init__(self, directory: Path):
        self.path = _file(directory)
        with _open(self.path) as db:
            _check(db)

    def current(self, dataset: str) -> Snapshot | None:
        with _open(self.path) as db:
            _check(db)
            row = db.execute(
                "SELECT dataset, sequence, version, payload FROM snapshots WHERE dataset=?",
                (dataset,),
            ).fetchone()
        return Snapshot(*row) if row is not None else None

    def commit(self, snapshot: Snapshot, *, expected: str | None) -> None:
        """Store only validated snapshots supplied by the shared publication engine."""
        if type(snapshot.sequence) is not int:
            raise Conflict("Stored sequence must be an integer")
        values = (
            snapshot.sequence,
            snapshot.version,
            snapshot.payload,
            snapshot.dataset,
        )
        with _open(self.path) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _check(db)
            if expected is None:
                cursor = db.execute(
                    "INSERT INTO snapshots(sequence,version,payload,dataset) "
                    "VALUES (?,?,?,?) ON CONFLICT(dataset) DO NOTHING",
                    values,
                )
            else:
                cursor = db.execute(
                    "UPDATE snapshots SET sequence=?, version=?, payload=? "
                    "WHERE dataset=? AND version=?",
                    (*values, expected),
                )
            if cursor.rowcount != 1:
                raise Conflict("Pointer changed")
