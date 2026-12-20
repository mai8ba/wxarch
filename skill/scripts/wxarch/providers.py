"""授权目录来源。公开文章仅用于用户显式要求的短链接归属确认。"""
from __future__ import annotations

import os
import re
import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from urllib.parse import quote, urlsplit

import httpx

from .catalog import digest
from .library import MAX_MD, from_table, safe_url, string, parse_date
from .local_html import body_text
from .observations import FIELDS, timestamp
from .urls import parse_article_url, ref_from_page

LIMIT = 48 * 1024 * 1024


@dataclass
class Page:
    rows: list
    cursor: object
    done: bool
    units: int
    total: int | None = None
    notes: dict = field(default_factory=dict)
    signature: str = ""


def _number(value, label):
    if type(value) is not int or value < 0:
        raise RuntimeError(f"来源未返回有效的{label}。")
    return value


def _dict(value):
    if not isinstance(value, dict):
        raise RuntimeError("接口响应记录格式异常。")
    return value


def _array(value):
    if not isinstance(value, list):
        raise RuntimeError("接口未返回有效清单。")
    return value


def _code(value):
    return str(value) if re.fullmatch("-?[0-9]{1,9}", str(value)) else "未知"


def _token(name):
    value = os.environ.get(name, "").strip()
    if not value or not value.isascii() or not value.isprintable():
        raise RuntimeError(f"请在本机环境配置 {name}，无需在聊天或参数中提供。")
    return value


def wc_base():
    value = os.environ.get("WCPLUS_BASE_URL", "http://127.0.0.1:5001").rstrip("/")
    u = urlsplit(value)
    local = u.hostname in ("localhost", "127.0.0.1", "::1")
    if (not u.hostname or u.username is not None or u.password or u.query or u.fragment or u.path
            or u.scheme != "https" and not (local and u.scheme == "http")):
        raise RuntimeError("WCPLUS_BASE_URL 请用本机回环地址或已授权的 HTTPS 服务根地址。")
    return value


def request(provider, path, payload):
    """不重试、不跟随重定向。错误消息不回显请求 URL、授权头或上游正文。"""
    params, headers, body = {}, {}, None
    if provider == "wcplus":
        url = wc_base() + "/api/v1/" + path
        headers["Authorization"] = "Bearer " + _token("WCPLUS_API_TOKEN")
        params = payload
    elif provider == "dajiala":
        if path not in ("post_history","principal_info","owner_search_mp"):
            raise RuntimeError("未知的目录操作。")
        url = "https://www.dajiala.com/fbmain/monitor/v3/" + path
        body = dict(payload, key=_token("DAJIALA_KEY"), verifycode=os.getenv("DAJIALA_VERIFYCODE", ""))
    elif provider in ("wechat", "wxstats"):
        url = "https://api.weixin.qq.com/" + path
        params["access_token"] = _token("WXARCH_ACCESS_TOKEN")
        body = payload
    else:
        raise RuntimeError("未知来源。")
    try:
        with httpx.stream("POST" if body is not None else "GET", url, headers=headers,
                          params=params, json=body, follow_redirects=False, trust_env=False, timeout=30) as res:
            if res.status_code != 200:
                raise RuntimeError(f"{provider} 返回 HTTP {res.status_code}，未自动重试。")
            buf = bytearray()
            for chunk in res.iter_bytes():
                buf.extend(chunk)
                if len(buf) > LIMIT:
                    raise RuntimeError("响应过大，请减小每页条数。")
            result = _dict(json.loads(buf))
    except (httpx.HTTPError, ValueError, UnicodeError, OSError, RecursionError):
        raise RuntimeError(f"{provider} 请求或 JSON 解析失败，进度已保留。") from None
    error = result.get("errcode", 0)
    if provider == "dajiala":
        error = result.get("code")
        if (path=="owner_search_mp" and "code" not in result and result.get("msg")=="success"
                and isinstance(result.get("data"),list)):
            error = 0
    if error not in (0, "0"):
        raise RuntimeError(f"{provider} 返回错误码 {_code(error)}，请核对授权及可用额度。")
    return result


def public_biz(url):
    """用户选择在线识别时，仅访问规范化后的公开微信文章页。"""
    address = safe_url(url)
    if not address:
        raise RuntimeError("请提供微信文章链接。")
    ref = parse_article_url(address)
    if ref:
        return ref.biz
    try:
        with httpx.stream("GET", address, follow_redirects=False, timeout=15, trust_env=False) as response:
            if response.status_code != 200:
                raise ValueError
            buf = bytearray()
            for block in response.iter_bytes():
                buf.extend(block)
                if len(buf) > MAX_MD:
                    raise ValueError
        from lxml import html
        page = buf.decode("utf8", "replace")
        doc = html.document_fromstring(page, parser=html.HTMLParser(no_network=True))
        refs = [parse_article_url(safe_url(s)) for s in doc.xpath(
            '//head/meta[@property="og:url"]/@content|//head/link[@rel="canonical"]/@href')]
        refs.append(ref_from_page(page))
        found = {r.biz for r in refs if r and re.fullmatch(r"[A-Za-z0-9_+=/-]{1,128}", r.biz)}
        if len(found) == 1 and doc.xpath('//*[@id="js_content"]'):
            return found.pop()
    except (httpx.HTTPError, OSError, ValueError, RuntimeError, SyntaxError):
        pass
    raise RuntimeError("公开页面无法确认公众号。请提供含账号标识的长链接或已确认的 --biz。")


def wc_account(name, call=request):
    """查询已有账号，要求名称精确且唯一，不默认选择第一条搜索结果。"""
    found = set()
    for page in range(1, 51):
        data = call("wcplus", "accounts", {"page":page, "pageSize":100, "q":name, "sort":"biz"})
        items = _array(data.get("items"))
        for item in items:
            if _dict(item).get("nickname") == name and item.get("biz"):
                found.add(item["biz"])
        if page*100 >= _number(data.get("total"), "账号数"):
            break
        if not items:
            raise RuntimeError("账号清单返回空页，请改用 --biz。")
    else:
        raise RuntimeError("账号搜索范围过大，请使用精确的 --biz。")
    if len(found) != 1:
        raise RuntimeError("没有唯一同名账号，请使用文章长链接或 --biz。")
    return found.pop()


def _normalized(raw, expected, external_id=""):
    row = from_table(raw)
    if expected and row["biz"] != expected:
        raise RuntimeError("返回清单的公众号与目标不一致，未写入本页。")
    row["_external_id"] = string(external_id)
    if row["_external_id"] in (".", "..") or len(row["_external_id"]) > 512:
        raise RuntimeError("无效的来源标识。")
    return row


def wc_item(item, biz):
    meta = _dict(_dict(item).get("article", item))
    if not meta.get("id"):
        raise RuntimeError("来源记录缺少文章 id。")
    if not isinstance(meta["id"],str) or not isinstance(meta.get("biz"),str) or not meta["biz"]:
        raise RuntimeError("来源文章 id 或公众号标识格式无效。")
    row = _normalized({"article":meta,"content":item.get("content")}, biz, meta["id"])
    if meta.get("readingDataStatus") in ("failed","pending"):
        row["_metric_state"] = meta["readingDataStatus"]
    return row


def wcplus_page(args, state, call=request):
    body = args.stage in ("all", "body")
    path = "articles/contents" if body else "articles"
    if state.get("repairs") is not None:
        ids = state["repairs"]
        i = state.get("cursor") or 0
        if i >= len(ids):
            return Page([], i, True, 0, len(ids))
        item = call("wcplus", "articles/" + quote(ids[i], safe="") + ("/content" if body else ""), {})
        row = wc_item(item, args.biz)
        if row["_external_id"] != ids[i]:
            raise RuntimeError("补缺返回的文章 id 不匹配。")
        return Page([row], i+1, i+1 == len(ids), 1, len(ids))
    params = dict(sort="id", num=min(args.page_size, 20 if body else 200), updatedBefore=state["upper"])
    if args.biz:
        params["biz"] = args.biz
    if state.get("since") is not None:
        params["updatedSince"] = state["since"]
    if state.get("cursor"):
        params["afterId"] = state["cursor"]
    data = call("wcplus", path, params)
    items = _array(data.get("items"))
    rows = [wc_item(item, args.biz) for item in items]
    more, cursor = data.get("hasMore"), data.get("nextAfterId")
    if type(more) is not bool or (more and (not isinstance(cursor,str) or not cursor.strip() or not rows)):
        raise RuntimeError("分页缺少结束标记或后续游标。")
    if data.get("num") is not None and data["num"] != len(items):
        raise RuntimeError("本批实际条数与接口报告不符。")
    total = _number(data.get("total"), "来源总数") if data.get("total") is not None else None
    return Page(rows, cursor, not more, len(items), total)


def _official_item(item, position, post_id, biz):
    from lxml import html
    from lxml.etree import ParserError
    link = safe_url(item.get("url"))
    ref = parse_article_url(link)
    if ref and ref.biz != biz:
        raise RuntimeError("官方授权账号与指定公众号不一致。")
    text = ""
    body = item.get("content")
    if body and isinstance(body, str):
        if len(body.encode("utf8")) > MAX_MD:
            raise RuntimeError("正文超出本地大小上限。")
        try:
            fragment = html.fragment_fromstring(body, create_parent="div", parser=html.HTMLParser(no_network=True))
            text = body_text(fragment)
        except (ParserError, ValueError):
            raise RuntimeError("无法解析本页图文正文。") from None
    record = dict(title=item.get("title"), author=item.get("author"), digest=item.get("digest"),
                  url=link, biz=biz, body=text, idx=str(position),
                  source_id="wechat:" + digest([biz, post_id, position]))
    # update_time 表示更新时间。content_source_url 可为外部“阅读原文”链接。
    return _normalized(record, biz)


def wechat_page(args, state, call=request):
    offset = state.get("cursor") or 0
    data = call("wechat", "cgi-bin/freepublish/batchget",
                {"offset":offset, "count":min(args.page_size, 20), "no_content":0})
    count = _number(data.get("item_count"), "素材数")
    total = _number(data.get("total_count"), "素材总数")
    items = _array(data.get("item", [] if not count else None))
    if count != len(items) or (not count and offset < total) or offset + count > total:
        raise RuntimeError("官方素材分页不一致，未推进断点。")
    if state.get("total") is not None and total != state["total"]:
        raise RuntimeError("同步时素材总数发生变化，请用 --restart 从头核对，已有文章会自动去重。")
    rows, ids, deleted = [], [], 0
    for item in items:
        post_id = _dict(item).get("article_id")
        if not post_id or post_id in ids:
            raise RuntimeError("素材 id 缺失或重复。")
        ids.append(post_id)
        articles = _array(_dict(item.get("content")).get("news_item"))
        if not articles:
            raise RuntimeError("素材中没有图文记录。")
        for position, article in enumerate(articles, 1):
            if _dict(article).get("is_deleted") in (True, "true", "1"):
                deleted += 1
                continue
            rows.append(_official_item(article, position, post_id, args.biz))
    return Page(rows, offset+count, offset+count == total, count, total, {"deleted":deleted}, digest(ids))


def stats_page(args, state, call=request):
    day = state.get("cursor") or args.date_start
    data = call("wxstats", "datacube/getarticletotaldetail", {"begin_date":day, "end_date":day})
    if str(data.get("is_delay")).lower() not in ("false", "0"):
        raise RuntimeError("统计暂有延迟或缺少状态，请稍后从当天继续。")
    rows = []
    for item in _array(data.get("list")):
        match = re.fullmatch(r"(\d{1,24})_([1-9]\d{0,2})", string(_dict(item).get("msgid")))
        if not match or item.get("ref_date") != day:
            raise RuntimeError("当日发表数据缺少有效消息标识或日期。")
        row = _normalized(dict(url=item.get("content_url"), title=item.get("title"),
                               published=day, mid=match[1], idx=match[2], biz=args.biz), args.biz)
        row["_daily"] = []
        for sample in _array(item.get("detail_list")):
            stat_date = _dict(sample).get("stat_date")
            if (not isinstance(stat_date,str) or len(stat_date)!=10 or
                    parse_date(stat_date) != stat_date or not day <= stat_date):
                raise RuntimeError("详情统计日期异常。")
            # detail_list 各日为累计值，分别存档，绝不逐日相加。
            row["_daily"].append((timestamp(stat_date + " 23:59:59"),
                                  {k:sample[k] for k in FIELDS if k in sample}))
        rows.append(row)
    following = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    return Page(rows, following, day == args.date_end, 1, args.days, signature=digest(day))


def paid_page(args, state, call=request):
    params = {"offset":state.get("cursor") or ""}
    if args.from_article:
        params["url"] = safe_url(args.from_article)
    elif args.ghid:
        params["ghid"] = args.ghid
    else:
        params["nickname"] = args.account
    data = call("dajiala", "post_history", params)
    if args.account and data.get("nickname") != args.account:
        raise RuntimeError("返回昵称不一致，请核对文章链接。")
    gh = string(data.get("ghid"))
    if args.ghid and gh != args.ghid:
        raise RuntimeError("返回的公众号原始 ID 与指定账号不一致。")
    if state.get("account_id") and gh != state["account_id"]:
        raise RuntimeError("翻页时来源账号发生变化。")
    if gh:
        state["account_id"] = gh
    end = str(data.get("is_end"))
    offset = data.get("offset")
    articles = _array(data.get("data"))
    if ("now_page_articles_num" in data and
            str(data["now_page_articles_num"])!=str(len(articles))):
        raise RuntimeError("来源报告的文章数量和本页不符，请先核对账单。")
    if end not in ("True","False","1","0"):
        raise RuntimeError("第三方响应缺少末页标记。")
    done = end in ("True","1")
    if not done and (not isinstance(offset, str) or not offset or not articles):
        raise RuntimeError("第三方未给出有效的下一页，已停止。")
    rows = []
    for raw in articles:
        url = safe_url(_dict(raw).get("url"))
        ref = parse_article_url(url)
        if not ref:
            raise RuntimeError("清单没有可核对的完整公众号文章标识。")
        expected = state.get("resolved") or args.biz or ref.biz
        if ref.biz != expected:
            raise RuntimeError("来源返回其他公众号，已停止。")
        state["resolved"] = expected
        rows.append(_normalized(dict(url=url, title=raw.get("title"), digest=raw.get("digest"),
                                     published=raw.get("post_time") or raw.get("post_time_str"),
                                     account=data.get("nickname"), is_original=raw.get("original")), expected))
    notes = {}
    cost = str(data.get("cost_money", ""))
    if re.fullmatch(r"\d{1,10}(?:\.\d{1,6})?", cost):
        from decimal import Decimal
        notes["reported_cost_micros"] = int(Decimal(cost) * 1000000)
    return Page(rows, offset, done, len(articles), notes=notes)


PROVIDERS = {"wechat":wechat_page, "wxstats":stats_page, "wcplus":wcplus_page, "dajiala":paid_page}
