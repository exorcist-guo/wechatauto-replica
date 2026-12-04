"""查看器富文本和附件导出的回归测试。"""

import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from wechatauto.sync import SCHEMA
from wechatauto.viewer import ViewerServer, message_details


class ViewerMediaTests(unittest.TestCase):
    def test_cards_and_quotes_render_without_xml(self):
        quote = message_details(
            "文件/链接/卡片",
            'wxid_demo:\n<msg><appmsg><type>57</type><title>收到</title>'
            '<refermsg><displayname>群友</displayname><content>原消息</content></refermsg>'
            '</appmsg></msg>',
        )
        self.assertEqual(quote, {"label": "引用", "content": "收到", "quote": "群友：原消息"})
        location = message_details("位置", '<location poiname="站点" label="地址"/>')
        self.assertEqual(location, {"content": "站点 · 地址"})
        unsafe_url = message_details(
            "文件/链接/卡片",
            '<appmsg><type>5</type><title>链接</title><url>javascript:alert(1)</url></appmsg>',
        )
        self.assertNotIn("link_url", unsafe_url)

    def test_attach_and_stream_by_archive_id(self):
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "messages.sqlite3"
            with closing(sqlite3.connect(database)) as conn, conn:
                conn.executescript(SCHEMA)
                conn.executemany("""
                    INSERT INTO wechat_messages
                    VALUES (?, 'account', 'filehelper', ?, 178, ?, '', ?, 1, ?, 1)
                """, [
                    (6, "message_2.db", 1, "语音", ""),
                    (7, "message_3.db", 2, "视频", ""),
                    (8, "message_4.db", 3, "文件/链接/卡片", '<appmsg><type>6</type><title>文件.txt</title></appmsg>'),
                    (9, "message_5.db", 4, "文件/链接/卡片", '<appmsg><type>19</type><title>聊天记录</title></appmsg>'),
                ])
            with ViewerServer(database, 0) as server:
                worker = threading.Thread(target=server.serve_forever)
                worker.start()
                base = f"http://127.0.0.1:{server.server_port}"
                try:
                    self.check_exports(base)
                finally:
                    server.shutdown()
                    worker.join()

    def check_exports(self, base):
        def write(name, data, expected_shard):
            def save(chat, source_id, *, save_dir, shard, **options):
                self.assertEqual((chat, source_id, shard), ("filehelper", 178, expected_shard))
                if name.endswith(".wav"):
                    self.assertTrue(options["to_wav"])
                path = Path(save_dir) / name
                path.write_bytes(data)
                return str(path)
            return save

        with patch("wechatauto.db.WeChatDB") as db, patch("wechatauto.media.MediaDownloader") as factory:
            db.return_value.account = "account"
            media = factory.return_value
            media.download_voice.side_effect = write("voice.wav", b"voice", "message_2.db")
            media.download_video.side_effect = write("video.mp4", b"sample video", "message_3.db")
            media.download_file.side_effect = write("filehelper_178_文件.txt", b"file", "message_4.db")

            def save_forward(*args, **options):
                saved = write("转发附件.txt", b"forward", "message_5.db")(*args, **options)
                return {"total": 2, "files": [{"path": saved, "md5_ok": True}]}

            media.download_forward_files.side_effect = save_forward
            with self.assertRaises(HTTPError) as forbidden:
                urlopen(Request(base + "/api/media/6", method="POST"), timeout=3)
            self.assertEqual(forbidden.exception.code, 403)

            for ident, mime, payload in [
                (6, "audio/wav", b"voice"), (7, "video/mp4", b"sample video"),
                (8, "application/octet-stream", b"file"), (9, "application/octet-stream", b"forward"),
            ]:
                with self.subTest(ident=ident):
                    export = Request(base + f"/api/media/{ident}", method="POST", headers={"Origin": base})
                    with urlopen(export, timeout=3) as response:
                        result = json.load(response)
                    attachment = result["attachments"][0]
                    if ident == 9:
                        self.assertEqual(result["missing"], 1)
                    with urlopen(base + attachment["url"], timeout=3) as response:
                        self.assertEqual(response.headers["Content-Type"], mime)
                        self.assertEqual(response.read(), payload)
                    if ident == 7:
                        part = Request(base + attachment["url"], headers={"Range": "bytes=1-3"})
                        with urlopen(part, timeout=3) as response:
                            self.assertEqual(response.status, 206)
                            self.assertEqual(response.read(), payload[1:4])
