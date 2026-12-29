"""A small publication boundary for normalized, versioned JSON snapshots."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import Enum, auto
from threading import Lock
from typing import Protocol

_LIMIT = 128 * 1024
_FIELDS = {"dataset", "provider", "source", "sequence", "rows"}


class Decision(Enum):
    CREATE = auto()
    REPLAY = auto()
    COLLISION = auto()
    STALE = auto()


def immutable_decision(existing: object | None, candidate: object) -> Decision:
    """Compare a version or manifest at a fixed identity."""
    if existing is None:
        return Decision.CREATE
    if existing != candidate:
        return Decision.COLLISION
    return Decision.REPLAY


def pointer_decision(
    current: object | None,
    candidate: object,
    *,
    actual: str | None,
    proposed: str | None,
    expected: str | None,
) -> Decision:
    """Decide inside the caller's transaction. A current replay wins over stale input."""
    if current is not None and actual == proposed:
        return immutable_decision(current, candidate)
    if actual != expected:
        return Decision.STALE
    return Decision.CREATE


def publication_status(previous: str | None, published: str) -> str:
    """Describe a successful publication relative to the caller's initial read."""
    return "unchanged" if previous == published else "published"


class Conflict(Exception):
    """An existing version or the expected pointer conflicts with the request."""


def _name(value: str) -> bool:
    return type(value) is str and bool(re.fullmatch("[a-z][a-z0-9_]{0,62}", value))


@dataclass(frozen=True)
class Binding:
    dataset: str
    provider: str
    source: str
    key: str
    columns: tuple[tuple[str, type], ...]

    def __post_init__(self):
        if not all(map(_name, (self.dataset, self.provider, self.source, self.key))):
            raise ValueError("Invalid identifier")
        if type(self.columns) is not tuple or not all(
            type(pair) is tuple
            and len(pair) == 2
            and _name(pair[0])
            and pair[1] in (str, int)
            for pair in self.columns
        ):
            raise ValueError("Expected immutable column pairs")
        fields = dict(self.columns)
        if len(fields) != len(self.columns) or self.key not in fields:
            raise ValueError("A unique schema and declared primary key are required")


@dataclass(frozen=True)
class Grant:
    """Supplied by trusted host code after authentication."""

    dataset: str
    actions: frozenset[str]

    def require(self, dataset: str, action: str) -> None:
        if (
            self.dataset != dataset
            or type(self.actions) is not frozenset
            or action not in self.actions
        ):
            raise PermissionError("Access denied")


@dataclass(frozen=True)
class Snapshot:
    dataset: str
    sequence: int
    version: str
    payload: bytes

    def provenance(self) -> dict:
        obj = json.loads(self.payload)
        return {
            "dataset": self.dataset,
            "provider": obj["provider"],
            "source": obj["source"],
            "sequence": self.sequence,
            "version": self.version,
            "count": len(obj["rows"]),
        }


class Store(Protocol):
    """Trusted adapter. Commit must atomically compare the pointer and replace it."""

    def current(self, dataset: str) -> Snapshot | None: ...

    def commit(self, snapshot: Snapshot, *, expected: str | None) -> None:
        """Raise Conflict without writing if the current version differs from expected."""
        ...


class MemoryStore:
    """Single-process reference adapter. Keeps the current snapshot per dataset."""

    def __init__(self):
        self._lock = Lock()
        self._current: dict[str, Snapshot] = {}

    def current(self, dataset: str) -> Snapshot | None:
        with self._lock:
            return self._current.get(dataset)

    def commit(self, snapshot: Snapshot, *, expected: str | None) -> None:
        with self._lock:
            old = self._current.get(snapshot.dataset)
            if (old.version if old else None) != expected:
                raise Conflict("Pointer changed")
            self._current[snapshot.dataset] = snapshot


def _unique(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate field")
    return obj


def _snapshot(binding: Binding, raw: bytes) -> Snapshot:
    if type(raw) is not bytes or len(raw) > _LIMIT:
        raise ValueError("Expected a bounded byte string")
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise ValueError("Invalid JSON") from None
    if type(obj) is not dict or obj.keys() != _FIELDS:
        raise ValueError("Invalid envelope")
    for field in ("dataset", "provider", "source"):
        if obj[field] != getattr(binding, field):
            raise ValueError("Source binding mismatch")
    sequence = obj["sequence"]
    if type(sequence) is not int or not 0 < sequence < 2**63:
        raise ValueError("Invalid sequence")
    rows = obj["rows"]
    if type(rows) is not list or not rows:
        raise ValueError("Expected rows")
    schema = dict(binding.columns)
    seen = set()
    for row in rows:
        if type(row) is not dict or row.keys() != schema.keys():
            raise ValueError("Unexpected columns")
        if any(type(row[k]) is not kind for k, kind in schema.items()):
            raise ValueError("Invalid type")
        key = row[binding.key]
        if key == "" or key in seen:
            raise ValueError("Empty or duplicate primary key")
        seen.add(key)
    try:
        payload = json.dumps(
            obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    except UnicodeError:
        raise ValueError("Invalid text") from None
    if len(payload) > _LIMIT:
        raise ValueError("Normalized input exceeds size limit")
    return Snapshot(
        binding.dataset, sequence, hashlib.sha256(payload).hexdigest(), payload
    )


@dataclass(frozen=True)
class Dataset:
    binding: Binding
    store: Store

    def _current(self) -> Snapshot | None:
        old = self.store.current(self.binding.dataset)
        if old is not None:
            try:
                if old == _snapshot(self.binding, old.payload):
                    return old
            except ValueError:
                pass
            raise Conflict("Stored snapshot failed verification")
        return None

    def read(self, grant: Grant) -> Snapshot | None:
        grant.require(self.binding.dataset, "read")
        return self._current()

    def publish(self, grant: Grant, raw: bytes, *, expected: str | None) -> Snapshot:
        grant.require(self.binding.dataset, "publish")
        new = _snapshot(self.binding, raw)
        old = self._current()
        decision = pointer_decision(
            old,
            new,
            actual=old.version if old else None,
            proposed=new.version,
            expected=expected,
        )
        if decision is Decision.REPLAY:
            return new
        if decision is not Decision.CREATE:
            raise Conflict("Unexpected current version")
        if old is not None and new.sequence <= old.sequence:
            raise Conflict("Sequence must advance")
        self.store.commit(new, expected=expected)
        return new
