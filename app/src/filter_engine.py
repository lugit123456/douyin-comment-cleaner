"""双层过滤漏斗引擎：保护层 -> 本地历史缓存 -> 0-Token 规则秒删 -> 中转站大模型批量甄别."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import List

from .config_loader import AppConfig, save_config
from .llm_reviewer import LLMReviewer
from .state_store import CommentItem, ReviewDecision, RunSummary, StateStore

logger = logging.getLogger("douyin_cleaner")

_PUNCT_SPACE_RE = re.compile(r"[\s,.;:!?，。；：！？、~～·…\-—_（）()【】]+")
# 剥离回复或艾特前缀（如 "@爱吃香菜: " / "@张三 "）
_MENTION_PREFIX_RE = re.compile(r"^(?:@[^\s:：]+[\s:：]+)+")
# 任意抖音官方方括号表情（如 [捂脸]、[爱心]、[平安果]、[一起加油]、[动图] 等）
_BRACKET_EMOJI_RE = re.compile(r"\[[^\[\]\s]{1,8}\]")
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
# 单个可见 Unicode Emoji 字符（不含变体选择符与零宽连接符，用于准确统计表情个数，例如 👍👍👍 计为 3）
_SINGLE_UNICODE_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "]"
)
# 纯无关问候 / 占位短句（整句匹配：仅当去掉 @、表情与标点后整条就是这些词时才删，避免误删带业务提问的评论）
_EXACT_GREETING_OR_NOISE = frozenset(
    {
        "早上好",
        "早上好呀",
        "上午好",
        "上午好呀",
        "中午好",
        "中午好呀",
        "下午好",
        "下午好呀",
        "晚上好",
        "晚上好呀",
        "早安",
        "晚安",
        "你好",
        "大家好",
        "第一排",
        "前排",
        "沙发",
        "占楼",
        "路过",
        "路过点赞",
        "打卡",
        "签到",
    }
)
# 单字疑问词（避免把 "?" 或单字疑问误删）
_SINGLE_CHAR_QUESTION_WORDS = frozenset({"啥", "吗", "呢", "么", "谁", "哪", "怎"})
# 内置跨视频通用强特征水军短语（不绑定具体产品名，单命中即 0-Token 秒删）
_BUILTIN_STRONG_SPAM_PHRASES = (
    "提高真人属性",
    "开屏视频广告",
    "多多看广告",
    "推荐广告",
    "惊喜分成",
    "爬高楼",
    "爬楼",
    "大宝箱",
    "开宝箱",
    "领宝箱",
    "赚币",
    "攒币",
    "刷金币",
    "薅金币",
    "看广告领",
    "刷任务",
    "活跃账号",
    "活跃度",
    "增加活跃",
    "提升活跃",
    "签到打卡",
    "打卡签到",
    "转快快",
    "四件套",
    "互关互赞",
    "互粉必回",
    "恭喜发财",
    "招财进宝",
    "和气生财",
    "八方来财",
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
    "九九同心",
    "十全十美",
    "万事如意",
    "身体健康",
    "真人属性",
    "极速版",
    "感谢平台推送",
    "大财小财",
    "滚滚财",
)


def _strip_mention_prefix(text: str) -> str:
    return _MENTION_PREFIX_RE.sub("", text.strip()).strip()


def _strip_emojis_and_punct(text: str, extra_tokens: List[str] | None = None) -> str:
    """剥离 @前缀、配置表情、任意 [表情]、Unicode Emoji 及标点空白，返回纯实质文字."""
    remained = _strip_mention_prefix(text)
    if extra_tokens:
        for token in sorted(extra_tokens, key=len, reverse=True):
            if token:
                remained = remained.replace(token, "")
    for token in _MEDIA_ONLY_TOKENS:
        remained = remained.replace(token, "")
    remained = _BRACKET_EMOJI_RE.sub("", remained)
    remained = _UNICODE_EMOJI_RE.sub("", remained)
    remained = _PUNCT_SPACE_RE.sub("", remained)
    return remained


# AI 自动沉淀直删词的通用正常词黑名单（包含其中任意词的短语均不允许自动回填，严防误杀正常评论）
_AUTO_LEARN_FORBIDDEN_SUBSTRINGS = (
    "主播",
    "博主",
    "视频",
    "分享",
    "系统",
    "客户",
    "价格",
    "收费",
    "多少钱",
    "教程",
    "模板",
    "怎么",
    "请问",
    "推荐",
    "感谢",
    "谢谢",
    "支持",
    "点赞",
    "不错",
    "实用",
    "专业",
    "详细",
    "模型",
    "软件",
    "工具",
    "老师",
    "学习",
    "可以",
    "很好",
    "太好",
    "真的",
    "非常",
    "这个",
    "那个",
    "什么",
    "没有",
    "好用",
    "厉害",
    "强大",
)


class FilterEngine:
    """编排本地规则与中转站大模型的双层评论审核漏斗."""

    def __init__(
        self,
        cfg: AppConfig,
        store: StateStore,
        config_path: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.config_path = config_path
        self.llm = LLMReviewer(cfg.llm)

    def _sanitize_learned_keyword(self, raw_kw: str, comment_text: str) -> str | None:
        """对大模型提议的候选水词执行严格安全校验，防止误把产品名/日常词写进直删库."""
        kw = raw_kw.strip().strip(".,;:!?，。；：！？、\"'“”‘’()（）[]【】")
        if not kw or len(kw) < 3 or len(kw) > 10:
            return None
        if any(ch in kw for ch in ("\n", "\r", "[", "]", "@", " ")):
            return None
        if kw.isdigit():
            return None
        # 必须真实出现在原评论中（防大模型幻觉编词）
        if kw not in comment_text:
            return None
        # 已在直删词或内置强词中则无需重复学习
        if kw in self.cfg.rules.direct_delete_keywords or kw in _BUILTIN_STRONG_SPAM_PHRASES:
            return None
        # 严禁与模糊词/产品名重叠（如 豆包、WorkBuddy 等必须留在第二层由 AI 判断）
        kw_lower = kw.lower()
        for review_kw in self.cfg.rules.ai_review_keywords:
            rk = review_kw.strip().lower()
            if rk and len(rk) >= 2 and (rk == kw_lower or rk in kw_lower or kw_lower in rk):
                return None
        # 严禁包含常见正常交流词汇
        if any(bad in kw for bad in _AUTO_LEARN_FORBIDDEN_SUBSTRINGS):
            return None
        # 严禁命中历史已审保留的真实用户评论（终极 0 误杀防线）
        if self.store.has_kept_comment_containing(kw):
            return None
        return kw

    def _maybe_learn_keyword(self, suggested_kw: str, comment_text: str) -> None:
        """记录 AI 提议的高特征水词，累计达到阈值后自动回填到 direct_delete_keywords 并落盘."""
        if not self.cfg.rules.auto_learn_keywords or not suggested_kw:
            return
        kw = self._sanitize_learned_keyword(suggested_kw, comment_text)
        if not kw:
            return
        min_hits = max(1, int(self.cfg.rules.auto_learn_min_hits))
        hits, promoted = self.store.record_keyword_candidate(kw, comment_text, min_hits=min_hits)
        if promoted:
            if kw not in self.cfg.rules.direct_delete_keywords:
                self.cfg.rules.direct_delete_keywords.append(kw)
                try:
                    save_config(self.cfg, self.config_path)
                except Exception as exc:
                    logger.warning("自动回填新直删词 [%s] 写回配置文件失败: %s", kw, exc)
            logger.info(
                "🧠 AI 自动回填新直删词 [%s]（累计命中 %d 次）-> 已写入强特征水词库，后续 0-Token 直删！",
                kw,
                hits,
            )
        elif hits > 0 and hits < min_hits:
            logger.info(
                "💡 AI 发现疑似新水词候选 [%s]（累计 %d/%d 次，满 %d 次将自动加入直删词库）",
                kw,
                hits,
                min_hits,
                min_hits,
            )

    def contains_media_spam(self, text: str) -> bool:
        """判断评论中是否包含动图/表情包/图片（无论是否附带文字，只要带动图一律命中）."""
        raw = (text or "").strip()
        if not raw:
            return False
        raw_lower = raw.lower()
        return any(token.lower() in raw_lower for token in _MEDIA_ONLY_TOKENS)

    def is_pure_media_spam(self, text: str) -> bool:
        """判断是否整条评论仅为动图/表情包/图片（允许前置 @某人），不含任何实质文字."""
        raw = _strip_mention_prefix(text)
        if not raw:
            return False
        if not self.contains_media_spam(raw):
            return False
        return _strip_emojis_and_punct(raw, self.cfg.rules.pure_emoji_tokens) == ""

    def is_pure_emoji_spam(self, text: str) -> bool:
        """判断是否整条评论仅由表情/符号重复构成（支持任意抖音 [xxx] 表情与 Unicode Emoji），不含实质文字."""
        raw = _strip_mention_prefix(text)
        if not raw:
            return False
        return _strip_emojis_and_punct(raw, self.cfg.rules.pure_emoji_tokens) == ""

    def count_emojis(self, text: str) -> int:
        """统计评论中出现的表情总数（抖音 [xxx] 表情 + Unicode Emoji 单个计数）."""
        raw = _strip_mention_prefix(text)
        if not raw:
            return 0
        bracket_count = len(_BRACKET_EMOJI_RE.findall(raw))
        without_brackets = _BRACKET_EMOJI_RE.sub("", raw)
        unicode_count = len(_SINGLE_UNICODE_EMOJI_RE.findall(without_brackets))
        return bracket_count + unicode_count

    def is_single_char_non_question_spam(self, text: str) -> bool:
        """判断是否去掉表情与标点后仅剩 1 个字符且非问句（如 '高'、'强'、'6'、'赞'）."""
        raw = _strip_mention_prefix(text)
        if not raw or "?" in raw or "？" in raw:
            return False
        plain = _strip_emojis_and_punct(raw, self.cfg.rules.pure_emoji_tokens)
        if len(plain) == 1 and plain not in _SINGLE_CHAR_QUESTION_WORDS:
            return True
        return False

    def hit_exact_greeting_or_noise(self, text: str) -> str | None:
        """判断是否整条评论仅为与视频无关的纯问候语或占位短句（如 '上午好'、'下午好'、'第一排'）."""
        plain = _strip_emojis_and_punct(text, self.cfg.rules.pure_emoji_tokens)
        if plain and plain in _EXACT_GREETING_OR_NOISE:
            return plain
        return None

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
        evict_from_kept: List[str] = []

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

            # 1~6. 第一层 0-Token 确定性规则（置于白名单缓存之前！这样新增关键词或表情上限规则后，历史老白名单里的水贴也能被重新揪出删除）
            rule_decision: ReviewDecision | None = None
            if self.contains_media_spam(c.content):
                rule_decision = ReviewDecision(
                    comment=c,
                    action="DELETE",
                    source="RULE_MEDIA",
                    reason="评论包含动图/表情包",
                )
            elif self.is_pure_emoji_spam(c.content):
                rule_decision = ReviewDecision(
                    comment=c,
                    action="DELETE",
                    source="RULE_EMOJI",
                    reason="纯表情刷屏无实质文字",
                )
            elif self.cfg.rules.max_emojis_before_delete > 0 and self.count_emojis(c.content) >= self.cfg.rules.max_emojis_before_delete:
                emoji_cnt = self.count_emojis(c.content)
                rule_decision = ReviewDecision(
                    comment=c,
                    action="DELETE",
                    source="RULE_EMOJI_EXCESS",
                    reason=f"含过多表情({emoji_cnt}个>={self.cfg.rules.max_emojis_before_delete}个)",
                )
            elif self.is_single_char_non_question_spam(c.content):
                rule_decision = ReviewDecision(
                    comment=c,
                    action="DELETE",
                    source="RULE_SHORT",
                    reason="纯单字无意义敷衍评论",
                )
            else:
                greeting_hit = self.hit_exact_greeting_or_noise(c.content)
                if greeting_hit:
                    rule_decision = ReviewDecision(
                        comment=c,
                        action="DELETE",
                        source="RULE_GREETING",
                        reason=f"无关问候/占位短句[{greeting_hit}]",
                    )
                else:
                    direct_kw = self.hit_direct_delete_keyword(c.content)
                    if direct_kw:
                        rule_decision = ReviewDecision(
                            comment=c,
                            action="DELETE",
                            source="RULE_KEYWORD",
                            reason=f"命中强水词[{direct_kw}]",
                        )

            if rule_decision is not None:
                summary.rule_delete_count += 1
                decisions_by_idx[c.index_on_page] = rule_decision
                if c.fingerprint in kept_cache:
                    evict_from_kept.append(c.fingerprint)
                continue

            # 7. 本地白名单缓存命中（已通过最新本地规则且上次已审保留，0 Token 直接跳过不再调大模型）
            if c.fingerprint in kept_cache:
                summary.cached_skip_count += 1
                decisions_by_idx[c.index_on_page] = ReviewDecision(
                    comment=c,
                    action="SKIP",
                    source="CACHE_KEEP",
                    reason="历史已审正常评论(缓存命中)",
                )
                continue

            # 8. 第二层：判断是否需要送中转站大模型审核（若已关闭大模型开关，则纯走关键词，未命中直删的直接保留）
            if not self.cfg.llm.enabled:
                decisions_by_idx[c.index_on_page] = ReviewDecision(
                    comment=c,
                    action="KEEP",
                    source="RULE_PASS",
                    reason="纯关键词模式：未命中直删规则",
                )
                continue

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
                            self._maybe_learn_keyword(v.suggested_keyword, c.content)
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

        # 持久化本页新判定保留的白名单；若历史白名单中有评论命中了新增直删规则，将其移出白名单
        if evict_from_kept:
            self.store.remove_kept_fingerprints(evict_from_kept)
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
