#!/bin/bash
set -e
cd "$(dirname "$0")"

echo "======================================================"
echo "   抖音投流评论区 AI 自动清洗助手 - 正在启动..."
echo "   (运行期间请最小化保留此窗口，关闭窗口即停止后台巡检)"
echo "======================================================"

# 优先使用本地 .venv，若系统 python3 已装好依赖则直接秒开
if [ -f ".venv/bin/python" ]; then
    PY_BIN=".venv/bin/python"
elif python3 -c "import yaml, httpx, playwright" >/dev/null 2>&1; then
    PY_BIN="python3"
else
    echo "首次在本机运行，正在自动配置独立运行环境（仅首次需要 1~2 分钟）..."
    python3 -m venv .venv
    .venv/bin/pip install --upgrade pip -q
    .venv/bin/pip install -r requirements.txt
    .venv/bin/python -m playwright install chromium
    PY_BIN=".venv/bin/python"
fi

# 若首次尚未下载 Playwright Chromium 内核，自动补齐一次
mkdir -p data
if [ ! -f "data/.chromium_ready" ]; then
    echo "正在检查浏览器自动化内核..."
    $PY_BIN -m playwright install chromium
    touch data/.chromium_ready
fi

$PY_BIN main.py --web
