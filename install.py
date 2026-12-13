#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 WorkBuddy 跨账号 MCP 注册到 ~/.workbuddy/mcp.json。"""

import argparse
import json
import os
import shutil
import sys
import time

ENTRY_NAME = "workbuddy-cross-account"
DESCRIPTION = "跨账号读取本机 WorkBuddy 历史账号的本地会话，并把内容迁移到当前对话"


def default_home():
    return os.path.abspath(os.path.expanduser(os.environ.get("WORKBUDDY_HOME") or "~/.workbuddy"))


def python_command():
    if os.path.exists("/usr/bin/python3"):
        return "/usr/bin/python3"
    return sys.executable or "python3"


def load_config(path):
    if not os.path.exists(path):
        return {"mcpServers": {}}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("mcp.json 顶层不是对象")
    if not isinstance(data.get("mcpServers"), dict):
        data["mcpServers"] = {}
    return data


def main():
    parser = argparse.ArgumentParser(description="安装/卸载 WorkBuddy 跨账号 MCP")
    parser.add_argument("--home", default=default_home(), help="WorkBuddy 数据目录，默认 ~/.workbuddy")
    parser.add_argument("--dry-run", action="store_true", help="只打印结果，不写入")
    parser.add_argument("--remove", action="store_true", help="从 mcp.json 移除")
    args = parser.parse_args()

    home = os.path.abspath(os.path.expanduser(args.home))
    config_path = os.path.join(home, "mcp.json")
    server_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")
    if not os.path.exists(server_path):
        raise SystemExit("找不到 server.py：%s" % server_path)

    config = load_config(config_path)
    if args.remove:
        existed = config["mcpServers"].pop(ENTRY_NAME, None)
        if not existed:
            print("mcp.json 中没有 %s，无需移除。" % ENTRY_NAME)
            return 0
    else:
        config["mcpServers"][ENTRY_NAME] = {
            "transport": "stdio",
            "command": python_command(),
            "args": [server_path],
            "description": DESCRIPTION,
            "env": {"PYTHONUNBUFFERED": "1"},
        }

    rendered = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    if args.dry_run:
        print(rendered)
        return 0

    os.makedirs(home, exist_ok=True)
    if os.path.exists(config_path):
        backup = "%s.bak.%s" % (config_path, time.strftime("%Y%m%d-%H%M%S"))
        shutil.copy2(config_path, backup)
        print("已备份：%s" % backup)
    temp_path = config_path + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as fh:
        fh.write(rendered)
    os.replace(temp_path, config_path)

    if args.remove:
        print("已从 %s 移除 %s" % (config_path, ENTRY_NAME))
    else:
        print("已注册 %s" % ENTRY_NAME)
        print("  command: %s" % python_command())
        print("  args: %s" % server_path)
        print("WorkBuddy 会在检测到配置变化后重载 MCP；若未生效，请重启 WorkBuddy。")
        print("首次调用工具时若出现 MCP 授权卡片，请选择允许。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
