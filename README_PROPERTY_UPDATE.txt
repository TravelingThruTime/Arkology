ARKOLOGY — PROPERTY + TREASURY + CASE LAW UPDATE
================================================
Extract this over your project folder and restart. Your existing databases are
untouched. This bundle already includes the earlier crash-fixes bundle, so it is
a complete, consistent state.

=====================================================================
LATEST FIXES (this build)
=====================================================================

1. PAGE-BREAKING BUG (affected any page whose JavaScript contained the
   text "</body>") — FIXED.
   The little performance-timer footer ("server Xms / network Yms") is
   injected into every HTML page before </body>. It was inserting at the
   FIRST </body> it found — but on the Large Public Projects detail page,
   the receipt/print code contains a "</body>" inside a JavaScript string.
   The timer's <script> got injected into the middle of that string, which
   broke parsing and dumped raw JavaScript onto the page (the "wall of code"
   you saw). It now injects before the LAST </body>, so it can't land inside
   page code. This was a global fix, not just for that one page.

2. Two templates had a malformed <script src="qrcode.min.js"> tag with code
   wrongly placed inside it (large_project_detail.html and
   syndication_corp.html). Corrected so the external script is self-closed
   and the inline helper lives in its own block.

3. TREASURY — the three funds are now wired up:
     * Monthly Benefits      — existing wallet (unchanged)
     * Construction Bonds    — bitcoincash:qqd0ywgg5s94lxmxjad7hju3adqy6356nvy6szarp6
     * Large Public Projects — has no single wallet, so this card now SUMS the
                               balances of every individual project's own BCH
                               wallet, and shows how many wallets were summed.
   (Placeholder/unset project addresses are ignored in the sum.)


=====================================================================
!!! READ FIRST — SECURITY: ADMIN PASSWORD WAS LEAKED !!!
=====================================================================

The /admin password was previously hardcoded in server.py as plain text
(ADMIN_PASSWORD = "arkology2026"). Because the project is open-sourced on
GitHub, that password is public — and it remains in your git history even
now. Treat it as permanently compromised.

WHAT THIS UPDATE CHANGES:
  * The password is no longer in the code. It is now read from an environment
    variable, ARK_ADMIN_PASSWORD.
  * If that variable is not set, admin access FAILS CLOSED (all admin actions
    are denied) instead of falling back to a default. So you MUST set it.

WHAT YOU MUST DO WHEN YOU DEPLOY:
  1. Choose a NEW strong password (do not reuse "arkology2026").
  2. Set it in the environment before starting the server, e.g. on Linux/mac:
        export ARK_ADMIN_PASSWORD='your-new-strong-password'
     then start the server in that same shell. (For a systemd service, put it
     in the unit's Environment= or an EnvironmentFile.)
  3. Because someone already got in with the old password, review recent
     changes for anything they may have altered — the "Database Changes"
     / audit log page is the place to look.

OPTIONAL BUT RECOMMENDED: the old password is still in your public git
history. Rotating it (above) locks attackers out, which is the important part.
If you also want it scrubbed from history, that's a separate git operation
(e.g. git filter-repo) — ask and I can walk you through it.

NOTE: the scan found NO other hardcoded secrets. SMTP credentials already read
from environment variables, and the BCH addresses are public receive addresses
(safe to publish — only a private key would be sensitive, and none are in the
code).


=====================================================================
TREASURY — THREE SEPARATE FUNDS
=====================================================================

The Treasury page now shows three Bitcoin Cash funds instead of one:
  * "Monthly Benefits"      — the existing community wallet (unchanged address)
  * "Construction Bonds"    — NEW, needs its wallet address
  * "Large Public Projects" — NEW, needs its wallet address
plus a "Total Reserves" card summing whatever is configured.

SET THE TWO NEW ADDRESSES. Until you do, those funds display "Not yet
configured" (rather than a wrong balance). Two ways to set them:
  * Env vars (recommended, no code edit):
        export ARK_BCH_CONSTRUCTION_BONDS='bitcoincash:q...'
        export ARK_BCH_PUBLIC_PROJECTS='bitcoincash:q...'
  * Or edit the TREASURY_FUNDS list near the top of the treasury section in
    server.py and paste the addresses into the marked spots.
"Monthly Benefits" keeps the original address automatically; you can override
it with ARK_BCH_MONTHLY_BENEFITS if you ever move that wallet.


=====================================================================
ARENA AUCTIONS — FORM-RESET FIX (round 2)
=====================================================================

The earlier fix stopped the 8-second refresh from wiping the SIGN-IN form, but
the same refresh was still wiping other forms once you were logged in (e.g. the
"Create event" fields). This is now fixed generally: the background refresh will
not rebuild the page while you are actively editing ANY field, so nothing you
type gets cleared out from under you.


Files changed: server.py, templates/property_database.html,
               templates/citizen_portal.html, templates/jury_duty.html,
               templates/arena.html, templates/treasury.html
New files created automatically on first launch: properties.db, case_law.db


=====================================================================
PART 5 — ARENA AUCTIONS: SIGN-IN / REGISTER FORM FIX
=====================================================================

BUG: On the Arena Auctions page, opening "create an account" (or sign in) and
starting to type would see the form reset and the panel collapse after a few
seconds, making it impossible to register or even test logging in.

CAUSE: The page refreshes its data on an 8-second timer, and each refresh
rebuilt the whole view from scratch — wiping anything typed into the sign-in /
register form (and collapsing the expanded "register" fields back to login).
Because the timing depended on when you started typing relative to the poll, it
looked like the menu "closed after about 5 seconds."

FIX (frontend only — the server login/registration was already correct):
  * The background poll now refreshes data silently and does NOT rebuild the
    form while you are filling it in (a field is focused or has text).
  * The register/login layout is now preserved across any redraw, so the extra
    registration fields no longer collapse on their own.
  * Error messages (e.g. "Wrong username or password") now stay on screen
    instead of being wiped by the next refresh.

Verified end-to-end: register a new account, the form survives past the refresh
interval, sign-in and sign-out work, and a wrong password shows a clear error.


=====================================================================
PART 4 — PROPERTY OWNERSHIP, THE 2-PROPERTY LIMIT & TAX SLOTS
=====================================================================

WHICH TAB IS MASTER: THE TRANSACTIONS TAB.
A transaction is an event ("on this date, this lot changed hands") — a fact that
doesn't change. The Properties tab's "current owner" is a derived snapshot of
those events (latest transaction wins). A summary can't overrule the facts it's
computed from, so the ledger is authoritative. To make this concrete and stop
the two tabs from ever disagreeing, the "Current Owner" field on the Properties
tab is now READ-ONLY — ownership is changed only by recording a transaction.

SELLER FIELD.
The Add/Edit Transaction form now has a "Seller Res#" field alongside "Buyer
Res#". Leave Seller blank for new construction (no prior owner). Both fields show
the resident's name as you type, to catch wrong numbers.

THE 2-PROPERTY LIMIT & TAX SLOTS (sqft1 / sqft2 on residents.db).
Each resident has two property slots that feed their property-tax calculation.
The rules now enforced automatically on every transaction:
  * A filled slot = an owned property; the maximum is two.
  * BUYER side: the property's square footage goes into the buyer's first blank
    slot. If both slots are already full, the transaction is REJECTED with
    "Resident already owns 2 properties" and nothing is saved.
  * SELLER side: the slot whose value equals the property's square footage is
    cleared (set blank), freeing that resident to buy again.
  * EDITS are handled correctly: editing a transaction reverses its previous
    effect before applying the new one, so fixing a typo never double-counts or
    drifts the slots.

ONE-TIME RECONCILE ON INSTALL.
On first launch, every resident's sqft1/sqft2 is rebuilt from the transaction
ledger so the slots agree with who actually owns what (latest transaction wins).
This runs once, guarded by a marker file (.slots_reconciled) so it never
clobbers later hand edits on subsequent restarts. If a resident is found holding
more than two properties in the existing ledger, the two largest are kept in the
tax slots and a warning is printed to the console naming that resident, so you
can review it. (In the current data, Res#5 holds three — worth a look.)


=====================================================================
PART 3 — CASE LAW  (new tab inside the Jury Duty page)
=====================================================================

A fifth button, "Case Law", was added to the Jury Duty page alongside
New Case / Criminal / Civil / Military. It lists all case-law entries on file,
newest first, each showing the case number, case name, crime, author, date, and
full text.

Adding case law is restricted to JUDGES. This is deliberately stricter than the
"create a jury case" permission: creating a case is open to Judges and Hexarchy,
but only an active Judge can add case law. A Hexarchy member who is not also a
Judge can read case law but will not see the "Add Case Law" button, and the
server rejects the attempt regardless (HTTP 403) — the rule is enforced on both
sides, not just hidden in the UI.

The "Add Case Law" form has four fields:
  - Case #        (required)
  - Case name     (required)
  - Crime         (optional)
  - Case law text (required, up to 12,000 characters, with a live counter)

New endpoints:
  POST /api/jury/case-law/list  — list entries (any jury-database role can read)
  POST /api/jury/case-law/add   — add an entry (Judges only)

Stored in the new case_law.db (created automatically on first launch).


=====================================================================
PART 2 — TREASURY  (new "Treasury" button in the Citizen Portal)
=====================================================================

A new Treasury page (/treasury) gathers the community's money picture into one
place. A "Treasury" button was added to the Citizen Portal. The existing
"Last Month's Budget" button was kept as well, per request — Treasury is
additional, not a replacement.

The page has three parts:

  1. COMMUNITY RESERVES — the live on-chain balance of the Bitcoin Cash
     treasury wallet (the same address CHECK_BCH_BALANCE.py uses), shown in USD
     and BCH, with the live BCH/USD rate from CoinGecko and a link to view the
     wallet on a block explorer. The balance is cached ~10 minutes and the rate
     ~5 minutes so the block explorers aren't hammered. If the explorers can't
     be reached, the page says so plainly and still links to the explorer,
     rather than showing a wrong figure.

  2. MONTHLY BUDGET — LAST 24 MONTHS — a trend chart of total monthly spending
     and per-capita spending, drawn from your existing budget_history data.
     (Rendered as a plain inline SVG — no external chart library, nothing new to
     install.)

  3. LAST MONTH'S BUDGET — the same summary, breakdown, and top taxpayers /
     receivers as the existing Last Month's Budget page, inlined here for
     convenience.

New endpoints:
  GET /treasury                — the page
  GET /api/treasury/balance    — live BCH treasury balance + USD value + rate
The page also reuses the existing /api/budget-history and /api/last-month-budget.

Note: the treasury balance is fetched server-side from public block explorers
(blockchain.info, then btc.com as a fallback). Your server already makes similar
outbound calls elsewhere, so no new network permissions are needed — but if your
host firewalls outbound HTTP, the page will show the balance as "Unavailable"
and everything else still works.


=====================================================================
PART 1 — PROPERTY SYSTEM
=====================================================================


WHAT'S NEW
----------
1. A separate property registry (properties.db)
   The property database now keeps two distinct things apart:
     * TRANSACTIONS — the running ledger of sales (unchanged, still in
       residents.db). This is the "Transactions" tab.
     * PROPERTIES   — a registry of the physical lots themselves, one row per
       lot, in the new properties.db. This is the "Properties" tab.

   On first launch, properties.db seeds itself from your existing ledger: it
   builds one lot per distinct property number, using the most recent sale to
   set the current owner. Blank pre-numbered rows in the ledger (e.g. the empty
   T11-T25 placeholders) are skipped — only real lots are added.

2. Two tabs at the top: "Transactions" and "Properties".

3. "Add Property" button (Properties tab) with the fields:
     Property #, Square feet, Address, Current owner res#
   The owner field shows the resident's name as you type it. Property numbers
   are free-form and do NOT have to run in order (P10, P7b, whatever you like).
   Each lot must have a unique number; "P10", "p10" and "P-10" are treated as
   the same lot.

4. Auto-fill when adding a transaction
   Type a property number (e.g. "P10") into a new transaction and its square
   footage and address fill in automatically from the registry, along with the
   current owner. A number that isn't on the registry yet is added
   automatically when you save the transaction.

5. Transaction numbers are always sequential and assigned by the server
   The "Transaction #" field is now read-only and filled in for you. If the
   ledger still has blank pre-numbered rows (T11, T12, ...), a new transaction
   fills the next of those instead of creating a duplicate number; otherwise it
   continues from the highest number, keeping whatever prefix/padding you use.
   Property numbers remain non-sequential and are yours to choose.

   When a sale is saved, the registry's "current owner" for that lot updates
   automatically to the buyer.


NEW API ENDPOINTS (all require property-database access)
-------------------------------------------------------
  POST /api/property/properties        — list the registry
  POST /api/property/property-save     — add / edit a lot   (Hexarchy/Auditor)
  POST /api/property/property-delete   — remove a lot        (Hexarchy/Auditor)
  POST /api/property/lookup            — look up a lot by number (auto-fill)
  POST /api/property/next-transaction  — the next sequential transaction number
  GET  /api/property/resident-lookup/<res#> — resident name for the owner field

Access rules are unchanged: Hexarchy, Auditors, Deputies and Judges can view;
only Hexarchy and Auditors can edit.


ALSO FIXED
----------
* The transaction-list route (/api/property/list) could crash and silently drop
  to the slow spreadsheet fallback when a ledger row had no owner name stored.
  Hardened so a missing name no longer breaks the fast database path.


NOTE ON YOUR CURRENT DATA
-------------------------
Several owner IDs in the existing ledger (Res# 5, 7, 9, 11) don't correspond to
residents in residents.db — they look like leftover test entries. For those, the
owner-name lookup will say "No resident with that number." This does not block
anything; you may just want to tidy those owner numbers up.
