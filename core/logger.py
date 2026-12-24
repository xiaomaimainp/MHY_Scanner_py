"""
日志模块
统一管理项目的日志输出，支持控制台 / 文件 / 两者同时输出

日志按启动会话切分：每份 mhy_scanner_<session_id>.log，并用硬链接维护
固定入口 mhy_scanner.log（对齐 Rust logger.rs）。最多保留最近 10 份会话日志。

关键事件（启动/扫码分支/登录成败/窗口关闭）用 log_always 写入，绕开等级过滤，
保证"崩溃现象"在日志里可追溯；所有输出在出口统一脱敏。
"""
import sys
import os
import re
import datetime
from pathlib import Path

# 最大日志文件大小（字节）
MAX_LOG_SIZE = 100 * 1024  # 100KB
# 最多保留的按会话日志文件数（对齐 Rust MAX_SESSIONS=10）
MAX_SESSIONS = 10

# 本次启动的会话标识（时间戳），进程内固定
_SESSION_ID = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")


def session_id() -> str:
    """本次启动的会话标识（如 2026-12-09_193000）。对齐 Rust logger::session_id。"""
    return _SESSION_ID


def _get_log_dir() -> Path:
    """获取日志目录
    - 开发环境: 项目根目录下的 log/
    - 打包后: exe 所在目录下的 log/
    """
    if getattr(sys, "frozen", False):
        # PyInstaller 打包后，日志放在 exe 同级目录
        return Path(sys.executable).parent / "log"
    else:
        return Path(__file__).parent.parent / "log"


# ---- 日志脱敏：账号/凭证信息不得明文进入日志 ----
# 说明：日志里曾明文打印整个请求头（Cookie: stoken=v2_xxx;mid=yyy），
# 一旦分享日志即等于交出账号凭证。下面在 Logger._log 出口统一打码，
# 保证任何调用点（现在或将来）都漏不出明文。

# Cookie / 查询串中的凭证键
_SENSITIVE_KEYS = (
    "stoken_v2", "stoken", "ltoken_v2", "ltoken",
    "cookie_token_v2", "cookie_token", "login_ticket",
    "mid", "account_id", "ltuid",
    "sessionid", "sessionid_ss", "passport_csrf_token",
    "SESSDATA", "bili_jct", "DedeUserID", "sid_guard", "sid_tt",
)
_COOKIE_RE = re.compile(
    r"((?:%s)\s*=\s*)([^;\s\"',}\]]+)" % "|".join(_SENSITIVE_KEYS), re.IGNORECASE)
# JSON / dict repr 里的凭证值："token": "xxx"、'game_token': 'xxx'
_JSON_TOKEN_RE = re.compile(
    r"""(["'][^"']*?(?:token|session_id|captcha_output|pass_token)["']\s*:\s*["'])([^"']+)(["'])""",
    re.IGNORECASE)
# 短信登录下发的短期 token（v2_ 前缀长串）
_V2_TOKEN_RE = re.compile(r"\bv2_[A-Za-z0-9._+/=-]{6,}")
# 扫码 ticket / qr ticket：只留前 8 位，避免完整凭证进日志（对齐 Rust qr_summary）
_TICKET_RE = re.compile(r"(ticket\s*[=:]\s*|Ticket前8位=|['\"]ticket['\"]\s*:\s*['\"]|['\"]?tk\s*[=:]\s*['\"]?)([A-Za-z0-9._-]{8,})", re.IGNORECASE)
# 手机号 / 邮箱
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def mask_sensitive(msg) -> str:
    """对日志文本脱敏：凭证、token、mid、手机号、邮箱一律打码。

    由 Logger._log 在出口处统一调用，控制台与日志文件同时生效。
    脱敏自身绝不能抛异常影响日志输出，故整体兜 try。
    """
    if not msg:
        return msg
    try:
        text = str(msg)
        text = _COOKIE_RE.sub(lambda m: m.group(1) + "***", text)
        text = _JSON_TOKEN_RE.sub(lambda m: m.group(1) + "***" + m.group(3), text)
        text = _V2_TOKEN_RE.sub("v2_***", text)
        # ticket 只保留前 8 位；调用方已截短的（Ticket前8位=xxxx）原样保留
        text = _TICKET_RE.sub(
            lambda m: (m.group(1) + m.group(2)[:8] + "***")
            if not m.group(1).startswith("Ticket前8位")
            else m.group(0),
            text,
        )
        text = _PHONE_RE.sub(lambda m: m.group(1)[:3] + "****" + m.group(1)[7:], text)
        text = _EMAIL_RE.sub("***@***", text)
        return text
    except Exception:
        return msg


class OutputMode:
    """日志输出模式"""
    CONSOLE = "console"
    FILE = "file"


class LogLevel:
    """日志等级（数值越大越严重）"""
    DEBUG = 0
    INFO = 1
    WARN = 2
    ERROR = 3

    _VALUES = {0, 1, 2, 3}

    # 等级值 → 字符串名称（供 _log 内部使用）
    _NAME_MAP = {0: "DEBUG", 1: "INFO", 2: "WARN", 3: "ERROR"}

    @classmethod
    def is_valid(cls, value: int) -> bool:
        return value in cls._VALUES

    @classmethod
    def to_name(cls, value: int) -> str:
        """将等级数值转为字符串名称，不合法时回退 INFO"""
        return cls._NAME_MAP.get(value, "INFO")


class Logger:
    """日志工具类（单例）"""

    _instance = None
    _enabled = True
    _log_file = None
    _file_initialized = False  # 标记文件是否已初始化
    _output_mode = OutputMode.FILE  # 默认仅输出到文件
    _log_level = LogLevel.INFO  # 默认输出 INFO 及以上等级的日志
    _dual_write = False  # 硬链接失败时退化为双写 latest

    # ---- 输出模式设置 ----

    @classmethod
    def set_output_mode(cls, mode: str):
        """
        设置日志输出模式
        :param mode: "console"（仅控制台）/ "file"（仅文件）
        """
        if mode in (OutputMode.CONSOLE, OutputMode.FILE):
            cls._output_mode = mode

    @classmethod
    def get_output_mode(cls) -> str:
        """获取当前输出模式"""
        return cls._output_mode

    @classmethod
    def set_log_level(cls, level: int):
        """
        设置日志等级
        :param level: LogLevel.DEBUG / INFO / WARN / ERROR
        """
        if LogLevel.is_valid(level):
            cls._log_level = level

    @classmethod
    def get_log_level(cls) -> int:
        """获取当前日志等级"""
        return cls._log_level

    # ---- 文件初始化 / 归档 / 清理 ----

    @classmethod
    def _init_file(cls):
        """按会话初始化日志文件：mhy_scanner_<session_id>.log + 硬链接 latest。

        对齐 Rust logger.rs::log_target：两个路径指向同一文件；硬链接失败时
        退化为双写（cls._dual_write），保证固定入口 mhy_scanner.log 也有内容。
        """
        try:
            log_dir = _get_log_dir()
            log_dir.mkdir(parents=True, exist_ok=True)
            path = log_dir / f"mhy_scanner_{_SESSION_ID}.log"
            path.touch(exist_ok=True)
            cls._log_file = str(path)

            latest = log_dir / "mhy_scanner.log"
            try:
                if latest.exists():
                    latest.unlink()
                os.link(path, latest)
                cls._dual_write = False
            except Exception:
                # 文件系统不支持硬链接：退化为双写
                cls._dual_write = True
            cls._cleanup_old_sessions()
        except Exception:
            cls._log_file = None
            cls._dual_write = True

    @classmethod
    def _rotate_file(cls):
        """会话文件不再重命名归档（文件名即会话 ID），仅做保留份数清理。"""
        # 兼容：单文件超过 MAX_LOG_SIZE 时仍只追加，不 rename，
        # 否则硬链接的 latest 会指向被改名的旧文件。
        return

    @classmethod
    def _cleanup_old_sessions(cls):
        """只保留最近 MAX_SESSIONS 份会话日志（按文件名时间戳排序）。"""
        try:
            log_dir = _get_log_dir()
            if not log_dir.exists():
                return
            pattern = re.compile(r"mhy_scanner_\d{4}-\d{2}-\d{2}_\d{6}\.log")
            files = sorted(
                f for f in log_dir.iterdir()
                if f.is_file() and pattern.match(f.name)
            )
            for old in files[:max(0, len(files) - MAX_SESSIONS)]:
                try:
                    old.unlink()
                except Exception:
                    pass
        except Exception:
            pass

    # ---- 启用 / 禁用 ----

    @classmethod
    def enable(cls):
        cls._enabled = True

    @classmethod
    def disable(cls):
        cls._enabled = False

    # ---- 核心输出 ----

    @classmethod
    def _log(cls, level: str, tag: str, msg: str, console_only: bool = False, always: bool = False):
        if not cls._enabled:
            return
        # 级别过滤：低于当前阈值的日志不输出；always=True 的关键事件绕过过滤
        # （对齐 Rust log_always!，保证"崩溃现象"在日志里可追溯）
        level_map = {"DEBUG": 0, "INFO": 1, "WARN": 2, "ERROR": 3}
        if not always and level_map.get(level, 1) < cls._log_level:
            return
        timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        tag_part = f"[{tag}]" if tag != level else ""
        # 出口脱敏：任何来源的日志都不含明文凭证/手机号/邮箱
        line = f"[{timestamp}][{level}]{tag_part} {mask_sensitive(msg)}"

        if console_only:
            # 仅控制台输出，不写入文件
            print(line, flush=True)
            return

        # 控制台输出
        if cls._output_mode == OutputMode.CONSOLE:
            print(line, flush=True)

        # 文件输出
        if cls._output_mode == OutputMode.FILE:
            cls._write_file(line)

    @classmethod
    def _write_file(cls, line: str):
        """写入会话日志文件（+ 硬链接 latest / 降级双写）。"""
        try:
            if not cls._file_initialized:
                cls._init_file()
                cls._file_initialized = True
            if cls._log_file:
                with open(cls._log_file, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                if cls._dual_write:
                    latest = _get_log_dir() / "mhy_scanner.log"
                    with open(latest, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
        except Exception:
            pass

    @classmethod
    def log_always(cls, tag: str, msg: str, level: str = "INFO"):
        """关键事件：不受日志等级过滤，始终写入。对齐 Rust logger::log_always。"""
        cls._log(level, tag, msg, always=True)

    @classmethod
    def debug(cls, tag: str, msg: str):
        cls._log("DEBUG", tag, msg)

    @classmethod
    def info(cls, tag: str, msg: str):
        cls._log("INFO", tag, msg)

    @classmethod
    def warn(cls, tag: str, msg: str):
        cls._log("WARN", tag, msg)

    @classmethod
    def error(cls, tag: str, msg: str):
        cls._log("ERROR", tag, msg)

    # ---- 预定义标签（支持 level 参数实现严格分层） ----

    @classmethod
    def screen_scanner(cls, msg: str, level: int = LogLevel.INFO):
        cls._log(LogLevel.to_name(level), "ScreenScanner", msg)

    @classmethod
    def qr_login(cls, msg: str, level: int = LogLevel.INFO):
        cls._log(LogLevel.to_name(level), "QRLogin", msg)

    @classmethod
    def api(cls, msg: str, level: int = LogLevel.INFO):
        cls._log(LogLevel.to_name(level), "API", msg)

    @classmethod
    def polling(cls, msg: str, level: int = LogLevel.INFO):
        cls._log(LogLevel.to_name(level), "Polling", msg)

    @classmethod
    def bilibili(cls, msg: str, level: int = LogLevel.INFO, console_only: bool = False):
        cls._log(LogLevel.to_name(level), "BiliBili", msg, console_only=console_only)

    @classmethod
    def main(cls, msg: str, level: int = LogLevel.INFO):
        cls._log(LogLevel.to_name(level), "Main", msg)

    @classmethod
    def gui(cls, msg: str, level: int = LogLevel.INFO):
        """GUI消息提示（与QMessageBox配合使用）"""
        cls._log(LogLevel.to_name(level), "GUI", msg)

    @classmethod
    def config(cls, msg: str, level: int = LogLevel.INFO):
        cls._log(LogLevel.to_name(level), "Config", msg)

    @classmethod
    def update(cls, msg: str, level: int = LogLevel.INFO):
        cls._log(LogLevel.to_name(level), "Update", msg)

    @classmethod
    def douyin(cls, msg: str, level: int = LogLevel.INFO, console_only: bool = False):
        cls._log(LogLevel.to_name(level), "DouyinLive", msg, console_only=console_only)

    @classmethod
    def bili_sdk(cls, msg: str, level: int = LogLevel.INFO):
        cls._log(LogLevel.to_name(level), "BSGameSDK", msg)

    @classmethod
    def geetest(cls, msg: str, level: int = LogLevel.INFO):
        cls._log(LogLevel.to_name(level), "Geetest", msg)

    @classmethod
    def cookie_refresh(cls, msg: str, level: int = LogLevel.INFO):
        """Cookie 刷新（二维码生成/收割、平台切换）"""
        cls._log(LogLevel.to_name(level), "CookieRefresh", msg)

    @classmethod
    def platform_account(cls, msg: str, level: int = LogLevel.INFO):
        """我的平台账号（头像/ID/编号获取与缓存）"""
        cls._log(LogLevel.to_name(level), "PlatformAccount", msg)

    @classmethod
    def config_editor(cls, msg: str, level: int = LogLevel.INFO):
        """配置编辑器（文件加载/保存）"""
        cls._log(LogLevel.to_name(level), "ConfigEditor", msg)


# ---- 常用快捷函数 ----

def scanner_log(msg: str, level: int = LogLevel.INFO):
    Logger.screen_scanner(msg, level)

def qr_log(msg: str, level: int = LogLevel.INFO):
    Logger.qr_login(msg, level)

def api_log(msg: str, level: int = LogLevel.INFO):
    Logger.api(msg, level)

def poll_log(msg: str, level: int = LogLevel.INFO):
    Logger.polling(msg, level)

def bili_log(msg: str, level: int = LogLevel.INFO, console_only: bool = False):
    Logger.bilibili(msg, level, console_only=console_only)

def main_log(msg: str, level: int = LogLevel.INFO):
    Logger.main(msg, level)

def gui_log(msg: str, level: int = LogLevel.INFO):
    Logger.gui(msg, level)

def config_log(msg: str, level: int = LogLevel.INFO):
    Logger.config(msg, level)

def update_log(msg: str, level: int = LogLevel.INFO):
    Logger.update(msg, level)

def douyin_log(msg: str, level: int = LogLevel.INFO, console_only: bool = False):
    Logger.douyin(msg, level, console_only=console_only)

def bsgsdk_log(msg: str, level: int = LogLevel.INFO):
    Logger.bili_sdk(msg, level)

def geetest_log(msg: str, level: int = LogLevel.INFO):
    Logger.geetest(msg, level)

def cookie_log(msg: str, level: int = LogLevel.INFO):
    Logger.cookie_refresh(msg, level)

def platform_log(msg: str, level: int = LogLevel.INFO):
    Logger.platform_account(msg, level)

def config_editor_log(msg: str, level: int = LogLevel.INFO):
    Logger.config_editor(msg, level)

def always_log(msg: str, tag: str = "App", level: str = "INFO"):
    """关键事件强制落盘（绕过等级过滤），用于崩溃/扫码分支可追溯。"""
    Logger.log_always(tag, msg, level)


def debug(msg: str):
    Logger.debug("DEBUG", msg)

def info(msg: str):
    Logger.info("INFO", msg)

def warn(msg: str):
    Logger.warn("WARN", msg)

def error(msg: str):
    Logger.error("ERROR", msg)
