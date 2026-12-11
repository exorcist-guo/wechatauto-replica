"""采集电脑的对账入口；生产结果在 TMS 写入，供桌面阅读的附件路径在本机解析。"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from xihuan import CHAT, ROLES, exported, parse_date, readable, resolve_group


def local_row(db, account, mid):
    return db.execute("""SELECT rowid AS id,create_time,sender_username,message_type,content
        FROM wechat_messages WHERE rowid=? AND account=? AND chat_username=?""",
                      (mid, account, CHAT)).fetchone()


def localize(items, db, account, archive):
    for item in items:
        item["sender_role"] = ROLES.get(item["sender_username"], "其他群成员")
        item["server_has_attachment"] = bool(item.pop("attachments", []))
        item["attachments"] = []
        row = local_row(db, account, item["id"])
        comparable = readable(row) if row else {}
        if not all(comparable.get(k) == item[k] for k in
                   ("id", "create_time", "sender_username", "message_type", "content")):
            item["attachment_status"] = "本机档案身份不一致或尚未同步"
            continue
        item["attachments"] = exported(row, archive)["attachments"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=["Local", "Production"])
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("pending")
    query = commands.add_parser("read")
    query.add_argument("start", type=parse_date)
    query.add_argument("end", type=parse_date)
    commands.add_parser("day").add_argument("day", type=parse_date)
    commands.add_parser("apply").add_argument("file", type=Path)
    commands.add_parser("message").add_argument("id", type=int)
    args = parser.parse_args()
    archive = Path(os.getenv("TMS_WECHAT_FINANCE_MESSAGE_DB") or
                   Path(os.environ["LOCALAPPDATA"]) / "wechatauto_sync/messages.sqlite3").resolve()
    if args.action == "message":
        with closing(sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            row = local_row(db, resolve_group(db), args.id)
            if not row:
                raise SystemExit("本机西环飞车档案没有这条消息")
            item = exported(row, archive)
            if not item["attachments"] and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='wechat_attachment_state'").fetchone():
                state = db.execute("SELECT status FROM wechat_attachment_state WHERE message_id=?", (args.id,)).fetchone()
                item["attachment_status"] = state[0] if state else "未处理"
            print(json.dumps(item, ensure_ascii=False))
        return 0

    params = [args.action]
    if args.action == "read":
        params.extend([args.start.isoformat(), args.end.isoformat()])
    elif args.action == "day":
        params.append(args.day.isoformat())
    elif args.action == "apply":
        params.append("-")
    if args.target == "Local":
        command = [sys.executable, str(Path(__file__).with_name("xihuan.py")), "--archive", str(archive)]
    else:
        command = [shutil.which("ssh.exe") or "ssh", "-T", "-o", "BatchMode=yes", "-o",
                   "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=15", "tms-prod", "python3",
                   "/usr/local/lib/tms-wechat-archive/xihuan.py", "--archive",
                   "/var/lib/tms-wechat-finance/message-archive.sqlite3"]
    result = subprocess.run(command + params, input=args.file.read_bytes() if args.action == "apply" else None,
                            stdout=subprocess.PIPE)
    if result.returncode:
        return result.returncode
    if args.target == "Production" and args.action in ("pending", "read"):
        objects = [json.loads(line) for line in result.stdout.splitlines() if line]
        items = objects[0]["messages"] if args.action == "pending" else objects
        with closing(sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            localize(items, db, resolve_group(db), archive)
        for obj in objects:
            print(json.dumps(obj, ensure_ascii=False))
    else:
        sys.stdout.buffer.write(result.stdout)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
