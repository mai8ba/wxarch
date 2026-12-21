"""macOS 代理切换：只让 mp.weixin.qq.com 走本地代理（PAC 域名白名单），其余流量走回原代理。

为什么用 PAC 而不是手动系统代理：
  macOS 的 HTTP/HTTPS 系统代理是全局设置，没有"只对某个 App"的开关。手动代理会把所有
  走系统代理的应用都切到本地，覆盖用户原有的 VPN 代理。PAC（自动代理配置）可以按域名分流：
  只有 mp.weixin.qq.com 走本地采集代理，其他域名仍返回用户原本的代理（或 DIRECT），
  所以不影响其他网站和应用。抓完立刻还原原设置。
"""
from __future__ import annotations

import json
import platform
import subprocess
from pathlib import Path

from . import config

NETWORKSETUP = "/usr/sbin/networksetup"
TARGET_HOST = "mp.weixin.qq.com"


def supported() -> bool:
    return platform.system() == "Darwin"


def _run(*args: str) -> tuple[str, str]:
    try:
        p = subprocess.run([NETWORKSETUP, *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        return "", str(exc)
    return p.stdout or "", p.stderr or ""


def services() -> list[str]:
    out, _ = _run("-listallnetworkservices")
    result = []
    for line in out.splitlines():
        s = line.strip()
        if not s or s.startswith("An asterisk") or s.startswith("*"):
            continue
        result.append(s)
    return result


def _parse_proxy(text: str) -> dict:
    d = {"enabled": False, "server": "", "port": ""}
    for line in text.splitlines():
        if line.startswith("Enabled:"):
            d["enabled"] = line.split(":", 1)[1].strip().lower() == "yes"
        elif line.startswith("Server:"):
            d["server"] = line.split(":", 1)[1].strip()
        elif line.startswith("Port:"):
            d["port"] = line.split(":", 1)[1].strip()
    return d


def _parse_autoproxy(text: str) -> dict:
    d = {"enabled": False, "url": ""}
    for line in text.splitlines():
        if line.startswith("Enabled:"):
            d["enabled"] = line.split(":", 1)[1].strip().lower() == "yes"
        elif line.startswith("URL:"):
            d["url"] = line.split(":", 1)[1].strip()
    return d


def get_state() -> dict:
    state = {}
    for svc in services():
        state[svc] = {
            "web": _parse_proxy(_run("-getwebproxy", svc)[0]),
            "secure": _parse_proxy(_run("-getsecurewebproxy", svc)[0]),
            "autoproxy": _parse_autoproxy(_run("-getautoproxyurl", svc)[0]),
        }
    return state


def fallback_proxy(state: dict | None = None) -> str:
    """用户原本的代理（PAC 里对非目标域名返回它），没有则 DIRECT。"""
    state = state if state is not None else get_state()
    for svc in state.values():
        w = svc.get("web") or {}
        if w.get("enabled") and w.get("server") and w.get("port"):
            return f"PROXY {w['server']}:{w['port']}"
    return "DIRECT"


def pac_text(local_port: int, fallback: str = "DIRECT") -> str:
    return (
        "function FindProxyForURL(url, host) {\n"
        f'  if (host === "{TARGET_HOST}") return "PROXY 127.0.0.1:{int(local_port)}";\n'
        f'  return "{fallback}";\n'
        "}\n"
    )


def enable_pac(local_port: int, pac_url: str) -> dict:
    """把各网络服务的自动代理配置指向 pac_url（只拦目标域名）；返回切换前快照。"""
    before = get_state()
    bp = config.proxy_backup_path()
    if not bp.exists():
        bp.write_text(json.dumps({"platform": "darwin", "state": before}, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    for svc in services():
        _run("-setautoproxyurl", svc, pac_url)
        _run("-setautoproxystate", svc, "on")
    return before


def restore() -> str:
    """按备份还原 macOS 代理（自动代理 URL 与手动代理状态）。"""
    bp = config.proxy_backup_path()
    if not bp.exists():
        return "没有找到代理备份，未做还原。"
    try:
        saved = json.loads(bp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "代理备份损坏，请手动检查系统代理设置。"
    if saved.get("platform") != "darwin":
        return "代理备份不是 macOS 的，跳过。"
    state = saved.get("state") or {}
    for svc, st in state.items():
        w = st.get("web") or {}
        s = st.get("secure") or {}
        ap = st.get("autoproxy") or {}
        if w.get("enabled"):
            if w.get("server") and w.get("port"):
                _run("-setwebproxy", svc, w["server"], str(w["port"]))
            _run("-setwebproxystate", svc, "on")
        else:
            _run("-setwebproxystate", svc, "off")
        if s.get("enabled"):
            if s.get("server") and s.get("port"):
                _run("-setsecurewebproxy", svc, s["server"], str(s["port"]))
            _run("-setsecurewebproxystate", svc, "on")
        else:
            _run("-setsecurewebproxystate", svc, "off")
        if ap.get("enabled") and ap.get("url"):
            _run("-setautoproxyurl", svc, ap["url"])
            _run("-setautoproxystate", svc, "on")
        else:
            _run("-setautoproxystate", svc, "off")
    try:
        bp.unlink()
    except OSError:
        pass
    return "已还原 macOS 代理设置"
