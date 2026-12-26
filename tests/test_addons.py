"""Two computers, one local Git repository and a stand-in for AnkiWeb."""

import contextlib
import io
import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from ankisync import addons, command, live
from ankisync.addons import ANKIWEB, Addons, _point_version, _stays_here
from ankisync.repository import Repository, _git
from ankisync.snapshot import DB_NAME, BackupError

BRANCH = "refs/heads/addons"


class Reply(io.BytesIO):
    def __init__(self, data, url):
        super().__init__(data)
        self.url = url


class AddonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="AnkiSync 插件 ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.a, self.b = self.root / "a/Anki2", self.root / "b/Anki2"
        self.a.mkdir(parents=True)
        self.b.mkdir(parents=True)
        self.remote = self.root / "private.git"
        _git(self.remote, "init", "--bare", "--quiet", str(self.remote))
        self.online = {}
        for target, new in (("addons.urllib.request.urlopen", self.ankiweb), ("addons._check_private", lambda _: None),
                            ("addons.ssh_url", lambda _: str(self.remote))):
            patcher = patch("ankisync." + target, new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ankiweb(self, request, **_):
        key = request.full_url[len(ANKIWEB + "download/"):].partition("?")[0]
        if key not in self.online:
            raise OSError("offline")
        mod, files = self.online[key]
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            for name, text in files.items():
                archive.writestr(name, text)
        return Reply(data.getvalue(), f"https://files.example/x?t={mod}&minpt=0&maxpt=0&bidx=0")

    def addon(self, base, key, files=None, **meta):
        folder = base / "addons21" / key
        for name, text in {"__init__.py": f"# {key}\n", **(files or {})}.items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
        (folder / "meta.json").write_text(json.dumps({"name": f"Add-on {key}", "mod": 5, **meta}))
        return folder

    def sync(self, base, prefer="", version="26.11"):
        store = Addons(base, str(self.remote), version)
        changes = store.plan()
        for change in changes:
            if change.clash and prefer:
                store.settle(change, prefer)
        failed = store.apply(changes)
        self.assertEqual(failed, [])
        self.assertEqual([p.name for p in (base / "addons21").glob(".*")] if (base / "addons21").exists() else [], [])
        return {change.id: change for change in changes}

    def quiet(self, base, **options):
        """A second run must find nothing left to do."""
        before = _git(self.remote, "rev-parse", BRANCH)
        for change in self.sync(base, **options).values():
            self.assertEqual((change.upload, change.download, change.clash), ("", "", ""), change)
        self.assertEqual(_git(self.remote, "rev-parse", BRANCH), before)

    @staticmethod
    def meta(folder):
        return json.loads((folder / "meta.json").read_text())

    def names(self):
        return _git(self.remote, "-c", "core.quotePath=false", "ls-tree", "-r", "--name-only", BRANCH).splitlines()

    def test_new_computer_gets_everything_except_secrets_and_caches(self):
        source = self.addon(
            self.a, "notes", {"lib/icon λ.svg": "<svg/>\r\n", "lib/__pycache__/x.pyc": "x", ".gitignore": "x",
                              "._junk": "x", "user_files/data.json": "{}", "config.json": "{}"},
            disabled=True, min_point_version=250207, homepage="https://example.org/notes", unknown=1,
            config={"style": "dark", "apiKey": "SECRET", "nested": [{"password": "SECRET"}], "empty_token": None,
                    "log": "/home/me/log.txt", "flag": True, "hotkey": "Ctrl+K"})
        self.sync(self.a)
        self.assertEqual(self.names(), ["addons.json", "files/notes/__init__.py", "files/notes/config.json",
                                        "files/notes/lib/icon λ.svg", "settings/notes.json", "user_files/notes/data.json"])
        everything = subprocess.run(["git", "--git-dir", str(self.remote), "log", "-p", "--all"],
                                    capture_output=True, text=True, check=True).stdout
        self.assertNotIn("SECRET", everything)
        self.assertNotIn("/home/me", everything)
        self.sync(self.b)
        copy = self.b / "addons21/notes"
        self.assertEqual((copy / "lib/icon λ.svg").read_bytes(), (source / "lib/icon λ.svg").read_bytes())
        self.assertEqual(self.meta(copy), {
            "name": "Add-on notes", "mod": 5, "min_point_version": 250207, "homepage": "https://example.org/notes",
            "disabled": True, "config": {"style": "dark", "empty_token": None, "flag": True, "hotkey": "Ctrl+K"}})
        self.assertEqual((copy / "user_files/data.json").read_text(), "{}")
        self.quiet(self.a)
        self.quiet(self.b)

    def test_changes_from_both_computers_are_combined(self):
        for key in ("one", "two"):
            self.addon(self.a, key, {"user_files/keep.txt": "keep"}, config={"x": 1, "y": 1})
        self.sync(self.a)
        self.sync(self.b)
        one, two = self.a / "addons21/one", self.b / "addons21/two"
        meta = self.meta(one)
        meta["config"]["x"] = 2
        (one / "meta.json").write_text(json.dumps(meta))
        (one / "user_files/a.txt").write_text("a")
        # On the other computer: another setting, a secret, new files and an extra add-on.
        meta = self.meta(self.b / "addons21/one")
        meta["config"].update(y=2, token="SECRET")
        (self.b / "addons21/one/meta.json").write_text(json.dumps(meta))
        (self.b / "addons21/one/user_files/keep.txt").unlink()
        (two / "new.py").write_text("new")
        self.addon(self.b, "three")
        self.sync(self.a)
        self.sync(self.b)
        self.sync(self.a)
        self.assertEqual(self.meta(one)["config"], {"x": 2, "y": 2})
        self.assertEqual(self.meta(self.b / "addons21/one")["config"], {"x": 2, "y": 2, "token": "SECRET"})
        for base in (self.a, self.b):
            self.assertEqual([p.name for p in (base / "addons21/one/user_files").iterdir()], ["a.txt"])
            self.assertTrue((base / "addons21/two/new.py").is_file())
            self.assertTrue((base / "addons21/three/__init__.py").is_file())
            self.quiet(base)

    def test_an_update_keeps_user_files_and_local_settings(self):
        folder = self.addon(self.a, "7", {"old.py": "old", "user_files/data": "1"})
        self.sync(self.a)
        self.sync(self.b)
        copy = self.b / "addons21/7"
        meta = self.meta(copy)
        meta.update(config={"secret": "S"}, custom="kept")
        (copy / "meta.json").write_text(json.dumps(meta))
        (copy / "user_files/__pycache__").mkdir()
        (copy / "user_files/__pycache__/cache").write_text("local")
        shutil.rmtree(folder)
        self.addon(self.a, "7", {"new.py": "new", "user_files/data": "1"}, mod=6, human_version="2.0")
        self.assertEqual(self.sync(self.a)["7"].upload, "files 2.0")
        self.assertEqual(self.sync(self.b)["7"].download, "files 2.0")
        self.assertFalse((copy / "old.py").exists())
        self.assertEqual((copy / "user_files/__pycache__/cache").read_text(), "local")
        self.assertEqual(self.meta(copy), {"name": "Add-on 7", "mod": 6, "human_version": "2.0", "custom": "kept",
                                           "config": {"secret": "S"}})
        self.quiet(self.b)

    def test_clashes_wait_for_a_choice_and_nothing_is_lost(self):
        self.addon(self.a, "one", {"main.py": "from a"}, config={"x": "a", "same": 1})
        self.addon(self.b, "one", {"main.py": "from b"}, config={"x": "b", "same": 1, "only_b": 1})
        self.sync(self.a)
        change = self.sync(self.b)["one"]
        self.assertEqual(change.clash, "files and settings (x)")
        self.assertEqual((self.b / "addons21/one/main.py").read_text(), "from b")
        self.assertIn("clash", str(self.sync(self.b)["one"]))  # Still undecided on the next run.
        self.sync(self.b, prefer="there")
        self.assertEqual((self.b / "addons21/one/main.py").read_text(), "from a")
        self.assertEqual(self.meta(self.b / "addons21/one")["config"], {"x": "a", "same": 1, "only_b": 1})
        history = _git(self.remote, "log", "--format=%H", BRANCH).splitlines()
        self.assertIn("from b", [_git(self.remote, "show", f"{oid}:files/one/main.py") for oid in history])
        self.quiet(self.b)
        self.sync(self.a)
        # Both change the same file. This time keep the local version.
        for base, text in ((self.a, "a2"), (self.b, "b2")):
            (base / "addons21/one/main.py").write_text(text)
        self.sync(self.a)
        self.sync(self.b, prefer="here")
        self.sync(self.a)
        self.assertEqual((self.a / "addons21/one/main.py").read_text(), "b2")

    def test_removal_reaches_the_other_computer_but_never_from_an_empty_folder(self):
        for key in ("one", "two"):
            self.addon(self.a, key)
        self.sync(self.a)
        self.sync(self.b)
        shutil.rmtree(self.a / "addons21/one")
        self.assertEqual(self.sync(self.a)["one"].upload, "removed")
        self.assertEqual(self.sync(self.b)["one"].download, "removed")
        self.assertEqual([p.name for p in (self.b / "addons21").iterdir()], ["two"])
        self.quiet(self.a)
        # Changed on one side and removed on the other.
        (self.b / "addons21/two/new.py").write_text("x")
        self.sync(self.b)
        self.addon(self.a, "three")
        shutil.rmtree(self.a / "addons21/two")
        self.assertIn("removed on one side", self.sync(self.a)["two"].clash)
        self.sync(self.a, prefer="here")
        self.assertIn("three", self.sync(self.b))
        self.assertEqual([p.name for p in (self.b / "addons21").iterdir()], ["three"])
        shutil.rmtree(self.b / "addons21")
        self.assertEqual(self.sync(self.b)["three"].download, "new")
        self.assertTrue((self.b / "addons21/three/__init__.py").is_file())

    def test_modified_addons_keep_the_original_and_stop_updating(self):
        original = {"__init__.py": "# 11\n", "a.py": "original", "__MACOSX/._a.py": "x", ".git/config": "x"}
        self.online = {"11": (5, original), "12": (5, {"__init__.py": "# 12\n"}), "13": (9, {"__init__.py": "newer"})}
        for base in (self.a, self.b):  # Installed on both computers before the first sync.
            self.addon(base, "11", {"a.py": "mine"})
            self.addon(base, "12", {"user_files/mine": "x"})
            self.addon(base, "13")
            self.addon(base, "14")  # No longer on AnkiWeb.
        change = self.sync(self.a)["11"]
        self.assertEqual((change.upload, change.download), ("new, modified from AnkiWeb", "AnkiWeb updates off"))
        self.assertFalse(change.needs_restart)
        (self.b / "addons21/11/a.py").write_text("original")  # The other computer has the unmodified version.
        self.assertEqual(self.sync(self.b)["11"].download, "files, modified from AnkiWeb, AnkiWeb updates off")
        self.assertEqual((self.b / "addons21/11/a.py").read_text(), "mine")
        for base in (self.a, self.b):
            self.assertEqual([key for key in ("11", "12", "13", "14")
                              if self.meta(base / "addons21" / key).get("update_enabled") is False], ["11"])
            self.quiet(base)
        self.assertEqual(_git(self.remote, "show", BRANCH + ":originals/11/a.py"), "original")
        self.assertEqual([n for n in self.names() if n.startswith("originals/")],
                         ["originals/11/__init__.py", "originals/11/a.py"])
        # The first change after a sync is noticed without AnkiWeb.
        self.online = {}
        (self.b / "addons21/14/__init__.py").write_text("# changed\n")
        self.sync(self.b)
        self.assertIs(self.meta(self.b / "addons21/14")["update_enabled"], False)
        self.assertEqual(_git(self.remote, "show", BRANCH + ":originals/14/__init__.py"), "# 14")
        (self.b / "addons21/14/__init__.py").write_text("# changed again\n")
        self.sync(self.b)
        self.assertEqual(_git(self.remote, "show", BRANCH + ":originals/14/__init__.py"), "# 14")
        # An official update replaces the modified version.
        self.online = {"14": (6, {"__init__.py": "# official\n"})}
        self.addon(self.b, "14", {"__init__.py": "# official\n"}, mod=6)
        self.sync(self.b)
        self.assertFalse([n for n in self.names() if n.startswith("originals/14")])

    def test_incompatible_versions_wait(self):
        self.addon(self.a, "one", min_point_version=260500)
        self.addon(self.a, "two", max_point_version=-250207)
        self.sync(self.a)
        changes = self.sync(self.b, version="25.02.7")
        self.assertIn("does not support", changes["one"].skipped)
        self.assertEqual([p.name for p in (self.b / "addons21").glob("*")], ["two"])
        self.assertIn("files/one/__init__.py", self.names())
        self.assertEqual(self.sync(self.b)["one"].download, "new")
        self.assertEqual([_point_version(v) for v in ("25.02.7", "26.11", "2.1.66", "26.05b1", "")],
                         [250207, 261100, 66, 260500, 0])

    def test_git_checkouts_are_shared_but_never_overwritten(self):
        project = self.root / "project"
        shutil.copytree(self.addon(self.a, "mine", {"notes.txt": "untracked"}), project)
        shutil.rmtree(self.a / "addons21/mine")

        def git(*args):
            subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)

        git("init", "-q")
        git("remote", "add", "origin", "https://me:TOKEN@github.com/me/mine.git")
        git("add", "__init__.py")
        (self.a / "addons21/mine").symlink_to(project)
        self.sync(self.a)
        self.assertEqual(self.names(), ["addons.json", "files/mine/__init__.py"])
        index = json.loads(_git(self.remote, "show", BRANCH + ":addons.json"))["addons"][0]
        self.assertEqual(index["source"], "https://github.com/me/mine.git")
        self.sync(self.b)
        self.assertFalse((self.b / "addons21/mine").is_symlink())
        (self.b / "addons21/mine/__init__.py").write_text("# from b\n")
        self.sync(self.b)
        self.assertIn("Git folder", self.sync(self.a)["mine"].skipped)
        self.assertEqual((project / "__init__.py").read_text(), "# mine\n")
        self.assertEqual(_git(self.remote, "show", BRANCH + ":files/mine/__init__.py"), "# from b")

    def test_failures_leave_a_consistent_state(self):
        folder = self.addon(self.a, "one")
        self.addon(self.a, "two")
        self.sync(self.a)
        self.sync(self.b)
        (folder / "x.py").write_text("x")
        self.addon(self.b, "three")
        self.sync(self.b)
        store = Addons(self.a, str(self.remote), "26.11")
        changes = store.plan()
        with patch.object(Addons, "_push", side_effect=BackupError("offline")), self.assertRaises(BackupError):
            store.apply(changes)
        self.assertFalse((self.a / "addons21/three").exists())
        self.sync(self.a)
        # A file is in use while installing.
        store = Addons(self.b, str(self.remote), "26.11")
        changes, rename = store.plan(), Path.rename

        def busy(path, target):
            if target == self.b / "addons21/one" and path.name == "one" and "files" in path.parts:
                raise PermissionError("in use")
            return rename(path, target)

        with patch.object(Path, "rename", busy):
            self.assertIn("in use", store.apply(changes)[0])
        self.assertTrue((self.b / "addons21/one/__init__.py").is_file())
        self.assertFalse((self.b / "addons21/one/x.py").exists())
        self.assertEqual(self.sync(self.b)["one"].download, "files")
        # Another computer pushes between planning and uploading.
        (folder / "y.py").write_text("y")
        store = Addons(self.a, str(self.remote), "26.11")
        changes = store.plan()
        self.addon(self.b, "four")
        self.sync(self.b)
        with self.assertRaisesRegex(BackupError, "Run ankisync addons again"):
            store.apply(changes)
        self.sync(self.a)
        self.assertTrue((self.a / "addons21/four").is_dir())

    def test_unreadable_addons_are_left_alone(self):
        folder = self.addon(self.a, "one")
        self.addon(self.a, "two")
        self.sync(self.a)
        (folder / "link").symlink_to(self.root)
        self.assertIn("link", self.sync(self.a)["one"].skipped)
        self.assertIn("files/one/__init__.py", self.names())
        (folder / "link").unlink()
        with patch.object(addons, "LIMIT", 3):
            self.assertIn("50 MB", self.sync(self.a)["one"].skipped)
        self.quiet(self.a)

    def test_unsafe_branches_are_refused(self):
        self.addon(self.a, "one")
        self.sync(self.a)
        index = json.loads(_git(self.remote, "show", BRANCH + ":addons.json"))
        blob = _git(self.remote, "hash-object", "-w", "--stdin", data=b"../../outside")

        def publish(index, *extra):
            data = _git(self.remote, "hash-object", "-w", "--stdin", data=json.dumps(index).encode())
            lines = [f"100644 blob {data}\taddons.json", *extra]
            tree = _git(self.remote, "mktree", data="\n".join(lines).encode())
            _git(self.remote, "update-ref", BRANCH, _git(self.remote, "commit-tree", tree, "-m", "x"))

        publish(index, f"120000 blob {blob}\tfiles")
        with self.assertRaisesRegex(BackupError, "unexpected files"):
            self.sync(self.b)
        publish(index, f"100644 blob {blob}\ta:b")
        with self.assertRaises(BackupError):
            self.sync(self.b)
        for change in ({"id": "../escape"}, {"id": ".."}, {"info": None}):
            publish(dict(index, addons=[{**index["addons"][0], **change}]))
            with self.assertRaises(BackupError):
                self.sync(self.b)
        publish(dict(index, schema_version=2))
        with self.assertRaisesRegex(BackupError, "newer AnkiSync"):
            self.sync(self.b)
        self.assertFalse((self.b / "addons21").exists())

    def test_choosing_another_repository_starts_fresh(self):
        self.addon(self.a, "one")
        self.sync(self.a)
        _git(self.remote, "update-ref", "-d", BRANCH)
        self.assertEqual(self.sync(self.a)["one"].upload, "new")
        self.assertIn("files/one/__init__.py", self.names())

    def test_secrets_and_paths_stay_on_this_computer(self):
        for name, value in (("apiKey", "x"), ("API_KEY", "x"), ("user_token", 1), ("pw", {"password": "x"}),
                            ("path", "~/notes"), ("path", "C:\\Users"), ("path", "\\\\server"), ("list", ["/etc/x"])):
            self.assertTrue(_stays_here(name, value), (name, value))
        for name, value in (("apiKey", ""), ("apiKey", None), ("hotkey", "Ctrl+K"), ("sep", "/"), ("url", "http://x"),
                            ("keys", ["a"]), ("n", 0)):
            self.assertFalse(_stays_here(name, value), (name, value))

    # The command

    def run_command(self, base, *args, answers=None):
        profile = base / "Study"
        profile.mkdir(exist_ok=True)
        with contextlib.closing(sqlite3.connect(profile / DB_NAME)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS col (mod, ls)")
            db.execute("INSERT INTO col VALUES (1, 1)")
        Repository(live.storage_path(profile)).remember("me/anki-data")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                patch("ankisync.command.headless.anki_version", return_value="26.11"), \
                patch("sys.stdin") as stdin, patch("builtins.input", side_effect=answers):
            stdin.isatty.return_value = answers is not None
            code = command.main(["--base", str(base), *args])
        return code, out.getvalue(), err.getvalue()

    def test_command_lists_changes_and_asks(self):
        self.addon(self.a, "one", {"main.py": "a"}, homepage="https://example.org")
        code, out, err = self.run_command(self.a, "addons")
        self.assertEqual(code, 1)
        self.assertIn("--yes", err)
        self.assertIn("Upload to the repository\n  Add-on one  –  new\n", out)
        self.assertIn("Nothing was changed", self.run_command(self.a, "addons", answers=[""])[1])
        self.assertEqual(_git(self.remote, "for-each-ref"), "")
        self.assertIn("Not synced yet", self.run_command(self.a, "status")[1])
        code, out, _ = self.run_command(self.a, "addons", answers=["y"])
        self.assertEqual(code, 0)
        self.assertIn("From elsewhere\n  Add-on one  –  https://example.org\n", out)
        self.assertNotIn("Restart Anki", out)
        self.assertIn("up to date", self.run_command(self.a, "addons")[1])
        self.assertIn("Add-ons  Synced 20", self.run_command(self.a, "status")[1])
        self.assertIn("Restart Anki", self.run_command(self.b, "addons", "--yes")[1])
        self.assertTrue((self.b / "addons21/one").is_dir())

    def test_command_resolves_clashes(self):
        self.addon(self.a, "one", {"main.py": "a"}, mod=9)
        self.addon(self.b, "one", {"main.py": "b"}, mod=8)
        self.addon(self.b, "two", {"main.py": "b"})
        self.run_command(self.a, "addons", "-y")
        code, out, _ = self.run_command(self.b, "addons", answers=["", "y"])
        self.assertEqual(code, 0)
        self.assertIn("2      Use the repository's  (newer)", out)
        self.assertIn("differs on both sides: files", out)
        self.assertEqual((self.b / "addons21/one/main.py").read_text(), "b")
        # Without questions, the later version wins. Equal versions still need a choice.
        self.assertEqual(self.run_command(self.b, "addons", "--yes")[0], 0)
        self.assertEqual((self.b / "addons21/one/main.py").read_text(), "a")
        self.addon(self.a, "two", {"main.py": "a"})
        code, _, err = self.run_command(self.a, "addons", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("Choose a version of Add-on two", err)
        code, _, err = self.run_command(self.a, "addons", answers=KeyboardInterrupt)
        self.assertEqual((code, err), (130, "\nStopped.\n"))


if __name__ == "__main__":
    unittest.main()
