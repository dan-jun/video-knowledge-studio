from __future__ import annotations

import hashlib
import hmac
import time
import unittest

from vks.auth import Auth


class AuthTests(unittest.TestCase):
    def test_session_round_trip(self):
        auth = Auth("correct horse", "test-secret")
        self.assertTrue(auth.verify("correct horse"))
        self.assertFalse(auth.verify("wrong"))
        token = auth.issue()
        self.assertTrue(auth.check(token))

    def test_tampered_session_is_rejected(self):
        auth = Auth("pw", "test-secret")
        token = auth.issue()
        self.assertFalse(auth.check(token[:-1] + ("0" if token[-1] != "0" else "1")))

    def test_expired_and_malformed_tokens_are_rejected(self):
        auth = Auth("pw", "test-secret")
        expired = int(time.time()) - 60
        signature = hmac.new(b"test-secret", f"v1|{expired}".encode(), hashlib.sha256).hexdigest()
        self.assertFalse(auth.check(f"{expired}.{signature}"))
        self.assertFalse(auth.check(""))
        self.assertFalse(auth.check("abc"))
        self.assertFalse(auth.check("not-a-number.deadbeef"))

    def test_authorized_reads_cookie_and_token_headers(self):
        auth = Auth("pw", "test-secret")
        token = auth.issue()
        self.assertTrue(auth.authorized({"Cookie": f"vks_session={token}"}))
        self.assertTrue(auth.authorized({"X-VKS-Token": token}))
        self.assertFalse(auth.authorized({"Cookie": "vks_session=bogus"}))
        self.assertFalse(auth.authorized({}))

    def test_disabled_auth_accepts_every_request(self):
        auth = Auth("", "test-secret")
        self.assertFalse(auth.enabled)
        self.assertTrue(auth.authorized({}))

    def test_zero_day_tokens_expire_immediately(self):
        auth = Auth("pw", "test-secret", days=0)
        token = auth.issue()
        self.assertIn(".", token)
        self.assertFalse(auth.check(token))


if __name__ == "__main__":
    unittest.main()
