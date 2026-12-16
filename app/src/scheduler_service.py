"""后台常驻调度服务：管理可执行时间段、清洗频率、一键开关删除功能与跨平台防空闲休眠."""

from __future__ import annotations

import collections
import ctypes
import logging
import platform
import random
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, List

from .browser_manager import AuthExpiredError, BrowserManager, SecurityChallengeError
from .config_loader import (
    AUTH_STATE_PATH,
    AppConfig,
    BROWSER_PROFILE_DIR,
    TargetWork,
    config_to_dict,
    load_config,
    save_config,
)
from .douyin_cleaner import DouyinCommentCleaner
from .filter_engine import FilterEngine
from .notifier import Notifier
from .state_store import StateStore

logger = logging.getLogger("douyin_cleaner")


def is_within_time_window(start_hhmm: str, end_hhmm: str, now: datetime | None = None) -> bool:
    """判断当前本地时间是否处于可执行时间段内（支持常规时段 08:00~23:30 及跨零点时段 22:00~02:00）."""
    cur = now or datetime.now()
    try:
        sh, sm = [int(x) for x in start_hhmm.strip().split(":")[:2]]
        eh, em = [int(x) for x in end_hhmm.strip().split(":")[:2]]
    except Exception:
        return True
    cur_mins = cur.hour * 60 + cur.minute
    start_mins = sh * 60 + sm
    end_mins = eh * 60 + em
    if start_mins <= end_mins:
        return start_mins <= cur_mins <= end_mins
    return cur_mins >= start_mins or cur_mins <= end_mins


class RingLogHandler(logging.Handler):
    """捕获最新运行日志供网页端实时查看，无需运营打开命令行黑框."""

    def __init__(self, maxlen: int = 120) -> None:
        super().__init__()
        self.records: Deque[str] = collections.deque(maxlen=maxlen)
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append(self.format(record))
        except Exception:
            pass


class SleepGuard:
    """跨平台防止电脑空闲自动休眠（Mac 使用 caffeinate -i，Windows 使用 SetThreadExecutionState）."""

    def __init__(self) -> None:
        self._mac_proc: subprocess.Popen | None = None
        self._active = False

    def set_active(self, enable: bool) -> None:
        sys_name = platform.system().lower()
        if enable and not self._active:
            self._active = True
            if sys_name == "darwin":
                try:
                    self._mac_proc = subprocess.Popen(
                        ["caffeinate", "-i"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    pass
            elif sys_name == "windows":
                try:
                    # ES_CONTINUOUS (0x80000000) | ES_SYSTEM_REQUIRED (0x00000001)
                    ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
                except Exception:
                    pass
        elif not enable and self._active:
            self._active = False
            if self._mac_proc is not None:
                try:
                    self._mac_proc.terminate()
                    self._mac_proc.wait(timeout=2)
                except Exception:
                    pass
                self._mac_proc = None
            elif sys_name == "windows":
                try:
                    ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
                except Exception:
                    pass


class CleanerSchedulerService:
    """运营可视化后台的核心状态机与定时调度引擎."""

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path
        self._lock = threading.Lock()
        self._browser_lock = threading.Lock()
        self.store = StateStore()
        self.sleep_guard = SleepGuard()

        self.log_handler = RingLogHandler(maxlen=150)
        logging.getLogger("douyin_cleaner").addHandler(self.log_handler)

        # 运行时动态状态
        self.state: str = "idle"  # "idle" | "running" | "logging_in"
        self._login_finish_event = threading.Event()
        self.auth_warning: str = ""
        self.last_run_time: str = "尚未执行"
        self.last_run_epoch: float = 0.0
        self.last_deleted_count: int = 0
        self.last_marked_spam_count: int = 0
        self.last_scanned_count: int = 0
        self.last_leads: List[Dict[str, str]] = []
        self.work_last_cleaned: Dict[str, float] = {}
        self.next_run_ts: float = 0.0
        self._last_expire_check_ts: float = 0.0
        self._stop_event = threading.Event()

        cfg = load_config(self.config_path)
        self._apply_sleep_policy(cfg)
        self._schedule_next(cfg, initial=True)

        self._worker = threading.Thread(target=self._loop, daemon=True, name="CleanerScheduler")
        self._worker.start()

    def pick_works_for_cycle(self, cfg: AppConfig) -> List[TargetWork]:
        """按「最久未清理优先 + 随机微扰」抽取本轮要处理的作品子集，防止多作品一次性并发触发风控."""
        valid = [
            w for w in cfg.active_works
            if not w.title_keyword.startswith("示例投流作品")
        ]
        if not valid:
            return []
        max_n = cfg.cleaner.max_works_per_cycle
        # 按上次清理时间升序排（从未清过的排最前，加入 0~0.5 秒随机抖动打破死板固定顺序）
        ranked = sorted(
            valid,
            key=lambda w: self.work_last_cleaned.get(w.title_keyword, 0.0) + random.uniform(0.0, 0.5),
        )
        if max_n > 0 and len(ranked) > max_n:
            chosen = ranked[:max_n]
            random.shuffle(chosen)
            logger.info(
                "🛡️ 多作品防风控轮换：共启用 %d 个作品，本轮抽取最久未巡检的 %d 个执行（%s），其余作品下轮自动轮换。",
                len(valid),
                len(chosen),
                "、".join(f"《{w.title_keyword}》" for w in chosen),
            )
            return chosen
        # 即使未超单轮上限，也随机打乱先后访问顺序模拟真人习惯
        shuffled = list(ranked)
        random.shuffle(shuffled)
        return shuffled
    def _has_valid_target_works(self, cfg: AppConfig) -> bool:
        return any(
            w.enabled
            and w.title_keyword
            and not w.title_keyword.startswith("示例投流作品")
            and not w.is_expired()
            for w in cfg.target_works
        )

    def check_and_expire_works(self) -> List[TargetWork]:
        """检查已到达截止日期的投流作品：自动停用落盘并推送飞书到期提醒."""
        newly_expired: List[TargetWork] = []
        feishu_cfg = None
        with self._lock:
            cfg = load_config(self.config_path)
            for w in cfg.target_works:
                if (
                    w.enabled
                    and w.title_keyword
                    and not w.title_keyword.startswith("示例投流作品")
                    and w.is_expired()
                ):
                    w.enabled = False
                    newly_expired.append(w)
            if newly_expired:
                save_config(cfg, self.config_path)
                feishu_cfg = cfg.feishu

        if newly_expired:
            lines: List[str] = []
            for w in newly_expired:
                logger.info(
                    "⏰ 投流作品《%s》已于 %s 到期，已自动停止巡检（如需继续投流，请在控制台延长截止日期）。",
                    w.title_keyword,
                    w.expires_at,
                )
                lines.append(f"- 《{w.title_keyword}》（截止日期：{w.expires_at}）")
            if feishu_cfg is not None:
                msg = (
                    "以下投流作品已到达设定截止日期，系统已自动停止评论区巡检：\n"
                    + "\n".join(lines)
                    + "\n\n如客户继续投流，请打开清评控制台重新选择时长（如 1周 / 2周）即可恢复巡检。"
                )
                try:
                    Notifier(feishu_cfg).notify_alert("投流清评任务已到期自动停跑", msg)
                except Exception as exc:
                    logger.warning("发送作品到期飞书提醒异常: %s", exc)
        return newly_expired

    def _apply_sleep_policy(self, cfg: AppConfig) -> None:
        should_prevent = cfg.cleaner.auto_enabled and cfg.cleaner.prevent_sleep
        self.sleep_guard.set_active(should_prevent)

    def _schedule_next(self, cfg: AppConfig, initial: bool = False) -> None:
        if not cfg.cleaner.auto_enabled:
            self.next_run_ts = 0.0
            return
        if initial and self._has_valid_target_works(cfg):
            # 启动后若已配好真实作品，15 秒后自动开始首轮巡检
            self.next_run_ts = time.time() + 15
        else:
            self.next_run_ts = time.time() + cfg.cleaner.interval_minutes * 60

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            time.sleep(2.0)
            now_ts = time.time()
            if now_ts - self._last_expire_check_ts >= 60.0:
                self._last_expire_check_ts = now_ts
                try:
                    self.check_and_expire_works()
                except Exception as exc:
                    logger.debug("定时检查作品到期异常: %s", exc)

            cfg = load_config(self.config_path)
            self._apply_sleep_policy(cfg)

            if not cfg.cleaner.auto_enabled or self.state != "idle":
                continue
            if self.next_run_ts <= 0:
                self._schedule_next(cfg)
                continue
            if time.time() < self.next_run_ts:
                continue

            # 到达触发时间：检查是否在可执行时间窗口内
            if not is_within_time_window(cfg.cleaner.active_start_time, cfg.cleaner.active_end_time):
                # 不在可执行时段，顺延 60 秒再检查，一旦进入时段立即开跑
                self.next_run_ts = time.time() + 60
                continue

            if not self._has_valid_target_works(cfg):
                logger.info("尚未配置实际投流作品标题，自动巡检待机中，请在网页上填写目标作品。")
                self._schedule_next(cfg)
                continue

            self._execute_cleaning_job(headed=False)

    def _execute_cleaning_job(self, headed: bool = False) -> None:
        if not self._browser_lock.acquire(blocking=False):
            logger.warning("当前已有浏览器任务正在执行中，请稍候。")
            return

        self.state = "running"
        self.check_and_expire_works()
        cfg = load_config(self.config_path)
        if headed:
            cfg.browser.headless = False

        notifier = Notifier(cfg.feishu)
        browser_mgr = BrowserManager(cfg.browser)
        filter_engine = FilterEngine(cfg, self.store, config_path=self.config_path)
        cleaner = DouyinCommentCleaner(cfg, browser_mgr, filter_engine)

        del_status = "【开启删除】" if not cfg.cleaner.dry_run else "【关闭删除(仅识别记录)】"
        logger.info("▶ 开始执行评论清洗任务 %s", del_status)

        try:
            chosen_works = self.pick_works_for_cycle(cfg)

            def _mark_work_cleaned(w: TargetWork) -> None:
                self.work_last_cleaned[w.title_keyword] = time.time()

            summary = cleaner.run_once(selected_works=chosen_works, on_work_done=_mark_work_cleaned)
            self.store.export_csv_report(summary)

            self.auth_warning = ""
            self.last_run_epoch = time.time()
            self.last_run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.last_scanned_count = summary.scanned_count
            self.last_marked_spam_count = summary.total_marked_delete
            self.last_deleted_count = summary.actual_deleted_count
            self.last_leads = [
                {
                    "work_title": d.comment.work_title,
                    "user_name": d.comment.user_name,
                    "content": d.comment.content,
                    "reason": d.reason,
                }
                for d in summary.high_intent_leads[:20]
            ]
            logger.info(
                "✅ 本次执行完毕：扫描 %d 条 ｜ 识别水贴 %d 条 ｜ 实际删除 %d 条",
                summary.scanned_count,
                summary.total_marked_delete,
                summary.actual_deleted_count,
            )
            notifier.notify_summary(summary)

        except AuthExpiredError as exc:
            self.auth_warning = "登录未完成或已过期，请点击页面右上角「扫码登录抖音」"
            notifier.notify_alert("抖音创作者中心登录态已过期", str(exc))
        except SecurityChallengeError as exc:
            self.auth_warning = "触发抖音安全验证，请点击「可见窗口运行一次」人工滑块确认"
            notifier.notify_alert("抖音创作者中心触发安全验证", str(exc))
        except Exception as exc:
            logger.exception("执行异常: %s", exc)
            notifier.notify_alert("清评任务异常", str(exc))
        finally:
            self.state = "idle"
            latest_cfg = load_config(self.config_path)
            self._schedule_next(latest_cfg)
            self._browser_lock.release()

    def trigger_run_now(self, headed: bool = False) -> tuple[bool, str]:
        if self.state != "idle":
            return False, "当前正在执行任务或等待扫码中，请稍候"
        self.check_and_expire_works()
        cfg = load_config(self.config_path)
        if not self._has_valid_target_works(cfg):
            return False, "请先在页面配置并启用至少 1 条未到期的投流作品标题！"
        threading.Thread(
            target=self._execute_cleaning_job,
            kwargs={"headed": headed},
            daemon=True,
        ).start()
        return True, "已触发立即清洗任务，请查看下方实时日志"

    def trigger_login(self) -> tuple[bool, str]:
        if self.state != "idle":
            return False, "当前有任务正在运行，请等任务结束后再点扫码登录"

        self._login_finish_event.clear()

        def _login_task() -> None:
            if not self._browser_lock.acquire(blocking=False):
                return
            self.state = "logging_in"
            try:
                cfg = load_config(self.config_path)
                ok = BrowserManager(cfg.browser).interactive_login(
                    wait_seconds=300,
                    manual_finish_event=self._login_finish_event,
                )
                if ok:
                    self.auth_warning = ""
                    logger.info("🎉 抖音创作者中心登录凭证已双重保存，后续运行无需重复扫码！")
            except Exception as exc:
                logger.exception("扫码登录过程出现异常: %s", exc)
            finally:
                self._login_finish_event.clear()
                self.state = "idle"
                self._browser_lock.release()

        threading.Thread(target=_login_task, daemon=True).start()
        return (
            True,
            "已弹出本机正式版浏览器！扫码进入后台后会自动保存并关窗（也可手动点右上角绿色按钮保存）。",
        )

    def finish_login(self) -> tuple[bool, str]:
        """通知正在等待的原生登录会话立即备份 Cookie 并安全关窗."""
        if self.state != "logging_in":
            return True, "登录已完成！"
        self._login_finish_event.set()
        return True, "正在将最新登录 Cookie 双重落盘并关闭登录窗口，请稍候 1~2 秒..."

    def set_delete_enabled(self, delete_enabled: bool) -> AppConfig:
        """一键开启 / 关闭删除评论功能（delete_enabled=True 对应 dry_run=False）."""
        with self._lock:
            cfg = load_config(self.config_path)
            cfg.cleaner.dry_run = not delete_enabled
            save_config(cfg, self.config_path)
        state_txt = "已开启正式删除评论功能" if delete_enabled else "已关闭删除功能（当前仅识别水贴不删评论）"
        logger.info("🔘 运营切换开关：%s", state_txt)
        return cfg

    def set_auto_enabled(self, auto_enabled: bool) -> AppConfig:
        """一键开启 / 暂停自动定时执行."""
        with self._lock:
            cfg = load_config(self.config_path)
            old_auto = cfg.cleaner.auto_enabled
            old_interval = cfg.cleaner.interval_minutes
            cfg.cleaner.auto_enabled = auto_enabled
            save_config(cfg, self.config_path)
            self._apply_sleep_policy(cfg)

            # 智能处理下次执行倒计时：不因普通保存而无故把快到点的任务重置推迟！
            if not cfg.cleaner.auto_enabled:
                self.next_run_ts = 0.0
            elif not old_auto and cfg.cleaner.auto_enabled:
                self._schedule_next(cfg)
            elif cfg.cleaner.interval_minutes != old_interval:
                new_span = cfg.cleaner.interval_minutes * 60
                if self.last_run_epoch > 0:
                    # 基于上次真实执行完成时间 + 新间隔重算（若已过点则 5 秒后立刻执行）
                    self.next_run_ts = max(time.time() + 5.0, self.last_run_epoch + new_span)
                elif self.next_run_ts > 0:
                    # 尚未执行过：若缩短了频率则提前，若拉长了频率则按比例顺延
                    self.next_run_ts = time.time() + new_span
                else:
                    self._schedule_next(cfg)
            elif self.next_run_ts <= 0:
                self._schedule_next(cfg)
        logger.info("🔘 自动定时巡检已%s", "开启" if auto_enabled else "暂停")
        return cfg

    def update_full_config(self, payload: Dict[str, Any]) -> AppConfig:
        """保存网页端提交的全量配置（仅当频率或自动开关变化时才平滑调整下次执行时间，不无故重置倒计时）."""
        with self._lock:
            cfg = load_config(self.config_path)
            old_interval = cfg.cleaner.interval_minutes
            old_auto = cfg.cleaner.auto_enabled

            if "target_works" in payload and isinstance(payload["target_works"], list):
                cfg.target_works = [
                    TargetWork(
                        title_keyword=str(w.get("title_keyword", "")).strip(),
                        enabled=bool(w.get("enabled", True)),
                        expires_at=str(w.get("expires_at", "") or "").strip()[:10],
                    )
                    for w in payload["target_works"]
                    if isinstance(w, dict)
                ]

            c_in = payload.get("cleaner") or {}
            if c_in:
                if "delete_enabled" in c_in:
                    cfg.cleaner.dry_run = not bool(c_in["delete_enabled"])
                elif "dry_run" in c_in:
                    cfg.cleaner.dry_run = bool(c_in["dry_run"])
                if "auto_enabled" in c_in:
                    cfg.cleaner.auto_enabled = bool(c_in["auto_enabled"])
                if "interval_minutes" in c_in:
                    cfg.cleaner.interval_minutes = max(1, int(c_in["interval_minutes"]))
                if "active_start_time" in c_in:
                    cfg.cleaner.active_start_time = str(c_in["active_start_time"]).strip() or "08:00"
                if "active_end_time" in c_in:
                    cfg.cleaner.active_end_time = str(c_in["active_end_time"]).strip() or "23:59"
                if "prevent_sleep" in c_in:
                    cfg.cleaner.prevent_sleep = bool(c_in["prevent_sleep"])
                if "scan_mode" in c_in and c_in["scan_mode"] in ("stream", "keyword"):
                    cfg.cleaner.scan_mode = c_in["scan_mode"]
                if "max_pages_per_work" in c_in:
                    cfg.cleaner.max_pages_per_work = max(0, int(c_in["max_pages_per_work"]))
                if "max_works_per_cycle" in c_in:
                    cfg.cleaner.max_works_per_cycle = max(0, int(c_in["max_works_per_cycle"]))
                if "work_rest_min_sec" in c_in:
                    cfg.cleaner.work_rest_min_sec = max(2.0, float(c_in["work_rest_min_sec"]))
                if "work_rest_max_sec" in c_in:
                    cfg.cleaner.work_rest_max_sec = max(
                        cfg.cleaner.work_rest_min_sec + 1.0,
                        float(c_in["work_rest_max_sec"]),
                    )
                if "max_deletes_per_cycle" in c_in:
                    cfg.cleaner.max_deletes_per_cycle = max(0, int(c_in["max_deletes_per_cycle"]))
                if "protect_author_and_pinned" in c_in:
                    cfg.cleaner.protect_author_and_pinned = bool(c_in["protect_author_and_pinned"])
                if "incremental_stop_enabled" in c_in:
                    cfg.cleaner.incremental_stop_enabled = bool(c_in["incremental_stop_enabled"])
                if "incremental_stop_threshold" in c_in:
                    cfg.cleaner.incremental_stop_threshold = max(3, int(c_in["incremental_stop_threshold"]))

            r_in = payload.get("rules") or {}
            if r_in:
                old_direct = set(cfg.rules.direct_delete_keywords)
                for key in ("pure_emoji_tokens", "direct_delete_keywords", "ai_review_keywords"):
                    if key in r_in and isinstance(r_in[key], list):
                        setattr(cfg.rules, key, [str(x).strip() for x in r_in[key] if str(x).strip()])
                if "direct_delete_keywords" in r_in and isinstance(r_in["direct_delete_keywords"], list):
                    removed = list(old_direct - set(cfg.rules.direct_delete_keywords))
                    if removed:
                        self.store.mark_removed_keywords_ignored(removed)
                if "review_all_new_in_stream_mode" in r_in:
                    cfg.rules.review_all_new_in_stream_mode = bool(r_in["review_all_new_in_stream_mode"])
                if "auto_learn_keywords" in r_in:
                    cfg.rules.auto_learn_keywords = bool(r_in["auto_learn_keywords"])
                if "auto_learn_min_hits" in r_in:
                    cfg.rules.auto_learn_min_hits = max(1, min(10, int(r_in["auto_learn_min_hits"])))
                if "max_emojis_before_delete" in r_in:
                    cfg.rules.max_emojis_before_delete = max(0, int(r_in["max_emojis_before_delete"]))

            l_in = payload.get("llm") or {}
            if l_in:
                for key in ("base_url", "api_key", "model", "business_context"):
                    if key in l_in:
                        setattr(cfg.llm, key, str(l_in[key]).strip())
                if "enabled" in l_in:
                    cfg.llm.enabled = bool(l_in["enabled"])

            b_in = payload.get("browser") or {}
            if b_in and "headless" in b_in:
                cfg.browser.headless = bool(b_in["headless"])

            f_in = payload.get("feishu") or {}
            if f_in:
                for key in ("webhook_url", "secret"):
                    if key in f_in:
                        setattr(cfg.feishu, key, str(f_in[key]).strip())
                if "enabled" in f_in:
                    cfg.feishu.enabled = bool(f_in["enabled"])

            save_config(cfg, self.config_path)
            self._apply_sleep_policy(cfg)

            # 智能处理下次执行倒计时：不因普通保存而无故把快到点的任务重置推迟！
            if not cfg.cleaner.auto_enabled:
                self.next_run_ts = 0.0
            elif not old_auto and cfg.cleaner.auto_enabled:
                self._schedule_next(cfg)
            elif cfg.cleaner.interval_minutes != old_interval:
                new_span = cfg.cleaner.interval_minutes * 60
                if self.last_run_epoch > 0:
                    # 基于上次真实执行完成时间 + 新间隔重算（若已过点则 5 秒后立刻执行）
                    self.next_run_ts = max(time.time() + 5.0, self.last_run_epoch + new_span)
                elif self.next_run_ts > 0:
                    # 尚未执行过：若缩短了频率则提前，若拉长了频率则按比例顺延
                    self.next_run_ts = time.time() + new_span
                else:
                    self._schedule_next(cfg)
            elif self.next_run_ts <= 0:
                self._schedule_next(cfg)

        logger.info("💾 页面配置已保存并实时生效（周期: 每 %d 分钟, 时段: %s~%s）",
                    cfg.cleaner.interval_minutes, cfg.cleaner.active_start_time, cfg.cleaner.active_end_time)
        return cfg

    def get_dashboard_snapshot(self) -> Dict[str, Any]:
        """组装前端控制台轮询所需的全部状态、计数与日志."""
        cfg = load_config(self.config_path)
        db_metrics = self.store.get_deletion_metrics()
        in_window = is_within_time_window(cfg.cleaner.active_start_time, cfg.cleaner.active_end_time)
        has_profile = AUTH_STATE_PATH.is_file()

        remain_sec = max(0, int(self.next_run_ts - time.time())) if (cfg.cleaner.auto_enabled and self.next_run_ts > 0) else None
        next_run_str = (
            datetime.fromtimestamp(self.next_run_ts).strftime("%H:%M:%S")
            if (cfg.cleaner.auto_enabled and self.next_run_ts > 0)
            else "已暂停"
        )

        return {
            "state": self.state,
            "delete_enabled": not cfg.cleaner.dry_run,
            "auto_enabled": cfg.cleaner.auto_enabled,
            "in_active_window": in_window,
            "has_login_profile": has_profile,
            "auth_warning": self.auth_warning,
            "last_run_time": self.last_run_time,
            "last_deleted_count": self.last_deleted_count,
            "last_marked_spam_count": self.last_marked_spam_count,
            "last_scanned_count": self.last_scanned_count,
            "today_deleted_count": db_metrics["today_deleted"],
            "total_deleted_count": db_metrics["total_deleted"],
            "next_run_time": next_run_str,
            "next_run_remain_sec": remain_sec,
            "recent_leads": self.last_leads,
            "logs": list(self.log_handler.records)[-80:],
            "config": config_to_dict(cfg),
        }
