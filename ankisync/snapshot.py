"""AnkiSync snapshot format v1. No Anki or Qt imports, including on Linux."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import stat
import time
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

VERSION = "0.2.0"
SCHEMA = 1
DB_NAME = "collection.anki2"
MEDIA = "collection.media"
ADDONS = "addons/installed.json"
MANIFEST = "manifest.json"
IGNORED = {".ds_store", "thumbs.db", "desktop.ini"}
BLOCKED = {".git", ".gitmodules", ".gitattributes", ".gitignore"}


class BackupError(Exception):
    """An error that may be shown to the user."""


class DatabaseBusy(BackupError):
    """The source SQLite database could not be read within the retry window."""


@dataclass(frozen=True)
class Source:
    database: Path
    media: Path
    profile: str
    anki_version: str
    addons: list[dict]


def addon_inventory(items) -> list[dict]:
    # Explicit allowlist. Anki meta.json can also contain tokens and private settings.
    return sorted(({
        "id": item.dir_name,
        "name": item.human_name(),
        "version": item.human_version or None,
        "updated_at_unix": item.installed_at or None,
        "enabled": bool(item.enabled),
    } for item in items), key=lambda entry: entry["id"])


def component(value: str) -> str:
    """A single filename, portable between Git, APFS and NTFS."""
    name = unicodedata.normalize("NFC", value)
    if (not name or name in (".", "..") or name.endswith((".", " "))
            or name.casefold() in BLOCKED or re.search(r'[\x00-\x1f<>:"/\\|?*]', name)
            or re.match(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", name)):
        raise BackupError(f"Rename this file to make it safe across platforms: {name!r}")
    return name


def profile_folder(profile: str) -> Path:
    return Path("profiles") / component(profile)


def _json(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _readonly(path: Path, immutable=False):
    flags = "?mode=ro" + ("&immutable=1" if immutable else "")
    return sqlite3.connect(path.resolve().as_uri() + flags, uri=True, timeout=0.1)


def _sqlite_backup(source: Path, destination: Path, timeout=10.0) -> None:
    """The SQLite backup API incorporates committed WAL changes into one new file."""
    if source.is_symlink() or not source.is_file() or destination.exists():
        raise BackupError("The collection is unavailable or the destination already exists.")
    deadline = time.monotonic() + timeout

    def progress(status, remaining, total):
        if (status & 0xff) in (5, 6) and time.monotonic() >= deadline:
            raise DatabaseBusy("The collection is locked. Open the matching profile with "
                               "AnkiSync enabled, or close Anki and try again.")

    destination.touch(mode=0o600, exist_ok=False)
    try:
        with closing(_readonly(source)) as db, closing(sqlite3.connect(str(destination))) as copy:
            db.backup(copy, pages=256, progress=progress, sleep=0.1)
            # Change only the copy. No sidecar files should be needed on another device.
            if copy.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise BackupError("Could not create a standalone database.")
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def copy_database(source: Path, destination: Path, *, collection=None) -> None:
    """Use the active add-on for open profiles and SQLite for offline collections."""
    # The standalone verifier only reads completed snapshots and omits this module.
    from .live import copy_live, request_copy

    if source.is_symlink() or not source.is_file() or destination.exists() or destination.is_symlink():
        raise BackupError("The collection is unavailable or the destination already exists.")
    if collection is not None:
        copy_live(collection, source, destination)
    elif not request_copy(source, destination):
        _sqlite_backup(source, destination)


def inspect_database(path: Path) -> dict:
    # Anki uses unicase in the schema. quick_check doesn't compare index order.
    def unicase(a, b):
        a, b = a.casefold(), b.casefold()
        return (a > b) - (a < b)

    with closing(_readonly(path, immutable=True)) as db:
        db.create_collation("unicase", unicase)
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise BackupError("The SQLite integrity check failed.")
        counts = {}
        for key, table in (("decks", "decks"), ("notes", "notes"), ("cards", "cards"),
                           ("reviews", "revlog")):
            counts[key] = db.execute(f"SELECT count(*) FROM {table} NOT INDEXED").fetchone()[0]
        return counts


def _media_files(root: Path) -> dict:
    if root.is_symlink() or not root.is_dir():
        raise BackupError("The collection.media folder is missing or invalid.")
    inventory = {}
    seen = set()

    def visit(folder: Path, prefix: str):
        for file in folder.iterdir():
            if file.name.casefold() in IGNORED or file.name.startswith("._"):
                continue
            name = prefix + component(file.name)
            if name.casefold() in seen:
                raise BackupError(f"These media names may conflict on other platforms: {name}")
            seen.add(name.casefold())
            info = file.lstat()
            if stat.S_ISDIR(info.st_mode):
                visit(file, name + "/")
            elif stat.S_ISREG(info.st_mode):
                inventory[name] = (file, info.st_size, info.st_mtime_ns, info.st_ino)
            else:
                raise BackupError(f"Remove this link or special file from the media folder: {name}")

    visit(root, "")
    return inventory


def build(source: Source, root: Path, *, collection=None) -> dict:
    """Build a clean snapshot in a private, empty staging directory."""
    if any(root.iterdir()):
        raise BackupError("The staging folder must be empty.")
    profile = profile_folder(source.profile)
    db = root / profile / DB_NAME
    media = root / profile / MEDIA
    media.mkdir(parents=True)
    files = _media_files(source.media)
    copy_database(source.database, db, collection=collection)
    counts = inspect_database(db)
    hashes = {}
    total = 0
    for name, (src, size, _, _) in sorted(files.items()):
        target = media / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            raise BackupError("A media file changed. Please try again.")
        shutil.copyfile(src, target)
        hashes[name] = digest(target)
        total += size
    if _media_files(source.media) != files:
        raise BackupError("Media changed during backup. Finish editing or syncing and try again.")
    installed = root / ADDONS
    installed.parent.mkdir()
    installed.write_bytes(_json(source.addons))
    counts.update(media_files=len(files), media_bytes=total, addons=len(source.addons),
                  database_bytes=db.stat().st_size)
    manifest = {
        "schema_version": SCHEMA, "ankisync_version": VERSION,
        "anki_version": source.anki_version, "platform": platform.system(),
        "profile": profile.name, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "statistics": counts, "database_sha256": digest(db),
        "addons_sha256": digest(installed), "media_sha256": hashes,
    }
    (root / MANIFEST).write_bytes(_json(manifest))
    return manifest


def verify(root: Path) -> dict:
    """Check a fresh export or Git checkout before opening it in Anki."""
    try:
        data = json.loads((root / MANIFEST).read_bytes())
        if data["schema_version"] != SCHEMA:
            raise BackupError("Unsupported backup format. Check your AnkiSync version.")
        profile = root / profile_folder(data["profile"])
        db = profile / DB_NAME
        media = profile / MEDIA
        installed = root / ADDONS
        if any(p.is_symlink() for p in (root / "profiles", profile, db, root / "addons",
                                        installed, root / MANIFEST, media)):
            raise BackupError("This backup contains symbolic links.")
        if digest(db) != data["database_sha256"] or digest(installed) != data["addons_sha256"]:
            raise BackupError("The collection or add-on list failed verification.")
        # Git cannot store an empty directory.
        files = _media_files(media) if media.exists() else {}
        if {k: digest(v[0]) for k, v in files.items()} != data["media_sha256"]:
            raise BackupError("The media folder has missing, modified, or unexpected files.")
        counts = inspect_database(db)
        counts.update(media_files=len(files), media_bytes=sum(v[1] for v in files.values()),
                      addons=len(json.loads(installed.read_bytes())), database_bytes=db.stat().st_size)
        if counts != data["statistics"]:
            raise BackupError("The counts do not match the backup manifest.")
        return data
    except (OSError, KeyError, TypeError, ValueError, sqlite3.DatabaseError) as exc:
        raise BackupError(f"Invalid or incomplete backup. {exc}") from exc


def dev_copy(root: Path, target: Path, manifest: dict) -> None:
    """Populate a fresh, writable development folder from a verified checkout."""
    profile = root / profile_folder(manifest["profile"])
    if target.resolve().is_relative_to(root.resolve()):
        raise BackupError("Choose a development folder outside the backup.")
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        database = target / DB_NAME
        shutil.copyfile(profile / DB_NAME, database)
        if digest(database) != manifest["database_sha256"]:
            raise BackupError("The database changed during the copy.")
        media = target / MEDIA
        media.mkdir()
        for name, expected in manifest["media_sha256"].items():
            path = media / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(profile / MEDIA / name, path)
            if digest(path) != expected:
                raise BackupError("Media changed during the copy.")
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
