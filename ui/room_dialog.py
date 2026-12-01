"""
直播间历史下拉项：头像 / 平台徽章 / 三态状态灯 / 悬停删除 + 后台状态查询
"""
import threading
from typing import Callable, Dict, List, Optional, Tuple

import requests

from PyQt6.QtWidgets import QStyledItemDelegate, QStyle, QAbstractItemView, QComboBox, QToolTip
from PyQt6.QtCore import (
    Qt, QEvent, pyqtSignal, QObject, QSize, QRect, QPoint,
)
from PyQt6.QtGui import (
    QPainter, QColor, QCursor, QFont, QFontMetrics, QMouseEvent, QContextMenuEvent,
    QPen, QPixmap, QPalette,
)

from core.config import ConfigManager
from scanner import LivePlatform, fetch_room_detail
from .theme import (
    BORDER, BORDER_STRONG, TEXT, TEXT_MUTED, TEXT_SUBTLE,
    DANGER, DANGER_SOFT, STATUS_STYLES, platform_pixmap, round_pixmap,
    app_font, FONT_FAMILY_NUM, FS_CAPTION, FS_LABEL, FS_BODY, FS_DISPLAY,
)

# 下拉项里 avatar_url 存在该角色（+7）
AVATAR_URL_ROLE = Qt.ItemDataRole.UserRole + 7


def fetch_avatar_bytes(url: str, platform: int) -> bytes:
    """下载直播间主播头像；失败返回空字节，由调用方回退到平台默认图标。"""
    if not url:
        return b""
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Referer": "https://live.bilibili.com/" if platform == int(LivePlatform.BiliBili)
                else "https://live.douyin.com/",
            },
            timeout=8,
        )
        return resp.content if resp.ok else b""
    except Exception:
        return b""


class RoomItemDelegate(QStyledItemDelegate):
    """历史下拉项：头像 + 主播名/状态灯/平台徽章 + 标题 + 房间号 + 悬停删除"""

    deleteRequested = pyqtSignal(int)

    ROW_WIDTH = 360          # 对应「预览_下拉360px.png」的设计宽度
    ROW_HEIGHT = 72
    AVATAR = 40
    PAD = 10

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pressed_row = -1
        # Callable[[platform, room_id, avatar_url], Optional[QPixmap]]
        self.avatar_provider: Optional[Callable[[int, str, str], Optional[QPixmap]]] = None
        if isinstance(parent, QAbstractItemView):
            viewport = parent.viewport()
            if viewport is not None:
                viewport.setMouseTracking(True)
                # QComboBox 的弹窗自己吞掉了鼠标事件，editorEvent 收不到，只能挂在视口上
                viewport.installEventFilter(self)

    def eventFilter(self, obj, event):
        """拦截删除键上的按下/抬起：避免被弹窗当成「选中该项」而直接关闭。"""
        view = self.parent()
        if isinstance(view, QAbstractItemView) and obj is view.viewport():
            etype = event.type()
            if etype in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
                # 只有左键才算删除；右键/中键必须放行（否则右键任意位置都会删历史）
                if event.button() != Qt.MouseButton.LeftButton:
                    return False
                pos = event.position().toPoint()
                index = view.indexAt(pos)
                if index.isValid():
                    rect = view.visualRect(index)
                    # 绘制时 rect 做了 adjusted(4,3,-4,-3)，命中区必须用同一矩形
                    rect = rect.adjusted(4, 3, -4, -3)
                    btn = self._delete_rect(rect, self._content_right(rect))
                    if btn.contains(pos):
                        if etype == QEvent.Type.MouseButtonPress:
                            self._pressed_row = index.row()
                            self._refresh_view()
                            return True
                        row = index.row()
                        self._pressed_row = -1
                        self._refresh_view()
                        self.deleteRequested.emit(row)
                        return True
                if etype == QEvent.Type.MouseButtonRelease and self._pressed_row != -1:
                    self._pressed_row = -1
                    self._refresh_view()
        return super().eventFilter(obj, event)

    # ── 命中区 ──
    def _content_right(self, rect: QRect) -> int:
        """可视右边界：条目比视口宽时（出现滚动条）不让删除键被裁掉。"""
        view = self.parent()
        if isinstance(view, QAbstractItemView):
            viewport = view.viewport()
            if viewport is not None:
                return min(rect.right(), viewport.width() - 1)
        return rect.right()

    def _delete_rect(self, rect: QRect, right_edge: Optional[int] = None) -> QRect:
        size = 22
        right = rect.right() if right_edge is None else right_edge
        return QRect(
            right - self.PAD - size,
            rect.top() + (rect.height() - size) // 2,
            size, size,
        )

    def _cursor_over_delete(self, btn: QRect) -> bool:
        """光标是否停在删除键上（悬停态由视图的 State_MouseOver 触发重绘）"""
        view = self.parent()
        viewport = view.viewport() if isinstance(view, QAbstractItemView) else None
        if viewport is not None:
            return btn.contains(viewport.mapFromGlobal(QCursor.pos()))
        return False

    def _refresh_view(self):
        view = self.parent()
        if isinstance(view, QAbstractItemView):
            viewport = view.viewport()
            if viewport is not None:
                viewport.update()

    def sizeHint(self, option, index) -> QSize:
        """宽度跟随视口，窄窗口下弹窗不会撑出主界面。"""
        view = self.parent()
        width = self.ROW_WIDTH
        viewport = view.viewport() if isinstance(view, QAbstractItemView) else None
        if viewport is not None:
            width = max(220, viewport.width())
        return QSize(width, self.ROW_HEIGHT)

    def editorEvent(self, event, model, option, index):
        if event is None:
            return super().editorEvent(event, model, option, index)
        rect = option.rect.adjusted(4, 3, -4, -3)
        del_rect = self._delete_rect(rect, self._content_right(rect))
        pos = event.pos() if isinstance(event, (QMouseEvent, QContextMenuEvent)) else None
        event_type = event.type()
        row = index.row()

        if event_type == QEvent.Type.MouseButtonPress:
            if pos is not None and del_rect.contains(pos):
                self._pressed_row = row
                self._refresh_view()
                return True

        if event_type == QEvent.Type.MouseButtonRelease:
            if self._pressed_row == row and pos is not None and del_rect.contains(pos):
                self._pressed_row = -1
                self._refresh_view()
                self.deleteRequested.emit(row)
                return True
            if self._pressed_row == row:
                self._pressed_row = -1
                self._refresh_view()

        if event_type == QEvent.Type.ContextMenu:
            # 右键只吞掉事件，绝不删除：删除只认删除键（见 eventFilter）。
            # 之前用整行 rect 判断，右键任意位置都会误删历史且无确认框。
            return True

        return super().editorEvent(event, model, option, index)

    # ── 绘制 ──
    @staticmethod
    def _pill_left(painter: QPainter, left: int, top: int, text: str,
                   bg: QColor, fg: QColor, pixel_size: int = FS_CAPTION) -> int:
        """从左往右画一个胶囊标签，返回它的右边界。"""
        font = app_font(pixel_size, bold=True)
        painter.setFont(font)
        width = QFontMetrics(font).horizontalAdvance(text) + 12
        rect = QRect(left, top, width, 16)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, 8, 8)
        painter.setPen(fg)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        return rect.right()

    def paint(self, painter: QPainter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        row_rect = option.rect
        row = index.row()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver) or self._pressed_row == row

        # 画布颜色跟随主窗口调色板，避免与界面底色不一致
        window_color = option.palette.color(QPalette.ColorRole.Window)
        painter.fillRect(row_rect, window_color)
        rect = row_rect.adjusted(4, 3, -4, -3)
        if hovered:
            card_bg = window_color.lighter(105)
        else:
            card_bg = window_color
        # 选中态不再染蓝，改为加深描边，保持和主界面同色
        painter.setPen(QPen(QColor(BORDER_STRONG if selected else BORDER), 1))
        painter.setBrush(card_bg)
        painter.drawRoundedRect(rect, 8, 8)

        room_id = str(index.data(Qt.ItemDataRole.UserRole) or "")
        platform = int(index.data(Qt.ItemDataRole.UserRole + 1) or 0)
        is_live = bool(index.data(Qt.ItemDataRole.UserRole + 2))
        title = str(index.data(Qt.ItemDataRole.UserRole + 3) or "")
        uname = str(index.data(Qt.ItemDataRole.UserRole + 4) or "")
        ok_role = index.data(Qt.ItemDataRole.UserRole + 5)
        ok = bool(ok_role) if ok_role is not None else True
        checked_at = str(index.data(Qt.ItemDataRole.UserRole + 6) or "")
        avatar_url = str(index.data(AVATAR_URL_ROLE) or "")

        # ── 头像 ──
        av_size = self.AVATAR
        av_rect = QRect(
            rect.left() + self.PAD,
            rect.top() + (rect.height() - av_size) // 2,
            av_size, av_size,
        )
        pix = self.avatar_provider(platform, room_id, avatar_url) if self.avatar_provider else None
        if pix is None or pix.isNull():
            pix = platform_pixmap(platform == int(LivePlatform.BiliBili), av_size)
        painter.drawPixmap(av_rect.topLeft(), round_pixmap(pix, av_size, 12))

        # ── 删除按钮：三种状态同一 rect，× 统一用 drawText(AlignCenter) 居中 ──
        btn = self._delete_rect(rect, self._content_right(rect))
        pressed = self._pressed_row == row
        over_delete = hovered and self._cursor_over_delete(btn)
        if pressed:
            painter.setBrush(QColor(DANGER))
            painter.setPen(QPen(QColor(DANGER), 1))
            trash_color = QColor("#ffffff")
        elif over_delete:
            painter.setBrush(QColor(DANGER_SOFT))
            painter.setPen(QPen(QColor(DANGER), 1))
            trash_color = QColor(DANGER)
        else:
            painter.setBrush(window_color.lighter(103))
            painter.setPen(QPen(QColor(BORDER_STRONG), 1))
            trash_color = QColor(TEXT_SUBTLE)
        painter.drawRoundedRect(btn, 7, 7)
        painter.setPen(QPen(trash_color, 1.4))
        painter.setFont(app_font(FS_BODY, bold=True))
        painter.drawText(btn, Qt.AlignmentFlag.AlignCenter, "×")

        text_x = av_rect.right() + 12
        right_limit = btn.left() - 10
        line1_top = rect.top() + 8

        # ── 第一行：主播名完整显示，徽章紧跟其后 ──
        name_text = uname or "未知主播"
        f_name = app_font(FS_DISPLAY, bold=True)
        painter.setFont(f_name)
        painter.setPen(QColor(TEXT))
        name_w = QFontMetrics(f_name).horizontalAdvance(name_text)
        painter.drawText(
            QRect(text_x, line1_top - 2, name_w + 2, 20),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            name_text,
        )

        status_state = "unknown" if (not ok or not checked_at) else ("live" if is_live else "offline")
        status_text, status_bg, status_fg, _ = STATUS_STYLES[status_state]
        if platform == int(LivePlatform.BiliBili):
            tag_text, tag_bg, tag_fg = "bilibili", QColor("#e5f4fb"), QColor("#00aeec")
        else:
            tag_text, tag_bg, tag_fg = "抖音", QColor("#fee7eb"), QColor("#fe2c55")
        pill_font = app_font(FS_CAPTION, bold=True)
        fm_pill = QFontMetrics(pill_font)
        tag_w = fm_pill.horizontalAdvance(tag_text) + 12
        status_w = fm_pill.horizontalAdvance(status_text) + 12
        # 徽章靠右对齐到删除键左侧，和预览图一致；主播名仍完整显示
        badge_x = right_limit - (tag_w + 6 + status_w)
        tag_right = self._pill_left(painter, badge_x, line1_top, tag_text, tag_bg, tag_fg)
        self._pill_left(
            painter, tag_right + 6, line1_top, status_text,
            QColor(status_bg), QColor(status_fg),
        )

        # ── 第二行：标题（公告可省略/截断） ──
        title_top = line1_top + 22
        f_title = app_font(FS_LABEL)
        painter.setFont(f_title)
        painter.setPen(QColor(TEXT_SUBTLE))
        title_width = max(30, right_limit - text_x)
        painter.drawText(
            QRect(text_x, title_top, title_width, 16),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            QFontMetrics(f_title).elidedText(title or "（无标题）", Qt.TextElideMode.ElideRight, title_width),
        )

        # ── 第三行：房间号 + 开播/查询时间 ──
        meta_top = line1_top + 44
        meta_h = 14
        f_meta = app_font(FS_LABEL)
        f_num = app_font(FS_LABEL, family=FONT_FAMILY_NUM)
        fm_meta = QFontMetrics(f_meta)
        fm_num = QFontMetrics(f_num)
        painter.setPen(QColor(TEXT_SUBTLE))

        stamp_x = right_limit
        if checked_at:
            stamp = checked_at.replace("T", " ")[5:16]
            label = "更新 "
            label_w = fm_meta.horizontalAdvance(label)
            stamp_w = fm_num.horizontalAdvance(stamp)
            stamp_x = right_limit - label_w - stamp_w
            painter.setFont(f_meta)
            painter.drawText(
                QRect(stamp_x, meta_top, label_w + 2, meta_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label,
            )
            painter.setFont(f_num)
            painter.drawText(
                QRect(stamp_x + label_w, meta_top, stamp_w + 2, meta_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, stamp,
            )

        id_label = "ID: "
        label_w = fm_meta.horizontalAdvance(id_label)
        id_x = text_x + label_w
        room_w = fm_num.horizontalAdvance(room_id)
        painter.setFont(f_meta)
        painter.drawText(
            QRect(text_x, meta_top, label_w + 2, meta_h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, id_label,
        )
        painter.setFont(f_num)
        painter.drawText(
            QRect(id_x, meta_top, room_w + 2, meta_h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, room_id,
        )
        painter.restore()


class RoomCombo(QComboBox):
    """房间号下拉：弹窗左边缘对齐房间输入框，宽度不超过窗口右边界。"""

    def mousePressEvent(self, event):
        """可编辑 combo 点文本区默认不展开下拉；点框内任意位置都打开历史。

        不能用 lineEdit().hasFocus() 判断「首次点击」：Qt 在投递按下事件前
        就已经把焦点给了控件，这个判断恒为 False，下拉永远打不开。
        仍先走 super()，所以输入光标定位和正常打字不受影响。
        """
        if event.button() == Qt.MouseButton.LeftButton and self.isEditable():
            super().mousePressEvent(event)
            if self.count() > 0:
                self.showPopup()
            else:
                QToolTip.showText(
                    self.mapToGlobal(QPoint(0, self.height())),
                    "历史为空：输入房间号后会自动保存", self,
                )
            return
        super().mousePressEvent(event)

    def showPopup(self):
        """弹出 360px 设计宽的下拉；右边缘靠窗口右侧，保证内容不被截断。"""
        host = self.window()
        view = self.view()
        popup_width = RoomItemDelegate.ROW_WIDTH + 18
        if view is not None:
            view.setMinimumWidth(popup_width)
        super().showPopup()
        if host is None:
            return
        popup = view.window() if view is not None else None
        if popup is not None and popup is not host:
            local_x = max(4, host.width() - popup_width - 10)
            local_y = self.mapTo(host, QPoint(0, self.height())).y()
            popup.move(host.mapToGlobal(QPoint(local_x, local_y)))


class StatusCheckWorker(QObject):
    """后台批量查询直播间状态与头像"""
    finished = pyqtSignal(dict, dict)  # key -> detail, key -> avatar_bytes

    def __init__(self, targets: List[Tuple[int, str]]):
        super().__init__()
        self.targets = targets
        self._stop_event = threading.Event()

    def stop(self):
        """请求提前退出：在每个房间查询间隙检查，网络请求本身无法中断。"""
        self._stop_event.set()

    def run(self):
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _fetch_one(platform: int, room_id: str):
            key = ConfigManager.room_key(platform, room_id)
            detail = fetch_room_detail(LivePlatform(platform), room_id)
            avatar_bytes = fetch_avatar_bytes(detail.get("avatar", ""), platform)
            return key, detail, avatar_bytes

        results: Dict[str, dict] = {}
        avatars: Dict[str, bytes] = {}
        workers = min(4, max(1, len(self.targets)))
        # 不用 with：__exit__ 会 shutdown(wait=True) 等所有 future 跑完，
        # stop() 就失去意义。这里显式 wait=False + cancel_futures。
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            futures = [pool.submit(_fetch_one, p, rid) for p, rid in self.targets]
            for fut in as_completed(futures):
                if self._stop_event.is_set():
                    break
                try:
                    key, detail, avatar_bytes = fut.result()
                except Exception:
                    continue
                results[key] = detail
                if avatar_bytes:
                    avatars[key] = avatar_bytes
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if self._stop_event.is_set():
            return
        self.finished.emit(results, avatars)
