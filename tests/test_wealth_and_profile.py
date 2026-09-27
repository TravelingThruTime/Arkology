"""
Tests for the Wealth Tax Estimate tool and the arena Edit Profile endpoint.
Run: python3 -m unittest tests.test_wealth_and_profile
"""
import os, sys, random, unittest, sqlite3, hashlib
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("ARK_ADMIN_PASSWORD", "x")
os.environ.setdefault("ARK_PUBLIC_ORIGIN", "https://localhost")
import server


def _seed_residents():
    """Seed a hexarchy caller (2), a plain citizen (10), and a target (42)."""
    c = sqlite3.connect(server.RESIDENTS_DB)
    c.execute("CREATE TABLE IF NOT EXISTS residents (res_num INTEGER PRIMARY KEY, first_name TEXT, last_name TEXT, password TEXT, alive INTEGER DEFAULT 1)")
    c.execute("CREATE TABLE IF NOT EXISTS gov_employees (res_num INTEGER, active TEXT, hexarchy TEXT, position TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS properties (id INTEGER PRIMARY KEY AUTOINCREMENT, property_num TEXT, address TEXT, amount_k REAL, owner_id INTEGER)")
    c.execute("CREATE TABLE IF NOT EXISTS bonds (id INTEGER PRIMARY KEY AUTOINCREMENT, serial_num TEXT, amount_k REAL, buyer_tag TEXT)")
    for rid in (2, 10, 42):
        c.execute("INSERT OR REPLACE INTO residents VALUES (?,?,?,?,1)", (rid, "R", str(rid), server.hash_pin("pw%d" % rid)))
    c.execute("DELETE FROM gov_employees")
    c.execute("DELETE FROM properties")
    c.execute("DELETE FROM bonds")
    c.execute("INSERT INTO gov_employees VALUES (2,'yes','yes','Hexarchy')")
    c.execute("INSERT INTO gov_employees VALUES (10,'yes','no','Artistic Council')")
    c.execute("INSERT INTO properties (property_num,address,amount_k,owner_id) VALUES ('P1','1 St',300,42)")
    c.execute("INSERT INTO properties (property_num,address,amount_k,owner_id) VALUES ('P2','2 Ave',500,42)")
    c.execute("INSERT INTO bonds (serial_num,amount_k,buyer_tag) VALUES ('B001',100,'Res#42')")
    c.commit(); c.close()


class WealthEstimateTests(unittest.TestCase):
    def setUp(self):
        self.app = server.app.test_client()
        self.H = {"X-Ark-Request": "1", "Host": "localhost", "Origin": "https://localhost"}
        _seed_residents()

    def _est(self, caller, pw, target):
        return self.app.post("/api/wealth-tax-estimate", headers=self.H,
                             json={"residentId": caller, "password": pw, "targetRes": target})

    def test_hexarchy_sees_totals(self):
        d = self._est(2, "pw2", 42).get_json()
        self.assertEqual(d["property"]["total"], 800000.0)   # 300k + 500k
        self.assertEqual(d["bonds"]["total"], 100000.0)
        self.assertGreaterEqual(d["grand_total"], 900000.0)

    def test_plain_citizen_forbidden(self):
        r = self._est(10, "pw10", 42)
        self.assertEqual(r.status_code, 403)

    def test_bad_target_handled(self):
        r = self._est(2, "pw2", "abc")
        self.assertEqual(r.status_code, 400)


class ArenaProfileTests(unittest.TestCase):
    def setUp(self):
        self.app = server.app.test_client()
        self.H = {"X-Ark-Request": "1", "Host": "localhost", "Origin": "https://localhost"}
        self.sfx = str(random.randint(100000, 999999))

    def _auth(self, tok):
        d = dict(self.H); d["X-Token"] = tok; return d

    def test_register_with_res_num_and_edit(self):
        tok = self.app.post("/arena/api/register", headers=self.H, json={
            "username": "prof" + self.sfx, "password": "password12345",
            "first": "P", "last": "R", "city": "Ark", "resNum": 77}).get_json()["token"]
        # profile GET shows the res#
        g = self.app.get("/arena/api/profile", headers=self._auth(tok)).get_json()
        self.assertEqual(g["resNum"], 77)
        # edit it
        r = self.app.post("/arena/api/profile", headers=self._auth(tok),
                          json={"first": "P", "last": "R", "city": "Buffalo", "resNum": 88})
        self.assertEqual(r.status_code, 200)
        g2 = self.app.get("/arena/api/profile", headers=self._auth(tok)).get_json()
        self.assertEqual(g2["resNum"], 88)
        self.assertEqual(g2["city"], "Buffalo")

    def test_profile_requires_auth(self):
        r = self.app.post("/arena/api/profile", headers=self.H, json={"city": "X"})
        self.assertEqual(r.status_code, 401)


if __name__ == "__main__":
    unittest.main(verbosity=2)
