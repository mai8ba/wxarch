"""文章页面提取回归测试。运行：python tests/test_extract.py"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wxarch.convert import build_markdown  # noqa: E402
from wxarch.extract import ArticleError, extract_article  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class TestExtract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (FIXTURES / "sample_article.html").read_text(encoding="utf-8")
        cls.parsed = extract_article(cls.html, "https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w")

    def test_meta(self):
        p = self.parsed
        self.assertEqual(p.title, "测试文章 & 标题")
        self.assertEqual(p.account_name, "测试公众号")
        self.assertEqual(p.gh_id, "gh_test123")
        self.assertEqual(p.publish_ts, 1792292005)
        self.assertEqual(p.digest, "这是一段摘要")
        self.assertEqual((p.ref.biz, p.ref.mid, p.ref.idx, p.ref.sn),
                         ("MzE5ODQwNjUwNg==", "2247487835", "1", "testsn001"))

    def test_images(self):
        imgs = self.parsed.images
        self.assertEqual([i.name for i in imgs], ["001.jpg", "002.png"])
        self.assertEqual(imgs[0].url, "https://mmbiz.qpic.cn/mmbiz_jpg/abc/640?wx_fmt=jpeg&from=appmsg")
        self.assertIsNone(imgs[0].data)
        self.assertTrue(imgs[1].data.startswith(b"\x89PNG"))
        self.assertIsNone(imgs[1].url)

    def test_cleaned_html(self):
        h = self.parsed.content_html
        low = h.lower()
        self.assertNotIn("<script", low)
        self.assertNotIn("onclick", low)
        self.assertNotIn("onerror", low)
        self.assertNotIn("javascript:", low)
        self.assertNotIn("visibility: hidden", low)
        self.assertIn("images/001.jpg", h)
        self.assertIn("images/002.png", h)
        self.assertIn("mp.weixin.qq.com/mp/videoplayer", h)
        self.assertNotIn("data:image", h)

    def test_markdown(self):
        md = build_markdown(self.parsed, self.parsed.ref, "https://mp.weixin.qq.com/s?__biz=x&mid=1&idx=1&sn=t")
        self.assertTrue(md.startswith("# 测试文章 & 标题"))
        self.assertIn("- 公众号：测试公众号", md)
        self.assertIn("- 发布时间：2026-10-18 10:53", md)
        self.assertIn("images/001.jpg", md)
        self.assertIn("images/002.png", md)
        self.assertIn("mp.weixin.qq.com/mp/videoplayer", md)
        self.assertIn("**加粗**", md)
        self.assertNotIn("alert(", md)

    def test_blocked_page(self):
        html = "<html><body><div class='weui-msg'>当前环境异常，完成验证后即可继续访问</div>" + "x" * 300 + "</body></html>"
        with self.assertRaises(ArticleError) as cm:
            extract_article(html)
        self.assertEqual(cm.exception.kind, "blocked")

    def test_deleted_page(self):
        html = "<html><body><div>该内容已被发布者删除</div>" + "x" * 300 + "</body></html>"
        with self.assertRaises(ArticleError) as cm:
            extract_article(html)
        self.assertEqual(cm.exception.kind, "deleted")

    def test_captcha_page(self):
        html = "<html><body><script>var PAGE_MID='mmbizwap:secitptpage/verify.html'; location='/mp/wappoc_appmsgcaptcha?poc_token=x'</script>" + "x" * 300 + "</body></html>"
        with self.assertRaises(ArticleError) as cm:
            extract_article(html)
        self.assertEqual(cm.exception.kind, "blocked")

    def test_video_share_page(self):
        html = ("<html><head><meta property='og:title' content='视频分享标题 &amp; 测试'></head>"
                "<body><div class='share_content_page'><div class='js_video'></div></div>" + "x" * 300 + "</body></html>")
        with self.assertRaises(ArticleError) as cm:
            extract_article(html)
        self.assertEqual(cm.exception.kind, "unsupported")
        self.assertIn("视频分享标题 & 测试", cm.exception.message)

    def test_video_share_page_without_title(self):
        html = "<html><body><div class='share_content_page'></div>" + "x" * 300 + "</body></html>"
        with self.assertRaises(ArticleError) as cm:
            extract_article(html)
        self.assertEqual(cm.exception.kind, "unsupported")
        self.assertIn("无标题", cm.exception.message)

    def test_invalid_page(self):
        with self.assertRaises(ArticleError) as cm:
            extract_article("<html><body>" + "x" * 300 + "</body></html>")
        self.assertEqual(cm.exception.kind, "invalid")


if __name__ == "__main__":
    unittest.main()
