"""从公众号文章页面 HTML 中提取元数据、正文与图片引用，并产出清洗后的 HTML。"""
from __future__ import annotations

import base64
import binascii
import html as _html
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote_to_bytes, urlparse

import lxml.html
from lxml import etree

from .urls import ArticleRef, parse_article_url, ref_from_page

CST = timezone(timedelta(hours=8))


class ArticleError(Exception):
    """抓取/解析文章失败。kind: blocked / deleted / invalid / failed"""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass
class ImageRef:
    name: str                       # 相对 images/ 的文件名，如 001.jpg
    url: str | None = None          # 远程地址（需要下载）
    data: bytes | None = None       # data: URI 解码后的字节


@dataclass
class ParsedArticle:
    ref: ArticleRef | None
    title: str
    account_name: str
    gh_id: str
    author: str
    digest: str
    publish_ts: int
    images: list[ImageRef] = field(default_factory=list)
    content_fragment: str = ""      # 清洗后的正文片段（用于转 Markdown）
    content_html: str = ""          # 清洗后的完整页面（已去脚本、图片指向本地）
    page_url: str = ""
    stats: dict[str, int | str | None] = field(default_factory=dict)  # 互动数据：read_num/like_num/…（页面 JS 变量）


def _parse_interaction(raw: str) -> dict[str, int | str | None]:
    """从文章页 JS 变量 / window.cgiDataNew.user_info.appmsg_bar_data 提取互动数据。

    匿名 HTTP 抓到的页面这些变量通常为空（"" * 1），此时不写 0，保持 None。
    """
    out: dict[str, int | str | None] = {}
    js_names = {
        "read_num": "read_num", "like_num": "like_num", "comment_num": "comment_num",
        "share_num": "share_num", "reward_num": "reward_total_count",
        "old_like_num": "old_like_count", "collect_num": "collect_count",
        "follower_num": "follower_num",
    }
    for col, js in js_names.items():
        m = re.search(r"var\s+" + js + r"\s*=\s*['\"]?(\d{1,16})(?=['\"\s;*,}]|$)", raw, re.I)
        if m:
            out[col] = int(m.group(1))

    # 新版页面把互动指标放在 cgiDataNew.user_info.appmsg_bar_data 里（优先）
    m = re.search(r"appmsg_bar_data:\s*\{([^{}]{0,1200})\}", raw)
    if m:
        block = m.group(1)
        bar_keys = {
            "read_num": "read_num", "like_num": "like_count", "comment_num": "comment_count",
            "share_num": "share_count", "reward_num": "reward_total_count",
            "old_like_num": "old_like_count", "collect_num": "collect_count",
        }
        for col, key in bar_keys.items():
            mm = re.search(r"(?<![\w])" + key + r"\s*:\s*['\"]?(\d{1,16})(?=['\"\s,}]|$)", block)
            if mm:
                out[col] = int(mm.group(1))

    for col, js in (("ip_location", "ip_location"), ("is_original", "is_original")):
        m = re.search(r"var\s+" + js + r"\s*=\s*['\"]([^'\"]+)['\"]", raw, re.I)
        if m:
            if col == "ip_location":
                out[col] = m.group(1)
            elif m.group(1).isdigit():
                out[col] = int(m.group(1))
    return out


_BLOCK_PATTERNS = (
    "当前环境异常", "完成验证后即可继续访问", "访问过于频繁", "请输入验证码", "操作频繁",
    "appmsgcaptcha", "secitptpage/verify", "/mp/wappoc",
)
_DELETED_PATTERNS = (
    "该内容已被发布者删除", "此内容因违规无法查看", "内容已被删除", "该文章已被删除",
    "该公众号已迁移", "该公众号已被注销", "此帐号已被屏蔽", "该内容已被发布者删除",
    "该内容已被发布者删除或违规",
)

_RE_NICK = (
    re.compile(r"""nick_name\s*:\s*['"]([^'"]+)['"]"""),
    re.compile(r"""var\s+nickname\s*=\s*["']([^"']+)["']"""),
)
_RE_GH = re.compile(r"""user_name\s*:\s*['"](gh_[0-9a-zA-Z]+)['"]""")
_RE_TITLE_VAR = re.compile(r"""var\s+msg_title\s*=\s*['"](.+?)['"]\s*(?:\.html\(false\))?\s*;""")
_RE_AUTHOR = (
    re.compile(r"""var\s+author\s*=\s*['"]([^'"]*)['"]"""),
    re.compile(r"""author\s*:\s*['"]([^'"]*)['"]"""),
)
_RE_CT = (
    re.compile(r"""var\s+ct\s*=\s*['"](\d{9,11})['"]"""),
    re.compile(r"""create_time\s*:\s*['"](\d{10})['"]"""),
    re.compile(r"""var\s+create_time\s*=\s*['"](\d{10})['"]"""),
)

_MIME_EXT = {
    "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/gif": "gif",
    "image/webp": "webp", "image/svg+xml": "svg", "image/bmp": "bmp",
}
_VIDEO_TAGS = ("iframe", "mpvideo")
_AUDIO_TAGS = ("mpvoice", "mpaudio", "qqmusic")


def _text(el) -> str:
    return re.sub(r"\s+", " ", " ".join(el.itertext())).strip()


def _first(patterns, text: str) -> str:
    for pat in patterns:
        m = pat.search(text or "")
        if m:
            return m.group(1)
    return ""


def _classify_missing_page(html: str) -> ArticleError:
    text = _html.unescape(html or "")
    for pat in _BLOCK_PATTERNS:
        if pat in text:
            return ArticleError("blocked", f"被微信风控拦截（命中：{pat}）")
    for pat in _DELETED_PATTERNS:
        if pat in text:
            return ArticleError("deleted", f"文章不可访问（{pat}）")
    if any(k in text for k in ("share_content_page", "js_video")):
        # 视频/分享页没有正文，但 og:title 仍有标题：带进错误信息，便于 skipped 列表里辨认
        m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', text, re.I)
        title = _html.unescape(m.group(1)).strip() if m else "无标题"
        return ArticleError("unsupported", f"视频/分享类内容，没有图文正文（{title[:60]}）")
    return ArticleError("invalid", "页面里没有找到正文节点 #js_content")


def _read_js_string(raw: str, key: str) -> str:
    """从页面 JS 对象里读一个字符串字段并解转义（支持 \\xHH / \\uHHHH / 常见转义）。

    适配「图文/图片类」页面：正文不在 #js_content，而在 window.cgiDataNew.content_noencode
    （一个带 \\x0a、\\x3c 等转义的 JS 字符串）里。
    """
    m = re.search(r"(?<![\w])" + re.escape(key) + r"\s*:\s*", raw)
    if not m:
        return ""
    i = m.end()
    if i >= len(raw) or raw[i] not in "'\"":
        return ""
    quote = raw[i]
    i += 1
    buf: list[str] = []
    esc = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v",
           "0": "\0", "\\": "\\", "'": "'", '"': '"', "/": "/", "`": "`"}
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            nxt = raw[i + 1]
            if nxt == "x" and i + 3 < len(raw):
                try:
                    buf.append(chr(int(raw[i + 2:i + 4], 16)))
                    i += 4
                    continue
                except ValueError:
                    pass
            if nxt == "u" and i + 5 < len(raw):
                try:
                    buf.append(chr(int(raw[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            buf.append(esc.get(nxt, nxt))
            i += 2
            continue
        if ch == quote:
            break
        buf.append(ch)
        i += 1
    return "".join(buf)


def _fallback_content_el(doc, raw: str):
    """无 #js_content 时，尝试从 cgiDataNew.content_noencode 提取正文（图文/图片类页面）。"""
    txt = ""
    for key in ("content_noencode", "content"):
        txt = _read_js_string(raw, key)
        if txt.strip():
            break
    if not txt.strip():
        return None
    try:
        el = lxml.html.fragment_fromstring(txt, create_parent="div")
    except (etree.ParserError, ValueError):
        return None
    el.set("id", "js_content")
    return el


def _decode_data_uri(src: str) -> bytes | None:
    try:
        header, payload = src.split(",", 1)
    except ValueError:
        return None
    try:
        if ";base64" in header.lower():
            payload = "".join(payload.split())
            payload += "=" * (-len(payload) % 4)
            return base64.b64decode(payload)
        return unquote_to_bytes(payload)
    except (binascii.Error, ValueError):
        return None


def _guess_ext(src: str) -> str:
    if src.startswith("data:"):
        m = re.match(r"data:([^;,]+)", src)
        return _MIME_EXT.get((m.group(1) if m else "").lower(), "png")
    q = parse_qs(urlparse(src).query)
    fmt = (q.get("wx_fmt") or [""])[0].lower()
    if fmt in ("jpeg", "jpg", "png", "gif", "webp", "svg", "bmp"):
        return "jpg" if fmt == "jpeg" else fmt
    m = re.search(r"\.(jpg|jpeg|png|gif|webp|svg|bmp)$", urlparse(src).path.lower())
    if m:
        return "jpg" if m.group(1) == "jpeg" else m.group(1)
    return "jpg"


def _make_link(label: str, src: str):
    p = etree.Element("p")
    src = (src or "").strip()
    if src.startswith("//"):
        src = "https:" + src
    if src.startswith("http"):
        a = etree.SubElement(p, "a")
        a.set("href", src)
        a.text = label
    else:
        p.text = label
    return p


def _strip_handlers(el) -> None:
    for node in el.iter():
        if not isinstance(node.tag, str):
            continue
        for attr in list(node.attrib):
            low = attr.lower()
            if low.startswith("on"):
                del node.attrib[attr]
            elif low in ("href", "src") and node.attrib[attr].strip().lower().startswith("javascript:"):
                del node.attrib[attr]


def _clean_content(content_el, page_url: str) -> list[ImageRef]:
    # 去掉隐藏正文的 style（页面靠 JS 把 opacity 改回 1，离线看不能依赖 JS）
    content_el.attrib.pop("style", None)

    # 视频/音频/小程序等特殊块 → 纯链接，保留可追溯地址
    for tag in _VIDEO_TAGS:
        for el in list(content_el.iter(tag)):
            src = el.get("data-src") or el.get("src") or ""
            parent = el.getparent()
            if parent is not None:
                parent.replace(el, _make_link("视频", src))
    for tag in _AUDIO_TAGS:
        for el in list(content_el.iter(tag)):
            src = el.get("data-src") or el.get("src") or el.get("data-url") or ""
            parent = el.getparent()
            if parent is not None:
                parent.replace(el, _make_link("音频", src))

    # 图片：真实地址在 data-src，src 是占位图
    images: list[ImageRef] = []
    for img in list(content_el.iter("img")):
        src = (img.get("data-src") or img.get("data-original") or img.get("src") or "").strip()
        parent = img.getparent()
        if not src or src.startswith("data:image/svg+xml") and len(src) < 120:
            if parent is not None:
                parent.remove(img)
            continue
        ext = _guess_ext(src)
        name = f"{len(images) + 1:03d}.{ext}"
        data = None
        if src.startswith("data:"):
            data = _decode_data_uri(src)
            if data is None:
                if parent is not None:
                    parent.remove(img)
                continue
            images.append(ImageRef(name=name, data=data))
        else:
            if src.startswith("//"):
                src = "https:" + src
            images.append(ImageRef(name=name, url=src))
        img.set("src", f"images/{name}")
        for attr in ("data-src", "data-original", "data-backsrc", "srcset", "data-ratio", "data-w", "data-type", "data-fail"):
            img.attrib.pop(attr, None)

    _strip_handlers(content_el)
    return images


def extract_article(html: str, page_url: str = "") -> ParsedArticle:
    if not html or len(html) < 200:
        raise ArticleError("invalid", "页面内容为空或过短")
    raw = html if isinstance(html, str) else html.decode("utf-8", errors="replace")
    parser = lxml.html.HTMLParser(encoding="utf-8", recover=True)
    try:
        doc = lxml.html.document_fromstring(raw.encode("utf-8", errors="replace"), parser=parser)
    except (etree.ParserError, ValueError) as exc:
        raise ArticleError("invalid", f"页面解析失败：{exc}")

    content_el = doc.get_element_by_id("js_content", None)
    if content_el is None:
        # 兼容「图文/图片类」新页面：正文在 cgiDataNew.content_noencode
        content_el = _fallback_content_el(doc, raw)
        if content_el is not None:
            body_el = doc.find("body")
            if body_el is not None:
                body_el.append(content_el)
    if content_el is None:
        raise _classify_missing_page(raw)

    # 标题：og:title → #activity-name → var msg_title → <title>
    title = ""
    for v in doc.xpath('//meta[@property="og:title"]/@content'):
        title = (v or "").strip()
        if title:
            break
    if not title:
        els = doc.xpath('//*[@id="activity-name"]')
        if els:
            title = _text(els[0])
    if not title:
        title = _first((_RE_TITLE_VAR,), raw)
    if not title:
        t = doc.xpath("//title/text()")
        title = t[0].strip() if t else ""
    title = _html.unescape(title).strip() or "无标题"

    # 公众号名：页面内 JS 变量 → DOM 兜底
    account = ""
    for pat in _RE_NICK:
        m = pat.search(raw)
        if m:
            account = _html.unescape(m.group(1)).strip()
            break
    if not account:
        for sel in ('//*[@id="js_name"]', '//*[@class="profile_nickname"]', '//*[@id="profileBt"]'):
            els = doc.xpath(sel)
            if els:
                t = _text(els[0])
                if t:
                    account = t
                    break
    gh_id = _first((_RE_GH,), raw)

    author = _first(_RE_AUTHOR, raw).strip()
    if not author:
        els = doc.xpath('//*[@id="js_author_name"]')
        if els:
            author = _text(els[0])

    digest = ""
    for sel in ('//meta[@property="og:description"]/@content', '//meta[@name="description"]/@content'):
        v = doc.xpath(sel)
        if v and (v[0] or "").strip():
            digest = _html.unescape(v[0].strip())
            break

    publish_ts = 0
    ct = _first(_RE_CT, raw)
    if ct.isdigit():
        publish_ts = int(ct)
    if not publish_ts:
        node = doc.get_element_by_id("publish_time", None)
        if node is not None:
            stamp = _text(node).replace("年","-").replace("月","-").replace("日","")
            m = re.search(r"\d{4}-\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}", stamp)
            if m:
                try:
                    publish_ts = int(datetime.strptime(m[0],"%Y-%m-%d %H:%M").replace(tzinfo=CST).timestamp())
                except ValueError:
                    pass

    images = _clean_content(content_el, page_url)

    # 去掉整页脚本（微信页面 4MB 里 95% 是 script，离线阅读不需要），保留内联样式
    for el in list(doc.iter("script", "noscript")):
        parent = el.getparent()
        if parent is not None:
            parent.remove(el)
    title_els = doc.xpath("//title")
    if title_els:
        title_els[0].text = title

    content_fragment = (content_el.text or "") + "".join(
        etree.tostring(child, encoding="unicode", method="html") for child in content_el
    )
    content_html = lxml.html.tostring(doc, encoding="unicode", method="html", doctype="<!DOCTYPE html>")

    ref = ref_from_page(raw) or parse_article_url(page_url)
    if not ref:
        for candidate in doc.xpath('//head/meta[@property="og:url"]/@content | //head/link[@rel="canonical"]/@href'):
            ref = parse_article_url(candidate)
            if ref:
                break
    return ParsedArticle(
        ref=ref, title=title, account_name=account, gh_id=gh_id, author=author,
        digest=digest, publish_ts=publish_ts, images=images,
        content_fragment=content_fragment, content_html=content_html, page_url=page_url,
        stats=_parse_interaction(raw),
    )
