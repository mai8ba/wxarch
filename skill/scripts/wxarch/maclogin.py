"""macOS 无界面凭证采集：本地 HTTPS 代理 + 文章页注入，读出微信自带临时凭证。

原理（提取自 dingaiminGIT/wechat-article-batch-downloader）：
  1. 在 127.0.0.1 起一个本地 HTTPS 代理（mitmproxy）。
  2. 用 PAC 域名白名单只把 mp.weixin.qq.com 导到这个代理，其余流量仍走用户原代理
     （如 VPN 127.0.0.1:7897）或 DIRECT，不影响其他应用。
  3. 微信里打开目标公众号任意一篇文章时，拦截文章页 HTML 响应，注入一小段脚本。
  4. 脚本读取页面全局变量里的凭证（uin/key/pass_ticket/appmsg_token/author_id/cookie），
     POST 到本机 127.0.0.1 的接收端。
  5. 拿到凭证后立即还原代理，调 /mp/author 接口拉整号文章清单，可选导入并下载。

安全边界：
- 只拦截 mp.weixin.qq.com 一个域名；PAC 对其它域名返回原代理/DIRECT。
- 退出/异常都会还原系统代理与自动代理配置（finally 里 restore）。
- 不改用户任何账号配置，不上传凭证；凭证只落在本地 data/mp_cred.json。
- 验证码由微信自己控制；本模块不绕过验证、不识别验证码。
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import config, importer, macfull, macproxy

TARGET_HOST = macproxy.TARGET_HOST


def _extract_author_id(html: str) -> str:
    """从文章页 HTML 里抠出真实 author_id（ofMo... 开头，不是 gh_ 号）。"""
    for pat in (
        r'var\s+author_id\s*=\s*["\']([^"\']+)["\']',
        r'author_id\s*[:=]\s*["\']([^"\']+)["\']',
    ):
        for m in re.finditer(pat, html):
            v = m.group(1).strip()
            if v and not v.startswith("gh_"):
                return v
    return ""


def build_js(recv_port: int, author_id_hint: str = "") -> str:
    """注入文章页的脚本：读取页面全局变量里的凭证，发回本机接收端。"""
    hint = author_id_hint.replace("\\", "\\\\").replace("'", "\\'")
    return r"""
(function(){
  function go(){
    try {
      var q = new URLSearchParams(location.search);
      var biz = q.get('__biz') || window.biz || window.__biz || '';
      if (!biz) {
        var as = document.querySelectorAll('a[href]');
        for (var i = 0; i < as.length; i++) {
          try {
            var u = new URL(as[i].href, location.href);
            var b = u.searchParams.get('__biz');
            if (b) { biz = b; break; }
          } catch (e) {}
        }
      }
      var cd = window.cgiData || {};
      var cn = window.cgiDataNew || {};
      // 诊断：把页面里所有可能的凭证候选都探测出来，帮助定位微信 4.x 的变量名
      var probe = {
        uin: window.uin, key: window.key, pass_ticket: window.pass_ticket,
        appmsg_token: window.appmsg_token, author_id: window.author_id,
        biz: window.biz, __biz: window.__biz, nickname: window.nickname,
        cd_keys: (function(){try{return Object.keys(cd).slice(0,60)}catch(e){return []}})(),
        cn_keys: (function(){try{return Object.keys(cn).slice(0,60)}catch(e){return []}})(),
        cd_uin: cd.uin, cd_key: cd.key, cd_pass_ticket: cd.pass_ticket,
        cn_uin: cn.uin, cn_key: cn.key, cn_pass_ticket: cn.pass_ticket,
        authorId: cd.authorId || cn.authorId, user_name: cn.user_name,
        cd_author_id: cd.author_id, cn_author_id: cn.author_id,
        hint: '__AUTHOR_HINT__',
        pathname: location.pathname, cookie_len: (document.cookie||'').length
      };
      try { new Image().src = 'http://127.0.0.1:__RECV__/debug?d=' + encodeURIComponent(JSON.stringify(probe)); } catch(e){}
      var acct = {
        nickname: window.nickname || cd.nick_name || cn.nick_name || document.title || '',
        biz: biz,
        uin: window.uin || cd.uin || cn.uin || '',
        key: window.key || cd.key || cn.key || '',
        refresh_uri: location.href,
        pass_ticket: window.pass_ticket || cd.pass_ticket || cn.pass_ticket || '',
        appmsg_token: window.appmsg_token || cd.appmsg_token || cn.appmsg_token || '',
        author_id: window.author_id || cd.authorId || cd.author_id || cn.authorId || cn.author_id || '__AUTHOR_HINT__' || '',
        cookie: document.cookie || '',
        cookie_expiration: Math.floor(Date.now() / 1000) + 24 * 60 * 60
      };
      var s = JSON.stringify(acct);
      try {
        fetch('http://127.0.0.1:__RECV__/cred', {method: 'POST', mode: 'no-cors',
          headers: {'Content-Type': 'text/plain'}, body: s});
      } catch (e) {}
      try {
        var img = new Image();
        img.src = 'http://127.0.0.1:__RECV__/cred?d=' + encodeURIComponent(s);
      } catch (e) {}
    } catch (e) {}
  }
  go();
  setTimeout(go, 1500);
  setTimeout(go, 3500);
})();
""".replace("__RECV__", str(int(recv_port))).replace("__AUTHOR_HINT__", hint)


def inject_html(html: str, recv_port: int, nonce: str = "", author_id_hint: str = "") -> str:
    """把凭证采集脚本插到 HTML 末尾（带 CSP nonce 时自动带上）。"""
    js = build_js(recv_port, author_id_hint)
    nonce_attr = f' nonce="{nonce}"' if nonce else ""
    tag = f"<script{nonce_attr}>{js}</script>"
    idx = html.lower().rfind("</body>")
    if idx == -1:
        return html + tag
    return html[:idx] + tag + html[idx:]


def _csp_nonce(headers) -> str:
    for key in ("content-security-policy", "content-security-policy-report-only"):
        try:
            v = headers.get(key) or ""
        except Exception:
            v = ""
        m = re.search(r"'nonce-([^']+)'", v)
        if m:
            return m.group(1)
    return ""


class _CredSink:
    def __init__(self, log=None):
        self.event = threading.Event()
        self.cred: dict | None = None
        self.lock = threading.Lock()
        self.log = log

    def _say(self, msg: str):
        if self.log:
            try:
                self.log(msg)
            except Exception:
                pass

    def offer(self, data: dict) -> bool:
        if not isinstance(data, dict):
            return False
        d = macfull._normalize(data)
        ok, why = macfull.validate(d)
        if not ok or not d.get("biz"):
            self._say(f"[凭证被拒] {why or '缺少 biz'}")
            return False
        # gh_ 开头是公众号 gh_ 号，不是 /mp/author 要的 author_id（ofMo...），视为无效
        aid = str(d.get("author_id") or "")
        if aid.startswith("gh_"):
            self._say(f"[凭证被拒] author_id 是 gh_ 号（{aid}），不是真 author_id")
            return False
        with self.lock:
            if self.cred is None:
                self.cred = d
                self.event.set()
            return True


class _RecvHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # 静默
        pass

    def _reply(self, body: bytes = b"", ctype: str = "image/gif", code: int = 200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        try:
            u = urlparse(self.path)
            if u.path == "/cred":
                q = parse_qs(u.query)
                if q.get("d"):
                    self.server.sink.offer(json.loads(q["d"][0]))
                self._reply(b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")
                return
            if u.path == "/debug":
                q = parse_qs(u.query)
                if q.get("d"):
                    try:
                        p = config.data_dir() / "mp_cred_probe.json"
                        p.write_text(json.dumps(json.loads(q["d"][0]), ensure_ascii=False, indent=2), encoding="utf-8")
                    except Exception:
                        pass
                self._reply(b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")
                return
            self._reply(b"", "text/plain", 404)
        except Exception:
            self._reply(b"", "text/plain", 400)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            if self.path.startswith("/cred"):
                self.server.sink.offer(json.loads(raw.decode("utf-8", errors="ignore")))
            self._reply(b"", "text/plain", 200)
        except Exception:
            self._reply(b"", "text/plain", 200)


def _start_receiver(sink: _CredSink) -> tuple[ThreadingHTTPServer, int]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _RecvHandler)
    srv.sink = sink  # type: ignore[attr-defined]
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


class _PacHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        body = self.server.pac.encode("utf-8")  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ns-proxy-autoconfig")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _start_pac_server(pac: str) -> tuple[ThreadingHTTPServer, str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _PacHandler)
    srv.pac = pac  # type: ignore[attr-defined]
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/proxy.pac"


class _InjectAddon:
    def __init__(self, recv_port: int, log=print):
        self.recv_port = recv_port
        self.log = log
        self._injected = 0
        self._seen = 0

    def request(self, flow) -> None:
        try:
            host = (flow.request.host or "").lower()
            if host == TARGET_HOST:
                path = flow.request.path or ""
                if "/mp/jsmonitor" in path:  # 统计打点噪声，不记
                    return
                self._seen += 1
                if self._seen <= 30:
                    self.log(f"[请求] {host}{path[:220]}")
        except Exception:
            pass

    def response(self, flow) -> None:
        try:
            req = flow.request
            resp = getattr(flow, "response", None)
            if resp is None or resp.status_code != 200:
                return
            if (req.host or "").lower() != TARGET_HOST:
                return
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/html" not in ctype:
                return
            # mitmproxy 新版 get_text 参数是 strict、旧版是 strip；无参数调用两边都兼容
            text = resp.get_text()
            if not text or ("cgiDataNew" not in text and "author_id" not in text and "msg_title" not in text):
                return
            nonce = _csp_nonce(resp.headers)
            new_text = inject_html(text, self.recv_port, nonce, _extract_author_id(text))
            # 去掉 CSP 头，避免注入脚本被拦截（页面原有非内联行为不受影响）
            for hk in ("content-security-policy", "content-security-policy-report-only"):
                try:
                    if hk in resp.headers:
                        del resp.headers[hk]
                except Exception:
                    pass
            resp.text = new_text
            self._injected += 1
            if self._injected == 1:
                self.log("[注入] 已向文章页注入凭证采集脚本，正在等微信页面回传…")
        except Exception as exc:
            self.log(f"[注入] 跳过：{exc}")


def _save_cred(cred: dict) -> Path:
    p = config.data_dir() / "mp_cred.json"
    cur: dict = {}
    if p.exists():
        try:
            cur = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cur = {}
    if isinstance(cur, dict) and isinstance(cur.get("articles"), list):
        # 不是 mp.json 形状时重建
        cur = {}
    cur[cred["biz"]] = cred
    p.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def _restore_sys_proxy(flag: bool) -> None:
    if not flag:
        return
    try:
        msg = macproxy.restore()
        print(msg)
    except Exception as exc:
        print(f"还原代理失败：{exc}；请检查系统设置中的代理" )


async def _ensure_cert_async(log=print) -> tuple[bool, str]:
    """确保证书存在并被当前用户信任（不弹管理员密码）。"""
    cert = Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.cer"
    if not cert.exists():
        try:
            from mitmproxy import options
            from mitmproxy.tools.dump import DumpMaster
            opts = options.Options(listen_host="127.0.0.1", listen_port=0)
            m = DumpMaster(opts, with_termlog=False, with_dumper=False)
            t = asyncio.create_task(m.run())
            await asyncio.sleep(0.6)
            m.shutdown()
            try:
                await asyncio.wait_for(t, timeout=4)
            except Exception:
                pass
        except Exception as exc:
            return False, f"生成 mitmproxy 证书失败：{exc}"
    if not cert.exists():
        return False, "mitmproxy 证书不存在"
    import subprocess
    r = subprocess.run(["security", "verify-cert", "-c", str(cert)], capture_output=True, text=True)
    if r.returncode == 0:
        return True, ""
    import ssl
    der = cert.with_suffix(".der")
    try:
        der.write_bytes(ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        return False, f"证书转 DER 失败：{exc}"
    keychain = Path.home() / "Library" / "Keychains" / "login.keychain-db"
    rr = subprocess.run(["security", "add-trusted-cert", "-r", "trustRoot", "-k", str(keychain), str(der)],
                        capture_output=True, text=True)
    if rr.returncode == 0:
        log("已把 mitmproxy 根证书加入当前用户登录钥匙串信任")
        return True, ""
    return False, (rr.stderr or "").strip()[:200]


def run(port: int = 8899, timeout: float = 300, apply: bool = False,
        out: str | None = None, fetch_md: bool = False, no_proxy: bool = False,
        log=print) -> int:
    if not macproxy.supported():
        print("mac-login 仅支持 macOS。")
        return 1
    try:
        from mitmproxy import options
        from mitmproxy.tools.dump import DumpMaster
    except ImportError:
        print("缺少 mitmproxy。请先安装：pip install mitmproxy")
        return 1

    sink = _CredSink(log=log)
    recv_srv, recv_port = _start_receiver(sink)
    pac_srv = None
    proxy_changed = False
    master = None
    # 被 Ctrl+C / SIGTERM 中断时也要还原代理（finally 会执行）
    import signal as _signal
    _prev_handlers = {}

    def _on_signal(signum, frame):
        raise SystemExit(0)

    for _sig in (_signal.SIGTERM, _signal.SIGINT):
        try:
            _prev_handlers[_sig] = _signal.signal(_sig, _on_signal)
        except (ValueError, OSError):
            pass
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        cert_ok, cert_msg = loop.run_until_complete(_ensure_cert_async(log=log))
    except Exception as exc:
        cert_ok, cert_msg = False, str(exc)
    if not cert_ok:
        print(f"提示：未能自动确保证书信任（{cert_msg}）。可运行 `wxarch cert --install` 后再试。")

    before_state = macproxy.get_state() if macproxy.supported() else {}

    async def _wait_cred():
        nonlocal master
        opts = options.Options(listen_host="127.0.0.1", listen_port=port)
        master = DumpMaster(opts, with_termlog=False, with_dumper=False)
        addon = _InjectAddon(recv_port, log=log)
        master.addons.add(addon)
        task = asyncio.create_task(master.run())
        started = time.time()
        got = None
        try:
            while time.time() - started < timeout:
                if sink.event.is_set():
                    got = sink.cred
                    break
                await asyncio.sleep(0.25)
                if task.done():
                    break
        finally:
            try:
                master.shutdown()
            except Exception:
                pass
            try:
                await asyncio.wait_for(task, timeout=5)
            except Exception:
                pass
        return got

    try:
        print(f"本地采集代理将监听 127.0.0.1:{port}")
        if not no_proxy:
            fallback = macproxy.fallback_proxy(before_state)
            pac = macproxy.pac_text(port, fallback)
            pac_srv, pac_url = _start_pac_server(pac)
            macproxy.enable_pac(port, pac_url)
            proxy_changed = True
            print(f"已启用 PAC 域名白名单：仅 {TARGET_HOST} → 本地代理；其他域名继续走 {fallback}")
        else:
            print("未自动切换系统代理（--no-proxy）。请把系统代理或 PAC 手动指向本地端口。")
        print("现在请到电脑版微信里打开目标公众号任意一篇文章（只需打开一篇文章）。")
        print(f"等待凭证（最多 {int(timeout)} 秒）……")
        got = loop.run_until_complete(_wait_cred())
    finally:
        try:
            _restore_sys_proxy(proxy_changed)
        finally:
            for _sig, _h in _prev_handlers.items():
                try:
                    _signal.signal(_sig, _h)
                except (ValueError, OSError):
                    pass
            if pac_srv is not None:
                try:
                    pac_srv.shutdown()
                    pac_srv.server_close()
                except Exception:
                    pass
            try:
                recv_srv.shutdown()
                recv_srv.server_close()
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass

    if not got:
        print("超时未收到凭证。请确认：1) 微信里确实打开了文章页；2) 文章页已加载完；3) 重试一次。")
        return 1
    cred_path = _save_cred(got)
    print(f"已捕获凭证：{got.get('nickname') or '未知公众号'} biz={got['biz']}")
    print(f"凭证已保存：{cred_path}")

    print("\n正在用凭证拉取整号文章清单……")
    try:
        arts, stats = macfull.fetch_history(got, delay=0.4, max_pages=2000, log=log)
    except RuntimeError as exc:
        print(f"拉取清单失败：{exc}")
        return 1
    out_path = Path(out).expanduser() if out else (config.ROOT / "macfull_links.json")
    macfull.write_links_file(arts, out_path)
    print(f"清单：{stats['new']} 篇（{stats['pages']} 页）→ {out_path}")
    if apply:
        res = importer.import_links(str(out_path))
        if res.get("bizs"):
            print("已导入数据库，涉及公众号：" + "、".join(res["bizs"]))
        if fetch_md:
            import subprocess
            env = dict(**__import__("os").environ)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
            print("开始下载正文（纯 MD）……")
            rc = subprocess.call([sys.executable, "-m", "wxarch", "fetch", "--biz", got["biz"],
                                  "--md-only", "--workers", "6", "--delay", "0.5", "--pause-every", "0"], env=env)
            if rc != 0:
                print(f"fetch 退出码 {rc}，可稍后重跑 wxarch fetch --biz {got['biz']} --md-only")
    else:
        print("[只读] 未写入数据库。确认后执行：")
        print(f"  python -m wxarch import {out_path}")
        print(f"  然后：python -m wxarch fetch --biz {got['biz']} --md-only")
    return 0
