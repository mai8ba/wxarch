"""macOS 全量抓取桥：用真实微信凭证调 /mp/author 拉整号文章列表。

原理（来自 dingaiminGIT/wechat-article-batch-downloader 与实证资料）：
  微信 4.x 的公众号「作者页」接口 /mp/author?action=get_articles 支持用
  author_id + from_article_id 游标分页拿到整号文章，只要有一套有效凭证：
    author_id, appmsg_token, uin, key, pass_ticket, cookie, __biz
  这些凭证只有「在真实微信里打开该号一篇文章」时才在文章页上下文里生成，
  纯 HTTP 抓不到。所以本模块不负责「偷凭证」，只负责：
    1) 从一个凭证文件（mp.json，dingaiminGIT 应用导出的格式）或用户粘贴的 JSON 读取凭证；
    2) 用凭证分页拉全量文章；
    3) 生成 importer 能读的长链清单（默认只读，--apply 才写库）。

安全边界：
- 默认只读；--apply 才写 wxarch 数据库。
- 凭证文件只读、不上传；本地处理。
- 不装证书、不改系统代理；这些由用户自己的微信/工具负责。
- 请求带节流（--delay），失败自动降速；凭证过期给出明确指引，不硬重试。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

from . import config, importer
from .urls import ArticleRef, canonical_url

AUTHOR_URL = "https://mp.weixin.qq.com/mp/author"
MAC_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36")
CRED_KEYS = ("author_id", "appmsg_token", "uin", "key", "pass_ticket", "cookie", "biz")


def load_credentials(path: str | None) -> list[dict]:
    """从 JSON 文件读凭证。兼容三种形状：单个 dict、list、dingaiminGIT 的 mp.json（biz→对象）。"""
    if not path:
        return []
    p = Path(path).expanduser()
    if not p.exists():
        raise RuntimeError(f"凭证文件不存在：{p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"读取凭证文件失败：{exc}")
    out: list[dict] = []
    if isinstance(data, dict):
        # mp.json: {"<biz>": {...}, ...} 或单个凭证对象
        if any(k in data for k in CRED_KEYS):
            out.append(dict(data))
        else:
            for biz, v in data.items():
                if isinstance(v, dict):
                    d = dict(v)
                    d.setdefault("biz", biz)
                    out.append(d)
    elif isinstance(data, list):
        out = [dict(x) for x in data if isinstance(x, dict)]
    return out


def _normalize(cred: dict) -> dict:
    """统一字段名：biz/__biz、author_id/authorId/user_name。"""
    d = dict(cred)
    d["biz"] = str(d.get("biz") or d.get("__biz") or "").strip()
    d["author_id"] = str(d.get("author_id") or d.get("authorId") or d.get("user_name") or "").strip()
    for k in ("appmsg_token", "uin", "key", "pass_ticket", "cookie"):
        d[k] = str(d.get(k) or "").strip()
    return d


def validate(cred: dict) -> tuple[bool, str]:
    d = _normalize(cred)
    missing = [k for k in ("biz", "author_id") if not d.get(k)]
    if missing:
        return False, "缺少字段：" + "、".join(missing)
    # cookie 可由 uin/key/pass_ticket 通过 /mp/author?action=show 换取（fetch_cookie）
    if not d.get("cookie") and not (d.get("uin") and d.get("key") and d.get("pass_ticket")):
        return False, "缺少字段：cookie（或 uin/key/pass_ticket 以便自动换取）"
    return True, ""


def fetch_cookie(d: dict, timeout: float = 15.0, client: httpx.Client | None = None) -> str:
    """用 uin/key/pass_ticket 调 /mp/author?action=show 换取 Set-Cookie（对应 client.go 的 fetchCookie）。"""
    q = {
        "action": "show", "__biz": d["biz"], "idx": "1", "scene": "142", "rscene": "128",
        "uin": d["uin"], "key": d["key"], "devicetype": "UnifiedPCMac",
        "version": "f2640619", "lang": "zh_CN", "ascene": "1", "acctmode": "0",
        "pass_ticket": d["pass_ticket"], "countrycode": "CN",
    }
    url = AUTHOR_URL + "?" + urlencode({k: v for k, v in q.items() if v})
    own = client is None
    client = client or httpx.Client(headers={"User-Agent": MAC_UA}, timeout=timeout, follow_redirects=True)
    try:
        r = client.get(url, headers={"User-Agent": MAC_UA})
        parts: list[str] = []
        try:
            for c in r.cookies.jar:
                parts.append(f"{c.name}={c.value}")
        except Exception:
            pass
        if not parts:
            for raw in r.headers.get_list("set-cookie"):
                kv = raw.split(";", 1)[0].strip()
                if kv:
                    parts.append(kv)
        return "; ".join(parts)
    finally:
        if own:
            client.close()


def _referer(d: dict) -> str:
    q = {
        "action": "show", "__biz": d["biz"], "idx": "1",
        "author_id": d["author_id"], "scene": "142", "rscene": "128",
        "uin": d["uin"], "key": d["key"], "devicetype": "UnifiedPCMac",
        "version": "f2640619", "lang": "zh_CN", "ascene": "1",
        "acctmode": "0", "pass_ticket": d["pass_ticket"], "countrycode": "CN",
    }
    return AUTHOR_URL + "?" + urlencode({k: v for k, v in q.items() if v})


def _page_url(d: dict, from_article_id: str) -> str:
    q = {
        "action": "get_articles", "author_id": d["author_id"], "scene": "142",
        "limit": "30", "version": "undefined", "appmsg_token": d["appmsg_token"],
        "x5": "0", "f": "json", "user_article_role": "0",
    }
    if from_article_id:
        q["from_article_id"] = from_article_id
    return AUTHOR_URL + "?" + urlencode(q)


def fetch_history(cred: dict, delay: float = 0.8, max_pages: int = 2000,
                  timeout: float = 15.0, client: httpx.Client | None = None,
                  log=print) -> tuple[list[dict], dict]:
    """用凭证分页拉整号文章。返回 (articles, stats)。"""
    d = _normalize(cred)
    ok, why = validate(d)
    if not ok:
        raise RuntimeError(why)
    own = client is None
    client = client or httpx.Client(headers={"User-Agent": MAC_UA}, timeout=timeout)
    if not d["cookie"]:
        try:
            new_cookie = fetch_cookie(d, timeout=timeout, client=client)
        except Exception as exc:
            raise RuntimeError(f"自动换取 cookie 失败：{exc}")
        if not new_cookie:
            raise RuntimeError("自动换取 cookie 失败：接口未返回 Set-Cookie")
        d["cookie"] = new_cookie
    headers = {
        "Cookie": d["cookie"],
        "Referer": _referer(d),
        "User-Agent": MAC_UA,
        "accept": "*/*",
        "accept-language": "zh-CN,zh;q=0.9",
        "x-requested-with": "XMLHttpRequest",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
    }
    articles: list[dict] = []
    seen: set[str] = set()
    from_article_id = ""
    refreshed = False
    stats = {"pages": 0, "raw": 0, "new": 0, "biz": d["biz"]}
    try:
        for page in range(max_pages):
            url = _page_url(d, from_article_id)
            try:
                r = client.get(url, headers=headers)
            except httpx.HTTPError as exc:
                raise RuntimeError(f"网络错误（第 {page+1} 页）：{exc}")
            if r.status_code != 200:
                raise RuntimeError(f"作者列表返回 HTTP {r.status_code}（第 {page+1} 页）")
            try:
                data = r.json()
            except ValueError:
                raise RuntimeError(f"作者列表返回非 JSON：{r.text[:120]}")
            ret = data.get("ret") or data.get("base_resp", {}).get("ret") or 0
            if ret == -3:
                if not refreshed:
                    refreshed = True
                    try:
                        nc = fetch_cookie(d, timeout=timeout, client=client)
                    except Exception:
                        nc = ""
                    if nc:
                        d["cookie"] = nc
                        headers["Cookie"] = nc
                        log("  cookie 已刷新，重试当前页")
                        continue
                raise RuntimeError("凭证已过期（ret=-3）。请在真实微信里重新打开该号一篇文章，更新凭证后重试。")
            if ret != 0:
                raise RuntimeError(f"作者列表返回错误 {ret}：{data.get('errmsg', '')}")
            batch = data.get("articles") or []
            stats["pages"] += 1
            if not batch:
                break
            for it in batch:
                stats["raw"] += 1
                mid = str(it.get("mid") or "").strip()
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                title = str(it.get("title") or "").strip()
                ts = int(it.get("publish_time") or it.get("PublishTime") or 0)
                # 优先用接口给的 url；没有就按 biz+mid+idx 造长链（idx 默认 1）
                link = str(it.get("url") or "").strip()
                if not link or "__biz" not in link:
                    link = canonical_url(ArticleRef(biz=d["biz"], mid=mid, idx="1", sn=""))
                articles.append({
                    "biz": d["biz"], "mid": mid, "idx": "1", "title": title,
                    "publish_ts": ts, "url": link,
                })
                stats["new"] += 1
            nxt = str(batch[-1].get("mid") or "").strip()
            if not nxt or nxt == from_article_id:
                break
            from_article_id = nxt
            if page % 10 == 0:
                log(f"  第 {page+1} 页，累计 {stats['new']} 篇")
            if delay > 0:
                time.sleep(delay)
    finally:
        if own:
            client.close()
    return articles, stats


def write_links_file(items: list[dict], out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({"articles": items}, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def run(cred_file: str | None, out: str | None, apply: bool, delay: float,
        max_pages: int, log=print) -> int:
    if not cred_file:
        print("请提供凭证文件：--cred <mp.json 或其他凭证 JSON>")
        print("凭证怎么来：在真实微信（Mac）里打开目标公众号任意一篇文章，")
        print("  用 dingaiminGIT 的 Mac 应用连接后导出 mp.json；或按页面上下文手动整理成 JSON。")
        return 1
    try:
        creds = load_credentials(cred_file)
    except RuntimeError as exc:
        print(f"失败：{exc}")
        return 1
    if not creds:
        print("凭证文件里没有可用的凭证对象。")
        return 1

    all_items: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for i, cred in enumerate(creds, 1):
        d = _normalize(cred)
        ok, why = validate(d)
        if not ok:
            print(f"跳过第 {i} 个凭证：{why}")
            continue
        log(f"凭证 {i}/{len(creds)}：biz={d['biz']}")
        try:
            arts, stats = fetch_history(cred, delay=delay, max_pages=max_pages, log=log)
        except RuntimeError as exc:
            print(f"  拉取失败：{exc}")
            continue
        log(f"  拉到 {stats['new']} 篇（{stats['pages']} 页）")
        for a in arts:
            key = (a["biz"], a["mid"])
            if key in seen:
                continue
            seen.add(key)
            all_items.append(a)

    if not all_items:
        print("没有拉到任何文章，未写入。")
        return 1
    out_path = Path(out).expanduser() if out else (config.ROOT / "macfull_links.json")
    write_links_file(all_items, out_path)
    print(f"\n清单：{len(all_items)} 篇 → {out_path}")
    if not apply:
        print("[只读] 未写入数据库。确认后加 --apply 导入：")
        print(f"  python -m wxarch import-macfull --cred {cred_file} --apply")
        print("  或：python -m wxarch import " + str(out_path))
        return 0
    res = importer.import_links(str(out_path))
    if res.get("bizs"):
        print("涉及公众号 __biz：" + "、".join(res["bizs"]))
    print("下一步：`wxarch status`；`wxarch fetch --biz <biz> --md-only` 抓正文。")
    return 0
