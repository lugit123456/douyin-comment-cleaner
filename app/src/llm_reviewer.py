"""中转站大模型批量语义审核客户端（兼容所有 OpenAI 格式中转站 API）.

特性：
1. 自动适配各类中转站 URL 写法（带或不带 /v1 均可），兼容推理模型 <think> 标签及 Markdown 代码块包裹的 JSON。
2. 整页评论（最多 20 条）合并为 1 次请求批量判定，省 Token 且速度快。
3. 故障安全保护（Fail-Safe）：若接口超时或异常，本批返回 SKIP（绝不误删，也不写入白名单，留待下轮重试）。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Dict, List

import httpx

from .config_loader import LLMConfig
from .state_store import CommentItem

logger = logging.getLogger("douyin_cleaner")


@dataclass
class LLMVerdict:
    is_spam: bool
    is_high_intent: bool
    reason: str
    suggested_keyword: str = ""


def _build_endpoint(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1") or url.endswith("/openai"):
        return f"{url}/chat/completions"
    return f"{url}/v1/chat/completions"


def _extract_json_payload(text: str) -> dict | list:
    """从模型输出中鲁棒提取 JSON（自动剥离 <think>...</think> 和 ```json 代码块）."""
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE).strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, flags=re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        # 兜底提取最外层 {...} 或 [...]
        brace_match = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", cleaned)
        if brace_match:
            return json.loads(brace_match.group(1))
        raise


class LLMReviewer:
    """基于 OpenAI 兼容接口的评论批量语义甄别器."""

    def __init__(self, cfg: LLMConfig) -> None:
        self.cfg = cfg

    @property
    def is_ready(self) -> bool:
        return (
            self.cfg.enabled
            and bool(self.cfg.base_url)
            and bool(self.cfg.api_key)
            and not self.cfg.api_key.startswith("sk-replace")
        )

    def review_batch(self, comments: List[CommentItem]) -> Dict[int, LLMVerdict]:
        """批量审核评论，返回 {index_on_page: LLMVerdict}. 失败时返回空字典触发安全跳过."""
        if not comments or not self.is_ready:
            return {}

        system_prompt = (
            "你是资深抖音企业号评论区运营审核专家。你的任务是结合每条评论对应的【作品标题 (work)】，区分【投流水军/薅羊毛灌水贴】与【真实用户正常互动/潜在客户询盘】。\n"
            f"业务背景：{self.cfg.business_context}\n\n"
            "【必须判定为水贴 (is_spam: true) 的典型特征】：\n"
            "1. 模板化无脑吹捧产品/AI工具的水贴（如空洞吹捧某产品/AI/软件'万能'、'无所不能'、'好帮手'、'太强大了'，且完全没有结合视频具体功能或细节）；\n"
            "2. 薅金币/极速版养号/刷任务/开宝箱水贴（如提金币、赚币、转圈、攒币、福袋、大宝箱、看广告、看短剧、多互动、提高真人属性、爬楼、活跃账号、打卡签到、多评论回复收藏转发、或堆砌吉祥话/发财话凑字数）；\n"
            "3. 只有动图/表情包/图片、纯无关问候（如上午好/下午好）、纯单字敷衍、或乱码/引流广告/互关互赞。\n\n"
            "【必须保留 (is_spam: false) 的情况（宁可放过，绝不误删真实人类互动与客户）】：\n"
            "1. 询问价格、合作方式、部署/用法、求教程、求模板、求链接、求私信等（此类请同时标记 is_high_intent: true）；\n"
            "2. 结合视频内容讨论具体产品特性、优缺点、功能细节（例如讨论某软件能选别家模型、电脑耗电、录入字段多、价格划算等，哪怕提到了产品名也必须保留！）；\n"
            "3. 像真实人类的自然好评、正面感叹、支持主播、夸奖讲解详细/专业/实用、感谢分享、或带人情味的简短互动（如'支持一下主播，很有脑子'、'博主讲的挺详细'、'说的很专业'、'羊毛已薅'、'AI技术越来越厉害了'、'带来了很多方便'等，只要没有明显堆砌表情或刷任务套话，一律保留！）。\n\n"
            "【可选字段 suggested_keyword（高确定性水词提取）】：\n"
            "仅当 is_spam 为 true，且该评论包含一个 3~10 字、高度专属于水军/薅羊毛/刷任务/无脑模板、绝不会出现在正常客户评论里的固定短语（如'惊喜分成'、'爬楼经验'、'小豆好帮手'）时，才填入 suggested_keyword；否则必须填空字符串 \"\"！\n"
            "严禁提取产品名、通用夸赞词或日常词（如豆包、好用、厉害、强大、推荐、主播、视频、点赞、感谢、不错、支持、分享等一律不得提取）。\n\n"
            "请严格只输出 JSON 对象，格式如下，不要输出任何额外解释：\n"
            '{"results": [{"id": 0, "is_spam": true, "is_high_intent": false, "reason": "简短原因(15字内)", "suggested_keyword": ""}]}'
        )

        items_payload = [
            {
                "id": c.index_on_page,
                "work": c.work_title[:30],
                "user": c.user_name,
                "comment": c.content,
            }
            for c in comments
        ]
        user_prompt = "请审核以下抖音评论列表：\n" + json.dumps(items_payload, ensure_ascii=False)

        endpoint = _build_endpoint(self.cfg.base_url)
        headers = {
            "Authorization": f"Bearer {self.cfg.api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": self.cfg.model,
            "temperature": self.cfg.temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }

        try:
            with httpx.Client(timeout=float(self.cfg.timeout_seconds)) as client:
                resp = client.post(endpoint, headers=headers, json=body)
                resp.raise_for_status()
                resp_json = resp.json()

            raw_content = resp_json["choices"][0]["message"]["content"]
            parsed = _extract_json_payload(raw_content)
            rows = parsed.get("results", []) if isinstance(parsed, dict) else parsed

            verdicts: Dict[int, LLMVerdict] = {}
            for row in rows:
                if not isinstance(row, dict) or "id" not in row:
                    continue
                cid = int(row["id"])
                verdicts[cid] = LLMVerdict(
                    is_spam=bool(row.get("is_spam", False)),
                    is_high_intent=bool(row.get("is_high_intent", False)),
                    reason=str(row.get("reason", "AI语义判定")).strip() or "AI语义判定",
                    suggested_keyword=str(row.get("suggested_keyword", "") or "").strip(),
                )
            return verdicts
        except Exception as exc:
            logger.warning("中转站大模型审核请求异常（本批模糊评论将安全跳过不删）: %s", exc)
            return {}
