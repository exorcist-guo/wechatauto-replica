"""运行独立财务 Agent 的采集、抽取和查询命令。"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

from .extract import DEFAULT_MODEL_TIMEOUT, ChatCompletions, extract_batch
from .store import APPLICATION_ID, list_drafts, load_suppliers, open_finance, status, sync_archive


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("必须是正整数")
    return value


def main(argv=None):
    app_data = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    project = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="飞车财务 Agent")
    parser.add_argument("--database", type=Path,
                        default=app_data / "wechat_finance_agent" / "finance.sqlite3")
    commands = parser.add_subparsers(dest="command", required=True)
    sync = commands.add_parser("sync", help="只读导入已绑定的微信群")
    sync.add_argument("--source", type=Path, default=app_data / "wechatauto_sync" / "messages.sqlite3")
    sync.add_argument("--suppliers", type=Path, default=project / "config" / "suppliers.json")
    extract = commands.add_parser("extract", help="调用已配置的模型并保存草稿")
    extract.add_argument("--batches", type=positive_int, default=1)
    extract.add_argument("--batch-size", type=positive_int, default=20, help="每批最多分析的微信消息数")
    extract.add_argument("--timeout", type=positive_int, default=DEFAULT_MODEL_TIMEOUT,
                         help="单次模型请求的超时秒数（默认 %(default)s 秒）")
    extract.add_argument("--allow-insecure-http", action="store_true", help="允许用远程 HTTP 接口试跑")
    commands.add_parser("status", help="查看采集和抽取状态")
    drafts = commands.add_parser("drafts", help="输出草稿及来源消息 ID")
    drafts.add_argument("--limit", type=positive_int, default=50)
    args = parser.parse_args(argv)
    try:
        if args.command == "sync":
            result = sync_archive(args.source, args.database, load_suppliers(args.suppliers))
        else:
            database = args.database.resolve(strict=True)
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as reader:
                reader.row_factory = sqlite3.Row
                if reader.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
                    raise ValueError("指定路径不是财务 Agent 数据库")
                if args.command == "status":
                    result = status(reader)
                elif args.command == "drafts":
                    result = list_drafts(reader, args.limit)
            if args.command == "extract":
                keys = ("FINANCE_AI_BASE_URL", "FINANCE_AI_API_KEY", "FINANCE_AI_MODEL")
                values = [os.environ.get(key, "").strip() for key in keys]
                missing = [key for key, value in zip(keys, values) if not value]
                if missing:
                    raise ValueError("缺少模型配置 " + "、".join(missing))
                provider = ChatCompletions(*values, timeout=args.timeout,
                                           allow_insecure_http=args.allow_insecure_http)
                result = {"read": 0, "drafts": 0}
                with closing(open_finance(database)) as conn:
                    for _ in range(args.batches):
                        batch = extract_batch(conn, provider, batch_size=args.batch_size)
                        if not batch["read"]:
                            break
                        for key in result:
                            result[key] += batch[key]
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        parser.exit(1, f"运行失败：{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
