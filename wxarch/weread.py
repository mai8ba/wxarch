"""macOS 微信读书通道：把公众号全量文章清单接进 wxarch。

背景
----
Windows 上 wxarch 靠 harvest_mem.py 从微信进程内存里扫全量文章链接；Mac 上这条路
不可用（微信 4.2+ 的公众号列表请求不走系统代理，capture 抓不到）。

本模块复用本机已登录的 weread-mp-fetcher（微信读书网页版）拿到「全量文章短链清单」，
再把短链解析成带 __biz/mid/idx/sn 的长链，最后交给 importer 入库。这样 Mac 上也能
走「给一个公众号 → 拿全量清单 → fetch --md-only」的完整链路。

安全边界
--------
- 默认只读：只抓取并解析链接、写出 links.txt，不写 wxarch 数据库。
- 只有显式 --apply 才调用 importer 写库。
- 不读取、不修改微信读书 cookie，也不改系统代理/证书；这些都由 weread 工具自己管理。
- weread 工具的抓取频率由它自己的 config.json 闸门控制，本模块不绕过。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import config, importer
from .extract import ArticleError
from .pipeline import fetch_html, make_client
from .urls import ArticleRef, canonical_url, ref_from_page

# weread-mp-fetcher 默认安装位置，可用 WEREAD_TOOL_DIR 覆盖
DEFAULT_WEREAD_DIR = Path.home() / ".weread-mp-fetcher" / "tool"


def tool_dir() -> Path:
    return Path(os.environ.get("WEREAD_TOOL_DIR") or DEFAULT_WEREAD_DIR).expanduser()


def _node_bin() -> str:
    """优先用工作区软链 node，其次 PATH 里的 node。"""
    local = Path.home() / ".local" / "bin" / "node"
    if local.exists():
        return str(local)
    return "node"


def check_env() -> tuple[bool, str]:
    """检查前置条件：node、weread 工具、config。返回 (是否就绪, 说明)。"""
    td = tool_dir()
    entry = td / "bin" / "weread.mjs"
    if not entry.exists():
        return False, (
            f"找不到微信读书抓取工具：{entry}\n"
            "  请先安装 weread-mp-fetcher，或用 WEREAD_TOOL_DIR 指定它的 tool 目录。"
        )
    cfg = td / "config.json"
    if not cfg.exists():
        return False, f"工具还没配置：{cfg} 不存在。请先按 weread 工具的 README 配置并登录。"
    try:
        conf = json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, f"读取 {cfg} 失败：{exc}"
    accounts = conf.get("accounts") or []
    if not accounts:
        return False, "weread 配置里还没有账号（accounts 为空）。先跑 `node bin/weread.mjs --shelf` 添加。"
    return True, f"就绪：{len(accounts)} 个公众号已配置；node={_node_bin()}"


def _run_weread(args: list[str], timeout: int = 300) -> tuple[int, str, str]:
    td = tool_dir()
    cmd = [_node_bin(), str(td / "bin" / "weread.mjs"), *args]
    proc = subprocess.run(cmd, cwd=str(td), capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


def probe() -> int:
    """免费探针：检查 Chrome 调试端口和登录态，不消耗抓取额度。"""
    ok, msg = check_env()
    if not ok:
        print(msg)
        return 1
    print("前置检查：" + msg)
    print("\n正在探测微信读书登录态（免费，不抓文章）……")
    code, out, err = _run_weread(["--probe"], timeout=60)
    if out.strip():
        print(out.strip())
    if err.strip():
        print(err.strip(), file=sys.stderr)
    if code != 0:
        print("\n探测失败。多半是 Chrome 没开调试端口：")
        print('  用专用 profile 启动 Chrome：')
        print('  open -na "Google Chrome" --args --remote-debugging-port=9333 '
              '--user-data-dir="$HOME/.weread-mp-fetcher/chrome-profile"')
        print("  然后在那个窗口里扫码登录微信读书，再重跑本命令。")
        return 1
    return 0


def _extract_items(result: dict) -> list[dict]:
    """从 weread JSON 结果里摊平所有文章条目 {t,title,url}。"""
    items: list[dict] = []
    for src in result.get("sources") or []:
        if src.get("err"):
            continue
        for it in src.get("items") or []:
            url = str(it.get("url") or "").strip()
            title = str(it.get("title") or "").strip()
            if not url or not title:
                continue
            try:
                ts = int(it.get("t") or 0)
            except (TypeError, ValueError):
                ts = 0
            items.append({"url": url, "title": title, "t": ts,
                          "account": src.get("name") or ""})
    return items


def _resolve_short_link(client, url: str, timeout: float) -> ArticleRef | None:
    """抓短链页面，从页面内嵌 JS 变量里取 __biz/mid/idx/sn。"""
    try:
        html = fetch_html(client, url, timeout=timeout)
    except ArticleError:
        return None
    return ref_from_page(html)


def collect(pages: int, resolve_timeout: float, resolve: bool = True,
            log=print) -> tuple[list[dict], dict]:
    """抓清单并（可选）把短链解析成长链。

    返回 (items, stats)。items 每项含 canonical 长链、title、publish_ts、biz/mid/idx/sn。
    """
    ok, msg = check_env()
    if not ok:
        raise RuntimeError(msg)
    log("拉取微信读书文章清单（频率由 weread 工具自己的闸门控制）……")
    code, out, err = _run_weread(["--format", "json", "--pages", str(pages)], timeout=max(300, pages * 60))
    if code != 0:
        detail = (err or out or "").strip()
        raise RuntimeError(f"weread 抓取失败（退出码 {code}）：{detail[:500]}")
    try:
        result = json.loads(out)
    except ValueError as exc:
        raise RuntimeError(f"weread 输出不是合法 JSON：{exc}\n前 200 字：{out[:200]}")

    raw_items = _extract_items(result)
    stats = {"raw": len(raw_items), "resolved": 0, "unresolved": 0,
             "short": 0, "failed": 0, "accounts": []}
    stats["accounts"] = sorted({it["account"] for it in raw_items if it["account"]})

    client = make_client()
    resolved_items: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    try:
        for i, it in enumerate(raw_items, 1):
            url = it["url"]
            ref = None
            if "/s/" in url and resolve:
                stats["short"] += 1
                ref = _resolve_short_link(client, url, resolve_timeout)
                if ref is None:
                    stats["failed"] += 1
                    continue
            else:
                from .urls import parse_article_url
                ref = parse_article_url(url)
            if ref is None:
                stats["unresolved"] += 1
                continue
            key = (ref.biz, ref.mid, ref.idx)
            if key in seen:
                continue
            seen.add(key)
            stats["resolved"] += 1
            resolved_items.append({
                "biz": ref.biz, "mid": ref.mid, "idx": ref.idx, "sn": ref.sn,
                "title": it["title"], "publish_ts": it["t"],
                "url": canonical_url(ref),  # 长链，带 __biz/mid/idx/sn
            })
            if i % 20 == 0:
                log(f"  已处理 {i}/{len(raw_items)}，可用 {stats['resolved']} 条")
    finally:
        client.close()
    return resolved_items, stats


def write_links_file(items: list[dict], out_path: Path) -> Path:
    """写成 importer 能读的 JSON 清单（带完整字段，最稳）。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"articles": items}
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def run(pages: int, out: str | None, apply: bool, resolve_timeout: float,
        no_resolve: bool) -> int:
    """命令入口。默认只生成 links 文件；--apply 才导入数据库。"""
    ok, msg = check_env()
    if not ok:
        print(msg)
        return 1
    print("前置检查：" + msg)
    try:
        items, stats = collect(pages, resolve_timeout, resolve=not no_resolve)
    except RuntimeError as exc:
        print(f"失败：{exc}")
        return 1

    out_path = Path(out).expanduser() if out else (config.ROOT / "weread_links.json")
    out_path = write_links_file(items, out_path)

    print(f"\n清单统计：原始 {stats['raw']} 条 → 可用 {stats['resolved']} 条"
          f"（短链 {stats['short']}，解析失败 {stats['failed']}，短链/无效 {stats['unresolved']}）")
    if stats["accounts"]:
        print("公众号：" + "、".join(stats["accounts"]))
    print(f"清单文件：{out_path}")
    if not items:
        print("没有可用文章，未做任何写入。")
        return 1

    if not apply:
        print("\n[只读] 未写入数据库。确认无误后加 --apply 导入：")
        print(f"  python -m wxarch import-weread --pages {pages} --apply --out {out_path}")
        print("  也可以直接：python -m wxarch import " + str(out_path))
        return 0

    print("\n写入数据库……")
    res = importer.import_links(str(out_path))
    if res.get("bizs"):
        print("涉及公众号 __biz：" + "、".join(res["bizs"]))
    print("下一步：`wxarch status` 看进度；`wxarch fetch --biz <biz> --md-only` 抓正文。")
    return 0
