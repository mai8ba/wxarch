"""按文章、来源、指标和观测时刻保留不可变的历史读数。"""
from __future__ import annotations

import csv
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import config
from .library import CST, METRICS, LABELS, date_windows, identity, metric, parse_date, string
from .reports import cell, staged

FIELDS = {k: LABELS[k] for k in METRICS}
FIELDS.update(read_user="阅读人数", like_user="拇指赞人数", zaikan_user="爱心赞人数",
              share_user="分享人数", collection_user="收藏人数", comment_count="留言条数",
              praise_money="赞赏金额（分）", read_subscribe_user="阅读后关注人数")

SCHEMA = """
CREATE TABLE IF NOT EXISTS observations (
    article TEXT NOT NULL, biz TEXT, field TEXT NOT NULL, source TEXT NOT NULL,
    at INTEGER NOT NULL, raw TEXT NOT NULL, kind TEXT NOT NULL, value TEXT,
    basis TEXT NOT NULL DEFAULT 'observed',
    PRIMARY KEY(article,field,source,at,raw)
);
CREATE INDEX IF NOT EXISTS observations_by_time ON observations(field,at);
"""


def timestamp(value):
    text = parse_date(value)
    if not text:
        raise ValueError("需要有效的日期或观测时间。")
    return int(datetime.fromisoformat(text).replace(tzinfo=CST).timestamp())


def log_values(con, key, biz, source, at, values, basis="observed"):
    """只保存可识别的观测值。来源内同秒两次不同读数不能互相覆盖。"""
    count = 0
    for field, value in values.items():
        if field not in FIELDS:
            continue
        kind, n = metric(value)
        if kind in ("missing", "unknown"):
            continue
        if basis == "import":
            before = con.execute("SELECT raw FROM observations WHERE article=? AND field=? AND source=? "
                                 "ORDER BY at DESC,rowid DESC LIMIT 1", (key, field, source)).fetchone()
            if before and before[0] == string(value):
                continue
        cur = con.execute(
            "INSERT OR IGNORE INTO observations(article,biz,field,source,at,raw,kind,value,basis) "
            "VALUES(?,?,?,?,?,?,?,?,?)", (key, biz, field, source, int(at), string(value), kind, str(n),basis))
        count += cur.rowcount
    return count


def remember_before(con, biz, mid, idx):
    """升级前已有观测时间的读数，在第一次刷新之前一并存档。"""
    prev = con.execute("SELECT metrics_at,metric_source,read_raw,like_raw," + ",".join(METRICS) + " "
                       "FROM articles WHERE biz=? AND mid=? AND idx=?", (biz, mid, idx)).fetchone()
    if prev and prev["metrics_at"] and not con.execute(
            "SELECT 1 FROM observations WHERE article=? LIMIT 1", (f"{biz}:{mid}:{idx}",)).fetchone():
        vals = {k:prev[k] for k in METRICS}
        for name in ("read","like"):
            vals[name+"_num"] = prev[name+"_raw"] or prev[name+"_num"]
        log_values(con, f"{biz}:{mid}:{idx}", biz, prev["metric_source"] or "本地库",
                   prev["metrics_at"], vals)


def readonly():
    path = config.ROOT / "data" / "wxarch.db"
    if not path.is_file():
        raise RuntimeError("本机还没有文章库，请先导入或同步资料。")
    con = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    return con


def tables(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def trends(con, field, biz=None, ranges=None, age_hours=None, tolerance_hours=1, source=None):
    """同一来源内比较。指定发表后时长时，每篇只选目标时刻附近的一次观测。"""
    spans = date_windows(ranges)
    if age_hours is not None and age_hours < 0 or tolerance_hours < 0:
        raise ValueError("观测时长与容差不能为负数。")
    known = tables(con)
    if "observations" not in known:
        return []
    headers = {}
    if "catalog" in known:
        for key, meta in con.execute("SELECT article,meta FROM catalog"):
            headers[key] = json.loads(meta)
    for r in con.execute("SELECT biz,mid,idx,title,publish_ts,url FROM articles"):
        key = identity(dict(r))
        if key not in headers:
            headers[key] = dict(title=r["title"], published=parse_date(r["publish_ts"]))
        elif not headers[key].get("published"):
            headers[key]["published"] = parse_date(r["publish_ts"])
    groups = {}
    for item in con.execute("SELECT * FROM observations WHERE field=? ORDER BY at,rowid", (field,)):
        if biz and item["biz"] not in biz or source and item["source"] != source:
            continue
        when = datetime.fromtimestamp(item["at"], CST).strftime("%Y-%m-%d %H:%M:%S")
        if spans and not any(a <= when[:10] <= b for a, b in spans):
            continue
        key = item["article"]
        pub = headers.get(key, {}).get("published", "")
        elapsed = None
        if pub and len(pub) > 10 and item["basis"] == "observed":
            elapsed = (item["at"] - timestamp(pub))/3600
        if age_hours is not None and (elapsed is None or elapsed < 0 or abs(elapsed-age_hours) > tolerance_hours):
            continue
        groups.setdefault((key, item["biz"], item["source"]), []).append(
            dict(at=when, raw=item["raw"], kind=item["kind"], basis=item["basis"], age_hours=round(elapsed, 3) if elapsed is not None else None,
                 value=int(item["value"]) if item["kind"] == "exact" else None))
    rows = []
    for (key, account, channel), observations in groups.items():
        first, last = observations[0], observations[-1]
        growth = None
        if age_hours is not None:
            first = last = min(observations, key=lambda p: abs(p["age_hours"] - age_hours))
        elif first["at"] != last["at"] and first["value"] is not None and last["value"] is not None:
            growth = last["value"] - first["value"]
        rows.append(dict(article=key, biz=account, title=headers.get(key, {}).get("title", ""),
                         field=field, source=channel, first=first["raw"], first_at=first["at"], last=last["raw"],
                         last_at=last["at"], first_basis=first["basis"], last_basis=last["basis"],
                         age_hours=last["age_hours"], change=growth, points=observations))
    return rows


def run(args):
    with closing(readonly()) as con:
        result = trends(con, args.field, args.biz, args.ranges, args.age_hours, args.tolerance_hours, args.channel)
    if args.out:
        if args.out.suffix.lower() != ".csv":
            raise ValueError("观测表请使用 .csv 后缀。")

        def write(path):
            with path.open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["公众号标识", "标题", "文章标识", "指标", "来源", "起始记录", "起始时间",
                                 "末次记录", "末次时间", "发文后小时", "精确增量", "观测次数", "起始时间口径", "末次时间口径"])
                basis = {"observed":"实际记录","import":"本地入库","day":"日累计或仅提供日期"}
                for r in result:
                    writer.writerow([cell(x) for x in [r["biz"], r["title"], r["article"], FIELDS[r["field"]],
                        r["source"], r["first"], r["first_at"], r["last"], r["last_at"], r["age_hours"],
                        r["change"], len(r["points"]),basis[r["first_basis"]],basis[r["last_basis"]]]])
        staged(args.out, write)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"{FIELDS[args.field]} 共 {len(result)} 组。按来源分组，仅两端均精确时计算变化。")
        if any(p["basis"]=="import" for r in result for p in r["points"]):
            print("部分读数缺少实际记录时间，已标为入库时间，不参与同发文时长比较。")
        for r in result[:20]:
            delta = r["change"] if r["change"] is not None else "—"
            print(f"{r['title'] or r['article']}　{r['source']}　{r['first']} → {r['last']}　变化 {delta}")
    return 0


def register(sub):
    p = sub.add_parser("trend", help="按来源比较历史读数，或取发文后相同小时的观测", allow_abbrev=False)
    p.add_argument("--field", choices=list(FIELDS), default="read_num")
    p.add_argument("--biz", action="append")
    p.add_argument("--channel", help="只比较指定来源")
    p.add_argument("--range", dest="ranges", action="append", help="观测日期范围，含两端")
    p.add_argument("--age-hours", type=int, help="按发表后 N 小时选最近的一次观测")
    p.add_argument("--tolerance-hours", type=int, default=1)
    p.add_argument("-o", "--out", type=Path, help="另存 CSV 观测对照表")
    p.add_argument("--json", action="store_true", help="输出所有观测点")
    p.set_defaults(func=run)
