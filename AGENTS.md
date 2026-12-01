# AGENTS.md

## 项目范围

本仓库提供 Windows 10/11 上微信 4.x 桌面客户端的 Python 自动化库和命令行工具。包名为 `wechatauto-replica`，导入名为 `wechatauto`。项目要求 Python 3.9+，读取 64 位微信进程时使用 64 位 Python。

库内涉及消息查询、监听和媒体定位的会话参数使用 `username`，例如 `wxid_*`、`xxx@chatroom` 和 `filehelper`。通过 `db.search_contact()` 或 `db.group_name_to_id()` 将显示名转换为标识。CLI 在 `cli.py` 的 `resolve_chat()` 中处理面向用户的名称解析。

## 安装与验证

在仓库根目录用 PowerShell 运行。已有 `.venv` 时可跳过创建步骤。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m wechatauto --version
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

- 需要拼音输入法回退时，使用 `pip install -e '.[guia]'` 安装可选依赖。OCR 依赖由 `pyproject.toml` 按 Python 版本选择，3.9/3.10 使用 `winsdk`，3.11+ 使用 `winrt-*`。
- 无参数运行 `python -m wechatauto` 可打开交互菜单。安装后的 `wechatauto` 命令和模块入口均调用 `wechatauto.cli:main`。
- 本地单测使用标准库 `unittest`，覆盖纯逻辑和模拟界面，运行时无需登录微信。修改聊天机器人示例时，可运行 `python -m unittest discover -s examples/chatbot/tests -v`。
- 端到端读取验证需要已登录的微信。用 `python -m wechatauto sessions --limit 5` 验证会话读取，或运行 `python -m wechatauto.demo_db` 查看交互示例。媒体和朋友圈示例分别可用 `python -m wechatauto.demo_media --list` 和 `python -m wechatauto.demo_moments_download --list` 验证列表读取。
- 发送、朋友圈互动及通过界面保存原图需要解锁且可见的桌面。常规冒烟验证优先使用只读命令。密钥读取异常时，使用 `python -m wechatauto.diagnose_keys` 在本机排查，分享诊断结果前先移除账号信息、本机路径和密钥材料。

## 模块职责

- `db.py` 的 `WeChatDB` 负责本地 SQLCipher 4 数据库读取、WAL 合并和跨分片查询。`media.py` 的 `MediaDownloader` 负责媒体定位和导出，部分原图保存走界面。`moment.py` 的 `MomentDB` 读取 `sns.db`。
- `wx.py` 的 `WeChat` 和 `Chat` 封装读取与交互。`guia.py` 使用比例坐标、WinRT OCR 和剪贴板输入。`uia_driver.py` 负责激活并操作微信的 Qt UI Automation 控件树。
- 消息监听实现位于 `wechatauto.db.Listener`。每个会话独立处理回调，按 `sort_seq` 推进水位，并保留回调失败重试语义。`wechatauto.wx.Listener` 是兼容用的抽象基类。
- 朋友圈点赞和评论经 `WeChat.Moment` 走 UIA，控件树不可用时该属性为 `None`。发朋友圈功能已经移除。

## 修改时保留的行为

- 项目沟通、模块文档字符串和代码注释使用中文，公开 API 沿用现有英文命名。
- `real_sender_id` 使用消息所在 `message_N.db` 分片的 `Name2Id` 解析成 `sender_username`。同一账号在不同分片中的行号可以不同。判断发送方时用解析后的标识，避免依赖固定行号或 `message_resource.db` 的 `SenderName2Id`。消息类型映射见 `db.MSG_TYPE_NAMES`。
- 修改数据库解密或 WAL 合并逻辑时递增 `db.STAMP_VERSION`，让旧解密快照失效。保留 WAL 帧与当前 WAL 头的 salt 校验、`migrate\unspportmsg.db` 跳过规则，以及使用 `zstandard` 解码长文本的路径。
- 修复 OCR 或 DPI 布局漂移时，使用 `guia.py` 的 `_update_layout()`、`*_RATIO` 或重新校准。避免引入固定像素偏移，不要恢复已移除的 `desktop_available()` 白像素检测。
- 发布时同步 `pyproject.toml` 的 `project.version`、`wechatauto/__init__.py` 的 `__version__`，以及 `README.md`、`README.zh-CN.md`、`README_pypi.md` 的版本和变更日志。

## 本地状态

- 默认工作目录为 `%TEMP%\wechatauto_db\<account>\`，其中 `keys.json` 是数据库密钥缓存，`image_keys.json` 保存已找到的图片密钥，`listener_watermark.json` 保存消费水位。
- 数据库密钥另存于 `%LOCALAPPDATA%\wechatauto_keys\<account>.json`，可用 `WECHATAUTO_KEYS_DIR` 指定优先目录。有效密钥可跨运行复用，因此清理解密快照一般只需处理对应账号的解密 `.db` 和 `.stamp`，请先确认路径属于临时工作目录。
- OCR 校准配置位于 `~/.wechatauto/layout-<machine>.json`。可通过 `WeChatGUI(calibrate=True)` 重新校准。
- 密钥文件、解密快照、聊天内容和账号信息保留在本机，避免写入仓库或共享日志。

使用示例和完整接口说明见 [GUIDE.md](GUIDE.md) 和 [README.zh-CN.md](README.zh-CN.md)。
