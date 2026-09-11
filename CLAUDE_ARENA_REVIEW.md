# Arkology full source package for Arena auction review

This archive contains the complete application source, templates, startup scripts,
security modules, Tribal Treaty code, Arena code, and tests for code review.

Runtime state is intentionally excluded: live .db/.xlsx files, credentials, backups,
logs, generated Python caches, and uploaded media. Uploaded media belongs in Bulk Data.

Arena entry points:
- templates/arena.html — Arena browser UI and auction controls
- server.py — /arena routes, database schema, company workflow, auction state machine
- tests/test_arena.py — Arena route and lifecycle tests
- review-notes/ARENA_REVIEW.md is outside this application directory and is not included.
