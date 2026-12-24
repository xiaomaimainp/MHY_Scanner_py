import os
import sys
import threading
import time

# 支持直接 python ui/main_window.py 运行：把项目根目录加入 sys.path
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime
from urllib.parse import urlparse, parse_qs
from typing import Optional, List, Tuple
from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QTableWidget, QTableWidgetItem,
    QHeaderView, QComboBox, QLineEdit,
    QMenuBar, QMenu, QMessageBox, QAbstractItemView,
    QInputDialog, QApplication, QStyledItemDelegate,
    QStyle, QStyleOptionViewItem, QDialog, QTextEdit, QSizePolicy,
    QFrame, QToolButton,
)
from PyQt6.QtCore import Qt, pyqtSlot, QTimer, QModelIndex, QThread, QObject, pyqtSignal, QEvent
from PyQt6.QtGui import (
    QAction, QActionGroup, QIcon, QCursor, QRegularExpressionValidator,
    QBrush, QColor, QPainter, QPixmap, QPalette,
)

from scanner import (
    ScreenScanner, StreamScanner, LivePlatform, get_live_info, LiveStreamStatus, LiveDouyin, LiveBili,
    normalize_bili_room_id, normalize_douyin_room_id, detect_live_platform, normalize_room_input,
    fetch_room_detail,
)
from ui.account_manager import AccountManager
from core.config import ConfigManager, Account, get_base_dir
from ui.config_editor import ConfigEditor
from ui.cookie_refresh_dialog import CookieRefreshDialog
from ui.room_dialog import (
    RoomItemDelegate, RoomCombo, StatusCheckWorker, fetch_avatar_bytes, AVATAR_URL_ROLE,
)
from ui import theme
from api import (
    MhyApi, GameType, ServerType, ScanRet, LoginQRCodeState,
    PANDA_RETCODE_QR_USED, PANDA_RETCODE_QR_EXPIRED, PANDA_RETCODE_NOT_LOGIN_QR,
    PANDA_BENIGN_RETCODES, qr_summary, ticket_from_url, biz_key_from_url,
    is_game_login_qr,
)
from ui.login_window import LoginWindow
from utils.update import restart_program
from core.logger import (
    scanner_log, qr_log, main_log, poll_log, bili_log, gui_log,
    platform_log, debug, info, warn, error, LogLevel, always_log,
)
from core.logger import Logger

# 参考 ErYouScanner v2.0.3 的 account_precheck=disabled：官服扫码不预校验
# stoken，登录态交给 passport 扫码/确认接口判断（本项目实测未出现 -464）。
ACCOUNT_PRECHECK_ENABLED = False

# 关窗时仍在阻塞网络请求、wait 超时的线程：脱离父对象后由模块级列表保活，
# 等它们自然跑完再回收，避免窗口析构时销毁运行中的 QThread 导致进程 abort。
_ORPHAN_THREADS: List[QThread] = []

class QRCodePollingWorker(QObject):
    """二维码轮询工作线程"""
    
    # 信号定义
    poll_update = pyqtSignal(int, str, str)  # (attempt, state_name, uid)
    qr_scanned = pyqtSignal(str, str, str)  # (uid, token, ticket) — 扫码成功，等待确认
    qr_confirmed = pyqtSignal(str, str, str)  # (uid, token, ticket) — 确认成功
    qr_expired = pyqtSignal()
    qr_timeout = pyqtSignal()
    error = pyqtSignal(str)
    
    def __init__(self, api: MhyApi, ticket: str, app_id: int, biz_key: str = "", parent=None):
        super().__init__(parent)
        self.api = api
        self.ticket = ticket
        self.app_id = app_id
        self.biz_key = biz_key
        self._running = True
        self._has_emitted_scanned = False  # 避免重复发射 Scanned
    
    def start(self):
        """在工作线程中运行"""
        self._running = True
        self._run()
    
    def stop(self):
        """停止轮询"""
        self._running = False
    
    def _run(self):
        """执行轮询"""
        # 二维码有效期约5分钟，每3秒检查一次（降低频率避免 miHoYo WAF -3503 风控）
        max_attempts = 100  # 轮询次数（约5分钟）
        check_interval = 3  # 每3秒检查一次

        poll_log(f"开始轮询: ticket={self.ticket}, app_id={self.app_id}, biz_key={self.biz_key}, 最多{max_attempts}次({max_attempts*check_interval}秒)")

        consecutive_errors = 0  # 连续错误计数，用于区分瞬时错误和真正的过期

        for i in range(max_attempts):
            if not self._running:
                poll_log("轮询被停止")
                return

            try:
                # 查询状态
                if self.app_id == 1:
                    state, uid, token = self.api.query_qrcode_state(self.ticket, self.biz_key)
                else:
                    state, uid, token = self.api.query_game_qrcode_state(self.ticket, self.app_id, self.biz_key)

                # 成功请求后重置错误计数
                consecutive_errors = 0

                # 发送状态更新信号
                self.poll_update.emit(i + 1, state.name, uid)

                if state == LoginQRCodeState.Expired:
                    poll_log("二维码已过期")
                    self.qr_expired.emit()
                    return

                if state == LoginQRCodeState.Scanned:
                    # 扫码成功，游戏端显示"请在手机上确认登录"
                    if not self._has_emitted_scanned:
                        self._has_emitted_scanned = True
                        poll_log(f"扫码成功! state=Scanned, uid={uid}")
                        self.qr_scanned.emit(uid, token, self.ticket)
                    # 不 return，继续轮询等待 Confirmed

                if state == LoginQRCodeState.Confirmed:
                    poll_log(f"确认成功! uid={uid}")
                    self.qr_confirmed.emit(uid, token, self.ticket)
                    return

            except Exception as e:
                poll_log(f"查询异常: {e}", LogLevel.WARN)
                consecutive_errors += 1
                # 连续5次以上错误才报告（避免网络抖动导致提前终止）
                if consecutive_errors >= 5:
                    self.error.emit(f"连续{consecutive_errors}次查询失败: {str(e)}")
                    # 不终止轮询，继续等待用户操作
                    consecutive_errors = 0  # 重置后继续

            # 等待（最后一次不需要等待），加入微小随机抖动避免风控
            if i < max_attempts - 1:
                import random as _random
                jitter = _random.randint(0, 500)  # 0~500ms
                QThread.msleep(check_interval * 1000 + jitter)

        poll_log("等待超时（轮询达到最大次数）")
        self.qr_timeout.emit()


class RoomInfoWorker(QObject):
    """后台查询单个直播间的详情与头像"""

    finished = pyqtSignal(int, int, str, dict, bytes)  # token, platform, key, detail, avatar_bytes

    def __init__(self, token: int, platform: int, room_id: str, parent=None):
        super().__init__(parent)
        self.token = token
        self.platform = platform
        self.room_id = room_id
        self._stop_event = threading.Event()

    def stop(self):
        """请求关闭：网络请求无法中断，但可让 finish 时跳过 UI 更新。"""
        self._stop_event.set()

    def run(self):
        detail = fetch_room_detail(LivePlatform(self.platform), self.room_id)
        avatar_bytes = fetch_avatar_bytes(detail.get("avatar", ""), self.platform)
        if self._stop_event.is_set():
            return
        key = ConfigManager.room_key(self.platform, self.room_id)
        self.finished.emit(self.token, self.platform, key, detail, avatar_bytes)


class GameComboDelegate(QStyledItemDelegate):
    """游戏类型下拉选择委托"""

    games = [
        ("崩坏3", GameType.Honkai3),
        ("原神", GameType.Genshin),
        ("星穹铁道", GameType.HonkaiStarRail),
        ("绝区零", GameType.ZenlessZoneZero),
        ("星布谷地", GameType.HYG),
    ]

    def __init__(self, parent=None):
        super().__init__(parent)

    def createEditor(self, parent, option, index):
        editor = QComboBox(parent)
        for name, _ in self.games:
            editor.addItem(name)
        return editor

    def setEditorData(self, editor, index):
        current_text = index.model().data(index, Qt.ItemDataRole.EditRole)
        for i, (name, _) in enumerate(self.games):
            if name == current_text:
                editor.setCurrentIndex(i)
                break

    def setModelData(self, editor, model, index):
        model.setData(index, editor.currentText(), Qt.ItemDataRole.EditRole)

    def updateEditorGeometry(self, editor, option, index):
        editor.setGeometry(option.rect)


class MonitorButton(QPushButton):
    """监视按钮：空闲普通样式；运行中绿底「监视中」，悬停变红「停止监视」。"""

    def __init__(self, idle_text: str, running_text: str, parent=None):
        super().__init__(idle_text, parent)
        self._idle_text = idle_text
        self._running_text = running_text
        self._active = False
        self._hovered = False
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # 去掉点击后的黑色虚线框

    def set_active(self, active: bool):
        self._active = active
        self._apply()

    def enterEvent(self, event):
        self._hovered = True
        self._apply()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._apply()
        super().leaveEvent(event)

    def _apply(self):
        if not self._active:
            self.setText(self._idle_text)
            self.setStyleSheet("")
            return
        # 悬停时用红色把「停止」这个破坏性动作凸显出来
        stop = self._hovered
        self.setText("停止监视" if stop else self._running_text)
        color = theme.DANGER if stop else theme.SUCCESS
        self.setStyleSheet(
            f"QPushButton {{ background: {color}; color: #ffffff; font-weight: bold; }}"
        )


class MainWindow(QMainWindow):
    """主窗口"""
    
    GITHUB_URL = "https://github.com/xiaomaimainp/MHY_Scanner_py"
    GITHUB_ISSUES_URL = "https://github.com/xiaomaimainp/MHY_Scanner_py/issues"

    GAME_NAMES = {
        GameType.Honkai3: "崩坏3",
        GameType.Honkai3_BiliBili: "BiliBili崩坏3",
        GameType.Genshin: "原神",
        GameType.HonkaiStarRail: "星穹铁道",
        GameType.ZenlessZoneZero: "绝区零",
        GameType.HYG: "星布谷地",
    }

    MID_HELP_TEXT = (
        "当前账号缺少 MID，无法获取登录凭证！\n\n"
        "请输入 MID 后再试。获取 MID 的方法：\n"
        "1. 浏览器打开 https://user.mihoyo.com\n"
        "2. 登录后，地址栏中 ?login_ticket=... 之后的数字串就是 MID\n"
        "3. 也可以尝试 https://api-takumi.mihoyo.com/account/wapi/getUserInfo?stoken=你的stoken\n"
        "（响应中的 data.user_info.aid 即为 MID）\n\n"
        "添加 MID：右键账号 → 编辑MID"
    )

    CHANGELOG_HTML = f"""
            <h3>2026-12-10</h3>
            <ul>
                <li>修复抖音「点确定」崩溃：先失效在途回调、停 worker、销毁离屏 WebView，再关闭窗口</li>
                <li>扫码增加 app_id + ticket 硬门槛，过滤活动码/抽奖码误报的 -104；-104/-106/-107 分流提示并停掉后续确认</li>
                <li>新增游戏「星布谷地」（HYG=13 / hyg_cn），补齐二维码 scan / confirm / query 全链路</li>
                <li>抖音扫码稳定性：generation 防旧轮次回调、每次刷新重建 WebView、页面脚本执行前注入抓码 hook、主动点登录按钮与 DOM 兜底抓码</li>
                <li>日志按会话切分 + 硬链接 latest，关键路径 always 落盘，ticket 只保留前 8 位，抓码失败带诊断与耗时</li>
                <li>「我的平台账号」失败时清旧缓存并显示未登录；每个平台新增「注销」按钮，清 Cookie 与缓存</li>
            </ul>
            <hr>
            <h3>2026-12-02</h3>
            <ul>
                <li>配置编辑器：列出 Config 目录下全部 json（config / cookie / userinfo），不再漏掉 config.json</li>
                <li>抖音扫码登录：二维码改为原生标签显示，WebView 移到离屏独立窗口后台驱动，页面文字与阴影不再透到二维码上</li>
                <li>刷新 Cookie 进度条改为 4px 细条；打开刷新窗口或切换平台即自动生成二维码，无需再点「刷新Cookie」</li>
                <li>设置菜单「打开项目主页」改为「我的平台账号」：查看抖音 / B站自己的头像、用户ID与编号，支持刷新并缓存</li>
                <li>「监视屏幕」「监视直播间」按钮去掉图标：监视中绿底显示「监视中」，鼠标悬停变红底「停止监视」</li>
                <li>补齐上述功能的运行日志（配置加载、二维码刷新、账号信息获取与缓存）</li>
            </ul>
            <hr>
            <h3>2026-12-01</h3>
            <ul>
                <li>界面改版：统一配色/字体/圆角与间距，直播间信息收进圆角卡片，头像从 50px 放大到 72px</li>
                <li>确认/清除改为独立按钮，替换输入框内两个小图标；窗口可自由缩放（最小 520×620），长标题按宽度省略不挤布局</li>
                <li>直播间下拉项重绘：头像 + 主播名 + 标题 + 房间号 + 查询时间，删除键改为垃圾桶图标并加悬停高亮，滚动条不再压住删除键</li>
                <li>开播状态改为红绿灯：绿=直播中、红=未开播、黄=未查询，账号行与下拉项颜色一致</li>
                <li>交互反馈：按钮悬停/按下/运行中状态、表格行悬停、扫描中按钮变红并显示「停止监视」</li>
            </ul>
            <hr>
            <h3>2026-11-29</h3>
            <ul>
                <li>二维码已用容错：PandaScanQRCode 返回 -107 时不再弹「扫码确认失败」，改为提示「二维码已被使用，等待下一张」并继续扫描；_last_ticket 保持不变防止同一张失效码逐帧重复提交</li>
                <li>直播间输入智能化：输入框改为可编辑 ComboBox，支持粘贴完整链接/分享文案自动识别平台并提取房间号，b23.tv / v.douyin.com 短链自动跟随跳转；失焦/回车归一化，历史项选中即加载</li>
                <li>直播间管理：菜单「直播间管理 → 管理直播间…」支持添加/删除/设为当前/刷新状态；历史下拉带开播/未开播状态灯（启动后台查询，B站主播名走 get_anchor_in_room）</li>
                <li>配置扩展：新增 room_history_douyin/bilibili 与 room_details；删除房间时清理两个平台的历史与账号引用，避免「删了又冒出来」</li>
                <li>UI 调整：账号表格与直播间管理表格居中显示；布局间距与控件宽度优化</li>
                <li>修复 Pylance 类型误报（curl_requests Optional、RSA 公钥 encrypt）</li>
            </ul>
            <p style='color:{theme.TEXT_SUBTLE};font-size:{theme.FS_BODY}px;'>注意：直播间链接解析/状态灯参考自 ErYouScanner（GPL-3.0），自用不受影响；抖音链接解析建议实际验证。</p>
            <hr>
            <h3>2026-11-28</h3>
            <ul>
                <li>B站选流：放宽 codec/format 参数，遍历候选优先 http_stream+flv+avc，不再盲取第一个</li>
                <li>抖音容错：ttwid 自动抓取+失败刷新重试；流地址解析扩到 4 种策略与画质阶梯</li>
                <li>修复老版本 mss 下 sct._monitors 置空导致的 None.append 崩溃</li>
                <li>许可证版权行改为 xiaomaimainp</li>
            </ul>
            <p style='color:{theme.TEXT_SUBTLE};font-size:{theme.FS_BODY}px;'>注意：选流/容错逻辑借鉴自 ErYouScanner（GPL-3.0）；抖音功能建议实际验证。</p>
            <hr>
            <h3>2026-11-26</h3>
            <ul>
                <li>禁用账号预检：参考 ErYouScanner v2.0.3 的 account_precheck=disabled，登录态交给 passport 扫码/确认接口判断（开关 ACCOUNT_PRECHECK_ENABLED 可切换）</li>
                <li>依赖按本机版本精确锁定，剔除未使用的 python-dateutil / ffmpeg-python</li>
                <li>补充 FFmpeg 安装与运行测试说明</li>
            </ul>
            <p style='color:{theme.TEXT_SUBTLE};font-size:{theme.FS_BODY}px;'>注意：本项目未出现 -464；v2_ 兑换失败(retcode=1001) 为非致命警告，不影响正常登录。</p>
            <hr>
            <h3>2026-10-22</h3>
            <ul>
                <li>极验升级 v4：改用 /v4/gt4.js，补齐 userInfo（session_id），bind + showCaptcha 并加回退看门狗</li>
                <li>短信登录身份修正为米游社 app_id=bll8iq97cem8，修复扫码二次确认恒 -100</li>
                <li>日志脱敏：stoken / mid / 手机号等统一打码</li>
                <li>版本号改为日期命名，移除自动更新与安装包下载，改为跳转项目主页</li>
            </ul>
            <hr>
            <h3>2026-10-21</h3>
            <ul>
                <li>手机号登录修复（极验 -3101 / X-Rpc-Aigis 解析）</li>
                <li>配置原子保存 + 锁（对齐 C++ QSaveFile）</li>
            </ul>
            <hr>
            <p style='color:{theme.TEXT_SUBTLE};font-size:{theme.FS_BODY}px;'>自用分支，版本号即更新日期。</p>
        """

    @staticmethod
    def _create_default_pixmap() -> QPixmap:
        """使用Qt内置图标"""
        style = QApplication.instance().style()
        icon = style.standardIcon(QStyle.StandardPixmap.SP_TitleBarMenuButton)
        return icon.pixmap(64, 64)

    @staticmethod
    def _create_default_icon() -> QIcon:
        """创建默认图标"""
        return QIcon(MainWindow._create_default_pixmap())

    def _load_window_icon(self):
        """加载窗口图标（仅本地加载）"""
        icon_path = str(get_base_dir() / "icons" / "app.png")

        # 本地图标存在则直接使用
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
            return

        # 本地不存在，使用默认图标
        self.setWindowIcon(self._create_default_icon())

    def __init__(self):
        super().__init__()

        # 设置窗口图标（优先网络，本地备用）
        self._load_window_icon()

        # 初始化组件
        self.account_manager = AccountManager()
        self.config = ConfigManager()
        self.api = MhyApi()

        # 应用保存的日志输出模式
        Logger.set_output_mode(self.config.config.log_output_mode)
        # 应用保存的日志等级
        Logger.set_log_level(self.config.config.log_level)
        
        self.setWindowFlags(
            Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        
        # 扫描器
        self.screen_scanner: Optional[ScreenScanner] = None
        self.stream_scanner: Optional[StreamScanner] = None
        self.current_stream_url = ""
        
        # 登录轮询线程
        self._polling_thread: Optional[QThread] = None
        self._polling_worker: Optional[QRCodePollingWorker] = None
        self._polling_app_id: int = 1  # 保存当前的 app_id
        
        # UI状态
        self.is_screen_scanning = False
        self.is_stream_scanning = False
        self.selected_account: Optional[Account] = None
        self._hovered_row = -1  # 悬浮高亮行
        self.should_restart = False  # 是否需要重启
        self._screen_auto_started = False  # 是否由「监视直播间」联动自动启动的屏幕监视
        self._qr_used_count = 0  # 连续遇到「二维码已被使用」的次数，拿到有效码后清零
        self._suppress_room_text_signal = False  # 程序化设置房间号文本时，抑制 textChanged 的平台重判
        self._room_info_token = 0  # 直播间详情异步查询 token，忽略过期结果
        self._room_info_threads: List[QThread] = []
        self._room_info_workers: List[QObject] = []  # 必须持有引用，否则被 GC 后信号丢失
        self._room_avatar_cache: dict = {}  # avatar_url -> QPixmap

        # 初始化UI
        self.init_ui()
        
        # 加载账号
        self.load_accounts()

        # 启动时后台刷新直播间开播状态（不阻塞 UI）
        self._room_status_thread = None
        self.refresh_room_status_async()

        # 注意：勾选「启动时自动监视屏幕」不再在启动时自动开始监视屏幕，
        # 而是改为在按下「监视直播间」时联动同时启动屏幕监视。

    def init_ui(self):
        """初始化UI"""
        from PyQt6.QtWidgets import QApplication
        self.setWindowTitle(QApplication.instance().applicationName())
        self.setMinimumSize(500, 600)
        self.resize(500, 650)
        
        # 创建菜单栏
        self.create_menu_bar()
        
        # 中央部件
        central_widget = QWidget()
        central_widget.setObjectName("rootPane")
        self.setCentralWidget(central_widget)
        
        # 主布局
        main_layout = QVBoxLayout(central_widget)
        main_layout.setSpacing(6)
        main_layout.setContentsMargins(10, 6, 10, 6)
        
        # 状态栏：左侧账号信息，右侧扫描状态
        status_layout = QHBoxLayout()
        self.account_label = QLabel("当前选中账号：无")
        self.account_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        status_layout.addWidget(self.account_label)
        status_layout.addStretch()
        self.scan_status_label = QLabel("")
        self.scan_status_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        status_layout.addWidget(self.scan_status_label)
        main_layout.addLayout(status_layout)

        # 直播间卡片：大头像 + 平台/房间 + 确认/清除
        stream_card = QFrame()
        stream_card.setObjectName("card")
        card_layout = QHBoxLayout(stream_card)
        card_layout.setContentsMargins(12, 12, 12, 12)
        card_layout.setSpacing(12)

        # 直播间头像（仅展示平台/缓存头像，不支持本地上传）
        self.avatar_label = QLabel()
        self.avatar_label.setObjectName("avatarLabel")
        self.avatar_label.setFixedSize(theme.AVATAR_SIZE, theme.AVATAR_SIZE)
        self.avatar_label.setScaledContents(False)
        self.avatar_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(self.avatar_label, 0, Qt.AlignmentFlag.AlignVCenter)

        card_right = QVBoxLayout()
        card_right.setSpacing(8)
        card_right.setContentsMargins(0, 0, 0, 0)

        # 第一行：主播名 + 直播标题（左）与开播状态灯（右）
        info_row = QHBoxLayout()
        info_row.setSpacing(6)
        self.streamer_name_label = QLabel("未选择直播间")
        self.streamer_name_label.setObjectName("streamerName")
        self.streamer_name_label.setFont(theme.app_font(theme.FS_DISPLAY + 2, bold=True))
        self.streamer_name_label.setStyleSheet(f"color: {theme.TEXT};")
        # 主播名优先完整显示：不许被标题挤到比自身内容还窄
        self.streamer_name_label.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Preferred
        )
        self.streamer_name_label.setWordWrap(False)
        self.streamer_title_label = QLabel("")
        self.streamer_title_label.setObjectName("streamerTitle")
        self.streamer_title_label.setFont(theme.app_font(theme.FS_BODY))
        self.streamer_title_label.setStyleSheet(f"color: {theme.TEXT_SUBTLE};")
        self.streamer_title_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        info_row.addWidget(self.streamer_name_label)
        info_row.addWidget(self.streamer_title_label, 1)

        # 刷新是独立动作：白底描边圆形按钮，放在状态灯左侧
        self.btn_refresh_inline = QToolButton()
        self.btn_refresh_inline.setObjectName("refreshButton")
        self.btn_refresh_inline.setFixedSize(26, 26)
        self.btn_refresh_inline.setIconSize(theme.icon_size(16))
        self.btn_refresh_inline.setIcon(theme.glyph("refresh", theme.TEXT_MUTED, 16))
        self.btn_refresh_inline.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_refresh_inline.setToolTip("重新查询该直播间的开播状态与主播信息")
        self.btn_refresh_inline.setAutoRaise(True)
        self.btn_refresh_inline.setStyleSheet("QToolButton{border:none;background:transparent;}")
        self.btn_refresh_inline.clicked.connect(self.on_refresh_room_clicked)
        self.btn_refresh_inline.hide()
        info_row.addWidget(self.btn_refresh_inline, 0, Qt.AlignmentFlag.AlignVCenter)

        # 开播状态灯（红绿灯：绿=直播中 / 红=未开播 / 黄=未查询）
        self.live_status_chip = QLabel()
        self.live_status_chip.setObjectName("liveChip")
        self.live_status_chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.live_status_chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.live_status_chip.hide()
        info_row.addWidget(self.live_status_chip, 0, Qt.AlignmentFlag.AlignVCenter)
        card_right.addLayout(info_row)

        input_row = QHBoxLayout()
        input_row.setSpacing(6)

        platform_label = QLabel("平台")
        platform_label.setObjectName("fieldLabel")
        input_row.addWidget(platform_label)

        self.platform_combo = QComboBox()
        self.platform_combo.setObjectName("platformCombo")
        self.platform_combo.addItems(["抖音", "BiliBili"])
        for i in range(self.platform_combo.count()):
            self.platform_combo.setItemData(i, Qt.AlignmentFlag.AlignCenter, Qt.ItemDataRole.TextAlignmentRole)
        self.platform_combo.setCurrentIndex(self.config.config.last_platform)
        self.platform_combo.setFixedWidth(78)
        self.platform_combo.setFixedHeight(30)  # 与房间输入框等高，避免一高一矮
        self.platform_combo.setStyleSheet(
            "#platformCombo { text-align: center; padding-left: 0px; padding-right: 14px; }"
            "#platformCombo::item { text-align: center; }"
        )
        self.platform_combo.currentIndexChanged.connect(self.on_platform_changed)
        input_row.addWidget(self.platform_combo)

        room_label = QLabel("房间")
        room_label.setObjectName("fieldLabel")
        input_row.addWidget(room_label)

        self.room_id_edit = RoomCombo()
        self.room_id_edit.setObjectName("roomCombo")
        self.room_id_edit.setEditable(True)
        self.room_id_edit.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.room_id_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.room_id_edit.setMinimumWidth(120)
        self.room_id_edit.setFixedHeight(30)  # 容纳放大后的内联清除按钮
        self._room_delegate = RoomItemDelegate(self.room_id_edit.view())
        self._room_delegate.deleteRequested.connect(self.on_room_delete_requested)
        self._room_delegate.avatar_provider = self._room_avatar_pixmap
        self.room_id_edit.setItemDelegate(self._room_delegate)
        self.room_id_edit.setMaxVisibleItems(5)
        room_view = self.room_id_edit.view()
        if room_view is not None:
            room_view.setMouseTracking(True)
            window_color = self.palette().color(QPalette.ColorRole.Window)
            view_palette = room_view.palette()
            view_palette.setColor(QPalette.ColorRole.Window, window_color)
            room_view.setPalette(view_palette)
            room_view.setStyleSheet(
                f"QAbstractItemView {{ background: {window_color.name()}; border: none; }}"
            )
            room_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            room_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            # 自绘项较重（头像圆角 + 多段文本），按项滚动避免逐像素重绘造成卡顿
            # 比条目再宽一点，给竖向滚动条留位置，避免滚动条压住删除键
            room_view.setMinimumWidth(RoomItemDelegate.ROW_WIDTH + 18)
        self._room_line_edit = self.room_id_edit.lineEdit()
        if self._room_line_edit:
            self._room_line_edit.setPlaceholderText("房间号或直播间链接")
            self._room_line_edit.setClearButtonEnabled(False)
            # 输入时只做平台自动识别，不改写文本，避免打断输入
            self._room_line_edit.textChanged.connect(self.on_room_input_text_changed)
            # 失焦/回车时归一化并保存历史
            self._room_line_edit.editingFinished.connect(self.on_room_input_editing_finished)
        # 选中历史项时也保存
        self.room_id_edit.activated.connect(self.on_room_history_activated)
        input_row.addWidget(self.room_id_edit, 1)
        card_right.addLayout(input_row)

        # 输入框内右侧的清除按钮（×）；刷新按钮已在主播信息行
        self.btn_clear_inline = QToolButton(self._room_line_edit)
        self.btn_clear_inline.setObjectName("clearButton")
        self.btn_clear_inline.setFixedSize(26, 26)
        self.btn_clear_inline.setIconSize(theme.icon_size(16))
        self.btn_clear_inline.setIcon(theme.glyph("close", "#b0b8c1", 16))
        self.btn_clear_inline.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_clear_inline.setToolTip("清除当前直播间（历史记录保留）")
        self.btn_clear_inline.setAutoRaise(True)
        self.btn_clear_inline.setStyleSheet("QToolButton{border:none;background:transparent;}")
        self.btn_clear_inline.clicked.connect(self.on_clear_room_clicked)
        self.btn_clear_inline.hide()

        # 输入框尺寸变化时重新摆放清除按钮
        self._room_line_edit.installEventFilter(self)
        self._layout_inline_buttons()

        card_layout.addLayout(card_right, 1)
        main_layout.addWidget(stream_card)

        # 初始化时加载对应平台的直播间ID与历史
        self._reload_room_history(self.config.config.last_platform, keep_current=False)
        self._update_room_info_label()
        self._update_avatar()
        
        # 账号表格
        self.account_table = QTableWidget()
        self.account_table.setColumnCount(5)
        self.account_table.setHorizontalHeaderLabels(["", "UID", "用户名", "服务器", "备注"])
        self.account_table.setShowGrid(False)
        self.account_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.account_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.account_table.setColumnWidth(0, 18)
        self.account_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)  # UID
        self.account_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)  # 服务器
        self.account_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)  # 用户名
        self.account_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)  # 备注
        self.account_table.horizontalHeader().setStyleSheet(
            "QHeaderView::section:first { border-right: none; }"
        )
        self.account_table.verticalHeader().hide()  # 隐藏行号
        self.account_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.account_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.account_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.account_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.account_table.setStyleSheet("""
            QTableWidget::item:hover {
                background-color: #E8E8E8;
                color: #000000;
            }
            QTableWidget::item:selected {
                background-color: #CACACA;
                color: #000000;
            }
            QTableWidget::item:selected:!active {
                background-color: #D0D0D0;
            }
        """)
        self.account_table.itemDoubleClicked.connect(self.on_table_double_clicked)
        self.account_table.itemChanged.connect(self.on_table_item_changed)  # 监听修改保存备注
        self.account_table.itemClicked.connect(self.on_table_clicked)  # 单击也选中
        self.account_table.viewport().setMouseTracking(True)
        self.account_table.viewport().installEventFilter(self)  # 安装事件过滤器用于悬浮高亮
        self.account_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.account_table.customContextMenuRequested.connect(self.on_context_menu)
        main_layout.addWidget(self.account_table)

        # 控制按钮区域
        button_layout = QHBoxLayout()

        self.btn_screen_scan = MonitorButton("监视屏幕", "屏幕监视中", self)
        self.btn_screen_scan.clicked.connect(self.toggle_screen_scan)
        button_layout.addWidget(self.btn_screen_scan)

        self.btn_stream_scan = MonitorButton("监视直播间", "直播监视中", self)
        self.btn_stream_scan.clicked.connect(self.toggle_stream_scan)
        button_layout.addWidget(self.btn_stream_scan)

        main_layout.addLayout(button_layout)

        # 版本信息（右下角显示）
        bottom_layout = QHBoxLayout()
        bottom_layout.addStretch()
        version_label = QLabel(f"版本 {QApplication.instance().applicationVersion()}")
        version_label.setObjectName("versionLabel")
        version_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        bottom_layout.addWidget(version_label)
        main_layout.addLayout(bottom_layout)

    @staticmethod
    def _make_level_icon(r: int, g: int, b: int) -> QIcon:
        px = QPixmap(12, 12)
        px.fill(Qt.GlobalColor.transparent)
        painter = QPainter(px)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor(r, g, b))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(2, 2, 8, 8)
        painter.end()
        return QIcon(px)

    def create_menu_bar(self):
        """创建菜单栏"""
        menubar = self.menuBar()

        # 账号管理菜单
        account_menu = menubar.addMenu("账号管理")

        add_account_action = QAction("添加账号", self)
        add_account_action.triggered.connect(self.show_add_account_dialog)
        account_menu.addAction(add_account_action)
        
        delete_account_action = QAction("删除账号", self)
        delete_account_action.triggered.connect(self.delete_selected_account)
        account_menu.addAction(delete_account_action)
        
        account_menu.addSeparator()
        
        self.set_default_action = QAction("设置为默认账号", self)
        self.set_default_action.triggered.connect(self.set_default_account)
        account_menu.addAction(self.set_default_action)

        # 设置菜单
        settings_menu = menubar.addMenu("设置")
        
        self.action_stay_on_top = QAction("窗口置顶", self, checkable=True)
        self.action_stay_on_top.triggered.connect(self.toggle_stay_on_top)
        settings_menu.addAction(self.action_stay_on_top)

        settings_menu.addSeparator()

        # 日志输出子菜单（checkable QActionGroup，互斥单选）
        # 打包后仅输出到文件，隐藏切换选项
        if not getattr(sys, "frozen", False):
            log_output_menu = settings_menu.addMenu("日志输出")
            log_output_group = QActionGroup(self)
            log_output_group.setExclusive(True)

            self.action_log_console = QAction("控制台", self, checkable=True)
            self.action_log_file = QAction("文件", self, checkable=True)
            log_output_group.addAction(self.action_log_console)
            log_output_group.addAction(self.action_log_file)
            log_output_menu.addActions([self.action_log_console, self.action_log_file])

            # 恢复上次选择
            self._update_log_output_menu(self.config.config.log_output_mode)

            self.action_log_console.triggered.connect(lambda: self.on_log_output_menu_changed("console"))
            self.action_log_file.triggered.connect(lambda: self.on_log_output_menu_changed("file"))

        # 日志等级子菜单（checkable QActionGroup，互斥单选）
        log_level_menu = settings_menu.addMenu("日志等级")
        log_level_group = QActionGroup(self)
        log_level_group.setExclusive(True)

        self.action_log_debug = QAction("DEBUG", self, checkable=True)
        self.action_log_debug.setIcon(self._make_level_icon(158, 158, 158))
        self.action_log_info = QAction("INFO", self, checkable=True)
        self.action_log_info.setIcon(self._make_level_icon(33, 150, 243))
        self.action_log_warn = QAction("WARN", self, checkable=True)
        self.action_log_warn.setIcon(self._make_level_icon(255, 152, 0))
        self.action_log_error = QAction("ERROR", self, checkable=True)
        self.action_log_error.setIcon(self._make_level_icon(244, 67, 54))
        log_level_group.addAction(self.action_log_debug)
        log_level_group.addAction(self.action_log_info)
        log_level_group.addAction(self.action_log_warn)
        log_level_group.addAction(self.action_log_error)
        log_level_menu.addActions([self.action_log_debug, self.action_log_info, self.action_log_warn, self.action_log_error])

        # 恢复上次选择
        self._update_log_level_menu(self.config.config.log_level)

        self.action_log_debug.triggered.connect(lambda: self.on_log_level_menu_changed(0))
        self.action_log_info.triggered.connect(lambda: self.on_log_level_menu_changed(1))
        self.action_log_warn.triggered.connect(lambda: self.on_log_level_menu_changed(2))
        self.action_log_error.triggered.connect(lambda: self.on_log_level_menu_changed(3))

        settings_menu.addSeparator()

        # 三个功能开关（checkable QAction）
        self.action_auto_confirm = QAction("自动二次确认", self, checkable=True)
        self.action_auto_confirm.setChecked(self.config.config.auto_login)
        self.action_auto_confirm.toggled.connect(self.on_auto_confirm_changed)
        settings_menu.addAction(self.action_auto_confirm)

        self.action_auto_start = QAction("启动时自动监视屏幕", self, checkable=True)
        self.action_auto_start.setChecked(self.config.config.auto_start)
        self.action_auto_start.toggled.connect(self.on_auto_start_changed)
        settings_menu.addAction(self.action_auto_start)

        self.action_auto_exit = QAction("扫码成功后自动退出", self, checkable=True)
        self.action_auto_exit.setChecked(self.config.config.auto_exit)
        self.action_auto_exit.toggled.connect(self.on_auto_exit_changed)
        settings_menu.addAction(self.action_auto_exit)

        settings_menu.addSeparator()
        
        open_config_action = QAction("打开配置文件", self)
        open_config_action.triggered.connect(self.open_config_file)
        settings_menu.addAction(open_config_action)

        refresh_cookie_action = QAction("刷新Cookie", self)
        refresh_cookie_action.triggered.connect(self.show_cookie_refresh_dialog)
        settings_menu.addAction(refresh_cookie_action)
        
        platform_account_action = QAction("我的平台账号", self)
        platform_account_action.triggered.connect(self.show_platform_accounts)
        settings_menu.addAction(platform_account_action)
        
        # 帮助菜单
        help_menu = menubar.addMenu("帮助")
        
        about_action = QAction("关于", self)
        about_action.triggered.connect(self.show_about)
        help_menu.addAction(about_action)

        changelog_action = QAction("更新日志", self)
        changelog_action.triggered.connect(self.show_changelog)
        help_menu.addAction(changelog_action)
        
        homepage_action = QAction("项目主页", self)
        homepage_action.triggered.connect(self.open_homepage)
        help_menu.addAction(homepage_action)
    
        feedback_action = QAction("反馈问题", self)
        feedback_action.triggered.connect(self.open_github_issues)
        help_menu.addAction(feedback_action)
        
    def load_accounts(self):
        """加载账号到表格"""
        # 暂时断开 itemChanged 信号，避免 setItem() 填充表格时触发保存逻辑
        self.account_table.blockSignals(True)
        self.account_table.setRowCount(0)

        for account in self.account_manager.get_accounts():
            row = self.account_table.rowCount()
            self.account_table.insertRow(row)

            # 检查是否为默认账号
            is_default = self.config.is_default_account(account.uid, account.server_type)
            name = account.name

            # 设置单元格内容
            dot_item = QTableWidgetItem("●" if is_default else "")
            if is_default:
                dot_item.setForeground(QBrush(QColor(theme.ACCENT)))
                dot_item.setToolTip("默认账号")
            uid_item = QTableWidgetItem(account.uid)
            # UID 是纯数字，用等宽字体让位数对齐；字号与其它列一致
            # 继承全局字体，保持与旧版一致
            name_item = QTableWidgetItem(name)
            server_item = QTableWidgetItem(
                self.account_manager.get_server_name(ServerType(account.server_type))
            )
            notes_item = QTableWidgetItem(account.notes)

            # 黑点列居中，其余列对齐设置
            dot_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter)
            uid_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter)
            name_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter)
            server_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter)
            notes_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)

            self.account_table.setItem(row, 0, dot_item)
            self.account_table.setItem(row, 1, uid_item)
            self.account_table.setItem(row, 2, name_item)
            self.account_table.setItem(row, 3, server_item)
            self.account_table.setItem(row, 4, notes_item)

        # 恢复信号
        self.account_table.blockSignals(False)

        # 加载完成后自动选中默认账号
        self.select_default_account()
    
    def select_default_account(self):
        """选中默认账号"""
        default_uid, default_server_type = self.config.get_default_account()
        if not default_uid:
            # 未显式设置默认账号时自动选中第一行，避免扫到码却跳过确认
            if self.account_table.rowCount() > 0:
                self.select_account_by_row(0)
            return
        
        # 遍历表格找到默认账号（判断逻辑与 get_server_type_from_table 保持一致）
        for row in range(self.account_table.rowCount()):
            uid_item = self.account_table.item(row, 1)
            server_text = self.account_table.item(row, 3).text()
            if uid_item and server_text:
                uid = uid_item.text()
                server_type = int(ServerType.Official) if "BiliBili" not in server_text else int(ServerType.BiliBili)
                if uid == default_uid and server_type == default_server_type:
                    self.select_account_by_row(row)
                    return
    
    # ========== 槽函数 ==========
    
    @pyqtSlot()
    def on_platform_changed(self):
        """平台改变：加载该平台的上次房间号与历史"""
        self._room_info_token += 1  # 让旧平台在途查询失效，避免刷错当前界面
        platform = self.platform_combo.currentIndex()
        self.config.update_last_platform(platform)
        self._reload_room_history(platform, keep_current=False)
        self._update_room_info_label()
        self._update_avatar()

    def _layout_inline_buttons(self):
        """把清除按钮摆到输入框右端（下拉箭头由 combo 自己画）"""
        le = getattr(self, "_room_line_edit", None)
        if le is None or not hasattr(self, "btn_clear_inline"):
            return
        size = self.btn_clear_inline.height()
        y = max(0, (le.height() - size) // 2)
        # 紧贴输入框右端（combo 的下拉箭头就在其右侧）
        self.btn_clear_inline.move(le.width() - size, y)
        self.btn_clear_inline.raise_()

    def _sync_inline_buttons(self):
        """有内容才显示这两个按钮：空输入框保持干净的普通输入框外观"""
        le = getattr(self, "_room_line_edit", None)
        if le is None or not hasattr(self, "btn_clear_inline"):
            return
        has_text = bool(le.text().strip())
        self.btn_clear_inline.setVisible(has_text)
        self.btn_refresh_inline.setVisible(has_text)
        self._layout_inline_buttons()

    @pyqtSlot()
    def on_refresh_room_clicked(self):
        """圆形 ↻：当前直播间也计入历史，并立即出现在下拉里，然后重新查询详情"""
        room_id = self._current_room_id()
        if not room_id:
            self._flash_status("请先输入房间号或链接")
            return
        self._save_room_id(room_id)
        self._flash_status("正在查询直播间…")
        self._request_room_info()

    def _set_room_text_quietly(self, text: str):
        """程序化设置房间号文本：抑制平台重判，但保留 lineEdit 的 textChanged 以刷新清除按钮"""
        self._suppress_room_text_signal = True
        self.room_id_edit.blockSignals(True)
        try:
            self.room_id_edit.setCurrentText(text)
        finally:
            self.room_id_edit.blockSignals(False)
            self._suppress_room_text_signal = False
        self._sync_inline_buttons()

    def _reload_room_history(self, platform: int, keep_current: bool = False):
        """刷新房间号下拉历史；keep_current=True 时保留当前输入文本"""
        current = self.room_id_edit.currentText().strip() if keep_current else ""
        self._suppress_room_text_signal = True
        self.room_id_edit.blockSignals(True)
        try:
            self.room_id_edit.clear()
            for item in self.config.config.get_room_history(platform):
                if item and self.room_id_edit.findText(item) < 0:
                    self.room_id_edit.addItem("")  # 显示文本由 delegate 绘制
                    idx = self.room_id_edit.count() - 1
                    detail = self.config.get_room_detail(platform, item)
                    self.room_id_edit.setItemData(idx, item, Qt.ItemDataRole.UserRole)
                    self.room_id_edit.setItemData(idx, platform, Qt.ItemDataRole.UserRole + 1)
                    self.room_id_edit.setItemData(idx, bool(detail.get("is_live")), Qt.ItemDataRole.UserRole + 2)
                    self.room_id_edit.setItemData(idx, detail.get("title", ""), Qt.ItemDataRole.UserRole + 3)
                    self.room_id_edit.setItemData(idx, detail.get("uname", ""), Qt.ItemDataRole.UserRole + 4)
                    self.room_id_edit.setItemData(idx, bool(detail.get("ok", bool(detail))), Qt.ItemDataRole.UserRole + 5)
                    self.room_id_edit.setItemData(idx, detail.get("checked_at", ""), Qt.ItemDataRole.UserRole + 6)
                    self.room_id_edit.setItemData(idx, detail.get("avatar", ""), AVATAR_URL_ROLE)
            if current:
                self.room_id_edit.setCurrentText(current)
            else:
                self.room_id_edit.setCurrentText(self.config.config.get_last_room_id(platform))
        finally:
            self.room_id_edit.blockSignals(False)
            self._suppress_room_text_signal = False
        self._sync_inline_buttons()

    def _current_room_id(self) -> str:
        """当前输入框对应的规范化房间号"""
        raw = self.room_id_edit.currentText().strip()
        if not raw:
            return ""
        platform = LivePlatform(self.platform_combo.currentIndex())
        return normalize_room_input(raw, platform) or raw

    def _room_avatar_pixmap(self, platform: int, room_id: str, avatar_url: str = "") -> Optional[QPixmap]:
        """头像取图顺序：已缓存的平台头像 > 平台默认图标"""
        if avatar_url:
            cached = self._room_avatar_cache.get(avatar_url)
            if cached is not None and not cached.isNull():
                return cached
        return None

    def _update_avatar(self):
        """刷新直播间头像：本地头像 > 平台返回头像 > 平台默认图标"""
        if not hasattr(self, "avatar_label"):
            return
        platform = self.platform_combo.currentIndex()
        room_id = self._current_room_id()
        avatar_url = self.config.get_room_detail(platform, room_id).get("avatar", "") if room_id else ""
        pix = self._room_avatar_pixmap(platform, room_id, avatar_url)
        if pix is None:
            pix = theme.platform_pixmap(platform == int(LivePlatform.BiliBili), theme.AVATAR_SIZE)
        self.avatar_label.setPixmap(theme.round_pixmap(pix, theme.AVATAR_SIZE, 16))

    def _set_account_label(self, name: str):
        label = self.account_label
        label.setTextFormat(Qt.TextFormat.PlainText)
        if name:
            shown = name if len(name) <= 11 else name[:10] + "…"
            label.setText(f"当前选中账号：{shown}")
            label.setToolTip(name)
        else:
            label.setText("当前选中账号：无")
            label.setToolTip("未选择账号")

    def _set_live_chip(self, state: Optional[str]):
        """更新开播状态灯；state 为 None 时隐藏"""
        if not hasattr(self, "live_status_chip"):
            return
        if not state:
            if self.live_status_chip.isVisible():
                self.live_status_chip.hide()
                QTimer.singleShot(0, self._reelide_room_info)
            return
        # 状态没变就别重复 unpolish/polish：resize 每帧都会走到这里，重算样式会卡
        if self.live_status_chip.property("state") == state and self.live_status_chip.isVisible():
            return
        self.live_status_chip.setText(theme.chip_html(state))
        self.live_status_chip.setProperty("state", state)
        self.live_status_chip.style().unpolish(self.live_status_chip)
        self.live_status_chip.style().polish(self.live_status_chip)
        self.live_status_chip.show()
        # 状态灯出现/消失会改变左侧文本的可用宽度，等布局更新后再省略一次
        QTimer.singleShot(0, self._reelide_room_info)

    def _reelide_room_info(self):
        """按当前实际可用宽度重新省略标题（布局变化后调用）"""
        text = getattr(self, "_room_info_text", "")
        if hasattr(self, "streamer_title_label"):
            self._set_label_text(self.streamer_title_label, text)

    @staticmethod
    def _set_label_text(label: QLabel, text: str, max_width: int = 0):
        """写入文本并按可用宽度省略，避免长标题把布局撑开"""
        label.setToolTip(text)
        width = max_width or label.width()
        if width <= 0:
            label.setText(text)
            return
        label.setText(
            label.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, max(24, width - 2))
        )

    def _update_room_info_label(self):
        """卡片首行：主播名 + 标题（按宽度省略），开播状态交给右侧状态灯"""
        if not hasattr(self, "streamer_name_label"):
            return
        platform = self.platform_combo.currentIndex()
        room_id = self._current_room_id()
        detail = self.config.get_room_detail(platform, room_id) if room_id else {}
        if not room_id or not detail:
            self.streamer_name_label.setText("未选择直播间")
            self.streamer_name_label.setToolTip("")
            self.streamer_name_label.setMinimumWidth(0)
            self.streamer_title_label.setText("")
            self._room_info_text = ""
            self._set_live_chip(None)
            return

        uname = detail.get("uname") or "未知主播"
        ok = bool(detail.get("ok", bool(detail)))
        checked_at = detail.get("checked_at", "")
        if not ok or not checked_at:
            state = "unknown"
        elif detail.get("is_live"):
            state = "live"
        else:
            state = "offline"
        title = detail.get("title") or ""
        self.streamer_name_label.setText(uname)
        self.streamer_name_label.setToolTip(uname)
        # 首次布局时 QLabel 还没拿到最终宽度会裁掉尾字；按文字实测宽度兜底，
        # 刷新后重新计算也不会出现「刷新前后不一样」
        self.streamer_name_label.setMinimumWidth(
            self.streamer_name_label.fontMetrics().horizontalAdvance(uname) + 2
        )
        self._room_info_text = title
        self._set_label_text(self.streamer_title_label, title)
        self._set_live_chip(state)

    def _request_room_info(self):
        """后台查询当前直播间详情与头像（token 保证只采用最新结果）"""
        self._room_info_token += 1
        token = self._room_info_token
        room_id = self._current_room_id()
        if not room_id:
            self._update_room_info_label()
            self._update_avatar()
            return

        platform = self.platform_combo.currentIndex()
        thread = QThread(self)
        worker = RoomInfoWorker(token, platform, room_id)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_room_info_finished)
        worker.finished.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(
            lambda t=thread: self._room_info_threads.remove(t) if t in self._room_info_threads else None
        )
        # 必须持有 worker 引用：局部变量出栈即被 GC，跨线程的信号就永远收不到了
        thread.finished.connect(
            lambda w=worker: self._room_info_workers.remove(w) if w in self._room_info_workers else None
        )
        self._room_info_threads.append(thread)
        self._room_info_workers.append(worker)
        thread.start()

    def _on_room_info_finished(self, token: int, platform: int, key: str, detail: dict, avatar_bytes: bytes):
        """直播间详情查询完成：保存详情并刷新头像/主播信息"""
        if token != self._room_info_token:
            return
        detail = dict(detail)
        avatar_url = detail.get("avatar", "")
        self.config.update_room_detail_by_key(key, detail)
        if avatar_bytes and avatar_url:
            pix = QPixmap()
            if pix.loadFromData(avatar_bytes):
                self._room_avatar_cache[avatar_url] = pix
        self._reload_room_history(platform, keep_current=True)
        self._update_room_info_label()
        self._update_avatar()
        if detail.get("ok"):
            self._flash_status("直播间信息已更新")
        else:
            self._flash_status("未查到该直播间，请检查房间号")

    def _set_hint(self, text: str):
        """状态提示：窄窗口下按 170px 省略，完整内容进 tooltip"""
        self._set_label_text(self.scan_status_label, text, 170)
        QTimer.singleShot(0, self._reelide_room_info)

    def _set_hint_empty(self):
        self._set_hint("")

    @staticmethod
    def _set_scan_button_state(btn: MonitorButton, active: bool):
        """扫描按钮状态：绿底「监视中」，悬停时红底「停止监视」。"""
        btn.set_active(active)

    def _flash_status(self, text: str):
        """非扫描状态下短暂显示提示"""
        if self.is_screen_scanning or self.is_stream_scanning:
            return
        self._set_hint(text)
        QTimer.singleShot(1500, lambda: self._set_hint("") if not (
            self.is_screen_scanning or self.is_stream_scanning
        ) else None)

    @pyqtSlot(str)
    def on_room_input_text_changed(self, text: str):
        """输入时自动识别平台（B站/抖音链接），不改文本，避免打断输入"""
        if self._suppress_room_text_signal:
            return
        self._sync_inline_buttons()
        detected = detect_live_platform(text)
        if detected is not None and detected != self.platform_combo.currentIndex():
            self.platform_combo.blockSignals(True)
            self.platform_combo.setCurrentIndex(int(detected))
            self.platform_combo.blockSignals(False)
            self.config.update_last_platform(int(detected))
            self._reload_room_history(int(detected), keep_current=True)
        self._update_room_info_label()
        self._update_avatar()

    @pyqtSlot()
    def on_room_input_editing_finished(self):
        """失焦/回车：归一化房间号并保存历史"""
        raw = self.room_id_edit.currentText().strip()
        if not raw:
            self._update_room_info_label()
            self._update_avatar()
            return
        platform = LivePlatform(self.platform_combo.currentIndex())
        room_id = normalize_room_input(raw, platform)
        if not room_id:
            gui_log("无法从输入中解析直播间ID，请检查链接或直接输入房间号", LogLevel.WARN)
            return
        self._set_room_text_quietly(room_id)
        self._save_room_id(room_id)
        self._request_room_info()

    @pyqtSlot(int)
    def on_room_history_activated(self, index: int):
        """从历史下拉选中一项（显示文本为空，房间号存在 UserRole）"""
        room_id = str(self.room_id_edit.itemData(index, Qt.ItemDataRole.UserRole) or "").strip()
        if not room_id:
            room_id = self.room_id_edit.itemText(index).strip()
        if room_id:
            self._set_room_text_quietly(room_id)
            self._save_room_id(room_id)
            self._request_room_info()

    @pyqtSlot(bool)
    def on_clear_room_clicked(self, checked: bool = False):
        """圆形 ×：只清除当前选择，保留历史记录"""
        platform = self.platform_combo.currentIndex()
        room_id = self._current_room_id()
        self._room_info_token += 1  # 让在途查询结果失效
        self._set_room_text_quietly("")
        self.config.update_last_room_id("")
        if room_id and self.selected_account and self.selected_account.last_room_id == room_id:
            self.config.update_account_room_id(
                self.selected_account.uid,
                self.selected_account.server_type,
                ""
            )
            self.selected_account.last_room_id = ""
        self._update_room_info_label()
        self._update_avatar()
        self._flash_status("已清除当前直播间（历史保留）")

    @pyqtSlot(int)
    def on_room_delete_requested(self, row: int):
        """下拉项删除键触发：直接删除，不再弹确认框（右键不删除）"""
        room_id = str(self.room_id_edit.itemData(row, Qt.ItemDataRole.UserRole) or "").strip()
        if not room_id:
            return
        platform = int(
            self.room_id_edit.itemData(row, Qt.ItemDataRole.UserRole + 1)
            or self.platform_combo.currentIndex()
        )

        current_id = self._current_room_id()
        self.config.remove_room(platform, room_id)
        self._room_info_token += 1  # 让在途查询失效
        if current_id == room_id:
            self._set_room_text_quietly("")
        self._reload_room_history(
            self.platform_combo.currentIndex(),
            keep_current=bool(current_id) and current_id != room_id,
        )
        self._update_room_info_label()
        self._update_avatar()
        self._flash_status("已删除历史直播间")
        gui_log(f"已删除直播间: {room_id}")

    def _save_room_id(self, room_id: str):
        """统一保存房间号：全局 + 当前平台历史 + 当前账号，并立即刷新下拉"""
        platform = self.platform_combo.currentIndex()
        self.config.update_last_room_id(room_id)
        self.config.update_room_history(platform, room_id)
        if self.selected_account:
            self.config.update_account_room_id(
                self.selected_account.uid,
                self.selected_account.server_type,
                room_id
            )
            self.selected_account.last_room_id = room_id
        # 不用等网络查询回来：保存成功当场就能在下拉里看到
        self._reload_room_history(platform, keep_current=True)
    
    @pyqtSlot(bool)
    def on_auto_start_changed(self, checked: bool):
        """自动开始改变"""
        self.config.update_auto_start(checked)
    
    @pyqtSlot(bool)
    def on_auto_exit_changed(self, checked: bool):
        """自动退出改变"""
        self.config.update_auto_exit(checked)

    @pyqtSlot(bool)
    def on_auto_confirm_changed(self, checked: bool):
        """自动二次确认改变"""
        self.config.update_auto_login(checked)

    def _update_log_output_menu(self, mode: str):
        """更新日志输出菜单勾选状态（非 frozen 模式才存在菜单项）"""
        if not hasattr(self, "action_log_console"):
            return
        self.action_log_console.setChecked(mode == "console")
        self.action_log_file.setChecked(mode == "file")

    def on_log_output_menu_changed(self, mode: str):
        """日志输出模式改变（设置菜单触发）
        
        使用 QTimer 延迟执行，避免菜单关闭期间修改 QAction 文本导致 Qt 内部冲突崩溃。
        """
        QTimer.singleShot(0, lambda: self._apply_log_output_mode(mode))

    def _apply_log_output_mode(self, mode: str):
        """实际应用日志输出模式"""
        self._update_log_output_menu(mode)
        Logger.set_output_mode(mode)
        self.config.update_log_output_mode(mode)

    def _update_log_level_menu(self, level: int):
        """更新日志等级菜单勾选状态"""
        self.action_log_debug.setChecked(level == 0)
        self.action_log_info.setChecked(level == 1)
        self.action_log_warn.setChecked(level == 2)
        self.action_log_error.setChecked(level == 3)

    def on_log_level_menu_changed(self, level: int):
        """日志等级改变（设置菜单触发）"""
        QTimer.singleShot(0, lambda: self._apply_log_level(level))

    def _apply_log_level(self, level: int):
        """实际应用日志等级"""
        self._update_log_level_menu(level)
        Logger.set_log_level(level)
        self.config.update_log_level(level)
    
    @pyqtSlot(QTableWidgetItem)
    def on_table_clicked(self, item: QTableWidgetItem):
        """表格单击选中账号"""
        self.select_account_by_row(item.row())

    def _update_hover_row(self, row: int):
        """更新悬浮高亮行"""
        if row == self._hovered_row:
            return

        # 阻断信号：setBackground 会触发 itemChanged，避免误保存
        self.account_table.blockSignals(True)

        # 清除旧的高亮行（恢复默认背景）
        if self._hovered_row >= 0 and self._hovered_row < self.account_table.rowCount():
            for col in range(self.account_table.columnCount()):
                item = self.account_table.item(self._hovered_row, col)
                if item:
                    item.setBackground(QBrush())  # 空QBrush表示默认背景

        # 设置新的高亮行
        if row >= 0:
            for col in range(self.account_table.columnCount()):
                item = self.account_table.item(row, col)
                if item:
                    item.setBackground(QBrush(QColor(theme.HOVER_SOFT)))

        self.account_table.blockSignals(False)
        self._hovered_row = row

    def on_table_hover(self, index: QModelIndex):
        """表格悬浮时整行高亮"""
        if index.isValid():
            self._update_hover_row(index.row())

    @pyqtSlot(QTableWidgetItem)
    def on_table_double_clicked(self, item: QTableWidgetItem):
        """表格双击编辑（备注列可编辑）"""
        row = item.row()
        if item.column() == 4:  # 备注列
            self.account_table.editItem(item)
        else:
            # 选中账号
            self.select_account_by_row(row)

    @pyqtSlot(QTableWidgetItem)
    def on_table_item_changed(self, item: QTableWidgetItem):
        """表格项目修改后保存"""
        row = item.row()
        # 获取该行的账号信息
        uid_item = self.account_table.item(row, 1)
        server_item = self.account_table.item(row, 3)
        if not (uid_item and server_item):
            return

        uid = uid_item.text()
        server_type = 1 if server_item.text() == "官服" else 2

        if item.column() == 4:  # 备注列
            notes = item.text()
            self.account_manager.update_notes(uid, server_type, notes)
            main_log(f"备注已保存: uid={uid}, server={server_type}, notes={notes}")

        # 恢复禁用编辑触发器
        self.account_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    
    @pyqtSlot()
    def on_context_menu(self):
        """右键菜单"""
        menu = QMenu()
        
        # 获取当前选中的行
        current_row = self.account_table.currentRow()
        if current_row < 0:
            current_row = 0
        
        uid_item = self.account_table.item(current_row, 1)
        
        add_action = menu.addAction("添加账号")
        add_action.triggered.connect(self.show_add_account_dialog)
        
        if uid_item:
            # 先选中该行
            self.select_account_by_row(current_row)
            
            if self.selected_account:
                # 编辑MID
                edit_mid_action = menu.addAction("编辑MID")
                edit_mid_action.triggered.connect(self.edit_account_mid)
                
                menu.addSeparator()
                
                # 检查当前选中账号是否为默认账号
                is_default = self.config.is_default_account(
                    self.selected_account.uid, 
                    self.selected_account.server_type
                )
                has_default = bool(self.config.get_default_account()[0])
                
                if is_default:
                    unset_action = menu.addAction("取消设置为默认账号")
                    unset_action.triggered.connect(self.clear_default)
                else:
                    text = "替换为默认账号" if has_default else "设置为默认账号"
                    set_default_action = menu.addAction(text)
                    set_default_action.triggered.connect(self.set_as_default)
                
                delete_action = menu.addAction("删除账号")
                delete_action.triggered.connect(self.delete_selected_account)
        
        menu.exec(QCursor.pos())
    
    def set_as_default(self):
        """设置为默认账号"""
        if self.selected_account:
            self.config.set_default_account(
                self.selected_account.uid,
                self.selected_account.server_type
            )
            # 刷新表格显示
            self.load_accounts()
            msg = f"已将「{self.selected_account.name}」设置为默认账号"
            gui_log(msg)
            QMessageBox.information(self, "成功", msg)

    def clear_default(self):
        """取消默认账号"""
        self.config.clear_default_account()
        # 刷新表格显示
        self.load_accounts()
        msg = "已取消默认账号"
        gui_log(msg)
        QMessageBox.information(self, "成功", msg)

    def edit_account_mid(self):
        """编辑账号的MID"""
        if not self.selected_account:
            return
        
        old_mid = self.selected_account.mid or ""
        mid, ok = QInputDialog.getText(
            self, "编辑MID",
            f"为账号「{self.selected_account.name}」输入MID：",
            QLineEdit.EchoMode.Normal,
            old_mid
        )
        if ok and mid.strip():
            self.account_manager.update_mid(
                self.selected_account.uid,
                self.selected_account.server_type,
                mid.strip()
            )
            self.load_accounts()
            QMessageBox.information(self, "成功", f"已更新账号「{self.selected_account.name}」的MID")
            gui_log(f"更新账号MID: {self.selected_account.name} -> {mid.strip()}")
    
    @pyqtSlot(str, int, int)
    def on_qrcode_detected(self, qr_data: str, game_type_val: int, app_id: int):
        """
        检测到游戏二维码（来自 ScreenScanner/StreamScanner 的 qrcode_game_detected 信号）
        此信号已经在扫描器中经过 C++ 风格的验证（URL长度>=85 + offset 79 匹配游戏类型）

        C++ 对应：QRCodeForScreen::LoginOfficial / QRCodeForStream::LoginOfficial
        官方服流程：PandaScanQRCode(scanUrl,ticket,gameType) 获取 passport 二维码
                  → ScanPassportQRLogin + ConfirmPassportQRLogin（使用已登录账号的 stoken/mid）
        B服(崩坏3)流程：scanCheck + scanConfirm
        """
        qr_detail = (
            f"检测到游戏二维码: game={GameType(game_type_val).name}, app_id={app_id}, "
            f"{qr_summary(qr_data)}"
        )
        qr_log(qr_detail)
        always_log(qr_detail, tag="scanner")

        # 二次硬门槛（对齐 Rust scanner.rs::process_qr）：扫描器已挡过一次，
        # 这里再挡一次防止其它调用方直接 emit 信号绕过。活动码含 hk4e 字样会
        # 被关键词误判 → app_id 与端点错配 → -104，必须在派发前停掉。
        if not is_game_login_qr(qr_data):
            qr_log(f"忽略非游戏登录码(缺 app_id/ticket): {qr_summary(qr_data)}", LogLevel.DEBUG)
            return

        # ticket 从 URL 参数取（对齐 Rust ticket_from_url），末尾 24 字符兜底
        ticket = ticket_from_url(qr_data) or self._extract_ticket_from_qr(qr_data)
        if not ticket:
            qr_log("无法提取ticket", LogLevel.WARN)
            return
        # 脱敏：只打 ticket 前 8 位，不把完整凭证写进日志（优化.md P1-日志要求）
        qr_log(f"Ticket前8位={ticket[:8]}, app_id={app_id}")

        if not self.selected_account:
            gui_log("请先选择一个账号", LogLevel.WARN)
            QMessageBox.warning(self, "提示", "请先选择一个账号")
            return

        biz_key = biz_key_from_url(qr_data)

        # 对齐 C++ QRCodeForScreen/Stream：按服务器类型分流
        if self.selected_account.server_type == int(ServerType.BiliBili):
            # 崩坏3 B服：scanCheck + scanConfirm
            self.process_bilibili_login(ticket, qr_data)
        else:
            # 官服：PandaScan + passport 扫码/确认（biz_key 决定新游戏端点）
            self.process_official_screen_login(ticket, app_id, biz_key)

    @staticmethod
    def _extract_ticket_from_qr(qr_data: str) -> str:
        """从二维码URL提取 ticket（对齐 C++ parseOfficialQRCode: ticket → tk → 末尾24字符）"""
        try:
            parsed = urlparse(qr_data)
            params = parse_qs(parsed.query)
            t = params.get("ticket", [""])[0] or params.get("tk", [""])[0]
            if t:
                return t
        except Exception:
            pass
        return qr_data[-24:] if len(qr_data) >= 24 else ""

    def process_official_screen_login(self, ticket: str, app_id: int, biz_key: str = ""):
        """官服屏幕/直播扫码登录（对齐 C++ LoginOfficial → PandaScanQRCode → continueLastLogin）

        1. PandaScanQRCode：向游戏内二维码 scan 端点发送扫码请求，获取 passport 二维码 URL
        2. 自动确认开启则直接继续；否则弹出确认对话框
        3. ScanPassportQRLogin + ConfirmPassportQRLogin：使用已登录账号的 stoken/mid 完成授权

        biz_key 来自二维码 URL，新游戏（星布谷地 hyg_cn）靠它选端点，不能只靠 app_id。
        """
        t_login_start = time.monotonic()
        account = self.selected_account

        # 参考 ErYouScanner v2.0.3：不做账号预检，直接用账号 token 走
        # passport 二维码扫码/确认；登录态由后续接口自己判断。
        qr_log("account precheck disabled; starting scan directly", LogLevel.DEBUG)
        if ACCOUNT_PRECHECK_ENABLED and not self.api.check_stoken_valid(account.token, account.mid):
            gui_log("账号登录状态失效（stoken 校验失败）", LogLevel.ERROR)
            QMessageBox.warning(self, "提示", "登录状态失效，\n请重新添加账号！")
            return

        # biz_key 优先选端点（星布谷地 hyg_cn），对齐 Rust scan_url_for_biz
        scan_url = MhyApi.get_qrcode_scan_url(app_id, biz_key)
        qr_log(
            f"PandaScanQRCode: scan_url={scan_url}, app_id={app_id}, biz_key={biz_key or '空'}",
            LogLevel.DEBUG,
        )

        t_panda = time.monotonic()
        passport_url, retcode = self.api.panda_scan_qrcode(scan_url, ticket, app_id)
        # 过期即换：panda_scan 返回 -106 时从 StreamScanner 环形缓冲取更新的未发送 ticket 再试（≤2 次）
        tried = {ticket}
        if self.stream_scanner:
            self.stream_scanner.mark_ticket_sent(ticket)
        swaps = 0
        while not passport_url and retcode == PANDA_RETCODE_QR_EXPIRED and swaps < 2:
            cands = self.stream_scanner.get_recent_tickets(exclude=ticket) if self.stream_scanner else []
            cands = [u for u in cands if ticket_from_url(u) not in tried]
            if not cands:
                break
            cand_url = cands[0]
            cand_ticket = ticket_from_url(cand_url)
            if not cand_ticket:
                break
            time.sleep(0.05)
            tried.add(cand_ticket)
            if self.stream_scanner:
                self.stream_scanner.mark_ticket_sent(cand_ticket)
            ticket = cand_ticket
            qr_data = cand_url
            gt, _ = get_game_type_from_url(cand_url)
            app_id = app_id_from_url(cand_url, gt)
            scan_url = MhyApi.get_qrcode_scan_url(app_id, biz_key)
            swaps += 1
            qr_log(f"过期即换：缓冲中更新的 ticket 前8位={cand_ticket[:8]}***（第 {swaps} 次）", LogLevel.INFO)
            passport_url, retcode = self.api.panda_scan_qrcode(scan_url, ticket, app_id)
        panda_ms = (time.monotonic() - t_panda) * 1000
        if not passport_url:
            # 按 retcode 分级（对齐 Rust commands.rs::panda_scan）：
            # -107 已用 / -106 过期 / -104 非登录码，都是可预期的"非程序错误"，
            # 用 WARN 记日志并给用户明确提示，绝不弹「扫码确认失败」误导为崩溃。
            # 任何失败都在这里 return，停掉后续 passport 确认流程。
            level = (
                LogLevel.WARN if retcode in PANDA_BENIGN_RETCODES else LogLevel.ERROR
            )
            panda_detail = (
                f"PandaScan: app_id={app_id}, biz_key={biz_key or '空'}, "
                f"retcode={retcode}, passportUrl长度={len(passport_url)}"
            )
            qr_log(panda_detail, level)
            always_log(
                panda_detail, tag="Login",
                level="WARN" if retcode in PANDA_BENIGN_RETCODES else "ERROR",
            )
            if retcode == PANDA_RETCODE_QR_USED:
                self._qr_used_count += 1
                gui_log(
                    f"二维码已被使用，等待下一张二维码…（第 {self._qr_used_count} 次）",
                    LogLevel.WARN,
                )
            elif retcode == PANDA_RETCODE_QR_EXPIRED:
                gui_log("二维码已过期，等待下一张二维码…", LogLevel.WARN)
            elif retcode == PANDA_RETCODE_NOT_LOGIN_QR:
                # -104：app_id 与端点错配 / 不是游戏登录码。明确提示并停止后续
                # 确认流程，避免用户误以为登录成功而继续等。
                self._qr_used_count = 0
                gui_log(
                    "这不是游戏登录二维码（或已失效），已跳过。请确认扫描的是游戏内登录码。",
                    LogLevel.WARN,
                )
                qr_log("retcode=-104：停止后续 passport 确认流程", LogLevel.WARN)
            else:
                gui_log(f"扫码失败（错误码 {retcode}），等待下一张二维码…", LogLevel.ERROR)
            return

        # 拿到有效 passport 二维码，重置「已被使用」计数
        self._qr_used_count = 0

        # 停止扫描（与 C++ 检测到后即 stop() 一致）
        if self.is_screen_scanning:
            self.toggle_screen_scan()
        if self.is_stream_scanning:
            self.toggle_stream_scan()

        # 手动确认：弹出对话框让用户确认（自动确认则跳过）
        if not self.config.config.auto_login:
            self._set_window_to_front()
            game_name = self.GAME_NAMES.get(GameType(app_id), "未知游戏")
            info = f"正在使用账号 {account.name}\n登录 {game_name}\n\n确认登录？"
            reply = QMessageBox.question(
                self, "登录确认", info,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if reply != QMessageBox.StandardButton.Yes:
                qr_log("用户取消确认")
                return

        # 对齐 C++ continueLastLogin：需要 mid 才能将 stoken 用于 passport 授权
        if not account.mid:
            qr_log("账号缺少 mid，无法完成 passport 扫码", LogLevel.WARN)
            QMessageBox.warning(self, "错误", self.MID_HELP_TEXT)
            return

        # 对齐 ErYouScanner / DSVVA-MHY_Scanner：扫码热路径不做 v2_ 兑换，
        # 直接拿原 token 走 passport scan/confirm（api._passport_qr_login 已 stoken/stoken_v2 双试）。
        # v2_ -> 长效 stoken 仅由后台 _prewarm_v2_exchange 顺手尝试并落盘，绝不阻塞扫码。

        t_scan = time.monotonic()
        ok = self.api.scan_passport_qr_login(passport_url, account.token, account.mid)
        scan_ms = (time.monotonic() - t_scan) * 1000
        if not ok:
            gui_log("扫码二次确认失败！", LogLevel.ERROR)
            QMessageBox.warning(self, "提示", "扫码二次确认失败！")
            return

        t_confirm = time.monotonic()
        ok = self.api.confirm_passport_qr_login(passport_url, account.token, account.mid)
        confirm_ms = (time.monotonic() - t_confirm) * 1000
        status = "SUCCESS" if ok else "FAILED"
        qr_log(f"扫码登录收尾: status={status} panda_ms={panda_ms:.1f} scan_ms={scan_ms:.1f} "              f"confirm_ms={confirm_ms:.1f} total_ms={(time.monotonic() - t_login_start) * 1000:.1f}", LogLevel.INFO)
        if ok:
            gui_log("扫码登录成功！")
            QMessageBox.information(self, "成功", "扫码登录成功！")
            if self.config.config.auto_exit:
                self.close()
        else:
            gui_log("扫码确认失败！", LogLevel.ERROR)
            QMessageBox.warning(self, "失败", "扫码确认失败！")
    
    @pyqtSlot(bool)
    def on_scan_finished(self, success: bool):
        """扫描完成"""
        scanner_log(f"扫描结束: {'成功' if success else '失败'}")
    
    @pyqtSlot(str)
    def on_scan_error(self, error: str):
        """扫描错误"""
        scanner_log(f"扫描错误: {error}", LogLevel.WARN)
        gui_log(f"扫描错误: {error}", LogLevel.WARN)
        QMessageBox.warning(self, "扫描错误", error)
    
    # ========== 功能函数 ==========
    
    def toggle_stay_on_top(self, checked: bool):
        """切换窗口置顶状态"""
        if checked:
            self.setWindowFlags(
                self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint
            )
            main_log("窗口已置顶")
        else:
            self.setWindowFlags(
                self.windowFlags() & ~Qt.WindowType.WindowStaysOnTopHint
            )
            main_log("窗口已取消置顶")
        self.show()
    
    def select_account_by_row(self, row: int):
        """通过行号选中账号"""
        if row < 0 or row >= self.account_table.rowCount():
            return
        
        # 设置整行选中
        self.account_table.selectRow(row)
        
        uid = self.account_table.item(row, 1).text()
        server_type = self.get_server_type_from_table(row)
        
        self.selected_account = self.account_manager.get_account(uid, server_type)
        
        # 用户名加粗：仅选中行加粗
        for r in range(self.account_table.rowCount()):
            item = self.account_table.item(r, 2)
            if item:
                item.setFont(theme.app_font(theme.FS_BODY, bold=False))
        name_item = self.account_table.item(row, 2)
        if name_item:
            name_item.setFont(theme.app_font(theme.FS_BODY, bold=True))
        
        if self.selected_account:
            self._set_account_label(self.selected_account.name)
            self.api.set_server_type(ServerType(self.selected_account.server_type))
            self.api.set_game_type(GameType(self.selected_account.game_type))
            main_log(f"选中账号: {self.selected_account.name}, uid={uid}, server={server_type}, game={self.selected_account.game_type}")
            if self.selected_account.last_room_id:
                self._set_room_text_quietly(self.selected_account.last_room_id)
        
        self._update_room_info_label()
        self._update_avatar()
        
        self._update_default_action_text()
        self._prewarm_v2_exchange()
    
    def _prewarm_v2_exchange(self):
        """后台预兑换 v2_ 凭据：成功则落盘长效 stoken，失败则缓存结论，
        使扫码热路径不再重复三级 getGameToken（省约 0.85s）。"""
        acc = self.selected_account
        if not acc or not str(getattr(acc, 'token', '')).startswith('v2_'):
            return
        token, uid, mid = acc.token, acc.uid, acc.mid
        gen = self._room_info_token

        def worker():
            try:
                ret, real_token, real_mid = self.api.exchange_v2_to_stoken(token, uid, mid)
                if ret == 0 and real_token:
                    QTimer.singleShot(0, lambda: self._on_v2_exchanged(gen, token, real_token, real_mid))
            except Exception as _e:
                qr_log(f'v2_ 后台预兑换异常: {_e}', LogLevel.DEBUG)

        threading.Thread(target=worker, daemon=True).start()

    def _on_v2_exchanged(self, gen: int, old_token: str, real_token: str, real_mid: str):
        """主线程落盘后台兑换成功的长效 stoken。"""
        if gen != self._room_info_token:
            return
        acc = self.selected_account
        if not acc or acc.token != old_token:
            return
        acc.token = real_token
        if real_mid:
            acc.mid = real_mid
        try:
            self.config.save_accounts()
            qr_log('v2_ 后台预兑换成功，已落盘长效 stoken', LogLevel.INFO)
        except Exception as _e:
            qr_log(f'保存预兑换 stoken 失败: {_e}', LogLevel.WARN)

    def _update_default_action_text(self):
        """根据当前选中账号更新菜单栏和右键菜单文字"""
        if not self.selected_account:
            return
        
        is_default = self.config.is_default_account(
            self.selected_account.uid,
            self.selected_account.server_type
        )
        has_default = bool(self.config.get_default_account()[0])
        
        if is_default:
            self.set_default_action.setText("取消设置为默认账号")
            self.set_default_action.triggered.disconnect()
            self.set_default_action.triggered.connect(self.clear_default)
        else:
            if has_default:
                self.set_default_action.setText("替换为默认账号")
            else:
                self.set_default_action.setText("设置为默认账号")
            self.set_default_action.triggered.disconnect()
            self.set_default_action.triggered.connect(self.set_default_account)
    
    def get_server_type_from_table(self, row: int) -> int:
        """从表格行获取服务器类型"""
        server_text = self.account_table.item(row, 3).text()
        if "BiliBili" in server_text:
            return int(ServerType.BiliBili)
        return int(ServerType.Official)
    
    def process_qr_login(self, ticket: str, qr_data: str, app_id: int = 1):
        """处理二维码登录"""
        if not self.selected_account:
            gui_log("请先选择一个账号", LogLevel.WARN)
            QMessageBox.warning(self, "提示", "请先选择一个账号")
            return

        # 停止扫描
        if self.is_screen_scanning:
            self.toggle_screen_scan()
        if self.is_stream_scanning:
            self.toggle_stream_scan()

        # 从QR码URL中提取biz_key（可能需要用于API请求）
        biz_key = ""
        try:
            parsed = urlparse(qr_data)
            params = parse_qs(parsed.query)
            biz_key = params.get("biz_key", [""])[0]
            qr_log(f"biz_key={biz_key}", LogLevel.DEBUG)
        except Exception as e:
            qr_log(f"解析biz_key失败: {e}", LogLevel.WARN)

        # 根据服务器类型处理登录
        if self.selected_account.server_type == int(ServerType.Official):
            self.process_official_login(ticket, app_id, biz_key)
        else:
            self.process_bilibili_login(ticket, qr_data)
    
    def process_official_login(self, ticket: str, app_id: int = 1, biz_key: str = ""):
        """处理官服登录 - 多线程轮询等待扫码确认"""
        qr_log(f"开始轮询等待扫码: ticket={ticket}, app_id={app_id}, biz_key={biz_key}")

        # 停止之前的轮询（如果有）
        self._stop_polling()

        # 保存 app_id（信号发出时 worker 可能已被清理）
        self._polling_app_id = app_id
        self._polling_biz_key = biz_key

        # 创建新线程和工作对象
        self._polling_thread = QThread()
        self._polling_worker = QRCodePollingWorker(self.api, ticket, app_id, biz_key)
        self._polling_worker.moveToThread(self._polling_thread)

        # 连接信号
        self._polling_thread.started.connect(self._polling_worker.start)
        self._polling_worker.poll_update.connect(self._on_polling_update)
        self._polling_worker.qr_scanned.connect(self._on_qr_scanned)
        self._polling_worker.qr_confirmed.connect(self._on_qr_confirmed)
        self._polling_worker.qr_expired.connect(self._on_qr_expired)
        self._polling_worker.qr_timeout.connect(self._on_qr_timeout)
        self._polling_worker.error.connect(self._on_polling_error)

        # 线程结束时清理
        self._polling_thread.finished.connect(self._on_polling_finished)

        # 启动线程
        self._polling_thread.start()
    
    def _stop_polling(self):
        """停止轮询线程"""
        # 先通知 worker 停止（设置标志位）
        if self._polling_worker:
            self._polling_worker.stop()
        if self._polling_thread:
            self._polling_thread.quit()
            if not self._polling_thread.wait(3000):
                poll_log("线程未在3秒内结束，强制terminate", LogLevel.WARN)
                self._polling_thread.terminate()
                self._polling_thread.wait(1000)
            if not self._polling_thread.isRunning():
                self._polling_thread.deleteLater()
            self._polling_thread = None
            self._polling_worker = None
    
    def _on_polling_update(self, attempt: int, state_name: str, uid: str):
        """轮询状态更新"""
        poll_log(f"第{attempt}次查询: state={state_name}, uid={uid}", LogLevel.DEBUG)
    
    def _on_qr_scanned(self, uid: str, token: str, ticket: str):
        """
        二维码已被扫码（游戏端显示"扫码成功，请在手机上确认登录"）
        如果开启了自动确认，则立即调用 confirm_qrcode 完成登录
        """
        qr_log(f"已扫码: uid={uid}, auto_login={self.config.config.auto_login}")

        # 保存确认信息
        self._confirmed_uid = uid
        self._confirmed_token = token
        self._confirmed_ticket = ticket

        if self.config.config.auto_login:
            qr_log("自动确认已开启，立即确认登录")
            self._do_confirm_login()
        else:
            qr_log("自动确认未开启，等待手机确认...")

    def _on_qr_confirmed(self, uid: str, token: str, ticket: str):
        """
        二维码已确认
        - auto_login=True:  已在 _on_qr_scanned 中调用过 confirm_qrcode，此处直接报告成功
        - auto_login=False: 用户在手机上点击了确认，需要弹窗确认或调用 _do_confirm_login
        """
        qr_log(f"确认成功! uid={uid}")

        # 保存确认信息
        self._confirmed_uid = uid
        self._confirmed_token = token
        self._confirmed_ticket = ticket

        if self.config.config.auto_login:
            # 已在 _on_qr_scanned 中调用过 confirm_qrcode，此处直接报告成功
            qr_log("登录成功!（自动确认已完成）")
            self._stop_polling()
            gui_log("扫码成功！")
            QMessageBox.information(self, "提示", "扫码成功！")
            if self.config.config.auto_exit:
                self.close()
        else:
            # 手动确认：弹出对话框让用户确认
            self._show_login_confirm_dialog()

    def _do_confirm_login(self):
        """执行确认登录（参考C++ continueLastLogin）
        发送 confirm_qrcode 请求后不立即停止轮询，
        让轮询检测到 Confirmed 状态后由 _on_qr_confirmed 统一处理成功/失败。
        """
        uid = getattr(self, '_confirmed_uid', '')
        token = getattr(self, '_confirmed_token', '')
        ticket = getattr(self, '_confirmed_ticket', '')
        app_id = getattr(self, '_polling_app_id', 1)
        biz_key = getattr(self, '_polling_biz_key', '')

        if not uid:
            qr_log("无确认信息", LogLevel.WARN)
            self._stop_polling()
            return

        qr_log(f"调用 confirm_qrcode: ticket={ticket}, uid={uid}, app_id={app_id}", LogLevel.DEBUG)
        success = self.api.confirm_qrcode(ticket, uid, token, app_id, biz_key)
        qr_log(f"confirm_qrcode 返回: {success}", LogLevel.DEBUG)

        if success:
            qr_log("confirm_qrcode 成功，等待服务端确认...")
            # 不停止轮询，让 _on_qr_confirmed 处理后续流程
        else:
            qr_log("confirm_qrcode 失败，停止轮询", LogLevel.WARN)
            self._stop_polling()
            gui_log("扫码二次确认失败！", LogLevel.ERROR)
            QMessageBox.warning(self, "提示", "扫码二次确认失败！")

    def _handle_game_qr_confirm(self, ticket: str, app_id: int, biz_key: str = ""):
        """
        处理游戏内二维码确认（参考C++: scan→直接confirm，无query轮询）
        C++ 对应流程:
          ScanQRLogin(scanUrl, ticket, gameType)
          → if auto_login: continueLastLogin()
          → else: emit loginConfirm → 用户点击 → continueLastLogin()
            → ConfirmQRLogin(confirmUrl, uid, gameToken, ticket, gameType)
        """
        account = self.selected_account
        if not account:
            QMessageBox.warning(self, "提示", "请先选择一个账号")
            return

        # 停止扫描（与 process_qr_login 一致）
        if self.is_screen_scanning:
            self.toggle_screen_scan()
        if self.is_stream_scanning:
            self.toggle_stream_scan()

        # 参考 C++: 如果不是自动登录，弹出确认对话框
        if not self.config.config.auto_login:
            self._set_window_to_front()

            game_name = self.GAME_NAMES.get(GameType(account.game_type), "未知游戏")
            info = f"正在使用账号 {account.name}\n登录 {game_name}\n\n确认登录？"

            reply = QMessageBox.question(
                self, "登录确认", info,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if reply != QMessageBox.StandardButton.Yes:
                qr_log("用户取消确认")
                return

        # 参考 C++ GetGameTokenByStoken：通过 stoken 获取 game_token
        # account.token 是 stoken（长票据），必须通过 mid 转换为 game_token（短票据）
        # C++ 中如果获取失败直接 AccountError 并 return
        if not account.mid:
            qr_log("账号缺少 mid，无法将 stoken 转换为 game_token", LogLevel.WARN)
            QMessageBox.warning(self, "错误", self.MID_HELP_TEXT)
            return

        try:
            code, game_token = self.api.get_game_token_by_stoken(account.token, account.mid)
            if code != 0 or not game_token:
                qr_log(f"通过 stoken 获取 game_token 失败，code={code}", LogLevel.WARN)
                QMessageBox.warning(self, "错误", f"登录凭证获取失败（code={code}）！\n请检查账号 token 和 MID 是否有效。")
                return
            qr_log("通过 stoken 获取 game_token 成功")
        except Exception as e:
            qr_log(f"获取 game_token 异常: {e}", LogLevel.ERROR)
            QMessageBox.warning(self, "错误", f"登录凭证获取异常：{e}")
            return

        # 参考 C++ ConfirmQRLogin：scan 后直接 confirm（无 biz_key）
        qr_log(f"confirm_qrcode: ticket={ticket}, uid={account.uid}, app_id={app_id}", LogLevel.DEBUG)
        success = self.api.confirm_qrcode(ticket, account.uid, game_token, app_id)
        qr_log(f"confirm_qrcode 返回: {success}", LogLevel.DEBUG)

        if success:
            gui_log("扫码登录成功！")
            QMessageBox.information(self, "成功", "扫码登录成功！")
            if self.config.config.auto_exit:
                self.close()
        else:
            gui_log("扫码确认失败！", LogLevel.ERROR)
            QMessageBox.warning(self, "失败", "扫码确认失败！")

    def _show_login_confirm_dialog(self):
        """弹出登录确认对话框（参考C++ loginConfirmTip）"""
        if not self.selected_account:
            self._stop_polling()
            return

        # 获取账号信息
        account_name = self.selected_account.name
        game_type = GameType(self.selected_account.game_type)

        game_name = self.GAME_NAMES.get(game_type, "未知游戏")

        info = f"正在使用账号 {account_name}\n登录 {game_name}\n\n确认登录？"

        # 设置窗口到前台
        self._set_window_to_front()

        reply = QMessageBox.question(
            self, "登录确认", info,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )

        self._stop_polling()

        if reply == QMessageBox.StandardButton.Yes:
            self._do_confirm_login()
        # 如果选 No，就直接停止，不做任何事

    def _set_window_to_front(self):
        """将窗口置顶并激活"""
        self.showNormal()
        self.activateWindow()
        self.raise_()
    
    def _on_qr_expired(self):
        """二维码已过期"""
        poll_log("二维码已过期")
        gui_log("二维码已过期，请重新生成", LogLevel.WARN)
        QMessageBox.warning(self, "登录失败", "二维码已过期，请重新生成")
        self._stop_polling()

    def _on_qr_timeout(self):
        """轮询超时"""
        poll_log("等待超时")
        gui_log("等待扫码超时，请重试。", LogLevel.WARN)
        QMessageBox.warning(self, "登录失败", "等待扫码超时，请重试。")
        self._stop_polling()
    
    def _on_polling_error(self, error_msg: str):
        """轮询错误"""
        poll_log(f"轮询错误: {error_msg}", LogLevel.WARN)
    
    def _on_polling_finished(self):
        """轮询线程结束"""
        poll_log("轮询线程结束")
    
    def process_bilibili_login(self, ticket: str, qr_data: str):
        """处理B站登录（对齐 C++ LoginBH3BiliBili → scanCheck + scanConfirm）"""
        # 崩坏3B站服登录
        uid = self.selected_account.uid
        token = self.selected_account.token
        name = self.selected_account.name

        # 停止扫描（与 C++ 检测到后即 stop() 一致）
        if self.is_screen_scanning:
            self.toggle_screen_scan()
        if self.is_stream_scanning:
            self.toggle_stream_scan()

        # 对齐 C++ scanCheck：先通知服务器已扫描
        if not self.api.bh3_qrcode_scan(ticket):
            gui_log("扫码确认失败！", LogLevel.WARN)
            QMessageBox.warning(self, "提示", "扫码确认失败！")
            return

        result = self.api.bh3_qrcode_confirm(ticket, uid, token, name)

        bili_log(f"B站登录结果: ticket={ticket[:12]}..., uid={uid}, result={result.name}", LogLevel.DEBUG, console_only=True)
        if result == ScanRet.SUCCESS:
            gui_log("扫码登录成功！")
            QMessageBox.information(self, "登录成功", "扫码登录成功！")

            if self.action_auto_exit.isChecked():
                self.close()
        else:
            gui_log(f"扫码登录失败 (错误码: {result})", LogLevel.ERROR)
            QMessageBox.warning(self, "登录失败", f"扫码登录失败 (错误码: {result})")
    
    def start_screen_scan(self):
        """开始屏幕扫描"""
        if self.is_screen_scanning:
            return

        # 如果有选中账号，确保API类型与账号匹配
        if self.selected_account:
            self.api.set_game_type(GameType(self.selected_account.game_type))
            self.api.set_server_type(ServerType(self.selected_account.server_type))
            main_log(f"开始屏幕扫描: 账号={self.selected_account.name}, game={self.selected_account.game_type}, server={self.selected_account.server_type}")
        else:
            main_log("开始屏幕扫描: 未选择账号")

        self.screen_scanner = ScreenScanner()
        # 连接已验证的游戏二维码信号（C++ 风格：已在扫描器中验证 URL[79:82] 匹配游戏类型）
        self.screen_scanner.qrcode_game_detected.connect(self.on_qrcode_detected)
        self.screen_scanner.scan_finished.connect(self.on_scan_finished)
        self.screen_scanner.scan_error.connect(self.on_scan_error)

        self.screen_scanner.start()
        self.is_screen_scanning = True

        self._set_scan_button_state(self.btn_screen_scan, True)
        self._set_hint("正在监视屏幕...")
        always_log("已启动屏幕监视", tag="scanner")
    
    def stop_screen_scan(self):
        """停止屏幕扫描"""
        if self.screen_scanner:
            self.screen_scanner.stop()
            try:
                self.screen_scanner.quit()
                if not self.screen_scanner.wait(2000):  # 等待最多2秒
                    scanner_log("屏幕扫描线程未能及时停止", LogLevel.WARN)
            except Exception as e:
                main_log(f"停止屏幕扫描时出错: {e}", LogLevel.WARN)
            self.screen_scanner = None

        self.is_screen_scanning = False
        self._set_scan_button_state(self.btn_screen_scan, False)
        self._set_hint("屏幕监视已停止")
        QTimer.singleShot(1000, self._set_hint_empty)
        main_log("屏幕扫描已停止")
        always_log("已停止屏幕监视", tag="scanner")
        self._screen_auto_started = False
    
    def toggle_screen_scan(self):
        """切换屏幕扫描状态"""
        if self.is_screen_scanning:
            self.stop_screen_scan()
        else:
            self.start_screen_scan()
    
    def start_stream_scan(self):
        """开始直播流扫描"""
        raw_input = self.room_id_edit.currentText().strip()
        if not raw_input:
            gui_log("请输入直播间ID", LogLevel.WARN)
            QMessageBox.warning(self, "输入错误", "请输入直播间ID")
            return

        # 平台自动识别 + 房间号归一化（防止未失焦就点扫描）
        detected = detect_live_platform(raw_input)
        platform = detected if detected is not None else LivePlatform(self.platform_combo.currentIndex())
        room_id = normalize_room_input(raw_input, platform)
        if not room_id:
            gui_log("无法解析直播间ID，请检查输入", LogLevel.WARN)
            QMessageBox.warning(self, "输入错误", "无法解析直播间ID，请检查输入")
            return
        # 同步回 UI 与配置（含历史）
        self.platform_combo.blockSignals(True)
        self.platform_combo.setCurrentIndex(int(platform))
        self.platform_combo.blockSignals(False)
        self._set_room_text_quietly(room_id)
        self._save_room_id(room_id)

        # 获取直播流URL
        live_info = get_live_info(platform, room_id)

        # 开扫结果直接回写缓存，避免下次再查一次；查询失败用 ok=false 标记为「未查询」
        cached_detail = dict(self.config.get_room_detail(int(platform), room_id))
        checked_at = datetime.now().isoformat(timespec="seconds")
        if live_info.status == LiveStreamStatus.Normal:
            cached_detail.update({"is_live": True, "ok": True, "checked_at": checked_at})
        elif live_info.status in (LiveStreamStatus.NotLive, LiveStreamStatus.Absent):
            cached_detail.update({"is_live": False, "ok": True, "checked_at": checked_at})
        else:
            cached_detail.update({"ok": False, "checked_at": checked_at})
        self.config.update_room_detail(int(platform), room_id, cached_detail)
        self._reload_room_history(int(platform), keep_current=True)
        self._update_room_info_label()
        self._update_avatar()

        if live_info.status == LiveStreamStatus.Absent:
            gui_log("直播间不存在", LogLevel.WARN)
            QMessageBox.warning(self, "错误", "直播间不存在")
            return

        if live_info.status == LiveStreamStatus.NotLive:
            gui_log("该直播间未开播", LogLevel.WARN)
            QMessageBox.warning(self, "提示", "该直播间未开播")
            return

        if live_info.status != LiveStreamStatus.Normal or not live_info.link:
            if live_info.status == LiveStreamStatus.Error and platform == LivePlatform.BiliBili:
                gui_log("无法获取B站直播流（请检查控制台日志排查：Cookie是否过期、直播间是否限区等）", LogLevel.ERROR)
                QMessageBox.warning(self, "错误", "无法获取B站直播流\n请检查控制台日志排查：Cookie是否过期、直播间是否限区等")
            else:
                gui_log("无法获取直播流", LogLevel.ERROR)
                QMessageBox.warning(self, "错误", "无法获取直播流")
            return
        
        self.current_stream_url = live_info.link
        # 流地址只记平台/房间号/长度，不写完整 URL（对齐 Rust 脱敏）
        main_log(f"开始直播扫描: 平台={platform.name}, 房间号={room_id}, 流URL长度={len(live_info.link)}")
        always_log(
            f"已启动直播间监视: platform={platform.name}, room={room_id}", tag="scanner"
        )
        
        # 启动 StreamScanner 从直播流中检测二维码
        self.stream_scanner = StreamScanner()
        self.stream_scanner.set_stream_url(self.current_stream_url)
        # 对齐 C++ GetStreamLink：B站流必须带 Referer/Origin/User-Agent 头，否则 CDN 拒绝(403)
        if platform == LivePlatform.BiliBili:
            self.stream_scanner.set_headers({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "Chrome/126.0.0.0 Safari/537.36",
                "Referer": "https://live.bilibili.com/",
                "Origin": "https://live.bilibili.com",
            })
        self.stream_scanner.qrcode_game_detected.connect(self.on_qrcode_detected)
        self.stream_scanner.scan_finished.connect(self.on_scan_finished)
        self.stream_scanner.scan_error.connect(self.on_scan_error)
        
        self.stream_scanner.start()
        self.is_stream_scanning = True
        
        self._set_scan_button_state(self.btn_stream_scan, True)

        # 若勾选了「启动时自动监视屏幕」，在监视直播间的同时联动启动屏幕监视
        if self.action_auto_start.isChecked() and not self.is_screen_scanning:
            self.start_screen_scan()
            self._screen_auto_started = True
            self._set_hint(f"正在监视直播间 {room_id} + 屏幕...")
        else:
            self._set_hint(f"正在监视直播间 {room_id}...")
    
    def stop_stream_scan(self):
        """停止直播流扫描"""
        # 若屏幕监视是由联动自动启动的，则一并停止
        if self._screen_auto_started and self.is_screen_scanning:
            self.stop_screen_scan()
            self._screen_auto_started = False

        if self.stream_scanner:
            self.stream_scanner.stop()
            try:
                self.stream_scanner.quit()
                if not self.stream_scanner.wait(2000):  # 等待最多2秒
                    scanner_log("直播扫描线程未能及时停止", LogLevel.WARN)
            except Exception as e:
                main_log(f"停止直播扫描时出错: {e}", LogLevel.WARN)
            self.stream_scanner = None

        self.is_stream_scanning = False
        self._set_scan_button_state(self.btn_stream_scan, False)
        self._set_hint("直播监视已停止")
        QTimer.singleShot(1000, self._set_hint_empty)
        main_log("直播扫描已停止")
        always_log("已停止直播间监视", tag="scanner")
    
    def toggle_stream_scan(self):
        """切换直播流扫描状态"""
        if self.is_stream_scanning:
            self.stop_stream_scan()
        else:
            self.start_stream_scan()
    
    # ========== 菜单操作 ==========

    def refresh_room_status_async(self):
        """后台批量刷新直播间开播状态（最多 20 个），完成后更新下拉状态灯"""
        if self._room_status_thread and self._room_status_thread.isRunning():
            return
        targets: List[Tuple[int, str]] = []
        for p in (0, 1):
            for rid in self.config.config.get_room_history(p):
                targets.append((p, rid))
        if not targets:
            return
        self._room_status_thread = QThread(self)
        self._room_status_worker = StatusCheckWorker(targets[:20])
        self._room_status_worker.moveToThread(self._room_status_thread)
        self._room_status_thread.started.connect(self._room_status_worker.run)
        self._room_status_worker.finished.connect(self._on_room_status_finished)
        self._room_status_worker.finished.connect(self._room_status_thread.quit)
        self._room_status_thread.finished.connect(self._room_status_thread.deleteLater)
        self._room_status_thread.start()

    def _on_room_status_finished(self, results: dict, avatars: dict):
        for key, detail in results.items():
            self.config.update_room_detail_by_key(key, detail)
            avatar_url = detail.get("avatar", "")
            avatar_bytes = avatars.get(key, b"")
            if avatar_url and avatar_bytes:
                pix = QPixmap()
                if pix.loadFromData(avatar_bytes):
                    self._room_avatar_cache[avatar_url] = pix
        self._reload_room_history(self.platform_combo.currentIndex(), keep_current=True)
        self._update_room_info_label()
        self._update_avatar()

    def show_add_account_dialog(self):
        """显示添加账号对话框"""
        dialog = LoginWindow(self)
        dialog.login_success.connect(self.on_login_success)
        # 连接二维码信号
        dialog.qr_fetched.connect(dialog._on_qr_fetched)
        dialog.qr_fetch_error.connect(dialog._on_qr_fetch_error)
        dialog.exec()
    
    def on_login_success(self, name: str, token: str, uid: str, mid: str, server_type: str):
        """登录成功处理"""
        # 判断服务器类型
        if "B服" in server_type or "BiliBili" in server_type:
            server = ServerType.BiliBili
            # B站登录的是崩坏3
            game = GameType.Honkai3
        else:
            server = ServerType.Official
            game = GameType.Genshin

        # B站登录时 name 可能就是 uid，需要使用传入的 name
        account_name = name if name and name != uid else f"用户{uid}"

        self.account_manager.add_account(
            uid=uid,
            name=account_name,
            token=token,
            server_type=server,
            game_type=game,
            mid=mid
        )
        self.load_accounts()
        main_log(f"账号已添加: name={account_name}, uid={uid}, server={server.name}, game={game.name}, mid={mid}")
        gui_log(f"账号 {account_name}({uid}) 添加成功")
    
    def delete_selected_account(self):
        """删除选中的账号"""
        current_row = self.account_table.currentRow()
        if current_row < 0:
            gui_log("请先选择要删除的账号", LogLevel.WARN)
            QMessageBox.warning(self, "提示", "请先选择要删除的账号")
            return

        reply = QMessageBox.question(
            self, "确认删除", "确定要删除这个账号吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )

        if reply == QMessageBox.StandardButton.Yes:
            uid = self.account_table.item(current_row, 1).text()
            server_type = self.get_server_type_from_table(current_row)

            main_log(f"删除账号: uid={uid}, server_type={server_type}")
            self.account_manager.remove_account(uid, server_type)
            self.load_accounts()
            gui_log(f"账号已删除: uid={uid}")

    def set_default_account(self):
        """设置为默认账号（菜单调用）"""
        current_row = self.account_table.currentRow()
        if current_row < 0:
            gui_log("请先选择一个账号", LogLevel.WARN)
            QMessageBox.warning(self, "提示", "请先选择一个账号")
            return
        
        self.select_account_by_row(current_row)
        self.set_as_default()

    def eventFilter(self, obj, event):
        """事件过滤器：表格悬浮高亮 + 输入框内圆形按钮重新定位"""
        if hasattr(self, "_room_line_edit") and obj is self._room_line_edit:
            if event.type() == QEvent.Type.Resize:
                self._layout_inline_buttons()
            return False
        if obj == self.account_table.viewport():
            if event.type() == QEvent.Type.MouseMove:
                index = self.account_table.indexAt(event.pos())
                if index.isValid():
                    self._update_hover_row(index.row())
                else:
                    self._update_hover_row(-1)
                return True
            elif event.type() == QEvent.Type.Leave:
                self._update_hover_row(-1)  # 鼠标离开时清除高亮
                return True
        return super().eventFilter(obj, event)
    
    def resizeEvent(self, event):
        """窗口尺寸变化时重新省略长文本，窄窗口下不挤压其它控件"""
        super().resizeEvent(event)
        if hasattr(self, "streamer_name_label"):
            self._update_room_info_label()
        if hasattr(self, "scan_status_label"):
            self._set_label_text(self.scan_status_label, self.scan_status_label.toolTip(), 170)

    def open_config_file(self):
        """打开配置文件（内置编辑器）"""
        config_dir = get_base_dir() / "Config"
        if not config_dir.exists():
            gui_log("Config 目录不存在", LogLevel.WARN)
            QMessageBox.information(self, "提示", "Config 目录不存在")
            return

        json_files = list(config_dir.glob("*.json"))
        if not json_files:
            gui_log("Config 目录下没有配置文件", LogLevel.WARN)
            QMessageBox.information(self, "提示", "Config 目录下没有配置文件")
            return

        editor = ConfigEditor(get_base_dir(), self)
        editor.file_saved.connect(self._on_config_file_saved)
        editor.exec()

    def _on_config_file_saved(self, filepath: str):
        """配置文件编辑器保存后，重新加载并刷新界面"""
        if "userinfo" in filepath:
            self.config.reload()
            self.load_accounts()
            gui_log(f"配置文件已更新，账号列表已刷新")
        elif "config" in filepath:
            self.config.reload()

    def show_cookie_refresh_dialog(self):
        """打开 Cookie 刷新弹窗"""
        dialog = CookieRefreshDialog(self)
        self._cookie_refresh_dialog = dialog
        try:
            dialog.exec()
        finally:
            self._cookie_refresh_dialog = None

    def show_platform_accounts(self):
        """查看抖音/B站自己的头像、用户ID与编号"""
        platform_log("打开「我的平台账号」，开始获取抖音/B站账号信息")
        from ui.profile_dialog import ProfileDialog
        dialog = ProfileDialog(self)
        dialog.logout_requested.connect(self._on_platform_logout)
        dialog.exec()

    def _on_platform_logout(self, platform: int):
        """平台账号弹窗注销 Cookie：关掉残留的抖音登录 WebView（对齐 Rust cancel_douyin_qr）。"""
        if platform != 0:
            return
        dialog = getattr(self, "_cookie_refresh_dialog", None)
        if dialog is None:
            return  # 正常模态流程下刷新弹窗已关闭，WebView 也已随之销毁
        dialog._qr_generation += 1
        dialog._douyin_closing = True
        dialog._stop_douyin_web_login()
        dialog._destroy_douyin_web_view()
        gui_log("已关闭残留的抖音登录窗口，WebView Cookie 随 off-the-record profile 一起清除")

    def _show_info_dialog(self, title: str, body: QWidget, width: int = 520, height: int = 380):
        """统一风格的信息弹窗：自绘标题栏，不用 Windows 系统画的标题条"""
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(width, height)
        dialog.setSizeGripEnabled(False)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 12, 16, 16)
        layout.setSpacing(10)
        layout.addWidget(body, 1)

        btn = QPushButton("确定")
        btn.setObjectName("scanButton")
        btn.setFixedWidth(100)
        btn.clicked.connect(dialog.accept)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(btn)
        layout.addLayout(row)

        dialog.exec()

    def show_about(self):
        """显示关于"""
        app = QApplication.instance()
        label = QLabel(
            f"<h3>{app.applicationName()}</h3>"
            f"<p>版本: {app.applicationVersion()}</p>"
            f"<p>基于PyQt6+OpenCV实现</p>"
            f"<p>支持: 原神、星穹铁道、绝区零、崩坏3</p>"
            f"<p>本项目为免费开源项目，用于学习和研究，禁止商业化用途。</p>"
            f"<p>项目主页: <a href='{self.GITHUB_URL}'>{self.GITHUB_URL}</a></p>"
        )
        label.setWordWrap(True)
        label.setOpenExternalLinks(True)
        self._show_info_dialog("关于", label, 480, 320)

    def show_changelog(self):
        """显示更新日志"""
        app = QApplication.instance()
        ver_label = QLabel(f"<b>{app.applicationName()} v{app.applicationVersion()}</b>")
        changelog = QTextEdit()
        changelog.setReadOnly(True)
        changelog.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        changelog.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        changelog.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        changelog.setHtml(self.CHANGELOG_HTML)

        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(8)
        bl.addWidget(ver_label)
        bl.addWidget(changelog, 1)
        self._show_info_dialog("更新日志", body, 500, 420)
    
    def open_github_issues(self):
        """打开GitHub Issues"""
        import webbrowser
        webbrowser.open(self.GITHUB_ISSUES_URL)
    
    def open_homepage(self):
        """打开项目主页"""
        import webbrowser
        webbrowser.open(self.GITHUB_URL)
    
    def closeEvent(self, event):
        """窗口关闭事件"""
        main_log("正在关闭，清理所有资源...")

        # 停止登录轮询线程
        main_log("停止登录轮询...")
        self._stop_polling()

        # 停止所有扫描
        if self.is_screen_scanning:
            main_log("停止屏幕扫描...")
            self.stop_screen_scan()

        if self.is_stream_scanning:
            main_log("停止直播扫描...")
            self.stop_stream_scan()

        # 确保扫描线程完全停止
        if self.screen_scanner:
            self.screen_scanner.quit()
            self.screen_scanner.wait(1000)
            self.screen_scanner = None

        if self.stream_scanner:
            self.stream_scanner.quit()
            self.stream_scanner.wait(1000)
            self.stream_scanner = None

        # 停止直播间详情查询线程（可能有多个在途）
        for worker in list(self._room_info_workers):
            if hasattr(worker, "stop"):
                worker.stop()
        for thread in list(self._room_info_threads):
            self._stop_room_thread(thread)

        # 停止批量状态刷新线程
        if self._room_status_thread is not None:
            worker = getattr(self, "_room_status_worker", None)
            if worker is not None and hasattr(worker, "stop"):
                worker.stop()
            self._stop_room_thread(self._room_status_thread)
            self._room_status_thread = None
            self._room_status_worker = None

        main_log("所有资源已清理")
        event.accept()

    @staticmethod
    def _stop_room_thread(thread: QThread):
        """让后台查询线程退出：quit + 限时 wait。

        网络请求无法中断，wait 超时说明仍阻塞在请求里。此时必须把线程从窗口
        parent 上摘下来并交给模块列表保活——否则窗口析构时会销毁运行中的
        QThread，Qt 直接报 'Destroyed while thread is still running' 并 abort。
        """
        if thread is None:
            return
        try:
            thread.quit()
        except RuntimeError:
            return
        if not thread.wait(3000):
            try:
                thread.setParent(None)
            except RuntimeError:
                pass
            if thread not in _ORPHAN_THREADS:
                _ORPHAN_THREADS.append(thread)
            # 跑完后从保活列表移除，避免长期运行缓慢增长
            thread.finished.connect(
                lambda t=thread: _ORPHAN_THREADS.remove(t) if t in _ORPHAN_THREADS else None
            )
            main_log(f"后台线程 {thread} 未及时退出，已从窗口分离并保活")

    def restart_app(self):
        """重启程序（热更新）"""
        main_log("准备热更新...")
        restart_program()
        self.should_restart = True
        self.close()


if __name__ == "__main__":
    from main import main as _main
    _main()
