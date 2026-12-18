"""wxarch 命令行入口。"""
from __future__ import annotations

import argparse
import platform
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

from . import __version__, config, convert, db, lister, pipeline, proxy
from .extract import ArticleError, extract_article
from .pipeline import ArchiveOptions


def _cmd_capture(args) -> int:
    from . import capture
    return capture.run(port=args.port, auto_proxy=not args.no_proxy, once=args.once,
                       duration=args.duration, upstream=args.upstream)


def _macos_cert_command(cert: Path, der: Path, keychain: Path) -> list[str]:
    """macOS 导入根证书的命令（PEM 需先转 DER，由调用方完成）。"""
    return ["security", "add-trusted-cert", "-d", "-r", "trustRoot", "-k", str(keychain), str(der)]


def _cmd_cert(args) -> int:
    cert = Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.cer"
    print(f"mitmproxy 根证书：{cert}")
    if not cert.exists():
        print("证书还不存在：先运行一次 `wxarch capture`（会自动生成），再回来安装。")
        return 1
    system = platform.system()
    if system == "Darwin":
        print("macOS：抓包需在「系统设置 → 网络 → 代理」里手动把 HTTP/HTTPS 代理设为 127.0.0.1:8899，")
        print("      并在「钥匙串访问」中信任 mitmproxy 根证书；本命令可帮你导入到登录钥匙串。")
    else:
        print("微信内置浏览器信任系统根证书。若抓包时页面打不开/证书报错，请安装它：")
        print("  1) 双击证书 → 安装到「当前用户 → 受信任的根证书颁发机构」")
        print("  2) 或运行本命令加 --install 自动导入当前用户根证书库（会弹 Windows 安全确认）")
    if args.install:
        import subprocess
        if system == "Darwin":
            import ssl
            der = cert.with_suffix(".der")
            try:
                der.write_bytes(ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="utf-8")))
            except (OSError, ValueError) as exc:
                print(f"证书转 DER 失败：{exc}")
                return 1
            keychain = Path.home() / "Library/Keychains/login.keychain-db"
            cmd = _macos_cert_command(cert, der, keychain)
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode:
                print(f"导入失败（returncode={r.returncode}）：{(r.stderr or '').strip()[:300]}")
                print(f"可手动执行：security add-trusted-cert -d -r trustRoot -k {keychain} {der}")
            else:
                print("已导入登录钥匙串并设为受信任根证书；重启微信后再试抓包。")
            return 0 if r.returncode == 0 else 1
        if system != "Windows":
            print(f"当前系统（{system}）没有自动导入实现，请按系统文档手动安装根证书：{cert}")
            return 1
        r = subprocess.run(["certutil", "-user", "-addstore", "Root", str(cert)])
        print("certutil 返回码：", r.returncode)
        return 0 if r.returncode == 0 else 1
    return 0


def _cmd_proxy(args) -> int:
    if args.action == "status":
        st = proxy.get_state()
        print(f"ProxyEnable={st.get('proxy_enable')}  ProxyServer={st.get('proxy_server')}")
        print("备份文件：" + ("存在（说明上次 capture 未正常收尾，可运行 `wxarch proxy off` 还原）"
                          if config.proxy_backup_path().exists() else "无"))
        return 0
    if not proxy.supported():
        print("系统代理切换仅支持 Windows；其它系统请手动设置 HTTP 代理。")
        return 1
    if args.action == "on":
        proxy.enable_local(args.port)
        print(f"系统代理已切到 127.0.0.1:{args.port}（原设置已备份，`wxarch proxy off` 可还原）")
    else:
        print(proxy.restore())
    return 0


def _cmd_creds(args) -> int:
    if args.creds_cmd == "list":
        con = db.connect()
        rows = con.execute(
            "SELECT biz, params, captured_at FROM creds ORDER BY captured_at DESC LIMIT 10"
        ).fetchall()
        con.close()
        if not rows:
            print("还没有凭证。运行 `wxarch capture` 后在电脑版微信打开公众号页面即可自动抓取。")
            return 0
        for r in rows:
            p = __import__("json").loads(r["params"])
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["captured_at"]))
            has = [k for k in ("key", "uin", "pass_ticket", "appmsg_token") if p.get(k)]
            print(f"{ts}  biz={r['biz']}  参数={','.join(has)}")
        return 0

    # creds set --url <粘贴的 getmsg 请求 URL 或 query 串>
    raw = (args.url or "").strip().strip('"').strip("'")
    if not raw:
        print("用法：wxarch creds set --url \"<getmsg 请求的完整 URL 或 ?action=getmsg&...>\"")
        return 1
    if raw.startswith("?"):
        raw = "https://mp.weixin.qq.com/mp/profile_ext" + raw
    elif not raw.startswith("http"):
        raw = "https://mp.weixin.qq.com/mp/profile_ext?" + raw.lstrip("&")
    q = dict(parse_qsl(urlparse(raw).query, keep_blank_values=True))
    if not (q.get("__biz") and q.get("key")):
        print("链接里没有 __biz 或 key，不像是 getmsg 请求。")
        return 1
    db.save_creds(q["__biz"], q)
    print(f"已保存凭证：biz={q['__biz']}（key 一般 20~30 分钟过期）")
    return 0


def _cmd_list(args) -> int:
    res = lister.sync_list(biz=args.biz, max_pages=args.max_pages, delay=args.delay, restart=args.restart)
    if res.get("error"):
        print("[!] " + res["error"])
        return 2
    print(f"完成：本次翻 {res['pages']} 页，新增 {res['inserted']} 篇，重复 {res['skipped']} 篇，offset={res['offset']}"
          + ("，已到最底部" if res.get("done") else ""))
    return 0


def _opts_from_args(args) -> ArchiveOptions:
    md_only = bool(getattr(args, "md_only", False))
    pdf_only = bool(getattr(args, "pdf_only", False)) and not md_only
    docx_only = bool(getattr(args, "docx_only", False)) and not md_only and not pdf_only
    single = md_only or pdf_only or docx_only
    return ArchiveOptions(keep_raw=not getattr(args, "no_raw", False),
                          pdf=False if single else bool(getattr(args, "pdf", False)),
                          docx=False if single else bool(getattr(args, "docx", False)),
                          md_only=md_only, pdf_only=pdf_only, docx_only=docx_only)


def _cmd_fetch(args) -> int:
    from .library import date_windows
    ranges = date_windows(args.ranges)
    if args.limit is not None and args.limit < 0:
        raise RuntimeError("--limit 不能为负数")
    if args.workers < 1 or min(args.pause_every,args.pause_seconds,args.delay) < 0:
        raise RuntimeError("并发至少为 1，延时及暂停参数需非负。")
    accounts = db.list_accounts()
    known = {a["biz"]:a for a in accounts}
    queue = list(known) if args.all_accounts else list(dict.fromkeys(args.biz or list(known)[:1]))
    if not queue:
        raise RuntimeError("当前资料库没有公众号，请先导入链接清单。")
    unknown = [b for b in queue if b not in known]
    if unknown:
        raise RuntimeError("找不到指定账号，请用 status 核对 biz。")
    if ranges:
        print("按北京时间筛选，未标明发布日期的链接不进入本轮。")
    for i,biz in enumerate(queue,1):
        eligible = db.articles_to_fetch(biz, None, args.retry_failed)
        prefix = f"[{i}/{len(queue)}] {known[biz]['name'] or biz}"
        if not ranges:
            plan = eligible
        else:
            plan = db.articles_to_fetch(biz, None, args.retry_failed, ranges)
            prefix += f"　日期未知 {sum(not a.get('publish_ts') for a in eligible)}"
        print(f"{prefix}　待处理 {len(eligible)}，本次计划 {len(plan[:args.limit])} 篇")
        if args.plan or not plan:
            continue
        stats = pipeline.fetch_articles(
            biz=biz, limit=args.limit, delay=args.delay, pause_every=args.pause_every,
            pause_seconds=args.pause_seconds, opts=_opts_from_args(args), retry_failed=args.retry_failed,
            workers=args.workers, ranges=ranges)
        print(f"本次结果：完成 {stats['done']}，不可访问 {stats['deleted']}，跳过 {stats['skipped']}，失败 {stats['failed']}")
        if stats["blocked"] or stats["stopped"]:
            print("队列已暂停，剩余公众号未启动。")
            return 2
    return 0


def _cmd_fetch_url(args) -> int:
    url = (args.url or "").strip()
    if not url.startswith("http"):
        print("请提供 http(s) 开头的文章链接")
        return 1
    opts = _opts_from_args(args)
    client = pipeline.make_client()
    try:
        html = pipeline.fetch_html(client, url)
        res = pipeline.archive_article(client, html, url, opts=opts)
    except ArticleError as exc:
        print(f"失败：{exc.message}")
        return 1
    finally:
        client.close()
    print(f"已归档：{res.dir}")
    print(f"标题：{res.title}")
    if opts.md_only:
        print("纯 Markdown 模式：未下载图片")
    elif opts.pdf_only:
        print("纯 PDF 模式：只保留 PDF 文件")
    elif opts.docx_only:
        print("纯 Word 模式：只保留 .docx 文件")
    else:
        print(f"公众号：{res.account_name or '（未知）'}｜图片：{res.images_ok}/{res.images_total}")
    for w in res.warnings:
        print("提示：" + w)
    return 0


def _cmd_import(args) -> int:
    from . import importer
    res = importer.import_links(args.file)
    if res.get("bizs"):
        print("涉及公众号 __biz：" + "、".join(res["bizs"]))
    print("下一步：`wxarch status` 看进度；`wxarch fetch --limit 10` 先抓 10 篇试跑")
    return 0


def _cmd_probe(args) -> int:
    """不落盘，只解析一篇文章链接：拿标题、公众号名、__biz 等。"""
    import json as _json
    url = (args.url or "").strip()
    if not url.startswith("http"):
        print("请提供 http(s) 开头的文章链接")
        return 1
    client = pipeline.make_client()
    try:
        html = pipeline.fetch_html(client, url)
        parsed = extract_article(html, url)
    except ArticleError as exc:
        print(f"失败：{exc.message}")
        return 1
    finally:
        client.close()
    ref = parsed.ref
    info = {
        "title": parsed.title, "account": parsed.account_name, "gh_id": parsed.gh_id,
        "biz": ref.biz if ref else "", "mid": ref.mid if ref else "",
        "idx": ref.idx if ref else "", "sn": ref.sn if ref else "",
        "publish_ts": parsed.publish_ts, "publish_time": convert.fmt_time(parsed.publish_ts),
        "author": parsed.author, "digest": parsed.digest, "url": url,
    }
    if args.json:
        print(_json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(f"标题：{info['title']}")
        print(f"公众号：{info['account'] or '（未知）'}")
        print(f"biz：{info['biz'] or '（未解析出，可能不是公众号文章）'}")
        print(f"发布时间：{info['publish_time'] or '（未知）'}｜mid={info['mid']} idx={info['idx']}")
    return 0


def _cmd_status(args) -> int:
    accounts = db.list_accounts()
    if args.biz:
        accounts = [a for a in accounts if a["biz"] == args.biz]
    if not accounts:
        print("暂无数据。")
        return 0
    for a in accounts:
        st = db.stats(a["biz"])
        bs = "，".join(f"{k} {v}" for k, v in sorted(st["by_status"].items())) or "无文章"
        name = a.get("name") or "（未抓到名称）"
        prog = "已翻到底" if a.get("list_done") else f"列表 offset={a.get('list_offset')}"
        print(f"{name}  biz={a['biz']}")
        print(f"  文章 {st['total']} 篇（{bs}）｜{prog}｜目录 {a.get('dir') or '-'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wxarch",
        description="微信公众号文章归档、跨账号检索、完整性核对与本地导出。",
    )
    p.add_argument("--version", action="version", version=f"wxarch {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("capture", help="启动本地抓包，从电脑版微信中截获 getmsg 凭证与文章列表")
    sp.add_argument("--port", type=int, default=8899)
    sp.add_argument("--no-proxy", action="store_true", help="不自动切换系统代理")
    sp.add_argument("--once", action="store_true", help="抓到第一份凭证后自动退出（最常用）")
    sp.add_argument("--duration", type=float, default=0, help="N 秒后自动退出（0=不限时）")
    sp.add_argument("--upstream", default="", help="上游代理，如 http://127.0.0.1:7897")
    sp.set_defaults(func=_cmd_capture)

    sp = sub.add_parser("cert", help="打印/安装 mitmproxy 根证书")
    sp.add_argument("--install", action="store_true", help="导入当前用户根证书库（Windows 会弹确认）")
    sp.set_defaults(func=_cmd_cert)

    sp = sub.add_parser("proxy", help="系统代理开关：on / off / status（Windows）")
    sp.add_argument("action", choices=["on", "off", "status"])
    sp.add_argument("--port", type=int, default=8899)
    sp.set_defaults(func=_cmd_proxy)

    sp = sub.add_parser("creds", help="管理抓到的凭证：list / set --url <粘贴的 getmsg 请求>")
    csub = sp.add_subparsers(dest="creds_cmd", required=True)
    c1 = csub.add_parser("list", help="查看已保存的凭证")
    c1.set_defaults(func=_cmd_creds)
    c2 = csub.add_parser("set", help="从抓包工具里复制来的 getmsg 请求 URL 导入凭证")
    c2.add_argument("--url", required=True)
    c2.set_defaults(func=_cmd_creds)

    sp = sub.add_parser("list", help="用凭证翻页拉取公众号的文章列表（可中断续翻）")
    sp.add_argument("--biz", default=None, help="公众号 __biz；不填用最近一次凭证的号")
    sp.add_argument("--max-pages", type=int, default=5, help="本次最多翻几页（每页约 10 篇），默认 5")
    sp.add_argument("--delay", type=float, default=4.0, help="页间基础间隔秒数，默认 4")
    sp.add_argument("--restart", action="store_true", help="忽略已保存的 offset，从最新文章重新扫")
    sp.set_defaults(func=_cmd_list)

    sp = sub.add_parser("fetch", help="下载 status=new 的文章并导出 HTML/Markdown（可中断续抓）")
    scope = sp.add_mutually_exclusive_group()
    scope.add_argument("--biz", action="append", help="已入库的账号，可重复，按指定顺序执行")
    scope.add_argument("--all-accounts", action="store_true",help="依次处理所有已入库的账号")
    sp.add_argument("--range", dest="ranges", action="append", help="已知发布日期区间 YYYY-MM-DD:YYYY-MM-DD，可重复")
    sp.add_argument("--plan",action="store_true",help="仅预览已有清单的任务范围，不发起下载")
    sp.add_argument("--limit", type=int, default=None, help="每个账号本次最多下载几篇")
    sp.add_argument("--delay", type=float, default=2.5, help="每篇基础间隔秒数，默认 2.5")
    sp.add_argument("--pause-every", type=int, default=50, help="每 N 篇长暂停一次，默认 50")
    sp.add_argument("--pause-seconds", type=float, default=60.0, help="长暂停秒数，默认 60")
    sp.add_argument("--pdf", action="store_true", help="额外生成 index.pdf（用本机 Edge/Chrome）")
    sp.add_argument("--docx", action="store_true", help="额外生成 index.docx（需已安装 pandoc）")
    sp.add_argument("--md-only", action="store_true", help="纯 Markdown：只写一个 .md（平铺在公众号目录），不下载图片、不写 HTML/meta")
    sp.add_argument("--pdf-only", action="store_true", help="纯 PDF：每篇只写一个平铺的 .pdf（图片内嵌），不保留 HTML/MD/图片/原始页面")
    sp.add_argument("--docx-only", action="store_true", help="纯 Word：每篇只写一个平铺的 .docx（图片内嵌，需 pandoc 或 pip install pypandoc-binary）")
    sp.add_argument("--workers", type=int, default=1, help="并发抓取线程数，默认 1；网络好可试 2~4")
    sp.add_argument("--no-raw", action="store_true", help="不保存 raw.html 原始页面")
    sp.add_argument("--retry-failed", action="store_true", help="把之前 failed 的文章也重新排队")
    sp.set_defaults(func=_cmd_fetch)

    sp = sub.add_parser("import", help="导入文章清单（TXT / JSON / CSV / TSV / XLSX / JSONL / 旧下载记录）")
    sp.add_argument("file", help="文件路径")
    sp.set_defaults(func=_cmd_import)

    sp = sub.add_parser("fetch-url", help="不用凭证，直接下载单篇公开文章")
    sp.add_argument("url")
    sp.add_argument("--md-only", action="store_true", help="纯 Markdown：只写 .md，不下载图片")
    sp.add_argument("--pdf-only", action="store_true", help="纯 PDF：只写 .pdf（图片内嵌）")
    sp.add_argument("--docx-only", action="store_true", help="纯 Word：只写 .docx（图片内嵌）")
    sp.add_argument("--pdf", action="store_true")
    sp.add_argument("--docx", action="store_true")
    sp.add_argument("--no-raw", action="store_true")
    sp.set_defaults(func=_cmd_fetch_url)

    sp = sub.add_parser("probe", help="只解析一篇文章链接（标题/公众号名/__biz/时间），不下载不落盘")
    sp.add_argument("url")
    sp.add_argument("--json", action="store_true", help="输出 JSON")
    sp.set_defaults(func=_cmd_probe)

    sp = sub.add_parser("status", help="查看已入库的公众号与文章进度")
    sp.add_argument("--biz", default=None)
    sp.set_defaults(func=_cmd_status)
    from . import reports, metrics
    reports.register(sub)
    metrics.register(sub)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\n已中断")
        return 130
    except RuntimeError as exc:
        print(f"错误：{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
