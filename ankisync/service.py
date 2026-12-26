"""Work inside the open profile. Shared by the AnkiSync window and the local command."""

from __future__ import annotations

import tempfile
from pathlib import Path

from anki.errors import Interrupted
from aqt import appVersion, gui_hooks, mw
from aqt.qt import QFileSystemWatcher, QTimer
from aqt.utils import tooltip, tr

from .live import answer, copy_live, pending_requests, requested_action, storage_path
from .repository import SAVED, Repository
from .snapshot import DB_NAME, BackupError, Source, addon_inventory

ONE_WAY = ("AnkiWeb and this computer cannot be merged automatically. Nothing was changed. "
           "Back up first, then click Sync in Anki's main window and choose which copy to keep.")

_syncing = False
_synced = False  # A sync has finished, but its media may still be on the way.
_closing = False
_uploaded_to = ""  # The repository that was checked and used since Anki started.
_session = None
_watcher = None


def _sync_start():
    global _syncing, _synced
    _syncing, _synced = True, False


def _sync_finish():
    global _syncing, _synced
    _syncing, _synced = False, True


def _media_changed(running):
    """Anki follows every successful sync with media. Its end is the moment for a complete backup."""
    global _synced
    if _synced and not running:
        _synced = False
        _automatic_backup()


def _profile_closing():
    global _closing
    _closing = True


def _collection_loaded(_col):
    global _closing
    _closing = False


def is_syncing():
    return _syncing or mw.media_syncer.is_syncing()


def check_ready(col):
    if not col or mw.col is not col or is_syncing():
        raise BackupError("Wait for Anki to finish syncing and check the active profile.")


def repository_name(repo):
    """The private repository chosen for this profile. Older versions kept it in the add-on config."""
    config = mw.addonManager.getConfig(__name__) or {}
    return repo.remote() or config.get("repositories", {}).get(repo.root.name, "")


def current_source():
    return Source(Path(mw.pm.collectionPath()), Path(mw.col.media.dir()), mw.pm.name,
                  appVersion, addon_inventory(mw.addonManager.all_addon_meta()))


def last_sync(col):
    """Milliseconds since the epoch. Zero before the first sync."""
    return col.db.scalar("SELECT ls FROM col") or 0


def sync(finished):
    """Merge with AnkiWeb exactly like Anki's Sync button, then wait for media.

    finished(message, ok) runs once on the main thread. If Anki asks for a
    one-way sync, stop. Only the user may choose which copy to overwrite.
    """
    col = mw.col
    check_ready(col)
    auth = mw.pm.sync_auth()
    if not auth:
        raise BackupError("Click Sync in Anki's main window and log in to AnkiWeb first.")
    if mw.restoring_backup:
        raise BackupError("Anki has just restored a backup. Click Sync in Anki's main window "
                          "to choose which copy to keep.")
    media = mw.pm.media_syncing_enabled()
    cancel = QTimer(mw)
    cancel.timeout.connect(lambda: mw.progress.want_cancel() and col.abort_sync())

    def done(future):
        cancel.stop()
        cancel.deleteLater()
        message, ok = "", False
        try:
            out = future.result()
            mw.pm.set_host_number(out.host_number)
            if out.new_endpoint:
                mw.pm.set_current_sync_url(out.new_endpoint)
            message, ok = out.server_message, out.required == out.NO_CHANGES
            if not ok:
                message = ONE_WAY
        except Interrupted:
            message = "Sync cancelled."
        except Exception as exc:
            message = str(exc) or "Sync failed."
        # The same refresh as Anki's own button, also after a failed or partial sync.
        col._load_scheduler()
        col.models._clear_cache()
        if ok:
            mw.media_syncer.start_monitoring()
        gui_hooks.sync_did_finish()
        mw.reset()
        mw.toolbar.redraw()
        if ok:
            wait_for_media(message)
        else:
            finished(message, False)

    def wait_for_media(message):
        if mw.media_syncer.is_syncing():
            QTimer.singleShot(200, lambda: wait_for_media(message))
        elif mw.media_syncer.last_progress in (tr.sync_media_failed(), tr.sync_media_aborted()):
            finished("Cards synced. Media did not finish. Open the sync log in Anki for details.", False)
        else:
            finished("\n".join(filter(None, ("Synced with AnkiWeb.", message))), True)

    gui_hooks.sync_will_start()
    try:
        cancel.start(150)
        mw.taskman.with_progress(lambda: col.sync_collection(auth, media), done,
                                 label="Syncing with AnkiWeb…", immediate=True)
    except Exception:
        cancel.stop()
        gui_hooks.sync_did_finish()
        raise


def _status(finished):
    col, auth = mw.col, mw.pm.sync_auth()
    if not auth:
        finished("Not logged in to AnkiWeb", True)
        return

    def done(future):
        out = future.result()
        state = {out.NO_CHANGES: "Up to date", out.NORMAL_SYNC: "Changes waiting to sync"}.get(
            out.required, "Needs a one-way sync. Use Sync in Anki's main window")
        finished(state, True)

    _background(lambda: col.sync_status(auth), done, finished, uses_collection=False)


def _back_up(finished, push=False):
    col, source = mw.col, current_source()
    repo = Repository(storage_path(source.database.parent))
    name = repository_name(repo) if push else ""
    if push and not name:
        raise BackupError("Choose a private repository first: ankisync connect owner/repository")

    def save():
        check_ready(col)
        return repo.save(source, collection=col)

    def saved(future):
        oid, _, created = future.result()
        message = SAVED[created]
        if not push:
            finished(message, True)
            return

        def pushed(future):
            global _uploaded_to
            if future.exception():
                finished(f"{message} GitHub push failed.\n{future.exception()}", False)
            else:
                _uploaded_to = name
                finished(f"{message} Pushed to {name}.", True)
                _background(repo.tidy, lambda _: None, finished, uses_collection=False)

        # Uploading does not need the collection, so reviews can continue.
        _background(lambda: repo.push(name, oid), pushed, finished, uses_collection=False)

    _background(save, saved, finished, uses_collection=True)


def _automatic_backup():
    """Back up quietly after a sync. Only mention problems."""
    col = mw.col
    repo = Repository(storage_path(Path(mw.pm.profileFolder())))
    if not col or not repo.automatic:
        return
    name = repository_name(repo)

    def finished(message, ok):
        repo.problem = "" if ok else message
        if not ok:
            tooltip("AnkiSync: " + message, period=8000)

    try:
        if _closing:
            # The collection closes right after this. Save first, then leave the upload to Git.
            repo.save(current_source(), collection=col)
            if name and name == _uploaded_to:
                repo.push_after_exit(name)
            repo.problem = ""
        else:
            _back_up(finished, push=bool(name))
    except Exception as exc:
        finished(str(exc) or type(exc).__name__, False)


def _background(work, done, finished, *, uses_collection):
    def complete(future):
        try:
            done(future)
        except Exception as exc:
            finished(str(exc) or type(exc).__name__, False)

    mw.taskman.run_in_background(work, on_done=complete, uses_collection=uses_collection)


def _serve_action(action, reply):
    if not reply.is_dir():
        return  # The command stopped waiting, or the profile closed.

    def finished(message, ok):
        answer(reply, message, ok)

    try:
        if not mw.col:
            raise BackupError("Open this profile in Anki first.")
        if is_syncing():
            # Anki syncs on startup. Take the next turn instead of failing.
            if action == "status":
                finished("Syncing now", True)
            else:
                QTimer.singleShot(300, lambda: _serve_action(action, reply))
        elif action == "status":
            _status(finished)
        elif action == "sync":
            sync(finished)
        else:
            _back_up(finished, push=action == "push")
    except Exception as exc:
        finished(str(exc) or type(exc).__name__, False)


def _serve_copy(reply):
    def finish(status):
        try:
            (reply / status).touch(exist_ok=False)
        except FileNotFoundError:
            pass  # Request cancelled or profile closed.

    col = mw.col
    if not col or is_syncing():
        finish("failed")
        return
    source = Path(mw.pm.collectionPath())

    def worker():
        if _syncing or not reply.is_dir():
            raise BackupError("The collection is unavailable.")
        copy_live(col, source, reply / DB_NAME)

    def done(future):
        finish("failed" if future.exception() else "ready")

    mw.taskman.run_in_background(worker, on_done=done, uses_collection=True)


def _serve_requests(*_args):
    if not _session:
        return
    for reply in pending_requests(Path(_session.name)):
        action = requested_action(reply)
        if action == "request":
            _serve_copy(reply)
        else:
            _serve_action(action, reply)


def _stop_session():
    global _session, _watcher
    if _watcher:
        _watcher.deleteLater()
        _watcher = None
    if _session:
        _session.cleanup()
        _session = None


def _start_session():
    """Serve local requests only while this profile is open."""
    global _session, _watcher
    _stop_session()
    root = storage_path(Path(mw.pm.profileFolder()))
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _session = tempfile.TemporaryDirectory(prefix="live-", dir=root)
        _watcher = QFileSystemWatcher(mw)
        _watcher.directoryChanged.connect(_serve_requests)
        if not _watcher.addPath(_session.name):
            _stop_session()
        else:
            _serve_requests()
    except OSError:
        # A read-only backup directory must not prevent Anki from opening.
        _stop_session()


def install():
    gui_hooks.sync_will_start.append(_sync_start)
    gui_hooks.sync_did_finish.append(_sync_finish)
    gui_hooks.media_sync_did_start_or_stop.append(_media_changed)
    gui_hooks.collection_did_load.append(_collection_loaded)
    gui_hooks.profile_will_close.append(_profile_closing)
    gui_hooks.profile_did_open.append(_start_session)
    gui_hooks.profile_will_close.append(_stop_session)
