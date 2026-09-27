# Arkology — Orientation for an AI Assistant

You are picking up a large, live Flask application that runs a real community's
governance and **real cryptocurrency payments**. This document is written for
*you* (an LLM doing development), not for end users. Read it fully before making
changes. The single most important thing: **this handles real money and real
people's data — verify everything you change, and never fake a fix.**

---

## 0. The five rules that matter most

1. **Money code is sacred.** Anything touching BCH/BTC sends, tax, UBI, bonds,
   aurum, or arena settlement can lose real funds. Do not "improve" it casually.
   Read the whole path, reason about double-sends and mismatched amounts, and add
   guards rather than removing them.
2. **Verify, don't assume.** After every change: compile it, then actually run it
   (a `test_client()` call or the test suite), then confirm the specific behavior
   you claimed. Most bugs in this project were found by *running* the code, not by
   reading it. `node --check` extracted `<script>` blocks for template JS.
3. **Never invent a fix you can't test.** If a bug is data- or
   environment-dependent (the user's Excel file, their live DB, their wallet),
   say so, and build a *diagnostic* rather than a speculative patch.
4. **Don't put secrets in files that get published.** Passwords live in
   `secrets.bat` (git-ignored). The admin password is `ARK_ADMIN_PASSWORD` (env).
5. **Tell the truth about limitations.** If something can't be verified (e.g. a
   USD/PayPal payment, or a Cash App/Venmo/Zelle transfer), the honest design is
   a *manual human confirmation with an audit trail* — not a silent "trust the
   click." That pattern already exists; follow it. Faking verification is the
   exact class of bug a prior security review (S1–S11) flagged.

---

## 1. What this is

A self-hosted Flask app ("the Ark Registry") for a community called Arkology.
It provides: a citizen portal, tax/UBI calculation and monthly BCH payouts,
elections (primary + general, hexarchy + charities + direct-democracy proposals),
liquid democracy (vote delegation), a property registry, treasury pages, a
"Syndication" corporate/coin-offering system, an "Arena" investment-auction
system (bonds + revenue-based financing) with on-chain settlement, tribes
(small-group governance), and various civic pages (jury/case-law, health,
education, forum, etc.).

It runs on a LAN/self-hosted box, usually behind Caddy, bound via
`start_hardened.py`. It is periodically **open-sourced**, so assume anything you
write may become public — keep secrets and real data out of it.

---

## 2. Layout

- `server.py` — the monolith (~17k lines, ~480 routes). Most features live here.
- `ark_security.py` — auth, password hashing (scrypt), the request guard
  (`install_security`), rate limiting, CSRF/origin checks. **Import point for
  `hash_password`, `verify_password`, `resident_auth`, `payment_unavailable`,
  `SESSION_MARKER`.**
- `primary_election.py` — the primary election service (a class installed onto the
  app via `install_primary_election(app, ns)`; routes registered from a list).
- `ark_elections.py` — `cast_ballot(kind, ns)` shared voting logic (hexarchy /
  charity / democracy).
- `ark_settlement.py` — the shared crypto settlement engine (unique-amount
  matching, spent-output registry). Reviewed CORE; NOT all wired to live flows.
- `send_ubi.py`, `monthly_tasks.py` — the monthly money pipeline (see §6).
- `tribes.py`, `coin_aurum.py`, `ark_budget.py`, `ark_media.py`,
  `ark_backups.py` — feature modules.
- `templates/*.html` — 60 templates. Most pages are a single HTML file with
  inline `<script>`; there is little/no build step. Many are large.
- `tests/` — 11 test files, ~102 tests. Run with
  `python3 -m unittest discover -s tests` (set `ARK_ADMIN_PASSWORD` and
  `ARK_PUBLIC_ORIGIN=https://localhost` in the env, or many tests 500/403).
- `ARK.bat` — the Windows menu launcher the operator actually uses. It `call`s
  `secrets.bat`. Menu option 4 is the monthly workflow.
- `*.db` — ~25 SQLite files (see §4). **These are live data. Never ship them.**
- `Ark_Database_v6-1.xlsx` — the master spreadsheet; still the source of truth for
  residents and some other data. Read via `openpyxl`.

---

## 3. Auth & request-security model (get this right or everything 403s)

- **The request guard** (`install_security` in `ark_security.py`) runs
  `before_request`. Mutating requests must carry the header `X-Ark-Request: 1`
  and a matching `Host`/`Origin` (vs `ARK_PUBLIC_ORIGIN`). In tests, always send:
  `{"X-Ark-Request":"1","Host":"localhost","Origin":"https://localhost"}` or you
  get `403 "Reload this page before submitting."` — which looks like a bug but is
  the guard doing its job.
- **Resident auth**: `resident_auth(_get_resident, is_active, res_id, pw_raw)` →
  wrapped as `_auth_resident(res_id, pw)`. Passwords are scrypt via
  `hash_pin`/`hash_password`. **Legacy SHA-256 hashes intentionally fail** until
  migrated (`upgrade_password_storage.py`). Password minimum is **12 chars**,
  enforced in three places (signup form JS, `register()`, and the security layer)
  — keep them consistent if you touch one.
- **Admin auth**: `ARK_ADMIN_PASSWORD` (env). Endpoints check the
  `x-admin-password` header (see `require_admin` / `admin_auth`). If the env var
  is unset, admin actions fail closed (this is deliberate).
- **Do not name a route function the same as an imported function.** A route
  named `verify_password` once shadowed the imported crypto `verify_password` and
  silently broke all logins. Name routes distinctly (e.g. `*_route`).
- **Arena has its OWN separate account system** (`arena_users`, token in the
  `X-Token` header), because arena participants can be outsiders. It optionally
  links to an Arkology `res_num` for wealth-tax aggregation.

---

## 4. Data model — MANY databases + one spreadsheet

There are ~25 SQLite DBs, opened by dedicated helpers. Do not assume one DB.
Key ones and their openers:
- `residents.db` — residents, `gov_employees`, `properties` (transaction ledger),
  `bonds`. Opened via `_res_db()`. **But** residents are *also* in the Excel
  workbook (`EXCEL_FILE`), and some endpoints read Excel, not SQLite. This split
  is a recurring source of bugs — always check which source an endpoint uses.
- `arkology_election.db` — elections: `candidates`, `election_charities`,
  `proposals`, `votes`, `resident_ballots`, `resident_demo_votes`,
  `voter_sessions`, `liquid_multi_endorsements`, `liquid_representatives`,
  `election_state`. Opened via `get_election_db()`.
- `hexarchy.db` — `payment_runs`, `payment_line_items` (UBI payout records),
  hexarchy forum, primary election tables. `PAYMENTS_DB`.
- `arena.db` — arena events/companies/auctions/purchases/ledger.
- `syndication.db` — corps + coin series/holdings.
- `properties.db` — a property registry (distinct from `residents.db.properties`
  transaction ledger — yes, both exist).
- `visitor_log.db`, `tribes.db`, `case_law.db`, `jury_duty.db`, `health.db`,
  `education.db`, `forum.db`, `markets.db`, etc. — feature-specific.

**Gotcha that bites repeatedly:** two tables/sources with different ID spaces for
"the same" concept. Example already fixed: charity vote validation used
`election_charities` (SQLite) while the voting UI listed charities from the Excel
sheet → every vote was "invalid ballot option." When you add or debug a feature,
make the DISPLAY source and the VALIDATION/TALLY source the same table.

Schema changes are done with `try: c.execute("ALTER TABLE ... ADD COLUMN ...")
except: pass` (idempotent, runs on startup). Follow that pattern; back up DBs
before deploying (tell the user to).

---

## 5. Elections — how they fit together

- **Primary** (`primary_election.py`): residents rate candidates/charities/
  policies. `finalize()` promotes the top **18 hexarchy candidates, 60 charities,
  6 policies** onto the general ballot. Admin can trigger early via
  `/api/primary/import-now` ("Import Primary Data" button on /admin). Policy
  submissions carry a category (tax/amendment/animals) that becomes the general
  proposal's `type`.
- **General** (`ark_elections.py` + server.py): `cast_ballot('hexarchy'|'charity'|
  'democracy', ns)`. Hexarchy/charity are 0–10 ratings; democracy is a
  yes/no/abstain **choice**, not a rating (don't confuse the two — a bug did).
  Votes are stored as `rating × vote_weight`; when displaying an individual's
  ballot, divide back by their weight.
- **Liquid democracy**: residents endorse representatives
  (`liquid_multi_endorsements`), which sets vote weight. **Endorsement changes are
  locked while any election round is open** (`_election_is_running()`), because
  otherwise you could vote heavy, then move endorsements to someone who votes
  again — vote multiplication. Keep that lock.
- **Reset** (`/api/admin/reset-votes`) must clear `votes`, `alliance_votes`,
  `voter_sessions`, `resident_ballots`, AND `resident_demo_votes` — missing the
  last one leaves ballots looking "already voted."
- **Ballot secrecy**: `/api/election/ballot-lookup/<res>` shows only
  participation for normal residents; full vote detail only for public
  representatives. Don't remove that distinction without being asked.

---

## 6. Money pipelines (read before touching)

### Monthly UBI (ARK.bat option 4)
Order: preview balances → preview taxes → **Step 3: `send_ubi.py --send`
(sends real BCH)** → Step 10th: `monthly_tasks.py --apply`. The live send happens
*before* monthly_tasks. `send_ubi.py`:
- checks the wallet balance, requires the Electron Cash path, asks for `yes` with
  the total, sends per-payment (payto → broadcast), and records each line item.
- **Two double-pay guards**: (1) if monthly_tasks already completed this month,
  (2) if any line items are already `status='sent'` this month. Both require
  typing `OVERRIDE`. It also **self-creates** `payment_runs`/`payment_line_items`
  if monthly_tasks hasn't yet, so guard #2 has data. Do not weaken these.
- You cannot test real broadcasts in a sandbox. Verify DB recording + guards with
  a mock, and tell the user to do a tiny real run first.

### Crypto settlement (arena + settlement engine)
- BTC/BCH are **trustlessly verified**: each purchase gets a unique exact-satoshi
  amount; a background watcher matches it on-chain; a spent-output registry stops
  double-credit. The exchange rate is **frozen when an auction starts** so the
  unique amounts stay matchable — never re-fetch mid-auction.
- **USD/PayPal cannot be auto-verified** here (no webhook infra on a LAN box).
  It's a *manual* owner/admin confirmation recorded with who+when. Cash App/Venmo/
  Zelle were intentionally dropped (no verifiable API). Don't add "USD
  verification" that just trusts the client.
- Non-arena payment flows (`/confirm-payment`, bonds, series purchase, etc.)
  return `payment_unavailable()` (503) on purpose — they're PAUSED pending real
  settlement wiring. Keep the pause as the FIRST statement so the endpoint is
  uniformly closed. The hardening test asserts this.

---

## 7. Frontend conventions

- Pages are mostly one big HTML file with inline CSS + `<script>`. No bundler.
- Windows line endings (CRLF) are common; when editing programmatically, preserve
  them (open with `newline=""`).
- Client validation must match server rules (e.g. the 12-char password; several
  bugs came from a client check that was looser than the server).
- `localStorage` is used for per-browser preferences (audio on/off,
  `ark_fx_on` for the MP4+glitter toggle, cached session). There's no server
  round-trip for those.
- Anti-flicker: hide login synchronously if a cached session exists, and handle
  `pageshow` (bfcache) for the Back button.
- Avoid `javascript:` href for navigation (fails in new tabs / under CSP); use a
  handler that falls back sensibly.

---

## 8. Testing & verification workflow (do this every change)

```
# from the project dir
ARK_ADMIN_PASSWORD=x ARK_PUBLIC_ORIGIN=https://localhost \
  python3 -m unittest discover -s tests            # ~102 tests
python3 -m py_compile server.py <other changed .py># compile
# template JS: extract the <script> and node --check it
```
- Tests are gated on env vars; without them you'll see spurious 403/500.
- Some tests build an **isolated arena namespace by AST-extraction**
  (`tests/test_arena.py`) — if you add a dependency (e.g. `_get_bch_rate`) inside
  arena code, that test's `ns` dict may need it too. This is a feature: it catches
  new hidden dependencies.
- When you can't reproduce (live data/wallet), write a diagnostic endpoint and
  ask the user to run it, rather than guessing.

---

## 9. Recurring gotchas (things that already bit us)

- Route-function name shadowing an imported function (broke login).
- `time` is imported as `_time` in server.py — use `_time`, not `time`.
- Two data sources with mismatched IDs for the same concept (charities).
- Reset that missed a table (`resident_demo_votes`).
- Weighted vote values shown without dividing by weight.
- A display endpoint returning `[]` from a "finalized but empty" primary ballot,
  hiding real data — prefer "fall through if empty."
- The Excel file being **open in Excel** locks it → endpoints throw; surface a
  clear "close the spreadsheet" message rather than a generic failure.
- Swallowed exceptions (`except: pass`) hide real failures (visitor logging broke
  silently for months). When something "just stopped working," suspect a
  swallowed error and add diagnostics.

---

## 10. Deploying a change (what to tell the user)

- Deliver changed files (preserve paths) or a full zip. **Never include `*.db`,
  `*.xlsx`, `secrets.bat`, receipts, or Bulk Data** — those are live/secret.
- Remind: back up databases first; several columns auto-migrate on startup.
- Set `ARK_ADMIN_PASSWORD` (in `secrets.bat`) and `ARK_PUBLIC_ORIGIN`.
- For anything money-touching: recommend a dry run / tiny real test, and an
  independent review, before full use.

---

## 11. Tone with the operator

The operator is non-adversarial, iterating fast, sometimes testing with real
money. Be honest about risk, push back when a request would create a
vote/money/privacy hole (offer the safe version), and don't over-claim. "I
verified X" should mean you actually ran it. When a request bundles a
misconception (e.g. "match the sender's BCH address" — BCH has no reliable
sender), explain the reality and build the thing that actually works.
