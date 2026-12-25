"""Anki 25.02.7 / Qt 6 integration. All access to mw stays on the UI thread."""

from __future__ import annotations

import hashlib
from pathlib import Path

from aqt import appVersion, gui_hooks, mw
from aqt.qt import (
    QAction, QColor, QDesktopServices, QDialog, QFileDialog, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPainter, QPalette, QPen,
    QPixmap, QPushButton, QRectF, Qt, QTreeWidget, QTreeWidgetItem, QUrl, QVBoxLayout,
)
from aqt.utils import showWarning

from .repository import Repository, github_repo
from .snapshot import VERSION, BackupError, Source, addon_inventory

_syncing = False


def _sync_start():
    global _syncing
    _syncing = True


def _sync_finish():
    global _syncing
    _syncing = False


def _emblem():
    pix = QPixmap(96, 96)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#2365DB"))
    p.drawRoundedRect(QRectF(0, 0, 96, 96), 24, 24)
    pen = QPen(QColor("#A8CCFF"), 5)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.drawLine(22, 61, 47, 75)
    p.drawLine(47, 75, 74, 61)
    p.drawLine(22, 47, 47, 61)
    p.drawLine(47, 61, 74, 47)
    pen.setColor(QColor("#FFFFFF"))
    p.setPen(pen)
    for start, end in [((22, 33), (47, 19)), ((47, 19), (74, 33)),
                       ((74, 33), (47, 47)), ((47, 47), (22, 33))]:
        p.drawLine(*start, *end)
    p.end()
    pix.setDevicePixelRatio(2)
    return pix


def _label(text, role=""):
    widget = QLabel()
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setText(text)
    widget.setObjectName(role)
    return widget


def _button(text, callback, role=""):
    button = QPushButton(text)
    button.setObjectName(role)
    button.setAutoDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.clicked.connect(callback)
    return button


def _row(layout, *parts):
    row = QHBoxLayout()
    row.setSpacing(10)
    for part in parts:
        if part is None:
            row.addStretch()
        else:
            row.addWidget(part)
    layout.addLayout(row)


def _theme(dark):
    bg, panel, ink, sub, line, selected, accent = (
        ("#20232A", "#2A2E36", "#F1F4FC", "#B3BFD4", "#404750", "#203E68", "#96BCFF")
        if dark else ("#F7F9FC", "#FFFFFF", "#182538", "#54657C", "#DCE3EE", "#E7F0FF", "#1756BB")
    )
    return f"""
    QDialog#AnkiSync {{background:{bg};}}
    QLabel {{background:transparent;color:{ink};font-size:14px;}}
    QLabel#title {{font-size:24px;font-weight:700;}}
    QLabel#heading {{font-size:16px;font-weight:600;}}
    QLabel#hint, QLabel#status {{font-size:13px;color:{sub};}}
    QLabel#profile {{font-size:13px;color:{accent};background:{selected};border-radius:12px;padding:6px 12px;}}
    QPushButton, QLineEdit, QTreeWidget {{
        background:{panel};color:{ink};font-size:14px;border-radius:8px;border:1px solid {line};
    }}
    QPushButton {{padding:7px 15px;min-height:18px;}}
    QPushButton:hover, QLineEdit:focus {{border-color:{accent};}}
    QPushButton:pressed {{background:{selected};}}
    QPushButton#primary {{background:#205ECC;color:white;border-color:#205ECC;font-weight:600;}}
    QPushButton#primary:hover {{background:#174DAF;}}
    QPushButton#link {{background:transparent;border:0;color:{accent};padding:3px;}}
    QPushButton:disabled, QPushButton#primary:disabled {{color:{sub};background:{bg};border-color:{line};}}
    QLineEdit {{padding:9px 12px;selection-background-color:#2761B8;}}
    QTreeWidget {{outline:none;padding:0px;font-size:13px;}}
    QTreeWidget::item {{height:34px;padding:0 8px;border:0;}}
    QTreeWidget::item:selected {{background:{selected};color:{accent};}}
    QHeaderView::section {{background:{panel};color:{sub};font-size:12px;font-weight:500;
        border:0;border-bottom:1px solid {line};padding:8px;}}
    """


class Panel(QDialog):
    def __init__(self):
        super().__init__(mw)
        self.busy = False
        self.profile = mw.pm.name
        self.folder = Path(mw.pm.profileFolder()).resolve()
        self.key = hashlib.sha256(str(self.folder).encode()).hexdigest()[:16]
        self.repo = Repository(self.folder.parent.parent / "AnkiSync" / self.key)
        self.setWindowTitle("AnkiSync")
        self.setObjectName("AnkiSync")
        self.setMinimumWidth(666)
        self.resize(740, 560)
        self.setStyleSheet(_theme(self.palette().color(QPalette.ColorRole.Window).lightness() < 128))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 23, 26, 20)
        layout.setSpacing(12)
        logo = QLabel()
        logo.setPixmap(_emblem())
        badge = _label(self.profile, "profile")
        badge.setMaximumWidth(290)
        badge.setFixedHeight(29)
        badge.setToolTip(self.profile)
        _row(layout, logo, _label("AnkiSync", "title"), _label("v" + VERSION, "hint"), None, badge)
        layout.addSpacing(4)
        self.local = _button("创建本地备份", self.save_local, "primary")
        _row(layout, _label("本地备份", "heading"), None, self.local)
        layout.addWidget(_label("包含学习数据库、媒体文件、插件清单和校验信息。仅备份当前账户。", "hint"))

        self.history = QTreeWidget()
        self.history.setRootIsDecorated(False)
        self.history.setUniformRowHeights(True)
        self.history.setHeaderLabels(["备份时间", "备份内容", "版本"])
        self.history.setColumnCount(3)
        self.history.setMinimumHeight(141)
        header = self.history.header()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setStretchLastSection(False)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setMinimumSectionSize(94)
        self.history.itemSelectionChanged.connect(self._update_buttons)
        self.empty = _label("还没有本地版本。点击「创建本地备份」开始。", "hint")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        overlay = QVBoxLayout(self.history.viewport())
        overlay.addWidget(self.empty)
        layout.addWidget(self.history, 1)
        self.export = _button("导出所选版本…", self.export_version)
        self.open_folder = _button("打开本地存储位置", self.open_storage, "link")
        _row(layout, self.open_folder, None, self.export)
        layout.addSpacing(6)
        _row(layout, _label("GitHub 私有仓库", "heading"), None, _label("SSH  ·  main", "hint"))
        self.remote = QLineEdit()
        self.remote.setPlaceholderText("可选，填写 用户名/仓库名 或粘贴 GitHub 仓库地址")
        self.remote.setClearButtonEnabled(True)
        self.remote.setAccessibleName("GitHub 私有仓库")
        config = mw.addonManager.getConfig(__name__) or {}
        self.remote.setText(config.get("repositories", {}).get(self.key, ""))
        self.remote.textChanged.connect(self._update_buttons)
        layout.addWidget(self.remote)
        self.download = _button("下载副本…", self.download_remote)
        self.push = _button("备份并推送", self.push_backup, "primary")
        _row(layout, _label("下载和导出只写入新目录，不覆盖当前账户。", "hint"), None, self.download, self.push)
        layout.addSpacing(3)
        self.status = _label("", "status")
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status.setMinimumWidth(490)
        self.close_btn = _button("关闭", self.reject)
        _row(layout, self.status, None, self.close_btn)
        self._run("正在读取本地版本…", self.repo.history, self._loaded)

    def _loaded(self, rows):
        self._populate(rows)
        self.status.setText("就绪 · 仅手动推送，不影响 AnkiWeb。")

    def _populate(self, rows):
        self.history.clear()
        self.empty.setVisible(not rows)
        for oid, date, summary in rows:
            row = QTreeWidgetItem([date.strftime("%Y-%m-%d %H:%M:%S"), summary, oid[:8]])
            row.setData(0, Qt.ItemDataRole.UserRole, oid)
            row.setToolTip(0, date.strftime("%Y-%m-%d %H:%M:%S"))
            row.setToolTip(1, summary)
            row.setToolTip(2, oid)
            self.history.addTopLevelItem(row)
        if rows:
            self.history.setCurrentItem(self.history.topLevelItem(0))

    def _update_buttons(self):
        available = not self.busy
        self.local.setEnabled(available)
        self.export.setEnabled(available and bool(self.history.selectedItems()))
        self.open_folder.setEnabled(available and self.repo.root.is_dir())
        self.remote.setEnabled(available)
        self.close_btn.setEnabled(available)
        self.push.setEnabled(available and bool(self.remote.text().strip()))
        self.download.setEnabled(self.push.isEnabled())

    def _run(self, text, worker, completed, collection=False):
        self.busy = True
        self._update_buttons()
        self.status.setText(text)

        def done(future):
            self.busy = False
            try:
                completed(future.result())
            except Exception as exc:
                self.status.setText("操作未完成，请检查提示后重试。")
                self._error(str(exc))
            finally:
                self._update_buttons()

        mw.taskman.run_in_background(worker, on_done=done, uses_collection=collection)

    def _error(self, text):
        msg = QMessageBox(self)
        msg.setWindowTitle("AnkiSync")
        msg.setTextFormat(Qt.TextFormat.PlainText)
        msg.setIcon(QMessageBox.Icon.Warning)
        msg.setText(text)
        msg.exec()

    def _remember(self, name):
        self.remote.setText(name)
        config = mw.addonManager.getConfig(__name__) or {}
        config.setdefault("repositories", {})[self.key] = name
        mw.addonManager.writeConfig(__name__, config)

    def _repo_name(self):
        try:
            return github_repo(self.remote.text())
        except BackupError as exc:
            self._error(str(exc))
            return None

    def _save(self, name=""):
        if (_syncing or mw.media_syncer.is_syncing() or not mw.col or
                self.profile != mw.pm.name or self.folder != Path(mw.pm.profileFolder()).resolve()):
            self._error("请等 Anki 同步完成，确认当前账户后重试。")
            return
        source = Source(Path(mw.pm.collectionPath()), Path(mw.col.media.dir()), self.profile,
                        appVersion, addon_inventory(mw.addonManager.all_addon_meta()))
        repo = self.repo

        def worker():
            oid, _, created = repo.save(source)
            return oid, created, repo.history()

        def done(result):
            oid, created, rows = result
            self._populate(rows)
            self.status.setText(("已创建本地备份 " if created else "内容未变化，沿用版本 ") + oid[:8])
            if name:
                self._upload(name, oid)

        self._run("正在生成快照并校验数据库和媒体…", worker, done, collection=True)

    def save_local(self):
        self._save()

    def push_backup(self):
        name = self._repo_name()
        if not name:
            return
        choice = QMessageBox.question(
            self, "确认推送到 GitHub",
            f"将「{self.profile}」的四项数据及本地备份历史推送到 {name} 的 main 分支。\n\n"
            "备份含卡片内容、媒体和复习记录，仓库内的文件未加密。请确认这是你有权使用的专用私有仓库。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        if choice == QMessageBox.StandardButton.Yes:
            self._save(name)

    def _upload(self, name, oid):
        repo = self.repo

        def upload():
            try:
                repo.push(name, oid)
            except Exception as exc:
                raise BackupError(f"本地版本 {oid[:8]} 已保存。推送未完成。\n{exc}") from exc

        def completed(_result):
            self._remember(name)
            self.status.setText(f"已推送 {oid[:8]} 至 {name} · main")

        self._run("本地备份已保存，正在检查仓库并推送…", upload, completed)

    def _destination(self):
        folder = QFileDialog.getExistingDirectory(self, "选择存放副本的上级目录", str(Path.home()))
        if not folder:
            return None
        folder = Path(folder).resolve()
        for protected in (self.folder.parent, self.repo.root):
            if protected == folder or protected in folder.parents:
                self._error("请选择 Anki 数据目录和本地历史库之外的位置。")
                return None
        return folder

    def _reveal(self, path):
        self.status.setText("校验通过，副本已保存至 " + str(path))
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def export_version(self):
        item = self.history.currentItem()
        if not item:
            return
        oid = item.data(0, Qt.ItemDataRole.UserRole)
        parent = self._destination()
        if parent:
            self._run("正在导出并校验所选版本…", lambda: self.repo.export(oid, parent), self._reveal)

    def download_remote(self):
        name = self._repo_name()
        parent = self._destination() if name else None
        if parent:
            def done(path):
                self._remember(name)
                self._reveal(path)
            self._run("正在下载并校验远程最新版本…", lambda: self.repo.download(name, parent), done)

    def open_storage(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.repo.root)))

    def reject(self):
        if not self.busy:
            super().reject()

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
        else:
            super().closeEvent(event)


def show_panel():
    if not mw.col or not mw.pm.name:
        showWarning("请先打开一个 Anki 账户。")
        return
    panel = Panel()
    panel.exec()
    panel.deleteLater()


def install():
    action = QAction("AnkiSync · 备份与历史…", mw)
    action.triggered.connect(show_panel)
    mw.form.menuTools.addAction(action)
    mw.addonManager.setConfigAction(__name__, show_panel)
    gui_hooks.sync_will_start.append(_sync_start)
    gui_hooks.sync_did_finish.append(_sync_finish)
