"""
米哈游API调用模块
"""
import json
import time
import threading
import random
import hashlib
import requests
from enum import IntEnum
from typing import Optional, Tuple, Dict, Any
from urllib.parse import urlencode
import base64
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.backends import default_backend
from core.logger import api_log, qr_log, debug, info, warn, error, LogLevel

# 尝试使用 curl_cffi 模拟 libcurl TLS 指纹（与 C++ 一致），绕过 miHoYo WAF -3503
try:
    from curl_cffi import requests as curl_requests  # type: ignore
    _USE_CURL_CFFI = True
except ImportError:
    curl_requests = None  # type: ignore
    _USE_CURL_CFFI = False

def _safe_post(url: str, json_data: dict, headers: dict, timeout: int = 10):
    """HTTP POST 请求（对齐 C++ cpr::Post — 每次新建连接，无持久 Session）

    C++ 使用 cpr::Post()（大写P，free function），每次创建临时 Session → 独立连接。
    Python 之前用 curl_cffi.Session() 持久连接复用，TLS 会话恢复行为易被 WAF
    识别为持续轮询机器人。改为每次新建 Session 对齐 C++ 行为。
    """
    if _USE_CURL_CFFI:
        # 每次新建 Session = 对齐 C++ cpr::Post() 的上限 P 临时 Session
        return curl_requests.Session().post(url, json=json_data, headers=headers,
                                            timeout=timeout)  # type: ignore
    else:
        return requests.post(url, json=json_data, headers=headers, timeout=timeout)


def _safe_get(url: str, headers: dict, timeout: int = 10):
    """HTTP GET 请求（对齐 C++ cpr::Get — 每次新建连接，无持久 Session）"""
    if _USE_CURL_CFFI:
        return curl_requests.Session().get(url, headers=headers, timeout=timeout)  # type: ignore
    else:
        return requests.get(url, headers=headers, timeout=timeout)


class GameType(IntEnum):
    """
    游戏类型 → API 端点映射

    ┌───────────────┬──────┬──────────────────────────────────────────────────┐
    │ 游戏           │ ID   │ API 端点 (fetch / query / scan / confirm)          │
    ├───────────────┼──────┼──────────────────────────────────────────────────┤
    │ 崩坏3          │ 1    │ https://api-sdk.mihoyo.com/bh3_cn/combo/panda/... │
    │ 未定事件簿     │ 2    │ https://hk4e-sdk.mihoyo.com/hk4e_cn/combo/panda/..│
    │ 原神           │ 4    │ https://hk4e-sdk.mihoyo.com/hk4e_cn/combo/panda/..│
    │ 星穹铁道       │ 8    │ https://api-sdk.mihoyo.com/hkrpg_cn/combo/panda/..│
    │ 云游戏         │ 9    │ (未实现)                                          │
    │ 星穹铁道(备)   │ 11   │ (同 ID=8)                                         │
    │ 绝区零         │ 12   │ https://api-sdk.mihoyo.com/nap_cn/combo/panda/... │
    │ 星布谷地       │ 13   │ https://api-sdk.mihoyo.com/hyg_cn/combo/panda/... │
    │ 崩坏3(B服)     │ 10000│ https://api-sdk.mihoyo.com/bh3_cn/combo/panda/... │
    └───────────────┴──────┴──────────────────────────────────────────────────┘

    端点域名规律:
      - hk4e-sdk.mihoyo.com  → 自生成二维码 (fetch + query)，仅 app_id=4 (原神) 及 app_id=2
      - api-sdk.mihoyo.com    → 游戏内二维码 (scan + confirm)，所有游戏
      - api-takumi.mihoyo.com → 通行证 token 交换 (stoken/game_token)
      - passport-api.mihoyo.com → 短信登录

    WAF 风控强度: app_id=1(高) > app_id=4(中) > app_id=2(低)
    """
    UNKNOW = 0
    Honkai3 = 1        # 崩坏3 → api-sdk/bh3_cn
    TearsOfThemis = 2  # 未定事件簿 → hk4e-sdk/hk4e_cn (WAF 最宽松)
    Genshin = 4        # 原神 → hk4e-sdk/hk4e_cn (fetch/query), api-sdk/hk4e_cn (scan/confirm)
    HonkaiStarRail = 8 # 星穹铁道 → api-sdk/hkrpg_cn
    CloudGame = 9      # 云游戏 (未实现端点)
    PJSH = 11          # 崩坏：星穹铁道 (备选ID)
    ZenlessZoneZero = 12  # 绝区零 → api-sdk/nap_cn
    HYG = 13              # 星布谷地 → api-sdk/hyg_cn (biz_key=hyg_cn)
    Honkai3_BiliBili = 10000  # 崩坏3 BiliBili服 → api-sdk/bh3_cn (带 B站签名)


class ServerType(IntEnum):
    """服务器类型"""
    Official = 1   # 官服
    BiliBili = 2  # BiliBili服


class ScanRet(IntEnum):
    """扫描结果"""
    UNKNOW = 0
    SUCCESS = 1
    FAILURE_1 = 3  # 扫码失败
    FAILURE_2 = 4  # 确认失败
    LIVESTOP = 5   # 直播停止
    STREAMERROR = 6  # 流错误


class LoginQRCodeState(IntEnum):
    """二维码状态"""
    Init = 0
    Scanned = 1
    Confirmed = 2
    Expired = 3


# ═══════════════════════════════════════════════════════════════════
# API URL 定义 — 各游戏端点全集
# ═══════════════════════════════════════════════════════════════════

API_SDK = "https://api-sdk.mihoyo.com"

# ── 崩坏3 (app_id=1) ──────────────────────────────────────────
# 端点: api-sdk.mihoyo.com/bh3_cn/combo/panda/...
BH3_BASE = f"{API_SDK}/bh3_cn"
BH3_V2_LOGIN = f"{BH3_BASE}/combo/granter/login/v2/login"    # B服 login v2
BH3_QRCODE_SCAN = f"{BH3_BASE}/combo/panda/qrcode/scan"
BH3_QRCODE_CONFIRM = f"{BH3_BASE}/combo/panda/qrcode/confirm"
BH3_QRCODE_QUERY = f"{BH3_BASE}/combo/panda/qrcode/query"

# BH3 Bilibili OA 调度信息（对齐 C++ GetOAString）
BH3_BILIBILI_OA_URL = "https://api.v6qbb.cloud/get_bh3_bilibili_oa"

# ── 原神 (app_id=4) / 未定事件簿 (app_id=2) — 自生成二维码 ────
# 端点: hk4e-sdk.mihoyo.com/hk4e_cn/combo/panda/...
# 用于程序自己生成二维码的 fetch + query 流程
HK4E_SDK_BASE = "https://hk4e-sdk.mihoyo.com/hk4e_cn"
QRCODE_FETCH = f"{HK4E_SDK_BASE}/combo/panda/qrcode/fetch"    # 获取二维码
QRCODE_QUERY = f"{HK4E_SDK_BASE}/combo/panda/qrcode/query"    # 查询状态
QRCODE_SCAN = f"{HK4E_SDK_BASE}/combo/panda/qrcode/scan"
QRCODE_CONFIRM = f"{HK4E_SDK_BASE}/combo/panda/qrcode/confirm"

# ── 原神 (app_id=4) — 游戏内二维码 ─────────────────────────────
# 端点: api-sdk.mihoyo.com/hk4e_cn/combo/panda/...
# scan/confirm/query 必须用同一域名，否则返回 -105
HK4E_API_BASE = f"{API_SDK}/hk4e_cn"
HK4E_QRCODE_SCAN = f"{HK4E_API_BASE}/combo/panda/qrcode/scan"
HK4E_QRCODE_CONFIRM = f"{HK4E_API_BASE}/combo/panda/qrcode/confirm"
HK4E_QRCODE_QUERY = f"{HK4E_API_BASE}/combo/panda/qrcode/query"

# ── 星穹铁道 (app_id=8) ───────────────────────────────────────
# 端点: api-sdk.mihoyo.com/hkrpg_cn/combo/panda/...
HKRPG_SDK_BASE = f"{API_SDK}/hkrpg_cn"
HKRPG_QRCODE_QUERY = f"{HKRPG_SDK_BASE}/combo/panda/qrcode/query"
HKRPG_QRCODE_SCAN = f"{HKRPG_SDK_BASE}/combo/panda/qrcode/scan"
HKRPG_QRCODE_CONFIRM = f"{HKRPG_SDK_BASE}/combo/panda/qrcode/confirm"

# ── 绝区零 (app_id=12) ────────────────────────────────────────
# 端点: api-sdk.mihoyo.com/nap_cn/combo/panda/...
NAP_SDK_BASE = f"{API_SDK}/nap_cn"
NAP_QRCODE_QUERY = f"{NAP_SDK_BASE}/combo/panda/qrcode/query"
NAP_QRCODE_SCAN = f"{NAP_SDK_BASE}/combo/panda/qrcode/scan"
NAP_QRCODE_CONFIRM = f"{NAP_SDK_BASE}/combo/panda/qrcode/confirm"

# ── 星布谷地 (app_id=13, biz_key=hyg_cn) ───────────────────────────
# 对齐 Rust api.rs HYG_QRCODE_SCAN/CONFIRM。新游戏用 biz_key 区分端点，
# 不能只靠 app_id 猜关键词。
HYG_SDK_BASE = f"{API_SDK}/hyg_cn"
HYG_QRCODE_QUERY = f"{HYG_SDK_BASE}/combo/panda/qrcode/query"
HYG_QRCODE_SCAN = f"{HYG_SDK_BASE}/combo/panda/qrcode/scan"
HYG_QRCODE_CONFIRM = f"{HYG_SDK_BASE}/combo/panda/qrcode/confirm"

# ── 通行证 / 账户 API ──────────────────────────────────────────
# 端点: api-takumi.mihoyo.com (token 交换, 与游戏无关)
TAKUMI_BASE = "https://api-takumi.mihoyo.com"
GAME_TOKEN = f"{TAKUMI_BASE}/auth/api/getGameToken"
GAME_TOKEN_STOKEN = f"{TAKUMI_BASE}/account/ma-cn-session/app/getTokenByGameToken"
MULTI_TOKEN = f"{TAKUMI_BASE}/auth/api/getMultiTokenByLoginTicket"
# 校验 stoken 是否有效（对齐 C++ CheckStokenValid: getCookieAccountInfoBySToken）
COOKIE_ACCOUNT_INFO = f"{TAKUMI_BASE}/auth/api/getCookieAccountInfoBySToken"
# v2_ token 兑换为真正长效 stoken 的端点（对齐 C++ GetGameTokenByStoken + GetStokenByGameToken，ErYou 2.0.2 登录流程关键一步）
GAME_TOKEN = f"{TAKUMI_BASE}/auth/api/getGameToken"
GAME_TOKEN_STOKEN = f"{TAKUMI_BASE}/account/ma-cn-session/app/getTokenByGameToken"

# ── 短信登录 ───────────────────────────────────────────────────
# 端点: passport-api.mihoyo.com
# 新版API: createLoginCaptcha(发送验证码) / loginByMobileCaptcha(验证登录)
PASSPORT_BASE = "https://passport-api.mihoyo.com"
SMS_CREATE = f"{PASSPORT_BASE}/account/ma-cn-verifier/verifier/createLoginCaptcha"
SMS_LOGIN = f"{PASSPORT_BASE}/account/ma-cn-passport/app/loginByMobileCaptcha"

# ── PandaScan + passport 扫码登录（对齐 C++ MhyApi.hpp / QRCodeForScreen） ──
# 屏幕/直播扫码官服流程使用：先 PandaScanQRCode 获取 passport 二维码，
# 再用已登录账号的 stoken/mid 完成 ScanPassportQRLogin + ConfirmPassportQRLogin
PASSPORT_PANDA_APP_ID = "bll8iq97cem8"
PASSPORT_SCAN_QR = f"{PASSPORT_BASE}/account/ma-cn-passport/app/scanQRLogin"
PASSPORT_CONFIRM_QR = f"{PASSPORT_BASE}/account/ma-cn-passport/app/confirmQRLogin"

# PandaScanQRCode 服务端返回码（对齐 Rust commands.rs 按 retcode 分级）：
#   -107 二维码已被使用/过期（直播流延迟，常被其他账号扫过）→ 等下一张，不弹错
#   -106 二维码已过期                                        → 提示重新获取
#   -104 不是游戏登录码（活动码/参数错配，如 app_id 与端点不一致）→ 提示并停后续流程
# 三类都属"非程序错误"，用 WARN 级记录，避免被误报为崩溃。
PANDA_RETCODE_QR_USED = -107
PANDA_RETCODE_QR_EXPIRED = -106
PANDA_RETCODE_NOT_LOGIN_QR = -104
PANDA_BENIGN_RETCODES = (
    PANDA_RETCODE_QR_USED,
    PANDA_RETCODE_QR_EXPIRED,
    PANDA_RETCODE_NOT_LOGIN_QR,
)

# ── 米游社扫码登录（对齐 C++ MhyApi.hpp GetLoginQrcodeUrl / GetQRCodeState） ──
# 对齐 C++ 使用 passport-api.mihoyo.com 的 app 版端点（非 miyoushe 的 web 版），
# 这样 Confirmed 时 data["data"]["tokens"][0]["token"] 即为 stoken，
# 与 C++ GetQRCodeState 返回的 stoken 完全一致（共享 userinfo.json 互通所需）。
# C++ GetLoginQrcodeUrl 使用的 x-rpc-app_id 固定为 dw9y09jqjpxc。
PASSPORT_CPP_APP_ID = "dw9y09jqjpxc"
HOYOLAB_QR_CREATE = f"{PASSPORT_BASE}/account/ma-cn-passport/app/createQRLogin"
HOYOLAB_QR_QUERY = f"{PASSPORT_BASE}/account/ma-cn-passport/app/queryQRLoginStatus"

# RSA 公钥拉取 URL（尝试多个已知端点）
RSA_KEY_URLS = [
    f"{PASSPORT_BASE}/account/ma-cn-passport/app/getRSAKey",
    f"{PASSPORT_BASE}/account/ma-cn-passport/app/get_by_rsa_key",
    f"{PASSPORT_BASE}/account/ma-cn-passport/web/rsa_public_key",
]

# ── 用户信息 ───────────────────────────────────────────────────
# 端点: bbs-api.miyoushe.com (米游社社区 API)
MYS_BASE = "https://bbs-api.miyoushe.com"
USER_INFO = f"{MYS_BASE}/user/api/getUserFullInfo"

# ── 常量 ───────────────────────────────────────────────────────

# 短信发送频率限制
_last_sms_send_time = 0
SMS_COOLDOWN_SECONDS = 60  # 发送间隔至少60秒

# 短信登录专用返回码（非米游社官方码，用于区分“结果未知/响应异常”）
SMS_TRANSPORT_ERROR = -9998   # 网络/HTTP 层出错，结果未知
SMS_INVALID_RESPONSE = -9999  # 响应非预期结构（缺字段等）

# DS 签名盐值
SALT_X6 = "t0qEgfub6cvueAPgR5m9aQWWVciEer7v"

# 设备ID (每次启动生成)
import uuid
DEVICE_ID = str(uuid.uuid4())
# 设备指纹（模拟固定值，对齐游戏客户端）
DEVICE_FP = "38d814469b1e4"


def get_sms_request_headers(lifecycle_id: str = "") -> Dict[str, str]:
    """短信登录请求头 —— 对齐 ErYou 2.0.2 GetRequestHeader()（MhyApi.hpp:61-72）

    关键（这是扫码一直 -100 的真正根因）：必须用「米游社 BBS」客户端身份
    app_id=bll8iq97cem8 / client_type=2 / game_biz=bbs_cn，
    而不是游戏客户端身份（c76ync6mutq8 / client_type=3 / hk4e_cn）。

    原因：passport 的 scanQRLogin / confirmQRLogin 用的 app_id 正是 bll8iq97cem8，
    该体系只认「米游社身份」下发的 stoken。用游戏客户端身份登录时服务端只下发
    v2_ 短期 token，它既不能用于 passport 扫码（恒 -100），也无法兑换成
    长效 stoken（getGameToken 三级回退全 -100）——ErYou 编译版能跑通正是因为
    它用的是 BBS 身份。DS 签名由调用方按需附加（见 send_sms_code / login_by_sms）。
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) miHoYoBBS/2.76.1",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "x-rpc-app_id": "bll8iq97cem8",
        "x-rpc-app_version": "2.76.1",
        "x-rpc-client_type": "2",
        "x-rpc-device_id": DEVICE_ID,
        "x-rpc-device_name": "",
        "x-rpc-game_biz": "bbs_cn",
        "x-rpc-sdk_version": "2.16.0",
    }
    if lifecycle_id:
        headers["x-rpc-lifecycle_id"] = lifecycle_id
    return headers


def create_uuid4() -> str:
    """生成UUID4"""
    return str(uuid.uuid4())


def md5(text: str) -> str:
    """MD5哈希"""
    return hashlib.md5(text.encode()).hexdigest()


def hmac_sha256(key: str, message: str) -> str:
    """HMAC-SHA256"""
    import hmac
    return hmac.new(key.encode(), message.encode(), hashlib.sha256).hexdigest()


def generate_ds(body: str = "", query: str = "") -> str:
    """生成DS签名"""
    t = int(time.time())
    r = random.randint(100001, 200000)
    m = f"salt={SALT_X6}&t={t}&r={r}&b={body}&q={query}"
    return f"{t},{r},{md5(m)}"


def get_request_headers() -> Dict[str, str]:
    """获取请求头"""
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) miHoYoBBS/2.76.1",
        "Accept": "application/json",
        "x-rpc-app_id": "bll8iq97cem8",
        "x-rpc-app_version": "2.76.1",
        "x-rpc-channel": "mihoyo",
        "x-rpc-client_type": "2",
        "x-rpc-device_id": DEVICE_ID,
        "x-rpc-device_name": "",
        "x-rpc-game_biz": "bbs_cn",
        "x-rpc-sdk_version": "2.16.0",
    }


# RSA 公钥缓存
_rsa_key_cache: Optional[str] = None
_rsa_key_expiry: float = 0  # 缓存过期时间


def get_rsa_public_key() -> bytes:
    """获取RSA公钥 - 优先从服务器拉取最新公钥，失败则使用本地硬编码公钥"""
    global _rsa_key_cache, _rsa_key_expiry
    
    # 缓存未过期时直接返回
    if _rsa_key_cache and time.time() < _rsa_key_expiry:
        return _rsa_key_cache.encode()
    
    # 尝试从多个已知端点拉取最新公钥
    for key_url in RSA_KEY_URLS:
        try:
            import requests as _req
            resp = _req.get(key_url, timeout=5)
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    pub_key = data.get("data", {}).get("public_key") or data.get("data", {}).get("rsa_key") or data.get("rsa_key") or data.get("public_key")
                    if pub_key:
                        _rsa_key_cache = f"-----BEGIN PUBLIC KEY-----\n{pub_key}\n-----END PUBLIC KEY-----"
                        _rsa_key_expiry = time.time() + 3600
                        api_log(f"[rsa_key] 已从 {key_url} 获取最新RSA公钥，缓存1小时", LogLevel.INFO)
                        return _rsa_key_cache.encode()
                except Exception:
                    # 可能是HTML或其它格式
                    text = resp.text
                    # 尝试从HTML中提取 public_key
                    import re
                    m = re.search(r'"public_key"\s*:\s*"([^"]+)"', text)
                    if m:
                        pub_key = m.group(1)
                        _rsa_key_cache = f"-----BEGIN PUBLIC KEY-----\n{pub_key}\n-----END PUBLIC KEY-----"
                        _rsa_key_expiry = time.time() + 3600
                        api_log(f"[rsa_key] 已从 {key_url} HTML中提取RSA公钥，缓存1小时", LogLevel.INFO)
                        return _rsa_key_cache.encode()
                    api_log(f"[rsa_key] {key_url} 返回非JSON内容", LogLevel.DEBUG)
            else:
                api_log(f"[rsa_key] {key_url} HTTP {resp.status_code}", LogLevel.DEBUG)
        except Exception as e:
            api_log(f"[rsa_key] {key_url} 异常: {e}", LogLevel.DEBUG)
    
    api_log(f"[rsa_key] 所有URL均无法获取公钥，使用硬编码公钥", LogLevel.WARN)
    
    # 回退：使用硬编码公钥
    public_key_pem = b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDDvekdPMHN3AYhm/vktJT+YJr7
cI5DcsNKqdsx5DZX0gDuWFuIjzdwButrIYPNmRJ1G8ybDIF7oDW2eEpm5sMbL9zs
9ExXCdvqrn51qELbqj0XxtMTIpaCHFSI50PfPpTFV9Xt/hmyVwokoOXFlAEgCn+Q
CgGs52bFoYMtyi+xEQIDAQAB
-----END PUBLIC KEY-----"""
    return public_key_pem


def rsa_encrypt(data: str) -> str:
    """RSA加密"""
    public_key = serialization.load_pem_public_key(
        get_rsa_public_key(),
        backend=default_backend()
    )
    encrypted = public_key.encrypt(
        data.encode(),
        padding.PKCS1v15()
    )
    return base64.b64encode(encrypted).decode()


class MhyApi:
    """米哈游API调用类"""
    
    def __init__(self):
        self.session = requests.Session()
        self.device_id = DEVICE_ID
        self.last_ticket = ""
        self.game_type = GameType.Genshin
        self.server_type = ServerType.Official
        self._v2_cache = {}
        self._v2_cache_lock = threading.Lock()
    
    def set_game_type(self, game_type: GameType):
        """设置游戏类型"""
        self.game_type = game_type
    
    def set_server_type(self, server_type: ServerType):
        """设置服务器类型"""
        self.server_type = server_type
    
    def fetch_qrcode_url(self, game_type: Optional[GameType] = None) -> Tuple[str, str]:
        """
        获取二维码URL（对齐 C++ GetLoginQrcodeUrl — 仅 Content-Type 头，无状态请求）
        Returns: (qrcode_url, ticket)

        ticket 提取策略：
        - 对齐 C++: ticket = URL 末尾 24 字符
          C++ WindowLogin.cpp: string_view ticket(str.data() + str.size() - 24, 24);

        app_id 选择策略：
        - 自生成二维码（默认）: app_id=2 (TearsOfThemis)，hk4e-sdk WAF 最宽松
          app_id=1/4 在 ~5 次 query 轮询后触发 -3503 WAF → 二维码误判为过期
        - 游戏内扫码: 传入 game_type 参数使用对应 app_id (1/4/8/12)
        """
        if game_type is None:
            game_type = GameType.TearsOfThemis  # app_id=2, WAF 最宽松
        app_id = int(game_type)
        data = {
            "app_id": app_id,
            "device": self.device_id
        }
        # C++ fetch_qrcode 仅发 Content-Type，不带 User-Agent / x-rpc-* 头
        headers = {"Content-Type": "application/json"}

        try:
            resp = _safe_post(QRCODE_FETCH, json_data=data, headers=headers)
            result = resp.json()
            qr_log(f"[fetch_qrcode_url] response: {result}", LogLevel.DEBUG)

            if result.get("retcode", -1) == 0:
                qrcode_url = result["data"]["url"]
                qr_log(f"[fetch_qrcode_url] QR URL: {qrcode_url}", LogLevel.DEBUG)

                # 对齐 C++: URL 末尾 24 字符为 ticket
                if len(qrcode_url) >= 24:
                    ticket = qrcode_url[-24:]
                    qr_log(f"[fetch_qrcode_url] ticket(by [-24:]): {ticket}", LogLevel.DEBUG)
                else:
                    ticket = ""
                    qr_log(f"[fetch_qrcode_url] 无法提取ticket! URL={qrcode_url}", LogLevel.WARN)

                return qrcode_url, ticket
            else:
                qr_log(f"获取二维码失败: {result}", LogLevel.WARN)
                return "", ""
        except Exception as e:
            qr_log(f"请求异常: {e}", LogLevel.ERROR)
            return "", ""
    
    def query_qrcode_state(self, ticket: str, biz_key: str = "", game_type: Optional[GameType] = None) -> Tuple[LoginQRCodeState, str, str]:
        """
        查询二维码状态（用于程序自己生成的二维码）
        Returns: (state, uid, token)

        app_id 选择策略（与 fetch_qrcode_url 保持一致）：
        - 自生成二维码（默认）: app_id=2 (TearsOfThemis)，WAF 最宽松
        - 游戏内扫码: 传入 game_type 参数使用对应 app_id
        """
        if game_type is None:
            game_type = GameType.TearsOfThemis  # app_id=2, WAF 最宽松
        app_id = int(game_type)
        return self._query_qrcode_state_impl(ticket, app_id, QRCODE_QUERY, biz_key)

    def query_game_qrcode_state(self, ticket: str, app_id: int, biz_key: str = "") -> Tuple[LoginQRCodeState, str, str]:
        """
        查询游戏内二维码状态
        Returns: (state, uid, token)
        
        **注意**: 游戏内二维码 (app_id!=1) 的 query 端点不工作（返回 -105）。
        C++ 中 GetQRCodeState 仅用于自生成二维码 (app_id=1) 的 fetch→query 轮询。
        游戏内二维码使用 scan→confirm 流程，无轮询。
        
        API 地址:
        - app_id=1  (崩坏3): BH3_QRCODE_QUERY
        - app_id=4  (原神): HK4E_QRCODE_QUERY (api-sdk, 但返回-105)
        - app_id=8  (星铁): HKRPG_QRCODE_QUERY
        - app_id=12 (绝区零): NAP_QRCODE_QUERY
        """
        # 根据 app_id 选择正确的 API URL
        # 参考 C++ ApiDefs.hpp：query 用 hk4e-sdk 域名
        if app_id == 1:  # 崩坏3
            api_url = BH3_QRCODE_QUERY
        elif app_id == 4:  # 原神 - query 用 hk4e-sdk
            api_url = HK4E_QRCODE_QUERY
        elif app_id == 8:  # 星铁
            api_url = HKRPG_QRCODE_QUERY
        elif app_id == 12:  # 绝区零
            api_url = NAP_QRCODE_QUERY
        elif app_id == 13:  # 星布谷地
            api_url = HYG_QRCODE_QUERY
        else:
            api_url = QRCODE_QUERY

        qr_log(f"[query_game_qrcode_state] app_id={app_id}, api_url={api_url}", LogLevel.DEBUG)
        return self._query_qrcode_state_impl(ticket, app_id, api_url, biz_key)

    def _query_qrcode_state_impl(self, ticket: str, app_id: int, api_url: str, biz_key: str = "") -> Tuple[LoginQRCodeState, str, str]:
        """
        内部实现：查询二维码状态（对齐 C++ GetQRCodeState）
        Returns: (state, uid, token)

        C++ MhyApi.hpp GetQRCodeState:
        - 请求体仅 {app_id, device, ticket}，无 biz_key
        - 请求头仅 Content-Type: application/json，无 x-rpc 系列头
        - 无状态 POST，不使用 session
        - retcode != 0 → 直接返回 Expired（无子类型区分）
        - 未知 stat → 返回 Expired
        """
        data = {
            "app_id": app_id,
            "device": self.device_id,
            "ticket": ticket
        }

        # 使用 curl_cffi 模拟 libcurl TLS 指纹，与 C++ 行为一致
        # C++ GetQRCodeState 仅发 Content-Type，不带 User-Agent / x-rpc-* 头
        headers = {"Content-Type": "application/json"}

        qr_log(f"[query_qrcode_state] URL={api_url}, ticket={ticket[:12]}..., app_id={app_id}", LogLevel.DEBUG)

        try:
            resp = _safe_post(api_url, json_data=data, headers=headers)
            result = resp.json()
            qr_log(f"[query_qrcode_state] response: {result}", LogLevel.DEBUG)

            retcode = result.get("retcode", -1)
            # 对齐 C++ MhyApi.hpp: if (retcode != 0) return Expired
            # C++ 把任何非0 retcode（包括 -3503 WAF风控）都当作 Expired，
            # 这样会触发二维码自动刷新，重新获取 ticket 后不再被 WAF 拦截。
            # Python 之前把 -3503 当作 Init 继续轮询 → 同一个 ticket 被 WAF 永久封堵 → 死循环。
            if retcode != 0:
                msg = result.get("message", "")
                qr_log(f"[query_qrcode_state] retcode={retcode} msg={msg} → Expired", LogLevel.WARN)
                return LoginQRCodeState.Expired, "", ""

            # data 可能为 None
            if not result.get("data"):
                qr_log(f"[query_qrcode_state] data is None → Init", LogLevel.DEBUG)
                return LoginQRCodeState.Init, "", ""

            stat = result["data"]["stat"]
            qr_log(f"[query_qrcode_state] stat='{stat}'", LogLevel.DEBUG)

            state_map = {
                "Init": LoginQRCodeState.Init,
                "Scanned": LoginQRCodeState.Scanned,
                "Confirmed": LoginQRCodeState.Confirmed,
            }

            state = state_map.get(stat, LoginQRCodeState.Expired)

            # Confirmed 状态解析 payload 获取 uid/token
            if state == LoginQRCodeState.Confirmed:
                try:
                    payload = json.loads(result["data"]["payload"]["raw"])
                    uid = payload.get("uid", "")
                    token = payload.get("token", "")
                    qr_log(f"[query_qrcode_state] Confirmed! uid={uid}")
                    return state, uid, token
                except Exception as e:
                    qr_log(f"[query_qrcode_state] Confirmed payload解析失败: {e}", LogLevel.ERROR)
                    return LoginQRCodeState.Expired, "", ""

            qr_log(f"[query_qrcode_state] returning state={state.name}", LogLevel.DEBUG)
            return state, "", ""
        except Exception as e:
            qr_log(f"查询二维码状态异常: {e}", LogLevel.WARN)
            # 异常时不返回 Expired，返回 Init 保持轮询（避免网络抖动导致误判）
            return LoginQRCodeState.Init, "", ""
    
    def scan_qrcode(self, ticket: str, app_id: int = 1, biz_key: str = "", url: str = "") -> bool:
        """
        扫码确认（参考 C++ ScanQRLogin）
        
        C++ 中 ScanQRLogin 使用 ApiDefs.hpp 中定义的固定 API URL（api-sdk 域名）。
        C++ 请求体仅含 app_id, device, ticket（无 biz_key）。
        """
        # 如果传入了自定义 URL，优先使用
        if url:
            api_url = url
        else:
            # 根据 app_id 选择正确的 API URL
            if app_id == 1:  # 自生成二维码（与 fetch/query 同一 hk4e-sdk 域名）
                api_url = QRCODE_SCAN
            elif app_id == 4:  # 原神 - 游戏内二维码使用 api-sdk 域名
                api_url = HK4E_QRCODE_SCAN
            elif app_id == 8:  # 星铁
                api_url = HKRPG_QRCODE_SCAN
            elif app_id == 12:  # 绝区零
                api_url = NAP_QRCODE_SCAN
            else:
                api_url = QRCODE_SCAN

        data = {
            "app_id": app_id,
            "device": self.device_id,
            "ticket": ticket
        }
        if biz_key:
            data["biz_key"] = biz_key

        # C++ ScanQRLogin 仅发 Content-Type: application/json，无 User-Agent / x-rpc-* 头
        headers = {"Content-Type": "application/json"}

        try:
            qr_log(f"[scan_qrcode] 发送请求到: {api_url}", LogLevel.DEBUG)
            qr_log(f"[scan_qrcode] 请求数据: {data}", LogLevel.DEBUG)
            # 无状态 POST（C++ 中 scan 不使用 session）
            resp = _safe_post(api_url, json_data=data, headers=headers)
            result = resp.json()
            qr_log(f"[scan_qrcode] response: {result}", LogLevel.DEBUG)
            return result.get("retcode", -1) == 0
        except Exception as e:
            qr_log(f"扫码确认异常: {e}", LogLevel.ERROR)
            return False
    
    def confirm_qrcode(self, ticket: str, uid: str, token: str, app_id: int = 1, biz_key: str = "", url: str = "") -> bool:
        """
        确认登录（对齐 C++ ConfirmQRLogin / scanConfirm）

        对齐 DSVVA C++ ConfirmQRLogin:
        - 非 BH3 游戏: POST 到 url 参数指定的地址（若 url 为空则自动选择 API 端点）
        - BH3 Bilibili 服 (server_type=BiliBili): 使用 scanConfirm 流程（Combo proto + OA）
        - 请求体包含 Account proto 嵌套 payload: {uid, token}
        """
        game_type = app_id  # 对齐 C++: static_cast<int>(gameType)

        # ── BH3 Bilibili 服特殊流程 ──
        if game_type == int(GameType.Honkai3) and self.server_type == ServerType.BiliBili:
            # 传入的 token 在 BH3 B服场景下是 access_key
            return self._scan_confirm_bh3(ticket, uid, token, "")

        # ── URL 直发模式（对齐 DSVVA ConfirmQRLogin POST 到二维码 URL） ──
        if url:
            return self._confirm_qrcode_by_url(url, ticket, uid, token, game_type)

        # ── 自动选择 API 端点（biz_key 优先，对齐 Rust confirm_url_for） ──
        api_url = MhyApi.get_qrcode_confirm_url(app_id, biz_key)
        
        data = {
            "app_id": app_id,
            "device": self.device_id,
            "ticket": ticket,
            "payload": {
                "proto": "Account",
                "raw": json.dumps({"uid": uid, "token": token})
            }
        }
        if biz_key:
            data["biz_key"] = biz_key

        # C++ ConfirmQRLogin 仅发 Content-Type: application/json，无 User-Agent / x-rpc-* 头
        headers = {"Content-Type": "application/json"}

        qr_log(f"[confirm_qrcode] 请求数据: {data}", LogLevel.DEBUG)
        qr_log(f"[confirm_qrcode] 请求URL: {api_url}", LogLevel.DEBUG)

        try:
            # 无状态 POST（与 C++ 一致）
            resp = _safe_post(api_url, json_data=data, headers=headers)
            result = resp.json()
            qr_log(f"[confirm_qrcode] 响应: {result}", LogLevel.DEBUG)
            return result.get("retcode", -1) == 0
        except Exception as e:
            qr_log(f"确认登录异常: {e}", LogLevel.ERROR)
            return False
    
    def _confirm_qrcode_by_url(self, url: str, ticket: str, uid: str, game_token: str, app_id: int) -> bool:
        """
        URL 直发确认登录（对齐 DSVVA C++ ConfirmQRLogin）

        与 confirm_qrcode 的区别：
        - 直接 POST 到二维码 URL 本身（而非 API 端点）
        - DSVVA 从屏幕截取二维码后，提取 URL 并用此方法确认
        - 请求体与 confirm_qrcode 相同（Account proto）
        """
        data = {
            "app_id": app_id,
            "device": self.device_id,
            "ticket": ticket,
            "payload": {
                "proto": "Account",
                "raw": json.dumps({"uid": uid, "token": game_token})
            }
        }
        headers = {"Content-Type": "application/json"}

        qr_log(f"[confirm_by_url] URL={url[:80]}...", LogLevel.DEBUG)
        qr_log(f"[confirm_by_url] data={data}", LogLevel.DEBUG)

        try:
            resp = _safe_post(url, json_data=data, headers=headers)
            result = resp.json()
            qr_log(f"[confirm_by_url] response: {result}", LogLevel.DEBUG)
            return result.get("retcode", -1) == 0
        except Exception as e:
            qr_log(f"[confirm_by_url] 异常: {e}", LogLevel.ERROR)
            return False

    def _get_bh3_oa_string(self) -> str:
        """
        获取崩坏3 Bilibili 服 OA 调度信息（对齐 C++ GetOAString）

        C++ 实现:
          static std::string value = []() {
              auto res = cpr::Get(cpr::Url{"https://api.v6qbb.cloud/get_bh3_bilibili_oa"});
              return res.text;
          }();
        """
        try:
            import requests as req
            resp = req.get(BH3_BILIBILI_OA_URL, timeout=10)
            if resp.text.strip():
                qr_log(f"[bh3_oa] 获取成功: {resp.text[:80]}...", LogLevel.DEBUG)
                return resp.text.strip()
        except Exception as e:
            qr_log(f"[bh3_oa] 获取失败: {e}", LogLevel.WARN)
        return ""

    def get_bh3_external_login_info(self, uid: str, access_key: str) -> Tuple[int, str, str, str]:
        """
        获取崩坏3 Bilibili 服外部登录信息（对齐 C++ GetBH3ExternalLoginInfo）

        POST https://api-sdk.mihoyo.com/bh3_cn/combo/granter/login/v2/login
        Returns: (retcode, open_id, combo_token, combo_id)
        """
        import requests as req

        body_data = json.dumps({"access_key": access_key, "uid": int(uid)})
        body = {
            "device": "0000000000000000",
            "app_id": 1,
            "channel_id": 14,
            "data": body_data
        }
        # C++ 会调用 makeSign(body) 生成 HMAC-SHA256 签名
        # 对齐 C++ 的固定密钥
        body["sign"] = hmac_sha256(
            "0ebc517adb1b62c6b408df153331f9aa",
            body_data
        )

        headers = {"Content-Type": "application/json"}

        qr_log(f"[bh3_external_login] uid={uid}", LogLevel.DEBUG)
        qr_log(f"[bh3_external_login] body={body}", LogLevel.DEBUG)

        try:
            resp = req.post(BH3_V2_LOGIN, json=body, headers=headers, timeout=10)
            result = resp.json()
            qr_log(f"[bh3_external_login] response: {result}", LogLevel.DEBUG)

            retcode = result.get("retcode", -1)
            if retcode != 0:
                return retcode, "", "", ""

            open_id = result["data"]["open_id"]
            combo_token = result["data"]["combo_token"]
            combo_id = result["data"]["combo_id"]
            return 0, open_id, combo_token, combo_id
        except Exception as e:
            qr_log(f"[bh3_external_login] 异常: {e}", LogLevel.ERROR)
            return -1, "", "", ""

    def _bh3_scan_check(self, ticket: str) -> bool:
        """
        崩坏3 扫码校验（对齐 C++ scanCheck）

        POST https://api-sdk.mihoyo.com/bh3_cn/combo/panda/qrcode/scan
        """
        import requests as req

        data = {
            "app_id": "1",
            "device": "0000000000000000",
            "ticket": ticket,
            "ts": int(time.time())
        }

        headers = {"Content-Type": "application/json"}
        qr_log(f"[bh3_scan_check] ticket={ticket[:12]}...", LogLevel.DEBUG)

        try:
            resp = req.post(BH3_QRCODE_SCAN, json=data, headers=headers, timeout=10)
            result = resp.json()
            qr_log(f"[bh3_scan_check] response: {result}", LogLevel.DEBUG)
            return result.get("retcode", -1) == 0
        except Exception as e:
            qr_log(f"[bh3_scan_check] 异常: {e}", LogLevel.ERROR)
            return False

    def _scan_confirm_bh3(self, ticket: str, uid: str, access_key: str, name: str = "") -> bool:
        """
        崩坏3 Bilibili 服扫码确认登录（对齐 C++ scanConfirm）

        流程:
        1. GetBH3ExternalLoginInfo(uid, access_key) → open_id, combo_token, combo_id
        2. 构建 Combo proto 的 raw + ext payload
        3. POST BH3_QRCODE_CONFIRM

        C++ scanConfirm 使用 Combo proto（而非 Account proto）
        """
        retcode, open_id, combo_token, combo_id = self.get_bh3_external_login_info(uid, access_key)
        if retcode != 0:
            qr_log(f"[bh3_scan_confirm] GetBH3ExternalLoginInfo 失败 retcode={retcode}", LogLevel.WARN)
            return False

        # 构建 raw payload（Combo proto）
        raw_data = {
            "heartbeat": False,
            "open_id": open_id,
            "device_id": "0000000000000000",
            "app_id": "1",
            "channel_id": "14",
            "combo_token": combo_token,
            "asterisk_name": name,
            "combo_id": combo_id,
            "account_type": "2"
        }

        # 获取 OA 调度字符串
        oa_string = self._get_bh3_oa_string()

        # 构建 ext payload
        ext_data = {
            "data": {
                "accountType": "2",
                "accountID": "",
                "c": open_id,
                "accountToken": combo_token,
                "dispatch": oa_string
            }
        }

        post_body = {
            "device": "0000000000000000",
            "app_id": 1,
            "ts": int(time.time()),
            "ticket": ticket,
            "payload": {
                "proto": "Combo",
                "raw": json.dumps(raw_data),
                "ext": json.dumps(ext_data)
            }
        }

        headers = {"Content-Type": "application/json"}
        qr_log(f"[bh3_scan_confirm] post_body={json.dumps(post_body, ensure_ascii=False)[:300]}...", LogLevel.DEBUG)

        try:
            import requests as req
            resp = req.post(BH3_QRCODE_CONFIRM, json=post_body, headers=headers, timeout=10)
            result = resp.json()
            qr_log(f"[bh3_scan_confirm] response: {result}", LogLevel.DEBUG)
            return result.get("retcode", -1) == 0
        except Exception as e:
            qr_log(f"[bh3_scan_confirm] 异常: {e}", LogLevel.ERROR)
            return False

    # ═══════════════════════════════════════════════════════════════
    # PandaScan + passport 扫码登录（对齐 C++ MhyApi.hpp）
    # ═══════════════════════════════════════════════════════════════

    @staticmethod
    def get_qrcode_scan_url(app_id: int, biz_key: str = "") -> str:
        """根据 app_id 返回游戏内二维码 scan 端点（对齐 C++ setGameTypeByBizKey / setGameTypeByAppId）

        新游戏（如星布谷地 hyg_cn）biz_key 才是端点的可靠依据——对齐 Rust
        api.rs::scan_url_for_biz：先用 biz_key 覆盖，再回退 app_id 映射。
        """
        biz_endpoints = {
            "hyg_cn": HYG_QRCODE_SCAN,
            "bh3_cn": BH3_QRCODE_SCAN,
            "hk4e_cn": HK4E_QRCODE_SCAN,
            "hkrpg_cn": HKRPG_QRCODE_SCAN,
            "nap_cn": NAP_QRCODE_SCAN,
        }
        if biz_key in biz_endpoints:
            return biz_endpoints[biz_key]
        if app_id == 1:
            return BH3_QRCODE_SCAN
        elif app_id == 4:
            return HK4E_QRCODE_SCAN
        elif app_id == 8:
            return HKRPG_QRCODE_SCAN
        elif app_id == 12:
            return NAP_QRCODE_SCAN
        elif app_id == 13:
            return HYG_QRCODE_SCAN
        return HK4E_QRCODE_SCAN

    @staticmethod
    def get_qrcode_confirm_url(app_id: int, biz_key: str = "") -> str:
        """游戏内二维码 confirm 端点（对齐 Rust api.rs::confirm_url_for）"""
        biz_confirm = {
            "hyg_cn": HYG_QRCODE_CONFIRM,
            "bh3_cn": BH3_QRCODE_CONFIRM,
            "hk4e_cn": HK4E_QRCODE_CONFIRM,
            "hkrpg_cn": HKRPG_QRCODE_CONFIRM,
            "nap_cn": NAP_QRCODE_CONFIRM,
        }
        if biz_key in biz_confirm:
            return biz_confirm[biz_key]
        return {
            1: BH3_QRCODE_CONFIRM,
            4: HK4E_QRCODE_CONFIRM,
            8: HKRPG_QRCODE_CONFIRM,
            12: NAP_QRCODE_CONFIRM,
            13: HYG_QRCODE_CONFIRM,
        }.get(app_id, QRCODE_CONFIRM)



    @staticmethod
    def get_passport_qr_param(qr_code: str, key: str, terminators: str = "&") -> str:
        """从 passport 二维码 URL 中提取参数（对齐 C++ getPassportQRParam）"""
        needle = key + "="
        begin = qr_code.find(needle)
        if begin == -1:
            return ""
        value_begin = begin + len(needle)
        value_end = len(qr_code)
        for t in terminators:
            idx = qr_code.find(t, value_begin)
            if idx != -1:
                value_end = idx
                break
        return qr_code[value_begin:value_end]

    def panda_scan_qrcode(self, scan_url: str, ticket: str, app_id: int) -> Tuple[str, int]:
        """
        Panda 扫码（对齐 C++ PandaScanQRCode）

        向游戏内二维码对应的 scan 端点发送扫码请求，返回 (passport 二维码 URL, retcode)。
        passport_qr_url 后续用 ScanPassportQRLogin / ConfirmPassportQRLogin 处理。
        请求体与 C++ 完全一致：passport_app_id + ticket + app_id + device + ts

        Returns:
            (passport_qr_url, retcode)：成功时 retcode=0 且 passport_qr_url 非空；
            失败时 passport_qr_url=""。retcode=-107（PANDA_RETCODE_QR_USED）
            表示二维码已被使用，调用方应继续等待下一张二维码而不是报错中止。
        """
        if not scan_url or not ticket:
            qr_log("[panda_scan] 缺少 scan_url 或 ticket", LogLevel.WARN)
            return "", -1

        data = {
            "passport_app_id": PASSPORT_PANDA_APP_ID,
            "ticket": ticket,
            "app_id": int(app_id),
            "device": self.device_id,
            "ts": int(time.time()),
        }
        # 对齐 C++ PandaScanQRCode：必须带 x-rpc-app_id 与 x-rpc-device_id 头
        headers = {
            "Content-Type": "application/json",
            "x-rpc-app_id": PASSPORT_PANDA_APP_ID,
            "x-rpc-device_id": self.device_id,
        }

        try:
            qr_log(f"[panda_scan] POST {scan_url}", LogLevel.DEBUG)
            resp = _safe_post(scan_url, json_data=data, headers=headers)
            result = resp.json()
            qr_log(f"[panda_scan] response: {result}", LogLevel.DEBUG)

            retcode = result.get("retcode", -1)
            if retcode != 0:
                qr_log(f"[panda_scan] retcode={retcode} msg={result.get('message')}", LogLevel.WARN)
                return "", retcode

            passport_url = (result.get("data") or {}).get("passport_qr_url", "")
            qr_log(f"[panda_scan] passport_qr_url={'有' if passport_url else '无'}", LogLevel.DEBUG)
            return passport_url, retcode
        except Exception as e:
            qr_log(f"[panda_scan] 异常: {e}", LogLevel.ERROR)
            return "", -1

    def _passport_qr_login(self, passport_qr_url: str, stoken: str, mid: str, confirm: bool) -> bool:
        """
        passport 扫码/确认（对齐 C++ PassportQRCodeLogin）

        ticket = passport 二维码中的 tk 参数
        token_types = passport 二维码中的 token_types 参数（以 # 结尾）
        POST passport-api.mihoyo.com/.../app/{scan|confirm}QRLogin，带 stoken;mid Cookie。先试 stoken=，失败(-100)再试 stoken_v2=（见函数内逻辑）。
        """
        ticket = self.get_passport_qr_param(passport_qr_url, "tk", "&")
        token_types = self.get_passport_qr_param(passport_qr_url, "token_types", "#")
        if not ticket or not token_types:
            qr_log("[passport_qr] 缺少 tk 或 token_types 参数", LogLevel.WARN)
            return False

        body = {
            "ticket": ticket,
            "token_types": [token_types],
        }
        url = PASSPORT_CONFIRM_QR if confirm else PASSPORT_SCAN_QR
        base_headers = {
            "Content-Type": "application/json",
            "x-rpc-app_id": PASSPORT_PANDA_APP_ID,
            "x-rpc-device_id": self.device_id,
        }
        phase = "confirm" if confirm else "scan"

        # C++ 源码 PassportQRCodeLogin 写死 stoken=；但其编译版能跑通 SMS(v2_) 账号，
        # 故先试 stoken=（对齐源码），失败(-100)再试 stoken_v2=（对齐 GetGameTokenByStoken 的 v2 处理），
        # 并打日志指出实际生效的写法，一次性定位 cookie 名问题。
        for cookie_name in ("stoken", "stoken_v2"):
            cookie = f"{cookie_name}={stoken};mid={mid}"
            headers = {**base_headers, "Cookie": cookie}
            qr_log(f"[passport_qr_{phase}] ({cookie_name}=) REQ url={url}", LogLevel.DEBUG)
            qr_log(f"[passport_qr_{phase}] ({cookie_name}=) headers={headers}", LogLevel.DEBUG)
            qr_log(f"[passport_qr_{phase}] ({cookie_name}=) body={body}", LogLevel.DEBUG)
            try:
                resp = _safe_post(url, json_data=body, headers=headers)
                result = resp.json()
                qr_log(f"[passport_qr_{phase}] ({cookie_name}=) response: {result}", LogLevel.DEBUG)
                if result.get("retcode", -1) == 0:
                    qr_log(f"[passport_qr_{phase}] {cookie_name}= 成功", LogLevel.INFO)
                    return True
            except Exception as e:
                qr_log(f"[passport_qr_{phase}] ({cookie_name}=) 异常: {e}", LogLevel.ERROR)
        return False

    def scan_passport_qr_login(self, passport_qr_url: str, stoken: str, mid: str) -> bool:
        """passport 扫码（对齐 C++ ScanPassportQRLogin）"""
        return self._passport_qr_login(passport_qr_url, stoken, mid, False)

    def confirm_passport_qr_login(self, passport_qr_url: str, stoken: str, mid: str) -> bool:
        """passport 确认登录（对齐 C++ ConfirmPassportQRLogin）"""
        return self._passport_qr_login(passport_qr_url, stoken, mid, True)

    def check_stoken_valid(self, stoken: str, mid: str) -> bool:
        """
        校验 stoken 是否有效（对齐 C++ CheckStokenValid）

        C++ 在开扫前(pBtstartScreen)就会调用此检查，stoken 失效则直接报
        "登录状态失效，请重新添加账号！" 并中止，根本不会发起扫码请求。
        GET api-takumi.mihoyo.com/auth/api/getCookieAccountInfoBySToken
        Cookie: stoken=...;mid=...  返回 retcode==0 视为有效。
        """
        if not stoken or not mid:
            return False
        cookie = f"stoken={stoken};mid={mid}"
        headers = {"Accept": "application/json", "Cookie": cookie}
        try:
            resp = _safe_get(COOKIE_ACCOUNT_INFO, headers=headers)
            j = resp.json()
            qr_log(f"[check_stoken] response: {j}", LogLevel.DEBUG)
            return j.get("retcode", -1) == 0
        except Exception as e:
            qr_log(f"[check_stoken] 异常: {e}", LogLevel.ERROR)
            return False

    def exchange_v2_to_stoken(self, v2_token: str, uid: str, mid: str) -> Tuple[int, str, str]:
        """带缓存的 v2_ -> 长效 stoken 兑换（同一 token 有效期内只探测一次）。
        用户此前分析已确认：v2 过期时 getGameToken 返回 -100，无法凭空续期；
        passport_qr_login 已支持 stoken/stoken_v2 双试，兑换失败仅警告并继续用原 token 扫。
        缓存避免每张二维码都在扫码热路径白跑三级 getGameToken（约 0.85s）。"""
        now = time.time()
        with self._v2_cache_lock:
            hit = self._v2_cache.get(v2_token)
        if hit and now - hit[3] < 3600:
            qr_log(f"[exchange_v2] 缓存命中(1h内不再探测), retcode={hit[0]}", LogLevel.DEBUG)
            return hit[0], hit[1], hit[2]
        ret, real_token, real_mid = self._exchange_v2_to_stoken_uncached(v2_token, uid, mid)
        with self._v2_cache_lock:
            if len(self._v2_cache) > 16:
                self._v2_cache.clear()
            self._v2_cache[v2_token] = (ret, real_token, real_mid, time.time())
        qr_log(f"[exchange_v2] 结论已缓存(1h): retcode={ret} {'兑换成功' if ret == 0 else '兑换失败，继续用原 token 扫'}", LogLevel.INFO if ret == 0 else LogLevel.WARN)
        return ret, real_token, real_mid

    def _exchange_v2_to_stoken_uncached(self, v2_token: str, uid: str, mid: str) -> Tuple[int, str, str]:
        """把短信登录拿到的 v2_ token 兑换为真正的长效 stoken（对齐 ErYou 2.0.2 登录流程）

        1) GetGameTokenByStoken: GET /auth/api/getGameToken
           Cookie: stoken_v2=<v2_>;mid=<mid>  →  data.game_token
        2) GetStokenByGameToken: POST /account/ma-cn-session/app/getTokenByGameToken
           body: {"account_id": int(uid), "game_token": "<game_token>"}
           →  data.token.token（真正的长效 stoken）、data.user_info.mid

        返回 (retcode, real_stoken, real_mid)。retcode==0 时：real_stoken 可直接用于
        check_stoken / passport 二维码扫码/确认（均用 stoken= cookie），且为长效凭证，
        不受 v2_ 短期 TTL 限制——这正是 ErYou 2.0.2 能扫码、旧版源码/Python 直接拿 v2_ 会 -100 的根因。
        """
        if not v2_token or not mid:
            return -1, "", ""
        # 步骤1：v2_ → game_token
        # 对齐 C++ GetGameTokenByStoken（MhyApi.hpp:196-231）的三级回退：
        #   1) Cookie: stoken_v2=<token>; mid=<mid>   （仅 v2_ 前缀时）
        #   2) Cookie: stoken=<token>; mid=<mid>
        #   3) 查询参数 ?stoken=<token>&mid=<mid>
        # 只试第一级是不够的：实测 v2_ 走 stoken_v2 cookie 会返回 -100，必须逐级回退。
        from urllib.parse import urlencode
        attempts = []
        if v2_token.startswith("v2_"):
            attempts.append(("stoken_v2 cookie", {"Cookie": f"stoken_v2={v2_token}; mid={mid}"}))
        attempts.append(("stoken cookie", {"Cookie": f"stoken={v2_token}; mid={mid}"}))
        attempts.append(("查询参数", {}))

        game_token = ""
        last_ret = -1
        for tag, headers in attempts:
            try:
                url = GAME_TOKEN
                if not headers:
                    url = f"{GAME_TOKEN}?{urlencode({'stoken': v2_token, 'mid': mid})}"
                resp = _safe_get(url, headers=headers)
                j = resp.json()
                ret = j.get("retcode", -1)
                data = j.get("data") or {}
                if ret == 0 and isinstance(data, dict) and "game_token" in data:
                    game_token = data["game_token"]
                    qr_log(f"[exchange_v2] getGameToken 成功（{tag}）", LogLevel.INFO)
                    break
                qr_log(f"[exchange_v2] getGameToken {tag} retcode={ret}", LogLevel.DEBUG)
                if ret != -1:
                    last_ret = ret
            except Exception as e:
                qr_log(f"[exchange_v2] getGameToken {tag} 异常: {e}", LogLevel.WARN)
        if not game_token:
            return last_ret, "", ""

        # 步骤2：game_token → 真正 stoken
        try:
            body = {"account_id": int(uid), "game_token": game_token}
            resp = _safe_post(GAME_TOKEN_STOKEN, json_data=body, headers=get_request_headers())
            j = resp.json()
            if j.get("retcode", -1) != 0 or "data" not in j or "token" not in j["data"]:
                qr_log(f"[exchange_v2] getTokenByGameToken retcode={j.get('retcode')}", LogLevel.DEBUG)
                return j.get("retcode", -1), "", ""
            real_stoken = j["data"]["token"]["token"]
            real_mid = j["data"].get("user_info", {}).get("mid", mid)
            return 0, real_stoken, real_mid
        except Exception as e:
            qr_log(f"[exchange_v2] getTokenByGameToken 异常: {e}", LogLevel.ERROR)
            return -1, "", ""

    # ═══════════════════════════════════════════════════
    # hoyolab / 米游社 扫码登录（新 passport API）
    # ═══════════════════════════════════════════════════
    # 与旧 hk4e-sdk API 的核心区别：
    #   1. 端点变为 passport-api.miyoushe.com
    #   2. 状态名: Created (未扫) / Scanned (已扫) / Confirmed (确认)
    #   3. Confirmed 时 token 通过响应 Set-Cookie 头直接返回 (ltoken_v2/cookie_token)
    #   4. 无需额外 login_ticket → stoken 转换步骤（已对齐 C++ passport mihoyo.com 端点）

    def fetch_hoyolab_qrcode(self) -> Tuple[str, str]:
        """获取米游社扫码登录二维码（对齐 C++ GetLoginQrcodeUrl）

        POST https://passport-api.mihoyo.com/account/ma-cn-passport/app/createQRLogin
        请求头: x-rpc-app_id=dw9y09jqjpxc, x-rpc-device_id（对齐 C++ GetLoginQrcodeUrl）

        Returns: (qrcode_url, ticket)
        - qrcode_url: 用于生成二维码图片的 URL（data["data"]["url"]）
        - ticket: 用于后续轮询查询状态的 ticket（data["data"]["ticket"]）
        """
        headers = {
            "Content-Type": "application/json",
            "x-rpc-app_id": PASSPORT_CPP_APP_ID,
            "x-rpc-device_id": self.device_id,
        }

        try:
            resp = _safe_post(HOYOLAB_QR_CREATE, json_data={}, headers=headers)
            result = resp.json()
            qr_log(f"[hoyolab_qr_create] response: {result}", LogLevel.DEBUG)

            if result.get("retcode", -1) == 0:
                url = result["data"]["url"]
                ticket = result["data"]["ticket"]
                qr_log(f"[hoyolab_qr_create] success! ticket={ticket[:16]}...", LogLevel.DEBUG)
                return url, ticket
            else:
                qr_log(f"[hoyolab_qr_create] failed retcode={result.get('retcode')}: {result.get('message')}", LogLevel.WARN)
                return "", ""
        except Exception as e:
            qr_log(f"[hoyolab_qr_create] 异常: {e}", LogLevel.ERROR)
            return "", ""
    
    def query_hoyolab_qrcode_status(self, ticket: str) -> Tuple[str, str, str, str]:
        """查询米游社扫码登录二维码状态（对齐 C++ GetQRCodeState）

        POST https://passport-api.mihoyo.com/account/ma-cn-passport/app/queryQRLoginStatus
        请求头: x-rpc-app_id=dw9y09jqjpxc, x-rpc-device_id（对齐 C++ GetQRCodeState）

        Returns: (status_name, uid, mid, stoken)
        - status_name: "Created" / "Scanned" / "Confirmed" / "Expired"
        - uid/mid/stoken: 仅 Confirmed 时有值
          - stoken: data["data"]["tokens"][0]["token"]  ← 与 C++ GetQRCodeState 完全一致，
            即后续存入 userinfo.json access_key 的凭证
          - uid:    data["data"]["user_info"]["aid"]
          - mid:    data["data"]["user_info"]["mid"]

        对齐 C++ GetQRCodeState: 任意非0 retcode 直接判定为 Expired（与 C++ 行为一致）。
        """
        headers = {
            "Content-Type": "application/json",
            "x-rpc-app_id": PASSPORT_CPP_APP_ID,
            "x-rpc-device_id": self.device_id,
        }
        data = {"ticket": ticket}

        try:
            resp = _safe_post(HOYOLAB_QR_QUERY, json_data=data, headers=headers)
            result = resp.json()
            qr_log(f"[hoyolab_qr_query] response: {result}", LogLevel.DEBUG)

            # 对齐 C++ GetQRCodeState: if (retcode != 0) return Expired
            retcode = result.get("retcode", -1)
            if retcode != 0:
                msg = result.get("message", "")
                qr_log(f"[hoyolab_qr_query] retcode={retcode} msg={msg} → Expired", LogLevel.WARN)
                return "Expired", "", "", ""

            status = result["data"]["status"]
            qr_log(f"[hoyolab_qr_query] status={status}", LogLevel.DEBUG)

            if status == "Confirmed":
                user_info = result["data"].get("user_info", {})
                tokens = result["data"].get("tokens", [])
                uid = str(user_info.get("aid", ""))
                mid = str(user_info.get("mid", ""))
                # 对齐 C++ GetQRCodeState: tokens[0]["token"] 作为 stoken
                stoken = tokens[0]["token"] if tokens else ""
                qr_log(
                    f"[hoyolab_qr_query] Confirmed! uid={uid}, mid={mid}, "
                    f"stoken={'✓' if stoken else '✗'}",
                    LogLevel.DEBUG
                )
                return "Confirmed", uid, mid, stoken

            elif status == "Scanned":
                return "Scanned", "", "", ""
            elif status == "Created":
                return "Created", "", "", ""
            else:
                qr_log(f"[hoyolab_qr_query] unknown status={status}", LogLevel.WARN)
                return "Expired", "", "", ""

        except Exception as e:
            qr_log(f"[hoyolab_qr_query] 异常: {e}", LogLevel.WARN)
            return "Created", "", "", ""
    

    # ═══════════════════════════════════════════════════════════════
    
    def get_stoken_by_game_token(self, uid: str, game_token: str, ticket: str = "", biz_key: str = "") -> Tuple[int, str, str]:
        """通过game_token获取stoken（已废弃，保留用于回退兼容）。

        该接口 getTokenByGameToken 已被米哈游废弃（返回 -5300）。
        请使用 get_stoken_by_login_ticket() 替代。
        """
        import requests as req

        data = {
            "account_id": int(uid),
            "game_token": game_token
        }

        headers = get_request_headers()

        api_log(f"[get_stoken_by_game_token] uid={uid}", LogLevel.DEBUG)
        api_log(f"[get_stoken_by_game_token] request: {json.dumps(data)}", LogLevel.DEBUG)

        try:
            resp = req.post(GAME_TOKEN_STOKEN, json=data, headers=headers, timeout=10)
            result = resp.json()
            api_log(f"[get_stoken_by_game_token] response: {result}", LogLevel.DEBUG)

            retcode = result.get("retcode", -1)
            if retcode == 0:
                mid = result["data"]["user_info"]["mid"]
                stoken = result["data"]["token"]["token"]
                api_log(f"[get_stoken_by_game_token] success!")
                return 0, mid, stoken
            else:
                api_log(f"[get_stoken_by_game_token] retcode={retcode}, msg={result.get('message', '')}", LogLevel.WARN)
                return retcode, "", ""
        except Exception as e:
            api_log(f"[get_stoken_by_game_token] ex: {e}", LogLevel.ERROR)
            return -1, "", ""

    def get_stoken_by_login_ticket(self, uid: str, login_ticket: str) -> Tuple[int, str, str]:
        """通过 login_ticket 获取 stoken（新版 API，替代已废弃的 getTokenByGameToken）。

        扫码确认后从 hk4e-sdk query 返回的 token 实际是 login_ticket，
        通过 getMultiTokenByLoginTicket 接口可直接兑换 stoken。

        Returns: (retcode, mid, stoken)
        """
        import requests as req

        data = {
            "login_ticket": login_ticket,
            "token_types": [3],
            "uid": uid
        }

        headers = get_request_headers()
        # x-rpc-game_biz: bbs_cn — 通行证/BBS 流程

        api_log(f"[get_stoken_by_login_ticket] uid={uid}", LogLevel.DEBUG)
        api_log(f"[get_stoken_by_login_ticket] request: {json.dumps(data)}", LogLevel.DEBUG)

        try:
            resp = req.post(MULTI_TOKEN, json=data, headers=headers, timeout=10)
            result = resp.json()
            api_log(f"[get_stoken_by_login_ticket] response: {result}", LogLevel.DEBUG)

            retcode = result.get("retcode", -1)
            if retcode == 0:
                mid = result["data"]["user_info"]["mid"]
                stoken = result["data"]["token"]["token"]
                api_log(f"[get_stoken_by_login_ticket] success!")
                return 0, mid, stoken
            else:
                api_log(f"[get_stoken_by_login_ticket] retcode={retcode}, msg={result.get('message', '')}", LogLevel.WARN)
                return retcode, "", ""
        except Exception as e:
            api_log(f"[get_stoken_by_login_ticket] ex: {e}", LogLevel.ERROR)
            return -1, "", ""
    
    def get_game_token_by_stoken(self, stoken: str, mid: str) -> Tuple[int, str]:
        """
        通过stoken获取game_token（参考 C++ GetGameTokenByStoken — 无自定义headers）
        Returns: (retcode, game_token)
        """
        params = {
            "stoken": stoken,
            "mid": mid
        }
        
        # C++ GetGameTokenByStoken 不发送任何自定义 headers，无状态 GET
        try:
            resp = requests.get(GAME_TOKEN, params=params, timeout=10)
            resp.raise_for_status()
            result = resp.json()
            
            if result.get("retcode", -1) == 0:
                return 0, result["data"]["game_token"]
            else:
                return result.get("retcode", -1), ""
        except Exception as e:
            api_log(f"获取game_token异常: {e}", LogLevel.WARN)
            return -1, ""
    
    def get_mys_user_name(self, uid: str) -> str:
        """获取米游社用户名（对齐 C++ getMysUserName — 无自定义headers，无状态GET）"""
        import requests as req

        url = f"{USER_INFO}?uid={uid}"

        # C++ getMysUserName: cpr::Get + {url}?uid={uid}，无任何自定义 headers
        try:
            resp = req.get(url, timeout=10)
            result = resp.json()
            qr_log(f"[get_mys_user_name] response: {result}", LogLevel.DEBUG)

            if result.get("retcode", 0) == 0:
                return result["data"]["user_info"]["nickname"]
            else:
                return ""
        except Exception as e:
            qr_log(f"获取用户名异常: {e}", LogLevel.WARN)
            return ""
    
    # ========== 短信登录 ==========
    
    def send_sms_code(self, phone: str, aigis: str = "") -> Tuple[int, str, Dict[str, Any]]:
        """
        发送短信验证码

        Args:
            phone: 手机号 (如 13800138000 或 +8613800138000)
            aigis: 通过人机验证后构建的 X-Rpc-Aigis 头（session_id;base64(验证结果)），
                   首次请求留空；当服务端返回 -3101 要求验证时，前端完成验证后再带此参数重试。
        Returns: (retcode, message, extra_data)
            retcode == 0        -> message 为 action_type，extra_data 为空
            retcode == -3101    -> extra_data 含 geetest 字段，需要人机验证
            retcode == SMS_TRANSPORT_ERROR / SMS_INVALID_RESPONSE -> 结果未知/响应异常
        """
        global _last_sms_send_time

        if not aigis:
            current_time = time.time()
            if current_time - _last_sms_send_time < SMS_COOLDOWN_SECONDS:
                remaining = int(SMS_COOLDOWN_SECONDS - (current_time - _last_sms_send_time))
                api_log(f"[send_sms_code] 发送过于频繁，请等待 {remaining} 秒后再试", LogLevel.WARN)
                return -3002, f"发送过于频繁，请等待 {remaining} 秒后再试", {}
            _last_sms_send_time = current_time

        import requests as req

        # 提取纯手机号（去掉+86前缀）
        clean_phone = phone
        if clean_phone.startswith("+86"):
            clean_phone = clean_phone[3:]
        elif clean_phone.startswith("86"):
            clean_phone = clean_phone[2:]

        # RSA加密手机号和区号（新版API两者都需要加密）
        encrypted_phone = self._rsa_encrypt(clean_phone)
        encrypted_area_code = self._rsa_encrypt("+86")

        body_data = {
            "area_code": encrypted_area_code,
            "mobile": encrypted_phone
        }
        body_str = json.dumps(body_data, separators=(',', ':'))
        
        # 对齐 C++ 版：游戏客户端风格请求头 + DS 签名
        lifecycle_id = str(uuid.uuid4())
        headers = get_sms_request_headers(lifecycle_id)
        headers["Content-Length"] = str(len(body_str))
        headers["DS"] = generate_ds(body_str, "")
        if aigis:
            headers["X-Rpc-Aigis"] = aigis

        api_log(f"[send_sms_code] 发送请求到: {SMS_CREATE}" + (" (带Aigis)" if aigis else ""), LogLevel.DEBUG)

        try:
            resp = req.post(SMS_CREATE, data=body_str.encode(), headers=headers, timeout=10)
            if resp.status_code != 200 or not resp.text:
                api_log(f"[send_sms_code] 传输层异常 http={resp.status_code}", LogLevel.ERROR)
                return SMS_TRANSPORT_ERROR, "请求结果未知（HTTP %d），请勿重复发送，稍后查看手机是否收到短信。" % resp.status_code, {}
            result = resp.json()
            api_log(f"[send_sms_code] response: {result}", LogLevel.DEBUG)

            # 捕获服务端下发的人机验证参数（位于 X-Rpc-Aigis 响应头）
            aigis_header = resp.headers.get("X-Rpc-Aigis", "")
            retcode = result.get("retcode", -1)

            if retcode == 0:
                action_type = result.get("data", {}).get("action_type", "")
                return 0, action_type, {}
            if retcode == -3101 and aigis_header:
                try:
                    aigis_json = json.loads(aigis_header)
                    captcha_json = json.loads(aigis_json.get("data", "{}"))
                    geetest = {
                        "session_id": aigis_json.get("session_id", ""),
                        "mmt_type": aigis_json.get("mmt_type", 0),
                        "gt": captcha_json.get("gt", ""),
                        "challenge": captcha_json.get("challenge", ""),
                        "use_v4": captcha_json.get("use_v4", False),
                        "risk_type": captcha_json.get("risk_type", ""),
                    }
                    # 对齐 C++ ParseMhySmsResponse：session_id、mmt_type==1、gt 均有效才进入极验
                    if geetest["session_id"] and geetest["gt"] and geetest["mmt_type"] == 1:
                        return -3101, "需要进行人机验证", geetest
                except Exception as e:
                    api_log(f"[send_sms_code] 解析 X-Rpc-Aigis 失败: {e}", LogLevel.ERROR)
                return SMS_INVALID_RESPONSE, "服务端要求人机验证但未返回有效参数，请稍后重试。", {}
            if retcode == -3008:
                return -3008, "手机号格式错误，请检查后重试。", {}
            if retcode == -3006:
                return -3006, "请求过于频繁，请稍后再试。", {}
            return retcode, result.get("message", ""), {}
        except (ValueError, json.JSONDecodeError) as e:
            api_log(f"[send_sms_code] 响应解析失败: {e}", LogLevel.ERROR)
            return SMS_INVALID_RESPONSE, "服务端响应格式异常，暂不发送，详见日志。", {}
        except Exception as e:
            api_log(f"[send_sms_code] exception: {e}", LogLevel.ERROR)
            return SMS_TRANSPORT_ERROR, f"请求失败: {e}", {}
    
    def login_by_sms(self, phone: str, captcha: str, action_type: str = "", aigis: str = "") -> Tuple[int, str, str, str]:
        """
        短信验证码登录
        Args:
            phone: 手机号
            captcha: 短信验证码
            action_type: 申请验证码时返回的 action_type
            aigis: 人机验证后构建的 X-Rpc-Aigis 头（可选）
        Returns: (retcode, v2_token, uid, mid)
            retcode == 0 -> 成功
            retcode == SMS_TRANSPORT_ERROR / SMS_INVALID_RESPONSE -> 结果未知/响应异常
        """
        import requests as req

        # 提取纯手机号
        clean_phone = phone
        if clean_phone.startswith("+86"):
            clean_phone = clean_phone[3:]
        elif clean_phone.startswith("86"):
            clean_phone = clean_phone[2:]

        # RSA加密手机号和区号（新版API两者都需要加密）
        encrypted_phone = self._rsa_encrypt(clean_phone)
        encrypted_area_code = self._rsa_encrypt("+86")

        body_data = {
            "area_code": encrypted_area_code,
            "action_type": action_type,
            "captcha": captcha,
            "mobile": encrypted_phone
        }
        body_str = json.dumps(body_data, separators=(',', ':'))
        
        # 对齐 C++ 版：游戏客户端风格请求头 + DS 签名
        lifecycle_id = str(uuid.uuid4())
        headers = get_sms_request_headers(lifecycle_id)
        headers["Content-Length"] = str(len(body_str))
        headers["DS"] = generate_ds(body_str, "")
        if aigis:
            headers["X-Rpc-Aigis"] = aigis

        api_log(f"[login_by_sms] 发送请求到: {SMS_LOGIN}" + (" (带Aigis)" if aigis else ""), LogLevel.DEBUG)

        try:
            resp = req.post(SMS_LOGIN, data=body_str.encode(), headers=headers, timeout=10)
            if resp.status_code != 200 or not resp.text:
                api_log(f"[login_by_sms] 传输层异常 http={resp.status_code}", LogLevel.ERROR)
                return SMS_TRANSPORT_ERROR, "", "", ""
            result = resp.json()
            api_log(f"[login_by_sms] response: {result}", LogLevel.DEBUG)

            retcode = result.get("retcode", -1)
            if retcode == 0:
                try:
                    data = result["data"]
                    v2_token = data["token"]["token"]
                    uid = str(data["user_info"]["aid"])
                    mid = data["user_info"]["mid"]
                    # 兑换 v2_ → 真正长效 stoken（对齐 ErYou 2.0.2：GetGameTokenByStoken + GetStokenByGameToken）
                    # 否则直接用 v2_ 去打 check_stoken / passport 扫码会被 -100 拒绝。
                    ec, real_stoken, real_mid = self.exchange_v2_to_stoken(v2_token, uid, mid)
                    if ec == 0 and real_stoken:
                        qr_log("[login_by_sms] v2_ 已兑换为长效 stoken", LogLevel.INFO)
                        return 0, real_stoken, uid, real_mid
                    qr_log("[login_by_sms] v2_ 兑换失败，回退使用原始 v2_ token", LogLevel.WARN)
                    return 0, v2_token, uid, mid
                except (KeyError, TypeError) as e:
                    api_log(f"[login_by_sms] 成功响应缺字段: {e}", LogLevel.ERROR)
                    return SMS_INVALID_RESPONSE, "", "", ""
            if retcode == -3205:
                return -3205, "", "", ""
            return retcode, "", "", ""
        except (ValueError, json.JSONDecodeError) as e:
            api_log(f"[login_by_sms] 响应解析失败: {e}", LogLevel.ERROR)
            return SMS_INVALID_RESPONSE, "", "", ""
        except Exception as e:
            api_log(f"[login_by_sms] exception: {e}", LogLevel.ERROR)
            return SMS_TRANSPORT_ERROR, "", "", ""
    
    def _rsa_encrypt(self, data: str) -> str:
        """RSA加密（复用模块级函数）"""
        return rsa_encrypt(data)
    
    # ========== 崩坏3 BiliBili 专用 ==========
    
    def bh3_external_login(self, uid: str, access_key: str) -> Tuple[int, str, str, str]:
        """
        崩坏3 BiliBili 外部登录
        Returns: (retcode, open_id, combo_token, combo_id)
        """
        body_data = json.dumps({
            "access_key": access_key,
            "uid": int(uid)
        })
        
        body = {
            "device": "0000000000000000",
            "app_id": 1,
            "channel_id": 14,
            "data": body_data
        }
        
        # 签名
        param_str = "&".join([f"{k}={v}" for k, v in body.items() if k != "sign"])
        sign_key = "0ebc517adb1b62c6b408df153331f9aa"
        body["sign"] = hmac_sha256(sign_key, param_str)
        
        headers = {
            "Content-Type": "application/json"
        }
        
        try:
            resp = requests.post(BH3_V2_LOGIN, json=body, headers=headers, timeout=10)
            resp.raise_for_status()
            result = resp.json()
            
            if result.get("retcode", -1) == 0:
                return (
                    0,
                    result["data"]["open_id"],
                    result["data"]["combo_token"],
                    result["data"]["combo_id"]
                )
            else:
                return result.get("retcode", -1), "", "", ""
        except Exception as e:
            api_log(f"BH3外部登录异常: {e}", LogLevel.ERROR)
            return -1, "", "", ""
    
    def bh3_qrcode_scan(self, ticket: str) -> bool:
        """崩坏3 扫码"""
        body = {
            "app_id": "1",
            "device": "0000000000000000",
            "ticket": ticket,
            "ts": int(time.time())
        }
        
        headers = {
            "Content-Type": "application/json"
        }
        
        try:
            resp = requests.post(BH3_QRCODE_SCAN, json=body, headers=headers, timeout=10)
            resp.raise_for_status()
            result = resp.json()
            return result.get("retcode", -1) == 0
        except Exception as e:
            qr_log(f"BH3扫码异常: {e}", LogLevel.ERROR)
            return False
    
    def bh3_qrcode_confirm(self, ticket: str, uid: str, access_key: str, name: str) -> ScanRet:
        """崩坏3 确认登录"""
        code, open_id, combo_token, combo_id = self.bh3_external_login(uid, access_key)
        
        if code != 0:
            return ScanRet.FAILURE_2
        
        raw = {
            "heartbeat": False,
            "open_id": open_id,
            "device_id": "0000000000000000",
            "app_id": "1",
            "channel_id": "14",
            "combo_token": combo_token,
            "asterisk_name": name,
            "combo_id": combo_id,
            "account_type": "2"
        }
        
        ext = {
            "data": {
                "accountType": "2",
                "accountID": "",
                "c": open_id,
                "accountToken": combo_token,
                "dispatch": "https://sg-hs4-api.hovipatch.net"
            }
        }
        
        post_body = {
            "device": "0000000000000000",
            "app_id": 1,
            "ts": int(time.time()),
            "ticket": ticket,
            "payload": {
                "proto": "Combo",
                "raw": json.dumps(raw),
                "ext": json.dumps(ext)
            }
        }
        
        headers = {
            "Content-Type": "application/json"
        }
        
        try:
            resp = requests.post(BH3_QRCODE_CONFIRM, json=post_body, headers=headers, timeout=10)
            resp.raise_for_status()
            result = resp.json()
            
            if result.get("retcode", -1) == 0:
                return ScanRet.SUCCESS
            else:
                return ScanRet.FAILURE_2
        except Exception as e:
            qr_log(f"BH3确认登录异常: {e}", LogLevel.ERROR)
            return ScanRet.FAILURE_2
    
    def parse_qrcode_url(self, url: str) -> Tuple[str, str]:
        """
        解析二维码URL，提取ticket和game_type
        Returns: (ticket, game_type_prefix)
        """
        try:
            # URL格式: https://hk4e-sdk.mihoyo.com/...ticket=xxx...
            if "ticket=" in url:
                ticket = url.split("ticket=")[-1][:24]  # 取ticket
                
                # 判断游戏类型
                if "hkrpg" in url or "SR" in url:
                    return ticket, "hkrpg"
                elif "zzz" in url or "PJSH" in url:
                    return ticket, "zzz"
                elif "bh3" in url:
                    return ticket, "bh3"
                elif "genshin" in url or "hk4e" in url:
                    return ticket, "genshin"
                
                return ticket, ""
            return "", ""
        except Exception as e:
            api_log(f"解析二维码URL异常: {e}", LogLevel.WARN)
            return "", ""


def app_id_for(game_type: GameType) -> int:
    """game → app_id 映射（对齐 Rust api.rs::app_id_for）。

    旧版在二维码 URL 缺 app_id 时无条件兜底 return 1（崩坏3），
    导致 game=4 却带 app_id=1 打 hk4e 端点 → 服务端 -104。
    兜底必须按 game 走，保证端点与 app_id 一致。
    """
    mapping = {
        GameType.Honkai3: 1,
        GameType.Genshin: 4,
        GameType.HonkaiStarRail: 8,
        GameType.PJSH: 8,
        GameType.ZenlessZoneZero: 12,
        GameType.HYG: 13,
        GameType.TearsOfThemis: 2,
        GameType.Honkai3_BiliBili: 1,
    }
    return mapping.get(game_type, 2)

def url_param(url: str, key: str) -> str:
    """从 URL 查询串取参数值（含 # 终止）。对齐 Rust models.rs::url_param。"""
    needle = key + "="
    begin = url.find(needle)
    if begin < 0:
        return ""
    value_begin = begin + len(needle)
    end = len(url)
    for term in ("&", "#"):
        idx = url.find(term, value_begin)
        if idx != -1:
            end = idx
            break
    return url[value_begin:end]


def ticket_from_url(url: str) -> str:
    """ticket = URL ticket 参数（取前 24 字符），否则末尾 24 字符。对齐 Rust ticket_from_url。"""
    t = url_param(url, "ticket")
    if t:
        return t[:24]
    return url[-24:] if len(url) >= 24 else ""


def biz_key_from_url(url: str) -> str:
    """新游戏（星布谷地 hyg_cn）用 biz_key 区分扫码端点。对齐 Rust biz_key_from_url。"""
    return url_param(url, "biz_key")


def qr_summary(url: str) -> str:
    """日志脱敏摘要：只打参数名 + ticket 前 8 位，避免整条凭证进日志。对齐 Rust scanner.rs::qr_summary。"""
    import re as _re
    params = []
    # 对齐 Rust：按 ?/&/# 切分后跳过第一段（URL 主体），只留参数名
    for part in _re.split(r"[?&#]", url)[1:]:
        if not part:
            continue
        key = part.split("=", 1)[0]
        if key:
            params.append(key)
    t = url_param(url, "ticket")
    hint = t[:8] if t else "无"
    return f"len={len(url)}, params=[{','.join(params)}], ticket前8位={hint}"


def is_game_login_qr(url: str) -> bool:
    """硬门槛：真正的米哈游游戏登录码必须同时带 app_id 与 ticket 参数。

    活动页/抽奖/关注二维码 URL 里常含 hk4e/genshin 字样，会被关键词兜底
    误判成原神码——这正是 -104 的根因（app_id 与端点不匹配）。
    对齐 Rust scanner.rs::process_qr 的硬门槛，必须在派发前挡掉。
    """
    return bool(url_param(url, "app_id")) and bool(url_param(url, "ticket"))


def app_id_from_url(url: str, game: GameType) -> int:
    """从 URL 精确读取 app_id，兜底用 app_id_for(game)。

    旧版无条件 return 1（崩坏3）导致 game=4(原神) 却带 app_id=1 打 hk4e 端点
    → 服务端 -104。对齐 Rust scanner.rs::app_id_from_url。
    """
    raw = url_param(url, "app_id")
    if raw.isdigit():
        app_id = int(raw)
        if app_id > 0:
            return app_id
    return app_id_for(game)


def get_game_type_from_url(url: str) -> Tuple[GameType, int]:
    """根据 URL 判断游戏类型与 app_id（对齐 Rust models.rs::game_from_url）

    优先信任 URL 里明确的 app_id 参数（官服 game id 与 app_id 一致），
    新游戏上线时无需再猜关键词或固定位置。回退才用 offset 79 / 关键词。

    Returns: (GameType, app_id)
    """
    # 1) 优先读 URL 的 app_id 参数
    raw_id = url_param(url, "app_id")
    if raw_id.isdigit():
        app_id = int(raw_id)
        if app_id > 0:
            try:
                return GameType(app_id), app_id
            except ValueError:
                # 未知 app_id（新游戏尚未加入枚举）：交给下面关键词兜底判断 game，
                # 但 app_id 仍保留 URL 值，确保端点与 app_id 一致。
                pass

    if len(url) >= 82:
        offset_79 = url[79:82]
        game_mappings = {
            "8F3": GameType.Honkai3,
            "9E&": GameType.Genshin,
            "8F%": GameType.HonkaiStarRail,
            "%BA": GameType.ZenlessZoneZero,
        }
        if offset_79 in game_mappings:
            game = game_mappings[offset_79]
            return game, app_id_from_url(url, game)

    lower = url.lower()
    if "hkrpg" in lower or "starrail" in lower or "/sr/" in lower:
        game = GameType.HonkaiStarRail
    elif "zzz" in lower or "nap" in lower or "zenless" in lower:
        game = GameType.ZenlessZoneZero
    elif "bh3" in lower or "honkai3" in lower:
        game = GameType.Honkai3
    elif "genshin" in lower or "hk4e" in lower:
        game = GameType.Genshin
    elif "hyg" in lower or "hyg_cn" in lower:
        game = GameType.HYG
    else:
        return GameType.UNKNOW, 0

    return game, app_id_from_url(url, game)

