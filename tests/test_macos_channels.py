"""macOS 通道离线回归：不联网、不读真实微信/微信读书数据。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from wxarch import macfull, weread, urls


class MacfullTest(unittest.TestCase):
    def test_normalize_alias_fields(self):
        d = macfull._normalize({"__biz": "MzI1", "authorId": "gh_x", "cookie": "a=b"})
        self.assertEqual(d["biz"], "MzI1")
        self.assertEqual(d["author_id"], "gh_x")
        self.assertEqual(d["cookie"], "a=b")

    def test_validate_requires_biz_author_cookie(self):
        ok, why = macfull.validate({"biz": "MzI1", "author_id": "gh_x", "cookie": "a=b"})
        self.assertTrue(ok, why)
        ok, why = macfull.validate({"biz": "", "author_id": "gh_x", "cookie": "a=b"})
        self.assertFalse(ok)
        self.assertIn("biz", why)

    def test_page_url_cursor_and_params(self):
        cred = {"biz": "MzI1", "author_id": "gh_x", "appmsg_token": "tok", "cookie": "a=b"}
        u1 = macfull._page_url(macfull._normalize(cred), "")
        u2 = macfull._page_url(macfull._normalize(cred), "2650000001")
        self.assertIn("action=get_articles", u1)
        self.assertIn("author_id=gh_x", u1)
        self.assertNotIn("from_article_id", u1)
        self.assertIn("from_article_id=2650000001", u2)

    def test_fetch_history_pagination_and_dedup(self):
        """两页 + 重复 mid，验证游标前进、去重、长链生成。"""
        cred = {"biz": "MzI1", "author_id": "gh_x", "cookie": "a=b"}
        pages = [
            {"ret": 0, "articles": [
                {"mid": "2650000002", "title": "第二篇", "publish_time": 100},
                {"mid": "2650000001", "title": "第一篇", "publish_time": 200},
            ]},
            {"ret": 0, "articles": [
                {"mid": "2650000001", "title": "重复", "publish_time": 200},
                {"mid": "2650000000", "title": "第三篇", "publish_time": 300},
            ]},
            {"ret": 0, "articles": []},
        ]
        seen_from = []

        class FakeClient:
            def get(self, url, headers=None):
                from urllib.parse import urlparse, parse_qs
                q = parse_qs(urlparse(url).query)
                seen_from.append(q.get("from_article_id", [""])[0])
                import types
                return types.SimpleNamespace(status_code=200, json=lambda: pages[len(seen_from) - 1])
            def close(self):
                pass

        arts, stats = macfull.fetch_history(cred, delay=0, client=FakeClient(), log=lambda *_: None)
        self.assertEqual(stats["new"], 3)          # 4 条里有 1 条重复
        self.assertEqual(len(arts), 3)
        self.assertEqual(seen_from[0], "")          # 首页无游标
        self.assertEqual(seen_from[1], "2650000001")  # 第二页用第一篇的 mid
        for a in arts:
            self.assertTrue(a["url"].startswith("https://mp.weixin.qq.com/s?"))
            self.assertIn("__biz=MzI1", a["url"])

    def test_fetch_history_expired_credential(self):
        cred = {"biz": "MzI1", "author_id": "gh_x", "cookie": "a=b"}
        import types
        class FakeClient:
            def get(self, url, headers=None):
                return types.SimpleNamespace(status_code=200, json=lambda: {"ret": -3})
            def close(self):
                pass
        with self.assertRaises(RuntimeError) as cm:
            macfull.fetch_history(cred, delay=0, client=FakeClient())
        self.assertIn("过期", str(cm.exception))

    def test_load_credentials_mpjson_shape(self):
        """dingaiminGIT 的 mp.json 是 {biz: {...}} 形状。"""
        data = {"MzI1": {"author_id": "gh_x", "cookie": "a=b", "appmsg_token": "t"}}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(data, f)
            path = f.name
        try:
            creds = macfull.load_credentials(path)
            self.assertEqual(len(creds), 1)
            self.assertEqual(creds[0]["biz"], "MzI1")
        finally:
            Path(path).unlink()


class WereadTest(unittest.TestCase):
    def test_extract_items_flattens_sources(self):
        result = {"sources": [
            {"name": "猪先生", "items": [
                {"t": 100, "title": "标题一", "url": "https://mp.weixin.qq.com/s/abc"},
                {"t": 200, "title": "", "url": "https://mp.weixin.qq.com/s/def"},
            ]},
            {"name": "失败号", "err": "boom", "items": []},
        ]}
        items = weread._extract_items(result)
        self.assertEqual(len(items), 1)  # 空标题被过滤
        self.assertEqual(items[0]["account"], "猪先生")

    def test_check_env_reports_missing_tool(self):
        with patch.dict("os.environ", {"WEREAD_TOOL_DIR": "/nonexistent/weread"}):
            ok, msg = weread.check_env()
        self.assertFalse(ok)
        self.assertIn("weread", msg.lower())


if __name__ == "__main__":
    unittest.main()


class AlbumTest(unittest.TestCase):
    def test_discover_albums(self):
        from wxarch import album
        class FakeClient:
            def get(self, url, **kw):
                import types
                return types.SimpleNamespace(status_code=200, text='<html>album_id=3802317820516188162,album_id:"4248450045231759364"</html>')
        with patch.object(album.pipeline, "fetch_html", return_value="album_id=3802317820516188162 album_id=4248450045231759364"):
            ids = album.discover_albums(FakeClient(), "https://mp.weixin.qq.com/s/x", log=lambda *_: None)
        self.assertEqual(len(ids), 2)

    def test_fetch_album_pagination(self):
        from wxarch import album
        pages = [
            {"getalbum_resp": {"base_info": {"article_count": "3"}, "article_list": [
                {"msgid": "2650000002", "itemidx": "1", "url": "https://mp.weixin.qq.com/s?__biz=MzI1&mid=2650000002&idx=1&sn=x", "title": "二", "create_time": "100"},
                {"msgid": "2650000001", "itemidx": "1", "url": "https://mp.weixin.qq.com/s?__biz=MzI1&mid=2650000001&idx=1&sn=y", "title": "一", "create_time": "200"},
            ]}},
            {"getalbum_resp": {"base_info": {"article_count": "3"}, "article_list": [
                {"msgid": "2650000001", "itemidx": "1", "url": "https://mp.weixin.qq.com/s?__biz=MzI1&mid=2650000001&idx=1&sn=y", "title": "一重复", "create_time": "200"},
            ]}},
            {"getalbum_resp": {"article_list": []}},
        ]
        calls = []
        class FakeClient:
            def get(self, url, params=None, headers=None):
                import types
                calls.append(dict(params or {}))
                return types.SimpleNamespace(status_code=200, text=json.dumps(pages[len(calls)-1]))
        items, stats = album.fetch_album(FakeClient(), "MzI1", "3802317820516188162", delay=0)
        self.assertEqual(stats["new"], 2)
        self.assertEqual(len(items), 2)
        self.assertIn("begin_msgid", calls[1])
        self.assertEqual(calls[1]["begin_msgid"], "2650000001")


class MacLoginTest(unittest.TestCase):
    def test_pac_only_weixin(self):
        from wxarch import macproxy
        pac = macproxy.pac_text(8899, "PROXY 127.0.0.1:7897")
        self.assertIn('host === "mp.weixin.qq.com"', pac)
        self.assertIn("PROXY 127.0.0.1:8899", pac)
        self.assertIn("PROXY 127.0.0.1:7897", pac)

    def test_inject_html_adds_script_and_nonce(self):
        from wxarch import maclogin
        html = "<html><body><div id='js_content'>hi</div></body></html>"
        out = maclogin.inject_html(html, 12345, nonce="abc123")
        self.assertIn('<script nonce="abc123">', out)
        self.assertIn("127.0.0.1:12345/cred", out)
        self.assertIn("author_id", out)
        self.assertLess(out.index("127.0.0.1:12345"), out.index("</body>"))

    def test_csp_nonce_parse(self):
        from wxarch import maclogin
        h = {"content-security-policy": "script-src 'unsafe-eval' 'nonce-998877' 'strict-dynamic'"}
        self.assertEqual(maclogin._csp_nonce(h), "998877")
        self.assertEqual(maclogin._csp_nonce({}), "")

    def test_sink_accepts_valid_cred_and_rejects_bad(self):
        from wxarch import maclogin
        s = maclogin._CredSink()
        self.assertFalse(s.offer({"biz": "", "author_id": "x"}))
        self.assertFalse(s.offer({"biz": "MzI1", "author_id": ""}))
        self.assertTrue(s.offer({"biz": "MzI1", "author_id": "ofMo", "uin": "u", "key": "k", "pass_ticket": "p"}))
        self.assertTrue(s.event.is_set())
        self.assertEqual(s.cred["biz"], "MzI1")

    def test_macfull_validate_allows_cookie_exchange_fields(self):
        from wxarch import macfull
        ok, why = macfull.validate({"biz": "MzI1", "author_id": "gh_x", "uin": "u", "key": "k", "pass_ticket": "p"})
        self.assertTrue(ok, why)
        ok, why = macfull.validate({"biz": "MzI1", "author_id": "gh_x"})
        self.assertFalse(ok)


class ExtractFallbackTest(unittest.TestCase):
    def test_read_js_string_unescape(self):
        from wxarch import extract
        raw = "var x = { content_noencode: '第一行\\x0a\\x3cb\\x3e第二行\\x3c/b\\x3e', other: 1 }"
        self.assertEqual(extract._read_js_string(raw, "content_noencode"), "第一行\n<b>第二行</b>")

    def test_fallback_content_el(self):
        from wxarch import extract
        class Doc:
            pass
        raw = "window.cgiDataNew = { content_noencode: 'hello\\x0aworld' }"
        el = extract._fallback_content_el(Doc(), raw)
        self.assertIsNotNone(el)
        self.assertIn("hello", "".join(el.itertext()))
        self.assertIsNone(extract._fallback_content_el(Doc(), "nope"))


class InjectAddonCompatTest(unittest.TestCase):
    def test_response_injects_with_new_mitmproxy(self):
        """新版 mitmproxy get_text 无 strip 参数；注入必须仍能工作。"""
        from wxarch import maclogin
        class Resp:
            status_code = 200
            headers = {"content-type": "text/html"}
            text = ""
            def get_text(self):  # 新版签名：无 strip 参数
                return "<html><body><div id='js_content'>var author_id='x';msg_title='t';cgiDataNew={}</div></body></html>"
        class Req:
            host = "mp.weixin.qq.com"
        class Flow:
            request = Req()
            response = Resp()
        flow = Flow()
        addon = maclogin._InjectAddon(9999, log=lambda *a: None)
        addon.response(flow)
        self.assertIn("9999/cred", flow.response.text)
        self.assertEqual(addon._injected, 1)


class SinkAuthorIdTest(unittest.TestCase):
    def test_reject_gh_prefix_author_id(self):
        from wxarch import maclogin
        s = maclogin._CredSink()
        # gh_ 号不是有效 author_id，应拒绝
        self.assertFalse(s.offer({"biz": "MzI1", "author_id": "gh_ab0e34253883",
                                   "uin": "u", "key": "k", "pass_ticket": "p"}))
        self.assertIsNone(s.cred)
        # 真 author_id 应接受
        self.assertTrue(s.offer({"biz": "MzI1", "author_id": "ofMoI4xxEB4KjcLbkAnqPSQA5LNo",
                                  "uin": "u", "key": "k", "pass_ticket": "p"}))
        self.assertEqual(s.cred["author_id"], "ofMoI4xxEB4KjcLbkAnqPSQA5LNo")


class AuthorIdExtractTest(unittest.TestCase):
    def test_extract_author_id_ignores_gh(self):
        from wxarch import maclogin
        html = 'var author_id = "ofMoI4xxEB4KjcLbkAnqPSQA5LNo"; var user_name = "gh_ab0e";'
        self.assertEqual(maclogin._extract_author_id(html), "ofMoI4xxEB4KjcLbkAnqPSQA5LNo")

    def test_extract_author_id_skips_gh_only(self):
        from wxarch import maclogin
        self.assertEqual(maclogin._extract_author_id("var author_id = 'gh_abc';"), "")

    def test_inject_embeds_author_hint(self):
        from wxarch import maclogin
        out = maclogin.inject_html("<html><body>x</body></html>", 9999, "", "ofMoTEST")
        self.assertIn("ofMoTEST", out)
        self.assertIn("9999/cred", out)
