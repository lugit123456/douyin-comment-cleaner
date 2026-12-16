"""跨平台配置加载与运行目录管理模块（支持 macOS / Windows）."""

from __future__ import annotations

import shutil
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, List

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
BROWSER_PROFILE_DIR = DATA_DIR / "native_chrome_profile"
AUTH_STATE_PATH = DATA_DIR / "auth_state.json"
DB_PATH = DATA_DIR / "reviewed_cache.sqlite3"
REPORTS_DIR = PROJECT_ROOT / "reports"
LOGS_DIR = PROJECT_ROOT / "logs"


@dataclass
class TargetWork:
    title_keyword: str
    enabled: bool = True
    expires_at: str = ""  # 截止日期 "YYYY-MM-DD"（含当天 23:59 有效），空字符串表示长期有效

    def parse_expire_date(self) -> date | None:
        raw = (self.expires_at or "").strip()
        if not raw:
            return None
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None

    def is_expired(self, today: date | None = None) -> bool:
        exp = self.parse_expire_date()
        if exp is None:
            return False
        cur = today or date.today()
        return cur > exp

    def days_remaining(self, today: date | None = None) -> int | None:
        exp = self.parse_expire_date()
        if exp is None:
            return None
        cur = today or date.today()
        return (exp - cur).days


@dataclass
class CleanerConfig:
    scan_mode: str = "stream"  # "stream" | "keyword"
    dry_run: bool = True
    auto_enabled: bool = True
    active_start_time: str = "08:00"
    active_end_time: str = "23:59"
    prevent_sleep: bool = True
    max_pages_per_work: int = 0        # 0 = 不限制下拉屏数（一直刷到底 / 触发增量水位线 / 达到单轮限删上限为止）
    max_rounds_per_keyword: int = 20
    interval_minutes: int = 60
    protect_author_and_pinned: bool = True
    action_delay_min: float = 1.6
    action_delay_max: float = 3.6
    # 多作品拟人防风控参数
    max_works_per_cycle: int = 3       # 单轮最多连续清理几个作品（超出时每轮自动按最久未清优先轮换；0=不限）
    work_rest_min_sec: float = 15.0    # 切换下一个作品前的拟人休息最短秒数
    work_rest_max_sec: float = 35.0    # 切换下一个作品前的拟人休息最长秒数
    max_deletes_per_cycle: int = 120   # 单轮全局最多删除条数上限（防短时间高频删除触发风控，0=不限）
    # 增量极速扫描水位线（因为最新评论在最上方，连续遇到 N 条上次已审保留的老评论即自动停刷）
    incremental_stop_enabled: bool = True
    incremental_stop_threshold: int = 8


@dataclass
class BrowserConfig:
    headless: bool = False
    channel: str = ""
    timeout_ms: int = 30000


@dataclass
class RulesConfig:
    pure_emoji_tokens: List[str] = field(default_factory=list)
    direct_delete_keywords: List[str] = field(default_factory=list)
    ai_review_keywords: List[str] = field(default_factory=list)
    review_all_new_in_stream_mode: bool = False
    auto_learn_keywords: bool = True
    auto_learn_min_hits: int = 2
    max_emojis_before_delete: int = 3  # 一句话中出现 >= N 个表情直接 0-Token 秒删（0=不限制）


@dataclass
class LLMConfig:
    enabled: bool = True
    base_url: str = ""
    api_key: str = ""
    model: str = "gemini-2.5-flash"
    temperature: float = 0.1
    timeout_seconds: int = 40
    batch_size: int = 20
    business_context: str = ""


@dataclass
class FeishuConfig:
    enabled: bool = True
    webhook_url: str = ""
    secret: str = ""
    notify_on_summary: bool = True
    notify_on_alert: bool = True


@dataclass
class AppConfig:
    target_works: List[TargetWork]
    cleaner: CleanerConfig
    browser: BrowserConfig
    rules: RulesConfig
    llm: LLMConfig
    feishu: FeishuConfig

    @property
    def active_works(self) -> List[TargetWork]:
        return [
            w for w in self.target_works
            if w.enabled and w.title_keyword and w.title_keyword.strip() and not w.is_expired()
        ]


def ensure_runtime_dirs() -> None:
    """确保跨平台运行所需的数据、浏览器存档、报表与日志目录存在."""
    for folder in (DATA_DIR, BROWSER_PROFILE_DIR, REPORTS_DIR, LOGS_DIR):
        folder.mkdir(parents=True, exist_ok=True)


def ensure_config_file(config_path: Path | None = None) -> Path:
    """若 config.yaml 不存在，自动从 config.example.yaml 复制生成."""
    target = config_path or (PROJECT_ROOT / "config.yaml")
    example = PROJECT_ROOT / "config.example.yaml"
    if not target.exists():
        if not example.exists():
            raise FileNotFoundError(f"未找到配置模板文件: {example}")
        shutil.copyfile(example, target)
    return target


def load_config(config_path: Path | None = None) -> AppConfig:
    """读取并解析 YAML 配置文件（强制 UTF-8，避免 Windows 默认 GBK 报错）."""
    ensure_runtime_dirs()
    cfg_file = ensure_config_file(config_path)
    raw: dict[str, Any] = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}

    works_raw = raw.get("target_works") or []
    target_works = [
        TargetWork(
            title_keyword=str(item.get("title_keyword", "")).strip(),
            enabled=bool(item.get("enabled", True)),
            expires_at=str(item.get("expires_at", "") or "").strip(),
        )
        for item in works_raw
        if isinstance(item, dict)
    ]

    cleaner_raw = raw.get("cleaner") or {}
    scan_mode = str(cleaner_raw.get("scan_mode", "stream")).strip().lower()
    if scan_mode not in ("stream", "keyword"):
        scan_mode = "stream"
    cleaner = CleanerConfig(
        scan_mode=scan_mode,
        dry_run=bool(cleaner_raw.get("dry_run", True)),
        auto_enabled=bool(cleaner_raw.get("auto_enabled", True)),
        active_start_time=str(cleaner_raw.get("active_start_time", "08:00")).strip() or "08:00",
        active_end_time=str(cleaner_raw.get("active_end_time", "23:59")).strip() or "23:59",
        prevent_sleep=bool(cleaner_raw.get("prevent_sleep", True)),
        max_pages_per_work=max(0, int(cleaner_raw.get("max_pages_per_work", 0))),
        max_rounds_per_keyword=max(1, int(cleaner_raw.get("max_rounds_per_keyword", 20))),
        interval_minutes=max(1, int(cleaner_raw.get("interval_minutes", 60))),
        protect_author_and_pinned=bool(cleaner_raw.get("protect_author_and_pinned", True)),
        action_delay_min=float(cleaner_raw.get("action_delay_min", 1.6)),
        action_delay_max=float(cleaner_raw.get("action_delay_max", 3.6)),
        max_works_per_cycle=max(0, int(cleaner_raw.get("max_works_per_cycle", 3))),
        work_rest_min_sec=max(2.0, float(cleaner_raw.get("work_rest_min_sec", 15.0))),
        work_rest_max_sec=max(3.0, float(cleaner_raw.get("work_rest_max_sec", 35.0))),
        max_deletes_per_cycle=max(0, int(cleaner_raw.get("max_deletes_per_cycle", 120))),
        incremental_stop_enabled=bool(cleaner_raw.get("incremental_stop_enabled", True)),
        incremental_stop_threshold=max(3, int(cleaner_raw.get("incremental_stop_threshold", 8))),
    )

    browser_raw = raw.get("browser") or {}
    browser = BrowserConfig(
        headless=bool(browser_raw.get("headless", False)),
        channel=str(browser_raw.get("channel", "")).strip(),
        timeout_ms=int(browser_raw.get("timeout_ms", 30000)),
    )

    rules_raw = raw.get("rules") or {}
    rules = RulesConfig(
        pure_emoji_tokens=[str(x) for x in (rules_raw.get("pure_emoji_tokens") or [])],
        direct_delete_keywords=[str(x) for x in (rules_raw.get("direct_delete_keywords") or [])],
        ai_review_keywords=[str(x) for x in (rules_raw.get("ai_review_keywords") or [])],
        review_all_new_in_stream_mode=bool(rules_raw.get("review_all_new_in_stream_mode", False)),
        auto_learn_keywords=bool(rules_raw.get("auto_learn_keywords", True)),
        auto_learn_min_hits=max(1, min(10, int(rules_raw.get("auto_learn_min_hits", 2)))),
        max_emojis_before_delete=max(0, int(rules_raw.get("max_emojis_before_delete", 3))),
    )

    llm_raw = raw.get("llm") or {}
    llm = LLMConfig(
        enabled=bool(llm_raw.get("enabled", True)),
        base_url=str(llm_raw.get("base_url", "")).strip().rstrip("/"),
        api_key=str(llm_raw.get("api_key", "")).strip(),
        model=str(llm_raw.get("model", "gemini-2.5-flash")).strip(),
        temperature=float(llm_raw.get("temperature", 0.1)),
        timeout_seconds=int(llm_raw.get("timeout_seconds", 40)),
        batch_size=max(1, min(30, int(llm_raw.get("batch_size", 20)))),
        business_context=str(llm_raw.get("business_context", "")).strip(),
    )

    feishu_raw = raw.get("feishu") or {}
    feishu = FeishuConfig(
        enabled=bool(feishu_raw.get("enabled", True)),
        webhook_url=str(feishu_raw.get("webhook_url", "")).strip(),
        secret=str(feishu_raw.get("secret", "")).strip(),
        notify_on_summary=bool(feishu_raw.get("notify_on_summary", True)),
        notify_on_alert=bool(feishu_raw.get("notify_on_alert", True)),
    )

    return AppConfig(
        target_works=target_works,
        cleaner=cleaner,
        browser=browser,
        rules=rules,
        llm=llm,
        feishu=feishu,
    )


def config_to_dict(cfg: AppConfig) -> Dict[str, Any]:
    """将 AppConfig 序列化为前端与 YAML 通用的字典结构."""
    return {
        "target_works": [asdict(w) for w in cfg.target_works],
        "cleaner": asdict(cfg.cleaner),
        "browser": asdict(cfg.browser),
        "rules": asdict(cfg.rules),
        "llm": asdict(cfg.llm),
        "feishu": asdict(cfg.feishu),
    }


def save_config(cfg: AppConfig, config_path: Path | None = None) -> Path:
    """将配置持久化写回 config.yaml（UTF-8 编码，保留中文可读性）."""
    ensure_runtime_dirs()
    target = config_path or (PROJECT_ROOT / "config.yaml")
    data = config_to_dict(cfg)
    yaml_text = yaml.safe_dump(
        data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    target.write_text(yaml_text, encoding="utf-8")
    return target
