"""
monthly_tasks.py — Automated Payments Workflow @ Arkology.org
=============================================================
Implements the 5-step payment pipeline from the workflow diagram:

  STEP 1  Employee Salaries          → fixed BCH transactions (subtracted first)
  STEP 2  Balancing Multiplier       → fit corrected payouts to BCH balance after salaries
  STEP 3  UBI + Benefits             → benefits × multiplier − taxes (positive balances)
  STEP 4  Charities                  → Balancing Multiplier × charity budget
  STEP 5  Large Public Projects      → separate; accrue "Tax Owed" to each project's BCH address

Usage:
  python monthly_tasks.py             → dry run / preview
  python monthly_tasks.py --apply     → write changes to Excel + send email
"""

import sys, os, math, datetime, smtplib, sqlite3, urllib.request, json
from ark_budget import adjusted_balance, breakdown_totals, solve_multiplier
from columns import (
    RES_NUM, FIRST_NAME, LAST_NAME, EMAIL, ALIVE, BCH_ADDRESS,
    REF_CHECKED, IMMIGRATION, YEAR_BORN, SEX, DISABLED, DEPUTY,
    HEX_SIDES, SHARED, SQFT1, SQFT2, WEALTH_M,
    CHILD1, CHILD2, CHILD3, CHILD4, CHILD5,
    MARRIAGE_DATE, MORT_DATE, TAXES_OWED, NET_TAX,
    BALANCING_MULTIPLIER_ROW, BALANCING_MULTIPLIER_COL,
    MORT_ASSIST_ROW, MORT_ASSIST_COL,
    CHARITY_BCH, CHARITY_NAME, CHARITY_ID,
    CHARITY_RATE_ROW, CHARITY_RATE_COL, CHARITY_BUDGET_BASE_COL,
    EMP_RES_NUM, EMP_LAST, EMP_FIRST, EMP_POSITION, EMP_SALARY, EMP_ACTIVE,
)

EXCEL_FILE   = os.path.join(os.path.dirname(__file__), "Ark_Database_v6-1.xlsx")
PROJECTS_DB  = os.path.join(os.path.dirname(__file__), "public_projects.db")
PAYMENTS_DB  = os.path.join(os.path.dirname(__file__), "hexarchy.db")
DRY_RUN      = "--apply" not in sys.argv

# ── Email config ──────────────────────────────────────────────────────────────
EMAIL_FROM    = "ark@arkology.org"
EMAIL_TO      = "admin@arkology.org"
SMTP_HOST     = "smtp.gmail.com"
SMTP_PORT     = 587
SMTP_USER     = ""          # set to enable email
SMTP_PASSWORD = ""
# ─────────────────────────────────────────────────────────────────────────────

BCH_SYSTEM_ADDRESS = "bitcoincash:qqvvwjw8rns37te6r4a0jzvtu86s3kx6lsykymqj5k"
ARK_TOTAL_SQFT    = 32270
ARK_INTEREST_RATE = 0.07   # 7% annual (matches server.py)

try:
    import openpyxl
    from openpyxl.styles import Font
except ImportError:
    print("[ERROR] openpyxl not installed."); input("Press Enter..."); sys.exit(1)

_UBI       = {3:360,4:480,5:600,6:720,7:840,8:960,9:1080,10:1200,
              11:1320,12:1440,13:1560,14:1680,15:1800}
_CHILD_TAX = {0:0,1:30,2:120,3:360,4:720,5:1200,
              6:1800,7:2520,8:3360,9:4320,10:5400}
SUNSHINE_RATE = 600; DEPUTY_PAY = 480; DISABILITY_PA = 1200

def excel_round(x, d=0):
    f = 10**d
    return math.floor(abs(x)*f + 0.5) * math.copysign(1, x) / f

def as_date(v):
    if isinstance(v, datetime.datetime): return v.date()
    if isinstance(v, datetime.date):     return v
    return None

def calc_ubi(age):
    if age < 15: return 0
    key = int(excel_round((age-2)/5)); key = max(3, min(15, key))
    return _UBI.get(key, 0)

def compute_n(vals, charity_rate, bh96, today):
    yr  = int(vals.get("year_born") or 1990)
    sex = str(vals.get("sex") or "M")
    dis = bool(vals.get("disabled")); dep = bool(vals.get("deputy"))
    s1  = float(vals.get("sqft1") or 0); s2 = float(vals.get("sqft2") or 0)
    sd  = int(vals.get("hex_sides") or 0); sh = int(vals.get("shared") or 1)
    wm  = float(vals.get("wealth_m") or 0)
    marr = as_date(vals.get("marriage_date")); mort = as_date(vals.get("mort_date"))
    kids = [as_date(vals.get(f"child{i}")) for i in range(1,6)]
    kids = [d for d in kids if d]
    age  = today.year - yr

    ubi        = calc_ubi(age)
    disability = DISABILITY_PA if dis else 0
    deputy_pay = DEPUTY_PAY    if dep else 0

    mat = 0.0
    if sex.upper() in ('W', 'F'):
        for d in kids:
            mo = (today - d).days / 30
            if mo <= 37: mat += 2400 / (mo/6 + 1)
    mat = round(mat, 2)

    marr_bonus = 0.0
    if sex.upper() == 'M' and isinstance(marr, datetime.date):
        mo = (today - marr).days / 180
        if mo < 1:  marr_bonus = 2400.0
        elif mo < 2: marr_bonus = 1200.0

    mort_assist = 0.0
    if isinstance(mort, datetime.date) and today < mort + datetime.timedelta(days=15*365):
        mort_assist = round(bh96, 2)

    nch  = len(kids); ct = _CHILD_TAX.get(min(nch, 10), 0)
    t    = s1 + s2
    if t >= 16000: prop = round(0.22*t, 2)
    elif t > 600:  prop = round(((t-600)**0.8/10000)*t, 2)
    else:          prop = 0.0
    pub  = round(t * 0.0741, 2)
    sun  = round(sd * SUNSHINE_RATE / max(1, sh), 2)
    wt   = 0.0
    if wm >= 1: wt = round(wm*1e6*(math.log10(wm)+1)/100/12, 2)
    charity = round((prop+ct+sun+wt) * charity_rate/100, 2)

    n = round(ubi - ct - sun - prop - wt - charity - pub
              + mort_assist + marr_bonus + mat + disability + deputy_pay, 2)
    return n, {
        "age":age,"ubi":ubi,"mat":mat,"marr":marr_bonus,"mort":mort_assist,
        "dis":disability,"dep":deputy_pay,"prop":prop,"sun":sun,"ct":ct,
        "pub":pub,"wt":wt,"charity":charity,"n":n,
    }

# ── Network helpers ───────────────────────────────────────────────────────────
def get_bch_rate():
    try:
        url = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin-cash&vs_currencies=usd"
        req = urllib.request.Request(url, headers={"User-Agent":"ArkRegistry/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read())
        rate = float(data["bitcoin-cash"]["usd"])
        print(f"  BCH/USD rate : ${rate:,.2f}  (CoinGecko live)"); return rate
    except Exception as e:
        print(f"  [WARN] CoinGecko failed ({e}), using fallback $462"); return 462.0

def get_wallet_balance_bch(address):
    apis = [
        f"https://api.blockchain.info/haskoin-store/bch/address/{address}/balance",
        f"https://bch-chain.api.btc.com/v3/address/{address}",
    ]
    for url in apis:
        try:
            req = urllib.request.Request(url, headers={"User-Agent":"ArkRegistry/1.0","Accept":"application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.loads(r.read())
            if "confirmed" in data:
                return (int(data.get("confirmed",0)) + int(data.get("unconfirmed",0))) / 1e8
            if "data" in data and "balance" in data["data"]:
                return int(data["data"]["balance"]) / 1e8
        except: continue
    raise Exception("All wallet APIs failed")

# ── Excel loaders ─────────────────────────────────────────────────────────────
# Column map built from columns.py — single source of truth
INP = {
    "res_num":RES_NUM,"first_name":FIRST_NAME,"last_name":LAST_NAME,
    "email":EMAIL,"alive":ALIVE,"bch":BCH_ADDRESS,
    "ref_checked":REF_CHECKED,"immigration":IMMIGRATION,
    "year_born":YEAR_BORN,"sex":SEX,"disabled":DISABLED,"deputy":DEPUTY,
    "hex_sides":HEX_SIDES,"shared":SHARED,"sqft1":SQFT1,"sqft2":SQFT2,
    "wealth_m":WEALTH_M,
    "child1":CHILD1,"child2":CHILD2,"child3":CHILD3,"child4":CHILD4,"child5":CHILD5,
    "marriage_date":MARRIAGE_DATE,"mort_date":MORT_DATE,"taxes_owed":TAXES_OWED,
}

def load_employees(wb):
    """Return (total_salary_usd, list_of_employee_dicts)."""
    employees = []; total = 0.0
    try:
        ws_emp = wb["Gov Employees"]; ws_res = wb["Res"]
        res_bch = {}
        for row in ws_res.iter_rows(min_row=2, values_only=True):
            rn  = row[INP["res_num"]-1]; bch = row[INP["bch"]-1]
            if isinstance(rn,(int,float)) and bch and str(bch).strip().startswith("bitcoincash:"):
                res_bch[int(rn)] = str(bch).strip()
        for row in ws_emp.iter_rows(min_row=2, values_only=True):
            emp_num,res_num,last,first,position,salary,date_hired,active = (row+(None,)*8)[:8]
            if not isinstance(salary,(int,float)) or salary <= 0: continue
            if str(active or "").strip().lower() not in ("yes","y","true","1"): continue
            if not isinstance(res_num,(int,float)): continue
            ri = int(res_num); bch = res_bch.get(ri,"")
            total += float(salary)
            name = f"{first or ''} {last or ''}".strip() or f"Res#{ri}"
            employees.append({"name":name,"res_num":ri,"bch":bch,
                               "salary":float(salary),"position":str(position or "")})
    except Exception as e:
        print(f"  [WARN] Gov Employees sheet: {e}")
    return total, employees

def load_charities(wb):
    """Return (total_budget_usd, list_of_charity_dicts)."""
    charities = []; total = 0.0
    try:
        ws = wb["Charity"]; year = datetime.date.today().year
        budget_col = CHARITY_BUDGET_BASE_COL + (year - 2025)
        for r in range(2, ws.max_row+1):
            cid  = ws.cell(r, CHARITY_ID).value; name = ws.cell(r, CHARITY_NAME).value
            bch  = str(ws.cell(r, CHARITY_BCH).value or "").strip()
            budget = ws.cell(r, budget_col).value
            if not cid or not name: continue
            if not bch.startswith("bitcoincash:"): continue
            if not isinstance(budget,(int,float)) or budget <= 0: continue
            total += float(budget)
            charities.append({"name":str(name),"bch":bch,"budget":float(budget)})
    except Exception as e:
        print(f"  [WARN] Charity sheet: {e}")
    return total, charities

def load_large_projects():
    """
    Load active large public projects from public_projects.db.
    Returns list of dicts: id, title, total_cost, bch_address, monthly_total, monthly_sqft.
    Large project payments are SEPARATE from the main wallet — each has its own BCH address.
    """
    if not os.path.exists(PROJECTS_DB):
        print("  [INFO] public_projects.db not found — large projects skipped.")
        return []
    projects = []
    try:
        conn = sqlite3.connect(PROJECTS_DB)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, title, total_cost, bch_address FROM public_projects ORDER BY id"
        ).fetchall()
        conn.close()
        for row in rows:
            tc = float(row["total_cost"] or 0)
            if tc <= 0: continue
            monthly_total = round(tc * ARK_INTEREST_RATE / 12, 2)
            monthly_sqft  = round(monthly_total / ARK_TOTAL_SQFT, 6) if ARK_TOTAL_SQFT else 0
            projects.append({
                "id":            row["id"],
                "title":         row["title"] or f"Project #{row['id']}",
                "total_cost":    tc,
                "bch_address":   str(row["bch_address"] or "").strip(),
                "monthly_total": monthly_total,
                "monthly_sqft":  monthly_sqft,
            })
    except Exception as e:
        print(f"  [WARN] large projects DB: {e}")
    return projects

# ── Email ─────────────────────────────────────────────────────────────────────
def send_email(subject, body):
    if not SMTP_USER or not SMTP_PASSWORD:
        print("  [EMAIL] SMTP not configured — skipping.")
        print("  Set SMTP_USER / SMTP_PASSWORD at top of monthly_tasks.py")
        return
    try:
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        msg = MIMEMultipart(); msg["From"] = EMAIL_FROM
        msg["To"] = EMAIL_TO; msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain"))
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as s:
            s.starttls(); s.login(SMTP_USER, SMTP_PASSWORD); s.send_message(msg)
        print(f"  [EMAIL] Report sent to {EMAIL_TO}")
    except Exception as e:
        print(f"  [EMAIL] Failed: {e}")

# ═════════════════════════════════════════════════════════════════════════════
def main():
    today = datetime.date.today()
    print(f"\n{'='*65}")
    print(f"  ARK AUTOMATED PAYMENTS WORKFLOW — {today.strftime('%B %d, %Y')}")
    print(f"  Mode: {'DRY RUN (preview only)' if DRY_RUN else '*** APPLYING CHANGES ***'}")
    print(f"{'='*65}\n")

    if not os.path.exists(EXCEL_FILE):
        print(f"[ERROR] File not found: {EXCEL_FILE}")
        input("Press Enter..."); return

    # ── Payment run lock check ────────────────────────────────────────────────
    pconn = sqlite3.connect(PAYMENTS_DB); pconn.row_factory = sqlite3.Row
    existing = pconn.execute(
        "SELECT * FROM payment_runs WHERE run_year=? AND run_month=?",
        (today.year, today.month)
    ).fetchone()
    if existing and not DRY_RUN:
        completed = existing["completed_at"] or "in progress"
        print(f"  ⚠  LOCK: A payment run already exists for {today.strftime('%B %Y')}.")
        print(f"     Status: {existing['run_mode']}  |  Completed: {completed}")
        print(f"     Multiplier: {existing['multiplier']}  |  Total: ${existing['total_out_usd']:,.2f}")
        print()
        override = input("  Type OVERRIDE to force a second run (DANGER — may double-pay): ").strip()
        if override != "OVERRIDE":
            print("  Aborted — safe."); input("Press Enter..."); pconn.close(); return
    if not DRY_RUN:
        pconn.execute(
            "INSERT OR IGNORE INTO payment_runs (run_year,run_month,multiplier,total_out_usd,bch_rate,wallet_bch,recipient_count,run_mode,started_at) VALUES (?,?,0,0,0,0,0,'apply',datetime('now'))",
            (today.year, today.month)
        )
        pconn.commit()
        run_id = pconn.execute(
            "SELECT id FROM payment_runs WHERE run_year=? AND run_month=?",
            (today.year, today.month)
        ).fetchone()["id"]
    else:
        run_id = None

    wb  = openpyxl.load_workbook(EXCEL_FILE, data_only=True)
    ws  = wb["Res"]

    try: bh96 = float(ws.cell(MORT_ASSIST_ROW, MORT_ASSIST_COL).value or 1081.14)
    except: bh96 = 1081.14

    try:
        charity_rate_raw = float(wb["Charity"].cell(CHARITY_RATE_ROW, CHARITY_RATE_COL).value or 11.1111)
        ws_ch = wb["Charity"]
        has_bch = any(
            str(ws_ch.cell(r,7).value or "").strip().startswith("bitcoincash:")
            for r in range(2, ws_ch.max_row+1)
        )
        charity_rate = charity_rate_raw if has_bch else 0.0
        if not has_bch:
            print("  [INFO] No charities with BCH address — charity rate set to 0%")
    except: charity_rate = 11.1111

    # ─────────────────────────────────────────────────────────────────────────
    # STEP 1 — Employee Salaries (paid first; subtracted from wallet before multiplier)
    # ─────────────────────────────────────────────────────────────────────────
    print("  ── STEP 1 — Employee Salaries (paid first) ─────────────────────")
    emp_total_usd, employees = load_employees(wb)
    for e in employees:
        bch_tag = "✓ BCH" if e["bch"].startswith("bitcoincash:") else "✗ NO BCH"
        print(f"  {e['position'] or 'Staff':<20} #{e['res_num']:<4} "
              f"{e['name']:<22} ${e['salary']:>8,.2f}/mo  {bch_tag}")
    if not employees:
        print("  (no active employees on record)")
    print(f"  Total salary outflow : ${emp_total_usd:,.2f}/mo\n")

    # ─────────────────────────────────────────────────────────────────────────
    # STEP 2 — Balancing Multiplier
    # Formula: (BCH wallet balance − employee salaries) / (UBI + Benefits + Charities)
    # ─────────────────────────────────────────────────────────────────────────
    print("  ── STEP 2 — Balancing Multiplier ───────────────────────────────")

    bch_rate = get_bch_rate()
    wallet_bch = 0.0; wallet_ok = False
    try:
        wallet_bch = get_wallet_balance_bch(BCH_SYSTEM_ADDRESS)
        print(f"  Wallet balance : {wallet_bch:.5f} BCH  (${wallet_bch*bch_rate:,.2f})")
        wallet_ok = True
    except Exception as e:
        print(f"  [WARN] Wallet fetch failed: {e}")
        try:
            raw = input("  Enter wallet BCH balance manually (or 0 to abort): ").strip()
            wallet_bch = float(raw or 0)
            if wallet_bch > 0:
                wallet_ok = True
            else:
                print("  Aborting — no wallet balance."); input("Press Enter..."); return
        except:
            input("Press Enter..."); return

    wallet_usd = wallet_bch * bch_rate

    # Read all residents
    residents = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        rn = row[INP["res_num"]-1]
        if not isinstance(rn,(int,float)): continue
        if row[INP["alive"]-1] != 1: continue
        if row[INP["ref_checked"]-1] != 1: continue
        if row[INP["immigration"]-1] != 1: continue
        vals = {k: row[c-1] for k,c in INP.items()}
        n, bd = compute_n(vals, charity_rate, bh96, today)
        bch  = str(vals.get("bch") or "").strip()
        sqft = float(vals.get("sqft1") or 0) + float(vals.get("sqft2") or 0)
        residents.append({
            "res_id":  int(rn),
            "name":    f"{vals.get('first_name') or ''} {vals.get('last_name') or ''}".strip(),
            "email":   str(vals.get("email") or "").strip(),
            "bch":     bch,
            "has_bch": bch.startswith("bitcoincash:"),
            "n": n, "bd": bd, "sqft": sqft,
            "taxes_owed_now": float(vals.get("taxes_owed") or 0)
                if isinstance(vals.get("taxes_owed"),(int,float)) else 0.0,
        })

    if not residents:
        print("[WARN] No active residents found."); input("Press Enter..."); return

    charity_total_usd, charities = load_charities(wb)
    wb.close()
    large_projects = load_large_projects()

    for r in residents:
        r['benefits'], r['taxes'] = breakdown_totals(r['bd'])
    sum_pos_n = sum(r['benefits'] for r in residents)

    # Multiplier = (wallet − salaries) / (UBI+benefits + charities)
    numer = wallet_usd - emp_total_usd
    denom = sum_pos_n + charity_total_usd

    multiplier = solve_multiplier([(r['benefits'],r['taxes']) for r in residents],
                                  numer, [c['budget'] for c in charities])
    for r in residents:
        r['adjusted'] = adjusted_balance(r['benefits'],r['taxes'],multiplier)
    ubi_rows = [r for r in residents if r['adjusted'] > 0]
    owing_rows = [r for r in residents if r['adjusted'] < 0]

    print('\n  Formula : benefits × multiplier − full taxes; fit positive payouts and scaled charities to cash after salaries')
    print(f"  Numer   : ${wallet_usd:>10,.2f} − ${emp_total_usd:>8,.2f} = ${numer:>10,.2f}")
    print(f"  Denom   : ${sum_pos_n:>10,.2f} (UBI/benefits) + ${charity_total_usd:>8,.2f} (charities) = ${denom:>10,.2f}")
    print(f"  Balancing Multiplier = {multiplier:.6f}  ({multiplier*100:.2f}%)")
    if multiplier < 1.0:
        print(f"  → Payments scaled to {multiplier*100:.1f}% of full entitlement this month")
    else:
        print(f"  → Full payments — wallet covers all obligations")
    print()

    # ─────────────────────────────────────────────────────────────────────────
    # STEP 3 — Benefits × multiplier, then subtract taxes per resident
    # ─────────────────────────────────────────────────────────────────────────
    print("  ── STEP 3 — UBI + Benefits Payments ────────────────────────────")
    ubi_total = 0.0
    for r in ubi_rows:
        pay     = r['adjusted']
        pay_bch = pay / bch_rate
        ubi_total += pay
        tag = "✓" if r["has_bch"] else "✗ no BCH"
        print(f"  #{r['res_id']:<4} {r['name']:<22} N=${r['n']:>8.2f} → ${pay:>8.2f}  "
              f"({pay_bch:.5f} BCH)  {tag}")
    print(f"  Total UBI + benefits : ${ubi_total:,.2f}  ({ubi_total/bch_rate:.5f} BCH)\n")

    # ─────────────────────────────────────────────────────────────────────────
    # STEP 4 — Charities: Multiplier × charity budget
    # ─────────────────────────────────────────────────────────────────────────
    print("  ── STEP 4 — Charity Payments ────────────────────────────────────")
    charity_out = 0.0
    for c in charities:
        pay     = round(c["budget"] * multiplier, 2)
        pay_bch = pay / bch_rate
        charity_out += pay
        addr = c["bch"][12:20]+"..." if c["bch"] else "no BCH"
        print(f"  {c['name']:<30} budget=${c['budget']:>8,.2f} → ${pay:>8.2f}  "
              f"({pay_bch:.5f} BCH)  {addr}")
    if not charities:
        print("  (no charities with BCH addresses)")
    print(f"  Total charities      : ${charity_out:,.2f}  ({charity_out/bch_rate:.5f} BCH)\n")

    # ─────────────────────────────────────────────────────────────────────────
    # STEP 5 — Large Public Projects: separate, must be collected
    # Each project has its own BCH address → "Tax Owed to Separate BCH account"
    # ─────────────────────────────────────────────────────────────────────────
    print("  ── STEP 5 — Large Public Projects ──────────────────────────────")
    print("  (Separate from main wallet — each project collects its own BCH)")
    print()
    proj_rows = []; total_proj_owed = 0.0
    for proj in large_projects:
        month_total = 0.0; per_res = []
        for r in residents:
            if r["sqft"] <= 0: continue
            owed = round(r["sqft"] * proj["monthly_sqft"], 2)
            if owed <= 0: continue
            month_total += owed
            per_res.append({"res_id":r["res_id"],"name":r["name"],"sqft":r["sqft"],"owed":owed})
        total_proj_owed += month_total
        addr = proj["bch_address"] or "(NO BCH ADDRESS SET — edit project to add one)"
        print(f"  {proj['title']}")
        print(f"    Total cost   : ${proj['total_cost']:,.2f}  |  Monthly : ${proj['monthly_total']:,.2f}")
        print(f"    BCH address  : {addr}")
        print(f"    Owed by residents this month : ${month_total:,.2f}")
        for pr in per_res:
            print(f"      #{pr['res_id']:<4} {pr['name']:<22} {pr['sqft']:>6.0f} sq-ft  owes ${pr['owed']:>8.2f}")
        proj_rows.append({"proj":proj,"per_res":per_res,"month_total":month_total})
        print()
    if not large_projects:
        print("  (no active large public projects)\n")
    print(f"  Total project obligations this month : ${total_proj_owed:,.2f}")
    print(f"  → Tax owed to each project's separate BCH account\n")

    # ── Tax accruals (negative-N residents owe community) ────────────────────
    print("  ── Community Tax Accruals ───────────────────────────────────────")
    for r in owing_rows:
        new_owed = r["taxes_owed_now"] + abs(r["adjusted"])
        print(f"  #{r['res_id']:<4} {r['name']:<22} owes ${abs(r['adjusted']):>8.2f}/mo  "
              f"total accrued ${new_owed:,.2f}")
    if not owing_rows:
        print("  (no tax-owing residents this month)")
    print()

    # ── Budget summary ────────────────────────────────────────────────────────
    total_out_usd = ubi_total + charity_out + emp_total_usd
    total_out_bch = total_out_usd / bch_rate
    remaining_bch = wallet_bch - total_out_bch
    remaining_usd = remaining_bch * bch_rate
    print("  ── Budget Summary ───────────────────────────────────────────────")
    print(f"  Wallet balance             : {wallet_bch:.5f} BCH  (${wallet_usd:,.2f})")
    print(f"  STEP 1  Employee salaries  : −${emp_total_usd:>9,.2f}")
    print(f"  STEP 3  UBI + benefits     : −${ubi_total:>9,.2f}")
    print(f"  STEP 4  Charities          : −${charity_out:>9,.2f}")
    print(f"  ──────────────────────────────────────────────────────")
    print(f"  Total outflow              : −${total_out_usd:>9,.2f}  ({total_out_bch:.5f} BCH)")
    print(f"  Remaining (estimated)      :  ${remaining_usd:>9,.2f}  ({remaining_bch:.5f} BCH)")
    print(f"  Balancing Multiplier       :  {multiplier:.6f}  ({multiplier*100:.2f}%)")
    print(f"  STEP 5  Projects (separate):  ${total_proj_owed:>9,.2f}  (each project's own BCH wallet)")
    print()

    if DRY_RUN:
        print("  *** DRY RUN — nothing written ***")
        print("  Run:  python monthly_tasks.py --apply")
        pconn.close()
        input("\nPress Enter to close..."); return

    # ── Write changes to Excel ────────────────────────────────────────────────
    wb2 = openpyxl.load_workbook(EXCEL_FILE)
    ws2 = wb2["Res"]

    # Write new balancing multiplier into A19 (used by send_ubi.py)
    ws2.cell(BALANCING_MULTIPLIER_ROW, BALANCING_MULTIPLIER_COL).value = multiplier
    ws2.cell(BALANCING_MULTIPLIER_ROW, BALANCING_MULTIPLIER_COL).font  = Font(name="Arial", size=10)

    # Ensure "Taxes Owed" header in col TAXES_OWED
    if ws2.cell(1, TAXES_OWED).value is None:
        ws2.cell(1, TAXES_OWED).value = "Taxes Owed"
        ws2.cell(1, TAXES_OWED).font  = Font(name="Arial", size=10, bold=True)

    # Accrue taxes for negative-N residents
    owed_map = {r["res_id"]: r for r in owing_rows}
    for row2 in ws2.iter_rows(min_row=2):
        rn = row2[INP["res_num"]-1].value
        if not isinstance(rn,(int,float)): continue
        idx = row2[0].row
        ws2.cell(idx,13).value = f'=((O{idx}+AP{idx}+AH{idx}+AA{idx}+X{idx}*$BK$2+AT{idx}*$BJ$2)*$A$19-S{idx}-T{idx}-R{idx}-U{idx}-Q{idx}-AK{idx})*P{idx}'
        if int(rn) not in owed_map: continue
        r   = owed_map[int(rn)]
        cur = float(row2[TAXES_OWED-1].value or 0)
        c   = row2[TAXES_OWED-1]
        c.value = round(cur + abs(r["adjusted"]), 2)
        c.font  = Font(name="Arial", size=10); c.number_format = '#,##0.00'

    try:
        wb2.save(EXCEL_FILE)
        print(f"  [OK] Balancing Multiplier (A19) → {multiplier:.6f}")
        print(f"  [OK] Taxes Owed updated for {len(owing_rows)} residents.")
    except PermissionError:
        print("[ERROR] Close Excel first."); input("Press Enter..."); return

    # ── Write payment audit trail ─────────────────────────────────────────────
    now_iso = datetime.datetime.now().isoformat()
    line_items = []
    for e in employees:
        line_items.append((run_id, "employee", e["res_num"], e["name"],
                           e["bch"], e["salary"], round(e["salary"]/bch_rate,5), "pending", now_iso))
    for r in ubi_rows:
        pay = r['adjusted']
        line_items.append((run_id, "resident", r["res_id"], r["name"],
                           r["bch"], pay, round(pay/bch_rate,5), "pending", now_iso))
    for c in charities:
        pay = round(c["budget"] * multiplier, 2)
        line_items.append((run_id, "charity", None, c["name"],
                           c["bch"], pay, round(pay/bch_rate,5), "pending", now_iso))
    pconn.executemany(
        "INSERT INTO payment_line_items (run_id,recipient_type,res_id,name,bch_address,amount_usd,amount_bch,status,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        line_items
    )
    pconn.execute(
        "UPDATE payment_runs SET multiplier=?,total_out_usd=?,bch_rate=?,wallet_bch=?,recipient_count=?,completed_at=datetime('now') WHERE id=?",
        (multiplier, total_out_usd, bch_rate, wallet_bch, len(line_items), run_id)
    )
    pconn.commit(); pconn.close()
    print(f"  [OK] Payment audit trail: {len(line_items)} line items written to hexarchy.db")

    # ── Write per-resident project accruals to public_projects.db ────────────
    if proj_rows:
        try:
            import sqlite3 as _psq
            pdb = _psq.connect(PROJECTS_DB)
            pdb.row_factory = _psq.Row
            # Ensure table exists
            pdb.execute("""CREATE TABLE IF NOT EXISTS project_accruals (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL,
                res_id     INTEGER NOT NULL,
                run_year   INTEGER NOT NULL,
                run_month  INTEGER NOT NULL,
                amount_usd REAL    NOT NULL DEFAULT 0,
                cleared    INTEGER NOT NULL DEFAULT 0,
                created_at TEXT    DEFAULT (datetime('now')),
                UNIQUE(project_id, res_id, run_year, run_month))""")
            accrual_count = 0
            for pr_row in proj_rows:
                proj_id = pr_row["proj"]["id"]
                for pr in pr_row["per_res"]:
                    pdb.execute("""INSERT INTO project_accruals
                        (project_id, res_id, run_year, run_month, amount_usd)
                        VALUES (?,?,?,?,?)
                        ON CONFLICT(project_id,res_id,run_year,run_month)
                        DO UPDATE SET amount_usd=excluded.amount_usd""",
                        (proj_id, pr["res_id"], today.year, today.month, pr["owed"]))
                    accrual_count += 1
            pdb.commit(); pdb.close()
            print(f"  [OK] Project accruals: {accrual_count} resident×project entries written to public_projects.db")
        except Exception as e:
            print(f"  [WARN] Could not write project accruals: {e}")

    # ── Email report ──────────────────────────────────────────────────────────
    now = datetime.datetime.now(); ts = now.strftime('%B %d, %Y %H:%M')
    lines = [
        "ARK COMMUNITY — AUTOMATED PAYMENTS WORKFLOW REPORT",
        "="*55,
        f"Date                : {ts}",
        f"Period              : {today.strftime('%B %Y')}",
        f"BCH/USD Rate        : ${bch_rate:,.2f}",
        f"Wallet Balance      : {wallet_bch:.5f} BCH  (${wallet_usd:,.2f})",
        "",
        "STEP 1 — EMPLOYEE SALARIES (paid first, fixed)",
        "-"*50,
    ]
    for e in employees:
        lines.append(f"  #{e['res_num']:<4} {e['name']:<24} ${e['salary']:>8,.2f}/mo")
    lines.append(f"  TOTAL: ${emp_total_usd:,.2f}")
    lines += [
        "",
        "STEP 2 — BALANCING MULTIPLIER",
        "-"*50,
        f"  Benefits × multiplier − taxes; positive payouts + scaled charities fit ${max(0,numer):,.2f}",
        f"  = {multiplier:.6f}  ({multiplier*100:.2f}%)",
        "",
        f"STEP 3 — UBI + BENEFITS  ({len(ubi_rows)} residents)",
        "-"*60,
        f"{'Res#':<6}{'Name':<22}{'N':>10}{'Payment':>10}  Breakdown",
        "-"*60,
    ]
    for r in ubi_rows:
        pay = r['adjusted']; bd = r["bd"]
        lines.append(f"#{r['res_id']:<5}{r['name']:<22}${r['n']:>9,.2f} ${pay:>9,.2f}")
        lines.append(f"      UBI=${bd['ubi']} Mat=${bd['mat']:.0f} Marr=${bd['marr']:.0f} Mort=${bd['mort']:.0f} Dep={bd['dep']:.0f} Dis={bd['dis']:.0f}")
        lines.append(f"      -Prop=${bd['prop']:.0f} -Sun=${bd['sun']:.0f} -Child=${bd['ct']:.0f} -Pub=${bd['pub']:.0f} -Wealth=${bd['wt']:.0f} -Charity=${bd['charity']:.0f}")
        lines.append("")
    lines.append(f"  TOTAL UBI PAYOUT: ${ubi_total:,.2f}")
    lines += ["", f"STEP 4 — CHARITIES  ({len(charities)} charities)", "-"*50]
    for c in charities:
        pay = round(c["budget"] * multiplier, 2)
        lines.append(f"  {c['name']:<30} budget=${c['budget']:>8,.2f}  pay=${pay:>8,.2f}")
    lines.append(f"  TOTAL CHARITY: ${charity_out:,.2f}")
    lines += ["", "STEP 5 — LARGE PUBLIC PROJECTS (separate BCH — must be collected)", "-"*60]
    for pr_row in proj_rows:
        proj = pr_row["proj"]
        lines.append(f"  Project: {proj['title']}")
        lines.append(f"    BCH address  : {proj['bch_address'] or '(NOT SET)'}")
        lines.append(f"    Monthly owed : ${pr_row['month_total']:,.2f}")
        for pr in pr_row["per_res"]:
            lines.append(f"    #{pr['res_id']:<4} {pr['name']:<22} ${pr['owed']:,.2f}")
    lines.append(f"  TOTAL PROJECT OBLIGATIONS: ${total_proj_owed:,.2f}")
    lines += ["", f"COMMUNITY TAX ACCRUALS  ({len(owing_rows)} residents)", "-"*50]
    for r in owing_rows:
        new_owed = r["taxes_owed_now"] + abs(r["adjusted"])
        lines.append(f"#{r['res_id']:<5}{r['name']:<22}  owes ${abs(r['adjusted']):,.2f}/mo  total: ${new_owed:,.2f}")
    lines += [
        "", "BUDGET SUMMARY", "-"*40,
        f"  Total main outflow : ${total_out_usd:,.2f}  ({total_out_bch:.5f} BCH)",
        f"  Remaining (est.)   : ${remaining_usd:,.2f}  ({remaining_bch:.5f} BCH)",
        f"  Multiplier (A19)   : {multiplier:.6f}",
        f"  Project obligations: ${total_proj_owed:,.2f}  (separate BCH wallets)",
        "", "-- Ark Admin System --",
    ]
    body = "\n".join(lines)
    print(body)
    subject = (f"Ark {today.strftime('%b %Y')} — "
               f"Multiplier={multiplier:.4f} ({multiplier*100:.1f}%) | "
               f"Out=${total_out_usd:,.0f} | Remain=${remaining_usd:,.0f}")
    send_email(subject, body)
    input("\nPress Enter to close...")

if __name__ == "__main__":
    main()
