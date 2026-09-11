"""
Tests for the one-resident-per-BCH-address rule (benefits misrouting fix).
Run: python3 -m unittest tests.test_bch_uniqueness -v
"""
import os, sys, tempfile, sqlite3, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _make_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE residents (res_num INTEGER PRIMARY KEY, bch_address TEXT)")
    conn.executemany("INSERT INTO residents(res_num,bch_address) VALUES (?,?)", rows)
    conn.commit(); conn.close()


class BchUniquenessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "residents.db")
        _make_db(self.db, [
            (10, "bitcoincash:qz3yeruzcwjcp7cxdq2fvtwp07cvvl00rvlk73rqgv"),
            (17, "bitcoincash:qz3yeruzcwjcp7cxdq2fvtwp07cvvl00rvlk73rqgv"),  # pre-existing dup
            (18, "bitcoincash:qqajrrhcrqyj9qxv3hj58e8xkd4xx7c6k5v3xrdyuk"),
            (20, ""),   # no address
        ])
        import server
        self.server = server
        self._orig = server.RESIDENTS_DB
        server.RESIDENTS_DB = self.db

    def tearDown(self):
        self.server.RESIDENTS_DB = self._orig

    def test_normalize_prefix_and_case(self):
        n = self.server._norm_bch
        self.assertEqual(n("bitcoincash:qXyZ"), n("qxyz"))
        self.assertEqual(n("  BITCOINCASH:QABC  "), "qabc")
        self.assertEqual(n(None), "")
        self.assertEqual(n(""), "")

    def test_finds_existing_owner(self):
        o = self.server._bch_address_owner("bitcoincash:qqajrrhcrqyj9qxv3hj58e8xkd4xx7c6k5v3xrdyuk")
        self.assertEqual(o, 18)

    def test_prefix_insensitive_match(self):
        # bare form (no 'bitcoincash:') must still match the stored prefixed one
        o = self.server._bch_address_owner("qqajrrhcrqyj9qxv3hj58e8xkd4xx7c6k5v3xrdyuk")
        self.assertEqual(o, 18)

    def test_free_address_returns_none(self):
        self.assertIsNone(self.server._bch_address_owner("bitcoincash:qrneverusedaddr000000000000000000000000000"))

    def test_blank_is_always_free(self):
        self.assertIsNone(self.server._bch_address_owner(""))
        self.assertIsNone(self.server._bch_address_owner(None))

    def test_exclude_self_prevents_false_clash(self):
        # #18 re-saving their own address must not report themselves as a clash
        o = self.server._bch_address_owner(
            "bitcoincash:qqajrrhcrqyj9qxv3hj58e8xkd4xx7c6k5v3xrdyuk", exclude_res=18)
        self.assertIsNone(o)

    def test_exclude_reveals_other_holder_of_shared_addr(self):
        # excluding #10 from the pre-existing duplicate reveals #17 still holds it
        o = self.server._bch_address_owner(
            "bitcoincash:qz3yeruzcwjcp7cxdq2fvtwp07cvvl00rvlk73rqgv", exclude_res=10)
        self.assertEqual(o, 17)


if __name__ == "__main__":
    unittest.main(verbosity=2)
