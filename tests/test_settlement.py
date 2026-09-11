"""
Settlement tests. A mock chain lets us exercise every rule and every attack
without any real BCH. Run: python3 -m unittest tests.test_settlement -v
"""
import os, sys, time, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ark_settlement as S


class MockChain:
    """Pretend blockchain. Tests push outputs to simulate incoming payments."""
    def __init__(self):
        self._by_addr = {}
    def pay(self, address, amount_sat, txid, vout=0, confirmations=6):
        self._by_addr.setdefault(address, []).append(
            {"txid": txid, "vout": vout, "amount_sat": int(amount_sat), "confirmations": confirmations})
    def received_outputs(self, address):
        return list(self._by_addr.get(address, []))


TREASURY = "bitcoincash:qtreasuryxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


class SettlementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.conn = S.init_db(os.path.join(self.tmp, "settlement.db"))
        self.chain = MockChain()
        self.effects = []            # record obligation effects applied
    def effect(self, conn, invoice):
        # Simulated "apply the obligation": e.g. clear tax. Runs in the txn.
        self.effects.append((invoice["kind"], invoice["ref_id"], invoice["resident_id"],
                             invoice["paid_sat"], invoice.get("overpay_sat", 0)))

    def _invoice(self, kind="tax", ref="T-1", res=12, usd=100.0, rate=500.0):
        return S.create_invoice(self.conn, kind, ref, res, usd, rate, TREASURY)

    # ── issuing ────────────────────────────────────────────────────────────
    def test_amount_is_locked_and_unique(self):
        i1 = self._invoice(ref="T-1", res=12, usd=100, rate=500)   # 0.2 BCH = 20,000,000 sat
        i2 = self._invoice(ref="T-2", res=30, usd=100, rate=500)   # same base amount
        self.assertNotEqual(i1["amount_sat"], i2["amount_sat"],
                            "two invoices for the same USD must get different unique amounts")
        self.assertGreaterEqual(i1["amount_sat"], 20_000_000)
        self.assertLess(i1["amount_sat"], 20_000_000 + 1000)

    def test_one_live_invoice_per_obligation(self):
        self._invoice(ref="T-1", res=12)
        with self.assertRaises(Exception):
            self._invoice(ref="T-1", res=12)   # duplicate obligation blocked

    def test_server_computes_amount_not_client(self):
        # usd_to_sat is deterministic from server inputs; no client value involved.
        self.assertEqual(S.usd_to_sat(100.0, 500.0), 20_000_000)
        with self.assertRaises(ValueError):
            S.usd_to_sat(-5, 500)
        with self.assertRaises(ValueError):
            S.usd_to_sat(100, 0)

    # ── happy path ─────────────────────────────────────────────────────────
    def test_exact_payment_settles_once(self):
        inv = self._invoice(ref="T-1", res=12)
        self.chain.pay(TREASURY, inv["amount_sat"], "tx_exact")
        out = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out["settled"]), 1)
        self.assertEqual(len(self.effects), 1)
        row = self.conn.execute("SELECT status FROM invoices WHERE id=?", (inv["id"],)).fetchone()
        self.assertEqual(row["status"], "paid")

    def test_same_output_never_credited_twice(self):
        """Replay guard — the core S7 fix. Running the watcher again must not re-credit."""
        inv = self._invoice(ref="T-1", res=12)
        self.chain.pay(TREASURY, inv["amount_sat"], "tx_replay")
        S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        # run again — the payment is still on-chain, watcher re-sees it
        out2 = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out2["settled"]), 0, "must not settle the same output twice")
        self.assertEqual(len(self.effects), 1, "effect must be applied exactly once")

    def test_one_payment_cannot_satisfy_two_invoices(self):
        """The classic S7 scenario: two identical-USD debts, one payment."""
        i1 = self._invoice(ref="T-1", res=12, usd=100, rate=500)
        i2 = self._invoice(ref="T-2", res=30, usd=100, rate=500)
        # Pay i1's exact unique amount. The invariant that matters: exactly ONE
        # invoice settles (the one whose unique amount was actually received),
        # and the other identical-USD invoice stays pending. Two same-priced
        # debts are still distinguishable because their tagged amounts differ.
        self.assertNotEqual(i1["amount_sat"], i2["amount_sat"])
        self.chain.pay(TREASURY, i1["amount_sat"], "tx_one")
        out = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out["settled"]), 1, "exactly one invoice settles")
        self.assertEqual(out["settled"][0]["ref_id"], "T-1", "the invoice whose amount was paid")
        statuses = {r["ref_id"]: r["status"] for r in
                    [dict(x) for x in self.conn.execute("SELECT ref_id,status FROM invoices")]}
        self.assertEqual(statuses["T-1"], "paid")
        self.assertEqual(statuses["T-2"], "pending", "the other identical-USD invoice must NOT be credited")

    def test_expensive_payment_not_matched_to_cheaper_invoice(self):
        """A correct payment for an expensive invoice must not be mis-read as an
        overpayment of a cheaper one that happens to be open."""
        cheap = self._invoice(ref="T-cheap", res=12, usd=20, rate=500)    # ~4,000,000 sat
        pricey = self._invoice(ref="T-pricey", res=30, usd=100, rate=500) # ~20,000,000 sat
        self.chain.pay(TREASURY, pricey["amount_sat"], "tx_pricey")
        out = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out["settled"]), 1)
        self.assertEqual(out["settled"][0]["ref_id"], "T-pricey",
                         "payment must settle the matching expensive invoice, not the cheaper one")
        self.assertEqual(self.conn.execute("SELECT status FROM invoices WHERE id=?", (cheap["id"],)).fetchone()["status"],
                         "pending")

    def test_exact_match_wins_over_dust_neighbor(self):
        """Two invoices whose amounts differ by less than the dust tolerance.
        Paying one EXACTLY must settle that one, never the neighbor."""
        # Force amounts 1 sat apart by inserting directly (bypass random tag).
        now = int(time.time())
        self.conn.execute("""INSERT INTO invoices(kind,ref_id,resident_id,amount_sat,base_sat,
                             amount_usd,bch_rate,address,status,created_at,expires_at)
                             VALUES ('tax','A',1,20000100,20000000,100,500,?, 'pending',?,?)""",
                          (TREASURY, now, now+9999))
        self.conn.execute("""INSERT INTO invoices(kind,ref_id,resident_id,amount_sat,base_sat,
                             amount_usd,bch_rate,address,status,created_at,expires_at)
                             VALUES ('tax','B',2,20000300,20000000,100,500,?, 'pending',?,?)""",
                          (TREASURY, now, now+9999))
        self.conn.commit()
        # Pay B's exact amount (within 200 sat of A -> inside dust window).
        self.chain.pay(TREASURY, 20000300, "tx_exactB")
        out = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out["settled"]), 1)
        self.assertEqual(out["settled"][0]["ref_id"], "B", "exact match must win over dust neighbor")
        self.assertEqual(self.conn.execute("SELECT status FROM invoices WHERE ref_id='A'").fetchone()["status"],
                         "pending")

    def test_ambiguous_dust_shortfall_is_queued_not_guessed(self):
        """A shortfall payment that could fit two invoices within dust must NOT
        be guessed — it goes to the unmatched queue."""
        now = int(time.time())
        # Two invoices ABOVE the payment, both within dust tolerance -> a
        # shortfall payment can't tell them apart, so it must be queued.
        for ref, amt in (("A", 20000300), ("B", 20000400)):
            self.conn.execute("""INSERT INTO invoices(kind,ref_id,resident_id,amount_sat,base_sat,
                                 amount_usd,bch_rate,address,status,created_at,expires_at)
                                 VALUES ('tax',?,?,?,20000000,100,500,?, 'pending',?,?)""",
                              (ref, 1, amt, TREASURY, now, now+9999))
        self.conn.commit()
        # Pay 20000100: below both; A is 200 above, B is 300 above (both within
        # 500 dust) -> ambiguous shortfall, must not guess.
        self.chain.pay(TREASURY, 20000100, "tx_ambig")
        out = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out["settled"]), 0, "ambiguous match must not settle")
        self.assertEqual(len(out["unmatched"]), 1)

    # ── confirmations ──────────────────────────────────────────────────────
    def test_below_confirmations_waits(self):
        inv = self._invoice(ref="T-1", res=12)
        self.chain.pay(TREASURY, inv["amount_sat"], "tx_unconf", confirmations=1)  # < default 2
        out = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out["settled"]), 0)
        self.assertEqual(self.conn.execute("SELECT status FROM invoices WHERE id=?", (inv["id"],)).fetchone()["status"],
                         "pending")
        # once it confirms, it settles
        self.chain._by_addr[TREASURY][0]["confirmations"] = 2
        out2 = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out2["settled"]), 1)

    # ── underpayment / overpayment / dust ──────────────────────────────────
    def test_dust_shortfall_forgiven(self):
        inv = self._invoice(ref="T-1", res=12)
        self.chain.pay(TREASURY, inv["amount_sat"] - 300, "tx_dust")   # 300 sat short (< 500)
        out = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out["settled"]), 1, "dust shortfall should still settle")

    def test_real_shortfall_goes_to_unmatched(self):
        inv = self._invoice(ref="T-1", res=12)
        self.chain.pay(TREASURY, inv["amount_sat"] - 50_000, "tx_short")  # meaningfully short
        out = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out["settled"]), 0)
        self.assertEqual(len(out["unmatched"]), 1)
        self.assertEqual(self.conn.execute("SELECT status FROM invoices WHERE id=?", (inv["id"],)).fetchone()["status"],
                         "pending", "invoice stays pending on a real shortfall")
        self.assertEqual(len(S.list_unmatched(self.conn)), 1)

    def test_overpayment_settles_and_keeps_surplus(self):
        inv = self._invoice(ref="T-1", res=12)
        self.chain.pay(TREASURY, inv["amount_sat"] + 1_000_000, "tx_over")  # overpaid
        out = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out["settled"]), 1)
        self.assertEqual(self.effects[0][4], 1_000_000, "overpayment surplus recorded")
        audit = self.conn.execute("SELECT 1 FROM settlement_audit WHERE event='overpay_donation'").fetchone()
        self.assertIsNotNone(audit)

    def test_random_amount_no_invoice_goes_unmatched(self):
        # A payment matching nothing at all.
        self.chain.pay(TREASURY, 777_777, "tx_random")
        out = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out["unmatched"]), 1)
        self.assertEqual(len(out["settled"]), 0)

    # ── expiry ─────────────────────────────────────────────────────────────
    def test_expired_invoice_not_settled(self):
        inv = S.create_invoice(self.conn, "tax", "T-1", 12, 100, 500, TREASURY, expiry_min=0)
        time.sleep(1)
        S.expire_stale(self.conn)
        self.assertEqual(self.conn.execute("SELECT status FROM invoices WHERE id=?", (inv["id"],)).fetchone()["status"],
                         "expired")
        # A late payment to an expired invoice's amount -> unmatched, not settled.
        self.chain.pay(TREASURY, inv["amount_sat"], "tx_late")
        out = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out["settled"]), 0)
        self.assertEqual(len(out["unmatched"]), 1)

    # ── atomicity ──────────────────────────────────────────────────────────
    def test_effect_failure_rolls_back_settlement(self):
        inv = self._invoice(ref="T-1", res=12)
        self.chain.pay(TREASURY, inv["amount_sat"], "tx_fail")
        def boom(conn, invoice):
            raise RuntimeError("obligation effect failed")
        out = S.settle_confirmed_payments(self.conn, self.chain, boom, treasury_address=TREASURY)
        self.assertEqual(len(out["settled"]), 0)
        # invoice must still be pending, and the output must NOT be consumed,
        # so a later successful pass can settle it.
        self.assertEqual(self.conn.execute("SELECT status FROM invoices WHERE id=?", (inv["id"],)).fetchone()["status"],
                         "pending")
        spent = self.conn.execute("SELECT 1 FROM spent_outputs WHERE txid='tx_fail'").fetchone()
        self.assertIsNone(spent, "failed settlement must not leave the output marked consumed")
        # retry with a working effect settles cleanly
        out2 = S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        self.assertEqual(len(out2["settled"]), 1)

    # ── admin controls ─────────────────────────────────────────────────────
    def test_cannot_cancel_paid_invoice(self):
        inv = self._invoice(ref="T-1", res=12)
        self.chain.pay(TREASURY, inv["amount_sat"], "tx_c")
        S.settle_confirmed_payments(self.conn, self.chain, self.effect, treasury_address=TREASURY)
        with self.assertRaises(ValueError):
            S.cancel_invoice(self.conn, inv["id"])

    def test_can_cancel_pending_invoice(self):
        inv = self._invoice(ref="T-1", res=12)
        S.cancel_invoice(self.conn, inv["id"], "stuck")
        self.assertEqual(self.conn.execute("SELECT status FROM invoices WHERE id=?", (inv["id"],)).fetchone()["status"],
                         "cancelled")


if __name__ == "__main__":
    unittest.main(verbosity=2)
