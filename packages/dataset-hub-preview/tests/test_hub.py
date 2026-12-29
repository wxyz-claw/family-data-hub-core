import unittest
from dataclasses import replace
from unittest.mock import patch

from dataset_pointer_core import Conflict, Dataset, Grant, MemoryStore
from dataset_hub_preview import Catalog, Definition, Hub, Source

D = Definition("garden", "plot", (("plot", str), ("sprouts", int)))
S = Source("garden", "seed_club", "tray_a")
R = Grant("garden", frozenset({"read"}))
W = Grant("garden", frozenset({"publish"}))
CSV = b"plot,sprouts\nnorth,7\nsouth,3\n"


class HubTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.hub = Hub(Catalog((D,), (S,)), self.store)
        self.first = self.hub.ingest(W, S, CSV, sequence=1, expected=None)

    def test_definition_and_mapping_errors(self):
        for defs, feeds in (
            ((), ()), ((D, D), (S,)), ((D,), ()), ((D,), (S, S)),
            ((D,), (replace(S, dataset="unknown"),)),
            ((D, replace(D, name="other")), (S, replace(S, dataset="other"))),
            ((replace(D, primary_key="missing"),), (S,)),
            ((replace(D, columns=(("plot", str), ("plot", int))),), (S,)),
            ((D,), (replace(S, provider="../invalid"),)),
        ):
            with self.subTest(defs=defs, feeds=feeds), self.assertRaises(ValueError):
                Catalog(defs, feeds)

    def test_provenance_and_exact_replay(self):
        with patch.object(self.store, "commit", side_effect=AssertionError("unexpected write")):
            retry = self.hub.ingest(W, S, CSV.replace(b"\n", b"\r\n"), sequence=1, expected=None)
        self.assertEqual(self.first, retry)
        self.assertEqual(self.hub.provenance(R, D.name), {
            "dataset": "garden", "provider": "seed_club", "source": "tray_a",
            "sequence": 1, "count": 2, "version": self.first.version,
        })

    def test_bad_csv_never_advances_pointer(self):
        for bad in (
            b"", b"plot,sprouts\n", b"plot,plot\nx,1", b"plot,sprouts\nx",
            b"plot,sprouts\nx,1,3", b"plot,sprouts\nx,False",
            b"plot,sprouts\nx,2.0", b"plot,sprouts\nx,02", b"plot,sprouts\n,7",
            b"plot,sprouts\nx,1\nx,2", b'plot,sprouts\n"x,1', b"\xff", b"x" * 131073,
        ):
            with self.subTest(length=len(bad)), self.assertRaises(ValueError):
                self.hub.ingest(W, S, bad, sequence=2, expected=self.first.version)
            self.assertEqual(self.hub.read(R, D.name), self.first)

    def test_deny_before_parsing_or_storage(self):
        with patch.object(self.store, "current", side_effect=AssertionError("unexpected read")):
            for actor, src in (
                (R, S), (W, replace(S, dataset="other")), (W, replace(S, feed="unknown")),
                (W, replace(S, provider="unknown")),
            ):
                with self.assertRaises(PermissionError):
                    self.hub.ingest(actor, src, b"bad", sequence=1, expected=None)
            with self.assertRaises(PermissionError):
                self.hub.provenance(W, "garden")
            with self.assertRaises(PermissionError):
                self.hub.read(R, "other")

    def test_two_independent_datasets(self):
        other = replace(S, dataset="orchard", feed="tray_b")
        catalog = Catalog((D, replace(D, name="orchard")), (S, other))
        hub = Hub(catalog, self.store)
        both = Grant("orchard", frozenset({"read", "publish"}))
        self.assertIsNone(hub.provenance(both, "orchard"))
        second = hub.ingest(both, other, CSV, sequence=1, expected=None)
        self.assertNotEqual(self.first.version, second.version)
        self.assertEqual(hub.read(R, "garden"), self.first)
        self.assertEqual(hub.read(both, "orchard"), second)

    def test_conflict_and_interruption(self):
        for seq, version in ((2, "stale"), (1, self.first.version)):
            with self.assertRaises(Conflict):
                self.hub.ingest(W, S, CSV.replace(b"7", b"8"), sequence=seq, expected=version)
        with patch.object(self.store, "commit", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.hub.ingest(W, S, CSV, sequence=2, expected=self.first.version)
        self.assertEqual(self.hub.read(R, D.name), self.first)
        second = self.hub.ingest(W, S, CSV, sequence=2, expected=self.first.version)
        self.assertEqual(self.hub.provenance(R, "garden")["version"], second.version)

    def test_read_revalidates_store(self):
        for corrupt in (replace(self.first, payload=b"{}"), replace(self.first, sequence=True)):
            with patch.object(self.store, "current", return_value=corrupt):
                with self.assertRaises(Conflict):
                    self.hub.read(R, "garden")

    def test_no_engine_fallback(self):
        with patch.object(Dataset, "publish", side_effect=RuntimeError("installed engine")):
            with self.assertRaisesRegex(RuntimeError, "installed engine"):
                self.hub.ingest(W, S, CSV, sequence=2, expected=self.first.version)

    def test_no_invalid_store_metadata_on_replay_or_new_version(self):
        for wrong in (True, 1.0):
            broken = replace(self.first, sequence=wrong)
            with patch.object(self.store, "current", return_value=broken):
                for seq in (1, 2):
                    with self.subTest(seq=seq, kind=type(wrong).__name__), self.assertRaises(Conflict):
                        self.hub.ingest(W, S, CSV, sequence=seq, expected=self.first.version)
                with self.assertRaises(Conflict):
                    self.hub.ingest_json(W, S, self.first.payload, expected=None)
            self.assertEqual(self.store.current("garden"), self.first)

    def test_json_and_csv_have_same_identity(self):
        with patch.object(self.store, "commit", side_effect=AssertionError("replay wrote")):
            copy = self.hub.ingest_json(W, S, self.first.payload, expected=None)
            self.assertEqual(copy, self.first)
        csv = b"plot,sprouts\n001,20\n"
        doc = (
            b'{"provider":"seed_club", "dataset":"garden", "source":"tray_a",'
            b'"sequence":2,"rows":[{"sprouts":20,"plot":"001"}]}'
        )
        second = self.hub.ingest_json(W, S, doc, expected=self.first.version)
        self.assertEqual(self.hub.ingest(W, S, csv, sequence=2, expected=None), second)
        self.assertIn(b'"plot":"001"', second.payload)
        self.assertEqual(self.hub.provenance(R, "garden")["source"], "tray_a")

    def test_json_rejection_before_store_access(self):
        with patch.object(self.store, "current", side_effect=AssertionError("unexpected access")):
            for actor, source in ((R, S), (W, replace(S, feed="x")), (W, replace(S, dataset="x"))):
                with self.assertRaises(PermissionError):
                    self.hub.ingest_json(actor, source, b"{", expected=None)
            raw = self.first.payload
            for bad in (raw.replace(b'"sequence":1', b'"sequence":1,"sequence":1'),
                        raw.replace(b'tray_a', b'tray_x'), raw.replace(b'"sequence":1', b'"sequence":true'),
                        raw.replace(b'seed_club', b'unregistered'), b"{"):
                with self.assertRaises(ValueError):
                    self.hub.ingest_json(W, S, bad, expected=self.first.version)
