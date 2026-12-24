# MHY_Scanner_py

米哈游扫码登录器（Python 版），基于 PyQt6 的米哈游游戏账号扫码登录工具。

来源与参考：

- C++ 侧实现参考 [loqwe/ErYouScanner](https://github.com/loqwe/ErYouScanner)（v2.0.2，原 `loqwe/MHY_Scanner2`）
- 原始项目 [DSVVA/MHY_Scanner](https://github.com/DSVVA/MHY_Scanner)（原 `Theresa-0328/MHY_Scanner`）
- 本仓库 fork 自 `MR-LIYA/MHY_Scanner`（GitHub 原仓库已 404；现可在 [GitCode 镜像](https://gitcode.com/MR-LIYA/MHY_Scanner) 查看）

- **当前版本**：`2026.12.25`（版本号即更新日期，统一定义于 `utils/update.py` 的 `VERSION`）
- **项目主页**：<https://github.com/xiaomaimainp/MHY_Scanner_py>

> 自用分支，**不做自动更新**：「帮助 → 项目主页」直接跳转仓库页面，不下载、不安装安装包；「设置 → 我的平台账号」查看抖音/B站自己的头像、用户ID与编号。
> 版本号按更新日期命名（`YYYY.MM.DD`），与原 fork 的 `1.0.x` 迭代号区分；每次改动代码即改为当天日期。

首次运行需等待片刻以生成配置文件。

---

## 功能特性

- **扫码登录**：基于 hoyolab Passport API，米游社 APP 扫码确认后直接返回 Token
- **短信登录**：手机号 + 验证码登录，触发风控时自动弹出极验 v4 滑块
- **Cookie 登录**：粘贴 SToken Cookie 直接登录（`stuid` + `stoken` + `mid`）
- **B站崩坏3登录**：BiliBili 服账号密码登录
- **Cookie 刷新**：抖音 / B站 Cookie 刷新（设置 → 刷新Cookie），打开窗口或切换平台即自动生成二维码，另支持手动导入 Cookie；抖音走真实浏览器页面 + 抓码钩子，连续刷新稳定出码
- **我的平台账号**：查看抖音 / B站自己的头像、用户ID与编号（设置 → 我的平台账号），支持单独「注销」该平台 Cookie 回到游客态
- **屏幕扫描**：监视屏幕中出现的游戏内二维码，一键确认登录
- **直播流扫描**：从 B站 / 抖音直播间实时检测二维码并自动登录；输入框支持**粘贴完整链接/分享文案自动识别平台并提取房间号**（`b23.tv` / `v.douyin.com` 短链自动跟随跳转）
- **直播间历史**：历史直播间下拉显示头像、开播/未开播/未查询状态、标题与主播名；支持点击文本区展开、删除键移除历史，启动时后台刷新状态
- **扫码容错**：增加 `app_id + ticket` 硬门槛，过滤活动码/抽奖码误报的 `-104`；`-107 二维码已被使用` 等待下一张、`-106` 过期时从最近 8 条 ticket 环形缓冲「过期即换」再试（≤2 次），并在失败后停止后续确认流程
- **低延迟扫码链路**（2026.12.25）：ffmpeg 固定 1280×720 `gray` 直通 + 单槽位最新帧；`zxingcpp` 快路径（1280×720 实测 2.3–3.1ms，原生多码、多码过滤排序）+ 后台 L4（Otsu/2× 放大 + `zxingcpp` → `WeChatQRCode` CNN 兜底，1s 限频不阻塞主路）；`-106` 过期即换缓冲 ticket；`[SCAN-STATS]` 每 5s 输出拉流/ decode P95、丢帧与生效引擎，登录收尾输出 `panda_ms/scan_ms/confirm_ms/total_ms`；日志脱敏覆盖 ticket/tk 的 dict 与 URL 形式
- **多账号管理**：多账号存储、默认账号标记、服务器与备注编辑
- **五种游戏**：崩坏3、原神、星穹铁道、绝区零、星布谷地
- **双服务器**：官服 + BiliBili 服（崩坏3）
- **开关项**：自动二次确认（默认开）、登录后自动退出（默认关）、窗口置顶（默认关，仅当前会话、不持久化）、监视直播间时联动监视屏幕（默认关）
- **内置配置编辑器**：JSON 语法高亮、行号、智能缩进、缩放

---

## 支持的游戏与服务器

| 游戏 | 官服 | BiliBili 服 |
| ------ | :----: | :-----------: |
| 崩坏3 (Honkai Impact 3rd) | ✅ | ✅ |
| 原神 (Genshin Impact) | ✅ | ❌ |
| 星穹铁道 (Honkai: Star Rail) | ✅ | ❌ |
| 绝区零 (Zenless Zone Zero) | ✅ | ❌ |
| 星布谷地 (HYG) | ✅ | ❌ |

---

## 系统要求

| 项目 | 要求 |
| ------ | ------ |
| 操作系统 | Windows 10 21H2 及以上（主要测试环境） |
| Python | 3.8+ |
| 内存 | 建议 4GB+ |
| FFmpeg | 直播流扫描需要（系统二进制，须加入 PATH，详见下方） |
| VC++ Redist | 运行打包 exe 需要，[下载地址](https://aka.ms/vs/17/release/vc_redist.x64.exe) |

### FFmpeg（直播流扫描必需）

代码通过 `subprocess` 调用系统 `ffmpeg` 二进制拉流（**不是** pip 包，也非 `ffmpeg-python`），需满足两点：① 已安装 `ffmpeg.exe`；② 其所在目录已加入系统 `PATH`。

**1. 检查是否已安装** —— 命令提示符执行：

```bash
ffmpeg -version
```

能输出版本号即为就绪；若提示"不是内部或外部命令"，则需安装。

**2. 安装（任选其一）**：

- 包管理器（推荐）：`winget install Gyan.FFmpeg`，或 `scoop install ffmpeg` / `choco install ffmpeg`
- 手动：从 <https://www.gyan.dev/ffmpeg/builds/> 下载 `ffmpeg-release-essentials.zip`，解压后将 `bin` 目录（含 `ffmpeg.exe`）的完整路径加入系统环境变量 `PATH`，重启终端生效

**3. 运行测试**：

- 再次执行 `ffmpeg -version` 确认安装成功；
- 在程序中点「监视直播间」并输入一个**正在直播**的 B站 / 抖音 房间，状态栏出现"正在监视直播间 ..."且**不**报"无法获取直播流"，即代表 ffmpeg 拉流正常；
- 若未安装 ffmpeg，程序会回退 `cv2.VideoCapture`，但 B站流因缺少 `Referer/Origin` 头会返回 403，抖音等场景也更易失败，故**直播流扫描务必安装 ffmpeg**。

---

## 安装（源码运行）

```bash
git clone https://github.com/xiaomaimainp/MHY_Scanner_py.git
cd MHY_Scanner_py
pip install -r requirements.txt
python main.py
```

> `curl_cffi`（模拟真实 TLS 指纹、绕过 WAF `-3503`）与 `PyQt6-WebEngine`（极验滑块、抖音 Cookie 刷新必需）都已包含在 `requirements.txt` 中，无需单独安装。代码在缺少 `curl_cffi` 时会自动回退 `requests`。

---

## 使用说明

### 扫码登录

1. 点击「扫码登录」，选择游戏和服务器
2. 用米游社 APP 扫描屏幕上显示的二维码
3. 手机点击「确认登录」，Token 自动获取并保存到账号列表

> 基于米游社 Passport API（`passport-api.mihoyo.com`），确认后 Token 通过 `Set-Cookie` 直接返回，无需 ticket 兑换。

### 短信登录

1. 点击「短信登录」，输入手机号后发送验证码
2. 若触发风控（`-3101`），会自动弹出极验滑块，完成验证后自动重发验证码
3. 输入收到的验证码即可登录

### Cookie 登录

1. 点击「Cookie 登录」，粘贴 `stuid=xxx; stoken=xxx; mid=xxx`
2. 选择游戏和服务器，点击登录

### B站崩坏3 登录

1. 点击「B站崩坏3」，输入 B站 账号密码
2. 登录成功后账号自动保存

### 屏幕 / 直播流扫描

1. 「直播平台」选择 BiliBili 或抖音；「直播间」可直接粘贴完整链接或分享文案（如 `https://live.bilibili.com/23808550`），程序**自动识别平台并提取房间号**，也可纯手动填 ID
2. 点击「监视直播间」开始直播流扫描（直播间为空会提示输入）；点击「监视屏幕」则监视屏幕中出现的游戏内二维码，无需填房间号
3. 游戏内打开扫码登录界面，程序自动检测并确认
4. 历史下拉每项带绿/红/黄灯显示开播/未开播/未查询状态（启动时后台查询；点输入框右侧 ↻ 可手动重查该房间）

> 直播流二维码可能被其他账号扫过，此时服务端返回 `-107 二维码已被使用`。程序会提示"等待下一张二维码"并继续扫描，不弹错误框、不中断，等画面上出现新二维码即可。

### 直播间历史

- 输入房间号或完整链接后回车/失焦，会自动归一化并加入当前平台历史（最多 10 条）
- 下拉项显示头像、状态灯、平台标识、标题、主播名、更新时间；点击删除键可移除该历史
- 启动时后台批量刷新历史房间状态；切换平台时会使旧平台在途详情结果失效

### 账号管理

| 操作 | 方式 |
| ------ | ------ |
| 设为默认账号 | 右键账号 → 设为默认（左侧圆点标记） |
| 编辑备注 | 双击备注列 |
| 编辑 MID | 右键 → 编辑 MID |
| 添加/修改/移除默认账号 | 右键或顶部账号管理 |
| 删除账号 | 右键 → 删除账号 |

---

## 配置说明

配置文件位于 `Config/` 目录。

### config.json（应用设置）

| 配置项 | 类型 | 默认值 | 说明 |
| ------ | ---- | ------ | ---- |
| `auto_exit` | bool | `false` | 登录成功后自动退出 |
| `auto_login` | bool | `true` | 自动二次确认登录 |
| `auto_start` | bool | `false` | 监视直播间时联动监视屏幕 |
| `last_platform` | int | `0` | 上次使用的直播平台 |
| `last_room_id_douyin` | string | `""` | 抖音上次使用的直播间号 |
| `last_room_id_bilibili` | string | `""` | B站上次使用的直播间号 |
| `room_history_douyin` | list | `[]` | 抖音直播间历史（最多 10 条） |
| `room_history_bilibili` | list | `[]` | B站直播间历史（最多 10 条） |
| `room_details` | object | `{}` | 房间状态缓存（key 如 `bili:123` → 开播状态/标题/主播） |
| `platform_profiles` | object | `{}` | 自己的平台账号缓存（`douyin` / `bilibili` → 昵称、用户ID、编号、头像URL） |
| `log_output_mode` | string | `"console"`（源码）/ `"file"`（打包） | 日志输出模式 |
| `log_level` | int | `0`（源码）/ `2`（打包） | 0=DEBUG, 1=INFO, 2=WARN, 3=ERROR |
| `editor_font` | object | `{"english_family": "Consolas", "chinese_family": "Microsoft YaHei", "size": 11, "bold": false, "italic": false}` | 配置编辑器字体（可在编辑器内修改并持久化） |

> 源码运行默认 `console` + `0`（DEBUG），打包后默认 `file` + `2`（WARN）。

### userinfo.json（账号数据）

格式兼容 C++ 版 MHY_Scanner。设置环境变量 `MHY_USERINFO_PATH` 指向 C++ 项目的 `userinfo.json` 即可数据互通：

1. `Win + R` → `sysdm.cpl` → 高级 → 环境变量
2. 用户变量新建 `MHY_USERINFO_PATH`，值为完整路径（如 `D:\MHY_Scanner\Config\userinfo.json`），重启程序生效

`type` 字段映射：`"官服"` → 官服/原神，`"崩坏3B服"` → B服/崩坏3。

---

## 项目结构

```text
MHY_Scanner_py/
├── main.py                     # 程序入口（版本号统一管理）
├── requirements.txt            # 依赖清单
├── api/
│   ├── api.py                  # 米哈游 API（扫码 / 短信登录 / 游戏内二维码 / Token 交换）
│   └── bsgamesdk.py            # B站 SDK（崩坏3 B服 账号密码登录）
├── core/
│   ├── config.py               # 配置管理（单例，兼容 C++ userinfo.json）
│   ├── user_profile.py         # 自己的抖音/B站账号信息读取（头像/ID/编号）
│   └── logger.py               # 日志系统（控制台 / 文件，多标签分类）
├── scanner/
│   ├── scanner.py              # 屏幕 + 直播流二维码扫描器
│   └── livestream.py           # 直播流获取（B站 / 抖音）
├── ui/
│   ├── main_window.py          # 主窗口（账号管理 / 扫描控制 / 菜单栏）
│   ├── login_window.py         # 登录窗口（4 种登录方式 Tab）
│   ├── geetest_verify.py       # 极验滑块验证对话框（v3 / v4）
│   ├── account_manager.py      # 账号管理器
│   ├── config_editor.py        # 内置配置编辑器
│   ├── cookie_refresh_dialog.py # Cookie 刷新（抖音/B站，打开即出二维码）
│   ├── profile_dialog.py       # 我的平台账号（自己的头像/ID/编号）
│   ├── icons/                  # 平台图标资源
│   ├── room_dialog.py          # 直播间下拉、状态 delegate + 状态查询线程
│   └── theme.py                # 字体令牌、图标、圆角头像等基础 UI 能力
├── utils/update.py             # 版本信息（日期命名）+ 程序重启（无自动更新）
├── hooks/                      # PyInstaller 打包钩子
├── Config/                     # 配置文件（自动生成）
└── log/                        # 日志目录（自动生成）
```

---

## 编译打包

```bash
pip install pyinstaller
pyinstaller --onefile --windowed \
    --name="MHY_Scanner" \
    --add-data="Config;Config" \
    --add-data="ui/icons;ui/icons" \
    --hidden-import=curl_cffi \
    --hidden-import=pyzbar \
    --hidden-import=PIL \
    --additional-hooks-dir=hooks \
    main.py
```

- `curl_cffi` 建议打包以提升扫码成功率
- `hooks/` 确保子模块被正确收集
- 打包后日志默认输出到 `log/` 而非控制台
- 运行 exe 需安装 VC++ Redist；直播流扫描需 FFmpeg 在 PATH

---

## 注意事项

1. **米游社 APP**：扫码登录需手机安装米游社 APP 并登录目标账号
2. **B站崩坏3**：仅支持崩坏3 BiliBili 服
3. **直播流扫描**：需安装 FFmpeg，且非免流直播间
4. **网络环境**：需可正常访问米哈游 API
5. **配置编辑器**：修改前建议备份，格式错误可能导致程序异常

### WAF 风控

- 米哈游 API 有 WAF 风控（错误码 `-3503`）
- **扫码登录**（自生成二维码）走 hoyolab Passport API，策略较宽松、轮询稳定
- **屏幕扫描**（游戏内二维码）走 hk4e-sdk 端点，仍可能触发
- 已随 `requirements.txt` 安装 `curl_cffi` 模拟真实 TLS 指纹（缺失时自动回退 `requests`）；轮询间隔已加 0~500ms 随机抖动

### 日志

- 位于 `log/`，按启动会话切分为 `mhy_scanner_<session_id>.log`，并用硬链接维护固定入口 `mhy_scanner.log`；最多保留最近 10 份会话日志
- 源码运行输出控制台（DEBUG），打包后输出文件（WARN）；启动/退出、扫码分流等关键路径用 always 日志强制落盘
- 日志已脱敏：`stoken` / `ltoken` / `mid` / 各类 token / 手机号 / 邮箱统一打码，`ticket` 只保留前 8 位，流地址只记长度
- 标签分类：`Main` / `GUI` / `Config` / `ConfigEditor` / `CookieRefresh` / `PlatformAccount` / `BiliBili` / `DouyinLive` / `Geetest` 等

---

## 依赖清单

运行时依赖（即 `requirements.txt`，下列版本为**本机测试通过的参考版本**，供安装时参考；`requirements.txt` 未固定版本号）：

| 依赖 | 本地版本 | 用途 | 备注 |
| ------ | ------- | ------ | ------ |
| PyQt6 | 6.11.0 | GUI 框架 | |
| PyQt6-WebEngine | 6.11.0 | 极验滑块验证、Cookie 刷新浏览器内核 | **必需**（已含在 requirements） |
| opencv-contrib-python | 5.1.0.95 | 图像取帧、Otsu/透视预处理与 `cv2.wechat_qrcode` 后台兜底 | 含 contrib，替代普通 opencv-python；5.1 wheel 已内嵌 WeChat 模型，无需外部模型文件 |
| numpy | 2.5.1 | 帧数组处理 | opencv 依赖 |
| requests | 2.34.2 | 所有 HTTP 请求 | |
| Pillow | 12.3.0 | 图片二维码生成（`qrcode[pil]`） | |
| mss | 10.2.0 | 屏幕截图 | |
| zxing-cpp | 3.2.2 | 二维码解码主引擎（导入名 `zxingcpp`） | 1280×720 灰度实测 2.3–3.1ms，快于 pyzbar 4–5 倍、原生多码；缺失时自动回退 pyzbar |
| pyzbar | 0.1.9 | `zxingcpp` 缺失时的二维码解码兜底 | 需系统 zbar 库 |
| qrcode | 8.2 | 生成登录二维码 | |
| cryptography | 49.0.0 | BSGamesdk RSA 签名 | |
| curl_cffi | 0.16.0 | 模拟真实 TLS 指纹绕过 WAF | 已列入 `requirements.txt`；缺失时自动回退 `requests` |

**系统级依赖（非 pip 包）**：

- **FFmpeg**：直播流扫描需要，必须是系统安装的 `ffmpeg` 可执行文件并加入 PATH（代码通过 `subprocess` 调用，**不是** `ffmpeg-python` 这个 pip 包）
- **VC++ Redist**：运行打包 exe 需要

**打包工具（开发环境单独装，不进运行时依赖）**：

- `PyInstaller==6.21.0`（`hooks/` 下含 `pyzbar` / `PIL` / `curl_cffi` 收集钩子）

> 已剔除的陈旧条目：`python-dateutil`、`ffmpeg-python` 此前误列于此，二者均未在代码中使用。
> `pywin32` 本地未安装、代码中无引用，无需添加。

---

## 更新日志

> 版本号即更新日期，按改动当天填写；无迭代版本号。

### 2026.12.25

- **基线修复**：`api/api.py` 中模块级 `app_id_for` 误插进 `MhyApi` 类体（吞掉 20 个方法，导致 `panda_scan_qrcode` 缺失报 `AttributeError`）已移回模块顶层；`select_default_account` 在默认账号为空时自动选中首行，避免扫到码却因未选账号跳过确认。
- **低延迟直播拉流**：`scanner/scanner.py` 重写 `_make_ffmpeg_iter`——固定 1280×720 + `format=gray` 直通、`flush_packets`、`probesize 262144 / analyzeduration 100000`、`-map 0:v:0? -an -sn -dn -fps_mode passthrough`、`stderr` 后台 drain、失败回退 `524288/300000` 并附 stderr 尾部；实测去掉 `+nobuffer`（本机静默 0 帧）与 `-avioflags direct`（`Packet mismatch 0 11 11`）后 ~263ms 出首帧。
- **解码分层与组件选型**：`zxingcpp` 接入快路径（8 场景 × 6 引擎 1280×720 实测 2.3–2.8ms，重模糊与同帧三码均命中），`pyzbar` 降级为兜底；Otsu 与 `cv2.QRCodeDetector`（40–50ms）移出快路径；后台 L4（1s 限频 + 720p 输入）在 2× 放大/Otsu 后用 `zxingcpp`、最终 `WeChatQRCode` CNN 兜底；`requirements.txt` 新增 `zxing-cpp`。
- **恶意快速切码适配**：多码全解 + `is_game_login_qr`/`get_game_type_from_url` 过滤排序；`deque(maxlen=8)` ticket 环形缓冲 + 已发送黑名单；`panda_scan` 返回 `-106` 时从缓冲取更新未发送 ticket 再试（≤2 次、间隔 50ms）。
- **v2_ 凭据热路径减负**：对齐 ErYouScanner / DSVVA-MHY_Scanner，扫码热路径不再做 `exchange_v2_to_stoken` 三级探测（原固定 ~0.85s）；`MhyApi` 加 3600s TTL `_v2_cache`，`select_account_by_row` 触发 `_prewarm_v2_exchange` 后台预兑换（成功落盘长效 stoken，失败缓存结论）。实测 QR 命中→登录成功由 1.69s 降至 **0.767s**（快 54%）。
- **日志与脱敏**：`[SCAN-STATS]` 每 5s 输出 `reader_fps/decode_fps/decode_avg/decode_p95/decode_max/dropped/hits/emits/frame/engine`；ffmpeg 成功打开打印脱敏生效命令；登录收尾打印 `status/panda_ms/scan_ms/confirm_ms/total_ms`；`core/logger.py` 修 `_TICKET_RE` 覆盖 `'ticket': '...'` 与 `tk=`；`[exchange_v2]` 记录缓存命中/结论。
- **版本**：`utils/update.py` 与 README 版本号更新为 `2026.12.25`。

### 2026.12.10

- **对齐 Rust 已验证实现**（P0）：修复抖音「点确定」崩溃（确认按钮先失效在途回调、停 worker、销毁离屏 WebView 再 accept）；`app_id` 兜底改用 `app_id_for(game)`，新增 `app_id + ticket` 硬门槛过滤活动码/抽奖码，`panda_scan` 按 `-104 / -106 / -107` 分流提示且失败即停后续确认。
- **新增星布谷地**（P0）：`GameType.HYG = 13` / `biz_key = hyg_cn`，补齐 scan / confirm / query 端点、app_id 映射、游戏下拉与账号名称显示。
- **抖音扫码稳定性**（P1）：generation 机制丢弃旧轮次迟到回调；每次刷新重建 WebView + off-the-record profile，不再复用残留 Cookie；抓码 hook 改为 `DocumentCreation` + `MainWorld` 注入（页面脚本执行前），补齐主动点登录按钮、DOM 兜底抓码与黑白像素过滤；页面加载/点按钮/抓码/失败诊断全程可追溯。真机连续多次刷新均能出码并完成扫码登录。
- **日志**（P1）：按会话切分 `mhy_scanner_<session_id>.log` + 硬链接 latest，保留最近 10 份；新增 `always` 日志绕等级过滤、ticket 前 8 位脱敏、抓码诊断心跳与耗时统计。
- **平台账号**：账号信息获取失败时清除旧缓存并展示未登录态，避免注销/Cookie 过期后仍显示上一个账号；每个平台卡片新增「注销」按钮，清 Cookie + 缓存并关掉残留抖音登录窗口。
- **工程**：`优化.md` 加入 `.gitignore`；版本号统一为 `2026.12.10`。

### 2026.12.02

- **UI 剥离/回退（保留功能）**：去掉全局 QSS 接入、自绘标题栏/缩放手柄与 `MBox` 样式层，恢复系统原生窗口与 `QMessageBox`；`ui/theme.py` 仅保留字体令牌/图标/圆角头像等基础能力（`build_qss()` 保留未接入）。主窗口回退旧版尺寸/间距/普通按钮/表格样式，账号表头与选中态恢复旧视觉；下拉仍保留头像、三态状态、标题、删除键等信息展示。
- **直播间交互与详情修复**：`RoomCombo` 文本区点击可展开历史；空历史提示；房间详情保存后立即刷新历史；切平台先递增 `_room_info_token`，避免旧平台在途结果刷错当前界面；删除键直删、右键不误删；下拉删除键按下态对齐修正。
- **抖音详情解析修复**：`scanner/livestream.py` 的 `fetch_room_detail` 兼容 `data.room` / `data.data[0]` / `data.data` 及 `owner/user` 回退，修复部分抖音房间查不到主播/标题/头像的问题（如 `764834816589` 实测可查）。
- **抖音扫码登录接口**：参考 douflow 的做法改为浏览器驱动——WebEngine 加载官方 `douyin.com/user/self` 页（桌面 Chrome UA），注入 XHR/fetch 钩子拦截官方 `get_qrcode`/`check_qrconnect` 响应，把二维码显示到原生 QLabel、WebView 退到后台继续驱动轮询；不再自己请求会返回 `error_code 22 非法应用` 的 passport 接口。Cookie 仍从 CookieJar 收割。
- **状态刷新与性能**：`StatusCheckWorker` 改为 4 线程并行批量刷新，stop 后不 emit（单个在途 HTTP 请求仍无法硬中断）；`round_pixmap` 增加 `(cacheKey,size,radius)` 小缓存，减轻下拉/头像重绘开销。
- **清理与配置**：删除未使用的 `ui/add_account_dialog.py`，清理 `_pill`、未用导入、隐藏 `room_info_label` 残留更新、`room_avatars/get_room_avatar/update_room_avatar` 死代码路径；`room_history` 上限 5→10（`core/config.py`）；`utils/update.py` 版本号更新为 `2026.12.02`。
- **本轮 git 工作区改动（未提交）汇总**：
  - `ui/config_editor.py`：列出 Config 目录下全部 3 个 json，不再过滤掉 `config.json`。
  - `ui/cookie_refresh_dialog.py`：抖音二维码改由原生 QLabel 显示、WebView 移到离屏独立窗口后台驱动；进度条改 4px 细条；打开窗口/切换平台自动生成二维码；二维码出现或过期后恢复「刷新Cookie」按钮。
  - `core/user_profile.py`、`ui/profile_dialog.py`（新增），`core/config.py`：设置菜单「我的平台账号」读取并缓存抖音/B站自己的头像、用户ID与编号，支持刷新。
  - `core/logger.py`：新增 `CookieRefresh` / `PlatformAccount` / `ConfigEditor` / `Geetest` 独立日志 tag，并修复 `geetest_log` 调用不存在方法的 bug。
  - `ui/main_window.py`：设置菜单入口替换、主播名完整显示（不再截尾字）；扫描按钮去图标，运行时绿底「监视中」、悬停变红底「停止监视」，并去掉焦点虚线框；更新应用内更新日志。

### 2026-11-29

- **二维码已用容错**：`PandaScanQRCode` 返回 `-107 二维码已被使用` 时（`api/api.py` 携带 retcode，新增 `PANDA_RETCODE_QR_USED` 常量），不再弹「扫码确认失败！」误导弹窗、不中断扫描，改为日志提示「二维码已被使用，等待下一张二维码…（第 N 次）」并继续扫描；`_last_ticket` 保持不变以防同一张失效码被逐帧重复提交
- **直播间输入智能化**（参考 ErYouScanner / 本仓库 C++ 版）：
  - 输入框 `QLineEdit` → 可编辑 `QComboBox`，去掉 12 位数字限制；支持粘贴完整链接/分享文案自动识别平台并提取房间号，`b23.tv` / `v.douyin.com` 短链 HEAD 跟随跳转
  - 新增 `normalize_bili_room_id` / `normalize_douyin_room_id` / `detect_live_platform` / `normalize_room_input`（`scanner/livestream.py`）
  - 平台自动识别后联动切换下拉；失焦/回车归一化；历史下拉选中即加载
- **直播间管理界面**（`ui/room_dialog.py`）：历史下拉项带开播/未开播状态灯（绿/红，参考 ErYouScanner `LiveRoomItemDelegate`）；菜单「直播间管理 → 管理直播间…」支持添加/删除/设为当前/刷新状态；启动时后台批量查询状态（最多 20 个），B站主播名走 `get_anchor_in_room` 接口
- **配置扩展**：`config.json` 新增 `room_history_douyin/bilibili`、`room_details`；删除房间时**同时清理两个平台的历史与详情缓存**及各账号引用，避免同一房间号在两个平台各存一份导致「删了又冒出来」
- **布局调整**：直播间区域改为单行紧凑排布（标签固定 60px、平台下拉 96px、直播间输入框占满剩余宽度）；账号表格与直播间管理表格表头/数据居中，列宽优化（UID/服务器按内容，用户名/备注拉伸）
- **Pylance 修复**：`curl_requests.Session()` 加 `assert` 收窄 Optional；RSA 公钥用 `cast(rsa.RSAPublicKey, ...)` 消除 encrypt 属性误报
- **版本号统一**：`utils/update.py`、`README.md`、程序内更新日志统一为 `2026.11.29`

> 本次直播间链接解析/状态灯参考自 GPL-3.0 的 ErYouScanner，自用不受影响；若对外分发请遵守相应开源许可。抖音链接解析与状态灯建议实际直播场景验证一次。

### 2026-11-28

- **B站选流升级**：借鉴 ErYouScanner 的实现，`getRoomPlayInfo` 参数放宽为 `codec=0,1` / `format=0,1,2` 并补 `platform=web` / `ptype=8`；不再盲取 `stream[0]`，改为遍历所有候选、**优先 `http_stream + flv + avc`**，找不到再退回第一个可用地址
- **抖音容错升级**：借鉴 ErYouScanner v2.0.2 的实现 —— 新增 ttwid 自动抓取与缓存，API 首次失败（风控/空响应）时强制刷新 ttwid 重试一次；流地址解析从 2 条路径扩到 4 种策略（画质阶梯 `origin→uhd→hd→sd→ld→md` 的 FLV → 任意画质 FLV → HLS → `pull_datas` / `flv_pull_url` / `hls_pull_url_map`）
- **屏幕截图兼容修复**：移除对 mss 私有属性 `_monitors` 的置空 hack——老版本 mss 下触发 `AttributeError: 'NoneType' object has no attribute 'append'`；现在直接用公开的 `sct.monitors` 属性，兼容所有 mss 版本
- **许可证**：`LICENSE` 版权行由原作者 `MR-LIYA` 改为 `xiaomaimainp`

> 注意：B站/抖音选流升级借鉴自 GPL-3.0 的 ErYouScanner，自用不受影响；若对外分发请遵守相应开源许可。抖音容错逻辑因本地不常用抖音，建议实际使用时验证一次。

### 2026-11-26

- **账号预检禁用**：参考 ErYouScanner v2.0.3 的 `account_precheck=disabled` 做法，官服扫码不再预先调用 `getCookieAccountInfoBySToken` 校验 stoken，登录态交给后续 passport 扫码/确认接口判断。开关见 `ui/main_window.py` 的 `ACCOUNT_PRECHECK_ENABLED`，如需恢复预检可改回 `True`
- **依赖清单**：`requirements.txt` 列出运行时依赖（未固定版本号，按本机测试通过的版本可参考下方「依赖清单」表）；剔除误列的 `python-dateutil`、`ffmpeg-python`，`pywin32` 本地未安装且代码无引用
- **FFmpeg 说明**：补充系统级安装（`winget`/手动下载加 PATH）与运行测试方法，明确其为系统二进制而非 pip 包

> 注意：本项目实测**未出现** `-464`（该错误出现在 C++ 版 ErYouScanner），本次预检禁用是参考同类项目的预防性改动。实测中出现的 `v2_ 兑换失败(retcode=1001)` 属**非致命警告**——兑换失败后仍会用原始 token 走 passport 扫码/确认，登录可正常完成，无需重新短信登录。

### 2026-10-22

- **极验升级 v4**：改用 `static.geetest.com/v4/gt4.js`（`/static/js/gt4.js` 实测 404，会导致窗口空白）；v4 配置必须带 `userInfo:{"session_id":...}`，否则服务端回 `-3102 图片验证码失败`
- **极验渲染**：采用 `product:'bind'` + `showCaptcha()`，并加看门狗——2.5 秒内无可见极验元素时自动回退 `popup` + `nativeButton`，保证窗口不空白
- **结果回传**：QtWebEngine 下重写 `QWebEnginePage.acceptNavigationRequest` 拦截 `geetest://`（未注册 scheme 不会触发 `urlChanged`，结果会永远收不到）
- **登录身份修正**：短信登录改用米游社身份 `app_id=bll8iq97cem8`（原游戏客户端 `c76ync6mutq8` 只下发 `v2_` 短期 token，导致扫码二次确认恒 `-100`）
- **日志脱敏**：`stoken` / `mid` / 手机号等统一打码
- **配置保存**：原子写（临时文件 + `os.replace`）+ `RLock`，对齐 C++ `QSaveFile`
- **版本与更新**：版本号改为日期命名（`2026.10.22`）；移除自动更新与安装包下载，菜单改为「打开项目主页」跳转仓库；仓库地址统一改为 `xiaomaimainp/MHY_Scanner_py`
- `v2_token → stoken` 兑换实验代码移入 `api/api_test.py`，已加入 `.gitignore`

### 2026-07

- **直播流扫描**：改用 FFmpeg 子进程管道读帧（对齐 C++ `avformat_open_input`），按平台注入 HTTP 头（B站缺 `Referer`/`Origin` 会 403）；保留 `cv2.VideoCapture` 回退
- **官服扫码**：补齐 `x-rpc-app_id` / `x-rpc-device_id` 头
- **自动监视语义修正**：原「启动时自动监视屏幕」改为「监视直播间时联动监视屏幕」，重启不再自动触发

### 2026-06

- 新增 Cookie 刷新（抖音直接刷新，B站需扫码登录提取登录态）
- 验证码暂不支持 HarmonyOS 及 iOS

---

## 开源协议

本项目仅供学习交流使用，请勿用于非法用途。

## 参考项目

- [xiaomaimainp/MHY_Scanner](https://github.com/xiaomaimainp/MHY_Scanner) — 本项目的 C++ 版（fork 自 DSVVA/MHY_Scanner），功能相仿但实现有差异（如 DXGI 抓屏、多线程解码）
- [MR-LIYA/MHY_Scanner](https://gitcode.com/MR-LIYA/MHY_Scanner) — 本仓库 fork 来源（GitHub 原仓库已 404，现可在 GitCode 查看）
- [loqwe/ErYouScanner](https://github.com/loqwe/ErYouScanner) — 同类 C++ 扫码器，本项目部分实现与之相仿（如选流、直播容错），二游扫码 v2.0.2（原 `loqwe/MHY_Scanner2`）
- [DSVVA/MHY_Scanner](https://github.com/DSVVA/MHY_Scanner) — 原始项目（原 `Theresa-0328/MHY_Scanner`）