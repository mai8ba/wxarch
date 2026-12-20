"""各来源共享的资料缓存。原始响应和授权参数不进库。"""
from __future__ import annotations

import hashlib
import json
import re

from .library import MAX_MD, METRICS, identity, metric, parse_date, safe_url, string
from .observations import log_values, remember_before, timestamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog (
    article TEXT PRIMARY KEY, biz TEXT NOT NULL, meta TEXT NOT NULL,
    content TEXT NOT NULL, body_state TEXT NOT NULL, last_body TEXT NOT NULL,
    last_metrics TEXT NOT NULL, last_source TEXT NOT NULL, changed INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS catalog_biz ON catalog(biz);
CREATE TABLE IF NOT EXISTS sync_sources (
    channel TEXT PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL,
    state TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sync_items (
    channel TEXT NOT NULL, article TEXT NOT NULL, external_id TEXT,
    first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, last_run TEXT NOT NULL,
    PRIMARY KEY (channel,article)
);
CREATE INDEX IF NOT EXISTS sync_items_external ON sync_items(channel,external_id);
CREATE TABLE IF NOT EXISTS sync_pages (
    channel TEXT NOT NULL, run TEXT NOT NULL, page INTEGER NOT NULL,
    at INTEGER NOT NULL, count INTEGER NOT NULL, added INTEGER NOT NULL, updated INTEGER NOT NULL,
    reported_total INTEGER, first_date TEXT, last_date TEXT, finished INTEGER NOT NULL,
    signature TEXT NOT NULL, PRIMARY KEY (channel,run,page)
);
CREATE INDEX IF NOT EXISTS sync_page_signature ON sync_pages(channel,run,signature);
"""
META = ("biz", "mid", "idx", "title", "published", "author", "account", "url",
        "digest", "position", "is_original", "ip_location", "source_id", "images", "media",
        "word_copy", "measured", "metric_source", *METRICS)
KEY = re.compile(r"[A-Za-z0-9_+=/-]{1,128}:\d{1,24}:\d{1,3}")


def public_key(row):
    key = identity(row)
    if KEY.fullmatch(key) and [string(row.get(k)) for k in ("biz","mid","idx")] != key.split(":"):
        raise ValueError("文章标识与三个微信字段不一致。")
    if KEY.fullmatch(key) or re.fullmatch(r"(?:wcplus|wechat):[a-f0-9]{64}", key):
        return key
    if key and safe_url(key) == key:
        return key
    raise ValueError("存在无效的文章标识，已停止本页。")


def digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf8")).hexdigest()


def _write_index(con, row, meta, state, observed, channel, now):
    """只把带真实微信标识的记录交给下载队列，保留已归档文件与失败状态。"""
    biz, mid, idx = (meta.get(k) for k in ("biz", "mid", "idx"))
    if not biz:
        return
    con.execute("INSERT INTO accounts(biz,name,created_at,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(biz) DO UPDATE SET name=coalesce(nullif(accounts.name,''),excluded.name),"
                "updated_at=excluded.updated_at", (biz, meta.get("account"), now, now))
    if not KEY.fullmatch(meta["source_id"]):
        return
    key = (biz, mid, idx)
    url = meta.get("url") or ""
    published = meta.get("published")
    ts = timestamp(published) if published and len(published) > 10 else None
    status = "cached" if state == "ready" else "new" if url else "listed"
    con.execute(
        "INSERT INTO articles(biz,mid,idx,title,url,publish_ts,status,author,digest) VALUES(?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(biz,mid,idx) DO UPDATE SET title=coalesce(nullif(articles.title,''),excluded.title),"
        "url=coalesce(nullif(articles.url,''),excluded.url),"
        "author=coalesce(nullif(articles.author,''),excluded.author),"
        "digest=coalesce(nullif(articles.digest,''),excluded.digest),"
        "publish_ts=coalesce(nullif(articles.publish_ts,0),excluded.publish_ts),"
        "status=CASE WHEN articles.status IN ('new','failed','listed') AND excluded.status='cached' THEN 'cached' "
        "WHEN articles.status='listed' AND excluded.status='new' THEN 'new' ELSE articles.status END",
        (*key, meta.get("title"), url, ts, status, meta.get("author"), meta.get("digest")))
    if not observed:
        return
    prev = con.execute("SELECT metrics_at FROM articles WHERE biz=? AND mid=? AND idx=?", key).fetchone()
    if prev["metrics_at"] and prev["metrics_at"] > observed:
        return
    changes = {}
    for name in METRICS:
        raw = row.get(name)
        kind, val = metric(raw)
        if kind in ("missing", "unknown"):
            continue
        if kind == "exact" and val <= 9223372036854775807:
            changes[name] = val
        if name in ("read_num", "like_num"):
            changes[name.replace("_num", "_raw")] = string(raw)
            if name not in changes:
                changes[name] = None
    if changes:
        changes.update(metrics_at=observed, metric_source=channel)
        fields = ", ".join(f"{k}=?" for k in changes)
        con.execute(f"UPDATE articles SET {fields} WHERE biz=? AND mid=? AND idx=?", (*changes.values(), *key))


def merge(con, row, stage, missing_only, channel, now, at=None):
    """返回新增、变化、观测数。映射项按独立来源记录，正文缺失时不清空旧稿。"""
    key = public_key(row)
    previous = con.execute("SELECT * FROM catalog WHERE article=?", (key,)).fetchone()
    indexed = None
    if KEY.fullmatch(key):
        indexed = con.execute("SELECT status,read_num,like_num,read_raw,like_raw FROM articles "
                              "WHERE biz=? AND mid=? AND idx=?", key.split(":")).fetchone()
        if indexed:
            remember_before(con, *key.split(":"))
    meta = json.loads(previous["meta"]) if previous else {}
    body = previous["content"] if previous else ""
    state = previous["body_state"] if previous else "missing"
    last_body = previous["last_body"] if previous else "unseen"
    last_metrics = previous["last_metrics"] if previous else "unseen"
    allow = ("biz","mid","idx","source_id","url","title","account","published","author") if stage == "metrics" else META
    for k in allow:
        if k in METRICS or k in ("metric_source", "measured"):
            continue
        if k=="published" and len(meta.get(k,""))>10 and len(row.get(k,""))<=10:
            continue
        if row.get(k) and (not missing_only or not meta.get(k)):
            meta[k] = string(row[k])
    meta["source_id"] = key
    meta["url"] = safe_url(meta.get("url"))
    if stage in ("all", "body") and not (missing_only and (body or indexed and indexed["status"] == "done")):
        last_body = row.get("body_state") or "missing"
        if row.get("body") and len(row["body"].encode("utf-8")) > MAX_MD:
            last_body = "too_large"
        if last_body == "ready" and row.get("body"):
            body, state = row["body"], "ready"
        elif not body:
            state = last_body if last_body != "ready" else "empty"
    values = {}
    count = 0
    observed = None
    if stage in ("all", "metrics"):
        for k in METRICS:
            if missing_only and (metric(meta.get(k))[1] is not None or indexed and k in ("read_num", "like_num")
                                 and (indexed[k] is not None or indexed[k.replace("_num", "_raw")])):
                continue
            if metric(row.get(k))[1] is not None:
                values[k] = string(row[k])
        if values:
            when = parse_date(row.get("measured"))
            observed = at if at is not None else timestamp(when) if when else now
            basis = "observed" if at is not None or len(when)>10 else "day" if when else "import"
            count += log_values(con, key, row["biz"], channel, observed, values, basis)
            if basis=="import" and count==0:
                observed = None
            if observed is not None and (not meta.get("measured") or timestamp(meta["measured"]) <= observed):
                meta.update(values, measured=parse_date(observed), metric_source=channel)
            latest = meta if missing_only else values
            last_metrics = "ready" if all(k in latest for k in ("read_num","like_num")) else "partial"
        elif not missing_only or last_metrics not in ("ready","partial"):
            last_metrics = row.get("_metric_state") or "missing"
        for stamp, sample in row.get("_daily", ()):
            count += log_values(con, key, row["biz"], channel, stamp, sample, "day")
            last_metrics = "daily"
    serialized = json.dumps(meta, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    current = (serialized, body, state, last_body, last_metrics)
    changed = not previous or current != tuple(previous[k] for k in
                                               ("meta", "content", "body_state", "last_body", "last_metrics"))
    if changed:
        con.execute("INSERT INTO catalog(article,biz,meta,content,body_state,last_body,last_metrics,last_source,changed)"
                    " VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(article) DO UPDATE SET biz=excluded.biz,"
                    "meta=excluded.meta,content=excluded.content,body_state=excluded.body_state,"
                    "last_body=excluded.last_body,last_metrics=excluded.last_metrics,"
                    "last_source=excluded.last_source,changed=excluded.changed",
                    (key, meta.get("biz") or "", *current, channel, now))
        _write_index(con, values, meta, state, observed, channel, now)
    return int(not previous and not indexed), int(changed and bool(previous or indexed)), count
