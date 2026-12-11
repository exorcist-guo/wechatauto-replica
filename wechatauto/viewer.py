"""在本机浏览采集库中的微信消息。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, quote, unquote, urlsplit
from xml.etree import ElementTree

from .sync import DB_NAME, message_id_column

ASSETS = Path(__file__).with_name("message_viewer")
FILES = {
    "/": ("index.html", "text/html"),
    "/viewer.css": ("viewer.css", "text/css"),
    "/viewer.js": ("viewer.js", "text/javascript"),
}
PAGE_SIZE = 60
SYSTEM_PLACEHOLDER = re.compile(r"\$([\w-]+)\$")
IMAGE_FORMATS = {
    "JPEG": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "GIF": (".gif", "image/gif"),
    "WEBP": (".webp", "image/webp"),
}
MEDIA_TYPES = {"语音": "voice", "视频": "video"}
PLAYABLE_TYPES = {".wav": "audio/wav", ".mp4": "video/mp4"}


def image_directory(database):
    return database.with_name(database.name + ".images")


def media_directory(database):
    return database.with_name(database.name + ".media")


def saved_image(directory, message_id):
    for suffix, mime in IMAGE_FORMATS.values():
        path = directory / f"{message_id}{suffix}"
        if path.is_file():
            return path, mime
    return None


def save_message_image(database, message_id, *, media=None, tier="best", use_ui=False):
    """按采集库 ID 导出本机已有的最佳图片副本。"""
    from PIL import Image

    from .db import WeChatDB
    from .media import ImageKeyUnavailable, MediaDownloader

    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        id_column = message_id_column(conn)
        row = conn.execute(f"""
            SELECT account, chat_username, local_id, shard, message_type, content
            FROM wechat_messages WHERE {id_column} = ?
        """, (message_id,)).fetchone()
    if row is None or row[4] != "图片":
        raise ValueError("该 ID 对应的记录不是图片消息")
    account, chat, local_id, shard, _, content = row
    directory = image_directory(database)
    existing = saved_image(directory, message_id)
    if existing:
        return existing[0]

    source = media.db if media is not None else WeChatDB(account=account)
    if source.account != account:
        raise RuntimeError("当前无法读取该消息的微信账号")
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as temp:
        downloader = media if media is not None else MediaDownloader(source)
        try:
            exported = downloader.download_image(chat, local_id, save_dir=temp, tier=tier, shard=shard)
        except ImageKeyUnavailable:
            if not use_ui:
                raise
            exported = None
        if not exported and use_ui:
            from .guia import WeChatGUI

            start = content.find("<msg")
            img = ElementTree.fromstring(content[start:].strip()).find("img") if start >= 0 else None
            digests = {v.lower() for k, v in img.attrib.items()
                       if k in {"md5", "hdmd5"} and re.fullmatch(r"[0-9a-fA-F]{32}", v)} if img is not None else set()
            display = "文件传输助手" if chat == "filehelper" else source.group_id_to_name(chat)
            if display and digests:
                gui = WeChatGUI()
                try:
                    if gui._get_db().account == account and gui.open_chat(display, exact=True):
                        exported = downloader.save_visible_image(chat, local_id, display, save_dir=temp,
                                                                 shard=shard, gui=gui, scroll=True)
                finally:
                    gui.release_foreground()
                if exported and hashlib.md5(Path(exported).read_bytes()).hexdigest() not in digests:
                    raise ValueError("微信另存图片的摘要与消息不符，等待重试")
        if not exported:
            raise FileNotFoundError("微信本地缓存中没有这张图片")
        with Image.open(exported) as image:
            image_format = IMAGE_FORMATS.get(image.format)
            image.load()
        if image_format is None:
            raise ValueError("导出的图片格式无法在查看器显示")
        return Path(exported).replace(directory / f"{message_id}{image_format[0]}")


def archived_media(directory, message_id):
    folder = directory / str(message_id)
    if folder.is_symlink():
        return []
    return [
        {
            "name": path.name,
            "url": f"/api/media/{message_id}/{quote(path.name)}",
            "mime": PLAYABLE_TYPES.get(path.suffix.lower(), "application/octet-stream"),
        }
        for path in sorted(folder.glob("*"))
        if path.is_file() and not path.is_symlink()
    ]


def save_message_media(database, message_id, *, media=None, image_tier="best", use_ui=False):
    """沿用媒体导出接口，按采集库 ID 保存附件。"""
    from .db import WeChatDB
    from .media import MediaDownloader

    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        id_column = message_id_column(conn)
        row = conn.execute(f"""
            SELECT account, chat_username, local_id, shard, message_type, content
            FROM wechat_messages WHERE {id_column} = ?
        """, (message_id,)).fetchone()
    if row is None:
        raise FileNotFoundError("找不到这条消息")
    account, chat, local_id, shard, message_type, content = row
    if message_type == "图片":
        save_message_image(database, message_id, media=media, tier=image_tier, use_ui=use_ui)
        return {"image_url": f"/api/images/{message_id}"}
    details = message_details(message_type, content)
    kind = details.get("media_kind")
    if not kind:
        raise ValueError("这条消息没有可导出的附件")
    directory = media_directory(database)
    saved = archived_media(directory, message_id)
    if saved and kind != "forward":
        return {"attachments": saved}
    source = media.db if media is not None else WeChatDB(account=account)
    if source.account != account:
        raise RuntimeError("当前无法读取该消息的微信账号")
    directory.mkdir(parents=True, exist_ok=True)
    if media is None:
        media = MediaDownloader(source)
    target = directory / str(message_id)
    if target.is_symlink():
        raise ValueError("附件目录无效")
    missing = 0
    with TemporaryDirectory(dir=directory) as temp:
        options = {"save_dir": temp, "shard": shard}
        if kind == "forward":
            manifest = media.download_forward_files(chat, local_id, **options) or {}
            exports = [(entry["path"], Path(entry["path"]).name)
                       for entry in manifest.get("files", ()) if entry["md5_ok"]]
            missing = manifest.get("total", 0) - len(exports)
            if not exports and not saved:
                raise FileNotFoundError("微信本地缓存中没有通过校验的转发附件")
        else:
            if kind == "voice":
                path = media.download_voice(chat, local_id, to_wav=True, **options)
            elif kind == "video":
                path = media.download_video(chat, local_id, **options)
            else:
                path = media.download_file(chat, local_id, **options)
            if not path:
                raise FileNotFoundError("微信本地缓存中没有可导出的附件")
            name = Path(path).name
            prefix = f"{chat}_{local_id}_"
            if kind == "file" and name.startswith(prefix):
                name = name[len(prefix):]
            elif kind in {"voice", "video"}:
                name = f"{message_id}{Path(path).suffix}"
            exports = [(path, name)]
        target.mkdir(exist_ok=True)
        for path, name in exports:
            Path(path).replace(target / name)
    return {"attachments": archived_media(directory, message_id), "missing": missing}


def has_table(conn, table):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def dashboard(conn):
    chats = conn.execute("""
        WITH grouped AS (
            SELECT account, chat_username, COUNT(*) AS message_count,
                   MAX(create_time) AS latest_message_at
            FROM wechat_messages GROUP BY account, chat_username
        ), chats AS (
            SELECT account, chat_username FROM grouped
            UNION
            SELECT account, chat_username FROM wechat_sync_state
        )
        SELECT chats.account, chats.chat_username, COALESCE(message_count, 0) AS message_count,
               latest_message_at, last_success_at
        FROM chats
        LEFT JOIN grouped USING (account, chat_username)
        LEFT JOIN wechat_sync_state USING (account, chat_username)
        ORDER BY latest_message_at DESC, chats.chat_username, chats.account
    """).fetchall()
    names = {}
    if has_table(conn, "wechat_chat_names"):
        names = {
            (account, chat): name for account, chat, name in conn.execute(
                "SELECT account, chat_username, display_name FROM wechat_chat_names"
            )
        }
    return {"chats": [
        dict(chat, display_name=names.get((chat["account"], chat["chat_username"])))
        for chat in chats
    ]}


def system_message_text(content):
    """展开微信系统模板中的成员和文字占位符。"""
    start = content.find("<sysmsg")
    end = content.rfind("</sysmsg>")
    if start < 0 or end < start:
        return content
    try:
        root = ElementTree.fromstring(content[start:end + len("</sysmsg>")])
    except ElementTree.ParseError:
        return content
    if root.tag != "sysmsg" or root.get("type") != "sysmsgtemplate":
        return content
    template = root.find("./sysmsgtemplate/content_template")
    if template is None:
        return content
    text = (template.findtext("template") or "").strip()
    links = {}
    for link in template.findall("./link_list/link"):
        members = [
            (member.findtext("nickname") or "").strip()
            or (member.findtext("username") or "").strip()
            for member in link.findall("./memberlist/member")
        ]
        separator = link.findtext("separator") or "、"
        links[link.get("name")] = (
            separator.join(filter(None, members)) or (link.findtext("plain") or "").strip()
        )
    if text and all(links.get(name) for name in SYSTEM_PLACEHOLDER.findall(text)):
        return SYSTEM_PLACEHOLDER.sub(lambda match: links[match[1]], text)
    return (template.findtext("plain") or "").strip() or content


def message_details(message_type, content):
    """从导出的消息正文提取网页展示所需的字段。"""
    if message_type in MEDIA_TYPES:
        return {"content": "", "media_kind": MEDIA_TYPES[message_type]}
    if message_type == "动画表情":
        return {"content": "动画表情"} if "<emoji" in content else {}
    if message_type not in {"文件/链接/卡片", "位置", "音视频通话", "红包"}:
        return {}
    payload = re.search(r"<(msg|appmsg|location|voipmsg)(?=[\s/>])", content)
    if payload is None:
        return {"content": message_type} if content.lstrip().startswith("<") else {}
    try:
        root = ElementTree.fromstring(content[payload.start():].strip("\ufeff\x00 \t\r\n"))
    except ElementTree.ParseError:
        return {"content": message_type}
    app = root if root.tag == "appmsg" else root.find("./appmsg")
    if app is not None:
        subtype = app.findtext("type", "").strip()
        labels = {"5": "链接", "6": "文件", "19": "合并转发", "33": "小程序", "36": "小程序", "57": "引用"}
        label = labels.get(subtype, message_type)
        details = {"label": label, "content": (app.findtext("title") or "").strip() or label}
        description = next((text.strip() for tag in ("des", "wcpayinfo/sendertitle", "wcpayinfo/receivertitle")
                            if (text := app.findtext(tag)) and text.strip()), "")
        if description and description != details["content"]:
            details["description"] = description
        quoted = app.find("refermsg")
        if quoted is not None:
            quote_text = (quoted.findtext("content") or "").strip()
            if quote_text:
                details["quote"] = "：".join(filter(None, (quoted.findtext("displayname"), quote_text)))
        if subtype in {"6", "19"}:
            details["media_kind"] = "file" if subtype == "6" else "forward"
        url = (app.findtext("url") or "").strip()
        if url.lower().startswith(("https://", "http://")):
            details["link_url"] = url
        return details
    location = root if root.tag == "location" else root.find("./location")
    if location is not None:
        parts = dict.fromkeys(location.get(key, "").strip() for key in ("poiname", "label"))
        return {"content": " · ".join(filter(None, parts)) or "位置"}
    call = root if root.tag == "voipmsg" else root.find("./voipmsg")
    if call is not None:
        return {"content": call.findtext("msg") or call.findtext("wording") or message_type}
    if root.tag == "msg" and root.get("nickname"):
        return {"label": "个人名片", "content": root.get("nickname")}
    return {"content": message_type}


def messages(conn, params, images=None, media=None):
    account = params.get("account")
    chat = params.get("chat")
    if not account or not chat:
        raise ValueError("请选择会话")
    id_column = message_id_column(conn)
    sender_name = "NULL"
    sender_join = ""
    if has_table(conn, "wechat_sender_names"):
        sender_name = "wechat_sender_names.display_name"
        sender_join = "LEFT JOIN wechat_sender_names USING (account, sender_username)"
    conditions = ["account = ?", "chat_username = ?"]
    values = [account, chat]
    query = params.get("q", "").strip()
    if query:
        conditions.append(f"(instr(lower(content), lower(?)) > 0 "
                          "OR instr(lower(sender_username), lower(?)) > 0 "
                          f"OR instr(lower({sender_name}), lower(?)) > 0)")
        values.extend((query, query, query))
    for key, operator in (("start", ">="), ("end", "<")):
        if key in params:
            conditions.append(f"create_time {operator} ?")
            values.append(int(params[key]))
    if "start" in params and "end" in params and int(params["start"]) >= int(params["end"]):
        raise ValueError("日期范围无效")
    if "cursor" in params:
        key = json.loads(params["cursor"])
        if (not isinstance(key, list) or len(key) != 3 or type(key[0]) is not int
                or not isinstance(key[1], str) or type(key[2]) is not int):
            raise ValueError("消息分页位置无效")
        conditions.append("(sort_seq, shard, local_id) < (?, ?, ?)")
        values.extend(key)
    where = " AND ".join(conditions)
    rows = conn.execute(f"""
        SELECT local_id, sort_seq, shard, sender_username, message_type, create_time, content,
               {sender_name} AS sender_name, CAST(wechat_messages.{id_column} AS TEXT) AS id
        FROM wechat_messages {sender_join} WHERE {where}
        ORDER BY sort_seq DESC, shard DESC, local_id DESC LIMIT ?
    """, (*values, PAGE_SIZE + 1)).fetchall()
    cursor = None
    if len(rows) > PAGE_SIZE:
        rows = rows[:PAGE_SIZE]
        last = rows[-1]
        cursor = json.dumps([last["sort_seq"], last["shard"], last["local_id"]])
    items = [dict(row) for row in rows]
    for item in items:
        if item["message_type"] == "系统消息":
            item["content"] = system_message_text(item["content"])
        elif item["message_type"] == "图片":
            item["media_kind"] = "image"
            if images is not None and saved_image(images, item["id"]):
                item["image_url"] = f"/api/images/{item['id']}"
        else:
            item.update(message_details(item["message_type"], item["content"]))
            if media is not None and item.get("media_kind"):
                item["attachments"] = archived_media(media, item["id"])
    return {"messages": items, "next_cursor": cursor}


class ViewerServer(ThreadingHTTPServer):
    def __init__(self, database, port):
        self.database = database
        self.database_uri = database.as_uri() + "?mode=ro"
        self.images = image_directory(database)
        self.media = media_directory(database)
        super().__init__(("127.0.0.1", port), ViewerHandler)


class ViewerHandler(BaseHTTPRequestHandler):
    def send_headers(self, status, size, mime, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()

    def send_body(self, status, body, mime):
        if mime.startswith("text/") or mime == "application/json":
            mime += "; charset=utf-8"
        self.send_headers(status, len(body), mime)
        self.wfile.write(body)

    def send_json(self, payload, status=HTTPStatus.OK):
        self.send_body(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       "application/json")

    def local_host(self):
        port = self.server.server_port
        return self.headers.get("Host") in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def do_POST(self):
        if not self.local_host() or self.headers.get("Origin") != f"http://{self.headers.get('Host')}":
            self.send_json({"error": "请在本机查看器中操作"}, HTTPStatus.FORBIDDEN)
            return
        route = re.fullmatch(r"/api/media/([1-9][0-9]{0,18})", self.path)
        if not route:
            self.send_json({"error": "页面不存在"}, HTTPStatus.NOT_FOUND)
            return
        try:
            result = save_message_media(self.server.database, int(route[1]))
        except FileNotFoundError as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
        except (ValueError, OverflowError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.SERVICE_UNAVAILABLE)
        else:
            self.send_json(result)

    def send_media(self, path):
        try:
            file = path.open("rb")
        except OSError:
            self.send_json({"error": "附件尚未保存"}, HTTPStatus.NOT_FOUND)
            return
        with file:
            total = os.fstat(file.fileno()).st_size
            start, end = 0, total - 1
            range_header = self.headers.get("Range")
            if range_header:
                interval = re.fullmatch(r"bytes=([0-9]{0,19})-([0-9]{0,19})", range_header)
                if interval and interval[1]:
                    start = int(interval[1])
                    end = min(end, int(interval[2])) if interval[2] else end
                elif interval and interval[2]:
                    start = max(0, total - int(interval[2]))
                else:
                    start = total
                if start > end:
                    self.send_headers(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, 0,
                                      "application/octet-stream", [("Content-Range", f"bytes */{total}")])
                    return
            length = end - start + 1
            mime = PLAYABLE_TYPES.get(path.suffix.lower(), "application/octet-stream")
            headers = [("Accept-Ranges", "bytes")]
            if mime == "application/octet-stream":
                headers.append(("Content-Disposition", f"attachment; filename*=UTF-8''{quote(path.name)}"))
            if range_header:
                headers.append(("Content-Range", f"bytes {start}-{end}/{total}"))
            status = HTTPStatus.PARTIAL_CONTENT if range_header else HTTPStatus.OK
            self.send_headers(status, length, mime, headers)
            file.seek(start)
            try:
                while length:
                    chunk = file.read(min(length, 65536))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    length -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_GET(self):
        if not self.local_host():
            self.send_json({"error": "请使用本机地址打开页面"}, HTTPStatus.FORBIDDEN)
            return
        route = urlsplit(self.path)
        media_route = re.fullmatch(r"/api/media/([1-9][0-9]{0,18})/([^/]+)", route.path)
        if media_route:
            name = unquote(media_route[2])
            directory = self.server.media / media_route[1]
            path = directory / name
            if (name not in {"", ".", ".."} and not any(ch in name for ch in "/\\:\x00")
                    and not directory.is_symlink() and not path.is_symlink() and path.is_file()):
                self.send_media(path)
            else:
                self.send_json({"error": "附件尚未保存"}, HTTPStatus.NOT_FOUND)
            return
        if route.path in FILES:
            name, mime = FILES[route.path]
            self.send_body(HTTPStatus.OK, (ASSETS / name).read_bytes(), mime)
            return
        image_route = re.fullmatch(r"/api/images/([1-9][0-9]{0,18})", route.path)
        if image_route:
            image = saved_image(self.server.images, image_route[1])
            if image:
                path, mime = image
                try:
                    data = path.read_bytes()
                except OSError:
                    self.send_json({"error": "无法读取图片"}, HTTPStatus.NOT_FOUND)
                else:
                    self.send_body(HTTPStatus.OK, data, mime)
            else:
                self.send_json({"error": "图片尚未保存"}, HTTPStatus.NOT_FOUND)
            return
        if route.path not in {"/api/chats", "/api/messages"}:
            self.send_json({"error": "页面不存在"}, HTTPStatus.NOT_FOUND)
            return
        try:
            params = {key: value[-1] for key, value in parse_qs(
                route.query, max_num_fields=10).items()}
            with closing(sqlite3.connect(self.server.database_uri, uri=True, timeout=5)) as conn:
                conn.row_factory = sqlite3.Row
                result = dashboard(conn) if route.path == "/api/chats" else messages(
                    conn, params, self.server.images, self.server.media
                )
            self.send_json(result)
        except (ValueError, OverflowError):
            self.send_json({"error": "查询参数无效，请检查日期或刷新页面"}, HTTPStatus.BAD_REQUEST)
        except sqlite3.Error:
            self.send_json({"error": "暂时无法读取采集库，请确认同步已运行并稍后刷新"},
                           HTTPStatus.SERVICE_UNAVAILABLE)

    def log_message(self, format, *args):
        # 查询参数可能包含正文关键词，避免将请求地址写入日志。
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读查看本机 SQLite 采集库")
    directory = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "wechatauto_sync"
    parser.add_argument("--database", type=Path, default=directory / DB_NAME)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--download-image", type=int, metavar="ID", help="按采集库 ID 保存图片")
    args = parser.parse_args(argv)
    database = args.database.resolve()
    if args.download_image is not None:
        if not 1 <= args.download_image <= 2**63 - 1:
            parser.error("图片消息 ID 必须是有效的正整数")
        try:
            print(save_message_image(database, args.download_image))
        except (sqlite3.Error, RuntimeError, OSError, ValueError) as exc:
            parser.exit(1, f"无法保存图片：{exc}\n")
        return 0
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间")
    try:
        with ViewerServer(database, args.port) as server:
            print(f"微信消息查看器 http://127.0.0.1:{server.server_port}/", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    except OSError as exc:
        parser.exit(1, f"无法启动查看器：{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
