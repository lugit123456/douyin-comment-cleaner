"""核心逻辑自检单元测试（验证配置加载、双层过滤漏斗、JSON 鲁棒解析、SQLite 缓存与飞书签名）."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.config_loader import load_config
from src.filter_engine import FilterEngine
from src.llm_reviewer import _build_endpoint, _extract_json_payload
from src.notifier import _gen_feishu_sign
from src.state_store import CommentItem, ReviewDecision, RunSummary, StateStore


class TestCleanerCore(unittest.TestCase):
    def test_config_and_two_tier_funnel(self) -> None:
        cfg = load_config()
        cfg.llm.enabled = True
        cfg.llm.api_key = ""  # 开启大模型但未配有效 API Key，离线验证安全 SKIP 不发真实请求

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(db_path=Path(tmp) / "test.sqlite3")
            engine = FilterEngine(cfg, store)
            summary = RunSummary(dry_run=True, scan_mode="stream")

            # 预存一条历史已审保留的真实客户评论
            kept_customer = CommentItem(99, "投流作品A", "张总", "你们这个系统好用，怎么收费？", "5分钟前")
            store.save_kept_decisions(
                [ReviewDecision(kept_customer, "KEEP", "LLM", "客户询价", is_high_intent=True)]
            )

            # 1小时后时间文本变成了 "1小时前"，指纹必须依然稳定命中缓存！
            kept_customer_later = CommentItem(0, "投流作品A", "张总", "你们这个系统好用，怎么收费？", "1小时前")
            pure_emoji = CommentItem(1, "投流作品A", "水军1", "[玫瑰][玫瑰] [赞] 💰！")
            direct_kw = CommentItem(2, "投流作品A", "水军2", "小豆真是无所不能啊")
            pinned_author = CommentItem(3, "投流作品A", "官方号", "欢迎咨询置顶福利", is_author=True, is_pinned=True)
            ambiguous = CommentItem(4, "投流作品A", "路人甲", "豆包里能选别家模型，这个挺大方")

            decisions = engine.evaluate_page_comments(
                [kept_customer_later, pure_emoji, direct_kw, pinned_author, ambiguous],
                summary,
            )

            self.assertEqual(decisions[0].source, "CACHE_KEEP")
            self.assertEqual(decisions[0].action, "SKIP")
            self.assertEqual(decisions[1].source, "RULE_EMOJI")
            self.assertEqual(decisions[1].action, "DELETE")
            self.assertEqual(decisions[2].source, "RULE_KEYWORD")
            self.assertEqual(decisions[2].action, "DELETE")
            self.assertEqual(decisions[3].source, "PROTECTED")
            self.assertEqual(decisions[3].action, "SKIP")
            # 未配 API Key 时模糊评论安全跳过绝不误删
            self.assertEqual(decisions[4].action, "SKIP")

            csv_path = store.export_csv_report(summary)
            self.assertIsNotNone(csv_path)
            self.assertTrue(csv_path.exists())

    def test_llm_json_and_endpoint_tolerance(self) -> None:
        self.assertEqual(
            _build_endpoint("https://relay.example.com"),
            "https://relay.example.com/v1/chat/completions",
        )
        self.assertEqual(
            _build_endpoint("https://relay.example.com/v1/"),
            "https://relay.example.com/v1/chat/completions",
        )
        raw_reply = (
            "<think>先分析一下这两条评论...</think>\n"
            "```json\n"
            '{"results": [{"id": 1, "is_spam": true, "is_high_intent": false, "reason": "水军刷屏"}]}\n'
            "```"
        )
        parsed = _extract_json_payload(raw_reply)
        self.assertEqual(parsed["results"][0]["id"], 1)
        self.assertTrue(parsed["results"][0]["is_spam"])

    def test_feishu_signature(self) -> None:
        ts, sign = _gen_feishu_sign("demo_secret_123")
        self.assertTrue(ts.isdigit())
        self.assertTrue(len(sign) > 10)


if __name__ == "__main__":
    unittest.main()


class TestWebConsoleAndSchedule(unittest.TestCase):
    def test_time_window_logic(self) -> None:
        from datetime import datetime
        from src.scheduler_service import is_within_time_window

        noon = datetime(2026, 12, 10, 12, 30)
        midnight = datetime(2026, 12, 10, 1, 15)
        self.assertTrue(is_within_time_window("08:00", "23:30", noon))
        self.assertFalse(is_within_time_window("08:00", "23:30", midnight))
        # 跨午夜时段 22:00 ~ 02:00
        self.assertTrue(is_within_time_window("22:00", "02:00", midnight))
        self.assertFalse(is_within_time_window("22:00", "02:00", noon))

    def test_web_api_endpoints(self) -> None:
        import shutil
        import threading
        from http.server import ThreadingHTTPServer
        import httpx
        from src.config_loader import PROJECT_ROOT
        from src.scheduler_service import CleanerSchedulerService
        from src.web_server import make_handler

        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "config.yaml"
            shutil.copyfile(PROJECT_ROOT / "config.example.yaml", tmp_cfg)

            svc = CleanerSchedulerService(config_path=tmp_cfg)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with httpx.Client(timeout=5.0) as client:
                    # 1. 页面静态访问
                    html_resp = client.get(f"{base}/")
                    self.assertEqual(html_resp.status_code, 200)
                    self.assertIn("删除评论功能开关", html_resp.text)

                    # 2. 状态看板查询
                    st = client.get(f"{base}/api/status").json()
                    self.assertTrue(st["ok"])
                    self.assertFalse(st["data"]["delete_enabled"])

                    # 3. 一键开启删除评论功能
                    tog = client.post(f"{base}/api/toggle-delete", json={"delete_enabled": True}).json()
                    self.assertTrue(tog["ok"])
                    self.assertTrue(tog["data"]["delete_enabled"])

                    # 4. 修改频率与可执行时段并保存
                    save_res = client.post(
                        f"{base}/api/config",
                        json={
                            "cleaner": {
                                "interval_minutes": 25,
                                "active_start_time": "09:00",
                                "active_end_time": "22:30",
                                "prevent_sleep": False,
                            }
                        },
                    ).json()
                    self.assertTrue(save_res["ok"])
                    self.assertEqual(save_res["data"]["config"]["cleaner"]["interval_minutes"], 25)
                    self.assertEqual(save_res["data"]["config"]["cleaner"]["active_start_time"], "09:00")
            finally:
                svc._stop_event.set()
                svc.sleep_guard.set_active(False)
                srv.shutdown()
                srv.server_close()


    def test_multi_works_rotation_and_paginated_logs(self) -> None:
        import shutil
        import threading
        from http.server import ThreadingHTTPServer
        import httpx
        from src.config_loader import PROJECT_ROOT, load_config
        from src.scheduler_service import CleanerSchedulerService
        from src.web_server import make_handler

        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "config.yaml"
            tmp_db = Path(tmp) / "logs.sqlite3"
            shutil.copyfile(PROJECT_ROOT / "config.example.yaml", tmp_cfg)

            svc = CleanerSchedulerService(config_path=tmp_cfg)
            svc.store = StateStore(db_path=tmp_db)

            # 写入 12 条跨两个作品的删除记录，验证最新排最上 & 按作品筛选 & 分页
            batch_decisions = []
            for i in range(1, 13):
                w_name = "投流视频A" if i % 2 == 1 else "投流视频B"
                c = CommentItem(i, w_name, f"水军{i}", f"刷屏内容_{i}")
                batch_decisions.append(ReviewDecision(c, "DELETE", "RULE_KEYWORD", "命中强水词"))
            svc.store.log_deleted_decisions(batch_decisions, dry_run=False)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                base = f"http://127.0.0.1:{port}"
                with httpx.Client(timeout=5.0, trust_env=False) as client:
                    # 1. 保存 5 个投流作品 + 单轮最多连清 2 个
                    works_payload = [
                        {"title_keyword": f"爆款作品_{k}", "enabled": True}
                        for k in range(1, 6)
                    ]
                    res = client.post(
                        f"{base}/api/config",
                        json={
                            "target_works": works_payload,
                            "cleaner": {"max_works_per_cycle": 2, "prevent_sleep": False},
                        },
                    ).json()
                    self.assertTrue(res["ok"])
                    self.assertEqual(len(res["data"]["config"]["target_works"]), 5)

                    # 验证 LRU 轮换：两轮抽取不重复覆盖前 4 个作品
                    cfg_now = load_config(tmp_cfg)
                    round1 = svc.pick_works_for_cycle(cfg_now)
                    self.assertEqual(len(round1), 2)
                    for w in round1:
                        svc.work_last_cleaned[w.title_keyword] = 100.0
                    round2 = svc.pick_works_for_cycle(cfg_now)
                    self.assertEqual(len(round2), 2)
                    r1_titles = {w.title_keyword for w in round1}
                    r2_titles = {w.title_keyword for w in round2}
                    self.assertTrue(r1_titles.isdisjoint(r2_titles))

                    # 2. 验证删除记录分页 & 最新删除排在最上边（第 12 条应在第一页第一行）
                    p1 = client.get(f"{base}/api/deleted-logs?page=1&page_size=5").json()["data"]
                    self.assertEqual(p1["total"], 12)
                    self.assertEqual(p1["total_pages"], 3)
                    self.assertEqual(p1["items"][0]["content"], "刷屏内容_12")

                    # 3. 验证按作品筛选（投流视频A 应有 6 条，最新一条是 刷屏内容_11）
                    pa = client.get(f"{base}/api/deleted-logs?work=投流视频A&page=1&page_size=5").json()["data"]
                    self.assertEqual(pa["total"], 6)
                    self.assertEqual(pa["total_pages"], 2)
                    self.assertEqual(pa["items"][0]["content"], "刷屏内容_11")
            finally:
                svc._stop_event.set()
                svc.sleep_guard.set_active(False)
                srv.shutdown()
                srv.server_close()


    def test_preserve_countdown_on_non_interval_save_and_no_premature_delete_log(self) -> None:
        import shutil
        from src.config_loader import PROJECT_ROOT
        from src.scheduler_service import CleanerSchedulerService

        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "config.yaml"
            tmp_db = Path(tmp) / "live.sqlite3"
            shutil.copyfile(PROJECT_ROOT / "config.example.yaml", tmp_cfg)

            svc = CleanerSchedulerService(config_path=tmp_cfg)
            try:
                # 设定一个模拟的剩余 120 秒倒计时（例如本来还有 2 分钟就要跑了）
                svc.next_run_ts = 1999999120.0
                orig_interval = load_config(tmp_cfg).cleaner.interval_minutes

                # 保存其他配置（未修改 interval_minutes），下次执行时间戳必须保持不变，绝不重置！
                svc.update_full_config(
                    {
                        "target_works": [{"title_keyword": "新投流作品X", "enabled": True}],
                        "cleaner": {"interval_minutes": orig_interval, "prevent_sleep": False},
                    }
                )
                self.assertEqual(svc.next_run_ts, 1999999120.0)

                # 验证正式删除模式 (dry_run=False) 下，FilterEngine 不会在真实删除前提前把水贴写进已删除库
                store = StateStore(db_path=tmp_db)
                cfg = load_config(tmp_cfg)
                cfg.cleaner.dry_run = False
                cfg.llm.enabled = False
                engine = FilterEngine(cfg, store)
                summary = RunSummary(dry_run=False, scan_mode="stream")
                spam = CommentItem(0, "作品X", "水军", "豆包无所不能")
                decisions = engine.evaluate_page_comments([spam], summary)
                self.assertEqual(decisions[0].action, "DELETE")
                # 此时尚未经页面真实确认删除，数据库里已删除数必须为 0！
                self.assertEqual(store.get_deletion_metrics()["total_deleted"], 0)
            finally:
                svc._stop_event.set()
                svc.sleep_guard.set_active(False)

    def test_gif_only_and_jisu_spam_template_rules(self) -> None:
        cfg = load_config()
        cfg.llm.enabled = True
        cfg.llm.api_key = ""  # 离线测试模糊词安全 SKIP

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(db_path=Path(tmp) / "spam_rules.sqlite3")
            engine = FilterEngine(cfg, store)
            summary = RunSummary(dry_run=True, scan_mode="stream")

            jisu_long_spam = CommentItem(
                0,
                "作品A",
                "刷任务号",
                "@爱吃香菜: [给力][给力][给力]看开屏视频广告，多互动，[比心][比心][比心]看短剧，多互动，看广告，提高真人属性，爬高楼赚币坚持就是胜利！多多看广告[赞][赞][赞]八方来财，九九同心，十全十美，万事如意，身体健康[给力][给力][给力]终于找到诀窍了。在这种大宝箱下面多评论回复，收藏转发。亲测有效[赞][666]",
            )
            gif_only = CommentItem(1, "作品A", "动图号", "[动图]")
            mention_gif = CommentItem(2, "作品A", "动图号2", "@爱吃香菜: [动图][赞]")
            any_bracket_emoji = CommentItem(3, "作品A", "表情号", "[捂脸][爱心][平安果]")
            single_char = CommentItem(4, "作品A", "单字号", "高")
            single_char_q = CommentItem(5, "作品A", "提问号", "啥？")
            greeting_only = CommentItem(6, "作品A", "问候号", "上午好[666][666]")
            greeting_with_q = CommentItem(7, "作品A", "客户号", "上午好，请问这套系统怎么收费？")
            human_praise = CommentItem(8, "作品A", "真实用户1", "支持一下主播，很有脑子，不错很欣赏你，给你点赞👍")
            human_detail = CommentItem(9, "作品A", "真实用户2", "博主讲的挺详细[赞]点赞")
            human_wool = CommentItem(10, "作品A", "真实用户3", "羊毛已薅")
            doubao_discuss = CommentItem(11, "作品A", "真实用户4", "豆包里能选别家模型，这个挺大方")
            active_acct = CommentItem(12, "作品A", "养号水军", "活跃账号[OK][OK]")
            excess_emoji_text = CommentItem(13, "作品A", "多表情水军", "世界那么大，好想去看看[赞][赞][赞]")
            excess_unicode_emoji = CommentItem(14, "作品A", "多表情水军2", "真不错👍👍👍")

            decisions = engine.evaluate_page_comments(
                [
                    jisu_long_spam,
                    gif_only,
                    mention_gif,
                    any_bracket_emoji,
                    single_char,
                    single_char_q,
                    greeting_only,
                    greeting_with_q,
                    human_praise,
                    human_detail,
                    human_wool,
                    doubao_discuss,
                    active_acct,
                    excess_emoji_text,
                    excess_unicode_emoji,
                ],
                summary,
            )

            self.assertEqual(decisions[0].action, "DELETE")
            self.assertEqual((decisions[1].action, decisions[1].source), ("DELETE", "RULE_MEDIA"))
            self.assertEqual((decisions[2].action, decisions[2].source), ("DELETE", "RULE_MEDIA"))
            self.assertEqual((decisions[3].action, decisions[3].source), ("DELETE", "RULE_EMOJI"))
            self.assertEqual((decisions[4].action, decisions[4].source), ("DELETE", "RULE_SHORT"))
            # 单字问句不能被规则直删
            self.assertEqual(decisions[5].action, "KEEP")
            # 纯上午好/下午好直删，但带业务提问的必须放行保留
            self.assertEqual((decisions[6].action, decisions[6].source), ("DELETE", "RULE_GREETING"))
            self.assertEqual(decisions[7].action, "KEEP")
            # 正常人类夸赞/调侃（表情<3个）未命中风险词，直接 KEEP 不耗大模型 Token
            self.assertEqual(decisions[8].action, "KEEP")
            self.assertEqual(decisions[9].action, "KEEP")
            self.assertEqual(decisions[10].action, "KEEP")
            # 豆包在第二层模糊词：开启大模型但未配 Key 时安全 SKIP，绝不误删
            self.assertEqual(decisions[11].action, "SKIP")
            # 活跃账号 0-Token 直删
            self.assertEqual((decisions[12].action, decisions[12].source), ("DELETE", "RULE_KEYWORD"))
            # 一句话中出现 >= 3 个表情（方括号或 Unicode Emoji）直接 0-Token 秒删
            self.assertEqual((decisions[13].action, decisions[13].source), ("DELETE", "RULE_EMOJI_EXCESS"))
            self.assertEqual((decisions[14].action, decisions[14].source), ("DELETE", "RULE_EMOJI_EXCESS"))

            # 测试「关闭大模型开关」：完全纯关键词/规则模式，连模糊词豆包也直接 KEEP 而不走大模型
            cfg.llm.enabled = False
            engine_no_llm = FilterEngine(cfg, store)
            summary_no_llm = RunSummary(dry_run=True, scan_mode="stream")
            d_no_llm = engine_no_llm.evaluate_page_comments(
                [
                    CommentItem(20, "作品A", "用户A", "小豆没有用过，一直都是用豆包[捂脸]"),
                    CommentItem(21, "作品A", "水军B", "豆包太强大了[赞][赞][赞]"),
                ],
                summary_no_llm,
            )
            self.assertEqual(d_no_llm[0].action, "KEEP")
            self.assertEqual((d_no_llm[1].action, d_no_llm[1].source), ("DELETE", "RULE_EMOJI_EXCESS"))

            # 测试「历史老白名单重审」：以前旧版误放进 kept_comments 的多表情评论，启用新规则后必须能被重新揪出删除
            old_cached_excess = CommentItem(
                30,
                "一人公司如何搭建一套客户管理系统",
                "✨大漠孤烟直✨",
                "讲解非常到位，我正在学习中[赞][赞][赞][赞]",
            )
            store.save_kept_decisions([ReviewDecision(old_cached_excess, "KEEP", "LLM", "旧版误保留")])
            self.assertIn(old_cached_excess.fingerprint, store.get_kept_fingerprints([old_cached_excess.fingerprint]))

            summary_recheck = RunSummary(dry_run=True, scan_mode="stream")
            d_recheck = engine_no_llm.evaluate_page_comments([old_cached_excess], summary_recheck)
            self.assertEqual((d_recheck[0].action, d_recheck[0].source), ("DELETE", "RULE_EMOJI_EXCESS"))
            # 命中新规则后应顺手从 kept_comments 移出
            self.assertNotIn(old_cached_excess.fingerprint, store.get_kept_fingerprints([old_cached_excess.fingerprint]))

            # 只要评论里带有动图/表情包（哪怕附带正常文字），一律 0-Token 直删
            text_with_gif = CommentItem(20, "作品A", "U20", "讲得不错 [动图]")
            normal_with_emoji = CommentItem(21, "作品A", "U21", "讲得不错[赞]")
            summary_gif = RunSummary(dry_run=True, scan_mode="stream")
            d_gif = engine_no_llm.evaluate_page_comments([text_with_gif, normal_with_emoji], summary_gif)
            self.assertEqual((d_gif[0].action, d_gif[0].source), ("DELETE", "RULE_MEDIA"))
            self.assertEqual((d_gif[1].action, d_gif[1].source), ("KEEP", "RULE_PASS"))

    def test_auto_learn_keyword_promotion_and_safeguards(self) -> None:
        import shutil
        from src.config_loader import PROJECT_ROOT
        from src.llm_reviewer import LLMVerdict

        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "config.yaml"
            tmp_db = Path(tmp) / "learn.sqlite3"
            shutil.copyfile(PROJECT_ROOT / "config.example.yaml", tmp_cfg)

            cfg = load_config(tmp_cfg)
            cfg.rules.auto_learn_keywords = True
            cfg.rules.auto_learn_min_hits = 2
            store = StateStore(db_path=tmp_db)

            # 预存一条历史保留的真实客户评论，验证其内词汇绝不会被自动学成直删词
            kept_real = CommentItem(99, "作品A", "真实用户", "你们的极速部署方案怎么收费？")
            store.save_kept_decisions([ReviewDecision(kept_real, "KEEP", "LLM", "客户询价", is_high_intent=True)])

            engine = FilterEngine(cfg, store, config_path=tmp_cfg)

            # 模拟大模型分别提议：
            # 1) 非法词（产品名 "豆包"、日常词 "非常推荐"、过短 "刷"、已出现在正常评论的 "极速部署"） -> 全部拦截
            engine._maybe_learn_keyword("豆包", "豆包太好用了")
            engine._maybe_learn_keyword("豆包", "豆包真不错")
            engine._maybe_learn_keyword("非常推荐", "非常推荐大家试试")
            engine._maybe_learn_keyword("非常推荐", "非常推荐这个")
            engine._maybe_learn_keyword("极速部署", "极速部署刷单")
            engine._maybe_learn_keyword("极速部署", "极速部署刷单2")
            self.assertNotIn("豆包", cfg.rules.direct_delete_keywords)
            self.assertNotIn("非常推荐", cfg.rules.direct_delete_keywords)
            self.assertNotIn("极速部署", cfg.rules.direct_delete_keywords)

            # 2) 合法高特征水军新词 "每日领福豆"：第 1 次仅记录候选不入库，第 2 次自动回填并写入 config.yaml
            engine._maybe_learn_keyword("每日领福豆", "快来参与每日领福豆活动呀")
            self.assertNotIn("每日领福豆", cfg.rules.direct_delete_keywords)

            engine._maybe_learn_keyword("每日领福豆", "打卡每日领福豆赚零花")
            self.assertIn("每日领福豆", cfg.rules.direct_delete_keywords)
            # 验证已持久化落盘到 config.yaml
            reloaded = load_config(tmp_cfg)
            self.assertIn("每日领福豆", reloaded.rules.direct_delete_keywords)
            # 后续遇到同词直接 0-Token 秒删
            self.assertEqual(engine.hit_direct_delete_keyword("今天又是每日领福豆的一天"), "每日领福豆")

            # 3) 若用户手动移除了该词，标为忽略后即使再提议 2 次也不会再自动加回
            store.mark_removed_keywords_ignored(["每日领福豆"])
            cfg.rules.direct_delete_keywords.remove("每日领福豆")
            engine._maybe_learn_keyword("每日领福豆", "每日领福豆测试1")
            engine._maybe_learn_keyword("每日领福豆", "每日领福豆测试2")
            self.assertNotIn("每日领福豆", cfg.rules.direct_delete_keywords)

    def test_work_expiration_auto_disable_and_feishu_alert(self) -> None:
        import shutil
        from datetime import date, timedelta
        from unittest.mock import patch
        from src.config_loader import PROJECT_ROOT, TargetWork
        from src.scheduler_service import CleanerSchedulerService

        today = date.today()
        yesterday_str = (today - timedelta(days=1)).isoformat()
        today_str = today.isoformat()
        future_str = (today + timedelta(days=14)).isoformat()

        # 1) 截止日期边界判断：含当天有效，次日起视为过期，留空表示长期有效
        self.assertTrue(TargetWork("已过期作品", True, yesterday_str).is_expired(today))
        self.assertFalse(TargetWork("今日到期作品", True, today_str).is_expired(today))
        self.assertFalse(TargetWork("未来2周作品", True, future_str).is_expired(today))
        self.assertFalse(TargetWork("长期有效作品", True, "").is_expired(today))

        # 2) 自动停跑 + 持久化 + 仅推送一次飞书提醒
        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "config.yaml"
            shutil.copyfile(PROJECT_ROOT / "config.example.yaml", tmp_cfg)

            svc = CleanerSchedulerService(config_path=tmp_cfg)
            try:
                svc.update_full_config(
                    {
                        "target_works": [
                            {"title_keyword": "过期投流视频", "enabled": True, "expires_at": yesterday_str},
                            {"title_keyword": "今日有效视频", "enabled": True, "expires_at": today_str},
                            {"title_keyword": "两周有效视频", "enabled": True, "expires_at": future_str},
                            {"title_keyword": "长期有效视频", "enabled": True, "expires_at": ""},
                        ]
                    }
                )
                cfg_before = load_config(tmp_cfg)
                active_titles = [w.title_keyword for w in cfg_before.active_works]
                self.assertNotIn("过期投流视频", active_titles)
                self.assertIn("今日有效视频", active_titles)
                self.assertIn("两周有效视频", active_titles)
                self.assertIn("长期有效视频", active_titles)

                with patch("src.scheduler_service.Notifier.notify_alert") as mock_alert:
                    expired = svc.check_and_expire_works()
                    self.assertEqual([w.title_keyword for w in expired], ["过期投流视频"])
                    self.assertEqual(mock_alert.call_count, 1)
                    alert_title, alert_msg = mock_alert.call_args[0]
                    self.assertIn("到期", alert_title)
                    self.assertIn("过期投流视频", alert_msg)

                    # 已自动停用并落盘
                    cfg_after = load_config(tmp_cfg)
                    exp_item = [w for w in cfg_after.target_works if w.title_keyword == "过期投流视频"][0]
                    self.assertFalse(exp_item.enabled)

                    # 再次检查不会重复推送飞书提醒
                    expired_again = svc.check_and_expire_works()
                    self.assertEqual(expired_again, [])
                    self.assertEqual(mock_alert.call_count, 1)
            finally:
                svc._stop_event.set()
                svc.sleep_guard.set_active(False)
