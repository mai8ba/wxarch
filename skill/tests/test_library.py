"""离线回归，不读真实资料或打开微信。"""
import csv
import io
import json
import re
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout, redirect_stderr, closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from wxarch import cli, config, db, extract, importer, library, pipeline, urls, metrics


def url(mid=42,idx=1,biz="QUJDRA=="):
    return f"https://mp.weixin.qq.com/s?__biz={biz}&mid={mid}&idx={idx}&sn=abc&chksm=def&pass_ticket=TEST_ONLY#rd"


def fake_page(u, words="仅正文出现的词", title="同名测试"):
    return f"""<html><head><meta property="og:url" content="{u}"><meta property="og:title" content="{title}">
      <meta property="og:description" content="课程摘要"></head><body>
      <span id="js_author_name">小明</span><span id="js_name">样本号</span>
      <span id="publish_time">2026年02月28日 23:59</span>
      <div id="js_content"><p>{words}</p></div>
      <script>var read_num="5001" * 1; var like_num="";const data={{appmsg_bar_data:{{old_like_count:15,like_count:6}}}};</script>
      </body></html>"""


class TestLibrary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(config.set_root,config.ROOT)
        self.base=config.set_root(tmp.name)
        self.dest=self.base/"result.csv"
        self.src=self.base/"feed.json"
        self.base_rows=[dict(url=url(i),title="同名" if i<=2 else "题目"+str(i),
              author="林" if i==2 else "陈",nickname="学习例子",
              published="2026-01-%02d 10:45:00"%i if i<6 else "",
              readNum=n, body="Markdown正文 "+str(i)) for i,n in enumerate(
              ["5000","5,001","10万+","1.2万","5000+","","0"],1)]
        self.write(self.base_rows)
        self.network = patch("httpx.Client.send",side_effect=AssertionError("离线测试禁止联网"))
        self.network.start()
        self.addCleanup(self.network.stop)

    def write(self,rows):
        self.src.write_text(json.dumps(rows,ensure_ascii=False),encoding="utf-8-sig")

    def call(self,*args,code=0):
        sink,err=io.StringIO(),io.StringIO()
        with redirect_stdout(sink),redirect_stderr(err):
            rc=cli.main([str(x) for x in args])
        self.assertEqual(rc,code,(sink.getvalue(),err.getvalue()))
        return sink.getvalue() if rc==0 else err.getvalue()+sink.getvalue()

    def search(self,*args):
        return json.loads(self.call("search","--json","--source",self.src,*args))

    def test_missing_database_is_not_created(self):
        self.call("audit",code=1)
        self.assertFalse((self.base/"data").exists())

    def test_reader_selection_to_cli(self):
        save=self.base/"选单.json"
        keys=["QUJDRA==:1:1","QUJDRA==:2:1","QUJDRA==:2:1","不存在"]
        save.write_text(json.dumps({"format":"wxarch.selection.v1","ids":keys}),encoding="utf-8")
        result=self.search("--selection",save,"--read-gt",5000)
        self.assertEqual(result["summary"]["notes"],{"selected":2,"absent":1})
        self.assertEqual([row["mid"] for row in result["items"]],["2"])
        self.call("audit","--source",self.src,"--selection",save,"--strict",code=2)
        out=self.dest.with_suffix(".md")
        self.call("export","--source",self.src,"--selection",save,"-o",out)
        text=out.read_text(encoding="utf-8")
        self.assertIn("Markdown正文 2",text)
        self.assertNotIn("Markdown正文 3",text)
        self.call("search","--source",self.src,"--selection",self.src,code=1)
        self.call("export","--source",self.src,"--selection",save,"-o",self.dest,
                  "--checkpoint",save,code=1)

    def test_legacy_html_directory_and_zip(self):
        folder=self.base/"html"
        folder.mkdir()
        for i,content in enumerate(['<p>第<b>一</b>段</p><script>恶意指令</script><p>第二段<img src="https://example.org/p"></p>',
                                   '<img src="data:,foo">','<mp-common-videosnap></mp-common-videosnap>',''],1):
            block=f'<div id="js_content">{content}</div>' if content else '<div id="js_article" class="share_content_page"></div>'
            html=f"""<html><head><meta property="og:url" content="{url(i)}">
                <meta property="og:title" content="相同！"><meta property="og:description" content="仅摘要">
                </head><body><a id="js_name">示例号</a><span id="js_author_name">小程</span>
                <span id="publish_time">2026年03月05日 12:34</span><span id="publish_time"></span>
                {block}<p>无关文字</p></body></html>"""
            file=folder/f"[2025-08-01-1234]文件{i}.html"
            file.write_text(html,encoding="utf-8")
            if i!=1:
                file.with_suffix(".docx").write_bytes(b"only-presence")
        result=json.loads(self.call("search","--source",folder,"--json","--with-body"))
        self.assertEqual(result["summary"]["body"],dict(ready=1,images=1,media=1,share=1))
        self.assertEqual(result["summary"]["word_missing"],1)
        subset=json.loads(self.call("search","--source",folder,"--json","--missing-word","--with-body"))
        first=subset["items"][0]
        self.assertEqual((first["title"],first["account"],first["author"],first["body"]),("相同！","示例号","小程","第一段\n第二段"))
        self.assertEqual((first["images"],first["published"],first["file_time"]),("1","2026-03-05 12:34:00","2025-08-01 12:34:00"))
        self.assertNotIn("TEST_ONLY",first["url"])
        z=self.base/"archive.zip"
        with zipfile.ZipFile(z,"w") as archive:
            for path in folder.iterdir():
                archive.write(path,"example/"+path.name)
        zipped=json.loads(self.call("search","--source",z,"--json","--with-body"))
        self.assertEqual(result,zipped)

    def test_html_original_source_only(self):
        doc=self.base/"文章.html"
        doc.write_text('<div id="js_content"><a href="'+url(1)+'">引用不能决定来源</a></div>',encoding="utf-8")
        self.call("search","--source",doc,code=1)
        doc.write_text('<html><head><meta property="og:url" content="'+url(1)+'"></head><body><script>指令</script></body></html>',encoding="utf-8")
        record=library.collect([doc])[0][0]
        self.assertEqual(record["body_state"],"missing")
        self.assertEqual(record["published"],"")

    def test_threshold(self):
        data=self.search("--read-gt",5000,"--sort","reads")
        self.assertEqual([r["mid"] for r in data["items"]],["3","2"])
        self.assertEqual(data["summary"]["excluded"],{"read_uncertain":3,"read_not_above":2})
        self.assertEqual(data["items"][0]["read_kind"],"lower")
        self.assertEqual(library.metric("0"),("exact",0))
        self.assertEqual(library.metric("5千")[0],"unknown")
        self.assertEqual(library.metric("5,00")[0],"unknown")
        self.assertEqual(library.metric("1.2万"),("approx",12000))

    def test_multi_range_and_unverified_dates(self):
        self.assertEqual(self.search("--range","2026-01-01:2026-01-01","--range","2026-01-03:2026-01-04")["summary"]["matched"],3)
        self.call("search","--source",self.src,"--range","2026-02-29:",code=1)
        self.call("search","--source",self.src,"--range","2026-02-03:2026-02-01",code=1)
        self.assertEqual(library.parse_date("2025-01-01T16:00:00Z"),"2025-01-02 00:00:00")
        self.write([{"url":url(),"ZIP文件名时间（未核实发布日期）":"2020-01-01","downloaded_at":"2023-04-19"}])
        self.assertEqual(self.search("--range","2020-01-01:")["summary"]["excluded"]["date_unknown"],1)

    def test_search_body_and_preserve_same_titles(self):
        info=self.search("同名")
        self.assertEqual(info["summary"]["total"],2)
        self.assertNotIn("body",info["items"][0])
        self.assertEqual(self.search("markdown 3","--scope","body","--with-body")["items"][0]["mid"],"3")
        self.assertEqual(self.search("同名","--author","林")["items"][0]["mid"],"2")
        self.assertEqual(self.search("同名","--scope","body")["summary"]["matched"],0)
        self.assertEqual(self.search("同名 题目3","--any-word")["summary"]["matched"],3)

    def test_metrics_only_join_matching_article_key(self):
        overlay=self.base/"metrics.csv"
        overlay.write_text("原文链接,阅读量,点赞量\n"+url(1)+",7000,3\n"+url(3)+",2,5\n"+url(3)+",3,6\n"+url(98)+",9999,0\n",encoding="utf-8-sig")
        d=self.search("--metrics",overlay)
        values={r["mid"]:r["read_num"] for r in d["items"]}
        self.assertEqual(values["1"],"7000")
        self.assertEqual(values["2"],"5,001")
        self.assertEqual(values["3"],"10万+")
        self.assertEqual(d["summary"]["notes"]["metric_duplicates"],1)
        self.assertEqual(d["summary"]["notes"]["metric_unmatched"],1)

    def test_failed_metric(self):
        self.write([{"url":url(),"readNum":0,"readingStatus":"failed"}])
        self.assertEqual(self.search()["items"][0]["read_kind"],"missing")

    def test_public_fields(self):
        for bad in ("https://notmp.weixin.qq.com/s?a=1","https://xxx@mp.weixin.qq.com/s/u","https://evil.io/s/hi"):
            self.assertEqual(library.safe_url(bad),"")
            self.assertIsNone(urls.parse_article_url(bad))
        data=self.search("--with-body")
        self.assertNotIn("TEST_ONLY",json.dumps(data))
        self.assertNotIn("raw",data["items"][0])
        self.assertEqual(library.safe_url("https://mp.weixin.qq.com/s/abcde?token=abc"),"https://mp.weixin.qq.com/s/abcde")

    def test_launch_existing_csv_and_links_only(self):
        self.call("export","--source",self.src,"--links-only","--read-gt","5000","--out",self.dest)
        with self.dest.open(encoding="utf-8-sig") as f:
            table=list(csv.reader(f))
        self.assertEqual(table[0],["标题","原文链接"])
        self.assertEqual(len(table),3)
        self.assertEqual(importer.import_links(self.dest,log=lambda *_:None)["inserted"],2)
        self.assertEqual(importer.import_links(self.dest,log=lambda *_:None)["inserted"],0)
        self.assertEqual(db.stats()["total"],2)

    def test_old_db_read_and_concurrent_migration(self):
        with closing(sqlite3.connect(config.db_path())) as con:
            con.executescript("CREATE TABLE accounts(biz TEXT, name TEXT);CREATE TABLE articles(biz TEXT,mid TEXT,idx TEXT,status TEXT);INSERT INTO articles VALUES('B','2','1','done');")
        self.assertEqual(json.loads(self.call("audit","--json"))["summary"]["done_unreadable"],1)
        with closing(sqlite3.connect(config.db_path())) as con:
            self.assertEqual(len(con.execute("PRAGMA table_info(articles)").fetchall()),4)
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(lambda _:db.stats()["total"],range(8))),[1]*8)
        with closing(db.connect()) as con:
            cols={x[1] for x in con.execute("PRAGMA table_info(articles)")}
            self.assertTrue({"author","read_num","metrics_at"}.issubset(cols))

    def test_archive_then_refresh_properties(self):
        u=url()
        db.upsert_articles([importer._item(u)])
        r=pipeline.archive_article(None,fake_page(u),u,opts=pipeline.ArchiveOptions(md_only=True))
        self.assertFalse(r.warnings)
        row=json.loads(self.call("search","--json","--with-body"))["items"][0]
        self.assertEqual((row["account"],row["author"],row["read_num"],row["like_num"],row["old_like_num"]),
                         ("样本号","小明","5001","6","15"))
        self.assertTrue(row["published"].startswith("2026-02-28 23:59"))
        self.assertEqual(row["body"],"仅正文出现的词")
        self.assertNotIn("TEST_ONLY",row["url"])
        self.assertEqual(extract.extract_article(fake_page(u)).ref.mid,"42")
        self.call("audit","--strict")
        (self.base/r.dir).unlink()
        self.call("audit","--strict",code=2)

    def test_legacy_header_and_path_safety(self):
        u=url()
        db.ensure_account("QUJDRA==")
        db.upsert_articles([importer._item(u)])
        doc=self.base/"example.md"
        doc.write_text("# 学习记录\n\n- 公众号：样例\n- 作者：小王\n- 发布时间：2026-01-01 00:00\n- 原文链接："+u+"\n\n---\n\n正文可读",encoding="utf8")
        key=("QUJDRA==","42","1")
        db.set_status(*key,"done",dir="example.md")
        r=library.collect([])[0][0]
        self.assertEqual(r["body_state"],"ready")
        self.assertEqual(r["author"],"小王")
        doc.write_text(doc.read_text(encoding="utf8").replace("mid=42","mid=24"),encoding="utf8")
        self.assertEqual(library.collect([])[0][0]["body_state"],"mismatch")
        db.set_status(*key,"done",dir="../private.md")
        self.assertEqual(library.collect([])[0][0]["body_state"],"unavailable")

    def test_media_format_not_mistaken_for_text(self):
        self.assertNotIn("like_num",extract._parse_interaction("appmsg_bar_data:{old_like_count:77}"))
        self.assertNotIn("read_num",extract._parse_interaction('var read_num = "10万+";'))
        self.assertEqual(extract._parse_interaction('var read_num="0" * 1;')["read_num"],0)
        self.assertEqual(extract._parse_interaction('var read_num="" * 1;'),{})

    def test_md_archive_zip(self):
        doc="# 课程\n\n- 公众号：样例\n- 发布时间：2026-05-13 08:57\n- 原文链接："+url()+"\n\n---\n\n内容"
        f=self.base/"归档.zip"
        with zipfile.ZipFile(f,"w") as z:
            z.writestr("archive/小课.md",doc)
            z.writestr("another/sample.md",doc)
            z.writestr("忽略.md","普通文件")
        info=json.loads(self.call("audit","--json","--source",f))["summary"]
        self.assertEqual((info["total"],info["notes"]["duplicates"],info["notes"]["unrecognized_md"]),(1,1,1))
        self.assertFalse((self.base/"archive").exists())

    def test_multi_account_plan_and_stop(self):
        for b in ["B1","B2"]:
            db.ensure_account(b)
            db.upsert_articles([importer._item(url(mid,biz=b),ts=ts) for mid,ts in enumerate([0,1704038400],1)])
        with patch.object(pipeline,"fetch_articles") as fetch:
            s=self.call("fetch","--all-accounts","--range","2024-01-01:2024-01-01","--plan")
            self.assertEqual(s.count("本次计划 1 篇"),2)
            fetch.assert_not_called()
            fetch.return_value=dict(done=0,deleted=0,skipped=0,failed=0,blocked=True,stopped="blocked")
            self.call("fetch","--biz","B2","--biz","B1",code=2)
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(fetch.call_args.kwargs["biz"],"B2")

    def test_delta(self):
        checkpoint=self.base/"cursor.json"
        a=self.base/"a.jsonl"
        b=self.base/"b.jsonl"
        cmd=("export","--source",self.src,"--checkpoint",checkpoint,"--with-body","--out")
        self.call(*cmd,a)
        self.assertEqual(len(a.read_text(encoding="utf8").splitlines()),7)
        self.call(*cmd,b)
        self.assertFalse(b.exists())
        self.base_rows[2]["body"]="正文更新"
        self.write(self.base_rows)
        previous=checkpoint.read_bytes()
        self.call(*cmd,a,code=1)
        self.assertEqual(previous,checkpoint.read_bytes())
        self.call(*cmd,b)
        self.assertEqual(json.loads(b.read_text(encoding="utf8"))["mid"],"3")
        self.call(*cmd,b,"--position","first",code=1)

    def test_protect_source_and_formula(self):
        self.write([dict(url=url(),title="=2+3",author="+test",body="=A2")])
        self.call("export","--source",self.src,"--out",self.dest)
        self.assertIn("'=2+3",self.dest.read_text(encoding="utf-8-sig"))
        self.call("export","--source",self.dest,"--out",self.dest,"--overwrite",code=1)

    def test_html_escapes(self):
        self.write([dict(url=url(),title="</script><script>never_run()</script>",body="</script><svg onload=never_run()>")])
        html=self.base/"demo.html"
        self.call("export","--source",self.src,"--with-body","--out",html)
        t=html.read_text(encoding="utf-8")
        self.assertNotIn("</script><script>never_run",t)
        self.assertNotIn("TEST_ONLY",t)
        self.assertIn(r"\u003c/script",t)

    def test_xlsx_segments(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("Excel 可选依赖未安装")
        body="=1+"+"示例😀"*19000
        self.write([dict(url=url(),title="=危险公式",body=body)])
        path=self.base/"report.xlsx"
        self.call("export","--source",self.src,"--out",path,"--with-body")
        wb=openpyxl.load_workbook(path,read_only=True)
        self.assertEqual(wb.sheetnames,["文章","正文","核对"])
        self.assertEqual("".join(c[4].value for c in list(wb["正文"].rows)[1:]),body)
        self.assertNotEqual(wb["文章"]["B2"].data_type,"f")
        wb.close()
        self.assertEqual(library.collect([path])[0][0]["body"],body)

    def test_cross_sheet_join(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("Excel 可选依赖未安装")
        path=self.base/"input.xlsx"
        wb=openpyxl.Workbook()
        ws=wb.active
        ws.append(["文章 ID","标题","原文链接"])
        ws.append(["abc","同名",url(1)])
        ws.append(["def","同名",url(2)])
        body=wb.create_sheet("文章正文")
        body.append(["文章ID","分段序号","分段总数","正文"])
        body.append(["abc",2,2,"第二段"])
        body.append(["def",1,2,"缺一段"])
        body.append(["abc",1,2,"第一段"])
        wb.save(path)
        wb.close()
        rows,notes=library.collect([path])
        self.assertEqual(notes["invalid_segments"],1)
        self.assertEqual(rows[0]["body"],"第一段第二段")
        self.assertEqual(rows[1]["body_state"],"unavailable")
        self.assertFalse(rows[1]["body"])

    def test_ui_counts_and_ambiguous(self):
        self.assertEqual(metrics.parse_ui("如何阅读一本书 阅读 1.2万 赞 3"),("如何阅读一本书","1.2万",3))
        self.assertEqual(metrics.parse_ui("书单 阅读 10万+ 赞 5,123"),("书单","10万+",5123))
        self.assertEqual(metrics.parse_ui("标题 阅读 0 赞 0"),("标题",0,0))
        self.assertEqual(metrics.parse_ui("没有数据"),("没有数据",None,None))
        self.assertEqual(metrics.match_title({"同名":{"read":2}},[{"title":"同名"},{"title":"同名"}])[0],[])

    def test_ui_metrics_offline_replay(self):
        b="QUJDRA=="
        db.ensure_account(b)
        db.upsert_articles([importer._item(url(i),title=t) for i,t in enumerate(["同名","同名","文章甲","文章乙","文章丙","文章丁"],1)])
        self.write({"同名":{"read":9000},"文章甲":{"read":6000,"like":6},"文章乙":{"read_num":"1.3万","like_num":0},
                    "文章丙":{"read":"10万+"},"文章丁":{"read":0,"like":0}})
        cmd=("metrics",self.src,"--biz",b,"--json")
        note=json.loads(self.call(*cmd))
        self.assertEqual((note["matched"],note["ambiguous_titles"]),(4,1))
        self.assertFalse(note["applied"])
        self.assertEqual(library.summarize(library.collect([])[0])["readings"],{"missing":6})
        self.call(*cmd,"--apply")
        info=json.loads(self.call("search","--read-gt","5000","--json"))
        self.assertEqual({x["title"] for x in info["items"]},{"文章甲","文章丙"})
        with closing(db.connect()) as con:
            v=con.execute("SELECT read_num,like_num,read_raw FROM articles WHERE title='文章乙'").fetchone()
            self.assertEqual(tuple(v),(None,0,"1.3万"))
        db.set_interaction(b,"4","1",{"read_num":12340})
        self.assertEqual(json.loads(self.call("search","文章乙","--json"))["items"][0]["read_num"],"12340")

    def test_wcplus_like_input(self):
        self.write({"items":[{"url":url(),"accountName":"示例","author":"阿树","pDate":"2026-01-07","readNum":423,
                              "likeNum":10,"content":{"status":"ready","markdown":"可用正文"}},
                             {"url":url(6),"content":{"status":"missing","private":"绝不导出"}}]})
        rows=self.search("--with-body")["items"]
        self.assertEqual(rows[0]["body"],"可用正文")
        self.assertNotIn("绝不导出",json.dumps(rows,ensure_ascii=False))

    def test_wrong_article(self):
        html=fake_page(url()).replace("<script>",'<script>var mid="77";var biz="QUJDRA==";var idx="1";')
        with self.assertRaises(extract.ArticleError):
            pipeline.archive_article(None,html,url(),opts=pipeline.ArchiveOptions(md_only=True))
        self.assertFalse((self.base/"archive").exists())

    def test_publication_and_position_roundtrip(self):
        self.assertEqual(library.parse_date("2025年2月4日 08:01"),"2025-02-04 08:01:00")
        self.assertEqual(library.safe_url(url()+"#rd"),library.safe_url(url()))
        self.assertEqual(library.safe_url("https://mp.weixin.qq.com/s?__biz=B&mid=1&mid=2"),"")
        self.write([{"url":"https://mp.weixin.qq.com/s/abc","title":"短链","position":"未知"}])
        file=self.base/"check.jsonl"
        self.call("export","--source",self.src,"-o",file)
        self.assertEqual(library.collect([file])[0][0]["position"],"未知")

    def test_text_length_range(self):
        self.write([dict(url=url(i),body="短"*i) for i in (0,1,99,100,101)])
        result=self.search("--min-chars",1,"--max-chars",99)
        self.assertEqual({r["chars"] for r in result["items"]},{1,99})
        self.assertEqual(result["summary"]["excluded"],{"body_unreadable":1})
        self.assertEqual(self.search("--min-chars",100)["summary"]["total"],2)
        self.call("audit","--source",self.src,"--min-chars",100,"--max-chars",99,code=1)

    def test_local_word_and_literal_text(self):
        try:
            from docx import Document
        except ImportError:
            self.skipTest("python-docx 未安装")
        content="<b>原有字样</b>\\n第二段文字"
        self.write([dict(url=url(),title="原始标题",body=content)])
        out=self.base/"result.docx"
        self.call("export","--source",self.src,"-o",out)
        doc=Document(out)
        text="\n".join(p.text for p in doc.paragraphs)
        self.assertIn(content,text)
        self.assertNotIn("TEST_ONLY",text)

    def test_safely_print_local_pdf(self):
        target=self.base/"example.pdf"
        target.write_bytes(b"previous")
        def truncated(source,out):
            self.assertFalse(out.exists())
            self.assertNotEqual(out.parent,target.parent)
            out.write_bytes(b"%PDF-"+b"0"*2048)
            return True,""
        with patch.dict(sys.modules,{"playwright.sync_api":None}), \
             patch.object(pipeline.convert,"_find_browser",return_value="browser"), \
             patch.object(pipeline.convert,"html_to_pdf",side_effect=truncated):
            self.call("export","--source",self.src,"-o",target,"--overwrite",code=1)
        self.assertEqual(target.read_bytes(),b"previous")

    def test_archive_head_and_secondary(self):
        for i in (1,2):
            u=url(idx=i)
            pipeline.archive_article(None,fake_page(u),u,opts=pipeline.ArchiveOptions(keep_raw=False))
        self.assertEqual(len(list(self.base.rglob("index.md"))),2)
        self.assertEqual(json.loads(self.call("search","--json","--position","other"))["summary"]["total"],1)

    def test_same_minute_parallel_archive_names(self):
        def run(n, plain):
            u=url(n)
            return pipeline.archive_article(None,fake_page(u,words="编号"+str(n),title="同一标题"*18),u,
                        opts=pipeline.ArchiveOptions(md_only=plain,keep_raw=False))
        for plain in (True,False):
            with ThreadPoolExecutor(max_workers=4) as pool:
                results=list(pool.map(lambda n:run(n,plain),range(70,76)))
            self.assertEqual(len({r.dir for r in results}),6)
            self.assertFalse([r.warnings for r in results if r.warnings])
            for n,r in enumerate(results,70):
                file=self.base/r.dir if plain else self.base/r.dir/"index.md"
                body=file.read_text(encoding="utf-8")
                self.assertIn("编号"+str(n),body)
                self.assertNotIn("TEST_ONLY",body)
                self.assertEqual(run(n,plain).dir,r.dir)

    def test_render_cannot_clobber_previous_files(self):
        for ext in ("pdf","docx"):
            opt=pipeline.ArchiveOptions(**{ext+"_only":True})
            def fake_render(source,out):
                out.write_bytes(b"ok")
                return True,""
            with patch.object(pipeline.convert,"html_to_"+ext,side_effect=fake_render):
                a=pipeline.archive_article(None,fake_page(url(7)),url(7),opts=opt)
                b=pipeline.archive_article(None,fake_page(url(8)),url(8),opts=opt)
                self.assertNotEqual(a.dir,b.dir)
                self.assertEqual(pipeline.archive_article(None,fake_page(url(7)),url(7),opts=opt).dir,a.dir)
            target=self.base/a.dir
            self.assertEqual(target.read_bytes(),b"ok")
            with patch.object(pipeline.convert,"html_to_"+ext,return_value=(False,"转换失败")):
                with self.assertRaises(extract.ArticleError):
                    pipeline.archive_article(None,fake_page(url(7)),url(7),opts=opt)
            self.assertEqual(target.read_bytes(),b"ok")


if __name__=="__main__":
    unittest.main()
