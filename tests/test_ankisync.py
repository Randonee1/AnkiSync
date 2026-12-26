"""All fixtures and Git endpoints are temporary and offline."""
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ankisync.repository import Repository, _check_private, _git, _safe_members, github_repo
from ankisync.snapshot import (
    ADDONS, DB_NAME, MANIFEST, MEDIA, VERSION, BackupError, Source, addon_inventory,
    dev_copy, digest, profile_folder, verify,
)
from build import FILES, build_checker, build_package


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="AnkiSync qa ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.profile = "Study ★ #1"
        self.folder = self.root / "live account" / self.profile
        self.media = self.folder / MEDIA
        self.media.mkdir(parents=True)
        self.db = self.folder / DB_NAME
        self.conn = sqlite3.connect(self.db)
        self.addCleanup(self.conn.close)
        self.conn.create_collation("unicase", lambda a,b: (a > b) - (a < b))
        self.conn.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            CREATE TABLE decks (name TEXT COLLATE unicase UNIQUE);
            CREATE TABLE notes (x TEXT);
            CREATE TABLE cards (x TEXT);
            CREATE TABLE revlog (x TEXT);
            INSERT INTO decks VALUES ('Default');
            INSERT INTO notes VALUES ('Title');
            INSERT INTO cards VALUES ('Card');
            INSERT INTO revlog VALUES ('2026-12');
        """)
        self.conn.commit()
        (self.folder / "deleted.txt").write_bytes(b"private")
        (self.folder / "prefs21.db").write_bytes(b"secret")
        (self.folder / "collection.media.db2").write_bytes(b"local index")
        (self.media / "Image λ.png").write_bytes(b"bin\r\n\x00data")
        (self.media / "_anki_base.css").write_bytes(b"hello\r\nworld")
        (self.media / ".DS_Store").write_bytes(b"metadata")
        fixture = SimpleNamespace(dir_name="42", human_name=lambda: "Addon 42",
                                  human_version="1.1", installed_at=123, enabled=False,
                                  config={"apiKey": "SECRET"}, token="SECRET")
        self.source = Source(self.db, self.media, self.profile, "25.02.7",
                             addon_inventory([fixture]))
        self.profile_path = profile_folder(self.profile)
        self.store = Repository(self.root / "local")
        self.remote = self.root / "other repository.git"

    def init_remote(self):
        _git(self.remote, "init", "--bare", "--quiet", str(self.remote))
        _git(self.remote, "symbolic-ref", "HEAD", "refs/heads/main")

    def test_live_wal_committed_only_and_exact_allowlist(self):
        self.assertGreater(Path(str(self.db) + "-wal").stat().st_size, 0)
        self.conn.execute("insert into revlog values ('uncommitted')")
        oid, manifest, created = self.store.save(self.source)
        self.assertTrue(created)
        self.assertEqual(manifest["statistics"]["reviews"], 1)
        self.assertEqual(manifest["statistics"]["media_files"], 2)
        self.assertEqual(self.conn.execute("select count(*) from revlog").fetchone()[0], 2)
        self.assertEqual(self.conn.execute("pragma journal_mode").fetchone()[0], "wal")
        self.conn.rollback()
        export = self.store.export(oid, self.root)
        self.assertEqual(verify(export), manifest)
        expected = {Path(ADDONS), Path(MANIFEST), self.profile_path / DB_NAME,
                    self.profile_path / MEDIA / "_anki_base.css",
                    self.profile_path / MEDIA / "Image λ.png"}
        self.assertEqual({p.relative_to(export) for p in export.rglob("*") if p.is_file()}, expected)
        inventory = (export / ADDONS).read_text("utf8")
        self.assertNotIn("SECRET", inventory)
        self.assertEqual(json.loads(inventory)[0]["enabled"], False)
        self.assertEqual(json.loads(inventory)[0]["version"], "1.1")
        self.assertEqual(len(list(export.rglob("*-wal"))), 0)

    def test_skip_duplicate_preserve_history_and_binary_files(self):
        first = self.store.save(self.source)
        duplicate = self.store.save(self.source)
        self.assertFalse(duplicate[-1])
        self.assertEqual(first[:2], duplicate[:2])
        (self.media / "Image λ.png").unlink()
        self.conn.execute("insert into notes values ('new')")
        self.conn.commit()
        latest = self.store.save(self.source)
        self.assertNotEqual(latest[0], first[0])
        self.assertEqual([x[0] for x in self.store.history()], [latest[0], first[0]])
        before = self.store.export(first[0], self.root)
        after = self.store.export(latest[0], self.root)
        self.assertNotEqual(before, after)
        self.assertEqual(verify(before)["statistics"]["notes"], 1)
        self.assertEqual(verify(after)["statistics"]["notes"], 2)
        self.assertFalse((after / self.profile_path / MEDIA / "Image λ.png").exists())
        self.assertEqual((before / self.profile_path / MEDIA / "_anki_base.css").read_bytes(), b"hello\r\nworld")

    def test_failed_media_does_not_replace_previous_backup(self):
        oid, _, _ = self.store.save(self.source)
        (self.media / "link").symlink_to(self.folder / "prefs21.db")
        with self.assertRaises(BackupError):
            self.store.save(self.source)
        (self.media / "link").unlink()
        (self.media / ".gitattributes").write_text("* filter=dummy")
        with self.assertRaises(BackupError):
            self.store.save(self.source)
        self.assertEqual(self.store.history()[0][0], oid)
        self.assertEqual(list(self.store.root.iterdir()), [self.store.git])

    def test_change_during_copy_aborts(self):
        copy = shutil.copyfile

        def mutating_copy(src, dest):
            copy(src, dest)
            (self.media / "new").write_bytes(b"added")
        with patch("ankisync.snapshot.shutil.copyfile", side_effect=mutating_copy):
            with self.assertRaises(BackupError):
                self.store.save(self.source)
        self.assertEqual(self.store.history(), [])

    def test_invalid_sqlite_or_missing_media(self):
        invalid = self.root / "invalid.anki2"
        invalid.write_bytes(b"bad database")
        with self.assertRaises(BackupError):
            self.store.save(replace(self.source, database=invalid))
        with self.assertRaises(BackupError):
            self.store.save(replace(self.source, media=self.root/"absent"))
        self.assertEqual(self.store.history(), [])

    def test_git_roundtrip_no_data_loss_and_no_overwrite(self):
        self.init_remote()
        first, m, _ = self.store.save(self.source)
        self.store._send(str(self.remote), first)
        self.store._send(str(self.remote), first)
        reader = Repository(self.root / "second")
        snapshot = reader._receive(str(self.remote), self.root)
        self.assertEqual(verify(snapshot), m)
        self.assertFalse(reader.git.exists())
        (self.media / "new.mp3").write_bytes(b"audio")
        oid, updated, _ = self.store.save(self.source)
        self.store._send(str(self.remote), oid)
        self.assertEqual(verify(reader._receive(str(self.remote), self.root)), updated)
        self.assertEqual(verify(snapshot), m)
        self.assertEqual(_git(self.remote, "rev-parse", "main"), oid)

    def test_each_computer_pushes_to_its_own_branch(self):
        self.init_remote()
        url = str(self.remote)
        oid = self.store.save(self.source)[0]
        self.store._send(url, oid)
        saved = {}
        with patch("ankisync.repository.platform.node", return_value="Läptop #2.local"):
            for number in (2, 3):  # Two computers with the same name.
                (self.media / "other.txt").write_bytes(b"computer %d" % number)
                saved[number] = Repository(self.root / f"computer {number}")
                saved[number]._send(url, saved[number].save(self.source)[0])
        self.assertEqual(saved[2]._backups(url), ["computers/L-ptop-2", "computers/L-ptop-2-2", "main"])
        self.assertEqual(_git(self.remote, "rev-parse", "main"), oid)
        # Later backups continue on the same branches.
        (self.media / "other.txt").write_bytes(b"later")
        self.store._send(url, self.store.save(self.source)[0])
        newer = saved[2].save(self.source)[0]
        saved[2]._send(url, newer)
        self.assertEqual(_git(self.remote, "rev-parse", "computers/L-ptop-2"), newer)
        self.assertEqual(len(self.store._backups(url)), 3)
        copy = self.store._receive(url, self.root, "computers/L-ptop-2-2")
        self.assertEqual((copy / self.profile_path / MEDIA / "other.txt").read_bytes(), b"computer 3")
        with self.assertRaises(BackupError):
            saved[2].save(replace(self.source, profile="Other profile"))

    def test_git_finishes_an_upload_after_anki_has_closed(self):
        self.init_remote()
        with patch("ankisync.repository.ssh_url", lambda _: str(self.remote)):
            self.assertFalse(self.store.uploaded())
            self.store._init()
            self.assertFalse(self.store.push_after_exit("a/b"))
            first = self.store.save(self.source)[0]
            self.assertFalse(self.store.push_after_exit("a/b"))  # Nothing was uploaded and checked before.
            self.store._send(str(self.remote), first)
            self.assertTrue(self.store.uploaded())
            (self.media / "new").write_bytes(b"new")
            latest = self.store.save(self.source)[0]
            self.assertFalse(self.store.uploaded())
            self.assertTrue(self.store.push_after_exit("a/b"))
            for _ in range(100):
                if self.store.uploaded():
                    break
                time.sleep(0.05)
        self.assertTrue(self.store.uploaded())
        self.assertEqual(_git(self.remote, "rev-parse", "main"), latest)
        with patch("ankisync.repository.ssh_url", lambda _: "elsewhere"):
            self.assertFalse(self.store.push_after_exit("a/other"))

    def test_old_backups_are_packed(self):
        for number in range(3):
            (self.media / "new").write_bytes(b"%d" % number)
            self.store.save(self.source)
        rows = self.store.history()
        self.store.tidy()
        self.assertFalse(list(self.store.git.glob("objects/pack/*.pack")))
        with patch("ankisync.repository.TIDY_AT", 0):
            self.store.tidy()
        self.assertEqual(len(list(self.store.git.glob("objects/pack/*.pack"))), 1)
        self.assertEqual(self.store.history(), rows)

    def test_repositories_with_other_contents_are_refused(self):
        self.init_remote()
        oid = self.store.save(self.source)[0]
        tree = _git(self.remote, "hash-object", "-t", "tree", "-w", "--stdin")
        other = _git(self.remote, "commit-tree", tree, "-m", "A project")
        for branch, message in (("main", "other files"), ("master", "empty private repository")):
            _git(self.remote, "update-ref", "refs/heads/" + branch, other)
            with self.assertRaisesRegex(BackupError, message):
                self.store._send(str(self.remote), oid)
            _git(self.remote, "update-ref", "-d", "refs/heads/" + branch)

    def test_legacy_history_uses_english_without_rewriting_commits(self):
        oid, _, _ = self.store.save(self.source)
        self.assertEqual(self.store.history()[0][2], "1 card · 1 review · 2 media files · 1 add-on")
        old_title = "1,025 cards · 0 reviews · 1 file · 2 extensions"
        tree = _git(self.store.git, "rev-parse", oid + "^{tree}")
        legacy = _git(self.store.git, "commit-tree", tree, "-p", oid, "-m", old_title)
        _git(self.store.git, "update-ref", "refs/heads/main", legacy, oid)
        entry = self.store.history()[0]
        self.assertEqual(entry[0], legacy)
        self.assertEqual(entry[2], "1,025 cards · 0 reviews · 1 media file · 2 add-ons")
        self.assertEqual(_git(self.store.git, "log", "-1", "--format=%s"), old_title)

    def test_checker_english_help_and_error(self):
        checker = build_checker(self.root / "checker.pyz")
        cmd = [sys.executable, "-I", str(checker)]
        help_text = subprocess.check_output(cmd + ["--help"], text=True)
        self.assertIn("Verify an AnkiSync backup", help_text)
        version = subprocess.check_output(cmd + ["--version"], text=True)
        self.assertEqual(version.strip(), f"AnkiSync {VERSION}")
        error = subprocess.run(cmd + [str(self.root / "missing")], capture_output=True, text=True)
        self.assertEqual(error.returncode, 1)
        self.assertIn("Invalid or incomplete backup", error.stderr)

    def test_tamper_detection(self):
        oid = self.store.save(self.source)[0]
        out = self.store.export(oid, self.root)
        for name in [self.profile_path / DB_NAME, self.profile_path / MEDIA / "_anki_base.css", Path(ADDONS)]:
            path = out / name
            contents = path.read_bytes()
            path.write_bytes(contents + b"x")
            with self.assertRaises(BackupError):
                verify(out)
            path.write_bytes(contents)
        (out / self.profile_path / MEDIA / "extra").write_bytes(b"x")
        with self.assertRaises(BackupError):
            verify(out)

    def test_empty_media_checkout_and_independent_development_copy(self):
        shutil.rmtree(self.media)
        self.media.mkdir()
        oid, m, _ = self.store.save(self.source)
        checkout = self.store.export(oid, self.root)
        (checkout / self.profile_path / MEDIA).rmdir()
        self.assertEqual(verify(checkout), m)
        dev = self.root / "dev"
        dev_copy(checkout, dev, m)
        self.assertTrue((dev / MEDIA).is_dir())
        (dev / DB_NAME).write_bytes(b"changed")
        self.assertEqual(verify(checkout), m)
        with self.assertRaises(FileExistsError):
            dev_copy(checkout, dev, m)
        with self.assertRaises(BackupError):
            dev_copy(checkout, checkout / "unsafe", m)
        self.assertEqual((dev / DB_NAME).read_bytes(), b"changed")

    def test_reject_malformed_url_paths_and_archives(self):
        for address in ("alice/anki-data", "https://github.com/alice/anki-data",
                        "git@github.com:alice/anki-data.git"):
            self.assertEqual(github_repo(address), "alice/anki-data")
        for address in ("https://token@github.com/a/b","--help/o","file:///a", "a/b/c",
                        "a/..","a/b;rm", "a/b\nmalicious", "git@bad-host.com:a/b"):
            with self.assertRaises(BackupError):
                github_repo(address)
        for name in ("../a", "CON", ".Git", ".", "a/b", "a\\b"):
            with self.assertRaises(BackupError):
                profile_folder(name)
        with zipfile.ZipFile(io.BytesIO(), "w") as archive:
            archive.writestr(self.profile_path.as_posix() + "/collection.media/../../bad", "bad")
            with self.assertRaises(BackupError):
                list(_safe_members(archive, self.profile_path))

    def test_private_guard_blocks_public_and_unknown(self):
        with patch("ankisync.repository.urllib.request.urlopen") as get:
            with self.assertRaises(BackupError):
                _check_private("alice/private")
            get.side_effect = OSError("offline")
            with self.assertRaises(BackupError):
                _check_private("alice/private")
            get.side_effect = urllib.error.HTTPError("https://github.com",404,"missing",{},None)
            _check_private("alice/private")

    def test_packaged_inclusion_and_version(self):
        archive = build_package(self.root / "result.ankiaddon")
        with zipfile.ZipFile(archive) as z:
            self.assertEqual(set(z.namelist()), set(FILES))
            self.assertEqual(json.loads(z.read(MANIFEST))["package"], "ankisync")
            self.assertEqual(json.loads(z.read(MANIFEST))["human_version"], VERSION)
            self.assertIsNone(z.testzip())

    def test_standalone_checker_with_normal_git_clone(self):
        self.init_remote()
        oid, info, _ = self.store.save(self.source)
        self.store._send(str(self.remote), oid)
        checkout = self.root / "checkout"
        subprocess.run(["git", "clone", "-q", "--branch", "main", str(self.remote),
                        str(checkout)], check=True)
        checker = build_checker(self.root / "checker.pyz")
        dev = self.root / "dev-data"
        cmd = [sys.executable, "-I", str(checker), str(checkout), "--copy-to", str(dev)]
        result = subprocess.run(cmd, cwd=self.root, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(digest(dev / DB_NAME), info["database_sha256"])
        self.assertEqual((dev / MEDIA / "Image λ.png").read_bytes(), b"bin\r\n\x00data")
        self.assertNotEqual(subprocess.run(cmd, cwd=self.root, capture_output=True).returncode, 0)
