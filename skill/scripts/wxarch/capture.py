"""本地代理抓包：从电脑版微信的公众号页面请求里截获 getmsg 凭证与文章列表。"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

from . import config, db, proxy
from .lister import parse_getmsg

DEBUG = bool(os.environ.get("WXARCH_DEBUG"))


class CaptureAddon:
    def __init__(self, once: bool = False, log=print):
        self.once = once
        self.log = log
        self._last_cred: tuple | None = None
        self._stop_scheduled = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._master = None

    def _getmsg_query(self, flow) -> dict | None:
        try:
            u = urlparse(flow.request.url)
        except ValueError:
            return None
        if u.hostname != "mp.weixin.qq.com":
            if DEBUG and (u.hostname or "").endswith(("qq.com", "weixin.com")):
                keys = ",".join(sorted(k for k in parse_qsl(u.query, keep_blank_values=True)))[:120]
                self.log(f"[debug] {flow.request.method} https://{u.hostname}{u.path}  keys=[{keys}]")
            return None
        q = dict(parse_qsl(u.query, keep_blank_values=True))
        if DEBUG:
            keys = ",".join(sorted(q.keys()))[:180]
            self.log(f"[debug] {flow.request.method} https://{u.hostname}{u.path}  keys=[{keys}]")
        if u.path != "/mp/profile_ext":
            return None
        if q.get("action") == "getmsg" and q.get("__biz") and q.get("key"):
            return q
        return None

    def _schedule_stop(self, delay: float = 2.0) -> None:
        if not (self.once and self._master is not None and not self._stop_scheduled):
            return
        self._stop_scheduled = True
        loop = self._loop or asyncio.get_event_loop()
        loop.call_later(delay, self._master.shutdown)

    def request(self, flow) -> None:
        q = self._getmsg_query(flow)
        if not q:
            return
        ident = (q["__biz"], (q.get("key") or "")[:10])
        if ident != self._last_cred:
            db.save_creds(q["__biz"], q)
            self._last_cred = ident
            self.log(f"[{time.strftime('%H:%M:%S')}] 已捕获凭证 biz={q['__biz']}")
        self._schedule_stop(2.5)

    def response(self, flow) -> None:
        q = self._getmsg_query(flow)
        resp = getattr(flow, "response", None)
        if not q or resp is None or resp.status_code != 200:
            return
        try:
            text = resp.get_text()
        except Exception:
            return
        if not text:
            return
        try:
            payload = json.loads(text)
            page = parse_getmsg(payload)
        except Exception as exc:
            self.log(f"[{time.strftime('%H:%M:%S')}] getmsg 返回异常：{exc}")
            return
        db.ensure_account(q["__biz"])
        ins, dup = db.upsert_articles(page.items)
        self.log(f"[{time.strftime('%H:%M:%S')}] 截到列表：本页新增 {ins} 篇，重复 {dup} 篇，跳过 {page.skipped} 条"
                 + ("" if page.can_continue else "（已是最后一页）"))
        self._schedule_stop(1.5)


def run(port: int = 8899, auto_proxy: bool = True, once: bool = False,
        duration: float = 0.0, upstream: str = "", log=print) -> int:
    """启动 mitmproxy 监听本机端口；Ctrl+C / --once / --duration 都会优雅退出并还原系统代理。"""
    from mitmproxy import options
    from mitmproxy.tools.dump import DumpMaster

    cert = Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.cer"
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    # DumpMaster 的构造要求当前线程已有事件循环，所以先建 loop 再建 master
    async def _main() -> None:
        opts = options.Options(listen_host="127.0.0.1", listen_port=port)
        if upstream:
            opts.set("mode", [f"upstream:{upstream}"])
        master = DumpMaster(opts, with_termlog=False, with_dumper=False)
        addon = CaptureAddon(once=once, log=log)
        master.addons.add(addon)
        addon._loop = asyncio.get_running_loop()
        addon._master = master

        log(f"抓包已启动，监听 127.0.0.1:{port}。")
        log("现在请到电脑版微信里：打开目标公众号的主页（或在任意一篇文章里点公众号名），触发文章列表加载。")
        log("--once 模式下抓到凭证会自动退出；否则按 Ctrl+C 结束。")
        log(f"若微信里页面打不开或证书报错：运行 `wxarch cert --install`（证书路径：{cert}）")

        task = asyncio.create_task(master.run())
        if duration and duration > 0:
            done, _ = await asyncio.wait({task}, timeout=duration)
            if not done:
                log(f"已到 {duration:.0f} 秒，自动结束抓包")
                master.shutdown()
                await task
        else:
            await task

    if auto_proxy and proxy.supported():
        try:
            before = proxy.enable_local(port)
            origin = before.get("proxy_server") if before.get("proxy_enable") else "直连"
            log(f"系统代理已切到 127.0.0.1:{port}（原：{origin}），退出时自动还原")
        except Exception as exc:
            log(f"警告：切换系统代理失败（{exc}）；请手动把系统代理设为 127.0.0.1:{port}")
    elif not auto_proxy:
        log(f"未自动切换系统代理：请手动把系统 HTTP 代理设为 127.0.0.1:{port}")

    code = 0
    try:
        loop.run_until_complete(_main())
    except KeyboardInterrupt:
        log("收到中断，正在收尾…")
    except Exception as exc:
        code = 1
        log(f"抓包异常：{exc}")
    finally:
        try:
            if proxy.supported() and config.proxy_backup_path().exists():
                log(proxy.restore())
        except Exception as exc:
            log(f"还原系统代理失败：{exc}；请手动运行 `wxarch proxy off`")
        try:
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        except Exception:
            pass
        try:
            loop.close()
        except Exception:
            pass
    return code
