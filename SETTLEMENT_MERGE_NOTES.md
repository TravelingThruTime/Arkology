# Settlement + BCH-uniqueness merged into Astra's source

Merged into the full source you provided. Nothing of Astra's was removed; these
are additive. Full test suite: 81 tests, all passing (56 existing + 25 added).

## Files added
- ark_settlement.py                  — shared settlement engine (unique-amount matching)
- tests/test_settlement.py           — 18 tests (mock chain)
- tests/test_bch_uniqueness.py       — 7 tests (address uniqueness)
- SETTLEMENT_DESIGN.md, SETTLEMENT_STATUS.md — design + honest status

## Files changed
- server.py:
  * added _norm_bch() and _bch_address_owner() helpers (near _res_db).
  * register() (New Resident): rejects a duplicate BCH address (HTTP 409).
  * update_field() (Personal Info, /update): rejects assigning an address
    another resident already uses (409); re-saving your own is fine;
    prefix/case-insensitive.

## Status unchanged from before (read SETTLEMENT_STATUS.md)
- ark_settlement.py is the CORE only. It is NOT wired to any real obligation
  yet, has NO real chain reader (tests use a mock), NO background watcher, and
  NO admin UI. Payments remain paused. It must get a testnet run and an
  independent review before touching real BCH.
- Address-uniqueness protects OUTBOUND benefits (each resident their own payout
  wallet). It does NOT identify who SENT an inbound payment — inbound matching
  is by unique invoice amount, not sender address.
- The pre-existing #10/#17 shared-address clash in live data is not auto-fixed;
  this only blocks NEW duplicates.
