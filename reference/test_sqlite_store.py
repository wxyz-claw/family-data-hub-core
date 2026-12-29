"""Offline contract tests exercising the real Hub with a fresh private database."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from dataset_hub_preview import Catalog, Definition, Hub, Source
from dataset_pointer_core import Conflict, Grant

from reference.sqlite_store import SQLiteStore, StoreBusy

FEED = Source("garden", "seed_club", "tray_a")
SCHEMA = Definition("garden", "plot", (("plot", str), ("sprouts", int)))
CATALOG = Catalog((SCHEMA,), (FEED,))
R = Grant("garden", frozenset({"read"}))
W = Grant("garden", frozenset({"publish"}))
CSV = b"plot,sprouts\n001,7\n"


class SQLiteContracts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = SQLiteStore.create(self.root)
        self.hub = Hub(CATALOG, self.store)

    def write(self, seq=1, expected=None, raw=CSV):
        return self.hub.ingest(W, FEED, raw, sequence=seq, expected=expected)

    def reopen(self):
        return Hub(CATALOG, SQLiteStore(self.root))

    def test_restart_and_replay_do_not_write(self):
        first = self.write()
        self.assertEqual(self.reopen().read(R, FEED.dataset), first)
        self.assertEqual(self.reopen().provenance(R, FEED.dataset), first.provenance())
        with patch.object(
            SQLiteStore, "commit", side_effect=AssertionError("extra write")
        ):
            self.assertEqual(
                self.reopen().ingest_json(W, FEED, first.payload, expected=None), first
            )
        second = self.write(2, first.version)
        self.assertEqual(self.reopen().read(R, FEED.dataset), second)

    def test_grants_and_bindings_block_access_before_sql(self):
        with (
            patch.object(SQLiteStore, "current", side_effect=AssertionError("read")),
            patch.object(SQLiteStore, "commit", side_effect=AssertionError("write")),
        ):
            with self.assertRaises(PermissionError):
                self.hub.read(W, "garden")
            with self.assertRaises(PermissionError):
                self.hub.provenance(Grant("other", R.actions), "garden")
            for grant, feed in ((R, FEED), (W, replace(FEED, provider="other"))):
                with self.assertRaises(PermissionError):
                    self.hub.ingest(grant, feed, b"bad", sequence=1, expected=None)

    def test_invalid_and_stale_updates_keep_the_healthy_pointer(self):
        first = self.write()
        with self.assertRaises(ValueError):
            self.write(2, first.version, CSV + b"001,8\n")
        with self.assertRaises(Conflict):
            self.write(2, "stale")
        with self.assertRaises(Conflict):
            self.write(1, first.version, CSV.replace(b"7", b"8"))
        self.assertEqual(self.reopen().read(R, "garden"), first)

    def test_two_stores_compare_the_version_at_commit(self):
        other = SQLiteStore(self.root)
        first = self.write()
        with self.assertRaises(Conflict):
            other.commit(first, expected=None)
        before = other.current("garden")
        second = self.write(2, first.version)
        with self.assertRaises(Conflict):
            other.commit(first, expected=before.version)
        self.assertEqual(other.current("garden"), second)
        with self.assertRaises(Conflict):
            other.commit(replace(first, dataset="absent"), expected=first.version)
        self.assertIsNone(other.current("absent"))

    def test_interruption_after_update_rolls_back(self):
        first = self.write()
        real = sqlite3.connect

        def reject_commit(*args, **kwargs):
            db = real(*args, **kwargs)
            db.set_authorizer(
                lambda kind, op, *_: (
                    sqlite3.SQLITE_DENY
                    if kind == sqlite3.SQLITE_TRANSACTION and op == "COMMIT"
                    else sqlite3.SQLITE_OK
                )
            )
            return db

        with patch("sqlite3.connect", side_effect=reject_commit):
            with self.assertRaises(sqlite3.DatabaseError):
                self.write(2, first.version)
        self.assertEqual(self.reopen().read(R, "garden"), first)
        self.assertEqual(self.write(2, first.version).sequence, 2)

    def test_lock_contention_is_distinct_from_conflict(self):
        first = self.write()
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            with self.assertRaises(StoreBusy):
                self.write(2, first.version)
            db.rollback()
        self.assertEqual(self.reopen().read(R, "garden"), first)

    def test_damaged_payload_or_identity_fails_closed(self):
        first = self.write()
        for field, value, original in (
            ("payload", b"{}", first.payload),
            ("version", "0" * 64, first.version),
            ("sequence", 2, first.sequence),
        ):
            with closing(sqlite3.connect(self.store.path, isolation_level=None)) as db:
                db.execute(f"UPDATE snapshots SET {field} = ?", (value,))
                with self.assertRaises(Conflict):
                    self.reopen().read(R, "garden")
                with self.assertRaises(Conflict):
                    self.write(2, first.version)
                db.execute(f"UPDATE snapshots SET {field} = ?", (original,))
        self.assertEqual(self.reopen().read(R, "garden"), first)

    def test_private_files_and_separate_owner_roots(self):
        first = self.write()
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            SQLiteStore.create(self.root)
        with tempfile.TemporaryDirectory() as tmp:
            other = Path(tmp).resolve()
            fresh = Hub(CATALOG, SQLiteStore.create(other))
            self.assertIsNone(fresh.read(R, "garden"))
            os.chmod(other, 0o755)
            with self.assertRaises(PermissionError):
                fresh.read(R, "garden")
        self.assertEqual(self.reopen().read(R, "garden"), first)

    def test_lost_file_is_never_silently_recreated(self):
        self.write()
        self.store.path.rename(self.root / "moved")
        with self.assertRaises(FileNotFoundError):
            self.write()
        self.assertFalse(self.store.path.exists())
        self.store.path.symlink_to(self.root / "moved")
        with self.assertRaises(PermissionError):
            self.reopen()

    def test_unknown_store_format_is_not_adopted(self):
        with closing(sqlite3.connect(self.store.path, isolation_level=None)) as db:
            db.execute("PRAGMA user_version = 99")
        with self.assertRaises(ValueError):
            self.reopen()
        with self.assertRaises(ValueError):
            self.write()

    def test_store_rechecks_private_storage_and_sequence(self):
        first = self.write()
        with self.assertRaises(Conflict):
            self.store.commit(replace(first, sequence=True), expected=first.version)
        self.assertEqual(self.reopen().read(R, "garden"), first)
        os.chmod(self.store.path, 0o644)
        with self.assertRaises(PermissionError):
            self.hub.read(R, "garden")

    def test_no_second_writer_can_win_on_the_same_base(self):
        # Two separate Hub reads complete before the first actual SQLite write.
        first = self.write()
        other = self.reopen()
        actual_commit = self.store.commit
        winner = []

        def another_writer(snapshot, *, expected):
            winner.append(other.ingest(W, FEED, CSV, sequence=2, expected=expected))
            actual_commit(snapshot, expected=expected)

        with patch.object(self.store, "commit", side_effect=another_writer):
            with self.assertRaises(Conflict):
                self.write(2, first.version, CSV.replace(b"7", b"9"))
        self.assertEqual(self.reopen().read(R, "garden"), winner[0])
