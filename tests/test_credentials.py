import unittest

from _util import make_sandbox
from publisher.account.credentials import CredentialStore
from publisher.approval import issue_token, verify_token
from publisher.logging_conf import redact


class TestCredentialsAndApproval(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()

    def tearDown(self):
        self.conn.close()

    def test_encrypt_roundtrip(self):
        s = CredentialStore(self.cfg)
        t = s.encrypt("cookie=abc; refresh_token=xyz")
        self.assertEqual(s.decrypt(t), "cookie=abc; refresh_token=xyz")
        self.assertNotIn("refresh_token", t)

    def test_save_load_json(self):
        s = CredentialStore(self.cfg)
        s.save_json("acct_zhihu_001", "storage_state", {"cookies": [{"name": "z_c0"}]})
        self.assertTrue(s.has("acct_zhihu_001"))
        self.assertEqual(s.load_json("acct_zhihu_001", "storage_state")["cookies"][0]["name"], "z_c0")

    def test_approval_binding(self):
        chash = "a" * 64
        token = issue_token(self.cfg, chash, ["acct_zhihu_001", "acct_bili_001"])
        self.assertEqual(verify_token(self.cfg, token, chash, ["acct_bili_001", "acct_zhihu_001"])[0], True)
        self.assertFalse(verify_token(self.cfg, token, "b" * 64, ["acct_zhihu_001"])[0])
        self.assertFalse(verify_token(self.cfg, token, chash, ["acct_zhihu_001"])[0])
        self.assertFalse(verify_token(self.cfg, "appr_fake", chash, ["acct_zhihu_001"])[0])

    def test_log_redaction(self):
        s = redact("Cookie: z_c0=123456; 验证码 884921; 手机号 13800138000; task=content_abc")
        self.assertNotIn("z_c0=123456", s)
        self.assertNotIn("884921", s)
        self.assertNotIn("13800138000", s)
        self.assertIn("content_abc", s)


if __name__ == "__main__":
    unittest.main()
