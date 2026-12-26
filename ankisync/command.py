"""The ankisync command. Works through Anki while it is open, and on its own while it is closed."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from . import headless
from .addons import last_sync, newer, open_addons
from .live import ACTIONS, NoAnswer, open_session, request_action, storage_path
from .repository import Repository
from .snapshot import DB_NAME, VERSION, BackupError, _readonly

HELP = """actions:
  status   show whether Anki is open, what is waiting to sync, and the last backup (default)
  sync     sync cards and media with AnkiWeb, like the Sync button in Anki
  backup   save a local backup
  push     save a local backup and push it to your private GitHub repository
  addons   sync add-ons and their settings with that repository. Lists the changes and asks first
  connect  choose that repository:  ankisync connect owner/repository
  auto     back up after every sync, also when Anki syncs:  ankisync auto on

Actions run in order and stop at the first failure:  ankisync sync addons push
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
    repo = Repository(storage_path(folder))
    rows = repo.history(1)
    addons = last_sync(folder.parent)
    print(f"Profile  {folder.name}")
    print("Anki     " + ("Open" if ankiweb else "Closed"))
    print("AnkiWeb  " + (ankiweb or _closed_status(folder / DB_NAME)))
    print("Add-ons  " + (f"Synced {addons:%Y-%m-%d %H:%M}" if addons else "Not synced yet"))
    details = [f"{rows[0][1]:%Y-%m-%d %H:%M}" if rows else "None yet"]
    if rows and repo.remote():
        details.append("on GitHub" if repo.uploaded() else "not on GitHub yet")
    if repo.automatic:
        details.append("runs after every sync")
    print("Backup   " + ", ".join(details))
    if repo.problem:
        print("Problem  " + repo.problem.replace("\n", "\n         "))


def set_automatic(folder: Path, on: bool) -> str:
    repo = Repository(storage_path(folder))
    repo.automatic = on
    if not on:
        return "Automatic backups are off."
    name = repo.remote()
    return ("From now on, every sync with AnkiWeb is followed by a backup"
            + (f" to {name}." if name else " on this computer. To upload it too: ankisync connect owner/repository")
            + "\nFor syncs started in Anki, install AnkiSync 0.6.0 or later there and restart Anki.")


def _choose(change) -> str:
    """Ask which side to use. An empty answer leaves this add-on alone."""
    later = newer(change.here, change.there)
    note = {side: "  (newer)" if side == later else "" for side in ("here", "there")}
    if change.there and change.there.original and not later:
        note["there"] = "  (modified from AnkiWeb)"
    print(f"\n{change.name} differs on this computer and in the repository: {change.clash}\n"
          f"  1      Use this computer's{note['here']}\n"
          f"  2      Use the repository's{note['there']}\n"
          "  Enter  Decide later")
    return {"1": "here", "2": "there"}.get(input("Choice: ").strip(), "")


def _show_changes(changes) -> None:
    sections = (
        ("Upload to the repository", lambda change: change.result and change.upload),
        ("Remove from the repository", lambda change: not change.result and change.upload),
        ("Change on this computer", lambda change: change.result and change.download),
        ("Remove from this computer", lambda change: not change.result and change.download),
        ("Left alone", lambda change: change.skipped or change.clash and "differs on both sides: " + change.clash),
    )
    for title, describe in sections:
        rows = [(change.name, describe(change)) for change in changes if describe(change)]
        if rows:
            print("\n" + title)
            for name, text in rows:
                print(f"  {name}" + ("" if text == "removed" else f"  –  {text}"))


def _show_overview(changes) -> None:
    """Every add-on in the repository, grouped by who maintains it."""
    groups = {"From AnkiWeb": [], "From AnkiWeb, modified by you": [], "From elsewhere": []}
    for change in changes:
        addon = change.result if change.settled else change.there
        if addon:
            kind = "From elsewhere" if not addon.on_ankiweb else (
                "From AnkiWeb, modified by you" if addon.original else "From AnkiWeb")
            source = f"  –  {addon.source}" if addon.source and not addon.on_ankiweb else ""
            groups[kind].append(addon.name + source)
    for title, names in groups.items():
        if names:
            print("\n" + title + "".join(f"\n  {name}" for name in names))


def sync_addons(folder: Path, accept: bool) -> str:
    """Compare with the repository, ask, then upload and install. Works with Anki open or closed."""
    name = Repository(storage_path(folder)).remote()
    if not name:
        raise BackupError("Choose a private repository first: ankisync connect owner/repository")
    print(f"Comparing add-ons with {name}…", flush=True)
    addons = open_addons(folder.parent, name, headless.anki_version())
    changes = addons.plan()
    interactive = sys.stdin.isatty() and not accept
    for change in changes:
        side = ""
        if change.clash:
            side = _choose(change) if interactive else newer(change.here, change.there) if accept else ""
        if side:
            addons.settle(change, side)
    _show_changes(changes)
    installs = any(change.download for change in changes)
    if installs or any(change.upload for change in changes):
        if interactive:
            accept = input("\nAdd-ons can run code on your computer. Make these changes? [y/N] ").strip().lower() in ("y", "yes")
            if not accept:
                return "Nothing was changed."
        elif not accept:
            raise BackupError("Nothing was changed. Run ankisync addons --yes to make these changes.")
        restart = any(change.needs_restart for change in changes)
        print("\nSyncing add-ons…", flush=True)
        failed = addons.apply(changes)
        if failed:
            raise BackupError("Some add-ons could not be installed. Close Anki and try again.\n" + "\n".join(failed))
        message = f"Add-ons synced with {name}." + (" Restart Anki to use the changes." if restart else "")
    else:
        addons.apply(changes)
        message = "Add-ons are up to date."
    _show_overview(changes)
    undecided = [change.name for change in changes if change.clash]
    if undecided and not interactive:
        raise BackupError(f"Choose a version of {', '.join(undecided)} by running ankisync addons.")
    return "\n" + message


def run(folder: Path, action: str, rest, own_python: bool, accept=False):
    """Do one action. If Anki is closed, continue this and the remaining actions in Anki's Python."""
    if open_session(folder):
        try:
            return request_action(folder, action)
        except NoAnswer:
            pass  # Left over from a crash, or an older add-on. The database lock decides.
    if own_python:
        return headless.run(folder, action)
    options = ["--base", str(folder.parent), "--profile", folder.name, *(["--yes"] if accept else [])]
    sys.exit(headless.restart([*options, action, *rest]))


def main(argv=None, own_python=False) -> int:
    cli = argparse.ArgumentParser(prog="ankisync", description="Sync and back up your Anki collection.",
                                  epilog=HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--version", action="version", version=f"AnkiSync {VERSION}")
    cli.add_argument("--profile", help="Anki profile name. Defaults to the open or only profile")
    cli.add_argument("--base", type=Path, help="Anki data folder, if you moved it")
    cli.add_argument("-y", "--yes", action="store_true", help="make add-on changes without asking")
    cli.add_argument("actions", nargs="*", metavar="action", help="status, sync, backup, push, addons, connect or auto")
    args = cli.parse_args(argv)
    actions = args.actions or ["status"]
    repository = automatic = None
    if actions[0] == "auto":
        if len(actions) != 2 or actions[1] not in ("on", "off"):
            cli.error("use: ankisync auto on, or ankisync auto off")
        automatic, actions = actions[1], []
    elif actions[0] == "connect":
        if len(actions) != 2:
            cli.error("use: ankisync connect owner/repository")
        repository, actions = actions[1], []
    for action in actions:
        if action not in (*ACTIONS, "addons"):
            cli.error(f"unknown action: {action}")
    action = ""
    try:
        folder = find_profile((args.base or base_folder()).expanduser().absolute(), args.profile)
        if repository:
            name = Repository(storage_path(folder)).connect(repository)
            print(f"ankisync push will upload cards, media and reviews to {name}, "
                  "and ankisync addons will upload add-ons. Files are not encrypted.")
        if automatic:
            print(set_automatic(folder, automatic == "on"))
        for index, action in enumerate(actions):
            if action == "status":
                show_status(folder)
            elif action == "addons":
                print(sync_addons(folder, args.yes), flush=True)
            else:
                print(run(folder, action, actions[index + 1:], own_python, args.yes), flush=True)
    except (BackupError, OSError) as exc:
        sys.stdout.flush()
        print(f"AnkiSync: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        if own_python:
            # The collection is closed. Skip Python's teardown, which makes Anki's
            # network threads print an internal error if they are still winding down.
            print("Stopped.", file=sys.stderr, flush=True)
            sys.stdout.flush()
            os._exit(130)
        print("\nStopped." if action == "addons" else "Stopped waiting. Anki may still finish this action.",
              file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
