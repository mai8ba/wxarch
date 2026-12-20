"""单独构建的本地搜索快照，删除或重建均不影响原始资料。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from . import config, library, ocr, reports

INDEX_ID = 0x57584152
FORMAT = 1
FIELDS = ("title", "digest", "author", "body", "ocr_text")


def default_path():
    return config.ROOT / "data" / "search-index.db"


def build(path, rows, notes):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"PRAGMA application_id={INDEX_ID}")
        db.execute(f"PRAGMA user_version={FORMAT}")
        db.execute("CREATE TABLE metadata(payload TEXT NOT NULL)")
        db.execute("""CREATE TABLE docs(id TEXT NOT NULL UNIQUE, record TEXT NOT NULL,
                   terms TEXT NOT NULL, published TEXT NOT NULL)""")
        trigram = True
        try:
            db.execute("""CREATE VIRTUAL TABLE grams USING fts5(
                       terms, content='', tokenize='trigram case_sensitive 1')""")
        except sqlite3.OperationalError as exc:
            if not any(s in str(exc).lower() for s in ("tokenizer", "no such module", "tokenize directive")):
                raise
            trigram = False
        for r in rows:
            terms = "\n".join(r.get(k,"") for k in FIELDS).casefold()
            # 快照只保存搜索需要的字段。禁止把原始数据表或任意私有字段复制到快照。
            data = dict(library.public_row(r, True), _value=r["_value"])
            for k in ("_last_body","_last_metrics"):
                if k in r:
                    data[k] = r[k]
            cur = db.execute("INSERT INTO docs VALUES (?,?,?,?)",
                             (r["source_id"], json.dumps(data,ensure_ascii=False), terms, r["published"]))
            if trigram:
                db.execute("INSERT INTO grams(rowid,terms) VALUES (?,?)", (cur.lastrowid, terms))
        db.execute("CREATE INDEX doc_date ON docs(published DESC,id)")
        meta = dict(total=len(rows), ocr=sum(bool(r.get("ocr_text")) for r in rows),
                    built=datetime.now(library.CST).isoformat(timespec="seconds"),
                    trigram=trigram, notes=notes)
        db.execute("INSERT INTO metadata VALUES (?)", (json.dumps(meta,ensure_ascii=False),))
        db.commit()
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("检索快照校验失败，旧文件未更改。")
        return meta


@contextmanager
def opening(path):
    if path.is_symlink() or not path.is_file():
        raise RuntimeError("请指定 index 命令生成的本地快照文件。")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if (db.execute("PRAGMA application_id").fetchone()[0] != INDEX_ID or
                db.execute("PRAGMA user_version").fetchone()[0] != FORMAT):
            raise RuntimeError("文件不是受支持的 wxarch 检索快照，请另选路径。")
        result = db.execute("SELECT payload FROM metadata").fetchone()
        meta = json.loads(result[0]) if result else None
        if not isinstance(meta, dict) or not {"total","trigram","notes","built"} <= meta.keys():
            raise RuntimeError("快照元数据不完整，请重新生成。")
        yield db, meta


def condition(query, any_word, trigram):
    """精确子串语义。长词用三字符索引，短词和老版 SQLite 直接用 instr。"""
    words = list(dict.fromkeys(query.casefold().split()))
    if not words:
        return "1", []
    if len(words)>64 or len(query)>8192 or "\0" in query:
        raise RuntimeError("检索条件最多 64 个词、8192 个字符，不支持空字符。")
    tests, params, grams = [], [], []
    combine = " OR " if any_word else " AND "
    for word in words:
        if len(word) >= 3 and trigram:
            grams.append('"' + word.replace('"','""') + '"')
        else:
            tests.append("instr(terms, ?) > 0")
            params.append(word)
    if grams:
        tests.append("rowid IN (SELECT rowid FROM grams WHERE grams MATCH ?)")
        params.append(combine.join(grams))
    return combine.join(tests), params


def load(path, query="", any_word=False, *, article=None, limit=None, offset=0):
    with opening(path) as (db, meta):
        clause, params = condition(query, any_word, meta["trigram"])
        if article is not None:
            clause,params = "id=?", [article]
        sql = "SELECT record FROM docs WHERE " + clause
        if limit is not None:
            sql += " ORDER BY published DESC,id LIMIT ? OFFSET ?"
            params += [limit,offset]
        rows = [json.loads(r[0]) for r in db.execute(sql, params)]
        for r in rows:
            r["url"] = library.safe_url(r.get("url"))
        return rows, dict(meta["notes"], index_snapshot=meta["built"]), meta["total"]


def run(args):
    out = args.out or default_path()
    inputs = [p.resolve() for p in [*args.source,args.metrics,args.ocr_file] if p]
    if (out.suffix.lower() not in (".db",".sqlite",".sqlite3") or out.is_symlink() or
            out.resolve() == (config.ROOT/"data"/"wxarch.db").resolve() or
            (config.ROOT/"archive").resolve() in out.resolve().parents or
            any(p==out.resolve() or p in out.resolve().parents for p in inputs)):
        raise RuntimeError("请指定输入目录和原始资料库之外的独立 .db 文件。")
    if out.exists():
        if not args.rebuild:
            raise RuntimeError("已有快照，确认要重建请使用 --rebuild。")
        with opening(out):
            pass
    rows, notes = library.collect(args.source,args.metrics)
    ocr.overlay(rows,args.ocr_file,notes)
    if not rows:
        raise RuntimeError("来源没有可索引的记录，未写入快照。")
    reports.staged(out,lambda p:build(p,rows,notes),args.rebuild and out.exists())
    with opening(out) as (_,meta):
        print(json.dumps(meta,ensure_ascii=False) if args.json else
              f"已索引 {meta['total']} 篇，附识别稿 {meta['ocr']} 篇。"
              f"{'已启用全文索引' if meta['trigram'] else '使用兼容检索'}。资料变动后请重建。\n{out}")
    return 0


def register(sub):
    p = sub.add_parser("index",help="生成可重建的本地检索快照，支持中文和图片识别稿",allow_abbrev=False)
    p.add_argument("--source",type=Path,action="append",default=[],help="本地文件或目录，可重复，省略读本地库")
    p.add_argument("--ocr-file",type=Path)
    p.add_argument("--metrics",type=Path)
    p.add_argument("-o","--out",type=Path,help="默认 data/search-index.db")
    p.add_argument("--rebuild",action="store_true",help="仅替换由本工具生成的同版本快照")
    p.add_argument("--json",action="store_true")
    p.set_defaults(func=run)
