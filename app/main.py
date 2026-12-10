"""抖音创作者中心投流作品 AI 智能清评 Agent 主入口（支持 macOS & Windows）.

常用命令：
  python main.py --login          # 首次运行（或登录过期后）弹窗扫码保存登录态
  python main.py --test-llm       # 一键测试中转站大模型 API 连通性与水贴识别效果
  python main.py --test-feishu    # 一键测试飞书机器人 Webhook 卡片推送
  python main.py --once           # 立即执行一轮巡检清理
  python main.py --daemon         # 按配置文件 interval_minutes 定时后台循环巡检
  python main.py --once --headed  # 弹出可见浏览器窗口观看完整执行过程
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime
from pathlib import Path

from src.browser_manager import AuthExpiredError, BrowserManager, SecurityChallengeError
from src.config_loader import LOGS_DIR, ensure_runtime_dirs, load_config
from src.douyin_cleaner import DouyinCommentCleaner
from src.filter_engine import FilterEngine
from src.llm_reviewer import LLMReviewer
from src.notifier import Notifier
from src.state_store import CommentItem, StateStore
from src.web_server import start_web_console


def setup_logging() -> logging.Logger:
    ensure_runtime_dirs()
    log_file = LOGS_DIR / f"cleaner_{datetime.now().strftime('%Y%m%d')}.log"
    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    logging.basicConfig(
        level=logging.INFO,
        format=fmt,
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )
    return logging.getLogger("douyin_cleaner")


def run_test_feishu(notifier: Notifier) -> int:
    print("正在发送飞书测试卡片消息...")
    ok = notifier._post_feishu_card(
        "🔔 抖音清评 Agent 连通性测试",
        "飞书自定义机器人配置成功！后续登录态过期告警与每轮投流清评简报将推送至本群。",
        header_color="blue",
    )
    if ok:
        print("✅ 飞书测试消息发送成功！请查看飞书群。")
        return 0
    print("❌ 飞书消息发送失败，请检查 config.yaml 中的 feishu.webhook_url 和 secret 配置。")
    return 1


def run_test_llm(reviewer: LLMReviewer) -> int:
    if not reviewer.is_ready:
        print("❌ 请先在 config.yaml 中填写有效的 llm.base_url 和 llm.api_key。")
        return 1

    print(f"正在向中转站 [{reviewer.cfg.base_url}] 请求模型 [{reviewer.cfg.model}] 进行模拟评论测试...")
    samples = [
        CommentItem(0, "测试投流视频", "用户A", "豆包真是万能小帮手，太厉害太好用了[赞][玫瑰]"),
        CommentItem(1, "测试投流视频", "用户B", "转圈攒金币💰💰每天打卡领币"),
        CommentItem(2, "测试投流视频", "潜在客户C", "你们这套方案挺好用，企业版一年多少钱？怎么联系合作？"),
        CommentItem(3, "测试投流视频", "路人D", "强"),
    ]
    verdicts = reviewer.review_batch(samples)
    if not verdicts:
        print("❌ 中转站大模型未返回有效结果，请检查 base_url、api_key 或模型名称。")
        return 1

    print("\n✅ 中转站大模型连通成功！模拟判定结果如下：")
    for item in samples:
        v = verdicts.get(item.index_on_page)
        if v:
            tag = "🗑️ 判定水贴(删)" if v.is_spam else ("⭐ 高意向客户(留)" if v.is_high_intent else "✅ 正常评论(留)")
            print(f"  [{tag}] @{item.user_name}: 「{item.content}」 -> 原因: {v.reason}")
    return 0


def execute_single_cycle(cfg_path: Path | None, force_headed: bool, override_dry_run: bool | None) -> bool:
    """执行单轮巡检，每次重新读取 config.yaml（方便后台挂机时热修改作品标题或词库无需重启）."""
    logger = logging.getLogger("douyin_cleaner")
    cfg = load_config(cfg_path)
    if force_headed:
        cfg.browser.headless = False
    if override_dry_run is not None:
        cfg.cleaner.dry_run = override_dry_run

    notifier = Notifier(cfg.feishu)
    store = StateStore()
    browser_mgr = BrowserManager(cfg.browser)
    filter_engine = FilterEngine(cfg, store)
    cleaner = DouyinCommentCleaner(cfg, browser_mgr, filter_engine)

    mode_str = "【试运行 dry_run=True（只识别不真删）】" if cfg.cleaner.dry_run else "【正式删除模式】"
    logger.info("========== 开始执行投流作品评论巡检 %s ==========", mode_str)

    try:
        summary = cleaner.run_once()
        report_file = store.export_csv_report(summary)
        logger.info(
            "本轮完成 | 扫描: %d 条 | 缓存跳过: %d 条 | 识别水贴: %d 条 (规则:%d, AI:%d) | 实际删除: %d 条 | 高意向客户: %d 条",
            summary.scanned_count,
            summary.cached_skip_count,
            summary.total_marked_delete,
            summary.rule_delete_count,
            summary.llm_delete_count,
            summary.actual_deleted_count,
            len(summary.high_intent_leads),
        )
        if report_file:
            logger.info("📄 本轮审计报表已生成: %s", report_file)
        notifier.notify_summary(summary)
        return True

    except AuthExpiredError as exc:
        notifier.notify_alert("抖音创作者中心登录态已过期", str(exc))
        return False
    except SecurityChallengeError as exc:
        notifier.notify_alert("抖音创作者中心触发安全验证暂停", str(exc))
        return False
    except Exception as exc:
        logger.exception("巡检过程中发生未预期异常: %s", exc)
        notifier.notify_alert("抖音清评 Agent 运行异常", str(exc))
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="抖音创作者中心 - 投流作品 AI 智能清评 Agent")
    parser.add_argument("--config", type=str, default=None, help="自定义配置文件路径（默认读取 config.yaml）")
    parser.add_argument("--login", action="store_true", help="弹出可见浏览器窗口扫码登录并持久化保存")
    parser.add_argument("--once", action="store_true", help="立即执行单次巡检清理并退出")
    parser.add_argument("--daemon", action="store_true", help="启动后台定时循环巡检模式")
    parser.add_argument("--headed", action="store_true", help="强制弹出可见浏览器窗口（便于观察调试）")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true", default=None, help="强制开启试运行（不实际点删除）")
    parser.add_argument("--live", dest="live", action="store_true", default=False, help="强制开启正式删除（覆盖配置 dry_run）")
    parser.add_argument("--web", action="store_true", help="启动可视化运营管理网页后台（默认推荐模式）")
    parser.add_argument("--port", type=int, default=18765, help="可视化网页后台本地端口号（默认 18765）")
    parser.add_argument("--no-open", action="store_true", help="启动网页后台时不自动弹出浏览器标签页")
    parser.add_argument("--test-feishu", action="store_true", help="发送一条飞书群机器人测试卡片")
    parser.add_argument("--test-llm", action="store_true", help="使用模拟评论测试中转站大模型 API")

    args = parser.parse_args()
    logger = setup_logging()
    cfg_path = Path(args.config).resolve() if args.config else None
    cfg = load_config(cfg_path)

    # 若未传任何特定 CLI 动作参数，或显式传了 --web，则默认直接进入运营可视化网页控制台
    is_default_web = not any([args.login, args.once, args.daemon, args.test_feishu, args.test_llm])
    if args.web or is_default_web:
        start_web_console(
            config_path=cfg_path,
            port=args.port,
            open_browser=not args.no_open,
        )
        return 0

    if args.login:
        ok = BrowserManager(cfg.browser).interactive_login()
        return 0 if ok else 1

    if args.test_feishu:
        return run_test_feishu(Notifier(cfg.feishu))

    if args.test_llm:
        return run_test_llm(LLMReviewer(cfg.llm))

    override_dry_run: bool | None = None
    if args.live:
        override_dry_run = False
    elif args.dry_run:
        override_dry_run = True

    if args.daemon:
        logger.info("🚀 已启动定时后台巡检守护模式（支持运行中随时修改 config.yaml 热生效，按 Ctrl+C 停止）")
        while True:
            ok = execute_single_cycle(cfg_path, force_headed=args.headed, override_dry_run=override_dry_run)
            latest_cfg = load_config(cfg_path)
            wait_mins = latest_cfg.cleaner.interval_minutes
            if not ok:
                logger.warning("本轮因登录态或安全校验暂停，请先完成扫码登录后再重新启动定时巡检。")
                return 1
            logger.info("💤 浏览器已关闭释放内存，将在 %d 分钟后自动启动下一轮巡检...", wait_mins)
            time.sleep(wait_mins * 60)
    else:
        ok = execute_single_cycle(cfg_path, force_headed=args.headed, override_dry_run=override_dry_run)
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
