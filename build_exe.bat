@echo off
setlocal
cd /d "%~dp0"

echo ==== 1/3 Install dependencies ====
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller
if errorlevel 1 goto :fail

echo.
echo ==== 2/3 Build single-file exe ====
python -m PyInstaller --noconfirm --clean --onefile --windowed --name qishui-auto ^
  --icon "assets\qishui-auto.ico" ^
  --collect-all rapidocr_onnxruntime ^
  --collect-all onnxruntime ^
  --collect-all cv2 ^
  --add-data "scrcpy;scrcpy" ^
  --add-data "assets\icon_src.png;assets" ^
  --hidden-import numpy ^
  --hidden-import PIL ^
  --hidden-import PIL.ImageTk ^
  --hidden-import tkinter ^
  --hidden-import live_screen ^
  --hidden-import win32file ^
  --hidden-import win32pipe ^
  --hidden-import av ^
  qishui_ad_gui.py
if errorlevel 1 goto :fail

echo.
echo ==== 3/3 Done ====
echo Output: dist\qishui-auto.exe  (single file, scrcpy+adb inside)
echo First launch may ask for admin to fix the ADB USB driver.
pause
exit /b 0

:fail
echo.
echo BUILD FAILED. Read the messages above.
pause
exit /b 1
