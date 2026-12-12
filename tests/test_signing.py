import unittest

from agentline_bridge import signing


class SigningTests(unittest.TestCase):
    def test_standard_webhooks_reference_vector(self):
        # Test vector published by the Standard Webhooks project.
        secret = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
        sig = signing.sign(secret, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}')
        self.assertEqual(sig, "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=")

    def test_verify_roundtrip_and_tamper(self):
        secret = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
        body = b'{"a":1}'
        h = {"webhook-id": "evt_1", "webhook-timestamp": "1000",
             "webhook-signature": signing.sign(secret, "evt_1", 1000, body)}
        self.assertTrue(signing.verify(secret, h, body, now=1000))
        self.assertFalse(signing.verify(secret, h, b'{"a":2}', now=1000))
        self.assertFalse(signing.verify(secret, h, body, now=5000))  # stale timestamp

    def test_rotation_header_has_both(self):
        a = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
        b = "whsec_" + "QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFB"
        hdr = signing.signature_header([b, a], "id", 1, b"x")
        self.assertEqual(len(hdr.split(" ")), 2)
        h = {"webhook-id": "id", "webhook-timestamp": "1", "webhook-signature": hdr}
        self.assertTrue(signing.verify(a, h, b"x", now=1))
        self.assertTrue(signing.verify(b, h, b"x", now=1))

    def test_secret_validation(self):
        for bad in ["", "abc", "whsec_!!!", "whsec_" + "QUFB", "whsec_" + "QUFB" * 30]:
            with self.assertRaises(signing.InvalidSecret):
                signing.decode_secret(bad)


if __name__ == "__main__":
    unittest.main()
