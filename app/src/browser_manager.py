"""跨平台持久化浏览器会话管理（统一通过原生正式版 Chrome/Edge + CDP 连接，双重持久化登录态）.

彻底解决两大核心痛点：
1. 扫码阶段与执行阶段 100% 使用同一原生正式版 Chrome/Edge 进程参数（Mac 统一 --use-mock-keychain），
   消除系统钥匙串/Playwright 默认加密密钥不一致导致的重启掉登录问题；且原生浏览器不触发测试版二维码拦截。
2. 登录成功后同时将 Cookie + LocalStorage 备份至 data/auth_state.json，每次启动自动校验回填，双重保险。
"""

from __future__ import annotations

import json
import logging
import os
import platform
import random
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

import httpx
from playwright.sync_api import BrowserContext, Page, sync_playwright

from .config_loader import (
    AUTH_STATE_PATH,
    BROWSER_PROFILE_DIR,
    LOGS_DIR,
    BrowserConfig,
    ensure_runtime_dirs,
)

logger = logging.getLogger("douyin_cleaner")

CREATOR_HOME_URL = "https://creator.douyin.com/creator-micro/home"
COMMENT_MANAGE_URL = "https://creator.douyin.com/creator-micro/interactive/comment"


class AuthExpiredError(RuntimeError):
    """登录态不存在或已过期，需人工扫码登录."""


class SecurityChallengeError(RuntimeError):
    """检测到平台安全验证弹窗，立即合规暂停等待人工确认."""


def human_delay(min_sec: float = 1.5, max_sec: float = 3.2) -> None:
    """操作间自然随机停顿，避免高频请求给平台接口造成压力."""
    low = max(0.3, min(min_sec, max_sec))
    high = max(low, max_sec)
    time.sleep(random.uniform(low, high))


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_cdp_endpoint(port: int, timeout_sec: float = 15.0) -> bool:
    deadline = time.time() + timeout_sec
    url = f"http://127.0.0.1:{port}/json/version"
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        while time.time() < deadline:
            try:
                r = client.get(url)
                if r.status_code == 200:
                    return True
            except Exception:
                pass
            time.sleep(0.25)
    return False


def _graceful_stop_process(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    sys_name = platform.system().lower()
    try:
        if sys_name == "windows":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            )
        else:
            proc.terminate()
        proc.wait(timeout=6)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def detect_installed_browser(preferred_channel: str = "") -> tuple[str, str | None]:
    """自动检测 Mac / Windows 上已安装的正式版 Chrome 或 Edge 浏览器路径与通道名."""
    sys_name = platform.system().lower()
    candidates: list[tuple[str, list[str]]] = []

    if sys_name == "darwin":
        candidates = [
            ("chrome", ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]),
            ("msedge", ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]),
        ]
    elif sys_name == "windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        prog86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        candidates = [
            (
                "chrome",
                [
                    str(Path(prog) / r"Google\Chrome\Application\chrome.exe"),
                    str(Path(prog86) / r"Google\Chrome\Application\chrome.exe"),
                    str(Path(local_app) / r"Google\Chrome\Application\chrome.exe"),
                ],
            ),
            (
                "msedge",
                [
                    str(Path(prog86) / r"Microsoft\Edge\Application\msedge.exe"),
                    str(Path(prog) / r"Microsoft\Edge\Application\msedge.exe"),
                ],
            ),
        ]
    else:
        for cmd, ch in (("google-chrome", "chrome"), ("microsoft-edge", "msedge")):
            found = shutil.which(cmd)
            if found:
                return ch, found

    if preferred_channel:
        candidates.sort(key=lambda item: 0 if item[0] == preferred_channel else 1)

    for ch_name, paths in candidates:
        for p in paths:
            if p and Path(p).is_file():
                return ch_name, p

    return preferred_channel or "", None


class BrowserManager:
    """管理本机正式版 Chrome / Edge 持久化会话（Mac / Windows 通用）."""

    def __init__(self, cfg: BrowserConfig) -> None:
        ensure_runtime_dirs()
        self.cfg = cfg

    def _restore_cookies_if_available(self, context: BrowserContext) -> None:
        """从 auth_state.json 回填已备份的抖音登录 Cookie（双重保障）."""
        if not AUTH_STATE_PATH.is_file():
            return
        try:
            data = json.loads(AUTH_STATE_PATH.read_text(encoding="utf-8"))
            cookies = data.get("cookies") or []
            if cookies:
                context.add_cookies(cookies)
        except Exception as exc:
            logger.debug("回填备份 Cookie 时忽略非致命异常: %s", exc)

    def _backup_auth_state(self, context: BrowserContext) -> int:
        """将当前已登录上下文的 Cookie 与 LocalStorage 备份落盘，返回抖音相关 Cookie 数量."""
        try:
            cookies = context.cookies()
            dy_cookies = [c for c in cookies if "douyin.com" in c.get("domain", "")]
            has_auth_token = any(
                c.get("name") in ("sessionid", "sessionid_ss", "sid_tt", "passport_assist_user", "LOGIN_STATUS")
                for c in dy_cookies
            )
            if has_auth_token or len(dy_cookies) >= 8:
                context.storage_state(path=str(AUTH_STATE_PATH))
                try:
                    os.chmod(AUTH_STATE_PATH, 0o600)
                except Exception:
                    pass
                return len(dy_cookies)
        except Exception as exc:
            logger.debug("备份 auth_state 时忽略异常: %s", exc)
        return 0

    @contextmanager
    def open_session(self, force_headed: bool = False) -> Iterator[tuple[BrowserContext, Page]]:
        """以完全一致的原生 Chrome/Edge 参数启动会话并通过 CDP 连接，退出时自动落盘备份登录态."""
        headless = False if force_headed else self.cfg.headless
        channel, exe_path = detect_installed_browser(self.cfg.channel)

        if exe_path:
            cdp_port = _pick_free_port()
            cmd = [
                exe_path,
                f"--user-data-dir={BROWSER_PROFILE_DIR}",
                f"--remote-debugging-port={cdp_port}",
                "--remote-debugging-address=127.0.0.1",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-size=1440,900",
                # 强制抖音相关域名直连不走科学上网代理，防止写操作 /comment/delete 因代理 IP 报“服务器打瞌睡了”
                "--proxy-bypass-list=*.douyin.com;*.bytedance.com;*.bytescm.com;*.douyinstatic.com;*.snssdk.com;127.0.0.1;localhost",
            ]
            if platform.system().lower() == "darwin":
                # 关键：在 Mac 上统一使用内置固定加密存储，避免子进程无法静默读取系统钥匙串导致重启丢失 Cookie
                cmd.append("--use-mock-keychain")
            if headless:
                cmd.append("--headless=new")
            cmd.append("about:blank")

            logger.info("启动本机正式版浏览器 (%s, 无头=%s)...", channel or "native", headless)
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                if not _wait_cdp_endpoint(cdp_port, timeout_sec=15.0):
                    raise RuntimeError("等待本机浏览器调试端口就绪超时，请确认浏览器未被异常卡死。")

                with sync_playwright() as pw:
                    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp_port}")
                    context = browser.contexts[0] if browser.contexts else browser.new_context()
                    context.set_default_timeout(self.cfg.timeout_ms)
                    self._restore_cookies_if_available(context)
                    page = context.pages[0] if context.pages else context.new_page()
                    try:
                        yield context, page
                    finally:
                        self._backup_auth_state(context)
                        try:
                            browser.close()
                        except Exception:
                            pass
            finally:
                _graceful_stop_process(proc)
            return

        # 兜底：若机器既无 Chrome 也无 Edge，使用内置 Chromium
        launch_kwargs: dict = {
            "user_data_dir": str(BROWSER_PROFILE_DIR),
            "headless": headless,
            "viewport": {"width": 1440, "height": 900},
            "locale": "zh-CN",
        }
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(**launch_kwargs)
            context.set_default_timeout(self.cfg.timeout_ms)
            self._restore_cookies_if_available(context)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                yield context, page
            finally:
                self._backup_auth_state(context)
                try:
                    context.close()
                except Exception:
                    pass

    def detect_security_challenge(self, page: Page) -> bool:
        """检测页面是否弹出了滑块或安全验证码（一旦出现必须立即停机由人工处理）."""
        captcha_selectors = [
            "#captcha_container",
            ".secsdk-captcha-wrapper",
            "iframe[src*='verifycenter']",
            "iframe[src*='captcha']",
        ]
        for sel in captcha_selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return True
            except Exception:
                continue
        return False

    def _has_login_wall(self, page: Page) -> bool:
        """检测页面是否正显示未登录卡片."""
        login_markers = ["我是创作者", "我是MCN机构", "扫码登录", "验证码登录", "请输入手机号"]
        for txt in login_markers:
            try:
                loc = page.get_by_text(txt, exact=False)
                if loc.count() > 0 and loc.first.is_visible():
                    return True
            except Exception:
                continue
        return False

    def _has_creator_dashboard(self, page: Page) -> bool:
        """正向确认已进入创作者中心后台界面（匹配 2026 创作者中心真实左侧导航与评论页按钮）."""
        dashboard_markers = ["作品发布", "内容管理", "数据中心", "收入变现", "创作服务", "选择作品", "评论管理"]
        hit_count = 0
        for txt in dashboard_markers:
            try:
                loc = page.get_by_text(txt, exact=False)
                if loc.count() > 0 and loc.first.is_visible():
                    hit_count += 1
                    if hit_count >= 2:
                        return True
            except Exception:
                continue
        return False

    def wait_and_verify_login(self, page: Page, wait_sec: float = 14.0) -> bool:
        """等待 React 页面完成渲染，精准判断是否真正处于已登录状态."""
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if self._has_login_wall(page):
                return False
            if self._has_creator_dashboard(page):
                return True
            time.sleep(0.6)
        return not self._has_login_wall(page) and self._has_creator_dashboard(page)

    def ensure_ready_on_comment_page(self, page: Page) -> None:
        """导航至创作者中心「评论管理」页，并严格校验登录态与安全状态."""
        logger.info("正在打开抖音创作者中心评论管理页: %s", COMMENT_MANAGE_URL)
        page.goto(COMMENT_MANAGE_URL, wait_until="domcontentloaded")
        human_delay(2.2, 3.5)

        if self.detect_security_challenge(page):
            snap = LOGS_DIR / "security_challenge_alert.png"
            page.screenshot(path=str(snap))
            raise SecurityChallengeError(
                f"抖音后台弹出安全验证提示（截图已存至 {snap.name}），程序已安全暂停，请人工确认。"
            )

        if not self.wait_and_verify_login(page, wait_sec=14.0):
            snap = LOGS_DIR / "not_logged_in_snapshot.png"
            try:
                page.screenshot(path=str(snap))
            except Exception:
                pass
            raise AuthExpiredError(
                "当前尚未登录抖音创作者中心（或登录已过期），请先点击页面右上角「扫码登录抖音」完成登录。"
            )

        if "/interactive/comment" not in page.url:
            logger.info("正在从左侧菜单进入「评论管理」...")
            for menu_text in ("互动管理", "评论管理"):
                try:
                    item = page.get_by_text(menu_text, exact=False).first
                    if item.count() > 0 and item.is_visible():
                        item.click()
                        human_delay(1.2, 2.2)
                except Exception:
                    continue

    def interactive_login(
        self,
        wait_seconds: int = 300,
        manual_finish_event: threading.Event | None = None,
    ) -> bool:
        """启动原生正式版浏览器扫码登录，自动检测进入后台（或响应用户点击完成按钮）并双重备份 Cookie."""
        logger.info("📱 正在打开本机正式版浏览器登录窗口（二维码加载后请用手机抖音扫码）...")
        with self.open_session(force_headed=True) as (context, page):
            page.goto(COMMENT_MANAGE_URL, wait_until="domcontentloaded")
            deadline = time.time() + wait_seconds
            while time.time() < deadline:
                time.sleep(1.5)
                if page.is_closed():
                    logger.warning("检测到登录浏览器窗口被手动关闭。")
                    saved_n = self._backup_auth_state(context)
                    return saved_n > 0

                # 自动检测：用户扫码后页面已成功跳入创作者中心后台！
                if self._has_creator_dashboard(page) and not self._has_login_wall(page):
                    logger.info("✅ 检测到已成功进入创作者中心后台！正在巩固并持久化保存登录凭证...")
                    time.sleep(3.0)
                    saved_n = self._backup_auth_state(context)
                    logger.info("✅ 登录态双重持久化成功（共保存 %d 项抖音凭证），浏览器即将自动关闭。", saved_n)
                    return True

                # 人工点击了网页上的「✅ 我已登录完成」按钮
                if manual_finish_event is not None and manual_finish_event.is_set():
                    saved_n = self._backup_auth_state(context)
                    logger.info("✅ 已响应手动完成指令，保存 %d 项抖音凭证。", saved_n)
                    return saved_n > 0

            logger.warning("等待扫码登录超时（%d 秒）。", wait_seconds)
            return False
