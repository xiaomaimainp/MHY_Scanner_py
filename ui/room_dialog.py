"""
直播间管理界面 + 历史下拉项状态灯（参考 ErYouScanner LiveRoomItemDelegate）
"""
from typing import Dict, List, Tuple
import re

from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QTableView, QTableWidget, QTableWidgetItem,
    QPushButton, QLabel, QComboBox, QLineEdit, QMessageBox, QHeaderView,
    QAbstractItemView, QStyledItemDelegate, QStyle, QApplication,
)
from PyQt6.QtCore import (
    Qt, QThread, pyqtSignal, QObject, QAbstractTableModel, QModelIndex, QSize, QRect,
)
from PyQt6.QtGui import (
    QPainter, QColor, QFont, QFontMetrics, QBrush,
)

from core.config import ConfigManager
from core.logger import gui_log
from scanner import (
    LivePlatform, fetch_room_detail,
    normalize_room_input, detect_live_platform,
)


# ── 状态灯绘制常量 ──
STATUS_LIVE_TEXT = "● 直播中"
STATUS_OFFLINE_TEXT = "○ 未开播"
STATUS_LIVE_BG = QColor("#dcfce7")
STATUS_LIVE_FG = QColor("#16a34a")
STATUS_OFFLINE_BG = QColor("#f1f5f9")
STATUS_OFFLINE_FG = QColor("#64748b")


class RoomItemDelegate(QStyledItemDelegate):
    """历史下拉项：状态灯 + 平台徽章 + 房间号/标题（参考 ErYouScanner）"""

    def __init__(self, parent=None):
        super().__init__(parent)

    def sizeHint(self, option, index) -> QSize:
        return QSize(240, 42)

    def paint(self, painter: QPainter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        rect = option.rect
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        bg = QColor("#e8f4f2") if selected else QColor("#ffffff")
        painter.fillRect(rect, bg)
        painter.setPen(QColor("#edf0f2"))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())

        room_id = str(index.data(Qt.ItemDataRole.UserRole) or "")
        platform = int(index.data(Qt.ItemDataRole.UserRole + 1) or 0)
        is_live = bool(index.data(Qt.ItemDataRole.UserRole + 2))
        title = str(index.data(Qt.ItemDataRole.UserRole + 3) or "")
        uname = str(index.data(Qt.ItemDataRole.UserRole + 4) or "")

        x = rect.left() + 8
        top = rect.top() + 6

        # 平台徽章
        if platform == int(LivePlatform.BiliBili):
            tag_text, tag_bg, tag_fg = "bilibili", QColor("#e5f4fb"), QColor("#00aeec")
        else:
            tag_text, tag_bg, tag_fg = "抖音", QColor("#fee7eb"), QColor("#fe2c55")
        f_tag = QFont()
        f_tag.setPixelSize(11)
        f_tag.setBold(True)
        painter.setFont(f_tag)
        fm_tag = QFontMetrics(f_tag)
        tag_w = fm_tag.horizontalAdvance(tag_text) + 8
        tag_rect = QRect(x, top, tag_w, 16)
        painter.setBrush(tag_bg)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(tag_rect, 3, 3)
        painter.setPen(tag_fg)
        painter.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, tag_text)
        x += tag_w + 6

        # 状态灯
        status_text = STATUS_LIVE_TEXT if is_live else STATUS_OFFLINE_TEXT
        status_bg = STATUS_LIVE_BG if is_live else STATUS_OFFLINE_BG
        status_fg = STATUS_LIVE_FG if is_live else STATUS_OFFLINE_FG
        f_status = QFont()
        f_status.setPixelSize(11)
        painter.setFont(f_status)
        fm_status = QFontMetrics(f_status)
        status_w = fm_status.horizontalAdvance(status_text) + 8
        status_rect = QRect(x, top, status_w, 16)
        painter.setBrush(status_bg)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(status_rect, 3, 3)
        painter.setPen(status_fg)
        painter.drawText(status_rect, Qt.AlignmentFlag.AlignCenter, status_text)

        # 第二行：房间号 + 标题/主播
        f_line = QFont()
        f_line.setPixelSize(11)
        painter.setFont(f_line)
        painter.setPen(QColor("#6b7280"))
        info_text = f"ID: {room_id}"
        if uname:
            info_text += f" · {uname}"
        if title:
            info_text += f" · {title}"
        fm = QFontMetrics(f_line)
        elided = fm.elidedText(info_text, Qt.TextElideMode.ElideRight, rect.width() - 16)
        painter.drawText(QRect(rect.left() + 8, rect.top() + 24, rect.width() - 16, 14),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)
        painter.restore()


class StatusCheckWorker(QObject):
    """后台批量查询直播间状态"""
    finished = pyqtSignal(dict)  # key -> {is_live,title,uname}

    def __init__(self, targets: List[Tuple[int, str]]):
        super().__init__()
        self.targets = targets

    def run(self):
        results: Dict[str, dict] = {}
        for platform, room_id in self.targets:
            key = ConfigManager.room_key(platform, room_id)
            results[key] = fetch_room_detail(LivePlatform(platform), room_id)
        self.finished.emit(results)


class RoomTableModel(QAbstractTableModel):
    """房间管理表格数据模型"""
    HEADERS = ["状态", "平台", "房间号 / 链接", "标题", "主播"]

    def __init__(self, config: ConfigManager, parent=None):
        super().__init__(parent)
        self.config = config
        self.rows: List[Tuple[int, str]] = []

    def reload(self):
        self.beginResetModel()
        self.rows = []
        for rid in self.config.config.get_room_history(0):
            self.rows.append((0, rid))
        for rid in self.config.config.get_room_history(1):
            self.rows.append((1, rid))
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return len(self.rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or index.row() >= len(self.rows):
            return None
        platform, room_id = self.rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            detail = self.config.get_room_detail(platform, room_id)
            if index.column() == 0:
                return STATUS_LIVE_TEXT if detail.get("is_live") else STATUS_OFFLINE_TEXT
            if index.column() == 1:
                return "抖音" if platform == 0 else "BiliBili"
            if index.column() == 2:
                return room_id
            if index.column() == 3:
                return detail.get("title", "")
            if index.column() == 4:
                return detail.get("uname", "")
        if role == Qt.ItemDataRole.ForegroundRole and index.column() == 0:
            detail = self.config.get_room_detail(platform, room_id)
            return QBrush(STATUS_LIVE_FG if detail.get("is_live") else STATUS_OFFLINE_FG)
        if role == Qt.ItemDataRole.TextAlignmentRole:
            # 状态/平台/房间号居中；标题与主播内容较长，左对齐 + 内边距更易读
            if index.column() in (0, 1, 2):
                return Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter
            return Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
        return None

    def room_at(self, row: int) -> Tuple[int, str]:
        return self.rows[row]


class RoomManagerDialog(QDialog):
    """直播间管理：增删改房间号/链接，刷新开播状态"""

    def __init__(self, config: ConfigManager, parent=None):
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("直播间管理")
        self.setMinimumSize(620, 400)
        self._worker_thread = None
        self._init_ui()
        self.model.reload()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        tip = QLabel("支持直接粘贴完整链接或分享文案；添加时自动识别平台并提取房间号。状态需要点击「刷新状态」更新。")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        self.table = QTableView()
        self.model = RoomTableModel(self.config, self)
        self.table.setModel(self.model)
        self.table.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        self.table.setStyleSheet("QTableView::item { padding: 0 6px; }")
        layout.addWidget(self.table)

        # 添加区
        add_layout = QHBoxLayout()
        self.platform_combo = QComboBox()
        self.platform_combo.addItems(["自动识别", "抖音", "BiliBili"])
        add_layout.addWidget(QLabel("平台:"))
        add_layout.addWidget(self.platform_combo)
        self.input_edit = QLineEdit()
        self.input_edit.setPlaceholderText("房间号或完整链接")
        self.input_edit.returnPressed.connect(self.add_room)
        add_layout.addWidget(self.input_edit)
        self.btn_add = QPushButton("添加")
        self.btn_add.clicked.connect(self.add_room)
        add_layout.addWidget(self.btn_add)
        layout.addLayout(add_layout)

        # 操作区
        op_layout = QHBoxLayout()
        self.btn_refresh = QPushButton("刷新状态")
        self.btn_refresh.clicked.connect(self.refresh_status)
        op_layout.addWidget(self.btn_refresh)
        self.btn_set_current = QPushButton("设为当前直播间")
        self.btn_set_current.clicked.connect(self.set_current_room)
        op_layout.addWidget(self.btn_set_current)
        self.btn_delete = QPushButton("删除选中")
        self.btn_delete.clicked.connect(self.delete_room)
        op_layout.addWidget(self.btn_delete)
        op_layout.addStretch()
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        op_layout.addWidget(btn_close)
        layout.addLayout(op_layout)

    def add_room(self):
        raw = self.input_edit.text().strip()
        if not raw:
            QMessageBox.warning(self, "提示", "请输入房间号或链接")
            return
        detected = detect_live_platform(raw)
        choice = self.platform_combo.currentIndex()
        platform = detected if choice == 0 else LivePlatform(choice - 1)
        if platform is None:
            platform = LivePlatform(0)
        room_id = normalize_room_input(raw, platform)
        if not room_id:
            QMessageBox.warning(self, "提示", "无法解析房间号，请检查输入")
            return
        self.config.update_last_platform(int(platform))
        self.config.update_last_room_id(room_id)
        self.config.update_room_history(int(platform), room_id)
        self.input_edit.clear()
        self.model.reload()
        gui_log(f"已添加直播间: {platform.name} {room_id}")

    def delete_room(self):
        row = self.table.currentIndex().row()
        if row < 0:
            QMessageBox.warning(self, "提示", "请先选中一个直播间")
            return
        platform, room_id = self.model.room_at(row)
        reply = QMessageBox.question(self, "确认删除", f"确定删除 {room_id} 吗？")
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.config.remove_room(int(platform), room_id)
        self.model.reload()
        gui_log(f"已删除直播间: {room_id}")

    def set_current_room(self):
        row = self.table.currentIndex().row()
        if row < 0:
            QMessageBox.warning(self, "提示", "请先选中一个直播间")
            return
        platform, room_id = self.model.room_at(row)
        self.config.update_last_platform(int(platform))
        self.config.update_last_room_id(room_id)
        QMessageBox.information(self, "提示", f"已将 {room_id} 设为当前直播间")

    def refresh_status(self):
        if self._worker_thread and self._worker_thread.isRunning():
            QMessageBox.information(self, "提示", "状态刷新正在进行中")
            return
        targets = [(int(p), rid) for p, rid in self.model.rows]
        if not targets:
            return
        self.btn_refresh.setEnabled(False)
        self.btn_refresh.setText("刷新中…")
        self._worker_thread = QThread(self)
        self.worker = StatusCheckWorker(targets)
        self.worker.moveToThread(self._worker_thread)
        self._worker_thread.started.connect(self.worker.run)
        self.worker.finished.connect(self._on_status_finished)
        self.worker.finished.connect(self._worker_thread.quit)
        self._worker_thread.finished.connect(self._worker_thread.deleteLater)
        self._worker_thread.start()

    def _on_status_finished(self, results: dict):
        for key, detail in results.items():
            self.config.update_room_detail_by_key(key, detail)
        self.model.reload()
        self.btn_refresh.setEnabled(True)
        self.btn_refresh.setText("刷新状态")
        gui_log(f"已刷新 {len(results)} 个直播间状态")
