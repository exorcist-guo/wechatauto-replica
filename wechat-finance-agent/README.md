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

每次模型请求默认超时 180 秒，可通过 `extract --timeout` 临时调整。生产环境使用 HTTPS。远程 HTTP 的试跑命令可加 `--allow-insecure-http`。
