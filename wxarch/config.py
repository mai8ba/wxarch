"""全局配置：路径与请求头。"""
from __future__ import annotations

import os
from pathlib import Path

# 数据根目录：默认当前工作目录，可用环境变量 WXARCH_HOME 覆盖
ROOT = Path(os.environ.get("WXARCH_HOME") or os.getcwd()).resolve()

# 模拟电脑版微信内置浏览器（请求 getmsg 接口时用）
WECHAT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36 MicroMessenger/7.0.20.1781(0x6700143B) "
    "WindowsWechat(0x63090a13) UnifiedPCWindowsWechat(0xf254053e) XWEB/12001 Flue"
)

# 抓公开文章页时用普通浏览器 UA
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)


def set_root(path) -> Path:
    """测试或嵌入调用时切换数据根目录。"""
    global ROOT
    ROOT = Path(path).resolve()
    return ROOT


def data_dir() -> Path:
    d = ROOT / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path() -> Path:
    return data_dir() / "wxarch.db"


def archive_dir() -> Path:
    d = ROOT / "archive"
    d.mkdir(parents=True, exist_ok=True)
    return d


def proxy_backup_path() -> Path:
    return data_dir() / "proxy_backup.json"
