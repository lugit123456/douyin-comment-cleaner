#!/bin/bash
set -e
cd "$(dirname "$0")/.."

echo "====== [1/3] 正在创建 Python 独立虚拟环境 (.venv) ======"
python3 -m venv .venv
source .venv/bin/activate

echo "====== [2/3] 正在安装依赖库 ======"
pip install --upgrade pip
pip install -r requirements.txt

echo "====== [3/3] 正在下载 Playwright Chromium 浏览器内核 ======"
python -m playwright install chromium

if [ ! -f "config.yaml" ]; then
    cp config.example.yaml config.yaml
    echo "✅ 已自动生成 config.yaml，请填写作品标题、中转站 API 和飞书 Webhook！"
fi

echo ""
echo "🎉 Mac 环境初始化完成！接下来请编辑 config.yaml，然后双击「2_首次扫码登录_Mac.command」。"
read -n 1 -s -r -p "按任意键关闭窗口..."
