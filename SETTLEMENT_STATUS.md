# Settlement core — status

## What exists now
- `ark_settlement.py` — the shared settlement engine (Option B, unique-amount matching).
- `tests/test_settlement.py` — 18 tests against a mock chain, all passing.
- `SETTLEMENT_DESIGN.md` — the reviewed design.

## What it does (verified by tests)
- Issues invoices with a server-computed, **unique, locked** satoshi amount.
- Matches an incoming payment to at most one invoice: **exact** first, then
  **overpayment** (surplus → treasury donation), then an **unambiguous dust
  shortfall** (fee-rounding forgiveness). Ambiguous cases are never guessed.
- Credits an obligation **once**, in a single atomic transaction, only after the
  required confirmations.
- Records every consumed (txid, vout) so **no payment is ever counted twice**.
- Sends anything it can't attribute to an **unmatched-payments queue** (funds
  held, admin decides). Nothing auto-credits from the browser.
- Expires stale invoices; frees their amounts for reuse.

Bugs the test harness caught and fixed during development: a dust-window
collision (two near-amounts capturing each other) and an overpayment matching
direction error. Both are covered by regression tests now.

## What is deliberately NOT done yet — do not skip these
1. **Not wired to any real obligation.** `settle_confirmed_payments()` takes an
   `apply_effect(conn, invoice)` callback. Nothing calls it in `server.py` yet,
   and the payment routes are still paused. Wiring the first flow (tax) is the
   next step.
2. **No real chain reader.** Tests use a mock. A production `chain` object that
   reads ≥2 explorers and agrees before reporting confirmations must be written
   and tested separately. It must NOT build URLs from client-controlled Host
   headers.
3. **No background watcher loop yet.** Something must call
   `settle_confirmed_payments()` on a timer (a thread or scheduled task).
4. **No admin UI yet.** The read-only dashboard / unmatched queue views.
5. **Reconciliation of existing records** (SETTLEMENT_DESIGN §8) not done.
6. **Independent review + testnet run required before mainnet.** This code has
   NOT been reviewed by a second party and has NEVER touched real or test BCH.

## Integration sketch (for the tax flow, when ready)
```python
import ark_settlement as S
SETTLE_DB = os.path.join(BASE_DIR, "settlement.db")

def _apply_tax_effect(conn, invoice):
    # Runs INSIDE the settlement transaction. Must raise on any failure.
    res_id = invoice["resident_id"]
    # ... clear taxes_owed for res_id in residents.db via this same conn or a
    #     carefully-ordered write; recompute server-side, never trust the client.

# invoice creation (replaces the paused /confirm-payment path):
#   amount_usd computed by the SERVER from the tax formula
#   rate from _get_bch_rate()
#   S.create_invoice(conn, "tax", f"tax:{res_id}:{period}", res_id, amount_usd, rate, BCH_SYSTEM_ADDRESS)

# watcher (background thread), every ~60s:
#   S.settle_confirmed_payments(conn, real_chain, _apply_tax_effect,
#                               min_conf=2, treasury_address=BCH_SYSTEM_ADDRESS)
```

Note: `residents.db` and `settlement.db` are separate SQLite files, so the
"single atomic transaction" guarantee only covers the settlement DB. When wiring
a real obligation whose ledger is in another DB, we must either (a) put the
settlement tables in the same DB as the obligation, or (b) use a
mark-then-apply pattern with idempotent replay so a crash between the two writes
can't double-credit or lose a credit. This is a real design point to resolve per
obligation type before go-live — flagged here so it isn't missed.
