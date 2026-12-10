@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"

echo ======================================================
echo    抖音投流评论区 AI 自动清洗助手 - 正在启动...
echo    (运行期间请最小化保留此窗口，关闭窗口即停止后台巡检)
echo ======================================================

if not exist ".venv\Scripts\python.exe" (
    echo [首次运行] 正在为您自动安装运行环境与浏览器内核（仅第一次需要 1~3 分钟，请稍候）...
    python -m venv .venv
    if errorlevel 1 (
        echo [提示] 电脑尚未安装 Python！请先安装 Python 3.10+（安装时勾选 Add Python to PATH）。
        pause
        exit /b 1
    )
    .venv\Scripts\python.exe -m pip install --upgrade pip
    .venv\Scripts\pip.exe install -r requirements.txt
    .venv\Scripts\python.exe -m playwright install chromium
)

.venv\Scripts\python.exe main.py --web
pause
