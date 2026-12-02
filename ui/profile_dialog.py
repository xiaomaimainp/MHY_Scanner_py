"""平台账号信息弹窗：展示自己抖音/B站的头像、用户ID与编号。"""
import requests
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QGroupBox,
)
from PyQt6.QtCore import Qt, QThread, QObject, pyqtSignal
from PyQt6.QtGui import QPixmap

from core.config import ConfigManager
from core.logger import platform_log, LogLevel
from core.user_profile import fetch_profile, UA
from ui import theme


class _ProfileWorker(QObject):
    """后台查询单个平台账号信息 + 头像字节。"""

    finished = pyqtSignal(int, dict, bytes)

    def __init__(self, platform: int, parent=None):
        super().__init__(parent)
        self.platform = platform

    def run(self):
        profile = fetch_profile(self.platform)
        avatar_bytes = b""
        if profile.get("ok") and profile.get("avatar"):
            try:
                resp = requests.get(
                    profile["avatar"], headers={"User-Agent": UA}, timeout=10
                )
                if resp.ok:
                    avatar_bytes = resp.content
                else:
                    platform_log(f"头像下载失败: HTTP {resp.status_code}", LogLevel.WARN)
            except Exception as e:
                platform_log(f"头像下载失败: {e}", LogLevel.WARN)
        self.finished.emit(self.platform, profile, avatar_bytes)


class ProfileDialog(QDialog):
    """查看两个平台的自己账号信息；打开即刷新，失败则显示上次缓存。"""

    PLATFORM_NAMES = {0: "抖音", 1: "B站"}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("我的平台账号")
        self.setMinimumSize(380, 360)
        self.resize(420, 400)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        self._cards: dict[int, tuple] = {}
        for platform in (0, 1):
            group = QGroupBox(self.PLATFORM_NAMES[platform])
            row = QHBoxLayout(group)
            row.setContentsMargins(10, 10, 10, 10)
            row.setSpacing(12)

            avatar = QLabel()
            avatar.setFixedSize(64, 64)
            avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
            avatar.setPixmap(self._default_avatar(platform))
            row.addWidget(avatar, 0, Qt.AlignmentFlag.AlignVCenter)

            info = QVBoxLayout()
            info.setSpacing(4)
            name = QLabel("正在获取...")
            name.setFont(theme.app_font(theme.FS_TITLE, bold=True))
            uid = QLabel("")
            number = QLabel("")
            for label in (uid, number):
                label.setStyleSheet(f"color: {theme.TEXT_MUTED};")
            info.addWidget(name)
            info.addWidget(uid)
            info.addWidget(number)
            row.addLayout(info, 1)
            self._cards[platform] = (avatar, name, uid, number)
            layout.addWidget(group)

        layout.addStretch()
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        refresh_btn = QPushButton("刷新信息")
        refresh_btn.clicked.connect(self.refresh)
        btn_row.addWidget(refresh_btn)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        self._threads: list[QThread] = []
        self._workers: list[QObject] = []
        self.refresh()

    @staticmethod
    def _default_avatar(platform: int) -> QPixmap:
        return theme.round_pixmap(
            theme.platform_pixmap(platform == 1, 64), 64, 10
        )

    def refresh(self):
        for platform in (0, 1):
            cached = ConfigManager().get_platform_profile(platform)
            if cached:
                self._render(platform, cached)

            thread = QThread(self)
            worker = _ProfileWorker(platform)
            worker.moveToThread(thread)
            thread.started.connect(worker.run)
            worker.finished.connect(self._on_profile_finished)
            worker.finished.connect(thread.quit)
            thread.finished.connect(thread.deleteLater)
            # 必须持有引用，否则局部变量出栈被 GC，跨线程信号丢失
            thread.finished.connect(
                lambda t=thread: self._threads.remove(t) if t in self._threads else None
            )
            thread.finished.connect(
                lambda w=worker: self._workers.remove(w) if w in self._workers else None
            )
            self._threads.append(thread)
            self._workers.append(worker)
            thread.start()

            avatar, name, _, _ = self._cards[platform]
            avatar.setPixmap(self._default_avatar(platform))
            name.setText("正在获取...")

    def _on_profile_finished(self, platform: int, profile: dict, avatar_bytes: bytes):
        if profile.get("ok"):
            cached = {k: v for k, v in profile.items() if k != "avatar_bytes"}
            try:
                ConfigManager().update_platform_profile(platform, cached)
                platform_log(f"{self.PLATFORM_NAMES[platform]}账号信息已缓存", LogLevel.DEBUG)
            except Exception as e:
                platform_log(f"账号信息缓存失败: {e}", LogLevel.WARN)
        self._render(platform, profile, avatar_bytes)

    def _render(self, platform: int, profile: dict, avatar_bytes: bytes = b""):
        avatar, name, uid, number = self._cards[platform]
        if not profile.get("ok"):
            name.setText("未登录")
            uid.setText(profile.get("error", ""))
            number.setText("")
            return
        name.setText(profile.get("name") or "（无昵称）")
        name.setToolTip(name.text())
        uid.setText(f"用户ID: {profile.get('id', '')}")
        number.setText(
            f"{'抖音号' if platform == 0 else '编号'}: {profile.get('number', '')}"
        )
        if avatar_bytes:
            pix = QPixmap()
            if pix.loadFromData(avatar_bytes):
                avatar.setPixmap(theme.round_pixmap(pix, 64, 10))

    def closeEvent(self, event):
        for thread in list(self._threads):
            thread.quit()
            thread.wait(1000)
        super().closeEvent(event)
