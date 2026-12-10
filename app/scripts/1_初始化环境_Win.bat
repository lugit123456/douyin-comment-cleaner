@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0\.."

echo ====== [1/3] 正在创建 Python 独立虚拟环境 (.venv) ======
python -m venv .venv
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先从 python.org 安装 Python 3.10+ 并勾选 Add Python to PATH。
    pause
    exit /b 1
)

call .venv\Scripts\activate.bat

echo ====== [2/3] 正在安装依赖库 ======
python -m pip install --upgrade pip
pip install -r requirements.txt

echo ====== [3/3] 正在下载 Playwright Chromium 浏览器内核 ======
python -m playwright install chromium

if not exist "config.yaml" (
    copy config.example.yaml config.yaml >nul
    echo [完成] 已自动生成 config.yaml，请用记事本或 VSCode 编辑填写作品标题、中转站 API 和飞书 Webhook！
)

echo.
echo 🎉 Windows 环境初始化完成！接下来请编辑 config.yaml，然后双击「2_首次扫码登录_Win.bat」。
pause
