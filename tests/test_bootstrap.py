import unittest

from _util import make_sandbox
from publisher import db
from publisher.gateway import queue


class TestBootstrap(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()

    def tearDown(self):
        self.conn.close()

    def test_ddl_tables(self):
        self.assertTrue(db.EXPECTED_TABLES.issubset(db.tables(self.conn)))

    def test_accounts_synced_and_isolated_profiles(self):
        accs = self.reg.list()
        self.assertEqual(len(accs), 4)
        paths = [a["profile_dir"] for a in db.list_accounts(self.conn)]
        self.assertEqual(len(paths), len(set(paths)))

    def test_sync_does_not_overwrite_status(self):
        self.reg.set_status("acct_zhihu_001", "OK")
        self.reg.sync_from_yaml()
        self.assertEqual(self.reg.get("acct_zhihu_001")["status"], "OK")

    def test_idempotency(self):
        c = queue.create_content(self.conn, "标题", "正文")
        for a in self.reg.list():
            self.reg.set_status(a["id"], "OK")
        from publisher.approval import issue_token
        ids = ["acct_zhihu_001"]
        token = issue_token(self.cfg, c["content_hash"], ids)
        r1 = queue.enqueue(self.conn, self.cfg, c["id"], ids, token)
        # 令牌单次消费：重放必须被拒，且不能产生对外动作
        r2 = queue.enqueue(self.conn, self.cfg, c["id"], ids, token)
        self.assertEqual(len(r1["task_ids"]), 1)
        self.assertEqual(r2["code"], "APPROVAL_REJECTED")
        self.assertIn("单次", r2["message"])
        # 即使人工重新签发令牌，业务幂等键也只保留一条任务
        token2 = issue_token(self.cfg, c["content_hash"], ids, conn=self.conn)
        r3 = queue.enqueue(self.conn, self.cfg, c["id"], ids, token2)
        self.assertEqual(len(r3["duplicates"]), 1)
        self.assertEqual(len(db.list_tasks(self.conn)), 1)
        # effect 以同一业务键唯一
        self.assertEqual(len(db.list_effects(self.conn)), 1)

    def test_claimable_skips_need_login(self):
        c = queue.create_content(self.conn, "标题2", "正文2")
        ids = ["acct_zhihu_001"]
        self.reg.set_status(ids[0], "OK")
        from publisher.approval import issue_token
        token = issue_token(self.cfg, c["content_hash"], ids)
        queue.enqueue(self.conn, self.cfg, c["id"], ids, token)
        self.assertEqual(len(db.claimable_tasks(self.conn)), 1)
        self.reg.set_status(ids[0], "NEED_LOGIN")
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)


if __name__ == "__main__":
    unittest.main()
