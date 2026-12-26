"""Tests for the ankisync command, its fixed requests and the in-Anki sync flow."""

import contextlib
import importlib
import io
import json
import pickle
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import build
from ankisync import command, headless, live
from ankisync.repository import Repository
from ankisync.snapshot import DB_NAME, MEDIA, BackupError, addon_inventory


class CommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.base = self.root / "Anki2"
        self.folder = self.profile("Study #1", mod=5, ls=5)

    def profile(self, name, mod, ls):
        folder = self.base / name
        folder.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(folder / DB_NAME)) as db, db:
            db.execute("CREATE TABLE col (mod, ls)")
            db.execute("INSERT INTO col VALUES (?, ?)", (mod, ls))
        return folder

    def open(self, folder, replies):
        """Stand in for the add-on. Record each action and send a canned reply."""
        session = live.storage_path(folder) / "live-test"
        session.mkdir(parents=True)
        seen, stop = [], threading.Event()

        def serve():
            while not stop.is_set():
                for reply in live.pending_requests(session):
                    seen.append(live.requested_action(reply))
                    live.answer(reply, *replies[seen[-1]])
                time.sleep(0.01)

        thread = threading.Thread(target=serve)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(stop.set)
        return seen, session

    def run_command(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = command.main(["--base", str(self.base), *args])
        return code, out.getvalue(), err.getvalue()

    def test_actions_run_in_order_and_stop_at_the_first_failure(self):
        seen, session = self.open(self.folder, {
            "sync": ("已同步", True), "backup": ("No space", False), "push": ("Pushed", True)})
        self.assertEqual(self.run_command("sync", "push")[:2], (0, "已同步\nPushed\n"))
        code, out, err = self.run_command("backup", "push")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("AnkiSync: No space\n", err)
        self.assertEqual(seen, ["sync", "push", "backup"])
        self.assertFalse(list(session.iterdir()))

    def test_closed_profile_reports_status_without_leaving_files(self):
        code, out, _ = self.run_command()
        self.assertEqual(code, 0)
        self.assertIn("Closed", out)
        self.assertIn("No changes on this computer", out)
        self.assertIn("None yet", out)
        self.assertFalse((self.root / "AnkiSync").exists())
        with contextlib.closing(sqlite3.connect(self.folder / DB_NAME)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        self.assertIn("No changes on this computer", self.run_command()[1])
        self.assertEqual([path.name for path in self.folder.iterdir()], [DB_NAME])

    def test_closed_profile_continues_in_ankis_python(self):
        with patch("ankisync.headless.restart", return_value=0) as restart, self.assertRaises(SystemExit) as end:
            self.run_command("sync", "push")
        self.assertEqual(end.exception.code, 0)
        restart.assert_called_once_with(["--base", str(self.base), "--profile", "Study #1", "sync", "push"])
        # Anki closes after the first action. Only the remaining one continues.
        with patch("ankisync.command.request_action", side_effect=["Synced", live.NoAnswer("Closed")]):
            with patch("ankisync.command.open_session"), patch("ankisync.headless.restart", return_value=3) as restart:
                with self.assertRaises(SystemExit):
                    self.run_command("sync", "push")
        self.assertEqual(restart.call_args[0][0][-1:], ["push"])
        self.assertNotIn("sync", restart.call_args[0][0])

    def test_missing_anki_python_is_explained(self):
        with patch.dict("os.environ", {"XDG_DATA_HOME": str(self.root), "LOCALAPPDATA": str(self.root)}):
            with patch("ankisync.headless.Path.home", return_value=self.root), \
                    patch("ankisync.headless.Path.is_file", return_value=False):
                with self.assertRaisesRegex(BackupError, "ANKISYNC_PYTHON"):
                    headless.find_python()

    def test_connect_remembers_only_private_repositories(self):
        repo = Repository(live.storage_path(self.folder))
        with patch("ankisync.repository._check_private") as check:
            code, out, _ = self.run_command("connect", "https://github.com/alice/anki-data")
            check.assert_called_once_with("alice/anki-data")
            self.assertEqual((code, repo.remote()), (0, "alice/anki-data"))
            self.assertIn("not encrypted", out)
            check.side_effect = BackupError("This repository is public.")
            self.assertEqual(self.run_command("connect", "alice/public")[0], 1)
        self.assertEqual(self.run_command("connect", "not a repository")[0], 1)
        self.assertEqual(repo.remote(), "alice/anki-data")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            command.main(["--base", str(self.base), "connect"])

    def test_automatic_backups_are_switched_and_shown_in_status(self):
        repo = Repository(live.storage_path(self.folder))
        self.assertNotIn("every sync", self.run_command()[1])
        self.assertIn("ankisync connect", self.run_command("auto", "on")[1])
        self.assertTrue(repo.automatic)
        repo.problem = "Offline.\nTry again."
        out = self.run_command()[1]
        self.assertIn("None yet, runs after every sync\nProblem  Offline.\n         Try again.", out)
        self.run_command("auto", "off")
        self.assertEqual((repo.automatic, repo.problem), (False, ""))
        for wrong in (["auto"], ["auto", "maybe"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                command.main(["--base", str(self.base), *wrong])

    def test_status_shows_local_changes_and_an_open_profile(self):
        other = self.profile("Other", mod=9, ls=5)
        self.assertIn("waiting to sync", self.run_command("--profile", "Other")[1])
        self.assertIn("--profile", self.run_command()[2])
        self.open(other, {"status": ("Up to date", True)})
        out = self.run_command("status")[1]  # The open profile is the default.
        self.assertIn("Other", out)
        self.assertIn("Up to date", out)

    def test_invalid_actions_and_profiles_are_rejected(self):
        seen, _ = self.open(self.folder, {})
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            command.main(["--base", str(self.base), "request"])
        for name in ("Missing", "../Anki2/Study #1", ".."):
            self.assertEqual(self.run_command("--profile", name, "sync")[0], 1)
        with self.assertRaises(ValueError):
            live.request_action(self.folder, "request")
        self.assertEqual(seen, [])

    def test_unanswered_and_interrupted_requests_leave_nothing_behind(self):
        session = live.storage_path(self.folder) / "live-old"
        session.mkdir(parents=True)
        with patch("ankisync.live.time.monotonic", side_effect=[0, 6]):
            with self.assertRaisesRegex(BackupError, "No answer"):
                live.request_action(self.folder, "sync")
        with patch("ankisync.live.time.sleep", side_effect=KeyboardInterrupt):
            self.assertEqual(self.run_command("sync")[0], 130)
        self.assertFalse(list(session.iterdir()))
        live.answer(session / "sync-gone1234" / "reply", "Late")  # Must not raise.

    def test_only_fixed_request_names_are_served(self):
        session = self.root / "session"
        for name in ("sync-abcde123", "delete-abcde123", "sync-abc", "sync-abcde123;x", "syncs-abcde123"):
            (session / name).mkdir(parents=True)
        self.assertEqual([live.requested_action(r) for r in live.pending_requests(session)], ["sync"])

    def test_built_command_runs_on_its_own(self):
        built = build.build_command(self.root / "ankisync")
        result = subprocess.run([sys.executable, "-I", str(built), "--base", str(self.base), "status"],
                                capture_output=True, text=True, cwd=self.root)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn("Study #1", result.stdout)


class Moved:
    """Pickles as a reference to code that must never run while reading settings."""
    def __reduce__(self):
        return (exec, ("raise SystemExit('ran')",))


class HeadlessTests(unittest.TestCase):
    """Sync and back up a closed profile with a stand-in for Anki's collection."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve() / "Anki2"
        self.folder = self.base / "学习"
        (self.folder / MEDIA).mkdir(parents=True)
        self.settings = {"syncKey": "key", "syncMedia": True, "networkTimeout": 9,
                         "currentSyncUrl": "https://sync.example/", "mainWindowGeom": Moved()}
        self.out = SimpleNamespace(NO_CHANGES=0, required=0, server_message="", new_endpoint="")
        self.col = MagicMock()
        self.col.sync_collection.side_effect = lambda *_: self.out
        self.active = [True]
        self.col.media_sync_status.side_effect = lambda: SimpleNamespace(active=bool(self.active) and self.active.pop())
        self.DBError = type("DBError", (Exception,), {})
        self.Collection = MagicMock(return_value=self.col)

        def module(name, **names):
            result = ModuleType(name)
            result.__dict__.update(names)
            return result

        patcher = patch.dict(sys.modules, {
            "anki": module("anki"), "anki.collection": module("anki.collection", Collection=self.Collection),
            "anki.errors": module("anki.errors", DBError=self.DBError),
            "anki.sync_pb2": module("anki.sync_pb2", SyncAuth=SimpleNamespace),
            "anki.buildinfo": module("anki.buildinfo", version="26.11")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def sync(self):
        path = self.base / "prefs21.db"
        path.unlink(missing_ok=True)
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE profiles (name TEXT PRIMARY KEY COLLATE NOCASE, data BLOB NOT NULL)")
            db.execute("INSERT INTO profiles VALUES (?, ?)", (self.folder.name, pickle.dumps(self.settings, 4)))
        before = path.read_bytes()
        try:
            return headless.run(self.folder, "sync")
        finally:
            self.assertEqual(path.read_bytes(), before)

    def test_sync_uses_ankis_login_and_waits_for_media(self):
        self.out.server_message = "Notice"
        self.assertEqual(self.sync(), "Synced with AnkiWeb.\nNotice")
        auth, media = self.col.sync_collection.call_args[0]
        self.assertEqual((auth.hkey, auth.endpoint, auth.io_timeout_secs, media),
                         ("key", "https://sync.example/", 9, True))
        self.assertEqual(self.active, [])
        self.col.abort_media_sync.assert_not_called()
        self.col.close.assert_called_once()

    def test_interruption_stops_media_before_closing(self):
        with patch("ankisync.headless.ThreadPoolExecutor") as pool:
            pool.return_value.__enter__.return_value.submit.return_value.result.side_effect = KeyboardInterrupt
            pool.return_value.__exit__.return_value = False
            with self.assertRaises(KeyboardInterrupt):
                self.sync()
        self.assertEqual([call[0] for call in self.col.method_calls],
                         ["abort_sync", "media_sync_status", "abort_media_sync", "media_sync_status", "close"])

    def test_one_way_sync_is_never_started(self):
        self.out.required = 2
        with self.assertRaisesRegex(BackupError, "cannot be merged"):
            self.sync()
        self.col.full_upload_or_download.assert_not_called()
        self.col.close.assert_called_once()

    def test_failures_close_the_collection(self):
        self.col.media_sync_status.side_effect = RuntimeError("disk full")
        with self.assertRaisesRegex(BackupError, "Media did not finish"):
            self.sync()
        self.col.sync_collection.side_effect = RuntimeError("offline")
        with self.assertRaisesRegex(BackupError, "offline"):
            self.sync()
        self.assertEqual(self.col.close.call_count, 2)

    def test_open_profile_missing_login_and_bad_settings_stop_early(self):
        self.Collection.side_effect = self.DBError("locked")
        with self.assertRaisesRegex(BackupError, "in use"):
            self.sync()
        self.settings["syncKey"] = None
        with self.assertRaisesRegex(BackupError, "log in"):
            self.sync()
        (self.base / "prefs21.db").unlink()
        with self.assertRaisesRegex(BackupError, "sync settings"):
            headless.sync(self.folder)
        self.assertFalse((self.base / "prefs21.db").exists())
        self.col.sync_collection.assert_not_called()

    def test_addon_list_matches_the_open_profile(self):
        for name, meta in (("123", {"name": "Tags", "mod": 7, "disabled": True, "config": {"token": "secret"}}),
                           ("local", None)):
            folder = self.base / "addons21" / name
            folder.mkdir(parents=True)
            (folder / "__init__.py").touch()
            if meta:
                (folder / "meta.json").write_text(json.dumps(meta))
        (self.base / "addons21" / "empty").mkdir()
        expected = addon_inventory([
            SimpleNamespace(dir_name="local", human_name=lambda: "local", human_version=None, installed_at=0, enabled=True),
            SimpleNamespace(dir_name="123", human_name=lambda: "Tags", human_version=None, installed_at=7, enabled=False)])
        self.assertEqual(headless._addons(self.base), expected)

    def test_push_backs_up_first_and_keeps_the_backup_on_failure(self):
        with self.assertRaisesRegex(BackupError, "ankisync connect"):
            headless.run(self.folder, "push")
        repo = Repository(live.storage_path(self.folder))
        repo.remember("alice/anki-data")
        with patch.object(Repository, "save", return_value=("abc", {}, True)) as save, \
                patch.object(Repository, "push") as push, patch.object(Repository, "tidy"):
            self.assertEqual(headless.run(self.folder, "push"), "Backed up locally. Pushed to alice/anki-data.")
            push.assert_called_once_with("alice/anki-data", "abc")
            self.assertEqual(save.call_args[0][0].profile, "学习")
            push.side_effect = BackupError("offline")
            with self.assertRaisesRegex(BackupError, "Backed up locally. GitHub push failed."):
                headless.run(self.folder, "push")


    def test_sync_is_followed_by_a_backup_when_automatic(self):
        repo = Repository(live.storage_path(self.folder))
        with patch.object(Repository, "save", return_value=("abc", {}, True)) as save, \
                patch.object(Repository, "push") as push, patch.object(Repository, "tidy"):
            self.sync()
            save.assert_not_called()
            repo.automatic = True
            self.assertEqual(self.sync(), "Synced with AnkiWeb.\nBacked up locally.")
            push.assert_not_called()
            repo.remember("alice/anki-data")
            self.assertIn("Pushed to alice/anki-data.", self.sync())
            push.side_effect = BackupError("offline")
            with self.assertRaisesRegex(BackupError, "(?s)Synced with AnkiWeb.*offline"):
                self.sync()
            self.assertIn("offline", repo.problem)
            push.side_effect = None
            self.sync()
            self.assertEqual(repo.problem, "")
            self.out.required, saved = 2, save.call_count
            with self.assertRaises(BackupError):
                self.sync()
            self.assertEqual(save.call_count, saved)


class Timer:
    """Qt timers that fire at once."""
    def __init__(self, *_):
        self.timeout = MagicMock()

    def start(self, _):
        pass

    stop = deleteLater = lambda self: None

    @staticmethod
    def singleShot(_, callback):
        callback()


class SyncTests(unittest.TestCase):
    """Run the add-on's sync flow with a stand-in for Anki's main window."""

    def setUp(self):
        self.out = SimpleNamespace(NO_CHANGES=0, required=0, host_number=1, new_endpoint="", server_message="")
        self.mw = mw = MagicMock()
        mw.restoring_backup = False
        media = mw.media_syncer
        media.is_syncing.side_effect = lambda: self.media.pop(0) if self.media else False
        self.media = []
        media.last_progress = "complete"
        mw.taskman.with_progress.side_effect = self.in_background
        self.hooks = SimpleNamespace(sync_will_start=MagicMock(), sync_did_finish=MagicMock())
        self.hooks.sync_will_start.side_effect = lambda: self.service._sync_start()
        self.hooks.sync_did_finish.side_effect = lambda: self.service._sync_finish()

        def module(name, **names):
            result = ModuleType(name)
            result.__dict__.update(names)
            return result

        self.Interrupted = type("Interrupted", (Exception,), {})
        tr = SimpleNamespace(sync_media_failed=lambda: "failed", sync_media_aborted=lambda: "aborted")
        modules = {
            "anki": module("anki"), "anki.errors": module("anki.errors", Interrupted=self.Interrupted),
            "aqt": module("aqt", appVersion="25.02.7", gui_hooks=self.hooks, mw=mw),
            "aqt.qt": module("aqt.qt", QFileSystemWatcher=MagicMock(), QTimer=Timer),
            "aqt.utils": module("aqt.utils", tr=tr, tooltip=MagicMock()),
        }
        patcher = patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = importlib.import_module("ankisync.service")
        self.addCleanup(sys.modules.pop, "ankisync.service", None)
        self.results = []

    @staticmethod
    def in_background(work, done, **_):
        future = Future()
        try:
            future.set_result(work())
        except Exception as exc:
            future.set_exception(exc)
        done(future)

    def sync(self, result=None):
        self.mw.col.sync_collection.side_effect = [result or self.out]
        self.service.sync(lambda *args: self.results.append(args))
        self.hooks.sync_will_start.assert_called_once()
        self.hooks.sync_did_finish.assert_called_once()
        self.mw.reset.assert_called_once()
        self.assertFalse(self.service._syncing)
        self.assertEqual(len(self.results), 1)
        return self.results[0]

    def test_success_waits_for_media(self):
        # One readiness check, then two polls while media is still syncing.
        self.media = [False, True, True]
        self.out.server_message, self.out.new_endpoint = "Notice", "https://sync.example/"
        self.assertEqual(self.sync(), ("Synced with AnkiWeb.\nNotice", True))
        self.assertEqual(self.media, [])
        self.mw.media_syncer.start_monitoring.assert_called_once()
        self.mw.pm.set_current_sync_url.assert_called_once_with("https://sync.example/")

    def test_one_way_sync_is_never_started(self):
        self.out.required = 2
        self.assertEqual(self.sync(), (self.service.ONE_WAY, False))
        self.mw.col.full_upload_or_download.assert_not_called()
        self.mw.media_syncer.start_monitoring.assert_not_called()

    def test_failures_are_reported(self):
        self.assertEqual(self.sync(RuntimeError("offline")), ("offline", False))

    def test_cancellation_is_reported(self):
        self.assertEqual(self.sync(self.Interrupted()), ("Sync cancelled.", False))

    def test_media_failure_is_reported(self):
        self.mw.media_syncer.last_progress = "failed"
        message, ok = self.sync()
        self.assertFalse(ok)
        self.assertIn("Media did not finish", message)

    def test_sync_needs_login_and_no_pending_restore(self):
        self.mw.restoring_backup = True
        with self.assertRaisesRegex(BackupError, "restored a backup"):
            self.service.sync(None)
        self.mw.pm.sync_auth.return_value = None
        with self.assertRaisesRegex(BackupError, "log in"):
            self.service.sync(None)
        self.mw.col.sync_collection.assert_not_called()

    def automatic(self):
        """Run hooks in Anki's order: sync, then media. Returns the mocked repository methods."""
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        folder = Path(root.name).resolve() / "Anki2/Study"
        folder.mkdir(parents=True)
        self.mw.pm.profileFolder.return_value = str(folder)
        self.mw.pm.collectionPath.return_value = str(folder / DB_NAME)
        self.mw.pm.name = "Study"
        self.mw.col.media.dir.return_value = str(folder / MEDIA)
        self.mw.addonManager.all_addon_meta.return_value = []
        self.mw.addonManager.getConfig.return_value = {}
        self.mw.taskman.run_in_background.side_effect = lambda work, on_done, **_: self.in_background(work, on_done)
        repo = Repository(live.storage_path(folder))
        methods = {name: MagicMock() for name in ("save", "push", "push_after_exit", "tidy")}
        methods["save"].return_value = ("abc", {}, True)
        patcher = patch.multiple(Repository, **methods)
        patcher.start()
        self.addCleanup(patcher.stop)
        return repo, SimpleNamespace(**methods)

    def anki_syncs(self):
        self.service._sync_start()
        self.service._media_changed(True)
        self.service._sync_finish()
        self.service._media_changed(False)

    def test_backups_follow_complete_syncs_only_when_automatic(self):
        repo, calls = self.automatic()
        repo.remember("alice/anki-data")
        self.anki_syncs()
        calls.save.assert_not_called()
        repo.automatic = True
        self.anki_syncs()
        calls.save.assert_called_once()
        calls.push.assert_called_once_with("alice/anki-data", "abc")
        self.service._media_changed(True)  # A periodic media check without a sync.
        self.service._media_changed(False)
        calls.save.assert_called_once()
        self.service.tooltip.assert_not_called()

    def test_automatic_problems_are_mentioned_and_cleared(self):
        repo, calls = self.automatic()
        repo.remember("alice/anki-data")
        repo.automatic = True
        calls.push.side_effect = BackupError("offline")
        self.anki_syncs()
        self.assertIn("offline", repo.problem)
        self.service.tooltip.assert_called_once()
        calls.push.side_effect = None
        self.anki_syncs()
        self.assertEqual(repo.problem, "")
        self.mw.col.media.dir.side_effect = OSError("disk")
        self.anki_syncs()
        self.assertEqual(repo.problem, "disk")

    def test_closing_saves_at_once_and_leaves_the_upload_to_git(self):
        repo, calls = self.automatic()
        repo.remember("alice/anki-data")
        repo.automatic = True
        self.service._profile_closing()
        self.anki_syncs()
        self.mw.taskman.run_in_background.assert_not_called()
        calls.save.assert_called_once()
        calls.push_after_exit.assert_not_called()  # Not checked for public access yet.
        self.service._collection_loaded(None)
        self.anki_syncs()
        calls.push.assert_called_once()
        self.service._profile_closing()
        self.anki_syncs()
        calls.push_after_exit.assert_called_once_with("alice/anki-data")
        calls.push.assert_called_once()

    def test_push_requires_a_chosen_repository(self):
        self.mw.addonManager.getConfig.return_value = {}
        self.mw.addonManager.all_addon_meta.return_value = []
        self.mw.pm.collectionPath.return_value = "/tmp/Anki2/Study/collection.anki2"
        self.mw.col.media.dir.return_value = "/tmp/Anki2/Study/collection.media"
        with self.assertRaisesRegex(BackupError, "ankisync connect"):
            self.service._back_up(None, push=True)
        self.mw.taskman.run_in_background.assert_not_called()


if __name__ == "__main__":
    unittest.main()
