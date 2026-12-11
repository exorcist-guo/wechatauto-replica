"""西环飞车对账。消息库只读，识别结果写入独立的 SQLite 库。"""
import argparse
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

def load_profile():
    """角色映射随本机档案迁移，不在源码里记录微信号。"""
    profile = Path(os.environ["LOCALAPPDATA"]) / "wechatauto_sync/xihuan-roles.json"
    if not profile.is_file():
        raise SystemExit("缺少 xihuan-roles.json，请按采集电脑迁移说明恢复角色配置")
    values = json.loads(profile.read_text(encoding="utf-8-sig"))
    group, chat, ops, supplier, finance = (values[k] for k in ("GROUP", "CHAT", "OPS", "SUPPLIER", "FINANCE"))
    if not group or not chat.endswith("@chatroom") or not all((ops, supplier, finance)) or len({ops, supplier, finance}) != 3:
        raise ValueError("西环飞车的群或角色配置无效")
    return group, chat, ops, supplier, finance


GROUP, CHAT, OPS, SUPPLIER, FINANCE = load_profile()
ROLES = {OPS: "本公司运营", SUPPLIER: "供应商", FINANCE: "本公司财务"}
TZ = timezone(timedelta(hours=8))
HHMM = r"(?:[01]\d|2[0-3])[0-5]\d"


def readable(row):
    """导出可读正文，附件地址和微信 XML 中的密钥不进入证据。"""
    item = dict(row)
    text = item["content"] or ""
    prefix = item["sender_username"] + ":"
    if text.startswith(prefix + "\n") or text.startswith(prefix + "\r\n"):
        text = text[len(prefix):].lstrip("\r\n")
    if text.lstrip().startswith("<"):
        try:
            xml = ET.fromstring(text.strip())
            app = xml if xml.tag == "appmsg" else xml.find("appmsg")
            text = "" if app is None else "\n".join(filter(None, [
                app.findtext("title"), app.findtext("des"),
                "引用：" + app.findtext("refermsg/content") if app.findtext("refermsg/content") else "",
            ]))
            if "<" in text:
                text = (app.findtext("title") or "") if app is not None else ""
        except ET.ParseError:
            text = ""
    item["content"] = text or "[" + item["message_type"] + "]"
    item["local_time"] = datetime.fromtimestamp(item["create_time"], TZ).isoformat()
    return item


def exported(row, archive):
    item = readable(row)
    item["sender_role"] = ROLES.get(item["sender_username"], "其他群成员")
    base = archive.with_name(archive.name + ".images")
    files = [p for p in base.glob(str(item["id"]) + ".*") if p.suffix.lower() in (".jpg", ".png", ".webp", ".gif")]
    media = archive.with_name(archive.name + ".media") / str(item["id"])
    if media.is_dir():
        files.extend(media.iterdir())
    item["attachments"] = [str(p) for p in sorted(files) if p.is_file() and p.resolve() == p and not p.is_symlink()]
    return item


def require(condition, message):
    if not condition:
        raise ValueError(message)


def parse_date(value):
    return datetime.strptime(value, "%Y-%m-%d").date()


def resolve_group(db):
    rows = db.execute("SELECT account FROM wechat_chat_names WHERE display_name=? AND chat_username=?",
                      (GROUP, CHAT)).fetchall()
    require(len(rows) == 1, "群档案不存在或有多个采集账号，请确认消息库路径")
    return rows[0][0]


def messages(db, account, start, end):
    return db.execute("""SELECT rowid AS id, create_time, sender_username, message_type, content
        FROM wechat_messages WHERE account=? AND chat_username=? AND create_time>=? AND create_time<?
        ORDER BY create_time, sort_seq, shard, local_id""", (account, CHAT, start, end))


def integer(value, signed=False):
    require(type(value) is int and abs(value) <= 10**12 and (signed or value >= 0), "金额须为整数分，趟数须为非负整数")
    return value


def validate(f, db, account, archive):
    day = parse_date(f["date"])
    require(day.isoformat() == f["date"], "日期格式须为 YYYY-MM-DD")
    require(day <= datetime.now(TZ).date(), "未来用车须延期复核")
    require(isinstance(f["reasons"], list) and all(isinstance(s, str) and s.strip() for s in f["reasons"]), "异常原因须为文本列表")
    require(isinstance(f["evidence"], list) and f["evidence"], "必须提供原消息 ID")
    evidence = {}
    for mid in dict.fromkeys(f["evidence"]):
        require(type(mid) is int and mid > 0, "消息 ID 必须是正整数")
        row = db.execute("""SELECT rowid AS id, create_time, sender_username, message_type, content
          FROM wechat_messages WHERE rowid=? AND account=? AND chat_username=?""", (mid, account, CHAT)).fetchone()
        require(row is not None, f"消息 {mid} 不属于目标会话")
        item = exported(row, archive)
        files = item.pop("attachments")
        item["files"] = [{"name": None, "mime": "image/" + ("jpeg" if Path(name).suffix.lower() == ".jpg" else Path(name).suffix[1:])}
                         if Path(name).parent == archive.with_name(archive.name + ".images")
                         else {"name": Path(name).name, "mime": "application/octet-stream"} for name in files]
        evidence[mid] = item

    def source(item, role):
        require(type(item["id"]) is int and evidence.get(item["id"], {}).get("sender_username") == role,
                f"消息未引用或发送人不符：{item['id']}")

    def check_money_source(item):
        msg = evidence[item["id"]]
        if msg["message_type"] == "图片" or (msg["message_type"] == "文件/链接/卡片" and
                re.search(r"\.(pdf|xlsx?|png|jpe?g)$", msg["content"].strip(), re.I)):
            require(msg["files"], f"附件 {msg['id']} 尚未归档，不能从中确认金额或趟次")

    require(isinstance(f["trips"], list) and isinstance(f["topups"], list), "趟次和充值须为列表")
    trip_keys = set()
    for trip in f["trips"]:
        source(trip, OPS)
        stamp = trip["time"]
        require(stamp is None or re.fullmatch(HHMM + "(?:-" + HHMM + ")?", stamp), "用车时间须为 HHMM 或 HHMM-HHMM")
        if stamp:
            clock_source = {"id": trip.get("time_id", trip["id"])}
            source(clock_source, OPS)
            msg = evidence[clock_source["id"]]
            if msg["message_type"] == "图片":
                check_money_source(clock_source)
            else:
                own = msg["content"].split("\n引用：", 1)[0]
                own = re.sub(r"(?<!\d)([01]?\d|2[0-3])[:：]([0-5]\d)(?!\d)",
                             lambda match: match[1].zfill(2) + match[2], own)
                pattern = r"\s*[-~～—–至到]\s*".join(stamp.split("-"))
                require(re.search(r"(?<!\d)" + pattern + r"(?!\d)", own), "运营时间缺少相符原文，须注明 time_id 或留空待核")
        # 同一消息报告多趟时，模型须给出明确的序号。
        n = trip.get("ordinal", 1)
        require(type(n) is int and n > 0 and (trip["id"], stamp, n) not in trip_keys, "运营记录重复")
        trip_keys.add((trip["id"], stamp, n))
    seen = set()
    for topup in f["topups"]:
        source(topup, FINANCE)
        ids = [topup["id"], *topup.get("also", [])]
        for mid in ids:
            source({"id": mid}, FINANCE)
            require(mid not in seen, "同一充值凭证重复")
            seen.add(mid)
        if topup["amount"] is not None:
            check_money_source(topup)
            integer(topup["amount"])
    if f["bill"] is not None:
        source(f["bill"], SUPPLIER)
        require(f["bill"].get("scope", "unknown") in ("end_of_day", "after_trips", "unknown"), "账单时点无效")
        for key in ("count", "charge", "balance"):
            if f["bill"][key] is not None:
                field_source = {"id": f["bill"].get("field_ids", {}).get(key, f["bill"]["id"])}
                source(field_source, SUPPLIER)
                check_money_source(field_source)
                integer(f["bill"][key], signed=key == "balance")
    if f.get("opening") is not None:
        source(f["opening"], SUPPLIER)
        check_money_source(f["opening"])
        integer(f["opening"]["amount"], signed=True)
    require(type(f["usage_known"]) is bool, "须明确车次是否可确定")
    return list(evidence.values())


def calculate(f, previous, evidence):
    reasons = list(f["reasons"])
    count = len(f["trips"])
    charge = (150000 + (count - 1) * 130000 if count else 0) if f["usage_known"] else None
    if charge is None:
        reasons.append("运营用车趟数待核实")
    for trip in f["trips"]:
        stamp = trip["time"]
        if not stamp:
            reasons.append("运营已报趟次，用车时间待核实")
        if stamp and "-" in stamp and stamp[:4] > stamp[-4:]:
            reasons.append(f"用车时间倒序 {stamp}，请核实")
    times = [t["time"] for t in f["trips"] if t["time"]]
    if len(times) != len(set(times)):
        reasons.append("同一时间列出多趟，请核实是否为多车或重复报车")
    bill = f["bill"]
    if bill:
        for key, expected, label in (("count", count if f["usage_known"] else None, "趟数"), ("charge", charge, "车费")):
            if bill[key] is None:
                reasons.append(f"供应商账单缺少{label}")
            elif expected is not None and bill[key] != expected:
                reasons.append(f"供应商{label}与运营记录不一致")
    elif count or not f["usage_known"]:
        reasons.append("缺少供应商账单")
    if bill and not f["usage_known"] and bill["count"]:
        reasons.append("供应商已报用车，运营车次未能确认")
    opening = previous
    if f.get("opening"):
        stated = f["opening"]["amount"]
        if opening is None:
            opening = stated
        elif opening != stated:
            reasons.append("供应商期初余额与上期推算余额不一致")
    amounts = [t["amount"] for t in f["topups"]]
    recharge = None if None in amounts else sum(amounts)
    if recharge is None:
        reasons.append("充值金额待核实")
    closing = None if None in (opening, charge, recharge) else opening + recharge - charge
    if closing is None and (count or bill or amounts):
        reasons.append("资料不足，无法核验余额")
    compare = closing
    later = 0
    scope = bill.get("scope", "unknown") if bill else "unknown"
    if bill and scope == "after_trips":
        positions = {m["id"]: (m["create_time"], m["id"]) for m in evidence}
        later_amounts = [t["amount"] for t in f["topups"] if positions[t["id"]] > positions[bill["id"]]]
        later = None if None in later_amounts else sum(later_amounts)
        compare = closing - later if closing is not None and later is not None else None
    if bill and scope == "unknown" and amounts:
        reasons.append("供应商余额是否包含当日充值尚未明确")
        compare = None
    if bill and bill["balance"] is None:
        reasons.append("供应商账单缺少余额")
    elif bill and compare is not None and bill["balance"] != compare:
        reasons.append("供应商余额与同一时点推算余额不一致")
    carry = closing
    anchor = False
    if (opening is None and bill and bill["balance"] is not None and f["usage_known"]
            and bill["count"] == count and scope != "unknown" and later is not None and recharge is not None):
        carry = bill["balance"] + later
        anchor = True
        reasons.append("期初缺失，本日余额未经独立核验；下期参考供应商已报余额")
    return dict(date=f["date"], trips=f["trips"], count=count if f["usage_known"] else None,
                charge=charge, opening=opening, recharge=recharge, closing=closing, bill=bill,
                compare=compare, carry=carry, anchor=anchor, reasons=list(dict.fromkeys(reasons)),
                usage=bool(count and f["usage_known"]))


def open_ledger(path):
    out = sqlite3.connect(str(path), timeout=20)
    out.execute("""CREATE TABLE IF NOT EXISTS xihuan_days(day TEXT PRIMARY KEY, facts TEXT NOT NULL,
                   evidence TEXT NOT NULL, report TEXT)""")
    out.execute("CREATE TABLE IF NOT EXISTS xihuan_seen(id INTEGER PRIMARY KEY, media TEXT NOT NULL)")
    out.execute("CREATE TABLE IF NOT EXISTS xihuan_deferred(id INTEGER PRIMARY KEY, review_on TEXT NOT NULL)")
    out.execute("CREATE TABLE IF NOT EXISTS xihuan_last_run(id INTEGER PRIMARY KEY CHECK(id=1), finished TEXT NOT NULL, error TEXT NOT NULL)")
    out.execute("CREATE TABLE IF NOT EXISTS xihuan_state(id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, account TEXT NOT NULL)")
    return out


def revision(out, account):
    row = out.execute("SELECT revision, account FROM xihuan_state WHERE id=1").fetchone()
    require(not row or row[1] == account, "对账库所属采集账号不符")
    return row[0] if row else 0


def packet(db, out, account, archive, through=None):
    """按归档 ID 分页，图片或附件补档也能触发重审。"""
    rev = revision(out, account)
    seen = dict(out.execute("SELECT id,media FROM xihuan_seen"))
    due = {r[0] for r in out.execute("SELECT id FROM xihuan_deferred WHERE review_on<=?",
                                      (datetime.now(TZ).date().isoformat(),))}
    items = []
    signatures = []
    rows = db.execute("""SELECT rowid AS id,create_time,sender_username,message_type,content
        FROM wechat_messages WHERE account=? AND chat_username=? AND rowid<=? ORDER BY rowid""",
                      (account, CHAT, through if through is not None else 2**63-1))
    for row in rows:
        if row["id"] in seen and row["id"] not in due and row["message_type"] == "文本":
            continue
        item = exported(row, archive)
        stamps = []
        for name in item["attachments"]:
            path = Path(name)
            stat = path.stat()
            stamps.append([path.name, stat.st_size, stat.st_mtime_ns])
        stamp = json.dumps(stamps, ensure_ascii=False)
        if seen.get(row["id"]) != stamp or row["id"] in due:
            items.append(item)
            signatures.append((row["id"], stamp))
        if len(items) == 100:
            break
    token = hashlib.sha256(json.dumps([account, rev, signatures]).encode()).hexdigest()
    return {"revision": rev, "token": token, "through": items[-1]["id"] if items else None, "messages": items}, signatures


def apply_batch(db, out, account, archive, payload):
    with out:
        out.execute("BEGIN IMMEDIATE")
        through = payload.get("through")
        require(through is None or type(through) is int and through > 0, "批次上界无效")
        current, signatures = packet(db, out, account, archive, through)
        require(payload["token"] == current["token"], "任务版本或证据已变化，请重新读取 pending")
        require(signatures, "没有待处理消息")
        days = payload["days"]
        ignored = payload["ignored"]
        require(isinstance(days, list) and isinstance(ignored, list), "需列出业务日期与不涉及对账的消息")
        ids = {mid for mid, _ in signatures}
        covered = set()
        revised = set()
        for facts in days:
            evidence = validate(facts, db, account, archive)
            refs = {m["id"] for m in evidence}
            require(refs & ids, "修订的业务日须引用本批依据")
            day = facts["date"]
            require(day not in revised, "同日事实须合并提交")
            revised.add(day)
            covered.update(refs & ids)
            if (not facts["trips"] and facts["usage_known"] and not facts["topups"]
                    and not facts["bill"] and not facts.get("opening") and not facts["reasons"]):
                out.execute("DELETE FROM xihuan_days WHERE day=?", (day,))
                continue
            out.execute("INSERT OR REPLACE INTO xihuan_days(day,facts,evidence) VALUES(?,?,?)",
                        (day, json.dumps(facts, ensure_ascii=False), json.dumps(evidence, ensure_ascii=False)))
        for mid in ignored:
            require(type(mid) is int and mid in ids and mid not in covered, "忽略清单存在重复或无效 ID")
            covered.add(mid)
        out.executemany("DELETE FROM xihuan_deferred WHERE id=?", [(i,) for i in ids])
        for entry in payload.get("defer", []):
            mid = entry["id"]
            when = parse_date(entry["review_on"])
            require(type(mid) is int and mid in ids and mid not in ignored and when > datetime.now(TZ).date(), "延期须引用本批消息，并指定未来复核日期")
            out.execute("INSERT INTO xihuan_deferred VALUES(?,?)", (mid, when.isoformat()))
            covered.add(mid)
        require(covered == ids, "本批存在未分类的消息，请逐项核对")
        previous = None
        receipts = set()
        for day, raw, proof in out.execute("SELECT day,facts,evidence FROM xihuan_days ORDER BY day").fetchall():
            facts = json.loads(raw)
            used = {i for row in facts["topups"] for i in [row["id"], *row.get("also", [])]}
            require(not receipts & used, "同一充值凭证已用于其他日期")
            receipts.update(used)
            report = calculate(facts, previous, json.loads(proof))
            previous = report["carry"]
            out.execute("UPDATE xihuan_days SET report=? WHERE day=?", (json.dumps(report, ensure_ascii=False), day))
        out.executemany("INSERT OR REPLACE INTO xihuan_seen VALUES(?,?)", signatures)
        out.execute("INSERT OR REPLACE INTO xihuan_state VALUES(1,?,?)", (current["revision"] + 1, account))
        out.execute("INSERT OR REPLACE INTO xihuan_last_run VALUES(1,?,?)", (datetime.now(TZ).isoformat(), ""))
        return {"revision": current["revision"] + 1, "reviewed": len(signatures), "dates": sorted(revised)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", default=os.getenv("TMS_WECHAT_FINANCE_MESSAGE_DB"))
    parser.add_argument("--ledger", default=os.getenv("TMS_XIHUAN_LEDGER"))
    commands = parser.add_subparsers(dest="cmd")
    commands.required = True
    read = commands.add_parser("read")
    read.add_argument("start", type=parse_date)
    read.add_argument("end", type=parse_date)
    commands.add_parser("pending")
    commands.add_parser("day").add_argument("date", type=parse_date)
    commands.add_parser("apply").add_argument("json_file", help="结果 JSON 路径，或 - 读取标准输入")
    args = parser.parse_args()
    archive = (Path(args.archive) if args.archive else Path(os.environ["LOCALAPPDATA"], "wechatauto_sync/messages.sqlite3")).resolve()
    path = Path(args.ledger) if args.ledger else archive.with_name("xihuan-ledger.sqlite3")
    require(archive != path.resolve(), "消息库和对账库必须分开")
    with closing(sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        account = resolve_group(db)
        if args.cmd == "read":
            require(args.start <= args.end, "起止日期顺序错误")
            bounds = [int(datetime.combine(d, time.min, TZ).timestamp()) for d in (args.start, args.end + timedelta(days=1))]
            for row in messages(db, account, *bounds):
                print(json.dumps(exported(row, archive), ensure_ascii=False))
            return
        with closing(open_ledger(path)) as out:
            if args.cmd == "pending":
                result, _ = packet(db, out, account, archive)
            elif args.cmd == "day":
                row = out.execute("SELECT facts,report FROM xihuan_days WHERE day=?", (args.date.isoformat(),)).fetchone()
                result = {"facts": json.loads(row[0]), "report": json.loads(row[1])} if row else {"facts": None}
            else:
                try:
                    data = sys.stdin.buffer.read().decode("utf-8-sig") if args.json_file == "-" else Path(args.json_file).read_text(encoding="utf-8-sig")
                    result = apply_batch(db, out, account, archive, json.loads(data))
                except (ValueError, KeyError, TypeError, sqlite3.IntegrityError) as exc:
                    reason = str(exc)[:220] if isinstance(exc, ValueError) else "识别结果字段、格式或唯一性校验失败"
                    with out:
                        out.execute("INSERT OR REPLACE INTO xihuan_last_run VALUES(1,?,?)", (datetime.now(TZ).isoformat(), reason))
                    raise SystemExit("本批未入账：" + reason) from exc
            print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    if os.name == "posix":
        os.umask(0o027)
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
    main()
