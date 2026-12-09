"""
Cookie 刷新对话框
支持选择平台（抖音/B站），统一显示二维码扫码登录。
"""
import threading
import time as _time

from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QPushButton, QLabel,
    QComboBox, QProgressBar, QGroupBox, QStackedWidget, QWidget,
    QPlainTextEdit, QMessageBox,
)
from PyQt6.QtCore import Qt, pyqtSignal, QObject, QThread, QTimer, QUrl
from PyQt6.QtGui import QPixmap, QImage

from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWebEngineCore import (
    QWebEngineProfile, QWebEngineSettings, QWebEnginePage, QWebEngineScript,
)

from core.logger import qr_log, bili_log, douyin_log, cookie_log, LogLevel
from ui import theme


# 页面脚本执行前注入的抓码 hook（对齐 Rust webview.rs::DOUYIN_HOOK_JS）。
# 相比 loadFinished 之后 runJavaScript，DocumentCreation 注入不会漏掉页面早期
# 发出的 get_qrcode；同时负责隐藏窗口可见性伪装、主动点登录按钮和 DOM 兜底抓码。
_DOUYIN_HOOK_JS = r"""(function(){
  if (window.__mhyDouyinHooked) return '1';
  window.__mhyDouyinHooked = true;
  // 离屏 WebView 的 visibilityState 可能是 hidden，站点会据此暂停二维码渲染。
  try {
    Object.defineProperty(document, 'visibilityState', { get:function(){ return 'visible'; }, configurable:true });
    Object.defineProperty(document, 'hidden', { get:function(){ return false; }, configurable:true });
  } catch (e) {}
  window.__mhyCapture = { qr:'', state:'wait', diag:'', clicks:0 };
  var inspect = function(url, text){
    if (!url || !text || text.charAt(0) !== '{') return;
    if (url.indexOf('get_qrcode') >= 0) {
      window.__mhyCapture.diag = 'get_qrcode 响应 len=' + text.length;
      try {
        var j = JSON.parse(text);
        var d = j && j.data ? j.data : j;
        window.__mhyCapture.diag = 'get_qrcode keys=' + Object.keys(d || {}).join(',');
        var q = d && (d.qrcode || d.qr_code || d.qrCode || d.qrcode_base64
                      || d.qrUrl || d.qr_url || d.image);
        if (typeof q === 'string' && q.length > 200) {
          window.__mhyCapture.qr = q.indexOf('data:image/') === 0
            ? q : ('data:image/png;base64,' + q);
          window.__mhyCapture.state = 'wait';
          window.__mhyCapture.diag = 'get_qrcode 抓到二维码 len=' + q.length;
        }
      } catch (e) { window.__mhyCapture.diag = 'get_qrcode 解析失败: ' + e; }
    } else if (url.indexOf('check_qrconnect') >= 0) {
      try {
        var j2 = JSON.parse(text);
        var d2 = j2 && j2.data ? j2.data : j2;
        if (d2 && d2.status !== undefined) {
          var s = String(d2.status).toLowerCase();
          if (s === '2' || s === 'scanned') window.__mhyCapture.state = 'scanned';
          else if (s === '3' || s === 'confirmed') window.__mhyCapture.state = 'success';
          else if (s === '4' || s === '5' || s === 'expired') window.__mhyCapture.state = 'expired';
        }
      } catch (e) {}
    }
  };
  var origOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(m, u){
    this.__mhyUrl = String(u || '');
    return origOpen.apply(this, arguments);
  };
  var origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function(){
    this.addEventListener('load', function(){
      try { inspect(this.__mhyUrl, this.responseText); } catch (e) {}
    });
    return origSend.apply(this, arguments);
  };
  if (window.fetch) {
    var origFetch = window.fetch;
    window.fetch = function(input){
      var u = typeof input === 'string' ? input : (input && input.url ? input.url : '');
      return origFetch.apply(this, arguments).then(function(resp){
        if (u.indexOf('get_qrcode') >= 0 || u.indexOf('check_qrconnect') >= 0) {
          try { resp.clone().text().then(function(t){ inspect(u, t); }); } catch (e) {}
        }
        return resp;
      });
    };
  }
  // DOM 兜底：登录弹窗把二维码渲染成 <img>，跨域图用 fetch->blob 转 data URL。
  var QR_SELS = [
    "img[aria-label*='二维码']", "img[alt*='二维码']",
    "[class*='qrcode'] img", "[class*='qr-code'] img", "[class*='qr_code'] img",
    "[id*='login'] img[src^='data:image']", "[class*='login'] img[src^='data:image']",
    "img[src^='data:image']"
  ];
  // 黑白方块检测：避免把抖音 logo / 头像当成二维码。
  function looksLikeQr(dataUrl, cb){
    try {
      var img = new Image();
      img.onload = function(){
        try {
          var side = 64, total = side * side;
          var c = document.createElement('canvas');
          c.width = side; c.height = side;
          var ctx = c.getContext('2d');
          ctx.drawImage(img, 0, 0, side, side);
          var px = ctx.getImageData(0, 0, side, side).data;
          var dark = 0, colored = 0;
          for (var i = 0; i < px.length; i += 4) {
            var r = px[i], g = px[i+1], b = px[i+2];
            if (Math.max(r,g,b) - Math.min(r,g,b) > 40) colored++;
            if ((r+g+b)/3 < 110) dark++;
          }
          var cr = colored / total, dr = dark / total;
          window.__mhyCapture.diag = '像素检测: 彩色=' + cr.toFixed(2) + ' 黑=' + dr.toFixed(2);
          cb(cr < 0.15 && dr > 0.15 && dr < 0.6);
        } catch (e) { cb(false); }
      };
      img.onerror = function(){ cb(false); };
      img.src = dataUrl;
    } catch (e) { cb(false); }
  }
  function acceptQr(dataUrl){
    looksLikeQr(dataUrl, function(ok){
      if (ok) {
        window.__mhyCapture.qr = dataUrl;
        window.__mhyCapture.state = 'wait';
      }
    });
  }
  function emitQrFromImg(el){
    if (!el) return false;
    var src = el.getAttribute('src') || '';
    var w = el.naturalWidth || el.width || 0, h = el.naturalHeight || el.height || 0;
    if (w < 100 || h < 100) return false;  // 40px 的是 logo，跳过
    window.__mhyCapture.diag = 'img w=' + w + ' h=' + h + ' src=' + src.slice(0,60);
    if (src.indexOf('data:image') === 0 && src.length > 500) { acceptQr(src); return true; }
    if (src.indexOf('http') === 0 && (el.naturalWidth || 0) >= 80) {
      try {
        fetch(src, {credentials:'omit'}).then(function(r){ return r.blob(); }).then(function(blob){
          var fr = new FileReader();
          fr.onload = function(){
            if (typeof fr.result === 'string' && fr.result.length > 500) acceptQr(fr.result);
          };
          fr.readAsDataURL(blob);
        }).catch(function(e){ window.__mhyCapture.diag = 'fetch err: ' + e; });
      } catch (e) {}
    }
    return false;
  }
  function deepQuery(sel, root, out){
    root = root || document; out = out || [];
    try {
      var found = root.querySelectorAll(sel);
      for (var i = 0; i < found.length; i++) out.push(found[i]);
    } catch (e) {}
    var all = root.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
      if (all[j].shadowRoot) deepQuery(sel, all[j].shadowRoot, out);
      if (all[j].tagName === 'IFRAME') {
        try {
          var doc = all[j].contentDocument;
          if (doc && doc.querySelectorAll) deepQuery(sel, doc, out);
        } catch (e) {}
      }
    }
    return out;
  }
  window.__mhyScanQr = function(){
    if (window.__mhyCapture.qr) return;
    try {
      var imgs = document.querySelectorAll('img');
      window.__mhyCapture.diag = 'url=' + location.href.slice(0,90)
        + ' | imgs=' + imgs.length
        + ' | frames=' + document.querySelectorAll('iframe').length
        + ' | title=' + (document.title || '').slice(0,30);
      var seen = [];
      for (var i = 0; i < QR_SELS.length; i++) {
        var nodes = deepQuery(QR_SELS[i]);
        for (var k = 0; k < nodes.length; k++) {
          if (seen.indexOf(nodes[k]) >= 0) continue;
          seen.push(nodes[k]);
          emitQrFromImg(nodes[k]);
        }
      }
    } catch (e) { window.__mhyCapture.diag = 'scan err: ' + e; }
  };
  // 主动点登录按钮：/user/self 不总会自己弹出扫码框，必须真实点击。
  window.__mhyLastClick = { key:'', at:0 };
  function isVisible(el){
    if (!el) return false;
    var r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    var st = window.getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
  }
  function loginPanelOpen(){
    // 首页预渲染了隐藏的登录弹窗 DOM，必须查可见性，否则会误判已打开。
    var panel = document.querySelector('#douyin_login_comp_scan_code_container')
      || document.querySelector('[class*="login-modal"]')
      || document.querySelector('[class*="loginModal"]');
    if (isVisible(panel)) return true;
    var nodes = document.querySelectorAll('div,section');
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      if (!isVisible(el)) continue;
      var r = el.getBoundingClientRect();
      if (r.width < 320 || r.height < 100) continue;
      var txt = String(el.innerText || '');
      if (/扫码登录/.test(txt) && /验证码登录/.test(txt)) return true;
    }
    return false;
  }
  window.__mhyClickLogin = function(){
    if (window.__mhyCapture.qr) return;
    if (loginPanelOpen()) {
      window.__mhyCapture.diag = 'login panel open (waiting qr)';
      return;
    }
    var now = Date.now();
    if (now - window.__mhyLastClick.at < 5000) return;  // 防止反复开关弹窗
    function realClick(el){
      try {
        var r = el.getBoundingClientRect();
        var o = { bubbles:true, cancelable:true, view:window, button:0,
                  clientX:r.left+r.width/2, clientY:r.top+r.height/2 };
        el.dispatchEvent(new PointerEvent('pointerdown', o));
        el.dispatchEvent(new MouseEvent('mousedown', o));
        el.dispatchEvent(new PointerEvent('pointerup', o));
        el.dispatchEvent(new MouseEvent('mouseup', o));
        el.dispatchEvent(new MouseEvent('click', o));
      } catch (e) {}
      el.click();
    }
    var sels = ['[data-e2e="login-button"]', '[data-e2e="login"]'];
    for (var i = 0; i < sels.length; i++) {
      var el = document.querySelector(sels[i]);
      if (el && isVisible(el)) {
        realClick(el);
        window.__mhyLastClick = { key:sels[i], at:now };
        window.__mhyCapture.clicks++;
        window.__mhyCapture.diag = 'realClick sel:' + sels[i];
        return;
      }
    }
    var nodes = deepQuery('button,div,span,a');
    for (var j = 0; j < nodes.length; j++) {
      var t = (nodes[j].innerText || '').trim();
      var r = nodes[j].getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0 || r.top >= 140) continue;
      if (t === '登录' || t === '登录/注册' || t === '登录后免费畅享') {
        realClick(nodes[j]);
        window.__mhyLastClick = { key:'text:'+t, at:now };
        window.__mhyCapture.clicks++;
        window.__mhyCapture.diag = 'realClick text:' + t;
        return;
      }
    }
    window.__mhyCapture.diag = 'no login btn found';
  };
  // 统一入口：Python 每次轮询主动调用，页面定时器只是双保险。
  window.__mhyTick = function(){
    window.__mhyScanQr();
    window.__mhyClickLogin();
  };
  setInterval(window.__mhyTick, 1000);
  return 'ok';
})()"""


# ==================== 轮询 Worker ====================

class _BiliQRPollWorker(QObject):
    """B站二维码轮询后台线程"""
    status_changed = pyqtSignal(str)
    login_success = pyqtSignal(dict)
    login_failed = pyqtSignal(str)

    def __init__(self, qr_key: str, session, parent=None):
        super().__init__(parent)
        self.qr_key = qr_key
        self.session = session
        self._running = True

    def stop(self):
        self._running = False

    def run(self):
        import requests
        last_state = -1
        max_wait = 180
        started = _time.time()
        while self._running and _time.time() - started < max_wait:
            try:
                resp = self.session.get(
                    "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
                    params={"qrcode_key": self.qr_key},
                    timeout=10,
                )
                poll = resp.json()
                code = poll.get("data", {}).get("code", poll.get("code", -1))

                if code == 0:
                    self.status_changed.emit("扫码确认成功，提取登录态...")
                    auth = {}
                    for ck, cv in self.session.cookies.items():
                        if ck in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"):
                            if cv:
                                auth[ck] = cv
                    if auth.get("SESSDATA"):
                        bili_log(f"登录成功，获取到 Cookie: {list(auth.keys())}")
                        self.login_success.emit(auth)
                    else:
                        self.login_failed.emit("未获取到 SESSDATA")
                    return
                elif code == 86038:
                    self.login_failed.emit("二维码已过期，请重新获取")
                    return
                elif code == 86090 and last_state != 86090:
                    self.status_changed.emit("已扫码，请在手机上确认...")
                elif code == 86101 and last_state != 86101:
                    self.status_changed.emit("等待扫码...")

                last_state = code
            except Exception as e:
                self.status_changed.emit(f"轮询异常: {e}")
            _time.sleep(2)

        if self._running:
            self.login_failed.emit("登录超时（3分钟未确认）")


class _DouyinQRPollWorker(QObject):
    """抖音二维码轮询后台线程"""
    status_changed = pyqtSignal(str)
    login_success = pyqtSignal(dict)
    login_failed = pyqtSignal(str)

    def __init__(self, qr_token: str, csrf_token: str, session, parent=None):
        super().__init__(parent)
        self.qr_token = qr_token
        self.csrf_token = csrf_token
        self.session = session
        self._running = True

    def stop(self):
        self._running = False

    def run(self):
        import requests
        last_status = None
        max_wait = 300
        started = _time.time()
        while self._running and _time.time() - started < max_wait:
            try:
                resp = self.session.post(
                    "https://www.douyin.com/passport/qr/login/check_qrcode/",
                    data={
                        "csrf_token": self.csrf_token,
                        "token": self.qr_token,
                        "service": "https://www.douyin.com",
                    },
                    timeout=15,
                )
                poll = resp.json()
                status = str(poll.get("data", {}).get("status", ""))

                if status == "2":
                    self.status_changed.emit("扫码确认成功，提取登录态...")
                    auth = {}
                    key_fields = (
                        "sessionid", "sessionid_ss", "passport_csrf_token",
                        "sid_guard", "uid_tt", "sid_tt",
                        "odin_tt", "n_mh", "sid_ucp_v1", "ssid_ucp_v1",
                    )
                    for ck, cv in self.session.cookies.items():
                        if ck in key_fields and cv:
                            auth[ck] = cv
                    for ck, cv in self.session.cookies.items():
                        if ("session" in ck.lower() or "sid_" in ck.lower() or "uid" in ck.lower()) and ck not in auth:
                            if cv:
                                auth[ck] = cv
                    if auth.get("sessionid") or auth.get("sessionid_ss"):
                        douyin_log(f"登录成功，获取到 Cookie: {list(auth.keys())}")
                        self.login_success.emit(auth)
                    else:
                        self.login_failed.emit(f"未获取到关键Cookie，已获取: {list(self.session.cookies.keys())}")
                    return
                elif status == "1":
                    self.login_failed.emit("二维码已过期，请重新获取")
                    return
                elif status == "4" and last_status != "4":
                    self.status_changed.emit("已扫码，请在手机上确认...")
                elif status == "3" and last_status != "3":
                    self.status_changed.emit("等待扫码...")

                last_status = status
            except Exception as e:
                self.status_changed.emit(f"轮询异常: {e}")
            _time.sleep(2)

        if self._running:
            self.login_failed.emit("登录超时（5分钟未确认）")


# ==================== 主对话框 ====================

class CookieRefreshDialog(QDialog):
    """Cookie 刷新弹窗 —— 统一二维码扫码登录"""

    # 后台线程只做网络请求，结果用信号切回主线程再碰 UI / 创建 QThread
    qr_generated = pyqtSignal(str, str, object, int)
    qr_failed = pyqtSignal(str, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("刷新直播 Cookie")
        self.setMinimumSize(420, 480)
        self.resize(420, 500)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint)

        self._poll_thread: QThread | None = None
        self._poll_worker: _BiliQRPollWorker | _DouyinQRPollWorker | None = None
        self._session = None  # shared session for QR gen + poll
        self._qr_key = ""     # B站
        self._qr_token = ""   # 抖音
        self._csrf_token = "" # 抖音
        self._current_platform = 1  # 0=抖音, 1=B站

        # === 抖音 WebEngine 登录相关 ===
        self._web_view: QWebEngineView | None = None
        self._douyin_login_timer: QTimer | None = None
        self._douyin_qr_timer: QTimer | None = None
        self._douyin_cookies: dict[str, str] = {}  # 收集的抖音 cookie
        self._douyin_login_done = False
        self._douyin_login_started = 0.0  # 开始时间戳，用于超时检测
        self._douyin_qr_seen = False       # 是否已从官方页面截获二维码
        self._douyin_qr_state = "wait"     # wait / scanned / success / expired
        self._douyin_stale_cookie_logged = False  # 残留 Cookie 忽略日志只打一次
        self._douyin_diag_ticks = 0       # 抓码诊断计数（每轮刷新重置）
        self._douyin_last_diag = ""       # 上一次页面侧诊断，变化才打日志
        self._douyin_profile = None       # 独立登录 profile（用于清 WebView cookie）
        self._douyin_retired_profiles = []  # 已销毁 view 的 profile，等 view 释放后再清
        self._douyin_closing = False      # 窗口销毁中：在途 JS 回调一律丢弃，防"点确定崩溃"

        self._qr_generation = 0  # 每次刷新递增，丢弃上一次刷新迟到的信号
        self._init_ui()
        self.qr_generated.connect(self._on_qr_generated)
        self.qr_failed.connect(self._on_qr_failed)

    def _init_ui(self):
        layout = QVBoxLayout()
        layout.setSpacing(12)

        # ---- 平台选择 ----
        platform_layout = QHBoxLayout()
        platform_layout.addWidget(QLabel("直播平台:"))
        self.platform_combo = QComboBox()
        self.platform_combo.addItems(["抖音 (Douyin)", "B站 (BiliBili)"])
        self.platform_combo.currentIndexChanged.connect(self._on_platform_changed)
        platform_layout.addWidget(self.platform_combo)
        platform_layout.addStretch()
        layout.addLayout(platform_layout)

        # ---- 二维码区域（统一） ----
        self.qr_group = QGroupBox("二维码登录")
        qr_layout = QVBoxLayout()

        # 使用 QStackedWidget 切换 B站 QLabel / 抖音 QWebEngineView
        self._qr_stack = QStackedWidget()
        self._qr_stack.setMinimumSize(260, 260)

        # 第0页：B站 二维码 QLabel
        self.qr_label = QLabel()
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setStyleSheet(
            f"border: 1px solid {theme.BORDER_STRONG}; background: {theme.SURFACE}; "
            "border-radius: 8px;"
        )
        self.qr_label.setText("点击下方「刷新 Cookie」获取二维码，\n扫码后自动检测登录状态")
        qr_page = QWidget()
        qr_page_layout = QVBoxLayout(qr_page)
        qr_page_layout.setContentsMargins(0, 0, 0, 0)
        qr_page_layout.addWidget(self.qr_label, alignment=Qt.AlignmentFlag.AlignCenter)
        self._qr_stack.addWidget(qr_page)

        # 抖音 WebEngine 只作后台驱动：放进独立的离屏顶层窗口（Qt.Tool 不进任务栏）。
        # QWebEngineView 是独立渲染层，留在对话框内会把网页文字透到二维码上；
        # 放到屏幕外既能完整渲染/跑 JS，又不会出现在界面上，用户只看得到原生二维码标签
        self._web_page_widget = QWidget(
            None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
        )
        self._web_page_layout = QVBoxLayout(self._web_page_widget)
        self._web_page_layout.setContentsMargins(0, 0, 0, 0)
        self._web_page_widget.setGeometry(-10000, -10000, 400, 500)
        self._web_page_widget.show()

        self._qr_stack.setCurrentIndex(0)
        qr_layout.addWidget(self._qr_stack)

        self.status_label = QLabel("")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_label.setStyleSheet(f"color: {theme.TEXT_MUTED};")
        qr_layout.addWidget(self.status_label)

        self.qr_group.setLayout(qr_layout)
        layout.addWidget(self.qr_group)

        # ---- 手动导入 Cookie（抖音自动扫码被拒时的兜底）----
        self.manual_group = QGroupBox("手动导入 Cookie")
        manual_layout = QVBoxLayout()
        self.cookie_hint = QLabel(
            "自动扫码被抖音拦截时：浏览器登录 douyin.com → F12 → Network → 刷新页面 → "
            "点任意 douyin.com 请求 → Headers → 复制 Cookie 请求头整行，粘贴到下方。"
        )
        self.cookie_hint.setWordWrap(True)
        self.cookie_hint.setStyleSheet(f"color: {theme.TEXT_MUTED};")
        manual_layout.addWidget(self.cookie_hint)
        self.cookie_text = QPlainTextEdit()
        self.cookie_text.setPlaceholderText("sessionid=...; sessionid_ss=...; ...")
        self.cookie_text.setMaximumHeight(64)
        manual_layout.addWidget(self.cookie_text)
        self.save_cookie_btn = QPushButton("保存 Cookie")
        self.save_cookie_btn.clicked.connect(self._on_save_manual_cookie)
        manual_layout.addWidget(self.save_cookie_btn)

        self.open_browser_btn = QPushButton("在浏览器中打开登录页")
        self.open_browser_btn.setObjectName("scanButton")
        self.open_browser_btn.clicked.connect(self._on_open_browser)
        manual_layout.addWidget(self.open_browser_btn)
        self.manual_group.setLayout(manual_layout)
        layout.addWidget(self.manual_group)

        # ---- 进度条：细条，避免默认大绿块挤占布局 ----
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)  # 不确定进度
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(4)
        self.progress_bar.setStyleSheet(
            f"QProgressBar {{ border: none; background: {theme.SURFACE_SUBTLE}; "
            "border-radius: 2px; }"
            f"QProgressBar::chunk {{ background: {theme.SUCCESS}; border-radius: 2px; }}"
        )
        self.progress_bar.hide()
        layout.addWidget(self.progress_bar)

        layout.addStretch()

        # ---- 按钮 ----
        btn_layout = QHBoxLayout()
        self.refresh_btn = QPushButton("刷新Cookie")
        self.refresh_btn.setObjectName("scanButton")
        self.refresh_btn.clicked.connect(self._on_refresh)
        btn_layout.addWidget(self.refresh_btn)

        self.confirm_btn = QPushButton("确认")
        self.confirm_btn.setObjectName("scanButton")
        # 不直接接 accept()：QDialog.accept() 走 done()/hide()，不触发 closeEvent，
        # 离屏 WebView 的定时任务/在途 JS 回调会在对话框销毁后落地 → "点确定崩溃"。
        # 先走安全收尾（generation++ / closing / 停 worker / 销毁 WebView）再 accept。
        self.confirm_btn.clicked.connect(self._on_confirm)
        btn_layout.addWidget(self.confirm_btn)
        layout.addLayout(btn_layout)
        
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self._on_cancel)
        self.cancel_btn.setEnabled(False)
        btn_layout.addWidget(self.cancel_btn)

        self.setLayout(layout)
        self._on_platform_changed(0)  # 默认抖音

    def _on_platform_changed(self, idx: int):
        self._current_platform = idx
        self._qr_generation += 1  # 切平台时让在途二维码信号失效
        name = "抖音 (Douyin)" if idx == 0 else "B站 (BiliBili)"
        self.qr_group.setTitle(f"二维码登录 ({name})")
        self.cancel_btn.setEnabled(False)
        self._stop_polling()
        self._stop_douyin_web_login()
        # 切平台/重开时销毁旧离屏 view：持久化 profile 会残留旧 sessionid，
        # 且复用 view 第二次 load 同一 URL 不会完整重载导致 hook 不注入。
        self._destroy_douyin_web_view()
        self.refresh_btn.setEnabled(True)
        self.progress_bar.hide()
        # 两个平台都只显示原生二维码标签；抖音 WebView 永远在后台驱动
        self._qr_stack.setCurrentIndex(0)
        self.qr_label.clear()
        self.qr_label.setText("点击下方「刷新 Cookie」获取二维码，\n扫码后自动检测登录状态")
        self.qr_label.setPixmap(QPixmap())
        self.status_label.setText("")
        self.status_label.setStyleSheet(f"color: {theme.TEXT_MUTED};")
        # 手动导入提示跟随平台
        if hasattr(self, "cookie_hint"):
            site = "douyin.com" if idx == 0 else "bilibili.com"
            self.cookie_hint.setText(
                f"自动登录受限时：浏览器登录 {site} → F12 → Network → 刷新页面 → "
                "点任意请求 → Headers → 复制 Cookie 请求头整行，粘贴到下方。"
            )
            self.cookie_text.setPlaceholderText(
                "sessionid=...; ..." if idx == 0 else "SESSDATA=...; bili_jct=...; DedeUserID=..."
            )
        # 打开窗口 / 切换平台即自动生成二维码，不用再点「刷新Cookie」
        cookie_log(
            f"打开/切换平台，自动生成{'抖音' if idx == 0 else 'B站'}二维码",
            LogLevel.INFO,
        )
        QTimer.singleShot(0, self._on_refresh)

    def _on_refresh(self):
        if not self.isVisible():
            return
        self._current_platform = self.platform_combo.currentIndex()
        cookie_log(f"开始刷新{'抖音' if self._current_platform == 0 else 'B站'} Cookie（自动生成二维码）")
        if self._current_platform == 0:
            self._do_douyin_refresh()
        else:
            self._do_bilibili_refresh()

    # ==================== 抖音 WebEngine 二维码刷新 ====================
    def _do_douyin_refresh(self):
        # generation 防重入（对齐 Rust DY_QR_GENERATION）：每次刷新/切平台递增，
        # 旧轮次的 runJavaScript 回调、cookieAdded 信号、定时器全部按 gen 丢弃，
        # 避免旧窗口延迟事件覆盖新二维码 / 销毁后回调触发崩溃。
        self._qr_generation += 1
        gen = self._qr_generation
        self._douyin_closing = False

        self.refresh_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.progress_bar.show()
        self.status_label.setText("正在获取抖音二维码...")
        self.status_label.setStyleSheet(f"color: {theme.INFO};")
        self._douyin_login_done = False
        self._douyin_cookies.clear()
        self._douyin_login_started = _time.time()
        # 关键：上一轮抓到码后这些标志一直是 True，不重置的话第二次即使抓到新码
        # 也会被 `not self._douyin_qr_seen` 挡掉，日志里就表现为「hook 注入了但不出码」。
        self._douyin_qr_seen = False
        self._douyin_qr_state = "wait"
        self._douyin_stale_cookie_logged = False
        self._douyin_diag_ticks = 0
        self._douyin_last_diag = ""
        # 本轮必须先抓到新二维码才承认 cookie store 里的登录态（对齐 Rust
        # stale_cookie_logged 兜底），否则旧 sessionid 会让窗口一打开就"登录成功"秒退。
        self._douyin_gen = gen  # 本轮 gen，供在途 JS 回调/定时器校验
        douyin_log(f"开始刷新抖音 Cookie（WebEngine 浏览器模式, gen={gen}）")

        # 每次刷新都重建干净的 WebView（对齐 Rust reset_douyin_login_profile）：
        # 复用同一个 QWebEngineView 第二次 load 相同 URL 时，页面不会完整重载，
        # loadFinished 不再触发 → hook 不重新注入；profile 里的残留 sessionid 还会
        # 让页面判定"已登录"不弹登录框 —— 两种都会导致第二次起抓不到二维码。
        self._destroy_douyin_web_view()
        self._setup_douyin_web_view()

        # 清配置文件 cookie；WebView 用全新 off-the-record profile，天然无残留，
        # 不再对旧 profile 调 deleteAllCookies（异步删除会清掉页面刚种的游客 cookie）
        self._clear_douyin_login_cookies()

        # 加载抖音「我的」页面：官方前端自己会渲染登录弹窗并调用 get_qrcode / check_qrconnect，
        # 我们只拦截响应拿二维码，不自己构造 passport 请求（避免 error_code 22 非法应用）
        self._douyin_qr_state = "wait"
        self.qr_label.clear()
        self.qr_label.setText("正在获取抖音二维码...")
        self.qr_label.setPixmap(QPixmap())
        douyin_log(f"加载抖音登录页 /user/self (gen={gen})")
        self._web_view.load(QUrl("https://www.douyin.com/user/self"))

        # 定时读取官方二维码（1.1 秒）+ 检测登录成功（1.5 秒检查 cookie）
        if self._douyin_qr_timer is None:
            self._douyin_qr_timer = QTimer(self)
            self._douyin_qr_timer.timeout.connect(self._poll_douyin_qr)
        self._douyin_qr_timer.start(1100)
        if self._douyin_login_timer is None:
            self._douyin_login_timer = QTimer(self)
            self._douyin_login_timer.timeout.connect(self._check_douyin_web_login)
        self._douyin_login_timer.start(1500)

    def _setup_douyin_web_view(self):
        """初始化一次性的 QWebEngineView"""
        if self._web_view is not None:
            return
        # --- 伪装成正常 Chrome 浏览器，避免被抖音识别为非法应用 ---
        # off-the-record profile（不传名字）：cookie 只在内存，随 view 销毁而清空。
        # 原来用固定名字 "douyin_login" 的持久化 profile，重建时会从磁盘读回旧
        # sessionid → 页面判定已登录不弹登录框。对齐 Rust 每次刷新重置 profile 目录。
        profile = QWebEngineProfile(self)
        self._douyin_profile = profile  # 保存引用，供 _destroy 时断开信号
        # 关键：用真实桌面 Chrome UA（去掉 QtWebEngine 标识），降低被判「非法应用」的概率
        profile.setHttpUserAgent(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/146.0.0.0 Safari/537.36"
        )
        profile.setHttpAcceptLanguage("zh-CN,zh;q=0.9,en;q=0.8")
        # 关闭可能暴露自动化特征的设置
        settings = profile.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalStorageEnabled, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanAccessClipboard, False)
        # 允许跨域和插件以避免触发反爬检测
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.ErrorPageEnabled, False)
        settings.setAttribute(QWebEngineSettings.WebAttribute.HyperlinkAuditingEnabled, False)

        self._web_view = QWebEngineView()
        # 用自定义 profile 创建页面，替换默认页面
        page = QWebEnginePage(profile, self._web_view)
        self._web_view.setPage(page)
        self._web_view.setMinimumSize(260, 260)
        self._web_page_layout.addWidget(self._web_view)

        # 关键：把抓码 hook 作为初始化脚本注册到 profile，在 DocumentCreation 注入
        # （页面自己的 JS 执行之前）。对齐 Rust webview.rs 的 .initialization_script。
        # 之前只在 loadFinished 后 runJavaScript 注入，会漏掉页面早期发出的 get_qrcode，
        # 表现为"第一次能出码、之后抓不到"——这正是日志里 hook 每次都注入却没码的原因。
        hook_script = QWebEngineScript()
        hook_script.setName("douyin_qr_hook")
        hook_script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
        # 必须在 MainWorld：JS World(默认 id=1) 有独立的 window/XHR 原型，
        # hook 不到页面自己的 XMLHttpRequest/fetch。
        hook_script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
        hook_script.setRunsOnSubFrames(True)
        hook_script.setSourceCode(_DOUYIN_HOOK_JS)
        profile.scripts().insert(hook_script)
        douyin_log("抖音抓码 hook 已注册为 DocumentCreation 初始化脚本 (MainWorld)")

        # 监控 cookie 变化，收集所有 douyin 相关 cookie
        store = profile.cookieStore()
        store.cookieAdded.connect(self._on_douyin_web_cookie_added)

        # 监控页面加载
        self._web_view.loadFinished.connect(self._on_douyin_web_load_finished)

    def _inject_douyin_qr_interceptor(self):
        """注入 XHR/fetch 钩子，拦截官方 get_qrcode / check_qrconnect 的响应。

        参考 douflow 的做法：让抖音自己的前端发请求（带正确的 aid/bdms 签名），
        我们只读响应里的 Base64 二维码和扫码状态，不自己构造 passport 请求。
        """
        # 初始化脚本已在 DocumentCreation 注入；这里只是同一份 JS 的兜底重放，
        # 内部 __mhyDouyinHooked 守卫保证不会重复包裹 XHR/fetch。
        try:
            self._web_view.page().runJavaScript(_DOUYIN_HOOK_JS)
        except Exception:
            pass

    def _poll_douyin_qr(self):
        """读取拦截到的官方二维码/状态，显示到原生 QLabel（WebView 仍在后台驱动登录）。"""
        if (
            self._douyin_login_done or self._douyin_closing
            or self._web_view is None
            or getattr(self, "_douyin_gen", -1) != self._qr_generation
        ):
            return
        # 主动驱动一次抓码/点击（离屏 WebView 的页面定时器会被 Chromium 节流），
        # 再读回 __mhyCapture。对齐 Rust webview.rs 的 capture_js。
        script = (
            "(function(){"
            "try {"
            "  if (window.__mhyTick) window.__mhyTick();"
            "  var c = window.__mhyCapture || {};"
            "  var bodyText = document.body ? (document.body.innerText || '') : '';"
            "  var st = c.state || 'wait';"
            "  if (bodyText.indexOf('已扫码') >= 0 || bodyText.indexOf('请在手机上确认') >= 0) st = 'scanned';"
            "  else if (bodyText.indexOf('二维码已失效') >= 0 || bodyText.indexOf('已过期') >= 0) st = 'expired';"
            "  return JSON.stringify({ st: st, src: c.qr || '', diag: c.diag || '',"
            "    hooked: !!window.__mhyDouyinHooked, clicks: c.clicks || 0,"
            "    href: ((location && location.href) || '').slice(0,120),"
            "    ready: (document && document.readyState) || '' });"
            "} catch(e) { return ''; }"
            "})()"
        )
        try:
            self._web_view.page().runJavaScript(script, self._on_douyin_qr_captured)
        except Exception:
            pass

    def _on_douyin_qr_captured(self, raw):
        """处理拦截结果：显示二维码 / 更新扫码提示 / 成功时收割 Cookie。"""
        # 窗口销毁中或上一轮刷新迟到的回调：直接丢弃，避免操作已销毁的控件
        if self._douyin_closing or getattr(self, "_douyin_gen", -1) != self._qr_generation:
            return
        try:
            text = raw.strip() if isinstance(raw, str) else ""
            if text.startswith('"') and text.endswith('"'):
                text = text[1:-1].replace('\\"', '"')
            if not text.startswith("{"):
                return
            import json as _json
            parsed = _json.loads(text)
        except Exception:
            return
        src = parsed.get("src", "") or ""
        st = parsed.get("st", "wait") or "wait"
        diag = parsed.get("diag", "") or ""
        clicks = parsed.get("clicks", 0) or 0
        hooked = parsed.get("hooked", False)

        # 抓不到码时把页面侧诊断打出来，下次日志能直接看出卡在哪一步。
        # 每 10 tick 补一次心跳：页面长时间停在 loading 时 diag 不变，
        # 旧逻辑只在前 12 tick 打日志，之后 19 秒空白看起来像卡死。
        self._douyin_diag_ticks += 1
        elapsed = _time.time() - getattr(self, "_douyin_login_started", _time.time())
        if (
            not src
            and hooked
            and (
                self._douyin_diag_ticks <= 12
                or self._douyin_diag_ticks % 10 == 0
                or diag != self._douyin_last_diag
            )
        ):
            self._douyin_last_diag = diag
            douyin_log(
                f"抓码诊断 (gen={self._qr_generation}, tick={self._douyin_diag_ticks}, "
                f"已用{elapsed:.1f}s, clicks={clicks}, "
                f"ready={parsed.get('ready', '')}): {diag[:160]}"
            )
        elif not hooked and self._douyin_diag_ticks <= 3:
            douyin_log(
                f"抓码 hook 未生效 (gen={self._qr_generation}, 已用{elapsed:.1f}s) "
                f"href={parsed.get('href', '')}"
            )

        # 二维码：Base64 PNG 直接显示到原生 QLabel，WebView 切到后台继续驱动官方轮询
        if src.startswith("data:image/") and len(src) > 1000 and not self._douyin_qr_seen:
            try:
                import base64 as _b64
                from PyQt6.QtCore import QByteArray
                b64 = src.split(",", 1)[1] if "," in src else src
                pix = QPixmap()
                pix.loadFromData(QByteArray.fromBase64(b64.encode("ascii")))
                if not pix.isNull():
                    pix = pix.scaled(
                        220, 220, Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                    self.qr_label.setPixmap(pix)
                    self._qr_stack.setCurrentIndex(0)
                    self._douyin_qr_seen = True
                    douyin_log(
                        f"抓到官方二维码并显示 (gen={self._qr_generation}, "
                        f"用时{_time.time() - self._douyin_login_started:.1f}s)"
                    )
                    self.progress_bar.hide()
                    # 二维码已出，恢复「刷新Cookie」：过期后可点它重新获取
                    self.refresh_btn.setEnabled(True)
            except Exception:
                pass

        if st == "scanned" and self._douyin_qr_state != "scanned":
            self._douyin_qr_state = "scanned"
            self.status_label.setText("已扫码！请在抖音 App 中点击「确认登录」")
            self.status_label.setStyleSheet(f"color: {theme.ACCENT}; font-weight: bold;")
        elif st == "success":
            self.status_label.setText("已确认授权，正在同步登录态...")
            self.status_label.setStyleSheet(f"color: {theme.SUCCESS}; font-weight: bold;")
            self._check_douyin_web_login()
        elif st == "expired" and self._douyin_qr_state != "expired":
            self._douyin_qr_state = "expired"
            self.status_label.setText("二维码已过期，点击「刷新Cookie」重新获取")
            self.status_label.setStyleSheet(f"color: {theme.WARNING};")
            self.refresh_btn.setEnabled(True)
        elif st == "wait" and self._douyin_qr_state == "wait" and self._douyin_qr_seen:
            self.status_label.setText("请使用抖音 App 扫一扫，或保存二维码后从相册识别")
            self.status_label.setStyleSheet(f"color: {theme.INFO};")

    def _on_douyin_web_cookie_added(self, cookie):
        """收集 WebEngine 浏览器中设置的所有 cookie"""
        if self._douyin_closing or getattr(self, "_douyin_gen", -1) != self._qr_generation:
            return
        try:
            name = bytes(cookie.name()).decode("utf-8", errors="replace")
            value = bytes(cookie.value()).decode("utf-8", errors="replace")
            self._douyin_cookies[name] = value
        except Exception:
            pass

    def _on_douyin_web_load_finished(self, ok: bool):
        if (
            self._douyin_closing
            or self._douyin_login_done
            or getattr(self, "_douyin_gen", -1) != self._qr_generation
        ):
            # 已登录成功后页面还会跳一次并完成加载，此时再重放 hook / 打日志
            # 只会让人误以为登录流程没结束，直接丢弃。
            return
        douyin_log(f"抖音页面加载完成 ok={ok} (gen={self._qr_generation})")
        if not ok:
            douyin_log("抖音登录页面加载失败", level=LogLevel.ERROR)
            self.status_label.setText("页面加载失败，尝试游客Cookie...")
            self.status_label.setStyleSheet(f"color: {theme.WARNING};")
            self._stop_douyin_web_login()
            self._do_tourist_fallback()
            return
        # 初始化脚本已在页面脚本前注入；这里重放同一份 JS 作为 SPA 导航兜底。
        self._inject_douyin_qr_interceptor()
        douyin_log("抖音抓码 hook 兜底重放完成")
        # 检查页面内容是否返回了反爬错误 JSON
        try:
            self._web_view.page().runJavaScript(
                "document.body.innerText",
                self._on_douyin_page_content
            )
        except Exception:
            pass

    def _on_douyin_page_content(self, text: str):
        """检查页面内容是否包含反爬/非法应用错误"""
        if self._douyin_closing or getattr(self, "_douyin_gen", -1) != self._qr_generation:
            return
        if not text:
            self._check_douyin_web_login()
            return
        text = text.strip()
        # 如果返回了 JSON 错误（如 error_code: 22 非法应用）
        if text.startswith("{") and ("error_code" in text or "非法应用" in text):
            self.status_label.setText("抖音拒绝了内嵌浏览器登录，请在下方手动导入 Cookie")
            self.status_label.setStyleSheet(f"color: {theme.WARNING};")
            douyin_log(f"抖音登录页面返回错误: {text[:200]}", level=LogLevel.ERROR)
            self._stop_douyin_web_login()
            self._do_tourist_fallback()
            return
        # 页面正常，开始检测登录
        self._check_douyin_web_login()

    def _check_douyin_web_login(self):
        """定时检查是否已登录成功（sessionid / sessionid_ss 出现）"""
        if self._douyin_login_done or self._douyin_closing:
            return

        # 5 分钟超时，兜底游客 Cookie
        if _time.time() - self._douyin_login_started > 300:
            douyin_log("网页扫码登录超时（5分钟），尝试游客Cookie兜底", level=LogLevel.WARN)
            self._stop_douyin_web_login()
            self._do_tourist_fallback()
            return

        has_session = (
            "sessionid" in self._douyin_cookies
            or "sessionid_ss" in self._douyin_cookies
        )

        if has_session:
            if not self._douyin_qr_seen:
                # 对齐 Rust：本轮必须先抓到新二维码才承认 cookie store 里的登录态。
                # 否则 WebView profile 里残留的旧 sessionid 会让窗口一创建就
                # "登录成功"秒退，用户看到的就是"没码 + 旧 Cookie 又被写回配置"。
                self._douyin_stale_cookie_logged = True
                douyin_log(
                    "检测到残留登录 Cookie，但本轮尚未抓到新二维码，忽略并继续等待",
                    level=LogLevel.WARN,
                )
                self._clear_douyin_login_cookies()  # 再清一次（profile 可能从磁盘重载旧 Cookie）
            else:
                self._on_douyin_web_login_success()
        # 未登录时的提示统一由 _on_douyin_qr_captured 管理，避免两处抢着写同一标签造成文字重合

    def _on_douyin_web_login_success(self):
        """抖音 WebEngine 登录成功，提取并保存 Cookie"""
        self._douyin_login_done = True
        if self._douyin_login_timer:
            self._douyin_login_timer.stop()
        self._stop_polling()

        # 提取关键 Cookie 字段
        key_fields = (
            "sessionid", "sessionid_ss", "passport_csrf_token",
            "sid_guard", "uid_tt", "sid_tt",
            "odin_tt", "n_mh", "sid_ucp_v1", "ssid_ucp_v1",
        )
        auth = {}
        for k, v in self._douyin_cookies.items():
            if k in key_fields and v:
                auth[k] = v
        # 也收集其他可能遗漏的 session 相关 cookie
        for k, v in self._douyin_cookies.items():
            if ("session" in k.lower() or "sid_" in k.lower() or "uid" in k.lower()) and k not in auth:
                if v:
                    auth[k] = v

        if auth.get("sessionid") or auth.get("sessionid_ss"):
            douyin_log(f"登录成功，获取到 Cookie: {list(auth.keys())}")
        else:
            douyin_log(f"检测到登录但未获取到 sessionid，已有 cookie: {list(self._douyin_cookies.keys())}", level=LogLevel.WARN)

        cookie_str = "; ".join(f"{k}={v}" for k, v in auth.items())
        self.cancel_btn.setEnabled(False)
        try:
            from core.config import ConfigManager
            ConfigManager().update_douyin_cookie(cookie_str)
            msg = f"抖音登录成功！({', '.join(auth.keys())} 已保存)"
            self.status_label.setText(msg)
            self.status_label.setStyleSheet(f"color: {theme.SUCCESS}; font-weight: bold;")
            douyin_log(msg)
        except Exception as e:
            msg = f"登录成功但保存失败: {e}"
            self.status_label.setText(msg)
            self.status_label.setStyleSheet(f"color: {theme.WARNING};")
            douyin_log(msg, level=LogLevel.WARN)

    def _destroy_douyin_web_view(self):
        """销毁离屏 WebView，下次刷新会新建 off-the-record profile（干净无残留）。

        对齐 Rust cancel_douyin_qr / 关窗：先断 cookieAdded 信号、停 view，再删除，
        避免销毁过程中的信号回调触碰已释放对象。
        """
        if self._web_view is None:
            return
        view = self._web_view
        profile = self._douyin_profile
        try:
            if profile is not None:
                try:
                    profile.cookieStore().cookieAdded.disconnect(
                        self._on_douyin_web_cookie_added
                    )
                except Exception:
                    pass
            try:
                view.loadFinished.disconnect(self._on_douyin_web_load_finished)
            except Exception:
                pass
            view.stop()
        except Exception:
            pass
        # 从布局里移除并销毁旧 view（deleteLater 走事件循环，安全）
        try:
            view.setParent(None)
            view.deleteLater()
        except Exception:
            pass
        # profile 必须比 page 活得久：否则 deleteLater 还没执行，profile 先被 GC，
        # Qt 会报 "Release of profile requested but WebEnginePage still not deleted"。
        if profile is not None:
            self._douyin_retired_profiles.append(profile)
            try:
                view.destroyed.connect(
                    lambda *args, p=profile: self._release_douyin_profile(p)
                )
            except Exception:
                pass
        self._web_view = None
        self._douyin_profile = None
        self._douyin_cookies.clear()

    def _release_douyin_profile(self, profile):
        """旧 WebView 真正销毁后再放开它的 profile 引用。"""
        try:
            self._douyin_retired_profiles.remove(profile)
        except (ValueError, AttributeError):
            pass

    def _clear_douyin_login_cookies(self):
        """清配置文件 cookie（取流用）。

        WebView 侧已改为 off-the-record profile，每次刷新重建即天然干净，
        无需再 deleteAllCookies（异步删除会误清页面刚种的游客 cookie ttwid/msToken，
        导致 get_qrcode 发不出去、第二次起抓不到码）。
        """
        cleared = []
        self._douyin_cookies.clear()
        try:
            from core.config import ConfigManager
            cfg = ConfigManager()
            if cfg._config.douyin_cookie:
                cfg.update_douyin_cookie("")
                cleared.append("配置文件")
        except Exception as e:
            douyin_log(f"清除配置文件 cookie 失败: {e}", level=LogLevel.WARN)
        if cleared:
            douyin_log(f"已清除抖音登录 Cookie（{' + '.join(cleared)}），避免旧 sessionid 秒退")

    def _stop_douyin_web_login(self):
        """停止 WebEngine 登录检测"""
        if self._douyin_login_timer:
            self._douyin_login_timer.stop()
        if self._douyin_qr_timer:
            self._douyin_qr_timer.stop()
        self._douyin_login_done = False
        self._douyin_cookies.clear()
        if self._web_view:
            self._web_view.stop()

    def _do_tourist_fallback(self):
        """二维码无法获取时的游客 Cookie 兜底"""
        self.cancel_btn.setEnabled(False)
        self.progress_bar.hide()
        try:
            from scanner.livestream import LiveDouyin
            cookie = LiveDouyin._get_cookie()
            if cookie:
                msg = f"仅获取到游客Cookie（{len(cookie)} 字符），无法访问账号；请在下方手动导入已登录 Cookie"
                self.status_label.setText(msg)
                self.status_label.setStyleSheet(f"color: {theme.SUCCESS}; font-weight: bold;")
                self.qr_label.setText("（未获取二维码，使用游客Cookie）")
                douyin_log(msg)
            else:
                msg = "Cookie 刷新失败（网络异常）"
                self.status_label.setText(msg)
                self.status_label.setStyleSheet(f"color: {theme.DANGER};")
                self.qr_label.setText("刷新失败")
                douyin_log(msg, level=LogLevel.ERROR)
        except Exception as e:
            msg = f"Cookie 刷新失败: {e}"
            self.status_label.setText(msg)
            self.status_label.setStyleSheet(f"color: {theme.DANGER};")
            self.qr_label.setText("刷新失败")
            douyin_log(msg, level=LogLevel.ERROR)
        self.refresh_btn.setEnabled(True)

    # ==================== B站二维码刷新 ====================
    def _do_bilibili_refresh(self):
        self._qr_generation += 1
        gen = self._qr_generation
        self.refresh_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.progress_bar.show()
        self.status_label.setText("正在生成二维码...")
        self.status_label.setStyleSheet(f"color: {theme.INFO};")
        self.qr_label.clear()
        self.qr_label.setText("正在生成...")
        self._stop_polling()

        def _run():
            """后台线程：只发网络请求，绝不碰 UI / QThread"""
            import requests

            session = requests.Session()
            session.headers.update({
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            })

            try:
                resp = session.get(
                    "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
                    timeout=10,
                )
                data = resp.json()
                if data.get("code") != 0:
                    self.qr_failed.emit(f"生成二维码失败: {data.get('message', '未知错误')}", gen)
                    return
                # 结果随信号一起传，槽不再读共享字段（快速刷新/切平台时不会用错 key）
                self.qr_generated.emit(
                    data["data"]["url"], data["data"]["qrcode_key"], session, gen,
                )
            except Exception as e:
                self.qr_failed.emit(f"获取二维码失败: {e}", gen)

        threading.Thread(target=_run, daemon=True).start()

    def _on_qr_generated(self, qr_url: str, qr_key: str, session, gen: int):
        """主线程：显示二维码并启动轮询（QThread 必须在主线程创建）"""
        if gen != self._qr_generation:
            return  # 上一次刷新迟到的信号，丢弃
        self._show_qr_image(qr_url)
        self.status_label.setText("请使用 B站APP 扫描二维码")
        self.status_label.setStyleSheet(f"color: {theme.INFO};")
        bili_log("请使用 B站APP 扫描二维码")
        self.progress_bar.hide()
        self.refresh_btn.setEnabled(True)
        self._qr_key, self._session = qr_key, session
        self._start_bili_polling()

    def _on_qr_failed(self, msg: str, gen: int):
        """主线程：显示二维码获取失败"""
        if gen != self._qr_generation:
            return  # 过期信号
        self.status_label.setText(msg)
        self.status_label.setStyleSheet(f"color: {theme.DANGER};")
        bili_log(msg, level=LogLevel.ERROR)
        self.refresh_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.progress_bar.hide()

    def _on_open_browser(self):
        """用系统默认浏览器打开当前平台的登录页（真实浏览器不会被判非法应用）"""
        import webbrowser

        if self._current_platform == 0:
            url = "https://www.douyin.com/"
            tip = "已在浏览器打开抖音，请登录后把 Cookie 粘贴到下方导入。"
        else:
            url = "https://passport.bilibili.com/login"
            tip = "已在浏览器打开 B 站，请登录后把 Cookie 粘贴到下方导入。"
        webbrowser.open(url)
        self.status_label.setText(tip)
        self.status_label.setStyleSheet(f"color: {theme.INFO};")

    def _on_save_manual_cookie(self):
        """手动导入当前平台 Cookie：粘贴浏览器已登录状态的 Cookie 请求头"""
        cookie = self.cookie_text.toPlainText().strip()
        if cookie.lower().startswith("cookie:"):
            cookie = cookie[7:].strip()
        if not cookie:
            self.status_label.setText("请先粘贴 Cookie")
            self.status_label.setStyleSheet(f"color: {theme.WARNING};")
            return

        pairs = {}
        for part in cookie.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k:
                    pairs[k.strip()] = v.strip()

        is_douyin = self._current_platform == 0
        # 必须有完整的登录态字段；过期/残缺串会把原来能用的 cookie 覆盖掉
        key_fields = ("sessionid", "sessionid_ss") if is_douyin else (
            "SESSDATA", "bili_jct", "DedeUserID",
        )
        missing = [k for k in key_fields if not pairs.get(k)]
        if missing:
            QMessageBox.warning(
                self, "提示",
                f"缺少登录字段：{'、'.join(missing)}\n请从浏览器复制完整 Cookie 请求头。",
            )
            return

        # 只写清洗后的 k=v 串（去掉换行/杂质），避免脏字符进 cookie.json
        clean = "; ".join(f"{k}={v}" for k, v in pairs.items())
        try:
            from core.config import ConfigManager
            cfg = ConfigManager()
            if is_douyin:
                cfg.update_douyin_cookie(clean)
                msg = f"抖音 Cookie 已保存（{len(pairs)} 个字段）"
                douyin_log(msg)
            else:
                cfg.update_bilibili_cookie(clean)
                msg = f"B站 Cookie 已保存（{len(pairs)} 个字段）"
                bili_log(msg)
            self.status_label.setText(msg)
            self.status_label.setStyleSheet(f"color: {theme.SUCCESS}; font-weight: bold;")
        except Exception:
            # 异常原文可能带出粘贴的 cookie 明文，绝不打进日志
            msg = "Cookie 保存失败，请检查文件内容或重试"
            self.status_label.setText(msg)
            self.status_label.setStyleSheet(f"color: {theme.DANGER};")
            douyin_log(msg, level=LogLevel.ERROR)

    # ==================== QR 图片显示 ====================
    def _show_qr_image(self, url: str):
        """在线程中生成二维码图片并显示"""
        try:
            import qrcode
            from io import BytesIO
            qr = qrcode.QRCode(border=2, box_size=8)
            qr.add_data(url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")

            buf = BytesIO()
            img.save(buf, format="PNG")
            buf.seek(0)

            qimg = QImage()
            qimg.loadFromData(buf.read())
            pixmap = QPixmap.fromImage(qimg)
            pixmap = pixmap.scaled(220, 220, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            self.qr_label.setPixmap(pixmap)
        except ImportError:
            from PyQt6.QtGui import QPainter, QFont, QPen
            pm = QPixmap(280, 280)
            pm.fill(Qt.GlobalColor.white)
            painter = QPainter(pm)
            painter.setPen(QPen(Qt.GlobalColor.black))
            painter.setFont(theme.app_font(10))
            text_lines = [
                "请安装 qrcode 库显示二维码:",
                "pip install qrcode[pil]",
                "",
                "或打开以下链接:",
            ]
            y = 50
            for line in text_lines:
                rect = painter.boundingRect(0, 0, 280, 20, Qt.AlignmentFlag.AlignCenter, line)
                x = (280 - rect.width()) // 2
                painter.drawText(x, y, line)
                y += 25
            painter.end()
            self.qr_label.setPixmap(pm)
            self.status_label.setText(f"二维码链接: {url[:60]}...")
            self.status_label.setStyleSheet(f"color: {theme.WARNING};")

    # ==================== 轮询控制 ====================
    def _start_bili_polling(self):
        self._poll_thread = QThread(self)
        self._poll_worker = _BiliQRPollWorker(self._qr_key, self._session)
        self._poll_worker.moveToThread(self._poll_thread)

        self._poll_worker.status_changed.connect(self._on_poll_status)
        self._poll_worker.login_success.connect(self._on_bili_login_success)
        self._poll_worker.login_failed.connect(self._on_bili_login_failed)

        self._poll_thread.started.connect(self._poll_worker.run)
        self._poll_thread.start()

    def _start_douyin_polling(self):
        self._poll_thread = QThread(self)
        self._poll_worker = _DouyinQRPollWorker(self._qr_token, self._csrf_token, self._session)
        self._poll_worker.moveToThread(self._poll_thread)

        self._poll_worker.status_changed.connect(self._on_poll_status)
        self._poll_worker.login_success.connect(self._on_douyin_login_success)
        self._poll_worker.login_failed.connect(self._on_douyin_login_failed)

        self._poll_thread.started.connect(self._poll_worker.run)
        self._poll_thread.start()

    def _stop_polling(self):
        if self._poll_worker:
            self._poll_worker.stop()
        if self._poll_thread and self._poll_thread.isRunning():
            self._poll_thread.quit()
            self._poll_thread.wait(2000)

    def _on_poll_status(self, msg: str):
        self.status_label.setText(msg)
        self.status_label.setStyleSheet(f"color: {theme.INFO};")
        qr_log(msg)

    # ==================== B站结果处理 ====================
    def _on_bili_login_success(self, auth: dict):
        self._stop_polling()
        self.cancel_btn.setEnabled(False)
        cookie_str = "; ".join(f"{k}={v}" for k, v in auth.items())
        try:
            from core.config import ConfigManager
            ConfigManager().update_bilibili_cookie(cookie_str)
            msg = f"B站登录成功！({', '.join(auth.keys())} 已保存)"
            self.status_label.setText(msg)
            self.status_label.setStyleSheet(f"color: {theme.SUCCESS}; font-weight: bold;")
            bili_log(msg)
        except Exception as e:
            msg = f"登录成功但保存失败: {e}"
            self.status_label.setText(msg)
            self.status_label.setStyleSheet(f"color: {theme.WARNING};")
            bili_log(msg, level=LogLevel.WARN)

    def _on_bili_login_failed(self, reason: str):
        self._stop_polling()
        self.cancel_btn.setEnabled(False)
        msg = f"登录失败: {reason}"
        self.status_label.setText(msg)
        self.status_label.setStyleSheet(f"color: {theme.DANGER};")
        bili_log(msg, level=LogLevel.ERROR)

    # ==================== 抖音结果处理 ====================
    def _on_douyin_login_success(self, auth: dict):
        self._stop_polling()
        self.cancel_btn.setEnabled(False)
        cookie_str = "; ".join(f"{k}={v}" for k, v in auth.items())
        try:
            from core.config import ConfigManager
            ConfigManager().update_douyin_cookie(cookie_str)
            msg = f"抖音登录成功！({', '.join(auth.keys())} 已保存)"
            self.status_label.setText(msg)
            self.status_label.setStyleSheet(f"color: {theme.SUCCESS}; font-weight: bold;")
            douyin_log(msg)
        except Exception as e:
            msg = f"登录成功但保存失败: {e}"
            self.status_label.setText(msg)
            self.status_label.setStyleSheet(f"color: {theme.WARNING};")
            douyin_log(msg, level=LogLevel.WARN)

    def _on_douyin_login_failed(self, reason: str):
        self._stop_polling()
        self.cancel_btn.setEnabled(False)
        msg = f"登录失败: {reason}"
        self.status_label.setText(msg)
        self.status_label.setStyleSheet(f"color: {theme.DANGER};")
        douyin_log(msg, level=LogLevel.ERROR)

    # ==================== 取消 & 关闭 ====================
    def _on_confirm(self):
        """点「确认」时的安全收尾：先停所有在途回调，再 accept。

        对齐 Rust catch_unwind + 串行锁的思路：在控件销毁前先让所有
        runJavaScript 回调 / cookieAdded 信号 / 定时器失效，避免它们
        在窗口销毁过程中触碰已释放的 C++ 对象（即"点确定崩溃"）。
        """
        if self._douyin_closing:
            return
        self._qr_generation += 1
        self._douyin_closing = True
        self._stop_polling()
        self._stop_douyin_web_login()
        if self._web_page_widget is not None:
            try:
                self._web_page_widget.close()
                self._web_page_widget.deleteLater()
            except Exception as e:
                douyin_log(f"确认时关闭离屏 WebView 异常: {e}", level=LogLevel.WARN)
            self._web_page_widget = None
            self._web_view = None
        self.accept()

    def _on_cancel(self):
        """取消当前操作"""
        self._qr_generation += 1  # 让在途二维码信号失效
        self._stop_polling()
        self._stop_douyin_web_login()
        if self._current_platform == 0:
            self._destroy_douyin_web_view()  # 抖音：销毁离屏 view，下次刷新重建
        self.cancel_btn.setEnabled(False)
        self.refresh_btn.setEnabled(True)
        self.progress_bar.hide()
        msg = "已取消，点击下方「刷新 Cookie」重新获取"
        self.status_label.setText(msg)
        self.status_label.setStyleSheet(f"color: {theme.TEXT_MUTED};")
        if self._current_platform == 0:
            douyin_log(f"已取消刷新操作")
        else:
            bili_log(f"已取消刷新操作")
        self.qr_label.clear()
        self.qr_label.setText("点击下方「刷新 Cookie」获取二维码，\n扫码后自动检测登录状态")

    def closeEvent(self, event):
        # 顺序很关键（对齐 Rust generation 取消）：
        # 1) 先递增 generation + 置 closing，让所有在途 runJavaScript 回调/
        #    cookieAdded 信号下一次检查就丢弃，不再触碰正在销毁的控件。
        # 2) 停定时器 / worker；3) 最后才销毁离屏 WebView 窗口。
        # 旧顺序是先 stop 再 deleteLater，在途回调会在控件销毁后落地 → 点确定崩溃。
        self._qr_generation += 1
        self._douyin_closing = True
        self._stop_polling()
        self._stop_douyin_web_login()
        if self._web_page_widget is not None:
            try:
                self._web_page_widget.close()
                self._web_page_widget.deleteLater()
            except Exception as e:
                douyin_log(f"关闭离屏 WebView 异常: {e}", level=LogLevel.WARN)
            self._web_page_widget = None
            self._web_view = None
        super().closeEvent(event)
