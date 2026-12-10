"""飞书自定义机器人卡片消息通知与跨平台（Mac / Windows）本地提醒模块."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import platform
import subprocess
import time
from typing import Any, Dict

import httpx

from .config_loader import FeishuConfig
from .state_store import RunSummary

logger = logging.getLogger("douyin_cleaner")


def _gen_feishu_sign(secret: str) -> tuple[str, str]:
    """按飞书官方规范生成秒级时间戳与 HMAC-SHA256 Base64 签名."""
    timestamp = str(int(time.time()))
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        string_to_sign.encode("utf-8"),
        msg=b"",
        digestmod=hashlib.sha256,
    ).digest()
    sign = base64.b64encode(hmac_code).decode("utf-8")
    return timestamp, sign


class Notifier:
    """负责飞书群机器人推送与桌面系统提醒."""

    def __init__(self, cfg: FeishuConfig) -> None:
        self.cfg = cfg

    def send_desktop_alert(self, title: str, message: str) -> None:
        """在 macOS / Windows 上发送轻量系统桌面通知（失败静默忽略，不影响主流程）."""
        sys_name = platform.system().lower()
        try:
            if sys_name == "darwin":
                safe_msg = message.replace('"', "'").replace("\n", " ")
                safe_title = title.replace('"', "'")
                script = f'display notification "{safe_msg}" with title "{safe_title}"'
                subprocess.run(["osascript", "-e", script], check=False, timeout=5)
            elif sys_name == "windows":
                safe_msg = message.replace("'", " ").replace("\n", " ")
                safe_title = title.replace("'", " ")
                ps_cmd = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "$n = New-Object System.Windows.Forms.NotifyIcon; "
                    "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                    "$n.Visible = $true; "
                    f"$n.ShowBalloonTip(5000, '{safe_title}', '{safe_msg}', "
                    "[System.Windows.Forms.ToolTipIcon]::Warning)"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                    check=False,
                    timeout=6,
                )
        except Exception as exc:
            logger.debug("本地桌面通知跳过: %s", exc)

    def _post_feishu_card_with_detail(
        self,
        title: str,
        markdown_body: str,
        header_color: str = "blue",
    ) -> tuple[bool, str]:
        """发送飞书交互式卡片，返回 (是否成功, 详细说明或飞书原始报错)."""
        if not self.cfg.enabled or not self.cfg.webhook_url:
            return False, "未启用飞书通知或未填写 Webhook 地址"

        payload: Dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": header_color,
                    "title": {"content": title, "tag": "plain_text"},
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {"content": markdown_body, "tag": "lark_md"},
                    }
                ],
            },
        }

        if self.cfg.secret:
            ts, sign = _gen_feishu_sign(self.cfg.secret)
            payload["timestamp"] = ts
            payload["sign"] = sign

        try:
            with httpx.Client(timeout=12.0) as client:
                resp = client.post(self.cfg.webhook_url, json=payload)
                data = resp.json()
                err_code = data.get("code", data.get("StatusCode", 0))
                if err_code != 0:
                    err_msg = data.get("msg") or data.get("StatusMessage") or str(data)
                    hint = ""
                    if err_code == 19001:
                        hint = "（Webhook 地址中的 token 无效或机器人已被重置/移除，请去飞书群机器人设置重新复制最新 Webhook 地址）"
                    elif err_code == 19021:
                        hint = "（飞书机器人开启了签名校验，请在配置中填入对应的签名密钥 Secret）"
                    elif err_code == 19024:
                        hint = "（飞书机器人开启了自定义关键词限制，建议改用签名校验或将“抖音”加入机器人关键词）"
                    full_err = f"飞书返回错误 [code={err_code}]: {err_msg} {hint}".strip()
                    logger.warning("飞书消息推送被拒绝: %s", full_err)
                    return False, full_err
                logger.info("飞书消息推送成功: %s", title)
                return True, "飞书测试卡片发送成功，请查看飞书群！"
        except Exception as exc:
            err_txt = f"网络请求异常: {exc}"
            logger.warning("飞书消息推送失败: %s", err_txt)
            return False, err_txt

    def _post_feishu_card(self, title: str, markdown_body: str, header_color: str = "blue") -> bool:
        ok, _msg = self._post_feishu_card_with_detail(title, markdown_body, header_color=header_color)
        return ok

    def notify_alert(self, title: str, detail: str) -> None:
        """发送登录过期、验证码拦截或严重异常告警."""
        logger.warning("【系统告警】%s - %s", title, detail)
        self.send_desktop_alert(title, detail)
        if self.cfg.notify_on_alert:
            body = (
                f"**告警详情**：{detail}\n\n"
                f"**处理建议**：请在运行电脑上执行 **扫码登录脚本**（或 `--login`）重新扫码恢复运行。"
            )
            self._post_feishu_card(f"⚠️ {title}", body, header_color="red")

    def notify_summary(self, summary: RunSummary) -> None:
        """发送单轮清评汇总简报（包含清理水贴数与保留的高意向潜客留言）."""
        if not self.cfg.notify_on_summary:
            return
        # 若既没有标记待删水贴、也没有发现高意向潜客，保持静默避免群消息刷屏
        if summary.total_marked_delete == 0 and not summary.high_intent_leads:
            logger.info("本轮未发现新增水贴或高意向询盘，跳过飞书群推送。")
            return

        mode_badge = "🧪 试运行（未实际删除）" if summary.dry_run else "✅ 正式清理"
        header_color = "orange" if summary.dry_run else "green"

        lines = [
            f"**运行状态**：{mode_badge} ｜ 扫描模式：`{summary.scan_mode}`",
            f"**扫描总数**：共扫描 `{summary.scanned_count}` 条（历史白名单秒跳过 `{summary.cached_skip_count}` 条）",
            (
                f"**水贴识别**：共命中 `{summary.total_marked_delete}` 条 "
                f"（本地规则直判 `{summary.rule_delete_count}` 条 + AI 甄别 `{summary.llm_delete_count}` 条）"
            ),
        ]
        if not summary.dry_run:
            lines.append(f"**实际删除**：已成功批量移除 `{summary.actual_deleted_count}` 条")

        if summary.work_stats:
            work_lines = [f"- 《{k}》：处理水贴 `{v}` 条" for k, v in summary.work_stats.items()]
            lines.append("\n**分作品统计**：\n" + "\n".join(work_lines))

        if summary.high_intent_leads:
            lead_lines = []
            for d in summary.high_intent_leads[:8]:
                snippet = d.comment.content.replace("\n", " ")[:60]
                lead_lines.append(f"- **@{d.comment.user_name}**（《{d.comment.work_title[:12]}》）：{snippet}")
            lines.append("\n💡 **为您保留的高意向客户互动（建议及时回复）**：\n" + "\n".join(lead_lines))

        if summary.report_path:
            lines.append(f"\n📄 本地明细报表：`{summary.report_path.name}`")

        self._post_feishu_card("📊 抖音投流评论区自动巡检简报", "\n".join(lines), header_color=header_color)
