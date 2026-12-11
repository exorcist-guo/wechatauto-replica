# 飞车财务 Agent

为已配置的供应商微信群建立独立财务收件箱，供后续抽取、复核和 TMS 飞车对账模块使用。开发阶段和验收标准见 [开发方案](开发方案.md)。

## 运行

当前实现只用 Python 标准库。从仓库根目录用 PowerShell 进入子项目。

```powershell
Set-Location .\wechat-finance-agent
```

首次配置时，将 `config/suppliers.example.json` 复制为 `config/suppliers.json`，再填写供应商名称和准确的微信群名。实际映射由 Git 忽略。已有财务库时沿用其供应商代码。

在子项目目录运行：

```powershell
py -3.11 -m finance_agent sync
py -3.11 -m finance_agent status
py -3.11 -m finance_agent drafts
py -3.11 -m unittest discover -s tests -v
```

默认从 `%LOCALAPPDATA%\wechatauto_sync\messages.sqlite3` 只读导入，独立财务库写入 `%LOCALAPPDATA%\wechat_finance_agent\finance.sqlite3`。可在子命令前传 `--database` 选择财务库，在 `sync` 后传 `--source` 选择消息来源。

## 首个模型接口

首个适配器使用兼容 Chat Completions 的 JSON 接口。通过环境变量设置 `FINANCE_AI_BASE_URL`、`FINANCE_AI_API_KEY` 和 `FINANCE_AI_MODEL`，然后运行 `py -3.11 -m finance_agent extract --batches 2`。当前抽取文本和可解析的引用卡片，其他消息类型留在收件箱供后续处理。草稿同时保留原采集库的消息 ID。

每批最多抽取同一供应商的 20 条新消息，单次模型请求默认超时 300 秒。命令行可通过 `extract --batch-size` 和 `--timeout` 临时调整。生产环境使用 HTTPS。远程 HTTP 的试跑命令可加 `--allow-insecure-http`。

## 本机每小时任务

Windows 任务计划程序中的 `WeChatFinanceAgentHourly` 在登录用户的会话中每小时整点执行，以子项目为工作目录，通过 `pythonw.exe -m finance_agent.hourly` 后台运行。任务先导入 `config/suppliers.json` 绑定的会话，再分批抽取。每批成功后保存草稿和处理进度，失败的批次留待下次重试。

任务使用上文的三个模型环境变量，或读取当前 Windows 用户通过 DPAPI 加密的 `%LOCALAPPDATA%\wechat_finance_agent\model.dpapi`。可用 `Get-ScheduledTaskInfo WeChatFinanceAgentHourly` 查看最近一次退出码和下次执行时间。每轮新增、处理和生成线索的数量记录在同目录的 `hourly.log`。

### 如何核对模型结果

每次请求包含同一供应商的本批消息和最近 8 条可分析的历史消息。出现单号、引用或者改期等续话时，Agent 还会在该群中回查更早的原文。同一场次可能有多个订单，日期和时间相符只提供候选。没有单号或引用的续话最多检索最近三天的 240 条历史消息，每条新消息最多附三条候选。

事件须由本批发言触发。引用内容用于解释原单，金额、人数等字段保留可核对的逐字原文。付款或退款截图只作为待核对的材料，提到凭证时会附上同一发送者前后两分钟的候选图片 ID。财务可以通过草稿详情里的微信档案 ID 核对候选原文和附件。

验证时，`python -m unittest discover -s tests -v` 使用本地合成数据；`python -m finance_agent.evaluate` 使用配置的真实模型分析有预期结果的合成案例，经过与每小时任务相同的检索、校验和保存流程，在内存库中比较结果。
