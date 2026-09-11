"""
columns.py — Single source of truth for Ark_Database_v6-1.xlsx column indices.

All values are 1-based (matching Excel's column numbering).
To use in openpyxl values_only rows (0-based), subtract 1:
    row[RES_NUM - 1]

To use in openpyxl cell() calls (1-based), use directly:
    ws.cell(row, RES_NUM).value
"""

# ── Res sheet ─────────────────────────────────────────────────────────────────
RES_NUM          = 2    # B  — Resident number
EMAIL            = 4    # D
LAST_NAME        = 5    # E
FIRST_NAME       = 6    # F
YEAR_BORN        = 8    # H
SEX              = 11   # K
ALIVE            = 16   # P  — 1 = alive, anything else = skip
HEX_SIDES        = 25   # Y
SHARED           = 26   # Z
CHILD1           = 29   # AC
CHILD2           = 30   # AD
CHILD3           = 31   # AE
CHILD4           = 32   # AF
CHILD5           = 33   # AG
MARRIAGE_DATE    = 36   # AJ
SQFT1            = 39   # AM
SQFT2            = 40   # AN
MORT_DATE        = 44   # AR
DEPUTY           = 46   # AT
WEALTH_M         = 49   # AW
BCH_ADDRESS      = 50   # AX  — resident's personal BCH wallet address
NET_TAX          = 14   # N   — computed net tax / UBI entitlement (pre-multiplier)
DISABLED         = 24   # X
REF_CHECKED      = 96   # CT  — 1 = references verified
IMMIGRATION      = 100  # CX  — 1 = immigration interview passed
TAXES_OWED       = 97   # CU  — accrued taxes owed to community

# ── Special cells (not columns — use ws.cell(row, col)) ──────────────────────
BALANCING_MULTIPLIER_ROW = 19   # A19 — written monthly by monthly_tasks.py
BALANCING_MULTIPLIER_COL = 1

MORT_ASSIST_ROW  = 96   # BH96 — mortgage assistance base amount
MORT_ASSIST_COL  = 60

# ── Charity sheet ─────────────────────────────────────────────────────────────
CHARITY_ID       = 2    # B
CHARITY_NAME     = 3    # C
CHARITY_BCH      = 7    # G
CHARITY_RATE_ROW = 6    # row 6
CHARITY_RATE_COL = 23   # W — charity tax rate %
CHARITY_BUDGET_BASE_COL = 16  # P — 2025 budget; add (year-2025) for current year

# ── Gov Employees sheet ───────────────────────────────────────────────────────
EMP_NUM          = 1    # A
EMP_RES_NUM      = 2    # B
EMP_LAST         = 3    # C
EMP_FIRST        = 4    # D
EMP_POSITION     = 5    # E
EMP_SALARY       = 6    # F
EMP_DATE_HIRED   = 7    # G
EMP_ACTIVE       = 8    # H  — "yes"/"y"/"true"/"1" = active
