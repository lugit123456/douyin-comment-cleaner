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
# 剥离回复或艾特前缀（如 "@爱吃香菜: " / "@张三 "）
_MENTION_PREFIX_RE = re.compile(r"^(?:@[^\s:：]+[\s:：]+)+")
# 纯动图/表情包占位符
_MEDIA_ONLY_TOKENS = (
    "[动图]",
    "[动画表情]",
    "[表情]",
    "[图片]",
    "[sticker]",
    "[gif]",
    "[动图/图片]",
)
# 常见 Unicode Emoji 范围（用于识别无实质文字的纯 Emoji 刷屏）
_UNICODE_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE00-\U0000FE0F"
    "\U0000200D"
    "]+"
)
# 内置极速版养号/开宝箱/刷金币/看广告强特征水军短语（单命中即 0-Token 秒删）
_BUILTIN_STRONG_SPAM_PHRASES = (
    "提高真人属性",
    "开屏视频广告",
    "多多看广告",
    "爬高楼",
    "大宝箱",
    "开宝箱",
    "领宝箱",
    "赚币",
    "攒币",
    "刷金币",
    "薅金币",
    "看广告领",
    "刷任务",
    "互关互赞",
    "互粉必回",
)
# 极速版刷互动/吉祥话凑字数模板信号词（同一条评论命中 >= 2 个即判定水军模板）
_SPAM_TEMPLATE_SIGNALS = (
    "看广告",
    "看短剧",
    "多互动",
    "多评论回复",
    "收藏转发",
    "坚持就是胜利",
    "终于找到诀窍",
    "亲测有效",
    "八方来财",
    "九九同心",
    "十全十美",
    "万事如意",
    "身体健康",
    "真人属性",
    "极速版",
)


def _strip_mention_prefix(text: str) -> str:
    return _MENTION_PREFIX_RE.sub("", text.strip()).strip()


class FilterEngine:
    """编排本地规则与中转站大模型的双层评论审核漏斗."""

    def __init__(self, cfg: AppConfig, store: StateStore) -> None:
        self.cfg = cfg
        self.store = store
        self.llm = LLMReviewer(cfg.llm)

    def is_pure_media_spam(self, text: str) -> bool:
        """判断是否整条评论仅为动图/表情包/图片（允许前置 @某人），不含任何实质文字."""
        raw = _strip_mention_prefix(text)
        if not raw:
            return False
        remained = raw
        hit_media = False
        for token in _MEDIA_ONLY_TOKENS:
            if token in remained:
                hit_media = True
                remained = remained.replace(token, "")
        if not hit_media:
            return False
        # 若还混着配置的纯表情符号或 Unicode Emoji，一并剥离后检查是否无任何实质文字
        for token in sorted(self.cfg.rules.pure_emoji_tokens, key=len, reverse=True):
            if token:
                remained = remained.replace(token, "")
        remained = _UNICODE_EMOJI_RE.sub("", remained)
        remained = _PUNCT_SPACE_RE.sub("", remained)
        return remained == ""

    def is_pure_emoji_spam(self, text: str) -> bool:
        """判断是否整条评论仅由表情/符号重复构成（允许前置 @某人），不含任何实质文字."""
        raw = _strip_mention_prefix(text)
        if not raw:
            return False
        remained = raw
        # 按长度降序替换配置的纯表情 token，防止短词切碎长表情码
        for token in sorted(self.cfg.rules.pure_emoji_tokens, key=len, reverse=True):
            if token:
                remained = remained.replace(token, "")
        # 同时剥离纯动图占位和 Unicode Emoji
        for token in _MEDIA_ONLY_TOKENS:
            remained = remained.replace(token, "")
        remained = _UNICODE_EMOJI_RE.sub("", remained)
        remained = _PUNCT_SPACE_RE.sub("", remained)
        return remained == ""

    def hit_direct_delete_keyword(self, text: str) -> str | None:
        """命中强特征水词（用户配置或内置极速版刷任务/大宝箱模板）则返回命中说明，否则返回 None."""
        for kw in self.cfg.rules.direct_delete_keywords:
            if kw and kw in text:
                return kw
        for phrase in _BUILTIN_STRONG_SPAM_PHRASES:
            if phrase in text:
                return phrase
        matched_signals = [sig for sig in _SPAM_TEMPLATE_SIGNALS if sig in text]
        if len(matched_signals) >= 2:
            return f"水军模板({matched_signals[0]}+{matched_signals[1]})"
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

            # 2. 第一层规则：纯动图/表情包秒删（0 Token）
            if self.is_pure_media_spam(c.content):
                summary.rule_delete_count += 1
                decisions_by_idx[c.index_on_page] = ReviewDecision(
                    comment=c,
                    action="DELETE",
                    source="RULE_MEDIA",
                    reason="纯动图/表情包评论",
                )
                continue

            # 3. 第一层规则：纯表情刷屏秒删（0 Token）
            if self.is_pure_emoji_spam(c.content):
                summary.rule_delete_count += 1
                decisions_by_idx[c.index_on_page] = ReviewDecision(
                    comment=c,
                    action="DELETE",
                    source="RULE_EMOJI",
                    reason="纯表情刷屏无实质文字",
                )
                continue

            # 4. 第一层规则：强特征水词/极速版水军模板秒删（0 Token）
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
