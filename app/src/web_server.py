"""零第三方依赖的本地 Web 可视化控制台服务（基于标准库 ThreadingHTTPServer，Mac / Windows 通用）."""

from __future__ import annotations

import json
import logging
import socket
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import parse_qs, urlparse

import httpx

from .config_loader import PROJECT_ROOT, FeishuConfig, LLMConfig, load_config
from .llm_reviewer import LLMReviewer
from .notifier import Notifier
from .scheduler_service import CleanerSchedulerService
from .state_store import CommentItem

logger = logging.getLogger("douyin_cleaner")
WEB_DIR = PROJECT_ROOT / "web"

_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    """允许端口快速复用，避免重启时遇到 TIME_WAIT 占用."""

    allow_reuse_address = True


def _is_port_occupied(port: int) -> bool:
    """毫秒级检测本机 IPv4 (127.0.0.1) 或 IPv6 (::1) 指定端口是否已有程序监听."""
    for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(0.25)
        try:
            if sock.connect_ex((addr, port)) == 0:
                return True
        except Exception:
            pass
        finally:
            sock.close()
    return False


def _is_already_running(host: str, port: int) -> bool:
    """检测指定端口运行的是否正是本清评助手服务（绕过系统代理直连）."""
    try:
        with httpx.Client(timeout=0.8, trust_env=False) as client:
            resp = client.get(f"http://{host}:{port}/api/ping")
            return resp.status_code == 200 and resp.json().get("service") == "douyin_cleaner"
    except Exception:
        return False


def make_handler(service: CleanerSchedulerService) -> type[BaseHTTPRequestHandler]:
    class ConsoleRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # 屏蔽高频 /api/status 轮询日志刷屏
            return

        def _send_json(self, data: Dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw else {}

        def _serve_static(self, rel_path: str) -> None:
            target = (WEB_DIR / rel_path).resolve()
            if not str(target).startswith(str(WEB_DIR.resolve())) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "File Not Found")
                return
            content = target.read_bytes()
            mime = _MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/ping":
                self._send_json({"ok": True, "service": "douyin_cleaner"})
                return
            if path == "/api/status":
                self._send_json({"ok": True, "data": service.get_dashboard_snapshot()})
                return
            if path == "/api/deleted-logs":
                qs = parse_qs(parsed.query)
                work_q = (qs.get("work", [""])[0] or "").strip()
                page_q = int(qs.get("page", ["1"])[0] or "1")
                size_q = int(qs.get("page_size", ["15"])[0] or "15")
                page_data = service.store.query_deleted_logs(
                    work_title=work_q,
                    page=page_q,
                    page_size=size_q,
                )
                # 把当前已配置的作品标题也合并进筛选下拉列表（去重保序）
                cfg = load_config(service.config_path)
                cfg_titles = [
                    w.title_keyword for w in cfg.target_works
                    if w.title_keyword and not w.title_keyword.startswith("示例投流作品")
                ]
                merged_works = list(dict.fromkeys(list(page_data["works"]) + cfg_titles))
                page_data["works"] = merged_works
                self._send_json({"ok": True, "data": page_data})
                return
            if path in ("/", "/index.html"):
                self._serve_static("index.html")
                return
            self._serve_static(path.lstrip("/"))

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json({"ok": False, "message": f"请求格式错误: {exc}"}, status=400)
                return

            if path == "/api/toggle-delete":
                enabled = bool(body.get("delete_enabled", False))
                service.set_delete_enabled(enabled)
                msg = "已开启【自动删除水贴】功能！" if enabled else "已关闭删除功能（当前为仅识别不删评论模式）"
                self._send_json({"ok": True, "message": msg, "data": service.get_dashboard_snapshot()})
                return

            if path == "/api/toggle-auto":
                enabled = bool(body.get("auto_enabled", True))
                service.set_auto_enabled(enabled)
                msg = "已开启按频率自动定时执行" if enabled else "已暂停自动定时执行"
                self._send_json({"ok": True, "message": msg, "data": service.get_dashboard_snapshot()})
                return

            if path == "/api/config":
                service.update_full_config(body)
                self._send_json({"ok": True, "message": "配置已保存并实时生效！", "data": service.get_dashboard_snapshot()})
                return

            if path == "/api/run-now":
                headed = bool(body.get("headed", False))
                ok, msg = service.trigger_run_now(headed=headed)
                self._send_json({"ok": ok, "message": msg})
                return

            if path == "/api/login":
                ok, msg = service.trigger_login()
                self._send_json({"ok": ok, "message": msg})
                return

            if path == "/api/finish-login":
                ok, msg = service.finish_login()
                self._send_json({"ok": ok, "message": msg, "data": service.get_dashboard_snapshot()})
                return

            if path == "/api/test-feishu":
                cfg = load_config(service.config_path)
                f_cfg = FeishuConfig(
                    enabled=True,
                    webhook_url=str(body.get("webhook_url", cfg.feishu.webhook_url)).strip(),
                    secret=str(body.get("secret", cfg.feishu.secret)).strip(),
                )
                if not f_cfg.webhook_url:
                    self._send_json({"ok": False, "message": "请先填写飞书机器人 Webhook 地址"})
                    return
                ok, detail_msg = Notifier(f_cfg)._post_feishu_card_with_detail(
                    "🔔 抖音清评运营控制台测试",
                    "飞书机器人连接成功！后续清理汇总与登录过期提醒将自动发送到此群。",
                    header_color="blue",
                )
                self._send_json({"ok": ok, "message": detail_msg})
                return

            if path == "/api/test-llm":
                cfg = load_config(service.config_path)
                l_cfg = LLMConfig(
                    enabled=True,
                    base_url=str(body.get("base_url", cfg.llm.base_url)).strip(),
                    api_key=str(body.get("api_key", cfg.llm.api_key)).strip(),
                    model=str(body.get("model", cfg.llm.model)).strip() or cfg.llm.model,
                    business_context=str(body.get("business_context", cfg.llm.business_context)).strip(),
                )
                reviewer = LLMReviewer(l_cfg)
                if not reviewer.is_ready:
                    self._send_json({"ok": False, "message": "请先填写有效的中转站接口地址与 API Key"})
                    return
                samples = [
                    CommentItem(0, "投流视频", "测试水军1", "豆包真是万能小帮手，太好用了[玫瑰][赞]"),
                    CommentItem(1, "投流视频", "测试客户2", "这个看起来挺好用，请问怎么收费？合作怎么联系？"),
                ]
                verdicts = reviewer.review_batch(samples)
                if not verdicts:
                    self._send_json({"ok": False, "message": "大模型调用失败，请检查中转站地址、Key 或模型名是否正确"})
                    return
                lines = []
                for s in samples:
                    v = verdicts.get(s.index_on_page)
                    if v:
                        tag = "识别为水贴(删)" if v.is_spam else "识别为真客户(留)"
                        lines.append(f"「{s.content[:16]}...」→ {tag}（{v.reason}）")
                self._send_json({"ok": True, "message": "连通成功！测试结果：" + " ｜ ".join(lines)})
                return

            self._send_json({"ok": False, "message": "未知接口"}, status=404)

    return ConsoleRequestHandler


def start_web_console(
    config_path: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 18765,
    open_browser: bool = True,
) -> None:
    """启动本地可视化运营控制台（自动检测 IPv4/IPv6 端口占用并切换空闲端口，自动打开网页）."""
    candidate_ports = list(range(port, port + 31))

    # 1. 仅对已处于监听状态的端口检查是否已经是本清评服务（毫秒级完成，防重复双开）
    for p in candidate_ports:
        if _is_port_occupied(p) and _is_already_running(host, p):
            url = f"http://{host}:{p}"
            logger.info("检测到清评助手后台服务已在运行中，直接为您打开可视化页面: %s", url)
            if open_browser:
                webbrowser.open(url)
            return

    # 2. 初始化后台调度服务，避开其他程序（包括 IPv6 双栈服务）占用的端口
    service = CleanerSchedulerService(config_path=config_path)
    server: ReusableThreadingHTTPServer | None = None
    bound_port = port
    handler_cls = make_handler(service)

    for p in candidate_ports:
        if _is_port_occupied(p):
            logger.info("提示：端口 %d 已被本机其他程序占用，正在自动顺延尝试下一个端口...", p)
            continue
        try:
            server = ReusableThreadingHTTPServer((host, p), handler_cls)
            bound_port = p
            break
        except OSError:
            continue

    if server is None:
        service.sleep_guard.set_active(False)
        raise RuntimeError(f"端口 {port}~{candidate_ports[-1]} 均被占用，请使用 --port 指定其他端口。")

    url = f"http://{host}:{bound_port}"
    logger.info("==========================================================")
    logger.info("🚀 抖音投流清评可视化控制台已启动：%s", url)
    logger.info("💡 只要不关闭此后台服务、电脑不关机，系统将按配置时段自动巡检清理。")
    logger.info("💡 若不小心关掉了浏览器标签页，请在浏览器打开 %s（注意带上冒号和端口号）", url)
    logger.info("==========================================================")

    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("正在安全停止清评控制台服务...")
    finally:
        service.sleep_guard.set_active(False)
        server.server_close()
