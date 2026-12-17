"""Windows 系统代理开关（当前用户 Internet Settings 注册表）。"""
from __future__ import annotations

import ctypes
import json
import platform

from . import config

_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


def supported() -> bool:
    return platform.system() == "Windows"


def _notify() -> None:
    try:
        wininet = ctypes.windll.wininet
        wininet.InternetSetOptionW(0, 39, 0, 0)  # INTERNET_OPTION_SETTINGS_CHANGED
        wininet.InternetSetOptionW(0, 37, 0, 0)  # INTERNET_OPTION_REFRESH
    except Exception:
        pass


def get_state() -> dict:
    if not supported():
        return {"supported": False}
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY, 0, winreg.KEY_READ) as k:
        def val(name):
            try:
                return winreg.QueryValueEx(k, name)[0]
            except FileNotFoundError:
                return None

        return {
            "supported": True,
            "proxy_enable": int(val("ProxyEnable") or 0),
            "proxy_server": val("ProxyServer") or "",
            "proxy_override": val("ProxyOverride") or "",
            "auto_config_url": val("AutoConfigURL") or "",
        }


def _apply(enable: int, server: str | None = None) -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, "ProxyEnable", 0, winreg.REG_DWORD, int(enable))
        if server is not None:
            winreg.SetValueEx(k, "ProxyServer", 0, winreg.REG_SZ, server)
    _notify()


def enable_local(port: int, host: str = "127.0.0.1") -> dict:
    """把系统代理切到本机 mitmproxy；首次切换前把原状态备份到 data/proxy_backup.json。"""
    if not supported():
        raise RuntimeError("系统代理切换仅支持 Windows；其它系统请手动把 HTTP 代理设为 127.0.0.1:%d" % port)
    before = get_state()
    bp = config.proxy_backup_path()
    if not bp.exists():
        bp.write_text(json.dumps(before, ensure_ascii=False, indent=2), encoding="utf-8")
    _apply(1, f"{host}:{port}")
    return before


def restore() -> str:
    """按备份还原系统代理；没有备份就关闭代理。返回还原后的描述。"""
    if not supported():
        raise RuntimeError("系统代理切换仅支持 Windows")
    bp = config.proxy_backup_path()
    if bp.exists():
        try:
            saved = json.loads(bp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = None
        if saved and saved.get("proxy_enable"):
            _apply(1, saved.get("proxy_server") or None)
            msg = f"已还原为原代理：{saved.get('proxy_server')}"
        else:
            _apply(0)
            msg = "已关闭系统代理"
        try:
            bp.unlink()
        except OSError:
            pass
        return msg
    _apply(0)
    return "已关闭系统代理（没有找到备份）"
