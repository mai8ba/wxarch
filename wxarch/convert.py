"""正文转 Markdown，以及可选的 PDF / DOCX 导出。"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from markdownify import markdownify as _md

from .extract import ParsedArticle
from .urls import ArticleRef, canonical_url

CST = timezone(timedelta(hours=8))


def fmt_time(ts: int) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M")


def build_markdown(parsed: ParsedArticle, ref: ArticleRef | None, url: str = "") -> str:
    lines = [f"# {parsed.title}", ""]
    meta = []
    if parsed.account_name:
        meta.append(f"- 公众号：{parsed.account_name}")
    if parsed.author:
        meta.append(f"- 作者：{parsed.author}")
    if parsed.publish_ts:
        meta.append(f"- 发布时间：{fmt_time(parsed.publish_ts)}")
    link = url or (canonical_url(ref) if ref else "")
    if link:
        meta.append(f"- 原文链接：{link}")
    if meta:
        lines += meta + [""]
    body = _md(parsed.content_fragment or "", heading_style="ATX", bullets="-")
    body = re.sub(r"[ \t]+\n", "\n", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    lines += ["---", "", body, ""]
    return "\n".join(lines)


def strip_images(md: str) -> str:
    """剔除 Markdown 里的图片语法（![...](...)），并压掉多余空行，得到纯文字版。"""
    md = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", md or "")
    lines = [ln.rstrip() for ln in md.splitlines()]
    out: list[str] = []
    blank = 0
    for ln in lines:
        if ln.strip() == "":
            blank += 1
            if blank > 1:
                continue
        else:
            blank = 0
        out.append(ln)
    return "\n".join(out).strip() + "\n"


def _find_browser() -> str | None:
    env = os.environ.get("WXARCH_BROWSER")
    cands = [env] if env else []
    for name in ("msedge", "chrome", "google-chrome", "chromium"):
        p = shutil.which(name)
        if p:
            cands.append(p)
    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    cands += [
        rf"{pf86}\Microsoft\Edge\Application\msedge.exe",
        rf"{pf}\Microsoft\Edge\Application\msedge.exe",
        rf"{pf}\Google\Chrome\Application\chrome.exe",
        rf"{pf86}\Google\Chrome\Application\chrome.exe",
    ]
    if platform.system() == "Darwin":
        home = Path.home()
        cands += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            str(home / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            str(home / "Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            str(home / "Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
    for c in cands:
        if c and Path(c).exists():
            return c
    return None


def html_to_pdf(html_path: Path, pdf_path: Path) -> tuple[bool, str]:
    """用本机 Edge/Chrome 无头模式把离线 HTML 打成 PDF（无需额外 Python 依赖）。

    每次用独立的临时 --user-data-dir，保证多线程/多进程并发打印互不抢锁。
    """
    exe = _find_browser()
    if not exe:
        return False, "未找到 Edge/Chrome，跳过 PDF"
    profile_dir = tempfile.mkdtemp(prefix="wxarch-edge-")
    cmd = [
        exe, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
        "--disable-extensions", "--no-pdf-header-footer", "--allow-file-access-from-files",
        f"--user-data-dir={profile_dir}",
        f"--print-to-pdf={pdf_path.resolve()}", "--virtual-time-budget=8000",
        html_path.resolve().as_uri(),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=120,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"PDF 生成失败：{exc}"
    finally:
        shutil.rmtree(profile_dir, ignore_errors=True)
    if pdf_path.exists() and pdf_path.stat().st_size > 1000:
        return True, ""
    err = (r.stderr or b"").decode("utf-8", "ignore").strip().splitlines()
    return False, "PDF 生成失败：" + (err[-1][:120] if err else "未知错误")


def _find_pandoc() -> str | None:
    """找 pandoc：环境变量 WXARCH_PANDOC → PATH 里的 pandoc → pypandoc-binary 自带的 pandoc。"""
    exe = os.environ.get("WXARCH_PANDOC") or shutil.which("pandoc")
    if exe:
        return exe
    try:  # pip install pypandoc-binary 会自带一个 pandoc 可执行文件（约 30MB）
        import pypandoc
        return pypandoc.get_pandoc_path()
    except Exception:
        return None


def html_to_docx(html_path: Path, docx_path: Path) -> tuple[bool, str]:
    """用 pandoc 把离线 HTML 转 Word；找不到 pandoc 时给出安装提示。"""
    pandoc = _find_pandoc()
    if not pandoc:
        return False, "未安装 pandoc，跳过 Word（可选：pip install pypandoc-binary，或 https://pandoc.org/installing.html）"
    out = docx_path.resolve()
    cmd = [pandoc, html_path.name, "-f", "html", "-t", "docx", "-o", str(out), "--resource-path", "."]
    try:
        r = subprocess.run(cmd, cwd=str(html_path.parent), capture_output=True, timeout=120,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"Word 生成失败：{exc}"
    if out.exists() and out.stat().st_size > 500:
        return True, ""
    err = (r.stderr or b"").decode("utf-8", "ignore").strip().splitlines()
    return False, "Word 生成失败：" + (err[-1][:120] if err else "未知错误")
