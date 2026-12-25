"""Read-only history comparison and undoable, single-note recovery."""

from __future__ import annotations

import sqlite3
import tempfile
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .live import copy_live
from .repository import Repository
from .snapshot import BackupError, Source, unicase


@dataclass(frozen=True)
class NoteVersion:
    id: int
    guid: str
    mid: int
    type_name: str
    names: tuple[str, ...]
    fields: tuple[str, ...]
    tags: tuple[str, ...]


@dataclass(frozen=True)
class Change:
    before: Optional[NoteVersion]
    after: Optional[NoteVersion]

    @property
    def kind(self) -> str:
        if self.before is None:
            return "Added"
        return "Deleted" if self.after is None else "Modified"


@dataclass(frozen=True)
class Comparison:
    changes: list[Change]
    reviews_added: int
    reviews_removed: int

    @property
    def counts(self):
        return Counter(change.kind for change in self.changes)


def _notes(db, side):
    types = dict(db.execute(f"SELECT id, name FROM {side}.notetypes NOT INDEXED"))
    names = {}
    for mid, ordinal, name in db.execute(
            f"SELECT ntid, ord, name FROM {side}.fields ORDER BY ntid, ord"):
        fields = names.setdefault(mid, [])
        if ordinal != len(fields):
            raise BackupError("This backup has an invalid field order.")
        fields.append(name)
    layouts = {mid: tuple(fields) for mid, fields in names.items()}
    # Ignore sync metadata and derived columns such as sfld and csum.
    rows = db.execute(f"SELECT id, guid, mid, flds, tags FROM {side}.notes ORDER BY id")
    for nid, guid, mid, raw, tags in rows:
        fields = tuple(raw.split("\x1f"))
        if mid not in types or len(fields) != len(layouts.get(mid, ())):
            raise BackupError(f"Note {nid} does not match its field layout.")
        yield NoteVersion(nid, guid, mid, types[mid], layouts[mid], fields, tuple(sorted(tags.split())))


def _changes(before, after):
    """Merge ordered cursors. Retain only changed notes, even for large backups."""
    left, right = next(before, None), next(after, None)
    while left or right:
        if right is None or (left and left.id < right.id):
            yield Change(left, None)
            left = next(before, None)
        elif left is None or right.id < left.id:
            yield Change(None, right)
            right = next(after, None)
        else:
            if left.guid != right.guid:
                # A reused numeric ID must never turn into an in-place restore.
                yield Change(left, None)
                yield Change(None, right)
            elif left != right:
                yield Change(left, right)
            left, right = next(before, None), next(after, None)


def compare_databases(before: Path, after: Path) -> Comparison:
    """Compare two standalone, closed SQLite snapshots. Never attach the live file."""
    with closing(sqlite3.connect(":memory:", uri=True)) as db:
        db.create_collation("unicase", unicase)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        for side, path in (("older", before), ("newer", after)):
            db.execute(f"ATTACH DATABASE ? AS {side}", (path.resolve().as_uri() + "?mode=ro&immutable=1",))
        changes = list(_changes(_notes(db, "older"), _notes(db, "newer")))
        # Count new log IDs, even when a different review disappeared.
        added, removed = (
            db.execute(f"SELECT count(*) FROM {a}.revlog AS r NOT INDEXED "
                       f"WHERE NOT EXISTS (SELECT 1 FROM {b}.revlog WHERE id=r.id)").fetchone()[0]
            for a, b in (("newer", "older"), ("older", "newer"))
        )
        return Comparison(changes, added, removed)


def compare(repo: Repository, profile: str, before: str, after: Optional[str],
            *, collection=None, database: Path = None) -> Comparison:
    """None on the right means the open collection, without creating a commit."""
    with tempfile.TemporaryDirectory(dir=repo.root) as temp:
        left, right = Path(temp) / "before.db", Path(temp) / "after.db"
        repo.extract_database(before, profile, left)
        if after is None:
            if collection is None or database is None:
                raise BackupError("Open the matching Anki collection first.")
            copy_live(collection, database, right)
        else:
            repo.extract_database(after, profile, right)
        return compare_databases(left, right)


def _live_note(col, target: NoteVersion):
    """Read on Anki's collection queue. Reject ambiguous identity or changed fields."""
    model = col.models.get(target.mid)
    if not model or tuple(f["name"] for f in model["flds"]) != target.names:
        raise BackupError("The note type or its fields have changed. Restore stopped.")
    if not target.guid or len(target.fields) != len(target.names):
        raise BackupError("The saved note is incomplete.")
    matches = col.db.all("SELECT id, guid, mid FROM notes WHERE id=? OR guid=?",
                         target.id, target.guid)
    if not matches:
        return None, None
    if len(matches) != 1 or tuple(matches[0]) != (target.id, target.guid, target.mid):
        raise BackupError("The note ID, GUID or note type conflicts with another note. Restore stopped.")
    note = col.get_note(target.id)
    version = NoteVersion(note.id, note.guid, note.mid, model["name"], target.names,
                          tuple(note.fields), tuple(sorted(note.tags)))
    return note, version


def current_version(col, target: NoteVersion) -> Optional[NoteVersion]:
    return _live_note(col, target)[1]


def restore(repo: Repository, source: Source, col, target: NoteVersion,
            expected: Optional[NoteVersion], *, deck_id=None, check_ready=None):
    """Run as one CollectionOp. Never write SQL or copy saved scheduling data."""
    def check():
        if check_ready:
            check_ready()
        if col.db is None or Path(col.path).resolve() != source.database.resolve():
            raise BackupError("The active collection changed. Reopen AnkiSync and try again.")
        note, version = _live_note(col, target)
        if version != expected:
            raise BackupError("The note changed since the preview. Review it again.")
        if expected is None:
            deck = col.decks.get(deck_id, default=False)
            if not deck or deck["dyn"]:
                raise BackupError("Choose an existing regular deck.")
        elif expected.fields == target.fields and expected.tags == target.tags:
            raise BackupError("The fields and tags already match this backup.")
        return note

    check()
    # A failed safety backup aborts the edit. Recheck after potentially slow media I/O.
    repo.save(source, collection=col)
    note = check()
    if note is None:
        note = col.new_note(col.models.get(target.mid))
        # Anki assigns fresh note/card IDs. Keep the GUID to prevent duplicate recovery.
        note.guid = target.guid
    note.fields = list(target.fields)
    note.tags = list(target.tags)
    # Anki can coalesce consecutive edits to the same note. Give restoration
    # its own undo boundary so undo never also removes the preceding edit.
    undo = col.add_custom_undo_entry("Restore Note")
    if expected is None:
        col.add_note(note, deck_id)
    else:
        col.update_note(note)
    return col.merge_undo_entries(undo)
