"""从微信采集库导入供应商消息，并维护独立财务收件箱。"""

from contextlib import closing
import json
from pathlib import Path
import sqlite3


APPLICATION_ID = 0x57464147
PROCESSABLE_MESSAGE = """(
    message_type='文本'
    OR (message_type='文件/链接/卡片' AND instr(content, '<refermsg>') > 0)
)"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS suppliers (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    group_name TEXT NOT NULL,
    account TEXT NOT NULL,
    chat_username TEXT NOT NULL,
    last_source_id INTEGER NOT NULL DEFAULT 0,
    UNIQUE (account, chat_username)
);
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY,
    supplier_code TEXT NOT NULL REFERENCES suppliers(code),
    source_id INTEGER NOT NULL,
    shard TEXT NOT NULL,
    local_id INTEGER NOT NULL,
    sender_username TEXT NOT NULL,
    message_type TEXT NOT NULL,
    message_time INTEGER NOT NULL,
    content TEXT NOT NULL,
    processed_at INTEGER,
    UNIQUE (supplier_code, shard, local_id)
);
CREATE INDEX IF NOT EXISTS inbox_processing ON inbox(supplier_code, processed_at, id);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY,
    supplier_code TEXT NOT NULL REFERENCES suppliers(code),
    batch_key TEXT NOT NULL,
    event_index INTEGER NOT NULL,
    model TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    service_date TEXT,
    supplier_order_no TEXT,
    people INTEGER,
    amount TEXT,
    currency TEXT,
    review_notes TEXT NOT NULL,
    UNIQUE (batch_key, event_index)
);
CREATE TABLE IF NOT EXISTS draft_evidence (
    draft_id INTEGER NOT NULL REFERENCES drafts(id),
    inbox_id INTEGER NOT NULL REFERENCES inbox(id),
    PRIMARY KEY (draft_id, inbox_id)
);
CREATE TABLE IF NOT EXISTS draft_fields (
    draft_id INTEGER NOT NULL REFERENCES drafts(id),
    field TEXT NOT NULL,
    value TEXT NOT NULL,
    inbox_id INTEGER NOT NULL REFERENCES inbox(id),
    excerpt TEXT NOT NULL,
    PRIMARY KEY (draft_id, field)
);
"""


def open_finance(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        if app_id != APPLICATION_ID and (
            app_id or conn.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
        ):
            raise ValueError("指定路径不是财务 Agent 数据库")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA}\nPRAGMA application_id={APPLICATION_ID};\nCOMMIT;")
    except BaseException:
        conn.close()
        raise
    return conn


def load_suppliers(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    fields = ("code", "name", "group_name")
    if not isinstance(data, list) or not data:
        raise ValueError("供应商配置必须是非空数组")
    for entry in data:
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(field), str) and entry[field].strip() for field in fields
        ):
            raise ValueError("每个供应商配置须提供 code、name 和 group_name")
    if any(len({entry[field] for entry in data}) != len(data) for field in ("code", "group_name")):
        raise ValueError("供应商代码和群名必须唯一")
    return data


def bind_suppliers(source, finance, suppliers, source_path):
    with finance:
        finance.execute("BEGIN IMMEDIATE")
        previous = finance.execute(
            "SELECT value FROM settings WHERE key='source_path'"
        ).fetchone()
        if previous is not None and previous["value"] != str(source_path):
            raise ValueError("财务库已绑定另一份微信采集库")
        finance.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('source_path', ?)",
            (str(source_path),),
        )
        for supplier in suppliers:
            code, name, group = (supplier[key] for key in ("code", "name", "group_name"))
            binding = finance.execute("SELECT * FROM suppliers WHERE code=?", (code,)).fetchone()
            if binding is not None:
                if binding["group_name"] != group:
                    raise ValueError(f"已有供应商绑定 {name}，请先核对群标识再迁移")
                finance.execute("UPDATE suppliers SET name=? WHERE code=?", (name, code))
                continue
            matches = source.execute("""
                SELECT account, chat_username FROM wechat_chat_names
                WHERE display_name=? AND chat_username LIKE '%@chatroom'
            """, (group,)).fetchall()
            if len(matches) != 1:
                raise ValueError(f"群「{group}」需要在采集库中唯一匹配，当前匹配 {len(matches)} 个")
            finance.execute("""
                INSERT INTO suppliers (code, name, group_name, account, chat_username)
                VALUES (?, ?, ?, ?, ?)
            """, (code, name, group, *matches[0]))


def import_batch(source, finance, supplier_code, limit):
    with finance:
        finance.execute("BEGIN IMMEDIATE")
        binding = finance.execute(
            "SELECT * FROM suppliers WHERE code=?", (supplier_code,)
        ).fetchone()
        rows = source.execute("""
            SELECT id, shard, local_id, sender_username, message_type, create_time, content
            FROM wechat_messages
            WHERE account=? AND chat_username=? AND id>?
            ORDER BY id LIMIT ?
        """, (binding["account"], binding["chat_username"], binding["last_source_id"], limit)).fetchall()
        if not rows:
            return 0, 0
        inserted = finance.executemany("""
            INSERT INTO inbox (
                supplier_code, source_id, shard, local_id,
                sender_username, message_type, message_time, content
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (supplier_code, shard, local_id) DO NOTHING
        """, ((supplier_code, *row) for row in rows)).rowcount
        finance.execute(
            "UPDATE suppliers SET last_source_id=? WHERE code=?", (rows[-1][0], supplier_code)
        )
        return len(rows), inserted


def sync_archive(source_path, finance_path, suppliers, batch_size=500):
    source_path = source_path.resolve(strict=True)
    finance_path = finance_path.resolve()
    if finance_path == source_path or (finance_path.exists() and finance_path.samefile(source_path)):
        raise ValueError("财务库和微信采集库必须是独立文件")
    if batch_size < 1:
        raise ValueError("批大小必须为正数")
    stats = {}
    with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source:
        with closing(open_finance(finance_path)) as finance:
            bind_suppliers(source, finance, suppliers, source_path)
            for supplier in suppliers:
                seen = inserted = 0
                while True:
                    count, added = import_batch(source, finance, supplier["code"], batch_size)
                    seen += count
                    inserted += added
                    if count < batch_size:
                        break
                stats[supplier["code"]] = {"read": seen, "inserted": inserted}
    return stats


def status(conn):
    return [dict(row) for row in conn.execute(f"""
        SELECT s.code, s.name, s.group_name, COUNT(i.id) AS messages,
               SUM(CASE WHEN {PROCESSABLE_MESSAGE} AND i.processed_at IS NULL THEN 1 ELSE 0 END)
                   AS pending,
               (SELECT COUNT(*) FROM drafts d WHERE d.supplier_code=s.code) AS drafts
        FROM suppliers s LEFT JOIN inbox i ON i.supplier_code=s.code
        GROUP BY s.code ORDER BY s.code
    """)]


def list_drafts(conn, limit):
    rows = conn.execute("""
        SELECT id, supplier_code, event_type, service_date, supplier_order_no,
               people, amount, currency, review_notes, model, created_at
        FROM drafts ORDER BY id DESC LIMIT ?
    """, (limit,)).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["review_notes"] = json.loads(item["review_notes"])
        item["source_message_ids"] = [
            value[0] for value in conn.execute("""
                SELECT i.source_id FROM draft_evidence e JOIN inbox i ON i.id=e.inbox_id
                WHERE e.draft_id=? ORDER BY i.source_id
            """, (row["id"],))
        ]
        item["field_evidence"] = {
            field: {"value": value, "source_message_id": source_id, "excerpt": excerpt}
            for field, value, source_id, excerpt in conn.execute("""
                SELECT f.field, f.value, i.source_id, f.excerpt
                FROM draft_fields f JOIN inbox i ON i.id=f.inbox_id
                WHERE f.draft_id=? ORDER BY f.field
            """, (row["id"],))
        }
        item["unit_price"] = item["field_evidence"].get("unit_price", {}).get("value")
        items.append(item)
    return items
