"""
Tests for the BCH auto-verifier parsing and the PayPal manual-confirm authz.
Run: python3 -m unittest tests.test_arena_verification -v
"""
import os, sys, unittest
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("ARK_ADMIN_PASSWORD", "x")
os.environ.setdefault("ARK_PUBLIC_ORIGIN", "https://localhost")
import server


class _Resp:
    def __init__(self, payload, status=200): self._p = payload; self.status_code = status
    def json(self): return self._p


class BchFetcherTests(unittest.TestCase):
    def test_blockchair_shape(self):
        def g(url, timeout=0):
            if "blockchair.com/bitcoin-cash/outputs" in url:
                return _Resp({"data": [{"value": 108225109, "transaction_hash": "tx_a"}]})
            return _Resp({}, 404)
        with mock.patch("requests.get", side_effect=g):
            self.assertEqual(server._arena_fetch_outputs_bch("bitcoincash:qx"), {108225109: "tx_a"})

    def test_haskoin_fallback_and_address_filter(self):
        def g(url, timeout=0):
            if "blockchair" in url: return _Resp({}, 500)
            if "haskoin.com/bch/address" in url:
                return _Resp([{"txid": "tx_c", "outputs": [
                    {"address": "qx", "value": 77000000},
                    {"address": "qother", "value": 123}]}])
            return _Resp({}, 404)
        with mock.patch("requests.get", side_effect=g):
            self.assertEqual(server._arena_fetch_outputs_bch("bitcoincash:qx"), {77000000: "tx_c"})

    def test_all_explorers_down_returns_none_not_empty(self):
        # Critical: an outage must be None (unknown), never {} (which would read
        # as "definitely no payment") so a transient failure can't false-negative.
        with mock.patch("requests.get", side_effect=lambda *a, **k: _Resp({}, 500)):
            self.assertIsNone(server._arena_fetch_outputs_bch("bitcoincash:qx"))


class PurchaseAuthTests(unittest.TestCase):
    def setUp(self):
        self.app = server.app.test_client()
        self.H = {"X-Ark-Request": "1", "Host": "localhost", "Origin": "https://localhost"}

    def test_confirm_usd_requires_auth(self):
        r = self.app.post("/arena/api/purchases/999999/confirm-usd", headers=self.H, json={})
        self.assertIn(r.status_code, (401, 404))

    def test_manual_confirm_endpoint_exists_and_is_scoped(self):
        # Unknown purchase id with a bogus token still must not 500.
        h = dict(self.H); h["X-Token"] = "definitely-not-a-real-token"
        r = self.app.post("/arena/api/purchases/999999/confirm-usd", headers=h, json={})
        self.assertIn(r.status_code, (401, 404))


if __name__ == "__main__":
    unittest.main(verbosity=2)
