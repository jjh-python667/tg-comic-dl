@echo off
chcp 65001 >nul
setlocal
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
title 纸飞机评论区漫画一键下载器 · E盘漫画库

if not exist ".venv\Scripts\python.exe" (
    echo [错误] 未找到虚拟环境 .venv\Scripts\python.exe
    pause
    exit /b 1
)

echo ================================================================
echo   正在启动 纸飞机评论区漫画一键下载器 ^& E盘漫画库 ...
echo   提示：如需手机同一 Wi-Fi 扫码看漫，可在网页「高级设置」开启
echo         局域网共享，或直接运行：启动漫画下载器.bat --lan
echo ================================================================
echo.

".venv\Scripts\python.exe" -m src.server %*
if errorlevel 1 (
    echo.
    echo 程序异常退出，请查看上方报错信息。
    pause
)
