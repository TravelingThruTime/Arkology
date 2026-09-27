"""
send_ubi.py — Ark Monthly UBI / Net Payment Sender
Reads the Ark_Database_v6-1.xlsx, finds all living residents with:
  - Positive column M (Payment) value
  - A BCH address in column BA
Then either:
  (a) Prints a dry-run summary, or
  (b) Sends transactions via Electron Cash CLI

Usage:
  python send_ubi.py           → dry run (preview only)
  python send_ubi.py --send    → actually send via electron-cash CLI

REQUIRES: Electron Cash installed and unlocked wallet open.
  electron-cash must be accessible on PATH, OR set ELECTRON_CASH_PATH below.

WARNING: Only run this ONCE per month. Double-clicking twice sends double pay.
"""

if __name__ == "__main__":
    raise SystemExit("This operation is paused in the hardened release. See HARDENING_README.md before any live payments or election application.")

import os, sys, datetime, subprocess, math
from columns import (
    RES_NUM, FIRST_NAME, LAST_NAME, ALIVE, BCH_ADDRESS, NET_TAX,
    REF_CHECKED, IMMIGRATION,
    CHARITY_ID, CHARITY_NAME, CHARITY_BCH, CHARITY_BUDGET_BASE_COL,
    EMP_RES_NUM, EMP_LAST, EMP_FIRST, EMP_POSITION, EMP_SALARY, EMP_ACTIVE,
    BALANCING_MULTIPLIER_ROW, BALANCING_MULTIPLIER_COL,
)

ELECTRON_CASH_PATH = r"C:\Program Files\Electron Cash\Electron-Cash.exe"
EXCEL_FILE = os.path.join(os.path.dirname(__file__), "Ark_Database_v6-1.xlsx")
PAYMENTS_DB = os.path.join(os.path.dirname(__file__), "hexarchy.db")
LOG_FILE   = os.path.join(os.path.dirname(__file__), "ubi_payment_log.txt")

DRY_RUN = "--send" not in sys.argv

try:
    import openpyxl
except ImportError:
    print("[ERROR] openpyxl not installed. Run SETUP_FIRST_TIME.bat first.")
    input("\nPress Enter to close...")
    sys.exit(1)

def load_payments(a19):
    """Recompute benefits × A19 minus full taxes (not cached net or payment cells).
    Only includes alive residents who passed ref check + immigration interview.
    """
    if not os.path.exists(EXCEL_FILE):
        print(f"[ERROR] Excel file not found: {EXCEL_FILE}")
        sys.exit(1)

    # Column indices from columns.py (0-based for values_only)
    COL_RESNUM = RES_NUM - 1
    COL_FIRST  = FIRST_NAME - 1
    COL_LAST   = LAST_NAME - 1
    COL_NET    = NET_TAX - 1
    COL_ALIVE  = ALIVE - 1
    COL_BCH    = BCH_ADDRESS - 1
    COL_REF_CHK= REF_CHECKED - 1
    COL_IMMIG  = IMMIGRATION - 1

    wb = openpyxl.load_workbook(EXCEL_FILE, data_only=True)
    ws = wb["Res"]
    from monthly_tasks import compute_n, INP
    from ark_budget import adjusted_balance, breakdown_totals
    import datetime
    bh96 = ws.cell(96,60).value
    bh96 = float(bh96) if isinstance(bh96,(int,float)) else 1081.14
    try:
        charity_ws = wb['Charity']
        raw = charity_ws.cell(6,23).value
        charity_rate = float(raw) if isinstance(raw,(int,float)) else 11.1111
        if not any(str(row[6] or '').strip().startswith('bitcoincash:') for row in charity_ws.iter_rows(min_row=2,values_only=True) if len(row)>6):
            charity_rate = 0.0
    except KeyError:
        charity_rate = 11.1111

    payments = []
    skipped_ref = []
    skipped_immig = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        res_num = row[COL_RESNUM]
        alive   = row[COL_ALIVE]
        bch     = row[COL_BCH]
        net_tax = row[COL_NET]        # raw net tax — compute payment as net_tax * A19
        first   = row[COL_FIRST] or ""
        last    = row[COL_LAST]  or ""
        ref_chk = row[COL_REF_CHK] if len(row) > COL_REF_CHK else None
        immig   = row[COL_IMMIG]   if len(row) > COL_IMMIG   else None

        if not isinstance(res_num, (int, float)): continue
        if alive != 1: continue
        if not bch or not str(bch).strip().startswith("bitcoincash:"): continue

        # Skip residents whose references have NOT been checked
        if ref_chk != 1:
            skipped_ref.append({"res_num": int(res_num), "name": f"{first} {last}".strip()})
            continue

        # Skip residents who have NOT passed the immigration interview
        if immig != 1:
            skipped_immig.append({"res_num": int(res_num), "name": f"{first} {last}".strip()})
            continue

        vals = {k: row[c-1] if len(row)>=c else None for k,c in INP.items()}
        _, bd = compute_n(vals,charity_rate,bh96,datetime.date.today())
        benefits, taxes = breakdown_totals(bd)
        payment = adjusted_balance(benefits,taxes,a19)
        if payment <= 0:
            continue

        payments.append({
            "res_num": int(res_num),
            "name":    f"{first} {last}".strip(),
            "bch":     str(bch).strip(),
            "amount":  payment,
        })

    if skipped_ref:
        print(f"\n  [WARN] {len(skipped_ref)} resident(s) skipped — references not checked:")
        for s in skipped_ref:
            print(f"         Res#{s['res_num']} {s['name']}")
        print()

    if skipped_immig:
        print(f"\n  [WARN] {len(skipped_immig)} resident(s) skipped — immigration interview not passed:")
        for s in skipped_immig:
            print(f"         Res#{s['res_num']} {s['name']}")
        print()

    return payments

def get_bch_rate():
    """Fetch live BCH/USD rate from CoinGecko."""
    import urllib.request, json as _json
    try:
        url = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin-cash&vs_currencies=usd"
        req = urllib.request.Request(url, headers={"User-Agent": "ArkRegistry/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = _json.loads(r.read())
        return float(data["bitcoin-cash"]["usd"])
    except:
        return 462.0  # fallback BCH/USD rate


def log(msg):
    print(msg)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(msg + "\n")

def send_via_electron_cash(bch_address, amount_bch):
    """Send amount_bch BCH to bch_address using Electron Cash CLI (two-step: payto → broadcast)."""
    try:
        # Step 1: Create signed transaction
        cmd_payto = [ELECTRON_CASH_PATH, "payto", bch_address, str(amount_bch)]
        result_payto = subprocess.run(cmd_payto, capture_output=True, text=True, timeout=60)
        if result_payto.returncode != 0:
            return False, result_payto.stderr.strip() or result_payto.stdout.strip()
        signed_tx = result_payto.stdout.strip()
        if not signed_tx:
            return False, "payto returned empty transaction"
        # Step 2: Broadcast the signed transaction
        cmd_broadcast = [ELECTRON_CASH_PATH, "broadcast", signed_tx]
        result_bc = subprocess.run(cmd_broadcast, capture_output=True, text=True, timeout=60)
        if result_bc.returncode == 0:
            return True, result_bc.stdout.strip()
        return False, result_bc.stderr.strip() or result_bc.stdout.strip()
    except FileNotFoundError:
        return False, (
            f"Electron Cash not found at '{ELECTRON_CASH_PATH}'.\n"
            f"  Set ELECTRON_CASH_PATH at the top of send_ubi.py to the full path.\n"
            f"  Example: ELECTRON_CASH_PATH = r'C:\\Program Files\\Electron Cash\\electron-cash.exe'"
        )
    except Exception as e:
        return False, f"Error: {e}"

def load_charity_and_employee_payments(a19):
    """Load charities and employees with BCH addresses, scaled by A19."""
    from openpyxl import load_workbook as _lw
    extra = []
    try:
        wb = _lw(EXCEL_FILE, data_only=True)
        year = datetime.date.today().year
        budget_col = 16 + (year - 2025)

        # Charities
        if "Charity" in wb.sheetnames:
            ws_c = wb["Charity"]
            year = datetime.date.today().year
            budget_col = CHARITY_BUDGET_BASE_COL + (year - 2025)
            for r in range(2, ws_c.max_row + 1):
                cid  = ws_c.cell(r, CHARITY_ID).value
                name = ws_c.cell(r, CHARITY_NAME).value
                bch  = str(ws_c.cell(r, CHARITY_BCH).value or "").strip()
                budget = ws_c.cell(r, budget_col).value
                if not cid or not name: continue
                if not bch.startswith("bitcoincash:"): continue
                if not isinstance(budget, (int, float)) or budget <= 0: continue
                pay = round(float(budget) * a19, 2)
                if pay > 0:
                    extra.append({"type": "Charity", "res_num": None,
                                  "name": str(name), "bch": bch, "amount": pay})

        # Gov Employees (with BCH via Res#)
        if "Gov Employees" in wb.sheetnames and "Res" in wb.sheetnames:
            ws_emp = wb["Gov Employees"]; ws_res = wb["Res"]
            res_bch = {}
            for row in ws_res.iter_rows(min_row=2, values_only=True):
                rn = row[RES_NUM-1]; bch = row[BCH_ADDRESS-1]
                if isinstance(rn, (int, float)) and bch and str(bch).strip().startswith("bitcoincash:"):
                    res_bch[int(rn)] = str(bch).strip()
            for row in ws_emp.iter_rows(min_row=2, values_only=True):
                res_num  = row[EMP_RES_NUM-1]
                last     = row[EMP_LAST-1]
                first    = row[EMP_FIRST-1]
                position = row[EMP_POSITION-1]
                salary   = row[EMP_SALARY-1]
                active   = row[EMP_ACTIVE-1]
                if not isinstance(salary, (int,float)) or salary <= 0: continue
                if str(active or "").strip().lower() not in ("yes","y","true","1"): continue
                if not isinstance(res_num, (int,float)): continue
                ri = int(res_num)
                if ri not in res_bch: continue
                pay = round(float(salary), 2)  # Fixed salary — NOT scaled by A19 (paid before multiplier per workflow Step 1)
                if pay > 0:
                    nm = f"{first or ''} {last or ''}".strip() or f"Res#{ri}"
                    extra.append({"type": "Employee", "res_num": ri,
                                  "name": nm, "bch": res_bch[ri], "amount": pay})
        wb.close()
    except Exception as e:
        print(f"  [WARN] Could not load charity/employee payments: {e}")
    return extra


def get_a19():
    """Read A19 (balancing multiplier) from spreadsheet."""
    try:
        from openpyxl import load_workbook as _lw
        wb = _lw(EXCEL_FILE, data_only=True)
        value = wb["Res"].cell(BALANCING_MULTIPLIER_ROW, BALANCING_MULTIPLIER_COL).value
        a19 = float(value) if isinstance(value,(int,float)) else 0.75
        wb.close()
        return a19
    except:
        return 0.75


def main():
    print()
    print("=" * 60)
    print("  ARK UBI / PAYMENT SENDER")
    print(f"  Date: {datetime.date.today().strftime('%B %d, %Y')}")
    print(f"  Mode: {'DRY RUN (no transactions sent)' if DRY_RUN else '*** LIVE — SENDING TRANSACTIONS ***'}")
    print("=" * 60)
    print()

    a19 = get_a19()
    print(f"  Balancing multiplier (A19): {a19:.6f}  ({a19*100:.2f}%)")
    print()

    payments = load_payments(a19)
    extra_payments = load_charity_and_employee_payments(a19)

    all_payments = payments + extra_payments
    if not all_payments:
        print("[INFO] No eligible residents/charities/employees found with BCH.")
        input("\nPress Enter to close...")
        return

    res_total   = sum(p["amount"] for p in payments)
    extra_total = sum(p["amount"] for p in extra_payments)
    grand_total = res_total + extra_total

    print(f"  UBI recipients:  {len(payments)}  (${res_total:,.2f})")
    print(f"  Charities/Empl:  {len(extra_payments)}  (${extra_total:,.2f})")
    print(f"  Grand total:     ${grand_total:,.2f}")
    print()
    print(f"  {'Type':<8} {'Res#':<6} {'Name':<24} {'BCH Address':<44} {'Amount':>10}")
    print(f"  {'-'*8} {'-'*6} {'-'*24} {'-'*44} {'-'*10}")
    for p in payments:
        addr_short = p["bch"][:20] + "..." + p["bch"][-8:] if len(p["bch"]) > 32 else p["bch"]
        print(f"  {'Resident':<8} {p['res_num']:<6} {p['name']:<24} {addr_short:<44} ${p['amount']:>9.2f}")
    for p in extra_payments:
        addr_short = p["bch"][:20] + "..." + p["bch"][-8:] if len(p["bch"]) > 32 else p["bch"]
        rn = str(p["res_num"]) if p["res_num"] else "—"
        print(f"  {p['type']:<8} {rn:<6} {p['name']:<24} {addr_short:<44} ${p['amount']:>9.2f}")
    print()

    if DRY_RUN:
        print("  *** DRY RUN — no transactions sent ***")
        print("  To actually send, run:  python send_ubi.py --send")
        print("  Or double-click:        SEND_UBI_LIVE.bat")
        print()
        input("Press Enter to close...")
        return

    # ── BCH balance pre-check ──────────────────────────────────────────────────
    BCH_SYSTEM_ADDRESS = "bitcoincash:qqvvwjw8rns37te6r4a0jzvtu86s3kx6lsykymqj5k"
    import urllib.request, json as _json
    bch_rate = get_bch_rate()
    total_usd = grand_total
    total_bch_needed = total_usd / bch_rate if bch_rate > 0 else 0

    print(f"  BCH rate: ${bch_rate:,.2f} USD/BCH")
    print(f"  Total USD to pay: ${total_usd:,.2f}  ({len(all_payments)} recipients)")
    print(f"  Total BCH needed: {total_bch_needed:.5f} BCH")

    wallet_balance_bch = 0
    try:
        url = f"https://blockchair.com/bitcoin-cash/dashboards/address/{BCH_SYSTEM_ADDRESS}?limit=1"
        req = urllib.request.Request(url, headers={"User-Agent": "ArkRegistry/1.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = _json.loads(r.read())
        addr = data.get("data", {}).get(BCH_SYSTEM_ADDRESS, {}).get("address", {})
        wallet_balance_bch = addr.get("balance", 0) / 1e8
        print(f"  Wallet balance:   {wallet_balance_bch:.5f} BCH  (${wallet_balance_bch * bch_rate:,.2f})")
        remaining_bch = wallet_balance_bch - total_bch_needed
        if remaining_bch < 0:
            print(f"  ⚠  WARNING: wallet may be short by {abs(remaining_bch):.5f} BCH — run monthly_tasks.py first to recompute the multiplier")
    except Exception as e:
        print(f"  [WARN] Could not fetch wallet balance: {e}")
        print("  Proceeding without balance verification...")

    # Compute BCH amounts from USD (no second rescaling — monthly_tasks.py already balanced via multiplier)
    for p in all_payments:
        p["bch_amount"] = round(p["amount"] / bch_rate, 5) if bch_rate > 0 else 0

    # ── Payment lock check ────────────────────────────────────────────────────
    import sqlite3 as _sqlite3
    today_d = datetime.date.today()
    pconn = _sqlite3.connect(PAYMENTS_DB); pconn.row_factory = _sqlite3.Row
    existing = pconn.execute(
        "SELECT * FROM payment_runs WHERE run_year=? AND run_month=?",
        (today_d.year, today_d.month)
    ).fetchone()
    if existing and existing["completed_at"]:
        print(f"  ⚠  LOCK: monthly_tasks.py already completed a run for {today_d.strftime('%B %Y')}.")
        print(f"     Multiplier: {existing['multiplier']}  |  Total: ${existing['total_out_usd']:,.2f}")
        print(f"     Completed: {existing['completed_at']}")
        print()
        override = input("  Type OVERRIDE to send anyway (DANGER — may double-pay): ").strip()
        if override != "OVERRIDE":
            print("  Aborted — safe."); pconn.close(); input("\nPress Enter..."); return
    # ── Second guard: has the LIVE SEND itself already run this month? ─────────
    # The lock above keys off monthly_tasks completion; this one keys off whether
    # payments were actually broadcast, so re-running send_ubi.py --send can't
    # silently double-pay recipients already marked 'sent' this month.
    already_sent = pconn.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(li.amount_usd),0) usd "
        "FROM payment_line_items li JOIN payment_runs pr ON pr.id=li.run_id "
        "WHERE pr.run_year=? AND pr.run_month=? AND li.status='sent'",
        (today_d.year, today_d.month)
    ).fetchone()
    if already_sent and already_sent["n"]:
        print(f"  ⚠  LOCK: {already_sent['n']} payment(s) totaling ${already_sent['usd']:,.2f} were")
        print(f"     already SENT for {today_d.strftime('%B %Y')}. Re-running would pay them AGAIN.")
        print()
        override2 = input("  Type OVERRIDE to send anyway (DANGER — WILL double-pay): ").strip()
        if override2 != "OVERRIDE":
            print("  Aborted — safe."); pconn.close(); input("\nPress Enter..."); return
    pconn.close()

    print()
    # Pre-check Electron Cash path before asking for confirmation
    import shutil
    ec_found = shutil.which(ELECTRON_CASH_PATH) is not None or os.path.isfile(ELECTRON_CASH_PATH)
    if not ec_found:
        print(f"  ⚠  WARNING: Electron Cash not found at: '{ELECTRON_CASH_PATH}'")
        print(f"  Edit the ELECTRON_CASH_PATH line at the top of send_ubi.py")
        print(f"  Example: ELECTRON_CASH_PATH = r'C:\\Program Files\\Electron Cash\\electron-cash.exe'")
        print()

    print()
    confirm = input(f"  CONFIRM: Send {len(all_payments)} transactions totaling ${grand_total:,.2f} USD? (yes/no): ").strip().lower()
    if confirm != "yes":
        print("  Cancelled.")
        input("\nPress Enter to close...")
        return

    print()
    log(f"\n{'='*60}")
    log(f"UBI PAYMENT RUN — {datetime.datetime.now().isoformat()}")
    log(f"{'='*60}")

    pconn2 = _sqlite3.connect(PAYMENTS_DB); pconn2.row_factory = _sqlite3.Row
    # Ensure the payment tables exist. Normally monthly_tasks.py creates the run,
    # but the live send (Step 3) runs BEFORE monthly_tasks (Step 4). If we don't
    # create+record here, nothing is logged and the double-pay guard has no data
    # to protect against a same-month re-run. So self-record.
    pconn2.executescript("""
        CREATE TABLE IF NOT EXISTS payment_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_year INTEGER NOT NULL, run_month INTEGER NOT NULL,
            multiplier REAL DEFAULT 0, total_out_usd REAL DEFAULT 0, bch_rate REAL DEFAULT 0,
            wallet_bch REAL DEFAULT 0, recipient_count INTEGER DEFAULT 0,
            run_mode TEXT DEFAULT 'apply', started_at TEXT, completed_at TEXT,
            UNIQUE(run_year, run_month));
        CREATE TABLE IF NOT EXISTS payment_line_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL, recipient_type TEXT, res_id INTEGER, name TEXT,
            bch_address TEXT, amount_usd REAL DEFAULT 0, amount_bch REAL DEFAULT 0,
            tx_hash TEXT DEFAULT '', status TEXT DEFAULT 'pending', created_at TEXT);
    """)
    pconn2.commit()
    run_row = pconn2.execute(
        "SELECT id FROM payment_runs WHERE run_year=? AND run_month=?",
        (today_d.year, today_d.month)
    ).fetchone()
    if not run_row:
        pconn2.execute(
            "INSERT INTO payment_runs (run_year,run_month,multiplier,total_out_usd,bch_rate,wallet_bch,recipient_count,run_mode,started_at) "
            "VALUES (?,?,?,?,?,?,?, 'send', datetime('now'))",
            (today_d.year, today_d.month, a19, grand_total, bch_rate, wallet_balance_bch, len(all_payments))
        )
        pconn2.commit()
        run_row = pconn2.execute(
            "SELECT id FROM payment_runs WHERE run_year=? AND run_month=?",
            (today_d.year, today_d.month)
        ).fetchone()
    run_id = run_row["id"] if run_row else None
    # Make sure a line item exists for every payment we're about to send, so each
    # one can be flipped to 'sent' and the guard can see it on a re-run.
    if run_id:
        for p in all_payments:
            existing_li = pconn2.execute(
                "SELECT id, status FROM payment_line_items WHERE run_id=? AND res_id IS ? AND bch_address=?",
                (run_id, p.get("res_num"), p["bch"])
            ).fetchone()
            if not existing_li:
                pconn2.execute(
                    "INSERT INTO payment_line_items (run_id,recipient_type,res_id,name,bch_address,amount_usd,amount_bch,status,created_at) "
                    "VALUES (?,?,?,?,?,?,?, 'pending', datetime('now'))",
                    (run_id, p.get("type","resident"), p.get("res_num"), p.get("name",""),
                     p["bch"], p["amount"], p.get("bch_amount", 0))
                )
        pconn2.commit()

    success_count = 0
    for p in all_payments:
        bch_amt = p.get("bch_amount", round(p["amount"] / 462.0, 5))
        ok, msg = send_via_electron_cash(p["bch"], bch_amt)
        status = "OK   " if ok else "FAIL "
        line = f"  [{status}] #{p['res_num']} {p['name']:20} ${p['amount']:8.2f}  {msg}"
        log(line)
        if ok:
            success_count += 1
            if run_id:
                pconn2.execute(
                    "UPDATE payment_line_items SET tx_hash=?,status='sent' WHERE run_id=? AND bch_address=? AND status!='sent'",
                    (msg[:80], run_id, p["bch"])
                )
        else:
            if run_id:
                pconn2.execute(
                    "UPDATE payment_line_items SET status='failed' WHERE run_id=? AND bch_address=? AND status!='sent'",
                    (run_id, p["bch"])
                )
        pconn2.commit()
    pconn2.close()

    log(f"\nResult: {success_count}/{len(all_payments)} sent successfully.")
    print()
    print(f"  Done. {success_count}/{len(all_payments)} transactions sent.")
    print(f"  Log saved to: {LOG_FILE}")
    print()
    input("Press Enter to close...")

if __name__ == "__main__":
    main()
