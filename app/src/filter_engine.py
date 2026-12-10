"""双层过滤漏斗引擎：保护层 -> 本地历史缓存 -> 0-Token 规则秒删 -> 中转站大模型批量甄别."""

from __future__ import annotations

import logging
import re
from typing import List

from .config_loader import AppConfig
from .llm_reviewer import LLMReviewer
from .state_store import CommentItem, ReviewDecision, RunSummary, StateStore

logger = logging.getLogger("douyin_cleaner")

_PUNCT_SPACE_RE = re.compile(r"[\s,.;:!?，。；：！？、~～·…\-—_]+")


class FilterEngine:
    """编排本地规则与中转站大模型的双层评论审核漏斗."""

    def __init__(self, cfg: AppConfig, store: StateStore) -> None:
        self.cfg = cfg
        self.store = store
        self.llm = LLMReviewer(cfg.llm)

    def is_pure_emoji_spam(self, text: str) -> bool:
        """判断是否整条评论仅由配置的表情/符号重复构成，不含任何实质文字."""
        raw = text.strip()
        if not raw or not self.cfg.rules.pure_emoji_tokens:
            return False
        remained = raw
        # 按长度降序替换，防止短词切碎长表情码
        for token in sorted(self.cfg.rules.pure_emoji_tokens, key=len, reverse=True):
            if token:
                remained = remained.replace(token, "")
        remained = _PUNCT_SPACE_RE.sub("", remained)
        return remained == ""

    def hit_direct_delete_keyword(self, text: str) -> str | None:
        """命中强特征水词则返回该词，否则返回 None."""
        for kw in self.cfg.rules.direct_delete_keywords:
            if kw and kw in text:
                return kw
        return None

    def hit_ai_review_keyword(self, text: str) -> str | None:
        """命中需要 AI 复核的模糊/单字关键词则返回该词，否则返回 None."""
        for kw in self.cfg.rules.ai_review_keywords:
            if kw and kw in text:
                return kw
        return None

    def evaluate_page_comments(
        self,
        comments: List[CommentItem],
        summary: RunSummary,
    ) -> List[ReviewDecision]:
        """对当前页提取的评论（最多 20 条）执行漏斗判定，并同步更新缓存与统计."""
        if not comments:
            return []

        summary.scanned_count += len(comments)
        kept_cache = self.store.get_kept_fingerprints([c.fingerprint for c in comments])

        decisions_by_idx: dict[int, ReviewDecision] = {}
        need_llm_items: List[CommentItem] = []

        for c in comments:
            # 0. 作者自评 / 置顶保护
            if self.cfg.cleaner.protect_author_and_pinned and (c.is_author or c.is_pinned):
                summary.protected_skip_count += 1
                decisions_by_idx[c.index_on_page] = ReviewDecision(
                    comment=c,
                    action="SKIP",
                    source="PROTECTED",
                    reason="作者自评或置顶保护",
                )
                continue

            # 1. 本地白名单缓存命中（上次已审保留，0 Token 直接跳过）
            if c.fingerprint in kept_cache:
                summary.cached_skip_count += 1
                decisions_by_idx[c.index_on_page] = ReviewDecision(
                    comment=c,
                    action="SKIP",
                    source="CACHE_KEEP",
                    reason="历史已审正常评论(缓存命中)",
                )
                continue

            # 2. 第一层规则：纯表情刷屏秒删
            if self.is_pure_emoji_spam(c.content):
                summary.rule_delete_count += 1
                decisions_by_idx[c.index_on_page] = ReviewDecision(
                    comment=c,
                    action="DELETE",
                    source="RULE_EMOJI",
                    reason="纯表情刷屏无实质文字",
                )
                continue

            # 3. 第一层规则：强特征水词秒删
            direct_kw = self.hit_direct_delete_keyword(c.content)
            if direct_kw:
                summary.rule_delete_count += 1
                decisions_by_idx[c.index_on_page] = ReviewDecision(
                    comment=c,
                    action="DELETE",
                    source="RULE_KEYWORD",
                    reason=f"命中强水词[{direct_kw}]",
                )
                continue

            # 4. 第二层：判断是否需要送中转站大模型审核
            should_ask_llm = (
                self.cfg.cleaner.scan_mode == "stream"
                and self.cfg.rules.review_all_new_in_stream_mode
            ) or (self.hit_ai_review_keyword(c.content) is not None)

            if should_ask_llm:
                need_llm_items.append(c)
            else:
                decisions_by_idx[c.index_on_page] = ReviewDecision(
                    comment=c,
                    action="KEEP",
                    source="RULE_PASS",
                    reason="未命中任何风险词",
                )

        # 批量调用中转站大模型审核
        if need_llm_items:
            if not self.llm.is_ready:
                logger.warning("检测到待 AI 复核评论 %d 条，但未配置有效的中转站 API Key，已安全跳过不删。", len(need_llm_items))
                for c in need_llm_items:
                    decisions_by_idx[c.index_on_page] = ReviewDecision(
                        comment=c,
                        action="SKIP",
                        source="FALLBACK",
                        reason="未配置大模型API，模糊词安全跳过",
                    )
            else:
                batch_size = self.cfg.llm.batch_size
                for start in range(0, len(need_llm_items), batch_size):
                    chunk = need_llm_items[start : start + batch_size]
                    verdicts = self.llm.review_batch(chunk)
                    for c in chunk:
                        v = verdicts.get(c.index_on_page)
                        if v is None:
                            decisions_by_idx[c.index_on_page] = ReviewDecision(
                                comment=c,
                                action="SKIP",
                                source="FALLBACK",
                                reason="大模型接口未返回结果，安全跳过",
                            )
                        elif v.is_spam:
                            summary.llm_delete_count += 1
                            decisions_by_idx[c.index_on_page] = ReviewDecision(
                                comment=c,
                                action="DELETE",
                                source="LLM",
                                reason=v.reason,
                            )
                        else:
                            summary.llm_keep_count += 1
                            decisions_by_idx[c.index_on_page] = ReviewDecision(
                                comment=c,
                                action="KEEP",
                                source="LLM",
                                reason=v.reason,
                                is_high_intent=v.is_high_intent,
                            )

        ordered = [decisions_by_idx[c.index_on_page] for c in comments]

        # 持久化本页新判定保留的白名单；
        # 注意：仅在试运行 (dry_run=True) 时在此直接记拟删除日志；正式删除模式下必须等页面真实删除成功后再落库！
        self.store.save_kept_decisions(ordered)
        if summary.dry_run:
            self.store.log_deleted_decisions(ordered, dry_run=True)

        for d in ordered:
            if d.action == "DELETE":
                summary.work_stats[d.comment.work_title] = (
                    summary.work_stats.get(d.comment.work_title, 0) + 1
                )
                summary.decisions.append(d)
            elif d.action == "KEEP":
                summary.decisions.append(d)
                if d.is_high_intent:
                    summary.high_intent_leads.append(d)

        return ordered
