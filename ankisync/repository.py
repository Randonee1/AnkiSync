"""Private, per-profile Git history. Never check out over an Anki profile."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

from .snapshot import (ADDONS, DB_NAME, MANIFEST, MEDIA, SCHEMA, BackupError, Source,
                       build, component, digest, inspect_database, profile_folder, verify)

MAIN = "refs/heads/main"
COMPUTERS = "refs/heads/computers/"
ADDON_BRANCH = "refs/heads/addons"
REMOTE = "refs/ankisync/download"
UPLOADED = "refs/ankisync/uploaded"  # The last commit that reached GitHub.
TIDY_AT = 50 * 1024  # Loose objects in KiB. Each backup adds a full copy until Git packs them.
WRITE_LOCK = threading.Lock()
SAVED = {True: "Backed up locally.", False: "The local backup is already up to date."}
GITHUB = re.compile(r"(?:(?:https://|git@)github\.com[/:])?([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)")


def describe(cards: int, reviews: int, files: int, addons: int) -> str:
    counts = ((cards, "card"), (reviews, "review"), (files, "media file"), (addons, "add-on"))
    return " · ".join(f"{count:,} {name}{'' if count == 1 else 's'}" for count, name in counts)


def github_repo(text: str) -> str:
    """Accept a GitHub link, SSH URL or owner/repo. Use SSH, never persist secrets."""
    value = text.strip().rstrip("/").removesuffix(".git")
    match = GITHUB.fullmatch(value)
    if not match or match[2] in (".", "..") or match[1].startswith("-"):
        raise BackupError("Enter a GitHub repository such as owner/anki-data.")
    return match[1] + "/" + match[2]


def _https():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except (ImportError, OSError):
        return ssl.create_default_context()


def _check_private(repo: str):
    """An unauthenticated lookup of a private repository should return 404."""
    url = "https://api.github.com/repos/" + github_repo(repo)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "AnkiSync"})
        with urllib.request.urlopen(req, timeout=12, context=_https()):
            raise BackupError("This repository is public. Choose a private repository to protect your collection.")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return
        raise BackupError(f"Could not check repository visibility (HTTP {exc.code}). Try again later.") from exc
    except OSError as exc:
        raise BackupError(f"Could not check repository visibility on GitHub. {exc}") from exc


def ssh_url(repo: str) -> str:
    return "git@github.com:" + github_repo(repo) + ".git"


def computer_name() -> str:
    """This computer's name, limited to characters that are safe in a branch name."""
    name = platform.node().partition(".")[0]
    return re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")[:40] or "computer"


def _command(directory: Path, args, work: Path = None):
    """A Git command line that ignores personal settings, and its environment."""
    # Finder-launched applications may not have Homebrew on PATH.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if os.name != "nt":
        env["PATH"] = env.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    git = shutil.which("git", path=env.get("PATH"))
    if not git:
        raise BackupError("Git was not found. Install Git and restart Anki.")
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="AnkiSync",
               GIT_AUTHOR_EMAIL="ankisync@localhost", GIT_COMMITTER_NAME="AnkiSync",
               GIT_COMMITTER_EMAIL="ankisync@localhost", LC_ALL="C",
               GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=12")
    cmd = [git, "-c", "core.hooksPath=" + os.devnull, "-c", "core.autocrlf=false",
           "-c", "core.attributesFile=" + os.devnull, "-c", "core.precomposeUnicode=true",
           "-c", "commit.gpgSign=false"]
    if args[0] != "init":
        cmd.append("--git-dir=" + str(directory))
    if work:
        cmd.append("--work-tree=" + str(work))
        env["GIT_INDEX_FILE"] = str(work.parent / "index")
    return cmd + list(args), env


def _git(directory: Path, *args: str, work: Path = None, timeout=120, output=None, data: bytes = None) -> str:
    cmd, env = _command(directory, args, work)
    try:
        source = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
        result = subprocess.run(cmd, cwd=str(work or directory.parent),
                                **source, stdout=output or subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise BackupError("Git timed out. Check your connection and try again.") from exc
    if result.returncode:
        msg = result.stderr.decode("utf-8", "replace").strip()
        if "Permission denied" in msg or "Host key verification failed" in msg:
            raise BackupError("SSH authentication failed. Test your connection with ssh -T git@github.com.")
        if "non-fast-forward" in msg or "fetch first" in msg or "rejected" in msg:
            raise BackupError("The remote has changed. Download a copy before pushing again.")
        raise BackupError("Git failed. " + (msg[-560:] or args[0]))
    return "" if output else result.stdout.decode("utf-8", "replace").strip()


def _heads(directory: Path, url: str) -> dict:
    """Branches on the remote and their latest commits."""
    refs = _git(directory, "ls-remote", "--heads", "--", url)
    return {line.split()[1]: line.split()[0] for line in refs.splitlines()}


def _head(directory: Path) -> str:
    return _git(directory, "for-each-ref", "--format=%(objectname)", MAIN)


def _read(directory: Path, commit: str) -> dict:
    return json.loads(_git(directory, "show", commit + ":" + MANIFEST))


def _safe_members(archive, profile):
    prefix = profile.as_posix() + "/"
    exact = {ADDONS, MANIFEST, prefix + DB_NAME}
    seen = set()
    for entry in archive.infolist():
        if entry.is_dir():
            continue
        name = entry.filename
        if (name not in exact and not name.startswith(prefix + MEDIA + "/")) or (
                (entry.external_attr >> 16) & 0o170000) == 0o120000:
            raise BackupError("This backup contains unexpected files. Export stopped.")
        parts = [component(p) for p in name.split("/")]
        key = "/".join(parts).casefold()
        if key in seen:
            raise BackupError("This backup contains duplicate paths.")
        seen.add(key)
        yield entry, Path(*parts)


def _export(directory: Path, commit: str, parent: Path) -> Path:
    if not re.fullmatch(r"[a-f0-9]{40,64}", commit):
        raise BackupError("Choose a valid backup.")
    with tempfile.TemporaryDirectory(dir=directory.parent) as temp:
        archive = Path(temp) / "snapshot.zip"
        _git(directory, "archive", "--format=zip", "-0", "--output=" + str(archive), commit)
        with zipfile.ZipFile(archive) as z:
            manifest = json.loads(z.read(MANIFEST))
            profile = profile_folder(manifest["profile"])
            new = Path(tempfile.mkdtemp(prefix="AnkiSync-" + commit[:8] + "-", dir=parent))
            try:
                (new / profile / MEDIA).mkdir(parents=True)
                for entry, rel in _safe_members(z, profile):
                    target = new / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(entry) as src, target.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
                verify(new)
                return new
            except BaseException:
                shutil.rmtree(new, ignore_errors=True)
                raise


class Repository:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.git = self.root / "history.git"

    def _init(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not (self.git / "HEAD").is_file():
            _git(self.git, "init", "--bare", "--quiet", str(self.git))
            _git(self.git, "symbolic-ref", "HEAD", MAIN)

    def history(self, limit=100) -> list:
        if not (self.git / "HEAD").is_file() or not _head(self.git):
            return []
        lines = _git(self.git, "log", f"-{limit}", "--format=%H%x09%ct%x09%s", MAIN)
        result = []
        for line in lines.splitlines():
            oid, timestamp, title = line.split("\t", 2)
            # Render the four counters from v0.1.0 in English without rewriting history.
            counters = re.findall(r"(?:^| · )([0-9]+(?:,[0-9]{3})*) ", title)
            if len(counters) == 4:
                title = describe(*(int(count.replace(",", "")) for count in counters))
            result.append((oid, datetime.fromtimestamp(int(timestamp)), title))
        return result

    def save(self, source: Source, *, collection=None):
        if not WRITE_LOCK.acquire(blocking=False):
            raise BackupError("A backup is already in progress.")
        try:
            self._init()
            with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                stage = Path(tmp) / "data"
                stage.mkdir()
                manifest = build(source, stage, collection=collection)
                parent = _head(self.git)
                if parent:
                    old = _read(self.git, parent)
                    if old["profile"] != manifest["profile"]:
                        raise BackupError("This backup folder belongs to another profile.")
                    if dict(old, created_at=None) == dict(manifest, created_at=None):
                        return parent, old, False
                _git(self.git, "add", "--force", "--all", "--", ".", work=stage)
                tree = _git(self.git, "write-tree", work=stage)
                n = manifest["statistics"]
                summary = describe(n["cards"], n["reviews"], n["media_files"], n["addons"])
                ancestry = ["-p", parent] if parent else []
                oid = _git(self.git, "commit-tree", tree, *ancestry, "-m", summary)
                # Compare-and-swap also guards against another Anki process.
                _git(self.git, "update-ref", MAIN, oid, parent)
                return oid, manifest, True
        except sqlite3.DatabaseError as exc:
            raise BackupError(f"Could not back up the collection. {exc}") from exc
        finally:
            WRITE_LOCK.release()

    def export(self, commit: str, destination: Path) -> Path:
        return _export(self.git, commit, destination)

    def extract_database(self, commit: str, profile: str, destination: Path) -> None:
        """Stream just the selected database into private comparison storage."""
        if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", commit):
            raise BackupError("Choose a valid backup.")
        manifest = _read(self.git, commit)
        if manifest.get("schema_version") != SCHEMA or manifest.get("profile") != component(profile):
            raise BackupError("Choose an AnkiSync backup of this profile.")
        path = (profile_folder(profile) / DB_NAME).as_posix()
        with destination.open("xb") as output:
            _git(self.git, "cat-file", "blob", f"{commit}:{path}", output=output)
        if digest(destination) != manifest.get("database_sha256"):
            raise BackupError("The collection failed verification.")
        inspect_database(destination)

    def remote(self) -> str:
        """The private GitHub repository chosen for this profile on this computer."""
        try:
            return github_repo((self.root / "remote").read_text(encoding="utf-8"))
        except (FileNotFoundError, BackupError):
            return ""

    def remember(self, name: str) -> str:
        name = github_repo(name)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.root / "remote").write_text(name + "\n", encoding="utf-8")
        return name

    def connect(self, name: str) -> str:
        """Choose the push destination without a window. Refuse public repositories."""
        _check_private(github_repo(name))
        return self.remember(name)

    def push(self, name: str, commit: str):
        repo = github_repo(name)
        _check_private(repo)
        self._send(ssh_url(repo), commit)

    def _send(self, url: str, commit: str):
        if not commit or commit != _head(self.git):
            raise BackupError("The local version changed. Create another backup before pushing.")
        remote = _heads(self.git, url)
        branch = self._branch(url, remote, commit)
        # Git remembers the destination, so push_after_exit can use it without further questions.
        if self._destination() != url:
            _git(self.git, "update-ref", "-d", UPLOADED)
        _git(self.git, "config", "remote.private.url", url)
        _git(self.git, "config", "remote.private.fetch", f"+{branch}:{UPLOADED}")
        _git(self.git, "config", "remote.private.push", f"{MAIN}:{branch}")
        if remote.get(branch) == commit:
            _git(self.git, "update-ref", UPLOADED, commit)
        else:
            # A normal, non-forced push still protects against races after ls-remote.
            _git(self.git, "push", "private", commit + ":" + branch, timeout=300)

    def _destination(self) -> str:
        return _git(self.git, "config", "--default", "", "--get", "remote.private.url")

    def push_after_exit(self, name: str) -> bool:
        """Let Git upload on its own while Anki closes. Only repeats an earlier upload's destination."""
        if self._destination() != ssh_url(name) or not self._commit_at(UPLOADED) or self.uploaded():
            return False
        cmd, env = _command(self.git, ["push", "--quiet", "private"])
        own = {"start_new_session": True} if os.name == "posix" else {
            "creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
        subprocess.Popen(cmd, cwd=str(self.root), env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **own)
        return True

    def _commit_at(self, ref: str) -> str:
        return _git(self.git, "for-each-ref", "--format=%(objectname)", ref)

    def uploaded(self) -> bool:
        """Whether the latest local backup is known to be on GitHub."""
        head = _head(self.git) if (self.git / "HEAD").is_file() else ""
        return bool(head) and self._commit_at(UPLOADED) == head

    def tidy(self) -> None:
        """Pack old backups now and then. Similar collections then take very little space."""
        counts = dict(line.split(": ") for line in _git(self.git, "count-objects", "-v").splitlines())
        if int(counts["size"]) > TIDY_AT:
            _git(self.git, "-c", "pack.windowMemory=256m", "-c", "pack.threads=2", "gc", "--quiet", timeout=1800)

    # Automatic backups

    @property
    def automatic(self) -> bool:
        """Whether to back up after every sync with AnkiWeb."""
        return (self.root / "automatic").is_file()

    @automatic.setter
    def automatic(self, on: bool) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if on:
            (self.root / "automatic").touch()
        else:
            for name in ("automatic", "problem"):
                (self.root / name).unlink(missing_ok=True)

    @property
    def problem(self) -> str:
        """Why the last automatic backup failed, or nothing."""
        try:
            return (self.root / "problem").read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    @problem.setter
    def problem(self, text: str) -> None:
        if text:
            (self.root / "problem").write_text(text, encoding="utf-8")
        else:
            (self.root / "problem").unlink(missing_ok=True)

    def _branch(self, url: str, remote: dict, commit: str) -> str:
        """Each computer keeps its own backup branch, so several can share one repository."""
        backups = [ref for ref in remote if ref == MAIN or ref.startswith(COMPUTERS)]
        known = set(_git(self.git, "rev-list", commit).splitlines())
        for ref in backups:
            if remote[ref] in known:
                return ref
        if not remote:
            return MAIN
        if MAIN in remote and not self._is_backup(url):
            raise BackupError("This repository contains other files. Choose a private repository just for AnkiSync.")
        if not backups and ADDON_BRANCH not in remote:
            raise BackupError("Choose an empty private repository or one with AnkiSync backups.")
        name = branch = COMPUTERS + computer_name()
        number = 2
        while branch in remote:
            branch = f"{name}-{number}"
            number += 1
        return branch

    def _is_backup(self, url: str) -> bool:
        """Look at the file names on the remote main branch without downloading its files."""
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            bare = Path(tmp) / "main.git"
            _git(bare, "init", "--bare", "--quiet", str(bare))
            _git(bare, "fetch", "--no-tags", "--depth=1", "--filter=blob:none", "--", url,
                 MAIN + ":" + REMOTE, timeout=300)
            names = _git(bare, "ls-tree", "--name-only", REMOTE).splitlines()
            return {MANIFEST, "profiles"} <= set(names)

    def backups(self, name: str) -> list:
        """Backups on GitHub, one branch per computer."""
        self._init()
        return self._backups(ssh_url(name))

    def _backups(self, url: str) -> list:
        return [ref.partition("refs/heads/")[2] for ref in sorted(_heads(self.git, url))
                if ref == MAIN or ref.startswith(COMPUTERS)]

    def download(self, name: str, destination: Path, branch="main") -> Path:
        return self._receive(ssh_url(name), destination, branch)

    def _receive(self, url: str, destination: Path, branch="main") -> Path:
        # Use a disposable repository. An untrusted remote cannot change local history.
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            bare = Path(tmp) / "download.git"
            _git(bare, "init", "--bare", "--quiet", str(bare))
            _git(bare, "fetch", "--no-tags", "--depth=1", "--", url,
                 "refs/heads/" + branch + ":" + REMOTE, timeout=300)
            return _export(bare, _git(bare, "rev-parse", REMOTE), destination)
