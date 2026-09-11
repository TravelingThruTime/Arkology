"""
Tests for Reset Auctions, the $360 minimum, ledger persistence across delete,
and Investors authorization. Run: python3 -m unittest tests.test_arena_investing
"""
import os, sys, random, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("ARK_ADMIN_PASSWORD", "x")
os.environ.setdefault("ARK_PUBLIC_ORIGIN", "https://localhost")
import server


class ArenaInvestingTests(unittest.TestCase):
    def setUp(self):
        self.app = server.app.test_client()
        self.H = {"X-Ark-Request": "1", "Host": "localhost", "Origin": "https://localhost"}
        self.sfx = str(random.randint(100000, 999999))

    def _auth(self, tok):
        d = dict(self.H); d["X-Token"] = tok; return d

    def _reg(self, who, **extra):
        body = {"username": who + self.sfx, "password": "password12345",
                "first": who.title(), "last": "X", "city": "Ark"}
        body.update(extra)
        return self.app.post("/arena/api/register", headers=self.H, json=body).get_json()["token"]

    def _live_bond_company(self):
        admin = self._reg("admin")
        eid = self.app.post("/arena/api/events", headers=self._auth(admin),
                            json={"city": "Ark", "venue": "H", "date": "2099-12-31", "time": "18:00"}).get_json()["id"]
        founder = self._reg("founder")
        cid = self.app.post(f"/arena/api/events/{eid}/companies", headers=self._auth(founder),
                            data={"name": "Co", "capital": "1M", "bchAddress": "bitcoincash:qco"},
                            content_type="multipart/form-data").get_json()["id"]
        self.app.post(f"/arena/api/companies/{cid}/decide", headers=self._auth(admin), json={"approve": True})
        self.app.post(f"/arena/api/companies/{cid}/auction", headers=self._auth(founder),
                      json={"type": "bond", "start": 5, "step": 1, "lim": 20, "intervalMin": 15})
        self.app.post(f"/arena/api/companies/{cid}/auction/start", headers=self._auth(founder))
        return admin, founder, eid, cid

    def test_min_investment_enforced(self):
        admin, founder, eid, cid = self._live_bond_company()
        buyer = self._reg("buyer")
        # Bond purchase under $360 must be rejected.
        r = self.app.post(f"/arena/api/companies/{cid}/purchase", headers=self._auth(buyer),
                          json={"method": "bch", "usd": 100})
        self.assertEqual(r.status_code, 400)
        self.assertIn("Minimum", r.get_json()["error"])
        # $360 or more is accepted.
        r = self.app.post(f"/arena/api/companies/{cid}/purchase", headers=self._auth(buyer),
                          json={"method": "bch", "usd": 360})
        self.assertEqual(r.status_code, 200)

    def test_reset_requires_word_and_keeps_purchases(self):
        admin, founder, eid, cid = self._live_bond_company()
        buyer = self._reg("buyer")
        self.app.post(f"/arena/api/companies/{cid}/purchase", headers=self._auth(buyer),
                      json={"method": "bch", "usd": 500})
        # wrong word -> 400
        r = self.app.post(f"/arena/api/events/{eid}/reset-auctions", headers=self._auth(admin), json={"confirm": "nope"})
        self.assertEqual(r.status_code, 400)
        # correct word -> ok, and purchases survive
        r = self.app.post(f"/arena/api/events/{eid}/reset-auctions", headers=self._auth(admin), json={"confirm": "reset"})
        self.assertEqual(r.status_code, 200)
        import sqlite3
        c = sqlite3.connect(server.ARENA_DB); c.row_factory = sqlite3.Row
        n = c.execute("SELECT COUNT(*) n FROM arena_purchases WHERE company_id=?", (cid,)).fetchone()["n"]
        a = c.execute("SELECT status, start_ts FROM arena_auctions WHERE company_id=?", (cid,)).fetchone()
        c.close()
        self.assertGreaterEqual(n, 1, "purchases must survive a reset")
        self.assertIsNone(a, "reset now deletes the auction setup so owners re-pick Bond/RBF")

    def test_non_admin_cannot_reset(self):
        admin, founder, eid, cid = self._live_bond_company()
        stranger = self._reg("stranger")
        r = self.app.post(f"/arena/api/events/{eid}/reset-auctions", headers=self._auth(stranger), json={"confirm": "reset"})
        self.assertEqual(r.status_code, 403)

    def test_investors_owner_only(self):
        admin, founder, eid, cid = self._live_bond_company()
        stranger = self._reg("stranger")
        self.assertEqual(self.app.get(f"/arena/api/companies/{cid}/investors", headers=self._auth(stranger)).status_code, 403)
        self.assertEqual(self.app.get(f"/arena/api/companies/{cid}/investors", headers=self._auth(founder)).status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
