"""平台账号信息弹窗：展示自己抖音/B站的头像、用户ID与编号。"""
import requests
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QGroupBox,
    QMessageBox,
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
    """查看两个平台的自己账号信息；打开即刷新，失败则清掉旧缓存并显示未登录。"""

    PLATFORM_NAMES = {0: "抖音", 1: "B站"}

    # 通知主窗口关掉可能残留的抖音登录 WebView（对齐 Rust cancel_douyin_qr）
    logout_requested = pyqtSignal(int)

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

            # 对齐 Rust ProfileDialog 的 LogOut 按钮：注销该平台 Cookie，回到游客态
            logout_btn = QPushButton("注销")
            logout_btn.setToolTip(f"注销{self.PLATFORM_NAMES[platform]} Cookie（回到游客态）")
            logout_btn.clicked.connect(lambda _checked=False, p=platform: self._on_logout(p))
            row.addWidget(logout_btn, 0, Qt.AlignmentFlag.AlignVCenter)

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
        cfg = ConfigManager()
        name = self.PLATFORM_NAMES[platform]
        if profile.get("ok"):
            cached = {k: v for k, v in profile.items() if k != "avatar_bytes"}
            try:
                cfg.update_platform_profile(platform, cached)
                platform_log(f"{name}账号信息已缓存", LogLevel.DEBUG)
            except Exception as e:
                platform_log(f"账号信息缓存失败: {e}", LogLevel.WARN)
        else:
            # 对齐 Rust：失败/未登录必须清掉旧缓存，否则注销或 Cookie 过期后
            # 界面还显示上一次的账号，点「刷新信息」看起来像没反应。
            try:
                cfg.clear_platform_profile(platform)
                platform_log(f"{name}账号信息获取失败，已清除旧缓存", LogLevel.DEBUG)
            except Exception as e:
                platform_log(f"清除账号信息缓存失败: {e}", LogLevel.WARN)
        self._render(platform, profile, avatar_bytes)

    def _on_logout(self, platform: int):
        """注销单个平台 Cookie（对齐 Rust logout_account）。"""
        name = self.PLATFORM_NAMES[platform]
        reply = QMessageBox.question(
            self,
            "注销确认",
            f"确定要注销{name} Cookie 吗？\n注销后将回到游客态，需要重新扫码登录。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        cfg = ConfigManager()
        try:
            cfg.clear_platform_cookie(platform)
            cfg.clear_platform_profile(platform)
            # 抖音还要关掉可能残留的登录 WebView：off-the-record profile 随它一起销毁，
            # 下次刷新二维码会拿到全新 cookie store，不会用旧 sessionid 秒退。
            if platform == 0:
                self.logout_requested.emit(platform)
            platform_log(f"{name} Cookie 已清除，已回到游客态", LogLevel.INFO)
        except Exception as e:
            platform_log(f"注销{name} Cookie 失败: {e}", LogLevel.ERROR)
            QMessageBox.warning(self, "注销失败", str(e))
            return
        # 立刻重拉一次，界面应显示「未登录」而不是旧账号
        self.refresh()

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
