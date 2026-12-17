"""从电脑版微信进程内存里提取公众号文章链接（微信 4.x 新版主页抓包失效时的替代办法）。

原理：新版公众号主页（SPA）的列表接口不走系统代理，抓包拿不到 getmsg 凭证；
但页面把已加载的文章对象（含带 chksm 的长链接）放在内置浏览器进程内存里。
本工具扫描 WeChatAppEx.exe / Weixin.exe 的可读内存，捞出入参合法的文章链接并去重。

前提：
  1. Windows 64 位、电脑版微信已登录；需要 psutil（`pip install psutil`）
  2. 先在微信内置浏览器里打开目标公众号主页，并一直向下滑到出现「已无更多消息」
  3. 页面加载完后尽快运行本工具（页面关闭/切换后内存可能被回收）

用法：
  python tools/harvest_mem.py --biz MjM5NTAzMDYxMQ== --out links.txt
  wxarch import links.txt
  wxarch fetch --biz MjM5NTAzMDYxMQ== --md-only

注意：
  - 只提取带 chksm 的长链接（__biz+mid+idx+sn 不带 chksm 的长链接现在会被微信 302 到验证页）
  - 输出按 mid 倒序（新的在前）；同 (mid, idx) 只保留一条
  - 内存里可能有脏数据，已按 mid/idx/sn/chksm 的格式做了校验
"""
from __future__ import annotations

import argparse
import ctypes
import platform
import re
import sys
import time
import urllib.parse
from ctypes import wintypes

IS_WINDOWS = platform.system() == "Windows"

try:
    import psutil
except ImportError:  # pragma: no cover
    print("需要 psutil：pip install psutil", file=sys.stderr)
    raise SystemExit(1)

# Windows 专属 API 延迟到确认平台后再初始化，保证本脚本在 macOS 上可安全 import / --help
k32 = None
if IS_WINDOWS:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.VirtualQueryEx.restype = ctypes.c_size_t
    k32.VirtualQueryEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
    k32.ReadProcessMemory.restype = wintypes.BOOL
    k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

PAT_URL = re.compile(rb"https?://mp\.weixin\.qq\.com/s\?[A-Za-z0-9_=&;%\.\-]{30,400}")
RE_MID = re.compile(r"^\d{8,12}$")
RE_IDX = re.compile(r"^\d{1,2}$")
RE_SN = re.compile(r"^[0-9a-f]{32}$")
RE_CHK = re.compile(r"^[0-9a-f]{32,80}$")
TARGETS = ("wechatappex.exe", "weixin.exe", "wechat.exe")


class MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_ulonglong), ("AllocationBase", ctypes.c_ulonglong),
        ("AllocationProtect", wintypes.DWORD), ("__alignment1", wintypes.DWORD),
        ("RegionSize", ctypes.c_ulonglong), ("State", wintypes.DWORD),
        ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD), ("__alignment2", wintypes.DWORD),
    ]


def scan_pid(pid: int, out: set[bytes]) -> int:
    h = k32.OpenProcess(0x0410, False, pid)  # PROCESS_VM_READ | PROCESS_QUERY_INFORMATION
    if not h:
        return 0
    scanned = 0
    addr = 0
    mbi = MBI()
    carry = b""
    maxaddr = 0x7FFFFFFF0000
    try:
        while addr < maxaddr:
            if not k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
                break
            base, size = mbi.BaseAddress, mbi.RegionSize
            if size == 0:
                break
            prot = mbi.Protect & 0xFF
            if mbi.State == 0x1000 and prot in (0x02, 0x04, 0x08, 0x20, 0x40, 0x80) and not (mbi.Protect & 0x100):
                off = 0
                while off < size:
                    chunk = min(size - off, 4 * 1024 * 1024)
                    buf = ctypes.create_string_buffer(chunk)
                    got = ctypes.c_size_t(0)
                    if k32.ReadProcessMemory(h, ctypes.c_void_p(base + off), buf, chunk, ctypes.byref(got)) and got.value:
                        data = carry + buf.raw[:got.value]
                        scanned += got.value
                        for m in PAT_URL.finditer(data):
                            out.add(m.group(0))
                        carry = data[-400:]
                    if chunk <= 128:
                        break
                    off += chunk - 128
            nxt = base + size
            if nxt <= addr:
                break
            addr = nxt
    finally:
        k32.CloseHandle(h)
    return scanned


def collect_urls() -> set[bytes]:
    if not IS_WINDOWS:
        raise RuntimeError("harvest_mem.py 依赖 Windows 进程内存读取；macOS 请走 capture/list 或外部链接清单 import")
    found: set[bytes] = set()
    pids = []
    for p in psutil.process_iter(["pid", "name"]):
        if (p.info["name"] or "").lower() in TARGETS:
            pids.append(p.info["pid"])
    for pid in pids:
        try:
            scan_pid(pid, found)
        except Exception as exc:  # pragma: no cover
            print(f"  pid={pid} 跳过：{exc}", file=sys.stderr)
    return found


def build_links(raw_urls: set[bytes], biz_filter: str | None) -> list[dict]:
    rows: dict[tuple[str, str], dict] = {}
    for raw in raw_urls:
        u = raw.decode("ascii", "ignore").replace("&amp;", "&")
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
        except ValueError:
            continue
        biz = (q.get("__biz") or [""])[0]
        mid = (q.get("mid") or [""])[0]
        idx = (q.get("idx") or ["1"])[0]
        sn = (q.get("sn") or [""])[0]
        chk = (q.get("chksm") or [""])[0]
        if biz_filter and biz != biz_filter:
            continue
        if not (biz and RE_MID.match(mid) and RE_IDX.match(idx) and RE_SN.match(sn)):
            continue
        if not chk or not RE_CHK.match(chk):   # 没有 chksm 的长链接会被验证页拦，丢弃
            continue
        key = (mid, idx)
        if key not in rows:
            rows[key] = {
                "biz": biz, "mid": mid, "idx": idx, "sn": sn, "chksm": chk,
                "scene": (q.get("scene") or ["126"])[0],
                "sessionid": (q.get("sessionid") or [""])[0],
            }
    return sorted(rows.values(), key=lambda r: int(r["mid"]), reverse=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="从微信进程内存提取公众号文章链接")
    ap.add_argument("--biz", default=None, help="只保留该公众号的 __biz（不填则保留全部）")
    ap.add_argument("--out", default="links.txt", help="输出文件（每行一条链接），默认 links.txt")
    args = ap.parse_args(argv)
    if not IS_WINDOWS:
        print("harvest_mem.py 只支持 Windows（读取微信进程内存）。\n"
              "macOS 请改用：① wxarch capture + list（需手动设系统代理并信任根证书），或 ② 从别的来源拿到链接清单后 wxarch import。",
              file=sys.stderr)
        return 2
    t0 = time.time()
    raw = collect_urls()
    rows = build_links(raw, args.biz)
    if not rows:
        print("没有提取到链接。确认：1) 微信已打开目标公众号主页并滑到「已无更多消息」；2) 用 64 位 Python 运行；3) --biz 是否正确。")
        return 1
    lines = []
    for r in rows:
        u = (f"https://mp.weixin.qq.com/s?__biz={r['biz']}&mid={r['mid']}&idx={r['idx']}&sn={r['sn']}"
             f"&chksm={r['chksm']}&scene={r['scene']}")
        if r["sessionid"]:
            u += f"&sessionid={r['sessionid']}"
        lines.append(u)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    bizs = sorted({r["biz"] for r in rows})
    print(f"内存里扫到原始链接 {len(raw)} 条 → 有效文章 {len(rows)} 篇（{time.time() - t0:.1f}s）")
    print(f"涉及 __biz：{', '.join(bizs[:6])}{' 等' if len(bizs) > 6 else ''}")
    print(f"已写入：{args.out}")
    print("下一步：wxarch import %s && wxarch fetch --biz %s --md-only" % (args.out, bizs[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
