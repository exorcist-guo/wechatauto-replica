"""把指定会话的增量消息同步到独立的 SQLite 数据库。"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import time
from contextlib import closing
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .db import WeChatDB

LOG = logging.getLogger(__name__)
DB_NAME = "messages.sqlite3"

MESSAGE_TABLE = """
CREATE TABLE IF NOT EXISTS wechat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    chat_username TEXT NOT NULL,
    shard TEXT NOT NULL,
    local_id INTEGER NOT NULL,
    sort_seq INTEGER NOT NULL,
    sender_username TEXT NOT NULL,
    message_type TEXT NOT NULL,
    create_time INTEGER NOT NULL,
    content TEXT NOT NULL,
    synced_at INTEGER NOT NULL,
    UNIQUE (account, chat_username, shard, local_id)
);
"""
MESSAGE_ORDER_INDEX = """
CREATE INDEX IF NOT EXISTS wechat_messages_chat_order
    ON wechat_messages (account, chat_username, sort_seq, shard, local_id);
"""
SCHEMA = MESSAGE_TABLE + MESSAGE_ORDER_INDEX + """
CREATE TABLE IF NOT EXISTS wechat_sync_state (
    account TEXT NOT NULL,
    chat_username TEXT NOT NULL,
    state TEXT NOT NULL,
    last_success_at INTEGER NOT NULL,
    PRIMARY KEY (account, chat_username)
);
CREATE TABLE IF NOT EXISTS wechat_chat_names (
    account TEXT NOT NULL,
    chat_username TEXT NOT NULL,
    display_name TEXT NOT NULL,
    PRIMARY KEY (account, chat_username)
);
CREATE TABLE IF NOT EXISTS wechat_sender_names (
    account TEXT NOT NULL,
    sender_username TEXT NOT NULL,
    display_name TEXT NOT NULL,
    PRIMARY KEY (account, sender_username)
);
CREATE TABLE IF NOT EXISTS wechat_attachment_state (
    message_id INTEGER PRIMARY KEY,
    retry_at INTEGER,
    attempts INTEGER NOT NULL,
    status TEXT NOT NULL
);
"""


def message_id_column(conn):
    """兼容旧库的隐式行号和新库的持久消息 ID。"""
    columns = conn.execute("PRAGMA table_info(wechat_messages)")
    return "id" if any(column[1] == "id" for column in columns) else "rowid"


def prepare_database(conn):
    """初始化采集库，并将旧消息的行号保留为持久 ID。"""
    conn.executescript(SCHEMA)
    if message_id_column(conn) == "id":
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if message_id_column(conn) == "id":
            return
        conn.execute("ALTER TABLE wechat_messages RENAME TO wechat_messages_legacy")
        conn.execute(MESSAGE_TABLE)
        conn.execute("""
            INSERT INTO wechat_messages (
                id, account, chat_username, shard, local_id, sort_seq, sender_username,
                message_type, create_time, content, synced_at
            )
            SELECT rowid, account, chat_username, shard, local_id, sort_seq, sender_username,
                   message_type, create_time, content, synced_at
            FROM wechat_messages_legacy
        """)
        conn.execute("DROP TABLE wechat_messages_legacy")
        conn.execute(MESSAGE_ORDER_INDEX)


def sync_group_names(conn, source, chats):
    """将采集会话的群名保存到查看器使用的数据库。"""
    names = []
    for chat in chats:
        if chat.endswith("@chatroom"):
            name = source.group_id_to_name(chat)
            if name and name != chat:
                names.append((source.account, chat, name))
    if not names:
        return
    with conn:
        conn.executemany("""
            INSERT INTO wechat_chat_names (account, chat_username, display_name)
            VALUES (?, ?, ?)
            ON CONFLICT (account, chat_username) DO UPDATE SET
                display_name=excluded.display_name
            WHERE wechat_chat_names.display_name <> excluded.display_name
        """, names)


def sync_sender_names(conn, source):
    """补全已采集消息的发送者备注或昵称。"""
    senders = conn.execute("""
        SELECT DISTINCT sender_username FROM wechat_messages
        WHERE account = ? AND sender_username <> ''
    """, (source.account,)).fetchall()
    if not senders:
        return
    nicknames = source.nickname_map()
    names = [
        (source.account, sender, name)
        for (sender,) in senders
        if (name := nicknames.get(sender)) and name != sender
    ]
    if not names:
        return
    with conn:
        conn.executemany("""
            INSERT INTO wechat_sender_names (account, sender_username, display_name)
            VALUES (?, ?, ?)
            ON CONFLICT (account, sender_username) DO UPDATE SET
                display_name=excluded.display_name
            WHERE wechat_sender_names.display_name <> excluded.display_name
        """, names)


def cursor(row):
    return (row["sort_seq"], row["shard"], row["local_id"])


def latest(source, chat):
    rows = source.get_sync_messages(chat, limit=1, newest=True, keys_only=True)
    return cursor(rows[0]) if rows else None


def advance(conn, source, chat, state, now, batch, repair_seconds, repair_interval):
    """处理主批次和补扫页，返回待写消息、积压标志及扫描条数。"""
    if state["phase"] == "backfill":
        rows = source.get_sync_messages(chat, after=state["position"],
                                       through=state["ceiling"], since_time=state["since"],
                                       limit=batch)
        if len(rows) == batch:
            state["position"] = cursor(rows[-1])
            return rows, True, len(rows)
        state["position"] = state.pop("ceiling")
        state["phase"] = "live"
        return rows, True, len(rows)

    rows = source.get_sync_messages(chat, after=state["position"], limit=batch)
    if rows:
        state["position"] = cursor(rows[-1])

    if repair_seconds and state["repair"] is None and now >= state["next_repair"]:
        if state["position"] is not None:
            state["repair"] = {
                "position": None,
                "ceiling": state["position"],
                "since": max(state["since"], now - repair_seconds),
            }
        else:
            state["next_repair"] = now + repair_interval

    repair = state["repair"]
    if repair_seconds and repair is not None:
        recent = source.get_sync_messages(chat, after=repair["position"],
                                          through=repair["ceiling"], since_time=repair["since"],
                                          limit=batch, keys_only=True)
        scanned = len(rows) + len(recent)
        # 用完整扫描页推进补扫游标，即使本页全部已归档也要继续下一页。
        if len(recent) == batch:
            repair["position"] = cursor(recent[-1])
        else:
            state["repair"] = None
            state["next_repair"] = now + repair_interval
        pending = len(rows) == batch or state["repair"] is not None
        live_keys = {(row["shard"], row["local_id"]) for row in rows}
        missing = []
        for row in recent:
            key = (row["shard"], row["local_id"])
            if key not in live_keys and not conn.execute(
                "SELECT 1 FROM wechat_messages WHERE account=? AND chat_username=? AND shard=? AND local_id=?",
                (source.account, chat, *key),
            ).fetchone():
                missing.append(key)
        if missing:
            rows.extend(source.get_sync_messages_by_key(chat, missing))
        return rows, pending, scanned
    return rows, len(rows) == batch, len(rows)


def sync_batch(conn, source, chat, *, now, batch, backfill_days,
               repair_seconds, repair_interval):
    key = (source.account, chat)
    # 先锁定状态再读源，避免两个进程用同一个旧游标相互覆盖。
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        entry = conn.execute(
            "SELECT state FROM wechat_sync_state WHERE account=? AND chat_username=?", key
        ).fetchone()
        if entry is None:
            ceiling = latest(source, chat)
            backfill = bool(backfill_days and ceiling is not None)
            state = {
                "phase": "backfill" if backfill else "live",
                "position": None if backfill else ceiling,
                "since": now - backfill_days * 86400 if backfill_days else now + 1,
                "repair": None,
                "next_repair": now + repair_interval,
            }
            if backfill:
                state["ceiling"] = ceiling
            rows, pending, scanned = [], backfill, 0
        else:
            state = json.loads(entry[0])
            rows, pending, scanned = advance(conn, source, chat, state, now, batch,
                                             repair_seconds, repair_interval)

        inserted = conn.executemany(
            """
            INSERT INTO wechat_messages (
                account, chat_username, shard, local_id, sort_seq, sender_username,
                message_type, create_time, content, synced_at
            ) SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10
            WHERE NOT EXISTS (
                SELECT 1 FROM wechat_messages
                WHERE account=?1 AND chat_username=?2 AND shard=?3 AND local_id=?4
            )
            """,
            ((*key, row["shard"], row["local_id"], row["sort_seq"], row["sender_username"],
              row["type"], row["create_time"], row["content"], now) for row in rows),
        ).rowcount
        conn.execute(
            """
            INSERT INTO wechat_sync_state (account, chat_username, state, last_success_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (account, chat_username) DO UPDATE SET
                state=excluded.state, last_success_at=excluded.last_success_at
            """,
            (*key, json.dumps(state), now),
        )
    return scanned, inserted, pending


def sync_round(conn, source, chats, *, budget, **options):
    deadline = time.monotonic() + budget
    pending = list(chats)
    counts = {chat: [0, 0] for chat in pending}
    failures = set()
    while pending and time.monotonic() < deadline:
        # 一轮只处理每个会话的一批，避免单个会话的历史积压独占预算。
        current, pending = pending, []
        for index, chat in enumerate(current):
            if time.monotonic() >= deadline:
                # 保留未处理会话在前，下一次启动也优先做久未成功的会话。
                pending = current[index:] + pending
                break
            try:
                read, inserted, more = sync_batch(
                    conn, source, chat, now=int(time.time()), **options
                )
            except (sqlite3.Error, RuntimeError, OSError, ValueError) as exc:
                failures.add(chat)
                LOG.error("会话 %s 同步失败：%s", chat, exc)
                continue
            counts[chat][0] += read
            counts[chat][1] += inserted
            if more:
                pending.append(chat)

    for chat, (read, inserted) in counts.items():
        status = "失败" if chat in failures else "待续" if chat in pending else "完成"
        LOG.info("会话 %s %s，读取 %d，新增 %d，重复 %d",
                 chat, status, read, inserted, read - inserted)
    return int(bool(failures))


def archive_attachments(conn, source, database, chats, limit=12, use_ui=False):
    """补存已监控会话的新旧图片、文件卡片；缺件退避重试，不占用消息水位。"""
    from .media import MediaDownloader
    from .viewer import message_details, save_message_media

    now = int(time.time())
    rows = conn.execute(f"""
        SELECT m.id, m.message_type, m.content, COALESCE(a.attempts, 0)
        FROM wechat_messages m LEFT JOIN wechat_attachment_state a ON a.message_id=m.id
        WHERE m.account=? AND m.chat_username IN ({','.join('?' for _ in chats)})
          AND m.message_type IN ('图片','文件/链接/卡片')
          AND (a.message_id IS NULL OR a.retry_at<=?)
        ORDER BY COALESCE(a.retry_at,0), m.id LIMIT ?
    """, (source.account, *chats, now, limit)).fetchall()
    media = MediaDownloader(source, image_key_scan_timeout=0)
    for mid, kind, content, attempts in rows:
        status, retry = "已归档", None
        if kind != "图片" and message_details(kind, content).get("media_kind") != "file":
            status = "非附件"
        else:
            # 即使微信窗口无响应、任务被终止，该消息也不会一直堵在队首。
            retry = now + min(7200, 120 * 2 ** min(attempts, 6))
            with conn:
                conn.execute("INSERT OR REPLACE INTO wechat_attachment_state VALUES (?,?,?,?)",
                             (mid, retry, attempts + 1, "待补存"))
            try:
                save_message_media(database, mid, media=media, image_tier="full", use_ui=use_ui)
                retry = None
            except Exception as exc:
                status = "待补存：" + type(exc).__name__
                LOG.info("附件 ID %d %s，下轮到期重试", mid, status)
        with conn:
            conn.execute("""INSERT OR REPLACE INTO wechat_attachment_state
                (message_id,retry_at,attempts,status) VALUES (?,?,?,?)""",
                         (mid, retry, attempts + 1, status))


def main(argv=None):
    parser = argparse.ArgumentParser(description="定时同步微信本地会话到独立 SQLite")
    parser.add_argument("--chat", action="append", required=True, help="会话 username，可重复")
    parser.add_argument("--account", help="微信账号目录名称，用于固定来源账号")
    parser.add_argument("--database", type=Path, help="目标 SQLite 文件路径")
    parser.add_argument("--log-file", type=Path, help="写入轮换执行日志，默认打印到终端")
    parser.add_argument("--backfill-days", type=int, default=0, help="首次补采天数，默认从当前水位开始")
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument("--budget", type=float, default=45, help="本轮开始新批次的时间预算（秒）")
    parser.add_argument("--repair-seconds", type=int, default=600, help="补扫窗口秒数；0 关闭")
    parser.add_argument("--repair-interval", type=int, default=60, help="两次补扫间隔秒数")
    parser.add_argument("--attachment-ui", action="store_true", help="图片缓存无法导出时允许用微信窗口另存，适合专用电脑")
    args = parser.parse_args(argv)
    if (args.backfill_days < 0 or args.batch_size < 1
            or not math.isfinite(args.budget) or args.budget <= 0
            or args.repair_seconds < 0 or args.repair_interval <= 0):
        parser.error("批量大小、执行预算和补扫间隔须为正数，补采天数和补扫窗口须非负")
    chats = list(dict.fromkeys(chat.strip() for chat in args.chat))
    if any(not (chat.startswith("wxid_") or chat.endswith("@chatroom") or chat == "filehelper")
           for chat in chats):
        parser.error("--chat 使用 wxid_*、xxx@chatroom 或 filehelper")
    default_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "wechatauto_sync"

    handler = None
    try:
        path = (args.database or default_dir / DB_NAME).resolve()
        if args.log_file and args.log_file.resolve() == path:
            raise ValueError("数据库和日志必须使用不同的文件")
        if args.log_file:
            args.log_file.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(args.log_file, maxBytes=2_000_000,
                                          backupCount=3, encoding="utf-8")
        else:
            handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(handler)
        LOG.setLevel(logging.INFO)

        source = WeChatDB(account=args.account)
        if args.account and source.account != args.account:
            raise RuntimeError("微信读取器选择了其他账号，本轮已停止")
        if any(path.is_relative_to(Path(directory).resolve())
               for directory in (source.account_dir, source.workdir)):
            raise ValueError("目标数据库必须与微信数据目录及解密缓存分开")
        path.parent.mkdir(parents=True, exist_ok=True)

        with closing(sqlite3.connect(path, timeout=10)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            prepare_database(conn)
            try:
                sync_group_names(conn, source, chats)
            except (sqlite3.Error, RuntimeError, OSError, ValueError):
                LOG.warning("本轮未能更新群名，继续同步消息")
            last_success = dict(conn.execute(
                "SELECT chat_username, last_success_at FROM wechat_sync_state WHERE account=?",
                (source.account,),
            ))
            chats.sort(key=lambda chat: last_success.get(chat, 0))
            result = sync_round(
                conn, source, chats, budget=args.budget, batch=args.batch_size,
                backfill_days=args.backfill_days, repair_seconds=args.repair_seconds,
                repair_interval=args.repair_interval,
            )
            try:
                sync_sender_names(conn, source)
            except (sqlite3.Error, RuntimeError, OSError, ValueError):
                LOG.warning("本轮未能更新发送者名称")
            archive_attachments(conn, source, path, chats, use_ui=args.attachment_ui)
            return result
    except (sqlite3.Error, RuntimeError, OSError, ValueError) as exc:
        if handler is None:
            parser.exit(1, f"{exc}\n")
        LOG.error("本轮同步失败：%s", exc)
        return 1
    finally:
        if handler is not None:
            LOG.removeHandler(handler)
            handler.close()


if __name__ == "__main__":
    raise SystemExit(main())
