"""订单上下文检索、业务证据和漏提回查的回归测试。"""

from contextlib import closing
from io import BytesIO
import json
import tempfile
import unittest
from unittest.mock import Mock
from pathlib import Path

from finance_agent.extract import ChatCompletions, attach_voucher_candidates, checked_events, explicit_confirmation, literal_excerpt, model_message, quote_supports
from finance_agent.order_context import find_history
from finance_agent.store import open_finance


def msg(ident, text):
    return {"id": ident, "speaker": 1, "time_hk": "2026-12-05T12:00:00+08:00", "content": text}


def event(ident, text, kind):
    return {"event_type": kind, "service_date": None, "supplier_order_no": None,
            "people": None, "amount": None, "unit_price": None, "currency": None,
            "review_notes": [], "evidence_ids": [ident],
            "field_evidence": {"event_type": {"id": ident, "quote": text}}}


class OrderAccuracyTests(unittest.TestCase):
    def test_incomplete_model_response_retries_same_payload(self):
        provider = ChatCompletions("http://localhost/v1","fixture","fixture")
        def response(content, reason):
            return BytesIO(json.dumps({"choices":[{"message":{"content":content},"finish_reason":reason}]}).encode())
        provider.opener = Mock()
        provider.opener.open.side_effect = [response('{"events":[','length'),response('```json\n{"events":[]}\n```','stop')]
        payload = {"supplier_code":"a","current":[],"context":[]}
        with self.assertLogs("finance_agent.extract",level="WARNING"):
            self.assertEqual(provider.extract(payload),{"events":[]})
        calls = provider.opener.open.call_args_list
        self.assertEqual(len(calls),2)
        for call in calls:
            self.assertEqual(call.kwargs["timeout"],300)
            self.assertEqual(json.loads(json.loads(call.args[0].data)["messages"][1]["content"]),payload)

    def test_scoped_retrieval_far_history_quote_and_slot_candidates(self):
        with tempfile.TemporaryDirectory() as tmp, closing(open_finance(Path(tmp) / "finance.db")) as conn:
            for supplier in ("a", "b"):
                conn.execute("INSERT INTO suppliers(code,name,group_name,account,chat_username) VALUES (?,?,?,?,?)",
                             (supplier, supplier, supplier, supplier, supplier))
            messages = [
                ("a", "订单 F-100 已留位，12月6日 16:00，4位"),
                ("b", "订单 F-100 已留位，12月6日 16:00，4位"),
                ("a", "订单 F-101 已留位，12月6日 16:00，2位"),
                ("a", "订单 F-102 已留位，12月6日 18:00，2位"),
            ] + [("a", "收到")] * 12
            for i, (supplier, content) in enumerate(messages, 1):
                conn.execute("INSERT INTO inbox(id,supplier_code,source_id,shard,local_id,sender_username,"
                             "message_type,message_time,content) VALUES (?,?,?,'s',?,'u','文本',1796443100,?)",
                             (i, supplier, 100 + i, i, content))
            current = [msg(20, "取消 F-100"), msg(21, "12月6日 16:00 那单改成3位"),
                       msg(22, "改成3位\n引用：" + messages[3][1])]
            found, links = find_history(conn, "a", current, model_message)
            self.assertEqual(links[20], {"kind": "exact", "ids": [1]})
            self.assertEqual(links[21], {"kind": "candidates", "ids": [3, 1]})
            self.assertEqual(links[22], {"kind": "exact", "ids": [4]})
            self.assertNotIn(2, found)

    def test_current_anchor_required_and_old_payment_not_reused(self):
        rows = {1: msg(1, "订单 F-100 已付 HKD 240"), 2: msg(2, "取消 F-100")}
        old = event(1, "已付", "payment")
        old["evidence_ids"].append(2)
        cancel = event(2, "取消 F-100", "cancellation")
        cancel.update(amount="240", evidence_ids=[1, 2])
        cancel["field_evidence"]["amount"] = {"id": 1, "quote": "已付 HKD 240"}
        got, = checked_events([old, cancel], rows, {2}, {2: {"kind":"exact","ids":[1]}}, {1:81,2:82})
        self.assertEqual(got["event_type"], "cancellation")
        self.assertIsNone(got["amount"])

    def test_ambiguous_change_provides_candidates_without_assigning_order(self):
        rows = {1: msg(1, "订单 F-100 已留位"), 2: msg(2, "订单 F-101 已留位"), 3: msg(3, "那单改成3位")}
        e = event(3, "改成3位", "change")
        e.update(supplier_order_no="F-101", evidence_ids=[2,3])
        e["field_evidence"]["supplier_order_no"] = {"id":2, "quote":"F-101"}
        got, = checked_events([e],rows,{3},{3:{"kind":"candidates","ids":[1,2]}},{1:31,2:32,3:33})
        self.assertIsNone(got["supplier_order_no"])
        self.assertEqual(got["event_type"], "review")
        self.assertIn("31、32", " ".join(got["review_notes"]))

    def test_coverage_for_missing_action_without_confirming_question_or_quote(self):
        rows = {1:msg(1,"订单 F-100 已确认"), 2:msg(2,"收到\n引用：订单 F-100 已确认"),
                3:msg(3,"取消 F-101"), 4:msg(4,"有7位要唔要？")}
        got, = checked_events([event(2,"订单 F-100 已确认","confirmation")], rows, {2,3,4}, {}, {})
        self.assertEqual((got["event_type"],got["evidence_ids"]), ("review",[3]))
        rows = {1:msg(1,"10:30-11:00 确认用哪一个？"),2:msg(2,"今天有7位要唔要？")}
        got, = checked_events([],rows,{1,2},{},{})
        self.assertEqual((got["event_type"],got["evidence_ids"]),("review",[1]))
        rows = {1:msg(1,"1430-1500确定用哪一个？"),2:msg(2,"需要安排1430还是1500？")}
        self.assertEqual(len(checked_events([],rows,{1,2},{},{})),2)

    def test_confirmation_card_resolves_quoted_date_against_original_day(self):
        text = "明天预订4位，订单 F-120"
        rows = {1:msg(1,text),2:msg(2,"已确认\n引用："+text)}
        rows[2]["time_hk"]="2026-12-06T12:00:00+08:00"
        e = event(2,"已确认","confirmation")
        e.update(people=4,service_date="2026-12-06")
        e["field_evidence"].update(people={"id":2,"quote":"4位"},service_date={"id":2,"quote":"明天"})
        got, = checked_events([e],rows,{2},{2:{"kind":"exact","ids":[1]}},{1:11,2:12})
        self.assertEqual(got["event_type"],"confirmation")
        self.assertEqual((got["people"],got["service_date"]),(4,"2026-12-06"))
        self.assertEqual(got["field_evidence"]["service_date"]["id"],1)

    def test_same_message_payment_number_must_belong_to_amount(self):
        text = "4 位，合计 HKD 240，订单 F-100"
        self.assertFalse(quote_supports("amount","4",text,{}))
        self.assertFalse(quote_supports("amount","100",text,{}))
        self.assertTrue(quote_supports("amount","240",text,{}))
        self.assertTrue(explicit_confirmation("订单已确认，订单总价待确认"))
        self.assertFalse(explicit_confirmation("已留4位，订单待确认"))
        self.assertFalse(literal_excerpt("4位", "已确认14位"))
        self.assertFalse(literal_excerpt("合计60", "合计600港币"))
        self.assertTrue(literal_excerpt("合计600", "合计600港币"))

    def test_group_prefix_and_delta_people(self):
        row = {"id":1,"message_time":1796443200,"message_type":"文本","sender_username":"wxid_demo",
               "content":"wxid_demo:\n订单 F-100 加4位"}
        message = model_message(row, 1)
        self.assertEqual(message["content"], "订单 F-100 加4位")
        e = event(1,"加4位","change")
        e.update(people=4)
        e["field_evidence"]["people"]={"id":1,"quote":"4位"}
        got, = checked_events([e],{1:message},{1},{},{1:11})
        self.assertIsNone(got["people"])
        row.update(message_type="文件/链接/卡片",content="wxid_demo:\n<msg><appmsg><title>改期</title>"
                   "<refermsg><content>订单 F-100 已确认</content></refermsg></appmsg></msg>")
        self.assertEqual(model_message(row,1)["content"],"改期\n引用：订单 F-100 已确认")

    def test_unchanged_order_and_unlabelled_vehicle_identifier(self):
        rows = {1:msg(1, "订单 F-100 与 F-101 均已留位"), 2:msg(2,"取消 F-100，F-101 原样保留")}
        e = event(2,"取消 F-100","cancellation")
        e["supplier_order_no"] = "F-101"
        e["field_evidence"]["supplier_order_no"] = {"id":2,"quote":"F-101"}
        got, = checked_events([e], rows, {2}, {}, {2:12})
        self.assertEqual(got["event_type"],"review")
        self.assertIsNone(got["supplier_order_no"])
        real = event(2,"取消 F-100","cancellation")
        real["supplier_order_no"] = "F-100"
        real["field_evidence"]["supplier_order_no"] = {"id":2,"quote":"F-100"}
        got, = checked_events([e,real,event(2,"原样保留","change")], rows, {2}, {}, {2:12})
        self.assertEqual((got["event_type"],got["supplier_order_no"]),("cancellation","F-100"))
        rows[2] = msg(2, "车牌 ABC123，改到16点")
        e = event(2, "改到16点", "change")
        e["supplier_order_no"] = "ABC123"
        e["field_evidence"]["supplier_order_no"] = {"id":2,"quote":"ABC123"}
        got, = checked_events([e], rows, {2}, {}, {2:12})
        self.assertIsNone(got["supplier_order_no"])

    def test_unique_payment_reference_never_infers_a_plate_or_currency(self):
        rows = {1:msg(1,"F-102 我刚转了 300，没发截图。"),2:msg(2,"车牌 HK-123，已付300")}
        got = checked_events([event(1,"转了 300","payment"),event(2,"已付300","payment")],
                             rows,{1,2},{},{1:11,2:12})
        self.assertEqual(got[0]["supplier_order_no"],"F-102")
        self.assertEqual(got[0]["field_evidence"]["supplier_order_no"],{"id":1,"quote":"F-102"})
        self.assertIsNone(got[0]["currency"])
        self.assertIsNone(got[1]["supplier_order_no"])

    def test_voucher_links_only_nearby_images_from_same_supplier_and_sender(self):
        with tempfile.TemporaryDirectory() as tmp, closing(open_finance(Path(tmp) / "finance.db")) as conn:
            for supplier in ("a", "b"):
                conn.execute("INSERT INTO suppliers VALUES (?,?,?,?,?,0)",(supplier,supplier,supplier,supplier,supplier))
            conn.executemany("""INSERT INTO inbox(id,supplier_code,source_id,shard,local_id,sender_username,
                message_time,message_type,content) VALUES (?, ?, ?, 's', ?, ?, ?, ?, '')""",
                [(i,s,i,i,u,t,k) for i,s,u,t,k in [(1,"a","sender",300,"文本"),(2,"a","sender",330,"图片"),
                    (3,"a","other",330,"图片"),(4,"b","sender",330,"图片"),(5,"a","sender",600,"图片")]])
            messages = {1:msg(1,"付款截图见上图")}
            events = checked_events([],messages,{1},{},{1:1})
            attach_voucher_candidates(conn,"a",[conn.execute("SELECT * FROM inbox WHERE id=1").fetchone()],messages,events)
            self.assertEqual(events[0]["event_type"],"review")
            self.assertEqual(events[0]["evidence_ids"],[1,2])
            self.assertIsNone(events[0]["amount"])
