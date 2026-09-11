# Arena update — RBF priced per 1% revenue; invest in dollars

Full suite: 91 tests, all passing.

## What changed
The RBF auction is now priced as "$ per 1% of revenue" that falls on the clock
(this was already the interval unit; the buy side now matches it). Investors
enter DOLLARS on the Invest page and the app/server handle the rest.

### Investor experience (RBF)
- Enter an amount in USD (bond is unchanged — it was already dollars).
- The Invest panel shows, live:
    * the % of revenue that amount buys (at the current $/1% price)
    * estimated QUARTERLY payout at CURRENT revenue
    * annualized payout (no revenue growth assumed — stated plainly)
    * estimated annual ROI %
    * the cap (e.g. 3×) and the total-back figure, after which it ends
- Warnings if the amount exceeds the remaining % (shows the remaining % AND the
  dollar cap) or is below the $360 minimum.

### Server (authoritative)
- The RBF purchase now takes USD and the SERVER computes % = usd ÷ (frozen
  price per 1%). The client never sends the %, so a stale/edited % can't be
  used. Validates remaining % and the $360 per-user-per-company minimum.
- Serializer exposes auction.price_per_pct and auction.remaining_pct so the
  Invest page can convert and warn without re-deriving the clock.

### Removed
- The old "lots" buy model and the "Lot size %" setup field are gone. (The
  lot_pct DB column remains with its default; harmless and unused for buying.)

## Notes / rounding
Because % is derived from dollars ÷ price, the % can be a non-round number
(e.g. $1,000 at $1,700/1% = 0.5882%). Both figures are always shown, so there's
no ambiguity about what was bought. ROI is deliberately framed as return at
today's revenue, annualized with no growth assumed — honest, not optimistic.

No schema migration needed beyond columns already added in prior updates.
