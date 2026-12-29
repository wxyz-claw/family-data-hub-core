"""Offline, host-bound CSV and JSON ingestion using one installed publication engine."""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass
from types import MappingProxyType

from dataset_pointer_core import Binding, Conflict, Dataset, Grant, Snapshot, Store


@dataclass(frozen=True)
class Definition:
    name: str
    primary_key: str
    columns: tuple[tuple[str, type], ...]


@dataclass(frozen=True)
class Source:
    dataset: str
    provider: str
    feed: str


class Catalog:
    """Bind each definition once. A provider can offer several distinct feeds."""

    def __init__(self, definitions: tuple[Definition, ...], sources: tuple[Source, ...]):
        by_name = {definition.name: definition for definition in definitions}
        if not by_name or len(by_name) != len(definitions):
            raise ValueError("Expected distinct dataset definitions")
        bindings = {}
        feeds = set()
        for item in sources:
            definition = by_name.get(item.dataset)
            pair = (item.provider, item.feed)
            if definition is None or item.dataset in bindings or pair in feeds:
                raise ValueError("Unknown or ambiguous source binding")
            bindings[item.dataset] = Binding(
                item.dataset, item.provider, item.feed,
                definition.primary_key, definition.columns,
            )
            feeds.add(pair)
        if bindings.keys() != by_name.keys():
            raise ValueError("A definition has no source")
        self._bindings = MappingProxyType(bindings)

    def resolve(self, name: str) -> Binding:
        try:
            return self._bindings[name]
        except KeyError:
            raise PermissionError("Unbound dataset") from None


def _decode(binding: Binding, raw: bytes, sequence: int) -> bytes:
    if type(raw) is not bytes or len(raw) > 128 * 1024:
        raise ValueError("CSV exceeds the input limit or is not bytes")
    try:
        reader = csv.reader(io.StringIO(raw.decode("utf-8"), newline=""), strict=True)
        header = next(reader, None)
        if header != [name for name, _ in binding.columns]:
            raise ValueError("Expected the declared header in order")
        rows = []
        for record in reader:
            row = {}
            for (name, kind), value in zip(binding.columns, record, strict=True):
                if kind is int:
                    if re.fullmatch(r"0|-?[1-9][0-9]*", value) is None:
                        raise ValueError("Expected decimal integer")
                    row[name] = int(value)
                else:
                    row[name] = value
            rows.append(row)
    except (UnicodeError, csv.Error):
        raise ValueError("Malformed UTF-8 CSV") from None
    return json.dumps({
        "dataset": binding.dataset, "provider": binding.provider,
        "source": binding.source, "sequence": sequence, "rows": rows,
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class _Store:
    """Enforce strict sequence types before the engine compares snapshots."""

    raw: Store

    def current(self, dataset: str) -> Snapshot | None:
        snapshot = self.raw.current(dataset)
        if snapshot is not None and type(snapshot.sequence) is not int:
            raise Conflict("Store returned a non-integer sequence")
        return snapshot

    def commit(self, snapshot: Snapshot, *, expected: str | None) -> None:
        self.raw.commit(snapshot, expected=expected)


class Hub:
    """The host provides a trusted catalog, store and grants after authentication."""

    def __init__(self, catalog: Catalog, store: Store):
        self.catalog = catalog
        self.store = _Store(store)

    def _source(self, grant: Grant, source: Source) -> Binding:
        grant.require(source.dataset, "publish")
        binding = self.catalog.resolve(source.dataset)
        if (source.provider, source.feed) != (binding.provider, binding.source):
            raise PermissionError("Source does not match the registered feed")
        return binding

    def ingest(
        self, grant: Grant, source: Source, raw: bytes, *,
        sequence: int, expected: str | None,
    ) -> Snapshot:
        binding = self._source(grant, source)
        payload = _decode(binding, raw, sequence)
        return Dataset(binding, self.store).publish(grant, payload, expected=expected)

    def ingest_json(
        self, grant: Grant, source: Source, raw: bytes, *, expected: str | None,
    ) -> Snapshot:
        """Consume an intact JSON envelope. Duplicate fields must reach the validator."""
        binding = self._source(grant, source)
        return Dataset(binding, self.store).publish(grant, raw, expected=expected)

    def read(self, grant: Grant, name: str) -> Snapshot | None:
        grant.require(name, "read")
        binding = self.catalog.resolve(name)
        return Dataset(binding, self.store).read(grant)

    def provenance(self, grant: Grant, name: str) -> dict | None:
        current = self.read(grant, name)
        return None if current is None else current.provenance()
