# Arkology security update — September 9, 2026

This is a separate, hardened copy of the supplied project. Start by testing it with a **copy** of your existing data. The original ZIP and extracted source were not changed. This update addresses the reviewed weaknesses; it is not a certification that all 460 original routes are secure.

## Read this before replacing your running copy

**Payments are paused.** Tax confirmations, bond purchases, project payment initiation/verification, coin settlement, series purchases/payouts, legacy syndication payment recording, and Arena purchases return a clear unavailable response. They cannot create a payment receipt, clear debt, credit an investment, or mark a payout complete through those paths. The Arena settlement watcher and the `send_ubi.py` command are paused too. Existing financial history remains available through existing views and is not reconciled or rewritten by this update.

These are containment fixes. This release does **not** supply a completed blockchain settlement service. Re-enabling payments requires server-created invoices, independent chain verification, a unique payment-output registry, confirmation/reorganization handling, and atomic ledger settlement. Do not remove the pause merely to make a button work. The old client confirmation logic has been removed from the affected handlers.

**Online votes are authenticated recorded polls.** Authentication and duplicate prevention are fixed, but the relationship to the Covenant's physical coin-voting process still needs an explicit institutional decision. `Apply_Election.py` is paused so the supplied command does not apply these online results to government records. Existing reporting and authorized poll administration remain available. The existing delegation/threshold rules have not received a complete constitutional audit.

**Existing credentials need an offline upgrade.** Unsalted SHA-256 values no longer authenticate. The included migration wraps existing hashes in salted scrypt so residents can keep their passwords without supplying them during migration. New and reset passwords use salted scrypt directly.

**The supplied archive has no resident workbook or operational databases.** Supply your own existing data in a separate staging copy. This package does not invent citizens, bank balances, or account credentials. Some inherited modules still contain demonstration seeding; inspect a fresh staging database before treating any content as operational.

## What changed

- Residents receive an opaque, eight-hour session in a Secure, HttpOnly, SameSite=Strict cookie. Only a hash of the session token is stored on the server. Old passwords in browser storage are cleared; the pages retain only non-secret profile metadata and a marker that cannot authenticate without the cookie.
- Password changes, account deactivation, expiration, and logout invalidate resident session access. Email and resident-number login use the same resident authentication gate. Alternative credential endpoints share persistent rate limits; ordinary protected requests use the session instead of repeatedly submitting passwords.
- Ballot mutations authenticate the resident, recheck active status, immigration approval, birth-year eligibility, election state, and allowed ballot options. SQLite write transactions make duplicate checks and ballot writes atomic across workers. Client-supplied browser session IDs no longer establish voting identity.
- Obsolete workbook election mutation routes are retired. Online full-database exports are retired; credentials in query strings are rejected.
- The reviewed Ark map/detail attribute rendering escapes quotes, and website links allow only HTTP/HTTPS schemes. Existing saved records receive browser-side URL checks too. This is a targeted fix, not an exhaustive review of every HTML construction in the project.
- Same-origin request headers and origin checks protect mutations. Host validation, no-store responses, framing protection, no-referrer behavior, and basic CSP restrictions are added. The legacy UI still uses inline scripts, so the CSP is not a full script-injection defense.
- Shared music mutations require the administrator or an authenticated Hexarchy member, with a mutation rate limit and storage quota check. The storage quota is a preventive check, not an atomic reservation against simultaneous uploads; media scanning is still a separate requirement.
- The standard launcher binds only to loopback behind an HTTPS proxy. The old open-interface launch commands in `ARK.bat` and `START_REGISTRY.bat` now use this launcher. Public request bodies are capped at 25 MB, so some large legacy media uploads will need smaller files.
- The Tribal Treaty experience is one self-contained `templates/tribes.html` file. Its server-side authorization and durable data service remain in `tribes.py`; the page must never be treated as a standalone trusted application.
- Example corporations with known passwords are no longer seeded by the standard direct-start path. The four-digit PIN assignment tool now redirects to the stronger, interactive password reset utility, which updates both SQLite and the workbook where present.

## Upgrade on Windows

1. Stop the current web server, scheduled financial jobs, and Excel. Make a complete offline backup of the old application and its databases, including any SQLite WAL files. Keep the old installation available for recovery; do not overwrite it with this ZIP.
2. Extract this ZIP into a new directory. Copy operational `.db` files, the resident workbook, and needed user media from your backup into this staging directory. Do not copy old source files, `__pycache__`, environment files containing production secrets, or old session databases over the new code. Use test credentials and synthetic financial data while staging.
3. In a terminal in the new directory, install the dependencies into your normal project virtual environment:

   ```powershell
   python -m pip install -r requirements-hardening.txt
   ```

4. With the website still stopped, inventory and upgrade the copied credentials:

   ```powershell
   python upgrade_password_storage.py
   python upgrade_password_storage.py --apply
   python upgrade_password_storage.py
   ```

   The last inventory should report zero legacy credential values. The utility creates `.pre-hardening.bak` backups. These backups contain the older weak hashes: move them into protected offline storage after checking the upgrade. The migration is repeatable; if interrupted between stores, rerun it before starting the website. Do not serve a partially migrated copy. Historical unrelated backup files are not automatically rewritten.

5. Run the checks:

   ```powershell
   python -m unittest discover -s tests -v
   node tests/test_browser_bridge.cjs
   ```

   Node is needed only for the JavaScript checks. The Python tests copy the app to a temporary directory, use synthetic records, and block network connections. They do not start a listening web server or send payments.

6. Configure the exact HTTPS origin. For the public deployment:

   ```powershell
   $env:ARK_PUBLIC_ORIGIN = 'https://arkology.org'
   python start_hardened.py
   ```

   Start Caddy in a second terminal in the same directory, with the same origin:

   ```powershell
   $env:ARK_PUBLIC_ORIGIN = 'https://arkology.org'
   caddy run --config Caddyfile
   ```

   Caddy must already be installed. Point the `arkology.org` DNS A/AAAA records to this machine, forward ports 80 and 443 to it, and allow Caddy through the firewall. Caddy will obtain and renew the certificate automatically. Set the identical public origin in both processes; the application accepts only that host. Configure the existing `ARK_ADMIN_PASSWORD` separately with a unique strong secret for administrator access; no administrator password is included in the package. Do not expose port 5000 directly.

   For a private-network test where you intentionally open `http://<LAN-IP>:5000` directly, run `python start_lan.py` instead. It detects the machine's private IP, binds port 5000 for the LAN, and enables the explicitly marked local HTTP mode. Do not use this mode on an untrusted network or for public deployment.

   The supplied batch launchers support both paths at once: Caddy serves `https://arkology.org`, while private LAN IPs may reach port 5000 directly when `ARK_ALLOW_INSECURE_LOCAL=1` is set. Keep port 5000 restricted to the private network in Windows Firewall/router rules.

7. In staging, sign in again, verify a resident's own portal and balances, check each official role, submit a test ballot, and confirm duplicate ballots are rejected. Verify payment buttons show the paused message and no financial records change. Test logout and account recovery. Verify the daily workflows you actually use before replacing your running deployment.

The current tests use Python 3.12, Flask 3.1.3, Werkzeug 3.1.8, and Waitress 3.0.2. Caddy's live TLS setup and the production environment were not exercised here. Some optional legacy modules may need their original additional dependencies.

## Remaining work before consequential operations

- Implement and independently test invoice-based settlement and reconciliation. Wallet balance or a client-supplied transaction hash is not proof of paying a specific obligation. Verify historical financial records before relying on them.
- Review every role/resource boundary, especially court and resident information, corporate changes, and administrative rollback functions. The targeted patch does not establish a complete deny-by-default authorization policy across the entire inherited application.
- Validate election tally denominators, delegation snapshots, election lifecycle, and the approved physical/online procedure. The retained schema tracks one active election; starting a new cycle must archive/reset the appropriate tables through authorized administration.
- Review remaining browser HTML sinks, separate the Arena account/token subsystem from resident sessions, and finish browser testing on actual supported devices. Arena still has its inherited separate bearer-token mechanism; it does not gain resident HttpOnly session semantics from this patch.
- Add MFA for officials, complete dependency review, production monitoring, independent penetration testing, backup restoration drills, and a concurrency/load test representative of expected use.

No production data was accessed, no live transactions were sent, and no public website was scanned or changed. This ZIP contains fixes and regression tests, not the earlier exploit report or demonstration script.

Implementation references: [Flask security guidance](https://flask.palletsprojects.com/en/stable/web-security/), [Werkzeug password utilities](https://werkzeug.palletsprojects.com/en/stable/utils/), and [OWASP transaction authorization](https://cheatsheetseries.owasp.org/cheatsheets/Transaction_Authorization_Cheat_Sheet.html).
