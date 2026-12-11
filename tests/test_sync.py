"""增量同步回归测试，使用合成分片和独立 SQLite 目标库。"""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from wechatauto.db import WeChatDB
from wechatauto.sync import (
    MESSAGE_TABLE, SCHEMA, prepare_database, sync_batch, sync_group_names, sync_sender_names,
)
from wechatauto.viewer import dashboard, messages


class SyncTests(unittest.TestCase):
    chat = "filehelper"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.table = "Msg_" + hashlib.md5(self.chat.encode()).hexdigest()
        self.shards = ["message_0.db", "message_1.db"]
        self.source = WeChatDB.__new__(WeChatDB)
        self.source.account = "account"
        self.source._message_dbs = lambda: self.shards
        self.source._open = self.open_shard
        for shard in self.shards:
            with closing(self.open_shard(shard)) as conn:
                conn.executescript(f"""
                    CREATE TABLE {self.table} (
                        local_id INTEGER, local_type INTEGER, real_sender_id INTEGER,
                        create_time INTEGER, message_content TEXT, source TEXT,
                        packed_info_data BLOB, compress_content BLOB, server_id INTEGER,
                        sort_seq INTEGER
                    );
                    CREATE TABLE Name2Id (user_name TEXT);
                    INSERT INTO Name2Id VALUES ('wxid_test');
                """)
        self.dest = sqlite3.connect(":memory:")
        self.addCleanup(self.dest.close)
        self.dest.executescript(SCHEMA)

    def open_shard(self, shard):
        conn = sqlite3.connect(self.root / shard)
        conn.row_factory = sqlite3.Row
        return conn

    def append(self, shard, local_id, seq, timestamp):
        with closing(self.open_shard(self.shards[shard])) as conn, conn:
            conn.execute(f"INSERT INTO {self.table} VALUES (?, 1, 1, ?, ?, NULL, NULL, NULL, 0, ?)",
                         (local_id, timestamp, str(local_id), seq))

    def run_batch(self, now=100_000, batch=2, days=0):
        return sync_batch(self.dest, self.source, self.chat, now=now, batch=batch,
                          backfill_days=days, repair_seconds=600, repair_interval=60)

    def messages(self):
        return self.dest.execute(
            "SELECT shard, local_id, sort_seq FROM wechat_messages ORDER BY sort_seq, shard, local_id"
        ).fetchall()

    def state(self):
        return self.dest.execute("SELECT state FROM wechat_sync_state").fetchone()

    def test_equal_sequence_across_pages_and_shards(self):
        self.run_batch()
        for shard in (0, 1):
            for local_id in (1, 2):
                self.append(shard, local_id, 7, 100_001)
        self.assertEqual(self.run_batch(batch=1)[:2], (1, 1))
        for _ in range(4):
            self.run_batch(batch=1)
        self.assertEqual(self.messages(), [(shard, lid, 7) for shard in self.shards for lid in (1, 2)])
        self.assertEqual(self.run_batch(now=100_061, batch=10)[:2], (4, 0))

    def test_rollback_preserves_position_and_batch(self):
        self.run_batch()
        self.append(0, 1, 1, 100_001)
        state = self.state()
        self.dest.executescript("""
            CREATE TRIGGER reject_sync_state BEFORE UPDATE ON wechat_sync_state
            BEGIN SELECT RAISE(ABORT, 'write failed'); END;
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.run_batch()
        self.assertEqual(self.state(), state)
        self.assertEqual(self.messages(), [])
        self.dest.execute("DROP TRIGGER reject_sync_state")
        self.assertEqual(self.run_batch()[:2], (1, 1))

    def test_repair_brings_in_late_row_behind_cursor(self):
        self.append(0, 1, 1, 99_999)
        self.run_batch()
        self.append(0, 3, 3, 100_002)
        self.run_batch()
        self.append(1, 2, 2, 100_001)
        self.assertEqual(self.run_batch(now=100_061, batch=10)[:2], (2, 1))
        self.assertEqual([row[2] for row in self.messages()], [2, 3])

    def test_repair_skips_known_pages_and_reads_only_missing_bodies(self):
        self.run_batch()
        for i in (1, 2, 4, 5):
            self.append(0, i, i, 100_001)
        self.run_batch(batch=10)
        self.append(1, 2, 3, 100_002)  # 与另一分片同号的迟到消息。
        self.append(0, 6, 6, 100_003)  # 主批次与补扫范围重合。
        with patch.object(self.source, "_msg_row_to_dict", wraps=self.source._msg_row_to_dict) as decode:
            self.assertEqual(self.run_batch(now=100_061), (3, 1, True))
            self.assertEqual(self.run_batch(now=100_062), (2, 1, True))
            self.assertEqual(self.run_batch(now=100_063), (2, 0, True))
            self.assertEqual(self.run_batch(now=100_064), (0, 0, False))
            self.assertEqual(decode.call_count, 2)
            self.assertEqual(self.run_batch(now=100_125, batch=10), (6, 0, False))
            self.assertEqual(decode.call_count, 2)
        self.assertEqual(self.dest.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='wechat_messages'"
        ).fetchone(), (6,))
        self.append(0, 7, 7, 100_126)
        self.run_batch(now=100_126)
        self.assertEqual(self.dest.execute("SELECT MAX(id) FROM wechat_messages").fetchone(), (7,))

    def test_backfill_keeps_upper_bound_until_history_is_complete(self):
        self.append(0, 1, 1, 10_000)
        self.append(0, 2, 2, 99_990)
        self.append(1, 3, 3, 99_999)
        self.run_batch(days=1)
        self.append(1, 4, 4, 100_001)
        for _ in range(6):
            self.run_batch(batch=1)
        self.assertEqual([row[2] for row in self.messages()], [2, 3, 4])

    def test_unreadable_shard_prevents_any_progress(self):
        self.run_batch()
        self.append(0, 1, 1, 100_001)
        state = self.state()
        with closing(self.open_shard(self.shards[1])) as conn, conn:
            conn.execute(f"ALTER TABLE {self.table} RENAME COLUMN message_content TO other")
        with self.assertRaises(sqlite3.OperationalError):
            self.run_batch()
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.state(), state)

    def test_viewer_group_name_with_legacy_database_and_renamed_group(self):
        chat = "test@chatroom"
        self.dest.execute("DROP TABLE wechat_chat_names")
        self.dest.execute(
            "INSERT INTO wechat_sync_state VALUES (?, ?, '{}', 1)",
            (self.source.account, chat),
        )
        self.dest.row_factory = sqlite3.Row
        self.assertIsNone(dashboard(self.dest)["chats"][0]["display_name"])

        self.dest.executescript(SCHEMA)
        self.source.group_id_to_name = {chat: "第一个群"}.get
        sync_group_names(self.dest, self.source, [chat, self.chat])
        self.assertEqual(dashboard(self.dest)["chats"][0]["display_name"], "第一个群")

        self.source.group_id_to_name = {chat: "改名后的群"}.get
        sync_group_names(self.dest, self.source, [chat])
        self.source.group_id_to_name = lambda username: username
        sync_group_names(self.dest, self.source, [chat])
        self.assertEqual(dashboard(self.dest)["chats"][0]["display_name"], "改名后的群")

    def test_viewer_sender_names_and_unique_database_ids(self):
        self.run_batch()
        self.append(0, 7, 1, 100_001)
        self.append(1, 7, 2, 100_002)
        self.run_batch()
        self.dest.row_factory = sqlite3.Row
        params = {"account": self.source.account, "chat": self.chat}

        self.dest.execute("DROP TABLE wechat_sender_names")
        legacy = messages(self.dest, {**params, "q": "wxid_test"})["messages"]
        self.assertEqual(len(legacy), 2)
        self.assertIsNone(legacy[0]["sender_name"])
        self.assertEqual({row["id"] for row in legacy}, {"1", "2"})

        self.dest.executescript(SCHEMA)
        self.dest.execute("INSERT INTO wechat_sender_names VALUES ('other', 'wxid_test', '其他账号备注')")
        self.assertIsNone(messages(self.dest, params)["messages"][0]["sender_name"])
        self.source.nickname_map = lambda: {"wxid_test": "群成员昵称"}
        sync_sender_names(self.dest, self.source)
        named = messages(self.dest, {**params, "q": "群成员昵称"})["messages"]
        self.assertEqual([row["sender_name"] for row in named], ["群成员昵称"] * 2)
        self.assertEqual([row["local_id"] for row in named], [7, 7])

    def test_migration_preserves_message_ids_and_data(self):
        legacy_table = MESSAGE_TABLE.replace(
            "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n", ""
        ).replace("UNIQUE (", "PRIMARY KEY (")
        self.dest.execute("DROP TABLE wechat_messages")
        self.dest.execute(legacy_table)
        self.dest.execute("""
            INSERT INTO wechat_messages VALUES
            ('account', 'filehelper', 'message_0.db', 7, 1, 'wxid_test', '文本', 1, '旧消息', 1)
        """)
        self.dest.execute("UPDATE wechat_messages SET rowid = 45")
        params = {"account": "account", "chat": self.chat}
        self.dest.row_factory = sqlite3.Row
        before = messages(self.dest, params)
        self.assertEqual(before["messages"][0]["id"], "45")

        prepare_database(self.dest)
        prepare_database(self.dest)
        self.assertEqual(messages(self.dest, params), before)
        self.dest.execute("DELETE FROM wechat_messages WHERE id = 45")
        self.dest.execute("""
            INSERT INTO wechat_messages (
                account, chat_username, shard, local_id, sort_seq, sender_username,
                message_type, create_time, content, synced_at
            ) VALUES ('account', 'filehelper', 'message_1.db', 7, 2, 'wxid_test', '文本', 2, '新消息', 2)
        """)
        self.assertEqual(messages(self.dest, params)["messages"][0]["id"], "46")

    def test_viewer_renders_group_invitation_system_template(self):
        content = """<?xml version="1.0"?>
        <sysmsg type="sysmsgtemplate"><sysmsgtemplate>
          <content_template type="tmpl_type_profile">
            <template><![CDATA["$inviter$"邀请$invitees$加入了群聊，其他参与人：$others$]]></template>
            <link_list>
              <link name="inviter"><memberlist>
                <member><nickname>邀请者</nickname></member>
              </memberlist></link>
              <link name="invitees"><memberlist>
                <member><nickname>新成员甲</nickname></member>
                <member><username>wxid_beta</username></member>
              </memberlist></link>
              <link name="others"><plain>原有成员</plain></link>
            </link_list>
          </content_template>
        </sysmsgtemplate></sysmsg>"""
        self.dest.executemany("""
            INSERT INTO wechat_messages (
                account, chat_username, shard, local_id, sort_seq, sender_username,
                message_type, create_time, content, synced_at
            ) VALUES ('account', 'test@chatroom', 'message_0.db', ?, ?, '', ?, 1, ?, 1)
        """, [(1, 1, "系统消息", content), (2, 2, "文本", content)])
        self.dest.row_factory = sqlite3.Row
        items = messages(self.dest, {"account": "account", "chat": "test@chatroom"})["messages"]
        self.assertEqual(items[0]["content"], content)
        self.assertEqual(
            items[1]["content"],
            '"邀请者"邀请新成员甲、wxid_beta加入了群聊，其他参与人：原有成员',
        )
        self.assertEqual(self.dest.execute("SELECT content FROM wechat_messages WHERE id = 1").fetchone()[0], content)

    def test_viewer_only_links_saved_image_messages(self):
        self.dest.executemany("""
            INSERT INTO wechat_messages (
                account, chat_username, shard, local_id, sort_seq, sender_username,
                message_type, create_time, content, synced_at
            ) VALUES ('account', 'filehelper', 'message_0.db', ?, ?, '', ?, 1, '', 1)
        """, [(1, 1, "图片"), (2, 2, "图片"), (3, 3, "文本")])
        (self.root / "1.jpg").touch()
        (self.root / "3.jpg").touch()
        self.dest.row_factory = sqlite3.Row
        items = messages(self.dest, {"account": "account", "chat": self.chat}, self.root)["messages"]
        self.assertEqual([item.get("image_url") for item in items], [None, None, "/api/images/1"])
