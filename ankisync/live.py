"""Local requests and cooperative snapshots for collections held open by Anki Desktop."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .snapshot import DB_NAME, BackupError, DatabaseBusy, _sqlite_backup

# Every request is one of these fixed words. It carries no paths, options or commands.
ACTIONS = ("status", "sync", "backup", "push")
_REQUEST = re.compile(r"(request|" + "|".join(ACTIONS) + r")-[a-z0-9_]{8,64}")

# Reading through Anki's DBProxy must use SELECT. Other SQL, even VACUUM INTO,
# invalidates the user's undo stack. Compare the staged view with the live one.
# Count from tables so a standalone SQLite reader never needs Anki's unicase indexes.
_STATE = """SELECT mod, scm, usn,
            (SELECT count(*) FROM decks NOT INDEXED),
            (SELECT count(*) FROM notes NOT INDEXED),
            (SELECT count(*) FROM cards NOT INDEXED),
            (SELECT count(*) FROM revlog NOT INDEXED) FROM col"""


class NoAnswer(BackupError):
    """No running add-on picked up the request."""


def storage_path(folder: Path) -> Path:
    folder = folder.resolve()
    key = hashlib.sha256(str(folder).encode()).hexdigest()[:16]
    return folder.parent.parent / "AnkiSync" / key


def _files(path: Path) -> dict:
    files = {}
    for suffix in ("", "-wal", "-journal"):
        file = Path(str(path) + suffix)
        try:
            info = file.lstat()
        except FileNotFoundError:
            if suffix:
                continue
            raise BackupError("The collection is unavailable.")
        if not stat.S_ISREG(info.st_mode):
            raise BackupError("The database and its journal must be regular files.")
        if suffix == "-journal":
            if info.st_size:
                raise DatabaseBusy("A rollback journal is active.")
            continue
        files[file] = (info.st_ino, info.st_size, info.st_mtime_ns)
    return files


def _stage(source: Path, folder: Path) -> None:
    """Called only inside an Anki transaction. SQLite will rebuild the WAL index."""
    files = _files(source)
    if os.name == "posix":
        # Closing *any* descriptor for the live DB in this process can drop
        # SQLite's POSIX locks. Open and close the files in a child process.
        try:
            subprocess.run(["/bin/cp", *files, folder], check=True, timeout=120,
                           stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except (OSError, subprocess.SubprocessError) as exc:
            raise BackupError("Could not stage the database. Check free space and permissions.") from exc
    else:
        for path in files:
            shutil.copyfile(path, folder / path.name)
    if files != _files(source):
        raise DatabaseBusy("The database changed during capture.")


def _busy(exc: Exception) -> bool:
    # Anki reports backend locks as DBError, not sqlite3.OperationalError.
    message = str(exc).lower()
    return isinstance(exc, DatabaseBusy) or any(word in message for word in (
        "database is locked", "database is busy", "database table is locked",
        "databasebusy", "databaselocked",
    ))


def copy_live(collection, source: Path, destination: Path, *, timeout=10.0) -> None:
    """Keep the collection open. Hold Anki's transaction only for the file copy."""
    source = source.absolute()
    deadline = time.monotonic() + timeout
    while True:
        db = collection.db
        if db is None or Path(collection.path).resolve() != source.resolve():
            raise BackupError("The active collection changed. Reopen AnkiSync and try again.")
        with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
            folder = Path(temp)
            state = None

            def capture():
                nonlocal state
                state = tuple(db.first(_STATE))
                _stage(source, folder)

            try:
                db.transact(capture)
            except Exception as exc:
                if not _busy(exc):
                    raise
                if time.monotonic() >= deadline:
                    raise DatabaseBusy("The collection is busy. Try again after syncing.") from exc
                time.sleep(0.15)
                continue

            # Only the disposable copy is opened with Python's SQLite. Recover
            # committed WAL pages there, then produce one portable database.
            output = folder / "snapshot.db"
            _sqlite_backup(folder / source.name, output)
            with closing(sqlite3.connect(str(output))) as check:
                if check.execute(_STATE).fetchone() != state:
                    raise BackupError("The snapshot does not match the open collection.")
            output.replace(destination)
            return


def open_session(folder: Path):
    """The newest private folder watched by the add-on, or None if the profile is closed."""
    root = storage_path(folder)
    sessions = [p for p in root.glob("live-*") if p.is_dir() and not p.is_symlink()]
    return max(sessions, key=lambda p: p.stat().st_mtime_ns, default=None)


@contextmanager
def _ask(session: Path, kind: str, timeout: float):
    """Yield the add-on's finished reply folder, or None if nothing answers."""
    # An empty, private directory is the entire request. Its name selects one
    # fixed action. Anki accepts no user-supplied commands, paths or network access.
    with tempfile.TemporaryDirectory(prefix=kind + "-", dir=session) as temp:
        reply = Path(temp) / "reply"
        start = time.monotonic()
        while not ((reply / "ready").is_file() or (reply / "failed").exists()):
            if not session.is_dir():
                raise BackupError("The Anki profile closed before the request finished.")
            elapsed = time.monotonic() - start
            if elapsed > 5 and not reply.exists():
                # A previous Anki process may have exited without cleaning up.
                yield None
                return
            if elapsed > timeout:
                raise BackupError("Timed out waiting for the AnkiSync add-on.")
            time.sleep(0.1)
        yield reply


def request_copy(source: Path, destination: Path) -> bool:
    """Ask the local add-on for a snapshot when called from another process."""
    session = open_session(source.parent) if source.name == DB_NAME else None
    if not session:
        return False
    with _ask(session, "request", 180) as reply:
        if reply is None:
            return False
        if (reply / "failed").exists():
            raise BackupError("Anki could not create a snapshot. Check the active profile and sync status.")
        result = reply / DB_NAME
        if reply.is_symlink() or result.is_symlink() or not result.is_file():
            raise BackupError("Anki returned an invalid snapshot.")
        with result.open("rb") as src, destination.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        return True


def request_action(folder: Path, action: str, timeout=1800.0) -> str:
    """Run one action inside the open profile and return its message."""
    if action not in ACTIONS:
        raise ValueError(action)
    session = open_session(folder)
    if not session:
        raise NoAnswer("Open this profile in Anki first.")
    with _ask(session, action, timeout) as reply:
        if reply is None:
            raise NoAnswer("No answer from Anki. Open this profile with the latest AnkiSync add-on.")
        message = json.loads((reply / "message.json").read_text(encoding="utf-8"))
        if (reply / "failed").exists():
            raise BackupError(message)
        return message


def answer(reply: Path, message: str, ok=True) -> None:
    """Write the message first. The status file marks a complete reply."""
    try:
        (reply / "message.json").write_text(json.dumps(message), encoding="utf-8")
        (reply / ("ready" if ok else "failed")).touch(exist_ok=False)
    except FileNotFoundError:
        pass  # Request cancelled or profile closed.


def pending_requests(session: Path):
    """Claim each request once, inside the add-on's private session directory."""
    for request in session.glob("*-*"):
        if not _REQUEST.fullmatch(request.name) or request.is_symlink() or not request.is_dir():
            continue
        reply = request / "reply"
        try:
            reply.mkdir(mode=0o700)
        except (FileExistsError, FileNotFoundError):
            continue
        yield reply


def requested_action(reply: Path) -> str:
    return reply.parent.name.partition("-")[0]
