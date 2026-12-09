"""
配置管理模块

兼容 C++ DSVVA/MHY_Scanner（原 Theresa-0328/MHY_Scanner）的 userinfo.json 格式，两种格式互通：
  - C++ 格式: account[n].{access_key, uid, name, type, note, mid}
  - Python 格式: accounts[n].{token, uid, name, server_type, game_type, notes, mid}

通过 MHY_USERINFO_PATH 环境变量可指向外部 C++ 项目的配置文件。
"""
import json
import os
import sys
import traceback
import tempfile
import threading
from pathlib import Path
from typing import Optional, List
from dataclasses import dataclass, asdict, field
from .logger import config_log, error

# 每个平台保留的直播间历史条数；超过下拉可见的 5 项后即可滚轮平滑浏览
ROOM_HISTORY_LIMIT = 10


def get_base_dir() -> Path:
    """获取程序基准目录（兼容打包后的路径）"""
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).parent
    return Path(__file__).parent.parent


def get_accounts_file_path() -> Path:
    """
    获取账号配置文件路径（userinfo.json，与 C++ 项目兼容）：
    1. 优先使用 MHY_USERINFO_PATH 环境变量
    2. 其次使用 ./Config/userinfo.json
    """
    env_path = os.environ.get("MHY_USERINFO_PATH", "")
    if env_path:
        p = Path(env_path)
        if p.is_absolute():
            return p
        return get_base_dir() / p
    return get_base_dir() / "Config" / "userinfo.json"


def get_settings_file_path() -> Path:
    """获取应用设置配置文件路径：./Config/config.json"""
    return get_base_dir() / "Config" / "config.json"


def get_cookie_file_path() -> Path:
    """获取 Cookie 配置文件路径：./Config/cookie.json"""
    return get_base_dir() / "Config" / "cookie.json"


# ---- 类型映射：C++ type 字符串 <-> (server_type, game_type) ----
# C++ type 字段只有两个值:
#   "官服"     -> server_type=1, game_type=4 (默认原神)
#   "崩坏3B服"  -> server_type=2, game_type=1 (崩坏3)
# Python 内部还支持 game_type 细分，以下双向映射：

_TYPE_MAP_TO_CPP = {
    (1, 1): "崩坏3B服",          # BiliBili, Honkai3
    (2, 1): "崩坏3B服",          # BiliBili, Honkai3 (同)
    (1, 4): "官服",              # Official, Genshin
    (1, 8): "官服",              # Official, HonkaiStarRail
    (1, 12): "官服",             # Official, ZenlessZoneZero
    (1, 1): "官服",              # Official, Honkai3
}

_TYPE_MAP_FROM_CPP = {
    "官服": (1, 4),              # 默认: 官服+原神
    "崩坏3B服": (2, 1),           # B服+崩坏3
}


@dataclass
class Account:
    """账号信息（内部统一格式）"""
    uid: str
    name: str
    token: str      # access_key / stoken
    mid: str = ""
    server_type: int = 1  # 1=官服, 2=BiliBili
    game_type: int = 4   # 4=原神, 1=崩坏3, 8=星穹铁道, 12=绝区零
    notes: str = ""
    last_login: str = ""
    last_room_id: str = ""

    # ---- C++ 格式互转 ----

    @staticmethod
    def from_cpp_dict(d: dict) -> "Account":
        """从 C++ 格式 dict 创建 Account"""
        cpp_type = d.get("type", "官服")
        server_type, game_type = _TYPE_MAP_FROM_CPP.get(cpp_type, (1, 4))
        return Account(
            uid=str(d.get("uid", "")),
            name=d.get("name", ""),
            token=d.get("access_key", ""),
            mid=d.get("mid", ""),
            server_type=server_type,
            game_type=game_type,
            notes=d.get("note", ""),
        )

    def to_cpp_dict(self) -> dict:
        """转换为 C++ 格式 dict"""
        cpp_type = _TYPE_MAP_TO_CPP.get(
            (self.server_type, self.game_type),
            "官服" if self.server_type == 1 else "崩坏3B服"
        )
        return {
            "access_key": self.token,
            "uid": self.uid,
            "name": self.name,
            "type": cpp_type,
            "note": self.notes,
            "mid": self.mid,
        }


@dataclass
class AppConfig:
    """应用配置"""
    auto_exit: bool = False
    auto_login: bool = True
    auto_start: bool = False
    last_platform: int = 0  # 0=抖音, 1=BiliBili
    last_room_id_douyin: str = ""
    last_room_id_bilibili: str = ""
    room_history_douyin: List[str] = field(default_factory=list)
    room_history_bilibili: List[str] = field(default_factory=list)
    room_details: dict = field(default_factory=dict)  # key="bili:123"/"douyin:xxx" → {is_live,title,uname,avatar}
    douyin_cookie: str = ""         # 抖音直播 Cookie 字符串（空=使用内置默认/自动刷新；扫码登录后含sessionid等）
    bilibili_cookie: str = ""      # B站直播 Cookie 字符串（空=使用自动刷新；扫码登录后含SESSDATA等登录态）
    platform_profiles: dict = field(default_factory=dict)  # 自己的平台账号信息：douyin/bilibili → {name,id,number,avatar}
    default_account_uid: str = ""
    default_account_server_type: int = 1
    log_output_mode: str = "console" if not getattr(sys, 'frozen', False) else "file"  # "console" / "file"
    log_level: int = 0 if not getattr(sys, 'frozen', False) else 2  # 0=DEBUG, 1=INFO, 2=WARN, 3=ERROR
    editor_font: dict = field(default_factory=lambda: {
        "english_family": "Consolas",
        "chinese_family": "Microsoft YaHei",
        "size": 11,
        "bold": False,
        "italic": False,
    })
    accounts: List[Account] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> 'AppConfig':
        """从 dict 加载（自动识别 C++ / Python 格式）"""
        accounts = []
        is_cpp_format = False

        # 1. 检测格式：C++ 用 "account"（单数），Python 用 "accounts"（复数）
        if "account" in data:
            raw_accounts = data["account"]
            is_cpp_format = True
        else:
            raw_accounts = data.get("accounts", data.get("account", []))

        # 2. 解析账号
        for acc in raw_accounts:
            if isinstance(acc, Account):
                accounts.append(acc)
            elif isinstance(acc, dict):
                if is_cpp_format or "access_key" in acc:
                    # C++ 格式
                    accounts.append(Account.from_cpp_dict(acc))
                else:
                    # Python 格式
                    try:
                        accounts.append(Account(**acc))
                    except Exception:
                        accounts.append(Account.from_cpp_dict(acc))

        # 3. 解析默认账号
        default_uid = data.get("default_account_uid", "")
        default_server = data.get("default_account_server_type", 1)

        # C++ 格式的 last_account 是 1-based 索引
        if not default_uid and "last_account" in data:
            idx = int(data["last_account"])
            if isinstance(idx, int) and 1 <= idx <= len(accounts):
                acc = accounts[idx - 1]
                default_uid = acc.uid
                default_server = acc.server_type

        # 兼容旧版 room_id 迁移
        last_room_douyin = data.get("last_room_id_douyin", data.get("last_room_id", ""))
        last_room_bili = data.get("last_room_id_bilibili", "")

        # 编辑器字体
        default_font = {
            "english_family": "Consolas",
            "chinese_family": "Microsoft YaHei",
            "size": 11,
            "bold": False,
            "italic": False,
        }
        editor_font = data.get("editor_font", default_font)
        if not isinstance(editor_font, dict):
            editor_font = default_font

        return cls(
            auto_exit=data.get("auto_exit", False),
            auto_login=data.get("auto_login", True),
            auto_start=data.get("auto_start", False),
            last_platform=data.get("last_platform", 0),
            last_room_id_douyin=last_room_douyin,
            last_room_id_bilibili=last_room_bili,
            room_history_douyin=list(data.get("room_history_douyin", []))[:ROOM_HISTORY_LIMIT],
            room_history_bilibili=list(data.get("room_history_bilibili", []))[:ROOM_HISTORY_LIMIT],
            room_details=dict(data.get("room_details", {})),
            douyin_cookie=(data.get("douyin_cookie", "")
                           or data.get("douyin_user_cookie", "")),  # 兼容旧版 douyin_user_cookie
            bilibili_cookie=(data.get("bilibili_cookie", "")
                             or data.get("bilibili_user_cookie", "")),  # 兼容旧版 bilibili_user_cookie
            platform_profiles=dict(data.get("platform_profiles", {})),
            default_account_uid=default_uid,
            default_account_server_type=default_server,
            log_output_mode=data.get("log_output_mode", "console" if not getattr(sys, 'frozen', False) else "file"),
            log_level=data.get("log_level", 0 if not getattr(sys, 'frozen', False) else 2),
            editor_font=editor_font,
            accounts=accounts,
        )

    def to_accounts_dict(self) -> dict:
        """
        导出账号数据，写入 userinfo.json（C++ 兼容格式）。
        仅包含账号列表和默认账号索引，不含应用设置。
        """
        result = {
            "last_account": 0,
            "num": len(self.accounts),
            "account": [acc.to_cpp_dict() for acc in self.accounts],
            "default_account_uid": self.default_account_uid,
            "default_account_server_type": self.default_account_server_type,
        }

        # 解析 last_account（1-based 索引）
        if self.default_account_uid:
            for i, acc in enumerate(self.accounts):
                if (acc.uid == self.default_account_uid and
                        acc.server_type == self.default_account_server_type):
                    result["last_account"] = i + 1
                    break

        return result

    def to_settings_dict(self) -> dict:
        """
        导出应用设置，写入 config.json。
        不含账号列表和 Cookie（Cookie 独立存储在 cookie.json）。
        """
        return {
            "auto_exit": self.auto_exit,
            "auto_login": self.auto_login,
            "auto_start": self.auto_start,
            "last_platform": self.last_platform,
            "last_room_id_douyin": self.last_room_id_douyin,
            "last_room_id_bilibili": self.last_room_id_bilibili,
            "room_history_douyin": self.room_history_douyin[:ROOM_HISTORY_LIMIT],
            "room_history_bilibili": self.room_history_bilibili[:ROOM_HISTORY_LIMIT],
            "room_details": self.room_details,
            "platform_profiles": self.platform_profiles,
            "log_output_mode": self.log_output_mode,
            "log_level": self.log_level,
            "editor_font": self.editor_font,
        }

    def get_last_room_id(self, platform: int) -> str:
        """获取指定平台的最后直播间ID"""
        return self.last_room_id_douyin if platform == 0 else self.last_room_id_bilibili

    def set_last_room_id(self, platform: int, room_id: str):
        """设置指定平台的最后直播间ID"""
        if platform == 0:
            self.last_room_id_douyin = room_id
        else:
            self.last_room_id_bilibili = room_id

    def get_room_history(self, platform: int) -> List[str]:
        """获取指定平台的直播间历史（最多 5 条）"""
        return self.room_history_douyin if platform == 0 else self.room_history_bilibili

    def add_room_history(self, platform: int, room_id: str):
        """头插去重保存历史，最多 ROOM_HISTORY_LIMIT 条"""
        room_id = (room_id or "").strip()
        if not room_id:
            return
        history = self.room_history_douyin if platform == 0 else self.room_history_bilibili
        history[:] = [item for item in history if item != room_id][:ROOM_HISTORY_LIMIT - 1]
        history.insert(0, room_id)


class ConfigManager:
    """配置管理器（单例）"""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        self._accounts_file = get_accounts_file_path()
        self._settings_file = get_settings_file_path()
        self._cookie_file = get_cookie_file_path()
        self._save_lock = threading.RLock()  # 保护配置文件写入，避免并发写损坏
        self._config: AppConfig = self._load_config()
        config_log(f"账号配置文件: {self._accounts_file}")
        config_log(f"设置配置文件: {self._settings_file}")
        config_log(f"Cookie 配置文件: {self._cookie_file}")
        self._backfill_history_from_details()

        # 首次运行时自动创建 Config 目录和 config.json（默认值）
        if not self._settings_file.exists():
            self.save_settings()
            config_log(f"已自动创建默认设置文件: {self._settings_file}")

    def _backfill_history_from_details(self):
        """room_history 为空时，从 room_details 补回曾查询成功的房间（一次性迁移）。

        只在历史为空时回填；一旦用户有了自己的历史就不再重排，
        避免每次启动都按 checked_at 打乱手动顺序。
        """
        changed = False
        for platform, prefix in ((0, "douyin:"), (1, "bili:")):
            history = (self._config.room_history_douyin if platform == 0
                       else self._config.room_history_bilibili)
            if history:  # 用户已有历史，不碰
                continue
            found = []
            for key, detail in self._config.room_details.items():
                if not key.startswith(prefix) or not isinstance(detail, dict):
                    continue
                room_id = key[len(prefix):]
                # 只认真实房间号 + 查询成功的；日志脏 key / 失败查询不进历史
                if not room_id.isdigit() or not detail.get("ok"):
                    continue
                found.append((str(detail.get("checked_at", "")), room_id))
            found.sort(reverse=True)  # 最近查询的排前面
            ids = [rid for _, rid in found][:ROOM_HISTORY_LIMIT]
            if ids:
                history[:] = ids
                changed = True
        if changed:
            self.save_settings()
            config_log("已从房间详情缓存补回历史记录")

    def _load_config(self) -> AppConfig:
        """加载配置：settings 从 config.json 读取（兼容旧版从 userinfo.json 回退），
        accounts 始终从 userinfo.json 读取。"""
        settings_data: dict = {}
        accounts_data: dict = {}

        # 1. 加载应用设置（优先 config.json）
        if self._settings_file.exists():
            try:
                with open(self._settings_file, 'r', encoding='utf-8') as f:
                    settings_data = json.load(f)
            except Exception as e:
                error(f"加载设置文件失败: {e}\n{traceback.format_exc()}")

        # 2. 加载账号数据（始终从 userinfo.json）
        if self._accounts_file.exists():
            try:
                with open(self._accounts_file, 'r', encoding='utf-8') as f:
                    accounts_data = json.load(f)
            except Exception as e:
                error(f"加载账号文件失败: {e}\n{traceback.format_exc()}")

        # 3. 合并：settings 数据优先；若 config.json 不存在，从旧版 userinfo.json 回退 settings
        merged = dict(accounts_data)
        if settings_data:
            merged.update(settings_data)
        # 旧版兼容：如果 config.json 为空且 userinfo.json 含 settings 字段，自动迁移
        elif not self._settings_file.exists() and accounts_data:
            # 旧版 userinfo.json 可能包含 auto_exit / log_output_mode 等字段，自动作为 settings 使用
            pass  # merged 已包含 accounts_data 全部字段

        config = AppConfig.from_dict(merged)

        # 4. 从 cookie.json 加载 Cookie（独立文件）
        self._load_cookie(config)
        # 旧版兼容：cookie.json 不存在时，从 config.json 顺带加载（首次迁移）
        if not self._cookie_file.exists():
            douyin_from_settings = settings_data.get("douyin_cookie", "")
            bili_from_settings = settings_data.get("bilibili_cookie", "")
            if douyin_from_settings or bili_from_settings:
                config.douyin_cookie = douyin_from_settings
                config.bilibili_cookie = bili_from_settings

        return config

    def _load_cookie(self, config: AppConfig = None):
        """从 cookie.json 读取 Cookie 并写入 AppConfig"""
        if config is None:
            config = self._config
        if self._cookie_file.exists():
            try:
                with open(self._cookie_file, 'r', encoding='utf-8') as f:
                    cookie_data = json.load(f)
                config.douyin_cookie = (cookie_data.get("douyin_cookie", "")
                                         or cookie_data.get("douyin_user_cookie", ""))  # 兼容旧版
                config.bilibili_cookie = (cookie_data.get("bilibili_cookie", "")
                                          or cookie_data.get("bilibili_user_cookie", ""))  # 兼容旧版
            except Exception as e:
                error(f"加载 Cookie 文件失败: {e}\n{traceback.format_exc()}")

    def _atomic_write_json(self, path: Path, data: dict):
        """原子写入 JSON：先写临时文件再 os.replace，避免写到一半崩溃损坏配置（与 C++ QSaveFile 对齐）"""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=4)
            os.replace(tmp_path, str(path))
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _save_cookie(self):
        """将 Cookie 保存到 cookie.json（调用方应持有 _save_lock）"""
        try:
            with self._save_lock:
                self._atomic_write_json(self._cookie_file, {
                    "douyin_cookie": self._config.douyin_cookie,
                    "bilibili_cookie": self._config.bilibili_cookie,
                })
        except Exception as e:
            error(f"保存 Cookie 文件失败: {e}\n{traceback.format_exc()}")

    def reload(self):
        """重新从文件加载配置（用于文件被外部修改后刷新）"""
        self._config = self._load_config()
        config_log(f"配置已重新加载: accounts={len(self._config.accounts)}")

    def save_config(self):
        """保存全部配置：账号写入 userinfo.json，设置写入 config.json，Cookie 写入 cookie.json"""
        try:
            with self._save_lock:
                self._atomic_write_json(self._accounts_file, self._config.to_accounts_dict())
                self._atomic_write_json(self._settings_file, self._config.to_settings_dict())
                self._atomic_write_json(self._cookie_file, {
                    "douyin_cookie": self._config.douyin_cookie,
                    "bilibili_cookie": self._config.bilibili_cookie,
                })
        except Exception as e:
            error(f"保存配置失败: {e}\n{traceback.format_exc()}")

    def save_accounts(self):
        """仅保存账号数据到 userinfo.json（不触发 settings 写入）"""
        try:
            with self._save_lock:
                self._atomic_write_json(self._accounts_file, self._config.to_accounts_dict())
        except Exception as e:
            error(f"保存账号文件失败: {e}\n{traceback.format_exc()}")

    def save_settings(self):
        """仅保存应用设置到 config.json（不触发 accounts 写入）"""
        try:
            with self._save_lock:
                self._atomic_write_json(self._settings_file, self._config.to_settings_dict())
        except Exception as e:
            error(f"保存设置文件失败: {e}\n{traceback.format_exc()}")

    @property
    def config(self) -> AppConfig:
        return self._config

    # ---- 便捷更新方法 ----

    def update_douyin_cookie(self, value: str):
        self._config.douyin_cookie = value
        self._save_cookie()

    def update_bilibili_cookie(self, value: str):
        self._config.bilibili_cookie = value
        self._save_cookie()

    def clear_platform_cookie(self, platform: int):
        """注销单个平台的 Cookie：删 cookie.json 的 key + 清内存配置副本。

        对齐 Rust commands::logout_account 的第 1、2 步。WebView 侧不在这里清：
        抖音登录用的是 off-the-record profile，关掉登录窗口就天然干净。
        """
        key = "douyin_cookie" if platform == 0 else "bilibili_cookie"
        legacy_key = "douyin_user_cookie" if platform == 0 else "bilibili_user_cookie"
        with self._save_lock:
            data = {}
            if self._cookie_file.exists():
                try:
                    with open(self._cookie_file, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except Exception as e:
                    error(f"读取 Cookie 文件失败（注销继续）: {e}")
                    data = {}
            if isinstance(data, dict):
                data.pop(key, None)
                data.pop(legacy_key, None)  # 兼容旧版 key
                self._atomic_write_json(self._cookie_file, data)
            if platform == 0:
                self._config.douyin_cookie = ""
            else:
                self._config.bilibili_cookie = ""

    @staticmethod
    def _profile_key(platform: int) -> str:
        return "douyin" if platform == 0 else "bilibili"

    def get_platform_profile(self, platform: int) -> dict:
        return self._config.platform_profiles.get(self._profile_key(platform), {})

    def update_platform_profile(self, platform: int, profile: dict):
        key = self._profile_key(platform)
        existing = self._config.platform_profiles.get(key, {})
        existing.update(profile)
        self._config.platform_profiles[key] = existing
        self.save_settings()

    def clear_platform_profile(self, platform: int):
        """删掉该平台账号信息缓存（对齐 Rust ProfileDialog 的 delete cached[key]）。

        登录态失效 / 注销后必须清，否则「我的平台账号」会一直显示上一个账号。
        """
        key = self._profile_key(platform)
        if key in self._config.platform_profiles:
            del self._config.platform_profiles[key]
            self.save_settings()

    def update_auto_exit(self, value: bool):
        self._config.auto_exit = value
        self.save_settings()

    def update_auto_login(self, value: bool):
        self._config.auto_login = value
        self.save_settings()

    def update_auto_start(self, value: bool):
        self._config.auto_start = value
        self.save_settings()

    def update_last_platform(self, value: int):
        self._config.last_platform = value
        self.save_settings()

    def update_last_room_id(self, value: str):
        self._config.set_last_room_id(self._config.last_platform, value)
        self.save_settings()

    def update_room_history(self, platform: int, room_id: str):
        self._config.add_room_history(platform, room_id)
        self.save_settings()

    @staticmethod
    def room_key(platform: int, room_id: str) -> str:
        return ("douyin" if platform == 0 else "bili") + ":" + room_id

    def get_room_detail(self, platform: int, room_id: str) -> dict:
        return self._config.room_details.get(self.room_key(platform, room_id), {})

    def update_room_detail(self, platform: int, room_id: str, detail: dict):
        key = self.room_key(platform, room_id)
        self.update_room_detail_by_key(key, detail)

    def update_room_detail_by_key(self, key: str, detail: dict):
        existing = self._config.room_details.get(key, {})
        existing.update(detail)
        self._config.room_details[key] = existing
        self.save_settings()

    def remove_room(self, platform: int, room_id: str):
        # 同一房间号可能因早期平台选错同时存在于两个平台的历史里，
        # 删除时按 room_id 从两边都清掉，避免「删了又冒出来」。
        for p in (0, 1):
            history = self._config.room_history_douyin if p == 0 else self._config.room_history_bilibili
            if room_id in history:
                history.remove(room_id)
            self._config.room_details.pop(self.room_key(p, room_id), None)
            if self._config.get_last_room_id(p) == room_id:
                self._config.set_last_room_id(p, "")
        self.clear_account_room_refs(room_id)
        self.save_settings()

    def update_log_output_mode(self, value: str):
        self._config.log_output_mode = value
        self.save_settings()

    def update_log_level(self, value: int):
        self._config.log_level = value
        self.save_settings()

    def update_editor_font(self, english_family: str, chinese_family: str,
                           size: int, bold: bool, italic: bool):
        """更新编辑器字体配置"""
        self._config.editor_font = {
            "english_family": english_family,
            "chinese_family": chinese_family,
            "size": size,
            "bold": bold,
            "italic": italic,
        }
        self.save_settings()

    def update_account_room_id(self, uid: str, server_type: int, room_id: str):
        for acc in self._config.accounts:
            if acc.uid == uid and acc.server_type == server_type:
                acc.last_room_id = room_id
                self.save_accounts()
                return

    def clear_account_room_refs(self, room_id: str):
        """删除直播间时清掉所有账号对该房间的引用，防止切换账号后旧房间号又冒出来"""
        changed = False
        for acc in self._config.accounts:
            if acc.last_room_id == room_id:
                acc.last_room_id = ""
                changed = True
        if changed:
            self.save_accounts()

    def add_account(self, account: Account):
        """添加/更新账号"""
        for i, acc in enumerate(self._config.accounts):
            if acc.uid == account.uid and acc.server_type == account.server_type:
                self._config.accounts[i] = account
                self.save_accounts()
                return
        self._config.accounts.append(account)
        self.save_accounts()

    def remove_account(self, uid: str, server_type: int):
        """删除账号"""
        self._config.accounts = [
            acc for acc in self._config.accounts
            if not (acc.uid == uid and acc.server_type == server_type)
        ]
        self.save_accounts()

    def update_account_notes(self, uid: str, server_type: int, notes: str):
        for acc in self._config.accounts:
            if acc.uid == uid and acc.server_type == server_type:
                acc.notes = notes
                self.save_accounts()
                return

    def update_account_game_type(self, uid: str, server_type: int, game_type: int):
        for acc in self._config.accounts:
            if acc.uid == uid and acc.server_type == server_type:
                acc.game_type = game_type
                self.save_accounts()
                return

    def update_account_mid(self, uid: str, server_type: int, mid: str):
        for acc in self._config.accounts:
            if acc.uid == uid and acc.server_type == server_type:
                acc.mid = mid
                self.save_accounts()
                return

    def get_accounts(self) -> list:
        return self._config.accounts

    def set_default_account(self, uid: str, server_type: int):
        self._config.default_account_uid = uid
        self._config.default_account_server_type = server_type
        self.save_accounts()

    def get_default_account(self) -> tuple:
        return self._config.default_account_uid, self._config.default_account_server_type

    def clear_default_account(self):
        self._config.default_account_uid = ""
        self._config.default_account_server_type = 1
        self.save_accounts()

    def is_default_account(self, uid: str, server_type: int) -> bool:
        return (self._config.default_account_uid == uid and
                self._config.default_account_server_type == server_type)
