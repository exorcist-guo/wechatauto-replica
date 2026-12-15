"""把已授权会话的新消息及已归档附件增量上传到 TMS。"""

import argparse
import hashlib
import json
import os
import hmac
import http.client
import secrets
import sqlite3
import time
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

HOST = 'tms-api.sznits.com'
PREFIX = '/api/v1/wechat-finance/archive/sync/'
KEY_PATH = Path(os.environ['LOCALAPPDATA']) / 'wechatauto_sync/archive-api.dpapi'
COLUMNS = 'id,account,chat_username,shard,local_id,sort_seq,sender_username,message_type,create_time,content'


def prepare(source, remote, expected_scope, bundle):
    chats = remote['chats']
    fingerprint = hashlib.sha256(json.dumps(chats).encode()).hexdigest()
    if fingerprint != expected_scope:
        raise ValueError('服务器上的会话范围与任务授权不一致')
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('CREATE TEMP TABLE allowed(account,chat_username, PRIMARY KEY(account,chat_username))')
        conn.executemany('INSERT INTO allowed VALUES (?,?)', chats)
        last = remote['last']
        anchor = conn.execute('SELECT id,account,chat_username,shard,local_id,sort_seq FROM wechat_messages WHERE id=?', (last,)).fetchone()
        if (list(anchor) if anchor else None) != remote['anchor']:
            raise ValueError('本机采集库与服务器上次归档的消息不一致')
        scope_join = ' JOIN allowed USING(account,chat_username)'
        rows = conn.execute('SELECT ' + COLUMNS + ' FROM wechat_messages' + scope_join +
                            ' WHERE id>? ORDER BY id LIMIT 1000', (last,)).fetchall()
        metadata = conn.execute('SELECT a.account,a.chat_username,s.last_success_at,n.display_name FROM allowed a '
                                'JOIN wechat_sync_state s USING(account,chat_username) '
                                'LEFT JOIN wechat_chat_names n USING(account,chat_username)').fetchall()
        if len(metadata) != len(chats):
            raise ValueError('本机会话与授权范围不一致')
        senders = conn.execute('SELECT DISTINCT m.account,m.sender_username,n.display_name FROM wechat_messages m' +
                               scope_join + ' JOIN wechat_sender_names n ON n.account=m.account '
                               'AND n.sender_username=m.sender_username').fetchall()
        limit = rows[-1][0] if rows else last
        files = {}
        total = 0
        for kind in ('images', 'media'):
            root = source.with_name(source.name + '.' + kind)
            for path in root.glob('*' if kind == 'images' else '*/*'):
                if not path.is_file() or path.resolve() != path or root.is_symlink():
                    continue
                ident = path.stem if kind == 'images' else path.parent.name
                if not ident.isascii() or not ident.isdigit() or int(ident) > limit:
                    continue
                if kind == 'images' and path.suffix not in ('.jpg', '.png', '.gif', '.webp'):
                    continue
                key = kind + '/' + path.relative_to(root).as_posix()
                stat = path.stat()
                if remote['files'].get(key) == [stat.st_size, stat.st_mtime_ns]:
                    continue
                if not conn.execute('SELECT 1 FROM wechat_messages' + scope_join + ' WHERE id=?', (ident,)).fetchone():
                    continue
                if stat.st_size > 96 * 1024 * 1024:
                    raise ValueError('附件超过同步接口单文件限制')
                if total + stat.st_size > 96 * 1024 * 1024 or len(files) >= 5000:
                    continue  # 下次按服务端附件清单续传
                total += stat.st_size
                bundle.write(path, key)
                after = path.stat()
                if (stat.st_size, stat.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise ValueError('附件正在更新，下次重试')
                files[key] = stat.st_mtime_ns
        bundle.writestr('delta.json', json.dumps({'base': last, 'scope': chats, 'messages': rows, 'chats': metadata,
                                                 'senders': senders, 'files': files}, ensure_ascii=False).encode('utf-8'))


def request(action, secret, upload=None):
    path = PREFIX + action
    digest = hashlib.sha256()
    size = 0
    if upload is not None:
        upload.seek(0)
        for block in iter(lambda: upload.read(65536), b''):
            digest.update(block)
            size += len(block)
        upload.seek(0)
    stamp, nonce = str(int(time.time())), secrets.token_hex(16)
    payload = '\n'.join(('POST', path, stamp, nonce, digest.hexdigest())).encode()
    headers = {'X-Archive-Time': stamp, 'X-Archive-Nonce': nonce,
               'X-Archive-Digest': digest.hexdigest(), 'Content-Length': str(size),
               'Content-Type': 'application/zip',
               'X-Archive-Signature': hmac.new(secret, payload, hashlib.sha256).hexdigest()}
    with closing(http.client.HTTPSConnection(HOST, timeout=190)) as conn:
        conn.request('POST', path, body=upload, headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f'TMS API {action} HTTP {response.status}')
        return json.loads(response.read())


def load_key():
    import win32crypt
    key = win32crypt.CryptUnprotectData(KEY_PATH.read_bytes(), None, None, None, 1)[1]
    if len(key) != 32:
        raise ValueError('同步密钥无效')
    return key


def push(source, expected_scope):
    key = load_key()
    remote = request('probe', key)
    with tempfile.TemporaryFile() as upload:
        with zipfile.ZipFile(upload, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
            prepare(source, remote, expected_scope, bundle)
        result = request('apply', key, upload)
        if result['last'] < remote['last'] or not isinstance(result['messages'], int):
            raise ValueError('同步结果异常')
        return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, default=Path(os.environ['LOCALAPPDATA']) / 'wechatauto_sync/messages.sqlite3')
    parser.add_argument('--scope', required=True)
    args = parser.parse_args()
    print(json.dumps(push(args.database.resolve(), args.scope)))
