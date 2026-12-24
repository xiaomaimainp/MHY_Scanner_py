"""
二维码扫描模块
支持屏幕扫描和直播流扫描
"""
import os
import re
import time
import shutil
import subprocess
import traceback
import queue
from collections import deque
import threading
import cv2
import numpy as np
from typing import Optional, Callable, Tuple
from PyQt6.QtCore import QThread, pyqtSignal
import mss
from api import (
    GameType, ServerType, get_game_type_from_url,
    is_game_login_qr, ticket_from_url, qr_summary, app_id_from_url,
)
from core.logger import scanner_log, info, debug, error, LogLevel

# 调试开关：是否保存最新截图
DEBUG_SAVE_SCREENSHOT = False

# 优先使用 pyzbar（检测能力更强），降级使用 OpenCV
try:
    from pyzbar.pyzbar import decode as qr_decode
    from pyzbar.pyzbar import ZBarSymbol
    USE_PYZBAR = True
    info("[ScreenScanner] 使用 pyzbar 进行二维码检测")
except ImportError:
    USE_PYZBAR = False
    info("[ScreenScanner] pyzbar 未安装，使用 OpenCV 进行二维码检测")


# 首选 ZXing-C++（Python wheel，实测 1280x720 灰度 2.3-3.1ms，原生多码）
try:
    import zxingcpp
    USE_ZXINGCPP = True
    ENGINE_NAME = 'zxingcpp'
    info('[StreamScanner] 使用 zxingcpp 快路径')
except ImportError:
    zxingcpp = None
    USE_ZXINGCPP = False
    ENGINE_NAME = 'pyzbar'

# WeChatQRCode CNN 后台兜底（懒加载模型，绝不进快路径）
try:
    _ = cv2.wechat_qrcode.WeChatQRCode
    USE_WECHAT_QR = True
except Exception:
    USE_WECHAT_QR = False
_WECHAT_DETECTOR = None

def _to_gray2d(img: np.ndarray) -> np.ndarray:
    """归一化任意输入为 2D 灰度（ffmpeg gray 输出 (h,w,1) 是 3D，不能直接当 2D）。"""
    if img.ndim == 2:
        return img
    if img.ndim == 3:
        if img.shape[2] == 1:
            return img[:, :, 0]
        if img.shape[2] == 3:
            return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        if img.shape[2] == 4:
            return cv2.cvtColor(img, cv2.COLOR_BGRA2GRAY)
    return img


class ScreenScanner(QThread):
    """
    屏幕二维码扫描器
    持续监控屏幕，检测并解析二维码
    """
    qrcode_detected = pyqtSignal(str)            # 检测到二维码URL
    qrcode_game_detected = pyqtSignal(str, int, int)  # (url, game_type_val, app_id) — C++ 风格验证通过
    scan_finished = pyqtSignal(bool)              # 扫描完成
    scan_error = pyqtSignal(str)                  # 发生错误（对齐 C++ 信号名）
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self._running = False
        self._last_ticket = ""       # C++ 风格: lastTicket，防重复
        self._used_tickets = set()   # 辅助防重复

        # OpenCV 二维码检测器（备用）
        self.detector = cv2.QRCodeDetector()

        # 调试：截图计数器（用于定期刷新）
        self._debug_counter = 0
    
    def stop(self):
        """停止扫描"""
        self._running = False
    
    def run(self):
        """开始扫描"""
        self._running = True
        self._last_ticket = ""  # 重置上次ticket
        scanner_log("扫描线程已启动")

        with mss.mss() as sct:
            frame_count = 0
            last_debug_print = 0
            screenshot_ok = False
            consecutive_failures = 0

            next_frame_at = 0.0
            while self._running:
                now = time.monotonic()
                if now < next_frame_at:
                    time.sleep(next_frame_at - now)
                next_frame_at = time.monotonic() + 0.05
                try:
                    # 直接用 mss 公开的 monitors 属性取主显示器。
                    # 不要置 sct._monitors = None / []：老版本 mss 在 _monitors 为 None 时
                    # 直接 self._monitors.append(...) 会触发 AttributeError，
                    # 置 [] 则不会触发重新枚举、导致 monitors[1] 索引越界。
                    monitor = sct.monitors[1]
                    monitor = {
                        "left": int(monitor["left"]),
                        "top": int(monitor["top"]),
                        "width": int(monitor["width"]),
                        "height": int(monitor["height"]),
                    }
                    # 截取屏幕
                    screenshot = sct.grab(monitor)
                    consecutive_failures = 0

                    # 转换为OpenCV格式并缩放到1280x720（与C++项目一致）
                    img = np.array(screenshot)
                    img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
                    h, w = img.shape[:2]

                    # 调试：保存最新截图（每5帧覆盖更新，加速调试）
                    if DEBUG_SAVE_SCREENSHOT:
                        self._debug_counter += 1
                        if self._debug_counter % 5 == 0:
                            screenshot_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "screenshot")
                            os.makedirs(screenshot_dir, exist_ok=True)
                            debug_path = os.path.join(screenshot_dir, "debug_screenshot.png")
                            
                            success = cv2.imwrite(debug_path, img)
                            scanner_log(f"调试截图已保存: {debug_path} (success={success})", LogLevel.DEBUG)

                    if not screenshot_ok:
                        scanner_log(f"截图正常 (图像={w}x{h}, shape={img.shape})")
                        screenshot_ok = True
                    
                    scale_w = 1280 / w if w > 1280 else 1.0
                    scale_h = 720 / h if h > 720 else 1.0
                    scale = min(scale_w, scale_h)
                    if scale != 1.0:
                        img = cv2.resize(img, (int(w * scale), int(h * scale)))

                    # 检测并解码二维码
                    qr_data = self._detect_qr(img)
                    frame_count += 1

                    # 每30帧打印一次状态，帮助诊断
                    if frame_count - last_debug_print >= 30:
                        qr_status = "已检测" if qr_data else "无"
                        scanner_log(f"扫描中... (帧数={frame_count}, 图像={w}x{h}, 二维码={qr_status})", LogLevel.DEBUG)
                        last_debug_print = frame_count

                    # 二维码验证（对齐 Rust scanner.rs::process_qr）：
                    # 1) 长度 >= 85；2) 硬门槛 app_id + ticket 必须同时存在；
                    # 3) app_id 用 URL 值，兜底 app_id_for(game)，不再无条件 return 1。
                    if qr_data and len(qr_data) >= 85:
                        if not is_game_login_qr(qr_data):
                            scanner_log(
                                f"忽略非游戏登录码(缺 app_id/ticket): {qr_summary(qr_data)}",
                                LogLevel.DEBUG,
                            )
                            continue
                        game_type, _ = get_game_type_from_url(qr_data)
                        if game_type == GameType.UNKNOW:
                            scanner_log(
                                f"忽略未知游戏二维码: {qr_summary(qr_data)}",
                                LogLevel.DEBUG,
                            )
                            continue

                        ticket = ticket_from_url(qr_data)
                        if not ticket or ticket == self._last_ticket:
                            continue
                        self._last_ticket = ticket

                        app_id = app_id_from_url(qr_data, game_type)
                        scanner_log(
                            f"检测到游戏二维码 (帧数={frame_count}, 类型={game_type.name}, "
                            f"app_id={app_id}, {qr_summary(qr_data)})"
                        )
                        self.qrcode_game_detected.emit(qr_data, int(game_type), app_id)
                        self.qrcode_detected.emit(qr_data)   # 兼容旧信号

                except Exception as e:
                    consecutive_failures += 1
                    # 只在连续失败的第 1 次提示，避免报错刷屏
                    if consecutive_failures == 1:
                        error(f"截图异常: {e}\n{traceback.format_exc()}")
                        self.scan_error.emit(str(e))
                    # 失败后稍作等待，给系统/显示器恢复时间，避免空转死循环
                    time.sleep(1.0)

        scanner_log("扫描线程已退出")
        self.scan_finished.emit(True)
    
    def reset_last_ticket(self):
        """重置上一个ticket，允许重复检测"""
        self._last_ticket = ""

    def clear_used_tickets(self):
        """清除已使用的ticket记录"""
        self._used_tickets.clear()
        self._last_ticket = ""

    def _extract_ticket(self, qr_data: str) -> str:
        """从二维码URL中提取ticket（C++ 风格：最后24字符，兼容 ticket= 参数）"""
        # C++ 风格: 直接取最后24个字符（参考 QRCodeForScreen.cpp: str.data() + str.size() - 24）
        if len(qr_data) >= 24:
            return qr_data[-24:]
        # 回退: 从 ticket= 参数提取
        if "ticket=" in qr_data:
            return qr_data.split("ticket=")[-1][:24]
        return ""

    def _detect_qr(self, img: np.ndarray) -> str:
        """
        检测并解码二维码（优先使用 pyzbar，多重预处理策略）
        """
        # 策略1：pyzbar 直接解码原始图
        if USE_PYZBAR:
            try:
                img_rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
                decoded_objects = qr_decode(img_rgb, symbols=[ZBarSymbol.QRCODE])
                if decoded_objects:
                    return decoded_objects[0].data.decode('utf-8')
            except Exception as e:
                scanner_log(f"pyzbar 解码异常: {e}", LogLevel.WARN)

        # 策略2-4：对图像进行不同预处理后用 pyzbar 重试
        if USE_PYZBAR:
            # 策略2：灰度 + 自适应二值化
            try:
                gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
                binary = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                               cv2.THRESH_BINARY, 21, 5)
                img_rgb = cv2.cvtColor(binary, cv2.COLOR_GRAY2RGB)
                decoded_objects = qr_decode(img_rgb, symbols=[ZBarSymbol.QRCODE])
                if decoded_objects:
                    return decoded_objects[0].data.decode('utf-8')
            except Exception:
                pass

            # 策略3：放大2倍后解码
            try:
                h, w = img.shape[:2]
                scaled = cv2.resize(img, (w * 2, h * 2), interpolation=cv2.INTER_CUBIC)
                img_rgb = cv2.cvtColor(scaled, cv2.COLOR_BGR2RGB)
                decoded_objects = qr_decode(img_rgb, symbols=[ZBarSymbol.QRCODE])
                if decoded_objects:
                    return decoded_objects[0].data.decode('utf-8')
            except Exception:
                pass

            # 策略4：灰度 + 锐化
            try:
                gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
                kernel = np.array([[-1,-1,-1], [-1,9,-1], [-1,-1,-1]])
                sharpened = cv2.filter2D(gray, -1, kernel)
                img_rgb = cv2.cvtColor(sharpened, cv2.COLOR_GRAY2RGB)
                decoded_objects = qr_decode(img_rgb, symbols=[ZBarSymbol.QRCODE])
                if decoded_objects:
                    return decoded_objects[0].data.decode('utf-8')
            except Exception:
                pass

        # 降级使用 OpenCV
        try:
            vertices = self.detector.detect(img)
            if vertices is not None and len(vertices) > 0:
                scanner_log("OpenCV 检测到可能的二维码区域，但解码失败", LogLevel.WARN)
            qr_data, _, _ = self.detector.detectAndDecode(img)
            if qr_data:
                return qr_data
        except Exception as e:
            scanner_log(f"OpenCV 解码异常: {e}", LogLevel.WARN)

        return ""


def _decode_all(gray: np.ndarray) -> list:
    """快解码：优先 zxingcpp（多码、tryDownscale/tryRotate），缺失时回退 pyzbar。返回该帧全部 URL。"""
    if USE_ZXINGCPP:
        try:
            out = zxingcpp.read_barcodes(
                gray, formats=zxingcpp.BarcodeFormat.QRCode,
                try_downscale=True, try_rotate=True,
            )
            return [r.text for r in out if r is not None and getattr(r, 'text', '')]
        except Exception:
            pass
    if USE_PYZBAR:
        try:
            objs = qr_decode(gray, symbols=[ZBarSymbol.QRCODE])
            return [o.data.decode('utf-8') for o in objs if o is not None and getattr(o, 'data', b'')]
        except Exception:
            pass
    return []


def _wechat_decode(gray: np.ndarray) -> list:
    """WeChatQRCode CNN 兜底（懒加载，后台低频调用；OpenCV 5.1 wheel 模型已内嵌于 cv2.pyd）。"""
    global _WECHAT_DETECTOR
    if not USE_WECHAT_QR:
        return []
    try:
        if _WECHAT_DETECTOR is None:
            _WECHAT_DETECTOR = cv2.wechat_qrcode.WeChatQRCode()
        res = _WECHAT_DETECTOR.detectAndDecode(gray)
        results = res[0] if isinstance(res, (tuple, list)) and res else []
        return [r for r in (results or []) if r]
    except Exception:
        return []


class StreamScanner(QThread):
    """
    直播流二维码扫描器
    从直播流中检测并解析二维码
    """
    qrcode_detected = pyqtSignal(str)
    qrcode_game_detected = pyqtSignal(str, int, int)  # (url, game_type_val, app_id)
    scan_finished = pyqtSignal(bool)
    scan_error = pyqtSignal(str)
    stream_status = pyqtSignal(str)  # 流状态更新
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self._running = False
        self._stream_url = ""
        self._last_ticket = ""
        self._frame_count = 0
        self._used_tickets = set()  # 已处理的ticket，防止重复检测
        self._headers = {}          # 打开直播流所需的 HTTP 头（对齐 C++ GetStreamLink 的 heards）
        self._proc = None           # ffmpeg 子进程（对齐 C++ avformat_open_input）
        self._heavy_result = queue.Queue(maxsize=1)  # L4 后台重兜底结果
        self._heavy_last_ts = 0.0
        self._heavy_busy = False
        self._ticket_ring = deque(maxlen=8)
        self._sent_tickets = set()
        self._last_candidates = []
        
        # 二维码检测器
        self.detector = cv2.QRCodeDetector()
    
    def set_stream_url(self, url: str):
        """设置直播流URL"""
        self._stream_url = url

    def set_headers(self, headers: dict):
        """设置打开直播流所需的 HTTP 头（对齐 C++ GetStreamLink：B站流必须带 Referer/Origin/User-Agent）"""
        self._headers = headers or {}
    
    def stop(self):
        """停止扫描"""
        self._running = False
        self._cleanup_proc()
    
    def _cleanup_proc(self):
        if self._proc is not None:
            try:
                self._proc.terminate()
                if self._proc.stdout:
                    self._proc.stdout.close()
                if self._proc.stderr:
                    self._proc.stderr.close()
            except Exception:
                pass
            try:
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def run(self):
        """开始扫描（读帧/检测分离：reader 线程只管以最快速度拉取并保留最新一帧，
        检测线程永远解码「当前画面」，避免 ffmpeg 管道缓冲堆积造成延迟、扫不上码）"""
        self._running = True
        self._last_ticket = ""
        self._frame_count = 0

        if not self._stream_url:
            self.scan_error.emit("未设置直播流URL")
            self.scan_finished.emit(False)
            return

        # 对齐 C++ QRCodeForStream：优先用 ffmpeg（avformat_open_input）打开直播流，
        # B站流需带 Referer/Origin/User-Agent 头；无 ffmpeg 时回退 cv2.VideoCapture。
        frame_iter = None
        open_err = ""
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            try:
                frame_iter, open_err = self._make_ffmpeg_iter(ffmpeg)
            except Exception as e:
                frame_iter, open_err = None, str(e)
            if frame_iter is None:
                scanner_log(f"[StreamScanner] ffmpeg 打开失败: {open_err}", LogLevel.WARN)
        if frame_iter is None:
            frame_iter, open_err = self._make_cv2_iter()
            if frame_iter is None:
                self.scan_error.emit("无法打开直播流")
                self.scan_finished.emit(False)
                return

        self.stream_status.emit("正在连接直播流...")

        # 最新帧队列：最多保留 1 帧，reader 拉到新帧时挤掉旧帧，保证检测基于当前画面
        latest = queue.Queue(maxsize=1)
        stats_t0 = time.monotonic()
        stat_frames = 0
        stat_drop = 0
        stat_decode_sum = 0.0
        stat_decode_max = 0.0
        stat_decode_ms = []
        stat_hits = 0
        stat_emits = 0
        stat_frame_size = (0, 0)

        def reader():
            nonlocal stat_drop
            try:
                for frame in frame_iter:
                    if not self._running:
                        break
                    if latest.full():
                        stat_drop += 1
                        try:
                            latest.get_nowait()
                        except queue.Empty:
                            pass
                    latest.put(frame)
            except Exception as e:
                scanner_log(f"[StreamScanner] reader 异常: {e}", LogLevel.WARN)
            finally:
                # 流断开即通知主循环退出
                self._running = False

        t = threading.Thread(target=reader, daemon=True)
        t.start()

        while self._running:
            try:
                frame = latest.get(timeout=2)
            except queue.Empty:
                continue

            self._frame_count += 1
            stat_frames += 1
            stat_frame_size = frame.shape[:2]
            now_stat = time.monotonic()
            if now_stat - stats_t0 >= 5.0:
                sec = now_stat - stats_t0
                samples = sorted(stat_decode_ms)
                p95 = samples[int(len(samples) * 0.95)] if samples else 0.0
                avg = stat_decode_sum / len(samples) if samples else 0.0
                scanner_log(
                    f"[SCAN-STATS] reader_fps={stat_frames/sec:.1f} decode_fps={len(samples)/sec:.1f} "
                    f"decode_avg={avg:.1f}ms decode_p95={p95:.1f}ms decode_max={stat_decode_max:.1f}ms "
                    f"dropped={stat_drop} hits={stat_hits} emits={stat_emits} "
                    f"frame={stat_frame_size[1]}x{stat_frame_size[0]} engine={ENGINE_NAME}", LogLevel.INFO,
                )
                stats_t0 = now_stat
                stat_frames = 0
                stat_drop = 0
                stat_decode_sum = 0.0
                stat_decode_max = 0.0
                stat_decode_ms.clear()
                stat_hits = 0
                stat_emits = 0

            # 保持源分辨率保留小码像素；仅超宽帧(>1600)封顶到 1280 控制 pyzbar 耗时
            if frame.shape[1] > 1600:
                h, w = frame.shape[:2]
                frame = cv2.resize(frame, (1280, int(h * 1280 / w)), interpolation=cv2.INTER_AREA)

            # L4 后台重兜底结果优先级最高，走同一套校验与去重，绝不阻塞快路径
            try:
                heavy_qr = self._heavy_result.get_nowait()
            except queue.Empty:
                heavy_qr = ""
            t_decode = time.monotonic()
            qr_data = heavy_qr if heavy_qr else self._detect_qr(frame)
            decode_ms = (time.monotonic() - t_decode) * 1000
            if not heavy_qr:
                stat_decode_sum += decode_ms
                stat_decode_max = max(stat_decode_max, decode_ms)
                stat_decode_ms.append(decode_ms)
                if len(stat_decode_ms) > 300:
                    stat_decode_ms.pop(0)

            # 二维码验证（对齐 Rust scanner.rs::process_qr，与屏幕扫描同一套硬门槛）
            if qr_data and len(qr_data) >= 85:
                if not is_game_login_qr(qr_data):
                    scanner_log(
                        f"直播流忽略非游戏登录码(缺 app_id/ticket): {qr_summary(qr_data)}",
                        LogLevel.DEBUG,
                    )
                    continue
                game_type, _ = get_game_type_from_url(qr_data)
                if game_type == GameType.UNKNOW:
                    scanner_log(
                        f"直播流忽略未知游戏二维码: {qr_summary(qr_data)}",
                        LogLevel.DEBUG,
                    )
                    continue

                ticket = ticket_from_url(qr_data)
                if not ticket or ticket == self._last_ticket:
                    continue
                self._last_ticket = ticket
                stat_hits += 1
                self._ticket_ring.append((ticket, qr_data, time.monotonic()))
                for cand in getattr(self, '_last_candidates', []):
                    ct = ticket_from_url(cand)
                    if ct and ct != ticket and not any(x[0] == ct for x in self._ticket_ring):
                        self._ticket_ring.append((ct, cand, time.monotonic()))

                app_id = app_id_from_url(qr_data, game_type)
                scanner_log(
                    f"直播流检测到游戏二维码 (帧数={self._frame_count}, 类型={game_type.name}, "
                    f"app_id={app_id}, {qr_summary(qr_data)})"
                )
                self.qrcode_game_detected.emit(qr_data, int(game_type), app_id)
                self.qrcode_detected.emit(qr_data)
                stat_emits += 1

        t.join(timeout=2)
        self.scan_finished.emit(True)

    def _make_ffmpeg_iter(self, ffmpeg: str):
        """低延迟稳定版：固定 1280x720 gray 直通（rawvideo 无帧头，零等待读首帧）；
        去掉 +nobuffer（本机对 B站 FLV 静默 0 帧），probesize 262144 / analyzeduration 100000，
        stderr 后台 drain 防死锁，失败自动回退稳健 profile 并附带 stderr 尾部便于归因。
        返回 (生成器, None) 成功，或 (None, 错误描述) 失败。"""
        W, H = 1280, 720
        frame_size = W * H

        def build_cmd(probesize: int, analyzeduration: int):
            cmd = [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-rw_timeout", "5000000",
                "-probesize", str(probesize), "-analyzeduration", str(analyzeduration),
                "-max_delay", "0", "-fflags", "flush_packets",
                "-flags", "low_delay", "-flags2", "+fast",
                "-rtbufsize", "128k", "-threads", "1", "-thread_type", "slice",
            ]
            ua = self._headers.get("User-Agent")
            if ua:
                cmd += ["-user_agent", ua]
            if self._headers:
                hdr = "".join(f"{k}: {v}\r\n" for k, v in self._headers.items())
                cmd += ["-headers", hdr]
            cmd += [
                "-i", self._stream_url,
                "-map", "0:v:0?", "-an", "-sn", "-dn",
                "-vf", f"scale={W}:{H},format=gray", "-fps_mode", "passthrough",
                "-f", "rawvideo", "-pix_fmt", "gray", "-",
            ]
            return cmd

        def open_once(probesize: int, analyzeduration: int):
            proc = subprocess.Popen(
                build_cmd(probesize, analyzeduration),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                bufsize=10 ** 7,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._proc = proc
            stderr_tail = []

            def drain():
                try:
                    for raw in iter(proc.stderr.readline, b""):
                        stderr_tail.append(raw.decode("utf-8", errors="replace").strip())
                        if len(stderr_tail) > 30:
                            stderr_tail.pop(0)
                except Exception:
                    pass

            threading.Thread(target=drain, daemon=True).start()
            first = proc.stdout.read(frame_size)
            if not first or len(first) < frame_size:
                rc = proc.poll()
                tail = " | ".join(l for l in stderr_tail[-3:] if l)[:240]
                self._cleanup_proc()
                return None, f"ffmpeg 打开失败(rc={rc}, probesize={probesize}): {tail}"
            safe = []
            hide = False
            for part in build_cmd(probesize, analyzeduration):
                if hide:
                    safe.append("<redacted>")
                    hide = False
                    continue
                if part in ("-i", "-headers"):
                    safe.append(part)
                    hide = True
                    continue
                safe.append(part)
            scanner_log(
                f"[StreamScanner] ffmpeg 生效(probesize={probesize},analyzeduration={analyzeduration}): {' '.join(safe)}",
                LogLevel.INFO,
            )
            return np.frombuffer(first, dtype=np.uint8).reshape(H, W), None

        first_frame, err = open_once(262144, 100000)
        if first_frame is None:
            first_frame, err2 = open_once(524288, 300000)
            if first_frame is None:
                return None, f"{err}; 回退失败: {err2}"

        def gen():
            try:
                yield first_frame
                while self._running:
                    raw = self._proc.stdout.read(frame_size)
                    if not raw or len(raw) < frame_size:
                        self.stream_status.emit("直播流已断开")
                        break
                    yield np.frombuffer(raw, dtype=np.uint8).reshape(H, W)
            finally:
                self._cleanup_proc()

        return gen(), None

    def _make_cv2_iter(self):
        """回退：用 OpenCV 打开直播流（无法携带自定义 HTTP 头）"""
        cap = cv2.VideoCapture(self._stream_url)
        if not cap.isOpened():
            cap.release()
            return None, "cv2 无法打开直播流"

        def gen():
            try:
                while self._running:
                    ret, frame = cap.read()
                    if not ret:
                        self.stream_status.emit("直播流已断开")
                        break
                    yield frame
            finally:
                cap.release()

        return gen(), None
    
    def reset_last_qr(self):
        """重置上一个二维码数据"""
        self._last_ticket = ""

    def clear_used_tickets(self):
        """清除已使用的ticket记录"""
        self._used_tickets.clear()
        self._last_ticket = ""

    def _extract_ticket(self, qr_data: str) -> str:
        """从二维码URL中提取ticket"""
        if "ticket=" in qr_data:
            return qr_data.split("ticket=")[-1][:24]
        return ""

    def _push_heavy(self, qr_data: str):
        if not qr_data:
            return
        if self._heavy_result.full():
            try:
                self._heavy_result.get_nowait()
            except queue.Empty:
                pass
        try:
            self._heavy_result.put_nowait(qr_data)
        except queue.Full:
            pass

    def _schedule_heavy(self, gray: np.ndarray):
        """L4 重兜底：独立线程 + 1s 限频 + 720p 输入 + Otsu/2× 放大 + zxingcpp，最后 WeChatQRCode CNN。
        绝不阻塞快路径。"""
        now = time.monotonic()
        if self._heavy_busy or now - self._heavy_last_ts < 1.0:
            return
        self._heavy_last_ts = now
        self._heavy_busy = True
        h, w = gray.shape[:2]
        small = gray
        if w > 1280 or h > 720:
            scale = min(1280 / w, 720 / h)
            small = cv2.resize(gray, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)

        def worker():
            try:
                scaled = cv2.resize(small, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
                _, otsu = cv2.threshold(scaled, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
                for frame in (scaled, otsu):
                    urls = _decode_all(frame)
                    if urls:
                        self._push_heavy(urls[0])
                        return
                urls = _wechat_decode(small)
                if urls:
                    self._push_heavy(urls[0])
            except Exception:
                pass
            finally:
                self._heavy_busy = False

        threading.Thread(target=worker, daemon=True).start()

    def _detect_qr(self, img: np.ndarray) -> str:
        """快路径：2D 灰度单次 zxingcpp 全解（多码按面积排序），仅失败时触发 L4 后台。"""
        gray = _to_gray2d(img)
        urls = _decode_all(gray)
        if urls:
            good = []
            for u in urls:
                if (len(u) >= 85 and is_game_login_qr(u)
                        and get_game_type_from_url(u)[0] != GameType.UNKNOW):
                    good.append(u)
            if good:
                self._last_candidates = good
                return good[0]
        self._schedule_heavy(gray)
        return ""

    def get_recent_tickets(self, exclude: str = "", limit: int = 2) -> list:
        """返回环形缓冲中最近、未发送过的有效候选 URL（供 panda_scan 过期即换）。"""
        out = []
        for ticket, url, _ts in reversed(list(self._ticket_ring)):
            if ticket == exclude or ticket in self._sent_tickets:
                continue
            if url not in out:
                out.append(url)
            if len(out) >= limit:
                break
        return out

    def mark_ticket_sent(self, ticket: str):
        self._sent_tickets.add(ticket)
        if len(self._sent_tickets) > 64:
            self._sent_tickets.clear()


def decode_qr_from_image(img: np.ndarray) -> Tuple[bool, str]:
    """
    从图像中解码二维码

    Args:
        img: OpenCV图像 (BGR格式)

    Returns:
        (成功, 二维码内容)
    """
    if USE_PYZBAR:
        try:
            img_rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
            decoded_objects = qr_decode(img_rgb, symbols=[ZBarSymbol.QRCODE])
            if decoded_objects:
                return True, decoded_objects[0].data.decode('utf-8')
        except Exception:
            pass

    detector = cv2.QRCodeDetector()
    data, vertices, _ = detector.detectAndDecode(img)

    if data:
        return True, data
    return False, ""


def decode_qr_from_file(file_path: str) -> Tuple[bool, str]:
    """
    从文件中解码二维码

    Args:
        file_path: 图像文件路径

    Returns:
        (成功, 二维码内容)
    """
    img = cv2.imread(file_path)
    if img is None:
        return False, ""
    return decode_qr_from_image(img)


def is_mhy_qrcode(qr_data: str) -> Tuple[bool, str]:
    """
    检查是否是米哈游游戏的二维码

    Returns:
        (是否米哈游二维码, 游戏类型标识)
    """
    if not qr_data:
        debug("[is_mhy_qrcode] 二维码数据为空")
        return False, ""

    if len(qr_data) < 10:
        debug(f"[is_mhy_qrcode] 二维码长度过短: {len(qr_data)}")
        return False, ""

    debug(f"[is_mhy_qrcode] 检查二维码 (长度={len(qr_data)})")
    debug(f"[is_mhy_qrcode] 内容预览: {qr_data[:100]}...")

    # 米哈游二维码通常包含特定域名
    mhy_domains = [
        "hk4e-sdk.mihoyo.com",
        "hkrpg-sdk.mihoyo.com",
        "bh3-sdk.mihoyo.com",
        "zzz-sdk.mihoyo.com",
        "sdk-os.mihoyo.com",
        "sdk.hyk4.com",
        "user.mihoyo.com",
        "hk4e-api.mihoyo.com",
        "mihoyo.com",
        "hoyoverse.com",
        "bilibili.com",           # B站登录
        "lg.bilibiligame.net",   # B站游戏
    ]

    for domain in mhy_domains:
        if domain in qr_data:
            debug(f"[is_mhy_qrcode] 匹配到: {domain}")
            # 判断具体游戏
            if "hkrpg" in qr_data or "sr" in qr_data.lower():
                return True, "hkrpg"
            elif "zzz" in qr_data or "jss" in qr_data.lower():
                return True, "zzz"
            elif "bh3" in qr_data:
                return True, "bh3"
            elif "genshin" in qr_data or "hk4e" in qr_data:
                return True, "genshin"
            return True, ""

    # 检查是否包含ticket参数（二维码登录）
    if "ticket=" in qr_data:
        debug(f"[is_mhy_qrcode] 匹配到ticket参数，返回True")
        return True, ""

    debug(f"[is_mhy_qrcode] 不是米哈游二维码 (内容: {qr_data[:80]})")
    return False, ""


def extract_ticket(qr_data: str) -> Tuple[str, int]:
    """
    从二维码URL中提取ticket和app_id

    Args:
        qr_data: 二维码内容(URL)

    Returns:
        (ticket字符串, app_id)
        - 程序生成的二维码: ticket, app_id=1
        - 游戏内二维码: ticket, app_id (从URL中解析)
    """
    try:
        ticket = ""
        app_id = 1

        # 提取ticket
        if "ticket=" in qr_data:
            ticket_part = qr_data.split("ticket=")[-1]
            # ticket通常是24位
            ticket = ticket_part[:24]

        # 提取app_id（游戏内二维码）
        if "app_id=" in qr_data:
            app_id_part = qr_data.split("app_id=")[-1]
            # app_id通常是数字
            app_id_str = app_id_part.split("&")[0]
            try:
                app_id = int(app_id_str)
            except ValueError:
                app_id = 1

        return ticket, app_id
    except Exception:
        return "", 1
