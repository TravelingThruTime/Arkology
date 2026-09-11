#!/usr/bin/env python3
"""
Deduplicate resident BCH receiving addresses.

Benefits/UBI pay OUT to each resident's bch_address. If two residents share an
address, one person's money is misrouted to the other's wallet. This tool finds
duplicates and, for each shared address, KEEPS it on the LOWEST res# and CLEARS
it from the higher-numbered residents (so those residents must set their own).

Safe by default: prints a report and asks for confirmation before writing. Makes
a timestamped backup of residents.db first. Comparison ignores the
'bitcoincash:' prefix and case, matching the server's uniqueness rule.

Usage:  python3 dedup_bch.py            (interactive)
        python3 dedup_bch.py --yes      (no prompt; still backs up)
        python3 dedup_bch.py --dry-run  (report only, never writes)
"""
import os
import sys
import shutil
import sqlite3
import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RESIDENTS_DB = os.path.join(BASE_DIR, "residents.db")


def _norm(addr):
    s = str(addr or "").strip().lower()
    if s.startswith("bitcoincash:"):
        s = s[len("bitcoincash:"):]
    return s


def find_duplicates(conn):
    """Return {normalized_addr: [(res_num, raw_addr), ...] sorted by res_num}."""
    rows = conn.execute(
        "SELECT res_num, bch_address FROM residents "
        "WHERE bch_address IS NOT NULL AND TRIM(bch_address) <> '' "
        "ORDER BY res_num ASC"
    ).fetchall()
    groups = {}
    for res_num, addr in rows:
        key = _norm(addr)
        if not key:
            continue
        groups.setdefault(key, []).append((int(res_num), addr))
    return {k: v for k, v in groups.items() if len(v) > 1}


def main():
    args = set(sys.argv[1:])
    dry_run = "--dry-run" in args
    assume_yes = "--yes" in args

    if not os.path.exists(RESIDENTS_DB):
        print(f"[ERROR] residents.db not found at {RESIDENTS_DB}")
        return 1

    conn = sqlite3.connect(RESIDENTS_DB)
    dups = find_duplicates(conn)

    if not dups:
        print("[OK] No duplicate BCH addresses found. Nothing to do.")
        conn.close()
        return 0

    # Report
    print("=" * 64)
    print("  DUPLICATE BCH ADDRESSES FOUND")
    print("=" * 64)
    to_clear = []  # (res_num, addr)
    for key, holders in sorted(dups.items()):
        keep_res, keep_addr = holders[0]           # lowest res# wins
        losers = holders[1:]
        print(f"\nAddress: {keep_addr}")
        print(f"   KEEP  -> Res #{keep_res} (lowest)")
        for res_num, addr in losers:
            print(f"   CLEAR -> Res #{res_num}")
            to_clear.append((res_num, addr))
    print()
    print(f"Summary: {len(dups)} shared address(es); "
          f"{len(to_clear)} resident record(s) will have their BCH address cleared.")
    print("Each cleared resident keeps everything else; only their BCH address is blanked,")
    print("so they can set their own unique address later via Personal Info.")
    print()

    if dry_run:
        print("[DRY RUN] No changes written.")
        conn.close()
        return 0

    if not assume_yes:
        resp = input("Proceed and clear the higher-res# duplicates? (yes/no): ").strip().lower()
        if resp not in ("yes", "y"):
            print("Cancelled. No changes made.")
            conn.close()
            return 0

    # Backup first
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = os.path.join(BASE_DIR, f"residents.db.bak_{stamp}")
    shutil.copy2(RESIDENTS_DB, backup)
    print(f"[BACKUP] {backup}")

    # Apply
    for res_num, _addr in to_clear:
        conn.execute("UPDATE residents SET bch_address='' WHERE res_num=?", (res_num,))
    conn.commit()

    # Verify
    remaining = find_duplicates(conn)
    conn.close()
    print(f"[DONE] Cleared {len(to_clear)} duplicate address(es).")
    if remaining:
        print(f"[WARN] {len(remaining)} duplicate group(s) still present — re-run to inspect.")
        return 2
    print("[OK] No duplicate BCH addresses remain.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
