"""从微信内置浏览器的公众号主页，用 PageDown 快速翻页采集「标题 / 阅读 / 赞」。

用途：匿名 HTTP 抓文章页拿不到阅读数（cgiDataNew 为空），但微信客户端主页列表
会显示阅读/赞数。本工具读的是微信自己渲染出来的列表数据，不依赖接口。

前置：在微信里打开目标公众号主页（搜一搜 → 点账号卡片），窗口保持可见。
用法：
    python tools/harvest_stats_ui.py --biz MzUzMTgxMzE2OQ== --out stats.json
    python tools/harvest_stats_ui.py --biz MzUzMTgxMzE2OQ== --fill-db
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# 允许从项目外运行脚本，复用本仓库的离线指标解析。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

# uiautomation 在 Windows 上首次导入需要 comtypes 生成目录，置于用户临时目录，
# 避免污染项目与系统目录。
cache = os.path.join(os.environ.get("TEMP", os.getcwd()), "wxarch_uia_gen")
os.makedirs(cache, exist_ok=True)
try:
    import comtypes
    import comtypes.client
    import comtypes.gen

    comtypes.client.gen_dir = cache
    comtypes.gen.__path__ = [cache] + list(comtypes.gen.__path__)
    import uiautomation as auto
except ImportError:
    print("需要 Windows + uiautomation + pyautogui：pip install uiautomation pyautogui pywin32", file=sys.stderr)
    raise SystemExit(2)

import win32gui
import pyautogui


def parse_num(s):
    """仅转换可确定的整数，约数和下界保留界面原值。"""
    from wxarch.library import metric
    kind, n = metric(s)
    return n if kind == "exact" else s if kind in ("lower","approx") else None


def parse_item(name):
    from wxarch.metrics import parse_ui
    return parse_ui(name)


def find_browser() -> tuple[int | None, tuple[int, int, int, int] | None]:
    found = []

    def cb(hwnd, acc):
        if (
            win32gui.IsWindowVisible(hwnd)
            and win32gui.GetClassName(hwnd) == "Chrome_WidgetWin_0"
            and win32gui.GetWindowText(hwnd) == "微信"
        ):
            rect = win32gui.GetWindowRect(hwnd)
            if rect[2] - rect[0] > 800:
                acc.append((hwnd, rect))

    win32gui.EnumWindows(cb, found)
    return found[0] if found else (None, None)


def scan(hwnd: int) -> tuple[dict[str, dict], bool]:
    """返回 {标题: {read, like}} 与是否出现「已无更多消息」。"""
    win = auto.ControlFromHandle(hwnd)
    doc = win.DocumentControl(searchDepth=14)
    if not doc.Exists(0, 0):
        return {}, False
    items: dict[str, dict] = {}
    texts: list[str] = []
    for ctl, _depth in auto.WalkControl(doc, maxDepth=40):
        try:
            if ctl.ControlTypeName == "ButtonControl" and "article-item" in (ctl.ClassName or ""):
                title, read, like = parse_item(ctl.Name)
                if title:
                    items[title] = {"read": read, "like": like, **({"ambiguous": True} if title in items else {})}
            elif ctl.ControlTypeName == "TextControl" and (ctl.Name or "").strip():
                texts.append(ctl.Name.strip())
        except Exception:
            pass
    return items, any("已无更多消息" in t for t in texts)


def fill_db(biz: str, stats: dict[str, dict]) -> tuple[int, int]:
    """只匹配指定账号的唯一标题，兼容旧 JSON 字段，保留近似值。"""
    from wxarch.metrics import apply_stats
    result = apply_stats(biz, stats, write=True)
    if result.get("ambiguous_titles"):
        print(f"已跳过 {result['ambiguous_titles']} 组重名或歧义标题")
    return result["matched"], result["skipped"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--biz", required=True, help="公众号 __biz，用于 --fill-db")
    ap.add_argument("--out", default=None, help="采集结果 JSON 路径")
    ap.add_argument("--fill-db", action="store_true", help="采集完成后按标题回填数据库")
    ap.add_argument("--max-steps", type=int, default=400, help="最多翻页次数，默认 400")
    ap.add_argument("--settle", type=float, default=0.55, help="每次翻页后等待秒数，默认 0.55")
    ap.add_argument("--stall", type=int, default=8, help="连续 N 次无新增即停止，默认 8")
    args = ap.parse_args(argv)

    hwnd, rect = find_browser()
    if not hwnd:
        print("没找到微信内置浏览器窗口：请先在微信里打开公众号主页（搜一搜 → 点账号卡片）")
        return 2
    print(f"窗口 {hwnd} rect={rect}")

    # 键盘焦点固定在页面区域：点击窗口内偏左空白处，避开文章卡片主体。
    l, t, r, b = rect
    pyautogui.click(l + int((r - l) * 0.12), t + int((b - t) * 0.35))
    time.sleep(0.4)

    all_items: dict[str, dict] = {}
    reached_bottom = False
    stall = 0
    for step in range(args.max_steps):
        hwnd, rect = find_browser()
        if not hwnd:
            print("窗口消失，停止")
            break
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
        time.sleep(0.12)
        items, bottom = scan(hwnd)
        added = 0
        for title, vals in items.items():
            old = all_items.get(title)
            if vals.get("ambiguous") or (old and old.get("ambiguous")):
                all_items[title] = {**vals, "ambiguous": True}
                continue
            if old is None or (old.get("read") is None and vals.get("read") is not None):
                if old is None:
                    added += 1
                all_items[title] = vals
        reached_bottom = bottom
        if step % 5 == 0 or added == 0:
            print(
                f"step {step + 1}: visible={len(items)} added={added} "
                f"total={len(all_items)} bottom={bottom}"
            )
        if bottom:
            print("已到「已无更多消息」")
            break
        stall = stall + 1 if added == 0 else 0
        if stall >= args.stall:
            print(f"连续 {stall} 次无新增，停止")
            break
        pyautogui.press("pagedown")
        time.sleep(args.settle)

    out = args.out or os.path.join(os.environ.get("TEMP", os.getcwd()), "wxarch_stats_ui.json")
    with open(out, "w", encoding="utf-8") as stream:
        json.dump(all_items, stream, ensure_ascii=False)
    print(
        f"DONE titles={len(all_items)} with_read="
        f"{sum(1 for v in all_items.values() if v.get('read') is not None)} "
        f"bottom={reached_bottom} -> {out}"
    )
    if args.fill_db:
        updated, missing = fill_db(args.biz, all_items)
        print(f"DB 回填：更新 {updated} 篇；未匹配 {missing} 篇")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
