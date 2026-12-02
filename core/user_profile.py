"""读取用户自己的平台账号信息：头像 / 用户ID / 平台编号。

纯读取接口，不依赖 WebEngine；失败时返回 ok=False 与错误原因。
"""
import requests

from core.config import ConfigManager
from core.logger import platform_log, LogLevel

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/146.0.0.0 Safari/537.36"
)


def _saved_cookie(platform: int) -> str:
    cfg = ConfigManager().config
    return (cfg.douyin_cookie if platform == 0 else cfg.bilibili_cookie) or ""


def _fetch_bilibili(cookie: str) -> dict:
    resp = requests.get(
        "https://api.bilibili.com/x/space/myinfo",
        headers={"Cookie": cookie, "User-Agent": UA, "Referer": "https://www.bilibili.com/"},
        timeout=10,
    )
    data = resp.json()
    if data.get("code") != 0:
        return {"ok": False, "error": data.get("message") or "接口返回错误"}
    info = data.get("data") or {}
    mid = str(info.get("mid") or "")
    return {
        "ok": True,
        "name": info.get("name") or "",
        "id": mid,
        "number": mid,  # B站没有自定义号，编号与 UID 一致
        "avatar": info.get("face") or "",
    }


def _fetch_douyin(cookie: str) -> dict:
    resp = requests.get(
        "https://www.douyin.com/aweme/v1/web/user/profile/self/",
        params={
            "device_platform": "webapp",
            "aid": "6383",
            "channel": "channel_pc_web",
            "pc_client_type": "1",
            "version_code": "170400",
            "version_name": "17.4.0",
        },
        headers={"Cookie": cookie, "User-Agent": UA, "Referer": "https://www.douyin.com/"},
        timeout=10,
    )
    data = resp.json()
    user = data.get("user") or {}
    if not user or data.get("status_code") not in (None, 0):
        return {"ok": False, "error": "未获取到登录用户，请重新登录抖音"}
    avatar = (
        user.get("avatar_larger")
        or user.get("avatar_medium")
        or user.get("avatar_thumb")
        or {}
    )
    urls = avatar.get("url_list") or []
    return {
        "ok": True,
        "name": user.get("nickname") or "",
        "id": str(user.get("uid") or ""),
        "number": user.get("unique_id") or "",  # 抖音号
        "sec_uid": user.get("sec_uid") or "",
        "avatar": urls[0] if urls else "",
    }


def fetch_profile(platform: int) -> dict:
    """platform: 0=抖音, 1=B站。"""
    name = "抖音" if platform == 0 else "B站"
    cookie = _saved_cookie(platform)
    if not cookie.strip():
        platform_log(f"获取{name}账号信息失败：未保存登录 Cookie", LogLevel.WARN)
        return {"ok": False, "error": "未保存该平台登录 Cookie，请先刷新 Cookie"}
    try:
        profile = _fetch_douyin(cookie) if platform == 0 else _fetch_bilibili(cookie)
        if profile.get("ok"):
            platform_log(f"获取{name}账号信息成功：昵称={profile.get('name')}, "
                         f"ID={profile.get('id')}, 编号={profile.get('number')}", LogLevel.INFO)
        else:
            platform_log(f"获取{name}账号信息失败：{profile.get('error')}", LogLevel.WARN)
        return profile
    except Exception as e:
        platform_log(f"获取{name}账号信息异常: {e}", LogLevel.ERROR)
        return {"ok": False, "error": f"获取账号信息失败: {e}"}
