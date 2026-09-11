# Arena update — "About Arena Auctions" page

Full suite: 91 tests, all passing. Frontend-only change (templates/arena.html).

## What was added
- An "About Arena Auctions" button at the TOP of the arena home screen, before
  the events list (and before the sign-in panel).
- A dedicated About page (~1,000 words) explaining how the whole thing works,
  written from the app's ACTUAL mechanics, not filler:
  * what an Arena event is and the farmers-market analogy
  * the submission + approval + running-order flow
  * Bond auctions (rate climbs) vs RBF auctions (price falls), explained plainly
  * how you invest (pick BTC / BCH / USD; bond amount vs RBF lots)
  * honest verification: BTC/BCH auto-verify on-chain via exact unique amounts;
    the rate is frozen at auction start to keep those amounts valid; USD/PayPal
    is a named human confirmation with an audit trail (and why it can't be
    automatic)
  * the permanent portfolio + investor records that survive reset/deletion
  * quarterly payouts, the $360 minimum, and why both exist
  * the "spirit of it" close on community-funded enterprise
- A "Back to events" button returns to the home screen.

No server, schema, or API changes. Nothing else touched.
