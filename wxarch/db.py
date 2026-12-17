"""SQLite 存储：凭证、公众号、文章。"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Iterable

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS creds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    biz TEXT NOT NULL,
    params TEXT NOT NULL,
    captured_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_creds_biz ON creds(biz, captured_at DESC);

CREATE TABLE IF NOT EXISTS accounts (
    biz TEXT PRIMARY KEY,
    name TEXT,
    gh_id TEXT,
    dir TEXT,
    list_offset INTEGER NOT NULL DEFAULT 0,
    list_done INTEGER NOT NULL DEFAULT 0,
    list_updated_at REAL,
    created_at REAL,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS articles (
    biz TEXT NOT NULL,
    mid TEXT NOT NULL,
    idx TEXT NOT NULL,
    sn TEXT,
    title TEXT,
    digest TEXT,
    url TEXT,
    cover TEXT,
    publish_ts INTEGER,
    item_type TEXT NOT NULL DEFAULT 'article',
    raw TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    error TEXT,
    dir TEXT,
    fetched_at REAL,
    PRIMARY KEY (biz, mid, idx)
);
CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status);
"""


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(config.db_path(), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def save_creds(biz: str, params: dict[str, str], captured_at: float | None = None) -> None:
    """保存一次抓到的 getmsg 请求参数（连同 key/uin/pass_ticket/appmsg_token 等）。"""
    if captured_at is None:
        captured_at = time.time()
    con = connect()
    with con:
        con.execute(
            "INSERT INTO creds(biz, params, captured_at) VALUES (?,?,?)",
            (biz, json.dumps(params, ensure_ascii=False), captured_at),
        )
        # 每个号只留最近 5 条
        con.execute(
            "DELETE FROM creds WHERE biz=? AND id NOT IN "
            "(SELECT id FROM creds WHERE biz=? ORDER BY captured_at DESC LIMIT 5)",
            (biz, biz),
        )
    con.close()


def latest_creds(biz: str | None = None) -> dict | None:
    con = connect()
    if biz:
        r = con.execute(
            "SELECT * FROM creds WHERE biz=? ORDER BY captured_at DESC LIMIT 1", (biz,)
        ).fetchone()
    else:
        r = con.execute("SELECT * FROM creds ORDER BY captured_at DESC LIMIT 1").fetchone()
    con.close()
    if not r:
        return None
    d = dict(r)
    d["params"] = json.loads(d["params"])
    return d


def ensure_account(biz: str, name: str | None = None) -> None:
    now = time.time()
    con = connect()
    with con:
        con.execute(
            "INSERT OR IGNORE INTO accounts(biz, name, created_at, updated_at) VALUES (?,?,?,?)",
            (biz, name, now, now),
        )
        if name:
            con.execute(
                "UPDATE accounts SET name=COALESCE(name, ?), updated_at=? WHERE biz=?",
                (name, now, biz),
            )
    con.close()


def get_account(biz: str) -> dict | None:
    con = connect()
    r = con.execute("SELECT * FROM accounts WHERE biz=?", (biz,)).fetchone()
    con.close()
    return dict(r) if r else None


def update_account(biz: str, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    con = connect()
    with con:
        con.execute(f"UPDATE accounts SET {cols} WHERE biz=?", (*fields.values(), biz))
    con.close()


def list_accounts() -> list[dict]:
    con = connect()
    rows = con.execute(
        "SELECT a.*, (SELECT COUNT(*) FROM articles x WHERE x.biz=a.biz) AS n_articles "
        "FROM accounts a ORDER BY a.updated_at DESC"
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]


def upsert_articles(items: Iterable[dict]) -> tuple[int, int]:
    """按 (biz, mid, idx) 去重入库，返回 (新增, 已存在)。已存在的记录不改状态。"""
    inserted = skipped = 0
    con = connect()
    with con:
        for it in items:
            cur = con.execute(
                "INSERT OR IGNORE INTO articles"
                "(biz, mid, idx, sn, title, digest, url, cover, publish_ts, item_type, raw, status) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    it["biz"], it["mid"], it["idx"], it.get("sn"), it.get("title"),
                    it.get("digest"), it.get("url"), it.get("cover"), it.get("publish_ts"),
                    it.get("item_type", "article"), it.get("raw"), it.get("status", "new"),
                ),
            )
            if cur.rowcount:
                inserted += 1
            else:
                skipped += 1
    con.close()
    return inserted, skipped


def refresh_urls(items: Iterable[dict]) -> int:
    """重复导入链接清单时，刷新尚未归档文章（new/failed）的 url/sn。

    典型场景：第一次导入的旧清单是不带 chksm 的长链接（会被验证页拦），
    重新导入带 chksm 的新清单后应把库里的 URL 换掉。已 done/deleted/skipped 的不动。
    """
    refreshed = 0
    con = connect()
    with con:
        for it in items:
            cur = con.execute(
                "UPDATE articles SET url=?, sn=? WHERE biz=? AND mid=? AND idx=? "
                "AND status IN ('new','failed') AND (url IS NULL OR url != ?)",
                (it["url"], it.get("sn"), it["biz"], it["mid"], it["idx"], it["url"]),
            )
            refreshed += cur.rowcount
    con.close()
    return refreshed


def articles_to_fetch(biz: str | None = None, limit: int | None = None,
                      retry_failed: bool = False) -> list[dict]:
    statuses = ["new"] + (["failed"] if retry_failed else [])
    where = "status IN (%s)" % ",".join("?" * len(statuses))
    args: list = list(statuses)
    if biz:
        where += " AND biz=?"
        args.append(biz)
    sql = f"SELECT * FROM articles WHERE {where} ORDER BY publish_ts DESC, mid DESC"
    if limit is not None and limit >= 0:
        sql += " LIMIT ?"
        args.append(limit)
    con = connect()
    rows = con.execute(sql, args).fetchall()
    con.close()
    return [dict(r) for r in rows]


def set_status(biz: str, mid: str, idx: str, status: str, error: str | None = None,
               dir: str | None = None, fetched: bool = False) -> None:
    sets = ["status=?", "error=?"]
    args: list = [status, error]
    if dir is not None:
        sets.append("dir=?")
        args.append(dir)
    if fetched:
        sets.append("fetched_at=?")
        args.append(time.time())
    args += [biz, mid, idx]
    con = connect()
    with con:
        con.execute(f"UPDATE articles SET {', '.join(sets)} WHERE biz=? AND mid=? AND idx=?", args)
    con.close()


def fill_title(biz: str, mid: str, idx: str, title: str) -> None:
    """补全从链接清单导入时缺失的标题（已有标题不覆盖）。"""
    if not title:
        return
    con = connect()
    with con:
        con.execute(
            "UPDATE articles SET title=? WHERE biz=? AND mid=? AND idx=? AND (title IS NULL OR title='')",
            (title, biz, mid, idx),
        )
    con.close()


def stats(biz: str | None = None) -> dict:
    con = connect()
    w = "WHERE biz=?" if biz else ""
    a = [biz] if biz else []
    total = con.execute(f"SELECT COUNT(*) FROM articles {w}", a).fetchone()[0]
    rows = con.execute(f"SELECT status, COUNT(*) n FROM articles {w} GROUP BY status", a).fetchall()
    con.close()
    return {"total": total, "by_status": {r["status"]: r["n"] for r in rows}}
