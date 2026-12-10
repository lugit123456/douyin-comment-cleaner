#!/bin/bash
cd "$(dirname "$0")/.."
if [ -f ".venv/bin/activate" ]; then
    source .venv/bin/activate
    PY_BIN="python"
else
    PY_BIN="python3"
fi
$PY_BIN main.py --once --headed
echo ""
echo "提示：可前往 reports/ 文件夹用 Excel 查看本次判定明细报表。"
read -n 1 -s -r -p "按任意键关闭窗口..."
