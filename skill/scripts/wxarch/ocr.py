"""本机图文识别。只读已保存的图片，识别稿独立于原始数据库和可读正文。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .library import MAX_MD, _guard_zip, clean_text, safe_url
from .local_html import saved_page
from .reports import staged

MAX_IMAGE = 24 * 1024 * 1024
PICTURES = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".gif"}


def _recover_docx(path, row):
    """按 Word 文档中的引用顺序读取照片，不加载模板、宏或外部关系。"""
    from lxml import etree
    if not path.is_file() or path.is_symlink() or path.resolve().parent != path.parent.resolve():
        return []
    with zipfile.ZipFile(path) as z:
        _guard_zip(z)
        def get(name, limit):
            if z.getinfo(name).file_size > limit:
                raise ValueError("附件过大")
            return z.read(name)

        parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
        document = etree.fromstring(get("word/document.xml", MAX_MD), parser)
        text = "".join(document.xpath('//*[local-name()="t"]/text()'))
        squeeze = lambda s: re.sub(r"\s+", "", s)
        if not row["title"] or squeeze(row["title"]) not in squeeze(text):
            return []
        links = etree.fromstring(get("word/_rels/document.xml.rels", MAX_MD), parser)
        mapping = {r.get("Id"): r.get("Target", "") for r in links if r.get("TargetMode") != "External"}
        names = document.xpath('//*[local-name()="blip"]/@*[local-name()="embed"]')
        if len(names) > 501:
            return []
        photos = []
        for key in names:
            ref = posixpath.normpath(posixpath.join("word", mapping.get(key, "")))
            if not ref.startswith("word/media/") or "\\" in ref:
                return []
            photos.append(get(ref, MAX_IMAGE))
        return photos


def _local_image(tag, folder):
    for raw in (tag.get("src"), tag.get("data-src")):
        if not raw:
            continue
        if re.match(r"^data:image/(?:jpeg|jpg|png|webp|gif|bmp);base64,", raw, re.I):
            try:
                value = base64.b64decode(raw.split(",", 1)[1], validate=True)
                if 0 < len(value) <= MAX_IMAGE:
                    return value
            except ValueError:
                continue
        url = urlsplit(raw)
        name = unquote(url.path).replace("\\", "/")
        if url.scheme or url.netloc or name.startswith("/") or ":" in name or ".." in name.split("/"):
            continue
        path = folder / name
        if (path.suffix.lower() in PICTURES and not path.is_symlink() and
                folder.resolve() in path.resolve().parents and path.is_file() and path.stat().st_size <= MAX_IMAGE):
            return path.read_bytes()
    return None


def _digest(blob):
    return hashlib.sha256(blob).hexdigest()


def inventory(source, max_chars=99, screenshots=False):
    """同名 Word 只在文章标题匹配、图片数可核对时回填缺图。"""
    from lxml import etree, html
    source = Path(source)
    if not source.exists() or source.is_symlink():
        raise RuntimeError("找不到本机资料，或来源是符号链接。")
    root = source.resolve() if source.is_dir() else source.resolve().parent
    files = sorted(source.rglob("*")) if source.is_dir() else [source]
    suffixes = PICTURES if screenshots else {".htm", ".html"}
    notes, tails, drafts = Counter(), Counter(), []
    for path in files:
        if path.suffix.lower() not in suffixes or not path.is_file():
            continue
        if path.is_symlink() or root not in path.resolve().parents:
            notes["unsafe"] += 1
            continue
        if path.stat().st_size > (MAX_IMAGE if screenshots else MAX_MD):
            notes["too_large"] += 1
            continue
        blob = path.read_bytes()
        if screenshots:
            r = dict(title=path.name, source_id="image:" + _digest(blob), url="", author="", published="",
                     account="", body="", body_state="images")
            drafts.append((r, [blob], []))
            continue
        try:
            row = saved_page(blob, path.name)
            if row["body_state"] not in ("images", "ready") or len(row["body"]) > max_chars:
                continue
            doc = html.document_fromstring(blob, parser=html.HTMLParser(no_network=True, encoding="utf-8"))
            tags = doc.xpath('//*[@id="js_content"]//img')
            if len(tags) > 500:
                notes["too_large"] += 1
                continue
            parts = [_local_image(tag, path.parent) for tag in tags]
        except (ValueError, etree.Error, UnicodeError, OSError):
            notes["invalid_html"] += 1
            continue
        fallback = []
        if any(not b for b in parts):
            try:
                fallback = _recover_docx(path.with_suffix(".docx"), row)
            except (ValueError, KeyError, etree.Error, OSError, zipfile.BadZipFile, RuntimeError):
                notes["invalid_word"] += 1
            if len(fallback) == len(parts) + 1:
                tails[_digest(fallback[-1])] += 1
        drafts.append((row, parts, fallback))
    entries = []
    for row, parts, other in drafts:
        if len(other) == len(parts)+1 and tails[_digest(other[-1])] >= 2:
            other.pop()
            notes["repeated_footer"] += 1
        if len(other) != len(parts):
            if other:
                notes["unmatched_word"] += 1
            other = []
        pages = []
        for i, data in enumerate(parts):
            source_name = "截图" if screenshots else "本地图片"
            if not data and other:
                data, source_name = other[i], "同名 Word"
            pages.append((data, source_name if data else "无本地图"))
        entries.append((row, pages))
    return entries, dict(notes)


def _recognize(blobs, language):
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,32}", language):
        raise RuntimeError("识别语言格式无效。")
    shell = shutil.which("powershell.exe") if os.name == "nt" else None
    if not shell:
        raise RuntimeError("图文识别需要 Windows 自带的 PowerShell 和 OCR 语言包。")
    result = {}
    with tempfile.TemporaryDirectory(prefix="wxarch-ocr-") as tmp:
        paths = []
        for i, (key, data) in enumerate(blobs.items()):
            name = Path(tmp) / (str(i) + ".img")
            name.write_bytes(data)
            paths.append((key, name.with_suffix(".img.json")))
        script = Path(__file__).with_name("ocr_windows.ps1")
        try:
            status = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-File", str(script),
                                     "-Folder", tmp, "-Language", language], capture_output=True,
                                    timeout=max(90, len(paths) * 45), creationflags=0x08000000)
        except subprocess.TimeoutExpired:
            raise RuntimeError("识别超时，请缩小处理范围。") from None
        if status.returncode:
            raise RuntimeError("系统 OCR 不可用，请确认已安装所选语言的文字识别组件。")
        for key, path in paths:
            item = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"error":"missing_result"}
            rows = sorted(item.get("lines", []), key=lambda w: (w["y"], w["x"]))
            for line in rows:
                line["text"] = re.sub(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])", "", clean_text(line["text"]))
            result[key] = dict(item, lines=rows)
    return result


def rapid_engine():
    """可选的本机 CPU 识别。只加载已安装的模型，不联网下载。"""
    import sys
    extras = Path.home() / ".local" / "share" / "wxarch" / f"ocr-py{sys.version_info.major}{sys.version_info.minor}"
    if extras.is_dir() and str(extras) not in sys.path:
        sys.path.append(str(extras))
    try:
        from rapidocr_onnxruntime import RapidOCR
        from PIL import Image
        import io
        import numpy as np
        import cv2
    except ImportError:
        raise RuntimeError("未安装可选识别组件，请见 requirements-ocr.txt 或使用 --engine windows。") from None
    cv2.setNumThreads(1)
    read = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1, text_score=0.65)

    def batch(blobs, language):
        results = {}
        for key, data in blobs.items():
            try:
                with Image.open(io.BytesIO(data)) as image:
                    w, h = image.size
                    if w*h > 50_000_000 or max(w, h) > 80000:
                        raise ValueError("图像尺寸超出限制")
                    rgb = np.asarray(image.convert("RGB"))
                step = 1680
                lines = []
                for y in range(0, h, step):
                    for x in range(0, w, step):
                        l, t = max(0, x-120), max(0, y-120)
                        tile = rgb[t:y+step+120, l:x+step+120, ::-1].copy()
                        found, _ = read(tile, use_cls=False)
                        for box, text, score in found or []:
                            left = int(min(p[0] for p in box)) + l
                            top = int(min(p[1] for p in box)) + t
                            cy = sum(p[1] for p in box)/len(box) + t
                            if x <= left < x+step and y <= cy < y+step:
                                lines.append(dict(x=left, y=top, text=clean_text(text), score=round(float(score), 4)))
                lines.sort(key=lambda a: (a["y"] // 8, a["x"]))
                results[key] = dict(width=w, height=h, lines=lines)
            except (ValueError, OSError, Image.DecompressionBombError, cv2.error):
                results[key] = dict(error="decode_or_recognize", lines=[])
        return results
    return batch


def transcribe(entries, language="zh-Hans-CN", recognize=_recognize, engine="Windows OCR"):
    blobs = {_digest(blob): blob for _, pages in entries for blob, _ in pages if blob}
    output = {}
    for start in range(0, len(blobs), 32):
        keys = list(blobs)[start:start+32]
        output.update(recognize({k: blobs[k] for k in keys}, language))
    for row, pages in entries:
        record = {k: row.get(k, "") for k in ("source_id", "title", "url", "account", "author", "published")}
        record.update(original_chars=len(row["body"]), pages=[], engine=engine, language=language)
        for index, (blob, origin) in enumerate(pages, 1):
            key = _digest(blob) if blob else None
            ocr = output.get(key, {"error":"missing_image", "lines":[]})
            record["pages"].append(dict(ocr, number=index, origin=origin, sha256=key))
        yield finalize(record)


def finalize(record):
    """标注低置信度行，保留所有原始结果。纯重复字符页不进入检索稿。"""
    parts = []
    uncertain = 0
    for page in record["pages"]:
        texts = []
        for line in page["lines"]:
            score = line.get("score")
            line["uncertain"] = score is not None and score < 0.85
            uncertain += line["uncertain"]
            texts.append(line["text"])
        compact = re.sub(r"\s+", "", "".join(texts))
        page["weak"] = len(compact) >= 2 and len(set(compact)) == 1
        if compact and not page["weak"]:
            parts.append(f"〔图 {page['number']}〕\n" + "\n".join(texts))
    record["ocr_text"] = "\n\n".join(parts)
    record["uncertain_lines"] = uncertain
    return record


def overlay(rows, path, notes):
    """精确按文章 ID 关联，校验链接和标题，原文状态及字符统计保持不变。"""
    from .library import MAX_TABLE
    if not path:
        return
    if path.suffix.lower() not in (".jsonl", ".ndjson") or not path.is_file() or path.stat().st_size > MAX_TABLE:
        raise RuntimeError("请指定有效的本机识别稿 .jsonl 文件，最大 96 MiB。")
    lookup = {row["source_id"]:row for row in rows}
    seen = set()
    matched = missing = empty = 0
    with path.open(encoding="utf-8-sig") as stream:
        for i, line in enumerate(stream, 1):
            if not line.strip():
                continue
            entry = json.loads(line)
            if not isinstance(entry, dict) or not isinstance(entry.get("source_id"), str) or not entry["source_id"]:
                raise RuntimeError(f"第 {i} 行缺少文章标识。")
            key = entry["source_id"]
            if key in seen:
                raise RuntimeError(f"第 {i} 行的文章标识重复，请先核对识别稿。")
            seen.add(key)
            text = entry.get("ocr_text")
            if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_MD:
                raise RuntimeError(f"第 {i} 行缺失识别稿或内容过长。")
            row = lookup.get(key)
            if not row:
                missing += 1
                continue
            if (entry.get("title") and row["title"] and entry["title"] != row["title"]) or (
                    entry.get("url") and row["url"] and safe_url(entry["url"]) != row["url"]):
                raise RuntimeError(f"第 {i} 行与本地标题或原文链接冲突，请核对来源。")
            value = clean_text(text)
            if value:
                row["ocr_text"] = value
                matched += 1
            else:
                empty += 1
    notes.update(ocr_matched=matched, ocr_unmatched=missing, ocr_empty=empty)


def pictures(entries):
    """仅允许确实为本机位图的字节，不使用外链、SVG 或活动 HTML。"""
    prefixes = {b"\xff\xd8\xff":"jpeg", b"\x89PNG\r\n\x1a\n":"png", b"GIF87a":"gif", b"GIF89a":"gif", b"BM":"bmp"}
    result = {}
    size = 0
    for _,pages in entries:
        for data,_ in pages:
            if not data:
                continue
            key = _digest(data)
            if key in result:
                continue
            mime = next((v for k,v in prefixes.items() if data.startswith(k)),None)
            if data[:4]==b"RIFF" and data[8:12]==b"WEBP":
                mime = "webp"
            if not mime:
                continue
            size += len(data)
            if size>96*1024*1024:
                raise RuntimeError("嵌入原图超过 96 MiB，请分批复核或关闭嵌入原图。")
            result[key] = f"data:image/{mime};base64,"+base64.b64encode(data).decode("ascii")
    return result


def review(path, records, images=None):
    rows = [dict(r,url=safe_url(r.get("url"))) for r in records]
    data = json.dumps(dict(rows=rows,images=images or {}),ensure_ascii=False,separators=(",",":"))
    data = data.replace("&",r"\u0026").replace("<",r"\u003c").replace(">",r"\u003e")
    template = Path(__file__).with_name("ocr_review.html").read_text(encoding="utf-8-sig")
    path.write_text(template.replace("__WXARCH_OCR__",data),encoding="utf-8")


def run(args):
    if args.max_chars < 0 or args.out.suffix.lower() != ".jsonl" or (args.review and args.review.suffix.lower() != ".html"):
        raise RuntimeError("字数上限需非负，识别结果用 .jsonl，复核页用 .html。")
    for p in (args.out, args.review):
        if p and (p.exists() or p.is_symlink() or args.source.resolve() in p.resolve().parents):
            raise RuntimeError("请在输入目录外选用新的文件名。")
    if args.include_images and not args.review:
        raise ValueError("嵌入原图需要同时指定 --review。")
    entries, notes = inventory(args.source, args.max_chars, args.screenshots)
    if not entries:
        raise RuntimeError("未找到符合条件的图片或文章。")
    images = pictures(entries) if args.include_images else None
    if args.engine == "rapid":
        records = list(transcribe(entries, args.language, rapid_engine(), "RapidOCR"))
    else:
        records = list(transcribe(entries, args.language))
    pages = [p for r in records for p in r["pages"]]
    staged(args.out, lambda p: p.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8"))
    if args.review:
        staged(args.review, lambda p: review(p, records, images))
    result = dict(articles=len(records), recognized=sum(bool(r["ocr_text"]) for r in records),
                  images=len(pages), with_text=sum(bool(p["lines"]) for p in pages),
                  repeated_only=sum(p["weak"] for p in pages),
                  uncertain_lines=sum(r["uncertain_lines"] for r in records),
                  unreadable=sum("error" in p for p in pages), notes=notes)
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result["unreadable"] or not result["recognized"] else 0


def register(sub):
    p = sub.add_parser("ocr", help="Windows 离线识别短文和纯图文章的本地图片，单独保存待核稿", allow_abbrev=False)
    p.add_argument("--source", type=Path, required=True, help="本地微信 HTML 文件或目录，支持同名 Word 中的图片")
    p.add_argument("--screenshots", action="store_true", help="改为识别指定的本机截图或图片目录")
    p.add_argument("--max-chars", type=int, default=99, help="原有正文字符上限，0 只选纯图片")
    p.add_argument("--engine", choices=("windows","rapid"), default="windows", help="Windows 系统 OCR 或本机 RapidOCR")
    p.add_argument("--language", default="zh-Hans-CN")
    p.add_argument("-o", "--out", type=Path, required=True, help="独立的 JSONL，包含图序、文字和行位置")
    p.add_argument("--review", type=Path, help="可检索和校对的离线 HTML 复核页")
    p.add_argument("--include-images",action="store_true",help="在复核页中嵌入本机原图，最多 96 MiB，仅供个人核对")
    p.set_defaults(func=run)
