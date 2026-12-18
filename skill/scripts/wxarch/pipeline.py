"""单篇文章下载、图片本地化与归档落盘。"""
from __future__ import annotations

import json
import queue
import random
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from . import config, convert, db
from .extract import ArticleError, ImageRef, ParsedArticle, extract_article
from .library import md_fields, safe_url
from .urls import ArticleRef, biz_suffix, canonical_url, parse_article_url, sanitize_filename

CST = timezone(timedelta(hours=8))
_publish_lock = threading.Lock()


@dataclass
class ArchiveOptions:
    keep_raw: bool = True
    pdf: bool = False
    docx: bool = False
    md_only: bool = False   # 纯 Markdown：只写一个 .md 文件（平铺在公众号目录下），不下载图片、不写 HTML/meta
    pdf_only: bool = False  # 纯 PDF：只写一个 .pdf 文件（内嵌本地图片，平铺在公众号目录下），不保留 HTML/MD/图片/原始页面
    docx_only: bool = False # 纯 Word：只写一个 .docx 文件（内嵌本地图片，需 pandoc / pypandoc-binary），不保留 HTML/MD/图片/原始页面


@dataclass
class ArchiveResult:
    ref: ArticleRef
    title: str
    account_name: str
    dir: str
    images_ok: int = 0
    images_total: int = 0
    pdf_ok: bool | None = None
    docx_ok: bool | None = None
    warnings: list[str] = field(default_factory=list)
    indexed: bool = True
    metadata: dict = field(default_factory=dict)


def make_client(timeout: float = 30.0) -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": config.BROWSER_UA, "Referer": "https://mp.weixin.qq.com/"},
        follow_redirects=True,
        timeout=httpx.Timeout(timeout, connect=15.0),
        trust_env=False,
    )


def fetch_html(client: httpx.Client, url: str, timeout: float = 35.0) -> str:
    try:
        r = client.get(url, timeout=timeout)
    except httpx.HTTPError as exc:
        raise ArticleError("failed", f"网络错误：{exc}")
    if r.status_code in (403, 418, 429):
        raise ArticleError("blocked", f"HTTP {r.status_code}，可能被限流")
    if r.status_code != 200:
        raise ArticleError("failed", f"HTTP {r.status_code}")
    final = str(r.url)
    # 公众号“长链接”（__biz+mid+idx+sn 且不带 chksm）现在会被微信重定向到验证页
    if "appmsgcaptcha" in final or "/mp/wappoc" in final:
        raise ArticleError("blocked", "被微信验证页拦截（wappoc_appmsgcaptcha）：该长链接已失效，优先用短链接 /s/xxxx 抓取")
    return r.content.decode("utf-8", errors="replace")


def _ensure_account_dir(biz: str, name: str) -> Path:
    db.ensure_account(biz)
    acc = db.get_account(biz) or {}
    rel = acc.get("dir")
    if rel and config.ROOT.resolve() not in (config.ROOT / rel).resolve().parents:
        raise ArticleError("invalid", "账号目录超出当前项目，停止写入。")
    if rel and (config.ROOT / rel).exists():
        if name and acc.get("name") != name:
            db.update_account(biz, name=name)
        return config.ROOT / rel
    if not rel:
        parts = [sanitize_filename(name, 40)] if name else []
        parts.append(biz_suffix(biz))
        rel = (Path("archive") / "_".join(p for p in parts if p)).as_posix()
        db.update_account(biz, dir=rel, name=name or acc.get("name"))
    path = config.ROOT / rel
    path.mkdir(parents=True, exist_ok=True)
    return path


def _download_one(client: httpx.Client, img: ImageRef, dest_dir: Path, retries: int = 2) -> bool:
    target = dest_dir / img.name
    if img.data is not None:
        target.write_bytes(img.data)
        return True
    if not img.url:
        return False
    for attempt in range(retries + 1):
        try:
            r = client.get(img.url, timeout=25.0)
            if r.status_code == 200 and r.content:
                target.write_bytes(r.content)
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.5 * (attempt + 1))
    return False


def download_images(client: httpx.Client, images: list[ImageRef], images_dir: Path) -> list[str]:
    """并发下载图片，返回失败的文件名列表。"""
    if not images:
        return []
    images_dir.mkdir(parents=True, exist_ok=True)
    failed: list[str] = []

    def work(img: ImageRef) -> tuple[str, bool]:
        return img.name, _download_one(client, img, images_dir)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for name, ok in pool.map(work, images):
            if not ok:
                failed.append(name)
    return failed


def _mark_done(ref: ArticleRef, parsed: ParsedArticle, link: str, rel_path: str) -> str | None:
    """把文章登记为 done；返回告警文本（失败时为错误信息），不抛异常。"""
    try:
        db.finish_archive(ref, parsed, link, rel_path)
        return None
    except Exception as exc:  # 数据库写失败不应让已落盘的文章丢失
        return f"数据库更新失败：{exc}"


def _belongs_to(path, ref, ext):
    """同一篇可以更新。不能证实身份的旧文件要保留。"""
    if path.is_symlink() or config.ROOT.resolve() not in path.resolve().parents:
        return False
    key=(ref.biz,ref.mid,ref.idx)
    try:
        if not ext:
            meta=json.loads((path/"meta.json").read_text(encoding="utf-8-sig"))
            return isinstance(meta,dict) and tuple(str(meta.get(k)) for k in ("biz","mid","idx"))==key
        if ext==".md":
            with path.open(encoding="utf-8-sig") as src:
                old=md_fields(src.read(8192))
            previous=parse_article_url(old.get("url",""))
            if previous:
                return (previous.biz,previous.mid,previous.idx)==key
        if not path.is_file():
            return False
        # 二进制文件没有文章头，只有数据库内唯一对应的路径允许原位更新。
        con=db.connect()
        try:
            rows=con.execute("SELECT biz,mid,idx FROM articles WHERE dir=?",
                             (path.relative_to(config.ROOT).as_posix(),)).fetchall()
            return len(rows)==1 and tuple(rows[0])==key
        finally:
            con.close()
    except (OSError,ValueError,UnicodeError):
        return False


def _publish(acc_dir, stem, ref, ext="", writer=None):
    """避免同分钟同标题、标题截断及多线程保存时覆盖其他文章。"""
    from .reports import staged
    name=stem+(f"_{ref.idx}" if ref.idx!="1" else "")
    with _publish_lock:
        for num in range(1000):
            suffix="" if not num else f"_{ref.mid}"+(f"_{num}" if num>1 else "")
            path=acc_dir/(name+suffix+ext)
            if path.is_symlink():
                continue
            existed=path.exists()
            if existed and not _belongs_to(path,ref,ext):
                continue
            if ext:
                staged(path,writer,replace=existed)
            elif not existed:
                path.mkdir()
            return path
    raise ArticleError("failed","同名输出过多，未覆盖已有文件。")


def archive_article(client: httpx.Client, html: str, page_url: str = "",
                    opts: ArchiveOptions | None = None, expected=None) -> ArchiveResult:
    """解析一篇文章并落盘：archive/<公众号>_<biz后缀>/<日期_时间_标题>/。

    opts.md_only=True 时改为纯 Markdown 模式：只写 archive/<公众号>_<biz后缀>/<日期_时间_标题>.md，
    不下载图片、不写 HTML/meta，Markdown 里的图片语法直接剔除。
    """
    opts = opts or ArchiveOptions()
    parsed: ParsedArticle = extract_article(html, page_url)
    ref = parsed.ref or parse_article_url(page_url)
    if ref is None:
        raise ArticleError("invalid", "无法解析文章的 __biz/mid/idx")
    requested = parse_article_url(page_url)
    if requested and (requested.biz,requested.mid,requested.idx) != (ref.biz,ref.mid,ref.idx):
        raise ArticleError("invalid", "页面与请求的文章标识不一致，未写入归档。")

    if expected and (ref.biz, ref.mid, ref.idx) != expected:
        raise ArticleError("invalid", "页面与本轮清单的文章标识不一致，未写入归档。")
    metadata = {"author": parsed.author, "publish_ts": parsed.publish_ts,
                "read_num": parsed.stats.get("read_num"), "like_num": parsed.stats.get("like_num")}
    db.ensure_account(ref.biz, parsed.account_name or None)
    acc_dir = _ensure_account_dir(ref.biz, parsed.account_name)

    if parsed.publish_ts:
        dt = datetime.fromtimestamp(parsed.publish_ts, CST)
    else:
        dt = datetime.now(CST)
    stem = f"{dt.strftime('%Y-%m-%d_%H%M')}_{sanitize_filename(parsed.title, 50)}"
    link = safe_url(page_url) or canonical_url(ref)

    if opts.md_only:
        md_text = convert.strip_images(convert.build_markdown(parsed, ref, link))
        md_path = _publish(acc_dir,stem,ref,".md",lambda p:p.write_text(md_text,encoding="utf-8"))
        rel = md_path.relative_to(config.ROOT).as_posix()
        warn = _mark_done(ref, parsed, link, rel)
        return ArchiveResult(ref=ref, title=parsed.title, account_name=parsed.account_name, dir=rel,
                             warnings=[warn] if warn else [], indexed=not warn, metadata=metadata)

    if opts.pdf_only or opts.docx_only:
        # 纯 PDF / 纯 Word：HTML + 图片放到系统临时目录里渲染，只把 <日期_时间_标题>.<ext> 留在公众号目录
        ext = ".pdf" if opts.pdf_only else ".docx"
        label = "PDF" if opts.pdf_only else "Word"
        renderer = convert.html_to_pdf if opts.pdf_only else convert.html_to_docx
        tmp_dir = Path(tempfile.mkdtemp(prefix="wxarch-render-"))
        try:
            failed = download_images(client, parsed.images, tmp_dir / "images")
            html_text = parsed.content_html
            for img in parsed.images:
                if img.name in failed and img.url:
                    html_text = html_text.replace(f"images/{img.name}", img.url)
            html_path = tmp_dir / "index.html"
            html_path.write_text(html_text, encoding="utf-8")
            rendered=tmp_dir/("rendered"+ext)
            ok, msg = renderer(html_path, rendered)
            if ok and rendered.is_file() and rendered.stat().st_size:
                out_path = _publish(acc_dir,stem,ref,ext,lambda p:shutil.copyfile(rendered,p))
            else:
                ok = False
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        if not ok:
            raise ArticleError("failed", msg or f"{label} 生成失败")
        rel = out_path.relative_to(config.ROOT).as_posix()
        warnings: list[str] = []
        if failed:
            warnings.append(f"{len(failed)} 张图片下载失败，{label} 中缺图")
        warn = _mark_done(ref, parsed, link, rel)
        if warn:
            warnings.append(warn)
        return ArchiveResult(ref=ref, title=parsed.title, account_name=parsed.account_name, dir=rel,
                             images_ok=len(parsed.images) - len(failed), images_total=len(parsed.images),
                             warnings=warnings, indexed=not warn, metadata=metadata)

    art_dir = _publish(acc_dir,stem,ref)

    failed = download_images(client, parsed.images, art_dir / "images")

    md_text = convert.build_markdown(parsed, ref, link)
    html_text = parsed.content_html
    # 下载失败的图片回退为原始外链，避免 Markdown / HTML 里出现坏图
    for img in parsed.images:
        if img.name in failed and img.url:
            html_text = html_text.replace(f"images/{img.name}", img.url)
            md_text = md_text.replace(f"images/{img.name}", img.url)

    warnings: list[str] = []
    if failed:
        warnings.append(f"{len(failed)} 张图片下载失败，已回退为原始外链")
    if opts.keep_raw:
        (art_dir / "raw.html").write_text(html, encoding="utf-8")
    (art_dir / "index.html").write_text(html_text, encoding="utf-8")
    (art_dir / "index.md").write_text(md_text, encoding="utf-8")

    pdf_ok = docx_ok = None
    if opts.pdf:
        pdf_ok, msg = convert.html_to_pdf(art_dir / "index.html", art_dir / "index.pdf")
        if not pdf_ok:
            warnings.append(msg)
    if opts.docx:
        docx_ok, msg = convert.html_to_docx(art_dir / "index.html", art_dir / "index.docx")
        if not docx_ok:
            warnings.append(msg)

    meta = {
        "biz": ref.biz, "gh_id": parsed.gh_id, "account": parsed.account_name,
        "title": parsed.title, "author": parsed.author, "digest": parsed.digest,
        "publish_ts": parsed.publish_ts, "publish_time": convert.fmt_time(parsed.publish_ts),
        "url": link, "mid": ref.mid, "idx": ref.idx, "sn": ref.sn,
        "fetched_at": datetime.now(CST).isoformat(timespec="seconds"),
        "images": [{"name": i.name, "url": i.url} for i in parsed.images],
        "pdf": pdf_ok, "docx": docx_ok, "warnings": warnings,
    }
    (art_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    rel_dir = art_dir.relative_to(config.ROOT).as_posix()
    warn = _mark_done(ref, parsed, link, rel_dir)
    if warn:
        warnings.append(warn)

    return ArchiveResult(
        ref=ref, title=parsed.title, account_name=parsed.account_name, dir=rel_dir,
        images_ok=len(parsed.images) - len(failed), images_total=len(parsed.images),
        pdf_ok=pdf_ok, docx_ok=docx_ok, warnings=warnings, indexed=not warn, metadata=metadata,
    )


def fetch_articles(biz: str | None = None, limit: int | None = None, delay: float = 2.5,
                   pause_every: int = 50, pause_seconds: float = 60.0,
                   opts: ArchiveOptions | None = None, retry_failed: bool = False,
                   workers: int = 1, log=print, ranges=None, planned=None, on_update=None) -> dict:
    """按发布时间倒序抓取 status=new 的文章；遇到风控自动停并保留进度。

    workers>1 时多个线程并发抓取（每篇仍各自间隔 delay，遇到 blocked/连续失败立即全体停止）。
    """
    opts = opts or ArchiveOptions()
    if biz is None:
        accounts = db.list_accounts()
        if not accounts:
            raise RuntimeError("还没有任何文章记录：先运行 `wxarch list`，或直接用 `wxarch fetch-url <链接>`")
        biz = accounts[0]["biz"]
    todo = planned if planned is not None else db.articles_to_fetch(
        biz, limit=limit, retry_failed=retry_failed, ranges=ranges)
    if any(r["biz"] != biz for r in todo):
        raise RuntimeError("本轮清单包含其他账号，已停止。")
    stats = {"biz": biz, "queued": len(todo), "attempted": 0, "done": 0, "deleted": 0,
             "skipped": 0, "failed": 0, "blocked": False, "stopped": None}
    if not todo:
        log("当前条件下没有待抓取的文章。")
        return stats

    total = len(todo)
    q: "queue.Queue[dict]" = queue.Queue()
    for art in todo:
        q.put(art)
    lock = threading.Lock()
    stop_event = threading.Event()
    state = {"started": 0, "consec_fail": 0, "consec_blocked": 0}

    def _record_error(art: dict, short: str, exc: ArticleError) -> tuple[str, str]:
        biz_, mid_, idx_ = art["biz"], art["mid"], art["idx"]
        if exc.kind == "blocked":
            db.set_status(biz_, mid_, idx_, "new", error=exc.message)
            return "blocked", f"{short} —— {exc.message}"
        if exc.kind == "deleted":
            db.set_status(biz_, mid_, idx_, "deleted", error=exc.message)
            return "deleted", f"{short} —— {exc.message}"
        if exc.kind == "unsupported":
            db.set_status(biz_, mid_, idx_, "skipped", error=exc.message)
            return "skipped", f"{short} —— {exc.message}"
        db.set_status(biz_, mid_, idx_, "failed", error=exc.message)
        return "failed", f"{short} —— {exc.message}"

    def handle(client: httpx.Client, art: dict, details: dict) -> tuple[str, str]:
        key = art["biz"], art["mid"], art["idx"]
        url = safe_url(art.get("url") or canonical_url(ArticleRef(*key, art.get("sn") or "")))
        short = (art.get("title") or "")[:26]
        ref = parse_article_url(url)
        if not url or (ref and (ref.biz, ref.mid, ref.idx) != key):
            return _record_error(art, short, ArticleError("invalid", "链接无效或与清单不符，未请求。"))
        html = None
        for attempt in (1, 2):
            try:
                html = fetch_html(client, url)
                break
            except ArticleError as exc:
                if exc.kind == "blocked" and attempt == 1:
                    time.sleep(8)  # 单篇链接失效或瞬时限流：等 8 秒重试一次
                    continue
                return _record_error(art, short, exc)
        try:
            if on_update:
                details["size"] = len(html.encode("utf-8"))
            res = archive_article(client, html, url, opts=opts, expected=key)
            details["result"] = res
            if not res.indexed:
                return "unindexed", f"{short} 文件已写入，数据库登记失败，请核对后再继续。"
        except ArticleError as exc:
            return _record_error(art, short, exc)
        except Exception as exc:  # 网络抖动、磁盘错误等
            try:
                db.set_status(art["biz"], art["mid"], art["idx"], "failed", error=str(exc)[:200])
            except Exception:
                pass
            return "failed", f"{short} —— {exc}"
        short = (res.title or short)[:26]
        extra = f"，告警：{'；'.join(res.warnings)}" if res.warnings else ""
        if opts.md_only or opts.pdf_only or opts.docx_only:
            return "done", f"完成 {short} → {res.dir}{extra}"
        return "done", f"完成 {short} → {res.dir}（图 {res.images_ok}/{res.images_total}{extra}）"

    def worker(wid: int) -> None:
        client = None
        mine = 0
        try:
            client = make_client()
            while not stop_event.is_set():
                try:
                    art = q.get_nowait()
                except queue.Empty:
                    break
                mine += 1
                if mine > 1 and delay:
                    if stop_event.wait(delay + random.uniform(0.2, 1.3)):
                        break
                if pause_every and mine > 1 and (mine - 1) % pause_every == 0:
                    log(f"[worker {wid}] 已处理 {mine - 1} 篇，按节奏暂停 {pause_seconds:.0f} 秒防限流…")
                    if stop_event.wait(pause_seconds):
                        break
                with lock:
                    if stop_event.is_set():
                        break
                    state["started"] += 1
                    idx = state["started"]
                started = time.monotonic()
                details = {}
                outcome, msg = handle(client, art, details)
                elapsed = time.monotonic() - started
                with lock:
                    stats["attempted"] += 1
                    if outcome == "blocked":
                        # 单篇验证页：重试后仍被拦，先当作该篇链接失效记 failed 继续；
                        # 连续 3 篇都这样，按整体风控处理：停下并保留进度
                        state["consec_blocked"] += 1
                        state["consec_fail"] = 0
                        if state["consec_blocked"] >= 3:
                            stats["blocked"] = True
                            stats["stopped"] = "blocked"
                            stop_event.set()
                            log(f"[{idx}/{total}] 连续被验证页拦截：{msg} —— 按整体风控处理，已停止，稍后重跑 `wxarch fetch` 继续")
                        else:
                            try:
                                db.set_status(art["biz"], art["mid"], art["idx"], "failed",
                                              error="重试后仍被验证页拦截（疑似该篇链接失效）")
                            except Exception:
                                pass
                            stats["failed"] += 1
                            outcome = "failed"
                            log(f"[{idx}/{total}] 跳过（验证页拦截，疑似该篇链接失效）：{msg}")
                    elif outcome == "unindexed":
                        stats["failed"] += 1
                        stats["stopped"] = "database"
                        stop_event.set()
                        log(f"[{idx}/{total}] {msg}")
                    elif outcome == "deleted":
                        stats["deleted"] += 1
                        state["consec_fail"] = 0
                        log(f"[{idx}/{total}] 跳过（不可访问）：{msg}")
                    elif outcome == "skipped":
                        stats["skipped"] += 1
                        state["consec_fail"] = 0
                        log(f"[{idx}/{total}] 跳过（非图文内容）：{msg}")
                    elif outcome == "failed":
                        stats["failed"] += 1
                        state["consec_fail"] += 1
                        log(f"[{idx}/{total}] 失败：{msg}")
                        if state["consec_fail"] >= 5 and not stop_event.is_set():
                            stats["stopped"] = "too_many_failures"
                            stop_event.set()
                            log("连续失败 5 篇，已停止。检查网络后重跑 `wxarch fetch`（失败的文章重试加 --retry-failed）")
                    else:
                        stats["done"] += 1
                        state["consec_fail"] = 0
                        state["consec_blocked"] = 0
                        log(f"[{idx}/{total}] {msg}")
                    if on_update:
                        on_update(art, outcome, elapsed, details.get("size"), details.get("result"))
        except BaseException:
            stop_event.set()
            raise
        finally:
            if client is not None:
                client.close()

    n = max(1, int(workers or 1))
    if n == 1:
        worker(0)
    else:
        # 主线程必须收到工作线程的错误，防止报告把异常退出写成正常结束。
        with ThreadPoolExecutor(max_workers=min(n, total), thread_name_prefix="wxarch") as pool:
            try:
                jobs = [pool.submit(worker, i) for i in range(min(n, total))]
                for job in jobs:
                    job.result()
            except BaseException:
                stop_event.set()
                raise
    return stats
