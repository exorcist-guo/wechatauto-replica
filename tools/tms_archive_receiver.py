"""TMS 服务器端。读取当前归档范围，接收经 SSH 传入的增量包。"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

DATABASE = Path('/var/lib/tms-wechat-finance/message-archive.sqlite3')
COLUMNS = 'id,account,chat_username,shard,local_id,sort_seq,sender_username,message_type,create_time,content'


def scope(conn):
    return conn.execute('SELECT account,chat_username FROM wechat_sync_state ORDER BY account,chat_username').fetchall()


def media_path(database, key):
    parts = key.split('/')
    if (len(parts) not in (2, 3) or any(not s or s in ('.', '..') or '\\' in s or ':' in s for s in parts)):
        raise ValueError('附件路径无效')
    if parts[0] == 'images' and len(parts) == 2:
        ident, ext = os.path.splitext(parts[1])
        if ext not in ('.jpg', '.png', '.gif', '.webp'):
            raise ValueError('图片格式无效')
    elif parts[0] == 'media' and len(parts) == 3:
        ident = parts[1]
    else:
        raise ValueError('附件类型无效')
    if not ident.isdigit() or str(int(ident)) != ident:
        raise ValueError('附件 ID 无效')
    root = database.with_name(database.name + '.' + parts[0])
    path = root.joinpath(*parts[1:])
    if path.resolve() != path:
        raise ValueError('附件目录无效')
    return int(ident), path


def probe(conn, database):
    files = {}
    for kind in ('images', 'media'):
        root = database.with_name(database.name + '.' + kind)
        for path in root.glob('*' if kind == 'images' else '*/*'):
            if path.is_file():
                key = kind + '/' + path.relative_to(root).as_posix()
                media_path(database, key)
                stat = path.stat()
                files[key] = [stat.st_size, stat.st_mtime_ns]
    return {'chats': scope(conn), 'last': conn.execute('SELECT COALESCE(MAX(id),0) FROM wechat_messages').fetchone()[0],
            'anchor': conn.execute('SELECT id,account,chat_username,shard,local_id,sort_seq FROM wechat_messages ORDER BY id DESC LIMIT 1').fetchone(),
            'files': files}


def apply(conn, database, bundle):
    data = json.loads(bundle.read('delta.json').decode('utf-8'))
    conn.execute('BEGIN IMMEDIATE')
    allowed = set(scope(conn))
    if set(map(tuple, data['scope'])) != allowed:
        raise ValueError('会话范围已变化')
    last = conn.execute('SELECT COALESCE(MAX(id),0) FROM wechat_messages').fetchone()[0]
    if last != data['base']:
        raise ValueError('归档进度已变化')
    for row in data['messages']:
        if tuple(row[1:3]) not in allowed or row[0] <= last:
            raise ValueError('消息范围或顺序无效')
        conn.execute('INSERT INTO wechat_messages (' + COLUMNS + ') VALUES (?,?,?,?,?,?,?,?,?,?)', row)
        last = row[0]
    for account, chat, stamp, name in data['chats']:
        if (account, chat) not in allowed:
            raise ValueError('会话范围无效')
        conn.execute('UPDATE wechat_sync_state SET last_success_at=? WHERE account=? AND chat_username=?',
                     (stamp, account, chat))
        if name:
            conn.execute('DELETE FROM wechat_chat_names WHERE account=? AND chat_username=?', (account, chat))
            conn.execute('INSERT INTO wechat_chat_names(account,chat_username,display_name) VALUES (?,?,?)', (account, chat, name))
    for account, sender, name in data['senders']:
        if conn.execute('SELECT 1 FROM wechat_messages WHERE account=? AND sender_username=? LIMIT 1', (account, sender)).fetchone():
            conn.execute('INSERT OR REPLACE INTO wechat_sender_names(account,sender_username,display_name) VALUES (?,?,?)',
                         (account, sender, name))
    for key, stamp in data['files'].items():
        ident, path = media_path(database, key)
        row = conn.execute('SELECT account,chat_username FROM wechat_messages WHERE id=?', (ident,)).fetchone()
        if row not in allowed:
            raise ValueError('附件没有对应的归档消息')
        path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        gid = database.stat().st_gid
        parent = path.parent
        while parent != database.parent:
            os.chown(str(parent), -1, gid)
            parent = parent.parent
        with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as tmp:
            try:
                with bundle.open(key) as stream:
                    shutil.copyfileobj(stream, tmp)
                tmp.flush()
                os.fchown(tmp.fileno(), -1, gid)
                os.fchmod(tmp.fileno(), 0o640)
                os.utime(tmp.name, ns=(stamp, stamp))
                os.replace(tmp.name, str(path))
            finally:
                if os.path.exists(tmp.name):
                    os.unlink(tmp.name)
    conn.commit()
    return {'last': last, 'messages': len(data['messages']), 'files': len(data['files'])}


if __name__ == '__main__':
    os.umask(0o027)
    with closing(sqlite3.connect(DATABASE.as_uri() + '?mode=rw', uri=True, timeout=30)) as conn:
        if sys.argv[1:] == ['probe']:
            print(json.dumps(probe(conn, DATABASE)))
        elif sys.argv[1:] == ['apply']:
            with tempfile.TemporaryFile() as upload:
                shutil.copyfileobj(sys.stdin.buffer, upload)
                with zipfile.ZipFile(upload) as bundle:
                    print(json.dumps(apply(conn, DATABASE, bundle)))
        else:
            sys.exit(2)
