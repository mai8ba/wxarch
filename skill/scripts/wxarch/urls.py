"""公众号文章链接解析与文件名处理。"""
from __future__ import annotations

import html as _html
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlparse


@dataclass(frozen=True)
class ArticleRef:
    biz: str
    mid: str
    idx: str = "1"
    sn: str = ""


def clean_url(url: str) -> str:
    """去 HTML 转义、补全协议、去掉 #rd 之类的锚点。"""
    url = _html.unescape((url or "").strip())
    if url.startswith("//"):
        url = "https:" + url
    if url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    return url.split("#", 1)[0]


def parse_article_url(url: str) -> ArticleRef | None:
    """从带参数的链接解析 (__biz, mid, idx, sn)；短链 /s/xxxx 返回 None。"""
    url = clean_url(url)
    try:
        p = urlparse(url)
    except ValueError:
        return None
    if p.scheme not in ("http","https") or p.netloc.lower() != "mp.weixin.qq.com":
        return None
    if p.path.rstrip("/") != "/s":
        return None
    q = parse_qs(p.query)
    biz = (q.get("__biz") or [""])[0]
    mid = (q.get("mid") or [""])[0]
    idx = (q.get("idx") or ["1"])[0]
    sn = (q.get("sn") or [""])[0]
    if not (biz and re.fullmatch(r"[A-Za-z0-9_+=/-]{1,128}",biz)
            and re.fullmatch(r"[0-9]{1,24}",mid) and re.fullmatch(r"[0-9]{1,3}",idx)):
        return None
    return ArticleRef(biz=biz, mid=mid, idx=idx or "1", sn=sn)


_RE_BIZ = re.compile(r"""var\s+biz\s*=\s*["']([^"']+)["']""")
_RE_MID = re.compile(r"""var\s+mid\s*=\s*["']([^"']+)["']""")
_RE_IDX = re.compile(r"""var\s+idx\s*=\s*["']([^"']+)["']""")
_RE_SN = re.compile(r"""var\s+sn\s*=\s*["']([^"']+)["']""")


def ref_from_page(html: str) -> ArticleRef | None:
    """从文章页面内嵌的 JS 变量里取 __biz/mid/idx/sn（短链必须走这里）。"""
    def pick(pat: re.Pattern) -> str:
        m = pat.search(html or "")
        return m.group(1) if m else ""

    biz, mid, idx, sn = pick(_RE_BIZ), pick(_RE_MID), pick(_RE_IDX), pick(_RE_SN)
    if not (biz and re.fullmatch(r"[A-Za-z0-9_+=/-]{1,128}",biz)
            and re.fullmatch(r"[0-9]{1,24}",mid) and re.fullmatch(r"[0-9]{1,3}",idx or "1")):
        return None
    return ArticleRef(biz=biz, mid=mid, idx=idx or "1", sn=sn)


def canonical_url(ref: ArticleRef) -> str:
    """稳定的原文链接（用于展示、入库与兜底抓取）。"""
    q = {"__biz": ref.biz, "mid": ref.mid, "idx": ref.idx}
    if ref.sn:
        q["sn"] = ref.sn
    return "https://mp.weixin.qq.com/s?" + urlencode(q)


_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_filename(title: str, max_len: int = 60) -> str:
    """清理 Windows 文件名非法字符并限长。"""
    t = _ILLEGAL.sub("_", title or "")
    t = re.sub(r"\s+", " ", t).strip().strip(". ")
    if len(t) > max_len:
        t = t[:max_len].rstrip(". ")
    return t or "untitled"


def biz_suffix(biz: str, n: int = 6) -> str:
    """取 __biz 尾部几位做目录后缀，避免同名公众号撞目录。"""
    b = _ILLEGAL.sub("_",(biz or "").rstrip("="))
    return b[-n:] if len(b) > n else b
