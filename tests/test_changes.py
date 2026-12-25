"""Two disposable snapshots and, when installed, the real Anki backend."""

import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ankisync.changes import compare, current_version, restore
from ankisync.repository import Repository
from ankisync.snapshot import DB_NAME, MEDIA, BackupError, Source, digest


class Snapshots(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="AnkiSync test # ")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        folder = root / "中文 ★"
        media = folder / MEDIA
        media.mkdir(parents=True)
        self.source = Source(folder / DB_NAME, media, folder.name, "25.02.7", [])
        self.repo = Repository(root / "local")

    def save(self):
        return self.repo.save(self.source)[0]

    def diff(self, before, after):
        return compare(self.repo, self.source.profile, before, after)


class DiffTests(Snapshots):
    def setUp(self):
        super().setUp()
        self.db = sqlite3.connect(self.source.database)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE decks(id);
            CREATE TABLE cards(id);
            CREATE TABLE revlog(id INTEGER PRIMARY KEY);
            CREATE TABLE notetypes(id INTEGER PRIMARY KEY, name);
            CREATE TABLE fields(ntid, ord, name);
            CREATE TABLE notes(id INTEGER PRIMARY KEY, guid, mid, flds, tags, mod, usn);
            INSERT INTO notetypes VALUES(1, 'Basic');
            INSERT INTO fields VALUES(1, 1, '中文'), (1, 0, 'Front');
            INSERT INTO revlog VALUES(10), (20);
            INSERT INTO notes VALUES
                (1,'a',1,'Apple\x1f苹果',' English ',100,1),
                (2,'b',1,'Peach\x1f桃子','',100,1),
                (3,'c',1,'Pear\x1f梨',' fruit English ',100,1),
                (4,'d',1,'Kiwi\x1f','',100,1);
        """)
        self.first = self.save()

    def test_counts_fields_tags_and_review_ids(self):
        self.db.executescript("""
            UPDATE notes SET flds='Apple\x1f苹果🍎' WHERE id=1;
            DELETE FROM notes WHERE id=2;
            UPDATE notes SET usn=2, mod=500, tags=' English fruit ' WHERE id=3;
            UPDATE notes SET tags=' fruit ' WHERE id=4;
            INSERT INTO notes VALUES(5,'e',1,'<i>Plum</i>\x1f李子','',100,1);
            DELETE FROM revlog WHERE id=10;
            INSERT INTO revlog VALUES(30),(40);
        """)
        second = self.save()
        history = self.repo.history()
        original = digest(self.source.database)
        with patch.object(self.repo, "export", side_effect=AssertionError("full export")):
            diff = self.diff(self.first, second)
        self.assertEqual(diff.counts, {"Added": 1, "Modified": 2, "Deleted": 1})
        self.assertEqual((diff.reviews_added, diff.reviews_removed), (2, 1))
        edit, gone, retag, new = diff.changes
        self.assertEqual(edit.before.names, ("Front", "中文"))
        self.assertEqual(edit.before.fields, ("Apple", "苹果"))
        self.assertEqual(edit.after.fields, ("Apple", "苹果🍎"))
        self.assertEqual(gone.before.guid, "b")
        self.assertIsNone(gone.after)
        self.assertEqual(retag.before.fields, ("Kiwi", ""))
        self.assertEqual(retag.after.tags, ("fruit",))
        self.assertIsNone(new.before)
        self.assertEqual(new.after.fields[0], "<i>Plum</i>")
        self.assertEqual(self.repo.history(), history)
        self.assertEqual(digest(self.source.database), original)
        self.assertEqual(list(self.repo.root.iterdir()), [self.repo.git])

    def test_nonadjacent_versions_and_reused_id(self):
        self.db.executescript("DELETE FROM notes WHERE id=1;")
        middle = self.save()
        self.db.executescript("INSERT INTO notes VALUES(1,'other',1,'X\x1fY','',100,1);")
        last = self.save()
        self.assertEqual(self.diff(middle, last).counts, {"Added": 1})
        self.assertEqual(self.diff(self.first, last).counts, {"Added": 1, "Deleted": 1})
        self.assertEqual(self.diff(last, last).changes, [])

    def test_review_only_and_malformed_fields(self):
        self.db.executescript("INSERT INTO revlog VALUES(100);")
        diff = self.diff(self.first, self.save())
        self.assertFalse(diff.changes)
        self.assertEqual(diff.reviews_added, 1)
        self.db.executescript("UPDATE notes SET flds='missing field' WHERE id=1;")
        with self.assertRaisesRegex(BackupError, "field layout"):
            self.diff(self.first, self.save())

    def test_bad_database_or_profile_is_never_used(self):
        with self.assertRaises(BackupError):
            compare(self.repo, "Other", self.first, self.first)
        with self.assertRaises(BackupError):
            self.diff("HEAD", self.first)
        with patch("ankisync.repository.digest", return_value="incorrect"):
            with self.assertRaisesRegex(BackupError, "verification"):
                self.diff(self.first, self.first)
        self.assertEqual(list(self.repo.root.iterdir()), [self.repo.git])


class RestorationTests(Snapshots):
    def setUp(self):
        super().setUp()
        try:
            from anki.collection import Collection
        except ModuleNotFoundError as exc:
            if exc.name != "anki":
                raise
            self.skipTest("Install anki for live collection tests.")
        self.addCleanup(os.chdir, os.getcwd())
        self.col = Collection(str(self.source.database))
        self.addCleanup(self.col.close)
        self.note = self.col.new_note(self.col.models.current())
        self.note.fields = ["Apple", "苹果"]
        self.note.tags = ["fruit"]
        self.col.add_note(self.note, 1)
        self.first = self.repo.save(self.source, collection=self.col)[0]
        self.note.fields[1] = "苹果🍎"
        self.note.tags = ["edited"]
        self.col.update_note(self.note)
        diff = self.live_diff(self.first)
        self.before, self.current = diff.changes[0].before, diff.changes[0].after

    def live_diff(self, oid):
        return compare(self.repo, self.source.profile, oid, None,
                       collection=self.col, database=self.source.database)

    def restore(self, **kwargs):
        return restore(self.repo, self.source, self.col, self.before, self.current, **kwargs)

    def test_restore_safety_backup_and_independent_undo(self):
        self.assertEqual(len(self.repo.history()), 1)
        self.assertEqual(current_version(self.col, self.before), self.current)
        self.restore()
        self.assertEqual(current_version(self.col, self.before), self.before)
        latest, earlier = self.repo.history()
        self.assertEqual(earlier[0], self.first)
        self.assertEqual(self.diff(self.first, latest[0]).changes[0].after, self.current)
        self.assertEqual(self.col.undo_status().undo, "Restore Note")
        self.col.undo()
        self.assertEqual(current_version(self.col, self.before), self.current)

    def test_live_reviews_scheduling_other_notes_and_media_survive(self):
        self.col.sched.answerCard(self.col.sched.getCard(), 3)
        other = self.col.new_note(self.col.models.current())
        other.fields[0] = "Unrelated"
        self.col.add_note(other, 1)
        media = self.source.media / "new.png"
        media.write_bytes(b"new")
        self.assertEqual(self.live_diff(self.first).reviews_added, 1)
        cards = self.col.db.all("SELECT * FROM cards ORDER BY id")
        reviews = self.col.db.all("SELECT * FROM revlog")
        self.restore()
        self.assertEqual(self.col.db.all("SELECT * FROM cards ORDER BY id"), cards)
        self.assertEqual(self.col.db.all("SELECT * FROM revlog"), reviews)
        self.assertEqual(self.col.get_note(other.id).fields[0], "Unrelated")
        self.assertEqual(media.read_bytes(), b"new")

    def test_recreate_deleted_note_in_selected_deck_once_and_undo(self):
        self.col.remove_notes([self.note.id])
        self.assertIsNone(current_version(self.col, self.before))
        self.current = None
        with self.assertRaisesRegex(BackupError, "deck"):
            self.restore(deck_id=999)
        did = self.col.decks.id("Recovered")
        self.restore(deck_id=did)
        nid = self.col.db.scalar("SELECT id FROM notes")
        note = self.col.get_note(nid)
        self.assertNotEqual(nid, self.note.id)
        self.assertEqual(note.guid, self.before.guid)
        self.assertEqual(note.fields, list(self.before.fields))
        self.assertEqual(note.tags, ["fruit"])
        self.assertEqual(note.cards()[0].did, did)
        with self.assertRaises(BackupError):
            self.restore(deck_id=did)
        self.assertEqual(self.col.note_count(), 1)
        self.col.undo()
        self.assertEqual(self.col.note_count(), 0)

    def test_conflicting_identity_layout_and_profile_are_blocked(self):
        for invalid in (replace(self.before, guid="other"), replace(self.before, id=42),
                        replace(self.before, names=("Back", "Front")), replace(self.before, mid=42)):
            with self.assertRaises(BackupError):
                restore(self.repo, self.source, self.col, invalid, self.current)
        other = replace(self.source, database=self.source.database.parent / "other.anki2")
        with self.assertRaisesRegex(BackupError, "active collection"):
            restore(self.repo, other, self.col, self.before, self.current)
        self.assertEqual(len(self.repo.history()), 1)
        self.assertEqual(current_version(self.col, self.before), self.current)

    def test_failed_backup_and_edit_during_backup_do_not_overwrite(self):
        undo = self.col.undo_status()
        with patch.object(self.repo, "save", side_effect=BackupError("disk full")):
            with self.assertRaisesRegex(BackupError, "disk full"):
                self.restore()
        self.assertEqual(current_version(self.col, self.before), self.current)
        self.assertEqual(self.col.undo_status(), undo)

        def edit(*args, **kwargs):
            self.note.fields[0] = "Changed again"
            self.col.update_note(self.note)

        with patch.object(self.repo, "save", side_effect=edit):
            with self.assertRaisesRegex(BackupError, "preview"):
                self.restore()
        with self.assertRaisesRegex(BackupError, "preview"):
            self.restore()
        self.assertEqual(self.col.get_note(self.note.id).fields[0], "Changed again")
        self.assertEqual(len(self.repo.history()), 1)

    def test_sync_start_after_safety_backup_and_noop_restore(self):
        undo = self.col.undo_status()
        with self.assertRaisesRegex(BackupError, "already match"):
            restore(self.repo, self.source, self.col, self.current, self.current)
        self.assertEqual(len(self.repo.history()), 1)
        checks = iter([False, True])

        def check_ready():
            if next(checks):
                raise BackupError("sync started")

        with self.assertRaisesRegex(BackupError, "sync started"):
            self.restore(check_ready=check_ready)
        self.assertEqual(len(self.repo.history()), 2)
        self.assertEqual(self.col.undo_status(), undo)
        self.assertEqual(current_version(self.col, self.before), self.current)
