"""Linux-side verification and optional development copy. Requires only Python 3.9+."""

from __future__ import annotations

import argparse
from pathlib import Path

from .snapshot import BackupError, dev_copy, verify


def main():
    cli = argparse.ArgumentParser(description="校验 AnkiSync 快照，按需创建独立开发副本。")
    cli.add_argument("snapshot", type=Path, help="克隆或导出的备份根目录")
    cli.add_argument("--copy-to", type=Path, help="一个尚不存在的新目录，仅复制数据库和媒体")
    args = cli.parse_args()
    try:
        result = verify(args.snapshot)
        print("校验通过  " + result["profile"] + "  " + result["created_at"])
        print("{decks} 个牌组  {notes} 条笔记  {cards} 张卡片  {reviews} 次复习  "
              "{media_files} 个媒体  {addons} 个插件".format(**result["statistics"]))
        if args.copy_to:
            dev_copy(args.snapshot, args.copy_to, result)
            print("开发数据库  " + str(args.copy_to.resolve() / "collection.anki2"))
    except (BackupError, OSError) as exc:
        cli.exit(1, f"AnkiSync：{exc}\n")


if __name__ == "__main__":
    main()
