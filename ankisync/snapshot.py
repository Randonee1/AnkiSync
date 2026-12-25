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

VERSION = "0.1.0"
SCHEMA = 1
DB_NAME = "collection.anki2"
MEDIA = "collection.media"
ADDONS = "addons/installed.json"
MANIFEST = "manifest.json"
IGNORED = {".ds_store", "thumbs.db", "desktop.ini"}
BLOCKED = {".git", ".gitmodules", ".gitattributes", ".gitignore"}


class BackupError(Exception):
    """An error that may be shown to the user."""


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
        raise BackupError(f"不安全或无法跨平台使用的文件名：{name!r}")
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
    return sqlite3.connect(path.resolve().as_uri() + flags, uri=True, timeout=3)


def copy_database(source: Path, destination: Path) -> None:
    """The SQLite backup API incorporates committed WAL changes into one new file."""
    if source.is_symlink() or not source.is_file() or destination.exists():
        raise BackupError("当前数据库不可用，或目标文件已存在。")
    blocked_at = None

    def progress(status, remaining, total):
        nonlocal blocked_at
        if status in (5, 6):  # SQLITE_BUSY / SQLITE_LOCKED
            if blocked_at is None:
                blocked_at = time.monotonic()
            elif time.monotonic() - blocked_at > 10:
                raise BackupError("数据库正忙，请等 Anki 完成同步后再备份。")
        else:
            blocked_at = None

    with closing(_readonly(source)) as db, closing(sqlite3.connect(str(destination))) as copy:
        db.backup(copy, pages=256, progress=progress, sleep=0.1)
        # Change only the copy. No sidecar files should be needed on another device.
        if copy.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise BackupError("无法生成独立的数据库文件。")


def inspect_database(path: Path) -> dict:
    # Anki uses unicase in the schema. quick_check doesn't compare index order.
    def unicase(a, b):
        a, b = a.casefold(), b.casefold()
        return (a > b) - (a < b)

    with closing(_readonly(path, immutable=True)) as db:
        db.create_collation("unicase", unicase)
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise BackupError("SQLite 完整性检查失败。")
        counts = {}
        for key, table in (("decks", "decks"), ("notes", "notes"), ("cards", "cards"),
                           ("reviews", "revlog")):
            counts[key] = db.execute(f"SELECT count(*) FROM {table} NOT INDEXED").fetchone()[0]
        return counts


def _media_files(root: Path) -> dict:
    if root.is_symlink() or not root.is_dir():
        raise BackupError("未找到有效的 collection.media 目录，已停止备份。")
    inventory = {}
    seen = set()

    def visit(folder: Path, prefix: str):
        for file in folder.iterdir():
            if file.name.casefold() in IGNORED or file.name.startswith("._"):
                continue
            name = prefix + component(file.name)
            if name.casefold() in seen:
                raise BackupError(f"媒体文件名在其他平台可能冲突：{name}")
            seen.add(name.casefold())
            info = file.lstat()
            if stat.S_ISDIR(info.st_mode):
                visit(file, name + "/")
            elif stat.S_ISREG(info.st_mode):
                inventory[name] = (file, info.st_size, info.st_mtime_ns, info.st_ino)
            else:
                raise BackupError(f"媒体目录内含链接或特殊文件，未复制：{name}")

    visit(root, "")
    return inventory


def build(source: Source, root: Path) -> dict:
    """Build a clean snapshot in a private, empty staging directory."""
    if any(root.iterdir()):
        raise BackupError("临时工作区必须为空。")
    profile = profile_folder(source.profile)
    db = root / profile / DB_NAME
    media = root / profile / MEDIA
    media.mkdir(parents=True)
    files = _media_files(source.media)
    copy_database(source.database, db)
    counts = inspect_database(db)
    hashes = {}
    total = 0
    for name, (src, size, _, _) in sorted(files.items()):
        target = media / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            raise BackupError("媒体文件发生变化，请重试。")
        shutil.copyfile(src, target)
        hashes[name] = digest(target)
        total += size
    if _media_files(source.media) != files:
        raise BackupError("备份期间媒体发生变化，请等编辑或同步完成后重试。")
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
            raise BackupError("不支持此备份格式，请检查 AnkiSync 版本。")
        profile = root / profile_folder(data["profile"])
        db = profile / DB_NAME
        media = profile / MEDIA
        installed = root / ADDONS
        if any(p.is_symlink() for p in (root / "profiles", profile, db, root / "addons",
                                        installed, root / MANIFEST, media)):
            raise BackupError("备份包含符号链接。")
        if digest(db) != data["database_sha256"] or digest(installed) != data["addons_sha256"]:
            raise BackupError("数据库或插件清单校验失败。")
        # Git cannot store an empty directory.
        files = _media_files(media) if media.exists() else {}
        if {k: digest(v[0]) for k, v in files.items()} != data["media_sha256"]:
            raise BackupError("媒体文件缺失、被修改或出现额外文件。")
        counts = inspect_database(db)
        counts.update(media_files=len(files), media_bytes=sum(v[1] for v in files.values()),
                      addons=len(json.loads(installed.read_bytes())), database_bytes=db.stat().st_size)
        if counts != data["statistics"]:
            raise BackupError("备份清单中的数据统计不一致。")
        return data
    except (OSError, KeyError, TypeError, ValueError, sqlite3.DatabaseError) as exc:
        raise BackupError(f"备份不完整或格式不正确：{exc}") from exc


def dev_copy(root: Path, target: Path, manifest: dict) -> None:
    """Populate a fresh, writable development folder from a verified checkout."""
    profile = root / profile_folder(manifest["profile"])
    if target.resolve().is_relative_to(root.resolve()):
        raise BackupError("开发副本应放在备份目录之外。")
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        database = target / DB_NAME
        shutil.copyfile(profile / DB_NAME, database)
        if digest(database) != manifest["database_sha256"]:
            raise BackupError("复制时数据库发生了变化。")
        media = target / MEDIA
        media.mkdir()
        for name, expected in manifest["media_sha256"].items():
            path = media / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(profile / MEDIA / name, path)
            if digest(path) != expected:
                raise BackupError("复制时媒体文件发生了变化。")
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
