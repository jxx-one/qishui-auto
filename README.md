# qishui-auto · 自动看广告（GUI）

Windows 桌面自动化工具：通过 **ADB + 本地 OCR** 识别手机屏幕上的广告按钮并自动点击，支持竖屏实时影像、倒计时等待、弹窗处理、奖励天数识别、日志留存。

> 本项目只使用 USB 连接，不包含无线 ADB 功能。

---

## 一、功能特性

- **竖屏实时影像**：优先使用 scrcpy H.264 流（约 20–30 FPS），画面按真机比例显示在深色手机框内；没有 scrcpy 时自动回退截图模式
- **本地 OCR**：RapidOCR 识别 `领取奖励 / 领取 / 继续观看 / 领取成功 / 我知道了`
- **奖励进度识别**：自动解析广告页上的「第3日无损音质」「第 5 天」「第十日」等文案，在界面上显示当前进行到第几日
- **倒计时等待**：解析「N 秒后可领取」，倒计时结束再点
- **弹窗处理**：
  - 「继续观看」弹窗优先点击，避免视频被暂停后倒计时冻结
  - 同一倒计时数值持续不变时判定冻结，自动跳过等待
- **防卡死**：直播间自动返回；广告外连续未命中自动返回
- **日志留存**：运行日志和识别历史追加写入 `logs/`，重启自动回读
- **启动前 ADB 初始化**：检测到 ADB 接口但 `adb devices` 看不到设备时，自动请求管理员权限修复（启用设备 + 写 Google GUID + 重启设备节点）
- **单文件打包支持**：可以把 adb、scrcpy 一起嵌进 exe（见第十一节）

---

## 二、界面布局

浅色圆角卡片风格，窗口分四块：

```
┌──────────────┬───────────────┬────────────────────┐
│ 手机实时影像 │ 手机信息      │ 重点识别           │
│ （竖屏手机框）│ 运行统计      │ （通高 OCR 表格）  │
│              │ 奖励进度      │                    │
├──────────────┴───────────────┴────────────────────┤
│ 运行日志（整条通栏）                               │
└───────────────────────────────────────────────────┘
```

| 区域 | 说明 |
|------|------|
| 手机实时影像 | 深色手机机身 + 圆角屏幕，按真机比例自动缩放；命中的 OCR 目标会标框 |
| 手机信息 | 机型、Android 版本、分辨率、电量、网络、IP |
| 运行统计 | 点击次数、轮次、用时、影像模式与帧率 |
| 奖励进度 | 大号数字显示「第 N 日」，由广告页 OCR 自动识别 |
| 重点识别 | OCR 历史记录（时间 / 文本 / 置信度 / 坐标 / 命中），命中行浅绿高亮，未命中显示「—」 |
| 运行日志 | 运行事件，整行显示，持续追加，重启回读 |

顶部按钮：**启动 / 停止**、**熄屏运行**（开关）、**刷新设备**、**保存截图**、**清空日志**
底部状态条：当前状态（就绪 / 检测设备 / 运行中 / 已停止），带颜色胶囊提示

---

## 三、目录结构

```
A/
├── qishui_ad_gui.py      # GUI 主程序
├── qishui_ad_bot.py      # 命令行版
├── live_screen.py        # 实时影像（scrcpy / screencap）
├── requirements.txt      # Python 依赖
├── build_exe.bat         # 可选：打包单文件 exe
├── qishui-auto.spec      # PyInstaller 配置（图标 / 内置资源）
├── README.md             # 本说明
├── docs/                 # 分步图文文档
├── assets/               # 应用图标（ico + 源图 + 生成脚本）
├── scrcpy/               # scrcpy 5.0.1（含 adb、DLL、scrcpy-server）
├── LICENSE
└── logs/                 # 运行后自动生成
```

本目录是**纯源码**，不包含 exe、build、dist 等构建产物。构建好的exe文件见打包

---

## 四、环境要求

- Windows 10 / 11
- Python 3.9+（开发验证：Python 3.14.10）
- 手机开启 **USB 调试**，插数据线并在手机上允许调试
- 项目自带 scrcpy，不需要另外安装 adb 或 scrcpy

---

## 五、安装

在 `项目` 目录打开命令行：

```powershell
python -m pip install -r requirements.txt
```

依赖：`opencv-python`、`numpy`、`rapidocr-onnxruntime`、`Pillow`、`pywin32`、`av`

---

## 六、运行

**GUI（推荐）**

```powershell
python qishui_ad_gui.py
```

**命令行版**

```powershell
python qishui_ad_bot.py
```

---

## 七、使用步骤

1. 安卓手机打开 USB 调试，插好数据线，手机上点「允许 USB 调试」（建议勾选「一律允许」）
2. 在手机上打开目标 App 的看广告页面，保持屏幕常亮
3. 启动程序。首次启动若检测到 ADB 驱动异常，会弹出 UAC，点「是」让它自动修复
4. 点顶部 **启动**，左侧手机框出现实时画面后开始自动识别和点击
5. 需要停止时点 **停止**

---

## 八、奖励进度怎么识别

程序在每一轮 OCR 时都会扫描整屏文字，用正则匹配：

```
第3日无损音质   → 第 3 日
再看1个视频得第3日 → 第 3 日
第 5 天奖励     → 第 5 日
第十日          → 第 10 日
第三天签到      → 第 3 日
```

- 支持阿拉伯数字和中文数字（一 ~ 九、十、十一 ~ 二十九，含「两」）
- 只在数值变化时更新界面并写一条日志，不会刷屏
- 识别结果显示在「奖励进度」卡片里，大号数字方便一眼确认
- 广告页没有出现「第 N 日」字样时，显示「未识别」

---

## 九、日志与识别历史

程序目录下自动生成：

- `logs/gui.log`：运行日志（启动、点击、异常、奖励进度变化等）
- `logs/ocr.log`：识别历史（时间、文本、置信度、坐标、命中）

两个文件都是**追加写入**，程序启动时会回读最近一部分，所以重启不会丢。点「清空日志」会同时清空界面和两个文件。

若程序启动期发生未捕获异常，堆栈会追加写入 `logs/crash.log`，便于在无控制台的打包版本里排查问题。

---

## 十、启动前 ADB 自动初始化

程序启动时（主窗口出现前）会先检查：

1. `adb devices` 能直接看到设备 → 直接进主界面
2. 检测到 ADB 接口但看不到设备（GUID 被重置、设备被禁用等）→ 请求管理员权限，自动执行：
   - `pnputil /enable-device` 启用设备
   - 写入 Google 的 ADB 接口 GUID `{F72FE0D4-CBCB-407d-8814-9ED673D0DD6B}`
   - 重启设备节点
   - 重启 adb
3. 修复结果写入 `%TEMP%\qishui_ad_init.log`

调试时可以跳过初始化（设置环境变量）：

```powershell
$env:QISHUI_SKIP_ADB_INIT = "1"
python qishui_ad_gui.py
```

---

## 十一、打包为 EXE（可选）

**方式一**：双击 `build_exe.bat`

**方式二**：命令行

```powershell
python -m pip install pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --windowed --name qishui-auto `
  --icon "assets\qishui-auto.ico" `
  --add-data "scrcpy;scrcpy" `
  --add-data "assets\icon_src.png;assets" `
  --collect-all rapidocr_onnxruntime --collect-all onnxruntime --collect-all cv2 `
  --hidden-import numpy --hidden-import PIL --hidden-import PIL.ImageTk `
  --hidden-import tkinter --hidden-import live_screen `
  --hidden-import win32file --hidden-import win32pipe --hidden-import av `
  qishui_ad_gui.py
```

产物：`dist\qishui-auto.exe`。`--add-data "scrcpy;scrcpy"` 会把 scrcpy 和 adb 一起嵌进 exe，目标电脑不需要安装 Python、adb 或 scrcpy，只需要 Windows 和手机 USB 驱动。`--icon` 指定 `assets\qishui-auto.ico` 作为 exe 文件图标，`icon_src.png` 同时内嵌供窗口标题栏/品牌位使用。

首次启动会解压到 `%TEMP%\_MEIxxxx`，比源码启动慢几秒；体积约 150MB 属正常。

### 退出清理

关闭窗口（GUI）或 Ctrl+C（命令行版）退出时，程序会自动：

- 停止实时影像流，结束残留的 `scrcpy.exe` 进程
- 执行 `adb kill-server` 关闭常驻 adb 进程

不会在系统后台留下驻留的 adb / scrcpy 进程。

### 应用图标

图标资源位于 `assets/`：

- `qishui-auto.ico`：多尺寸 Windows 图标（16 ~ 256），打包后作为 exe 文件图标
- `icon_src.png`：图标源图，程序窗口内加载使用
- `make_icon.py`：从源图重新生成 ICO 的脚本，修改源图后重跑即可

如需更换图标，替换 `icon_src.png` 后执行：

```powershell
python assets\make_icon.py
```

---

## 十二、主要配置

都在 `qishui_ad_gui.py` 顶部：

| 配置 | 说明 |
|------|------|
| `TARGETS` | 要点击的文字，按优先级排序 |
| `OCR_SCORE` | OCR 置信度下限 |
| `TARGET_ROI` | 各目标允许出现的屏幕区域 |
| `POLL_INTERVAL` | 未命中时的轮询间隔 |
| `CLICK_COOLDOWN` | 点击后的冷却时间 |
| `MISS_BACK_THRESHOLD` | 连续未命中多少次后按返回 |
| `MAX_COUNTDOWN_WAIT` | 单次按倒计时最长等待时间 |
| `FROZEN_CD_SECONDS` | 倒计时多久不变判定为冻结（另需连续两帧数值不变，排除单帧卡顿） |

奖励天数解析函数：`parse_reward_day()`（在 `qishui_ad_gui.py` 中）。

---

## 十三、常见问题

**`adb devices` 是空的 / 一直显示未连接设备**

- 手机是否已开启 USB 调试并点了「允许」
- 设备管理器里如果 `ADB Interface` 显示「已禁用」，右键 → 启用设备；或直接重启程序让它自动处理
- 设备管理器里如果手机是「未知设备」，说明电脑没有 USB 驱动，需要先安装手机厂商驱动（程序无法代装驱动）

**显示 `unauthorized`**

在手机上点「允许 USB 调试」，建议勾选「一律允许」。

**画面只有 1 FPS 左右**

说明 scrcpy 没启动成功，回退到了截图模式。检查：

- `scrcpy/` 文件夹是否完整（`scrcpy.exe`、`scrcpy-server`、DLL 都在）
- 运行日志里是否有 `启动 scrcpy 实时流` 和 `scrcpy 出帧`
- 多开程序时旧版本可能占用管道，当前版本已改为每个实例使用独立管道名

**奖励进度一直显示「未识别」**

- 确认广告奖励页上出现了「第 3 日无损音质」这类文字
- 文字被弹窗或广告画面挡住时识别不到，等奖励弹窗出现即可
- 只在 1–60 日范围内解析；超出范围或写法特殊（如「Day 3」）暂不支持

**表格文字显示不全**

窗口拉宽即可，列宽会按比例自动重算；最小窗口宽度 1120。

**手机重启后连不上**

重新打开手机的 USB 调试（部分机型重启后会关闭），再点程序里的「刷新设备」。

**连接了多台设备**

程序会使用第一个已授权设备；建议只保留一台手机。

---
