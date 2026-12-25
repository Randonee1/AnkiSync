"""AnkiSync. Importing the backup library outside Anki has no UI side effects."""
import sys

if "aqt" in sys.modules:
    from . import ui
    ui.install()
