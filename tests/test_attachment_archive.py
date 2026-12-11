"""验证附件补扫不重复导出，并能在文件稍后到达时恢复。"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from wechatauto.media import MediaDownloader
from wechatauto.sync import SCHEMA, archive_attachments


class AttachmentArchiveTests(unittest.TestCase):
    def test_retry_scope_and_file_cards(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root).resolve() / "archive.sqlite3"
            db = sqlite3.connect(path)
            try:
                db.executescript(SCHEMA)
                db.executemany("""INSERT INTO wechat_messages VALUES
                    (?, 'a', ?, 'shard', ?, 1, 'sender', ?, ?, ?, 1)""", [
                    (1, "group", 1, "图片", 1, ""),
                    (2, "group", 2, "文件/链接/卡片", 2, "<appmsg><type>6</type></appmsg>"),
                    (3, "group", 3, "文件/链接/卡片", 3, "<appmsg><type>57</type></appmsg>"),
                    (4, "other", 4, "图片", 4, ""),
                ])
                db.commit()
                source = SimpleNamespace(account="a")
                with patch("wechatauto.viewer.save_message_media", side_effect=[FileNotFoundError(), {}, {}]) as save:
                    archive_attachments(db, source, path, ["group"])
                    archive_attachments(db, source, path, ["group"])
                    self.assertEqual([c.args[1] for c in save.call_args_list], [1, 2])
                    self.assertEqual(save.call_args.kwargs["image_tier"], "full")
                    self.assertFalse(save.call_args.kwargs["use_ui"])
                    db.execute("UPDATE wechat_attachment_state SET retry_at=0 WHERE message_id=1")
                    archive_attachments(db, source, path, ["group"])
                    self.assertEqual([c.args[1] for c in save.call_args_list], [1, 2, 1])
                self.assertEqual(db.execute("SELECT message_id,status FROM wechat_attachment_state ORDER BY 1").fetchall(),
                                 [(1, "已归档"), (2, "已归档"), (3, "非附件")])
            finally:
                db.close()

    def test_background_export_uses_existing_cache_only(self):
        media = MediaDownloader(SimpleNamespace(), image_key_scan_timeout=0)
        self.assertIsNone(media._scan_aes_key())
