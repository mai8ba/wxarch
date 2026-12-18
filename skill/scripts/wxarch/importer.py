"""从链接清单文件导入文章到数据库。

支持三种输入：
1. 纯文本：一行一条文章链接（正文里夹着的链接也能识别；短链 /s/xxxx 需用 fetch-url 单篇抓）
2. JSON 列表：[{"url": ..., "title": ..., "publish_ts": ...}, ...] 或 ["url", ...]
3. 旧工具“下载记录”JSON：{"articles": {"<url>": {"title": ...}}}
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import db
from .urls import clean_url, parse_article_url

_URL_RE = re.compile(r"https?://mp\.weixin\.qq\.com/(?:s|mp/profile_ext)\?[^\s\"'<>]+", re.I)
_SHORT_RE = re.compile(r"https?://mp\.weixin\.qq\.com/s/[A-Za-z0-9_\-]{8,}", re.I)


def _item(url: str, title: str = "", ts: int = 0) -> dict | None:
    url = clean_url(url)
    ref = parse_article_url(url)
    if ref is None:
        return None
    return {
        "biz": ref.biz, "mid": ref.mid, "idx": ref.idx, "sn": ref.sn,
        "title": (title or "").strip(), "digest": "", "url": url, "cover": "",
        "publish_ts": int(ts or 0), "item_type": "article", "raw": None, "status": "new",
    }


def _from_dict(it: dict) -> tuple[str, str, int]:
    try:
        ts = int(it.get("publish_ts") or 0)
    except (TypeError, ValueError):
        ts = 0
    return str(it.get("url") or it.get("link") or ""), str(it.get("title") or ""), ts


def load_links(path) -> tuple[list[dict], dict]:
    p = Path(path)
    if not p.exists():
        raise RuntimeError(f"找不到文件：{p}")
    tabular = p.suffix.lower() in {".csv",".tsv",".xlsx",".jsonl",".ndjson"}
    text = "" if tabular else p.read_text(encoding="utf-8-sig", errors="replace")
    stats = {"records": 0, "short": 0, "invalid": 0, "format": "纯文本链接"}
    candidates: list[tuple[str, str, int]] = []

    data = None
    try:
        data = json.loads(text)
    except ValueError:
        data = None

    if tabular:
        from datetime import datetime
        from .library import CST, from_table, read_table, safe_url
        stats["format"] = p.suffix[1:].upper()+" 表格清单"
        for raw in read_table(p):
            try:
                if not isinstance(raw,dict):
                    raise ValueError
                entry = from_table(raw)
                ts = 0
                if entry["published"]:
                    ts = int(datetime.fromisoformat(entry["published"]).replace(tzinfo=CST).timestamp())
                candidates.append((safe_url(entry["url"]),entry["title"],ts))
            except (ValueError,OverflowError,OSError):
                candidates.append(("", "", 0))
    elif isinstance(data, dict) and isinstance(data.get("articles"), dict):
        stats["format"] = "旧工具下载记录 JSON"
        for url, meta in data["articles"].items():
            meta = meta if isinstance(meta, dict) else {}
            candidates.append((url, str(meta.get("title") or ""), 0))
    elif isinstance(data, dict) and isinstance(data.get("articles"), list):
        stats["format"] = "JSON 列表"
        for it in data["articles"]:
            candidates.append((it, "", 0) if isinstance(it, str) else _from_dict(it))
    elif isinstance(data, list):
        stats["format"] = "JSON 列表"
        for it in data:
            candidates.append((it, "", 0) if isinstance(it, str) else _from_dict(it))
    else:
        for m in _URL_RE.finditer(text):
            candidates.append((m.group(0), "", 0))
        for m in _SHORT_RE.finditer(text):
            candidates.append((m.group(0), "", 0))

    items: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for url, title, ts in candidates:
        stats["records"] += 1
        it = _item(url, title, ts)
        if it is None:
            if _SHORT_RE.search(url or ""):
                stats["short"] += 1
            else:
                stats["invalid"] += 1
            continue
        key = (it["biz"], it["mid"], it["idx"])
        if key in seen:
            continue
        seen.add(key)
        items.append(it)
    return items, stats


def import_links(path, log=print) -> dict:
    items, stats = load_links(path)
    inserted, dup = db.upsert_articles(items)
    refreshed = db.refresh_urls(items)
    bizs = sorted({i["biz"] for i in items})
    for b in bizs:
        db.ensure_account(b)
    extra = f"，刷新未归档文章链接 {refreshed} 条" if refreshed else ""
    log(f"文件格式：{stats['format']}；链接 {stats['records']} 条 → 可导入 {len(items)} 篇"
        f"（新增 {inserted}，已存在 {dup}{extra}），跳过短链 {stats['short']} 条、无法解析 {stats['invalid']} 条")
    return {"inserted": inserted, "dup": dup, "refreshed": refreshed, "total": len(items), "bizs": bizs, **stats}
