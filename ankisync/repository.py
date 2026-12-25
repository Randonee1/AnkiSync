"""Private, per-profile Git history. Never check out over an Anki profile."""

from __future__ import annotations

import json
import os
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

from .snapshot import (ADDONS, DB_NAME, MANIFEST, MEDIA, BackupError, Source,
                       build, component, profile_folder, verify)

MAIN = "refs/heads/main"
REMOTE = "refs/ankisync/download"
WRITE_LOCK = threading.Lock()
GITHUB = re.compile(r"(?:(?:https://|git@)github\.com[/:])?([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)")


def github_repo(text: str) -> str:
    """Accept a GitHub link, SSH URL or owner/repo. Use SSH, never persist secrets."""
    value = text.strip().rstrip("/").removesuffix(".git")
    match = GITHUB.fullmatch(value)
    if not match or match[2] in (".", "..") or match[1].startswith("-"):
        raise BackupError("请填写 GitHub 仓库地址，例如 owner/anki-data。")
    return match[1] + "/" + match[2]


def _check_private(repo: str):
    """An unauthenticated lookup of a private repository should return 404."""
    url = "https://api.github.com/repos/" + github_repo(repo)
    try:
        try:
            import certifi
            context = ssl.create_default_context(cafile=certifi.where())
        except (ImportError, OSError):
            context = ssl.create_default_context()
        req = urllib.request.Request(url, headers={"User-Agent": "AnkiSync"})
        with urllib.request.urlopen(req, timeout=12, context=context):
            raise BackupError("此仓库可公开访问。为保护学习数据，已阻止推送。请使用私有仓库。")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return
        raise BackupError(f"无法检查仓库可见性（HTTP {exc.code}）。请稍后重试。") from exc
    except OSError as exc:
        raise BackupError(f"无法连接 GitHub 检查仓库可见性，已停止上传。{exc}") from exc


def _git(directory: Path, *args: str, work: Path = None, timeout=120) -> str:
    # Finder-launched applications may not have Homebrew on PATH.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if os.name != "nt":
        env["PATH"] = env.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    git = shutil.which("git", path=env.get("PATH"))
    if not git:
        raise BackupError("未找到 Git。请先安装 Git，再重新打开 Anki。")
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
    try:
        result = subprocess.run(cmd + list(args), cwd=str(work or directory.parent),
                                stdin=subprocess.DEVNULL, capture_output=True, env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise BackupError("Git 操作超时，请检查网络后重试。") from exc
    if result.returncode:
        msg = result.stderr.decode("utf-8", "replace").strip()
        if "Permission denied" in msg or "Host key verification failed" in msg:
            raise BackupError("SSH 验证失败。请在终端确认 ssh -T git@github.com 可正常登录。")
        if "non-fast-forward" in msg or "fetch first" in msg or "rejected" in msg:
            raise BackupError("远程有其他版本，已停止推送。请先下载远程副本进行核对。")
        raise BackupError("Git 操作失败：" + (msg[-560:] or args[0]))
    return result.stdout.decode("utf-8", "replace").strip()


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
            raise BackupError("备份含有预期之外的文件，已停止导出。")
        parts = [component(p) for p in name.split("/")]
        key = "/".join(parts).casefold()
        if key in seen:
            raise BackupError("备份中存在重复路径。")
        seen.add(key)
        yield entry, Path(*parts)


def _export(directory: Path, commit: str, parent: Path) -> Path:
    if not re.fullmatch(r"[a-f0-9]{40,64}", commit):
        raise BackupError("请选择有效的备份版本。")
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
            result.append((oid, datetime.fromtimestamp(int(timestamp)), title))
        return result

    def save(self, source: Source):
        if not WRITE_LOCK.acquire(blocking=False):
            raise BackupError("已有备份任务在运行。")
        try:
            self._init()
            with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                stage = Path(tmp) / "data"
                stage.mkdir()
                manifest = build(source, stage)
                parent = _head(self.git)
                if parent:
                    old = _read(self.git, parent)
                    if old["profile"] != manifest["profile"]:
                        raise BackupError("此备份目录属于另一个账户。")
                    if dict(old, created_at=None) == dict(manifest, created_at=None):
                        return parent, old, False
                _git(self.git, "add", "--force", "--all", "--", ".", work=stage)
                tree = _git(self.git, "write-tree", work=stage)
                n = manifest["statistics"]
                summary = ("{cards:,} 张卡片 · {reviews:,} 次复习 · {media_files:,} 个媒体"
                           " · {addons:,} 个插件").format(**n)
                ancestry = ["-p", parent] if parent else []
                oid = _git(self.git, "commit-tree", tree, *ancestry, "-m", summary)
                # Compare-and-swap also guards against another Anki process.
                _git(self.git, "update-ref", MAIN, oid, parent)
                return oid, manifest, True
        except sqlite3.DatabaseError as exc:
            raise BackupError(f"无法建立 SQLite 快照，请检查数据库或稍后重试。{exc}") from exc
        finally:
            WRITE_LOCK.release()

    def export(self, commit: str, destination: Path) -> Path:
        return _export(self.git, commit, destination)

    def push(self, name: str, commit: str):
        repo = github_repo(name)
        _check_private(repo)
        self._send("git@github.com:" + repo + ".git", commit)

    def _send(self, url: str, commit: str):
        if not commit or commit != _head(self.git):
            raise BackupError("本地版本有变化，请重新备份。")
        refs = _git(self.git, "ls-remote", "--heads", "--", url)
        remote = {line.split()[1]: line.split()[0] for line in refs.splitlines()}
        if remote and MAIN not in remote:
            raise BackupError("请使用空的私有仓库，或已有 AnkiSync 备份的 main 分支。")
        if remote.get(MAIN) == commit:
            return
        if remote and remote[MAIN] not in _git(self.git, "rev-list", commit).splitlines():
            raise BackupError("远程 main 分支存在独立修改，已停止推送。请先下载副本核对。")
        # A normal, non-forced push still protects against races after ls-remote.
        _git(self.git, "push", "--", url, commit + ":" + MAIN, timeout=300)

    def download(self, name: str, destination: Path) -> Path:
        return self._receive("git@github.com:" + github_repo(name) + ".git", destination)

    def _receive(self, url: str, destination: Path) -> Path:
        # Use a disposable repository. An untrusted remote cannot change local history.
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            bare = Path(tmp) / "download.git"
            _git(bare, "init", "--bare", "--quiet", str(bare))
            _git(bare, "fetch", "--no-tags", "--depth=1", "--", url,
                 MAIN + ":" + REMOTE, timeout=300)
            return _export(bare, _git(bare, "rev-parse", REMOTE), destination)
