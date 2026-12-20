"""前台、回环地址、只读快照。每次访问重新核对授权，日志不含查询或文章内容。"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import config, library, reports, search_index

SCHEMA = """
CREATE TABLE IF NOT EXISTS readers(
    uid TEXT PRIMARY KEY, digest TEXT NOT NULL, snapshot TEXT NOT NULL,
    body INTEGER NOT NULL, issued INTEGER NOT NULL, expires INTEGER NOT NULL,
    revoked INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY, at INTEGER NOT NULL, event TEXT NOT NULL, status TEXT NOT NULL,
    uid TEXT, issue INTEGER NOT NULL, amount INTEGER NOT NULL
);
"""
EVENTS = {"sync":"资料同步","fetch":"正文处理","issue":"签发只读权限","revoke":"撤销只读权限",
          "info":"快照信息","article":"读取单篇","search":"搜索文章","unknown":"未识别请求"}
STATES = {"error":"执行异常","cancel":"用户中断","pause":"已暂停","failed":"部分失败",
          "ok":"完成","incomplete":"来源有缺失","uncertain":"请核对计费结果"}
PATHS = {"/v1/info":"info", "/v1/search":"search", "/v1/article":"article"}


def _db_path():
    return config.ROOT/"data"/"access.sqlite3"


def _db():
    p = _db_path()
    p.parent.mkdir(parents=True,exist_ok=True)
    if p.is_symlink():
        raise RuntimeError("本地授权记录不可使用链接。")
    db = sqlite3.connect(p,timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.executescript(SCHEMA)
    except BaseException:
        db.close()
        raise
    return db


def _log(db, event, status, uid=None, amount=0):
    issue = str(status) not in ("200","ok")
    db.execute("INSERT INTO events(at,event,status,uid,issue,amount) VALUES(?,?,?,?,?,?)",
               (int(time.time()),event,str(status),uid,int(issue),amount))
    # 有界日志，避免长时间使用无限增长。
    db.execute("DELETE FROM events WHERE id <= (SELECT max(id)-10000 FROM events)")


def event(name,status,uid=None,amount=0):
    try:
        with closing(_db()) as db, db:
            _log(db,name,status,uid,amount)
    except (sqlite3.Error,OSError,RuntimeError):
        print("本地事件记录暂不可用。",file=sys.stderr)


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _file(path):
    return _hash(str(path.resolve()))


def _time(t):
    return datetime.fromtimestamp(t,library.CST).isoformat(timespec="seconds")


def access(args):
    if not args.issue and (args.out or args.allow_body or args.days or args.index):
        raise ValueError("快照、输出、有效期和正文权限只用于签发。")
    if args.issue:
        if not args.out or args.out.suffix.lower()!=".key" or args.out.exists() or args.out.is_symlink():
            raise ValueError("请用 --out 指定个人目录中未使用的 .key 文件，仅保存一次。")
        if (config.ROOT/"archive").resolve() in args.out.resolve().parents:
            raise ValueError("授权文件不可放入归档目录。")
        days = args.days if args.days is not None else 7
        if not 1<=days<=365:
            raise ValueError("授权有效期为 1 至 365 天。")
        index = args.index or search_index.default_path()
        with search_index.opening(index):
            pass
        uid = secrets.token_hex(8)
        token = uid+"."+secrets.token_urlsafe(32)
        now = int(time.time())
        expires = now+days*86400
        with closing(_db()) as db, db:
            db.execute("INSERT INTO readers(uid,digest,snapshot,body,issued,expires) VALUES(?,?,?,?,?,?)",
                       (uid,_hash(token),_file(index),int(args.allow_body),now,expires))
            _log(db,"issue","ok",uid)
            def write(path):
                path.write_text(token+"\n",encoding="ascii")
                path.chmod(0o600)
            reports.staged(args.out, write)
        records = [dict(id=uid,body=args.allow_body,expires=_time(expires),status="active")]
    elif args.revoke:
        with closing(_db()) as db, db:
            if db.execute("UPDATE readers SET revoked=1 WHERE uid=? AND revoked=0",(args.revoke,)).rowcount != 1:
                raise ValueError("未找到该有效授权。")
            _log(db,"revoke","ok",args.revoke)
        records = [dict(id=args.revoke,status="revoked")]
    else:
        records = []
        if _db_path().is_file():
            with closing(_db()) as db:
                for r in db.execute("SELECT uid,body,expires,revoked FROM readers ORDER BY issued DESC"):
                    status = "revoked" if r["revoked"] else "expired" if r["expires"]<=time.time() else "active"
                    records.append(dict(id=r["uid"],body=bool(r["body"]),expires=_time(r["expires"]),status=status))
    if args.json:
        print(json.dumps(records,ensure_ascii=False))
    else:
        for r in records:
            desc={"active":"可用","revoked":"已撤销","expired":"已过期"}[r["status"]]
            if "expires" in r:
                desc+="　"+("含正文和图片识别稿" if r["body"] else "仅元数据")+"　到期 "+r["expires"]
            print(r["id"],desc)
        if args.issue:
            print("授权已写入指定文件。请单独保管，不要上传或放入项目。重建同路径快照后权限仍有效。")
        if not records:
            print("没有已签发授权。")
    return 0


def _authorize(header,index):
    match = re.fullmatch(r"Bearer ([a-f0-9]{16})\.[A-Za-z0-9_-]{43}",header)
    if not match:
        return None
    with closing(_db()) as db:
        row = db.execute("SELECT uid,digest,body FROM readers WHERE uid=? AND snapshot=? "
                         "AND expires>? AND revoked=0",(match[1],_file(index),int(time.time()))).fetchone()
    if row and hmac.compare_digest(row["digest"],_hash(header[7:])):
        return row
    return None


def _reply(index, route, params, reader):
    if route=="info" and not params:
        with search_index.opening(index) as (_,meta):
            return 200, dict(articles=meta["total"],built=meta["built"],body=bool(reader["body"]))
    if route=="article" and set(params)=={"id"} and params["id"]:
        if not reader["body"]:
            return 403, {}
        rows,_,_ = search_index.load(index,article=params["id"],limit=1)
        return (200,library.public_row(rows[0],True)) if rows else (404,{})
    if route=="search" and set(params)<={"q","limit","offset"}:
        query = params.get("q","").strip()
        limit,offset = int(params.get("limit","20")),int(params.get("offset","0"))
        if len(query)>256 or len(query.split())>16 or "\0" in query or not 1<=limit<=100 or not 0<=offset<=10**7:
            return 400, {}
        # 仅元数据的授权不能靠有无命中推断私有正文或识别稿内容。
        if reader["body"]:
            rows,notes,_ = search_index.load(index,query,limit=limit+1,offset=offset)
            built=notes["index_snapshot"]
        else:
            with search_index.opening(index) as (db, meta):
                words=query.casefold().split()
                fields=("title","digest","author")
                rows=[]
                for r in db.execute("SELECT record FROM docs ORDER BY published DESC,id"):
                    item=json.loads(r[0])
                    meta_text="\n".join(item[k] for k in fields).casefold()
                    if all(w in meta_text for w in words):
                        if offset:
                            offset-=1
                            continue
                        item["url"]=library.safe_url(item.get("url"))
                        rows.append(item)
                        if len(rows)>limit:
                            break
                built=meta["built"]
        return 200,dict(items=[library.public_row(r) for r in rows[:limit]],more=len(rows)>limit,built=built)
    return (404 if route=="unknown" else 400), {}


class Handler(BaseHTTPRequestHandler):
    server_version = "wxarch"
    sys_version = ""

    def log_message(self,*args):
        # 默认日志会写入完整请求行。
        pass

    def send_error(self,code,message=None,explain=None):
        event("unknown",code)
        self._send(code,{})

    def _send(self,code,data):
        body=json.dumps(data if code==200 else {"error":code},ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Connection","close")
        self.end_headers()
        self.close_connection=True
        if self.command!="HEAD":
            self.wfile.write(body)

    def do_GET(self):
        route,uid,code,data = "unknown",None,400,{}
        index = self.server.index
        try:
            host="127.0.0.1:"+str(self.server.server_port)
            link = urlsplit(self.path)
            if (self.headers.get_all("Host")==[host] and not self.headers.get("Origin") and
                    not link.scheme and not link.netloc and len(self.path)<=4096):
                route=PATHS.get(link.path,"unknown")
                auth=self.headers.get_all("Authorization",[])
                reader=_authorize(auth[0],index) if len(auth)==1 else None
                if reader:
                    uid=reader["uid"]
                    q=parse_qs(link.query,keep_blank_values=True,max_num_fields=5,strict_parsing=True)
                    if all(len(v)==1 for v in q.values()):
                        code,data=_reply(index,route,{k:v[0] for k,v in q.items()},reader)
                else:
                    code=401
        except (ValueError,OverflowError):
            code=400
        except (OSError,sqlite3.Error,RuntimeError,KeyError,TypeError):
            code=503
        event(route,code,uid)
        self._send(code,data)


class Server(HTTPServer):
    def __init__(self, index, port):
        self.index = index
        super().__init__(("127.0.0.1",port),Handler)

    def get_request(self):
        conn,addr=super().get_request()
        conn.settimeout(5)
        return conn,addr

    def handle_error(self, request, client_address):
        event("unknown",500)


def serve(args):
    if not 1024<=args.port<=65535:
        raise ValueError("本机端口应为 1024 至 65535。")
    index=args.index or search_index.default_path()
    with search_index.opening(index):
        pass
    with closing(_db()) as db:
        active=db.execute("SELECT count(*) FROM readers WHERE revoked=0 AND expires>? AND snapshot=?",
                          (int(time.time()),_file(index))).fetchone()[0]
    if not active:
        raise RuntimeError("该快照没有可用的只读授权，请先用 access --issue 签发。")
    with Server(index,args.port) as httpd:
        print(f"只读查询已在本机 http://127.0.0.1:{args.port}/v1 启动，按 Ctrl+C 结束。", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("本机查询已停止。")
    return 0


def notices(args):
    if not 1<=args.limit<=1000:
        raise ValueError("--limit 应为 1 至 1000。")
    records=[]
    if _db_path().is_file():
        with closing(_db()) as db:
            for row in db.execute("SELECT * FROM events WHERE issue>=? ORDER BY id DESC LIMIT ?",
                                  (int(not args.all),args.limit)):
                records.append(dict(time=_time(row["at"]),event=row["event"],status=row["status"],
                                    id=row["uid"],amount=row["amount"]))
    if args.json:
        print(json.dumps(records,ensure_ascii=False))
    else:
        for r in records:
            print(r["time"],EVENTS[r["event"]],STATES.get(r["status"],r["status"]),
                  r["id"] or "",r["amount"] or "")
        if not records:
            print("没有符合条件的记录。")
    return 0


def register(sub):
    p=sub.add_parser("access",help="管理本机只读快照的授权",allow_abbrev=False)
    group=p.add_mutually_exclusive_group(required=True)
    group.add_argument("--issue",action="store_true",help="签发单独的只读权限")
    group.add_argument("--revoke",metavar="ID",help="立即撤销指定权限")
    group.add_argument("--list",action="store_true",help="列出签发记录，不显示密钥")
    p.add_argument("--index",type=Path)
    p.add_argument("--allow-body",action="store_true",help="允许检索及读取正文和识别稿，默认仅元数据")
    p.add_argument("--out",type=Path,help="仅在签发时写入一个新的 .key 文件")
    p.add_argument("--days",type=int,help="有效天数，默认 7")
    p.add_argument("--json",action="store_true")
    p.set_defaults(func=access)
    p=sub.add_parser("serve",help="在前台启动仅本机可用的只读查询，Ctrl+C 停止",allow_abbrev=False)
    p.add_argument("--index",type=Path)
    p.add_argument("--port",type=int,default=8765)
    p.set_defaults(func=serve)
    p=sub.add_parser("notices",help="查看本机失败提醒，或列出全部访问事件",allow_abbrev=False)
    p.add_argument("--all",action="store_true")
    p.add_argument("--json",action="store_true")
    p.add_argument("--limit",type=int,default=30)
    p.set_defaults(func=notices)
