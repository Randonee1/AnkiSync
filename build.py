"""Create a deterministic, allowlisted .ankiaddon archive. No local settings."""
import json
import zipfile
from pathlib import Path

from ankisync.snapshot import VERSION

ROOT = Path(__file__).resolve().parent
FILES = ("__init__.py", "manifest.json", "config.json", "snapshot.py", "live.py",
         "repository.py", "changes.py", "compare_ui.py", "service.py", "ui.py")


def _archive(output, files, start=b""):
    output.parent.mkdir(exist_ok=True, parents=True)
    output.write_bytes(start)
    with zipfile.ZipFile(output, "a", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            if name.endswith(".py"):
                compile(data, name, "exec")
            item = zipfile.ZipInfo(name)
            item.compress_type = zipfile.ZIP_DEFLATED
            item.external_attr = 0o100644 << 16
            archive.writestr(item, data)
    return output


def build_package(output):
    src = ROOT / "ankisync"
    assert json.loads((src / "manifest.json").read_bytes())["human_version"] == VERSION
    return _archive(output, {name: (src / name).read_bytes() for name in FILES})


def build_checker(output):
    src = ROOT / "ankisync"
    return _archive(output, {
        "__main__.py": b"from ankisync.__main__ import main\nmain()\n",
        "ankisync/__init__.py": b"",
        "ankisync/__main__.py": (src / "__main__.py").read_bytes(),
        "ankisync/snapshot.py": (src / "snapshot.py").read_bytes(),
    })


def build_command(output):
    """One executable file for a folder on PATH. Requires only Python 3.9+ and Git."""
    src = ROOT / "ankisync"
    modules = ("snapshot.py", "live.py", "repository.py", "addons.py", "headless.py", "command.py")
    _archive(output, {
        "__main__.py": b"import sys\nfrom ankisync.command import main\nsys.exit(main())\n",
        "ankisync/__init__.py": b"",
        **{"ankisync/" + name: (src / name).read_bytes() for name in modules},
    }, start=b"#!/usr/bin/env python3\n")
    output.chmod(0o755)
    return output


if __name__ == "__main__":
    print(build_package(ROOT / "dist" / f"AnkiSync-{VERSION}.ankiaddon"))
    print(build_checker(ROOT / "dist" / "ankisync-check.pyz"))
    print(build_command(ROOT / "dist" / "ankisync"))
