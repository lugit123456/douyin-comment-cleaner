"""抖音创作者中心网页版（creator.douyin.com）「评论管理」自动化交互核心模块（基于真实 DOM 实测适配）.

真实页面结构关键特征：
1. 选择作品：点击右上角「选择作品」按钮 -> 右侧弹出抽屉 (.douyin-creator-interactive-sidesheet)
   -> 在 input[aria-label="搜索作品"] 搜索标题关键词 -> 点击 .creator-unified-work 作品卡片完成切换。
2. 评论列表：采用下拉无限滚动加载（每次约加载 10 条，到底显示“没有更多评论”），无传统翻页按钮。
3. 单条评论结构：
   - 昵称与标签：[class*="username-"]，内部 [class*="tag-"] 标明「作者」或「置顶」；
   - 时间：[class*="time-"]；
   - 正文与表情：[class*="comment-content-text-"]，抖音自带表情为 <img data-type="[666]" alt="[666]">；
   - 删除流程：点击该行 [class*="operations-"] 内的「删除」 -> 弹窗 (.douyin-creator-interactive-modal) 点击「确定」。
"""

from __future__ import annotations

import logging
import random
import time
from typing import Callable, List, Set

from playwright.sync_api import Page

from .browser_manager import BrowserManager, human_delay
from .config_loader import LOGS_DIR, AppConfig, TargetWork
from .filter_engine import FilterEngine
from .state_store import CommentItem, ReviewDecision, RunSummary

logger = logging.getLogger("douyin_cleaner")

# 基于实测 DOM 提取当前页面上尚未标记过 (data-agy-seen) 的新增评论，并为每行打上唯一锚点 data-agy-row-id
_EXTRACT_UNSEEN_COMMENTS_JS = """
(args) => {
    const { workTitle, startSeq } = args;
    let seq = startSeq;

    const extractRichText = (root) => {
        if (!root) return '';
        let out = '';
        const walk = (node) => {
            if (!node) return;
            if (node.nodeType === Node.TEXT_NODE) {
                out += node.nodeValue || '';
            } else if (node.nodeType === Node.ELEMENT_NODE) {
                const tag = node.tagName.toLowerCase();
                if (tag === 'img') {
                    const emo = (
                        node.getAttribute('data-type') ||
                        node.getAttribute('alt') ||
                        node.getAttribute('title') ||
                        ''
                    ).trim();
                    if (emo) {
                        out += emo.startsWith('[') ? emo : `[${emo}]`;
                    }
                    return;
                }
                for (const child of node.childNodes) walk(child);
            }
        };
        walk(root);
        return out.replace(/\\s+/g, ' ').trim();
    };

    const textNodes = Array.from(document.querySelectorAll('[class*="comment-content-text-"]'));
    const results = [];

    for (const textEl of textNodes) {
        // 向上定位只包裹这一条评论（含 username 与 operations）的行容器
        let row = textEl.parentElement;
        while (row && row !== document.body) {
            const hasOps = !!row.querySelector('[class*="operations-"]');
            const hasUser = !!row.querySelector('[class*="username-"]');
            const textCount = row.querySelectorAll('[class*="comment-content-text-"]').length;
            if (textCount > 1) {
                // 若遇到父评论包裹了子回复容器，退回窄容器
                row = textEl.parentElement;
                break;
            }
            if (hasOps && hasUser) {
                break;
            }
            row = row.parentElement;
        }
        if (!row || row === document.body) continue;
        if (row.getAttribute('data-agy-seen') === '1') continue;

        const rect = row.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0) continue;

        const userEl = row.querySelector('[class*="username-"]');
        const timeEl = row.querySelector('[class*="time-"]');
        const tagEls = userEl ? Array.from(userEl.querySelectorAll('[class*="tag-"]')) : [];
        const tags = tagEls.map(t => (t.innerText || '').trim()).filter(Boolean);

        let userName = '';
        if (userEl) {
            const clone = userEl.cloneNode(true);
            clone.querySelectorAll('[class*="tag-"]').forEach(n => n.remove());
            userName = (clone.innerText || '').trim();
        }

        const isAuthor = tags.some(t => t.includes('作者') || t.includes('创作者'));
        const isPinned = tags.some(t => t.includes('置顶'));
        const pubTime = timeEl ? (timeEl.innerText || '').trim() : '';
        const content = extractRichText(textEl);

        row.setAttribute('data-agy-seen', '1');
        if (!content) continue;

        const rowId = seq++;
        row.setAttribute('data-agy-row-id', String(rowId));

        results.push({
            index_on_page: rowId,
            work_title: workTitle,
            user_name: userName || '抖音用户',
            content: content,
            publish_time: pubTime,
            is_author: isAuthor,
            is_pinned: isPinned
        });
    }

    return { items: results, nextSeq: seq };
}
"""


class DouyinCommentCleaner:
    """负责在已登录的创作者中心评论管理页切换目标作品、拟人滚动扫描并删除水贴."""

    def __init__(
        self,
        cfg: AppConfig,
        browser_mgr: BrowserManager,
        filter_engine: FilterEngine,
    ) -> None:
        self.cfg = cfg
        self.browser_mgr = browser_mgr
        self.filter_engine = filter_engine

    def _delay(self) -> None:
        human_delay(self.cfg.cleaner.action_delay_min, self.cfg.cleaner.action_delay_max)

    def _reached_delete_cap(self, summary: RunSummary) -> bool:
        cap = self.cfg.cleaner.max_deletes_per_cycle
        if summary.dry_run or cap <= 0:
            return False
        return summary.actual_deleted_count >= cap

    def _simulate_human_reading(self, page: Page) -> None:
        """模拟真人在阅读评论时的鼠标微移与短暂停顿."""
        try:
            tx = random.randint(460, 920)
            ty = random.randint(280, 660)
            page.mouse.move(tx, ty, steps=random.randint(8, 15))
            human_delay(0.5, 1.2)
        except Exception:
            human_delay(0.5, 1.0)

    def select_target_work(self, page: Page, work: TargetWork) -> bool:
        """打开右侧「选择作品」抽屉，在搜索框检索标题关键词并点击对应作品卡片."""
        kw = work.title_keyword.strip()
        logger.info("正在切换至目标作品: 《%s》", kw)

        # 滚回页面顶部确保「选择作品」按钮可见
        try:
            page.evaluate("window.scrollTo({ top: 0, behavior: 'smooth' })")
            human_delay(0.6, 1.1)
        except Exception:
            pass

        # 点击右上角黑色「选择作品」按钮
        choose_btn = page.locator("button:has-text('选择作品')").first
        if choose_btn.count() == 0 or not choose_btn.is_visible():
            choose_btn = page.get_by_text("选择作品", exact=True).first

        if choose_btn.count() == 0 or not choose_btn.is_visible():
            snap = LOGS_DIR / "select_work_btn_missing.png"
            page.screenshot(path=str(snap))
            logger.error("未找到「选择作品」按钮（截图已存至 %s）", snap.name)
            return False

        choose_btn.click()
        human_delay(1.5, 2.5)

        # 在右侧滑出的抽屉 (.douyin-creator-interactive-sidesheet) 搜索框中输入标题关键词
        search_inp = page.locator(
            "input[aria-label='搜索作品'], "
            ".douyin-creator-interactive-sidesheet input[placeholder*='搜索']"
        ).first
        if search_inp.count() > 0 and search_inp.is_visible():
            search_inp.click()
            search_inp.fill("")
            human_delay(0.2, 0.4)
            search_inp.fill(kw)
            search_inp.press("Enter")
            human_delay(1.6, 2.5)

        # 匹配 .creator-unified-work 作品卡片；若未搜到，支持在抽屉列表内向下滚动查找
        matched_card = None
        cards = page.locator(".creator-unified-work").filter(has_text=kw)
        if cards.count() > 0 and cards.first.is_visible():
            matched_card = cards.first
        else:
            # 抽屉内滚动最多 5 次查找较早发布的作品
            sheet_scroll = page.locator(
                ".douyin-creator-interactive-sidesheet [aria-label='作品列表'] > div, "
                ".douyin-creator-interactive-sidesheet [class*='scroll-']"
            ).first
            for _ in range(5):
                if sheet_scroll.count() > 0:
                    sheet_scroll.evaluate("el => { el.scrollTop += 600; }")
                human_delay(0.8, 1.3)
                cards = page.locator(".creator-unified-work").filter(has_text=kw)
                if cards.count() > 0 and cards.first.is_visible():
                    matched_card = cards.first
                    break

        if matched_card is None:
            snap = LOGS_DIR / f"work_not_found_{kw[:10]}.png"
            try:
                page.screenshot(path=str(snap))
            except Exception:
                pass
            # 关闭抽屉避免遮挡后续操作
            close_btn = page.locator("button[aria-label='关闭作品列表']").first
            if close_btn.count() > 0 and close_btn.is_visible():
                close_btn.click()
            logger.error("在作品列表中未找到包含「%s」的作品（截图已存至 %s）", kw, snap.name)
            return False

        matched_card.scroll_into_view_if_needed()
        human_delay(0.3, 0.7)
        matched_card.click()
        human_delay(2.2, 3.4)
        logger.info("✅ 已成功进入作品《%s》的评论详情列表", kw)
        return True

    def _expand_visible_replies(self, page: Page) -> None:
        """顺手展开当前屏幕可见的『展开X条回复』，防止水军藏在楼中楼回复里."""
        try:
            expand_els = page.locator("span, div, button").filter(has_text="条回复")
            clicked = 0
            for i in range(min(expand_els.count(), 6)):
                el = expand_els.nth(i)
                txt = (el.inner_text() or "").strip()
                if txt.startswith("展开") and "条回复" in txt and el.is_visible():
                    el.click()
                    clicked += 1
                    human_delay(0.6, 1.1)
                    if clicked >= 3:
                        break
        except Exception:
            pass

    def _ensure_newest_sort(self, page: Page) -> None:
        """确保评论排序处于「最新发布」（最新评论在最上方，保障增量水位线准确）."""
        try:
            select_box = page.locator(".douyin-creator-interactive-select").filter(has_text="发布")
            if select_box.count() > 0 and "最新发布" in (select_box.first.inner_text() or ""):
                return
            # 若当前处于“最热”等其他排序，切回“最新发布”
            any_sort = page.locator(".douyin-creator-interactive-select").last
            if any_sort.count() > 0 and any_sort.is_visible():
                txt = (any_sort.inner_text() or "").strip()
                if txt and "最新发布" not in txt and ("热" in txt or "排序" in txt or "时间" in txt):
                    any_sort.click()
                    human_delay(0.5, 0.9)
                    newest_opt = page.get_by_text("最新发布", exact=True).last
                    if newest_opt.count() > 0 and newest_opt.is_visible():
                        newest_opt.click()
                        human_delay(1.5, 2.2)
        except Exception:
            pass

    def _detect_delete_error_toast(self, page: Page) -> str:
        """检测页面是否弹出了『服务器打瞌睡了 / 删除失败 / 操作频繁』等错误提示."""
        error_keywords = ["服务器打瞌睡了", "删除失败", "操作频繁", "操作太频繁", "请稍后再试", "网络异常"]
        try:
            hit = page.evaluate(
                """(kws) => {
                    const nodes = Array.from(document.querySelectorAll(
                        '[class*="toast"], [class*="Toast"], [class*="notice"], [class*="Notice"], [class*="notification"], [role="alert"]'
                    ));
                    for (const n of nodes) {
                        const r = n.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        const t = (n.innerText || '').trim();
                        for (const kw of kws) {
                            if (t.includes(kw)) return t.split('\\n')[0].slice(0, 60);
                        }
                    }
                    // 兜底扫全页短弹窗文本
                    const bodyText = document.body ? (document.body.innerText || '') : '';
                    for (const kw of kws) {
                        if (bodyText.includes(kw)) return kw;
                    }
                    return '';
                }""",
                error_keywords,
            )
            return str(hit or "").strip()
        except Exception:
            return ""

    def _has_batch_manage_button(self, page: Page) -> bool:
        """检测当前账号/页面是否具备图 2 右侧的『批量管理』按钮."""
        try:
            loc = page.get_by_text("批量管理", exact=True)
            for i in range(loc.count()):
                if loc.nth(i).is_visible():
                    return True
        except Exception:
            pass
        return False

    def batch_delete_via_toolbar(
        self,
        page: Page,
        to_delete: List[ReviewDecision],
    ) -> tuple[List[ReviewDecision], str]:
        """针对支持『批量管理』的账号（图 2）：一键开启多选 -> 批量勾选水贴（单批最多 20 条）-> 批量删除."""
        confirmed_deleted: List[ReviewDecision] = []
        if not to_delete:
            return confirmed_deleted, ""

        for start in range(0, len(to_delete), 20):
            chunk = to_delete[start : start + 20]
            # 1. 若尚未处于多选态，点击「批量管理」展开每行左侧的 .douyin-creator-interactive-checkbox
            first_row_id = chunk[0].comment.index_on_page
            first_cb = page.locator(
                f"[data-agy-row-id='{first_row_id}'] .douyin-creator-interactive-checkbox, "
                f"[data-agy-row-id='{first_row_id}'] [class*='checkbox']"
            ).first
            cb_visible = False
            try:
                cb_visible = first_cb.count() > 0 and first_cb.is_visible()
            except Exception:
                cb_visible = False

            if not cb_visible:
                bm_btn = page.get_by_text("批量管理", exact=True)
                clicked_bm = False
                for i in range(bm_btn.count()):
                    if bm_btn.nth(i).is_visible():
                        bm_btn.nth(i).click()
                        clicked_bm = True
                        human_delay(0.8, 1.4)
                        break
                if not clicked_bm:
                    return confirmed_deleted, "未找到可见的批量管理入口"

            # 2. 依次勾选本批所有待删水贴的复选框
            checked_decisions: List[ReviewDecision] = []
            for idx_pos, d in enumerate(chunk, start=1):
                rid = d.comment.index_on_page
                row_loc = page.locator(f"[data-agy-row-id='{rid}']").first
                if row_loc.count() == 0:
                    continue
                box = row_loc.locator(
                    ".douyin-creator-interactive-checkbox, .semi-checkbox, [role='checkbox'], input[type='checkbox']"
                ).first
                if box.count() > 0:
                    try:
                        box.scroll_into_view_if_needed()
                        is_checked = box.evaluate(
                            """el => el.className.includes('checked') && !el.className.includes('unChecked')
                                     || el.getAttribute('aria-checked') === 'true'"""
                        )
                        if not is_checked:
                            box.click(force=True)
                            if idx_pos % 5 == 0:
                                human_delay(0.55, 1.1)
                            else:
                                human_delay(0.18, 0.38)
                        checked_decisions.append(d)
                    except Exception:
                        continue

            if not checked_decisions:
                continue

            # 3. 点击批量操作栏的「批量删除 / 删除所选 / 删除」按钮
            human_delay(0.5, 1.0)
            clicked_del_bar = False
            for btn_label in ("批量删除", "删除所选", "删除已选"):
                b_loc = page.get_by_text(btn_label, exact=False)
                for i in range(b_loc.count()):
                    if b_loc.nth(i).is_visible():
                        b_loc.nth(i).click()
                        clicked_del_bar = True
                        break
                if clicked_del_bar:
                    break

            if not clicked_del_bar:
                # 兼容按钮仅写着“删除”或“删除 (N)”的顶部/底部批量栏 button
                btns = page.locator("button").filter(has_text="删除")
                for i in range(btns.count()):
                    b = btns.nth(i)
                    if b.is_visible() and "作品" not in (b.inner_text() or ""):
                        b.click()
                        clicked_del_bar = True
                        break

            if not clicked_del_bar:
                return confirmed_deleted, "进入批量管理后未匹配到批量删除按钮，已降级单条模式"

            human_delay(0.7, 1.2)
            confirm_btn = page.locator(
                ".douyin-creator-interactive-modal button:has-text('确定'), "
                "[role='dialog'] button:has-text('确定')"
            ).last
            if confirm_btn.count() > 0 and confirm_btn.is_visible():
                confirm_btn.click()

            human_delay(1.8, 2.8)
            err_toast = self._detect_delete_error_toast(page)
            if err_toast:
                return confirmed_deleted, err_toast

            confirmed_deleted.extend(checked_decisions)

        # 退出批量管理态以便继续正常滚动加载
        for exit_txt in ("退出批量", "取消批量", "完成", "退出管理"):
            ex_loc = page.get_by_text(exit_txt, exact=False)
            for i in range(ex_loc.count()):
                if ex_loc.nth(i).is_visible():
                    ex_loc.nth(i).click()
                    human_delay(0.4, 0.8)
                    break

        return confirmed_deleted, ""

    def delete_single_comment(self, page: Page, decision: ReviewDecision) -> tuple[bool, str]:
        """单条拟人删除并严格校验是否真实从 DOM 移除（若提示『服务器打瞌睡了』则判定为失败不虚记）."""
        row_id = decision.comment.index_on_page
        row_loc = page.locator(f"[data-agy-row-id='{row_id}']").first
        if row_loc.count() == 0:
            return False, "未定位到评论节点"

        try:
            row_loc.scroll_into_view_if_needed()
            human_delay(0.35, 0.75)
            row_loc.hover()
            human_delay(0.25, 0.55)

            del_btn = row_loc.locator("[class*='operations-'] [class*='item-']").filter(has_text="删除").first
            if del_btn.count() == 0 or not del_btn.is_visible():
                return False, "删除按钮不可见"

            del_btn.click()
            human_delay(0.65, 1.2)

            confirm_btn = page.locator(
                ".douyin-creator-interactive-modal button:has-text('确定'), "
                "[role='dialog'] button:has-text('确定')"
            ).last
            if confirm_btn.count() == 0 or not confirm_btn.is_visible():
                return False, "未弹出删除确认框"

            confirm_btn.click()

            # 等待最多 2.6 秒，同时检测错误 Toast 与评论行是否真正从 DOM 消失
            deadline = time.time() + 2.6
            while time.time() < deadline:
                time.sleep(0.35)
                err_toast = self._detect_delete_error_toast(page)
                if err_toast:
                    return False, err_toast
                if page.locator(f"[data-agy-row-id='{row_id}']").count() == 0:
                    human_delay(0.8, 1.6)
                    return True, ""

            err_toast = self._detect_delete_error_toast(page)
            if err_toast:
                return False, err_toast
            if page.locator(f"[data-agy-row-id='{row_id}']").count() > 0:
                return False, "抖音接口未删除该评论（可能触发接口限流或服务器打瞌睡）"
            return True, ""
        except Exception as exc:
            return False, str(exc)

    def _clean_current_work_stream(self, page: Page, work_title: str, max_batches: int, summary: RunSummary) -> None:
        """在当前作品评论流中拟人滚动加载、分批送审并逐条拟人删除水贴."""
        # 切换作品后先清除可能残留的标记
        try:
            page.evaluate(
                """() => {
                    document.querySelectorAll('[data-agy-seen]').forEach(el => {
                        el.removeAttribute('data-agy-seen');
                        el.removeAttribute('data-agy-row-id');
                    });
                }"""
            )
        except Exception:
            pass

        seq = 0
        empty_scrolls = 0
        deleted_in_work = 0
        total_seen_rows = 0
        consecutive_cached_old = 0
        consecutive_del_failures = 0

        self._ensure_newest_sort(page)
        has_batch_ui = self._has_batch_manage_button(page)
        if has_batch_ui:
            logger.info("✨ 检测到当前账号支持『批量管理』模式，将优先采用批量勾选快速删除！")

        for batch_no in range(1, max_batches + 1):
            if self._reached_delete_cap(summary):
                logger.info(
                    "🛡️ 本轮累计删除已达安全上限 (%d 条)，主动停手保护账号，剩余水贴下轮继续。",
                    self.cfg.cleaner.max_deletes_per_cycle,
                )
                break

            if self.browser_mgr.detect_security_challenge(page):
                self.browser_mgr.ensure_ready_on_comment_page(page)

            self._simulate_human_reading(page)
            self._expand_visible_replies(page)

            extracted = page.evaluate(
                _EXTRACT_UNSEEN_COMMENTS_JS,
                {"workTitle": work_title, "startSeq": seq},
            ) or {"items": [], "nextSeq": seq}
            seq = int(extracted.get("nextSeq", seq))
            raw_list = extracted.get("items") or []

            new_comments: List[CommentItem] = [
                CommentItem(
                    index_on_page=int(item["index_on_page"]),
                    work_title=str(item["work_title"]),
                    user_name=str(item["user_name"]),
                    content=str(item["content"]),
                    publish_time=str(item.get("publish_time", "")),
                    is_author=bool(item.get("is_author", False)),
                    is_pinned=bool(item.get("is_pinned", False)),
                )
                for item in raw_list
            ]

            if not new_comments:
                if empty_scrolls >= 2:
                    logger.info("《%s》已滚动到底部无更多新评论（共扫描 %d 条评论）。", work_title, total_seen_rows)
                    break
                empty_scrolls += 1
                page.evaluate("window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' })")
                page.mouse.wheel(0, random.randint(900, 1400))
                human_delay(1.8, 2.8)
                continue

            empty_scrolls = 0
            total_seen_rows += len(new_comments)
            logger.info("《%s》第 %d 批：新加载 %d 条评论（累计 %d 条），开始双层漏斗判定...", work_title, batch_no, len(new_comments), total_seen_rows)
            decisions = self.filter_engine.evaluate_page_comments(new_comments, summary)

            # 计算增量水位线：非置顶评论连续命中历史已审缓存 (CACHE_KEEP) 达到阈值即说明下方全为老评论
            hit_watermark = False
            watermark_n = self.cfg.cleaner.incremental_stop_threshold
            for d in decisions:
                if d.comment.is_pinned:
                    continue
                if d.source == "CACHE_KEEP":
                    consecutive_cached_old += 1
                    if self.cfg.cleaner.incremental_stop_enabled and consecutive_cached_old >= watermark_n:
                        hit_watermark = True
                else:
                    consecutive_cached_old = 0

            to_delete = [d for d in decisions if d.action == "DELETE"]

            if to_delete and not summary.dry_run:
                cap = self.cfg.cleaner.max_deletes_per_cycle
                if cap > 0:
                    to_delete = to_delete[: max(0, cap - summary.actual_deleted_count)]

                actually_deleted_now: List[ReviewDecision] = []
                use_single_fallback = not has_batch_ui

                # 优先使用图 2 的「批量管理」一次性批量勾选删除
                if has_batch_ui and to_delete:
                    batch_done, batch_err = self.batch_delete_via_toolbar(page, to_delete)
                    if batch_done:
                        actually_deleted_now.extend(batch_done)
                        summary.actual_deleted_count += len(batch_done)
                        deleted_in_work += len(batch_done)
                        logger.info("🗑️ [批量管理] 已一次性成功批量删除水贴 %d 条！", len(batch_done))
                    if batch_err:
                        if "服务器打瞌睡了" in batch_err or "频繁" in batch_err:
                            logger.error("⚠️ 抖音批量删除接口返回「%s」，为保护账号已暂停本作品继续删除。", batch_err)
                            self.filter_engine.store.log_deleted_decisions(actually_deleted_now, dry_run=False)
                            break
                        logger.warning("批量模式提示「%s」，自动切换为单条拟人删除兜底...", batch_err)
                        has_batch_ui = False
                        use_single_fallback = True

                # 单条拟人删除模式（带真实 DOM 移除校验与“服务器打瞌睡”连续失败熔断）
                if use_single_fallback:
                    circuit_broken = False
                    for d in to_delete:
                        if self._reached_delete_cap(summary):
                            break
                        ok, err_reason = self.delete_single_comment(page, d)
                        if ok:
                            consecutive_del_failures = 0
                            actually_deleted_now.append(d)
                            summary.actual_deleted_count += 1
                            deleted_in_work += 1
                            logger.info(
                                "🗑️ 已确认删除水贴 [%d]: @%s「%s」(%s)",
                                summary.actual_deleted_count,
                                d.comment.user_name,
                                d.comment.content[:28],
                                d.reason,
                            )
                            if deleted_in_work % random.randint(4, 6) == 0:
                                human_delay(2.5, 4.5)
                        else:
                            consecutive_del_failures += 1
                            logger.warning(
                                "❌ 删除未成功（未计入已删除）@%s「%s」-> 原因: %s",
                                d.comment.user_name,
                                d.comment.content[:20],
                                err_reason,
                            )
                            if consecutive_del_failures >= 2:
                                logger.error(
                                    "🛑 连续 %d 次删除失败（%s），触发防风控熔断，停止本作品后续删除点击！",
                                    consecutive_del_failures,
                                    err_reason,
                                )
                                circuit_broken = True
                                break

                    if actually_deleted_now:
                        self.filter_engine.store.log_deleted_decisions(actually_deleted_now, dry_run=False)
                    if circuit_broken:
                        break
                elif actually_deleted_now:
                    self.filter_engine.store.log_deleted_decisions(actually_deleted_now, dry_run=False)

            if hit_watermark:
                logger.info(
                    "⚡ 增量极速扫描命中：《%s》已连续遇到 %d 条上次审过的历史老评论，新增评论已全部处理完毕，提前结束！",
                    work_title,
                    watermark_n,
                )
                break

            # 拟人平滑滚至底部触发懒加载下一批评论
            page.evaluate("window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' })")
            human_delay(0.4, 0.8)
            page.mouse.wheel(0, random.randint(800, 1200))
            human_delay(1.8, 2.8)

    def run_once(
        self,
        selected_works: List[TargetWork] | None = None,
        on_work_done: Callable[[TargetWork], None] | None = None,
    ) -> RunSummary:
        """执行一轮多作品分批拟人巡检清理."""
        summary = RunSummary(
            dry_run=self.cfg.cleaner.dry_run,
            scan_mode=self.cfg.cleaner.scan_mode,
        )
        works_to_run = selected_works if selected_works is not None else self.cfg.active_works
        if not works_to_run:
            logger.warning("未启用任何目标作品（target_works），请先在网页配置作品标题关键词。")
            return summary

        with self.browser_mgr.open_session() as (_ctx, page):
            self.browser_mgr.ensure_ready_on_comment_page(page)

            for idx, work in enumerate(works_to_run):
                if self._reached_delete_cap(summary):
                    break

                if idx > 0:
                    rest_sec = random.uniform(
                        self.cfg.cleaner.work_rest_min_sec,
                        max(self.cfg.cleaner.work_rest_min_sec + 1.0, self.cfg.cleaner.work_rest_max_sec),
                    )
                    logger.info(
                        "☕ 拟人防风控：已完成上一个作品，随机休息 %.0f 秒后再切换《%s》...",
                        rest_sec,
                        work.title_keyword,
                    )
                    time.sleep(rest_sec)

                if not self.select_target_work(page, work):
                    continue

                self._clean_current_work_stream(
                    page=page,
                    work_title=work.title_keyword,
                    max_batches=self.cfg.cleaner.max_pages_per_work,
                    summary=summary,
                )

                if on_work_done is not None:
                    on_work_done(work)

        return summary
