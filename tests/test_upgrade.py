"""1.3 增量同步、独立读数、缺件修复、离线识别和搜索的回归测试。"""
from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from contextlib import closing, redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "scripts" if (root / "scripts" / "wxarch").is_dir() else root))
from wxarch import (cli, config, db, guide, library, maintenance, metrics, observations,
                    ocr, providers, reports, search_index, sync, tasks)

BIZ = "ABC=="


def url(n=1, i=1, biz=BIZ):
    return f"https://mp.weixin.qq.com/s?__biz={biz}&mid={n}&idx={i}&sn=demo"


def post(n=1, i=1, **rest):
    return {"url":url(n,i),"account":"示例号","title":f"图文 {n}.{i}",
            "published":"2026-01-01 08:00:00", **rest}


def wc(n, state="ready", **options):
    meta = dict(id="a"+str(n),biz=BIZ,title=f"测试 {n}",pDate=1767225600,url=url(n),**options)
    return {"article":meta, "content":{"format":"markdown","status":state,"body":f"正文 {n}"}}


def batch(*rows, more=False, after=None, total=None):
    return dict(items=list(rows),hasMore=more,nextAfterId=after,num=len(rows),
                total=total if total is not None else len(rows))


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(config.set_root,config.ROOT)
        self.home = config.set_root(tmp.name)
        self.source = self.home/"file.jsonl"
        self.report = self.home/"out.html"
        self.pick = self.home/"pick.json"
        self.index = self.home/"search.db"
        self.ocr = self.home/"draft.jsonl"
        self.parser = cli.build_parser()
        self.no_network = patch("wxarch.providers.httpx.stream",side_effect=AssertionError("未预期的联网"))
        self.no_network.start()
        self.addCleanup(self.no_network.stop)

    def write(self, *rows, path=None):
        (path or self.source).write_text("".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows),
                                         encoding="utf-8")

    def cmd(self, *args, code=0):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            actual = cli.main([str(p) for p in args])
        self.assertEqual(code,actual,out.getvalue()[:750])
        return out.getvalue()

    def js(self,*args,code=0):
        return json.loads(self.cmd(*args,"--json",code=code))

    def pull(self,*args,call=None):
        params = self.parser.parse_args(["sync",*[str(p) for p in args]])
        return sync.synchronize(params,call=call)

    def wc(self,*args,call=None):
        return self.pull("--provider","wcplus","--biz",BIZ,*args,call=call)

    def scalar(self, query):
        with closing(observations.readonly()) as con:
            return con.execute(query).fetchone()[0]

    def local(self,*args):
        return self.pull("--source",self.source,*args)


class SyncTest(Case):
    def test_preview_no_side_effect_or_secret(self):
        for provider,flag,value in (("wechat","--biz",BIZ),("wcplus","--account","号"),
                                    ("dajiala","--from-article",url())):
            result = self.js("sync","--plan","--provider",provider,flag,value)
            self.assertTrue(result["plan"])
        self.assertFalse((self.home/"data").exists())

    def test_resume_dedupe_partial_and_secondary(self):
        self.write(post(1),post(1,2),post(1),post(2),post(3),{"url":url(4,1,"BCD")})
        args=("--source",self.source,"--from-article",url(1),"--page-size","2")
        run=self.js("sync",*args,"--max-pages","1",code=2)
        self.assertEqual((run["done"],run["added"],run["total"]),(False,2,4))
        result=self.pull(*args,"--selection-out",self.pick,"--report",self.report)
        self.assertEqual((result["run"],result["pages"],result["distinct"],result["stop"]),
                         (run["run"],2,4,"last_page"))
        self.assertEqual(result["notes"]["duplicates"],1)
        self.assertEqual(len(reports.selection_keys(self.pick)),4)
        self.assertIn("ABC==:1:2",self.report.read_text(encoding="utf-8"))
        self.assertEqual(self.js("audit")["summary"]["non_first"],1)
        pages=self.js("sync-status","--pages")[0]["details"]
        self.assertEqual([p["finished"] for p in pages],[0,1])
        self.assertEqual(self.pull(*args)["added"],0)

    def test_change_mid_run_requires_restart(self):
        self.write(post(1),post(2))
        self.local("--page-size","1","--max-pages","1")
        self.write(post(1),post(3))
        with self.assertRaisesRegex(RuntimeError,"变化"):
            self.local()
        result=self.local("--restart")
        self.assertEqual((result["added"],result["distinct"]),(1,2))

    def test_fail_during_write_rolls_back_page(self):
        self.write(post(1,read_num="20"),post(2,read_num="21"))
        merge=sync.catalog.merge
        def fail(con,row,*a):
            saved=merge(con,row,*a)
            if row["mid"]=="2":
                raise RuntimeError("合成中断")
            return saved
        with patch("wxarch.catalog.merge",side_effect=fail), self.assertRaises(RuntimeError):
            self.local()
        for table in ("catalog","observations","sync_pages","articles"):
            self.assertEqual(self.scalar("SELECT count(*) FROM "+table),0)
        self.assertEqual(self.js("sync-status")[0]["stop"],"error")
        self.assertEqual(self.local()["added"],2)

    def test_wrong_seed_and_ambiguous_name(self):
        self.write(post(),post(2,url=url(2,1,"SECOND")))
        with self.assertRaises(ValueError):
            self.local("--account","示例号")
        with self.assertRaises(RuntimeError):
            self.local("--from-article",url(biz="THIRD"))
        with self.assertRaises(ValueError):
            self.local("--from-article","https://example.org/abc")

    def test_missing_only_and_chosen_keys(self):
        self.write(post(1,body="保留原文"),post(2),post(3))
        self.local()
        self.write(post(1,body="新文"),post(2,body="新增"),post(3,body="补充"),post(4,body="新条"))
        self.pick.write_text(json.dumps({"format":"wxarch.selection.v1","ids":["ABC==:1:1","ABC==:2:1","ABC==:4:1"]}))
        result=self.local("--stage","body","--missing-only","--selection",self.pick)
        self.assertEqual(result["notes"]["not_local"],1)
        rows,_=library.collect([])
        self.assertEqual({r["mid"]:r["body"] for r in rows},{"1":"保留原文","2":"新增","3":""})

    def test_wcplus_incremental_window_and_resume(self):
        calls=[]
        upper=iter([1200,1400])
        pages=iter([batch(wc(2),more=True,after="a2",total=2),batch(wc(3)),batch(wc(3),wc(4))])
        def api(provider,path,params):
            self.assertEqual(provider,"wcplus")
            if path=="info":
                return dict(serverTime=next(upper))
            self.assertEqual(path,"articles/contents")
            calls.append(params)
            return next(pages)
        a=self.wc("--max-pages","1","--page-size","120",call=api)
        b=self.wc(call=api)
        c=self.wc(call=api)
        self.assertFalse(a["done"])
        self.assertEqual((b["total"],b["distinct"],b["upper"]),(2,2,1200))
        self.assertEqual((c["added"],c["updated"],c["since"]),(1,0,1199))
        self.assertEqual(calls[0]["num"],20)
        self.assertEqual(calls[1]["afterId"],"a2")
        self.assertEqual(calls[2]["updatedBefore"],1400)
        self.assertEqual(calls[2]["updatedSince"],1199)

    def test_wcplus_id_only_and_stale_body(self):
        r=dict(article=dict(biz=BIZ,id="ID-01",title="只给内部编号"),content={"status":"stale","body":"旧版"})
        self.wc(call=lambda p,s,a: {"serverTime":120} if s=="info" else batch(r))
        row=library.collect([])[0][0]
        self.assertEqual(row["body_state"],"stale")
        self.assertTrue(row["source_id"].startswith("wcplus:"))
        self.assertEqual(row["body"],"")
        self.assertEqual(self.scalar("SELECT count(*) FROM articles"),0)
        self.assertEqual(tasks._entry(row,True)["id"],row["source_id"])

    def test_wcplus_only_retry_what_failed(self):
        self.wc(call=lambda p,s,a: {"serverTime":120} if s=="info" else batch(
            wc(1,readNum=40,likeNum=0),wc(2,readingDataStatus="failed",readNum=0),wc(3,"missing",readNum=56,likeNum=6)))
        calls=[]
        def api(provider,path,params):
            calls.append(path)
            if path.endswith("content"):
                return wc(3)
            return wc(2,readNum=77,likeNum=2)["article"]
        self.wc("--stage","metrics","--missing-only",call=api)
        self.wc("--stage","body","--missing-only",call=api)
        self.wc("--stage","metrics","--missing-only",call=api)
        self.assertEqual(calls,["articles/a2","articles/a3/content"])
        rows=library.collect([])[0]
        self.assertTrue(all(r["body_state"]=="ready" for r in rows))
        self.assertEqual({r["mid"]:r["read_num"] for r in rows},{"1":"40","2":"77","3":"56"})

    def test_wcplus_failed_refresh_preserves_text_and_zero(self):
        pages=iter([batch(wc(1,readNum=0,likeNum=2)),batch(wc(1,"stale",readingDataStatus="failed",readNum=99))])
        api=lambda p,s,a: {"serverTime":200} if s=="info" else next(pages)
        self.wc(call=api)
        self.wc(call=api)
        row=library.collect([])[0][0]
        self.assertEqual((row["body"],row["read_num"],row["_last_body"],row["_last_metrics"]),
                         ("正文 1","0","stale","failed"))

    def test_wcplus_cursor_repeats_and_scope_guard(self):
        pages=iter([batch(wc(1),more=True,after="a"),batch(wc(2),more=True,after="a")])
        with self.assertRaisesRegex(RuntimeError,"重复"):
            self.wc(call=lambda p,s,a: {"serverTime":100} if s=="info" else next(pages))
        self.assertEqual(self.scalar("SELECT count(*) FROM catalog"),1)
        with self.assertRaises(RuntimeError):
            self.wc(call=lambda p,s,a: batch(wc(3)["article"]|{"biz":"BAD","url":url(3,1,"BAD")}))
        self.assertEqual(self.scalar("SELECT count(*) FROM catalog"),1)

    def test_account_name_must_be_unambiguous(self):
        api=lambda *a:dict(items=[{"nickname":"本号","biz":"x"},{"nickname":"本号","biz":"y"}],total=2)
        with self.assertRaises(RuntimeError):
            providers.wc_account("本号",api)

    def test_wechat_multi_article_deleted_and_date(self):
        def api(p,path,q):
            self.assertEqual((p,path),("wechat","cgi-bin/freepublish/batchget"))
            self.assertEqual(q["count"],20)
            return dict(item_count=1,total_count=1,item=[{
                "article_id":"abc","update_time":1733355000,
                "content":{"news_item":[{"url":url(8),"content":"<b>正文</b><script>bad()</script>"},
                            {"url":url(8,2),"is_deleted":True},
                            {"url":url(8,3),"title":"三","content":"<div>次条</div>"},
                            {"title":"无链接","content_source_url":"https://example.org/"}]}}])
        result=self.pull("--provider","wechat","--biz",BIZ,"--page-size","100",call=api)
        self.assertEqual((result["total"],result["distinct"],result["notes"]["deleted"]),(1,3,1))
        rows=library.collect([])[0]
        self.assertEqual([r["idx"] for r in rows],["1","3","4"])
        self.assertEqual(rows[0]["body"],"正文")
        self.assertTrue(all(not r["published"] for r in rows))
        self.assertTrue(tasks._entry(rows[-1],True)["id"].startswith("wechat:"))

    def test_official_scope_and_inconsistent_pagination(self):
        args=("--provider","wechat","--biz",BIZ)
        with self.assertRaises(RuntimeError):
            self.pull(*args,call=lambda *a:dict(item_count=1,total_count=1,item=[{
                "article_id":"abc","content":{"news_item":[{"url":url(8,1,"wrong")}]}}]))
        with self.assertRaises(RuntimeError):
            self.pull(*args,call=lambda *a:dict(item_count=0,total_count=1))
        self.assertEqual(self.scalar("SELECT count(*) FROM catalog"),0)

    def test_official_daily_cumulative_not_added(self):
        args=("--provider","wxstats","--biz",BIZ,"--range","2025-11-01:2025-11-02")
        feeds=iter([{"is_delay":"false","list":[{
            "ref_date":"2025-11-01","msgid":"123_2","title":"统计","content_url":url(123,2),
            "detail_list":[{"stat_date":"2025-11-01","read_user":20},
                           {"stat_date":"2025-11-02","read_user":28}]}]},
            {"is_delay":True,"list":[]},{"is_delay":False,"list":[]}])
        def api(p,path,params):
            self.assertEqual(params["begin_date"],params["end_date"])
            return next(feeds)
        with self.assertRaisesRegex(RuntimeError,"延迟"):
            self.pull(*args,call=api)
        result=self.pull(*args,call=api)
        self.assertEqual((result["pages"],result["observations"]),(2,2))
        self.assertEqual(self.js("trend"),[])
        trend=self.js("trend","--field","read_user")[0]
        self.assertEqual((trend["change"],trend["last"]),(8,"28"))
        self.assertEqual(self.js("trend","--field","read_user","--age-hours","24"),[])
        self.assertEqual(library.collect([])[0][0]["read_kind"],"missing")

    def test_paid_default_block_limit_restart_and_uncertain(self):
        args=("--provider","dajiala","--from-article",url())
        with self.assertRaises(ValueError):
            self.pull(*args,call=lambda *a:self.fail())
        with self.assertRaises(ValueError):
            self.pull(*args,"--confirm-paid",call=lambda *a:self.fail())
        full=(*args,"--confirm-paid","--max-pages","1")
        def fail(*a):
            raise RuntimeError("模拟结果未知")
        with self.assertRaises(RuntimeError):
            self.pull(*full,call=fail)
        with self.assertRaisesRegex(RuntimeError,"账单"):
            self.pull(*full,call=lambda *a:self.fail())
        self.assertTrue(self.js("sync-status")[0]["pending"])
        responses=iter([dict(is_end=0,offset="continuation",data=[post(1)],cost_money="0.05",ghid="ac"),
                        dict(is_end=1,data=[post(2)],cost_money="0.05",ghid="ac")])
        args_seen=[]
        def api(p,s,a):
            args_seen.append(a)
            return next(responses)
        self.assertFalse(self.pull(*full,"--retry-uncertain",call=api)["done"])
        result=self.pull(*full,call=api)
        self.assertEqual(result["notes"]["reported_cost_micros"],100000)
        self.assertEqual(args_seen[1]["offset"],"continuation")
        self.assertNotIn("continuation",self.cmd("sync-status","--json"))
        with self.assertRaisesRegex(RuntimeError,"已读到末页"):
            self.pull(*full,call=lambda *a:self.fail())

    def test_credentials_and_connection_errors_never_echo(self):
        import httpx
        with patch.dict(os.environ,{"WCPLUS_BASE_URL":"http://example.org","WXARCH_ACCESS_TOKEN":"TEST_PRIVATE"}):
            with self.assertRaises(RuntimeError):
                providers.wc_base()
            with patch.object(providers.httpx,"stream",side_effect=httpx.ConnectError("TEST_PRIVATE")):
                with self.assertRaises(RuntimeError) as e:
                    providers.request("wechat","test",{})
            self.assertNotIn("TEST_PRIVATE",str(e.exception))


class HistoryTest(Case):
    def test_precision_and_elapsed_hours(self):
        for i, (stamp,read) in enumerate([("2026-01-01T09:00:00","100"),("2026-01-02T08:10:00","1.2万"),
                                         ("2026-01-03T08:00:00","28000")]):
            self.write(post(read_num=read,like_num=0))
            result=self.local("--at",stamp)
            self.assertEqual(result["observations"],2)
        data=self.js("trend")[0]
        self.assertEqual((data["change"],data["last"],len(data["points"])),(27900,"28000",3))
        self.assertEqual(data["points"][1]["kind"],"approx")
        target=self.js("trend","--age-hours","24")[0]
        self.assertEqual(target["last"],"1.2万")
        self.assertIsNone(target["change"])
        self.assertEqual(self.js("trend","--age-hours","24","--tolerance-hours","0"),[])
        self.assertIsNone(self.js("trend","--range","2026-01-02:2026-01-03")[0]["change"])
        self.assertEqual(self.js("trend","--field","like_num")[0]["change"],0)
        self.assertEqual(self.js("search","--read-gt","27000")["summary"]["total"],1)

    def test_no_new_observations_for_same_input(self):
        self.write(post(read_num="0",like_num="2"),post(2,read_num="10万+"))
        with patch.object(sync.time,"time",return_value=1767225600):
            self.assertEqual(self.local()["observations"],3)
        with patch.object(sync.time,"time",return_value=1767312000):
            result=self.local()
        self.assertEqual((result["observations"],result["updated"]),(0,0))
        self.assertEqual(self.js("trend","--age-hours","0"),[])
        self.assertTrue(all(r["last_basis"]=="import" for r in self.js("trend")))
        self.assertEqual(self.js("search","--read-gt",99999)["items"][0]["read_kind"],"lower")
        self.assertEqual(self.js("search","--read-gt",100000)["items"],[])

    def test_old_import_goes_to_history_not_latest(self):
        self.write(post(read_num="800",measured="2026-01-05T08:00:00"))
        self.local()
        self.write(post(read_num="600",measured="2026-01-02T08:00:00"))
        self.local()
        self.assertEqual(self.js("search")["items"][0]["read_num"],"800")
        self.assertEqual(self.js("trend")[0]["change"],200)
        result=metrics.apply_stats(BIZ,{"图文 1.1":{"read_num":80}},True,1767225600)
        self.assertEqual(result["older_skipped"],1)
        self.assertEqual(self.js("search")["items"][0]["read_num"],"800")

    def test_previous_values_preserved_when_upgrading(self):
        db.ensure_account(BIZ,"示例号")
        db.upsert_articles([dict(biz=BIZ,mid="1",idx="1",url=url())])
        with closing(db.connect()) as conn,conn:
            conn.execute("UPDATE articles SET read_num=50,comment_num=0,metrics_at=1767225600,metric_source='导入'")
        db.set_interaction(BIZ,"1","1",{"read_num":83,"like_num":0})
        self.assertEqual({i["last"] for i in self.js("trend")},{"50","83"})
        self.assertEqual(self.js("trend","--field","comment_num")[0]["last"],"0")

    def test_same_second_distinct_values_and_duplicate(self):
        with closing(db.connect()) as con,con:
            values=[observations.log_values(con,"ABC==:1:1",BIZ,"批次",1767225600,{"read_num":r})
                    for r in (12,12,13)]
            self.assertEqual(values,[1,0,1])
        group=self.js("trend")[0]
        self.assertEqual((group["last"],group["change"]),("13",None))

    def test_distinct_named_sources(self):
        self.write(post(read_num=15))
        self.local("--label","收藏","--at","2026-01-01 12:00")
        self.local("--label","官方","--at","2026-01-01 12:00")
        self.assertEqual(len(self.js("trend")),2)
        self.assertEqual(len(self.js("trend","--channel","官方")),1)
        with self.assertRaises(ValueError):
            self.local("--at","2026-01-01")


class MaintenanceTest(Case):
    def setUp(self):
        super().setUp()
        self.archive=self.home/"archive"
        self.archive.mkdir()
        db.ensure_account(BIZ,"同名测试")
        db.upsert_articles([dict(biz=BIZ,mid=str(i),idx="1",status="done",url=url(i),title="同名")
                            for i in range(1,4)])
        with closing(db.connect()) as con,con:
            con.execute("UPDATE articles SET dir='archive/old'||mid")
    def md(self,path,n):
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text("# 文章\n- 原文链接："+url(n)+"\n---\n这是原文",encoding="utf-8")
    def rich(self,name,n,**extra):
        folder=self.archive/name
        self.md(folder/"index.md",n)
        (folder/"meta.json").write_text(json.dumps({"biz":BIZ,"mid":str(n),"idx":"1",**extra}),encoding="utf-8")
        (folder/"index.html").write_text("<p>原文</p>",encoding="utf-8")
        return folder
    def test_dry_run_unique_and_undo(self):
        target=self.rich("moved",1)
        self.md(self.archive/"2a.md",2)
        self.md(self.archive/"2b.md",2)
        self.md(self.archive/"3.md",3)
        result=self.js("maintain","-o",self.home/"broken.csv","--strict",code=2)
        self.assertEqual((result["checked"],result["repairable"]),(3,2))
        self.assertIn("多份同标识候选",result["issues"][1]["missing"])
        self.assertEqual(self.scalar("SELECT dir FROM articles WHERE mid=1"),"archive/old1")
        applied=self.js("maintain","--apply")
        self.assertEqual(applied["changed"],2)
        self.assertEqual(self.scalar("SELECT dir FROM articles WHERE mid=1"),"archive/moved")
        self.assertEqual(len(self.js("maintain")["issues"]),1)
        self.assertEqual(self.js("audit")["summary"]["body"]["ready"],2)
        self.assertEqual(self.js("maintain","--undo",applied["run"])["changed"],2)
        self.assertEqual(self.scalar("SELECT dir FROM articles WHERE mid=1"),"archive/old1")
        self.assertTrue((target/"index.md").exists())
        self.cmd("maintain","--undo",applied["run"],code=1)
    def test_report_specific_missing_parts_and_unsafe_image(self):
        self.rich("old1",1,images=[{"name":"pic.jpg"},{"name":"../external"}],pdf=True)
        self.rich("old2",2)
        third=self.rich("old3",3)
        self.md(third/"index.md",1)
        result=self.js("maintain","--require","raw")
        self.assertCountEqual(result["issues"][0]["missing"],
                              ["index.pdf","raw.html","images/pic.jpg","图片名称无效"])
        self.assertIn("冲突","".join(result["issues"][2]["missing"]))
        self.assertEqual(result["repairable"],0)
    def test_untrusted_root_and_path(self):
        self.cmd("maintain","--scan","../secret",code=1)
        self.cmd("maintain","--scan","data",code=1)
        self.assertIsNone(maintenance._path("C:/external"))
        with closing(db.connect()) as con, con:
            con.execute("UPDATE articles SET dir='../outside' WHERE mid='1'")
        self.rich("new",1)
        self.assertEqual(self.js("maintain","--apply")["repairable"],0)
    def test_atomic_conflicting_update(self):
        self.rich("moved",1)
        self.rich("moved2",2)
        changes=[r for r in self.js("maintain")["issues"] if r["new"]]
        with closing(db.connect()) as con, con:
            con.execute("UPDATE articles SET dir='archive/other' WHERE mid='2'")
        with self.assertRaises(RuntimeError):
            maintenance._changes(changes)
        self.assertEqual(self.scalar("SELECT dir FROM articles WHERE mid=1"),"archive/old1")
    def test_cached_records_are_not_missing_archives(self):
        self.write(post(10,body="只缓存正文"))
        self.local()
        self.assertEqual(self.js("maintain")["checked"],3)


class IndexOCRTest(Case):
    def setUp(self):
        super().setUp()
        self.write(post(body="产品设计大小写 Straße abc. 甲乙丙 叉'子 100%"),post(2,body_state="images"),
                   post(3,body='多词混合 alpha OR beta 全角“词” "double"'))
        self.write({"source_id":f"{BIZ}:2:1","url":url(2),"title":"图文 2.1","ocr_text":"图上的知识库\n测试附件"},
                   path=self.ocr)

    def test_overlay_with_no_relabel(self):
        args=("--source",self.source,"--ocr-file",self.ocr)
        selected=self.js("search","知识库","--scope","ocr","--with-body",*args)["items"][0]
        self.assertEqual((selected["body"],selected["chars"],selected["body_state"]),("",None,"images"))
        self.assertIn("知识库",selected["ocr_text"])
        self.assertEqual(self.js("search","知识库","--scope","body",*args)["items"],[])
        self.assertNotIn("ocr_text",self.js("search","知识库",*args)["items"][0])
        self.assertEqual(self.js("audit",*args)["summary"]["ocr_articles"],1)
        self.cmd("export","--with-body",*args,"--out",self.report)
        html=self.report.read_text(encoding="utf-8")
        self.assertIn("图上的知识库",html)
        self.cmd("export",*args,"--out",self.home/"book.md")
        self.assertIn("图片识别稿", (self.home/"book.md").read_text(encoding="utf-8"))

    def test_refuse_ocr_conflicts_overwrite_or_repeat(self):
        row={"source_id":f"{BIZ}:2:1","url":url(2),"title":"错配","ocr_text":"隐私"}
        self.write(row,path=self.ocr)
        self.cmd("search","--source",self.source,"--ocr-file",self.ocr,code=1)
        self.write(row|{"title":""},row|{"title":""},path=self.ocr)
        self.cmd("search","--source",self.source,"--ocr-file",self.ocr,code=1)
        self.cmd("export","--source",self.source,"--ocr-file",self.ocr,"--out",self.ocr,"--overwrite",code=1)

    def test_index_matches_plain_reader(self):
        direct=("--source",self.source,"--ocr-file",self.ocr)
        self.cmd("index",*direct,"-o",self.index)
        queries=[("产品设计",),("知识库",),("知识库","--scope","ocr"),("甲乙",),("甲乙丙",),("strasse",),
                 ("图上 甲乙丙","--any-word"),("甲乙丙 产品",),("100%",),("abc.",),('a"b',),('"double"',),
                 ("alpha OR beta",),("知识库","--scope","body"),("不存在",),("测试","--from-article",url(1))]
        for query in queries:
            with self.subTest(query=query):
                raw=self.js("search",*query,*direct,"--with-body")
                indexed=self.js("search",*query,"--index",self.index,"--with-body")
                self.assertEqual(indexed["items"],raw["items"])
                for key in ("loaded","matched","total","excluded"):
                    self.assertEqual(indexed["summary"][key],raw["summary"][key])
        self.cmd("export","知识库","--index",self.index,"--with-body","-o",self.home/"book.jsonl")
        self.assertIn("ocr_text",(self.home/"book.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(self.js("audit","--index",self.index,"--expected",self.source)["summary"]["coverage"]["present"],3)

    def test_snapshot_requires_explicit_rebuild_and_isolated_database(self):
        self.cmd("index","--source",self.source,"--out",self.index)
        self.write(post(9,body="新建"))
        self.assertEqual(self.js("audit","--index",self.index)["summary"]["total"],3)
        self.cmd("index","--source",self.source,"--out",self.index,code=1)
        self.cmd("index","--source",self.source,"--out",self.index,"--rebuild")
        self.assertEqual(self.js("audit","--index",self.index)["summary"]["total"],1)
        other=self.home/"other.db"
        with closing(sqlite3.connect(other)) as db0:
            db0.execute("CREATE TABLE unrelated(a)")
        before=other.read_bytes()
        self.cmd("index","--source",self.source,"--rebuild","--out",other,code=1)
        self.assertEqual(other.read_bytes(),before)
        self.cmd("search","--index",self.index,"--source",self.source,code=1)
        self.cmd("index","--source",self.source,"--out",config.db_path(),code=1)
    def test_screen_ocr_once_per_image_and_confidence_mark(self):
        row=dict(body="",title="<script>fake()</script>",source_id="image:test")
        def fake(blobs,lang):
            self.assertEqual(len(blobs),2)
            return {k:{"lines":[{"text":"口口口" if v==b"noise" else "<h1>测试</h1>","score":.71,"x":2,"y":1}]}
                    for k,v in blobs.items()}
        result=list(ocr.transcribe([(row,[(b"x","图"),(b"x","图"),(b"noise","图"),(None,"无图")])],
                                   recognize=fake))
        r=result[0]
        self.assertNotIn("口口口",r["ocr_text"])
        self.assertEqual(r["ocr_text"].count("测试"),2)
        self.assertEqual(r["pages"][3]["error"],"missing_image")
        self.assertEqual(r["uncertain_lines"],3)
        ocr.review(self.report,result)
        text=self.report.read_text(encoding="utf-8")
        self.assertIn("<mark",text)
        self.assertNotIn("<script>fake()",text)
        self.assertNotIn("<h1>测试</h1>",text)

    def test_local_image_refs_and_no_traversal(self):
        folder=self.home/"images"
        folder.mkdir()
        (folder/"x.jpg").write_bytes(b"a")
        (self.home/"private.jpg").write_bytes(b"b")
        self.assertEqual(ocr._local_image({"src":"x.jpg"},folder),b"a")
        self.assertIsNone(ocr._local_image({"src":"%2e%2e/private.jpg"},folder))
        self.assertIsNone(ocr._local_image({"src":"https://example.org/a"},folder))
        self.assertEqual(ocr._local_image({"src":"data:image/png;base64,YQ=="},folder),b"a")

    def test_ordered_word_photos_and_external_rejection(self):
        doc=self.home/"photo.docx"
        def build(target):
            with zipfile.ZipFile(doc,"w") as z:
                z.writestr("word/document.xml",'<root><t>标题</t><blip embed="b"/><blip embed="a"/></root>')
                z.writestr("word/_rels/document.xml.rels",'<root><r Id="a" Target="'+target+
                           '"/><r Id="b" Target="media/b.png"/></root>')
                z.writestr("word/media/a.png",b"1")
                z.writestr("word/media/b.png",b"2")
        build("media/a.png")
        self.assertEqual(ocr._recover_docx(doc,{"title":"标题"}),[b"2",b"1"])
        self.assertEqual(ocr._recover_docx(doc,{"title":"别的"}),[])
        build("../external.png")
        self.assertEqual(ocr._recover_docx(doc,{"title":"标题"}),[])


class LocalAccessTest(Case):
    def setUp(self):
        super().setUp()
        self.write(post(title="示例",body="不公开的私有正文"),post(2,body="更多"))
        self.cmd("index","--source",self.source,"-o",self.index)
        from wxarch import local_service
        import threading
        self.server = local_service.Server(self.index,0)
        thread = threading.Thread(target=self.server.serve_forever,kwargs={"poll_interval":.05},daemon=True)
        thread.start()
        self.addCleanup(thread.join,3)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def issue(self, *flags):
        path=self.home/("reader"+str(len(list(self.home.glob("*.key"))))+".key")
        record=self.js("access","--issue","--out",path,"--index",self.index,*flags)[0]
        return path.read_text(encoding="ascii").strip(),record["id"]

    def get(self,path,token=None,extra=None,method="GET"):
        import http.client
        headers=dict(extra or {})
        if token:
            headers["Authorization"]="Bearer "+token
        with closing(http.client.HTTPConnection(*self.server.server_address,timeout=8)) as conn:
            conn.request(method,path,headers=headers)
            response=conn.getresponse()
            self.assertEqual(response.getheader("Cache-Control"),"no-store")
            return response.status,json.loads(response.read())

    def test_query_metadata_only_token_revoke_and_expiry(self):
        from urllib.parse import quote
        key,uid=self.issue()
        self.assertEqual(self.server.server_address[0],"127.0.0.1")
        self.assertEqual(self.get("/v1/info")[0],401)
        self.assertEqual(self.get("/v1/info?token="+key)[0],401)
        self.assertEqual(self.get("/v1/info",key)[1]["articles"],2)
        self.assertEqual(self.get("/v1/search?q="+quote("私有正文"),key)[1]["items"],[])
        data=self.get("/v1/search?q="+quote("示例"),key)[1]
        self.assertEqual(len(data["items"]),1)
        self.assertNotIn("body",data["items"][0])
        self.assertEqual(self.get("/v1/article?id=ABC%3D%3D%3A1%3A1",key)[0],403)
        self.cmd("access","--revoke",uid)
        self.assertEqual(self.get("/v1/info",key)[0],401)
        self.assertEqual(self.js("access","--list")[0]["status"],"revoked")
        second,_=self.issue("--days","1")
        import time
        with patch("wxarch.local_service.time.time",return_value=time.time()+90000):
            self.assertEqual(self.get("/v1/info",second)[0],401)
        raw=(self.home/"data"/"access.sqlite3").read_bytes()
        self.assertNotIn(key.encode(),raw)
        self.assertNotIn("私有正文".encode(),raw)
        self.assertNotIn(quote("私有正文").encode(),raw)
        self.assertNotIn(key,self.cmd("notices","--all","--json"))

    def test_full_reader_and_no_cross_origin(self):
        from urllib.parse import quote
        key,uid=self.issue("--allow-body")
        self.assertEqual(self.get("/v1/info",key,{"Origin":"https://example.org"})[0],400)
        self.assertEqual(self.get("/v1/info",key,{"Host":"www.example.org"})[0],400)
        found=self.get("/v1/search?q="+quote("私有正文"),key)[1]["items"]
        self.assertEqual(len(found),1)
        self.assertNotIn("body",found[0])
        article=self.get("/v1/article?id="+quote(found[0]["source_id"]),key)
        self.assertEqual(article[1]["body"],"不公开的私有正文")
        self.assertEqual(self.get("/v1/search?limit=101",key)[0],400)
        self.assertEqual(self.get("/v1/search?q=aa&q=bb",key)[0],400)
        self.assertEqual(self.get("/v1/search?limit=1",key)[1]["more"],True)
        self.assertEqual(self.get("/v1/search?limit=1&offset=1",key)[1]["more"],False)
        self.assertEqual(self.get("/v1/article?id=missing",key)[0],404)
        self.assertEqual(self.get("/v1/not-found",key)[0],404)
        self.assertEqual(self.get("/v1/search",key,method="POST")[0],501)
        self.assertTrue(any(r["status"]=="200" for r in self.js("notices","--all")))
        self.assertFalse(any(r["status"]=="200" for r in self.js("notices")))

    def test_token_bound_to_index_path_and_new_file(self):
        key,uid=self.issue()
        self.cmd("access","--issue","--out",self.home/"reader0.key","--index",self.index,code=1)
        self.cmd("access","--issue","--out",self.home/"file.key","--days","0","--index",self.index,code=1)
        second=self.home/"second.db"
        self.cmd("index","--source",self.source,"--out",second)
        self.server.index=second
        self.assertEqual(self.get("/v1/info",key)[0],401)
        self.cmd("serve","--index",second,code=1)

    def test_sync_notices(self):
        self.write(post(),post(2))
        self.cmd("sync","--source",self.source,"--max-pages",1,"--page-size",1,code=2)
        self.cmd("sync","--source",self.home/"absent.jsonl",code=1)
        notices=self.js("notices")
        self.assertEqual([r["status"] for r in notices],["error","pause"])
        self.assertNotIn("absent.jsonl",json.dumps(notices))


class GuideTest(Case):
    def test_sync_pause_resume_project_export(self):
        self.write(*[post(i,body="测试正文") for i in range(1,27)])
        project=self.home/"项目"
        project.mkdir()
        steps=[]
        opts=dict(source=str(self.source),folder=str(project),article=url(),progress=steps.append)
        path,note=guide.execute("sync",dest=self.report,cancelled=lambda:True,**opts)
        self.assertIn("已暂停",note)
        self.assertEqual(steps[-1]["records"],20)
        self.assertEqual(config.ROOT,self.home)
        path,note=guide.execute("sync",dest=self.home/"续读.html",**opts)
        self.assertIn("26",note)
        self.assertEqual(steps[-1]["pages"],2)
        src=project/"data"/"wxarch.db"
        dest=self.home/"导出.jsonl"
        guide.execute("export",dest=dest,source=str(src),limit="2")
        self.assertEqual(config.ROOT,self.home)
        self.assertEqual(len(dest.read_text(encoding="utf-8").splitlines()),2)
        self.assertIn("测试正文",dest.read_text(encoding="utf-8"))
        self.assertNotIn("测试正文",path.read_text(encoding="utf-8"))

    def test_download_preview_uses_existing_library(self):
        self.write(post(),post(2))
        self.local()
        with patch("wxarch.pipeline.fetch_articles",side_effect=AssertionError("预览联网")):
            path,note=guide.execute("fetch",article=url(),source=str(self.source),folder=self.home,
                                    limit="1",dest=self.report)
        self.assertIn("预览",note)
        self.assertIn('"mode":"plan"',path.read_text(encoding="utf-8"))
        self.assertIn('"limit":1',path.read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            guide.execute("fetch",folder=self.home,dest=self.home/"blocked.html")

    def test_local_download_can_pause_after_article(self):
        self.write(post(),post(2))
        self.local()
        steps=[]
        def fake(**kw):
            kw["on_update"](kw["planned"][0],"failed",.34,None,None)
            self.fail("应该及时退出本轮")
        with patch("wxarch.pipeline.fetch_articles",side_effect=fake):
            path,note=guide.execute("fetch",article=url(),folder=self.home,dest=self.report,
                                    progress=steps.append,cancelled=lambda:True,fetch_mode="下载未处理文章")
        self.assertIn("暂停",note)
        self.assertIn('"mode":"paused"',path.read_text(encoding="utf-8"))
        self.assertEqual(steps,[dict(processed=1,total=2)])

    def test_guard_misconfigured_sync_and_export(self):
        for opts in ({"provider":"wcplus","folder":self.home},{"provider":"wechat"},
                     {"provider":"dajiala","article":url()},{"provider":"file","folder":self.home}):
            with self.assertRaises(ValueError):
                guide.execute("sync",dest=self.report,**opts)
        with self.assertRaises(ValueError):
            guide.execute("export",dest=self.report,limit="-1")
        self.assertFalse(self.report.exists())


class AccountGroupTest(Case):
    def test_saved_list_file_source_scope(self):
        self.write(post(1),post(2,url=url(2,1,"OTHER")))
        ids=self.home/"ids.txt"
        ids.write_text(url(1)+"\n"+BIZ+"\nMISSING\n",encoding="utf-8-sig")
        result=self.local("--accounts-file",ids)
        self.assertEqual(result["distinct"],1)
        self.assertEqual(result["notes"]["accounts_missing"],1)
        self.assertEqual(sync.account_list(ids),[BIZ,"MISSING"])
        ids.write_text("https://example.org\n",encoding="utf8")
        with self.assertRaises(ValueError):
            self.local("--accounts-file",ids)

    def test_wcplus_group_uses_per_biz_progress_and_common_report(self):
        ids=self.home/"ids.txt"
        ids.write_text(BIZ+"\n"+url(1)+"\nOTHER",encoding="utf-8")
        members=[]
        def api(name,path,params):
            if path=="info":
                return dict(serverTime=1100)
            biz=params["biz"]
            members.append(biz)
            record=wc(1)
            record["article"].update(biz=biz,url=url(1,1,biz))
            return batch(record)
        args=("--provider","wcplus","--accounts-file",ids)
        self.assertEqual(self.pull(*args,"--plan")["accounts"],2)
        self.assertFalse((self.home/"data").exists())
        result=self.pull(*args,"--selection-out",self.pick,"--report",self.report,call=api)
        self.assertEqual(members,[BIZ,"OTHER"])
        self.assertEqual((result["distinct"],result["added"]),(2,2))
        self.assertEqual(len(reports.selection_keys(self.pick)),2)
        self.assertEqual(len(self.js("sync-status")),2)
        self.assertIn("OTHER:1:1",self.report.read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            self.pull("--provider","dajiala","--accounts-file",ids,"--confirm-paid","--max-pages","1")

    def test_plain_text_links(self):
        links=self.home/"many.txt"
        links.write_text("\n".join([url(1),url(2),url(1),"bad link"]),encoding="utf-8")
        result=self.pull("--source",links)
        self.assertEqual((result["distinct"],result["notes"]["duplicates"],result["notes"]["invalid_rows"]),(2,1,1))


class PublisherTest(Case):
    def test_exact_verified_organization_only(self):
        profile=self.home/"profile.json"
        directory=self.home/"directory.json"
        company="示例机构"
        sample=dict(customer_type="媒体",verify_status="已认证",owner_name=company,gh_id="gh_123",
                    nick_name="首页",service_phone="PRIVATE",registered_id="PRIVATE")
        profile.write_text(json.dumps({"code":0,"data":sample}),encoding="utf8")
        directory.write_text(json.dumps({"msg":"success","data":[
            dict(ghid="gh_123",owner=company,wxname="原账号"),
            dict(ghid="gh_456",owner=company,wxname="第二账号"),
            dict(ghid="gh_456",owner=company,wxname="第二账号"),
            dict(ghid="gh_789",owner="示例机构分社",wxname="第三账号"),
            dict(ghid="gh_abc",owner=company,wxname="其他号 - 已注销")]}),encoding="utf8")
        csvfile=self.home/"candidates.csv"
        output=self.js("publishers","--profile",profile,"--directory",directory,"-o",csvfile)
        self.assertEqual((output["requests"],output["skipped"],output["duplicates"]),(0,2,2))
        self.assertEqual([r["ghid"] for r in output["candidates"]],["gh_123","gh_456"])
        self.assertNotIn("PRIVATE",json.dumps(output))
        self.assertNotIn("PRIVATE",csvfile.read_text(encoding="utf-8-sig"))
        profile.write_text(json.dumps(sample|{"verify_status":"未认证"}),encoding="utf8")
        self.assertEqual(len(self.js("publishers","--profile",profile,"--directory",directory)["candidates"]),1)

    def test_personal_does_not_query_others(self):
        args=("publishers","--from-article",url()+"&unneeded=redacted")
        self.assertEqual(self.js(*args,"--plan")["requests"],0)
        self.cmd(*args,"--max-requests",2,code=1)
        self.cmd(*args,"--confirm-paid",code=1)
        with patch.object(providers,"request",return_value={"data":dict(customer_type="个人",owner_name="PRIVATE",
                       verify_status="已认证",gh_id="gh_123",nick_name="示例号")}) as api:
            result=self.js(*args,"--confirm-paid","--max-requests",2)
        api.assert_called_once()
        self.assertNotIn("redacted",api.call_args.args[2]["url"])
        self.assertNotIn("PRIVATE",json.dumps(result))
        self.assertEqual(result["requests"],1)

    def test_two_paid_requests_max_and_history_mismatch(self):
        responses=[{"data":dict(customer_type="企业",owner_name="公司甲",verify_status="已认证",
                     gh_id="gh_123",nick_name="号甲")},{"msg":"success","data":[],"cost_money":1.5}]
        with patch.object(providers,"request",side_effect=responses) as api:
            result=self.js("publishers","--from-article",url(),"--confirm-paid","--max-requests",2)
        self.assertEqual(api.call_count,2)
        self.assertEqual(api.call_args.args[2],{"name":"公司甲"})
        self.assertEqual(result["reported_costs"],[None,"1.5"])
        with self.assertRaises(RuntimeError):
            self.pull("--provider","dajiala","--ghid","gh_123","--confirm-paid","--max-pages","1",
                      call=lambda p,s,a:dict(ghid="gh_wrong",data=[post(1)],is_end=1))

    def test_review_bundles_only_bitmaps_and_keeps_results_local(self):
        png=b"\x89PNG\r\n\x1a\n"
        images=ocr.pictures([({},[(png,"图片"),(b"<svg/>","其他"),(png,"图片")])])
        self.assertEqual(len(images),1)
        self.assertTrue(next(iter(images.values())).startswith("data:image/png;base64,"))
        data={"title":"</script><img src=invalid>","url":"https://example.org","source_id":"image:fake","pages":[]}
        ocr.review(self.report,[data],images)
        page=self.report.read_text(encoding="utf8")
        self.assertNotIn("<img src=invalid>",page)
        self.assertNotIn("example.org",page)
        self.assertIn("img-src data:",page)
