"""调用公众号主页的 getmsg 接口翻页拉取文章列表。"""
from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass
from typing import Callable

import httpx

from . import config, db
from .urls import clean_url, parse_article_url


class WeChatError(Exception):
    def __init__(self, ret: int, errmsg: str = ""):
        super().__init__(f"ret={ret} {errmsg}".strip())
        self.ret = ret
        self.errmsg = errmsg


class FreqControl(WeChatError):
    """ret=200013：请求过于频繁，需要等待后重试。"""


@dataclass
class GetmsgPage:
    items: list[dict]
    skipped: int
    next_offset: int
    can_continue: bool
    msg_count: int


def make_client() -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": config.WECHAT_UA, "Referer": "https://mp.weixin.qq.com/"},
        timeout=httpx.Timeout(25.0, connect=15.0),
        follow_redirects=True,
        trust_env=False,
    )


def parse_getmsg(payload: dict) -> GetmsgPage:
    """解析 getmsg 的一页 JSON。兼容 general_msg_list 为字符串或对象。"""
    try:
        ret = int(payload.get("ret", -1))
    except (TypeError, ValueError):
        ret = -1
    errmsg = str(payload.get("errmsg") or "")
    if ret == 200013:
        raise FreqControl(ret, errmsg or "请求过于频繁")
    if ret != 0:
        raise WeChatError(ret, errmsg)

    gml = payload.get("general_msg_list") or "{}"
    if isinstance(gml, str):
        try:
            gml = json.loads(gml)
        except json.JSONDecodeError:
            gml = {}

    items: list[dict] = []
    skipped = 0
    for entry in (gml.get("list") or []) if isinstance(gml, dict) else []:
        comm = entry.get("comm_msg_info") or {}
        try:
            ts = int(comm.get("datetime") or 0)
        except (TypeError, ValueError):
            ts = 0
        ext = entry.get("app_msg_ext_info")
        if not ext:
            # 图片消息（mpri_msg_ext_info）等暂不解析正文，计入跳过
            if entry.get("mpri_msg_ext_info") is not None:
                skipped += 1
            continue
        for it in [ext] + list(ext.get("multi_app_msg_item_list") or []):
            url = clean_url(it.get("content_url") or "")
            ref = parse_article_url(url)
            if ref is None:
                skipped += 1
                continue
            items.append({
                "biz": ref.biz, "mid": ref.mid, "idx": ref.idx, "sn": ref.sn,
                "title": (it.get("title") or "").strip(),
                "digest": it.get("digest") or "",
                "url": url,
                "cover": it.get("cover") or "",
                "publish_ts": ts,
                "item_type": "article",
                "raw": json.dumps(entry, ensure_ascii=False),
                "status": "new",
            })
    try:
        next_offset = int(payload.get("next_offset") or 0)
    except (TypeError, ValueError):
        next_offset = 0
    return GetmsgPage(
        items=items, skipped=skipped, next_offset=next_offset,
        can_continue=bool(payload.get("can_msg_continue")),
        msg_count=int(payload.get("msg_count") or 0),
    )


def request_getmsg(client: httpx.Client, params: dict, offset: int, count: int = 10) -> GetmsgPage:
    """用抓到的参数请求一页历史消息；offset 用上一页返回的 next_offset。"""
    q = {str(k): str(v) for k, v in (params or {}).items()}
    q.update(action="getmsg", f="json", offset=str(offset), count=str(count), is_ok="1")
    q.setdefault("scene", "124")
    q.setdefault("x5", "0")
    try:
        r = client.get("https://mp.weixin.qq.com/mp/profile_ext", params=q)
    except httpx.HTTPError as exc:
        raise WeChatError(-1, f"网络错误：{exc}")
    if r.status_code != 200:
        raise WeChatError(-1, f"HTTP {r.status_code}")
    try:
        payload = r.json()
    except ValueError:
        text = r.text[:4000]
        if any(k in text for k in ("环境异常", "验证", "验证码")):
            raise WeChatError(-1, "接口返回验证页：凭证可能已过期或被风控")
        raise WeChatError(-1, "接口返回非 JSON（凭证可能已过期）")
    return parse_getmsg(payload)


def sync_list(biz: str | None = None, max_pages: int = 5, delay: float = 4.0,
              restart: bool = False, log: Callable[[str], None] = print) -> dict:
    """按账号持久化的 offset 继续翻页；每页结果立即入库。"""
    cred = db.latest_creds(biz)
    if not cred:
        raise RuntimeError(
            "没有可用凭证：先运行 `wxarch capture`，再在电脑版微信里打开目标公众号的主页或任意文章"
        )
    biz = cred["biz"]
    params = cred["params"]
    db.ensure_account(biz)
    acc = db.get_account(biz) or {}
    offset = 0 if restart else int(acc.get("list_offset") or 0)
    if restart:
        db.update_account(biz, list_offset=0, list_done=0)
    elif acc.get("list_done"):
        log("该公众号此前已翻到底。要检查新文章，加 --restart 从头扫描前几页。")
        return {"biz": biz, "pages": 0, "inserted": 0, "skipped": 0, "offset": offset, "done": True, "error": None}

    age_min = (time.time() - float(cred["captured_at"])) / 60.0
    if age_min > 30:
        log(f"提示：凭证已抓取 {age_min:.0f} 分钟，可能已过期；若接口报错请重新运行 wxarch capture")

    pages = inserted = skipped = 0
    can_continue: bool | None = None
    error = None
    with make_client() as client:
        for _ in range(max(1, max_pages)):
            try:
                page = request_getmsg(client, params, offset)
            except FreqControl as exc:
                error = (f"触发频率限制（ret={exc.ret}），进度已保存（offset={offset}）。"
                         f"建议等 30 分钟以上再运行 `wxarch list` 继续")
                break
            except WeChatError as exc:
                error = f"接口报错：{exc}。凭证可能已过期，请重新运行 wxarch capture"
                break

            ins, dup = db.upsert_articles(page.items)
            inserted += ins
            skipped += dup
            pages += 1
            offset = page.next_offset
            can_continue = page.can_continue
            db.update_account(biz, list_offset=offset, list_done=0 if can_continue else 1)
            tail = "" if can_continue else "（已到最底部）"
            log(f"第 {pages} 页：新增 {ins} 篇，重复 {dup} 篇，跳过 {page.skipped} 条 → 累计新增 {inserted}，next_offset={offset}{tail}")
            if not can_continue:
                break
            if pages >= max_pages:
                log(f"达到本次页数上限（{max_pages} 页）。进度已保存，再运行 `wxarch list` 会从 offset={offset} 自动续翻")
                break
            time.sleep(delay + random.uniform(0.0, 1.5))
    return {
        "biz": biz, "pages": pages, "inserted": inserted, "skipped": skipped,
        "offset": offset, "done": bool(can_continue is False) if pages else False, "error": error,
    }
