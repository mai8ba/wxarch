"""任务计划、执行快照和归档核对。只用临时资料与模拟页面。"""
import io
import os
import shutil
import subprocess
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "scripts" if (root / "scripts" / "wxarch").is_dir() else root))
from wxarch import cli, config, db, library, pipeline, tasks
from wxarch.extract import ArticleError
from wxarch.urls import parse_article_url


def link(mid=1, biz="ABC==", idx=1):
    return f"https://mp.weixin.qq.com/s?__biz={biz}&mid={mid}&idx={idx}&sn=public&scene=TEST_ONLY"


def page(url):
    return f"""<html><head><meta property="og:url" content="{url}">
      <meta property="og:title" content="图文样例"></head><body>
      <span id="js_author_name">作者</span><span id="js_name">教学号</span>
      <span id="publish_time">2026年02月28日 23:59</span>
      <div id="js_content"><p>仅供本地测试的段落</p></div>
      <script>var read_num="5101" * 1;</script></body></html>"""


class TasksTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(config.set_root, config.ROOT)
        self.home = config.set_root(tmp.name)
        self.out = self.home / "report.html"
        self.feed = self.home / "list.json"
        self.selection = self.home / "pick.json"
        mock = patch.object(pipeline, "make_client", return_value=MagicMock())
        self.client = mock.start()
        self.addCleanup(mock.stop)
        mock = patch.object(pipeline, "fetch_html", side_effect=lambda client, url: page(url))
        self.fetch = mock.start()
        self.addCleanup(mock.stop)

    def command(self, *args, code=0):
        stream = io.StringIO()
        with redirect_stderr(stream), redirect_stdout(stream):
            result = cli.main([str(a) for a in args])
        self.assertEqual(result, code, stream.getvalue())
        return stream.getvalue()

    def articles(self, n=3, biz="ABC==", name="同名"):
        db.ensure_account(biz, name)
        db.upsert_articles([dict(biz=biz, mid=str(i), idx="1", title=f"文章 {i}",
                                 publish_ts=1704038400 + (i - 1) * 86400, url=link(i, biz))
                            for i in range(1, n + 1)])

    def data(self):
        html = self.out.read_text(encoding="utf8")
        return json.loads(re.search(r'<script type="application/json" id="payload">(.*?)</script>', html, re.S)[1])

    def write(self, path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def pick(self, *ids):
        self.write(self.selection, dict(format="wxarch.selection.v1", ids=ids))

    def test_empty_plan_does_not_create_database(self):
        self.command("fetch", "--plan", "--report", self.out, code=1)
        self.assertFalse((self.home / "data").exists())
        self.assertFalse(self.out.exists())
        self.client.assert_not_called()

    def test_read_only_plan_and_account_scope(self):
        self.articles()
        self.articles(biz="XYZ")
        before = config.db_path().read_bytes()
        with patch.object(db, "connect", side_effect=AssertionError("writable connection")):
            self.command("fetch", "--from-article", link(79, "XYZ"), "--limit", 1, "--plan", "--report", self.out)
        data = self.data()
        self.assertEqual(data["mode"], "plan")
        self.assertEqual([r["id"] for r in data["rows"]], ["XYZ:3:1"])
        self.assertEqual(data["info"]["excluded"]["limit"], 2)
        self.assertEqual(before, config.db_path().read_bytes())
        self.client.assert_not_called()

    def test_account_match_offline_short_and_long(self):
        short = "https://mp.weixin.qq.com/s/local-1"
        rows = [dict(url=link(1), account="同名"), dict(biz="XYZ", mid="9", idx="1", url=short, account="同名"),
                dict(url=link(2, "XYZ"), account="同名")]
        self.write(self.feed, rows)
        for target in [short+"?scene=TEST_ONLY", link(98, "XYZ")]:
            response = self.command("search", "--source", self.feed, "--json", "--from-article", target)
            self.assertEqual(len(json.loads(response)["items"]), 2)
        self.command("export", "--source", self.feed, "--from-article", short, "-o", self.home / "only.csv")
        self.assertNotIn("ABC==", (self.home / "only.csv").read_text(encoding="utf8"))
        self.write(self.feed, rows + [dict(biz="ABC==", mid="77", idx="1", url=short)])
        for url in [short, link(1, "UNKNOWN"), link(1)+"&__biz=BAD", "https://not.example/s/abc", ""]:
            self.command("audit", "--source", self.feed, "--from-article", url, code=1)
        self.fetch.assert_not_called()

    def test_unknown_short_never_falls_back_to_first_account(self):
        self.articles()
        self.command("fetch", "--from-article", "https://mp.weixin.qq.com/s/unknown", code=1)
        self.client.assert_not_called()

    def test_json_audit_and_no_untrusted_script_or_body_in_report(self):
        self.write(self.feed, [
            dict(url=link(1), title="</script><img src=x onerror=alert(1)>", body="PRIVATE_BODY", read_num=0, like_num=0),
            dict(url=link(2), read_num="10万+", like_num="未知"),
            dict(url="https://mp.weixin.qq.com/s/hello")])
        response = self.command("audit", "--json", "--source", self.feed, "--report", self.out)
        self.assertEqual(json.loads(response)["summary"]["total"], 3)
        html = self.out.read_text(encoding="utf8")
        for secret in ("</script><img", "TEST_ONLY", "PRIVATE_BODY"):
            self.assertNotIn(secret, html)
        items = {r["id"]: r for r in self.data()["rows"]}
        self.assertEqual(items["ABC==:1:1"]["read"], "0")
        self.assertEqual(items["ABC==:1:1"]["like"], "0")
        self.assertEqual(items["ABC==:2:1"]["read"], "10万+")
        self.assertEqual(items["ABC==:2:1"]["like"], "")
        self.assertEqual(items["https://mp.weixin.qq.com/s/hello"]["link"], "short")
        self.fetch.assert_not_called()

    def test_same_counts_still_detects_mismatch_and_never_borrows_text(self):
        expected = self.home / "expected.json"
        self.write(self.feed, [dict(url=link(1), body="a"), dict(url=link(2), body="b")])
        self.write(expected, [dict(url=link(1)), dict(url=link(1, idx=2), body="PRIVATE", read_num=512)])
        response = self.command("audit", "--source", self.feed, "--expected", expected, "--strict",
                                "--report", self.out, "--json", code=2)
        info = json.loads(response)["summary"]
        self.assertEqual(info["coverage"], dict(reference=2, local=2, present=1, missing=1, outside=1))
        item = next(r for r in self.data()["rows"] if r["result"] == "absent")
        self.assertEqual((item["id"], item["read"], item["chars"]), ("ABC==:1:2", "", None))
        self.assertEqual(info["body"], {"missing": 1, "ready": 1})
        self.assertNotIn("PRIVATE", self.out.read_text(encoding="utf8"))

    def test_expected_controls_and_invalid_reference(self):
        expected = self.home / "expected.json"
        self.write(self.feed, [dict(url=link(1), body="a")])
        self.write(expected, [dict(url=link(1)), dict(url=link(2, "XYZ")), {}, dict(url=link(1))])
        response = self.command("audit", "--source", self.feed, "--expected", expected, "--from-article", link(1),
                                "--strict", "--json", code=2)
        info = json.loads(response)["summary"]
        self.assertEqual(info["coverage"]["present"], 1)
        self.assertEqual(info["coverage"]["missing"], 0)
        self.assertEqual(info["notes"]["reference_skipped"], 1)
        self.assertEqual(info["notes"]["reference_duplicates"], 1)
        self.write(expected, [])
        self.command("audit", "--source", self.feed, "--expected", expected, code=1)

    def test_overwrite_requires_own_report_and_explicit_flag(self):
        self.write(self.feed, [link(1)])
        args = ["audit", "--source", self.feed, "--report", self.out]
        self.command(*args)
        self.command(*args, code=1)
        self.command(*args, "--overwrite-report")
        self.out.write_text("untouched", encoding="utf-8")
        self.command(*args, "--overwrite-report", code=1)
        self.assertEqual(self.out.read_text(encoding="utf-8"), "untouched")
        self.command("audit", "--source", self.feed, "--report", self.home/"archive"/"new.html", code=1)
        self.command("audit", "--source", self.feed, "--report", self.home/"data"/"new.html", code=1)
        self.command("audit", "--source", self.feed, "--overwrite-report", code=1)
        self.command("audit", "--source", self.feed, "--report", self.home/"bad.md", code=1)
        self.articles()
        self.command("fetch", "--report", self.out, "--overwrite-report", code=1)
        self.client.assert_not_called()

    def test_per_account_limit_after_selection_and_dates(self):
        self.articles()
        self.articles(biz="XYZ")
        self.pick("ABC==:1:1", "ABC==:2:1", "ABC==:3:1", "XYZ:1:1", "XYZ:3:1", "UNKNOWN:1:1")
        self.command("fetch", "--plan", "--selection", self.selection, "--report", self.out,
                     "--limit", 1, "--range", "2024-01-01:2024-01-02")
        data = self.data()
        self.assertEqual({r["id"] for r in data["rows"]}, {"ABC==:2:1", "XYZ:1:1"})
        self.assertEqual(data["info"]["notes"], {"selected": 5, "absent": 1})
        self.assertEqual(data["info"]["excluded"]["out_of_range"], 2)
        self.command("fetch", "--plan", "--biz", "XYZ", "--selection", self.selection, "--report", self.out,
                     "--overwrite-report", "--limit", 1)
        self.assertEqual([r["id"] for r in self.data()["rows"]], ["XYZ:3:1"])
        self.client.assert_not_called()

    def test_unmatched_selection_does_nothing(self):
        self.articles()
        self.pick("XYZ:1:1")
        self.command("fetch", "--selection", self.selection, "--report", self.out)
        self.assertEqual(self.data()["rows"], [])
        self.client.assert_not_called()
        self.pick()
        self.command("fetch", "--selection", self.selection, code=1)
        self.client.assert_not_called()

    def test_live_results_and_only_retry_failure(self):
        self.articles(13)
        self.pick(*(f"ABC==:{i}:1" for i in range(1, 13)))
        def get(client, url):
            self.assertNotIn("TEST_ONLY", url)
            if parse_article_url(url).mid == "4":
                raise ArticleError("failed", "PRIVATE_ERROR")
            return page(url)
        self.fetch.side_effect = get
        args = ["fetch", "--selection", self.selection, "--report", self.out, "--md-only", "--delay", 0]
        self.command(*args, "--workers", 3)
        data = self.data()
        self.assertEqual(data["mode"], "finished")
        self.assertEqual(sum(r["result"] == "done" for r in data["rows"]), 11)
        self.assertEqual(sum(r["result"] == "failed" for r in data["rows"]), 1)
        self.assertNotIn("PRIVATE_ERROR", self.out.read_text(encoding="utf-8"))
        ok = next(r for r in data["rows"] if r["result"] == "done")
        self.assertEqual(ok["read"], "5101")
        self.assertGreater(ok["size"], 0)
        self.assertGreaterEqual(ok["seconds"], 0)
        self.assertTrue(ok["time"])
        self.assertEqual(db.stats("ABC==")["by_status"], {"done": 11, "failed": 1, "new": 1})
        self.fetch.side_effect = lambda client, url: page(url)
        self.command("fetch", "--failed-only", "--md-only", "--report", self.out, "--overwrite-report")
        self.assertEqual([r["id"] for r in self.data()["rows"]], ["ABC==:4:1"])
        self.assertEqual(db.stats("ABC==")["by_status"], {"done": 12, "new": 1})
        self.command(*args, "--overwrite-report", "--retry-failed")
        self.assertEqual(self.data()["rows"], [])
        self.assertEqual(self.fetch.call_count, 13)

    def test_database_registration_failure_pauses(self):
        self.articles()
        self.articles(biz="XYZ")
        with patch.object(db, "finish_archive", side_effect=sqlite3.OperationalError("PRIVATE_DB")):
            self.command("fetch", "--biz", "ABC==", "--biz", "XYZ", "--md-only", "--report", self.out, code=2)
        data = self.data()
        self.assertEqual((data["mode"], data["info"]["reason"]), ("paused", "database"))
        self.assertEqual([r["result"] for r in data["rows"]], ["unindexed"] + ["queued"] * 5)
        self.assertNotIn("PRIVATE_DB", self.out.read_text(encoding="utf-8"))
        self.assertEqual(len(list(self.home.rglob("*.md"))), 1)
        self.assertEqual(self.fetch.call_count, 1)

    def test_interruption_flushes_final_snapshot(self):
        self.articles()
        self.fetch.side_effect = [page(link(3)), KeyboardInterrupt()]
        self.command("fetch", "--delay", 0, "--md-only", "--report", self.out, code=130)
        data = self.data()
        self.assertEqual(data["mode"], "paused")
        self.assertEqual(data["info"]["reason"], "cancelled")
        self.assertEqual([r["result"] for r in data["rows"]], ["done", "queued", "queued"])

    def test_plan_rejects_changed_link_and_short_link_wrong_article(self):
        self.articles(1)
        with closing(db.connect()) as con, con:
            con.execute("UPDATE articles SET url=?", (link(7),))
        self.command("fetch", "--report", self.out, "--md-only")
        self.fetch.assert_not_called()
        self.assertEqual(self.data()["rows"][0]["result"], "failed")
        with closing(db.connect()) as con, con:
            con.execute("UPDATE articles SET url='https://mp.weixin.qq.com/s/short'")
        self.fetch.side_effect = lambda client, url: page(link(2))
        self.command("fetch", "--failed-only", "--from-article", "https://mp.weixin.qq.com/s/short",
                     "--md-only", "--report", self.out, "--overwrite-report")
        self.assertEqual(self.fetch.call_count, 1)
        self.assertFalse((self.home / "archive").exists())
        self.assertEqual(self.data()["rows"][0]["result"], "failed")

    def test_worker_errors_not_silently_discarded(self):
        self.articles()
        self.client.side_effect = RuntimeError("worker failure")
        self.command("fetch", "--workers", 2, "--report", self.out, code=1)
        self.assertEqual(self.data()["mode"], "paused")
        self.assertNotIn("worker failure", self.out.read_text(encoding="utf8"))

    def test_periodic_snapshot_and_refresh(self):
        self.articles(2)
        with patch.object(tasks, "time") as clock:
            clock.monotonic.side_effect = [0, 1, 3, 4]
            articles = db.articles_to_fetch("ABC==")
            task = tasks.TaskReport(self.out, articles, "running", dict(loaded=2, matched=2))
            task.save()
            task.update(articles[0], "failed", .5, None, None)
            self.assertEqual(self.data()["rows"][0]["result"], "queued")
            task.update(articles[1], "skipped", 1, None, None)
            self.assertEqual([r["result"] for r in self.data()["rows"]], ["failed", "skipped"])

    def test_malformed_selection_or_missing_report_before_download(self):
        self.articles()
        self.write(self.selection, {"format": "bad", "ids": ["ABC==:1:1"]})
        self.command("fetch", "--selection", self.selection, code=1)
        self.command("fetch", "--overwrite-report", code=1)
        self.client.assert_not_called()


    def test_exported_nested_pages_and_unknown_metrics(self):
        records = [
            {"article": dict(biz="ABC==", id="sample-item", pDate="2026-02-01", author="作者", title="第一篇",
                             readingDataStatus="succeeded", readNum=0, likeNum=6),
             "content": dict(format="markdown", status="ready", body="实际正文")},
            {"article": dict(biz="ABC==", id="second", url=link(2), title="第二篇",
                             readingDataStatus="pending", readNum=99),
             "content": dict(format="markdown", status="ready", body="带链接的正文")},
            {"article": dict(biz="XYZ", id="sample-item", title="同 ID 不同公众号"),
             "content": dict(status="stale", body="过期待核")},
        ]
        self.write(self.feed, dict(items=records, hasMore=True, nextOffset=3))
        response = json.loads(self.command("search", "--source", self.feed, "--with-body", "--json"))
        self.assertEqual(response["summary"]["notes"]["partial_pages"], 1)
        by_title = {row["title"]: row for row in response["items"]}
        first = by_title["第一篇"]
        self.assertEqual((first["body"], first["read_num"], first["like_num"]), ("实际正文", "0", "6"))
        self.assertFalse(first["mid"])
        self.assertTrue(first["source_id"].startswith("wcplus:"))
        self.assertEqual(by_title["第二篇"]["read_num"], "")
        self.assertEqual(by_title["第二篇"]["source_id"], "ABC==:2:1")
        self.assertEqual(by_title["同 ID 不同公众号"]["body_state"], "stale")
        self.assertNotIn("过期待核", str(response))
        self.command("audit", "--source", self.feed, "--report", self.out)
        self.assertIn(first["source_id"], [r["id"] for r in self.data()["rows"]])
        self.pick(first["source_id"])
        self.write(self.feed, records[0])
        response = self.command("audit", "--source", self.feed, "--selection", self.selection, "--strict", "--json")
        self.assertEqual(json.loads(response)["summary"]["total"], 1)
        self.fetch.assert_not_called()

    def test_content_states_do_not_leak_old_body(self):
        for state in ("missing", "empty", "unavailable", "ambiguous", "too_large", "stale"):
            row = library.from_table(dict(article=dict(id="external", biz="ABC", readNum=0),
                                          content=dict(status=state, body="PRIVATE_BODY")))
            self.assertEqual((row["body_state"], row["body"], row["read_num"]), (state, "", "0"))
        row = library.from_table(dict(article=dict(url=link(1)), content=dict(status="ready", body=" ")))
        self.assertEqual(row["body_state"], "empty")
        row = library.from_table(dict(article=dict(url=link(1)), content=dict(status="ready", format="html", body="<b>")))
        self.assertEqual(row["body_state"], "other")

    def test_desktop_guide_uses_local_audit(self):
        from wxarch.guide import create_report
        self.write(self.feed, [dict(url=link(1)), dict(url=link(2, "XYZ"))])
        expected = self.home / "中文 参考.csv"
        expected.write_text("标题,原文链接\n文章一,"+link(1)+"\n文章二,"+link(3)+"\n", encoding="utf-8-sig")
        self.assertEqual(create_report(self.feed, expected, link(9), self.out), self.out.resolve())
        self.assertEqual(self.data()["info"]["coverage"]["missing"], 1)
        with self.assertRaises(RuntimeError):
            create_report(self.feed, "", "https://not.example", self.home / "other.html")
        with self.assertRaises(RuntimeError):
            create_report(self.feed, "", "", self.out)
        self.fetch.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows 启动器")
    def test_powershell_launcher_preserves_query_parameters(self):
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            self.skipTest("PowerShell 未安装")
        folder = root / "scripts" if (root / "scripts" / "wxarch").is_dir() else root
        self.write(self.feed, [dict(url=link(1), title="第一篇"), dict(url=link(2, "XYZ"))])
        env = dict(os.environ, WXARCH_PYTHON=sys.executable, WXARCH_HOME=str(self.home),
                   WX_TEST_APP=str(folder / "wxarch.ps1"), WX_TEST_SOURCE=str(self.feed),
                   WX_TEST_URL=link(9), WX_TEST_DEST=str(self.out))
        command = ("$old = $env:PYTHONPATH\n"
                   "& $env:WX_TEST_APP audit --from-article $env:WX_TEST_URL "
                   "--source $env:WX_TEST_SOURCE --report $env:WX_TEST_DEST\n"
                   "if ($LASTEXITCODE -ne 0 -or $old -ne $env:PYTHONPATH) { exit 1 }")
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", command],
                                cwd=self.home, env=env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([r["id"] for r in self.data()["rows"]], ["ABC==:1:1"])

    def test_matrix_limit_and_fallbacks(self):
        self.articles(2)
        db.upsert_articles([dict(biz="ABC==", mid="3", idx="1", url=link(3))])
        self.command("fetch", "--range", "2024-01-01:", "--plan", "--report", self.out)
        self.assertEqual(len(self.data()["rows"]), 2)
        self.assertEqual(self.data()["info"]["excluded"]["date_unknown"], 1)
        self.command("fetch", "--limit", 0, "--plan", "--report", self.out, "--overwrite-report")
        self.assertEqual(self.data()["rows"], [])
        self.fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
