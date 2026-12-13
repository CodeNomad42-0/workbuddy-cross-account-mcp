#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟“当前登录账号 B，读取历史账号 A 会话”的跨账号场景测试。"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "server.py")
PYTHON = sys.executable or "/usr/bin/python3"

ACCOUNT_A = "aaaaaaaa-1111-4111-8111-111111111111"
ACCOUNT_B = "bbbbbbbb-2222-4222-8222-222222222222"
SESSION_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
SESSION_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def make_fixture():
    home = tempfile.mkdtemp(prefix="wb-cross-account-")
    os.makedirs(os.path.join(home, "storage", "user-%s-personal" % ACCOUNT_A))
    os.makedirs(os.path.join(home, "storage", "user-%s-personal" % ACCOUNT_B))
    os.makedirs(os.path.join(home, "user-%s-personal" % ACCOUNT_A))
    os.makedirs(os.path.join(home, "user-%s-personal" % ACCOUNT_B))
    os.makedirs(os.path.join(home, "memory"))
    with open(os.path.join(home, "memory", "%s_memory.md" % ACCOUNT_A), "w", encoding="utf-8") as fh:
        fh.write("# 账号 A 的记忆\n\n- 偏好：先给结论\n")

    conn = sqlite3.connect(os.path.join(home, "workbuddy.db"))
    conn.execute(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            cwd TEXT NOT NULL,
            user_id TEXT NOT NULL,
            title TEXT,
            custom_title TEXT,
            status TEXT NOT NULL DEFAULT 'Completed',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            last_activity_at INTEGER,
            deleted_at INTEGER,
            is_playground INTEGER NOT NULL DEFAULT 0,
            transport TEXT NOT NULL DEFAULT 'local',
            conversation_origin TEXT,
            space_id TEXT,
            project_id TEXT
        )
        """
    )
    now = int(time.time() * 1000)
    conn.execute(
        "INSERT INTO sessions (id,cwd,user_id,title,status,created_at,updated_at,last_activity_at,is_playground,transport) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            SESSION_A,
            "/Users/test/old-workspace",
            ACCOUNT_A,
            "账号 A 的旧会话",
            "completed",
            now - 86400000,
            now - 3600000,
            now - 3600000,
            0,
            "local",
        ),
    )
    conn.execute(
        "INSERT INTO sessions (id,cwd,user_id,title,status,created_at,updated_at,last_activity_at,is_playground,transport) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            SESSION_B,
            "/Users/test/new-workspace",
            ACCOUNT_B,
            "账号 B 的当前会话",
            "completed",
            now - 60000,
            now,
            now,
            0,
            "local",
        ),
    )
    conn.commit()
    conn.close()

    def transcript(path, session_id, cwd, title, user_text, assistant_text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        records = [
            {"type": "session-meta", "id": session_id + "-meta", "sessionId": session_id, "timestamp": now},
            {
                "type": "message",
                "id": session_id + "-user",
                "timestamp": now,
                "role": "user",
                "sessionId": session_id,
                "cwd": cwd,
                "content": [
                    {
                        "type": "input_text",
                        "text": '<system-reminder data-role="user-context">注入上下文</system-reminder>'
                        "<user_query>%s</user_query>" % user_text,
                    }
                ],
            },
            {
                "type": "message",
                "id": session_id + "-assistant",
                "timestamp": now + 1000,
                "role": "assistant",
                "sessionId": session_id,
                "cwd": cwd,
                "content": [{"type": "output_text", "text": assistant_text}],
            },
            {"type": "ai-title", "timestamp": now + 2000, "aiTitle": title, "sessionId": session_id, "cwd": cwd},
        ]
        with open(path, "w", encoding="utf-8") as fh:
            for record in records:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    transcript(
        os.path.join(home, "projects", "Users-test-old-workspace", SESSION_A + ".jsonl"),
        SESSION_A,
        "/Users/test/old-workspace",
        "账号 A 的旧会话",
        "请记住账号 A 的结论：优先使用本地数据。",
        "账号 A 的结论已经写入 MEMORY。",
    )
    transcript(
        os.path.join(home, "projects", "Users-test-new-workspace", SESSION_B + ".jsonl"),
        SESSION_B,
        "/Users/test/new-workspace",
        "账号 B 的当前会话",
        "账号 B 当前正在做的事。",
        "账号 B 的回复。",
    )

    auth_path = os.path.join(home, "auth.json")
    with open(auth_path, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "account": {"uid": ACCOUNT_B, "type": "personal", "nickname": "账号B"},
                "accounts": [
                    {"uid": ACCOUNT_B, "type": "personal", "nickname": "账号B"}
                ],
            },
            fh,
            ensure_ascii=False,
        )
    os.makedirs(os.path.join(home, "logs", "2026-12-13"))
    with open(os.path.join(home, "logs", "2026-12-13", "session.log"), "w", encoding="utf-8") as fh:
        fh.write(
            'report payload={"userId":"%s","username":"账号A"}\n'
            'report payload={"userId":"%s","username":"账号B"}\n' % (ACCOUNT_A, ACCOUNT_B)
        )
    return home, auth_path


def start_server(home, auth_path):
    return subprocess.Popen(
        [PYTHON, SERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=ROOT,
        env=dict(
            os.environ,
            WORKBUDDY_HOME=home,
            WB_AUTH_FILE=auth_path,
            PYTHONUNBUFFERED="1",
        ),
    )


def read_response(proc, timeout=30):
    import select

    ready, _, _ = select.select([proc.stdout], [], [], timeout)
    if not ready:
        raise AssertionError("等待响应超时")
    line = proc.stdout.readline()
    if not line:
        raise AssertionError("服务端退出：%s" % proc.stderr.read().decode("utf-8", "replace")[-2000:])
    return json.loads(line.decode("utf-8"))


def main():
    home, auth_path = make_fixture()
    proc = start_server(home, auth_path)
    try:
        proc.stdin.write(
            (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05"},
                    }
                )
                + "\n"
            ).encode("utf-8")
        )
        proc.stdin.flush()
        read_response(proc)

        def call(request_id, name, arguments):
            proc.stdin.write(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "method": "tools/call",
                            "params": {"name": name, "arguments": arguments},
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")
            )
            proc.stdin.flush()
            data = read_response(proc)
            result = data["result"]
            text = "\n".join(
                item.get("text", "") for item in result.get("content", []) if item.get("type") == "text"
            )
            return text, result.get("isError", False)

        accounts, error = call(2, "wb_list_accounts", {})
        assert not error, accounts
        assert "账号A" in accounts and "账号B" in accounts, accounts
        assert "是 | 1 | 1" in accounts.split("账号B")[1], "当前账号应标记为账号B"
        print("PASS 当前账号 B 能同时看到 A、B 两个账号")

        sessions_a, error = call(3, "wb_list_conversations", {"account": ACCOUNT_A})
        assert not error, sessions_a
        assert SESSION_A in sessions_a and "账号 A 的旧会话" in sessions_a, sessions_a
        assert SESSION_B not in sessions_a, "账号过滤串号"
        print("PASS 用 UID 查询历史账号 A 的会话列表")

        sessions_b, error = call(4, "wb_list_conversations", {"account": "current"})
        assert not error, sessions_b
        assert SESSION_B in sessions_b and SESSION_A not in sessions_b, sessions_b
        print("PASS account=current 只返回当前账号 B 的会话")

        read_a, error = call(5, "wb_read_conversation", {"session_id": SESSION_A})
        assert not error, read_a
        assert "请记住账号 A 的结论" in read_a, read_a
        assert "账号 A 的结论已经写入 MEMORY" in read_a, read_a
        assert "注入上下文" not in read_a, "未清理注入上下文"
        print("PASS 当前登录 B 时读取账号 A 的会话正文")

        search_a, error = call(6, "wb_search_conversations", {"query": "本地数据"})
        assert not error, search_a
        assert SESSION_A in search_a, search_a
        print("PASS 跨账号全文搜索")

        migrate_a, error = call(7, "wb_migrate_conversation", {"session_id": SESSION_A})
        assert not error, migrate_a
        assert "跨账号会话迁移包" in migrate_a and "账号A" in migrate_a, migrate_a
        print("PASS 生成账号 A 的迁移包")

        context_a, error = call(8, "wb_get_account_context", {"account": ACCOUNT_A})
        assert not error, context_a
        assert "账号 A 的记忆" in context_a, context_a
        print("PASS 读取历史账号 A 的记忆")

        print("\n跨账号场景测试全部通过。")
    finally:
        try:
            proc.stdin.close()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main()
