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
# 兼容纯文字、文字+表情、以及「只有动图/表情包/图片（无文字节点）」的评论行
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
                    } else {
                        const r = node.getBoundingClientRect();
                        if (r.width >= 20 || r.height >= 20) {
                            out += '[动图]';
                        }
                    }
                    return;
                }
                for (const child of node.childNodes) walk(child);
            }
        };
        walk(root);
        return out.replace(/\\s+/g, ' ').trim();
    };

    const hasCommentMedia = (row, userEl, opsEl, textEl) => {
        const mediaNodes = Array.from(row.querySelectorAll('img, video, canvas'));
        for (const m of mediaNodes) {
            if (userEl && userEl.contains(m)) continue;
            if (opsEl && opsEl.contains(m)) continue;
            // 排除用户头像与认证角标
            if (m.closest('[class*="avatar"], [class*="Avatar"], [class*="badge"], [class*="icon-"]')) {
                continue;
            }
            const rect = m.getBoundingClientRect();
            if (rect.width === 0 && rect.height === 0) continue;
            const alt = String(m.getAttribute('alt') || '').trim();
            const dataType = String(m.getAttribute('data-type') || '').trim();
            // 排除正文内联的小型抖音方括号表情（如 <img data-type="[赞]" alt="[赞]">，通常 <= 28px）
            if (
                textEl &&
                textEl.contains(m) &&
                (dataType.startsWith('[') || alt.startsWith('[')) &&
                rect.width <= 32 &&
                rect.height <= 32
            ) {
                continue;
            }
            const cls = String(m.className || '').toLowerCase();
            const src = String(m.getAttribute('src') || m.getAttribute('data-src') || '').toLowerCase();
            if (
                m.tagName.toLowerCase() === 'video' ||
                m.tagName.toLowerCase() === 'canvas' ||
                cls.includes('sticker') ||
                cls.includes('gif') ||
                cls.includes('image') ||
                cls.includes('img') ||
                src.includes('.gif') ||
                src.includes('sticker') ||
                src.includes('heic') ||
                alt.includes('动图') ||
                alt.includes('表情') ||
                alt.includes('图片') ||
                (rect.width >= 36 && rect.height >= 36)
            ) {
                return true;
            }
        }
        return false;
    };

    // 同时从操作栏 [class*="operations-"] 和正文节点收集候选单条评论容器，防止纯动图评论因无正文节点而被漏掉
    const anchors = Array.from(document.querySelectorAll('[class*="operations-"], [class*="comment-content-text-"]'));
    const candidateRows = new Set();
    for (const anchor of anchors) {
        let cur = anchor.parentElement;
        let bestRow = null;
        while (cur && cur !== document.body) {
            const opsCount = cur.querySelectorAll('[class*="operations-"]').length;
            if (opsCount > 1) {
                break;
            }
            const hasOps = opsCount === 1;
            const hasUser = !!cur.querySelector('[class*="username-"]');
            const hasCheckbox = !!cur.querySelector('.douyin-creator-interactive-checkbox, input[type="checkbox"]');
            if (hasOps && hasUser) {
                bestRow = cur;
                if (hasCheckbox) {
                    // 已找到包含左侧复选框的最外层单条容器 (container-sXKyMs)
                    break;
                }
            }
            cur = cur.parentElement;
        }
        if (bestRow && bestRow !== document.body) {
            candidateRows.add(bestRow);
        }
    }

    const results = [];
    for (const row of candidateRows) {
        if (row.getAttribute('data-agy-seen') === '1') continue;

        const rect = row.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0) continue;

        const userEl = row.querySelector('[class*="username-"]');
        const opsEl = row.querySelector('[class*="operations-"]');
        const timeEl = row.querySelector('[class*="time-"]');
        const textEl = row.querySelector('[class*="comment-content-text-"]');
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
        let content = extractRichText(textEl);
        const hasMedia = hasCommentMedia(row, userEl, opsEl, textEl);
        if (hasMedia) {
            if (!content) {
                content = '[动图]';
            } else if (!content.includes('[动图]')) {
                content = `${content} [动图]`;
            }
        }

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

    def _is_bottom_marker_in_view(self, page: Page) -> bool:
        """检测评论列表底部的『没有更多评论 / 暂无评论』提示是否已真正滚入当前视口（避免列表未加载完时误判）."""
        try:
            return bool(
                page.evaluate(
                    """() => {
                        const markers = ['没有更多评论', '暂无评论', '暂无更多评论'];
                        const vh = window.innerHeight || document.documentElement.clientHeight || 900;
                        const nodes = Array.from(document.querySelectorAll('div, span, p'));
                        for (const el of nodes) {
                            if (el.children.length > 0) continue;
                            const t = (el.innerText || '').trim();
                            if (!markers.includes(t)) continue;
                            const r = el.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0 && r.top >= 0 && r.top <= vh + 40) {
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
            )
        except Exception:
            return False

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

    def _is_in_batch_mode(self, page: Page) -> bool:
        """检测页面当前是否已处于『批量管理』展开态（顶栏出现『退出批量管理』按钮）."""
        try:
            loc = page.locator("button.douyin-creator-interactive-button:has-text('退出批量管理')")
            if loc.count() > 0 and loc.first.is_visible():
                return True
            txt_loc = page.get_by_text("退出批量管理", exact=False)
            return txt_loc.count() > 0 and txt_loc.first.is_visible()
        except Exception:
            return False

    def _has_batch_manage_button(self, page: Page) -> bool:
        """检测当前账号/页面是否具备『批量管理』能力."""
        if self._is_in_batch_mode(page):
            return True
        try:
            loc = page.locator("button.douyin-creator-interactive-button:has-text('批量管理')")
            if loc.count() > 0 and loc.first.is_visible():
                return True
            loc2 = page.get_by_text("批量管理", exact=True)
            for i in range(loc2.count()):
                if loc2.nth(i).is_visible():
                    return True
        except Exception:
            pass
        return False

    def _enter_batch_mode(self, page: Page) -> bool:
        """先点击右上角『批量管理』进入多选状态."""
        if self._is_in_batch_mode(page):
            return True
        try:
            page.evaluate("window.scrollTo({ top: 0, behavior: 'smooth' })")
            human_delay(0.4, 0.8)
            btn = page.locator("button.douyin-creator-interactive-button:has-text('批量管理')").first
            if btn.count() == 0 or not btn.is_visible():
                btn = page.get_by_text("批量管理", exact=True).first
            if btn.count() > 0 and btn.is_visible():
                btn.click()
                human_delay(0.8, 1.3)
                return self._is_in_batch_mode(page)
        except Exception as exc:
            logger.debug("点击批量管理按钮异常: %s", exc)
        return False

    def _exit_batch_mode(self, page: Page) -> None:
        """完成当前作品清理后点击『退出批量管理』."""
        if not self._is_in_batch_mode(page):
            return
        try:
            page.evaluate("window.scrollTo({ top: 0, behavior: 'smooth' })")
            human_delay(0.4, 0.7)
            btn = page.locator("button.douyin-creator-interactive-button:has-text('退出批量管理')").first
            if btn.count() > 0 and btn.is_visible():
                btn.click()
                human_delay(0.5, 0.9)
        except Exception:
            pass

    def _clear_checked_boxes(self, page: Page) -> None:
        """确保新一轮勾选前没有残留的已选复选框（防止超过单次 20 条上限）."""
        try:
            checked = page.locator(".douyin-creator-interactive-checkbox-checked")
            cnt = checked.count()
            for _ in range(min(cnt, 25)):
                first_chk = page.locator(".douyin-creator-interactive-checkbox-checked").first
                if first_chk.count() > 0 and first_chk.is_visible():
                    first_chk.scroll_into_view_if_needed()
                    first_chk.click()
                    time.sleep(0.15)
        except Exception:
            pass

    def execute_batch_20_delete(
        self,
        page: Page,
        chunk: List[ReviewDecision],
    ) -> tuple[List[ReviewDecision], str]:
        """执行单批（最多 20 条）多选批量删除：
        确保处于批量管理态 -> 依次勾选目标水贴左侧复选框 -> 滚回顶栏点击『删除』 -> 弹窗点击『删除』确认 -> 校验真实移除。
        """
        if not chunk:
            return [], ""

        batch_items = chunk[:20]
        if not self._enter_batch_mode(page):
            return [], "未能进入批量管理模式"

        self._clear_checked_boxes(page)

        checked_decisions: List[ReviewDecision] = []
        row_missing = 0
        cb_missing = 0
        click_failed = 0
        for pos, d in enumerate(batch_items, start=1):
            rid = d.comment.index_on_page
            row_loc = page.locator(f"[data-agy-row-id='{rid}']").first
            if row_loc.count() == 0:
                row_missing += 1
                continue
            cb = row_loc.locator(".douyin-creator-interactive-checkbox").first
            if cb.count() == 0:
                cb_missing += 1
                continue
            try:
                # 滚到屏幕正中央再点击，避免被抖音顶部悬浮工具栏遮挡导致点击未生效
                cb.evaluate("el => el.scrollIntoView({ block: 'center', behavior: 'instant' })")
                human_delay(0.15, 0.28)
                already = cb.evaluate("el => el.className.includes('douyin-creator-interactive-checkbox-checked')")
                if not already:
                    cb.click()
                    human_delay(0.18, 0.36)
                    already = cb.evaluate("el => el.className.includes('douyin-creator-interactive-checkbox-checked')")
                    if not already:
                        # 兜底点击内部 input
                        inp = cb.locator("input[type='checkbox']").first
                        if inp.count() > 0:
                            inp.click(force=True)
                            human_delay(0.15, 0.3)
                            already = cb.evaluate("el => el.className.includes('douyin-creator-interactive-checkbox-checked')")
                if already:
                    checked_decisions.append(d)
                    if pos % 6 == 0:
                        human_delay(0.45, 0.9)
                else:
                    click_failed += 1
            except Exception as exc:
                click_failed += 1
                logger.debug("勾选第 %d 条复选框跳过: %s", pos, exc)
                continue

        if not checked_decisions:
            logger.warning(
                "⚠️ 本批 %d 条待删水贴未能勾选到任何复选框（节点消失=%d, 无复选框=%d, 点击未生效=%d），已跳过本批。",
                len(batch_items),
                row_missing,
                cb_missing,
                click_failed,
            )
            return [], ""
        if len(checked_decisions) < len(batch_items):
            logger.warning(
                "⚠️ 本批计划勾选 %d 条水贴，实际成功勾选 %d 条（节点消失=%d, 无复选框=%d, 点击未生效=%d）",
                len(batch_items),
                len(checked_decisions),
                row_missing,
                cb_missing,
                click_failed,
            )

        # 立即滚回页面最上方（长列表用 instant 避免 smooth 滚动未到位就点击），点击「退出批量管理」左侧工具栏「删除」按钮
        page.evaluate("window.scrollTo(0, 0)")
        human_delay(0.6, 1.0)

        top_del_btn = page.locator(
            "button.douyin-creator-interactive-button:has-text('删除'):not([disabled])"
        ).first
        if top_del_btn.count() == 0 or not top_del_btn.is_visible():
            return [], "顶栏『删除』按钮未激活或不可见"

        top_del_btn.click()
        human_delay(0.8, 1.3)

        # 批量删除确认弹窗标题为“批量删除 / 确定删除选择的 X 条评论吗？”，确认按钮文字为“删除”（兜底“确定”）
        modal = page.locator(".douyin-creator-interactive-modal, [role='dialog']").last
        if modal.count() == 0 or not modal.is_visible():
            return [], "点击顶栏删除后未弹出批量删除确认框"

        confirm_btn = modal.locator("button").filter(has_text="删除").last
        if confirm_btn.count() == 0 or not confirm_btn.is_visible():
            confirm_btn = modal.locator("button").filter(has_text="确定").last
        if confirm_btn.count() == 0 or not confirm_btn.is_visible():
            return [], "未找到批量确认弹窗中的『删除/确定』按钮"

        checked_rids = [d.comment.index_on_page for d in checked_decisions]
        confirm_btn.click()

        # 等待最多 7.5 秒，校验无错误 Toast 且已勾选的水贴节点真正从 DOM 中移除（按全部勾选行统计，避免单行异常误判整批）
        start_ts = time.time()
        deadline = start_ts + 7.5
        removed_set: Set[int] = set()
        while time.time() < deadline:
            time.sleep(0.45)
            err_toast = self._detect_delete_error_toast(page)
            if err_toast:
                return [], err_toast
            removed_set = {
                rid for rid in checked_rids if page.locator(f"[data-agy-row-id='{rid}']").count() == 0
            }
            if len(removed_set) == len(checked_rids):
                human_delay(1.0, 1.8)
                return checked_decisions, ""
            if removed_set and (time.time() - start_ts) >= 4.5:
                human_delay(0.8, 1.4)
                return [d for d in checked_decisions if d.comment.index_on_page in removed_set], ""

        err_toast = self._detect_delete_error_toast(page)
        if err_toast:
            return [], err_toast
        removed_list = [d for d in checked_decisions if page.locator(f"[data-agy-row-id='{d.comment.index_on_page}']").count() == 0]
        if removed_list:
            return removed_list, ""
        return [], "点击确认后评论节点在 7.5 秒内仍未消失（接口响应缓慢或暂时限流）"

    def delete_single_comment(self, page: Page, decision: ReviewDecision) -> tuple[bool, str]:
        """单条拟人删除并严格校验是否真实从 DOM 移除（仅用于无批量管理权限的普通号兜底）."""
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
        """在当前作品评论流中：先点『批量管理』-> 下拉扫描攒满 20 条水贴 -> 一次性勾选并点顶栏『删除』."""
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
        pending_batch_queue: List[ReviewDecision] = []
        abort_work = False

        self._ensure_newest_sort(page)
        has_batch_ui = self._has_batch_manage_button(page)
        if has_batch_ui and not summary.dry_run:
            if self._enter_batch_mode(page):
                logger.info("✨ 已开启『批量管理』多选模式：将先完整扫描并记录待删水贴，扫描结束后再按每批 20 条统一批量删除（彻底杜绝边删边滚导致的翻页漏评）！")
            else:
                has_batch_ui = False

        def _flush_pending_batch(force_all: bool = False) -> bool:
            """将队列中攒够 20 条（或收尾时剩余不足 20 条）的水贴执行批量勾选删除. 返回 False 表示触发熔断需中止."""
            nonlocal deleted_in_work, has_batch_ui, abort_work
            while pending_batch_queue and (len(pending_batch_queue) >= 20 or force_all):
                if self._reached_delete_cap(summary):
                    pending_batch_queue.clear()
                    return False

                cap = self.cfg.cleaner.max_deletes_per_cycle
                max_take = 20
                if cap > 0:
                    max_take = min(20, max(0, cap - summary.actual_deleted_count))
                if max_take <= 0:
                    pending_batch_queue.clear()
                    return False

                chunk = pending_batch_queue[:max_take]
                del pending_batch_queue[:max_take]

                done_list, err_msg = self.execute_batch_20_delete(page, chunk)
                # 若未弹出明确风控 Toast（仅接口响应慢/未及时消失），冷静 6~8 秒后自动重试一次本批
                if not done_list and err_msg and not any(
                    k in err_msg for k in ("服务器打瞌睡了", "操作频繁", "操作太频繁")
                ):
                    logger.warning("⚠️ 本批批量删除首次未确认（%s），等待 6~8 秒后自动重试一次...", err_msg)
                    human_delay(6.0, 8.0)
                    done_list, err_msg = self.execute_batch_20_delete(page, chunk)

                if done_list:
                    summary.actual_deleted_count += len(done_list)
                    deleted_in_work += len(done_list)
                    self.filter_engine.store.log_deleted_decisions(done_list, dry_run=False)
                    logger.info(
                        "🗑️ [批量管理] 本次成功批量删除 %d 条水贴（本轮累计已删 %d 条）！",
                        len(done_list),
                        summary.actual_deleted_count,
                    )
                    # 多批连续删除间拉开 3.5~5.5 秒间隔，避免连续 20 条批删触发抖音短时接口限流
                    if pending_batch_queue:
                        human_delay(3.5, 5.5)
                    else:
                        human_delay(1.2, 2.2)
                if err_msg:
                    logger.error("⚠️ 批量删除未能完成：%s", err_msg)
                    if "服务器打瞌睡了" in err_msg or "频繁" in err_msg or "限流" in err_msg:
                        abort_work = True
                        pending_batch_queue.clear()
                        return False
            return True

        # 确定本作品最大下拉批次数：
        # 当关闭「增量极速扫描」或 max_batches<=0 时，不设 15 屏限制，一直刷到真正触底或达到单轮限删上限（安全硬上限 500 批 ≈ 5000 条）
        if not self.cfg.cleaner.incremental_stop_enabled or max_batches <= 0:
            effective_max_batches = 500
        else:
            effective_max_batches = max(max_batches, 100)

        try:
            for batch_no in range(1, effective_max_batches + 1):
                if abort_work or self._reached_delete_cap(summary):
                    if self._reached_delete_cap(summary):
                        logger.info(
                            "🛡️ 本轮累计删除已达安全上限 (%d 条)，主动停手保护账号，剩余水贴下轮继续。",
                            self.cfg.cleaner.max_deletes_per_cycle,
                        )
                    break

                if self.browser_mgr.detect_security_challenge(page):
                    self.browser_mgr.ensure_ready_on_comment_page(page)

                self._simulate_human_reading(page)
                if not has_batch_ui:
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
                    if self._is_bottom_marker_in_view(page):
                        logger.info(
                            "《%s》已检测到页面底部「没有更多评论」，扫描结束（共扫描 %d 条评论）。",
                            work_title,
                            total_seen_rows,
                        )
                        break
                    if empty_scrolls >= 3:
                        logger.info("《%s》已滚动到底部无更多新评论（共扫描 %d 条评论）。", work_title, total_seen_rows)
                        break
                    empty_scrolls += 1
                    page.evaluate("window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' })")
                    page.mouse.wheel(0, random.randint(1000, 1500))
                    human_delay(2.2, 3.2)
                    continue

                empty_scrolls = 0
                total_seen_rows += len(new_comments)
                logger.info(
                    "《%s》第 %d 批：新加载 %d 条评论（累计 %d 条），开始双层漏斗判定...",
                    work_title,
                    batch_no,
                    len(new_comments),
                    total_seen_rows,
                )
                decisions = self.filter_engine.evaluate_page_comments(new_comments, summary)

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
                    if has_batch_ui:
                        # 先仅入队、不中途删除！避免抖音后端 offset 游标因中途删评前移而跳过下方 ~20 条未加载评论
                        pending_batch_queue.extend(to_delete)
                        cap = self.cfg.cleaner.max_deletes_per_cycle
                        remain_cap = (cap - summary.actual_deleted_count) if cap > 0 else 999999
                        if len(pending_batch_queue) >= remain_cap:
                            logger.info(
                                "🛡️ 已扫描收集满 %d 条待删水贴（达到本轮安全上限 %d 条），停止继续下拉，立即开始批量删除！",
                                len(pending_batch_queue),
                                cap,
                            )
                            break
                    else:
                        # 无批量管理权限的普通号：走单条拟人删除兜底
                        actually_deleted_now: List[ReviewDecision] = []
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

                if hit_watermark:
                    logger.info(
                        "⚡ 增量极速扫描命中：《%s》已连续遇到 %d 条上次审过的历史老评论，新增评论已全部处理完毕，提前结束！",
                        work_title,
                        watermark_n,
                    )
                    break

                # 平滑滚至页面底部触发懒加载下一批 10 条评论
                page.evaluate("window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' })")
                human_delay(0.4, 0.8)
                page.mouse.wheel(0, random.randint(850, 1250))
                human_delay(1.8, 2.8)

            # 扫描全部结束后，统一按每批最多 20 条依次勾选并批量删除，彻底避免边删边滚导致的漏评！
            if pending_batch_queue and not summary.dry_run and not abort_work:
                logger.info(
                    "📋 《%s》扫描完成（共 %d 条），共收集 %d 条待删水贴，开始按每批最多 20 条依次执行批量删除...",
                    work_title,
                    total_seen_rows,
                    len(pending_batch_queue),
                )
                _flush_pending_batch(force_all=True)
        finally:
            if has_batch_ui and not summary.dry_run:
                self._exit_batch_mode(page)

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
