"""Compact AnkiSync dialog for Anki Desktop (Qt 6)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

from aqt import mw
from aqt.qt import (
    QAction, QColor, QDesktopServices, QDialog, QFileDialog, QHBoxLayout,
    QIcon, QInputDialog, QLabel, QLineEdit, QLinearGradient, QListWidget, QListWidgetItem,
    QMessageBox, QPainter, QPainterPath, QPen, QPixmap, QPushButton,
    QRectF, QSize, QStackedWidget, Qt, QUrl, QVBoxLayout, QWidget,
)
from aqt.theme import theme_manager
from aqt.utils import showWarning, tooltip

from . import service
from .live import storage_path
from .repository import Repository, github_repo
from .snapshot import BackupError

CENTER = Qt.AlignmentFlag.AlignCenter
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _when(moment, seconds=False):
    today = date.today()
    if moment.date() == today:
        day = "Today"
    elif moment.date() == today - timedelta(days=1):
        day = "Yesterday"
    else:
        day = f"{MONTHS[moment.month - 1]} {moment.day}"
        if moment.year != today.year:
            day += f", {moment.year}"
    return day + " at " + moment.strftime("%H:%M:%S" if seconds else "%H:%M")


def _layers(dark):
    """Two offset flashcards. Draw on a high-density surface for Retina displays."""
    pix = QPixmap(192, 168)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(2, 2)
    p.translate(48, 42)
    for x, y, rotation, start, end in [
        (-9, -4, -15, "#A4D7FF", "#5088ED"),
        (7, 3, 9, "#418DFF", "#2852DF"),
    ]:
        p.save()
        p.translate(x, y)
        p.rotate(rotation)
        p.setPen(Qt.PenStyle.NoPen)
        for i in range(5, 0, -1):
            p.setBrush(QColor(5, 31, 90, 6 if not dark else 11))
            p.drawRoundedRect(QRectF(-27-i/2, -27, 54+i, 56+i), 12, 12)
        gradient = QLinearGradient(-18, -30, 14, 30)
        gradient.setColorAt(0, QColor(start))
        gradient.setColorAt(1, QColor(end))
        p.setBrush(gradient)
        p.setPen(QPen(QColor(255, 255, 255, 80), 1))
        p.drawRoundedRect(QRectF(-27, -30, 54, 60), 11, 11)
        p.restore()
    p.translate(7, 3)
    p.rotate(9)
    pen = QPen(QColor("white"), 3.0)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    arrow = QPainterPath()
    arrow.moveTo(-13, -3)
    arrow.cubicTo(-10, -15, 6, -17, 12, -5)
    arrow.moveTo(12, -12)
    arrow.lineTo(12, -5)
    arrow.lineTo(5, -5)
    p.drawPath(arrow)
    p.rotate(180)
    p.drawPath(arrow)
    p.end()
    pix.setDevicePixelRatio(2)
    return pix


def _icon(name, color):
    pix = QPixmap(40, 40)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(2, 2)
    pen = QPen(QColor(color), 1.65)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    path = QPainterPath()
    if name == "history":
        path.moveTo(2, 3)
        path.lineTo(2, 8)
        path.lineTo(6.5, 8)
        path.moveTo(2.5, 7)
        path.cubicTo(5, 0, 17.5, 0, 17.5, 10)
        path.cubicTo(17.5, 19, 5, 20.5, 2.5, 12)
        path.moveTo(10, 6)
        path.lineTo(10, 10)
        path.lineTo(13, 12)
    elif name == "branch":
        for x, y in ((5, 4.5), (5, 15.5), (15, 5)):
            p.drawEllipse(QRectF(x-2.25, y-2.25, 4.5, 4.5))
        path.moveTo(5, 7)
        path.lineTo(5, 13)
        path.moveTo(15, 7.5)
        path.cubicTo(15, 12, 8, 9, 6, 13)
    elif name == "back":
        path.moveTo(12.5, 3)
        path.lineTo(5.5, 10)
        path.lineTo(12.5, 17)
    elif name == "folder":
        path.moveTo(2, 7)
        path.lineTo(18, 7)
        path.lineTo(18, 15)
        path.quadTo(18, 16.5, 16.5, 16.5)
        path.lineTo(3.5, 16.5)
        path.quadTo(2, 16.5, 2, 15)
        path.lineTo(2, 5)
        path.quadTo(2, 3.5, 3.5, 3.5)
        path.lineTo(8, 3.5)
        path.lineTo(10, 5.5)
        path.lineTo(16.5, 5.5)
        path.quadTo(18, 5.5, 18, 7)
    p.drawPath(path)
    p.end()
    pix.setDevicePixelRatio(2)
    return QIcon(pix)


def _label(text, role=""):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName(role)
    label.setText(text)
    label.setAlignment(CENTER)
    return label


def _button(text, callback, role="action", tooltip=""):
    button = QPushButton(text)
    button.setObjectName(role)
    button.setAutoDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFixedHeight(42 if role in ("primary", "secondary") else 32)
    button.clicked.connect(callback)
    if tooltip:
        button.setToolTip(tooltip)
        button.setAccessibleName(text or tooltip)
    return button


def _theme(dark):
    bg, surface, ink, muted, line, hover, accent, selection = (
        ("#1E2025", "#262930", "#F6F7FA", "#B4BBC7", "#40434D", "#313642", "#A8C6FF", "#253F70")
        if dark else
        ("#FFFFFF", "#FFFFFF", "#161A23", "#606978", "#D9DFE9", "#F0F4FA", "#255BC5", "#EAF1FF")
    )
    return f"""
    QDialog#AnkiSync {{background:{bg};}}
    QLabel {{background:transparent;color:{muted};font-size:13px;}}
    QLabel#brand {{color:{ink};font-size:25px;font-weight:650;}}
    QLabel#heading {{color:{ink};font-size:17px;font-weight:600;}}
    QLabel#field {{color:{ink};font-size:13px;font-weight:500;}}
    QPushButton {{background:transparent;color:{muted};border:1px solid transparent;
                  font-size:14px;font-weight:500;padding:0 10px;border-radius:8px;}}
    QPushButton#icon {{padding:0;}}
    QPushButton:hover {{color:{ink};background:{hover};}}
    QPushButton:focus, QLineEdit:focus, QListWidget:focus, QListView#notes:focus {{border:1px solid {accent};}}
    QPushButton#primary {{background:#2862DE;color:white;border-radius:11px;font-weight:600;}}
    QPushButton#primary:hover {{background:#1E55CE;}}
    QPushButton#primary:pressed {{background:#1646AF;}}
    QPushButton#primary:focus {{border:2px solid #90B5FF;}}
    QPushButton#secondary {{color:{ink};border:1px solid {line};border-radius:11px;}}
    QPushButton#secondary:focus {{border:1px solid {accent};}}
    QPushButton:disabled, QPushButton#primary:disabled, QPushButton#secondary:disabled {{color:{muted};background:{hover};}}
    QLineEdit, QListView#notes, QListWidget, QTextBrowser {{color:{ink};background:{surface};border:1px solid {line};
                            border-radius:9px;font-size:14px;selection-background-color:#245ED6;}}
    QLineEdit {{padding:0 10px;}}
    QComboBox {{color:{ink};background-color:{surface};border:1px solid {line};border-radius:8px;
                font-size:13px;padding:6px 10px;min-height:18px;}}
    QComboBox:hover, QComboBox:focus {{border-color:{accent};}}
    QComboBox::drop-down {{border:none;width:26px;}}
    QComboBox::down-arrow {{image:none;}}
    QComboBox QAbstractItemView {{color:{ink};background:{surface};
                                 selection-color:{accent};selection-background-color:{selection};}}
    QListView#notes, QListWidget {{outline:none;padding:4px;}}
    QListView#notes::item, QListWidget::item {{height:34px;border-radius:6px;padding:0 9px;}}
    QListView#notes::item:hover, QListWidget::item:hover {{background:{hover};}}
    QListView#notes::item:selected, QListWidget::item:selected {{background:{selection};color:{accent};}}
    """


class Panel(QDialog):
    def __init__(self):
        super().__init__(mw)
        self.busy = False
        self.profile = mw.pm.name
        self.folder = Path(mw.pm.profileFolder()).resolve()
        self.repo = Repository(storage_path(self.folder))
        self.setWindowTitle(f"AnkiSync — {self.profile}")
        self.setObjectName("AnkiSync")
        dark = theme_manager.night_mode
        self.setStyleSheet(_theme(dark))
        self.icon_color = "#BCC4D1" if dark else "#566175"
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages)
        self._home(dark)
        self._history()
        self._github()
        self._buttons()
        self.setFixedSize(360, 384)
        self._run(self.repo.history, self._populate)

    def _page(self, margin, vertical):
        page = QWidget()
        self.pages.addWidget(page)
        layout = QVBoxLayout(page)
        layout.setSpacing(0)
        layout.setContentsMargins(margin, vertical, margin, vertical)
        return page, layout

    def _nav(self, text, icon, callback, tip=""):
        button = _button(text, callback, "action" if text else "icon", tip)
        button.setIcon(_icon(icon, self.icon_color))
        button.setIconSize(QSize(17, 17))
        if not text:
            button.setFixedWidth(32)
        return button

    def _top(self, layout, title, trailing=None):
        row = QHBoxLayout()
        row.addWidget(self._nav("", "back", self.go_home, "Back"))
        row.addWidget(_label(title, "heading"), 1)
        if trailing:
            size_policy = trailing.sizePolicy()
            size_policy.setRetainSizeWhenHidden(True)
            trailing.setSizePolicy(size_policy)
            row.addWidget(trailing)
        else:
            row.addSpacing(32)
        layout.addLayout(row)

    def _home(self, dark):
        self.home, layout = self._page(40, 22)
        layout.addStretch()
        mark = _label("")
        mark.setPixmap(_layers(dark))
        layout.addWidget(mark)
        layout.addSpacing(9)
        layout.addWidget(_label("AnkiSync", "brand"))
        layout.addSpacing(6)
        self.synced = _label(self._synced())
        layout.addWidget(self.synced)
        layout.addSpacing(3)
        self.status = _label("Checking backups…")
        layout.addWidget(self.status)
        layout.addSpacing(24)
        self.sync = _button("Sync with AnkiWeb", self.sync_now, "primary")
        layout.addWidget(self.sync)
        layout.addSpacing(8)
        self.local = _button("Back Up Locally", lambda: self._save(), "secondary")
        layout.addWidget(self.local)
        layout.addSpacing(12)
        links = QHBoxLayout()
        self.history_link = self._nav("History", "history", self.show_history)
        self.github_link = self._nav("GitHub", "branch", self.show_github)
        links.addStretch()
        links.addWidget(self.history_link)
        links.addSpacing(22)
        links.addWidget(self.github_link)
        links.addStretch()
        layout.addLayout(links)
        layout.addStretch()

    def _history(self):
        self.archive, layout = self._page(25, 22)
        self.open_folder = self._nav("", "folder", self.open_storage, "Open local storage")
        self._top(layout, "History", self.open_folder)
        layout.addSpacing(16)
        self.history = QListWidget()
        self.history.setAccessibleName("Local backups")
        self.history.currentRowChanged.connect(self._buttons)
        self.history.itemDoubleClicked.connect(lambda _: self.export_version())
        layout.addWidget(self.history, 1)
        self.empty = _label("No local backups yet")
        layout.addWidget(self.empty, 1)
        layout.addSpacing(16)
        actions = QHBoxLayout()
        self.export = _button("Export Backup…", self.export_version)
        self.changes = _button("View Changes…", self.view_changes, "primary")
        actions.addWidget(self.export)
        actions.addSpacing(6)
        actions.addWidget(self.changes, 1)
        layout.addLayout(actions)

    def _github(self):
        self.cloud, layout = self._page(25, 22)
        self._top(layout, "GitHub")
        layout.addStretch()
        field = _label("Private repository", "field")
        field.setAlignment(Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(field)
        layout.addSpacing(8)
        self.remote = QLineEdit()
        self.remote.setFixedHeight(40)
        self.remote.setPlaceholderText("owner/repository")
        self.remote.setToolTip("Paste a GitHub URL or enter owner/repository.")
        self.remote.setAccessibleName("Private GitHub repository")
        self.remote.setClearButtonEnabled(True)
        self.remote.setText(service.repository_name(self.repo))
        self.remote.textChanged.connect(self._buttons)
        layout.addWidget(self.remote)
        layout.addSpacing(8)
        self.notice = _label("Uses SSH. Each computer has its own branch.")
        self.notice.setAlignment(Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.notice)
        layout.addStretch()
        self.push = _button("Back Up && Push", self.push_backup, "primary")
        self.download = _button("Download Copy…", self.download_remote)
        layout.addWidget(self.push)
        layout.addSpacing(6)
        layout.addWidget(self.download)

    def go_home(self):
        self.pages.setCurrentWidget(self.home)

    def show_history(self):
        self.pages.setCurrentWidget(self.archive)
        if self.history.count():
            self.history.setFocus()

    def show_github(self):
        self.pages.setCurrentWidget(self.cloud)
        self._buttons()
        self.remote.setFocus()

    def _populate(self, rows):
        self.rows = rows
        self.history.clear()
        self.empty.setVisible(not rows)
        self.history.setVisible(bool(rows))
        self.export.setVisible(bool(rows))
        self.changes.setVisible(bool(rows))
        self.open_folder.setVisible(bool(rows))
        self.status.setText("Last backup · " + _when(rows[0][1]) if rows else "No local backups yet")
        for oid, date_time, summary in rows:
            item = QListWidgetItem(_when(date_time, seconds=True))
            item.setData(Qt.ItemDataRole.UserRole, oid)
            item.setToolTip(f"{summary}\n{oid[:8]}")
            self.history.addItem(item)
        if rows:
            self.history.setCurrentRow(0)

    def _buttons(self):
        self.export.setEnabled(self.history.currentRow() >= 0)
        self.changes.setEnabled(self.history.currentRow() >= 0)
        active = bool(self.remote.text().strip())
        self.push.setEnabled(active)
        self.download.setEnabled(active)
        self.notice.setText("Uses SSH. Each computer has its own branch.")

    def _begin(self, button, progress):
        """Lock the window during one operation. Call the result to unlock it."""
        self.busy = True
        self.pages.setEnabled(False)
        original = button.text() if button else ""
        if button:
            button.setText(progress)

        def end():
            self.busy = False
            self.pages.setEnabled(True)
            if button:
                button.setText(original)

        return end

    def _run(self, worker, completed, button=None, progress="", collection=False):
        if self.pages.currentWidget() == self.cloud:
            self.notice.setText("Uses SSH. Each computer has its own branch.")
        end = self._begin(button, progress)

        def done(future):
            end()
            try:
                completed(future.result())
            except Exception as exc:
                if not button:
                    self.status.setText("Could not load history")
                self._error(str(exc))

        mw.taskman.run_in_background(worker, on_done=done, uses_collection=collection)

    def _error(self, text):
        msg = QMessageBox(self)
        msg.setWindowTitle("AnkiSync")
        msg.setTextFormat(Qt.TextFormat.PlainText)
        msg.setIcon(QMessageBox.Icon.Warning)
        msg.setText(text)
        msg.setStandardButtons(QMessageBox.StandardButton.Ok)
        msg.button(QMessageBox.StandardButton.Ok).setText("OK")
        msg.exec()

    def _remember(self, name):
        self.remote.setText(self.repo.remember(name))

    def _repo_name(self):
        try:
            return github_repo(self.remote.text())
        except BackupError as exc:
            self._error(str(exc))
            return None

    def _synced(self):
        moment = service.last_sync(mw.col)
        return "Last sync · " + _when(datetime.fromtimestamp(moment / 1000)) if moment else "Not synced yet"

    def sync_now(self):
        end = self._begin(self.sync, "Syncing…")

        def finished(message, ok):
            end()
            self.synced.setText(self._synced())
            if not ok:
                self._error(message)

        try:
            service.sync(finished)
        except Exception as exc:
            finished(str(exc), False)

    def active_collection(self):
        service.check_ready(mw.col)
        if self.profile != mw.pm.name or self.folder != Path(mw.pm.profileFolder()).resolve():
            raise BackupError("The active profile changed. Reopen AnkiSync and try again.")
        return mw.col, Path(mw.pm.collectionPath())

    def backup_source(self):
        col, _ = self.active_collection()
        return col, service.current_source()

    def _save(self, name=""):
        try:
            col, source = self.backup_source()
        except BackupError as exc:
            self._error(str(exc))
            return
        repo = self.repo

        def worker():
            service.check_ready(col)
            oid, _, created = repo.save(source, collection=col)
            return oid, created, repo.history()

        def done(result):
            oid, created, rows = result
            self._populate(rows)
            if not created:
                self.status.setText("Backup is up to date")
            if name:
                self._upload(name, oid)

        self._run(worker, done, self.push if name else self.local, "Backing up…", collection=True)

    def _confirm_push(self, name):
        box = QMessageBox(self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowTitle("AnkiSync")
        box.setText(f"Push backups to {name}?")
        box.setInformativeText(
            f"This uploads all backups for {self.profile}, including cards, media and reviews. "
            "Files are stored unencrypted. Use a dedicated private repository.")
        push = box.addButton("Push", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return box.clickedButton() == push

    def push_backup(self):
        name = self._repo_name()
        if name and self._confirm_push(name):
            self._save(name)

    def _upload(self, name, oid):
        repo = self.repo

        def upload():
            try:
                repo.push(name, oid)
            except Exception as exc:
                raise BackupError(f"Saved locally. GitHub push failed.\n{exc}") from exc

        def completed(_result):
            self._remember(name)
            self.notice.setText("Backup pushed to GitHub.")

        self._run(upload, completed, self.push, "Pushing…")

    def _destination(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose a folder for the new copy", str(Path.home()))
        if not folder:
            return None
        folder = Path(folder).resolve()
        for protected in (self.folder.parent, self.repo.root):
            if protected == folder or protected in folder.parents:
                self._error("Choose a folder outside Anki and AnkiSync storage.")
                return None
        return folder

    def _reveal(self, path):
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            QMessageBox.information(self, "Copy saved", str(path))

    def export_version(self):
        item = self.history.currentItem()
        if not item:
            return
        oid = item.data(Qt.ItemDataRole.UserRole)
        parent = self._destination()
        if parent:
            self._run(lambda: self.repo.export(oid, parent), self._reveal, self.export, "Exporting…")

    def view_changes(self):
        from .compare_ui import ChangesDialog

        row = self.history.currentRow()
        if row < 0:
            return
        dialog = ChangesDialog(self, self.rows, row)
        restored = dialog.exec()
        if restored:
            tooltip("Note restored. Use Edit → Undo to revert.", parent=self)
        if dialog.backup_attempted:
            self._run(self.repo.history, self._populate)
        dialog.deleteLater()

    def download_remote(self):
        name = self._repo_name()
        parent = self._destination() if name else None
        if parent:
            def done(path):
                self._remember(name)
                self.notice.setText("Copy downloaded and verified.")
                self._reveal(path)

            def choose(branches):
                branch = (branches or ["main"])[0]
                if len(branches) > 1:
                    branch, chosen = QInputDialog.getItem(
                        self, "Download Copy", "Each computer has its own backups. Choose one:", branches, 0, False)
                    if not chosen:
                        return
                self._run(lambda: self.repo.download(name, parent, branch), done, self.download, "Downloading…")

            self._run(lambda: self.repo.backups(name), choose, self.download, "Connecting…")

    def open_storage(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.repo.root)))

    def reject(self):
        if self.busy:
            return
        if self.pages.currentWidget() != self.home:
            self.go_home()
        else:
            super().reject()

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
        else:
            self.go_home()
            super().closeEvent(event)


def show_panel():
    if not mw.col or not mw.pm.name:
        showWarning("Open an Anki profile first.")
        return
    panel = Panel()
    panel.exec()
    panel.deleteLater()


def install():
    action = QAction("AnkiSync…", mw)
    action.triggered.connect(show_panel)
    mw.form.menuTools.addAction(action)
    mw.addonManager.setConfigAction(__name__, show_panel)
    service.install()
