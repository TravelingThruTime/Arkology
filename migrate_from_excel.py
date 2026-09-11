"""
migrate_from_excel.py  —  Phase 1 of the Excel → SQLite migration.

Reads Ark_Database_v6-1.xlsx and writes to residents.db.
SAFE: read-only access to Excel. Never modifies the spreadsheet.

Tables created:
  residents       — main Res sheet (all columns)
  gov_employees   — Gov Employees sheet
  budget_history  — Budget History sheet
"""
import os, sys, sqlite3, openpyxl, calendar as _cal

BASE   = os.path.dirname(os.path.abspath(__file__))
EXCEL  = os.path.join(BASE, "Ark_Database_v6-1.xlsx")
RES_DB = os.path.join(BASE, "residents.db")

# ── helpers ───────────────────────────────────────────────────────────────────
def _f(row, col):
    """Get float from 1-based column index, 0.0 on missing/bad."""
    v = row[col-1] if len(row) >= col else None
    try: return float(v or 0)
    except: return 0.0

def _i(row, col):
    v = row[col-1] if len(row) >= col else None
    try: return int(float(v or 0))
    except: return 0

def _s(row, col):
    v = row[col-1] if len(row) >= col else None
    return str(v or "").strip()

def _alive(row, col):
    v = row[col-1] if len(row) >= col else None
    return 0 if v in (0, None, "", "No", "no", "NO", 0.0) else 1


# ── schema ────────────────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS residents (
    res_num              INTEGER PRIMARY KEY,
    password             TEXT    DEFAULT "",
    email                TEXT    DEFAULT "",
    last_name            TEXT    DEFAULT "",
    first_name           TEXT    DEFAULT "",
    address              TEXT    DEFAULT "",
    year_born            INTEGER DEFAULT 0,
    year                 INTEGER DEFAULT 0,
    census               TEXT    DEFAULT "",
    sex                  TEXT    DEFAULT "",
    age                  INTEGER DEFAULT 0,
    payment_ubi          REAL    DEFAULT 0,
    net_tax              REAL    DEFAULT 0,
    age_ubi              REAL    DEFAULT 0,
    alive                INTEGER DEFAULT 1,
    charity_tax          REAL    DEFAULT 0,
    property_tax         REAL    DEFAULT 0,
    child_tax            REAL    DEFAULT 0,
    sunlight_tax         REAL    DEFAULT 0,
    wealth_tax_amount    REAL    DEFAULT 0,
    hex_sides            INTEGER DEFAULT 0,
    shared               INTEGER DEFAULT 0,
    child1               INTEGER DEFAULT 0,
    child2               INTEGER DEFAULT 0,
    child3               INTEGER DEFAULT 0,
    child4               INTEGER DEFAULT 0,
    child5               INTEGER DEFAULT 0,
    spouse_id            INTEGER DEFAULT 0,
    marriage_date        TEXT    DEFAULT "",
    sqft1                REAL    DEFAULT 0,
    sqft2                REAL    DEFAULT 0,
    mort_date            TEXT    DEFAULT "",
    want_jury_duty       TEXT    DEFAULT "",
    deputy               TEXT    DEFAULT "",
    disabled             INTEGER DEFAULT 0,
    wealth_m             REAL    DEFAULT 0,
    bch_address          TEXT    DEFAULT "",
    phone                TEXT    DEFAULT "",
    ref1                 TEXT    DEFAULT "",
    ref2                 TEXT    DEFAULT "",
    ref_checked          INTEGER DEFAULT 0,
    taxes_owed           REAL    DEFAULT 0,
    last_paid            TEXT    DEFAULT "",
    election_year_voted  TEXT    DEFAULT "",
    immigration_approved INTEGER DEFAULT 0,
    updated_at           TEXT    DEFAULT ""
);

CREATE TABLE IF NOT EXISTS gov_employees (
    emp_num    INTEGER PRIMARY KEY,
    res_num    INTEGER DEFAULT 0,
    last_name  TEXT    DEFAULT "",
    first_name TEXT    DEFAULT "",
    position   TEXT    DEFAULT "",
    salary     REAL    DEFAULT 0,
    date_hired TEXT    DEFAULT "",
    active     TEXT    DEFAULT "Yes",
    hexarchy   TEXT    DEFAULT "No",
    updated_at TEXT    DEFAULT ""
);

CREATE TABLE IF NOT EXISTS budget_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    year       INTEGER DEFAULT 0,
    month      INTEGER DEFAULT 0,
    label      TEXT    DEFAULT "",
    multiplier REAL    DEFAULT 0,
    total_usd  REAL    DEFAULT 0,
    citizens   INTEGER DEFAULT 0,
    per_capita REAL    DEFAULT 0,
    updated_at TEXT    DEFAULT ""
);

CREATE INDEX IF NOT EXISTS idx_res_alive ON residents(alive);
CREATE INDEX IF NOT EXISTS idx_res_email ON residents(email);
CREATE INDEX IF NOT EXISTS idx_ge_res    ON gov_employees(res_num);
"""


def migrate_residents(ws, conn):
    conn.execute("DELETE FROM residents")
    count = 0
    for row in ws.iter_rows(min_row=2, values_only=True):
        rn = row[1]  # col B = Res #
        if not isinstance(rn, (int, float)): continue
        fn = _s(row, 6); ln = _s(row, 5)
        if not fn and not ln: continue  # skip blank rows
        conn.execute("""
            INSERT OR REPLACE INTO residents VALUES (
                ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime("now")
            )""", (
            int(rn),
            _s(row,3),   # password
            _s(row,4),   # email
            ln,          # last_name
            fn,          # first_name
            _s(row,7),   # address
            _i(row,8),   # year_born
            _i(row,9),   # year
            _s(row,10),  # census
            _s(row,11),  # sex
            _i(row,12),  # age
            _f(row,13),  # payment_ubi
            _f(row,14),  # net_tax
            _f(row,15),  # age_ubi
            _alive(row,16), # alive
            _f(row,17),  # charity_tax
            _f(row,18),  # property_tax
            _f(row,19),  # child_tax
            _f(row,20),  # sunlight_tax
            _f(row,21),  # wealth_tax_amount
            _i(row,25),  # hex_sides
            _i(row,26),  # shared
            _i(row,29),  # child1
            _i(row,30),  # child2
            _i(row,31),  # child3
            _i(row,32),  # child4
            _i(row,33),  # child5
            _i(row,35),  # spouse_id
            _s(row,36),  # marriage_date
            _f(row,39),  # sqft1
            _f(row,40),  # sqft2
            _s(row,44),  # mort_date
            _s(row,45),  # want_jury_duty
            _s(row,46),  # deputy
            _i(row,24),  # disabled
            _f(row,49),  # wealth_m
            _s(row,50),  # bch_address
            _s(row,93),  # phone
            _s(row,94),  # ref1
            _s(row,95),  # ref2
            _i(row,96),  # ref_checked
            _f(row,97),  # taxes_owed
            _s(row,98),  # last_paid
            _s(row,99),  # election_year_voted
            _i(row,100), # immigration_approved
        ))
        count += 1
    conn.commit()
    print(f"    residents:     {count} rows")
    return count


def migrate_gov_employees(ws, conn):
    conn.execute("DELETE FROM gov_employees")
    count = 0
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not isinstance(row[0], (int, float)): continue
        conn.execute("""
            INSERT OR REPLACE INTO gov_employees
            (emp_num,res_num,last_name,first_name,position,salary,date_hired,active,hexarchy)
            VALUES (?,?,?,?,?,?,?,?,?)""", (
            int(row[0]),
            _i(row,2),
            _s(row,3), _s(row,4), _s(row,5),
            _f(row,6),
            _s(row,7), _s(row,8),
            _s(row,9) if len(row) >= 9 else "No",
        ))
        count += 1
    conn.commit()
    print(f"    gov_employees: {count} rows")


def migrate_budget_history(ws, conn):
    conn.execute("DELETE FROM budget_history")
    count = 0
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not isinstance(row[0], (int, float)): continue
        mo_raw = row[1]
        mo = 0
        if isinstance(mo_raw, (int, float)):
            mo = int(mo_raw)
        elif isinstance(mo_raw, str):
            try: mo = list(_cal.month_abbr).index(mo_raw[:3].capitalize())
            except: pass
        conn.execute("""
            INSERT INTO budget_history (year,month,label,multiplier,total_usd,citizens,per_capita)
            VALUES (?,?,?,?,?,?,?)""", (
            int(row[0]), mo, _s(row,3),
            _f(row,4), _f(row,5), _i(row,6), _f(row,7),
        ))
        count += 1
    conn.commit()
    print(f"    budget_history:{count} rows")


def run():
    print("\n  ── migrate_from_excel.py ──────────────────────────")
    if not os.path.exists(EXCEL):
        print(f"  [!] Excel file not found: {EXCEL}")
        sys.exit(1)

    print("  Loading workbook (may take a moment)…")
    wb = openpyxl.load_workbook(EXCEL, data_only=True, read_only=True)
    print(f"  Sheets: {wb.sheetnames}")

    conn = sqlite3.connect(RES_DB)
    conn.executescript(SCHEMA)
    conn.commit()
    print("  Schema ready. Migrating:")

    if "Res"            in wb.sheetnames: migrate_residents(wb["Res"], conn)
    if "Gov Employees"  in wb.sheetnames: migrate_gov_employees(wb["Gov Employees"], conn)
    if "Budget History" in wb.sheetnames: migrate_budget_history(wb["Budget History"], conn)
    if "Bonds"          in wb.sheetnames: migrate_bonds(wb["Bonds"], conn)
    if "Prop"           in wb.sheetnames: migrate_properties(wb["Prop"], conn)

    conn.close()
    kb = os.path.getsize(RES_DB) // 1024
    print(f"\n  Done — residents.db is {kb} KB")
    print("  ────────────────────────────────────────────────────\n")




# Single-value helpers for use outside migrate_residents
def _sv(v): return str(v or '').strip()
def _fv(v):
    try: return float(v or 0)
    except: return 0.0
def _iv(v):
    try: return int(float(v or 0))
    except: return 0

def migrate_bonds(ws, conn):
    conn.execute("DROP TABLE IF EXISTS bonds")
    conn.execute("""CREATE TABLE bonds (
        id INTEGER PRIMARY KEY AUTOINCREMENT, buyer_tag TEXT DEFAULT '',
        serial_num INTEGER DEFAULT 0, amount_k REAL DEFAULT 0,
        rate_pct REAL DEFAULT 0, years INTEGER DEFAULT 0,
        payment_mo REAL DEFAULT 0, interest_mo REAL DEFAULT 0,
        repayment_mo REAL DEFAULT 0, total_interest_pct REAL DEFAULT 0,
        interest_yr REAL DEFAULT 0, date_issued TEXT DEFAULT '',
        date_maturity TEXT DEFAULT '', outstanding INTEGER DEFAULT 1,
        current_debt REAL DEFAULT 0, current_payment REAL DEFAULT 0)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bonds_buyer ON bonds(buyer_tag)")
    count = 0
    for ri in range(2, ws.max_row + 1):
        serial = ws.cell(ri, 2).value; amt_k = ws.cell(ri, 3).value
        if not isinstance(serial,(int,float)) or not isinstance(amt_k,(int,float)): continue
        # Only import rows where col A is a resident tag (e.g. 'Res#42')
        buyer_str = _sv(ws.cell(ri,1).value)
        if not buyer_str.startswith('Res#'): continue
        conn.execute("""INSERT INTO bonds (buyer_tag,serial_num,amount_k,rate_pct,years,
            payment_mo,interest_mo,repayment_mo,total_interest_pct,interest_yr,
            date_issued,date_maturity,outstanding,current_debt,current_payment)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            _sv(ws.cell(ri,1).value), int(serial), _fv(amt_k),
            _fv(ws.cell(ri,4).value), _iv(ws.cell(ri,5).value),
            _fv(ws.cell(ri,6).value), _fv(ws.cell(ri,7).value),
            _fv(ws.cell(ri,8).value), _fv(ws.cell(ri,9).value),
            _fv(ws.cell(ri,10).value), _sv(ws.cell(ri,11).value),
            _sv(ws.cell(ri,12).value),
            1 if ws.cell(ri,13).value not in (0,None,'','No') else 0,
            _fv(ws.cell(ri,14).value), _fv(ws.cell(ri,15).value),
        )); count += 1
    conn.commit(); print(f"    bonds:         {count} rows")


def migrate_properties(ws, conn):
    conn.execute("DROP TABLE IF EXISTS properties")
    conn.execute("""CREATE TABLE properties (
        id INTEGER PRIMARY KEY AUTOINCREMENT, trans_id TEXT DEFAULT '',
        property_num TEXT DEFAULT '', address TEXT DEFAULT '',
        sqft INTEGER DEFAULT 0, amount_k REAL DEFAULT 0,
        date_sold TEXT DEFAULT '', owner_id INTEGER DEFAULT 0,
        last_name TEXT DEFAULT '', first_name TEXT DEFAULT '',
        use_type TEXT DEFAULT '', prop_tax REAL DEFAULT 0)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_prop_owner ON properties(owner_id)")
    count = 0
    for r in range(2, ws.max_row + 1):
        trans = ws.cell(r,2).value; addr = ws.cell(r,4).value
        if not trans and not addr: continue
        conn.execute("""INSERT INTO properties
            (trans_id,property_num,address,sqft,amount_k,date_sold,
             owner_id,last_name,first_name,use_type,prop_tax)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (
            _sv(trans), _sv(ws.cell(r,3).value), _sv(addr),
            _iv(ws.cell(r,5).value), _fv(ws.cell(r,6).value),
            _sv(ws.cell(r,7).value), _iv(ws.cell(r,8).value),
            _sv(ws.cell(r,9).value), _sv(ws.cell(r,10).value),
            _sv(ws.cell(r,11).value), _fv(ws.cell(r,12).value),
        )); count += 1
    conn.commit(); print(f"    properties:    {count} rows")

if __name__ == "__main__":
    run()
