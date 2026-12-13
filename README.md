# WorkBuddy 跨账号 MCP

> 在当前账号的 WorkBuddy 对话里，直接读取这台电脑上**其他账号**留下的会话、记忆与自动化，并把内容迁移进当前对话。
>
> An MCP (Model Context Protocol) stdio server that reads WorkBuddy conversations left by **other accounts on this machine**, so the current account can search, read, export and migrate them into the current chat.

[![test](https://github.com/CodeNomad42-0/workbuddy-cross-account-mcp/actions/workflows/test.yml/badge.svg)](https://github.com/CodeNomad42-0/workbuddy-cross-account-mcp/actions/workflows/test.yml)
![python](https://img.shields.io/badge/python-3.9%2B-blue)
![deps](https://img.shields.io/badge/dependencies-none-brightgreen)
![license](https://img.shields.io/badge/license-MIT-green)

---

## 它解决什么问题

WorkBuddy 在本机会为每个账号分别保存会话索引和转录文件，但界面只展示**当前登录账号**的内容。切换账号后，旧账号的历史会话在 UI 里就“消失”了。

这个 MCP 做三件事：

1. **发现**：列出这台机器上留下过数据的全部账号（含当前账号与历史账号）及其数据证据。
2. **读取**：跨账号列出、读取、全文搜索历史会话。
3. **迁移**：把旧会话整理成结构化的「跨账号会话迁移包」，直接作为当前对话上下文；也可导出 Markdown 落盘。

全程**只读**：不联网、不写 WorkBuddy 数据、不读取也不输出任何 token。

## 数据来源

| 来源 | 路径 | 用途 |
| --- | --- | --- |
| 会话数据库 | `~/.workbuddy/workbuddy.db` → `sessions` 表 | 会话 ID、标题、所属 `user_id`、工作区、更新时间 |
| 会话转录 | `~/.workbuddy/projects/**/<sessionId>.jsonl` | 消息正文、工具调用、模型思考 |
| 记忆文件 | `~/.workbuddy/memory/<uid>_memory.md` | 账号长期偏好 |
| 账号目录与日志 | `~/.workbuddy/user-<uid>-*`、`~/.workbuddy/logs/**` | 昵称、账号类型等线索 |

数据库以 `mode=ro` 只读方式打开；转录文件仅做解析，不做任何写回。

## 安装

### 方式一：下载 ZIP（最简单）

1. 点此直接下载源码包：[workbuddy-cross-account-mcp-v1.0.0.zip](https://github.com/CodeNomad42-0/workbuddy-cross-account-mcp/archive/refs/tags/v1.0.0.zip)，或在 [Releases](https://github.com/CodeNomad42-0/workbuddy-cross-account-mcp/releases) 页面下载附件，然后解压到任意固定目录，例如 `~/mcp/workbuddy-cross-account-mcp`。
2. 运行安装脚本，把 MCP 注册进 `~/.workbuddy/mcp.json`：

```bash
cd ~/mcp/workbuddy-cross-account-mcp
python3 install.py
```

3. 重启 WorkBuddy（或等待其自动重载 MCP）。首次调用工具出现授权提示时选择允许。

### 方式二：git clone

```bash
git clone https://github.com/CodeNomad42-0/workbuddy-cross-account-mcp.git
cd workbuddy-cross-account-mcp
python3 install.py
```

### 方式三：手动写配置

把 [mcp.json.example](mcp.json.example) 中的路径改成实际解压路径，然后合并进 `~/.workbuddy/mcp.json`：

```json
{
  "mcpServers": {
    "workbuddy-cross-account": {
      "transport": "stdio",
      "command": "/usr/bin/python3",
      "args": ["/Users/you/mcp/workbuddy-cross-account-mcp/server.py"],
      "env": { "PYTHONUNBUFFERED": "1" }
    }
  }
}
```

> 安装脚本会先备份已有 `mcp.json`，再原子写入；卸载用 `python3 install.py --remove`。

### 环境要求

- macOS（WorkBuddy 桌面端数据目录约定）
- Python 3.9+，**仅标准库，无需 pip install**
- 至少在本机登录过一次 WorkBuddy（这样才能有数据可读）

## 工具

| 工具 | 说明 |
| --- | --- |
| `wb_list_accounts` | 列出本机所有留下数据的账号：昵称、UID、类型、会话数、本地转录数、最近活动、是否当前登录 |
| `wb_list_conversations` | 按账号 / 关键词列出会话，支持排序、归档、孤立转录、无正文云端会话开关 |
| `wb_read_conversation` | 读取会话正文（Markdown），支持 `summary`/`full`、工具调用、思考内容、`max_chars` 分页 |
| `wb_search_conversations` | 跨账号全文搜索标题与正文，返回命中片段与计数 |
| `wb_migrate_conversation` | **首选迁移工具**：生成「跨账号会话迁移包」（目标、过程、关键操作、涉及文件、最后状态） |
| `wb_export_conversation` | 将会话导出为 Markdown 文件，默认写到 `~/WorkBuddy/跨账号迁移` |
| `wb_get_account_context` | 读取指定账号的记忆文件、身份资料与自动化列表 |

所有工具的输入 schema 都带 `additionalProperties: false`，只接受声明过的参数。

## 使用示例

在当前账号的对话里直接说：

```text
先看看这台电脑登录过哪些 WorkBuddy 账号。
```

```text
把「旧账号」里关于迁移方案的会话迁移到当前对话。
```

```text
跨账号搜索一下「迁移方案」，找到后读取最相关的那条。
```

典型调用链：

```text
wb_list_accounts
  → wb_list_conversations(account="<uid>", query="迁移方案")
    → wb_read_conversation(session_id="<id>", mode="summary")
      → wb_migrate_conversation(session_id="<id>", max_chars=18000)
        →（迁移包内容直接进入当前对话）
```

## 测试

```bash
# 自包含跨账号场景（fixture，可在 CI 跑）
python3 tests/test_cross_account.py

# 真实本机数据端到端协议测试（需要本机有 WorkBuddy 数据）
python3 tests/test_mcp.py
```

`tests/test_mcp.py` 依赖真实账号与固定会话，属于本机验收测试；CI 只跑前者与语法编译。

## 安全与隐私

- **只读**：数据库 `mode=ro`，转录文件只解析；唯一写操作是 `wb_export_conversation` 导出 Markdown。
- **不联网**：没有任何网络请求。
- **不碰凭证**：不读取、不返回 WorkBuddy 的 token / 登录态；输出中的 `Bearer`、`token=`、`password=` 等会被脱敏。
- **参数脱敏**：工具调用参数中命中 `token`、`secret`、`password`、`cookie`、`api_key` 等键名时不会进入渲染内容。
- **注入清理**：读取正文时会剥离 `<system-reminder>` 注入上下文，只保留用户真实输入。
- **本机边界**：所有数据都来自本机文件系统，不会上传到任何地方；但 MCP 返回的内容会进入当前对话上下文，请自行判断是否包含敏感信息。

## 已知限制

- 只适用 **macOS + WorkBuddy 桌面端**，数据布局随官方版本变化时可能失效。
- 云端会话（`transport=cloud`）通常只有元数据，正文需要该账号登录时留下过本地转录。
- 会话删除后数据库记录消失，但残留的孤立转录仍可能被列出（`include_orphans` 控制）。
- 迁移包是**摘要式**重建，不保证与原会话逐字一致；需要原文时请用 `wb_read_conversation` 或导出 Markdown。
- 昵称来自本机日志与账号文件启发式解析，个别历史账号可能只有 UID。

## 目录结构

```text
workbuddy-cross-account-mcp/
├── server.py              # MCP stdio 服务与 7 个工具定义
├── wbstore.py             # 数据层：账号发现、会话索引、转录解析、搜索/迁移/导出
├── install.py             # 写入 ~/.workbuddy/mcp.json（含备份与卸载）
├── mcp.json.example       # 手动配置示例
├── pyproject.toml         # 元数据（无第三方依赖）
├── tests/
│   ├── test_cross_account.py   # 自包含跨账号场景（CI）
│   └── test_mcp.py             # 真实本机数据验收
├── .github/workflows/test.yml  # CI：py_compile + fixture 测试
├── LICENSE
└── README.md
```

## 常见问题

**Q：安装后工具没出现？**
A：重启 WorkBuddy；确认 `~/.workbuddy/mcp.json` 中 `args` 是 `server.py` 的绝对路径，且 `python3 <server.py>` 能正常启动。

**Q：只看到当前账号？**
A：说明本机没有其他账号的本地转录。换账号登录一次 WorkBuddy 并产生对话后再试。

**Q：读取返回“错误：找不到会话”？**
A：会话 ID 可能已被删除或属于云端且无本地正文，先用 `wb_search_conversations` 关键词定位。

**Q：调试日志？**
A：设置环境变量 `WB_MCP_DEBUG=1`，服务端会把异常栈打到 stderr。

## English Summary

`workbuddy-cross-account-mcp` is a dependency-free Python stdio MCP server that reads local WorkBuddy data (`~/.workbuddy/workbuddy.db` and `projects/**/*.jsonl`) to expose conversations belonging to **other accounts on the same machine**. It offers seven tools: list accounts, list/read/search conversations, migrate a conversation into the current chat, export to Markdown, and read an account's memory/profile. Read-only by design: no network access, no credential access, and sensitive parameters are redacted. MIT licensed.

## License

[MIT](LICENSE) © 2026 CodeNomad42-0
