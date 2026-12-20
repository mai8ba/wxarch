"""在本地文章清单上预览、跟踪与核对任务。报告仅包含白名单中的字段。"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import config
from .library import (CST, STATES, article_account, date_windows, identity, metric,
                      parse_date, safe_url, string)
from .reports import selection_keys, staged
from .urls import parse_article_url


def report_options(parser):
    parser.add_argument("--report", type=Path, help="另存 .html 离线任务报告，可筛选并保存选单")
    parser.add_argument("--overwrite-report", action="store_true", help="允许替换已有的任务报告")


def _checked_path(path, sources, overwrite):
    if path.suffix.lower() != ".html":
        raise RuntimeError("--report 请使用 .html 文件名。")
    target = path.resolve()
    if any(s and (target == s.resolve() or s.resolve() in target.parents) for s in sources):
        raise RuntimeError("报告请放在输入资料之外，不能覆盖原资料。")
    if any((config.ROOT / name).resolve() in target.parents for name in ("archive", "data")):
        raise RuntimeError("任务报告请保存在 archive 和 data 目录以外。")
    if path.is_symlink() or (path.exists() and not overwrite):
        raise RuntimeError("任务报告已存在或是符号链接，请换文件名或明确加 --overwrite-report。")
    if path.exists():
        with path.open("rb") as src:
            if b'wxarch.task.v1' not in src.read(512):
                raise RuntimeError("只能替换 wxarch 任务报告，请另选文件名。")
    return path


def _value(v):
    return string(v) if metric(v)[0] in ("exact", "approx", "lower") else ""


def _entry(row, audit):
    url = safe_url(row.get("url"))
    ref = parse_article_url(url)
    link = "none"
    if ref:
        q = parse_qs(urlsplit(url).query)
        link = "long" if ref.sn and "idx" in q else "partial"
        if any(row.get(k) and str(row[k]) != getattr(ref, k) for k in ("biz", "mid", "idx")):
            url, link = "", "none"
    elif url:
        link = "short"
    key = identity(row)
    if "://" in key:
        key = safe_url(key)
    elif not re.fullmatch(r"(?:[A-Za-z0-9_+=/-]{1,128}:\d{1,24}:\d{1,3}|(?:wcplus|wechat):[a-f0-9]{64})", key):
        key = ""
    status = row.get("status")
    state = row.get("body_state", "missing")
    if not audit:
        result = "retry" if status == "failed" else "queued"
    elif row.get("_unmatched"):
        result = "absent"
    elif state == "ready":
        result = "ready"
    elif status in ("failed", "deleted", "skipped"):
        result = status
    elif state == "other":
        result = "other"
    elif state == "missing" and status in ("new", "listed"):
        result = "queued"
    else:
        result = "check"
    return dict(id=key, biz=string(row.get("biz")), account=string(row.get("account")),
                title=string(row.get("title")), author=string(row.get("author")), url=url,
                published=row.get("published") or parse_date(row.get("publish_ts")), link=link,
                result=result, detail=STATES.get(state, "待核") if audit else "",
                lastBody=row.get("_last_body",""), lastMetrics=row.get("_last_metrics",""),
                ocr=bool(row.get("ocr_text")), chars=row.get("chars") if audit else None, noWord=row.get("word_copy") == "未见",
                read=_value(row.get("read_raw") or row.get("read_num")),
                like=_value(row.get("like_raw") or row.get("like_num")))


class TaskReport:
    """初次写入在处理前完成。运行快照限频并原子替换，结束时强制刷新。"""
    def __init__(self, path, rows, mode, info, overwrite=False, sources=()):
        self.path = _checked_path(path, sources, overwrite)
        self.replace = overwrite
        self.template = Path(__file__).with_name("task.html").read_text(encoding="utf-8")
        self.rows = [_entry(r, mode == "audit") for r in rows]
        self.by_id = {identity(src): item for src, item in zip(rows, self.rows)}
        self.mode = mode
        self.info = {k: info[k] for k in ("loaded", "matched", "excluded", "notes", "limit", "ranges",
                                         "accounts", "scope", "coverage", "sync") if k in info}
        self.last = None

    def save(self, mode=None):
        if mode:
            self.mode = mode
        when = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
        data = dict(mode=self.mode, updated=when, info=self.info, rows=self.rows)
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
        page = self.template.replace("{{PAYLOAD}}", encoded)
        try:
            staged(self.path, lambda p: p.write_text(page, encoding="utf-8"), self.replace)
        except OSError as exc:
            raise RuntimeError(f"任务报告保存失败，请检查目录权限和空间。{exc}") from exc
        self.replace = True
        self.last = time.monotonic()

    def update(self, article, outcome, elapsed, size, result):
        # 回调在队列锁内执行，不存异常原文、原始网页、文件路径或请求参数。
        row = self.by_id[identity(article)]
        row.update(result=outcome, seconds=round(elapsed, 2), size=size,
                   time=datetime.now(CST).strftime("%H:%M:%S"))
        if result:
            row["title"] = result.title or row["title"]
            row["account"] = result.account_name or row["account"]
            meta = result.metadata
            row["author"] = meta.get("author") or row["author"]
            row["published"] = parse_date(meta.get("publish_ts")) or row["published"]
            for key in ("read", "like"):
                value = _value(meta.get(key + "_num"))
                if value:
                    row[key] = value
            if result.warnings and result.indexed:
                row["result"] = "warn"
        if time.monotonic() - self.last >= 2:
            self.save()


def _read_plan(args, spans):
    """预览不建库、不迁移，只查必要的文章字段。先按选单及状态过滤，再按号限量。"""
    path = config.ROOT / "data" / "wxarch.db"
    if not path.is_file():
        raise RuntimeError("没有文章库，请先导入有权使用的文章清单，或用 audit --source 核对本地文件。")
    keys = selection_keys(args.selection) if args.selection else None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only = ON")
        con.execute("BEGIN")
        known = {r["biz"]: r["name"] or r["biz"] for r in
                 con.execute("SELECT biz, name FROM accounts ORDER BY updated_at DESC, biz")}
        if args.from_article is not None:
            if parse_article_url(safe_url(args.from_article)):
                source = ({"biz": biz} for biz in known)
            else:
                source = map(dict, con.execute("SELECT biz, url FROM articles WHERE url LIKE '%/s/%'"))
            queue = [article_account(args.from_article, source)]
        elif args.all_accounts or (keys is not None and not args.biz):
            queue = list(known)
        else:
            queue = list(dict.fromkeys(args.biz or list(known)[:1]))
        if not queue:
            raise RuntimeError("当前资料库没有公众号，请先导入文章清单。")
        if any(b not in known for b in queue):
            raise RuntimeError("找不到指定账号，请用 status 核对 biz。")
        fields = ("biz", "mid", "idx", "sn", "title", "url", "status", "publish_ts",
                  "author", "read_num", "like_num", "read_raw", "like_raw")
        cols = {r["name"] for r in con.execute("PRAGMA table_info(articles)")}
        query = ("SELECT " + ",".join(k for k in fields if k in cols) +
                 " FROM articles WHERE biz=? ORDER BY publish_ts DESC, length(mid) DESC, mid DESC, CAST(idx AS INTEGER)")
        wanted = {"failed"} if args.failed_only else {"new", "failed"} if args.retry_failed else {"new"}
        batches, notes, excluded = [], Counter(), Counter()
        loaded = matched = 0
        for biz in queue:
            chosen = []
            count = unknown = hits = 0
            for item in con.execute(query, (biz,)):
                row = dict(item)
                if keys is not None and identity(row) not in keys:
                    continue
                hits += 1
                if row["status"] not in wanted:
                    excluded["status"] += 1
                    continue
                count += 1
                date = parse_date(row.get("publish_ts"))[:10]
                if spans and not date:
                    unknown += 1
                    excluded["date_unknown"] += 1
                    continue
                if spans and not any(a <= date <= b for a, b in spans):
                    excluded["out_of_range"] += 1
                    continue
                matched += 1
                if args.limit is not None and len(chosen) >= args.limit:
                    excluded["limit"] += 1
                    continue
                row["account"] = known[biz]
                chosen.append(row)
            loaded += hits
            if keys is None or hits:
                batches.append((biz, known[biz], count, unknown, chosen))
        if keys is not None:
            notes["selected"] = loaded
            if loaded < len(keys):
                notes["absent"] = len(keys) - loaded
    info = dict(loaded=loaded, matched=matched, notes=dict(notes), excluded=dict(excluded),
                limit=args.limit, ranges=args.ranges or [], accounts=len(batches),
                scope="failed" if args.failed_only else "both" if args.retry_failed else "new")
    return batches, info


def run_fetch(args, opts):
    from .pipeline import fetch_articles
    from .local_service import event
    spans = date_windows(args.ranges)
    if args.limit is not None and args.limit < 0:
        raise RuntimeError("--limit 不能为负数")
    if args.workers < 1 or min(args.pause_every, args.pause_seconds, args.delay) < 0:
        raise RuntimeError("并发至少为 1，延时及暂停参数需非负。")
    if args.overwrite_report and not args.report:
        raise RuntimeError("--overwrite-report 只能与 --report 一起使用。")
    try:
        batches, info = _read_plan(args, spans)
        report = None
        if args.report:
            rows = [r for *_, chosen in batches for r in chosen]
            report = TaskReport(args.report, rows, "plan" if args.plan else "running", info,
                                args.overwrite_report, [args.selection])
            report.save()
            print("任务报告", args.report)
    except (sqlite3.Error, ValueError, OSError) as exc:
        raise RuntimeError(f"任务预览失败，{exc}") from exc
    if spans:
        print("按北京时间筛选，未标明发布日期的链接不进入本轮。")
    if args.selection:
        print(f"选单命中 {info['loaded']} 篇，范围内未找到 {info['notes'].get('absent', 0)} 篇，"
              f"因当前状态跳过 {info['excluded'].get('status', 0)} 篇。")
    if args.failed_only:
        print("仅处理失败项，未开始的文章保留在原队列。")
    for i, (_, account, count, unknown, chosen) in enumerate(batches, 1):
        suffix = f"　日期未知 {unknown}" if spans else ""
        print(f"[{i}/{len(batches)}] {account}{suffix}　待处理 {count}，本次计划 {len(chosen)} 篇")
    if not batches:
        print("选单未匹配到本地文章，未开始下载。")
    if args.plan:
        return 0
    final = "paused"
    reason = "interrupted"
    done_count = 0
    total_count = sum(len(chosen) for *_,chosen in batches)
    progress = getattr(args,"progress",None)
    cancelled = getattr(args,"cancelled",None)

    class UserPause(Exception):
        pass

    def notify(*values):
        nonlocal done_count
        if report:
            report.update(*values)
        done_count += 1
        if progress:
            progress(dict(processed=done_count,total=total_count))
        if cancelled and cancelled() and done_count<total_count:
            raise UserPause

    try:
        for biz, _, _, _, chosen in batches:
            if not chosen:
                continue
            stats = fetch_articles(
                biz=biz, delay=args.delay, pause_every=args.pause_every, pause_seconds=args.pause_seconds,
                opts=opts, workers=args.workers, planned=chosen,
                on_update=notify if report or progress or cancelled else None)
            print(f"本次结果：完成 {stats['done']}，不可访问 {stats['deleted']}，"
                  f"跳过 {stats['skipped']}，失败 {stats['failed']}")
            if stats["failed"]:
                event("fetch","failed",amount=stats["failed"])
            if stats["blocked"] or stats["stopped"]:
                event("fetch","pause")
                reason = stats["stopped"] or "blocked"
                print("队列已暂停，剩余公众号未启动。")
                return 2
        final = "finished"
        reason = "complete"
        return 0
    except UserPause:
        reason = "cancelled"
        event("fetch","pause")
        return 2
    except KeyboardInterrupt:
        reason = "cancelled"
        raise
    finally:
        if report:
            report.info["reason"] = reason
            report.save(final)
