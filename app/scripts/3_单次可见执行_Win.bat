@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0\.."
call .venv\Scripts\activate.bat
python main.py --once --headed
echo.
echo 提示：可前往 reports 文件夹用 Excel 双击打开本次判定明细 CSV 报表。
pause
