"""本地与授权接口分批同步。文章、观测、页日志和游标在同一事务中提交。"""
from __future__ import annotations

import json
import re
from copy import copy
import sqlite3
import time
import uuid
from collections import Counter
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from . import catalog, config, db, providers
from .library import CST, article_account, collect, date_windows, fingerprint, safe_url, parse_date, metric
from .observations import readonly, tables, timestamp
from .reports import selection_keys, staged
from .urls import parse_article_url

CHANNELS = {"wechat":"微信已发布", "wxstats":"微信每日累计", "wcplus":"WCPlus", "dajiala":"第三方历史目录"}


def _read_biz(address, online):
    link = safe_url(address)
    if not link:
        raise RuntimeError("需要有效的微信文章地址。")
    ref = parse_article_url(link)
    if ref:
        return ref.biz
    if (config.ROOT/"data"/"wxarch.db").is_file():
        with closing(readonly()) as con:
            try:
                sources = list(map(dict, con.execute("SELECT biz,url FROM articles WHERE url=?", (link,))))
                if "catalog" in tables(con):
                    for row in con.execute("SELECT meta FROM catalog WHERE article=?", (link,)):
                        sources.append(json.loads(row["meta"]))
                return article_account(link, sources)
            except RuntimeError:
                pass
    if online:
        return providers.public_biz(link)
    raise RuntimeError("短链接尚无本地对应账号。可提供长链接、--biz 或明确加 --resolve-online 在线识别。")


def account_list(path):
    """清单每行一个 biz 或完整文章链接。只使用资料标识，绝不将行内容当作命令。"""
    if not path.is_file() or path.stat().st_size>4*1024*1024 or path.suffix.lower()!=".txt":
        raise ValueError("账号清单请使用不超过 4 MiB 的 TXT 文件。")
    targets = {}
    for i,text in enumerate(path.read_text(encoding="utf-8-sig").splitlines(),1):
        source = text.strip()
        if not source:
            continue
        ref = parse_article_url(safe_url(source))
        biz = ref.biz if ref else source
        if not re.fullmatch(r"[A-Za-z0-9_+=/-]{1,128}",biz):
            raise ValueError(f"账号清单第 {i} 行请填写 biz 或带账号标识的文章长链接。")
        targets[biz] = None
    if not targets:
        raise ValueError("账号清单为空。")
    return list(targets)


def _prepare(args, call):
    kind = args.provider
    if not 1 <= args.page_size <= 200 or args.max_pages is not None and not 1 <= args.max_pages <= 100000:
        raise ValueError("每页 1–200 条，--max-pages 需为 1–100000 的整数。")
    if args.label and not re.fullmatch(r"[\w .-]{1,50}", args.label):
        raise ValueError("来源名称只支持简短的中英文、数字、空格、点和横线。")
    if args.at and kind != "file":
        raise ValueError("--at 只用于有明确观测时间的本地文件。")
    if args.at:
        if len(parse_date(args.at))<=10:
            raise ValueError("--at 需要日期和具体时刻，例如 2026-01-02T10:30:00。")
        args.observed = timestamp(args.at)
    else:
        args.observed = None
    if bool(args.source) != (kind == "file"):
        raise ValueError("本地同步请给出 --source 文件或目录，在线来源请去掉 --source。")
    if args.missing_only and args.stage not in ("body", "metrics"):
        raise ValueError("只补缺时请明确 --stage body 或 --stage metrics。")
    if args.missing_only and kind not in ("file", "wcplus"):
        raise ValueError("本地清单或 WCPlus 支持按项补缺。")
    if args.selection and not args.missing_only:
        raise ValueError("--selection 只用于 --missing-only 按选单补缺。")
    args.keys = selection_keys(args.selection) if args.selection else None
    if args.range and kind != "wxstats":
        raise ValueError("--range 在 sync 中用于 wxstats 逐日核对。其他来源请在导出时筛选日期。")
    if args.from_article is not None and not safe_url(args.from_article):
        raise ValueError("文章地址无效。")
    if args.ghid and (kind!="dajiala" or not re.fullmatch(r"gh_[A-Za-z0-9_-]{3,96}",args.ghid)):
        raise ValueError("--ghid 仅用于第三方历史目录，请填写已核实的公众号原始 ID。")
    if kind == "dajiala":
        if not (args.from_article or args.account or args.ghid):
            raise ValueError("第三方来源需要 --from-article、--ghid 或 --account。")
        if not args.plan and (not args.confirm_paid or not args.max_pages):
            raise ValueError("付费目录需同时指定 --confirm-paid 与本次 --max-pages 页数上限，未调用接口。")
        if args.stage not in ("all", "catalog"):
            raise ValueError("第三方历史入口只读取目录。")
        args.stage = "catalog"
    elif args.confirm_paid or args.retry_uncertain:
        raise ValueError("只有第三方付费目录使用付费确认参数。")
    if kind in ("wechat", "wxstats") and not (args.from_article or args.biz):
        raise ValueError("请指定已获授权的 --biz 或 --from-article 来核对返回账号。")
    if kind == "wechat" and args.stage == "metrics":
        raise ValueError("发布列表不含指标。每日统计使用 --provider wxstats。")
    if kind == "wxstats":
        if not args.range or args.range.startswith(":") or args.range.endswith(":"):
            raise ValueError("按日核对需要指定起止日期 --range YYYY-MM-DD:YYYY-MM-DD。")
        a, b = date_windows([args.range])[0]
        if a < "2025-11-01" or b >= datetime.now(CST).date().isoformat():
            raise ValueError("每日统计可查 2025-11-01 至北京时间昨日。")
        args.days = (date.fromisoformat(b) - date.fromisoformat(a)).days + 1
        args.date_start, args.date_end, args.stage = a, b, "metrics"
    if kind == "wcplus" and not (args.biz or args.from_article or args.account or args.all_accounts):
        raise ValueError("请指定目标公众号或明确使用 --all-accounts。")
    rows, notes = [], {}
    if kind == "file":
        rows, notes = collect(args.source)
        if args.from_article:
            args.biz = article_account(args.from_article, rows)
        if args.account:
            matches = {r["biz"] for r in rows if r["account"] == args.account and r["biz"]}
            if len(matches) != 1:
                raise ValueError("本地没有唯一同名账号，请使用 --biz。")
            args.biz = matches.pop()
        rows = [r for r in rows if not args.biz or r["biz"] == args.biz]
        if args.accounts_file:
            targets = set(account_list(args.accounts_file))
            rows = [r for r in rows if r["biz"] in targets]
            notes["accounts_missing"] = len(targets - {r["biz"] for r in rows})
        if args.keys:
            rows = [r for r in rows if r["source_id"] in args.keys]
            notes["absent"] = len(args.keys)-len(rows)
        rows.sort(key=lambda r: r["source_id"])
        if not rows:
            raise ValueError("没有与范围匹配的本地文章。")
    elif not args.plan:
        if args.account and kind == "wcplus":
            args.biz = providers.wc_account(args.account, call)
        if args.from_article:
            ref = parse_article_url(safe_url(args.from_article))
            if ref or kind != "dajiala":
                args.biz = _read_biz(args.from_article, args.resolve_online)
    if args.biz is not None and not re.fullmatch(r"[A-Za-z0-9_+=/-]{1,128}", args.biz):
        raise ValueError("账号标识无效。")
    source = [str(p.resolve()) for p in args.source] if kind == "file" else (
        providers.wc_base() if kind == "wcplus" else kind)
    args.channel = args.label or CHANNELS.get(kind) or "文件-" + catalog.digest(source)[:8]
    args.feed = catalog.digest([kind, source, args.channel, args.biz, args.stage, args.range, args.missing_only,
                                safe_url(args.from_article) if kind == "dajiala" else "", args.account if kind == "dajiala" else ""])
    if args.ghid:
        args.feed = catalog.digest([args.feed,args.ghid])
    if args.keys:
        args.feed = catalog.digest([args.feed, sorted(args.keys)])
    if args.accounts_file:
        args.feed = catalog.digest([args.feed,sorted(targets)])
    args.source_hash = catalog.digest(source)
    return rows, notes


def _existing(con, key):
    record = con.execute("SELECT state, revision FROM sync_sources WHERE channel=?", (key,)).fetchone()
    return (json.loads(record["state"]), record["revision"]) if record else ({}, 0)


def _save(con, args, state, revision):
    if not revision:
        con.execute("INSERT OR IGNORE INTO sync_sources(channel, kind, label, state) VALUES(?,?,?,?)",
                    (args.feed, args.provider, args.channel, "{}"))
    changed = con.execute("UPDATE sync_sources SET state=?,revision=revision+1 WHERE channel=? AND revision=?",
                          (json.dumps(state, ensure_ascii=False), args.feed, revision))
    if changed.rowcount != 1:
        raise RuntimeError("同一范围的进度已由其他任务更新，未覆盖，请重新启动。")
    return revision + 1


def _repairs(con, args):
    # 同一服务的外部 id 只可回查最初匹配到的文章。上次失败但已有值的字段不重复请求。
    result, sources = {}, {}
    sql = """SELECT i.channel,i.external_id,c.article,c.meta,c.body_state,s.state FROM sync_items i
              JOIN sync_sources s ON s.channel=i.channel JOIN catalog c ON c.article=i.article
              WHERE s.kind='wcplus' AND s.label=? AND i.external_id<>''
              AND (? IS NULL OR c.biz=?) ORDER BY i.external_id"""
    for r in con.execute(sql, (args.channel, args.biz, args.biz)):
        if args.keys and r["article"] not in args.keys:
            continue
        if r["channel"] not in sources:
            sources[r["channel"]] = json.loads(r["state"]).get("source_hash")
        if sources[r["channel"]] != args.source_hash:
            continue
        existing = None
        if catalog.KEY.fullmatch(r["article"]):
            existing = con.execute("SELECT status,read_num,like_num,read_raw,like_raw FROM articles "
                                   "WHERE biz=? AND mid=? AND idx=?", r["article"].split(":")).fetchone()
        if args.stage == "body":
            if r["body_state"]=="ready" or existing and existing["status"]=="done":
                continue
        else:
            meta = json.loads(r["meta"])
            if all(metric(meta.get(n+"_num"))[1] is not None or existing and
                   metric(existing[n+"_raw"] or existing[n+"_num"])[1] is not None for n in ("read","like")):
                continue
        if r["external_id"] in result and result[r["external_id"]] != r["article"]:
            raise RuntimeError("同一来源编号对应多篇文章，已停止补缺。")
        result[r["external_id"]] = r["article"]
    return result


def _begin(con, args, rows, notes, call):
    old, rev = _existing(con, args.feed)
    kind = args.provider
    if old.get("pending") and not args.retry_uncertain:
        raise RuntimeError("上次收费请求的结果不确定，请先核对账单。确认可重试时加 --retry-uncertain。")
    version = catalog.digest([(fingerprint(r),r.get("_metric_state")) for r in rows]) if rows else None
    if old and not old.get("done") and not args.restart:
        if old.get("version") != version or old.get("at") != args.observed:
            raise RuntimeError("中断后清单或时间已变化，请用 --restart 重扫，已保存文章会去重。")
        old.pop("pending", None)
        return old, rev
    if old.get("done") and kind == "dajiala" and not args.restart:
        raise RuntimeError("该付费范围上次已读到末页。确需重新付费读取时才加 --restart。")
    now = int(time.time())
    state = dict(run=uuid.uuid4().hex, started=now, cursor=None, done=False, pages=0, units=0, added=0,
                 updated=0, records=0, observations=0, total=None, notes=notes, version=version, at=args.observed,
                 source_hash=args.source_hash, stop="starting", since=None, biz=args.biz, stage=args.stage,
                 previous_success=old.get("previous_success"), upper=None, seen=[])
    if kind == "wcplus":
        if args.missing_only:
            state["repair_map"] = _repairs(con, args)
            state["repairs"] = list(state["repair_map"])
        else:
            info = call("wcplus", "info", {})
            upper = providers._number(info.get("serverTime"), "服务时间")
            if old.get("done") and not args.restart:
                state["since"] = max(0, old["upper"]-1)
                if upper <= state["since"]:
                    raise RuntimeError("来源服务时间倒退，未推进进度。")
            state["upper"] = upper
    return state, rev


def _page(args, state, rows, call):
    if args.provider == "file":
        i = state["cursor"] or 0
        part = rows[i:i+args.page_size]
        return providers.Page(part, i + len(part), i + len(part) == len(rows), len(part), len(rows))
    return providers.PROVIDERS[args.provider](args, state, call)


def _commit(con, args, state, revision, page):
    now = int(time.time())
    keys = [catalog.public_key(r) for r in page.rows]
    sig = page.signature or catalog.digest(keys)
    if not page.done and (page.cursor == state["cursor"] or not page.units or
                          catalog.digest(page.cursor) in state["seen"]):
        raise RuntimeError("来源重复返回游标或空页，本页未提交。")
    if page.units and con.execute("SELECT 1 FROM sync_pages WHERE channel=? AND run=? AND signature=?",
                                  (args.feed, state["run"], sig)).fetchone():
        raise RuntimeError("来源返回完全重复的页面，已停止并保留上个断点。")
    if state["total"] is None:
        state["total"] = page.total
    dates = [r["published"] for r in page.rows if r.get("published")]
    added = updated = samples = 0
    for key, row in zip(keys, page.rows):
        if "repair_map" in state and state["repair_map"].get(row["_external_id"]) != key:
            raise RuntimeError("补缺记录的标识与已存文章不匹配，不写入。")
        if args.missing_only and args.provider == "file":
            if not con.execute("SELECT 1 FROM catalog WHERE article=?", (key,)).fetchone():
                if not catalog.KEY.fullmatch(key) or not con.execute(
                        "SELECT 1 FROM articles WHERE biz=? AND mid=? AND idx=?", key.split(":")).fetchone():
                    state["notes"]["not_local"] = state["notes"].get("not_local", 0) + 1
                    continue
        new, changes, points = catalog.merge(con, row, args.stage, args.missing_only, args.channel,
                                              now, args.observed)
        added += new
        updated += changes
        samples += points
        con.execute("INSERT INTO sync_items(channel,article,external_id,first_seen,last_seen,last_run)"
                    " VALUES(?,?,?,?,?,?) ON CONFLICT(channel,article) DO UPDATE SET last_seen=excluded.last_seen,"
                    "external_id=excluded.external_id,last_run=excluded.last_run",
                    (args.feed, key, row.get("_external_id", ""), now, now, state["run"]))
    if not page.done:
        state["seen"].append(catalog.digest(page.cursor))
    state["pages"] += 1
    state["units"] += page.units
    state["records"] += len(page.rows)
    state["added"] += added
    state["updated"] += updated
    state["observations"] += samples
    state["notes"] = dict(Counter(state["notes"]) + Counter(page.notes))
    state.update(cursor=page.cursor, done=page.done, stopped_at=now, pending=False,
                 stop="last_page" if page.done else "page_limit")
    if dates:
        state["first"] = min(dates + ([state["first"]] if state.get("first") else []))
        state["last"] = max(dates + ([state["last"]] if state.get("last") else []))
    if page.done:
        state["previous_success"] = now
        state["seen"] = []
        state.pop("repairs", None)
        state.pop("repair_map", None)
    con.execute("INSERT INTO sync_pages VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (args.feed, state["run"], state["pages"], now, len(page.rows), added, updated,
                 page.total, min(dates,default=None), max(dates,default=None), page.done, sig))
    return _save(con, args, state, revision)


def _public(state):
    return {k: v for k, v in state.items() if k in (
        "run","biz","resolved","stage","started","stopped_at","previous_success","done","stop","pages",
        "units","records","added","updated","observations","notes","total","first","last","since","upper","pending")}


def _validate_output(args):
    sources = [p for p in [*args.source,args.selection,args.accounts_file] if p]
    if args.report:
        from .tasks import _checked_path
        _checked_path(args.report, sources, False)
    if args.selection_out and (args.selection_out.suffix.lower() != ".json" or args.selection_out.exists()
                               or args.selection_out.is_symlink() or any(
                                   p.resolve() in args.selection_out.resolve().parents for p in sources)):
        raise RuntimeError("保存选单请在来源以外使用新的 .json 文件名。")


def _deliver(args, ids, result):
    if args.selection_out and ids:
        staged(args.selection_out, lambda p: p.write_text(
            json.dumps(dict(format="wxarch.selection.v1", ids=ids), ensure_ascii=False), encoding="utf-8"))
    if args.report:
        from .tasks import TaskReport
        selected = set(ids)
        library, _ = collect([])
        matched = [r for r in library if r["source_id"] in selected]
        matched.sort(key=lambda r: r["published"], reverse=True)
        info = dict(loaded=len(library), matched=len(matched), notes=result["notes"], sync=result)
        TaskReport(args.report, matched, "audit", info, sources=args.source).save()


def _batch(args, call, progress, cancelled):
    targets = account_list(args.accounts_file)
    members, ids, notes = [], set(), Counter()
    for biz in targets:
        single = copy(args)
        single.biz, single.accounts_file, single.report, single.selection_out = biz,None,None,None
        data = synchronize(single,call,progress=progress,cancelled=cancelled)
        members.append(data)
        notes.update(data["notes"])
        if not args.plan:
            with closing(readonly()) as con:
                ids.update(row[0] for row in con.execute(
                    "SELECT article FROM sync_items WHERE channel=? AND last_run=?", (single.feed,data["run"])))
        if cancelled and cancelled():
            break
    result = dict(provider="wcplus", channel=args.label or CHANNELS["wcplus"], stage=args.stage,
                  accounts=len(targets), members=members, notes=dict(notes), distinct=len(ids),
                  done=len(members)==len(targets) and all(m.get("done") for m in members))
    if args.plan:
        return dict(result,plan=True,records=None,max_pages=args.max_pages)
    for key in ("pages","added","updated","observations","records","units"):
        result[key] = sum(m[key] for m in members)
    result["stop"] = "last_page" if result["done"] else "paused" if cancelled and cancelled() else "page_limit"
    _deliver(args,sorted(ids),result)
    return result


def synchronize(args, call=None, *, progress=None, cancelled=None):
    call = call or providers.request
    if args.accounts_file and args.provider not in ("file","wcplus"):
        raise ValueError("保存的账号清单只用于本机资料或 WCPlus 只读来源。")
    if not args.plan:
        _validate_output(args)
    if args.accounts_file and args.provider=="wcplus":
        return _batch(args,call,progress,cancelled)
    rows, notes = _prepare(args, call)
    if args.plan:
        return dict(provider=args.provider, plan=True, channel=args.channel, biz=args.biz,
                    records=len(rows) if args.provider == "file" else None, notes=notes,
                    max_pages=args.max_pages, stage=args.stage)
    if args.provider == "dajiala" and call is providers.request:
        providers._token("DAJIALA_KEY")
    with closing(db.connect()) as con:
        con.executescript(catalog.SCHEMA)
        state, rev = _begin(con, args, rows, notes, call)
        for _ in range(args.max_pages or 100000):
            if args.provider == "dajiala":
                state.update(pending=True, stop="uncertain")
                with con:
                    rev = _save(con, args, state, rev)
            # 同一页的写入要么全部生效，要么全部回滚，包括观测点和新游标。
            candidate = dict(state, seen=list(state["seen"]), notes=dict(state["notes"]))
            try:
                page = _page(args, candidate, rows, call)
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    rev = _commit(con, args, candidate, rev, page)
            except (RuntimeError, ValueError, sqlite3.Error, KeyboardInterrupt, OSError) as error:
                if state.get("pending"):
                    from .local_service import event
                    event("sync","uncertain")
                state.update(stop="uncertain" if state.get("pending") else "interrupted" if
                             isinstance(error, KeyboardInterrupt) else "error", stopped_at=int(time.time()))
                with con:
                    if _existing(con, args.feed)[1] == rev:
                        _save(con, args, state, rev)
                raise
            state = candidate
            if progress:
                progress(_public(state))
            if state["done"]:
                break
            if cancelled and cancelled():
                state["stop"] = "paused"
                with con:
                    rev = _save(con, args, state, rev)
                break
        ids = [r[0] for r in con.execute(
            "SELECT article FROM sync_items WHERE channel=? AND last_run=? ORDER BY article",
            (args.feed, state["run"]))]
    result = dict(_public(state), provider=args.provider, channel=args.channel, distinct=len(ids))
    _deliver(args,ids,result)
    return result


def run(args):
    result = synchronize(args)
    if not args.plan:
        from .local_service import event
        skipped = sum(result["notes"].get(k,0) for k in (
            "invalid_rows","partial_pages","unrecognized_html","too_large","unsafe_path","body_conflicts"))
        if skipped:
            event("sync","incomplete",amount=skipped)
        if not result["done"]:
            event("sync","pause")
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif args.plan:
        print(f"只读预览　{args.channel}　目标 {args.biz or args.account or args.ghid or '指定范围'}　"
              f"{len(args.source)} 个本地来源　{result['records'] if args.provider == 'file' else '未联网'}")
    else:
        print(f"{args.channel}　累计 {result['pages']} 页，记录 {result['records']} 条，"
              f"去重命中 {result['distinct']} 篇，新增 {result['added']} 篇，变化 {result['updated']} 篇，"
              f"观测 {result['observations']} 条。")
        print("已到来源末页。" if result["done"] else "本次达到页数上限，再次执行同一命令可续读。")
        if result["notes"]:
            print("核对项", json.dumps(result["notes"], ensure_ascii=False))
        if args.report:
            print("核对报告", args.report)
    return 0 if args.plan or result["done"] else 2


def status(args):
    results = []
    with closing(readonly()) as con:
        if "sync_sources" in tables(con):
            for row in con.execute("SELECT * FROM sync_sources ORDER BY label,channel"):
                state = _public(json.loads(row["state"]))
                info = dict(state, channel=row["label"], provider=row["kind"])
                if args.pages:
                    info["details"] = [dict(p) for p in con.execute(
                        "SELECT page,at,count,added,updated,reported_total,first_date,last_date,finished "
                        "FROM sync_pages WHERE channel=? AND run=? ORDER BY page", (row["channel"], state["run"]))]
                results.append(info)
    if args.json:
        print(json.dumps(results, ensure_ascii=False))
    else:
        for r in results:
            print(f"{r['channel']}　{r.get('biz') or r.get('resolved') or '全部'}　{r['pages']} 页　"
                  f"{r['records']} 条　{r['stop']}　{r.get('first','—')} 至 {r.get('last','—')}")
            for page in r.get("details", []):
                print(f"  第 {page['page']} 页　{page['count']} 条　新增 {page['added']} 条")
        if not results:
            print("尚无同步记录。")
    return 0


def register(sub):
    p = sub.add_parser("sync", help="从本机文件或已授权接口分批同步，自动续读与去重", allow_abbrev=False)
    p.add_argument("--provider", choices=["file", *providers.PROVIDERS], default="file")
    p.add_argument("--source", type=Path, action="append", default=[])
    scope = p.add_mutually_exclusive_group()
    scope.add_argument("--from-article", help="用该号的一篇文章定位目标")
    scope.add_argument("--biz")
    scope.add_argument("--account", help="清单或 WCPlus 中唯一的精确账号名，或付费目录的目标名称")
    scope.add_argument("--all-accounts", action="store_true")
    scope.add_argument("--ghid", help="第三方目录已核实的公众号原始 ID，不按昵称推测")
    scope.add_argument("--accounts-file", type=Path, help="本地或 WCPlus，TXT 每行一个 biz 或长链接，自动去重")
    p.add_argument("--stage", choices=("all", "catalog", "body", "metrics"), default="all")
    p.add_argument("--missing-only", action="store_true", help="只补已有条目的缺项")
    p.add_argument("--resolve-online", action="store_true", help="允许对无法在本机匹配的微信短链接请求一次公开文章页")
    p.add_argument("--label", help="为同一来源的多次观测指定稳定名称")
    p.add_argument("--at", help="本地指标实际记录时间，默认采用文件中的观测时间或本轮入库时间")
    p.add_argument("--range", help="微信官方每日统计的起止日期，含两端")
    p.add_argument("--page-size", type=int, default=20)
    p.add_argument("--max-pages", type=int, help="本次最多读取页数，WCPlus 账号清单逐号计数，中断可继续")
    p.add_argument("--restart", action="store_true", help="忽略当前断点，从头核对，不删除旧资料")
    p.add_argument("--confirm-paid", action="store_true", help="明确接受第三方按次计费")
    p.add_argument("--retry-uncertain", action="store_true", help="账单已核对，允许重试结果不确定的付费请求")
    p.add_argument("--report", type=Path)
    p.add_argument("--selection", type=Path, help="按报告选单只补已有文章的正文或指标")
    p.add_argument("--selection-out", type=Path, help="保存本轮去重选单供本地检索或导出")
    p.add_argument("--plan", action="store_true", help="只读本地来源，不联网、不写库")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=run)
    p = sub.add_parser("sync-status", help="核对各来源、停止原因与逐页记录", allow_abbrev=False)
    p.add_argument("--pages", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=status)
