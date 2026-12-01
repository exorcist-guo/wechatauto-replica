"""增量同步回归测试，使用合成分片和独立 SQLite 目标库。"""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from wechatauto.db import WeChatDB
from wechatauto.sync import SCHEMA, sync_batch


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
