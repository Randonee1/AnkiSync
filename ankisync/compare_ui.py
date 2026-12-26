"""History comparison and explicit preview of the one live edit."""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from html import escape, unescape
from itertools import zip_longest

from aqt.operations import CollectionOp, QueryOp
from aqt.qt import (
    QAbstractListModel, QComboBox, QDialog, QHBoxLayout, QLineEdit, QListView,
    QColor, QModelIndex, QPainter, QPen, Qt, QTextBrowser, QVBoxLayout,
)
from aqt.theme import theme_manager

from .changes import Change, compare, current_version, restore
from .service import check_ready
from .snapshot import BackupError
from .ui import _button, _label, _when


class _Picker(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        # A custom Qt style sheet removes the native arrow on some platforms.
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("#B4BBC7" if theme_manager.night_mode else "#606978"), 1.5))
        x, y = self.width() - 15, self.height() // 2
        painter.drawLine(x - 4, y - 2, x, y + 2)
        painter.drawLine(x, y + 2, x + 4, y - 2)
        painter.end()


def _highlight(left, right, colors):
    """Only our own markup reaches Qt. Show literal HTML and media references."""
    a, b = left or "", right or ""
    parts = [[], []]
    if a == b:
        ops = [("equal", 0, len(a), 0, len(b))]
    elif a and b and max(len(a), len(b)) <= 1800:
        ops = SequenceMatcher(None, a, b).get_opcodes()
    else:
        # Bound work on the UI thread for large HTML fields.
        ops = [("replace", 0, len(a), 0, len(b))]
    for op, i, j, x, y in ops:
        for side, text in enumerate((a[i:j], b[x:y])):
            safe = escape(text).replace("\n", "<br>")
            if safe and op != "equal":
                safe = f'<span style="background-color:{colors[side]}">{safe}</span>'
            parts[side].append(safe)
    return [("".join(out) or ("—" if value is None else "<i>Empty</i>"))
            for out, value in zip(parts, (left, right))]


def _details(change, headings):
    dark = theme_manager.night_mode
    ink, muted, bar, red, green = (
        ("#F6F7FA", "#B4BBC7", "#343A46", "#733C47", "#215842") if dark else
        ("#161A23", "#606978", "#F0F4FA", "#FFDDD9", "#CFF3DC")
    )
    left, right = change.before, change.after
    html = [f'<table width="100%" cellspacing="0" cellpadding="8" style="color:{ink}"><tr>']
    for heading in headings:
        html.append(f'<td width="50%"><b>{escape(heading)}</b></td>')
    html.append("</tr>")

    def row(name, a, b):
        html.append(f'<tr><td colspan="2" bgcolor="{bar}" style="color:{muted}">'
                    f'<b>{escape(name)}</b></td></tr><tr>')
        for value in _highlight(a, b, (red, green)):
            html.append(f'<td width="50%" style="white-space:pre-wrap">{value}</td>')
        html.append("</tr>")

    if left and right and (left.mid, left.type_name) != (right.mid, right.type_name):
        row("Note type", f"{left.type_name} ({left.mid})", f"{right.type_name} ({right.mid})")
    for a, b in zip_longest(zip(left.names, left.fields) if left else (),
                            zip(right.names, right.fields) if right else ()):
        name = a[0] if a else b[0]
        if a and b and a[0] != b[0]:
            name += " → " + b[0]
        row(name, a[1] if a else None, b[1] if b else None)
    row("Tags", " ".join(left.tags) if left else None, " ".join(right.tags) if right else None)
    return "".join(html) + "</table>"


def _viewer():
    view = QTextBrowser()
    view.setOpenLinks(False)
    view.setAccessibleName("Note fields and tags")
    view.document().setDocumentMargin(8)
    return view


class _Notes(QAbstractListModel):
    """Render only visible rows when a backup has thousands of changes."""
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []

    def replace(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and role == Qt.ItemDataRole.DisplayRole:
            change = self.rows[index.row()]
            note = change.after or change.before
            symbol = {"Added": "+", "Modified": "~", "Deleted": "−"}[change.kind]
            for field in note.fields:
                title = unescape(re.sub(r"<[^>]+>", " ", field[:400]))
                title = " ".join(title.split())
                if title:
                    return f"{symbol}   {title}"
            return f"{symbol}   {note.type_name} · {note.id}"


def _matches(change, query):
    for note in (change.before, change.after):
        if note and any(query in text.casefold() for text in
                        (str(note.id), note.type_name, *note.fields, *note.tags)):
            return True
    return False


class RestoreDialog(QDialog):
    def __init__(self, parent, current, target, version, decks):
        super().__init__(parent)
        self.setObjectName("AnkiSync")
        self.setWindowTitle("Restore Note" if current else "Recreate Note")
        self.resize(640, 510)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        layout.addWidget(_label(f"{target.type_name} · {target.id}", "heading"))
        layout.addWidget(_label(f"From {version}"))
        self.preview = _viewer()
        self.preview.setHtml(_details(Change(current, target), ("Current collection", "After restore")))
        layout.addWidget(self.preview, 1)
        self.deck = _Picker(self)
        self.deck.setAccessibleName("Destination deck")
        if current is None:
            row = QHBoxLayout()
            row.addWidget(_label("Destination deck", "field"))
            for did, name in decks:
                self.deck.addItem(name, did)
            row.addWidget(self.deck, 1)
            layout.addLayout(row)
            message = ("This note is missing. Anki will create new cards without the original "
                       "review history or scheduling.")
        else:
            self.deck.hide()
            message = ("This replaces the current fields and tags. Anki may generate cards "
                       "from the restored fields. Existing review history will stay in place.")
        notice = _label(message + " A local backup is saved first. Media files are unchanged.")
        notice.setWordWrap(True)
        layout.addWidget(notice)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = _button("Cancel", self.reject)
        cancel.setDefault(True)
        buttons.addWidget(cancel)
        self.confirm = _button("Restore Note" if current else "Recreate Note", self.accept, "primary")
        buttons.addWidget(self.confirm)
        layout.addLayout(buttons)


class ChangesDialog(QDialog):
    def __init__(self, panel, rows, selected):
        super().__init__(panel)
        self.panel = panel
        self.busy = False
        self.backup_attempted = False
        self.all_changes = []
        self.setObjectName("AnkiSync")
        self.setWindowTitle(f"AnkiSync — {panel.profile}")
        self.resize(870, 555)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(13)
        layout.addWidget(_label("Compare backups", "heading"))

        versions = QHBoxLayout()
        self.earlier, self.later = _Picker(), _Picker()
        self.earlier.setAccessibleName("Earlier backup")
        self.later.setAccessibleName("Later backup or current collection")
        self.later.addItem("Current collection", None)
        for index, (oid, timestamp, _) in enumerate(rows):
            title = f"{_when(timestamp, seconds=True)}  ·  {oid[:8]}"
            self.earlier.addItem(title, oid)
            if index < len(rows) - 1:
                self.later.addItem(title, oid)
        # The selected commit is the end of a comparison with its predecessor.
        # The first ever backup can be compared directly with the open collection.
        if selected + 1 < len(rows):
            self.earlier.setCurrentIndex(selected + 1)
            self.later.setCurrentIndex(selected + 1)
        else:
            self.earlier.setCurrentIndex(selected)
        self.earlier.activated.connect(self._from_changed)
        self.later.activated.connect(self._to_changed)
        versions.addWidget(self.earlier, 1)
        versions.addWidget(_label("  →  ", "field"))
        versions.addWidget(self.later, 1)
        versions.addWidget(_button("Refresh", self.reload))
        layout.addLayout(versions)
        self.summary = _label("", "field")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        body = QHBoxLayout()
        body.setSpacing(16)
        sidebar = QVBoxLayout()
        self.search = QLineEdit()
        self.search.setFixedHeight(32)
        self.search.setPlaceholderText("Search fields, tags or ID")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        sidebar.addWidget(self.search)
        self.notes = QListView()
        self.notes.setObjectName("notes")
        self.notes.setAccessibleName("Changed notes")
        self.notes.setUniformItemSizes(True)
        self.notes.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.model = _Notes(self.notes)
        self.notes.setModel(self.model)
        self.notes.selectionModel().currentChanged.connect(self._show_note)
        sidebar.addWidget(self.notes, 1)
        body.addLayout(sidebar, 2)
        detail = QVBoxLayout()
        self.description = _label("", "field")
        self.description.setFixedHeight(32)
        detail.addWidget(self.description)
        self.viewer = _viewer()
        detail.addWidget(self.viewer, 1)
        body.addLayout(detail, 5)
        layout.addLayout(body, 1)

        actions = QHBoxLayout()
        actions.addWidget(_button("Close", self.reject))
        actions.addStretch()
        self.version = _Picker()
        self.version.setAccessibleName("Version to restore")
        actions.addWidget(self.version)
        self.recover = _button("Restore Note…", self._preview, "primary")
        actions.addWidget(self.recover)
        layout.addLayout(actions)
        self.reload()

    def _from_changed(self, index):
        if self.later.currentIndex() > index:
            self.later.setCurrentIndex(index)
        self.reload()

    def _to_changed(self, index):
        if self.earlier.currentIndex() < index:
            self.earlier.setCurrentIndex(index)
        self.reload()

    def _working(self, busy):
        self.busy = busy
        self.setEnabled(not busy)

    def _failed(self, exc):
        self._working(False)
        self.panel._error(str(exc))

    def reload(self):
        before, after = self.earlier.currentData(), self.later.currentData()
        repo, profile = self.panel.repo, self.panel.profile
        self.all_changes = []
        self._filter()
        self.summary.setText("Comparing backups…")
        try:
            active, database = self.panel.active_collection() if after is None else (None, None)
        except BackupError as exc:
            self.summary.setText("Comparison unavailable")
            self._failed(exc)
            return

        def worker(col):
            if after is None:
                check_ready(active)
            return compare(repo, profile, before, after, collection=active, database=database)

        def failed(exc):
            self.summary.setText("Comparison unavailable")
            self._failed(exc)

        self._working(True)
        query = QueryOp(parent=self, op=worker, success=self._loaded).failure(failed)
        if after is not None:
            query.without_collection()
        query.run_in_background()

    def _loaded(self, result):
        self._working(False)
        self.all_changes = result.changes
        counts = result.counts
        reviews = result.reviews_added
        text = (f"{counts['Added']:,} added    ·    {counts['Modified']:,} modified    ·    "
                f"{counts['Deleted']:,} deleted    ·    {reviews:,} new review{'s' if reviews != 1 else ''}")
        if removed := result.reviews_removed:
            text += f"    ·    {removed:,} review{'s' if removed != 1 else ''} removed"
        self.summary.setText(text)
        self._filter()

    def _filter(self):
        query = self.search.text().strip().casefold()
        rows = self.all_changes
        if query:
            rows = [change for change in rows if _matches(change, query)]
        self.model.replace(rows)
        if rows:
            self.notes.setCurrentIndex(self.model.index(0))
        else:
            self._show_note(QModelIndex())

    def _show_note(self, index):
        self.version.clear()
        self.viewer.clear()
        if index.isValid():
            change = self.model.rows[index.row()]
            note = change.after or change.before
            self.description.setText(f"{change.kind}   ·   {note.type_name}   ·   {note.id}")
            live = self.later.currentData() is None
            self.viewer.setHtml(_details(change, ("Earlier backup", "Current collection" if live else "Later backup")))
            if change.before:
                self.version.addItem("Earlier backup", False)
            if change.after and not live:
                self.version.addItem("Later backup", True)
        else:
            self.description.setText("No matching notes" if self.all_changes else "No note changes")
        self.version.setVisible(self.version.count() > 1)
        self.recover.setEnabled(bool(self.version.count()))

    def _preview(self):
        change = self.model.rows[self.notes.currentIndex().row()]
        later = self.version.currentData()
        target = change.after if later else change.before
        title = (self.later if later else self.earlier).currentText()
        try:
            active, source = self.panel.backup_source()
        except BackupError as exc:
            self._failed(exc)
            return

        def read(col):
            check_ready(active)
            current = current_version(col, target)
            decks = []
            if current is None:
                decks = [(d.id, d.name) for d in col.decks.all_names_and_ids(include_filtered=False)]
                if not decks:
                    raise BackupError("Create a regular deck before recreating the note.")
                selected = col.decks.selected()
                decks.sort(key=lambda deck: deck[0] != selected)
            elif current.fields == target.fields and current.tags == target.tags:
                raise BackupError("The fields and tags already match this backup.")
            return current, decks

        def ready(result):
            self._working(False)
            current, decks = result
            preview = RestoreDialog(self, current, target, title, decks)
            accepted = preview.exec()
            deck_id = preview.deck.currentData()
            preview.deleteLater()
            if not accepted:
                return
            repo = self.panel.repo

            def write(col):
                return restore(repo, source, col, target, current, deck_id=deck_id,
                               check_ready=lambda: check_ready(active))

            def done(_changes):
                self._working(False)
                self.accept()

            self.backup_attempted = True
            self._working(True)
            CollectionOp(self, write).success(done).failure(self._failed).run_in_background()

        self._working(True)
        QueryOp(parent=self, op=read, success=ready).failure(self._failed).run_in_background()

    def reject(self):
        if not self.busy:
            super().reject()

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
        else:
            super().closeEvent(event)
