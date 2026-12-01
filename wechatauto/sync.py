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

SCHEMA = """
CREATE TABLE IF NOT EXISTS wechat_messages (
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
    PRIMARY KEY (account, chat_username, shard, local_id)
);
CREATE INDEX IF NOT EXISTS wechat_messages_chat_order
    ON wechat_messages (account, chat_username, sort_seq, shard, local_id);
CREATE TABLE IF NOT EXISTS wechat_sync_state (
    account TEXT NOT NULL,
    chat_username TEXT NOT NULL,
    state TEXT NOT NULL,
    last_success_at INTEGER NOT NULL,
    PRIMARY KEY (account, chat_username)
);
"""


def cursor(row):
    return (row["sort_seq"], row["shard"], row["local_id"])


def latest(source, chat):
    rows = source.get_sync_messages(chat, limit=1, newest=True)
    return cursor(rows[0]) if rows else None


def advance(source, chat, state, now, batch, repair_seconds, repair_interval):
    """处理一个主批次和至多一个补扫批次，返回消息及是否还有已知积压。"""
    if state["phase"] == "backfill":
        rows = source.get_sync_messages(chat, after=state["position"],
                                       through=state["ceiling"], since_time=state["since"],
                                       limit=batch)
        if len(rows) == batch:
            state["position"] = cursor(rows[-1])
            return rows, True
        state["position"] = state.pop("ceiling")
        state["phase"] = "live"
        return rows, True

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
                                          limit=batch)
        if len(recent) == batch:
            repair["position"] = cursor(recent[-1])
        else:
            state["repair"] = None
            state["next_repair"] = now + repair_interval
        return rows + recent, len(rows) == batch or state["repair"] is not None
    return rows, len(rows) == batch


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
            rows, pending = [], backfill
        else:
            state = json.loads(entry[0])
            rows, pending = advance(source, chat, state, now, batch,
                                    repair_seconds, repair_interval)

        inserted = conn.executemany(
            """
            INSERT INTO wechat_messages (
                account, chat_username, shard, local_id, sort_seq, sender_username,
                message_type, create_time, content, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (account, chat_username, shard, local_id) DO NOTHING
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
    return len(rows), inserted, pending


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
            conn.executescript(SCHEMA)
            last_success = dict(conn.execute(
                "SELECT chat_username, last_success_at FROM wechat_sync_state WHERE account=?",
                (source.account,),
            ))
            chats.sort(key=lambda chat: last_success.get(chat, 0))
            return sync_round(
                conn, source, chats, budget=args.budget, batch=args.batch_size,
                backfill_days=args.backfill_days, repair_seconds=args.repair_seconds,
                repair_interval=args.repair_interval,
            )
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
