@echo off
chcp 65001 >nul
setlocal
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
title 首次登录 Telegram (扫码)

if not exist "bin\tdl.exe" (
    echo [错误] 未找到 bin\tdl.exe，也可以先在主界面免登录试用。
    echo 请在项目根目录运行以下命令，初始化完成后再启动：
    echo powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1
    pause
    exit /b 1
)

set "LOGIN_MODE=qr"
if /i "%~1"=="code" set "LOGIN_MODE=code"
if /i "%~1"=="desktop" set "LOGIN_MODE=desktop"

set "AUTO_PROXY="
if not exist ".venv\Scripts\python.exe" goto :after_proxy
for /f "usebackq delims=" %%P in (`.venv\Scripts\python.exe -m src.server --print-proxy`) do set "AUTO_PROXY=%%P"
:after_proxy

echo ================================================================
echo   Telegram 首次登录 (模式: %LOGIN_MODE%)
echo   扫码模式：手机打开 Telegram -^> 设置 -^> 设备 -^> 连接桌面设备
echo   扫描下方二维码即可完成授权（只需登录一次，无需 API）
if not "%AUTO_PROXY%"=="" (
    echo   已自动识别代理: %AUTO_PROXY%
) else (
    echo   未检测到代理（将直连；如需代理请在网页设置中填写）
)
echo ================================================================
echo.

if /i "%~1"=="--check" exit /b 0

if not "%AUTO_PROXY%"=="" (
    "bin\tdl.exe" login -T %LOGIN_MODE% --proxy "%AUTO_PROXY%"
) else (
    "bin\tdl.exe" login -T %LOGIN_MODE%
)

echo.
echo ================================================================
echo 登录成功后关闭此窗口，双击「启动漫画下载器.bat」即可开始下载。
pause
