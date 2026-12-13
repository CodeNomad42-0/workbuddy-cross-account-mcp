#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 跨账号 MCP 的端到端协议测试（stdio，真实本机数据）。

不硬编码任何账号、UID 与会话 ID：全部从工具输出中动态发现，
因此在任何有 WorkBuddy 数据的机器上都能跑。
"""

import json
import os
import re
import select
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "server.py")
PYTHON = sys.executable or "/usr/bin/python3"

UID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

proc = subprocess.Popen(
    [PYTHON, SERVER],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    cwd=ROOT,
    env=dict(os.environ, PYTHONUNBUFFERED="1"),
)

counter = [0]


def send(payload):
    proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    proc.stdin.flush()


def request(method, params=None, timeout=60):
    counter[0] += 1
    request_id = counter[0]
    send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
    ready, _, _ = select.select([proc.stdout], [], [], timeout)
    if not ready:
        raise AssertionError("等待 %s 响应超时" % method)
    line = proc.stdout.readline()
    if not line:
        stderr = proc.stderr.read().decode("utf-8", "replace")
        raise AssertionError("服务端提前退出：%s" % stderr[-2000:])
    data = json.loads(line.decode("utf-8"))
    assert data.get("jsonrpc") == "2.0", data
    assert data.get("id") == request_id, data
    return data


def tool(name, arguments=None):
    data = request("tools/call", {"name": name, "arguments": arguments or {}})
    result = data["result"]
    text = "\n".join(
        item.get("text", "") for item in result.get("content", []) if item.get("type") == "text"
    )
    return text, result.get("isError", False)


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


def parse_table(text):
    """把工具输出里的 Markdown 表格解析成行字典列表。"""
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("| `"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split(" | ")]
        if len(cells) < 4:
            continue
        rows.append(cells)
    return rows


def parse_accounts(text):
    accounts = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("| ") or line.startswith("| ---") or line.startswith("| 账号"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split(" | ")]
        if len(cells) < 4:
            continue
        uid = cells[1].strip("`")
        if not UID_RE.fullmatch(uid) or uid == "unknown":
            continue
        accounts.append(
            {
                "nickname": cells[0],
                "uid": uid,
                "is_current": cells[3] == "是",
                "sessions": cells[4] if len(cells) > 4 else "",
                "transcripts": cells[5] if len(cells) > 5 else "",
            }
        )
    return accounts


def parse_sessions(text):
    sessions = []
    for cells in parse_table(text):
        session_id = cells[0].strip("`")
        if not UID_RE.fullmatch(session_id):
            continue
        sessions.append(
            {
                "session_id": session_id,
                "title": cells[1] if len(cells) > 1 else "",
                "readable": len(cells) > 4 and cells[4] == "是",
            }
        )
    return sessions


def main():
    started = time.time()
    init = request(
        "initialize",
        {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "test-harness", "version": "0"},
        },
    )
    assert_true(init["result"]["serverInfo"]["name"] == "workbuddy-cross-account", init)
    send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

    listed = request("tools/list")
    names = [item["name"] for item in listed["result"]["tools"]]
    expected = {
        "wb_list_accounts",
        "wb_list_conversations",
        "wb_read_conversation",
        "wb_search_conversations",
        "wb_migrate_conversation",
        "wb_export_conversation",
        "wb_get_account_context",
    }
    assert_true(expected.issubset(set(names)), "工具缺失：%s" % (expected - set(names)))
    print("PASS initialize / tools/list：%d 个工具" % len(names))

    accounts_text, is_error = tool("wb_list_accounts")
    assert_true(not is_error, accounts_text)
    assert_true("# WorkBuddy 本机账号" in accounts_text, "账号表头缺失")
    accounts = parse_accounts(accounts_text)
    if not accounts:
        print("SKIP 本机没有 WorkBuddy 账号数据，跳过后续真实数据用例")
        proc.stdin.close()
        proc.wait(timeout=10)
        return
    assert_true(any(item["is_current"] for item in accounts), "没有任何账号被标记为当前登录")
    print("PASS wb_list_accounts：发现 %d 个账号，含当前登录账号" % len(accounts))

    current = next((item for item in accounts if item["is_current"]), accounts[0])
    own_text, is_error = tool("wb_list_conversations", {"account": current["uid"], "limit": 10})
    assert_true(not is_error, own_text)
    assert_true("# WorkBuddy 会话列表" in own_text, "会话表头缺失")
    own_sessions = parse_sessions(own_text)
    print("PASS account 过滤：当前账号返回 %d 条会话" % len(own_sessions))

    candidate = None
    for item in accounts:
        text, is_error = tool("wb_list_conversations", {"account": item["uid"], "limit": 20})
        if is_error:
            continue
        for session in parse_sessions(text):
            if session["readable"]:
                candidate = session
                break
        if candidate:
            break
    if not candidate:
        print("SKIP 本机全部账号都没有可读的本地转录，跳过读取/搜索/迁移/导出用例")
        proc.stdin.close()
        proc.wait(timeout=10)
        return

    session_id = candidate["session_id"]
    read_text, is_error = tool("wb_read_conversation", {"session_id": session_id, "max_chars": 6000})
    assert_true(not is_error, read_text)
    assert_true(read_text.lstrip().startswith("#"), "读取结果缺少 Markdown 标题")
    assert_true("会话 ID" in read_text or session_id in read_text, "读取结果缺少会话信息")
    print("PASS wb_read_conversation：读取 %d 字符" % len(read_text))

    keyword = candidate["title"].replace("\\|", "|").strip()[:6] or "会话"
    search_text, is_error = tool("wb_search_conversations", {"query": keyword, "limit": 5})
    assert_true(not is_error, search_text)
    assert_true("# 搜索：" in search_text and "命中" in search_text, "搜索结果格式异常")
    print("PASS wb_search_conversations：关键词 %r 返回结果列表" % keyword)

    migrate_text, is_error = tool(
        "wb_migrate_conversation", {"session_id": session_id, "max_chars": 6000}
    )
    assert_true(not is_error, migrate_text)
    assert_true("跨账号会话迁移包" in migrate_text, "迁移包标题缺失")
    assert_true("用户目标与关键指令" in migrate_text, "迁移包结构缺失")
    assert_true(
        "迁移包结束" in migrate_text or "迁移包已按 max_chars 截断" in migrate_text,
        "迁移包缺少结束标记或截断提示",
    )
    print("PASS wb_migrate_conversation：生成 %d 字符迁移包" % len(migrate_text))

    temp_dir = tempfile.mkdtemp(prefix="wb-mcp-test-")
    export_text, is_error = tool(
        "wb_export_conversation",
        {"session_id": session_id, "output_dir": temp_dir, "include_tool_calls": False},
    )
    assert_true(not is_error, export_text)
    files = [name for name in os.listdir(temp_dir) if name.endswith(".md")]
    assert_true(files, "导出文件不存在")
    exported_path = os.path.join(temp_dir, files[0])
    content = open(exported_path, "r", encoding="utf-8").read()
    assert_true(len(content) > 100, "导出文件内容过短")
    print("PASS wb_export_conversation：%d 字节" % len(content.encode("utf-8")))

    context_text, is_error = tool(
        "wb_get_account_context", {"account": current["uid"], "max_chars": 4000}
    )
    assert_true(not is_error, context_text)
    assert_true("账号资料" in context_text, "账号资料标题缺失")
    assert_true("当前登录: 是" in context_text, "当前账号未标记为当前登录")
    print("PASS wb_get_account_context：读取当前账号资料")

    missing_text, is_error = tool("wb_read_conversation", {"session_id": "does-not-exist"})
    assert_true(is_error, "不存在的会话应返回错误")
    print("PASS 错误处理：不存在的会话")

    unknown_text, is_error = tool("wb_no_such_tool")
    assert_true(is_error, "未知工具应返回错误")
    print("PASS 错误处理：未知工具")

    proc.stdin.close()
    proc.wait(timeout=10)
    print("\n全部测试通过，用时 %.2fs" % (time.time() - started))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("\n测试失败：%s" % exc)
        try:
            proc.kill()
            stderr = proc.stderr.read().decode("utf-8", "replace")
            if stderr:
                print("服务端 stderr：\n%s" % stderr[-3000:])
        except Exception:
            pass
        raise
