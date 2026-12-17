"""CLI 冒烟测试（子进程 + 本机 HTTP 服务）。运行：python tests/test_cli.py"""
import functools
import http.server
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def run_cli(args, home, input_text=None):
    env = os.environ.copy()
    env["WXARCH_HOME"] = str(home)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "wxarch", *args], cwd=str(ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class TestCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_help(self):
        r = run_cli(["--help"], self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        for cmd in ("capture", "list", "fetch", "fetch-url", "probe", "status", "proxy", "creds", "import"):
            self.assertIn(cmd, r.stdout)

    def test_creds_set_and_list(self):
        url = ("https://mp.weixin.qq.com/mp/profile_ext?action=getmsg&__biz=MzE5ODQwNjUwNg%3D%3D"
               "&key=TESTKEY&uin=123&pass_ticket=PT&f=json&offset=0")
        r = run_cli(["creds", "set", "--url", url], self.home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("已保存凭证", r.stdout)
        r2 = run_cli(["creds", "list"], self.home)
        self.assertIn("MzE5ODQwNjUwNg==", r2.stdout)
        self.assertIn("key,uin,pass_ticket", r2.stdout)
        r3 = run_cli(["creds", "set", "--url", "https://mp.weixin.qq.com/s/abc"], self.home)
        self.assertEqual(r3.returncode, 1)

    def test_fetch_url_end_to_end(self):
        # 本机起一个静态服务：提供改写为本地图片地址的样例文章
        serve_dir = self.home / "www"
        serve_dir.mkdir()
        (serve_dir / "img.jpg").write_bytes(b"\xff\xd8\xffFAKEJPEG")
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(serve_dir)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            port = server.server_port
            html = (FIXTURES / "sample_article.html").read_text(encoding="utf-8")
            html = html.replace("https://mmbiz.qpic.cn/mmbiz_jpg/abc/640?wx_fmt=jpeg&amp;from=appmsg",
                                f"http://127.0.0.1:{port}/img.jpg")
            (serve_dir / "article.html").write_text(html, encoding="utf-8")

            import json as _json
            rp = run_cli(["probe", f"http://127.0.0.1:{port}/article.html", "--json"], self.home)
            self.assertEqual(rp.returncode, 0, rp.stdout + rp.stderr)
            info = _json.loads(rp.stdout)
            self.assertEqual(info["account"], "测试公众号")
            self.assertEqual(info["biz"], "MzE5ODQwNjUwNg==")
            self.assertEqual(info["title"], "测试文章 & 标题")

            r = run_cli(["fetch-url", f"http://127.0.0.1:{port}/article.html"], self.home)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("已归档", r.stdout)
            self.assertIn("测试公众号", r.stdout)
            self.assertIn("图片：2/2", r.stdout)
            d = self.home / "archive" / "测试公众号_NjUwNg" / "2026-10-18_1053_测试文章 & 标题"
            self.assertTrue((d / "index.md").exists())
            self.assertEqual((d / "images" / "001.jpg").read_bytes(), b"\xff\xd8\xffFAKEJPEG")
            self.assertTrue((d / "meta.json").exists())

            r2 = run_cli(["status"], self.home)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("测试公众号", r2.stdout)
            self.assertIn("done 1", r2.stdout)
        finally:
            server.shutdown()
            server.server_close()

    def test_status_empty(self):
        r = run_cli(["status"], self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("暂无数据", r.stdout)

    def test_list_without_creds_fails_cleanly(self):
        r = run_cli(["list"], self.home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("没有可用凭证", r.stdout)


if __name__ == "__main__":
    unittest.main()
