# Arena update — this batch (items 1–5 + BCH dedup)

Purchase/checkout flow (clickable cards → USD/BTC/BCH picker + URIs) is the NEXT
turn, per plan. Everything below is done and tested (full suite: 81 tests green).

## 1. Shorthand amounts (1M, 500K, 2.5B) — the zero-out bug is fixed
`_arena_parse_amount()` parses K/M/B/T, commas, $ and spaces. Used in company
submit AND edit. A BAD amount now returns a clear error instead of silently
becoming 0 (that was the old bug: float("1M") threw → caught → 0).
Capital/Revenue/Profit inputs changed from type=number to type=text so shorthand
can be typed; a hint line explains the shorthand.

## 2. Payment details are now PER-CORPORATION (not per-event)
Each company has btc_address, bch_address, and paypal_handle (all optional).
Added to the submit form and stored on arena_companies (auto-migrated columns).
Cash App / Venmo / Zelle were intentionally NOT added — only PayPal can actually
verify a USD payment; the others have no API for individuals. USD = PayPal only.

## 3. Edit-your-corporation (Manage tab)
The creator can edit company details (name, description, capital, revenue,
profit, employees, address) and all payment fields from Manage.

## 4. Edit lock
Editing is closed: (a) once any of the company's auctions goes live/paused/ended,
(b) within 24h of a parseable event start, or (c) during/after the event. The
event admin is exempt (they may still fix things). Enforced on BOTH the API
(403) and the UI (fields disabled + reason shown).

## 5. Missing-payment warning
Manage shows a red warning on any of your companies that has no BTC, BCH, or
PayPal set, so buyers won't hit a dead end.

## BCH address dedup (ark.bat)
NOTE: option 18 is "Import Databases" (unchanged). BCH dedup was added as a NEW
menu option **20** ("Deduplicate BCH Addresses") so it never runs silently during
an import. It keeps the address on the LOWEST res# and clears it from higher
duplicates, backs up residents.db first, and shows a dry-run preview before
writing. Script: dedup_bch.py (supports --dry-run and --yes).
If you specifically wanted this folded INTO option 18 instead, say so and I'll move it.

## Still pending (next turn)
Clickable auction cards → choose USD/BTC/BCH → BTC/BCH build a copy-paste URI,
USD opens a PayPal.me link. Actual payment VERIFICATION remains a separate pass
(same as BTC settlement) — URIs/links only, next turn.
