"""数据库互动数据字段与老库迁移回归测试（不联网）。运行：python tests/test_db.py"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wxarch import config, db  # noqa: E402


class TestInteractionSchema(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        config.set_root(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_old_database_is_migrated_without_data_loss(self):
        path = config.db_path()
        old = sqlite3.connect(path)
        old.execute("""CREATE TABLE articles (biz TEXT, mid TEXT, idx TEXT, sn TEXT, title TEXT,
            digest TEXT, url TEXT, cover TEXT, publish_ts INTEGER, item_type TEXT, raw TEXT,
            status TEXT, error TEXT, dir TEXT, fetched_at REAL, PRIMARY KEY(biz,mid,idx))""")
        old.execute("INSERT INTO articles(biz,mid,idx,title) VALUES ('b','m','1','旧文章')")
        old.commit(); old.close()

        con = db.connect()
        cols = {r["name"] for r in con.execute("PRAGMA table_info(articles)")}
        self.assertTrue(set(db.INTERACTION_FIELDS).issubset(cols))
        row = con.execute("SELECT title, read_num FROM articles WHERE mid='m'").fetchone()
        self.assertEqual(row["title"], "旧文章")
        self.assertIsNone(row["read_num"])
        con.close()

    def test_set_interaction_only_overwrites_provided_fields(self):
        db.upsert_articles([{"biz": "b", "mid": "m", "idx": "1", "title": "标题"}])
        db.set_interaction("b", "m", "1", {"read_num": 1234, "like_num": None, "comment_num": 7})
        con = db.connect()
        row = con.execute("SELECT read_num, like_num, comment_num FROM articles WHERE biz='b'").fetchone()
        con.close()
        self.assertEqual(row["read_num"], 1234)
        self.assertIsNone(row["like_num"])
        self.assertEqual(row["comment_num"], 7)
        db.set_interaction("b", "m", "1", {"read_num": 99})
        con = db.connect()
        row = con.execute("SELECT read_num, comment_num FROM articles WHERE biz='b'").fetchone()
        con.close()
        self.assertEqual(row["read_num"], 99)
        self.assertEqual(row["comment_num"], 7)


if __name__ == "__main__":
    unittest.main()
