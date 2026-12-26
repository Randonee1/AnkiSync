"""Sync and back up a profile while Anki is closed. Runs inside Anki's own Python."""

from __future__ import annotations

import io
import json
import os
import pickle
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from pathlib import Path
from types import SimpleNamespace

from .live import storage_path
from .repository import SAVED, Repository
from .snapshot import DB_NAME, MEDIA, BackupError, Source, _readonly, addon_inventory

ONE_WAY = ("AnkiWeb and this computer cannot be merged automatically. Nothing was changed. "
           "Run ankisync backup, then click Sync in Anki and choose which copy to keep.")
IN_USE = ("This profile is in use. If Anki is open, install the latest AnkiSync add-on and restart Anki. "
          "Otherwise wait a moment and try again.")
NOT_FOUND = ("Could not find Anki's Python, so open Anki first. To work with Anki closed, set ANKISYNC_PYTHON "
             "to a Python that has the anki package in the same version as your app.")
_BOOT = ("import json, sys; sys.path[:0] = json.loads(sys.argv.pop(1)); "
         "from ankisync.command import main; sys.exit(main(own_python=True))")


def find_python():
    """The Python inside the installed Anki app, and its package folders."""
    if os.environ.get("ANKISYNC_PYTHON"):
        return Path(os.environ["ANKISYNC_PYTHON"]).expanduser(), []
    home = Path.home()
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    for app in (data / "anki", home / ".local/share/anki", Path("/usr/local/share/anki"), Path("/usr/share/anki")):
        python, packages = app / "python/bin/python3", app / "app_packages"
        if python.is_file() and (packages / "anki").is_dir():
            return python, [str(packages)]
    # Anki 25.07 and later can also install itself into a virtual environment.
    for python in (data / "AnkiProgramFiles/.venv/bin/python",
                   home / "Library/Application Support/AnkiProgramFiles/.venv/bin/python",
                   Path(os.environ.get("LOCALAPPDATA") or home) / "AnkiProgramFiles/.venv/Scripts/python.exe"):
        if python.is_file():
            return python, []
    raise BackupError(NOT_FOUND)


def anki_version() -> str:
    """The version of the installed Anki app, or nothing if it cannot be found."""
    with suppress(ImportError):
        from anki.buildinfo import version
        return version
    code = ("import json, sys; sys.path[:0] = json.loads(sys.argv[1]); "
            "from anki.buildinfo import version; print(version)")
    try:
        python, packages = find_python()
        return subprocess.run([str(python), "-I", "-B", "-c", code, json.dumps(packages)], check=True, text=True,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=30).stdout.strip()
    except (BackupError, OSError, subprocess.SubprocessError):
        return ""


def restart(arguments) -> int:
    """Continue the same command in Anki's Python. Isolated mode ignores the current folder."""
    python, packages = find_python()
    source = str(Path(__file__).resolve().parents[1])  # The ankisync file itself when built.
    command = [str(python), "-I", "-B", "-c", _BOOT, json.dumps([source, *packages]), *arguments]
    sys.stdout.flush()
    if os.name == "posix":
        os.execv(command[0], command)
    return subprocess.call(command)


class _Ignored:
    """Stands in for saved window layouts and other Qt values."""
    def __init__(self, *_args):
        pass

    def __call__(self, *_args):
        return self

    def __setstate__(self, _state):
        pass


class _Settings(pickle.Unpickler):
    """Read plain values only. Nothing named in the file is imported or run."""
    def find_class(self, _module, _name):
        return _Ignored


def read_settings(folder: Path) -> dict:
    """Read the profile's sync settings from Anki's preferences. Never write to them."""
    try:
        with closing(_readonly(folder.parent / "prefs21.db")) as db:
            row = db.execute("SELECT CAST(data AS BLOB) FROM profiles WHERE name = ? COLLATE NOCASE",
                             (folder.name,)).fetchone()
        return _Settings(io.BytesIO(row[0]), errors="ignore").load()
    except (sqlite3.Error, pickle.UnpicklingError, TypeError, EOFError) as exc:
        raise BackupError("Could not read Anki's sync settings.") from exc


def _open(folder: Path):
    from anki.collection import Collection
    from anki.errors import DBError

    try:
        return Collection(str(folder / DB_NAME))
    except DBError as exc:
        # Anki holds an exclusive lock for as long as a profile is open.
        raise BackupError(IN_USE) from exc


def sync(folder: Path) -> str:
    """Merge with AnkiWeb like Anki does on startup. Never start a one-way sync."""
    from anki.sync_pb2 import SyncAuth

    settings = read_settings(folder)
    if not settings.get("syncKey"):
        raise BackupError("Open Anki once, click Sync and log in to AnkiWeb first.")
    # AnkiWeb may redirect to another server. Anki's sync follows that by itself,
    # so there is no need to save the new address in Anki's preferences.
    auth = SyncAuth(hkey=settings["syncKey"],
                    endpoint=settings.get("currentSyncUrl") or settings.get("customSyncUrl") or None,
                    io_timeout_secs=settings.get("networkTimeout") or 60)
    media = settings.get("syncMedia", True)
    col = _open(folder)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(col.sync_collection, auth, media)
            try:
                out = job.result()
            except KeyboardInterrupt:
                col.abort_sync()  # Leaving the block waits for a clean stop.
                raise
        if out.required != out.NO_CHANGES:
            raise BackupError(ONE_WAY)
        try:
            while media and col.media_sync_status().active:
                time.sleep(0.2)
        except Exception as exc:
            raise BackupError(f"Cards synced. Media did not finish.\n{exc}") from exc
        return "\n".join(filter(None, ("Synced with AnkiWeb.", out.server_message)))
    except (BackupError, KeyboardInterrupt):
        raise
    except Exception as exc:
        raise BackupError(str(exc) or "Sync failed.") from exc
    finally:
        _stop_media(col)
        col.close()


def _stop_media(col) -> None:
    """After an interruption, let the background media sync end before Python exits."""
    with suppress(Exception):
        while col.media_sync_status().active:
            col.abort_media_sync()
            time.sleep(0.1)


def _addons(base: Path) -> list:
    """The same list Anki's add-on manager reports, read from the add-on folders."""
    items = []
    for init in (base / "addons21").glob("*/__init__.py"):
        try:
            meta = json.loads((init.parent / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        name = init.parent.name
        items.append(SimpleNamespace(
            dir_name=name, human_name=lambda text=meta.get("name") or name: text,
            human_version=meta.get("human_version"), installed_at=meta.get("mod", 0),
            enabled=not meta.get("disabled")))
    return addon_inventory(items)


def back_up(folder: Path, push=False) -> str:
    from anki.buildinfo import version

    repo = Repository(storage_path(folder))
    name = repo.remote()
    if push and not name:
        raise BackupError("Choose a private repository first: ankisync connect owner/repository")
    oid, _, created = repo.save(Source(folder / DB_NAME, folder / MEDIA, folder.name, version, _addons(folder.parent)))
    if not push:
        return SAVED[created]
    try:
        repo.push(name, oid)
    except BackupError as exc:
        raise BackupError(f"{SAVED[created]} GitHub push failed.\n{exc}") from exc
    with suppress(BackupError):
        repo.tidy()
    return f"{SAVED[created]} Pushed to {name}."


def run(folder: Path, action: str) -> str:
    if action != "sync":
        return back_up(folder, push=action == "push")
    message = sync(folder)
    repo = Repository(storage_path(folder))
    if repo.automatic:
        try:
            message += "\n" + back_up(folder, push=bool(repo.remote()))
            repo.problem = ""
        except BackupError as exc:
            repo.problem = str(exc)
            raise BackupError(f"{message}\n{exc}") from exc
    return message
