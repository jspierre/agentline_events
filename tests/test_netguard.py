import unittest

from agentline_bridge.netguard import CallbackRejected, parse_callback_url, resolve_public


class NetguardTests(unittest.TestCase):
    def rejects(self, url, **kw):
        with self.assertRaises(CallbackRejected):
            parse_callback_url(url, **kw)

    def test_rules(self):
        parse_callback_url("https://chatgpt.com/backend-api/hooks/abc")
        self.rejects("http://chatgpt.com/x")
        self.rejects("https://user:pw@chatgpt.com/x")
        self.rejects("https://chatgpt.com/x#frag")
        self.rejects("https://chatgpt.com:8443/x")
        self.rejects("https://10.0.0.1/x")
        self.rejects("https://[::1]/x")
        self.rejects("ftp://chatgpt.com/x")
        self.rejects(None)

    def test_allowlist(self):
        parse_callback_url("https://api.chatgpt.com/x", allowlist=["chatgpt.com"])
        parse_callback_url("https://chatgpt.com/x", allowlist=["chatgpt.com"])
        self.rejects("https://evilchatgpt.com/x", allowlist=["chatgpt.com"])

    def test_private_resolution_blocked(self):
        for host in ["localhost", "127.0.0.1"]:
            with self.assertRaises(CallbackRejected) as cm:
                resolve_public(host, 443)
            self.assertEqual(cm.exception.reason, "blocked_address")


if __name__ == "__main__":
    unittest.main()
