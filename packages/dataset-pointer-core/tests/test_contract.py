"""Run these contracts against the installed library and each downstream adapter."""

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

from dataset_pointer_core import Binding, Conflict, Dataset, Grant, MemoryStore


class Decisions(unittest.TestCase):
    def test_pointer_and_immutable_history(self):
        from dataset_pointer_core import (
            Decision,
            immutable_decision,
            pointer_decision,
            publication_status,
        )

        current = {"opaque": {"n": 1}}
        different = {"opaque": {"n": 2}}
        for prior, proposal, actual, new, expected, result in (
            (None, current, None, "a", None, Decision.CREATE),
            (None, current, None, "a", "x", Decision.STALE),
            (current, current.copy(), "a", "a", "x", Decision.REPLAY),
            (current, different, "a", "a", "x", Decision.COLLISION),
            (current, different, "a", "b", "x", Decision.STALE),
            (current, different, "a", "b", "a", Decision.CREATE),
        ):
            self.assertIs(
                pointer_decision(
                    prior, proposal, actual=actual, proposed=new, expected=expected
                ),
                result,
            )
        self.assertIs(immutable_decision(None, current), Decision.CREATE)
        self.assertIs(immutable_decision(current, current.copy()), Decision.REPLAY)
        self.assertIs(immutable_decision(current, different), Decision.COLLISION)
        self.assertEqual(publication_status("a", "a"), "unchanged")
        self.assertEqual(publication_status(None, "a"), "published")


def packet(sequence=1, **overrides):
    value = {
        "dataset": "rain_lab",
        "provider": "demo_cloud",
        "source": "gauge_blue",
        "sequence": sequence,
        "rows": [{"sample": "A", "mm": 7}],
    }
    return json.dumps(value | overrides).encode()


class Contract(unittest.TestCase):
    make_store = staticmethod(MemoryStore)

    def setUp(self):
        self.schema = Binding(
            "rain_lab",
            "demo_cloud",
            "gauge_blue",
            "sample",
            (("sample", str), ("mm", int)),
        )
        self.store = self.make_store()
        self.client = Dataset(self.schema, self.store)
        self.reader = Grant("rain_lab", frozenset({"read"}))
        self.writer = Grant("rain_lab", frozenset({"publish"}))

    def send(self, raw, expected=None):
        return self.client.publish(self.writer, raw, expected=expected)

    def current(self):
        return self.client.read(self.reader)

    def test_read_provenance_and_reordered_replay(self):
        self.assertIsNone(self.current())
        first = self.send(packet())
        self.assertEqual(
            first, self.send(json.dumps(json.loads(packet()), sort_keys=True).encode())
        )
        self.assertEqual(
            self.current().provenance(),
            {
                "dataset": "rain_lab",
                "provider": "demo_cloud",
                "source": "gauge_blue",
                "sequence": 1,
                "count": 1,
                "version": first.version,
            },
        )
        self.assertEqual(len(first.version), 64)
        self.assertEqual(json.loads(first.payload)["rows"], [{"sample": "A", "mm": 7}])

    def test_invalid_never_moves_pointer(self):
        first = self.send(packet())
        for bad in (
            b"bad",
            b"{}",
            b"\xff",
            b" " * 131073,
            packet(dataset="unbound"),
            packet(provider="unbound"),
            packet(source="unbound"),
            packet(unknown=True),
            packet(True),
            packet(0),
            packet(2, rows=[]),
            packet(2, rows=[None]),
            packet(2, rows=[{"sample": "B", "mm": True}]),
            packet(2, rows=[{"sample": "", "mm": 3}]),
            packet(2, rows=[{"sample": "B", "mm": 3}] * 2),
            packet(2, rows=[{"sample": "B", "mm": 3, "extra": 1}]),
            packet(2).replace(b'"mm": 7', b'"mm": 9, "mm": 7'),
        ):
            with self.subTest(size=len(bad)):
                with self.assertRaises(ValueError):
                    self.send(bad, first.version)
                self.assertEqual(self.current(), first)

    def test_scope_and_binding(self):
        with self.assertRaises(PermissionError):
            self.client.publish(self.reader, packet(), expected=None)
        self.assertIsNone(self.current())
        self.send(packet())
        for grant in (self.writer, replace(self.reader, dataset="elsewhere")):
            with self.assertRaises(PermissionError):
                self.client.read(grant)
        with self.assertRaises(PermissionError):
            self.client.publish(
                replace(self.writer, dataset="elsewhere"), b"{}", expected=None
            )
        with self.assertRaises(Conflict):
            Dataset(replace(self.schema, source="other"), self.store).read(self.reader)

    def test_immutable_and_forward_only(self):
        first = self.send(packet())
        with self.assertRaises(Conflict):
            self.send(packet(1, rows=[{"sample": "A", "mm": 8}]), first.version)
        second = self.send(packet(2), first.version)
        for raw, expected in ((packet(1), second.version), (packet(3), first.version)):
            with self.assertRaises(Conflict):
                self.send(raw, expected)
            self.assertEqual(self.current(), second)

    def test_store_cas(self):
        first = self.send(packet())
        other = Dataset(self.schema, MemoryStore()).publish(
            self.writer, packet(2), expected=None
        )
        with self.assertRaises(Conflict):
            self.store.commit(other, expected=None)
        self.assertEqual(self.current(), first)

    def test_two_writers(self):
        first = self.send(packet())
        start = Barrier(2)

        store = self.store

        class Simultaneous:
            commit = store.commit

            def current(self, dataset):
                value = store.current(dataset)
                start.wait(timeout=3)
                return value

        both = Dataset(self.schema, Simultaneous())

        def run(sequence):
            try:
                return both.publish(
                    self.writer, packet(sequence), expected=first.version
                )
            except Conflict:
                return None

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(run, [2, 3]))
        self.assertEqual([v for v in results if v], [self.current()])

    def test_failure_and_lost_reply(self):
        first = self.send(packet())
        underlying = self.store

        class Fault:
            current = underlying.current
            after = False

            def commit(self, snapshot, *, expected):
                if self.after:
                    underlying.commit(snapshot, expected=expected)
                raise OSError("injected")

        fault = Fault()
        broken = Dataset(self.schema, fault)
        for after in (False, True):
            fault.after = after
            with self.assertRaises(OSError):
                broken.publish(self.writer, packet(2), expected=first.version)
            self.assertEqual(self.current().sequence, 2 if after else 1)
        self.assertEqual(self.send(packet(2), first.version), self.current())

    def test_invalid_stored_digest(self):
        first = self.send(packet())

        class Altered:
            def current(self, dataset):
                return replace(first, version="0" * 64)

        with self.assertRaises(Conflict):
            Dataset(self.schema, Altered()).read(self.reader)

    def test_schema_definition(self):
        for columns in (
            (("mm", int),),
            (("sample", str), ("sample", int)),
            (("sample", list),),
        ):
            with self.assertRaises(ValueError):
                replace(self.schema, columns=columns)


if __name__ == "__main__":
    unittest.main()
