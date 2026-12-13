#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 跨账号 MCP 服务（stdio）。

只读扫描本机 WorkBuddy 数据，把其他账号的历史会话内容读取/搜索/迁移到当前对话。
不访问网络、不读取或输出任何 token。
"""

import json
import os
import sys
import traceback

from wbstore import WorkBuddyStore, clip

SERVER_NAME = "workbuddy-cross-account"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}

INSTRUCTIONS = """本 MCP 只读扫描本机 WorkBuddy 数据，用于跨账号迁移历史会话。
典型流程：
1. wb_list_accounts 查看本机登录过的账号；
2. wb_list_conversations 选择会话（可按账号/关键词过滤）；
3. wb_read_conversation 读取完整转录，或 wb_migrate_conversation 生成迁移包；
4. 迁移包返回后，直接把它作为当前对话上下文使用，不要要求用户重新登录旧账号；
5. 需要落盘时用 wb_export_conversation 导出 Markdown 到当前工作区。
注意：云端会话（transport=cloud）通常只有元数据，正文需要该账号登录时才有本地转录。
"""

STORE = None


def get_store():
    global STORE
    if STORE is None:
        STORE = WorkBuddyStore()
    return STORE


def _schema(properties=None, required=None):
    schema = {"type": "object", "properties": properties or {}}
    if required:
        schema["required"] = required
    schema["additionalProperties"] = False
    return schema


TOOLS = [
    {
        "name": "wb_list_accounts",
        "description": (
            "列出本机所有登录过或留下数据的 WorkBuddy 账号（含当前账号与其他历史账号），"
            "返回昵称、UID、类型、会话数、本地转录数、最近活动时间和数据证据。"
            "当用户问“这台电脑登录过哪些账号”或需要跨账号迁移时先调用。"
        ),
        "inputSchema": _schema(),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "wb_list_conversations",
        "description": (
            "列出本机 WorkBuddy 会话。可按账号、标题/工作区关键词过滤，返回会话 ID、标题、"
            "所属账号、更新时间、是否有本地转录、文件大小和工作区。"
            "默认包含本地转录但没有数据库记录的旧会话。"
        ),
        "inputSchema": _schema(
            {
                "account": {
                    "type": "string",
                    "description": "账号 UID、昵称、current 或 all。默认 all。",
                    "default": "all",
                },
                "query": {
                    "type": "string",
                    "description": "可选，按标题/工作区/空间名过滤的关键词。",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回数量，默认 30，最大 500。",
                    "default": 30,
                    "minimum": 1,
                    "maximum": 500,
                },
                "include_archived": {
                    "type": "boolean",
                    "description": "是否包含已归档会话，默认 false。",
                    "default": False,
                },
                "include_orphans": {
                    "type": "boolean",
                    "description": "是否包含没有数据库记录的旧转录，默认 true。",
                    "default": True,
                },
                "include_without_transcript": {
                    "type": "boolean",
                    "description": "是否包含没有本地正文的云端会话，默认 true。",
                    "default": True,
                },
                "sort": {
                    "type": "string",
                    "enum": ["recent", "oldest", "title"],
                    "description": "排序方式，默认 recent。",
                    "default": "recent",
                },
            }
        ),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "wb_read_conversation",
        "description": (
            "读取指定会话的本地转录正文，按消息/工具调用渲染为 Markdown。"
            "默认只读消息正文，可用 include_tool_calls 展开工具调用和结果。"
            "内容过长时返回 cursor，下一次带上 cursor 继续读取。"
        ),
        "inputSchema": _schema(
            {
                "session_id": {"type": "string", "description": "会话 ID。"},
                "account": {
                    "type": "string",
                    "description": "可选账号过滤（UID/昵称/current/all），默认 all。",
                    "default": "all",
                },
                "mode": {
                    "type": "string",
                    "enum": ["summary", "full"],
                    "description": "summary 压缩长消息，full 保留原文，默认 summary。",
                    "default": "summary",
                },
                "include_tool_calls": {
                    "type": "boolean",
                    "description": "是否包含工具调用与结果，默认 false。",
                    "default": False,
                },
                "include_reasoning": {
                    "type": "boolean",
                    "description": "是否包含模型思考内容，默认 false。",
                    "default": False,
                },
                "max_chars": {
                    "type": "integer",
                    "description": "本次返回的最大字符数，默认 18000。",
                    "default": 18000,
                    "minimum": 2000,
                    "maximum": 120000,
                },
                "cursor": {
                    "type": "integer",
                    "description": "分页游标，默认 0。",
                    "default": 0,
                    "minimum": 0,
                },
            },
            ["session_id"],
        ),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "wb_search_conversations",
        "description": (
            "跨账号全文搜索本机 WorkBuddy 会话（标题+消息正文），返回会话、角色、"
            "命中片段和匹配数量。适合先搜到相关旧会话，再读取或迁移。"
        ),
        "inputSchema": _schema(
            {
                "query": {"type": "string", "description": "搜索关键词。"},
                "account": {
                    "type": "string",
                    "description": "账号 UID、昵称、current 或 all。默认 all。",
                    "default": "all",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回片段数量，默认 20，最大 100。",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 100,
                },
                "include_tools": {
                    "type": "boolean",
                    "description": "是否搜索工具调用与结果，默认 false。",
                    "default": False,
                },
            },
            ["query"],
        ),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "wb_migrate_conversation",
        "description": (
            "把指定历史会话整理成“跨账号会话迁移包”：包含用户目标、处理过程、关键操作、"
            "涉及的本机文件和最后状态。返回内容可直接作为当前对话上下文使用，"
            "这是把旧账号内容迁移到当前对话的首选工具。"
        ),
        "inputSchema": _schema(
            {
                "session_id": {"type": "string", "description": "要迁移的会话 ID。"},
                "account": {
                    "type": "string",
                    "description": "可选账号过滤（UID/昵称/current/all），默认 all。",
                    "default": "all",
                },
                "focus": {
                    "type": "string",
                    "description": "可选，只保留与该关键词相关的消息及上下文。",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "迁移包最大字符数，默认 18000。",
                    "default": 18000,
                    "minimum": 2000,
                    "maximum": 120000,
                },
                "include_tool_calls": {
                    "type": "boolean",
                    "description": "是否包含关键工具操作，默认 true。",
                    "default": True,
                },
            },
            ["session_id"],
        ),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "wb_export_conversation",
        "description": (
            "把指定会话完整导出为 Markdown 文件，默认写到 ~/WorkBuddy/跨账号迁移，"
            "也可传入当前工作区目录。返回绝对路径、文件大小和会话信息。"
        ),
        "inputSchema": _schema(
            {
                "session_id": {"type": "string", "description": "会话 ID。"},
                "output_dir": {
                    "type": "string",
                    "description": "输出目录的绝对路径；建议传当前工作区目录。",
                },
                "mode": {
                    "type": "string",
                    "enum": ["summary", "full"],
                    "description": "导出详细程度，默认 full。",
                    "default": "full",
                },
                "include_tool_calls": {
                    "type": "boolean",
                    "description": "是否包含工具调用与结果，默认 true。",
                    "default": True,
                },
                "include_reasoning": {
                    "type": "boolean",
                    "description": "是否包含模型思考内容，默认 false。",
                    "default": False,
                },
                "filename": {
                    "type": "string",
                    "description": "可选文件名，必须以 .md 结尾。",
                },
            },
            ["session_id"],
        ),
        "annotations": {"readOnlyHint": False, "openWorldHint": False},
    },
    {
        "name": "wb_get_account_context",
        "description": (
            "读取某个账号的记忆文件、身份/用户资料和自动化列表，用于跨账号迁移时带上"
            "该账号的长期偏好与工作流。可使用 account=current 读取当前账号。"
        ),
        "inputSchema": _schema(
            {
                "account": {
                    "type": "string",
                    "description": "账号 UID、昵称或 current。",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "最大字符数，默认 20000。",
                    "default": 20000,
                    "minimum": 2000,
                    "maximum": 120000,
                },
            },
            ["account"],
        ),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]


def _text_result(text, is_error=False):
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def _error(message):
    return _text_result("错误：%s" % message, is_error=True)


def _as_int(value, default, minimum=None, maximum=None):
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    if minimum is not None:
        number = max(minimum, number)
    if maximum is not None:
        number = min(maximum, number)
    return number


def _as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def call_tool(name, arguments):
    store = get_store()
    arguments = arguments or {}

    if name == "wb_list_accounts":
        return _text_result(store.render_accounts(store.accounts()))

    if name == "wb_list_conversations":
        account = arguments.get("account") or "all"
        limit = _as_int(arguments.get("limit"), 30, 1, 500)
        rows = store.sessions(
            account=account,
            query=arguments.get("query") or None,
            limit=limit,
            include_archived=_as_bool(arguments.get("include_archived"), False),
            include_orphans=_as_bool(arguments.get("include_orphans"), True),
            include_without_transcript=_as_bool(arguments.get("include_without_transcript"), True),
            sort=arguments.get("sort") or "recent",
        )
        if not rows:
            resolved = store.resolve_account(account)
            if account.lower() not in ("all", "*", "") and not resolved:
                return _error("找不到账号：%s。可先调用 wb_list_accounts 查看 UID/昵称。" % account)
        return _text_result(store.render_session_list(rows, account_label=account))

    if name == "wb_read_conversation":
        session_id = (arguments.get("session_id") or "").strip()
        if not session_id:
            return _error("缺少 session_id")
        conversation = store.conversation(session_id, account=arguments.get("account") or "all")
        if not conversation:
            return _error("找不到会话：%s" % session_id)
        if not conversation["has_transcript"]:
            return _text_result(
                "# %s\n\n该会话没有本地转录（可能只存在于云端），无法读取正文。\n"
                "会话 ID: `%s`\n账号: %s\n工作区: `%s`\n"
                % (
                    conversation["title"],
                    conversation["session_id"],
                    conversation["account"],
                    conversation["cwd"] or "-",
                )
            )
        text = store.render_conversation(
            conversation,
            mode=arguments.get("mode") or "summary",
            include_tool_calls=_as_bool(arguments.get("include_tool_calls"), False),
            include_reasoning=_as_bool(arguments.get("include_reasoning"), False),
            max_chars=_as_int(arguments.get("max_chars"), 18000, 2000, 120000),
            cursor=_as_int(arguments.get("cursor"), 0, 0),
        )
        return _text_result(text)

    if name == "wb_search_conversations":
        query = (arguments.get("query") or "").strip()
        if not query:
            return _error("缺少 query")
        account = arguments.get("account") or "all"
        results = store.search(
            query,
            account=account,
            limit=_as_int(arguments.get("limit"), 20, 1, 100),
            include_tools=_as_bool(arguments.get("include_tools"), False),
        )
        if not results and account.lower() not in ("all", "*", "") and not store.resolve_account(account):
            return _error("找不到账号：%s" % account)
        return _text_result(store.render_search(results, query))

    if name == "wb_migrate_conversation":
        session_id = (arguments.get("session_id") or "").strip()
        if not session_id:
            return _error("缺少 session_id")
        text = store.build_migration(
            session_id,
            focus=arguments.get("focus") or None,
            max_chars=_as_int(arguments.get("max_chars"), 18000, 2000, 120000),
            include_tool_calls=_as_bool(arguments.get("include_tool_calls"), True),
            account=arguments.get("account") or "all",
        )
        return _text_result(text)

    if name == "wb_export_conversation":
        session_id = (arguments.get("session_id") or "").strip()
        if not session_id:
            return _error("缺少 session_id")
        filename = arguments.get("filename")
        if filename and not str(filename).lower().endswith(".md"):
            return _error("filename 必须以 .md 结尾")
        result = store.export_markdown(
            session_id,
            output_dir=arguments.get("output_dir") or None,
            mode=arguments.get("mode") or "full",
            include_tool_calls=_as_bool(arguments.get("include_tool_calls"), True),
            include_reasoning=_as_bool(arguments.get("include_reasoning"), False),
            filename=filename,
        )
        message = (
            "已导出会话：\n"
            "- 文件：`%s`\n"
            "- 大小：%d 字节\n"
            "- 会话：%s (`%s`)\n"
            "- 源账号：%s (`%s`)\n"
            "可以直接在当前对话中引用该文件，或让 AI 读取后继续处理。"
            % (
                result["path"],
                result["bytes"],
                result["title"],
                result["session_id"],
                result["account"],
                result["uid"],
            )
        )
        return _text_result(message)

    if name == "wb_get_account_context":
        selector = (arguments.get("account") or "").strip()
        if not selector:
            return _error("缺少 account")
        resolved = store.resolve_account(selector)
        if not resolved:
            return _error("找不到账号：%s" % selector)
        if len(resolved) > 1:
            names = "、".join(
                "%s(`%s`)" % (item["nickname"] or "未命名", item["uid"]) for item in resolved
            )
            return _error("匹配到多个账号，请改用 UID：%s" % names)
        max_chars = _as_int(arguments.get("max_chars"), 20000, 2000, 120000)
        return _text_result(store.account_context(resolved[0]["uid"], max_chars=max_chars))

    return _error("未知工具：%s" % name)


def handle_request(payload):
    if not isinstance(payload, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request"},
        }
    method = payload.get("method")
    request_id = payload.get("id")
    params = payload.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    # JSON-RPC 通知没有 id，任何情况下都不回包。
    if "id" not in payload:
        return None
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": INSTRUCTIONS,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        try:
            result = call_tool(name, arguments)
        except Exception as exc:  # noqa: BLE001 - 返回给客户端而不是崩溃
            if os.environ.get("WB_MCP_DEBUG"):
                traceback.print_exc(file=sys.stderr)
            result = _error("%s: %s" % (type(exc).__name__, exc))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"resources": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"prompts": []}}
    if method == "logging/setLevel":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method and method.startswith("notifications/"):
        return None
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": "Method not found: %s" % method},
    }


def _iter_messages(stream):
    """同时支持 MCP 的 NDJSON 与 LSP 风格 Content-Length 分帧。"""
    while True:
        line = stream.readline()
        if not line:
            return
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            try:
                length = int(stripped.split(b":", 1)[1].strip())
            except (ValueError, IndexError):
                continue
            while True:
                header = stream.readline()
                if not header or header in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body:
                return
            yield body
        else:
            yield stripped


def send(payload):
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(data.encode("utf-8") + b"\n")
        buffer.flush()
    else:
        sys.stdout.write(data + "\n")
        sys.stdout.flush()


def main():
    if os.environ.get("WB_MCP_DEBUG"):
        print("[%s] started, home=%s" % (SERVER_NAME, os.environ.get("WORKBUDDY_HOME") or "~/.workbuddy"),
              file=sys.stderr)
    for raw in _iter_messages(sys.stdin.buffer):
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
            )
            continue
        if isinstance(payload, list):
            responses = []
            for item in payload:
                response = handle_request(item)
                if response is not None:
                    responses.append(response)
            if responses:
                send(responses)
            continue
        response = handle_request(payload)
        if response is not None:
            send(response)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
