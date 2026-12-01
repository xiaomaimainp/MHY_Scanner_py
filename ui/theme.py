"""绘制辅助：统一字体、状态灯、头像与小图标。

不再提供全局样式表（QSS）；各控件只从这里取函数与显示用的颜色常量。
"""
from PyQt6.QtCore import QPointF, QRectF, QSize, Qt
from PyQt6.QtGui import (
    QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap, QPolygonF,
)

# 控件文字/边框显示色（不是主题方案，仅用于各处绘制与内联样式）
BG = "#f4f5f7"
SURFACE = "#ffffff"
SURFACE_SUBTLE = "#fafbfc"
BORDER = "#e3e6ea"
BORDER_STRONG = "#d3d8de"
TEXT = "#17191c"
TEXT_MUTED = "#5b6169"
TEXT_SUBTLE = "#8b9199"
ACCENT = "#5e6ad2"
ACCENT_SOFT = "#eceefb"
HOVER_SOFT = "#f2f4f7"
DANGER = "#d92d20"
DANGER_SOFT = "#fee4e2"
SUCCESS = "#15803d"
INFO = "#1976d2"
WARNING = "#b54708"

FONT_FAMILY = "Microsoft YaHei"
FONT_FAMILY_NUM = "Consolas"
FS_CAPTION = 10
FS_LABEL = 11
FS_BODY = 12
FS_TITLE = 13
FS_DISPLAY = 14


def app_font(size: int = FS_BODY, bold: bool = False, family: str = FONT_FAMILY) -> QFont:
    """统一构造应用字体：明确字体族 + px 字号 + 字重。"""
    font = QFont(family)
    font.setPixelSize(size)
    font.setBold(bold)
    return font


AVATAR_SIZE = 72

# 开播状态：绿=直播中，红=未开播，黄=未查询。state -> (文案, 底色, 字色, 圆点色)
STATUS_STYLES = {
    "live": ("直播中", "#dcfce7", "#15803d", "#22c55e"),
    "offline": ("未开播", "#fee4e2", "#b42318", "#ef4444"),
    "unknown": ("未查询", "#fef0c7", "#b54708", "#f59e0b"),
}


def chip_html(state: str) -> str:
    """状态灯文案（圆点用亮色，文字用深色）。"""
    text, _, fg, dot = STATUS_STYLES.get(state, STATUS_STYLES["unknown"])
    return f"<span style='color:{fg}'><span style='color:{dot}'>●</span> {text}</span>"


_ROUND_PIXMAP_CACHE: dict = {}
_ROUND_PIXMAP_CACHE_MAX = 256


def round_pixmap(pix: QPixmap, size: int, radius: int) -> QPixmap:
    """裁成 size×size 圆角图（等比铺满后居中裁切）。结果按 (cacheKey,size,radius) 缓存。"""
    key = (pix.cacheKey(), size, radius)
    cached = _ROUND_PIXMAP_CACHE.get(key)
    if cached is not None and not cached.isNull():
        return cached
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, size, size), radius, radius)
    painter.setClipPath(path)
    scaled = pix.scaled(
        size, size,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    painter.drawPixmap((size - scaled.width()) // 2, (size - scaled.height()) // 2, scaled)
    painter.end()
    if len(_ROUND_PIXMAP_CACHE) >= _ROUND_PIXMAP_CACHE_MAX:
        _ROUND_PIXMAP_CACHE.clear()
    _ROUND_PIXMAP_CACHE[key] = out
    return out


def platform_pixmap(is_bili: bool, size: int = AVATAR_SIZE) -> QPixmap:
    """平台默认头像：官方 logo 资源 + 品牌色底。"""
    from pathlib import Path

    icon_dir = Path(__file__).resolve().parent / "icons"
    logo = QPixmap(str(icon_dir / ("bilibili.png" if is_bili else "douyin.png")))

    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.setPen(Qt.PenStyle.NoPen)
    radius = max(6, size // 6)
    painter.setBrush(QColor("#e5f6fd" if is_bili else "#161823"))
    painter.drawRoundedRect(QRectF(0, 0, size, size).adjusted(0.5, 0.5, -0.5, -0.5),
                            radius, radius)
    if not logo.isNull():
        target = int(size * 0.68)
        scaled = logo.scaled(
            target, target,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        painter.drawPixmap((size - scaled.width()) // 2, (size - scaled.height()) // 2, scaled)
    painter.end()
    return pix


def glyph_pixmap(kind: str, color: str, size: int = 16) -> QPixmap:
    """手绘小图标：screen / play / stop / close / refresh 等。"""
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    s = float(size)
    col = QColor(color)

    if kind in ("play", "stop"):
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        if kind == "play":
            painter.drawPolygon(QPolygonF([
                QPointF(s * 0.32, s * 0.22),
                QPointF(s * 0.80, s * 0.50),
                QPointF(s * 0.32, s * 0.78),
            ]))
        else:
            painter.drawRoundedRect(QRectF(s * 0.28, s * 0.28, s * 0.44, s * 0.44), 1.5, 1.5)
    else:
        pen = QPen(col)
        pen.setWidthF(max(1.3, s / 11.0))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if kind == "screen":
            painter.drawRoundedRect(QRectF(s * 0.12, s * 0.18, s * 0.76, s * 0.50), 2, 2)
            painter.drawLine(QPointF(s * 0.34, s * 0.82), QPointF(s * 0.66, s * 0.82))
            painter.drawLine(QPointF(s * 0.50, s * 0.68), QPointF(s * 0.50, s * 0.82))
        elif kind == "check":
            painter.drawPolyline(QPolygonF([
                QPointF(s * 0.20, s * 0.54),
                QPointF(s * 0.42, s * 0.74),
                QPointF(s * 0.80, s * 0.28),
            ]))
        elif kind == "close":
            painter.drawLine(QPointF(s * 0.30, s * 0.30), QPointF(s * 0.70, s * 0.70))
            painter.drawLine(QPointF(s * 0.70, s * 0.30), QPointF(s * 0.30, s * 0.70))
        elif kind == "refresh":
            # 顺时针回转箭头：缺口在右侧，箭头在右上方指向右下
            import math

            r = s * 0.30
            cx = cy = s * 0.5
            start_deg, span_deg = -28, -304   # 负跨度 = 顺时针
            painter.drawArc(
                QRectF(cx - r, cy - r, 2 * r, 2 * r),
                int(start_deg * 16), int(span_deg * 16),
            )
            end_deg = start_deg + span_deg
            a = math.radians(end_deg)
            px, py = cx + r * math.cos(a), cy - r * math.sin(a)
            tx, ty = math.sin(a), math.cos(a)
            nx, ny = -ty, tx
            ln = s * 0.22
            painter.setBrush(col)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawPolygon(QPolygonF([
                QPointF(px + tx * ln * 1.25, py + ty * ln * 1.25),
                QPointF(px + nx * ln, py + ny * ln),
                QPointF(px - nx * ln, py - ny * ln),
            ]))
            painter.setBrush(Qt.BrushStyle.NoBrush)

    painter.end()
    return pix


def glyph(kind: str, color: str, size: int = 16) -> QIcon:
    """QIcon 版本：按 2 倍像素绘制再降采样，小尺寸下边缘更干净。"""
    pix = glyph_pixmap(kind, color, size * 2)
    pix.setDevicePixelRatio(2.0)
    return QIcon(pix)


def icon_size(size: int = 15) -> QSize:
    return QSize(size, size)
