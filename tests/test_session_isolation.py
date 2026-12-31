import fcntl
import unittest

from _util import make_sandbox
from publisher.account.session import SessionManager
from publisher.errors import AuthExpired, RateLimited, SessionBusy, classify, is_retryable
from publisher.models import ErrorCode


class TestSessionIsolation(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.sm = SessionManager(self.cfg, self.conn, self.reg)

    def tearDown(self):
        self.conn.close()

    def test_each_account_has_own_profile_and_lock(self):
        a = self.sm.profile_dir(self.reg.get("acct_zhihu_001"))
        b = self.sm.profile_dir(self.reg.get("acct_zhihu_002"))
        self.assertNotEqual(a, b)
        self.assertNotEqual(self.sm.lock_path("acct_zhihu_001"), self.sm.lock_path("acct_zhihu_002"))
        self.assertTrue(a.exists() and b.exists())

    def test_same_profile_lock_is_exclusive(self):
        p = self.sm.lock_path("acct_zhihu_001")
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a+") as f1:
            fcntl.flock(f1, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with open(p, "a+") as f2:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(f2, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f1, fcntl.LOCK_UN)

    def test_error_classification(self):
        self.assertEqual(classify(AuthExpired("x")), ErrorCode.AUTH_EXPIRED)
        self.assertEqual(classify(RateLimited("x")), ErrorCode.RATE_LIMIT)
        self.assertEqual(classify(ValueError("请求 -352 风控")), ErrorCode.RATE_LIMIT)
        self.assertEqual(classify(ValueError("跳转到 /login")), ErrorCode.AUTH_EXPIRED)
        self.assertEqual(classify(ValueError("Connection reset by peer")), ErrorCode.NETWORK)
        self.assertTrue(is_retryable(ErrorCode.NETWORK))
        self.assertFalse(is_retryable(ErrorCode.AUTH_EXPIRED))
        self.assertTrue(isinstance(SessionBusy("x").code, ErrorCode))


if __name__ == "__main__":
    unittest.main()
