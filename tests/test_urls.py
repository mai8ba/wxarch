"""链接解析与文件名处理回归测试。运行：python tests/test_urls.py"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wxarch.urls import (  # noqa: E402
    ArticleRef, biz_suffix, canonical_url, clean_url, parse_article_url, ref_from_page, sanitize_filename,
)


class TestUrls(unittest.TestCase):
    def test_parse_full_url_with_entities_and_fragment(self):
        url = "http://mp.weixin.qq.com/s?__biz=MzE5ODQwNjUwNg%3D%3D&amp;mid=2247487904&amp;idx=2&amp;sn=abc#rd"
        ref = parse_article_url(url)
        self.assertEqual(ref.biz, "MzE5ODQwNjUwNg==")
        self.assertEqual(ref.mid, "2247487904")
        self.assertEqual(ref.idx, "2")
        self.assertEqual(ref.sn, "abc")

    def test_short_link_returns_none(self):
        self.assertIsNone(parse_article_url("https://mp.weixin.qq.com/s/CU4g8B_FURVTpwiK-1Db1w"))

    def test_missing_mid_returns_none(self):
        self.assertIsNone(parse_article_url("https://mp.weixin.qq.com/s?__biz=abc&idx=1"))

    def test_clean_url(self):
        self.assertEqual(clean_url("http://mp.weixin.qq.com/s?a=1#rd"), "https://mp.weixin.qq.com/s?a=1")
        self.assertEqual(clean_url("//mp.weixin.qq.com/s?a=1"), "https://mp.weixin.qq.com/s?a=1")

    def test_ref_from_page(self):
        html = '<script>var biz = "MzE5ODQwNjUwNg==" || ""; var sn = "s1"; var mid = "2247487835"; var idx = "1";</script>'
        ref = ref_from_page(html)
        self.assertEqual((ref.biz, ref.mid, ref.idx, ref.sn), ("MzE5ODQwNjUwNg==", "2247487835", "1", "s1"))
        self.assertIsNone(ref_from_page("<html>no vars</html>"))

    def test_canonical_url(self):
        u = canonical_url(ArticleRef("MzE5ODQwNjUwNg==", "2247487904", "1", "abc"))
        self.assertTrue(u.startswith("https://mp.weixin.qq.com/s?__biz=MzE5ODQwNjUwNg"))
        self.assertIn("mid=2247487904", u)
        self.assertIn("idx=1", u)
        self.assertIn("sn=abc", u)
        self.assertNotIn("==", u)  # __biz 需 URL 编码

    def test_sanitize_filename(self):
        self.assertEqual(sanitize_filename('a<b>:c"/d\\e|f?g*'), "a_b__c__d_e_f_g_")
        self.assertEqual(sanitize_filename("  标题.  "), "标题")
        self.assertEqual(sanitize_filename(""), "untitled")
        self.assertEqual(len(sanitize_filename("长" * 100, 50)), 50)

    def test_biz_suffix(self):
        self.assertEqual(biz_suffix("MzE5ODQwNjUwNg=="), "NjUwNg")


if __name__ == "__main__":
    unittest.main()
