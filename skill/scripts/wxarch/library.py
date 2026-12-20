"""本地资料读取。默认用只读 SQLite 连接，也可直接阅读清单或已归档的 Markdown。"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
import zipfile
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from . import config
from .urls import clean_url, parse_article_url

CST = timezone(timedelta(hours=8))
MAX_MD = 8 * 1024 * 1024
MAX_TABLE = 96 * 1024 * 1024
MAX_ZIP = 512 * 1024 * 1024
METRICS = ("read_num", "like_num", "old_like_num", "comment_num", "share_num",
           "collect_num", "reward_num", "follower_num")
LABELS = dict(account="公众号", title="标题", author="作者", published="发布时间",
              position="位置", url="原文链接", read_num="阅读量", read_kind="阅读口径",
              like_num="点赞", old_like_num="在看", comment_num="评论", share_num="分享",
              collect_num="收藏", reward_num="赞赏", follower_num="粉丝数",
              is_original="原创标记", ip_location="发布地区", digest="摘要",
              status="归档状态", body_state="正文状态", chars="正文字符数",
              source_id="文章标识", biz="biz", mid="mid", idx="idx",
              metric_source="指标来源", measured="指标记录时间",file_time="文件名时间（未核实发布日期）",
              file_name="源文件名", images="正文图片标签数", media="音视频等标签数", word_copy="同名Word文件")
ALIASES = {
    "file_time":["ZIP文件名时间（未核实发布日期）","文件名时间"],
    "account": ["公众号名称", "公众号名", "账号", "accountName", "nickname", "mpName"],
    "url": ["文章链接", "链接", "文章URL", "文章地址", "link", "article_url", "content_url", "contentUrl", "articleUrl"],
    "title": ["文章标题", "name"], "author": ["笔名", "署名"],
    "published": ["发文时间", "发布日期", "publish_ts", "pDate", "publish_time", "post_time_str", "post_time"],
    "mid": ["appmsgid", "appmsg_id", "msgid"], "idx": ["position", "推送位置"], "biz": ["__biz"],
    "read_num": ["阅读", "阅读数", "readNum", "read", "reads", "阅读次数"], "like_num": ["点赞数", "点赞量", "赞", "likeNum", "zan"],
    "old_like_num": ["在看数", "在看量", "oldLikeNum"], "comment_num": ["评论数", "评论量", "commentNum"],
    "share_num": ["分享数", "转发数", "转发", "分享量", "shareNum"], "collect_num": ["收藏数", "collectNum"],
    "reward_num": ["赞赏数", "rewardNum"], "follower_num": ["followerNum"],
    "is_original": ["原创", "original"], "ip_location": ["ipLocation", "postLocation", "IP属地"],
    "digest": ["description", "简介"], "body": ["Markdown正文", "正文", "markdown", "content"],
    "measured": ["采集时间", "指标时间", "metric_time", "metrics_at", "measuredAt"], "reading_status": ["readingDataStatus", "readingStatus", "阅读状态"],
}
KINDS = {"exact":"精确", "lower":"下界", "approx":"约数", "missing":"未采集", "unknown":"待核"}
STATES = {"ready":"可读", "empty":"空正文", "missing":"无正文", "other":"仅其他格式",
          "too_large":"正文过大", "unavailable":"读取异常", "mismatch":"标识冲突",
          "stale":"旧版正文待核", "ambiguous":"存在多份候选",
          "images":"仅图片待核","media":"音视频待核","share":"分享页待核"}


def string(value):
    return "" if value is None else str(value).strip()


def clean_text(value):
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", string(value))


def parse_date(value):
    """统一北京时间。文件名时间与下载时间不作为发布时间。"""
    raw = string(value)
    if raw in ("", "0", "None", "-"):
        return ""
    try:
        if re.fullmatch(r"\d{9,10}(\.\d+)?|\d{13}", raw):
            stamp = float(raw) / (1000 if len(raw) == 13 and raw.isdigit() else 1)
            dt = datetime.fromtimestamp(stamp, CST)
        else:
            raw = raw.replace("年","-").replace("月","-").replace("日","").replace("/","-")
            raw = re.sub(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?=\s|T|$)",
                         lambda m:f"{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}",raw)
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo:
                dt = dt.astimezone(CST)
            if len(raw) == 10:
                return dt.strftime("%Y-%m-%d")
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OSError, OverflowError):
        return ""


def metric(value):
    """只将确定的数或下界用于严格阈值；约数保留原文。"""
    s = string(value).replace("，", ",").replace("＋", "+").strip()
    if s.lower() in {"", "-", "--", "—", "未采集", "无", "缺失", "null", "none", "nan", "pending", "failed", "失败", "-1"}:
        return "missing", None
    if re.fullmatch(r"\d{1,3}(,\d{3})+(\+)?", s):
        s = s.replace(",", "")
    m = re.fullmatch(r"(\d{1,16}(?:\.\d{1,6})?)\s*([万亿wWkK]?)\s*(\+?)", s)
    if not m:
        return "unknown", None
    factor = {"万":10000, "w":10000, "k":1000, "亿":100000000}.get(m[2].lower(),1)
    n = Decimal(m[1]) * factor
    if n != int(n):
        return "unknown", None
    return ("lower" if m[3] else "approx" if m[2] else "exact"), int(n)


def safe_url(url):
    """仅交付可公开分享的微信文章地址。登录参数和追踪参数均丢弃。"""
    try:
        u = urlsplit(clean_url(string(url)))
        if u.netloc.lower() != "mp.weixin.qq.com" or u.scheme not in ("https", "http"):
            return ""
        if re.fullmatch(r"/s/[\w-]{1,256}/?", u.path, re.ASCII):
            return "https://mp.weixin.qq.com" + u.path.rstrip("/")
        if u.path.rstrip("/") != "/s":
            return ""
        q = parse_qs(u.query, max_num_fields=120)
        keep = {k:q[k][0].replace(" ", "+") for k in ("__biz", "mid", "idx", "sn", "chksm") if k in q}
        if (not re.fullmatch(r"[A-Za-z0-9_+=/-]{1,128}",keep.get("__biz",""))
                or not re.fullmatch(r"[0-9]{1,24}",keep.get("mid",""))
                or not re.fullmatch(r"[0-9]{1,3}",keep.get("idx","1"))
                or any(len(set(q[k]))>1 for k in ("__biz","mid","idx") if k in q)):
            return ""
        return "https://mp.weixin.qq.com/s?" + urlencode(keep, safe="=")
    except (ValueError, TypeError):
        return ""


def article_account(url, rows):
    """长链按账号标识匹配，短链只接受本地已知且唯一的归属。"""
    clean = safe_url(url)
    if not clean:
        raise RuntimeError("请提供 mp.weixin.qq.com 的文章链接。")
    ref = parse_article_url(clean)
    if ref:
        if not any(r.get("biz") == ref.biz for r in rows):
            raise RuntimeError("该公众号不在当前清单中。请提供该号的文章清单或归档。")
        return ref.biz
    matches = {r["biz"] for r in rows if r.get("biz") and safe_url(r.get("url")) == clean}
    if len(matches) != 1:
        raise RuntimeError("本地无法唯一确定短链接所属公众号，请使用带账号标识的文章长链接或指定 --biz。")
    return matches.pop()


def identity(row):
    b, m, i = (string(row.get(key)) for key in ("biz","mid","idx"))
    if b and m and i:
        return f"{b}:{m}:{i}"
    return row.get("url") or row.get("source_id") or ""


def from_table(raw):
    # 支持手动保存的 V10 单篇或分页正文 JSON。文章和正文状态独立处理。
    nested = isinstance(raw.get("article"), dict)
    if nested:
        raw = dict(raw["article"], content=raw.get("content"))
    lower = {string(k).lower():v for k, v in raw.items() if k is not None}
    def field(key):
        for k in [key, LABELS.get(key, key), *ALIASES.get(key, [])]:
            v = lower.get(k.lower())
            if isinstance(v, (dict,list)):
                continue
            if v is not None and string(v):
                return clean_text(v)
        return ""
    row = {k:field(k) for k in (*LABELS, "body")}
    if row["idx"] in {"未知","头条","次条","首条","其他"}:
        row["idx"]="1" if row["idx"] in {"头条","首条"} else ""
    row["url"] = safe_url(row["url"])
    if isinstance(raw.get("content"), dict):
        content = raw["content"]
        state = content.get("status")
        if state == "ready":
            text = content.get("body", content.get("markdown"))
            if content.get("format", "markdown") != "markdown":
                row["body"], row["body_state"] = "", "other"
            elif isinstance(text, str):
                row["body"] = clean_text(text)
                if not row["body"]:
                    row["body_state"] = "empty"
            elif nested:
                row["body"], row["body_state"] = "", "unavailable"
        elif isinstance(state, str) and state in ("empty", "missing", "too_large", "stale", "ambiguous", "unavailable"):
            # 过期缓存、候选不唯一等情况均不混入可读正文或全文导出。
            row["body"], row["body_state"] = "", state
        elif nested:
            row["body"], row["body_state"] = "", "unavailable"
    row["published"] = parse_date(row["published"])
    row["status"] = row["status"] or "listed"
    if row["url"]:
        q = parse_qs(urlsplit(row["url"]).query)
        if "__biz" in q:
            for key, value in [("biz",q["__biz"][0]),("mid",q["mid"][0]),("idx",q.get("idx",["1"])[0])]:
                if row[key] and row[key] != value:
                    raise ValueError("文章标识与链接不一致")
                row[key] = value
    if not identity(row) and row["biz"] and field("id") and (
            nested or "pdate" in lower or "readingdatastatus" in lower):
        # 供应方 id 不能作为微信 mid。仅在同一来源范围内确定本地选单身份。
        token = (row["biz"] + "\0" + field("id")).encode("utf-8")
        row["source_id"] = "wcplus:" + hashlib.sha256(token).hexdigest()
    if not identity(row):
        raise ValueError("缺少文章链接或完整标识")
    row["source_id"] = identity(row)
    if field("reading_status").lower() in {"pending","failed","失败","待采集","未采集"}:
        row["_metric_state"] = "failed" if field("reading_status").lower() in ("failed","失败") else "pending"
        for k in METRICS:
            row[k] = ""
    if any(row.get(k) for k in METRICS):
        row["metric_source"] = row["metric_source"] or "清单"
    prior = {v:k for k,v in STATES.items()}.get(row["body_state"],row["body_state"])
    row["body_state"] = "ready" if row.get("body") else prior if prior in STATES and prior!="ready" else "missing"
    return row


def _guard_zip(z):
    files = z.infolist()
    if len(files) > 60000 or sum(x.file_size for x in files) > MAX_ZIP:
        raise RuntimeError("压缩包过大，请拆分为小于 512 MiB 的资料包。")


def _xlsx_join(wb):
    """按稳定 ID 拼接独立正文表，缺段、重号或冲突时不拼；始终不按标题关联。"""
    def fields(raw):
        return {re.sub(r"\s+","",string(k)).lower():v for k,v in raw.items() if k is not None}
    def pick(vals,names,default=""):
        return next((vals[x] for x in names if vals.get(x) is not None),default)
    def docid(vals):
        return string(pick(vals,("文章标识","文章id","articleid","article_id","source_id","id")))
    def tab(sheet):
        it=sheet.iter_rows(values_only=True)
        heads=list(next(it,[]))
        for vals in it:
            if any(x is not None for x in vals):
                yield dict(zip(heads,vals))
    parts, totals, bad = {},{},set()
    for sheet in wb.worksheets[1:]:
        if "正文" not in sheet.title and sheet.title.lower() not in ("content","contents","markdown"):
            continue
        for entry in tab(sheet):
            vals=fields(entry)
            key=docid(vals)
            if not key:
                continue
            content=pick(vals,("markdown正文","正文","正文内容","markdown","content","正文分段"))
            try:
                part=int(string(pick(vals,("分段序号","分段编号","段序号","分段顺序","序号","part","partindex"),1)))
                total=int(string(pick(vals,("分段总数","总段数","总分段数","parts","partcount"),0)))
            except (ValueError,OverflowError):
                bad.add(key)
                continue
            bucket=parts.setdefault(key,{})
            if not isinstance(content,str) or not content or part<=0 or part in bucket or (key in totals and total!=totals[key]):
                bad.add(key)
                continue
            bucket[part]=content
            totals[key]=total
    main=list(tab(wb.worksheets[0]))
    times=Counter(docid(fields(r)) for r in main)
    for entry in main:
        key=docid(fields(entry))
        if key and (key in parts or key in bad):
            pieces=parts.get(key,{})
            if (key not in bad and times[key]==1 and len(pieces)==max(pieces,default=0)
                    and totals.get(key,0) in (0,len(pieces))):
                entry["body"]="".join(pieces[i] for i in sorted(pieces))
            else:
                entry["_parts_invalid"]=True
        yield entry


def read_table(path, notes=None):
    """读取表格与可识别的分段正文，不求值公式，不执行宏。"""
    path = Path(path)
    if not path.is_file() or path.stat().st_size > MAX_TABLE:
        raise RuntimeError(f"清单不存在或超过 96 MiB：{path.name}")
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        try:
            import openpyxl
        except ImportError:
            raise RuntimeError("Excel 功能需先安装 openpyxl，详见 requirements-excel.txt") from None
        with zipfile.ZipFile(path) as z:
            _guard_zip(z)
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            if not wb.worksheets:
                raise RuntimeError("工作簿中没有工作表")
            yield from _xlsx_join(wb)
        finally:
            wb.close()
        return
    if suffix not in (".txt",".csv",".tsv",".json",".jsonl",".ndjson"):
        raise RuntimeError("支持 TXT、CSV、TSV、XLSX、JSON、JSONL、Markdown、微信 HTML 或 ZIP")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        text = path.read_text(encoding="gb18030")
    if suffix == ".txt":
        for line in text.splitlines():
            if line.strip():
                yield {"url":line.strip()}
    elif suffix in (".csv", ".tsv"):
        old = csv.field_size_limit(MAX_MD)
        try:
            yield from csv.DictReader(io.StringIO(text),delimiter="\t" if suffix == ".tsv" else ",")
        finally:
            csv.field_size_limit(old)
    elif suffix in (".jsonl",".ndjson"):
        for line in text.splitlines():
            if line.strip():
                yield json.loads(line)
    else:
        data = json.loads(text)
        if isinstance(data, dict) and isinstance(data.get("articles"),dict):
            for url,meta in data["articles"].items():
                yield dict(meta if isinstance(meta,dict) else {}, url=url)
            return
        if isinstance(data, dict):
            if notes is not None and "items" in data and (
                    data.get("hasMore") is True or data.get("offset") not in (None, 0, "0")
                    or data.get("page") not in (None, 0, 1, "0", "1")):
                notes["partial_pages"] += 1
            data = data.get("items", data.get("articles", data.get("data", [data])))
        if not isinstance(data,list):
            raise RuntimeError("未识别的 JSON 清单结构")
        for item in data:
            yield {"url":item} if isinstance(item,str) else item


def md_fields(text):
    """识别 wxarch 文首，只在元数据区读来源，避免引用串号。"""
    text = text.lstrip("\ufeff").replace("\r\n","\n").strip()
    fields = {}
    match = re.search(r"(?m)^---[ \t]*$",text[:8192])
    if match and text.startswith("# "):
        header = text[:match.start()]
        names = {"公众号":"account", "标题":"title", "发布时间":"published", "作者":"author", "原文链接":"url"}
        for key, val in re.findall(r"(?m)^[-*]\s*(公众号|作者|发布时间|原文链接|标题)[:：]\s*([^\n]+)$", header):
            fields[names[key]] = val.strip()
        if fields:
            fields["title"] = text.split("\n",1)[0][2:].strip()
            text = text[match.end():].strip()
    fields["body"] = text
    return fields


def _archive_source(path, counts):
    """扫描受支持的离线归档；wxarch 富归档只读一次 index.md。"""
    types={".md",".html",".htm"}
    def useful(name, all_names):
        file=Path(name)
        return bool(file.suffix.lower() in types and
                    not (file.name.lower() in ("raw.html","index.html") and
                         file.with_name("index.md").as_posix().lower() in all_names))
    def one(blob,name,word):
        if Path(name).suffix.lower() in (".htm",".html"):
            from .local_html import saved_page
            try:
                yield saved_page(blob,name,word)
            except ValueError:
                counts["unrecognized_html"]+=1
            return
        try:
            fields = md_fields(blob.decode("utf-8-sig"))
            if not fields.get("url"):
                raise ValueError
            row = from_table(fields)
        except (UnicodeError, ValueError):
            counts["unrecognized_md"] += 1
            return
        row["status"] = "done"
        row["body_state"] = "ready" if row["body"] else "empty"
        yield row
    if path.suffix.lower() == ".zip" and path.is_file():
        with zipfile.ZipFile(path) as z:
            _guard_zip(z)
            names={Path(s).as_posix().lower() for s in z.namelist()}
            for item in z.infolist():
                if useful(item.filename,names) and not item.is_dir():
                    if item.file_size > MAX_MD:
                        counts["too_large"] += 1
                    else:
                        yield from one(z.read(item),item.filename,Path(item.filename).with_suffix(".docx").as_posix().lower() in names)
    else:
        base = path.resolve()
        entries = sorted(f for f in path.rglob("*") if f.suffix.lower() in types|{".docx"} and f.is_file()) if path.is_dir() else [path]
        names={f.as_posix().lower() for f in entries}
        for file in entries:
            if not useful(file,names):
                continue
            if file.is_symlink() or (path.is_dir() and base not in file.resolve().parents):
                counts["unsafe_path"] += 1
            elif file.stat().st_size > MAX_MD:
                counts["too_large"] += 1
            else:
                has_word=file.with_suffix(".docx").as_posix().lower() in names if path.is_dir() else file.with_suffix(".docx").is_file()
                yield from one(file.read_bytes(),file.name,has_word)


def _read_archived(row, rel):
    if not rel:
        return
    try:
        root = config.ROOT.resolve()
        where = (root / rel).resolve()
        if root not in where.parents:
            row["body_state"] = "unavailable"
            return
        if where.is_dir():
            where = (where/"index.md").resolve()
        if root not in where.parents:
            row["body_state"] = "unavailable"
            return
        if not where.is_file():
            return
        if where.suffix.lower() != ".md":
            row["body_state"] = "other"
            return
        if where.stat().st_size > MAX_MD:
            row["body_state"] = "too_large"
            return
        meta = md_fields(where.read_text(encoding="utf-8-sig"))
        if meta.get("url"):
            origin = safe_url(meta["url"])
            if origin and ("/s?" in origin and identity(from_table({"url":origin})) != row["source_id"]):
                row["body_state"] = "mismatch"
                return
            if not row.get("url"):
                row["url"] = origin
        if not row.get("published"):
            row["published"] = parse_date(meta.get("published"))
        for key in ("account","author","title"):
            if not row.get(key) and meta.get(key):
                row[key] = meta[key]
        row["body"] = meta["body"]
        row["body_state"] = "ready" if row["body"] else "empty"
    except (OSError, UnicodeError, ValueError, RuntimeError):
        row["body_state"] = "unavailable"


def _cache_row(item, row=None):
    """归档文件优先。路径有冲突时保留冲突状态，不用缓存掩盖。"""
    meta = json.loads(item["meta"])
    if row is None:
        row = from_table(meta)
        row["status"] = "cached" if item["content"] else "listed"
    else:
        for key, value in meta.items():
            if key in LABELS and value and not row.get(key):
                row[key] = value
    if row["body_state"] in ("missing", "other") and (item["content"] or row["body_state"] == "missing"):
        row["body"] = item["content"]
        row["body_state"] = item["body_state"]
    row["_last_body"] = item["last_body"]
    row["_last_metrics"] = item["last_metrics"]
    return row


def database_rows():
    path = config.ROOT / "data" / "wxarch.db"
    if not path.is_file():
        raise RuntimeError("本目录没有 data/wxarch.db，请切换到项目目录或使用 --source 指定本地资料。")
    # 不调用 db.connect()，只读查询无需建表或执行旧库迁移。
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=15)) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        cols = {r["name"] for r in con.execute("PRAGMA table_info(articles)")}
        fields = ("biz","mid","idx","title","digest","url","status","dir","publish_ts","author",
                  "ip_location","is_original","metrics_at","read_raw","like_raw","metric_source",*METRICS)
        if not {"biz","mid","idx"} <= cols:
            raise RuntimeError("该数据库没有可识别的文章表")
        select = ",".join("a."+k for k in fields if k in cols)
        cached = {}
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog'").fetchone():
            cached = {r["article"]: r for r in con.execute("SELECT * FROM catalog")}
        rows = con.execute("SELECT "+select+", b.name AS account FROM articles a LEFT JOIN accounts b ON b.biz=a.biz").fetchall()
    for item in rows:
        raw = dict(item)
        cache = cached.pop(identity(raw), None)
        for name in ("read","like"):
            if raw.get(name+"_raw"):
                raw[name+"_num"] = raw[name+"_raw"]
        # 旧库的 URL 偶有与主键冲突，保留文章标识并显式报错，不能错配正文。
        try:
            row = from_table(raw)
        except ValueError:
            raw["url"] = ""
            row = from_table(raw)
            row["body_state"] = "mismatch"
            yield row
            continue
        if row.get("metric_source"):
            row["metric_source"] = raw.get("metric_source") or "本地库"
            row["measured"] = parse_date(raw.get("metrics_at"))
        _read_archived(row,raw.get("dir"))
        yield _cache_row(cache, row) if cache else row
    for item in cached.values():
        yield _cache_row(item)


def _sources(files, notes):
    if not files:
        yield from database_rows()
        return
    for source in files:
        path = Path(source)
        if not path.exists():
            raise RuntimeError(f"找不到数据源 {path}")
        if path.is_dir() or path.suffix.lower() in {".md",".zip",".html",".htm"}:
            yield from _archive_source(path, notes)
        else:
            for raw in read_table(path, notes):
                if not isinstance(raw,dict):
                    notes["invalid_rows"] += 1
                    continue
                try:
                    row = from_single(raw)
                    if raw.get("_parts_invalid"):
                        notes["invalid_segments"] += 1
                        row["body"] = ""
                        row["body_state"] = "unavailable"
                    yield row
                except ValueError:
                    notes["invalid_rows"] += 1


def from_single(raw):
    row = from_table(raw)
    if row.get("body") and not raw.get("status"):
        row["status"] = "done"
    return row


def collect(files, metrics=None):
    notes = Counter()
    by_id = {}
    for row in _sources(files,notes):
        key = row["source_id"]
        if key not in by_id:
            by_id[key] = row
            continue
        notes["duplicates"] += 1
        dst = by_id[key]
        if dst.get("body") and row.get("body") and dst["body"] != row["body"]:
            notes["body_conflicts"] += 1
        if row.get("body") and not dst.get("body"):
            for k in ("body","body_state","status"):
                dst[k] = row[k]
        for k,v in row.items():
            if not dst.get(k) and v:
                dst[k] = v
    if not by_id and notes:
        raise RuntimeError("未识别出有效文章，请核对表头、微信链接、HTML 页面来源或 Markdown 原文链接头。")
    if metrics:
        by_url = {}
        for key,row in by_id.items():
            if row["url"]:
                by_url[row["url"]] = key if row["url"] not in by_url else None
        overlay = {}
        for raw in read_table(metrics):
            try:
                if not isinstance(raw,dict):
                    raise ValueError
                m = from_table(raw)
            except ValueError:
                notes["metric_invalid"] += 1
                continue
            k = m["source_id"] if m["source_id"] in by_id else by_url.get(m["url"])
            if not k:
                notes["metric_unmatched"] += 1
                continue
            vals = {f:m[f] for f in METRICS if metric(m.get(f))[0] not in {"missing","unknown"}}
            if not vals:
                notes["metric_empty"] += 1
                continue
            if k in overlay:
                overlay[k] = None
                notes["metric_duplicates"] += 1
                continue
            overlay[k] = (vals,m["measured"])
        for k, patch in overlay.items():
            if patch:
                vals, when = patch
                target = by_id[k]
                mixed = any(target.get(f) and f not in vals for f in METRICS)
                target.update(vals)
                target["metric_source"] = "混合（部分外部）" if mixed else "外部指标表"
                target["measured"] = "" if mixed else when
                notes["metric_matched"] += 1
    for r in by_id.values():
        r["read_kind"], r["_value"] = metric(r.get("read_num"))
        r["chars"] = len(r["body"]) if r["body_state"] in ("ready","empty") else None
        r["position"] = ("头条" if int(r["idx"])==1 else "次条") if re.fullmatch(r"[1-9][0-9]{0,2}",r["idx"]) else "未知"
    return list(by_id.values()),dict(notes)


def reconcile(local, expected):
    """按文章标识做左连接，参考清单仅决定范围和缺项的基本信息。"""
    by_id = {r["source_id"]: r for r in local}
    result = []
    for entry in expected:
        key = entry["source_id"]
        if key in by_id:
            row = dict(by_id.pop(key))
            for field in ("title", "account", "author", "published"):
                if not row.get(field):
                    row[field] = entry.get(field, "")
        else:
            # 对照清单可能含有整篇正文和指标，不能借此掩盖本地缺失。
            row = {k: "" for k in LABELS}
            for field in ("biz", "mid", "idx", "source_id", "url", "title", "account",
                          "author", "published", "position"):
                row[field] = entry.get(field, "")
            row.update(status="not_matched", _unmatched=True, body_state="missing", body="", chars=None,
                       read_kind="missing", _value=None)
        result.append(row)
    return result, len(by_id)


def date_windows(ranges):
    spans = []
    for window in ranges or []:
        a,sep,b = window.partition(":")
        if not sep or not (a or b):
            raise RuntimeError("日期范围写作 YYYY-MM-DD:YYYY-MM-DD，允许一端留空")
        for d in (a,b):
            if d:
                try:
                    if datetime.strptime(d, "%Y-%m-%d").strftime("%Y-%m-%d") != d:
                        raise ValueError
                except ValueError:
                    raise RuntimeError(f"日期无效 {d}，请用 YYYY-MM-DD") from None
        if a and b and a > b:
            raise RuntimeError("开始日期不能晚于结束日期")
        spans.append((a or "0000-01-01", b or "9999-12-31"))
    return spans


def select(rows, args):
    spans = date_windows(args.ranges)
    terms = (args.query or "").casefold().split()
    selected = []
    excluded = Counter()
    contains = lambda a,b: a.casefold() in b.casefold()
    for r in rows:
        if args.biz and r["biz"] not in args.biz:
            continue
        if args.account and not any(contains(term,r["account"]) for term in args.account):
            continue
        if args.author and not contains(args.author,r["author"]):
            continue
        if args.status and r["status"] not in args.status:
            continue
        if args.position and r["position"] != ("头条" if args.position == "first" else "次条"):
            continue
        if spans:
            if not r["published"]:
                excluded["date_unknown"] += 1
                continue
            if not any(a <= r["published"][:10] <= b for a,b in spans):
                continue
        if args.body_state and r["body_state"] not in args.body_state:
            continue
        if args.missing_word and r.get("word_copy")!="未见":
            continue
        if args.min_chars is not None or args.max_chars is not None:
            if r["chars"] is None:
                excluded["body_unreadable"] += 1
                continue
            if args.min_chars is not None and r["chars"]<args.min_chars:
                continue
            if args.max_chars is not None and r["chars"]>args.max_chars:
                continue
        if args.scope == "ocr" and not r.get("ocr_text"):
            continue
        if terms:
            fields = {"all":("title","digest","author","body","ocr_text"),"meta":("title","digest","author"),
                      "title":("title",),"body":("body",),"ocr":("ocr_text",)}[args.scope]
            if args.scope == "body" and r["body_state"] != "ready":
                excluded["body_unreadable"] += 1
                continue
            s = "\n".join(r.get(k,"") for k in fields).casefold()
            hits = [word in s for word in terms]
            if not (any(hits) if args.any_word else all(hits)):
                continue
        if args.read_gt is not None:
            if r["read_kind"] not in ("exact","lower") or (r["read_kind"] == "lower" and r["_value"] <= args.read_gt):
                excluded["read_uncertain"] += 1
                continue
            if r["_value"] <= args.read_gt:
                excluded["read_not_above"] += 1
                continue
        selected.append(r)
    # 未知发布时间始终在最后，排序相同时按稳定标识打破平局。
    selected.sort(key=lambda r:r["source_id"])
    selected.sort(key=lambda r:r["published"] or ("9999" if args.sort == "oldest" else ""), reverse=args.sort!="oldest")
    if args.sort == "reads":
        selected.sort(key=lambda r:r["_value"] if r["read_kind"] in ("lower","exact") else -1, reverse=True)
    if args.sort == "length":
        selected.sort(key=lambda r:r["chars"] if r["chars"] is not None else -1, reverse=True)
    return selected,dict(excluded)


def summarize(rows):
    dates = [r["published"] for r in rows if r["published"]]
    by_title = Counter(r["title"] for r in rows if r["title"])
    return {"total":len(rows), "accounts":len({r["biz"] for r in rows if r["biz"]}),
            "unknown_biz":sum(not r["biz"] for r in rows),
            "first":min(dates,default=None),"last":max(dates,default=None),
            "unknown_date":len(rows)-len(dates),
            "same_title_groups":sum(n>1 for n in by_title.values()),
            "non_first":sum(r["position"]=="次条" for r in rows),
            "body":dict(Counter(r["body_state"] for r in rows)),
            "readings":dict(Counter(r["read_kind"] for r in rows)),
            "status":dict(Counter(r["status"] for r in rows)),
            "ocr_articles":sum(bool(r.get("ocr_text")) for r in rows),
            "word_missing":sum(r["word_copy"]=="未见" for r in rows),
            "done_unreadable":sum(r["status"]=="done" and r["body_state"] not in ("ready","other") for r in rows)}


def public_row(row,with_body=False):
    keys = list(LABELS)
    if with_body:
        keys.append("body")
        if row.get("ocr_text"):
            keys.append("ocr_text")
    fields = {k:row.get(k) for k in keys}
    for stage in ("last_body","last_metrics"):
        if row.get("_"+stage):
            fields[stage] = row["_"+stage]
    return fields


def fingerprint(row):
    payload = json.dumps(public_row(row,True),ensure_ascii=False,sort_keys=True).encode()
    return hashlib.sha256(payload).hexdigest()
