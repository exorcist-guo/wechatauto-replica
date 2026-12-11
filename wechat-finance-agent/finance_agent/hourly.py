"""每小时导入供应商消息并生成财务线索，日志仅记录计数和运行状态。"""

import json
import logging
import os
from contextlib import closing
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic

from .extract import ChatCompletions, extract_batch
from .store import load_suppliers, open_finance, sync_archive


def model_provider(directory):
    names = ("FINANCE_AI_BASE_URL", "FINANCE_AI_API_KEY", "FINANCE_AI_MODEL")
    values = [os.environ.get(name, "").strip() for name in names]
    if all(values):
        return ChatCompletions(*values, allow_insecure_http=os.getenv("FINANCE_AI_ALLOW_HTTP") == "1")
    if any(values):
        raise ValueError("模型环境变量配置不完整")
    path = directory / "model.dpapi"
    if not path.is_file():
        raise ValueError("尚未配置定时任务的模型接口")
    import win32crypt
    _, plaintext = win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, 0)
    config = json.loads(plaintext)
    return ChatCompletions(config["url"], config["key"], config["model"],
                           allow_insecure_http=config.get("allow_http") is True)


def main():
    app_data = Path(os.environ["LOCALAPPDATA"])
    directory = app_data / "wechat_finance_agent"
    directory.mkdir(exist_ok=True)
    database = directory / "finance.sqlite3"
    suppliers = Path(__file__).resolve().parents[1] / "config" / "suppliers.json"
    handler = RotatingFileHandler(directory / "hourly.log", maxBytes=500_000,
                                  backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log = logging.getLogger("finance_agent")
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        counts = sync_archive(app_data / "wechatauto_sync" / "messages.sqlite3",
                              database, load_suppliers(suppliers))
        log.info("导入完成，新增 %d 条消息", sum(item["inserted"] for item in counts.values()))
        provider = model_provider(directory)
        deadline = monotonic() + 50 * 60
        with closing(open_finance(database)) as conn:
            while monotonic() < deadline:
                result = extract_batch(conn, provider)
                if not result["read"]:
                    break
                log.info("已处理 %d 条，生成 %d 条线索", result["read"], result["drafts"])
        log.info("本轮完成")
        return 0
    except (RuntimeError, ValueError) as exc:
        log.error("本轮未完成：%s", exc)
        return 1
    except Exception as exc:
        log.error("本轮未完成，异常类型 %s", type(exc).__name__)
        return 1
    finally:
        log.removeHandler(handler)
        handler.close()


if __name__ == "__main__":
    raise SystemExit(main())
