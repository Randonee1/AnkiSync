"""Regression tests for Anki's exclusive WAL connection and local handoff."""

import os
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ankisync import live
from ankisync.repository import Repository
from ankisync.snapshot import (
    DB_NAME, MEDIA, BackupError, DatabaseBusy, Source, _sqlite_backup, copy_database,
    inspect_database, verify,
)


class LiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / "Anki2" / "Study #1"
        media = self.folder / MEDIA
        media.mkdir(parents=True)
        self.path = self.folder / DB_NAME
        self.conn = sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            PRAGMA locking_mode=EXCLUSIVE;
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            CREATE TABLE col (mod, scm, usn);
            INSERT INTO col VALUES (101, 99, 1);
            CREATE TABLE decks (id);
            CREATE TABLE notes (id);
            CREATE TABLE cards (id);
            CREATE TABLE revlog (id);
            INSERT INTO cards VALUES (1);
            INSERT INTO revlog VALUES (1);
        """)
        self.db = SimpleNamespace(transact=self.transact,
                                  first=lambda sql: self.conn.execute(sql).fetchone())
        self.col = SimpleNamespace(path=str(self.path), db=self.db)
        self.source = Source(self.path, media, self.folder.name, "25.02.7", [])
        self.repo = Repository(self.root / "local")
        self.output = self.root / "result.db"

    def transact(self, fn):
        with self.conn:
            self.conn.execute("BEGIN EXCLUSIVE")
            fn()

    def test_exclusive_wal_capture_and_history(self):
        with self.assertRaises(DatabaseBusy):
            _sqlite_backup(self.path, self.output, timeout=0)
        self.assertFalse(self.output.exists())
        oid, first, _ = self.repo.save(self.source, collection=self.col)
        self.assertEqual(first["statistics"]["reviews"], 1)
        self.assertFalse(self.repo.save(self.source, collection=self.col)[2])
        self.conn.execute("INSERT INTO revlog VALUES (2)")
        self.conn.commit()
        self.assertEqual(self.repo.save(self.source, collection=self.col)[1]["statistics"]["reviews"], 2)
        export = self.repo.export(oid, self.root)
        self.assertEqual(verify(export), first)
        self.assertFalse(list(export.rglob("*-wal")))
        self.assertEqual(self.conn.execute("PRAGMA locking_mode").fetchone()[0], "exclusive")

    def test_transient_lock_is_retried(self):
        def busy_then_ok(fn):
            if attempts:
                return self.transact(fn)
            attempts.append(1)
            raise sqlite3.OperationalError("database is locked")

        attempts = []
        with patch.object(self.db, "transact", side_effect=busy_then_ok) as call:
            copy_database(self.path, self.output, collection=self.col)
        self.assertEqual(call.call_count, 2)
        self.assertEqual(inspect_database(self.output)["cards"], 1)

    def test_lock_timeout_and_capture_failure_keep_history(self):
        oid = self.repo.save(self.source, collection=self.col)[0]
        with patch.object(self.db, "transact", side_effect=Exception("code: DatabaseBusy")):
            with self.assertRaises(DatabaseBusy):
                live.copy_live(self.col, self.path, self.output, timeout=0)
        with patch.object(self.db, "first", return_value=(0,) * 7):
            with self.assertRaisesRegex(BackupError, "does not match"):
                self.repo.save(self.source, collection=self.col)
        self.assertFalse(self.output.exists())
        self.assertEqual([r[0] for r in self.repo.history()], [oid])
        self.assertEqual(list(self.repo.root.iterdir()), [self.repo.git])

    def test_profile_switch_and_existing_destination_are_rejected(self):
        for invalid in (SimpleNamespace(db=None), SimpleNamespace(db=self.db, path=self.root / "other")):
            with self.assertRaises(BackupError):
                copy_database(self.path, self.output, collection=invalid)
        self.output.write_bytes(b"keep")
        with self.assertRaises(BackupError):
            copy_database(self.path, self.output, collection=self.col)
        self.assertEqual(self.output.read_bytes(), b"keep")

    def test_changed_files_retry_and_symlinks_are_rejected(self):
        files = live._files(self.path)
        with patch("ankisync.live._files", side_effect=[files, {}]):
            with self.assertRaises(DatabaseBusy):
                live.copy_live(self.col, self.path, self.output, timeout=0)
        with self.assertRaises(BackupError):
            journal = Path(str(self.path) + "-journal")
            journal.symlink_to(self.path)
            live.copy_live(self.col, self.path, self.output)
        self.assertFalse(self.output.exists())

    def test_external_request_roundtrip_and_cancellation(self):
        session = live.storage_path(self.folder) / "live-test"
        session.mkdir(parents=True)
        # Simulate the separate add-on responding on its collection thread.
        with ThreadPoolExecutor(max_workers=1) as pool:
            for success in (True, False):
                job = pool.submit(self.repo.save, self.source)
                deadline = time.monotonic() + 3
                while not (reply := next(live.pending_requests(session), None)):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                self.assertFalse(list(live.pending_requests(session)))
                if success:
                    live.copy_live(self.col, self.path, reply / DB_NAME)
                    (reply / "ready").touch()
                    oid, manifest, _ = job.result(timeout=3)
                    self.assertEqual(manifest["statistics"]["reviews"], 1)
                else:
                    (reply / "failed").touch()
                    with self.assertRaises(BackupError):
                        job.result(timeout=3)
                    self.assertEqual(self.repo.history()[0][0], oid)
                self.assertFalse(list(session.iterdir()))

    def test_request_does_not_follow_symlinks(self):
        session = self.root / "session"
        session.mkdir()
        (session / "request-abcde123").symlink_to(self.folder, target_is_directory=True)
        (session / "other").mkdir()
        self.assertEqual(list(live.pending_requests(session)), [])
        self.assertFalse((self.folder / "reply").exists())


class AnkiBackendTests(unittest.TestCase):
    def test_real_collection_retains_undo_and_reopens(self):
        try:
            from anki.collection import Collection
        except ModuleNotFoundError as exc:
            if exc.name != "anki":
                raise
            self.skipTest("Install the optional anki package for the backend test.")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            path = folder / DB_NAME
            out = folder / "restored" / DB_NAME
            out.parent.mkdir()
            old_cwd = os.getcwd()
            self.addCleanup(os.chdir, old_cwd)
            col = Collection(str(path))
            try:
                note = col.new_note(col.models.current())
                note.fields[0] = "Example"
                col.add_note(note, 1)
                undo = col.undo_status()
                mod = col.mod
                copy_database(path, out, collection=col)
                self.assertEqual(col.mod, mod)
                self.assertEqual(col.undo_status(), undo)
                col.undo()
                self.assertEqual(col.note_count(), 0)
            finally:
                col.close()
            restored = Collection(str(out))
            try:
                self.assertEqual(restored.note_count(), 1)
            finally:
                restored.close()
                os.chdir(old_cwd)
