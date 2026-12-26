"""Keep add-ons the same on every computer through the private repository.

AnkiWeb does not sync add-ons. They live on their own branch, next to the backups:

  addons.json          source, version and state of each add-on
  files/<id>/          the add-on itself, ready to install
  originals/<id>/      the unmodified AnkiWeb version of an add-on changed by the user
  settings/<id>.json   changed settings, without keys, passwords or local paths
  user_files/<id>/     data that the add-on keeps when it is updated

A local commit records what this computer and the repository last agreed on. Comparing
both sides with it shows who changed what, so changes from both can be combined.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from .repository import ADDON_BRANCH, MAIN, _check_private, _git, _heads, _https, computer_name, ssh_url
from .snapshot import BLOCKED, IGNORED, BackupError, _json, component

REMOTE = "refs/ankisync/remote"
BASE = "refs/ankisync/base"
INDEX = "addons.json"
FOLDERS = ("files", "originals", "user_files")
USER = "user_files/"
LIMIT = 50 * 1024 * 1024  # GitHub refuses files over 100 MB.
SKIP = IGNORED | BLOCKED | {"__pycache__", "__macosx"}
VERSION_INFO = ("name", "mod", "min_point_version", "max_point_version", "branch_index",
                "conflicts", "human_version", "homepage")
ANKIWEB = "https://ankiweb.net/shared/"
SECRET = re.compile(r"(?i)api_?key|access_?key|private_?key|token|secret|passw|passphrase|credential|cookie")
LOCAL_PATH = re.compile(r"[~/\\]|[A-Za-z]:[\\/]|file:")


@dataclass
class Addon:
    id: str
    info: dict = field(default_factory=dict)  # The part of Anki's meta.json that describes this version.
    source: str = ""
    files: dict = field(default_factory=dict)  # Path and Git object of each file.
    original: dict = field(default_factory=dict)
    user: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)  # Name and value as JSON text.
    enabled: bool = True
    updates: bool = True  # Whether Anki offers updates from AnkiWeb.
    private: frozenset = frozenset()  # Settings that stay on this computer.
    linked: bool = False  # A link or Git checkout, managed by its own repository.

    @property
    def name(self) -> str:
        return self.info.get("name") or self.id

    @property
    def on_ankiweb(self) -> bool:
        return self.id.isdigit()

    def parts(self) -> dict:
        """Everything that can change on its own."""
        return {("files", ""): self.files, ("enabled", ""): self.enabled, ("updates", ""): self.updates,
                **{("setting", key): value for key, value in self.settings.items()},
                **{("user", path): oid for path, oid in self.user.items()}}


@dataclass
class Change:
    """One add-on on this computer, in the repository, and after syncing."""
    id: str
    base: Addon | None
    here: Addon | None
    there: Addon | None
    result: Addon | None
    clash: str = ""    # Parts changed on both sides. The user has to choose.
    skipped: str = ""  # Why this add-on is left alone.
    lost: bool = False  # The repository's version was chosen over changes made here.

    @property
    def name(self) -> str:
        return (self.here or self.there or self.base).name

    @property
    def settled(self) -> bool:
        return not (self.clash or self.skipped)

    @property
    def download(self) -> str:
        return difference(self.here, self.result) if self.settled else ""

    @property
    def needs_restart(self) -> bool:
        """Anki reads the update setting when needed, and everything else only when it starts."""
        if self.here and self.result and self.settled:
            return bool(difference(replace(self.here, updates=self.result.updates), self.result))
        return bool(self.download)

    @property
    def upload(self) -> str:
        return difference(self.there, self.result) if self.settled else ""


def difference(old: Addon | None, new: Addon | None) -> str:
    """Describe in words how one version differs from another. Empty if it does not."""
    if old is None and new is None:
        return ""
    if new is None:
        return "removed"
    version = new.info.get("human_version") or ""
    if old is None:
        notes = ["new", version, "modified from AnkiWeb" if new.original else "", "" if new.enabled else "turned off"]
        return ", ".join(filter(None, notes))
    before, after = old.parts(), new.parts()
    changed = {key for key in before.keys() | after.keys()
               if before.get(key) != after.get(key) and not (key[0] == "setting" and key[1] in old.private)}
    notes = []
    if ("files", "") in changed:
        notes.append(("files " + version).strip())
        if new.original and not old.original:
            notes.append("modified from AnkiWeb")
    if ("enabled", "") in changed:
        notes.append("turned on" if new.enabled else "turned off")
    if ("updates", "") in changed:
        notes.append("AnkiWeb updates on" if new.updates else "AnkiWeb updates off")
    for kind, title in (("setting", "settings"), ("user", "user files")):
        names = sorted(name.rpartition("/")[2] for part, name in changed if part == kind)
        if names:
            notes.append(f"{title} ({', '.join(names[:4])}{'…' if len(names) > 4 else ''})")
    return ", ".join(notes)


def merge(base: Addon | None, here: Addon | None, there: Addon | None, prefer=""):
    """Combine changes from both sides. Returns the result and the parts changed on both."""
    if here is None or there is None:
        left = here or there
        if left is None:
            return None, ""
        if base and not difference(left, base) or prefer and left is not (here if prefer == "here" else there):
            return None, ""  # Removed on the other side.
        clash = "removed on one side, changed on the other" if base and not prefer else ""
        return replace(left, private=frozenset(), linked=False), clash
    parts = [addon.parts() if addon else {} for addon in (base, here, there)]
    merged, clashes = {}, set()
    for key in parts[0].keys() | parts[1].keys() | parts[2].keys():
        old, ours, theirs = (side.get(key) for side in parts)
        if key[0] == "setting" and key[1] in here.private:
            value = theirs
        elif ours == theirs or theirs == old:
            value = ours
        elif ours == old:
            value = theirs
        elif key[0] == "updates":
            value = False  # Protects a modified add-on from being overwritten.
        elif key[0] == "files" and ours == there.original:
            value = theirs  # This computer still has the version that was modified elsewhere.
        else:
            clashes.add(key)
            value = theirs if prefer == "there" else ours
        if value is not None:
            merged[key] = value
    # The description of a version belongs to its files.
    lead = here if merged["files", ""] != there.files else there
    result = replace(lead, files=merged["files", ""], enabled=merged["enabled", ""], updates=merged["updates", ""],
                     settings={key: value for (kind, key), value in merged.items() if kind == "setting"},
                     user={key: value for (kind, key), value in merged.items() if kind == "user"},
                     private=frozenset(), linked=False)
    if not clashes or prefer:
        return result, ""
    kinds = {"files": "files", "enabled": "turned on or off", "setting": "settings", "user": "user files"}
    names = sorted(name.rpartition("/")[2] for _, name in clashes if name)
    text = " and ".join(kinds[kind] for kind in kinds if any(part == kind for part, _ in clashes))
    return result, text + (f" ({', '.join(names[:6])}{'…' if len(names) > 6 else ''})" if names else "")


def newer(here: Addon | None, there: Addon | None) -> str:
    """Which side has the later version, if the version information tells."""
    def version(addon):
        numbers = re.findall(r"\d+", str(addon.info.get("human_version") or ""))
        return addon.info.get("mod") or 0, [int(number) for number in numbers]

    if not here or not there or here.files == there.files or version(here) == version(there):
        return ""
    return "here" if version(here) > version(there) else "there"


def _stays_here(name: str, value) -> bool:
    """Whether a setting is a secret or only makes sense on this computer."""
    if isinstance(value, dict):
        return any(_stays_here(str(key), item) for key, item in value.items())
    if isinstance(value, list):
        return any(_stays_here(name, item) for item in value)
    return bool(value) and (bool(SECRET.search(name)) or
                            isinstance(value, str) and bool(LOCAL_PATH.match(value)) and len(value) > 1)


def _find_files(root: Path, only=None) -> dict:
    """Portable names of an add-on's files. Leaves out caches and Anki's own meta.json."""
    found, seen = {}, set()
    for parent, folders, files in os.walk(root):
        folders[:] = sorted(name for name in folders if name.casefold() not in SKIP)
        for name in sorted(files) + folders:
            path = Path(parent) / name
            parts = path.relative_to(root).parts
            if (name.casefold() in SKIP or name.startswith("._") or name.endswith(".pyc")
                    or parts == ("meta.json",) or only is not None and "/".join(parts) not in only):
                continue
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise BackupError(f"It contains a link or special file: {'/'.join(parts)}")
            if info.st_size > LIMIT:
                raise BackupError(f"It contains a file over 50 MB: {'/'.join(parts)}")
            name = "/".join(component(part) for part in parts)
            if name.casefold() in seen:
                raise BackupError(f"These file names may conflict on other computers: {name}")
            seen.add(name.casefold())
            found[name] = path
    return found


def _checkout(folder: Path):
    """Source address and tracked files, if this add-on folder is a link or a Git checkout."""
    def git(*args):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        try:
            return subprocess.run(["git", "-C", str(folder), *args], check=True, timeout=30, env=env,
                                  stdin=subprocess.DEVNULL, capture_output=True).stdout.decode("utf-8")
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return ""

    tracked = set(filter(None, git("ls-files", "-z").split("\0"))) or None
    address = git("remote", "get-url", "origin").strip()
    # Never store a password that is part of the address.
    return re.sub(r"^(\w+://)[^/@]*@", r"\1", address), tracked


def _read_meta(folder: Path, name="meta.json") -> dict:
    try:
        meta = json.loads((folder / name).read_text(encoding="utf-8"))
        return meta if isinstance(meta, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_meta(folder: Path, meta: dict) -> None:
    fresh = folder / "meta.json.new"
    fresh.write_text(json.dumps(meta), encoding="utf-8")
    fresh.replace(folder / "meta.json")


def _point_version(text: str) -> int:
    match = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    if not match:
        return 0
    year, month, patch = (int(part or 0) for part in match.groups())
    return patch if (year, month) == (2, 1) else year * 10_000 + month * 100 + patch


def _fits(info: dict, version: int) -> bool:
    """The same rule Anki uses when it loads add-ons. A positive maximum is only a hint."""
    low, high = info.get("min_point_version") or 0, info.get("max_point_version") or 0
    return not version or low <= version and not (high < 0 and version > -high)


class Addons:
    """Compare, combine and install add-ons for one Anki data folder."""

    def __init__(self, base: Path, url: str, anki_version=""):
        self.folder = base / "addons21"
        self.root = base.parent / "AnkiSync" / "addons"
        self.git = self.root / "history.git"
        self.url = url
        self.version = _point_version(anki_version)
        self.errors = {}  # Add-ons that could not be read, and why.
        self.remote = ""  # The latest commit in the repository.

    # Reading

    def _json(self, value) -> str:
        return _git(self.git, "hash-object", "-w", "--stdin", data=_json(value))

    def _store(self, paths) -> list:
        """Save files as Git objects. Returns their IDs in the same order."""
        names = "".join(f"{path}\n" for path in paths).encode("utf-8")
        return _git(self.git, "hash-object", "-w", "--no-filters", "--stdin-paths", data=names).split()

    def _objects(self, root: Path, only=None) -> dict:
        found = _find_files(root, only)
        return dict(zip(found, self._store(found.values()))) if found else {}

    def _read_one(self, folder: Path) -> Addon:
        meta = _read_meta(folder)
        # Anki copies this information from the manifest when it installs an add-on.
        info = {**_read_meta(folder, "manifest.json"), **meta}
        linked = folder.is_symlink() or (folder / ".git").exists()
        source, only = _checkout(folder) if linked else ("", None)
        files = self._objects(folder.resolve(), only)
        config = meta.get("config")
        config = config if isinstance(config, dict) else {}
        # AnkiSync's own settings name the repository for each profile path on this computer.
        private = {key for key, value in config.items() if folder.name == "ankisync" or _stays_here(key, value)}
        addon = Addon(
            folder.name, {key: info[key] for key in VERSION_INFO if info.get(key) is not None}, linked=linked,
            files={name: oid for name, oid in files.items() if not name.startswith(USER)},
            user={name[len(USER):]: oid for name, oid in files.items() if name.startswith(USER)},
            settings={key: json.dumps(value, ensure_ascii=False, sort_keys=True)
                      for key, value in config.items() if key not in private},
            enabled=not meta.get("disabled"), updates=bool(meta.get("update_enabled", True)),
            private=frozenset(private))
        addon.source = source or (f"{ANKIWEB}info/{addon.id}" if addon.on_ankiweb else addon.info.get("homepage", ""))
        return addon

    def installed(self) -> dict:
        addons = {}
        for init in sorted(self.folder.glob("*/__init__.py")):
            folder = init.parent
            try:
                addons[component(folder.name)] = self._read_one(folder)
            except (BackupError, OSError) as exc:
                self.errors[folder.name] = str(exc)
        return addons

    def _load(self, commit: str) -> dict:
        """Read add-ons from a commit. Refuse anything that could be written outside its folder."""
        if not commit:
            return {}
        tree = {name: {} for name in FOLDERS}
        for line in filter(None, _git(self.git, "ls-tree", "-r", "-z", commit).split("\0")):
            details, _, path = line.partition("\t")
            parts = path.split("/")
            if details.split()[0] not in ("100644", "100755") or [component(part) for part in parts] != parts:
                raise BackupError("The add-ons branch contains unexpected files. Nothing was changed.")
            if parts[0] in tree and len(parts) > 2:
                tree[parts[0]].setdefault(parts[1], {})["/".join(parts[2:])] = details.split()[2]
        addons = {}
        try:
            index = json.loads(_git(self.git, "show", f"{commit}:{INDEX}"))
            if index["schema_version"] != 1:
                raise BackupError("These add-ons were saved by a newer AnkiSync. Install the latest version first.")
            for item in index["addons"]:
                key = component(item["id"])
                settings = {}
                if item["settings"]:
                    settings = json.loads(_git(self.git, "show", f"{commit}:settings/{key}.json"))
                addons[key] = Addon(
                    key, {name: item["info"][name] for name in VERSION_INFO if name in item["info"]}, item["source"],
                    tree["files"][key], tree["originals"].get(key, {}), tree["user_files"].get(key, {}),
                    {name: json.dumps(value, ensure_ascii=False, sort_keys=True) for name, value in settings.items()},
                    bool(item["enabled"]), bool(item["updates"]))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise BackupError("The add-ons branch is incomplete. Nothing was changed.") from exc
        return addons

    def _fetch(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not (self.git / "HEAD").is_file():
            _git(self.git, "init", "--bare", "--quiet", str(self.git))
            _git(self.git, "symbolic-ref", "HEAD", MAIN)
        self.remote = _heads(self.git, self.url).get(ADDON_BRANCH, "")
        if self.remote:
            _git(self.git, "fetch", "--no-tags", "--", self.url, f"+{ADDON_BRANCH}:{REMOTE}", timeout=300)
            self.remote = _git(self.git, "rev-parse", REMOTE)

    def _agreed(self) -> str:
        """The last agreement with this repository. None after choosing another one."""
        # The agreement is a commit in the repository, or based on one.
        base = _git(self.git, "for-each-ref", "--format=%(objectname) %(parent)", BASE).split()
        known = set(_git(self.git, "rev-list", self.remote).splitlines()) if base and self.remote else set()
        return base[0] if known.intersection(base) else ""

    # Planning

    def plan(self) -> list:
        self._fetch()
        here, there = self.installed(), self._load(self.remote)
        # An empty add-ons folder is a new or moved one, not a wish to remove everything.
        base = self._load(self._agreed()) if here else {}
        changes = []
        for key in sorted(base.keys() | here.keys() | there.keys() | self.errors.keys()):
            sides = base.get(key), here.get(key), there.get(key)
            if key in self.errors:
                changes.append(Change(key, *sides, None, skipped=self.errors[key]))
                if not any(sides):
                    changes[-1].here = Addon(key)
                continue
            changes.append(self._check(Change(key, *sides, *merge(*sides))))
        self._find_modified([change for change in changes if change.settled and change.result
                             and change.result.on_ankiweb and (not change.there or
                                                               change.result.files != change.there.files)])
        return changes

    def _check(self, change: Change) -> Change:
        """Leave an add-on alone if its new version cannot be installed here."""
        here, result = change.here, change.result
        if change.settled and (here.files if here else None) != (result.files if result else None):
            if here and here.linked:
                change.skipped = "Has its own Git folder here. Update it there"
            elif result and not _fits(result.info, self.version):
                change.skipped = "The version in the repository does not support this version of Anki"
        return change

    def settle(self, change: Change, prefer: str) -> None:
        """Resolve a clash. The other changes to this add-on are still combined."""
        change.result, change.clash = merge(change.base, change.here, change.there, prefer)
        change.lost = prefer == "there" and change.here is not None
        self._check(change)
        if prefer == "here" and change.settled and change.result and change.result.on_ankiweb:
            self._find_modified([change])

    def _find_modified(self, changes) -> None:
        """Keep the original of each add-on the user changed, and stop Anki from updating over it."""
        if not changes:
            return
        with ThreadPoolExecutor(max_workers=6) as pool:
            for change, online in zip(changes, pool.map(self._original, [change.result for change in changes])):
                result, base = change.result, change.base
                known = change.there or base
                if online is None and base and base.info.get("mod") == result.info.get("mod"):
                    online = base.original or base.files  # Changed since the last sync, same AnkiWeb version.
                if online is None:
                    same = known and known.info.get("mod") == result.info.get("mod")
                    result.original = known.original if same else {}
                    continue
                result.original = online if online != result.files else {}
                if result.original and not (known and known.original):
                    result.updates = False

    def _original(self, addon: Addon):
        """The files AnkiWeb offers for the installed version, or None if it cannot tell."""
        version = self.version or 250207
        request = urllib.request.Request(f"{ANKIWEB}download/{addon.id}?v=2.1&p={version}",
                                         headers={"User-Agent": "AnkiSync"})
        try:
            with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                package, folder = Path(tmp) / "package.zip", Path(tmp) / "files"
                with urllib.request.urlopen(request, timeout=20, context=_https()) as response:
                    # AnkiWeb puts the version of the download in the final address.
                    details = urllib.parse.parse_qs(urllib.parse.urlparse(response.url).query)
                    if int(details["t"][0]) != addon.info.get("mod"):
                        return None
                    with package.open("wb") as output:
                        shutil.copyfileobj(response, output)
                with zipfile.ZipFile(package) as archive:
                    archive.extractall(folder)
                files = self._objects(folder)
                return {name: oid for name, oid in files.items() if not name.startswith(USER)}
        except (BackupError, OSError, KeyError, ValueError, zipfile.BadZipFile):
            return None

    # Writing

    def _commit(self, addons, message: str, parents) -> str:
        """Save a set of add-ons as one commit."""
        entries, index = {}, []
        for addon in sorted(addons, key=lambda item: item.id):
            for folder, files in zip(FOLDERS, (addon.files, addon.original, addon.user)):
                entries.update({f"{folder}/{addon.id}/{name}": oid for name, oid in files.items()})
            if addon.settings:
                settings = {name: json.loads(value) for name, value in addon.settings.items()}
                entries[f"settings/{addon.id}.json"] = self._json(settings)
            index.append({"id": addon.id, "name": addon.name, "source": addon.source, "info": addon.info,
                          "modified": bool(addon.original), "enabled": addon.enabled, "updates": addon.updates,
                          "settings": bool(addon.settings)})
        entries[INDEX] = self._json({"schema_version": 1, "addons": index})
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            work = Path(tmp) / "data"
            work.mkdir()
            lines = "".join(f"100644 {oid}\t{name}\0" for name, oid in entries.items())
            _git(self.git, "update-index", "-z", "--index-info", work=work, data=lines.encode("utf-8"))
            tree = _git(self.git, "write-tree", work=work)
        if len(parents) == 1 and tree == _git(self.git, "rev-parse", parents[0] + "^{tree}"):
            return parents[0]  # Nothing new to save.
        ancestry = [word for parent in parents for word in ("-p", parent)]
        return _git(self.git, "commit-tree", tree, *ancestry, "-m", message)

    def apply(self, changes) -> list:
        """Upload first, then install. Returns add-ons that could not be installed, and why."""
        after = [change.result if change.settled else change.there for change in changes]
        parents = [self.remote] if self.remote else []
        if any(change.lost for change in changes):
            # Keep what this computer had in the history before replacing it.
            replaced = self._commit([change.here for change in changes if change.here],
                                    f"{computer_name()}: before using the repository's version", parents)
            if replaced not in parents:
                parents.append(replaced)
        names = [change.name for change in changes if change.upload]
        title = f"{computer_name()}: {', '.join(names[:5]) or 'choices'}{'…' if len(names) > 5 else ''}"
        commit = self._commit(filter(None, after), title, parents)
        if commit != self.remote:
            self._push(commit)
        failed = []
        for change in changes:
            if change.download:
                try:
                    self._install(commit, change)
                except (OSError, BackupError) as exc:
                    failed.append(f"{change.name}: {exc}")
                    change.skipped = str(exc)
        # An add-on that was left alone keeps its old agreement, so the next run finds it again.
        agreed = [change.result if change.settled else change.base for change in changes]
        _git(self.git, "update-ref", BASE, self._commit(filter(None, agreed), "Agreed", [commit]))
        return failed

    def _push(self, commit: str) -> None:
        try:
            _git(self.git, "push", "--", self.url, f"{commit}:{ADDON_BRANCH}", timeout=300)
        except BackupError as exc:
            if "remote has changed" in str(exc):
                raise BackupError("Another computer has just changed the add-ons. Run ankisync addons again.") from exc
            raise

    def _export(self, commit: str, prefix: str, work: Path) -> Path:
        """Write one folder of a commit to a temporary place."""
        _git(self.git, "checkout", commit, "--", ":(literal)" + prefix, work=work)
        return work / prefix

    def _install(self, commit: str, change: Change) -> None:
        key, here, result = change.id, change.here, change.result
        target = self.folder / component(key)
        # Anki ignores this folder because it has no __init__.py. Being next to the
        # add-ons, finished folders can be moved into place in one step.
        self.folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".ankisync-", dir=self.folder) as tmp:
            work, old = Path(tmp) / "data", Path(tmp) / "old"
            work.mkdir()
            if result is None:
                target.rename(old)
                return
            user = {name: oid for name, oid in result.user.items() if not here or here.user.get(name) != oid}
            user_files = self._export(commit, f"user_files/{key}", work) if user else None
            if here is None or here.files != result.files:
                fresh = self._export(commit, f"files/{key}", work)
                if (target / USER).is_dir():
                    shutil.copytree(target / USER, fresh / USER)
                _write_meta(fresh, self._meta(_read_meta(target), result, version=True))
                replaced = os.path.lexists(target)
                if replaced:
                    target.rename(old)
                try:
                    fresh.rename(target)
                except BaseException:
                    if replaced and not target.exists():
                        old.rename(target)
                    raise
            else:
                meta = _read_meta(target)
                updated = self._meta(meta, result, version=False)
                if updated != meta:
                    _write_meta(target, updated)
            for name in user:
                (target / USER / name).parent.mkdir(parents=True, exist_ok=True)
                (user_files / name).replace(target / USER / name)
            for name in (here.user.keys() - result.user.keys() if here else ()):
                with suppress(FileNotFoundError):
                    (target / USER / name).unlink()

    @staticmethod
    def _meta(meta: dict, addon: Addon, *, version: bool) -> dict:
        """Anki's record of an add-on. Keeps unknown entries and settings that stay on this computer."""
        meta = dict(meta)
        if version:
            for name in VERSION_INFO:
                meta.pop(name, None)
            meta.update(addon.info)
        if meta.get("disabled", False) != (not addon.enabled):
            meta["disabled"] = not addon.enabled
        if meta.get("update_enabled", True) != addon.updates:
            meta["update_enabled"] = addon.updates
        config = meta.get("config")
        config = config if isinstance(config, dict) else {}
        kept = {key: value for key, value in config.items() if addon.id == "ankisync" or _stays_here(key, value)}
        settings = {**{key: json.loads(value) for key, value in addon.settings.items()}, **kept}
        if settings != config:
            meta["config"] = settings
        return meta


def last_sync(base: Path):
    """When add-ons were last synced on this computer, or None."""
    git = Addons(base, "").git
    seconds = _git(git, "for-each-ref", "--format=%(committerdate:unix)", BASE) if (git / "HEAD").is_file() else ""
    return datetime.fromtimestamp(int(seconds)) if seconds else None


def open_addons(base: Path, name: str, anki_version="") -> Addons:
    """Refuse a public repository before reading or uploading anything."""
    _check_private(name)
    return Addons(base, ssh_url(name), anki_version)
