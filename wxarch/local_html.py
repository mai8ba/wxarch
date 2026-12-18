"""读取本机保存的微信公众号 HTML。不执行脚本或载入外部资源。"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from .library import clean_text, from_table, parse_date, safe_url

BLOCKS = frozenset("address article aside blockquote dd div dl dt figure figcaption h1 h2 h3 h4 h5 h6 hr li ol p pre section table tr ul".split())
MEDIA = frozenset("audio video iframe embed object mpvoice mpvideo mp-common-mpaudio mp-common-videosnap mp-common-videowithcover mp-common-video mp-common-audio".split())
SKIP = MEDIA | {"script","noscript","style","template","svg","form","button","input","select","textarea","img","canvas"}


def body_text(node):
    pieces = []
    def visit(el):
        if not isinstance(el.tag,str) or el.tag in SKIP or el.get("hidden") is not None:
            return
        if el.tag in BLOCKS or el.tag == "br":
            pieces.append("\n")
        if el.text:
            pieces.append(el.text)
        for child in el:
            visit(child)
            if child.tail:
                pieces.append(child.tail)
        if el.tag in BLOCKS:
            pieces.append("\n")
        elif el.tag in ("td","th"):
            pieces.append("  ")
    visit(node)
    raw = re.sub("[\u200b\ufeff\u2060]", "", "".join(pieces))
    lines = [re.sub(r"[ \t\xa0]+"," ",line).strip() for line in raw.splitlines()]
    return clean_text("\n".join(s for s in lines if s))


def saved_page(blob, filename, has_word=None):
    """只用页面元信息中的原文链接，不依靠重名标题、文件名或正文中的引用。"""
    try:
        from lxml import etree, html
    except ImportError:
        raise RuntimeError("读取本地 HTML 需要 lxml，见 requirements.txt。") from None
    try:
        parser=html.HTMLParser(no_network=True,recover=True,encoding="utf-8")
        doc=html.document_fromstring(blob.decode("utf-8-sig").encode("utf-8"),parser=parser)
    except (etree.ParserError,ValueError,UnicodeError) as exc:
        raise ValueError("HTML 内容或编码无法识别") from exc
    def meta(prop):
        return next((x.strip() for x in doc.xpath('//head/meta[@property=$p]/@content',p=prop) if x.strip()),"")
    def by_id(key):
        return next((el.text_content().strip() for el in doc.xpath('//*[@id=$key]',key=key) if el.text_content().strip()),"")
    candidates=doc.xpath('//head/meta[@property="og:url"]/@content|//head/link[@rel="canonical"]/@href')
    origin = next((safe_url(x) for x in candidates if safe_url(x)), "")
    if not origin:
        raise ValueError("缺少可核对的原文链接")
    times = {t for el in doc.xpath('//*[@id="publish_time"]') if (t:=parse_date(el.text_content()))}
    row = from_table({"url":origin, "title":meta("og:title") or by_id("activity-name"),
                      "account":by_id("js_name") or meta("og:article:author"),
                      "author":by_id("js_author_name"),"published":next(iter(times)) if len(times)==1 else "",
                      "digest":meta("og:description"),"status":"listed"})
    name=PurePosixPath(filename.replace("\\","/")).name
    row["file_name"]=clean_text(name)
    row["word_copy"]="有" if has_word else "未见" if has_word is False else ""
    stamp=re.match(r"^\[?(\d{4}-\d\d-\d\d)[_-](\d\d)(\d\d)",name)
    if stamp:
        row["file_time"]=parse_date(f"{stamp[1]} {stamp[2]}:{stamp[3]}")
    container=doc.get_element_by_id("js_content",None)
    if container is None:
        share=doc.xpath('//*[@id="js_article" and contains(@class,"share_content_page")]')
        row["body_state"]="share" if share else "missing"
        return row
    row["body"]=body_text(container)
    images=len(container.xpath(".//img"))
    multimedia=sum(1 for el in container.iter() if el.tag in MEDIA)
    row["images"]=str(images)
    row["media"]=str(multimedia)
    if row["body"]:
        row.update(status="done",body_state="ready")
    elif multimedia:
        row["body_state"]="media"
    elif images:
        row["body_state"]="images"
    else:
        row["body_state"]="empty"
    return row
