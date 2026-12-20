"""核对归档真实文件。只在身份明确且唯一时修复数据库指向，不移动或改写原件。"""
from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import uuid
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from . import config
from .catalog import KEY
from .library import MAX_MD, identity, md_fields, safe_url
from .observations import readonly, tables
from .reports import cell, staged
from .urls import parse_article_url


def _path(relative):
    """拒绝绝对路径、路径跳转、符号链接及 Windows 目录联接。"""
    if not relative:
        return None
    base = config.ROOT.resolve()
    parts = str(relative).replace("\\", "/").split("/")
    if any(not part or part in (".","..") or ":" in part for part in parts):
        return None
    path = base
    for part in parts:
        path /= part
        if path.is_symlink() or getattr(path,"is_junction",lambda:False)():
            return None
    if base not in path.resolve().parents:
        return None
    return path


def _relative(path):
    return path.relative_to(config.ROOT.resolve()).as_posix()


def _exists(p):
    return _path(_relative(p)) is not None and p.is_file() and p.stat().st_size>0


def _from_link(url):
    ref = parse_article_url(safe_url(url))
    return ":".join((ref.biz,ref.mid,ref.idx)) if ref else ""


def _markdown(path):
    if not _exists(path) or path.stat().st_size>MAX_MD:
        return ""
    with path.open(encoding="utf-8-sig") as f:
        return _from_link(md_fields(f.read(8192)).get("url"))


def examine(path, required=()):
    """返回文章标识及缺失件。文件夹用 meta 和 Markdown 交叉核对。"""
    try:
        if not path.exists():
            return "", ["路径失效"]
        if path.is_file():
            if not _exists(path):
                return "", ["文件为空"]
            if path.suffix.lower() == ".md":
                key = _markdown(path)
                return key, [] if key else ["缺可核对的原文链接"]
            return ("", []) if path.suffix.lower() in (".pdf",".docx") else ("", ["未知格式"])
        if not path.is_dir():
            return "", ["未知格式"]
        missing = [name for name in ("meta.json","index.md","index.html") if not _exists(path/name)]
        meta, keys = {}, set()
        if "meta.json" not in missing:
            info = path/"meta.json"
            if info.stat().st_size > MAX_MD:
                return "", ["元数据过大"]
            meta = json.loads(info.read_text(encoding="utf-8-sig"))
            if not isinstance(meta,dict) or not KEY.fullmatch(identity({k:meta.get(k) for k in ("biz","mid","idx")})):
                return "", ["元数据标识无效"]
            keys.add(identity(meta))
            keys.add(_from_link(meta.get("url")))
        if "index.md" not in missing:
            keys.add(_markdown(path/"index.md"))
        keys.discard("")
        if len(keys) > 1:
            return "", ["原文与元数据标识冲突"]
        for fmt in ("pdf","docx"):
            if (fmt in required or meta.get(fmt) is True) and not _exists(path/("index."+fmt)):
                missing.append("index."+fmt)
        if "raw" in required and not _exists(path/"raw.html"):
            missing.append("raw.html")
        images = meta.get("images", [])
        if not isinstance(images,list):
            missing.append("图片清单无效")
            images = []
        for item in images:
            name = item.get("name") if isinstance(item,dict) else None
            if not isinstance(name,str) or not name or re.search(r"[\\/:]",name) or name in (".",".."):
                missing.append("图片名称无效")
            elif not _exists(path/"images"/name):
                missing.append("images/"+name)
        return next(iter(keys),""), missing
    except (OSError, ValueError, RuntimeError, RecursionError, UnicodeError):
        return "", ["文件不可读"]


def candidates(root):
    found = defaultdict(set)
    if not root.is_dir():
        return found
    for folder, dirs, files in os.walk(root, followlinks=False):
        parent = Path(folder)
        dirs[:] = [d for d in dirs if _path(_relative(parent/d)) is not None]
        rich = "meta.json" in files or "index.md" in files and "index.html" in files
        paths = [parent] if rich else []
        paths.extend(parent/f for f in files if f.lower().endswith(".md") and not (rich and f=="index.md"))
        for path in paths:
            if not _path(_relative(path)):
                continue
            key, issues = examine(path)
            if key and "index.md" not in issues and "meta.json" not in issues:
                found[key].add(_relative(path))
    return found


def inspect(args):
    root = _path(args.scan)
    if root is None or (config.ROOT/"data").resolve() in [root, *root.parents]:
        raise ValueError("扫描目录应是数据根目录内的归档相对路径，不支持链接或 data。")
    if not root.is_dir() and args.scan != "archive":
        raise ValueError("找不到指定的扫描目录。")
    with closing(readonly()) as con:
        rows = [dict(r) for r in con.execute(
            "SELECT biz,mid,idx,title,dir FROM articles WHERE status='done' OR coalesce(dir,'')<>'' "
            "ORDER BY biz,mid,idx")]
    owners = defaultdict(set)
    for r in rows:
        if r["dir"]:
            owners[os.path.normcase(os.path.normpath(r["dir"]))].add(identity(r))
    possible = None
    issues, checked = [], 0
    for r in rows:
        if args.biz and r["biz"] not in args.biz:
            continue
        key, old = identity(r), r["dir"]
        checked += 1
        current = _path(old)
        if old and not current:
            missing = ["不安全的旧路径"]
        elif current:
            actual, missing = examine(current, args.require)
            if actual and actual != key:
                missing.append("归档属于其他文章")
            if len(owners[os.path.normcase(os.path.normpath(old))])>1:
                missing.append("多篇共用同一路径")
        else:
            missing = ["未登记路径"]
        if not missing:
            continue
        item = dict(article=key,title=r["title"] or "",old=old,missing=missing,new=None,remaining=[])
        if not old or missing == ["路径失效"]:
            if possible is None:
                possible = candidates(root)
            choices = possible.get(key, set())
            if len(choices)>1:
                missing.append("多份同标识候选")
            elif choices:
                target = next(iter(choices))
                if owners.get(os.path.normcase(os.path.normpath(target)),set()) - {key}:
                    missing.append("候选已被占用")
                elif Path(old or "").suffix.lower() in (".pdf",".docx"):
                    missing.append("不替换独立文档")
                else:
                    actual, rest = examine(_path(target), args.require)
                    if actual == key:
                        item.update(new=target, remaining=rest)
        issues.append(item)
    return dict(checked=checked, issues=issues, repairable=sum(bool(d["new"]) for d in issues))


def _changes(items, undo=None):
    path = config.ROOT/"data"/"wxarch.db"
    if not path.is_file():
        raise RuntimeError("未找到文章库。")
    run = undo or uuid.uuid4().hex
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=rw",uri=True,timeout=10)) as con, con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        if undo:
            if "archive_moves" not in tables(con):
                raise ValueError("没有已登记的修复批次。")
            items = [dict(r) for r in con.execute(
                "SELECT article,old,new FROM archive_moves WHERE run=? AND undone=0", (undo,))]
            if not items:
                raise ValueError("找不到可撤销的修复批次。")
        else:
            con.execute("""CREATE TABLE IF NOT EXISTS archive_moves(
                        run TEXT NOT NULL, article TEXT NOT NULL, old TEXT, new TEXT NOT NULL,
                        undone INTEGER DEFAULT 0, PRIMARY KEY (run,article))""")
        for change in items:
            key, old, new = (change[k] for k in ("article","old","new"))
            if not KEY.fullmatch(key) or old and not _path(old):
                raise ValueError("路径或文章标识异常，未写入本批次。")
            target = _path(new)
            if not undo:
                if (not target or examine(target)[0] != key or old and _path(old).exists()
                        or con.execute("SELECT 1 FROM articles WHERE dir=?", (new,)).fetchone()):
                    raise RuntimeError("文件或占用状态已变化，已回滚本批次，请重新核对。")
                con.execute("INSERT INTO archive_moves(run,article,old,new) VALUES (?,?,?,?)", (run,key,old,new))
            else:
                if old and (con.execute("SELECT 1 FROM articles WHERE dir=?", (old,)).fetchone()
                            or _path(old).exists() and examine(_path(old))[0] != key):
                    raise RuntimeError("原路径已被占用，未撤销本批次。")
                old,new = new,old
                con.execute("UPDATE archive_moves SET undone=1 WHERE run=? AND article=?", (run,key))
            count = con.execute("UPDATE articles SET dir=? WHERE biz=? AND mid=? AND idx=? AND dir IS ?",
                                (new, *key.split(":"), old)).rowcount
            if count != 1:
                raise RuntimeError("登记路径已变化，已回滚本批次，请重新核对。")
    return dict(run=run, changed=len(items), undone=bool(undo))


def run(args):
    if args.undo:
        if args.out or args.biz or args.require or args.scan != "archive":
            raise ValueError("撤销按原批次整体执行，请移除筛选和输出参数。")
        result = _changes([],args.undo)
    else:
        if args.out and (args.out.suffix.lower()!=".csv" or
                         any((config.ROOT/d).resolve() in args.out.resolve().parents
                             for d in ("data","archive",args.scan))):
            raise ValueError("核对清单请保存到原始资料之外的 .csv 文件。")
        result = inspect(args)
        if args.out:
            def write(path):
                with path.open("w",encoding="utf-8-sig",newline="") as f:
                    writer = csv.writer(f)
                    writer.writerow(["文章标识","标题","登记路径","发现问题","可修复路径","修复后仍缺"])
                    for r in result["issues"]:
                        writer.writerow([cell(v) for v in (r["article"],r["title"],r["old"],
                            "、".join(r["missing"]),r["new"],"、".join(r["remaining"]))])
            staged(args.out,write)
        if args.apply and result["repairable"]:
            result.update(_changes([d for d in result["issues"] if d["new"]]))
    if args.json:
        print(json.dumps(result,ensure_ascii=False))
    else:
        if not args.undo:
            print(f"核对 {result['checked']} 篇，有问题 {len(result['issues'])} 篇，明确可修复 {result['repairable']} 篇。")
            for r in result["issues"][:30]:
                print(r["article"],r["title"],"、".join(r["missing"]),r["new"] or "",
                      ("仍缺 "+"、".join(r["remaining"])) if r["remaining"] else "")
        if result.get("changed"):
            print("已撤销" if args.undo else "已更新",result["changed"],"条路径，批次",result["run"])
    return 2 if args.strict and any(not (args.apply and d["new"] and not d["remaining"])
                                   for d in result.get("issues",[])) else 0


def register(sub):
    p = sub.add_parser("maintain",help="检查缺件和已移动的归档，默认只读，支持按批次撤销路径修复",allow_abbrev=False)
    p.add_argument("--scan",default="archive",help="在当前资料根目录下搜索的相对目录")
    p.add_argument("--require",choices=("pdf","docx","raw"),action="append",default=[],help="额外检查富归档文件，可重复")
    p.add_argument("--biz",action="append")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--apply",action="store_true",help="只修复失效且唯一匹配的指向，原文件保持原样")
    g.add_argument("--undo",metavar="RUN",help="按批次撤销已修复的指向")
    p.add_argument("-o","--out",type=Path,help="修复前的缺件清单 CSV")
    p.add_argument("--json",action="store_true")
    p.add_argument("--strict",action="store_true",help="仍有缺件时返回 2")
    p.set_defaults(func=run)
