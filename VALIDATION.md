# Validation record

Validated September 9, 2026.

- **41 Python regression tests passed.** These cover resident and email login, protected cookies, session expiry/logout/password changes, wrong-user and anonymous ballot rejection, eligibility, valid ballots, duplicate/concurrent submissions, malformed options, paused payment paths, retired routes, request-origin/host checks, media authorization, password minimums, repeatable offline migration, and the Tribal Treaty workflows including private cover images and chief-only editing.
- **Browser compatibility bridge checks passed.** Stored passwords are removed, saved login metadata excludes credentials, same-origin requests receive the required header, logout requests revoke the session, HTML attributes are encoded, and non-HTTP website URL schemes are rejected.
- **108 inline JavaScript blocks parsed successfully**, and every HTML template includes the security bridge. `templates/tribes.html` is self-contained: its Tribal Treaty styles and browser logic are embedded in that one HTML file. This is syntax and isolated behavior validation, not an interactive browser walkthrough.
- **22 Python source files compiled successfully.** The full Flask application was imported and its relevant routes exercised only in a temporary copied directory with synthetic data and network connections blocked.
- The delivery archive excludes original compiled caches, the nested historical template ZIP, operational databases, workbooks, and backup files. A file hash manifest is included for integrity checking.

The test run observed inherited unclosed-file ResourceWarnings in some page-serving handlers. They did not fail the tests; cleanup of those inherited handlers remains maintenance work.

Not validated: real resident data migration, the live website, Caddy TLS and deployment, actual blockchain settlement, full browser interaction, every inherited route's permissions, optional external integrations, or load capacity. Payment and election-application containment is intentional and is described in HARDENING_README.md. Do not interpret these test results as production certification.
