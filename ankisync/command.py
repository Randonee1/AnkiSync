"""The ankisync command. Works through Anki while it is open, and on its own while it is closed."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from . import headless
from .live import ACTIONS, NoAnswer, open_session, request_action, storage_path
from .repository import Repository
from .snapshot import DB_NAME, VERSION, BackupError, _readonly

HELP = """actions:
  status   show whether Anki is open, what is waiting to sync, and the last backup (default)
  sync     sync cards and media with AnkiWeb, like the Sync button in Anki
  backup   save a local backup
  push     save a local backup and push it to your private GitHub repository
  connect  choose that repository:  ankisync connect owner/repository

Actions run in order and stop at the first failure:  ankisync sync push
Anki can be open or closed."""


def base_folder() -> Path:
    if os.environ.get("ANKI_BASE"):
        return Path(os.environ["ANKI_BASE"])
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Anki2"
    if os.name == "nt":
        return Path(os.environ["APPDATA"]) / "Anki2"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "Anki2"


def find_profile(base: Path, name=None) -> Path:
    if name:
        folder = base / name
        if folder.parent != base or not (folder / DB_NAME).is_file():
            raise BackupError(f"There is no Anki profile named {name} in {base}.")
        return folder
    folders = sorted(path.parent for path in base.glob("*/" + DB_NAME))
    # With several profiles, the one open in Anki is the obvious choice.
    choices = [folder for folder in folders if open_session(folder)] or folders
    if len(choices) == 1:
        return choices[0]
    if not choices:
        raise BackupError(f"No Anki profiles found in {base}. Use --base to choose another folder.")
    raise BackupError("Choose a profile with --profile: " + ", ".join(path.name for path in choices))


def _closed_status(database: Path) -> str:
    # Reading an idle WAL database normally leaves two helper files behind. Avoid them.
    wal = Path(str(database) + "-wal")
    idle = not wal.exists() or not wal.stat().st_size
    try:
        with closing(_readonly(database, immutable=idle)) as db:
            modified, synced = db.execute("SELECT mod, ls FROM col").fetchone()
    except sqlite3.Error:
        return "Unknown. The collection is in use"
    return "Changes on this computer waiting to sync" if modified > synced else "No changes on this computer"


def show_status(folder: Path) -> None:
    ankiweb = None
    if open_session(folder):
        try:
            ankiweb = request_action(folder, "status", timeout=60)
        except NoAnswer:
            pass
        except BackupError as exc:
            ankiweb = str(exc)
    rows = Repository(storage_path(folder)).history(1)
    print(f"Profile  {folder.name}")
    print("Anki     " + ("Open" if ankiweb else "Closed"))
    print("AnkiWeb  " + (ankiweb or _closed_status(folder / DB_NAME)))
    print("Backup   " + (f"{rows[0][1]:%Y-%m-%d %H:%M}" if rows else "None yet"))


def run(folder: Path, action: str, rest, own_python: bool):
    """Do one action. If Anki is closed, continue this and the remaining actions in Anki's Python."""
    if open_session(folder):
        try:
            return request_action(folder, action)
        except NoAnswer:
            pass  # Left over from a crash, or an older add-on. The database lock decides.
    if own_python:
        return headless.run(folder, action)
    sys.exit(headless.restart(["--base", str(folder.parent), "--profile", folder.name, action, *rest]))


def main(argv=None, own_python=False) -> int:
    cli = argparse.ArgumentParser(prog="ankisync", description="Sync and back up your Anki collection.",
                                  epilog=HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--version", action="version", version=f"AnkiSync {VERSION}")
    cli.add_argument("--profile", help="Anki profile name. Defaults to the open or only profile")
    cli.add_argument("--base", type=Path, help="Anki data folder, if you moved it")
    cli.add_argument("actions", nargs="*", metavar="action", help="status, sync, backup, push or connect")
    args = cli.parse_args(argv)
    actions = args.actions or ["status"]
    repository = None
    if actions[0] == "connect":
        if len(actions) != 2:
            cli.error("use: ankisync connect owner/repository")
        repository, actions = actions[1], []
    for action in actions:
        if action not in ACTIONS:
            cli.error(f"unknown action: {action}")
    try:
        folder = find_profile((args.base or base_folder()).expanduser().absolute(), args.profile)
        if repository:
            name = Repository(storage_path(folder)).connect(repository)
            print(f"ankisync push will upload cards, media and reviews to {name}. Files are not encrypted.")
        for index, action in enumerate(actions):
            if action == "status":
                show_status(folder)
            else:
                print(run(folder, action, actions[index + 1:], own_python), flush=True)
    except (BackupError, OSError) as exc:
        print(f"AnkiSync: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if own_python:
            # The collection is closed. Skip Python's teardown, which makes Anki's
            # network threads print an internal error if they are still winding down.
            print("Stopped.", file=sys.stderr, flush=True)
            sys.stdout.flush()
            os._exit(130)
        print("Stopped waiting. Anki may still finish this action.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
