"""链接清单导入回归测试。运行：python tests/test_import.py"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wxarch import config, db, importer  # noqa: E402

BIZ = "MzE5ODQwNjUwNg=="
URL1 = "http://mp.weixin.qq.com/s?__biz=MzE5ODQwNjUwNg%3D%3D&mid=2247487904&idx=1&sn=aaa&scene=126&sessionid=1#rd"
URL2 = "https://mp.weixin.qq.com/s?__biz=MzE5ODQwNjUwNg%3D%3D&mid=2247487904&idx=2&sn=bbb"
URL3 = "https://mp.weixin.qq.com/s?__biz=MzE5ODQwNjUwNg%3D%3D&mid=2247487835&idx=1&sn=ccc"
SHORT = "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w"


class TestImport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        config.set_root(self.root / "home")

    def tearDown(self):
        self.tmp.cleanup()

    def test_old_tool_record(self):
        rec = {"account_url": "x", "biz": BIZ, "articles": {
            URL1: {"title": "主文章", "downloaded_at": "2026-12-17T13:19:06"},
            URL2: {"title": "次条"},
            URL1.replace("http://", "https://"): {"title": "同一篇（重复）"},
            "https://example.com/not-wechat": {"title": "不是公众号"},
        }}
        f = self.root / "record.json"
        f.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        logs = []
        res = importer.import_links(f, log=logs.append)
        self.assertEqual(res["format"], "旧工具下载记录 JSON")
        self.assertEqual((res["inserted"], res["dup"], res["total"]), (2, 0, 2))
        self.assertEqual(res["invalid"], 1)
        self.assertEqual(res["bizs"], [BIZ])
        arts = db.articles_to_fetch(BIZ)
        self.assertEqual(len(arts), 2)
        titles = sorted(a["title"] for a in arts)
        self.assertEqual(titles, ["主文章", "次条"])
        self.assertNotIn("#rd", arts[1]["url"] + arts[0]["url"])
        # 再导入一次全部算已存在
        res2 = importer.import_links(f, log=lambda *_: None)
        self.assertEqual((res2["inserted"], res2["dup"]), (0, 2))

    def test_plain_text(self):
        f = self.root / "links.txt"
        f.write_text(f"随便写点说明\n{URL1}\n{URL3}\n{SHORT}\n再看看 {URL2} 这句\n", encoding="utf-8")
        res = importer.import_links(f, log=lambda *_: None)
        self.assertEqual(res["format"], "纯文本链接")
        self.assertEqual((res["inserted"], res["short"], res["invalid"]), (3, 1, 0))
        self.assertEqual(db.stats(BIZ)["total"], 3)

    def test_json_list(self):
        f = self.root / "list.json"
        f.write_text(json.dumps([{"url": URL1, "title": "A", "publish_ts": 1792292005}, URL3, {"link": URL2}], ensure_ascii=False), encoding="utf-8")
        res = importer.import_links(f, log=lambda *_: None)
        self.assertEqual(res["format"], "JSON 列表")
        self.assertEqual((res["inserted"], res["total"]), (3, 3))
        a = [x for x in db.articles_to_fetch(BIZ) if x["mid"] == "2247487904" and x["idx"] == "1"][0]
        self.assertEqual((a["title"], a["publish_ts"]), ("A", 1792292005))

    def test_missing_file(self):
        with self.assertRaises(RuntimeError):
            importer.import_links(self.root / "nope.json", log=lambda *_: None)


if __name__ == "__main__":
    unittest.main()
