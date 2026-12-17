"""getmsg 解析与翻页续抓回归测试（不联网）。运行：python tests/test_getmsg.py"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wxarch import config, db, lister  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
BIZ = "MzE5ODQwNjUwNg=="


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeClient:
    def __init__(self, pages):
        self.pages = pages
        self.offsets = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None, **kwargs):
        self.offsets.append(params["offset"])
        page = self.pages.get(params["offset"])
        if isinstance(page, Exception):
            raise page
        if isinstance(page, dict) and page.get("__raw__"):
            return FakeResponse(None, text=page["text"])
        return FakeResponse(page)


class TestParseGetmsg(unittest.TestCase):
    def test_page1(self):
        page = lister.parse_getmsg(load("getmsg_page1.json"))
        self.assertEqual(page.msg_count, 3)
        self.assertTrue(page.can_continue)
        self.assertEqual(page.next_offset, 20)
        self.assertEqual(page.skipped, 1)  # 图片消息
        self.assertEqual(len(page.items), 4)
        self.assertEqual([i["mid"] for i in page.items], ["2247487904"] * 3 + ["2247487835"])
        self.assertEqual([i["idx"] for i in page.items], ["1", "2", "3", "1"])
        first = page.items[0]
        self.assertEqual(first["biz"], BIZ)
        self.assertEqual(first["title"], "主文章标题")
        self.assertEqual(first["publish_ts"], 1792292005)
        self.assertNotIn("&amp;", first["url"])
        self.assertNotIn("#rd", first["url"])
        self.assertTrue(first["url"].startswith("https://mp.weixin.qq.com/s?"))
        self.assertEqual(page.items[3]["sn"], "short001")

    def test_page2_string_general_msg_list(self):
        page = lister.parse_getmsg(load("getmsg_page2.json"))
        self.assertFalse(page.can_continue)
        self.assertEqual(page.next_offset, 21)
        self.assertEqual(len(page.items), 1)
        self.assertEqual(page.items[0]["title"], "最后一页的一篇")

    def test_freq_control(self):
        with self.assertRaises(lister.FreqControl) as cm:
            lister.parse_getmsg({"ret": 200013, "errmsg": "freq control"})
        self.assertEqual(cm.exception.ret, 200013)

    def test_other_error(self):
        with self.assertRaises(lister.WeChatError) as cm:
            lister.parse_getmsg({"ret": -3, "errmsg": "system error"})
        self.assertNotIsInstance(cm.exception, lister.FreqControl)

    def test_non_json_verification(self):
        client = FakeClient({"0": {"__raw__": True, "text": "<html>当前环境异常，完成验证后即可继续访问</html>"}})
        with self.assertRaises(lister.WeChatError) as cm:
            lister.request_getmsg(client, {"__biz": BIZ, "key": "k"}, 0)
        self.assertIn("验证", str(cm.exception))


class TestSyncList(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        config.set_root(self.tmp.name)
        db.save_creds(BIZ, {"__biz": BIZ, "key": "k", "uin": "u", "pass_ticket": "p", "scene": "124"})

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, client, **kw):
        with mock.patch.object(lister, "make_client", return_value=client), \
             mock.patch.object(lister.time, "sleep", return_value=None):
            return lister.sync_list(log=lambda *_: None, **kw)

    def test_resume_and_finish(self):
        c1 = FakeClient({"0": load("getmsg_page1.json"), "20": load("getmsg_page2.json")})
        r1 = self._run(c1, max_pages=1)
        # inserted=4（主条+2 次条+1 单条），skipped=0（这里是"库中已存在"的重复数）
        self.assertEqual((r1["pages"], r1["inserted"], r1["skipped"]), (1, 4, 0))
        self.assertEqual(r1["offset"], 20)
        self.assertFalse(r1["done"])
        self.assertIsNone(r1["error"])
        acc = db.get_account(BIZ)
        self.assertEqual((acc["list_offset"], acc["list_done"]), (20, 0))

        c2 = FakeClient({"20": load("getmsg_page2.json")})
        r2 = self._run(c2, max_pages=50)
        self.assertEqual(c2.offsets, ["20"])  # 从上次 offset 续翻
        self.assertEqual((r2["pages"], r2["inserted"], r2["offset"]), (1, 1, 21))
        self.assertTrue(r2["done"])
        self.assertEqual(db.stats(BIZ)["total"], 5)
        self.assertEqual(db.get_account(BIZ)["list_done"], 1)

        c3 = FakeClient({})
        r3 = self._run(c3)
        self.assertEqual(r3["pages"], 0)
        self.assertEqual(c3.offsets, [])

    def test_freq_control_keeps_progress(self):
        c = FakeClient({"0": lister.FreqControl(200013, "freq")})
        r = self._run(c, max_pages=3)
        self.assertIn("频率限制", r["error"])
        self.assertEqual(r["pages"], 0)
        self.assertEqual(db.get_account(BIZ)["list_offset"], 0)

    def test_no_creds(self):
        con = db.connect()
        with con:
            con.execute("DELETE FROM creds")
        con.close()
        with self.assertRaises(RuntimeError):
            lister.sync_list(log=lambda *_: None)


if __name__ == "__main__":
    unittest.main()
