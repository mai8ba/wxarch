"""免登录合集通道：从一篇文章提取 album_id，翻合集拿全量文章清单。

这是 macOS（其实任何平台）上最省事的整号列表来源：
- 公众号文章页里带 album_id（合集 ID）；
- /mp/appmsgalbum?action=getalbum 接口免登录、免凭证，只要 UA + Referer；
- 用 begin_msgid + begin_itemidx 游标翻页，返回带 __biz/mid/idx/sn 的长链。

局限：只能拿到作者整理进「合集/专辑」的文章，未入合集的文章拿不到；一个号可能有多个合集，
本模块会尽量从文章页里发现全部 album_id。覆盖率可能低于微信读书/凭证通道，但零前置条件。

安全边界：默认只读，生成 links 文件；--apply 才写 wxarch 数据库。不登录、不碰凭证。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

from . import config, importer, pipeline
from .extract import ArticleError

ALBUM_API = "https://mp.weixin.qq.com/mp/appmsgalbum"
_RE_ALBUM = re.compile(r"""album_id["']?\s*[:=]\s*["']?(\d{10,25})""")


def make_client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": config.BROWSER_UA}, timeout=20.0, follow_redirects=True)


def discover_albums(client: httpx.Client, article_url: str, log=print) -> list[str]:
    """从一篇文章页里提取所有 album_id。"""
    try:
        html = pipeline.fetch_html(client, article_url)
    except ArticleError as exc:
        raise RuntimeError(f"读取文章页失败：{exc.message}")
    ids = sorted(set(_RE_ALBUM.findall(html)))
    log(f"文章页发现 {len(ids)} 个合集：{', '.join(ids) or '无'}")
    return ids


def fetch_album(client: httpx.Client, biz: str, album_id: str, count: int = 10,
                max_pages: int = 500, delay: float = 0.3, log=print) -> tuple[list[dict], dict]:
    """翻一个合集，返回 [{url,title,biz,mid,idx,publish_ts}, ...] 和统计。"""
    items: list[dict] = []
    seen: set[str] = set()
    begin_msgid = ""
    begin_itemidx = ""
    stats = {"album": album_id, "pages": 0, "raw": 0, "new": 0, "article_count": "?"}
    headers = {"Referer": "https://mp.weixin.qq.com/"}
    for _ in range(max_pages):
        params = {
            "action": "getalbum", "__biz": biz, "album_id": album_id,
            "count": str(count), "f": "json", "scene": "126", "subscene": "0",
        }
        if begin_msgid:
            params["begin_msgid"] = begin_msgid
            params["begin_itemidx"] = begin_itemidx
        try:
            r = client.get(ALBUM_API, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"合集请求失败：{exc}")
        if r.status_code != 200:
            raise RuntimeError(f"合集接口返回 HTTP {r.status_code}")
        try:
            resp = json.loads(r.text).get("getalbum_resp", {})
        except ValueError:
            raise RuntimeError(f"合集接口返回非 JSON：{r.text[:100]}")
        base = resp.get("base_info") or {}
        stats["article_count"] = str(base.get("article_count") or "?")
        batch = resp.get("article_list") or []
        stats["pages"] += 1
        if not batch:
            break
        for a in batch:
            if not isinstance(a, dict):
                continue
            stats["raw"] += 1
            url = str(a.get("url") or "").strip()
            if not url:
                continue
            q = parse_qs(urlparse(url).query)
            biz_v = (q.get("__biz") or [biz])[0]
            mid = (q.get("mid") or [""])[0]
            idx = (q.get("idx") or ["1"])[0]
            if not mid or mid in seen:
                continue
            seen.add(mid)
            try:
                ts = int(a.get("create_time") or 0)
            except (TypeError, ValueError):
                ts = 0
            items.append({
                "biz": biz_v, "mid": mid, "idx": idx,
                "title": str(a.get("title") or "").strip(),
                "publish_ts": ts, "url": url,
            })
            stats["new"] += 1
        last = batch[-1]
        next_msgid = str(last.get("msgid") or "")
        next_itemidx = str(last.get("itemidx") or "")
        if not next_msgid or next_msgid == begin_msgid:
            break
        begin_msgid, begin_itemidx = next_msgid, next_itemidx
        if delay > 0:
            time.sleep(delay)
    return items, stats


def collect(article_url: str, biz: str | None, delay: float = 0.3,
            log=print) -> tuple[list[dict], dict]:
    """主流程：发现合集 → 翻完 → 汇总去重。"""
    client = make_client()
    try:
        albums = discover_albums(client, article_url, log=log)
        if not albums:
            raise RuntimeError("文章页里没有发现合集（album_id）。这篇文章可能不属于任何合集，请换一篇该号文章试试。")
        all_items: list[dict] = []
        seen: set[tuple[str, str, str]] = set()
        per_album = []
        for aid in albums:
            items, stats = fetch_album(client, biz or "", aid, delay=delay, log=log)
            log(f"  合集 {aid}：{stats['new']} 篇（标称 {stats['article_count']}，{stats['pages']} 页）")
            for it in items:
                key = (it["biz"], it["mid"], it["idx"])
                if key in seen:
                    continue
                seen.add(key)
                all_items.append(it)
            per_album.append(stats)
        return all_items, {"albums": len(albums), "articles": len(all_items), "per_album": per_album}
    finally:
        client.close()


def write_links_file(items: list[dict], out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({"articles": items}, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def run(article_url: str, biz: str | None, out: str | None, apply: bool,
        delay: float, log=print) -> int:
    if not article_url.startswith("http"):
        print("请提供 http(s) 开头的文章链接")
        return 1
    try:
        items, stats = collect(article_url, biz, delay=delay, log=log)
    except RuntimeError as exc:
        print(f"失败：{exc}")
        return 1
    out_path = Path(out).expanduser() if out else (config.ROOT / "album_links.json")
    write_links_file(items, out_path)
    print(f"\n合集通道：{stats['albums']} 个合集，共 {stats['articles']} 篇 → {out_path}")
    if not items:
        print("没有拿到文章，未写入。")
        return 1
    if not apply:
        print("[只读] 未写入数据库。确认后加 --apply 导入：")
        print(f"  python -m wxarch import-album \"{article_url}\" --apply")
        print("  或：python -m wxarch import " + str(out_path))
        return 0
    res = importer.import_links(str(out_path))
    if res.get("bizs"):
        print("涉及公众号 __biz：" + "、".join(res["bizs"]))
    print("下一步：`wxarch fetch --biz <biz> --md-only` 抓正文。")
    return 0
