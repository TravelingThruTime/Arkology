# Arena update — reset, portfolio persistence, investors, $360 min

Full suite: 91 tests, all passing.

## Reset Auctions (next to Delete Event, admin only)
- Delete Event now requires typing "delete"; Reset Auctions requires typing
  "reset". Both are enforced on the SERVER too, not just the UI.
- Reset rewinds every auction to "ready" and clears its clock, so the lineup can
  run again. It KEEPS auction config and ALL purchases — investors did invest,
  so the portfolio is untouched.

## Portfolio persistence — your question answered
Recommendation implemented: a durable, append-only investment LEDGER
(arena_ledger) separate from the live event tables. When a purchase is CONFIRMED
(BTC/BCH on-chain, or USD admin-confirmed) a full snapshot is copied in —
investor name + payout addresses, company + event name/date, terms, amount,
txid. This table is NEVER touched by Reset or by deleting an event.
- Surfaced as a "My Investments" card on the arena HOME screen (outside any
  event tab), showing each confirmed investment and a running total.
- Verified: an investment survives Reset AND full event deletion, with the
  company name preserved from the snapshot.

## Investors button (Manage tab, company owner only)
- Lists each investor: name, amount, terms (bond rate or RBF revenue-%),
  estimated QUARTERLY payment, and a "Pay BTC"/"Pay BCH" button that builds a
  payout URI to the investor's on-file address (copied to clipboard; the owner
  pays from their own wallet — no settlement here).
- Quarterly is quarterly (not monthly) by design, to stay manageable with many
  investors. Bond: amount × rate ÷ 4. RBF: current revenue × investor's % ÷ 4.
- CURRENT REVENUE field: RBF payouts depend on real revenue, which drifts from
  the signup figure. The sheet has a "Current annual revenue" input (accepts 1M,
  250K shorthand) with a Recalc button; every RBF investor's quarterly updates
  from it. Defaults to the company's stated revenue.
- Reads the durable ledger, so it works during and after the event.

## $360 minimum investment (per user per company/auction)
Enforced server-side: a buyer's total non-void investment in a company must
reach $360. Under that is rejected with a clear message (and tells them how much
more to add if they've already put some in). Keeps payout lists manageable.

## Migration note (for review)
New table arena_ledger; arena_purchases already had confirmed_by columns.
Back up arena.db before deploying, as with any schema change.
