# Arena update — rate freeze, investors survive delete, edit event, panel cleanup

Full suite: 91 tests, all passing.

## Frozen BTC/BCH rates per auction (correctness fix)
Rates are now CAPTURED when an auction starts and held for its life. A moving
rate would change the quoted amount between invoice and payment and break the
unique-sats fingerprint match. Details:
- arena_auctions gained btc_rate, bch_rate, rate_ts (auto-migrated).
- On start: BTC rate is taken from the event's btc_rate, BCH from the live feed,
  both frozen with a timestamp. Re-frozen only if missing or older than 72h
  (e.g. a re-run long after a reset) — so within any 72h run the rate never
  moves.
- Purchases use the auction's frozen rate, not a live one.
- Verified: changing the event rate AFTER start does NOT change purchase pricing.

## Investors survive event deletion (ledger-backed)
- The durable ledger now also snapshots company_owner_id, so a company owner can
  see their investor rolls even after the event (and company rows) are deleted.
- New home endpoint /arena/api/my-company-investors groups every investor across
  all companies you've owned, from the ledger.
- New "My Companies · Investors" card on the arena HOME (outside events) with a
  per-company "view" that lists investors, terms, quarterly, and Pay BTC/BCH
  payout buttons — all working post-deletion.
- investor-uri now authorizes via the ledger's owner snapshot when the live
  company is gone, so payouts still work after deletion.
- The in-event Investors button (Manage tab) remains for live events.

## Edit Event button
Added to the event card (admin only): edit city / venue / date / time and the
BTC/USD rate (the rate is only a default — each auction locks its own at start).

## Manage panel cleanup
Removed the Cash App / Venmo / Zelle handle and the details/rate fields from the
top of Manage. Event details are edited via the Edit Event button; rates lock
automatically at auction start.

## Test-harness note
tests/test_arena.py builds an isolated arena namespace by AST-extraction; it now
provides a _get_bch_rate stub since auction-start references it. (This is why the
suite caught the new dependency — the freeze path is genuinely exercised.)
