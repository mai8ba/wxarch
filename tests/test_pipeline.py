"""归档落盘与抓取调度回归测试（不联网）。运行：python tests/test_pipeline.py"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wxarch import config, db, pipeline  # noqa: E402
from wxarch.extract import ArticleError  # noqa: E402
from wxarch.pipeline import ArchiveOptions  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
HTML = (FIXTURES / "sample_article.html").read_text(encoding="utf-8")


class FakeImgResponse:
    def __init__(self, status_code=200, content=b"\xff\xd8\xffFAKEJPEG"):
        self.status_code = status_code
        self.content = content


class FakeImgClient:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def get(self, url, timeout=None, **kwargs):
        self.calls.append(url)
        if self.fail:
            return FakeImgResponse(404, b"")
        return FakeImgResponse()

    def close(self):
        pass


class TestArchive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        config.set_root(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_archive_article(self):
        res = pipeline.archive_article(FakeImgClient(), HTML, "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w")
        self.assertEqual(res.title, "测试文章 & 标题")
        self.assertEqual(res.account_name, "测试公众号")
        self.assertEqual((res.images_ok, res.images_total), (2, 2))
        self.assertEqual(res.dir, "archive/测试公众号_NjUwNg/2026-10-18_1053_测试文章 & 标题")

        d = self.root / res.dir
        for name in ("raw.html", "index.html", "index.md", "meta.json", "images/001.jpg", "images/002.png"):
            self.assertTrue((d / name).exists(), name)
        self.assertTrue((d / "images/001.jpg").read_bytes().startswith(b"\xff\xd8\xff"))
        self.assertTrue((d / "images/002.png").read_bytes().startswith(b"\x89PNG"))
        meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["biz"], "MzE5ODQwNjUwNg==")
        self.assertEqual(meta["mid"], "2247487835")
        self.assertEqual(meta["publish_ts"], 1792292005)
        self.assertEqual(len(meta["images"]), 2)
        self.assertIsNone(meta["pdf"])

        st = db.stats("MzE5ODQwNjUwNg==")
        self.assertEqual(st["total"], 1)
        self.assertEqual(st["by_status"].get("done"), 1)
        acc = db.get_account("MzE5ODQwNjUwNg==")
        self.assertEqual(acc["name"], "测试公众号")
        self.assertEqual(acc["dir"], "archive/测试公众号_NjUwNg")

    def test_image_failure_falls_back_to_url(self):
        res = pipeline.archive_article(FakeImgClient(fail=True), HTML, "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w")
        self.assertEqual((res.images_ok, res.images_total), (1, 2))
        self.assertTrue(any("下载失败" in w for w in res.warnings))
        d = self.root / res.dir
        md = (d / "index.md").read_text(encoding="utf-8")
        self.assertIn("https://mmbiz.qpic.cn/mmbiz_jpg/abc/640?wx_fmt=jpeg&from=appmsg", md)
        html = (d / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("images/001.jpg", html)
        self.assertIn("images/002.png", html)

    def test_md_only_flat_file(self):
        res = pipeline.archive_article(FakeImgClient(), HTML, "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w",
                                       opts=ArchiveOptions(md_only=True))
        self.assertTrue(res.dir.endswith(".md"))
        md_path = self.root / res.dir
        self.assertTrue(md_path.exists())
        md = md_path.read_text(encoding="utf-8")
        self.assertTrue(md.startswith("# 测试文章 & 标题"))
        self.assertNotIn("![", md)
        self.assertNotIn("images/", md)
        self.assertIn("**加粗**", md)
        self.assertEqual([p.name for p in md_path.parent.iterdir()], [md_path.name])
        self.assertEqual(db.stats("MzE5ODQwNjUwNg==")["by_status"], {"done": 1})

    def test_md_only_sub_item_not_overwriting_main(self):
        opts = ArchiveOptions(md_only=True)
        r1 = pipeline.archive_article(FakeImgClient(), HTML, "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w", opts=opts)
        html2 = HTML.replace('var idx = "1"', 'var idx = "2"').replace('var sn = "testsn001"', 'var sn = "testsn002"')
        r2 = pipeline.archive_article(FakeImgClient(), html2, "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w", opts=opts)
        self.assertTrue(r1.dir.endswith("标题.md"))
        self.assertTrue(r2.dir.endswith("标题_2.md"))
        self.assertEqual(len(list((self.root / "archive" / "测试公众号_NjUwNg").iterdir())), 2)
        self.assertEqual(db.stats("MzE5ODQwNjUwNg==")["by_status"], {"done": 2})

    def test_pdf_only_flat_file(self):
        seen = {}

        def fake_pdf(html_path, pdf_path):
            html_path = Path(html_path)
            seen["html"] = html_path.exists()
            seen["img"] = (html_path.parent / "images" / "001.jpg").exists()
            pdf_path = Path(pdf_path)
            pdf_path.write_bytes(b"%PDF-1.4 fake pdf content")
            return True, ""

        with mock.patch.object(pipeline.convert, "html_to_pdf", side_effect=fake_pdf):
            res = pipeline.archive_article(FakeImgClient(), HTML, "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w",
                                           opts=ArchiveOptions(pdf_only=True))
        self.assertTrue(seen.get("html") and seen.get("img"))   # 渲染时图片/HTML 在临时目录里就绪
        self.assertTrue(res.dir.endswith(".pdf"))
        pdf_path = self.root / res.dir
        self.assertTrue(pdf_path.exists())
        self.assertEqual([p.name for p in pdf_path.parent.iterdir()], [pdf_path.name])  # 只留 pdf，无 images/html/meta
        self.assertEqual(db.stats("MzE5ODQwNjUwNg==")["by_status"], {"done": 1})

    def test_pdf_only_failure_marks_failed(self):
        with mock.patch.object(pipeline.convert, "html_to_pdf", return_value=(False, "PDF 生成失败：boom")):
            with self.assertRaises(ArticleError) as cm:
                pipeline.archive_article(FakeImgClient(), HTML, "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w",
                                         opts=ArchiveOptions(pdf_only=True))
        self.assertEqual(cm.exception.kind, "failed")
        self.assertEqual([p.name for p in (self.root / "archive" / "测试公众号_NjUwNg").iterdir()], [])

    def test_docx_only_flat_file(self):
        seen = {}

        def fake_docx(html_path, docx_path):
            html_path = Path(html_path)
            seen["html"] = html_path.exists()
            seen["img"] = (html_path.parent / "images" / "001.jpg").exists()
            Path(docx_path).write_bytes(b"PK\x03\x04 fake docx zip content")
            return True, ""

        with mock.patch.object(pipeline.convert, "html_to_docx", side_effect=fake_docx):
            res = pipeline.archive_article(FakeImgClient(), HTML, "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w",
                                           opts=ArchiveOptions(docx_only=True))
        self.assertTrue(seen.get("html") and seen.get("img"))
        self.assertTrue(res.dir.endswith(".docx"))
        docx_path = self.root / res.dir
        self.assertTrue(docx_path.exists())
        self.assertEqual([p.name for p in docx_path.parent.iterdir()], [docx_path.name])
        self.assertEqual(db.stats("MzE5ODQwNjUwNg==")["by_status"], {"done": 1})

    def test_interaction_stats_persisted(self):
        html = HTML.replace("<script", "<script>window.cgiDataNew={user_info:{appmsg_bar_data:{read_num:4321,comment_count:9}}};</script><script", 1)
        pipeline.archive_article(FakeImgClient(), html, "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w",
                                 opts=ArchiveOptions(md_only=True))
        con = db.connect()
        row = con.execute("select read_num, comment_num from articles where biz='MzE5ODQwNjUwNg=='").fetchone()
        con.close()
        self.assertEqual(row["read_num"], 4321)
        self.assertEqual(row["comment_num"], 9)

    def test_deleted_article_not_archived(self):
        html = "<html><body><div>该内容已被发布者删除</div>" + "x" * 300 + "</body></html>"
        with self.assertRaises(ArticleError) as cm:
            pipeline.archive_article(FakeImgClient(), html)
        self.assertEqual(cm.exception.kind, "deleted")
        self.assertFalse((self.root / "archive").exists() and any((self.root / "archive").rglob("index.md")))


class TestFetchArticles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        config.set_root(self.tmp.name)
        self.biz = "MzE5ODQwNjUwNg=="
        db.upsert_articles([
            {"biz": self.biz, "mid": "2247487835", "idx": "1", "sn": "testsn001", "title": "待抓文章",
             "url": "https://mp.weixin.qq.com/s?__biz=MzE5ODQwNjUwNg%3D%3D&mid=2247487835&idx=1&sn=testsn001",
             "publish_ts": 1792292005, "raw": None},
        ])

    def tearDown(self):
        self.tmp.cleanup()

    def test_fetch_done_then_skips(self):
        client = FakeImgClient()
        with mock.patch.object(pipeline, "make_client", return_value=client), \
             mock.patch.object(pipeline, "fetch_html", return_value=HTML), \
             mock.patch.object(pipeline.time, "sleep", return_value=None):
            stats = pipeline.fetch_articles(biz=self.biz, delay=0, pause_every=0, log=lambda *_: None)
        self.assertEqual((stats["done"], stats["failed"], stats["blocked"]), (1, 0, False))
        self.assertEqual(db.stats(self.biz)["by_status"], {"done": 1})
        # 再跑一次不应重复抓
        with mock.patch.object(pipeline, "make_client", return_value=FakeImgClient()):
            stats2 = pipeline.fetch_articles(biz=self.biz, log=lambda *_: None)
        self.assertEqual(stats2["queued"], 0)

    def test_parallel_worker_path(self):
        with mock.patch.object(pipeline, "make_client", return_value=FakeImgClient()), \
             mock.patch.object(pipeline, "fetch_html", return_value=HTML), \
             mock.patch.object(pipeline.time, "sleep", return_value=None):
            stats = pipeline.fetch_articles(biz=self.biz, delay=0, pause_every=0, workers=3, log=lambda *_: None)
        self.assertEqual((stats["done"], stats["failed"]), (1, 0))
        self.assertEqual(db.stats(self.biz)["by_status"], {"done": 1})

    def test_single_blocked_article_retried_then_marked_failed(self):
        calls = {"n": 0}

        def fake_html(client, url, timeout=35.0):
            calls["n"] += 1
            raise ArticleError("blocked", "被微信风控拦截（命中：当前环境异常）")

        with mock.patch.object(pipeline, "make_client", return_value=FakeImgClient()), \
             mock.patch.object(pipeline, "fetch_html", side_effect=fake_html), \
             mock.patch.object(pipeline.time, "sleep", return_value=None):
            stats = pipeline.fetch_articles(biz=self.biz, delay=0, pause_every=0, log=lambda *_: None)
        self.assertEqual(calls["n"], 2)              # 首次被拦 + 等 8 秒重试一次
        self.assertFalse(stats["blocked"])           # 单篇不算整体风控
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(db.stats(self.biz)["by_status"], {"failed": 1})

    def test_three_blocked_in_a_row_stops_and_requeues(self):
        for i in (2, 3):
            db.upsert_articles([{
                "biz": self.biz, "mid": f"224748790{i}", "idx": "1", "sn": f"sn{i}", "title": f"文章{i}",
                "url": f"https://mp.weixin.qq.com/s?__biz=MzE5ODQwNjUwNg%3D%3D&mid=224748790{i}&idx=1&sn=sn{i}",
                "publish_ts": 1792292005 - i, "raw": None,
            }])
        calls = {"n": 0}

        def fake_html(client, url, timeout=35.0):
            calls["n"] += 1
            raise ArticleError("blocked", "被微信风控拦截（命中：当前环境异常）")

        with mock.patch.object(pipeline, "make_client", return_value=FakeImgClient()), \
             mock.patch.object(pipeline, "fetch_html", side_effect=fake_html), \
             mock.patch.object(pipeline.time, "sleep", return_value=None):
            stats = pipeline.fetch_articles(biz=self.biz, delay=0, pause_every=0, log=lambda *_: None)
        self.assertTrue(stats["blocked"])
        self.assertEqual(stats["stopped"], "blocked")
        self.assertEqual(calls["n"], 6)               # 3 篇 × (1 次 + 1 次重试)
        # 前 2 篇记 failed；第 3 篇触发整体风控后仍是 new（下次重跑继续）
        self.assertEqual(db.stats(self.biz)["by_status"], {"failed": 2, "new": 1})

    def test_unsupported_video_page_marked_skipped(self):
        with mock.patch.object(pipeline, "make_client", return_value=FakeImgClient()), \
             mock.patch.object(pipeline, "fetch_html",
                               side_effect=ArticleError("unsupported", "视频/分享类内容，没有图文正文")), \
             mock.patch.object(pipeline.time, "sleep", return_value=None):
            stats = pipeline.fetch_articles(biz=self.biz, delay=0, log=lambda *_: None)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(db.stats(self.biz)["by_status"], {"skipped": 1})

    def test_deleted_marks_status(self):
        with mock.patch.object(pipeline, "make_client", return_value=FakeImgClient()), \
             mock.patch.object(pipeline, "fetch_html",
                               side_effect=ArticleError("deleted", "文章不可访问（该内容已被发布者删除）")), \
             mock.patch.object(pipeline.time, "sleep", return_value=None):
            stats = pipeline.fetch_articles(biz=self.biz, delay=0, log=lambda *_: None)
        self.assertEqual(stats["deleted"], 1)
        self.assertEqual(db.stats(self.biz)["by_status"], {"deleted": 1})


if __name__ == "__main__":
    unittest.main()
