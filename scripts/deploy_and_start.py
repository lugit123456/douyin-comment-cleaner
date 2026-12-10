#!/usr/bin/env python3
"""抖音投流评论区 AI 自动清洗助手 - 跨平台一键安装、配置注入与启动脚本（Mac & Windows 通用）.

供 AI Agent（Antigravity / Claude Code / Cursor / Codex 等）调用：
1. 将 Skill 内置的纯净版 app/ 部署到用户指定目录（默认 ~/douyin-comment-cleaner，升级时不覆盖已有 config.yaml 与登录态）。
2. 自动检测并创建独立 Python 虚拟环境 (.venv)，安装依赖并在无正式版 Chrome/Edge 时补齐 Chromium。
3. 支持通过命令行参数直接向 config.yaml 写入用户配置（作品标题、清洗频率、时段、中转站 API、飞书 Webhook）。
4. 自动在后台拉起本地可视化控制台并打印实际访问 URL。
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
BUNDLED_APP_DIR = SKILL_ROOT / "app"

EXCLUDE_NAMES = {
    "__pycache__",
    ".venv",
    ".DS_Store",
    "config.yaml",
    "data",
    "logs",
    "reports",
}


def copy_clean_app(src: Path, dst: Path) -> None:
    """将纯净源码同步至目标运行目录，保留用户已有的 config.yaml 和 data/ 登录存档."""
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name in EXCLUDE_NAMES or item.suffix == ".pyc":
            continue
        target = dst / item.name
        if item.is_dir():
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(
                item,
                target,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
            )
        else:
            shutil.copy2(item, target)

    # 生成初始 config.yaml（仅在首次安装不存在时复制）
    cfg_file = dst / "config.yaml"
    example_file = dst / "config.example.yaml"
    if not cfg_file.exists() and example_file.exists():
        shutil.copy2(example_file, cfg_file)

    # 在 Mac/Linux 上确保双击启动脚本拥有可执行权限
    if platform.system().lower() != "windows":
        for cmd_file in list(dst.glob("*.command")) + list((dst / "scripts").glob("*.command")):
            try:
                os.chmod(cmd_file, 0o755)
            except Exception:
                pass


def ensure_virtualenv(app_dir: Path) -> Path:
    """确保目标运行目录内存在装好依赖的 .venv 并返回其中的 python 可执行路径."""
    is_win = platform.system().lower() == "windows"
    venv_dir = app_dir / ".venv"
    venv_py = venv_dir / ("Scripts/python.exe" if is_win else "bin/python")

    if not venv_py.is_file():
        print(f"[1/3] 正在创建独立 Python 虚拟环境: {venv_dir}")
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)

    print("[2/3] 正在检查并安装 Python 依赖 (playwright, httpx, PyYAML)...")
    subprocess.run(
        [str(venv_py), "-m", "pip", "install", "-q", "-r", str(app_dir / "requirements.txt")],
        check=True,
    )

    # 检测是否已有正式版 Chrome 或 Edge；若都没有则自动安装 Playwright Chromium 兜底
    check_code = (
        "from src.browser_manager import detect_installed_browser; "
        "ch, exe = detect_installed_browser(); "
        "print(exe or '')"
    )
    res = subprocess.run(
        [str(venv_py), "-c", check_code],
        cwd=str(app_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    detected_exe = (res.stdout or "").strip()
    if detected_exe:
        print(f"[3/3] 检测到本机已安装正式版浏览器: {detected_exe}")
    else:
        print("[3/3] 本机未检测到 Chrome/Edge，正在下载 Playwright Chromium 内核...")
        subprocess.run([str(venv_py), "-m", "playwright", "install", "chromium"], check=True)

    return venv_py


def apply_cli_config_overrides(venv_py: Path, app_dir: Path, args: argparse.Namespace) -> None:
    """在目标虚拟环境中安全更新 config.yaml 参数."""
    has_updates = any(
        [
            args.works,
            args.interval is not None,
            args.active_start,
            args.active_end,
            args.llm_base_url,
            args.llm_api_key,
            args.llm_model,
            args.llm_context,
            args.feishu_webhook,
            args.feishu_secret,
            args.enable_delete is not None,
        ]
    )
    if not has_updates:
        return

    patch_script = """
import json, sys
from pathlib import Path
from src.config_loader import load_config, save_config, TargetWork

payload = json.loads(sys.argv[1])
cfg = load_config()

if payload.get("works"):
    cfg.target_works = [TargetWork(title_keyword=w.strip(), enabled=True) for w in payload["works"] if w.strip()]
if payload.get("interval") is not None:
    cfg.cleaner.interval_minutes = max(1, int(payload["interval"]))
if payload.get("active_start"):
    cfg.cleaner.active_start_time = payload["active_start"]
if payload.get("active_end"):
    cfg.cleaner.active_end_time = payload["active_end"]
if payload.get("enable_delete") is not None:
    cfg.cleaner.dry_run = not bool(payload["enable_delete"])

if payload.get("llm_base_url"):
    cfg.llm.base_url = payload["llm_base_url"].strip()
if payload.get("llm_api_key"):
    cfg.llm.api_key = payload["llm_api_key"].strip()
if payload.get("llm_model"):
    cfg.llm.model = payload["llm_model"].strip()
if payload.get("llm_context"):
    cfg.llm.business_context = payload["llm_context"].strip()

if payload.get("feishu_webhook"):
    cfg.feishu.enabled = True
    cfg.feishu.webhook_url = payload["feishu_webhook"].strip()
if payload.get("feishu_secret") is not None and payload.get("feishu_secret") != "":
    cfg.feishu.secret = payload["feishu_secret"].strip()

save_config(cfg)
print("✅ 已将配置参数写入:", Path("config.yaml").resolve())
"""
    import json

    payload = {
        "works": args.works,
        "interval": args.interval,
        "active_start": args.active_start,
        "active_end": args.active_end,
        "enable_delete": args.enable_delete,
        "llm_base_url": args.llm_base_url,
        "llm_api_key": args.llm_api_key,
        "llm_model": args.llm_model,
        "llm_context": args.llm_context,
        "feishu_webhook": args.feishu_webhook,
        "feishu_secret": args.feishu_secret,
    }
    subprocess.run(
        [str(venv_py), "-c", patch_script, json.dumps(payload, ensure_ascii=False)],
        cwd=str(app_dir),
        check=True,
    )


def find_running_console_port(start_port: int = 18765) -> int | None:
    """探测本地控制台实际绑定的端口."""
    import urllib.request
    import json

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for p in range(start_port, start_port + 31):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.2)
                if s.connect_ex(("127.0.0.1", p)) != 0:
                    continue
            with opener.open(f"http://127.0.0.1:{p}/api/ping", timeout=1.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("service") == "douyin_cleaner":
                    return p
        except Exception:
            continue
    return None


def launch_background_server(venv_py: Path, app_dir: Path, port: int, open_browser: bool) -> str:
    """以后台守护进程方式拉起 Web 控制台，返回可访问的 URL."""
    existing_port = find_running_console_port(port)
    if existing_port:
        return f"http://127.0.0.1:{existing_port}"

    cmd = [str(venv_py), "main.py", "--web", "--port", str(port)]
    if not open_browser:
        cmd.append("--no-open")

    log_dir = app_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    bg_log = (log_dir / "console_daemon.log").open("a", encoding="utf-8")

    popen_kwargs: dict = {
        "cwd": str(app_dir),
        "stdout": bg_log,
        "stderr": subprocess.STDOUT,
    }
    if platform.system().lower() == "windows":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        popen_kwargs["start_new_session"] = True

    subprocess.Popen(cmd, **popen_kwargs)

    for _ in range(25):
        time.sleep(0.4)
        bound = find_running_console_port(port)
        if bound:
            return f"http://127.0.0.1:{bound}"

    return f"http://127.0.0.1:{port}"


def main() -> int:
    default_target = Path.home() / "douyin-comment-cleaner"
    parser = argparse.ArgumentParser(description="一键部署、配置并启动抖音投流清评助手")
    parser.add_argument("--target-dir", type=str, default=str(default_target), help="部署目标路径（默认 ~/douyin-comment-cleaner）")
    parser.add_argument("--install-only", action="store_true", help="仅安装环境与同步代码，暂不启动后台服务")
    parser.add_argument("--no-open", action="store_true", help="启动服务时不自动弹出系统浏览器窗口")
    parser.add_argument("--port", type=int, default=18765, help="起始监听端口（默认 18765，冲突自动顺延）")

    # 可选配置注入参数
    parser.add_argument("--work", dest="works", action="append", help="添加要清理的投流作品标题关键词（可多次传入）")
    parser.add_argument("--interval", type=int, default=None, help="自动巡检间隔分钟数（例如 30）")
    parser.add_argument("--active-start", type=str, default=None, help="每日开始时间 HH:MM（例如 08:00）")
    parser.add_argument("--active-end", type=str, default=None, help="每日结束时间 HH:MM（例如 23:59）")
    parser.add_argument("--enable-delete", type=int, choices=[0, 1], default=None, help="1=开启真实删除, 0=仅试运行识别不真删")
    parser.add_argument("--llm-base-url", type=str, default=None, help="中转站大模型 Base URL")
    parser.add_argument("--llm-api-key", type=str, default=None, help="中转站大模型 API Key")
    parser.add_argument("--llm-model", type=str, default=None, help="大模型名称（如 gemini-2.5-flash / gpt-4o-mini）")
    parser.add_argument("--llm-context", type=str, default=None, help="业务背景说明提示词")
    parser.add_argument("--feishu-webhook", type=str, default=None, help="飞书群自定义机器人 Webhook 地址")
    parser.add_argument("--feishu-secret", type=str, default=None, help="飞书机器人签名校验密钥（可选）")

    args = parser.parse_args()
    target_dir = Path(args.target_dir).expanduser().resolve()

    print(f"📦 正在部署抖音清评助手至: {target_dir}")
    copy_clean_app(BUNDLED_APP_DIR, target_dir)
    venv_py = ensure_virtualenv(target_dir)
    apply_cli_config_overrides(venv_py, target_dir, args)

    if args.install_only:
        print(f"🎉 安装与配置完成！目录: {target_dir}")
        return 0

    url = launch_background_server(venv_py, target_dir, port=args.port, open_browser=not args.no_open)
    print("==========================================================")
    print(f"🚀 抖音投流清评可视化控制台已启动: {url}")
    print(f"📂 运行与数据目录: {target_dir}")
    print("💡 后续运营日常重启可直接双击该目录下的「一键启动清评控制台」脚本！")
    print("==========================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
