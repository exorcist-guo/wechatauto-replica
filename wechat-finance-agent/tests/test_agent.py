"""使用合成消息验证双供应商采集和模型草稿流程。"""

from contextlib import closing
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import unittest

from finance_agent.extract import ChatCompletions, explicit_confirmation, extract_batch, quote_supports
from finance_agent.store import list_drafts, load_suppliers, open_finance, status, sync_archive


class AgentTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "archive.sqlite3"
        self.finance = Path(temp.name) / "finance.sqlite3"
        config = Path(__file__).resolve().parents[1] / "config" / "suppliers.example.json"
        self.suppliers = load_suppliers(config)
        with closing(sqlite3.connect(self.source)) as conn, conn:
            conn.executescript("""
                CREATE TABLE wechat_chat_names (
                    account, chat_username, display_name
                );
                CREATE TABLE wechat_messages (
                    id INTEGER PRIMARY KEY, account, chat_username, shard, local_id,
                    sender_username, message_type, create_time, content
                );
            """)
            conn.executemany(
                "INSERT INTO wechat_chat_names VALUES ('account', ?, ?)",
                [("y@chatroom", self.suppliers[0]["group_name"]),
                 ("x@chatroom", self.suppliers[1]["group_name"]),
                 ("third@chatroom", "未确认群")],
            )
            conn.executemany("""
                INSERT INTO wechat_messages
                VALUES (?, 'account', ?, 'message_0.db', ?, '', ?, 1796188800, ?)
            """, [
                (11, "y@chatroom", 8, "文本", "已确认 2 位，合计 HKD 120，电话 13912345678"),
                (12, "x@chatroom", 8, "图片", "图片正文"),
                (13, "x@chatroom", 9, "文本", "已收到"),
                (14, "third@chatroom", 7, "文本", "范围外"),
            ])

    def import_messages(self):
        return sync_archive(self.source, self.finance, self.suppliers, batch_size=1)

    def test_import_only_confirmed_groups_and_reuse_binding(self):
        first = self.import_messages()
        self.assertEqual(first["supplier_a"]["inserted"], 1)
        self.assertEqual(first["supplier_b"]["inserted"], 2)
        with closing(sqlite3.connect(self.source)) as conn, conn:
            conn.execute("UPDATE wechat_chat_names SET display_name='群已改名' WHERE chat_username='y@chatroom'")
        self.assertTrue(all(item["inserted"] == 0 for item in self.import_messages().values()))
        with closing(open_finance(self.finance)) as conn:
            self.assertEqual({row["source_id"] for row in conn.execute("SELECT source_id FROM inbox")}, {11, 12, 13})
            self.assertEqual(sum(item["pending"] for item in status(conn)), 2)

    def test_invalid_evidence_leaves_messages_pending(self):
        self.import_messages()

        class InvalidProvider:
            model = "fixture"

            def extract(self, payload):
                return {"events": [example_event(999)]}

        with closing(open_finance(self.finance)) as conn:
            with self.assertRaisesRegex(ValueError, "证据"):
                extract_batch(conn, InvalidProvider())
            self.assertEqual(list_drafts(conn, 10), [])
            self.assertEqual(sum(item["pending"] for item in status(conn)), 2)

    def test_unsupported_amount_remains_empty(self):
        self.import_messages()

        class UnsupportedAmountProvider:
            model = "fixture"

            def extract(self, payload):
                event = example_event(payload["current"][0]["id"])
                event["amount"] = "999"
                return {"events": [event]}

        with closing(open_finance(self.finance)) as conn:
            self.assertEqual(extract_batch(conn, UnsupportedAmountProvider())["drafts"], 1)
            draft, = list_drafts(conn, 10)
            self.assertIsNone(draft["amount"])
            self.assertIn("amount 缺少可核对的原文", draft["review_notes"])
            self.assertEqual(draft["field_evidence"]["people"]["source_message_id"], 11)

    def test_unit_price_does_not_support_total_amount(self):
        excerpt = "每位 60 港币"
        self.assertTrue(quote_supports("unit_price", "60.00", excerpt, {}))
        self.assertFalse(quote_supports("amount", "60", excerpt, {}))
        self.assertFalse(quote_supports("amount", "240", "4 位，每位 60 港币", {}))

    def test_acknowledgement_is_not_a_confirmed_booking(self):
        self.assertFalse(explicit_confirmation("收到"))
        self.assertFalse(explicit_confirmation("已留 4 位，订单待确认"))
        self.assertTrue(explicit_confirmation("订单 F-100 已确认"))

    def test_models_one_supplier_and_commits_draft_with_evidence(self):
        self.import_messages()
        captured = []

        class FakeModelHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                data = json.loads(request["messages"][1]["content"])
                captured.append((self.path, data))
                event = example_event(data["current"][0]["id"])
                result = {"events": [event] if data["supplier_code"] == "supplier_a" else []}
                response = json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), FakeModelHandler) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                model = ChatCompletions(f"http://127.0.0.1:{server.server_port}/v1", "fixture", "fixture")
                with closing(open_finance(self.finance)) as conn:
                    self.assertEqual(extract_batch(conn, model), {"read": 1, "drafts": 1})
                    self.assertEqual(extract_batch(conn, model), {"read": 1, "drafts": 0})
                    self.assertEqual(extract_batch(conn, model), {"read": 0, "drafts": 0})
                    draft, = list_drafts(conn, 10)
                    self.assertEqual((draft["amount"], draft["source_message_ids"]), ("120", [11]))
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual([entry[1]["supplier_code"] for entry in captured], ["supplier_a", "supplier_b"])
        self.assertEqual(captured[0][0], "/v1/chat/completions")
        outgoing = captured[0][1]["current"][0]["content"]
        self.assertNotIn("13912345678", outgoing)
        self.assertIn("[已遮蔽]", outgoing)


def example_event(evidence_id):
    return {
        "event_type": "confirmation",
        "service_date": None,
        "supplier_order_no": None,
        "people": 2,
        "amount": "120",
        "unit_price": None,
        "currency": "HKD",
        "evidence_ids": [evidence_id],
        "review_notes": ["缺少服务日期"],
        "field_evidence": {
            "event_type": {"id": evidence_id, "quote": "已确认"},
            "people": {"id": evidence_id, "quote": "2 位"},
            "amount": {"id": evidence_id, "quote": "合计 HKD 120"},
            "currency": {"id": evidence_id, "quote": "HKD"},
        },
    }
