---
name: douyin-comment-cleaner
description: >-
  Installs, configures, and launches the Douyin (抖音) Creator Center AI Comment
  Cleaner with a local visual web console on macOS and Windows. Use this skill
  when the user asks to deploy, install, configure, or start the Douyin comment
  cleaning tool (抖音投流评论清洗 / 抖音清评助手 / 清理短视频水军评论).
---

# 抖音投流评论区 AI 自动清洗助手 (Douyin Comment Cleaner Skill)

本 Skill 内置了完整的跨平台（macOS & Windows）抖音创作者中心评论自动巡检与 AI 智能防误删清洗系统及可视化运营网页后台。AI Agent 只需执行内置的一键部署脚本即可完成环境安装并拉起服务，使用者只需提供或填写业务配置参数即可使用。

---

## Agent 执行流程（请按顺序执行）

### 第 1 步：确认环境与收集可选初始参数

1. 检查本机 `python3`（macOS）或 `python`（Windows）版本需为 **Python 3.9+**（推荐电脑已安装正式版 Google Chrome 或 Microsoft Edge）。
2. 若用户在对话中尚未提供配置参数，用简短一句话询问用户：**是希望现在把参数发给你代填，还是直接先启动网页控制台自己在网页表单上填写？**（切勿强制拦截，若用户希望直接启动则立即进入第 2 步）：
   - **目标作品标题关键词**（可多个，填抖音视频标题中的前几个特征字即可）
   - **大模型中转站 API**（`base_url`、`api_key`、`model`，兼容任意 OpenAI `/v1/chat/completions` 接口）
   - **自动清洗频率与可执行时段**（默认每 `30` 分钟，每日 `08:00` ~ `23:59`）
   - **飞书群机器人 Webhook**（选填，`webhook_url` 与可选签名密钥 `secret`）

### 第 2 步：运行一键部署与启动脚本

使用当前 Skill 目录下的 [deploy_and_start.py](./scripts/deploy_and_start.py) 完成自动建虚拟环境、装依赖、写入配置并启动本地可视化后台（默认安装到用户主目录下的 `~/douyin-comment-cleaner`）：

- **macOS / Linux**：
  ```bash
  python3 "<SKILL_DIR>/scripts/deploy_and_start.py"
  ```
- **Windows**：
  ```powershell
  python "<SKILL_DIR>\scripts\deploy_and_start.py"
  ```

若用户提供了配置参数，可直接在启动命令中一并注入（无需手改 YAML）：

```bash
python3 "<SKILL_DIR>/scripts/deploy_and_start.py" \
  --work "投流视频标题关键词1" \
  --work "投流视频标题关键词2" \
  --interval 30 \
  --active-start "08:30" \
  --active-end "23:30" \
  --llm-base-url "https://your-relay.example.com/v1" \
  --llm-api-key "sk-xxxxxx" \
  --llm-model "gemini-2.5-flash" \
  --feishu-webhook "https://open.feishu.cn/open-apis/bot/v2/hook/xxxxxx"
```

### 第 3 步：验证服务就绪并告知用户网页操作三步

1. 确认脚本输出了已启动的控制台地址（默认 `http://127.0.0.1:18765`，若端口被占会自动顺延到 `18766`+）。
2. 若用户已提供中转站 API 或飞书配置，可在安装目录使用虚拟环境帮忙做连通性验证：
   ```bash
   ~/douyin-comment-cleaner/.venv/bin/python ~/douyin-comment-cleaner/main.py --test-llm
   ~/douyin-comment-cleaner/.venv/bin/python ~/douyin-comment-cleaner/main.py --test-feishu
   ```
3. 向用户简明告知后续在浏览器页面上的日常操作：
   - **首次扫码**：点击网页右上角 **「📱 扫码登录抖音」**，在弹出的本机正式版浏览器中用手机抖音扫码，进入创作者后台后等待 3 秒会自动保存凭证并关窗（长期有效，无需重复扫码）；
   - **试跑验收**：默认 **「🗑️ 删除评论功能开关」** 处于关闭保护态（只识别水贴生成记录，不真删评论），可先点 **「⚡ 立即清洗一次」** 查看识别结果；
   - **正式开启值守**：确认识别满意后，在网页顶部一键拨开 **「🗑️ 删除评论功能开关」** 与 **「⏱️ 定时自动巡检开关」** 即可全自动运行；
   - **后期零命令行启动**：以后电脑重启后，直接双击 `~/douyin-comment-cleaner/` 目录下的 `一键启动清评控制台_Mac.command`（Mac）或 `一键启动清评控制台_Win.bat`（Windows）即可一键拉起。

---

## 详细配置参考与排障指南

当用户询问具体某项配置含义、过滤词库调优、飞书机器人错误码（如 `19001` / `19021` / `19024`）或抖音页面兼容细节时，请阅读 [configuration-guide.md](./references/configuration-guide.md)。
