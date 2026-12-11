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
        cfg.llm.enabled = False  # 离线单测不发真实网络请求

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
            direct_kw = CommentItem(2, "投流作品A", "水军2", "豆包真是太聪明啦")
            pinned_author = CommentItem(3, "投流作品A", "官方号", "欢迎咨询置顶福利", is_author=True, is_pinned=True)
            ambiguous = CommentItem(4, "投流作品A", "路人甲", "挺厉害的")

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
        cfg.llm.enabled = False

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
            blessing_template = CommentItem(3, "作品A", "水军号3", "八方来财，万事如意，身体健康！")
            normal_comment = CommentItem(4, "作品A", "真实客户", "这套客户管理系统亲测有效，请问有部署文档吗？")

            decisions = engine.evaluate_page_comments(
                [jisu_long_spam, gif_only, mention_gif, blessing_template, normal_comment],
                summary,
            )

            self.assertEqual(decisions[0].action, "DELETE")
            self.assertEqual(decisions[0].source, "RULE_KEYWORD")
            self.assertEqual(decisions[1].action, "DELETE")
            self.assertEqual(decisions[1].source, "RULE_MEDIA")
            self.assertEqual(decisions[2].action, "DELETE")
            self.assertEqual(decisions[2].source, "RULE_MEDIA")
            self.assertEqual(decisions[3].action, "DELETE")
            self.assertEqual(decisions[3].source, "RULE_KEYWORD")
            # 正常客户只带单个“亲测有效”且含真实咨询，绝不能被第一层规则误删
            self.assertNotEqual(decisions[4].action, "DELETE")
