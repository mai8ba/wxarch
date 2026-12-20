"""处理已有列表统计文件。保留原显示值，模糊值不伪装成精确整数。"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from . import config, db
from .library import metric, string, MAX_TABLE


def parse_ui(name):
    """解析列表显示文本。只剥离可识别的尾部统计段，保留含“阅读”的标题。"""
    s = string(name)
    m = re.search(r"阅读\s*([0-9.,，]+[万亿wWkK]?[+＋]?)\s*[^0-9]{0,8}?赞\s*([0-9.,，]+[万亿wWkK]?[+＋]?)",s)
    if not m:
        return s or None, None, None
    def value(raw):
        kind,n = metric(raw)
        if kind == "exact":
            return n
        return raw if kind in ("lower","approx") else None
    return s[:m.start()].strip() or None,value(m[1]),value(m[2])


def match_title(stats, rows):
    """旧界面文件仅以标题为键。只在用户指定的目标号内唯一匹配。"""
    counts = Counter(string(r.get("title")) for r in rows)
    mapped, note = {}, Counter()
    for title, vals in stats.items():
        title = string(title)
        if not title or not isinstance(vals,dict) or not counts[title]:
            note["unknown_titles"] += 1
            continue
        if counts[title] != 1 or title in mapped or vals.get("ambiguous"):
            mapped[title] = None
            note["ambiguous_titles"] += 1
            continue
        out = {}
        for key,short in (("read_num","read"),("like_num","like")):
            raw = vals.get(key)
            if raw is None:
                raw = vals.get(short)
            if metric(raw)[0] in ("exact","lower","approx"):
                out[key] = string(raw)
        if not out:
            note["no_values"] += 1
        mapped[title] = out
    matches = []
    for r in rows:
        vals = mapped.get(string(r.get("title")))
        if vals:
            matches.append((r,vals))
    note["total"] = len(rows)
    note["matched"] = len(matches)
    note["skipped"] = len(rows) - len(matches)
    return matches,dict(note)


def apply_stats(biz, stats, write=False, observed=None):
    path = config.ROOT/"data"/"wxarch.db"
    if not path.is_file():
        raise RuntimeError("没有本地数据库，请先导入链接并归档文章。")
    if not isinstance(stats,dict):
        raise RuntimeError("需要标题映射到 read / like 的 JSON 对象")
    observed = observed if observed is not None else time.time()
    conn = db.connect() if write else sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)
    with closing(conn) as con, con:
        con.row_factory = sqlite3.Row
        if write:
            con.execute("BEGIN IMMEDIATE")
        rows = [dict(r) for r in con.execute("SELECT mid,idx,title FROM articles WHERE biz=?", (biz,))]
        if not rows:
            raise RuntimeError("该 biz 无文章，请核对账号和资料根目录。")
        matches, note = match_title(stats,rows)
        if write:
            from .observations import log_values, remember_before
            for r,vals in matches:
                remember_before(con, biz, r["mid"], r["idx"])
                log_values(con, f"{biz}:{r['mid']}:{r['idx']}", biz, "界面标题匹配", observed, vals, "import")
                prior = con.execute("SELECT metrics_at FROM articles WHERE biz=? AND mid=? AND idx=?",
                                    (biz,r["mid"],r["idx"])).fetchone()
                if prior and prior[0] and prior[0] > observed:
                    note["older_skipped"] = note.get("older_skipped",0)+1
                    continue
                data = {"metric_source":"界面标题匹配", "metrics_at":observed} if "read_num" in vals else {}
                for k,raw in vals.items():
                    kind,n = metric(raw)
                    # 约数与下界单列保留；用于计算的整数列只存明确整数。
                    data[k] = n if kind=="exact" else None
                    data[k.replace("_num","_raw")] = raw
                con.execute("UPDATE articles SET "+", ".join(f"{k}=?" for k in data)
                            +" WHERE biz=? AND mid=? AND idx=?",(*data.values(),biz,r["mid"],r["idx"]))
    return note


def run(args):
    try:
        if args.file.stat().st_size>MAX_TABLE:
            raise RuntimeError("统计文件过大。")
        stats = json.loads(args.file.read_text(encoding="utf-8-sig"))
        note = apply_stats(args.biz,stats,args.apply,observed=args.file.stat().st_mtime)
        if args.json:
            print(json.dumps(dict(applied=args.apply,**note),ensure_ascii=False))
        else:
            print("已回填" if args.apply else "预览，未写入",f"可匹配 {note['matched']} 篇，跳过 {note['skipped']} 篇，"
                  f"同名或歧义标题 {note.get('ambiguous_titles',0)} 组，找不到的标题 {note.get('unknown_titles',0)} 条。")
            if not args.apply:
                print("请确认数据来自同一公众号。文件时间仅作记录参考，确认写入请加 --apply。")
        return 0
    except (OSError,ValueError,sqlite3.Error,RuntimeError) as exc:
        print(f"互动数据处理失败，{exc}",file=sys.stderr)
        return 1


def register(sub):
    p=sub.add_parser("metrics",help="预览旧 stats_ui.json 与单号文章的匹配，明确 --apply 时才回填",allow_abbrev=False)
    p.add_argument("file",type=Path)
    p.add_argument("--biz",required=True)
    p.add_argument("--apply",action="store_true",help="确认按单号唯一标题写入阅读和点赞，跳过重名")
    p.add_argument("--json",action="store_true")
    p.set_defaults(func=run)
