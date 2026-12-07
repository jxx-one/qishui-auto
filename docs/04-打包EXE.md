# 打包为 EXE（可选）

给没有 Python 环境的用户使用时，可打包成单文件 exe。

## 1. 安装 PyInstaller

```bash
pip install pyinstaller
```

## 2. 打包 GUI 版

```bash
python -m PyInstaller --noconfirm --clean --onefile --windowed --name qishui-auto ^
  --icon "assets\qishui-auto.ico" ^
  --add-data "scrcpy;scrcpy" ^
  --add-data "assets\icon_src.png;assets" ^
  --collect-all rapidocr_onnxruntime ^
  --collect-all onnxruntime ^
  --collect-all cv2 ^
  --hidden-import numpy ^
  --hidden-import PIL ^
  --hidden-import PIL.ImageTk ^
  --hidden-import tkinter ^
  --hidden-import live_screen ^
  --hidden-import win32file ^
  --hidden-import win32pipe ^
  --hidden-import av ^
  qishui_ad_gui.py
```

PowerShell 用反引号 `` ` `` 换行，或写成一行。

产物：`dist\qishui-auto.exe`

## 3. 打包命令行版

```bash
python -m PyInstaller --noconfirm --onefile --console --name QishuiAdBot ^
  --collect-all rapidocr_onnxruntime ^
  --collect-all onnxruntime ^
  --collect-all cv2 ^
  --add-data "scrcpy;scrcpy" ^
  --hidden-import numpy ^
  --hidden-import live_screen ^
  --hidden-import win32file ^
  --hidden-import win32pipe ^
  --hidden-import av ^
  qishui_ad_bot.py
```

## 4. 发布目录结构

打包后 `scrcpy\`（含 adb.exe、scrcpy.exe 及配套 DLL）已通过 `--add-data "scrcpy;scrcpy"` 内嵌进 exe，**直接分发单个 `qishui-auto.exe` 即可**，目标电脑无需另放 `scrcpy` 文件夹，也无需安装 adb / platform-tools。

```
发布包/
└── qishui-auto.exe   # adb、scrcpy、OCR 模型均已内置
```

> 若你在源码目录旁手动放了 `scrcpy\` 或 `platform-tools\` 文件夹，程序会优先使用外部这份，便于替换 adb 版本；不放也能正常运行。

**退出清理**：关闭窗口或 Ctrl+C 退出时，程序会停止实时影像流、结束残留的 `scrcpy.exe`，并执行 `adb kill-server` 关闭常驻 adb 进程，不在后台留驻留进程。

## 5. 说明

- OCR 模型会打进 exe，体积约 100MB+ 属正常
- 首次启动会解压临时文件并加载 OCR，约几秒
- `--windowed` 用于 GUI 无黑框；命令行版用 `--console`

## 6. 一键脚本（推荐）

双击 `build_exe.bat`，会自动安装依赖并执行上面的 PyInstaller 命令，产物在 `dist\qishui-auto.exe`。

本仓库已在 Python 3.14.10 + PyInstaller 6.22.3 上验证通过。若你的 Python 版本过新导致 PyInstaller 安装失败，换 Python 3.12 再打包即可。

## 7. 目标电脑需要 adb 吗

不需要。内置的 `scrcpy\adb.exe` 已随 exe 一起打包，程序会在 exe 临时解压目录（`_MEIPASS`）和 exe 旁目录自动查找；干净电脑上无需安装 platform-tools，也无需把 `platform-tools` 文件夹放到 exe 同目录。

```
发布包/
└── qishui-auto.exe   # 内置 adb.exe、AdbWinApi.dll、AdbWinUsbApi.dll、scrcpy.exe
```

本仓库已附带 `scrcpy/`（v5.0.1），打包时整体嵌入 exe；没有 scrcpy 时回退到 screencap（约 1 FPS）。

运行后会在程序目录自动生成 `logs/gui.log`（运行日志）和 `logs/ocr.log`（识别历史），重启后自动回读。

## 8. 启动前自动初始化 ADB

程序启动时会先检查 ADB 连接：

- 能直接看到设备 → 直接进入主界面，不会弹任何权限框
- 检测到 ADB 接口但 `adb devices` 看不到设备（GUID 被系统重置、设备被禁用等）→ 自动请求管理员权限，执行：启用设备 → 写入 Google 的 ADB 接口 GUID → 重启设备节点 → 重启 adb，然后进入主界面
- 其他电脑首次运行时可能弹 UAC，点「是」即可；拒绝也不影响程序启动，只是 USB 可能连不上

修复日志在 `%TEMP%\qishui_ad_init.log`。如果目标电脑完全没有安装手机的 USB 驱动（设备管理器里是未知设备），程序无法安装驱动，需要先装厂商驱动或 platform-tools 驱动。


