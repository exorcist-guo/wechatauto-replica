"""在本机浏览采集库中的微信消息。"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .sync import DB_NAME

ASSETS = Path(__file__).with_name("message_viewer")
FILES = {
    "/": ("index.html", "text/html"),
    "/viewer.css": ("viewer.css", "text/css"),
    "/viewer.js": ("viewer.js", "text/javascript"),
}
PAGE_SIZE = 60


def dashboard(conn):
    chats = conn.execute("""
        WITH grouped AS (
            SELECT account, chat_username, COUNT(*) AS message_count,
                   MAX(create_time) AS latest_message_at
            FROM wechat_messages GROUP BY account, chat_username
        ), chats AS (
            SELECT account, chat_username FROM grouped
            UNION
            SELECT account, chat_username FROM wechat_sync_state
        )
        SELECT chats.account, chats.chat_username, COALESCE(message_count, 0) AS message_count,
               latest_message_at, last_success_at
        FROM chats
        LEFT JOIN grouped USING (account, chat_username)
        LEFT JOIN wechat_sync_state USING (account, chat_username)
        ORDER BY latest_message_at DESC, chats.chat_username, chats.account
    """).fetchall()
    return {"chats": [dict(chat) for chat in chats]}


def messages(conn, params):
    account = params.get("account")
    chat = params.get("chat")
    if not account or not chat:
        raise ValueError("请选择会话")
    conditions = ["account = ?", "chat_username = ?"]
    values = [account, chat]
    query = params.get("q", "").strip()
    if query:
        conditions.append("(instr(lower(content), lower(?)) > 0 "
                          "OR instr(lower(sender_username), lower(?)) > 0)")
        values.extend((query, query))
    for key, operator in (("start", ">="), ("end", "<")):
        if key in params:
            conditions.append(f"create_time {operator} ?")
            values.append(int(params[key]))
    if "start" in params and "end" in params and int(params["start"]) >= int(params["end"]):
        raise ValueError("日期范围无效")
    if "cursor" in params:
        key = json.loads(params["cursor"])
        if (not isinstance(key, list) or len(key) != 3 or type(key[0]) is not int
                or not isinstance(key[1], str) or type(key[2]) is not int):
            raise ValueError("消息分页位置无效")
        conditions.append("(sort_seq, shard, local_id) < (?, ?, ?)")
        values.extend(key)
    where = " AND ".join(conditions)
    rows = conn.execute(f"""
        SELECT local_id, sort_seq, shard, sender_username, message_type, create_time, content
        FROM wechat_messages WHERE {where}
        ORDER BY sort_seq DESC, shard DESC, local_id DESC LIMIT ?
    """, (*values, PAGE_SIZE + 1)).fetchall()
    cursor = None
    if len(rows) > PAGE_SIZE:
        rows = rows[:PAGE_SIZE]
        last = rows[-1]
        cursor = json.dumps([last["sort_seq"], last["shard"], last["local_id"]])
    return {"messages": [dict(row) for row in rows], "next_cursor": cursor}


class ViewerServer(ThreadingHTTPServer):
    def __init__(self, database, port):
        self.database_uri = database.as_uri() + "?mode=ro"
        super().__init__(("127.0.0.1", port), ViewerHandler)


class ViewerHandler(BaseHTTPRequestHandler):
    def send_body(self, status, body, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, payload, status=HTTPStatus.OK):
        self.send_body(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       "application/json")

    def do_GET(self):
        port = self.server.server_port
        if self.headers.get("Host") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self.send_json({"error": "请使用本机地址打开页面"}, HTTPStatus.FORBIDDEN)
            return
        route = urlsplit(self.path)
        if route.path in FILES:
            name, mime = FILES[route.path]
            self.send_body(HTTPStatus.OK, (ASSETS / name).read_bytes(), mime)
            return
        if route.path not in {"/api/chats", "/api/messages"}:
            self.send_json({"error": "页面不存在"}, HTTPStatus.NOT_FOUND)
            return
        try:
            params = {key: value[-1] for key, value in parse_qs(
                route.query, max_num_fields=10).items()}
            with closing(sqlite3.connect(self.server.database_uri, uri=True, timeout=5)) as conn:
                conn.row_factory = sqlite3.Row
                result = dashboard(conn) if route.path == "/api/chats" else messages(conn, params)
            self.send_json(result)
        except (ValueError, OverflowError):
            self.send_json({"error": "查询参数无效，请检查日期或刷新页面"}, HTTPStatus.BAD_REQUEST)
        except sqlite3.Error:
            self.send_json({"error": "暂时无法读取采集库，请确认同步已运行并稍后刷新"},
                           HTTPStatus.SERVICE_UNAVAILABLE)

    def log_message(self, format, *args):
        # 查询参数可能包含正文关键词，避免将请求地址写入日志。
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读查看本机 SQLite 采集库")
    directory = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "wechatauto_sync"
    parser.add_argument("--database", type=Path, default=directory / DB_NAME)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间")
    try:
        with ViewerServer(args.database.resolve(), args.port) as server:
            print(f"微信消息查看器 http://127.0.0.1:{server.server_port}/", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    except OSError as exc:
        parser.exit(1, f"无法启动查看器：{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
