# This round — four items

1. LARGE PUBLIC PROJECTS TAX removed from the citizen tax calculation (now
   funded via the Large Public Projects button). No longer charged in calc_net;
   the "Public Projects Tax" line was removed from the tax displays. A holder who
   would have paid it now pays $0.

2. COIN OFFERINGS use the arena yield calculation. The CEO enters a YIELD % when
   issuing a series; price per aurum is derived as 100000 / yield (identical to
   arena). The issue form shows the derived price live.

3. WEALTH TAX ESTIMATES — new Administration-panel button (Auditor/Hexarchy
   ONLY). Enter a res# and it sums:
     - property values from the transaction ledger (latest owner per lot),
     - Ark construction bonds held,
     - coin aurum invested (syndication),
     - arena auction investments (see #4),
   with a per-item breakdown and grand total. New page /wealth-tax-estimates.

4. ARENA <-> RES# LINK + EDIT PROFILE. Arena accounts (separate login) can now
   store an optional Arkology res#:
     - res# field on the arena register form, auto-filled if you're signed into
       the main site,
     - an "Edit Profile" button on the arena home (name, city, expected invest,
       BTC/BCH, res#),
     - the Wealth Tax Estimate sums a resident's CONFIRMED arena investments
       (from the durable ledger) via the linked res#. Unlink the res# and those
       investments stop counting.

Tests: 102 pass (5 new: wealth estimate authz/sums + arena profile).

NOTE: schema additions this round (arena_users.res_num) auto-migrate on startup.
Back up databases before deploying, as always.
