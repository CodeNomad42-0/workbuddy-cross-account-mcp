#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 本机数据访问层。

只读扫描 WorkBuddy 在本机留下的账号、会话索引与转录文件，
供 MCP 服务把历史账号的会话内容迁移到当前对话。
"""

import json
import os
import re
import sqlite3
import time
from collections import defaultdict
from urllib.parse import quote

DEFAULT_HOME = os.path.expanduser("~/.workbuddy")
AUTH_FILE_CANDIDATES = (
    os.path.expanduser(
        "~/Library/Application Support/CodeBuddyExtension/Data/Public/auth/workbuddy-desktop.info"
    ),
    os.path.expanduser(
        "~/Library/Application Support/CodeBuddyExtension/Data/Public/auth/auth.info"
    ),
)
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
USER_DIR_RE = re.compile(r"^user-([0-9a-fA-F-]{36})(?:-(personal|enterprise|team|education))?$")
MEMORY_FILE_RE = re.compile(r"^([0-9a-fA-F-]{36})_memory\.md$")
USER_QUERY_RE = re.compile(r"<user_query>(.*?)</user_query>", re.S)
SYSTEM_REMINDER_RE = re.compile(r"<system-reminder\b[^>]*>.*?</system-reminder>", re.S)
NICK_LINE_RE = re.compile(
    r'"userId":"([0-9a-fA-F-]{36})"[^\n]{0,1200}?"(?:userNickname|username)":"([^"\n]{1,80})"'
)
PATH_RE = re.compile(r"(/Users/[^\s'\"`<>()\[\]{}，。；：、]{3,300})")


def _ms(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 0
    if value and value < 100000000000:
        value *= 1000
    return value


def fmt_ts(value):
    ms = _ms(value)
    if not ms:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000.0))


def clip(text, limit):
    text = "" if text is None else str(text)
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _extract_user_text(text):
    """从注入上下文中取出用户真实输入。"""
    if not text:
        return ""
    queries = [q.strip() for q in USER_QUERY_RE.findall(text) if q.strip()]
    if queries:
        return "\n".join(queries)
    text = SYSTEM_REMINDER_RE.sub("", text)
    return text.strip()


def _looks_like_title(text):
    if not text or len(text) < 4:
        return False
    head = text[:120].strip().lower()
    if head.startswith(".") or head.startswith("<"):
        return False
    if "do not create a new automation" in head:
        return False
    if head.startswith("automation") or "automation prompt" in head:
        return False
    return True


def _redact(text):
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+", r"\1***", text)
    text = re.sub(
        r"(?i)((?:token|secret|password|api[_-]?key)\s*[=:]\s*)[^\s&,;]+",
        r"\1***",
        text,
    )
    return text


def _summarize_tool_args(name, raw):
    if not raw:
        return ""
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return clip(_redact(raw.replace("\n", " ")), 240)
    if not isinstance(data, dict):
        return clip(str(data), 240)
    priority = (
        "file_path",
        "path",
        "command",
        "skill",
        "query",
        "url",
        "pattern",
        "args",
        "prompt",
        "description",
    )
    parts = []
    used = set()
    for key in priority:
        if key in data and data[key] not in (None, "", [], {}):
            value = data[key]
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            parts.append("%s=%s" % (key, clip(_redact(str(value).replace("\n", " ")), 220)))
            used.add(key)
        if len(parts) >= 3:
            break
    for key in data:
        if key in used or len(parts) >= 3:
            break
        if key.startswith("_") or key in ("content", "old_string", "new_string"):
            continue
        lower_key = key.lower()
        if any(
            marker in lower_key
            for marker in ("token", "secret", "password", "authorization", "cookie", "api_key", "apikey")
        ):
            continue
        value = data[key]
        if value in (None, "", [], {}):
            continue
        if isinstance(value, (dict, list)):
            continue
        parts.append("%s=%s" % (key, clip(_redact(str(value).replace("\n", " ")), 120)))
    return ", ".join(parts)


class WorkBuddyStore(object):
    def __init__(self, home=None):
        self.home = os.path.abspath(
            os.path.expanduser(home or os.environ.get("WORKBUDDY_HOME") or DEFAULT_HOME)
        )
        self.projects_dir = os.path.join(self.home, "projects")
        self.db_path = os.path.join(self.home, "workbuddy.db")
        self.warnings = []
        self._index = {}
        self._subagents = {}
        self._index_at = 0.0
        self._transcripts = {}
        self._quick_meta = {}
        self._nickname_at = 0.0
        self._nicknames = {}
        self._auth_at = 0.0
        self._auth = None
        self._session_rows = None
        self._session_rows_at = 0.0
        self._accounts_cache = None
        self._accounts_at = 0.0

    # ------------------------------------------------------------------
    # SQLite
    # ------------------------------------------------------------------
    def _connect(self):
        if not os.path.exists(self.db_path):
            return None
        try:
            uri = "file:%s?mode=ro" % quote(self.db_path)
            conn = sqlite3.connect(uri, uri=True, timeout=5)
        except sqlite3.Error:
            try:
                conn = sqlite3.connect(self.db_path, timeout=5)
                conn.execute("PRAGMA query_only=ON")
            except sqlite3.Error as exc:
                self._warn("无法打开 workbuddy.db：%s" % exc)
                return None
        conn.row_factory = sqlite3.Row
        return conn

    def _warn(self, message):
        if message not in self.warnings:
            self.warnings.append(message)

    def _table_columns(self, conn, table):
        try:
            rows = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
            return set(row[1] for row in rows)
        except sqlite3.Error:
            return set()

    def _query(self, sql, params=()):
        conn = self._connect()
        if conn is None:
            return []
        try:
            return conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            self._warn("读取数据库失败：%s" % exc)
            return []
        finally:
            conn.close()

    def _session_rows_all(self, max_age_seconds=5):
        now = time.time()
        if self._session_rows is not None and now - self._session_rows_at < max_age_seconds:
            return self._session_rows
        conn = self._connect()
        if conn is None:
            self._session_rows = []
            self._session_rows_at = now
            return self._session_rows
        try:
            cols = self._table_columns(conn, "sessions")
            if not cols:
                self._session_rows = []
                return self._session_rows
            wanted = [
                "id",
                "user_id",
                "title",
                "custom_title",
                "cwd",
                "status",
                "transport",
                "conversation_origin",
                "created_at",
                "updated_at",
                "last_activity_at",
                "deleted_at",
                "is_playground",
                "space_id",
                "project_id",
            ]
            select = ["s.%s" % c for c in wanted if c in cols]
            if "space_id" in cols and self._table_columns(conn, "spaces"):
                select.append("sp.name AS space_name")
                from_sql = "FROM sessions s LEFT JOIN spaces sp ON s.space_id = sp.id"
            else:
                select.append("NULL AS space_name")
                from_sql = "FROM sessions s"
            sql = "SELECT %s %s ORDER BY COALESCE(s.last_activity_at, s.updated_at) DESC" % (
                ", ".join(select),
                from_sql,
            )
            rows = conn.execute(sql).fetchall()
            result = []
            for row in rows:
                data = {key: row[key] for key in row.keys()}
                deleted = data.get("deleted_at")
                try:
                    deleted = int(deleted or 0)
                except (TypeError, ValueError):
                    deleted = 0
                if deleted > 0:
                    continue
                result.append(data)
            self._session_rows = result
            self._session_rows_at = now
            return result
        except sqlite3.Error as exc:
            self._warn("读取 sessions 失败：%s" % exc)
            self._session_rows = []
            return self._session_rows
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 转录索引
    # ------------------------------------------------------------------
    def _refresh_index(self, max_age_seconds=5):
        now = time.time()
        if self._index and now - self._index_at < max_age_seconds:
            return
        main = {}
        subs = {}
        if os.path.isdir(self.projects_dir):
            try:
                project_dirs = sorted(os.listdir(self.projects_dir))
            except OSError:
                project_dirs = []
            for project in project_dirs:
                project_path = os.path.join(self.projects_dir, project)
                if not os.path.isdir(project_path):
                    continue
                try:
                    entries = os.listdir(project_path)
                except OSError:
                    continue
                for entry in entries:
                    full = os.path.join(project_path, entry)
                    if entry.endswith(".jsonl") and os.path.isfile(full):
                        main[entry[: -len(".jsonl")]] = full
                    elif os.path.isdir(full):
                        sub_dir = os.path.join(full, "subagents")
                        if os.path.isdir(sub_dir):
                            try:
                                files = [
                                    os.path.join(sub_dir, name)
                                    for name in os.listdir(sub_dir)
                                    if name.endswith(".jsonl")
                                ]
                            except OSError:
                                files = []
                            if files:
                                subs[entry] = sorted(files)
        self._index = main
        self._subagents = subs
        self._index_at = now

    def transcript_path(self, session_id):
        self._refresh_index()
        return self._index.get(session_id)

    def _all_transcript_sessions(self):
        self._refresh_index()
        return set(self._index.keys())

    # ------------------------------------------------------------------
    # 账号发现
    # ------------------------------------------------------------------
    def _read_json(self, path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def auth_info(self, max_age_seconds=30):
        now = time.time()
        if self._auth is not None and now - self._auth_at < max_age_seconds:
            return self._auth
        info = {"uid": None, "type": "", "nickname": "", "accounts": [], "path": None}
        seen = {}
        candidates = []
        override = os.environ.get("WB_AUTH_FILE")
        if override:
            candidates.append(os.path.expanduser(override))
        candidates.extend(AUTH_FILE_CANDIDATES)
        for path in candidates:
            if not os.path.exists(path):
                continue
            data = self._read_json(path)
            if not isinstance(data, dict):
                continue
            info["path"] = path
            candidates = []
            if isinstance(data.get("account"), dict):
                candidates.append(data["account"])
            for key in ("accounts", "allAccounts"):
                if isinstance(data.get(key), list):
                    candidates.extend([item for item in data[key] if isinstance(item, dict)])
            for item in candidates:
                uid = item.get("uid")
                if not isinstance(uid, str) or not UUID_RE.fullmatch(uid):
                    continue
                nickname = item.get("nickname")
                if not isinstance(nickname, str):
                    nickname = ""
                seen[uid] = {
                    "uid": uid,
                    "nickname": nickname,
                    "type": item.get("type") or "",
                }
            account = data.get("account")
            if isinstance(account, dict) and isinstance(account.get("uid"), str):
                info["uid"] = account["uid"]
                info["type"] = account.get("type") or ""
                if isinstance(account.get("nickname"), str):
                    info["nickname"] = account["nickname"]
            break
        snapshot = self._read_json(
            os.path.join(self.home, "storage", "skeleton", "account-snapshot.json")
        )
        if isinstance(snapshot, dict):
            primary = snapshot.get("primary")
            if isinstance(primary, dict) and isinstance(primary.get("uid"), str):
                uid = primary["uid"]
                if not info["uid"]:
                    info["uid"] = uid
                nickname = primary.get("nickname")
                if isinstance(nickname, str) and nickname:
                    info["nickname"] = nickname
                seen.setdefault(
                    uid,
                    {
                        "uid": uid,
                        "nickname": nickname if isinstance(nickname, str) else "",
                        "type": primary.get("type") or "",
                    },
                )
                if not seen[uid].get("nickname") and isinstance(nickname, str):
                    seen[uid]["nickname"] = nickname
        info["accounts"] = list(seen.values())
        self._auth = info
        self._auth_at = now
        return info

    def _scan_log_nicknames(self, uids, budget_bytes=90 * 1024 * 1024):
        if not uids:
            return {}
        now = time.time()
        if self._nicknames and now - self._nickname_at < 120:
            if all(uid in self._nicknames for uid in uids):
                return self._nicknames
        found = dict(self._nicknames)
        logs_dir = os.path.join(self.home, "logs")
        if not os.path.isdir(logs_dir):
            return found
        candidates = []
        for root, dirs, files in os.walk(logs_dir):
            depth = root[len(logs_dir):].count(os.sep)
            if depth > 1:
                dirs[:] = []
                continue
            for name in files:
                if not name.endswith(".log"):
                    continue
                path = os.path.join(root, name)
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                candidates.append((stat.st_mtime, stat.st_size, path))
        candidates.sort(reverse=True)
        remaining = set(uids) - set(found.keys())
        scanned = 0
        for _mtime, size, path in candidates:
            if not remaining or scanned >= budget_bytes:
                break
            if size > 40 * 1024 * 1024:
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if '"userId":"' not in line:
                            continue
                        match = NICK_LINE_RE.search(line)
                        if not match:
                            continue
                        uid, nickname = match.group(1), match.group(2).strip()
                        if uid in remaining and nickname:
                            found[uid] = nickname
                            remaining.discard(uid)
                        if not remaining:
                            break
            except OSError:
                continue
            scanned += size
        self._nicknames = found
        self._nickname_at = now
        return found

    def _dir_mtime(self, path):
        try:
            return _ms(os.path.getmtime(path))
        except OSError:
            return 0

    def accounts(self, max_age_seconds=5):
        now = time.time()
        if self._accounts_cache is not None and now - self._accounts_at < max_age_seconds:
            return self._accounts_cache
        evidence = defaultdict(set)
        types = {}
        nicknames = {}
        last_seen = defaultdict(int)
        memory = set()

        auth = self.auth_info()
        current_uid = auth.get("uid")
        if current_uid:
            evidence[current_uid].add("认证文件（当前登录）")
            if auth.get("type"):
                types[current_uid] = auth["type"]
            if auth.get("nickname"):
                nicknames[current_uid] = auth["nickname"]
        for item in auth.get("accounts") or []:
            uid = item.get("uid")
            if not uid:
                continue
            evidence[uid].add("认证文件")
            if item.get("type"):
                types.setdefault(uid, item["type"])
            if item.get("nickname"):
                nicknames.setdefault(uid, item["nickname"])

        try:
            home_entries = os.listdir(self.home)
        except OSError:
            home_entries = []

        for name in home_entries:
            full = os.path.join(self.home, name)
            match = USER_DIR_RE.match(name)
            if match:
                uid, kind = match.group(1), match.group(2)
                evidence[uid].add("用户数据目录")
                if kind:
                    types.setdefault(uid, kind)
                last_seen[uid] = max(last_seen[uid], self._dir_mtime(full))
            if re.fullmatch(r"storage", name):
                storage_dir = os.path.join(self.home, "storage")
                try:
                    entries = os.listdir(storage_dir)
                except OSError:
                    entries = []
                for entry in entries:
                    sub = USER_DIR_RE.match(entry)
                    if sub:
                        uid, kind = sub.group(1), sub.group(2)
                        evidence[uid].add("账号存储缓存")
                        if kind:
                            types.setdefault(uid, kind)
                        last_seen[uid] = max(
                            last_seen[uid], self._dir_mtime(os.path.join(storage_dir, entry))
                        )

        for folder, label in (("security", "安全数据"), ("connectors", "连接器配置")):
            directory = os.path.join(self.home, folder)
            try:
                entries = os.listdir(directory)
            except OSError:
                entries = []
            for entry in entries:
                if UUID_RE.fullmatch(entry):
                    evidence[entry].add(label)
                    last_seen[entry] = max(last_seen[entry], self._dir_mtime(os.path.join(directory, entry)))

        memory_dir = os.path.join(self.home, "memory")
        try:
            entries = os.listdir(memory_dir)
        except OSError:
            entries = []
        for entry in entries:
            match = MEMORY_FILE_RE.match(entry)
            if match:
                uid = match.group(1)
                evidence[uid].add("账号记忆文件")
                memory.add(uid)
                last_seen[uid] = max(last_seen[uid], self._dir_mtime(os.path.join(memory_dir, entry)))

        # 会话 / 空间 / 自动化 表统计
        session_stats = {}
        spaces_count = defaultdict(int)
        automations_count = defaultdict(int)
        conn = self._connect()
        if conn is not None:
            try:
                cols = self._table_columns(conn, "sessions")
                if "user_id" in cols:
                    last_expr = "updated_at"
                    if "last_activity_at" in cols:
                        last_expr = "COALESCE(last_activity_at, updated_at)"
                    rows = conn.execute(
                        "SELECT user_id, COUNT(*) AS n, MAX(%s) AS last_ts "
                        "FROM sessions WHERE deleted_at IS NULL OR deleted_at <= 0 "
                        "GROUP BY user_id" % last_expr
                    ).fetchall()
                    for row in rows:
                        uid = row["user_id"]
                        if not uid:
                            continue
                        session_stats[uid] = int(row["n"] or 0)
                        last_seen[uid] = max(last_seen[uid], _ms(row["last_ts"]))
                        evidence[uid].add("会话数据库")
                if "user_id" in self._table_columns(conn, "spaces"):
                    for row in conn.execute(
                        "SELECT user_id, COUNT(*) AS n FROM spaces "
                        "WHERE deleted_at IS NULL OR deleted_at <= 0 GROUP BY user_id"
                    ).fetchall():
                        if row["user_id"]:
                            spaces_count[row["user_id"]] = int(row["n"] or 0)
                if "owner_user_id" in self._table_columns(conn, "automations"):
                    for row in conn.execute(
                        "SELECT owner_user_id, COUNT(*) AS n FROM automations "
                        "WHERE deleted_at IS NULL OR deleted_at <= 0 GROUP BY owner_user_id"
                    ).fetchall():
                        if row["owner_user_id"]:
                            automations_count[row["owner_user_id"]] = int(row["n"] or 0)
            except sqlite3.Error as exc:
                self._warn("统计账号数据失败：%s" % exc)
            finally:
                conn.close()

        plugin_status = self._read_json(os.path.join(self.home, "plugin-status-daily.json"))
        if isinstance(plugin_status, dict):
            for key, value in plugin_status.items():
                match = re.match(r"^([0-9a-fA-F-]{36})(?:-(personal|enterprise|team))?$", key)
                if not match:
                    continue
                uid, kind = match.group(1), match.group(2)
                evidence[uid].add("插件状态")
                if kind:
                    types.setdefault(uid, kind)
                if isinstance(value, dict):
                    for field in ("focusWindowReportAt", "backendReportAt", "launchReportAt"):
                        last_seen[uid] = max(last_seen[uid], _ms(value.get(field)))

        uid_set = set(evidence.keys()) | set(session_stats.keys()) | set(nicknames.keys())
        nick_map = self._scan_log_nicknames(uid_set)
        for uid, name in nick_map.items():
            if name and not nicknames.get(uid):
                nicknames[uid] = name
                evidence[uid].add("日志账号信息")

        self._refresh_index()
        transcripts_by_uid = defaultdict(int)
        cwd_to_uids = defaultdict(set)
        for row in self._session_rows_all():
            cwd = row.get("cwd") or ""
            if cwd:
                cwd_to_uids[cwd].add(row.get("user_id") or "unknown")
        for sid, path in self._index.items():
            row = self._find_db_row(sid)
            if row:
                uid = row.get("user_id") or "unknown"
            else:
                meta = self._transcript_quick_meta(path)
                cwd = meta.get("cwd") or ""
                candidates = cwd_to_uids.get(cwd) or set()
                uid = next(iter(candidates)) if len(candidates) == 1 else "unknown"
            transcripts_by_uid[uid] += 1

        result = []
        for uid in sorted(uid_set):
            if not uid:
                continue
            record = {
                "uid": uid,
                "nickname": nicknames.get(uid, ""),
                "type": types.get(uid, ""),
                "is_current": uid == current_uid,
                "session_count": session_stats.get(uid, 0),
                "transcript_count": transcripts_by_uid.get(uid, 0),
                "space_count": spaces_count.get(uid, 0),
                "automation_count": automations_count.get(uid, 0),
                "last_active": last_seen.get(uid, 0),
                "has_memory": uid in memory,
                "evidence": sorted(evidence.get(uid, [])),
            }
            result.append(record)
        if transcripts_by_uid.get("unknown"):
            result.append(
                {
                    "uid": "unknown",
                    "nickname": "未知账号（仅本地转录）",
                    "type": "unknown",
                    "is_current": False,
                    "session_count": 0,
                    "transcript_count": transcripts_by_uid["unknown"],
                    "space_count": 0,
                    "automation_count": 0,
                    "last_active": 0,
                    "has_memory": False,
                    "evidence": ["无法归属的本地转录"],
                }
            )
        result.sort(
            key=lambda item: (1 if item["is_current"] else 0, item["last_active"], item["session_count"]),
            reverse=True,
        )
        if not any(item["is_current"] for item in result):
            candidates = [
                item
                for item in result
                if item["uid"] != "unknown" and item["last_active"] > 0
            ]
            if candidates:
                latest = max(candidates, key=lambda item: item["last_active"])
                if time.time() * 1000 - latest["last_active"] < 24 * 3600 * 1000:
                    latest["is_current"] = True
                    if "按最近活动推断为当前账号" not in latest["evidence"]:
                        latest["evidence"].append("按最近活动推断为当前账号")
        self._accounts_cache = result
        self._accounts_at = now
        return result

    def resolve_account(self, selector):
        """把 uid / 昵称 / current / all 解析成账号列表。"""
        accounts = self.accounts()
        selector = (selector or "all").strip()
        if selector.lower() in ("all", "*", ""):
            return accounts
        if selector.lower() == "current":
            return [item for item in accounts if item["is_current"]]
        exact = [item for item in accounts if item["uid"] == selector]
        if exact:
            return exact
        prefix = [item for item in accounts if item["uid"].startswith(selector)]
        if len(prefix) == 1:
            return prefix
        by_name = [item for item in accounts if item["nickname"] == selector]
        if by_name:
            return by_name
        fuzzy = [item for item in accounts if selector.lower() in (item["nickname"] or "").lower()]
        if len(fuzzy) == 1:
            return fuzzy
        return []

    # ------------------------------------------------------------------
    # 会话
    # ------------------------------------------------------------------
    def _find_db_row(self, session_id):
        for row in self._session_rows_all():
            if row.get("id") == session_id:
                return row
        return None

    def _transcript_quick_meta(self, path):
        try:
            stat = os.stat(path)
        except OSError:
            return {}
        key = (path, stat.st_mtime, stat.st_size)
        if key in self._quick_meta:
            return self._quick_meta[key]
        meta = {"cwd": "", "title": "", "session_id": ""}
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for index, line in enumerate(fh):
                    if index > 400:
                        break
                    if '"cwd"' not in line and '"ai-title"' not in line and '"user_query"' not in line:
                        continue
                    try:
                        data = json.loads(line)
                    except ValueError:
                        continue
                    if data.get("cwd") and not meta["cwd"]:
                        meta["cwd"] = data["cwd"]
                    if data.get("sessionId") and not meta["session_id"]:
                        meta["session_id"] = data["sessionId"]
                    if data.get("type") == "ai-title" and data.get("aiTitle"):
                        meta["title"] = data["aiTitle"]
                    if not meta["title"] and data.get("type") == "message" and data.get("role") == "user":
                        text = "".join(
                            item.get("text", "")
                            for item in (data.get("content") or [])
                            if isinstance(item, dict)
                        )
                        text = _extract_user_text(text).strip()
                        if text and _looks_like_title(text):
                            meta["title"] = clip(text.replace("\n", " "), 50)
                    if meta["cwd"] and meta["title"]:
                        break
        except OSError:
            pass
        if not meta["title"]:
            cwd = meta.get("cwd") or ""
            if cwd:
                meta["title"] = os.path.basename(cwd.rstrip("/")) or cwd
            else:
                meta["title"] = "旧会话 %s" % os.path.basename(path).replace(".jsonl", "")[:8]
        self._quick_meta[key] = meta
        return meta

    def _infer_uid_for_orphan(self, path, cwd_to_uids):
        meta = self._transcript_quick_meta(path)
        cwd = meta.get("cwd") or ""
        candidates = cwd_to_uids.get(cwd) or set()
        if len(candidates) == 1:
            return next(iter(candidates)), "inferred"
        return "unknown", "unknown"

    def sessions(
        self,
        account="all",
        query=None,
        limit=30,
        include_archived=False,
        include_playground=True,
        include_orphans=True,
        include_without_transcript=True,
        sort="recent",
    ):
        account = account or "all"
        accounts = self.resolve_account(account)
        if account.lower() not in ("all", "*", "") and not accounts:
            return []
        allowed = None if account.lower() in ("all", "*", "") else set(item["uid"] for item in accounts)
        account_names = {item["uid"]: item for item in self.accounts()}
        rows = []
        db_ids = set()

        cwd_to_uids = defaultdict(set)
        for row in self._session_rows_all():
            cwd = row.get("cwd") or ""
            if cwd:
                cwd_to_uids[cwd].add(row.get("user_id") or "unknown")

        self._refresh_index()
        for row in self._session_rows_all():
            sid = row.get("id")
            if not sid:
                continue
            db_ids.add(sid)
            uid = row.get("user_id") or "unknown"
            if allowed is not None and uid not in allowed:
                continue
            status = (row.get("status") or "").lower()
            if not include_archived and status in ("archived", "deleted"):
                continue
            try:
                playground = int(row.get("is_playground") or 0)
            except (TypeError, ValueError):
                playground = 0
            if playground and not include_playground:
                continue
            title = row.get("custom_title") or row.get("title") or ""
            path = self._index.get(sid)
            if not path and not include_without_transcript:
                continue
            rows.append(
                {
                    "session_id": sid,
                    "uid": uid,
                    "title": title or "(无标题)",
                    "cwd": row.get("cwd") or "",
                    "status": row.get("status") or "",
                    "transport": row.get("transport") or "",
                    "updated_at": _ms(row.get("last_activity_at") or row.get("updated_at")),
                    "created_at": _ms(row.get("created_at")),
                    "has_transcript": bool(path),
                    "transcript_path": path or "",
                    "size": os.path.getsize(path) if path and os.path.exists(path) else 0,
                    "space_name": row.get("space_name") or "",
                    "source": "database",
                    "confidence": "db",
                }
            )

        if include_orphans:
            for sid, path in self._index.items():
                if sid in db_ids:
                    continue
                meta = self._transcript_quick_meta(path)
                cwd = meta.get("cwd") or ""
                candidates = cwd_to_uids.get(cwd) or set()
                uid = next(iter(candidates)) if len(candidates) == 1 else "unknown"
                confidence = "inferred" if uid != "unknown" else "unknown"
                if allowed is not None and uid not in allowed:
                    continue
                rows.append(
                    {
                        "session_id": sid,
                        "uid": uid,
                        "title": meta.get("title") or "(无标题)",
                        "cwd": cwd,
                        "status": "legacy",
                        "transport": "local",
                        "updated_at": self._dir_mtime(path),
                        "created_at": 0,
                        "has_transcript": True,
                        "transcript_path": path,
                        "size": os.path.getsize(path) if os.path.exists(path) else 0,
                        "space_name": "",
                        "source": "transcript",
                        "confidence": confidence,
                    }
                )

        if query:
            q = query.lower()
            rows = [
                row
                for row in rows
                if q in (row["title"] or "").lower()
                or q in (row["cwd"] or "").lower()
                or q in (row["space_name"] or "").lower()
            ]

        if sort == "oldest":
            rows.sort(key=lambda item: item["updated_at"] or 0)
        elif sort == "title":
            rows.sort(key=lambda item: (item["title"] or "").lower())
        else:
            rows.sort(key=lambda item: item["updated_at"] or 0, reverse=True)

        for row in rows:
            info = account_names.get(row["uid"])
            row["account"] = info["nickname"] if info and info["nickname"] else row["uid"]
        return rows[: max(1, min(int(limit or 30), 500))]

    def _infer_uid_for_path(self, path):
        if not path:
            return "unknown"
        meta = self._transcript_quick_meta(path)
        cwd = meta.get("cwd") or ""
        cwd_to_uids = defaultdict(set)
        for item in self._session_rows_all():
            if item.get("cwd"):
                cwd_to_uids[item["cwd"]].add(item.get("user_id") or "unknown")
        candidates = cwd_to_uids.get(cwd) or set()
        return next(iter(candidates)) if len(candidates) == 1 else "unknown"

    def get_session(self, session_id, account="all"):
        sid = (session_id or "").strip()
        if not sid:
            return None
        account = account or "all"
        self._refresh_index()
        row = self._find_db_row(sid)
        path = self._index.get(sid)
        if not row and not path:
            return None
        if account.lower() not in ("all", "*", ""):
            accounts = self.resolve_account(account)
            allowed = set(item["uid"] for item in accounts)
            uid = (row.get("user_id") if row else "") or self._infer_uid_for_path(path)
            if uid not in allowed:
                return None
        if row:
            result = dict(row)
            result["_source"] = "database"
            result["transcript_path"] = path or ""
            return result
        return {"id": sid, "_source": "transcript", "transcript_path": path}

    # ------------------------------------------------------------------
    # 转录解析
    # ------------------------------------------------------------------
    def _parse_transcript(self, path):
        try:
            stat = os.stat(path)
        except OSError:
            return []
        key = path
        cached = self._transcripts.get(key)
        if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
            return cached[2]
        events = []
        seen_ids = set()
        last_message = None
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except ValueError:
                        continue
                    event = self._event_from_record(data)
                    if not event:
                        continue
                    event_id = event.get("id")
                    if event_id and event_id in seen_ids:
                        continue
                    if event_id:
                        seen_ids.add(event_id)
                    if event["kind"] == "message":
                        signature = (event.get("role"), event.get("text"))
                        if signature == last_message:
                            continue
                        last_message = signature
                    events.append(event)
        except OSError:
            return []
        if len(self._transcripts) > 30:
            self._transcripts.clear()
        self._transcripts[key] = (stat.st_mtime, stat.st_size, events)
        return events

    def _event_from_record(self, data):
        kind = data.get("type")
        ts = _ms(data.get("timestamp"))
        if kind == "message":
            role = data.get("role") or "unknown"
            parts = []
            for item in data.get("content") or []:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("type")
                if item_type in ("input_text", "output_text", "text"):
                    text = item.get("text") or ""
                    if role == "user":
                        text = _extract_user_text(text)
                    if text:
                        parts.append(text)
                elif item_type in ("input_image", "image_blob_ref", "image"):
                    parts.append("[图片]")
            text = "\n".join(part for part in parts if part).strip()
            if not text:
                return None
            return {
                "kind": "message",
                "role": role,
                "text": text,
                "ts": ts,
                "id": data.get("id"),
            }
        if kind == "function_call":
            name = data.get("name") or "tool"
            args = _summarize_tool_args(name, data.get("arguments"))
            return {
                "kind": "tool_call",
                "name": name,
                "text": args,
                "call_id": data.get("callId") or "",
                "ts": ts,
                "id": data.get("id"),
            }
        if kind == "function_call_result":
            output = data.get("output")
            text = ""
            if isinstance(output, dict):
                text = output.get("text") or ""
            elif isinstance(output, list):
                chunks = []
                for item in output:
                    if isinstance(item, dict) and item.get("text"):
                        chunks.append(item["text"])
                text = "\n".join(chunks)
            elif isinstance(output, str):
                text = output
            return {
                "kind": "tool_result",
                "name": data.get("name") or "tool",
                "text": (text or "").strip(),
                "status": data.get("status") or "",
                "call_id": data.get("callId") or "",
                "ts": ts,
                "id": data.get("id"),
            }
        if kind == "reasoning":
            chunks = []
            for item in data.get("rawContent") or []:
                if isinstance(item, dict) and item.get("type") == "reasoning_text":
                    chunks.append(item.get("text") or "")
            text = "\n".join(chunks).strip()
            if not text:
                return None
            return {
                "kind": "reasoning",
                "text": text,
                "ts": ts,
                "id": data.get("id"),
            }
        if kind == "ai-title":
            title = data.get("aiTitle") or ""
            if not title:
                return None
            return {"kind": "title", "text": title, "ts": ts, "id": data.get("id")}
        return None

    def conversation(self, session_id, account="all"):
        row = self.get_session(session_id, account=account)
        if not row:
            return None
        path = row.get("transcript_path") or self._index.get(session_id)
        events = self._parse_transcript(path) if path else []
        meta = self._transcript_quick_meta(path) if path else {}
        is_database = row.get("_source") == "database"
        title = (row.get("custom_title") or row.get("title") or "") if is_database else ""
        if not title:
            title = meta.get("title") or ""
        if not title and events:
            for event in events:
                if event["kind"] == "title":
                    title = event["text"]
                    break
        uid = (row.get("user_id") if is_database else "") or self._infer_uid_for_path(path)
        account_info = None
        for item in self.accounts():
            if item["uid"] == uid:
                account_info = item
                break
        updated_at = _ms(row.get("last_activity_at") or row.get("updated_at")) if is_database else 0
        if not updated_at and path:
            updated_at = self._dir_mtime(path)
        return {
            "session_id": session_id,
            "uid": uid,
            "account": account_info["nickname"] if account_info and account_info["nickname"] else uid,
            "title": title or "(无标题)",
            "cwd": (row.get("cwd") if is_database else "") or meta.get("cwd") or "",
            "status": (row.get("status") if is_database else "") or ("legacy" if not is_database else ""),
            "transport": (row.get("transport") if is_database else "") or "",
            "updated_at": updated_at,
            "created_at": _ms(row.get("created_at")) if is_database else 0,
            "events": events,
            "transcript_path": path or "",
            "has_transcript": bool(path),
        }

    # ------------------------------------------------------------------
    # 渲染
    # ------------------------------------------------------------------
    def render_conversation(self, conversation, mode="summary", include_tool_calls=False,
                            include_reasoning=False, max_chars=18000, cursor=0):
        events = [
            event
            for event in conversation["events"]
            if event["kind"] in ("message", "title")
        ]
        if include_tool_calls:
            events = conversation["events"]
        if include_reasoning:
            events = conversation["events"]
        filtered = []
        for event in events:
            if event["kind"] == "title":
                continue
            if event["kind"] == "reasoning" and not include_reasoning:
                continue
            if event["kind"] in ("tool_call", "tool_result") and not include_tool_calls:
                continue
            if event["kind"] == "tool_result" and not include_tool_calls:
                continue
            filtered.append(event)

        lines = []
        header = [
            "# %s" % conversation["title"],
            "",
            "- 会话 ID: `%s`" % conversation["session_id"],
            "- 账号: %s (`%s`)" % (conversation["account"], conversation["uid"]),
            "- 工作区: `%s`" % (conversation["cwd"] or "-"),
            "- 更新时间: %s" % fmt_ts(conversation["updated_at"]),
            "- 消息事件: %d 条" % len(filtered),
            "- 内容来源: %s" % (conversation["transcript_path"] or "仅数据库元数据，无本地转录"),
            "",
            "---",
            "",
        ]
        lines.extend(header)
        header_text = "\n".join(header)
        budget = max(300, int(max_chars) - len(header_text) - 200)
        cursor = max(0, int(cursor or 0))
        total_chars = 0
        emitted = 0
        next_cursor = None
        oversized = False
        for index, event in enumerate(filtered):
            if index < cursor:
                continue
            block = self._render_event(event, mode=mode, include_tool_calls=include_tool_calls)
            if not block:
                continue
            if len(block) > budget:
                block = clip(block, budget)
                oversized = True
            if total_chars + len(block) > budget and emitted > 0:
                next_cursor = index
                break
            lines.append(block)
            lines.append("")
            total_chars += len(block)
            emitted += 1
        if next_cursor is None and (emitted + cursor < len(filtered) or oversized):
            next_cursor = cursor + emitted
        if next_cursor is not None and next_cursor < len(filtered):
            lines.append("---")
            lines.append(
                "[内容已截断：共 %d 条事件，下一次请使用 cursor=%d；"
                "单条超长消息可用 wb_export_conversation 导出全文]"
                % (len(filtered), next_cursor)
            )
        if not filtered:
            lines.append("_该会话没有可读取的本地消息内容。_")
        text = "\n".join(lines).strip() + "\n"
        if len(text) > max_chars:
            text = clip(text, max(200, int(max_chars) - 60))
            text += "\n[已达到 max_chars 上限，完整内容请使用 wb_export_conversation]\n"
        return text

    def _render_event(self, event, mode="summary", include_tool_calls=False):
        ts = fmt_ts(event.get("ts"))
        if event["kind"] == "message":
            role = event.get("role") or "unknown"
            label = {"user": "用户", "assistant": "助手", "system": "系统"}.get(role, role)
            text = event.get("text") or ""
            if mode == "summary":
                text = clip(text, 4000 if role == "user" else 3000)
            return "### %s · %s\n\n%s" % (label, ts, text)
        if event["kind"] == "tool_call":
            return "> 工具调用 `%s` · %s%s" % (
                event.get("name"),
                ts,
                (": " + clip(event.get("text") or "", 500)) if event.get("text") else "",
            )
        if event["kind"] == "tool_result":
            if not include_tool_calls:
                return ""
            status = event.get("status") or ""
            text = clip(event.get("text") or "", 1200)
            return "> 工具结果 `%s`%s · %s\n>\n> %s" % (
                event.get("name"),
                (" (" + status + ")") if status else "",
                ts,
                text.replace("\n", "\n> "),
            )
        if event["kind"] == "reasoning":
            return "> 思考 · %s\n>\n> %s" % (ts, clip(event.get("text") or "", 1500).replace("\n", "\n> "))
        return ""

    def render_session_list(self, rows, account_label="all"):
        lines = [
            "# WorkBuddy 会话列表",
            "",
            "- 账号筛选: %s" % account_label,
            "- 数量: %d" % len(rows),
            "",
        ]
        if not rows:
            lines.append("_没有找到匹配的会话。_")
            return "\n".join(lines)
        lines.append("| 会话 ID | 标题 | 账号 | 更新时间 | 可读 | 大小 | 工作区 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for row in rows:
            readable = "是" if row["has_transcript"] else ("云端/无转录" if row["transport"] == "cloud" else "否")
            title = (row["title"] or "").replace("|", "\\|")
            owner = (row["account"] or "").replace("|", "\\|")
            cwd = row["cwd"] or "-"
            size = row["size"] or 0
            size_text = "%.1f MB" % (size / 1048576.0) if size >= 1048576 else "%d KB" % max(1, size // 1024) if size else "-"
            lines.append(
                "| `%s` | %s | %s | %s | %s | %s | `%s` |"
                % (row["session_id"], title, owner, fmt_ts(row["updated_at"]), readable, size_text, cwd)
            )
        lines.append("")
        lines.append("提示：云端会话（transport=cloud）只保留元数据，消息正文需在该账号登录时读取；本地转录可直接读取。")
        return "\n".join(lines)

    def render_accounts(self, accounts):
        real_accounts = [item for item in accounts if item["uid"] != "unknown"]
        lines = [
            "# WorkBuddy 本机账号",
            "",
            "共发现 %d 个在本机登录过或留下数据的账号（不含 unknown）。" % len(real_accounts),
            "",
            "| 账号 | UID | 类型 | 当前 | 会话数 | 本地转录 | 最近活动 | 数据证据 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for item in accounts:
            name = item["nickname"] or "(未命名)"
            evidence = "、".join(item["evidence"][:4])
            lines.append(
                "| %s | `%s` | %s | %s | %d | %d | %s | %s |"
                % (
                    name,
                    item["uid"],
                    item["type"] or "-",
                    "是" if item["is_current"] else "",
                    item["session_count"],
                    item["transcript_count"],
                    fmt_ts(item["last_active"]),
                    evidence or "-",
                )
            )
        lines.append("")
        if any(item["uid"] == "unknown" for item in accounts):
            lines.append(
                "说明：`unknown` 行是无法判断归属的本地旧转录，可用 `account=unknown` 单独查看。"
            )
            lines.append("")
        lines.append(
            "读取顺序建议：先 `wb_list_conversations` 选会话，再 `wb_read_conversation` 读全文，"
            "或 `wb_migrate_conversation` 生成可直接放进当前对话的迁移包。"
        )
        if self.warnings:
            lines.append("")
            lines.append("注意：" + "；".join(self.warnings))
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 搜索
    # ------------------------------------------------------------------
    def search(self, query, account="all", limit=20, include_tools=False, snippet_width=260):
        query = (query or "").strip()
        if not query:
            return []
        account = account or "all"
        accounts = self.resolve_account(account)
        if account.lower() not in ("all", "*", "") and not accounts:
            return []
        allowed = None if account.lower() in ("all", "*", "") else set(item["uid"] for item in accounts)
        ql = query.lower()
        results = []

        # 标题命中（数据库）
        for row in self.sessions(
            account=account,
            limit=500,
            include_archived=True,
            include_playground=True,
            include_orphans=True,
        ):
            if row["session_id"] and ql in (row["title"] or "").lower():
                results.append(
                    {
                        "session_id": row["session_id"],
                        "title": row["title"],
                        "uid": row["uid"],
                        "account": row["account"],
                        "updated_at": row["updated_at"],
                        "role": "title",
                        "snippet": row["title"],
                        "match_count": 1,
                        "has_transcript": row["has_transcript"],
                    }
                )

        self._refresh_index()
        cwd_to_uids = defaultdict(set)
        for row in self._session_rows_all():
            if row.get("cwd"):
                cwd_to_uids[row["cwd"]].add(row.get("user_id") or "unknown")

        for sid, path in self._index.items():
            if allowed is not None:
                db_row = self._find_db_row(sid)
                if db_row:
                    uid = db_row.get("user_id") or "unknown"
                else:
                    meta = self._transcript_quick_meta(path)
                    candidates = cwd_to_uids.get(meta.get("cwd") or "") or set()
                    uid = next(iter(candidates)) if len(candidates) == 1 else "unknown"
                if uid not in allowed:
                    continue
            try:
                if os.path.getsize(path) > 80 * 1024 * 1024:
                    continue
                fh = open(path, "r", encoding="utf-8", errors="ignore")
            except OSError:
                continue
            matches = []
            try:
                for line in fh:
                    if ql not in line.lower():
                        continue
                    try:
                        data = json.loads(line)
                    except ValueError:
                        snippet = _snippet(line, ql, snippet_width)
                        if snippet:
                            matches.append(("raw", snippet))
                        continue
                    event = self._event_from_record(data)
                    if not event:
                        continue
                    if event["kind"] == "message" and event.get("text"):
                        text = event["text"]
                    elif include_tools and event["kind"] in ("tool_call", "tool_result"):
                        text = event.get("text") or ""
                    elif event["kind"] == "title":
                        text = event.get("text") or ""
                    else:
                        continue
                    if ql in text.lower():
                        snippet = _snippet(text, ql, snippet_width)
                        if snippet:
                            matches.append((event.get("role") or event["kind"], snippet))
                    if len(matches) >= 3:
                        break
            finally:
                fh.close()
            if not matches:
                continue
            row = self._find_db_row(sid)
            meta = self._transcript_quick_meta(path)
            uid = (row.get("user_id") if row else "") or "unknown"
            if uid == "unknown":
                candidates = cwd_to_uids.get(meta.get("cwd") or "") or set()
                uid = next(iter(candidates)) if len(candidates) == 1 else "unknown"
            info = next((item for item in self.accounts() if item["uid"] == uid), None)
            for role, snippet in matches[:2]:
                results.append(
                    {
                        "session_id": sid,
                        "title": (row.get("custom_title") or row.get("title") if row else "")
                        or meta.get("title")
                        or "(无标题)",
                        "uid": uid,
                        "account": info["nickname"] if info and info["nickname"] else uid,
                        "updated_at": _ms(row.get("last_activity_at") or row.get("updated_at")) if row else 0,
                        "role": role,
                        "snippet": snippet,
                        "match_count": len(matches),
                        "has_transcript": True,
                    }
                )

        results.sort(key=lambda item: (item["updated_at"] or 0), reverse=True)
        dedup = []
        seen = set()
        for item in results:
            key = (item["session_id"], item["snippet"][:80])
            if key in seen:
                continue
            seen.add(key)
            dedup.append(item)
        return dedup[: max(1, min(int(limit or 20), 100))]

    def render_search(self, results, query):
        lines = ["# 搜索：%s" % query, "", "命中 %d 条会话片段。" % len(results), ""]
        if not results:
            lines.append("_没有找到匹配内容。_")
            return "\n".join(lines)
        for index, item in enumerate(results, 1):
            lines.append(
                "%d. **%s** · %s · %s · `%s`"
                % (index, item["title"], item["account"], fmt_ts(item["updated_at"]), item["session_id"])
            )
            role = {"user": "用户", "assistant": "助手", "title": "标题"}.get(item["role"], item["role"])
            lines.append("   - [%s] %s" % (role, item["snippet"]))
        lines.append("")
        lines.append("需要完整内容时使用 `wb_read_conversation`，需要迁入当前对话时使用 `wb_migrate_conversation`。")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 导出 / 迁移
    # ------------------------------------------------------------------
    def export_markdown(self, session_id, output_dir=None, mode="full", include_tool_calls=True,
                        include_reasoning=False, filename=None):
        conversation = self.conversation(session_id)
        if not conversation:
            raise ValueError("找不到会话：%s" % session_id)
        if not conversation["has_transcript"]:
            raise ValueError(
                "会话 %s 没有本地转录（可能只存在于云端），无法导出正文。" % session_id
            )
        text = self.render_conversation(
            conversation,
            mode=mode,
            include_tool_calls=include_tool_calls,
            include_reasoning=include_reasoning,
            max_chars=6 * 1024 * 1024,
        )
        if output_dir:
            directory = os.path.abspath(os.path.expanduser(output_dir))
        else:
            directory = os.path.join(os.path.expanduser("~/WorkBuddy"), "跨账号迁移")
        os.makedirs(directory, exist_ok=True)
        if not filename:
            safe_title = re.sub(r"[\\/:*?\"<>|\n\r\t]+", "_", conversation["title"]).strip("_ ")[:60]
            owner = re.sub(r"[\\/:*?\"<>|\n\r\t]+", "_", conversation["account"]).strip("_ ")[:24]
            filename = "wb-%s-%s-%s.md" % (owner or "account", safe_title or "conversation", session_id[:8])
        filename = os.path.basename(filename)
        path = os.path.join(directory, filename)
        base, ext = os.path.splitext(path)
        counter = 1
        while os.path.exists(path):
            path = "%s-%d%s" % (base, counter, ext)
            counter += 1
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return {
            "path": path,
            "bytes": os.path.getsize(path),
            "session_id": session_id,
            "title": conversation["title"],
            "account": conversation["account"],
            "uid": conversation["uid"],
        }

    def build_migration(self, session_id, focus=None, max_chars=18000, include_tool_calls=True,
                        account="all"):
        conversation = self.conversation(session_id, account=account)
        if not conversation:
            raise ValueError("找不到会话：%s" % session_id)
        events = conversation["events"]
        if not events and not conversation["has_transcript"]:
            raise ValueError(
                "会话 %s 没有本地转录（可能只存在于云端），无法迁移正文。" % session_id
            )
        focus_lower = (focus or "").strip().lower()
        messages = [event for event in events if event["kind"] == "message" and event.get("text")]
        tools = [event for event in events if event["kind"] == "tool_call"]
        if focus_lower:
            focused = [
                event
                for event in messages
                if focus_lower in (event.get("text") or "").lower()
            ]
            if focused:
                # 带上命中消息前后的上下文
                indexes = [messages.index(event) for event in focused]
                keep = set()
                for index in indexes:
                    for offset in range(-1, 2):
                        if 0 <= index + offset < len(messages):
                            keep.add(index + offset)
                messages = [messages[index] for index in sorted(keep)]

        user_messages = [event for event in messages if event.get("role") == "user"]
        assistant_messages = [event for event in messages if event.get("role") == "assistant"]

        lines = [
            "# 跨账号会话迁移包",
            "",
            "- 源账号: %s (`%s`)" % (conversation["account"], conversation["uid"]),
            "- 源会话: %s (`%s`)" % (conversation["title"], conversation["session_id"]),
            "- 工作区: `%s`" % (conversation["cwd"] or "-"),
            "- 更新时间: %s" % fmt_ts(conversation["updated_at"]),
            "- 事件数量: %d 条消息 / %d 次工具调用" % (len(messages), len(tools)),
        ]
        if focus_lower:
            lines.append("- 迁移焦点: `%s`" % focus)
        lines.append("- 转录文件: `%s`" % (conversation["transcript_path"] or "-"))
        lines.extend(["", "---", "", "## 1. 用户目标与关键指令", ""])
        budget = max(2000, int(max_chars))
        user_budget = int(budget * 0.38)
        assistant_budget = int(budget * 0.47)
        tool_budget = int(budget * 0.10)
        path_budget = max(0, budget - user_budget - assistant_budget - tool_budget)

        used = 0
        if user_messages:
            for index, event in enumerate(user_messages, 1):
                text = clip(event.get("text") or "", 2200)
                if used + len(text) > user_budget and index > 1:
                    lines.append("- …（其余用户消息已省略）")
                    break
                lines.append("%d. %s" % (index, text.replace("\n", "\n   ")))
                used += len(text)
        else:
            lines.append("_没有可提取的用户消息。_")

        lines.extend(["", "## 2. 处理过程与结论", ""])
        used = 0
        clipped = 0
        for event in assistant_messages:
            text = clip(event.get("text") or "", 2600)
            if used + len(text) > assistant_budget and used > 0:
                clipped += 1
                continue
            stamp = fmt_ts(event.get("ts"))
            lines.append("### 助手 · %s" % stamp)
            lines.append("")
            lines.append(text)
            lines.append("")
            used += len(text)
        if clipped:
            lines.append("_（另有 %d 条较早的助手回复因篇幅省略）_" % clipped)

        if include_tool_calls and tools:
            lines.extend(["## 3. 关键操作", ""])
            seen_calls = set()
            used = 0
            for event in tools:
                summary = "%s%s" % (
                    event.get("name"),
                    (": " + (event.get("text") or "")) if event.get("text") else "",
                )
                if summary in seen_calls:
                    continue
                seen_calls.add(summary)
                if used + len(summary) > tool_budget and used > 0:
                    break
                lines.append("- `%s`" % clip(summary.replace("`", "'"), 320))
                used += len(summary)
            lines.append("")

        paths = []
        for event in events:
            for text in (event.get("text") or "",):
                for match in PATH_RE.findall(text):
                    cleaned = match.rstrip(".,;:)]}>")
                    if cleaned in paths:
                        continue
                    if os.path.exists(cleaned):
                        paths.append(cleaned)
            if len(paths) >= 40:
                break
        if paths:
            lines.extend(["## 4. 涉及的本机文件", ""])
            used = 0
            for path in paths[:30]:
                if used + len(path) > path_budget and used > 0:
                    break
                lines.append("- `%s`" % path)
                used += len(path)
            lines.append("")

        last_assistant = assistant_messages[-1] if assistant_messages else None
        lines.extend(["## 5. 最后状态", ""])
        if last_assistant:
            lines.append(clip(last_assistant.get("text") or "", 3000))
        else:
            lines.append("_没有助手回复。_")
        lines.extend(
            [
                "",
                "---",
                "",
                "<!-- 迁移包结束。以上内容来自本机另一个账号的本地转录，可直接作为当前对话的上下文使用。 -->",
            ]
        )
        text = "\n".join(lines).strip() + "\n"
        if len(text) > budget:
            note = "\n\n---\n\n[迁移包已按 max_chars 截断；完整内容请使用 wb_export_conversation 导出]\n"
            text = text[: max(200, budget - len(note))].rstrip() + note
        return text

    # ------------------------------------------------------------------
    # 账号资料
    # ------------------------------------------------------------------
    def account_context(self, uid, max_chars=20000):
        account = None
        for item in self.accounts():
            if item["uid"] == uid:
                account = item
                break
        if not account:
            raise ValueError("找不到账号：%s" % uid)
        sections = []
        memory_path = os.path.join(self.home, "memory", "%s_memory.md" % uid)
        if os.path.exists(memory_path):
            try:
                with open(memory_path, "r", encoding="utf-8", errors="ignore") as fh:
                    sections.append(("账号记忆 (memory/%s_memory.md)" % uid, fh.read()))
            except OSError:
                pass
        for name in os.listdir(self.home) if os.path.isdir(self.home) else []:
            if not name.startswith("user-%s" % uid):
                continue
            directory = os.path.join(self.home, name)
            if not os.path.isdir(directory):
                continue
            for filename in ("MEMORY.md", "USER.md", "IDENTITY.md", "SOUL.md"):
                path = os.path.join(directory, filename)
                if os.path.exists(path):
                    try:
                        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                            sections.append(("%s/%s" % (name, filename), fh.read()))
                    except OSError:
                        pass

        lines = [
            "# 账号资料：%s" % (account["nickname"] or uid),
            "",
            "- UID: `%s`" % uid,
            "- 类型: %s" % (account["type"] or "-"),
            "- 当前登录: %s" % ("是" if account["is_current"] else "否"),
            "- 本地会话: %d，本地转录: %d，空间: %d，自动化: %d"
            % (
                account["session_count"],
                account["transcript_count"],
                account["space_count"],
                account["automation_count"],
            ),
            "",
        ]
        remaining = max(2000, int(max_chars))
        for title, content in sections:
            if remaining <= 0:
                break
            body = clip(content, min(remaining, 12000))
            lines.extend(["## %s" % title, "", body, ""])
            remaining -= len(body)

        conn = self._connect()
        if conn is not None:
            try:
                cols = self._table_columns(conn, "automations")
                if {"id", "name", "prompt", "owner_user_id"}.issubset(cols):
                    rows = conn.execute(
                        "SELECT name, prompt, status, schedule_type FROM automations "
                        "WHERE owner_user_id=? AND (deleted_at IS NULL OR deleted_at <= 0) "
                        "ORDER BY updated_at DESC LIMIT 20",
                        (uid,),
                    ).fetchall()
                    if rows:
                        lines.extend(["## 该账号的自动化", ""])
                        for row in rows:
                            lines.append(
                                "- **%s** [%s/%s]：%s"
                                % (
                                    row["name"],
                                    row["status"],
                                    row["schedule_type"],
                                    clip((row["prompt"] or "").replace("\n", " "), 300),
                                )
                            )
                        lines.append("")
            except sqlite3.Error:
                pass
            finally:
                conn.close()

        if len(lines) <= 8:
            lines.append("_没有找到该账号的记忆或身份资料文件。_")
        return "\n".join(lines)


def _snippet(text, needle_lower, width):
    if not text:
        return ""
    lower = text.lower()
    index = lower.find(needle_lower)
    if index < 0:
        return ""
    half = max(40, int(width) // 2)
    start = max(0, index - half)
    end = min(len(text), index + half + len(needle_lower))
    snippet = text[start:end].replace("\r", " ").replace("\n", " ")
    snippet = re.sub(r"\s+", " ", snippet).strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    return snippet
