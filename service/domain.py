"""Transport-independent access, provider and query contracts."""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Literal, Protocol

from dataset_hub_preview import Catalog, Definition, Hub, Source
from dataset_pointer_core import Conflict, Grant, Store
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Registration(Strict):
    dataset: str
    provider: str
    feed: str
    key: str
    columns: dict[str, Literal["int", "str"]] = Field(min_length=1, max_length=64)


class Permissions(Strict):
    read: list[str]
    publish: list[str]

    def grant(self, dataset: str, action: str) -> Grant:
        allowed = frozenset(
            name for name in ("read", "publish") if dataset in getattr(self, name)
        )
        grant = Grant(dataset, allowed)
        grant.require(dataset, action)
        return grant


class Access(Permissions):
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


class Registry(Strict):
    datasets: list[Registration] = Field(min_length=1, max_length=32)


class Config(Registry):
    access: list[Access] = Field(min_length=1, max_length=64)


class Page(Strict):
    limit: StrictInt = Field(default=20, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=256)
    where: dict[str, StrictInt | StrictStr] = Field(default_factory=dict, max_length=8)
    select: list[str] | None = Field(default=None, min_length=1, max_length=64)


def strict_json(raw: bytes):
    def unique(pairs):
        obj = dict(pairs)
        if len(pairs) != len(obj):
            raise ValueError("Duplicate field")
        return obj

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise ValueError("Invalid JSON") from None


@dataclass(frozen=True)
class Batch:
    media: str
    payload: bytes
    sequence: int | None = None


class Provider(Protocol):
    def fetch(self, source: Source) -> Batch:
        """Return one bounded batch for a trusted binding, with no client-selected URL."""
        ...


class Datasets:
    def __init__(self, config: Registry, store: Store):
        self.sources = {
            d.dataset: Source(d.dataset, d.provider, d.feed) for d in config.datasets
        }
        types = {"int": int, "str": str}
        definitions = tuple(
            Definition(
                d.dataset, d.key, tuple((k, types[t]) for k, t in d.columns.items())
            )
            for d in config.datasets
        )
        self.hub = Hub(Catalog(definitions, tuple(self.sources.values())), store)
        self.access = config.access if isinstance(config, Config) else []
        if len({a.sha256 for a in self.access}) != len(self.access):
            raise ValueError("Repeated credential")
        for a in self.access:
            names = set(a.read + a.publish)
            if not names or not names <= self.sources.keys():
                raise ValueError("Unbound grant")

    def authenticate(self, header: str) -> Access | None:
        if not re.fullmatch(r"(?i:Bearer) [a-zA-Z0-9_-]{43,128}", header):
            return None
        digest = hashlib.sha256(header[7:].encode("ascii")).hexdigest()
        match = None
        for entry in self.access:
            if hmac.compare_digest(entry.sha256, digest):
                match = entry
        return match

    def list(self, actor: Permissions) -> dict:
        # Schema discovery costs no storage reads, including for unpublished feeds.
        return {"datasets": [self.describe(n) for n in self.sources if n in actor.read]}

    def describe(self, name: str) -> dict:
        binding = self.hub.catalog.resolve(name)
        return {
            "id": name,
            "tables": ["rows"],
            "key": binding.key,
            "columns": {key: kind.__name__ for key, kind in binding.columns},
            "provider": binding.provider,
            "source": binding.source,
        }

    def version(self, actor: Permissions, name: str) -> dict:
        obj = self.hub.read(actor.grant(name, "read"), name)
        return {
            "dataset": name,
            "current_version": obj.version if obj else None,
            "provenance": obj.provenance() if obj else None,
        }

    def get(self, actor: Permissions, name: str) -> dict:
        version = self.version(actor, name)
        return {**self.describe(name), **version}

    def ingest(
        self, actor: Permissions, name: str, provider: Provider, expected: str | None
    ) -> dict:
        grant = actor.grant(name, "publish")
        source = self.sources[name]
        batch = provider.fetch(source)
        if batch.media == "text/csv" and type(batch.sequence) is int:
            snapshot = self.hub.ingest(
                grant, source, batch.payload, sequence=batch.sequence, expected=expected
            )
        elif batch.media == "application/json" and batch.sequence is None:
            snapshot = self.hub.ingest_json(
                grant, source, batch.payload, expected=expected
            )
        else:
            raise ValueError("Expected CSV with sequence or a JSON envelope")
        return snapshot.provenance()

    def query(self, actor: Permissions, name: str, table: str, page: Page) -> dict:
        grant = actor.grant(name, "read")
        if table != "rows":
            raise ValueError("Unknown table")
        binding = self.hub.catalog.resolve(name)
        columns = dict(binding.columns)
        keys = page.select or list(columns)
        if len(set(keys)) != len(keys) or not set(keys) <= columns.keys():
            raise ValueError("Invalid projection")
        if any(type(value) is not columns.get(k) for k, value in page.where.items()):
            raise ValueError("Invalid filter")
        obj = self.hub.read(grant, name)
        if obj is None:
            raise LookupError("Unpublished dataset")
        identity = json.dumps([name, table, page.where, keys], sort_keys=True)
        query_id = hashlib.sha256(identity.encode()).hexdigest()
        prefix = f"{obj.version}.{query_id}."
        offset = 0
        if page.cursor is not None:
            if not re.fullmatch(
                r"[0-9a-f]{64}\.[0-9a-f]{64}\.[1-9][0-9]{0,5}", page.cursor
            ):
                raise ValueError("Invalid cursor")
            if not page.cursor.startswith(prefix):
                raise Conflict("Snapshot or query changed")
            offset = int(page.cursor[len(prefix) :])
        rows = [
            row
            for row in json.loads(obj.payload)["rows"]
            if all(row[k] == v for k, v in page.where.items())
        ]
        if page.cursor and offset >= len(rows):
            raise ValueError("Cursor out of range")
        end = offset + page.limit
        return {
            "dataset": name,
            "dataset_version": obj.version,
            "provenance": obj.provenance(),
            "items": [{key: row[key] for key in keys} for row in rows[offset:end]],
            "next_cursor": prefix + str(end) if end < len(rows) else None,
        }
