"""Linux-side verification and optional development copy. Requires only Python 3.9+."""

from __future__ import annotations

import argparse
from pathlib import Path

from .snapshot import VERSION, BackupError, dev_copy, verify


def main():
    cli = argparse.ArgumentParser(description="Verify an AnkiSync backup and optionally create a working copy.")
    cli.add_argument("--version", action="version", version=f"AnkiSync {VERSION}")
    cli.add_argument("snapshot", type=Path, help="Root of the cloned or exported backup")
    cli.add_argument("--copy-to", type=Path, help="New folder for the collection and media")
    args = cli.parse_args()
    try:
        result = verify(args.snapshot)
        print("Verified  " + result["profile"] + "  " + result["created_at"])
        print("Decks {decks}  Notes {notes}  Cards {cards}  Reviews {reviews}  "
              "Media {media_files}  Add-ons {addons}".format(**result["statistics"]))
        if args.copy_to:
            dev_copy(args.snapshot, args.copy_to, result)
            print("Working copy  " + str(args.copy_to.resolve() / "collection.anki2"))
    except (BackupError, OSError) as exc:
        cli.exit(1, f"AnkiSync: {exc}\n")


if __name__ == "__main__":
    main()
