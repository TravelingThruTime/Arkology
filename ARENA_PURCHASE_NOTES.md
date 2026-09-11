# Arena update — purchase flow + 7-day lock

Full suite: 82 tests, all passing.

## Edit lock: now 7 days (was 24h)
Company editing closes within 7 days of the event (and once the auction starts,
and during/after). Message and UI note updated to match.

## Clickable auction cards + payment picker
Live auction cards (with room left) are now fully clickable and open the buy
sheet. The company name still opens the detail view (click is isolated).

The buy sheet's "Pay with" now offers THREE channels, each enabled only if the
company configured it:
  * Bitcoin  — unique exact amount + address + a `bitcoin:` wallet URI to copy.
               Auto-verified by the existing on-chain watcher.
  * Bitcoin Cash — unique exact amount + address + a `bitcoincash:` URI to copy.
               Records as UNVERIFIED for now (BCH auto-verify is a later pass).
  * USD · PayPal — opens a PayPal.me link for the exact amount
               (https://www.paypal.com/paypalme/<handle>/<amount>). If the
               company gave a PayPal *email* instead of a username, we can't build
               an amount link, so the sheet shows the amount + email to send
               manually. Records as UNVERIFIED.

Every result gives copy buttons (amount / address / wallet link) and drops the
position into Portfolio.

## What is intentionally NOT done (verification is a separate pass)
- BTC confirms automatically (that watcher already existed).
- BCH and USD are recorded as UNVERIFIED. There is NO automatic verification for
  them yet — a company/admin confirms manually. Building real BCH on-chain
  verification and PayPal API verification are each their own future step, for
  the same reasons documented in SETTLEMENT_STATUS.md. Nothing here credits a
  confirmed position without payment: BTC needs the on-chain match; BCH/USD stay
  'unverified' until a human confirms.

## Server changes
- arena_purchases.method now allows 'bch' (table migrated in place, idempotent).
- New purchase-intent endpoint computes the USD amount server-side from the live
  auction (never trusts the client for price/rate), assigns a unique amount for
  crypto, and returns URIs / PayPal link.
- Company serializer exposes a `pay` object {btc,bch,paypal} so the UI only
  offers channels the company actually set up.
