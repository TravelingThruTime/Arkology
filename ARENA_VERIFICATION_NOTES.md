# Arena update — BCH auto-verification + PayPal manual confirm

Full suite: 87 tests, all passing.

## BCH — real on-chain auto-verification (like BTC)
BCH now verifies exactly the way BTC does: each purchase gets a unique exact
satoshi amount; a background watcher polls BCH explorers for that address and
confirms the purchase when the exact amount appears on-chain. No human needed.
- New _arena_fetch_outputs_bch(): tries Blockchair, falls back to Haskoin,
  returns {sats: txid}. If EVERY explorer is unreachable it returns None (not an
  empty result) so a transient outage can never be mistaken for "no payment".
- The verifier loop now processes method='bch' purchases alongside 'btc', and on
  a confirmed match sets status='confirmed' and clears the 'unverified' flag.
- BCH purchases are no longer pre-flagged 'unverified' — they auto-verify.
- The buy sheet now tells buyers BCH confirms automatically, same as Bitcoin,
  and shows the live "watching the blockchain" indicator for BCH too.

## USD / PayPal — honest manual confirmation with an audit trail
Automatic PayPal verification is NOT possible in this deployment (it needs a
PayPal business account, API credentials, and a public HTTPS webhook endpoint
PayPal can reach — a self-hosted/LAN box can't receive those callbacks, and
PayPal.me links carry no verifiable per-order reference). So instead of faking
it, USD is confirmed by a human, on the record:
- New endpoint POST /arena/api/purchases/<id>/confirm-usd
  * Only the COMPANY OWNER or the EVENT ADMIN may confirm (403 otherwise).
  * Only works on method='usd'. It refuses on BTC/BCH, so it can never be used
    to fake a crypto payment (those must verify on-chain).
  * Records WHO confirmed (name + user id) and WHEN — an audit trail.
- Manage tab: each pending USD purchase shows a "Mark received" button (owner/
  admin only) with a confirmation prompt reminding them to check PayPal first.
  Once confirmed it shows "USD ✓ confirmed by <name>".

## Why this split is the right call
BTC and BCH are trustlessly verifiable, so they're automatic. USD via PayPal is
not machine-verifiable here, so it is explicitly a human attestation with
accountability — not a silent "trust the buyer's click", which was the class of
bug (S3/S5) the security review found. Nothing here credits a position without
either an on-chain match (crypto) or a named human confirmation (USD).

## Migration note (for review)
arena_purchases gained confirmed_by / confirmed_by_name. The method-CHECK
rebuild (to allow 'bch') now runs BEFORE the audit-column add and copies columns
by explicit name (not SELECT *), so column counts can't drift. Back up arena.db
before deploying, as with any schema change.
