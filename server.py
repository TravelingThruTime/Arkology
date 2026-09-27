"""
Ark Citizen Registration Server  v6.7
Correct column mapping based on original spreadsheet:
  C  (3)  = Password hash (emergency recovery)
  AX (50) = BCH Address
  CN (92) = PIN hash (daily login)
  CO (93) = Own Phone
  CP (94) = Reference 1 (name)
  CQ (95) = Reference 2 (name)
  CR (96) = Ref Checked
  CS (97) = Taxes Owed
  CT (98) = Last Payment Date
  CU (99) = Election Year (most recent election voted)
"""
import os, json, hashlib, datetime, math, re, glob, sqlite3, threading, time as _time, uuid, base64, gzip as _gzip, io, zipfile, socket, ipaddress
import smtplib
from ark_security import hash_password, verify_password, resident_auth, payment_unavailable, retired_endpoint, install_security, SESSION_MARKER
from ark_elections import cast_ballot

# ── SQLite performance: WAL mode + tuned PRAGMAs on every connection ─────────
# Patching connect() once here means all 20+ call sites get these for free.
_sqlite3_connect_orig = sqlite3.connect
def _sqlite3_connect_patched(*args, **kwargs):
    kwargs.setdefault('check_same_thread', False)
    conn = _sqlite3_connect_orig(*args, **kwargs)
    conn.execute("PRAGMA journal_mode=WAL")       # concurrent readers during writes
    conn.execute("PRAGMA synchronous=NORMAL")      # safe + fast (not FULL)
    conn.execute("PRAGMA cache_size=-65536")       # 64 MB page cache per connection
    conn.execute("PRAGMA temp_store=MEMORY")       # temp tables in RAM
    conn.execute("PRAGMA mmap_size=268435456")     # 256 MB memory-mapped I/O
    return conn
sqlite3.connect = _sqlite3_connect_patched
# ─────────────────────────────────────────────────────────────────────────────

# ── Simple in-memory TTL cache ────────────────────────────────────────────────
# Used for hot read-only endpoints (leaderboard, phone book directory).
# Thread-safe: uses a lock. Invalidated automatically when TTL expires,
# and explicitly when a write changes the underlying data.
import time as _cache_time
class _TTLCache:
    def __init__(self): self._store = {}; self._lock = threading.Lock()
    def get(self, key):
        with self._lock:
            entry = self._store.get(key)
            if entry and _cache_time.monotonic() < entry[1]: return entry[0]
            return None
    def set(self, key, value, ttl=30):
        with self._lock: self._store[key] = (value, _cache_time.monotonic() + ttl)
    def invalidate(self, key):
        with self._lock: self._store.pop(key, None)
    def invalidate_prefix(self, prefix):
        with self._lock:
            for k in [k for k in self._store if k.startswith(prefix)]: del self._store[k]
_cache = _TTLCache()
# ─────────────────────────────────────────────────────────────────────────────


from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from flask import Flask, request, jsonify, send_file, send_from_directory, make_response, Response
import io, zipfile as _zipfile
from werkzeug.utils import secure_filename
try:
    import openpyxl
    from openpyxl.styles import Font
except ImportError:
    print("\n[ERROR] openpyxl not found. Run SETUP_FIRST_TIME.bat first.\n"); raise

app = Flask(__name__, static_folder="static", template_folder="templates")
app.config['MAX_CONTENT_LENGTH'] = 150 * 1024 * 1024  # 150 MB for large image/video payloads

# ── Page load timer ───────────────────────────────────────────────────────────
# NOTE: after_request hooks run in REVERSE registration order.
# gzip is registered FIRST so it runs LAST (after timer injects into plain HTML).
import time as _time
@app.before_request
def _start_timer():
    from flask import g as _g
    _g._req_start = _time.monotonic()

@app.before_request
def _log_visit():
    """Log each HTML page request to visitor_log.db."""
    # Only track HTML page loads, not API/static requests
    path = request.path
    if (path.startswith('/api/') or path.startswith('/static/')
            or path.startswith('/sw.') or '.' in path.split('/')[-1]):
        return
    try:
        ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
        if not ip or ip in ('127.0.0.1', '::1'):
            return
        conn = _vis_conn()
        conn.execute("INSERT INTO visits (ip, path, ts, user_agent) VALUES (?,?,datetime('now'),?)",
                     (ip, path, request.headers.get('User-Agent','')[:300]))
        # Upsert session
        sid = request.cookies.get('ark_sid', '')
        if sid:
            conn.execute("""INSERT INTO sessions (session_id, ip, started_at)
                           VALUES (?,?,datetime('now'))
                           ON CONFLICT(session_id) DO NOTHING""", (sid, ip))
        conn.commit()
        conn.close()
    except Exception:
        pass  # never let visit logging break a real request


# ── JSON error handler ────────────────────────────────────────────────────────
# Without this, an unhandled exception in a POST/API route returns Flask's HTML
# error page. The browser's res.json() then throws a parse error, lands in the
# frontend's catch-block, and reports the misleading "Cannot reach server.
# Make sure START_SERVER.bat is running." — even though the server is running.
@app.errorhandler(Exception)
def _json_error_handler(e):
    import traceback as _tb
    from werkzeug.exceptions import HTTPException
    is_http = isinstance(e, HTTPException)
    code = e.code if is_http else 500
    wants_json = (request.is_json
                  or request.path.startswith('/api/')
                  or request.path.startswith('/arena/api/')
                  or 'application/json' in (request.headers.get('Accept') or ''))
    if not is_http:
        _tb.print_exc()
    if not wants_json:
        return e.get_response() if is_http else ("<h1>Internal Server Error</h1>", 500)
    msg = e.description if is_http else "The request could not be completed."
    return jsonify({"success": False, "valid": False, "error": msg}), code


_COMPRESSIBLE = ('text/', 'application/json', 'application/javascript')
@app.after_request
def gzip_response(response):
    if (response.direct_passthrough
            or response.status_code < 200
            or response.status_code >= 300
            or 'Content-Encoding' in response.headers
            or 'gzip' not in request.headers.get('Accept-Encoding', '')):
        return response
    if not any(t in response.content_type for t in _COMPRESSIBLE):
        return response
    data = response.get_data()
    if len(data) < 500:
        return response
    compressed = _gzip.compress(data, compresslevel=6)
    if len(compressed) >= len(data):
        return response
    response.set_data(compressed)
    response.headers['Content-Encoding'] = 'gzip'
    response.headers['Content-Length']   = len(compressed)
    return response

# ── Timer injection — registered SECOND, runs FIRST (before gzip) ─────────────
@app.after_request
def _inject_timer(response):
    if 'text/html' not in response.content_type: return response
    if response.direct_passthrough: return response
    if 'Content-Encoding' in response.headers: return response
    try:
        from flask import g as _g
        server_ms = round((_time.monotonic() - _g._req_start) * 1000, 1)
    except Exception:
        server_ms = 0
    snippet = (
        f'<div id="_pg_timer" style="position:fixed;bottom:10px;right:14px;'
        f'text-align:right;z-index:99999;pointer-events:none;user-select:none;">'
        f'<div style="font-size:10px;color:rgba(200,180,120,0.5);font-family:monospace;letter-spacing:.03em">'
        f'&#9211; server {server_ms}ms</div>'
        f'<div id="_pg_rtt" style="font-size:10px;color:rgba(200,180,120,0.28);font-family:monospace;letter-spacing:.03em">'
        f'&#9201; network —</div>'
        f'</div>\n'
        f'<script>(function(){{'
        f'var r=document.getElementById("_pg_rtt");'
        f'if(!r)return;'
        f'function upd(){{'
        f'  var t=window.performance&&performance.timing;'
        f'  if(!t||!t.responseEnd)return;'
        f'  var rtt=t.responseEnd-t.requestStart;'
        f'  var dom=t.domContentLoadedEventEnd-t.navigationStart;'
        f'  if(rtt>0)r.textContent="\u23F1 "+rtt+"ms network | "+dom+"ms script";'
        f'}}'
        f'if(document.readyState==="complete")upd();'
        f'else window.addEventListener("load",upd);'
        f'}})();</script>'
    )
    data = response.get_data(as_text=True)
    # Insert before the LAST </body> (the real document end). Using the first
    # match can land inside a JS string that itself contains "</body>" (e.g. a
    # print-window builder), which would break the page. rpartition finds the
    # final one.
    if '</body>' in data:
        head, sep, tail = data.rpartition('</body>')
        data = head + snippet + sep + tail
        response.set_data(data)
    return response


# ─────────────────────────────────────────────────────────────────────────────

BASE_DIR    = os.path.dirname(__file__)
BULK_DATA   = os.path.join(BASE_DIR, "Bulk Data")   # all JPG / PNG / MP4 assets live here
os.makedirs(BULK_DATA, exist_ok=True)

def _delete_media_files(media_dir, *fields):
    """Safely remove uploaded media files from a Bulk Data subfolder when the
    owning record (project/school/facility/corp/etc.) is deleted, so files don't
    orphan forever. `fields` may be single filenames, comma-separated lists, or
    JSON arrays (the three shapes used across the app). Only removes plain files
    inside media_dir; never traverses out of it. Never raises."""
    if not media_dir:
        return
    names = []
    for f in fields:
        if not f:
            continue
        s = str(f).strip()
        if not s:
            continue
        # JSON array of names?
        if s.startswith("["):
            try:
                for n in json.loads(s):
                    if n: names.append(str(n))
                continue
            except Exception:
                pass
        # comma-separated or single
        names.extend(part.strip() for part in s.split(",") if part.strip())
    for n in names:
        # Reject anything that isn't a bare filename (no path separators / traversal).
        base = os.path.basename(n)
        if not base or base != n or base in (".", ".."):
            continue
        fp = os.path.join(media_dir, base)
        try:
            if os.path.isfile(fp):
                os.remove(fp)
        except Exception as _e:
            print(f"[media-cleanup] could not remove {base}: {_e}")

EXCEL_FILE  = os.path.join(BASE_DIR, "Ark_Database_v6-1.xlsx")
LOG_DIR     = os.path.join(BASE_DIR, "Update_Information_Logs")
RECEIPT_DIR = os.path.join(BASE_DIR, "Tax_Payment_Receipts")
RES_SHEET   = "Res"
os.makedirs(LOG_DIR,     exist_ok=True)
os.makedirs(RECEIPT_DIR, exist_ok=True)

RESIDENTS_DB  = os.path.join(BASE_DIR, "residents.db")
TAX_PAYMENTS_DB = os.path.join(BASE_DIR, "tax_payments.db")

# ── SQLite residents.db helpers ───────────────────────────────────────────────

def _res_db():
    """Open residents.db; returns None if file not present."""
    if not os.path.exists(RESIDENTS_DB): return None
    conn = sqlite3.connect(RESIDENTS_DB)
    conn.row_factory = sqlite3.Row
    return conn

def _ensure_immigration_interview_col():
    """Ensure residents.db has the tri-state immigration_interview column
    (0=Processing, 1=Passed, 2=Declined). The update path writes it but the
    column was never created, so the write silently failed and the value was
    lost. Idempotent and cheap. Returns True if the column exists afterward."""
    conn = _res_db()
    if not conn: return False
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(residents)")]
        if "immigration_interview" not in cols:
            conn.execute("ALTER TABLE residents ADD COLUMN immigration_interview INTEGER DEFAULT 0")
            # Backfill from the existing approved flag so nothing regresses:
            # approved==1 → Passed(1), otherwise Processing(0).
            conn.execute("UPDATE residents SET immigration_interview=1 WHERE immigration_approved=1")
            conn.commit()
        return True
    except Exception as e:
        print(f"[WARN] _ensure_immigration_interview_col: {e}")
        return False
    finally:
        conn.close()


def _norm_bch(addr):
    """Normalise a BCH address for comparison: trim, lowercase, and drop the
    'bitcoincash:' prefix so 'bitcoincash:qX' and 'qX' compare equal. Returns ''
    for blank/None."""
    s = str(addr or "").strip().lower()
    if s.startswith("bitcoincash:"):
        s = s[len("bitcoincash:"):]
    return s

def _bch_address_owner(addr, exclude_res=None):
    """Return the res_num of a resident already using this BCH receiving address,
    or None if it is free. Comparison ignores the 'bitcoincash:' prefix and case.
    exclude_res skips a resident (so editing your own record does not clash with
    itself)."""
    key = _norm_bch(addr)
    if not key:
        return None
    conn = _res_db()
    if not conn:
        return None
    try:
        rows = conn.execute(
            "SELECT res_num, bch_address FROM residents "
            "WHERE bch_address IS NOT NULL AND TRIM(bch_address)<>''"
        ).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    for r in rows:
        if exclude_res is not None and int(r["res_num"]) == int(exclude_res):
            continue
        if _norm_bch(r["bch_address"]) == key:
            return int(r["res_num"])
    return None


def _get_resident(res_num):
    """O(1) resident lookup from SQLite. Falls back to Excel scan if DB absent."""
    conn = _res_db()
    if conn:
        try:
            row = conn.execute("SELECT * FROM residents WHERE res_num=?",
                               (int(res_num),)).fetchone()
            conn.close()
            return dict(row) if row else None
        except Exception as e:
            conn.close()
            print(f"[WARN] _get_resident SQLite: {e}")
    # Excel fallback
    try:
        wb = load_wb()
        if not wb: return None
        for row in wb[RES_SHEET].iter_rows(min_row=2, values_only=True):
            rn = row[COL["res_num"]-1]
            if not isinstance(rn,(int,float)) or int(rn)!=int(res_num): continue
            def _f(c): v=row[c-1]; return float(v or 0) if isinstance(v,(int,float)) else 0.0
            def _s(c): return str(row[c-1] or "").strip()
            def _i(c): v=row[c-1]; return int(float(v or 0)) if isinstance(v,(int,float)) else 0
            return {
                "res_num": int(rn), "password": row[COL["password"]-1],
                "email": _s(COL["email"]), "last_name": _s(COL["last_name"]),
                "first_name": _s(COL["first_name"]), "address": _s(COL["address"]),
                "year_born": _i(COL["year_born"]), "sex": _s(COL["sex"]),
                "alive": row[COL["alive"]-1], "disabled": _i(COL["disabled"]),
                "hex_sides": _i(COL["hex_sides"]), "shared": _i(COL["shared"]),
                "child1": _i(COL["child1"]), "child2": _i(COL["child2"]),
                "child3": _i(COL["child3"]), "child4": _i(COL["child4"]),
                "child5": _i(COL["child5"]),
                "spouse_id": _i(COL["spouse_id"]),
                "marriage_date": _s(COL["marriage_date"]),
                "sqft1": _f(COL["sqft1"]), "sqft2": _f(COL["sqft2"]),
                "mort_date": _s(COL["mort_date"]),
                "want_jury_duty": _s(COL["jury"]),
                "deputy": _s(COL["deputy"]),
                "wealth_m": _f(COL["wealth_m"]),
                "bch_address": _s(COL["bch"]),
                "phone": _s(COL["phone"]),
                "ref1": _s(COL["ref1"]), "ref2": _s(COL["ref2"]),
                "ref_checked": _i(COL["ref_checked"]),
                "taxes_owed": _f(COL["taxes_owed"]),
                "last_paid": _s(COL["last_paid"]),
                "election_year_voted": _s(COL["election_col"]),
                "immigration_approved": _i(COL["immigration_interview"]),
                "net_tax": float(row[13] or 0) if isinstance(row[13],(int,float)) else 0.0,
                "payment_ubi": float(row[12] or 0) if isinstance(row[12],(int,float)) else 0.0,
            }
    except Exception as e:
        print(f"[WARN] _get_resident Excel fallback: {e}")
    return None

def _get_all_active_residents():
    """All alive residents as list of dicts. SQLite first, Excel fallback."""
    conn = _res_db()
    if conn:
        try:
            rows = conn.execute("SELECT * FROM residents WHERE alive=1").fetchall()
            conn.close()
            return [dict(r) for r in rows]
        except Exception as e:
            conn.close()
            print(f"[WARN] _get_all_active_residents SQLite: {e}")
    # Excel fallback
    out = []
    try:
        wb = load_wb()
        if not wb: return out
        for row in wb[RES_SHEET].iter_rows(min_row=2, values_only=True):
            rn = row[COL["res_num"]-1]
            if not isinstance(rn,(int,float)): continue
            if not is_active(row[COL["alive"]-1]): continue
            out.append({
                "res_num": int(rn),
                "first_name": str(row[COL["first_name"]-1] or ""),
                "last_name":  str(row[COL["last_name"]-1]  or ""),
                "email":      str(row[COL["email"]-1]       or ""),
                "password":   row[COL["password"]-1],
                "year_born":  row[COL["year_born"]-1],
                "bch_address": str(row[COL["bch"]-1] or ""),
                "immigration_approved": int(row[COL["immigration_interview"]-1] or 0) if isinstance(row[COL["immigration_interview"]-1],(int,float)) else 0,
                "net_tax":     float(row[13] or 0) if isinstance(row[13],(int,float)) else 0.0,
                "payment_ubi": float(row[12] or 0) if isinstance(row[12],(int,float)) else 0.0,
                "taxes_owed":  float(row[COL["taxes_owed"]-1] or 0) if isinstance(row[COL["taxes_owed"]-1],(int,float)) else 0.0,
                "disabled":    int(row[COL["disabled"]-1] or 0) if isinstance(row[COL["disabled"]-1],(int,float)) else 0,
                "sqft1":       float(row[COL["sqft1"]-1] or 0) if isinstance(row[COL["sqft1"]-1],(int,float)) else 0.0,
                "charity_tax": float(row[16] or 0) if isinstance(row[16],(int,float)) else 0.0,
                "property_tax":float(row[17] or 0) if isinstance(row[17],(int,float)) else 0.0,
                "sunlight_tax":float(row[19] or 0) if isinstance(row[19],(int,float)) else 0.0,
                "wealth_tax_amount": float(row[20] or 0) if isinstance(row[20],(int,float)) else 0.0,
            })
    except Exception as e:
        print(f"[WARN] _get_all_active_residents Excel fallback: {e}")
    return out

# COL key → residents.db column name
_COL_TO_DB = {
    "res_num":"res_num","password":"password","email":"email",
    "last_name":"last_name","first_name":"first_name","address":"address",
    "year_born":"year_born","sex":"sex","alive":"alive","disabled":"disabled",
    "hex_sides":"hex_sides","shared":"shared",
    "child1":"child1","child2":"child2","child3":"child3","child4":"child4","child5":"child5",
    "spouse_id":"spouse_id","marriage_date":"marriage_date",
    "sqft1":"sqft1","sqft2":"sqft2","mort_date":"mort_date",
    "jury":"want_jury_duty","deputy":"deputy","wealth_m":"wealth_m",
    "bch":"bch_address","phone":"phone","ref1":"ref1","ref2":"ref2",
    "ref_checked":"ref_checked","taxes_owed":"taxes_owed","last_paid":"last_paid",
    "election_col":"election_year_voted","immigration_interview":"immigration_approved",
    "net_tax":"net_tax","payment_ubi":"payment_ubi",
}

def _db_write_field(res_num, col_name, value):
    """Write a single field to residents.db. col_name is a COL key or db column name."""
    db_col = _COL_TO_DB.get(col_name, col_name)
    conn = _res_db()
    if not conn: return
    try:
        conn.execute(f"UPDATE residents SET {db_col}=?, updated_at=datetime('now') WHERE res_num=?",
                     (value, int(res_num)))
        conn.commit()
    except Exception as e:
        print(f"[WARN] _db_write_field {col_name}={value} res#{res_num}: {e}")
    finally:
        conn.close()

def _db_insert_resident(fields: dict):
    """Insert or replace a resident row. Keys can be COL keys or db column names."""
    conn = _res_db()
    if not conn: return
    mapped = {_COL_TO_DB.get(k, k): v for k, v in fields.items()}
    import datetime as _dt
    mapped["updated_at"] = _dt.datetime.now().isoformat()
    cols = ", ".join(mapped.keys())
    placeholders = ", ".join(["?"] * len(mapped))
    try:
        conn.execute(f"INSERT OR REPLACE INTO residents ({cols}) VALUES ({placeholders})",
                     list(mapped.values()))
        conn.commit()
    except Exception as e:
        print(f"[WARN] _db_insert_resident: {e}")
    finally:
        conn.close()

def _db_write_gov_employee(fields: dict):
    """Insert or replace a gov_employees row."""
    conn = _res_db()
    if not conn: return
    import datetime as _dt
    fields = dict(fields)
    fields["updated_at"] = _dt.datetime.now().isoformat()
    cols = ", ".join(fields.keys())
    placeholders = ", ".join(["?"] * len(fields))
    try:
        conn.execute(f"INSERT OR REPLACE INTO gov_employees ({cols}) VALUES ({placeholders})",
                     list(fields.values()))
        conn.commit()
    except Exception as e:
        print(f"[WARN] _db_write_gov_employee: {e}")
    finally:
        conn.close()

def _check_jury_auth(res_id, pw_raw):
    """Check if resident is a Judge or Hexarchy member (can create cases). Uses SQLite."""
    if not _auth_resident(res_id, pw_raw):
        return {"authorized": False, "is_judge_or_hex": False, "is_deputy": False,
                "role": "", "error": "Auth failed"}
    _gc = _res_db(); _groles_raw = []
    if _gc:
        try:
            _groles_raw = _gc.execute(
                "SELECT active, hexarchy, position FROM gov_employees WHERE res_num=?",
                (int(res_id),)).fetchall()
            _gc.close()
        except: _gc.close()
    best_role = "Citizen"; is_jh = False; is_dep = False
    for gov_row in _groles_raw:
        active   = str(gov_row[0] or "").strip().lower()
        pos      = str(gov_row[2] or "").strip().lower()
        hexarchy = str(gov_row[1] or "").strip().lower()
        if active not in ("yes","y","true","1"): continue
        if hexarchy in ("yes","y","true","1") or "judge" in pos:
            is_jh = True
            best_role = "Hexarchy" if hexarchy in ("yes","y","true","1") else "Judge"
        if "deputy" in pos: is_dep = True; best_role = best_role or "Deputy"
    return {"authorized": True, "is_judge_or_hex": is_jh, "is_deputy": is_dep,
            "role": best_role, "error": ""}

def _is_auditor_or_hexarchy(res_id, pw_raw):
    """True only if the authenticated resident is an Auditor or a Hexarchy member.
    Stricter than _is_auditor_deputy_judge — used to gate the Wealth Tax
    Estimates tool, which exposes a resident's aggregated holdings."""
    if not _auth_resident(res_id, pw_raw):
        return False
    conn = _res_db()
    if not conn: return False
    try:
        rows = conn.execute(
            "SELECT active, hexarchy, position FROM gov_employees WHERE res_num=?",
            (int(res_id),)).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    for row in rows:
        active   = str(row[0] or "").strip().lower()
        hexarchy = str(row[1] or "").strip().lower()
        pos      = str(row[2] or "").strip().lower()
        if active not in ("yes","y","true","1"): continue
        if hexarchy in ("yes","y","true","1"): return True
        if "auditor" in pos: return True
    return False


def _is_auditor_deputy_judge(res_id, pw_raw):
    """True if the authenticated resident is an auditor, deputy, judge, or
    hexarchy member. Used to gate audit flagging/commenting. Was referenced but
    never defined, so those endpoints raised NameError (HTTP 500)."""
    if not _auth_resident(res_id, pw_raw):
        return False
    conn = _res_db()
    if not conn: return False
    try:
        rows = conn.execute(
            "SELECT active, hexarchy, position FROM gov_employees WHERE res_num=?",
            (int(res_id),)).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    for row in rows:
        active   = str(row[0] or "").strip().lower()
        hexarchy = str(row[1] or "").strip().lower()
        pos      = str(row[2] or "").strip().lower()
        if active not in ("yes","y","true","1"): continue
        if hexarchy in ("yes","y","true","1"): return True
        if any(k in pos for k in ("auditor", "deputy", "judge")): return True
    return False

def _select_jury_pool(case_id, n=6):
    """Randomly select n eligible jurors. Uses SQLite."""
    import random, datetime as _dt
    residents = _get_all_active_residents()
    pool = []
    for r in residents:
        yb = r.get("year_born") or 0
        try: age = _dt.date.today().year - int(yb)
        except: continue
        jury_ok = str(r.get("want_jury_duty","")).strip().lower() in ("yes","y","true","1")
        imm_ok  = bool(r.get("immigration_approved"))
        if 30 <= age <= 60 and jury_ok and imm_ok:
            pool.append(r["res_num"])
    return random.sample(pool, min(n, len(pool)))



# ── Election DB (SQLite) ───────────────────────────────────────────────────────
ELECTION_DB   = os.path.join(BASE_DIR, "arkology_election.db")
# ── Admin password ─────────────────────────────────────────────────────────────
# NEVER hardcode this. Set it as an environment variable before starting the
# server, e.g.  export ARK_ADMIN_PASSWORD='your-new-strong-password'
# The old value was leaked publicly (it was committed to git), so it must not be
# reused. If this variable is unset, admin actions are disabled rather than
# falling back to a default — a missing password should fail closed, not open.
ADMIN_PASSWORD = os.environ.get("ARK_ADMIN_PASSWORD", "")

# ── E-mail (SMTP) config ───────────────────────────────────────────────────────
# Set these to your outgoing mail server details.
SMTP_HOST     = os.environ.get("ARK_SMTP_HOST", "smtp.gmail.com")
SMTP_PORT     = int(os.environ.get("ARK_SMTP_PORT", "587"))
SMTP_USER     = os.environ.get("ARK_SMTP_USER", "")   # e.g. arkology@gmail.com
SMTP_PASSWORD = os.environ.get("ARK_SMTP_PASS", "")   # app password / SMTP password
SMTP_FROM     = os.environ.get("ARK_SMTP_FROM", SMTP_USER)  # display From address

# Public-facing base URL used in reset links (no trailing slash)
# e.g. "https://ark.yourtown.org" or "http://192.168.1.10:5000"
ARK_BASE_URL  = os.environ.get("ARK_BASE_URL", "http://localhost:5000")

# ── Password-reset token store (in-memory, expires after 1 hour) ───────────────
import secrets as _secrets
_reset_tokens = {}          # token -> {res_id, email, expires_at}
_reset_tokens_lock = threading.Lock()

def _create_reset_token(res_id, email):
    token = _secrets.token_urlsafe(32)
    expires = _time.time() + 3600   # 1 hour
    with _reset_tokens_lock:
        # Invalidate any existing token for this resident
        for t, v in list(_reset_tokens.items()):
            if v["res_id"] == res_id:
                del _reset_tokens[t]
        _reset_tokens[token] = {"res_id": res_id, "email": email, "expires_at": expires}
    return token

def _consume_reset_token(token):
    """Return token data and delete it, or None if invalid/expired."""
    with _reset_tokens_lock:
        data = _reset_tokens.pop(token, None)
    if not data:
        return None
    if _time.time() > data["expires_at"]:
        return None
    return data

# ── Password reset tokens ──────────────────────────────────────────────────────
# { token: { "res_id": int, "expires": float } }  — expires after 1 hour
def get_election_db():
    conn = sqlite3.connect(ELECTION_DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init_election_db():
    with get_election_db() as conn:
        conn.executescript("""
          CREATE TABLE IF NOT EXISTS election_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            platform TEXT NOT NULL, active INTEGER DEFAULT 1,
            res_num INTEGER DEFAULT NULL,
            created_at TEXT DEFAULT (datetime('now')));
          CREATE TABLE IF NOT EXISTS previous_elections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            election_name TEXT NOT NULL,
            applied_at TEXT DEFAULT (datetime('now')),
            hexarchy_results TEXT,
            charity_results TEXT,
            proposal_results TEXT
          );
          CREATE TABLE IF NOT EXISTS election_charities (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            description TEXT NOT NULL, min_votes INTEGER DEFAULT 20,
            active INTEGER DEFAULT 1, created_at TEXT DEFAULT (datetime('now')));
          CREATE TABLE IF NOT EXISTS proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
            type TEXT NOT NULL, description TEXT NOT NULL,
            threshold TEXT NOT NULL DEFAULT '2/3', threshold_val REAL,
            options TEXT, active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT (datetime('now')));
          CREATE TABLE IF NOT EXISTS votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
            vote_type TEXT NOT NULL, target_id INTEGER NOT NULL,
            rating REAL, choice TEXT, created_at TEXT DEFAULT (datetime('now')));
          CREATE TABLE IF NOT EXISTS alliance_votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
            proposal_id INTEGER NOT NULL, option_name TEXT NOT NULL,
            rating REAL NOT NULL DEFAULT 0, created_at TEXT DEFAULT (datetime('now')));
          CREATE TABLE IF NOT EXISTS voter_sessions (
            session_id TEXT PRIMARY KEY, voted_hexarchy INTEGER DEFAULT 0,
            voted_charity INTEGER DEFAULT 0, created_at TEXT DEFAULT (datetime('now')));
          CREATE UNIQUE INDEX IF NOT EXISTS idx_votes_unique ON votes(session_id,vote_type,target_id);
          CREATE UNIQUE INDEX IF NOT EXISTS idx_alliance_unique ON alliance_votes(session_id,proposal_id,option_name);
          CREATE TABLE IF NOT EXISTS resident_ballots (
            resident_id INTEGER PRIMARY KEY,
            voted_hexarchy INTEGER DEFAULT 0,
            voted_charity INTEGER DEFAULT 0,
            voted_democracy INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
          );
        """)
        # Seed initial state keys
        for key, val in [('hexarchy_open','0'),('charity_open','0'),('democracy_open','0'),('election_name','Annual Arkology Election')]:
            conn.execute("INSERT OR IGNORE INTO election_state (key,value) VALUES (?,?)", (key,val))
        conn.commit()
        # Migrations
        try: conn.execute("ALTER TABLE candidates ADD COLUMN res_num INTEGER DEFAULT NULL")
        except: pass
        try: conn.execute("CREATE TABLE IF NOT EXISTS previous_elections (id INTEGER PRIMARY KEY AUTOINCREMENT, election_name TEXT NOT NULL, applied_at TEXT DEFAULT (datetime('now')), hexarchy_results TEXT, charity_results TEXT, proposal_results TEXT)")
        except: pass
        # Migrate resident_ballots from single 'voted' to per-category
        try: conn.execute("ALTER TABLE resident_ballots ADD COLUMN voted_hexarchy INTEGER DEFAULT 0")
        except: pass
        try: conn.execute("ALTER TABLE resident_ballots ADD COLUMN voted_charity INTEGER DEFAULT 0")
        except: pass
        try: conn.execute("ALTER TABLE resident_ballots ADD COLUMN voted_democracy INTEGER DEFAULT 0")
        except: pass
        try: conn.execute("ALTER TABLE resident_ballots ADD COLUMN session_id TEXT DEFAULT NULL")
        except: pass
        try: conn.execute("UPDATE resident_ballots SET voted_hexarchy=1, voted_charity=1, voted_democracy=1 WHERE voted=1 AND voted_hexarchy=0")
        except: pass
        # Resident-level democracy/alliance vote tracking
        try: conn.execute("""CREATE TABLE IF NOT EXISTS resident_demo_votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            resident_id INTEGER NOT NULL,
            proposal_id INTEGER NOT NULL,
            vote_type TEXT NOT NULL DEFAULT 'democracy',
            created_at TEXT DEFAULT (datetime('now'))
        )""")
        except: pass
        try: conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_res_demo ON resident_demo_votes(resident_id, proposal_id, vote_type)")
        except: pass
        conn.commit()

def seed_election_db():
    """Populate the DB with sample data if empty (from original Arkology election system)."""
    with get_election_db() as conn:
        # Seed candidates if none exist
        n = conn.execute('SELECT COUNT(*) FROM candidates').fetchone()[0]
        if n == 0:
            # Candidates seeded with real resident numbers from spreadsheet (Res# 2-15)
            cands = [
                (2,  'Traveling Time',  'Infrastructure expansion, solar grid optimization'),
                (3,  'High Tea',        'Public health council reform, expanded maternity support'),
                (5,  'Resident Five',   'Charity market transparency, anti-fraud measures'),
                (7,  'Resident Seven',  'Education curriculum modernization, STEM focus'),
                (9,  'Resident Nine',   'Environmental protections, pesticide enforcement'),
                (11, 'Resident Eleven', 'Criminal justice reform, Buzzy Bee expansion'),
                (13, 'Resident Thirteen','Coin voting system audit, election integrity'),
                (15, 'James Okafor',    'Dog & Cat rights expansion, Paw Patrol funding'),
            ]
            for res_num, name, platform in cands:
                conn.execute('INSERT INTO candidates (name,platform,res_num) VALUES (?,?,?)', (name, platform, res_num))
            conn.commit()

        # Seed election charities if none exist
        n = conn.execute('SELECT COUNT(*) FROM election_charities').fetchone()[0]
        if n == 0:
            chars = [
                ("Ark Children's Fund",       'Educational supplies and tutoring for youth residents',           20),
                ('Paw Patrol Reserve',         'Additional shelter capacity and medical care for animals',        20),
                ('Rooftop Gardens Initiative', 'Community farming on Arkology rooftops',                         15),
                ('Deputy Training Scholarship','Cover training costs for low-income deputy candidates',           10),
                ('Buzzy Bee Reintegration',    'Post-release job placement and counseling',                       10),
                ('Solar Commons',              'Shared solar panels for high-electricity-use residents',          15),
            ]
            for name, desc, min_v in chars:
                conn.execute('INSERT INTO election_charities (name,description,min_votes) VALUES (?,?,?)', (name, desc, min_v))
            conn.commit()

        # Seed proposals if none exist
        n = conn.execute('SELECT COUNT(*) FROM proposals').fetchone()[0]
        if n == 0:
            import json as _json
            proposals = [
                ('Electricity Rate Increase (1.15×)', 'tax',
                 'Raise all electricity tax brackets by 15%, within the 0.8×–1.2× Hexarchy proposal limit. Estimated +$170K/month revenue.',
                 '2/3', 0.667, None),
                ('New Hexagon District: Eastern Quarter', 'project',
                 'Construct 40 new hexagon cells in the eastern sector. Estimated cost: $8M, billed proportionally by sq-ft ownership.',
                 '2/3', 0.667, None),
                ('Dog Population Cap: +500 Units', 'animals',
                 'Increase the dog per-capita population target by 500 animals. Requires expanded Paw Patrol budget approval.',
                 '2/3', 0.667, None),
                ('Child Tax Slope Adjustment (0.9×)', 'tax',
                 'Reduce child tax rates by 10% across all tiers. Estimated –$366K/month revenue.',
                 '2/3', 0.667, None),
                ('Panarchist Military Alliance', 'alliance',
                 'Select which Panarchist military alliance Arkology should join, if any. The Hexarchy will appoint a Senator to manage joint military, court, and intelligence affairs. Rate each option 0–10; highest total rating wins.',
                 'rated', None, _json.dumps(['Northern Compact','Free Mariner League','Mountain Covenant','No Alliance'])),
                ('Amend Article 5: Voter Age Range 18–72', 'amendment',
                 'Expand eligible voter ages from 20–70 to 18–72. This is a word change requiring a 5/6 supermajority.',
                 '5/6', 0.833, None),
            ]
            for title, ptype, desc, threshold, threshold_val, options in proposals:
                conn.execute(
                    'INSERT INTO proposals (title,type,description,threshold,threshold_val,options) VALUES (?,?,?,?,?,?)',
                    (title, ptype, desc, threshold, threshold_val, options)
                )
            conn.commit()

init_election_db()
seed_election_db()

def election_get_state(key):
    with get_election_db() as conn:
        row = conn.execute("SELECT value FROM election_state WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

def require_admin(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        # Fail closed: if no admin password is configured, deny rather than
        # letting an empty submitted value match an empty configured value.
        if not ADMIN_PASSWORD or request.headers.get('x-admin-password') != ADMIN_PASSWORD:
            return jsonify({'error':'Unauthorized'}), 401
        return f(*args, **kwargs)
    return decorated

BCH_SYSTEM_ADDRESS = "bitcoincash:qqvvwjw8rns37te6r4a0jzvtu86s3kx6lsykymqj5k"

# ── Column indices (1-based) — matches original spreadsheet headers ────────────
COL = {
    "res_num":       2,   # B  — Res #
    "password":      3,   # C  — Password (hashed emergency password)
    "email":         4,   # D  — E-Mail
    "last_name":     5,   # E  — Last Name
    "first_name":    6,   # F  — First Name
    "address":       7,   # G  — Address
    "year_born":     8,   # H  — Year Born
    "sex":           11,  # K  — Sex
    "alive":         16,  # P  — Alive?
    "disabled":      24,  # X  — Disabled?
    "hex_sides":     25,  # Y  — Sunlight (hex sides)
    "shared":        26,  # Z  — # Shared?
    "child1":        29,  # AC — Child 1
    "child2":        30,  # AD — Child 2
    "child3":        31,  # AE — Child 3
    "child4":        32,  # AF — Child 4
    "child5":        33,  # AG — Child 5
    "spouse_id":     35,  # AI — Spouse ID
    "marriage_date": 36,  # AJ — Date (marriage)
    "sqft1":         39,  # AM — Sq-ft 1
    "sqft2":         40,  # AN — Sq-ft 2
    "mort_date":     44,  # AR — Date (mortgage)
    "jury":          45,  # AS — Want Jury Duty?
    "deputy":        46,  # AT — Deputy?
    "wealth_m":      49,  # AW — Wealth $M
    "bch":           50,  # AX — BCH Address (original column)
    "pin_col":       92,  # CN — PIN hash (original column)
    "phone":         93,  # CO — Own Phone
    "ref1":          94,  # CP — Reference 1
    "ref2":          95,  # CQ — Reference 2
    "ref_checked":   96,  # CR — Ref Checked
    "taxes_owed":    97,  # CS — Taxes Owed
    "last_paid":     98,  # CT — Last Payment Date
    "election_col":       99,  # CU — Election Year Voted
    "immigration_interview": 100, # CV — Immigration Interview Pass/Fail
}

_UBI       = {3:360,4:480,5:600,6:720,7:840,8:960,9:1080,10:1200,
              11:1320,12:1440,13:1560,14:1680,15:1800}
_CHILD_TAX = {0:0,1:30,2:120,3:360,4:720,5:1200,
              6:1800,7:2520,8:3360,9:4320,10:5400}
SUNSHINE_RATE=600; DEPUTY_PAY=480; DISABILITY_PA=1200

def _read_startup_a19():
    """Read current A19 (budget multiplier) from spreadsheet."""
    try:
        wb=openpyxl.load_workbook(EXCEL_FILE,data_only=True)
        ws=wb["Res"]
        v=ws.cell(19,1).value
        wb.close()
        return float(v) if isinstance(v,(int,float)) else 0.75
    except: return 0.75

def _read_startup_constants():
    defaults={"bh96":1081.14,"charity_rate":11.1111}
    if not os.path.exists(EXCEL_FILE): return defaults
    try:
        wb=openpyxl.load_workbook(EXCEL_FILE,data_only=True)
        ws=wb["Res"]; ws_ch=wb["Charity"]
        bh96=ws.cell(96,60).value
        ch_w6=ws_ch.cell(6,23).value; a14=ws.cell(14,1).value
        rate=a14 or ch_w6
        return {
            "bh96":        float(bh96) if isinstance(bh96,(int,float)) else defaults["bh96"],
            "charity_rate":float(rate) if isinstance(rate,(int,float)) and rate>0 else defaults["charity_rate"],
        }
    except Exception as e:
        print(f"[WARN] Startup: {e}"); return defaults

_C = _read_startup_constants()
MORT_MONTHLY = _C["bh96"]; CHARITY_RATE = _C["charity_rate"]
print(f"[*] BH96=${MORT_MONTHLY:.2f}  Charity={CHARITY_RATE:.4f}%")

def hash_pin(p):
    return hash_password(p)
def load_wb():    return openpyxl.load_workbook(EXCEL_FILE) if os.path.exists(EXCEL_FILE) else None

def excel_round(x,d=0):
    f=10**d; return math.floor(abs(x)*f+0.5)*math.copysign(1,x)/f

def parse_date(s):
    s=str(s or "").strip()
    if not s: return None
    try:
        if len(s)==7: return datetime.date(int(s[:4]),int(s[5:7]),1)
        return datetime.date.fromisoformat(s)
    except: return None

def is_active(alive_val):
    """Resident is active unless alive is explicitly 0 (deceased/banned)."""
    return alive_val != 0

def _excel_date_to_str(serial):
    """Convert an Excel serial date number to an ISO 'YYYY-MM-DD' string.
    Returns str(serial) unchanged if it isn't a recognizable serial date."""
    try:
        from openpyxl.utils.datetime import from_excel
        d = from_excel(serial)
        return d.strftime("%Y-%m-%d") if d else str(serial)
    except Exception:
        return str(serial or "")

def get_next_res_num(ws):
    existing=set()
    for row in ws.iter_rows(min_row=2,min_col=2,max_col=2,values_only=True):
        v=row[0]
        if isinstance(v,(int,float)) and v>0: existing.add(int(v))
    c=max(16,(max(existing)+1) if existing else 16)
    while c in existing or c%50==0: c+=1
    return c

def get_last_data_row(ws):
    last=1
    for i,row in enumerate(ws.iter_rows(min_row=2,min_col=2,max_col=2,values_only=True),start=2):
        if row[0] not in(None,""): last=i
    return last

def ensure_headers(ws):
    hdrs={
        92:"PIN",
        93:"Phone",94:"Reference 1",95:"Reference 2",96:"Ref Checked",
        97:"Taxes Owed",98:"Last Payment Date",99:"Election Year Voted",
    }
    for col,name in hdrs.items():
        if ws.cell(1,col).value is None:
            ws.cell(1,col).value=name
            ws.cell(1,col).font=Font(name="Arial",size=10,bold=True)

def _next_id(folder,prefix):
    import re as _re
    pat=_re.compile(rf"{_re.escape(prefix)}(\d+)",_re.IGNORECASE)
    best=0
    for fn in os.listdir(folder):
        m=pat.search(fn)
        if m: best=max(best,int(m.group(1)))
    return best+1

# ── Tax math ──────────────────────────────────────────────────────────────────
def calc_ubi(age):
    if age<15: return 0
    key=int(excel_round((age-2)/5)); key=max(3,min(15,key))
    return _UBI.get(key,0)

def calc_property_tax(sqft1,sqft2):
    t=(sqft1 or 0)+(sqft2 or 0)
    # Smooth transition at 16000: use max of both formulas to avoid discontinuity dip
    if t>600:
        formula_a = round(((t-600)**0.8/10000)*t, 2)
        formula_b = round(0.22*t, 2) if t>=16000 else 0
        return max(formula_a, formula_b)
    return 0.0

def calc_public_projects(sqft1,sqft2):
    return round(((sqft1 or 0)+(sqft2 or 0))*0.0741,2)

def calc_sunlight_tax(sides,shared):
    return round(int(sides or 0)*SUNSHINE_RATE/max(1,int(shared or 1)),2)

def calc_wealth_tax(wm):
    w=float(wm or 0)
    if w<1: return 0.0,0.0
    rate=math.log10(w)+1
    return round(rate,4),round(w*1e6*(rate/100)/12,2)

def calc_maternity(child_dates,sex,today=None):
    if today is None: today=datetime.date.today()
    if str(sex).upper() not in('W','F'): return 0.0,[]
    total,each=0.0,[]
    for d in child_dates:
        if not isinstance(d,datetime.date): continue
        mo=(today-d).days/30
        if mo>37: each.append(0.0); continue
        b=2400/(mo/6+1); total+=b; each.append(round(b,2))
    return round(total,2),each

def calc_marriage(marr_date,sex,today=None):
    if today is None: today=datetime.date.today()
    if str(sex).upper()!='M' or not isinstance(marr_date,datetime.date): return 0.0
    mo=(today-marr_date).days/180
    if mo<0: return 0.0
    if mo<1: return 2400.0
    if mo<2: return 1200.0
    return 0.0

def calc_mort_assist(mort_date,today=None):
    if today is None: today=datetime.date.today()
    if not isinstance(mort_date,datetime.date): return 0.0
    return round(MORT_MONTHLY,2) if today<mort_date+datetime.timedelta(days=15*365) else 0.0

def calc_late_fee(taxes_owed, last_paid_date):
    """Return (days_overdue, fee_pct, total_with_fee, months_unpaid)."""
    if taxes_owed <= 0: return 0, 0, 0, 0
    today = datetime.date.today()
    if isinstance(last_paid_date, str):
        last_paid_date = parse_date(last_paid_date[:10])
    if not last_paid_date or not isinstance(last_paid_date, datetime.date):
        days = 0
    else:
        days = (today - last_paid_date).days
    if days >= 180:
        fee_pct = 90
    elif days >= 90:
        fee_pct = 30
    else:
        fee_pct = 0
    total = round(taxes_owed * (1 + fee_pct / 100), 2)
    months = round(days / 30, 1) if days > 0 else 0
    return days, fee_pct, total, months

def calc_net(year_born,disabled,deputy,sex,child_dates,sqft1,sqft2,sides,shared,wm,mort_date,marr_date):
    today=datetime.date.today(); age=today.year-int(year_born)
    ubi=calc_ubi(age); dis=DISABILITY_PA if disabled else 0; dep=DEPUTY_PAY if deputy else 0
    mat,each=calc_maternity(child_dates,sex,today)
    marr=calc_marriage(marr_date,sex,today); mort=calc_mort_assist(mort_date,today)
    nch=len([d for d in child_dates if isinstance(d,datetime.date)])
    ct=_CHILD_TAX.get(min(nch,10),0)
    prop=calc_property_tax(sqft1,sqft2)
    # Large Public Projects are now funded via the Large Public Projects button
    # (per-project contributions), NOT the general tax. So it no longer enters
    # the citizen tax calculation. Reported as 0 for backward-compatible display.
    pub=0.0
    sun=calc_sunlight_tax(sides,shared); wr,wt=calc_wealth_tax(wm)
    charity=round((prop+ct+sun+wt)*CHARITY_RATE/100,2)
    net=round(ubi-ct-sun-prop-wt-charity+mort+marr+mat+dis+dep,2)
    a19=float(_read_startup_a19())
    from ark_budget import adjusted_balance
    adjusted = adjusted_balance(ubi+mort+marr+mat+dis+dep, ct+sun+prop+wt+charity+pub, a19)
    total_sqft=int((sqft1 or 0)+(sqft2 or 0))
    return {"net_tax":net,"ubi":ubi,"disability_pay":dis,"deputy_pay":dep,
            "maternity":round(mat,2),"maternity_each":each,"marriage_bonus":marr,
            "mort_assist":round(mort,2),"prop_tax":prop,"sunlight_tax":sun,
            "child_tax":ct,"public_projects_tax":pub,"charity_tax":charity,
            "wealth_tax":wt,"wealth_rate":wr,"num_children":nch,"age":age,
            "total_sqft":total_sqft,"a19":round(a19,6),"adjusted_payment":adjusted}

def excel_formulas(R):
    mat_sum="+".join(
        f'IF(($A$6-{c}{R})/30>37,0,IFERROR(VLOOKUP(($A$6-{c}{R})/30,$BE$58:$BF$94,2),0))'
        for c in["AC","AD","AE","AF","AG"])
    return {
        9:f"=$A$4", 10:f"=IF(P{R}=1,K{R},0)", 12:f"=I{R}-H{R}",
        13:f"=((O{R}+AP{R}+AH{R}+AA{R}+X{R}*$BK$2+AT{R}*$BJ$2)*$A$19-S{R}-T{R}-R{R}-U{R}-Q{R}-AK{R})*P{R}",
        14:f"=(O{R}-S{R}-T{R}-R{R}-U{R}-Q{R}-AK{R}+AP{R}+AH{R}+AA{R}+X{R}*$BK$2+AT{R}*$BJ$2)*P{R}",
        15:f"=IF(L{R}>=15,VLOOKUP(ROUND((L{R}-2)/5,0),$BI$64:$BJ$77,2,0),0)",
        17:f"=SUM(R{R}:U{R})*$A$14/100",
        18:f"=AL{R}", 19:f"=AB{R}", 20:f"=Y{R}*$BL$2/Z{R}", 21:f"=AU{R}",
        22:f"=IF(AND(70>=L{R},L{R}>=20),1,0)*P{R}",
        23:f"=IF(AND(70>=L{R},L{R}>=20),COUNT(L{R}),0)*P{R}*AS{R}",
        27:f'=IF(K{R}="W",{mat_sum},0)',
        28:f"=VLOOKUP(COUNT(AC{R}:AG{R}),$BM$4:$BO$14,3)",
        34:f'=IF(K{R}="M",VLOOKUP(($A$6-AJ{R})/180,$BG$84:$BH$86,2),0)',
        37:f"=SUM(AM{R}:AO{R})*$BR$47",
        38:f"=IF(SUM(AM{R}:AO{R})>=$BQ$19,$BQ$20*SUM(AM{R}:AO{R}),IF(SUM(AM{R}:AO{R})>$BP$19,((SUM(AM{R}:AO{R})-$BP$19)^($BO$19)/$BN$19)*SUM(AM{R}:AO{R}),0))",
        42:f"=AQ{R}*$BH$96", 43:f"=IF($A$6<(AR{R}+(15*365)),1,0)",
        47:f"=IF(AW{R}>=1,(LOG(AW{R},10)+1)/100*(AW{R}*1000000)/12,0)",
        48:f"=IF(AW{R}>=1,(LOG(AW{R},10)+1)/100,0)",
        55:f"=M{R}",
    }

# ── Logging helpers ───────────────────────────────────────────────────────────
FIELD_LABELS={
    "email":"Email","last_name":"Last Name","first_name":"First Name",
    "address":"Address","year_born":"Year Born","sex":"Sex",
    "sqft1":"Sq-ft 1","sqft2":"Sq-ft 2","hex_sides":"Hex Sides",
    "shared":"Shared Residents","wealth_m":"Net Worth ($M)","mort_date":"Mortgage Date",
    "spouse_id":"Spouse ID","marriage_date":"Marriage Date",
    "child1":"Child 1 DOB","child2":"Child 2 DOB","child3":"Child 3 DOB",
    "child4":"Child 4 DOB","child5":"Child 5 DOB",
    "jury":"Jury Willingness","deputy":"Deputy Role","disabled":"Disability",
    "bch":"BCH Address","ref1":"Reference 1","ref2":"Reference 2",
    "phone":"Phone Number","password":"Password",
    "taxes_owed":"Taxes Owed","last_paid":"Last Payment Date",
}

def write_update_log(res_id,name,field,old_val,new_val,reason,editor_id=None):
    now=datetime.datetime.now()
    log_id=f"L{_next_id(LOG_DIR,'L'):06d}"
    fname=f"{log_id}_res{str(res_id).zfill(3)}_{now.strftime('%Y-%m-%d_%H-%M-%S')}.txt"
    fpath=os.path.join(LOG_DIR,fname)
    label=FIELD_LABELS.get(field,field)
    if field in("password",):
        old_d="(hashed)" if old_val else "(none)"; new_d="(new hash set)"
    else:
        old_d=str(old_val) if old_val is not None else "(blank)"
        new_d=str(new_val) if new_val is not None else "(blank)"
    content=(f"ARK CITIZEN REGISTRY — UPDATE LOG\n===================================\n"
             f"Log ID       : {log_id}\nDate/Time    : {now.strftime('%Y-%m-%d %H:%M:%S')}\n"
             f"Resident #   : {res_id}\nName         : {name}\nField Updated: {label}\n"
             f"Previous     : {old_d}\nNew Value    : {new_d}\n"
             f"Reason       : {reason or '(no reason given)'}\nLogged by    : {editor_id or 'System'}\n")
    with open(fpath,"w",encoding="utf-8") as f: f.write(content)
    # Also write to changelog database
    _log_change(target_id=res_id, target_name=name, editor_id=editor_id, field=field,
                old_val=old_d, new_val=new_d, category=label, reason=reason)
    print(f"[LOG] {log_id}"); return log_id

ARK_TOTAL_SQFT = 32270  # Total sq-ft of the Ark (computed from resident sheet)
ARK_INTEREST_RATE = 0.07  # 7% annual amortized interest rate

PROJECTS_DB = os.path.join(os.path.dirname(__file__), "public_projects.db")
PROJECTS_MEDIA_DIR = os.path.join(os.path.dirname(__file__), "Bulk Data", "Project_Media")

def _init_projects_db():
    conn = sqlite3.connect(PROJECTS_DB)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS public_projects (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            title        TEXT    NOT NULL DEFAULT '',
            description  TEXT    NOT NULL DEFAULT '',
            total_cost   REAL    NOT NULL DEFAULT 0,
            bch_address  TEXT    NOT NULL DEFAULT '',
            banner       TEXT    NOT NULL DEFAULT '',
            gallery      TEXT    NOT NULL DEFAULT '',
            video        TEXT    NOT NULL DEFAULT '',
            pdf          TEXT    NOT NULL DEFAULT '',
            created_by   INTEGER,
            created_at   TEXT    DEFAULT (datetime('now')),
            updated_at   TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS project_payments (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id   INTEGER NOT NULL,
            res_id       INTEGER NOT NULL,
            amount_usd   REAL    NOT NULL DEFAULT 0,
            amount_bch   REAL    NOT NULL DEFAULT 0,
            months       INTEGER NOT NULL DEFAULT 1,
            txhash       TEXT    NOT NULL DEFAULT '',
            bch_address  TEXT    NOT NULL DEFAULT '',
            verified     INTEGER NOT NULL DEFAULT 0,
            paid_at      TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS project_accruals (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id   INTEGER NOT NULL,
            res_id       INTEGER NOT NULL,
            run_year     INTEGER NOT NULL,
            run_month    INTEGER NOT NULL,
            amount_usd   REAL    NOT NULL DEFAULT 0,
            cleared      INTEGER NOT NULL DEFAULT 0,
            created_at   TEXT    DEFAULT (datetime('now')),
            UNIQUE(project_id, res_id, run_year, run_month)
        );
        CREATE TABLE IF NOT EXISTS project_audit (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id   INTEGER NOT NULL,
            actor_res    INTEGER NOT NULL,
            actor_name   TEXT    NOT NULL DEFAULT '',
            action       TEXT    NOT NULL DEFAULT '',
            field_name   TEXT    NOT NULL DEFAULT '',
            value_before TEXT    NOT NULL DEFAULT '',
            value_after  TEXT    NOT NULL DEFAULT '',
            created_at   TEXT    DEFAULT (datetime('now'))
        );
    """)
    # Migrations for existing DBs
    try: c.execute("ALTER TABLE public_projects ADD COLUMN bch_address TEXT NOT NULL DEFAULT ''")
    except: pass
    try: c.execute("CREATE TABLE IF NOT EXISTS project_accruals (id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL, res_id INTEGER NOT NULL, run_year INTEGER NOT NULL, run_month INTEGER NOT NULL, amount_usd REAL NOT NULL DEFAULT 0, cleared INTEGER NOT NULL DEFAULT 0, created_at TEXT DEFAULT (datetime('now')), UNIQUE(project_id, res_id, run_year, run_month))")
    except: pass
    conn.commit()
    return conn

_init_projects_db().close()

# ── Projects media ────────────────────────────────────────────────────────────
@app.route("/api/projects/media/<path:filename>")
def projects_media(filename):
    safe = os.path.basename(filename)
    return send_from_directory(PROJECTS_MEDIA_DIR, safe)

@app.route("/large-projects")
def large_projects_page():
    return Response(open(os.path.join(BASE_DIR,"templates","large_projects.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/large-projects/<int:proj_id>")
def large_project_detail_page(proj_id):
    return Response(open(os.path.join(BASE_DIR,"templates","large_project_detail.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/projects/my-debt", methods=["POST"])
def projects_my_debt():
    """Returns list of project_ids where this resident has uncleared accruals."""
    data = request.get_json(force=True)
    try: rid = int(data.get("residentId", 0))
    except: return jsonify({"owed_project_ids": []})
    conn = _init_projects_db()
    rows = conn.execute(
        "SELECT DISTINCT project_id FROM project_accruals WHERE res_id=? AND cleared=0",
        (rid,)
    ).fetchall()
    conn.close()
    return jsonify({"owed_project_ids": [r["project_id"] for r in rows]})

@app.route("/api/projects/list")
def projects_list():
    conn = _init_projects_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM public_projects ORDER BY created_at DESC").fetchall()]
    for r in rows:
        paid = conn.execute("SELECT SUM(amount_usd) s FROM project_payments WHERE project_id=? AND verified=1", (r["id"],)).fetchone()["s"] or 0
        r["paid_amount"] = round(paid, 2)
        r["pct_paid"] = round(paid / r["total_cost"] * 100, 1) if r["total_cost"] else 0
        monthly = round(r["total_cost"] * ARK_INTEREST_RATE / 12, 2)
        r["monthly_sqft_cost"] = round(monthly / ARK_TOTAL_SQFT, 4) if ARK_TOTAL_SQFT else 0
    conn.close()
    return jsonify({"projects": rows})

@app.route("/api/projects/<int:proj_id>")
def project_detail(proj_id):
    res_id = request.args.get("res_id")
    conn = _init_projects_db()
    r = conn.execute("SELECT * FROM public_projects WHERE id=?", (proj_id,)).fetchone()
    if not r: conn.close(); return jsonify({"error": "Not found"}), 404
    proj = dict(r)
    paid = conn.execute("SELECT SUM(amount_usd) s FROM project_payments WHERE project_id=? AND verified=1", (proj_id,)).fetchone()["s"] or 0
    proj["paid_amount"] = round(paid, 2)
    proj["pct_paid"] = round(paid / proj["total_cost"] * 100, 1) if proj["total_cost"] else 0
    monthly = round(proj["total_cost"] * ARK_INTEREST_RATE / 12, 2)
    proj["monthly_sqft_cost"] = round(monthly / ARK_TOTAL_SQFT, 4) if ARK_TOTAL_SQFT else 0
    proj["bch_address"] = proj.get("bch_address","") or ""
    # Resident's sq-ft and monthly amount
    proj["resident_monthly"] = 0
    if res_id:
        try:
            wb2 = load_wb()
            if wb2:
                ws2 = wb2[RES_SHEET]
                for row in ws2.iter_rows(min_row=2, values_only=True):
                    if str(row[COL["res_num"]-1]) == str(res_id):
                        s1 = float(row[COL["sqft1"]-1] or 0)
                        s2 = float(row[COL["sqft2"]-1] or 0)
                        proj["resident_sqft"] = s1 + s2
                        proj["resident_monthly"] = round((s1+s2) * proj["monthly_sqft_cost"], 2)
                        break
        except: pass
    conn.close()
    return jsonify({"project": proj, "interestRate": ARK_INTEREST_RATE, "totalSqft": ARK_TOTAL_SQFT})

def _is_hex_member(res_id):
    """Returns True if res_id is an active hexarchy member. Uses SQLite."""
    conn = _res_db()
    if not conn: return False
    try:
        rows = conn.execute(
            "SELECT active, hexarchy FROM gov_employees WHERE res_num=?", (int(res_id),)
        ).fetchall()
        conn.close()
        for row in rows:
            if str(row[0] or "").strip().lower() in ("yes","y","true","1") and \
               str(row[1] or "").strip().lower() in ("yes","y","true","1"):
                return True
        return False
    except: conn.close(); return False

@app.route("/api/projects/create", methods=["POST"])
def project_create():
    import base64 as _b64, uuid as _uuid
    data = request.get_json(force=True)
    rid, _ = _hex_auth_resident(data.get("residentId"), str(data.get("password","")).strip())
    if not rid: return jsonify({"error":"Auth failed"}), 401
    if not _is_hex_member(rid): return jsonify({"error":"Hexarchy only"}), 403
    os.makedirs(PROJECTS_MEDIA_DIR, exist_ok=True)
    def save_file(b64, ext, prefix="proj"):
        if not b64: return ""
        raw = _b64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
        fn = f"{prefix}_{_uuid.uuid4().hex[:10]}{ext}"
        open(os.path.join(PROJECTS_MEDIA_DIR, fn), "wb").write(raw)
        return fn
    banner = save_file(data.get("banner",""), ".jpg", "banner")
    video  = save_file(data.get("video",""), ".mp4", "video")
    pdf    = save_file(data.get("pdf",""), ".pdf", "pdf")
    gallery_files = []
    for b64 in (data.get("gallery") or [])[:6]:
        if b64: gallery_files.append(save_file(b64, ".jpg", "gal"))
    conn = _init_projects_db()
    cur = conn.execute(
        "INSERT INTO public_projects (title,description,total_cost,bch_address,banner,gallery,video,pdf,created_by) VALUES (?,?,?,?,?,?,?,?,?)",
        (data.get("title",""), data.get("description",""), float(data.get("totalCost",0)),
         str(data.get("bchAddress","")).strip(),
         banner, ",".join(gallery_files), video, pdf, rid))
    proj_id = cur.lastrowid
    conn.commit(); conn.close()
    _proj_audit(proj_id, rid, f"Res #{rid}", "Project Created", "title", "", data.get("title",""))
    return jsonify({"success": True, "projectId": proj_id})

@app.route("/api/projects/<int:proj_id>/payments")
def project_payments_list(proj_id):
    conn = _init_projects_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT id,res_id,amount_usd,amount_bch,months,paid_at,txhash FROM project_payments WHERE project_id=? AND verified=1 ORDER BY paid_at DESC",
        (proj_id,)).fetchall()]
    conn.close()
    # Add resident names from SQLite
    name_map = {r["res_num"]: f"{r.get('first_name','')} {r.get('last_name','')}".strip()
                for r in _get_all_active_residents()}
    for r in rows:
        r["res_name"] = name_map.get(r["res_id"], f"Res #{r['res_id']}")
    return jsonify({"payments": rows})

@app.route("/api/projects/<int:proj_id>/audit")
def project_audit_log(proj_id):
    conn = _init_projects_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM project_audit WHERE project_id=? ORDER BY created_at DESC LIMIT 200",
        (proj_id,)).fetchall()]
    conn.close()
    return jsonify({"entries": rows})

def _proj_audit(proj_id, actor_res, actor_name, action, field, before, after):
    conn = _init_projects_db()
    conn.execute(
        "INSERT INTO project_audit (project_id,actor_res,actor_name,action,field_name,value_before,value_after) VALUES (?,?,?,?,?,?,?)",
        (proj_id, actor_res, actor_name, action, field, str(before)[:200], str(after)[:200]))
    conn.commit(); conn.close()

@app.route("/api/projects/update", methods=["POST"])
def project_update():
    import base64 as _b64, uuid as _uuid
    data = request.get_json(force=True)
    rid, rname = _hex_auth_resident(data.get("residentId"), str(data.get("password","")).strip())
    if not rid: return jsonify({"error":"Auth failed"}), 401
    if not _is_hex_member(rid): return jsonify({"error":"Hexarchy only"}), 403
    proj_id = int(data.get("projectId",0))
    conn = _init_projects_db()
    existing = conn.execute("SELECT * FROM public_projects WHERE id=?", (proj_id,)).fetchone()
    if not existing: conn.close(); return jsonify({"error":"Not found"}), 404
    ex = dict(existing)
    os.makedirs(PROJECTS_MEDIA_DIR, exist_ok=True)
    def save_file(b64, ext, prefix="proj"):
        if not b64: return ""
        raw = _b64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
        fn = f"{prefix}_{_uuid.uuid4().hex[:10]}{ext}"
        open(os.path.join(PROJECTS_MEDIA_DIR, fn), "wb").write(raw)
        return fn
    banner = save_file(data.get("banner",""), ".jpg", "banner") or ex["banner"]
    video  = save_file(data.get("video",""), ".mp4", "video")   or ex["video"]
    pdf    = save_file(data.get("pdf",""), ".pdf", "pdf")        or ex["pdf"]
    old_gallery = [x for x in (ex["gallery"] or "").split(",") if x]
    new_gallery = []
    for b64 in (data.get("gallery") or [])[:6]:
        if b64: new_gallery.append(save_file(b64, ".jpg", "gal"))
    gallery = (old_gallery + new_gallery)[:6]
    new_title = data.get("title", ex["title"])
    new_desc  = data.get("description", ex["description"])
    new_bch   = str(data.get("bchAddress", ex.get("bch_address",""))).strip()
    # Audit each changed field
    actor_name = rname or f"Res #{rid}"
    if new_title != ex["title"]:
        _proj_audit(proj_id, rid, actor_name, "Title Changed", "title", ex["title"], new_title)
    if new_desc != ex["description"]:
        _proj_audit(proj_id, rid, actor_name, "Description Updated", "description", ex["description"][:80]+"…", new_desc[:80]+"…")
    if new_bch != (ex.get("bch_address","") or ""):
        _proj_audit(proj_id, rid, actor_name, "BCH Address Updated", "bch_address", ex.get("bch_address",""), new_bch)
    if banner != ex["banner"]:
        _proj_audit(proj_id, rid, actor_name, "Banner Updated", "banner", ex["banner"], banner)
    if video != ex["video"]:
        _proj_audit(proj_id, rid, actor_name, "Video Updated", "video", ex["video"], video)
    if pdf != ex["pdf"]:
        _proj_audit(proj_id, rid, actor_name, "PDF Updated", "pdf", ex["pdf"], pdf)
    if new_gallery != old_gallery:
        _proj_audit(proj_id, rid, actor_name, "Gallery Updated", "gallery", f"{len(old_gallery)} images", f"{len(gallery)} images")
    conn.execute(
        "UPDATE public_projects SET title=?,description=?,bch_address=?,banner=?,gallery=?,video=?,pdf=?,updated_at=datetime('now') WHERE id=?",
        (new_title, new_desc, new_bch, banner, ",".join(gallery), video, pdf, proj_id))
    conn.commit(); conn.close()
    return jsonify({"success": True})

@app.route("/api/projects/init-payment", methods=["POST"])
def project_init_payment():
    return payment_unavailable()

@app.route("/api/projects/verify-payment", methods=["POST"])
def project_verify_payment():
    return payment_unavailable()

def _init_changelog_db():
    db_path = os.path.join(BASE_DIR, "changelog.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        target_id INTEGER,
        target_name TEXT NOT NULL DEFAULT '',
        editor_id INTEGER,
        editor_name TEXT NOT NULL DEFAULT '',
        field TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT '',
        old_val TEXT NOT NULL DEFAULT '',
        new_val TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        reverted INTEGER NOT NULL DEFAULT 0,
        reverted_by INTEGER,
        reverted_at TEXT
    )""")
    conn.commit()
    return conn

def _log_change(target_id=None, target_name="", editor_id=None, field="", old_val="", new_val="", category="", reason=""):
    """Log a database change to the changelog."""
    conn = _init_changelog_db()
    # Resolve editor name
    editor_name = ""
    if editor_id:
        wb = load_wb()
        if wb:
            ws = wb[RES_SHEET]
            for row in ws.iter_rows(min_row=2, values_only=True):
                rid = row[COL["res_num"]-1]
                if isinstance(rid, (int, float)) and int(rid) == int(editor_id):
                    fn = row[COL["first_name"]-1] or ""; ln = row[COL["last_name"]-1] or ""
                    editor_name = f"{fn} {ln}".strip(); break
    conn.execute("""INSERT INTO changes (target_id, target_name, editor_id, editor_name,
                    field, category, old_val, new_val, reason)
                    VALUES (?,?,?,?,?,?,?,?,?)""",
                 (target_id, target_name, editor_id, editor_name, field, category, old_val, new_val, reason or ""))
    conn.commit(); conn.close()

# ── Routes ────────────────────────────────────────────────────────────────────
@app.route("/")
def index(): return Response(open(os.path.join(BASE_DIR,"templates","index.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/citizen-portal")
def citizen_portal(): return Response(open(os.path.join(BASE_DIR,"templates","citizen_portal.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/phone_book")
def phone_book_page(): return Response(open(os.path.join(BASE_DIR,"templates","citizen_portal.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/faq")
def faq_page(): return Response(open(os.path.join(BASE_DIR,"templates","faq.html"),encoding="utf-8").read(), mimetype="text/html")


@app.route('/api/qr')
def api_qr():
    """Generate a QR code SVG for any text. Usage: /api/qr?text=...&size=6"""
    text = request.args.get('text', '')
    px   = max(2, min(12, int(request.args.get('px', 6))))
    if not text:
        return "Missing text", 400
    try:
        import importlib.util, os as _os
        spec = importlib.util.spec_from_file_location("qr_gen",
            _os.path.join(_os.path.dirname(__file__), "qr_generator.py"))
        qr_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(qr_mod)
        svg = qr_mod.qr_to_svg(text, px=px)
    except Exception as e:
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="200" height="200"><rect width="200" height="200" fill="white"/><text y="20" fill="red">QR Error: {str(e)[:80]}</text></svg>'
    resp = make_response(svg)
    resp.headers['Content-Type'] = 'image/svg+xml'
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp

@app.route("/api/budget-history")
def budget_history():
    """Return budget history from residents.db (fast) or Excel fallback."""
    conn = _res_db()
    if conn:
        try:
            rows = conn.execute("SELECT * FROM budget_history ORDER BY year DESC, month DESC LIMIT 24").fetchall()
            conn.close()
            return jsonify({"history": [dict(r) for r in rows]})
        except: conn.close()
    # Excel fallback
    wb = load_wb()
    if not wb or "Budget History" not in wb.sheetnames: return jsonify({"history":[]})
    ws = wb["Budget History"]; history = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not isinstance(row[0],(int,float)): continue
        history.append({"year":int(row[0]),"month":row[1],"label":str(row[2] or ""),
                        "multiplier":float(row[3] or 0),"total_usd":float(row[4] or 0),
                        "citizens":int(row[5] or 0),"per_capita":float(row[6] or 0)})
    return jsonify({"history": history[:24]})


VISITOR_DB = os.path.join(BASE_DIR, "visitor_log.db")

def _vis_conn():
    """Open visitor_log.db, creating schema if needed."""
    conn = sqlite3.connect(VISITOR_DB)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS visits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ip TEXT NOT NULL DEFAULT '',
            path TEXT NOT NULL DEFAULT '',
            ts TEXT NOT NULL DEFAULT (datetime('now')),
            user_agent TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL UNIQUE DEFAULT '',
            ip TEXT NOT NULL DEFAULT '',
            started_at TEXT NOT NULL DEFAULT (datetime('now')),
            last_heartbeat TEXT,
            total_seconds INTEGER NOT NULL DEFAULT 0,
            db_writes INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS ip_countries (
            ip TEXT PRIMARY KEY,
            country TEXT NOT NULL DEFAULT 'Unknown',
            updated TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_visits_ts ON visits(ts);
        CREATE INDEX IF NOT EXISTS idx_visits_ip ON visits(ip);
        CREATE INDEX IF NOT EXISTS idx_sessions_ip ON sessions(ip);
    """)
    conn.commit()
    return conn

@app.route("/api/visitors/heartbeat", methods=["POST"])
def visitor_heartbeat():
    """JS calls this every 30s to track active time.
    last heartbeat - capped at 60s so a closed tab doesn't inflate the count."""
    sid = request.cookies.get('ark_sid')
    if not sid: return jsonify({"ok": False})
    try:
        conn = _vis_conn()
        row = conn.execute("SELECT last_heartbeat FROM sessions WHERE session_id=?", (sid,)).fetchone()
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        elapsed = 30  # default if no previous heartbeat
        if row and row[0]:
            try:
                last = datetime.datetime.fromisoformat(row[0])
                diff = int((now - last).total_seconds())
                # Only count gap if it's plausible — under 60s means tab was active
                elapsed = min(diff, 60) if diff > 0 else 0
            except Exception:
                elapsed = 30
        conn.execute("""UPDATE sessions SET last_heartbeat=?, total_seconds=total_seconds+?
                        WHERE session_id=?""", (now.isoformat(), elapsed, sid))
        conn.commit(); conn.close()
    except Exception: pass
    return jsonify({"ok": True})

@app.route("/api/visitors/diagnostics")
def visitor_diagnostics():
    """Reports the real state of visitor_log.db so a silent logging failure can
    be diagnosed. Shows row counts, date ranges, recent activity, and any error
    (visit logging swallows exceptions, so this is the only way to see them)."""
    import os as _os
    out = {"db_path": VISITOR_DB, "db_exists": _os.path.exists(VISITOR_DB)}
    try:
        out["db_size_bytes"] = _os.path.getsize(VISITOR_DB) if out["db_exists"] else 0
    except Exception:
        out["db_size_bytes"] = None
    try:
        conn = _vis_conn()
        for t, tscol in (("visits", "ts"), ("sessions", "started_at"), ("ip_countries", "updated")):
            try:
                n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                mn = conn.execute(f"SELECT MIN({tscol}) FROM {t}").fetchone()[0]
                mx = conn.execute(f"SELECT MAX({tscol}) FROM {t}").fetchone()[0]
                out[t] = {"rows": n, "earliest": mn, "latest": mx}
            except Exception as te:
                out[t] = {"error": str(te)}
        # Rows in the last 30 days (what the counter actually shows)
        try:
            out["visits_last_30d"] = conn.execute(
                "SELECT COUNT(*) FROM visits WHERE ts >= datetime('now','-30 days')").fetchone()[0]
            out["visits_last_7d"] = conn.execute(
                "SELECT COUNT(*) FROM visits WHERE ts >= datetime('now','-7 days')").fetchone()[0]
            out["server_now"] = conn.execute("SELECT datetime('now')").fetchone()[0]
        except Exception as e2:
            out["window_error"] = str(e2)
        # A quick test write, to prove logging works right now
        try:
            conn.execute("INSERT INTO visits (ip, path, ts, user_agent) VALUES ('diag-test','/diag',datetime('now'),'diag')")
            conn.commit()
            conn.execute("DELETE FROM visits WHERE ip='diag-test' AND path='/diag'")
            conn.commit()
            out["write_test"] = "ok"
        except Exception as we:
            out["write_test"] = "FAILED: " + str(we)
        conn.close()
    except Exception as e:
        out["fatal_error"] = str(e)
    return jsonify(out)

@app.route("/api/visitors/count")
def visitor_count():
    """Return visitor analytics stats for the last 30 days. Each piece is wrapped
    so one failing query degrades to 0 rather than blanking the whole counter."""
    unique_ips = total_views = avg_secs = ips_hr = 0
    countries = []
    try:
        conn = _vis_conn()
        try:
            v_row = conn.execute(
                "SELECT COUNT(DISTINCT ip), COUNT(*) FROM visits WHERE ts >= datetime('now','-30 days')").fetchone()
            unique_ips, total_views = int(v_row[0] or 0), int(v_row[1] or 0)
        except Exception: pass
        try:
            s_row = conn.execute(
                "SELECT AVG(total_seconds) FROM sessions WHERE started_at >= datetime('now','-30 days')").fetchone()
            avg_secs = round(float(s_row[0] or 0))
        except Exception: pass
        try:
            ips_hr = int(conn.execute(
                "SELECT COUNT(DISTINCT ip) FROM visits WHERE ts >= datetime('now','-1 hour')").fetchone()[0] or 0)
        except Exception: pass
        try:
            countries = conn.execute(
                "SELECT country, COUNT(*) cnt FROM ip_countries GROUP BY country ORDER BY cnt DESC LIMIT 5").fetchall()
        except Exception: countries = []
        conn.close()
    except Exception: pass
    try:
        all_res = _get_all_active_residents()
        total_reg = len(all_res)
        approved = sum(1 for r in all_res if r.get("immigration_approved"))
        pct = round(approved / total_reg * 100) if total_reg else 0
    except Exception:
        total_reg = 0; pct = 0
    return jsonify({
        "unique_ips_30d":       unique_ips,
        "total_views_30d":      total_views,
        "avg_session_secs_30d": avg_secs,
        "ips_per_hr":           ips_hr,
        "registered_residents": total_reg,
        "total_registered":     total_reg,
        "pct_registered":       pct,
        "top_countries": [{"country": r[0], "count": r[1]} for r in countries],
    })

@app.route("/api/visitors/count-legacy-unused")
def _visitor_count_legacy():
    return jsonify({})

@app.route("/api/me", methods=["POST"])
def api_me():
    """
    Unified session verification endpoint.
    POST {residentId, password}
    Returns: {valid, resId, name, email, isHexarchy, isArtCouncil, isDevCouncil, isCeo, corpId}
    Used by all pages to verify session and get permissions in one call.
    """
    try: data = request.get_json(force=True)
    except: return jsonify({"valid": False, "error": "Invalid request"}), 400
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    if not res_id or not pw_raw:
        return jsonify({"valid": False, "error": "Missing credentials"}), 400
    try: res_id_int = int(res_id)
    except: return jsonify({"valid": False, "error": "Invalid ID"}), 400
    _r = _auth_resident(res_id_int, pw_raw)
    if not _r: return jsonify({"valid": False, "error": "Auth failed"}), 401
    name  = f"{_r.get('first_name','')} {_r.get('last_name','')}".strip()
    email = str(_r.get("email",""))
    is_hex = _is_hexarchy_only(res_id_int, pw_raw)
    # Check artistic / dev council membership
    is_art = _is_council_member(res_id_int, pw_raw, "artistic")
    is_dev = _is_council_member(res_id_int, pw_raw, "dev")
    # Check CEO
    is_ceo = False; ceo_corp_id = None
    try:
        import sqlite3 as _s3
        sc = _s3.connect(os.path.join(BASE_DIR, "syndication.db")); sc.row_factory = _s3.Row
        cr = sc.execute("SELECT corp_id FROM corporations WHERE ceo_res_id=? LIMIT 1", (res_id_int,)).fetchone()
        if cr: is_ceo = True; ceo_corp_id = cr["corp_id"]
        sc.close()
    except: pass
    return jsonify({
        "valid": True, "resId": res_id_int, "name": name, "email": email,
        "isHexarchy": is_hex, "isArtCouncil": is_art, "isDevCouncil": is_dev,
        "isCeo": is_ceo, "corpId": ceo_corp_id
    })

# ── Phone Book ─────────────────────────────────────────────────────────────────
HEXARCHY_DB = os.path.join(BASE_DIR, "hexarchy.db")

def _pb_auth(data):
    """Phone book auth — password only. Uses SQLite."""
    res_id = data.get("residentId") or data.get("resident_id")
    pw_raw = str(data.get("password","")).strip()
    r = _auth_resident(res_id, pw_raw)
    if not r: return None, None
    name = f"{r.get('first_name','')} {r.get('last_name','')}".strip()
    return int(r["res_num"]), name

def _pb_conn():
    conn = sqlite3.connect(HEXARCHY_DB); conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS phone_book (
        res_id INTEGER PRIMARY KEY, anon INTEGER NOT NULL DEFAULT 0,
        name TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '',
        address TEXT NOT NULL DEFAULT '', email TEXT NOT NULL DEFAULT '',
        year_born INTEGER NOT NULL DEFAULT 0, net_worth TEXT NOT NULL DEFAULT '',
        sex TEXT NOT NULL DEFAULT '', rel_status TEXT NOT NULL DEFAULT '',
        weight_lbs REAL NOT NULL DEFAULT 0, weight_kg REAL NOT NULL DEFAULT 0,
        height_ft INTEGER NOT NULL DEFAULT 0, height_in INTEGER NOT NULL DEFAULT 0, height_cm REAL NOT NULL DEFAULT 0,
        steam TEXT NOT NULL DEFAULT '', youtube TEXT NOT NULL DEFAULT '',
        instagram TEXT NOT NULL DEFAULT '', twitter TEXT NOT NULL DEFAULT '',
        facebook TEXT NOT NULL DEFAULT '', tribe TEXT NOT NULL DEFAULT '',
        company TEXT NOT NULL DEFAULT '', industry TEXT NOT NULL DEFAULT '',
        movie1 TEXT NOT NULL DEFAULT '', movie2 TEXT NOT NULL DEFAULT '', movie3 TEXT NOT NULL DEFAULT '',
        band1  TEXT NOT NULL DEFAULT '', band2  TEXT NOT NULL DEFAULT '', band3  TEXT NOT NULL DEFAULT '',
        book1  TEXT NOT NULL DEFAULT '', book2  TEXT NOT NULL DEFAULT '', book3  TEXT NOT NULL DEFAULT '',
        hobby1 TEXT NOT NULL DEFAULT '', hobby2 TEXT NOT NULL DEFAULT '', hobby3 TEXT NOT NULL DEFAULT '',
        skill1 TEXT NOT NULL DEFAULT '', skill2 TEXT NOT NULL DEFAULT '', skill3 TEXT NOT NULL DEFAULT '',
        fav_quote TEXT NOT NULL DEFAULT '', fav_joke TEXT NOT NULL DEFAULT '', fav_pun TEXT NOT NULL DEFAULT '',
        organizations TEXT NOT NULL DEFAULT '[]',
        profile_pic TEXT NOT NULL DEFAULT '',
        photos TEXT NOT NULL DEFAULT '[]',
        video_mp4 TEXT NOT NULL DEFAULT '',
        public_fields TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT)""")
    conn.commit()
    for col_def in ["year_born INTEGER NOT NULL DEFAULT 0",
                    "net_worth TEXT NOT NULL DEFAULT ''",
                    "sex TEXT NOT NULL DEFAULT ''",
                    "rel_status TEXT NOT NULL DEFAULT ''",
                    "weight_lbs REAL NOT NULL DEFAULT 0",
                    "weight_kg REAL NOT NULL DEFAULT 0",
                    "height_ft INTEGER NOT NULL DEFAULT 0",
                    "height_in INTEGER NOT NULL DEFAULT 0",
                    "height_cm REAL NOT NULL DEFAULT 0",
                    "profile_pic TEXT NOT NULL DEFAULT ''",
                    "public_fields TEXT NOT NULL DEFAULT '[]'",
                    "industry TEXT NOT NULL DEFAULT ''",
                    "hobby1 TEXT NOT NULL DEFAULT ''",
                    "hobby2 TEXT NOT NULL DEFAULT ''",
                    "hobby3 TEXT NOT NULL DEFAULT ''",
                    "skill1 TEXT NOT NULL DEFAULT ''",
                    "skill2 TEXT NOT NULL DEFAULT ''",
                    "skill3 TEXT NOT NULL DEFAULT ''",
                    "fav_quote TEXT NOT NULL DEFAULT ''",
                    "fav_joke TEXT NOT NULL DEFAULT ''",
                    "fav_pun TEXT NOT NULL DEFAULT ''",
                    "photos TEXT NOT NULL DEFAULT '[]'",
                    "video_mp4 TEXT NOT NULL DEFAULT ''"]:
        try: conn.execute(f"ALTER TABLE phone_book ADD COLUMN {col_def}")
        except: pass
    conn.commit()
    return conn

@app.route("/api/visitors/monthly")
def visitor_monthly():
    """Returns per-day stats for the last 12 months (daily granularity, month labels on chart)."""
    try:
        import calendar
        conn = _vis_conn()
        rows = conn.execute("""
            SELECT
                strftime('%Y-%m-%d', ts) AS day,
                COUNT(DISTINCT ip)        AS unique_ips,
                COUNT(*)                  AS total_views
            FROM visits
            WHERE ts >= datetime('now','-12 months')
            GROUP BY day ORDER BY day
        """).fetchall()
        sess_rows = conn.execute("""
            SELECT
                strftime('%Y-%m-%d', started_at) AS day,
                AVG(total_seconds)                AS avg_secs,
                SUM(db_writes)                    AS total_writes,
                COUNT(DISTINCT ip)                AS unique_ips
            FROM sessions
            WHERE started_at >= datetime('now','-12 months')
            GROUP BY day ORDER BY day
        """).fetchall()
        conn.close()
        sess_map = {r[0]: {'avg_secs': r[1] or 0, 'total_writes': r[2] or 0, 'unique_ips': r[3] or 1}
                    for r in sess_rows}
        months = []
        for r in rows:
            day = r[0]; sm = sess_map.get(day, {})
            try:
                yr, mo, d = int(day[:4]), int(day[5:7]), int(day[8:10])
                # Show "Jan 2025" only on the 1st of each month, blank otherwise
                label = (calendar.month_abbr[mo] + ' ' + str(yr)) if d == 1 else day
            except Exception:
                label = day
            months.append({
                'month_label':      label,
                'day':              day,
                'unique_ips':       r[1],
                'total_views':      r[2],
                'avg_session_secs': round(sm.get('avg_secs', 0)),
                'db_writes':        sm.get('total_writes', 0)
            })
        return jsonify({"months": months})
    except Exception as e:
        return jsonify({"months": [], "error": str(e)})

@app.route("/visitors")
def visitors_page():
    return Response(open(os.path.join(BASE_DIR,"templates","visitors.html"),encoding="utf-8").read(), mimetype="text/html")

# ─────────────────────────────────────────────────────────────────────────────
@app.route("/sw.js")
def service_worker():
    resp = send_from_directory(BASE_DIR, "sw.js")
    resp.headers["Content-Type"]  = "application/javascript"
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp

@app.route("/ark.mp4")
def serve_video():
    path = os.path.join(BULK_DATA, "ark.mp4")
    base = BULK_DATA if os.path.exists(path) else BASE_DIR
    resp = send_from_directory(base, "ark.mp4", conditional=True)
    resp.headers["Accept-Ranges"]  = "bytes"
    resp.headers["Content-Type"]   = "video/mp4"
    resp.headers["Cache-Control"]  = "public, max-age=31536000, immutable"
    return resp

@app.route("/static/left_hand.jpg")
def serve_left_hand():
    return send_from_directory(BULK_DATA, "left_hand.jpg")

@app.route("/static/right_hand.jpg")
def serve_right_hand():
    return send_from_directory(BULK_DATA, "right_hand.jpg")

@app.route("/ark2.mp4")
def serve_video2():
    path = os.path.join(BULK_DATA, "Ark2.mp4")
    base = BULK_DATA if os.path.exists(path) else BASE_DIR
    resp = send_from_directory(base, "Ark2.mp4", conditional=True)
    resp.headers["Accept-Ranges"]  = "bytes"
    resp.headers["Content-Type"]   = "video/mp4"
    resp.headers["Cache-Control"]  = "public, max-age=31536000, immutable"
    return resp

# ── IP-based password attempt tracking ───────────────────────────────────────
_pw_attempts = {}   # { ip: {'count': n, 'window_start': t, 'locked_until': t} }
_pw_lock = threading.Lock()
_MAX_ATTEMPTS = 3
_WINDOW_SECS  = 5 * 60    # 5 minutes
_LOCKOUT_SECS = 15 * 60   # 15 minutes

def _get_client_ip():
    return request.headers.get("X-Forwarded-For", request.remote_addr or "unknown").split(",")[0].strip()

def _check_ip_lockout():
    """Returns (locked, seconds_remaining). Cleans up old entries."""
    ip = _get_client_ip()
    now = _time.time()
    with _pw_lock:
        rec = _pw_attempts.get(ip)
        if not rec:
            return False, 0
        if rec.get('locked_until', 0) > now:
            return True, int(rec['locked_until'] - now)
        # Window expired — reset
        if now - rec.get('window_start', 0) > _WINDOW_SECS:
            _pw_attempts.pop(ip, None)
            return False, 0
        return False, 0

def _record_failed_attempt():
    ip = _get_client_ip()
    now = _time.time()
    with _pw_lock:
        rec = _pw_attempts.setdefault(ip, {'count': 0, 'window_start': now, 'locked_until': 0})
        # Reset window if expired
        if now - rec['window_start'] > _WINDOW_SECS:
            rec['count'] = 0
            rec['window_start'] = now
            rec['locked_until'] = 0
        rec['count'] += 1
        if rec['count'] >= _MAX_ATTEMPTS:
            rec['locked_until'] = now + _LOCKOUT_SECS

def _clear_failed_attempts():
    ip = _get_client_ip()
    with _pw_lock:
        _pw_attempts.pop(ip, None)

@app.route("/verify-password", methods=["POST"])
def verify_password_route():
    try:    data=request.get_json(force=True)
    except: return jsonify({"valid":False}),400
    res_id=data.get("residentId"); pw_raw=str(data.get("password","")).strip()
    if not res_id or not pw_raw: return jsonify({"valid":False,"error":"Missing credentials"}),400
    ok, rid, name = cal_verify_password(res_id, pw_raw)
    if not ok: return jsonify({"valid":False,"error":name}),401
    return jsonify({"valid":True,"residentId":rid,"firstName":str(name).split(" ")[0],"lastName":" ".join(str(name).split(" ")[1:])})

@app.route("/login-by-email", methods=["POST"])
def login_by_email():
    data = request.get_json(force=True)
    email = str(data.get('email','')).strip().lower()
    password = str(data.get('password','')).strip()
    matched = None
    conn = _res_db()
    if conn:
        try:
            row = conn.execute('SELECT res_num FROM residents WHERE LOWER(email)=?', (email,)).fetchone()
            if row: matched = row[0]
        finally: conn.close()
    else:
        wb = load_wb()
        if wb:
            for row in wb[RES_SHEET].iter_rows(min_row=2, values_only=True):
                if str(row[COL['email']-1] or '').strip().lower() == email:
                    matched = row[COL['res_num']-1]; break
    r = _auth_resident(matched, password)
    if not r: return jsonify(valid=False,error='Invalid credentials. Legacy accounts require the offline password upgrade.'),401
    return jsonify(valid=True,residentId=int(r['res_num']),firstName=r.get('first_name',''),lastName=r.get('last_name',''))


@app.route("/forgot-password", methods=["POST"])
def forgot_password():
    """Look up a resident by email, generate a reset token, and send a recovery email."""
    try:    data = request.get_json(force=True)
    except: return jsonify({"ok": False, "error": "Invalid request"}), 400
    email_raw = str(data.get("email", "")).strip().lower()
    if not email_raw:
        return jsonify({"ok": False, "error": "Email address required."}), 400

    wb = load_wb()
    if not wb: return jsonify({"ok": False, "error": "Database unavailable."}), 500

    found_res = None; found_name = None
    # Try SQLite first (fast)
    conn = _res_db()
    if conn:
        try:
            row = conn.execute(
                "SELECT res_num, first_name, alive FROM residents WHERE LOWER(email)=? AND alive=1",
                (email_raw,)
            ).fetchone()
            conn.close()
            if row:
                found_res  = int(row[0])
                found_name = str(row[1] or "").strip() or "Resident"
        except: conn.close()

    if not found_res:
        # Excel fallback
        ws = wb[RES_SHEET]
        for row in ws.iter_rows(min_row=2, values_only=True):
            dr = row[COL["res_num"]-1]; da = row[COL["alive"]-1]; em = row[COL["email"]-1]
            if not isinstance(dr,(int,float)): continue
            if not em or str(em).strip().lower() != email_raw: continue
            if not is_active(da): continue
            found_res  = int(dr)
            found_name = str(row[COL["first_name"]-1] or "").strip() or "Resident"
            break

    # Always return success to prevent email enumeration
    if not found_res:
        return jsonify({"ok": True, "message": "If that email is registered, you will receive a message shortly."})

    if not SMTP_USER or not SMTP_PASSWORD:
        return jsonify({"ok": False, "error": "Email is not configured on this server. Please contact your administrator directly."}), 503

    # Generate a one-time reset token (expires in 1 hour)
    token = _create_reset_token(found_res, email_raw)
    reset_url = f"{ARK_BASE_URL}/reset-password?token={token}"

    subject  = "Ark Citizen Portal — Account Recovery"
    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:0;background:#0a0e1a;font-family:Georgia,serif">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#0a0e1a;padding:40px 0">
    <tr><td align="center">
      <table width="520" cellpadding="0" cellspacing="0"
             style="background:linear-gradient(160deg,#111827,#0a0e1a);border:1px solid #3a3010;border-radius:6px;overflow:hidden">
        <tr><td style="height:3px;background:linear-gradient(90deg,transparent,#c9a84c,transparent)"></td></tr>
        <tr><td style="padding:28px 36px 18px;text-align:center">
          <div style="font-size:11px;letter-spacing:.25em;text-transform:uppercase;color:#6b7a9c;margin-bottom:8px">The Ark · Citizen Services</div>
          <div style="font-size:22px;color:#e8d9b0;letter-spacing:.06em">Account Recovery</div>
        </td></tr>
        <tr><td style="padding:0 36px"><div style="height:1px;background:#3a3010"></div></td></tr>
        <tr><td style="padding:24px 36px;color:#c9b87a;font-size:15px;line-height:1.7">
          <p style="margin:0 0 16px">Dear {found_name},</p>
          <p style="margin:0 0 16px">
            We received a password reset request for your Citizen Portal account.
            Your Resident Number is listed below.
          </p>
          <!-- Res# box -->
          <table width="100%" cellpadding="0" cellspacing="0" style="margin:20px 0">
            <tr><td style="background:rgba(201,168,76,.08);border:1px solid rgba(201,168,76,.3);
                           border-radius:4px;padding:18px;text-align:center">
              <div style="font-size:11px;letter-spacing:.2em;text-transform:uppercase;color:#6b7a9c;margin-bottom:6px">Your Resident Number</div>
              <div style="font-size:36px;font-weight:700;color:#c9a84c;letter-spacing:.1em">#{found_res}</div>
            </td></tr>
          </table>
          <p style="margin:0 0 20px">
            Click the button below to choose a new password. This link is valid for
            <strong style="color:#e8d9b0">one hour</strong> and can only be used once.
          </p>
          <!-- Reset button -->
          <table width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 24px">
            <tr><td align="center">
              <a href="{reset_url}"
                 style="display:inline-block;padding:14px 36px;
                        background:linear-gradient(135deg,#3a2f0f,#c9a84c);
                        color:#080807;font-family:Georgia,serif;font-size:14px;
                        font-weight:700;letter-spacing:.15em;text-transform:uppercase;
                        text-decoration:none;border-radius:3px">
                Reset My Password →
              </a>
            </td></tr>
          </table>
          <p style="margin:0 0 12px;font-size:13px;color:#6b7a9c">
            If the button doesn't work, copy and paste this link into your browser:
          </p>
          <p style="margin:0 0 20px;font-size:12px;word-break:break-all">
            <a href="{reset_url}" style="color:#c9a84c">{reset_url}</a>
          </p>
          <p style="margin:0 0 16px">
            If you did not request this email, no action is needed — your account remains unchanged
            and this link will expire on its own.
          </p>
          <p style="margin:0">Sincerely,<br>
            <strong style="color:#e8d9b0">The Ark Citizen Services</strong>
          </p>
        </td></tr>
        <tr><td style="padding:0 36px"><div style="height:1px;background:#3a3010"></div></td></tr>
        <tr><td style="padding:14px 36px;text-align:center">
          <div style="font-size:10px;color:#3a4a6a;letter-spacing:.1em">
            This is an automated message from the Ark Citizen Portal. Do not reply.
          </div>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""

    plain_body = (
        f"Dear {found_name},\n\n"
        f"Your Resident Number is: #{found_res}\n\n"
        f"To reset your password, visit this link (valid for 1 hour):\n{reset_url}\n\n"
        "If you did not request this, no action is needed.\n\n"
        "— The Ark Citizen Services"
    )

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"]    = f"Ark Citizen Services <{SMTP_FROM}>"
        msg["To"]      = email_raw
        msg.attach(MIMEText(plain_body, "plain"))
        msg.attach(MIMEText(html_body, "html"))
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASSWORD)
            s.sendmail(SMTP_FROM, [email_raw], msg.as_string())
    except Exception as ex:
        print(f"[FORGOT-PW] SMTP error: {type(ex).__name__}: {ex}")
        return jsonify({"ok": False, "error": f"Failed to send email: {type(ex).__name__}: {ex}"}), 503

    return jsonify({"ok": True, "message": "If that email is registered, you will receive a message shortly."})


@app.route("/reset-password", methods=["GET"])
def reset_password_page():
    """Serve the password reset form for a given token."""
    token = request.args.get("token", "").strip()
    # Peek at the token without consuming it
    with _reset_tokens_lock:
        entry = _reset_tokens.get(token)
        valid = entry is not None and entry["expires_at"] >= _time.time()
    if not valid:
        return """<!DOCTYPE html><html><head><meta charset="utf-8">
        <title>Link Expired — Ark Citizen Portal</title>
        <style>body{background:#0a0e1a;color:#c9b87a;font-family:Georgia,serif;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
        .box{text-align:center;max-width:400px;padding:40px;border:1px solid #3a3010;border-radius:5px;background:#111827}
        h2{color:#e8d9b0;margin-bottom:12px}p{color:#6b7a9c;line-height:1.6}
        a{color:#c9a84c;text-decoration:none}</style></head>
        <body><div class="box"><h2>Link Expired or Invalid</h2>
        <p>This password reset link has already been used or has expired.<br>
        Reset links are valid for one hour.</p>
        <p style="margin-top:24px"><a href="/citizen_portal">← Back to Citizen Portal</a></p>
        </div></body></html>""", 410

    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Reset Password — Ark Citizen Portal</title>
  <link href="https://fonts.googleapis.com/css2?family=Josefin+Sans:wght@300;400;600&family=Spectral:ital,wght@0,400;0,600;1,400&display=swap" rel="stylesheet">
  <style>
    :root{{--gold:#c9a84c;--gold-light:#e8c96a;--navy:#0a0e1a;--cream:#e8d9b0;--muted:#6b7a9c;--border:#3a3010;--red:#c0392b;--green:#6fcf97}}
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{background:var(--navy);color:var(--cream);font-family:'Spectral',serif;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}}
    .card{{background:linear-gradient(160deg,#111827,#0a0e1a);border:1px solid var(--border);border-radius:5px;padding:36px;max-width:380px;width:100%;position:relative}}
    .card::before{{content:'';position:absolute;top:0;left:0;right:0;height:3px;background:linear-gradient(90deg,transparent,var(--gold),transparent);border-radius:5px 5px 0 0}}
    .eyebrow{{font-family:'Josefin Sans',sans-serif;font-size:.58rem;letter-spacing:.22em;text-transform:uppercase;color:var(--muted);text-align:center;margin-bottom:6px}}
    h1{{font-size:1.4rem;color:var(--cream);text-align:center;margin-bottom:24px;letter-spacing:.04em}}
    label{{font-family:'Josefin Sans',sans-serif;font-size:.6rem;letter-spacing:.17em;text-transform:uppercase;color:var(--gold);display:block;margin-bottom:5px}}
    input{{width:100%;background:rgba(10,14,26,.7);border:1px solid var(--border);border-radius:2px;padding:10px 13px;color:var(--cream);font-family:'Spectral',serif;font-size:.95rem;outline:none;margin-bottom:16px;transition:border-color .2s}}
    input:focus{{border-color:var(--gold)}}
    .btn{{width:100%;background:linear-gradient(135deg,#3a2f0f,var(--gold));border:none;border-radius:2px;padding:12px;color:#080807;font-family:'Spectral',serif;font-size:.75rem;font-weight:700;letter-spacing:.2em;text-transform:uppercase;cursor:pointer;transition:all .25s}}
    .btn:hover{{filter:brightness(1.1);transform:translateY(-1px)}}
    .btn:disabled{{opacity:.55;cursor:not-allowed;transform:none}}
    .err{{display:none;padding:9px 12px;margin-bottom:14px;border:1px solid rgba(192,57,43,.5);border-radius:2px;background:rgba(192,57,43,.08);color:#e07070;font-size:.8rem;font-style:italic}}
    .err.show{{display:block}}
    .ok{{display:none;padding:9px 12px;margin-bottom:14px;border:1px solid rgba(111,207,151,.4);border-radius:2px;background:rgba(111,207,151,.07);color:#7fd5a0;font-size:.8rem}}
    .ok.show{{display:block}}
    .hint{{font-size:.72rem;color:var(--muted);margin-bottom:14px;line-height:1.5}}
    .back{{text-align:center;margin-top:18px;font-family:'Josefin Sans',sans-serif;font-size:.58rem;letter-spacing:.1em}}
    .back a{{color:var(--muted);text-decoration:none}}
    .back a:hover{{color:var(--gold-light)}}
  </style>
</head>
<body>
  <div class="card">
    <div class="eyebrow">Ark · Citizen Services</div>
    <h1>Reset Password</h1>
    <div class="err" id="err"></div>
    <div class="ok"  id="ok"></div>
    <div id="form-body">
      <div class="hint">Choose a new password for your Citizen Portal account. Must be at least 6 characters.</div>
      <label>New Password</label>
      <input type="password" id="pw1" placeholder="New password" minlength="6" onkeydown="if(event.key==='Enter')submit()">
      <label>Confirm Password</label>
      <input type="password" id="pw2" placeholder="Confirm new password" onkeydown="if(event.key==='Enter')submit()">
      <button class="btn" id="btn" onclick="submit()">Set New Password →</button>
    </div>
    <div class="back"><a href="/citizen_portal">← Back to Citizen Portal</a></div>
  </div>
  <script>
    const TOKEN = {repr(token)};
    async function submit() {{
      const pw1 = document.getElementById('pw1').value;
      const pw2 = document.getElementById('pw2').value;
      const err = document.getElementById('err');
      const ok  = document.getElementById('ok');
      err.classList.remove('show'); ok.classList.remove('show');
      if (!pw1 || pw1.length < 6) {{ err.textContent='Password must be at least 6 characters.'; err.classList.add('show'); return; }}
      if (pw1 !== pw2) {{ err.textContent='Passwords do not match.'; err.classList.add('show'); return; }}
      const btn = document.getElementById('btn');
      btn.disabled = true; btn.textContent = 'Saving…';
      try {{
        const r = await fetch('/reset-password', {{
          method: 'POST',
          headers: {{'Content-Type': 'application/json'}},
          body: JSON.stringify({{token: TOKEN, password: pw1}})
        }});
        const d = await r.json();
        if (d.ok) {{
          ok.textContent = '✓ Password updated! You can now log in with your new password.';
          ok.classList.add('show');
          document.getElementById('form-body').style.display = 'none';
        }} else {{
          err.textContent = d.error || 'Reset failed.';
          err.classList.add('show');
          btn.disabled = false; btn.textContent = 'Set New Password →';
        }}
      }} catch(e) {{
        err.textContent = 'Cannot reach server.';
        err.classList.add('show');
        btn.disabled = false; btn.textContent = 'Set New Password →';
      }}
    }}
  </script>
</body>
</html>"""


@app.route("/reset-password", methods=["POST"])
def reset_password_submit():
    """Consume a reset token and update the resident's password."""
    try:    data = request.get_json(force=True)
    except: return jsonify({"ok": False, "error": "Invalid request"}), 400
    token   = str(data.get("token", "")).strip()
    pw_raw  = str(data.get("password", "")).strip()
    if not token or not pw_raw:
        return jsonify({"ok": False, "error": "Missing token or password."}), 400
    if len(pw_raw) < 6:
        return jsonify({"ok": False, "error": "Password must be at least 6 characters."}), 400

    token_data = _consume_reset_token(token)
    if token_data is None:
        return jsonify({"ok": False, "error": "This reset link has expired or already been used."}), 410
    res_id = token_data["res_id"]

    wb = load_wb()
    if not wb: return jsonify({"ok": False, "error": "Database unavailable."}), 500
    ws = wb[RES_SHEET]
    ph = hash_pin(pw_raw)
    for row in ws.iter_rows(min_row=2):
        dr = row[COL["res_num"]-1].value
        if not isinstance(dr, (int, float)): continue
        if int(dr) != res_id: continue
        row[COL["password"]-1].value = ph
        wb.save(EXCEL_FILE)
        _db_write_field(res_id, "password", ph)
        print(f"[RESET-PW] Password reset for Res#{res_id}")
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "Resident not found."}), 404


@app.route("/api/resident-summary", methods=["POST"])
def resident_summary():
    """Return net payment data for citizen portal display."""
    try:    data = request.get_json(force=True)
    except: return jsonify({"error": "Invalid request"}), 400
    res_id  = str(data.get("residentId", "")).strip()
    pw_raw  = str(data.get("password", "")).strip()
    if not res_id or not pw_raw:
        return jsonify({"error": "Missing credentials"}), 400
    try: res_id_int = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    _r = _auth_resident(res_id_int, pw_raw)
    if not _r: return jsonify({"error": "Auth failed"}), 401
    fn = _r.get("first_name",""); ln = _r.get("last_name","")
    yb = _r.get("year_born") or 1990
    dis = _r.get("disabled",0); dep = _r.get("deputy","")
    sex = _r.get("sex","M") or "M"
    sq1 = _r.get("sqft1",0); sq2 = _r.get("sqft2",0)
    sides = _r.get("hex_sides",0); shared = _r.get("shared",1) or 1
    wm = _r.get("wealth_m",0)
    # Parse child dates from SQLite stored values
    cdates = []
    for ck in ["child1","child2","child3","child4","child5"]:
        raw = _r.get(ck)
        cdates.append(parse_date(raw) if raw else None)
    try:
        result = calc_net(
            yb, bool(dis), bool(dep), str(sex),
            cdates, float(sq1 or 0), float(sq2 or 0),
            int(sides or 0), int(shared or 1),
            float(wm or 0), parse_date(_r.get("mort_date")), parse_date(_r.get("marriage_date"))
        )
    except Exception as e:
        result = {"net_tax": 0, "a19": 0}
    a19      = result.get("a19", 0)
    net      = result.get("net_tax", 0)
    from ark_budget import result_balance
    adjusted = result_balance(result, a19)
    ref_val   = int(_r.get("ref_checked", 0) or 0)
    immig_val = int(_r.get("immigration_approved", 0) or 0)
    return jsonify({
        "resId": res_id_int, "firstName": str(fn or ""), "lastName": str(ln or ""),
        "netPayment": round(net, 2), "a19": round(a19, 6), "adjustedPayment": adjusted,
        "alive": True,
        "refChecked": 1 if ref_val == 1 else 0,
        "refCheckedRaw": ref_val,
        "immigrationInterview": 1 if immig_val == 1 else 0,
        "immigrationInterviewRaw": immig_val,
        "bchAddress": str(_r.get("bch_address","")).strip() or None,
    })

@app.route("/api/resident-fields", methods=["POST"])
def resident_fields():
    """Return current field values for a target resident. Requires hexarchy/auditor auth."""
    try:    data = request.get_json(force=True)
    except: return jsonify({"error": "Invalid request"}), 400
    caller_id = data.get("residentId")
    pw_raw    = str(data.get("password", "")).strip()
    target_id = data.get("targetResidentId")
    if not caller_id or not pw_raw or not target_id:
        return jsonify({"error": "Missing credentials or target ID"}), 400
    try: caller_int = int(caller_id); target_int = int(target_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    _r = _auth_resident(caller_int, pw_raw)
    if not _r: return jsonify({"error": "Auth failed"}), 401
    # Check hexarchy/auditor
    is_authorized = False
    wb = load_wb()
    if not wb: return jsonify({"error": "Database unavailable"}), 500
    ws = wb[RES_SHEET]
    if "Gov Employees" in wb.sheetnames:
        ws_gov = wb["Gov Employees"]
        for gov_row in ws_gov.iter_rows(min_row=2, values_only=True):
            gov_res = gov_row[1]
            active = str(gov_row[7] or "").strip().lower() if len(gov_row) > 7 else ""
            pos = str(gov_row[4] or "").strip().lower() if len(gov_row) > 4 else ""
            hexarchy = str(gov_row[8] or "").strip().lower() if len(gov_row) > 8 else ""
            if not isinstance(gov_res, (int, float)): continue
            if int(gov_res) != caller_int: continue
            if active not in ("yes","y","true","1"): continue
            if hexarchy in ("yes","y","true","1") or "auditor" in pos:
                is_authorized = True; break
    if not is_authorized:
        return jsonify({"error": "Not authorized — must be Hexarchy or Auditor"}), 403
    # Get target resident fields
    FIELD_MAP = {
        "email": COL["email"], "last_name": COL["last_name"], "first_name": COL["first_name"],
        "address": COL.get("address", 7), "year_born": COL["year_born"], "sex": COL["sex"],
        "sqft1": COL["sqft1"], "sqft2": COL["sqft2"], "hex_sides": COL["hex_sides"],
        "shared": COL["shared"], "wealth_m": COL["wealth_m"], "mort_date": COL["mort_date"],
        "spouse_id": COL["spouse_id"], "marriage_date": COL["marriage_date"],
        "child1": COL["child1"], "child2": COL["child2"], "child3": COL["child3"],
        "child4": COL["child4"], "child5": COL["child5"],
        "jury": COL["jury"], "deputy": COL["deputy"], "disabled": COL["disabled"],
        "bch": COL["bch"], "ref1": COL.get("ref1", 94), "ref2": COL.get("ref2", 95),
        "phone": COL.get("phone", 93),
    }
    for row in ws.iter_rows(min_row=2, values_only=True):
        dr = row[COL["res_num"]-1]
        if not isinstance(dr, (int, float)) or int(dr) != target_int: continue
        fn = str(row[COL["first_name"]-1] or ""); ln = str(row[COL["last_name"]-1] or "")
        fields = {}
        for fname, col_idx in FIELD_MAP.items():
            val = row[col_idx - 1] if col_idx - 1 < len(row) else None
            if isinstance(val, (datetime.datetime, datetime.date)):
                val = val.strftime("%Y-%m-%d")
            elif val is not None:
                val = str(val)
            fields[fname] = val or ""
        return jsonify({"found": True, "resId": target_int,
                        "name": f"{fn} {ln}".strip(), "fields": fields})
    return jsonify({"error": f"Target Res#{target_int} not found"}), 404

@app.route("/last-month-budget")
def last_month_budget_page():
    return Response(open(os.path.join(BASE_DIR,"templates","last_month_budget.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/last-month-budget")
def last_month_budget():
    """Return last month's budget with UBI, charity, salaries, projects breakdown."""
    # ── Budget multiplier from budget_history ─────────────────────────────────
    multiplier = 100.0; multiplier_frac = 1.0
    total_budget = 0.0; citizen_count = 0; per_capita = 0.0
    bconn = _res_db()
    if bconn:
        try:
            brow = bconn.execute(
                "SELECT multiplier, total_usd, citizens, per_capita FROM budget_history ORDER BY year DESC, month DESC LIMIT 1"
            ).fetchone()
            if brow:
                multiplier     = float(brow[0]) if brow[0] is not None else 100.0
                total_budget   = float(brow[1] or 0)
                citizen_count  = int(brow[2] or 0)
                per_capita     = float(brow[3] or 0)
            multiplier_frac = multiplier / 100.0
        except Exception as e:
            print(f"[WARN] budget multiplier fetch: {e}")
        finally:
            bconn.close()

    # ── Resident UBI / tax scan ───────────────────────────────────────────────
    residents_data = _get_all_active_residents()
    residents = []; ubi_total = 0.0; ubi_count = 0
    benefit_cents = dict(ubi=0, mortgage=0, disability=0, other=0)
    all_rates = []
    for r in residents_data:
        rn  = r.get("res_num"); fn = r.get("first_name",""); ln = r.get("last_name","")
        result = calc_net(r.get('year_born') or 1990, bool(r.get('disabled')), bool(r.get('deputy')),
                          r.get('sex') or 'M', [parse_date(r.get('child'+str(i))) for i in range(1,6)],
                          float(r.get('sqft1') or 0), float(r.get('sqft2') or 0),
                          int(r.get('hex_sides') or 0), int(r.get('shared') or 1),
                          float(r.get('wealth_m') or 0), parse_date(r.get('mort_date')), parse_date(r.get('marriage_date')))
        from ark_budget import result_balance
        n = result['net_tax']
        m = result_balance(result, multiplier_frac)
        tax_total = sum(float(result.get(k) or 0) for k in
                        ('child_tax', 'sunlight_tax', 'prop_tax', 'wealth_tax',
                         'charity_tax', 'public_projects_tax'))
        ubi = max(0, m)
        # Use the portal's UBI eligibility rules and the displayed multiplier.
        eligibility = r if 'ref_checked' in r else (_get_resident(rn) or {})
        has_bch = bool(str(eligibility.get("bch_address") or "").strip())
        active_ubi = (is_active(eligibility.get('alive')) and has_bch and ubi > 0
                      and str(eligibility.get('ref_checked') or '').strip() == '1'
                      and str(eligibility.get('immigration_approved') or '').strip() == '1')
        if active_ubi:
            ubi_count += 1
            # Show benefit allocations before tax deductions. Scale each
            # resident's components once, then sum integer cents.
            for category, fields in {
                'ubi': ('ubi',), 'mortgage': ('mort_assist',),
                'disability': ('disability_pay',),
                'other': ('maternity', 'marriage_bonus', 'deputy_pay'),
            }.items():
                for field in fields:
                    benefit_cents[category] += round(float(result.get(field) or 0) * multiplier_frac * 100)
        if n > 0: all_rates.append(n)
        residents.append({"resId": int(rn), "name": (fn+" "+ln).strip(), "n": n, "m": m,
                          "ubi": ubi, "activeUbi": active_ubi, "taxes": round(tax_total, 2),
                          "personalBalance": result_balance(result, result.get("a19", multiplier_frac))})

    # ── Gov Employee Salaries ─────────────────────────────────────────────────
    salary_total = 0.0; salary_count = 0
    # The roster endpoint supplies the exact rows and eligibility used by
    # the Gov Employees page's UBI-Viable Payroll total. No second SQL filter.
    employee_response = app.make_response(api_gov_employees())
    if employee_response.status_code != 200:
        return jsonify(error='Government employee data is unavailable. Please try again.'), 503
    employees = employee_response.get_json()
    if not isinstance(employees, list):
        return jsonify(error='Government employee data is unavailable.'), 503
    for employee in employees:
        if employee.get('ubiViable'):
            salary_total += float(employee.get('salary') or 0)
            salary_count += 1

    # ── Charity Market Budget ─────────────────────────────────────────────────
    charity_total = 0.0
    try:
        with get_election_db() as ec:
            voters = ec.execute(
                "SELECT COUNT(*) FROM resident_ballots WHERE voted_charity=1"
            ).fetchone()[0]
        import datetime as _dt2
        cur_year = _dt2.date.today().year
        eligible = sum(
            1 for r in residents_data
            if isinstance(r.get("year_born"),(int,float))
            and 20 <= (cur_year - int(r["year_born"])) <= 70
        )
        participation = voters / eligible if eligible > 0 else 0
        charity_rate  = min(participation * 20.0, 20.0) / 100.0
        tax_base = sum(
            float(r.get("charity_tax",0) or 0) + float(r.get("property_tax",0) or 0) +
            float(r.get("sunlight_tax",0) or 0) + float(r.get("wealth_tax_amount",0) or 0)
            for r in residents_data
        )
        charity_total = tax_base * charity_rate * multiplier_frac
    except Exception:
        charity_total = sum(float(r.get("charity_tax",0) or 0) for r in residents_data) * multiplier_frac

    # ── Large Public Projects ─────────────────────────────────────────────────
    project_total = 0.0
    try:
        import sqlite3 as _sq, datetime as _dtp
        pc = _sq.connect(PROJECTS_DB)
        now = _dtp.datetime.now()
        rows_p = pc.execute(
            "SELECT SUM(amount_usd) FROM project_accruals WHERE run_year=? AND run_month=?",
            (now.year, now.month)
        ).fetchone()
        project_total = float(rows_p[0] or 0)
        pc.close()
    except Exception: pass

    # ── Totals ────────────────────────────────────────────────────────────────
    benefits = {key: cents / 100 for key, cents in benefit_cents.items()}
    ubi_total_r  = sum(benefit_cents.values()) / 100
    charity_r    = round(charity_total, 2)
    salary_r     = round(salary_total, 2)
    project_r    = round(project_total, 2)
    grand_total  = round(ubi_total_r + charity_r + salary_r + project_r, 2)
    active_count = ubi_count
    per_cap      = round(grand_total / active_count, 2) if active_count else 0

    # Taxpayers are ranked by the taxes they owe, not by their net balance.
    # The previous code displayed -result_balance(), which mixed benefits and
    # the budget multiplier into a number labelled as a tax amount.
    taxpayers = sorted([r for r in residents if r["personalBalance"] < 0],
                       key=lambda r: r["personalBalance"])[:50]
    receivers  = sorted([r for r in residents if r["activeUbi"]], key=lambda r: r["m"], reverse=True)[:50]
    spending = [dict(key='charity', label='Charity', amount=charity_r),
                dict(key='government', label='Government employees', amount=salary_r),
                dict(key='ubi', label='Citizen benefits: UBI', amount=benefits['ubi']),
                dict(key='mortgage', label='Citizen benefits: Mortgage assistance', amount=benefits['mortgage']),
                dict(key='disability', label='Citizen benefits: Disability', amount=benefits['disability']),
                dict(key='other', label='Citizen benefits: Other', amount=benefits['other']),
                dict(key='projects', label='Large public projects', amount=project_r)]
    for item in spending:
        item['percent'] = round(item['amount'] / grand_total * 100, 4) if grand_total > 0 else 0

    return jsonify({
        "totalBudget":    round(total_budget, 2),
        "citizenCount":   active_count,
        "perCapita":      per_cap,
        "benefitBreakdown": benefits,
        "spendingBreakdown": spending,
        "benefitsPercent": round(ubi_total_r / grand_total * 100, 4) if grand_total > 0 else 0,
        "multiplier":     round(multiplier, 4),
        "ubiTotal":       ubi_total_r,
        "ubiCount":       ubi_count,
        "charityTotal":   charity_r,
        "salaryTotal":    salary_r,
        "salaryCount":    salary_count,
        "projectTotal":   project_r,
        "grandTotal":     grand_total,
        "grandPerCapita": per_cap,
        "activeCount":    active_count,
        "taxpayers": [{"resId": r["resId"], "name": r["name"],
                       "amount": r["personalBalance"], "netBalance": r["personalBalance"]} for r in taxpayers],
        "receivers":  [{"resId": r["resId"], "name": r["name"], "amount": r["m"]} for r in receivers],
    })



@app.route("/api/election/eligibility", methods=["POST"])
def election_eligibility():
    """Check if resident is eligible to vote: alive, age 20-70, not voted yet this election."""
    try:    data = request.get_json(force=True)
    except: return jsonify({"eligible": False, "error": "Invalid request"}), 400
    res_id_raw = data.get("residentId")
    pin_raw    = str(data.get("pin", "")).strip()
    pw_raw     = str(data.get("password", "")).strip()
    if not res_id_raw or not (pin_raw or pw_raw):
        return jsonify({"eligible": False, "error": "Resident ID and PIN required."}), 400
    try: res_id_int = int(res_id_raw)
    except: return jsonify({"eligible": False, "error": "Resident ID must be a number."}), 400
    _r = _auth_resident(res_id_int, pw_raw or pin_raw)
    if not _r: return jsonify({"eligible": False, "error": "Auth failed. Check your password."}), 401
    if not is_active(_r.get("alive")): return jsonify({"eligible": False, "error": "Resident is not active."}), 403
    yb = _r.get("year_born")
    if not yb: return jsonify({"eligible": False, "error": "Year of birth not on file."}), 400
    age = datetime.date.today().year - int(yb)
    if age < 20 or age > 70: return jsonify({"eligible": False, "error": f"Age {age} is outside the eligible range (20–70)."}), 403
    elc = _r.get("election_year_voted","")
    this_year = str(datetime.date.today().year)
    if str(elc or "").strip() == this_year:
        return jsonify({"eligible": False, "alreadyVoted": True, "error": "You have already voted in this election cycle."}), 409
    return jsonify({"eligible": True, "residentId": int(_r["res_num"]),
                    "firstName": str(_r.get("first_name","")), "lastName": str(_r.get("last_name","")),
                    "age": age})

@app.route("/api/hexarchy-check", methods=["POST"])
def hexarchy_check():
    """Check if the logged-in resident is a hexarchy member (for gov employees edit access)."""
    try:    data = request.get_json(force=True)
    except: return jsonify({"isHexarchy": False, "error": "Invalid request"}), 400
    res_id  = data.get("residentId")
    pw_raw  = str(data.get("password", "")).strip()
    if not res_id or not pw_raw:
        return jsonify({"isHexarchy": False, "error": "Missing credentials"}), 400
    # Verify password first
    try: res_id_int = int(res_id)
    except: return jsonify({"isHexarchy": False, "error": "Invalid ID"}), 400
    _r = _auth_resident(res_id_int, pw_raw)
    if not _r: return jsonify({"isHexarchy": False, "error": "Auth failed"}), 401
    is_hex = _is_hexarchy_only(res_id_int, pw_raw)
    return jsonify({"isHexarchy": is_hex})




@app.route("/api/phonebook/list", methods=["POST"])
def phonebook_list():
    data = request.get_json(force=True)
    rid, err = _pb_auth(data)
    if not rid:
        if err == "immigration":
            return jsonify({"error":"Cool kids only (requires immigration approval)"}), 403
        return jsonify({"error": err}), 401
    cached = _cache.get('phonebook_list')
    if cached is not None: return jsonify(cached)
    conn = _pb_conn()
    rows = conn.execute("SELECT * FROM phone_book ORDER BY name").fetchall()
    conn.close()
    entries = []
    for r in rows:
        rd = dict(r)
        for field in ("organizations", "photos", "public_fields"):
            try: rd[field] = json.loads(rd.get(field) or "[]")
            except: rd[field] = []
        # Ensure no None values that break JS
        for field in ("video_mp4", "profile_pic"):
            if rd.get(field) is None: rd[field] = ""
        entries.append(rd)
    data = {"entries": entries}
    _cache.set('phonebook_list', data, ttl=30)
    return jsonify(data)

@app.route("/api/phonebook/my", methods=["POST"])
def phonebook_my():
    data = request.get_json(force=True)
    rid, err = _pb_auth(data)
    if not rid: return jsonify({"error": err}), 401
    conn = _pb_conn()
    row = conn.execute("SELECT * FROM phone_book WHERE res_id=?", (rid,)).fetchone()
    conn.close()
    if not row: return jsonify({"entry": {}})
    rd = dict(row)
    try: rd["organizations"] = json.loads(rd.get("organizations") or "[]")
    except: rd["organizations"] = []
    try: rd["photos"] = json.loads(rd.get("photos") or "[]")
    except: rd["photos"] = []
    return jsonify({"entry": rd})

@app.route("/api/pb/media/<path:filename>")
def pb_media(filename):
    """Serve phone book media files (videos, images). Supports range requests for video."""
    PB_MEDIA_DIR = os.path.join(BULK_DATA, "PhoneBook_Media")
    safe = os.path.basename(filename)
    fp = os.path.join(PB_MEDIA_DIR, safe)
    if not os.path.exists(fp): return jsonify({"error": "Not found"}), 404
    ext = os.path.splitext(safe)[1].lower().lstrip(".")
    mime = {"mp4": "video/mp4", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png"}.get(ext, "application/octet-stream")
    return send_from_directory(PB_MEDIA_DIR, safe, mimetype=mime, conditional=True)

@app.route("/api/phonebook/save", methods=["POST"])
def phonebook_save():
    data = request.get_json(force=True)
    rid, err = _pb_auth(data)
    if not rid:
        if err == "immigration":
            return jsonify({"error":"Cool kids only (requires immigration approval)"}), 403
        return jsonify({"error": err}), 401
    orgs = json.dumps([str(o).strip()[:100] for o in (data.get("organizations") or []) if str(o).strip()][:10])
    pub_fields = json.dumps([str(f).strip() for f in (data.get("public_fields") or []) if str(f).strip()][:6])
    pic = str(data.get("profile_pic") or "")[:600000]
    photos = json.dumps([str(p)[:600000] for p in (data.get("photos") or []) if str(p).strip()][:6])
    # Video: if a new base64 data URI is sent, save to disk and store filename
    video_raw = str(data.get("video_mp4") or "")
    if video_raw.startswith("data:video"):
        try:
            PB_MEDIA_DIR = os.path.join(BULK_DATA, "PhoneBook_Media")
            os.makedirs(PB_MEDIA_DIR, exist_ok=True)
            b64data = video_raw.split(",", 1)[1] if "," in video_raw else video_raw
            vfname = f"pb_vid_{rid}_{uuid.uuid4().hex[:8]}.mp4"
            with open(os.path.join(PB_MEDIA_DIR, vfname), "wb") as vf:
                vf.write(base64.b64decode(b64data))
            video = f"/api/pb/media/{vfname}"
        except Exception as e:
            print(f"[WARN] PB video save failed: {e}")
            video = ""
    else:
        video = video_raw[:300]  # store existing filename URL as-is
    def s(k, mx=120): return str(data.get(k,"") or "").strip()[:mx]
    conn = _pb_conn()
    yr = int(data.get("year_born") or 0)
    conn.execute("""INSERT INTO phone_book
        (res_id,anon,name,phone,address,email,year_born,net_worth,sex,rel_status,weight_lbs,weight_kg,height_ft,height_in,height_cm,
         steam,youtube,instagram,twitter,facebook,tribe,company,industry,
         movie1,movie2,movie3,band1,band2,band3,book1,book2,book3,
         hobby1,hobby2,hobby3,skill1,skill2,skill3,
         fav_quote,fav_joke,fav_pun,
         organizations,profile_pic,photos,video_mp4,public_fields,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))
        ON CONFLICT(res_id) DO UPDATE SET
        anon=excluded.anon, name=excluded.name, phone=excluded.phone,
        address=excluded.address, email=excluded.email,
        year_born=excluded.year_born, net_worth=excluded.net_worth, sex=excluded.sex, rel_status=excluded.rel_status,
        weight_lbs=excluded.weight_lbs, weight_kg=excluded.weight_kg,
        height_ft=excluded.height_ft, height_in=excluded.height_in, height_cm=excluded.height_cm,
        steam=excluded.steam, youtube=excluded.youtube, instagram=excluded.instagram,
        twitter=excluded.twitter, facebook=excluded.facebook,
        tribe=excluded.tribe, company=excluded.company, industry=excluded.industry,
        movie1=excluded.movie1, movie2=excluded.movie2, movie3=excluded.movie3,
        band1=excluded.band1, band2=excluded.band2, band3=excluded.band3,
        book1=excluded.book1, book2=excluded.book2, book3=excluded.book3,
        hobby1=excluded.hobby1, hobby2=excluded.hobby2, hobby3=excluded.hobby3,
        skill1=excluded.skill1, skill2=excluded.skill2, skill3=excluded.skill3,
        fav_quote=excluded.fav_quote, fav_joke=excluded.fav_joke, fav_pun=excluded.fav_pun,
        organizations=excluded.organizations,
        profile_pic=excluded.profile_pic, photos=excluded.photos, video_mp4=excluded.video_mp4,
        public_fields=excluded.public_fields,
        updated_at=datetime('now')""",
        (rid, 1 if data.get("anon") else 0,
         s("name"), s("phone"), s("address"), s("email"),
         yr, s("net_worth"), s("sex",2), s("rel_status",30),
         float(data.get("weight_lbs") or 0), float(data.get("weight_kg") or 0),
         int(data.get("height_ft") or 0), int(data.get("height_in") or 0), float(data.get("height_cm") or 0),
         s("steam"), s("youtube",200), s("instagram"), s("twitter"),
         s("facebook",200), s("tribe"), s("company"), s("industry"),
         s("movie1"), s("movie2"), s("movie3"),
         s("band1"),  s("band2"),  s("band3"),
         s("book1"),  s("book2"),  s("book3"),
         s("hobby1"), s("hobby2"), s("hobby3"),
         s("skill1"), s("skill2"), s("skill3"),
         s("fav_quote",500), s("fav_joke",500), s("fav_pun",500),
         orgs, pic, photos, video, pub_fields))
    conn.commit(); conn.close()
    _cache.invalidate("phonebook_list")
    return jsonify({"success": True})

@app.route("/api/phonebook/delete", methods=["POST"])
def phonebook_delete():
    data = request.get_json(force=True)
    rid, err = _pb_auth(data)
    if not rid: return jsonify({"error": err}), 401
    target = data.get("targetResId")
    try: target = int(target)
    except: target = rid
    # Only allow deleting own entry (or admin)
    if target != rid:
        return jsonify({"error": "You can only delete your own listing."}), 403
    conn = _pb_conn()
    conn.execute("DELETE FROM phone_book WHERE res_id=?", (target,))
    conn.commit(); conn.close()
    _cache.invalidate("phonebook_list")
    return jsonify({"success": True})





@app.route("/register", methods=["POST"])
def register():
    try:    data=request.get_json(force=True)
    except: data=request.form.to_dict()
    for f in["firstName","lastName","email","yearBorn","sex"]:
        if not str(data.get(f,"")).strip():
            return jsonify({"success":False,"error":f"Missing: {f}"}),400
    # NOTE: the old 4-digit PIN was replaced by a password. This check used to
    # reference an undefined `pin_raw`, which raised NameError on EVERY signup.
    _pw = str(data.get("password", "")).strip()
    if len(_pw) < 12:
        return jsonify({"success":False,"error":"Password must be at least 12 characters."}),400
    wb=load_wb()
    if not wb: return jsonify({"success":False,"error":"Excel file not found."}),500
    ws=wb[RES_SHEET]; ensure_headers(ws)
    for row in ws.iter_rows(min_row=2,min_col=COL["email"],max_col=COL["email"],values_only=True):
        if row[0] and str(row[0]).strip().lower()==data["email"].strip().lower():
            return jsonify({"success":False,"error":"Email already registered."}),409
    # One resident per BCH receiving address. Benefits/UBI pay out to this
    # address, so a shared address would misroute one resident's money to
    # another. Reject a duplicate at signup.
    _bch_in = data.get("bchAddress","")
    if str(_bch_in).strip():
        _owner = _bch_address_owner(_bch_in)
        if _owner is not None:
            return jsonify({"success":False,
                "error":f"That BCH address is already assigned to resident #{_owner}. Each resident needs their own address."}),409
    res_num=get_next_res_num(ws); new_row=get_last_data_row(ws)+1
    cr=data.get("children",[])
    if isinstance(cr,str):
        try: cr=json.loads(cr)
        except: cr=[]
    child_dates,child_cells=[],[]
    for ch in cr[:5]:
        dob=(ch.get("dob","") if isinstance(ch,dict) else "").strip()
        d=parse_date(dob)
        if d: child_dates.append(d); child_cells.append(d)
        else: child_cells.append(None)
    while len(child_cells)<5: child_cells.append(None)
    sex=data["sex"].upper(); year_born=int(data["yearBorn"])
    disabled=data.get("disabled")=="yes"; deputy=data.get("deputy")=="yes"
    jury=1 if data.get("juryDuty")=="yes" else 0
    sqft1=float(data.get("sqft1") or 0); sqft2=float(data.get("sqft2") or 0)
    sides=int(data.get("hexSides") or 0); shared=int(data.get("sharedHousing") or 1)
    wm=float(data.get("wealthM") or 0)
    marr_date=parse_date(data.get("marriageDate"))
    mort_date=parse_date(data.get("mortDate"))
    r1f=data.get("ref1First","").strip(); r1l=data.get("ref1Last","").strip()
    r2f=data.get("ref2First","").strip(); r2l=data.get("ref2Last","").strip()
    phone=str(data.get("phone","")).strip()
    password_raw=str(data.get("password","")).strip()
    taxes=calc_net(year_born,disabled,deputy,sex,child_dates,sqft1,sqft2,sides,shared,wm,mort_date,marr_date)

    def W(k,v,fmt=None):
        c=ws.cell(row=new_row,column=COL[k],value=v)
        if fmt: c.number_format=fmt

    W("res_num",res_num)
    if password_raw: W("password",hash_pin(password_raw))
    W("email",data["email"].strip()); W("last_name",data["lastName"].strip())
    W("first_name",data["firstName"].strip())
    W("address",data.get("address","").strip() or None)
    W("year_born",year_born); W("sex",sex); W("alive",1)
    W("disabled",1 if disabled else 0)
    W("hex_sides",sides or None); W("shared",shared)
    for key,val in zip(["child1","child2","child3","child4","child5"],child_cells):
        if val: W(key,val,"MM/DD/YY")
    W("spouse_id",data.get("spouseId","").strip() or None)
    if marr_date: W("marriage_date",marr_date,"MM/DD/YY")
    if mort_date: W("mort_date",mort_date,"MM/DD/YY")
    W("jury",jury); W("deputy",1 if deputy else 0)
    W("wealth_m",wm or None)
    W("bch",data.get("bchAddress","").strip() or None)
    W("phone",phone or None)
    W("ref1",f"{r1f} {r1l}".strip() or None)
    W("ref2",f"{r2f} {r2l}".strip() or None)
    W("ref_checked",0)
    for col_idx,formula in excel_formulas(new_row).items():
        ws.cell(row=new_row,column=col_idx,value=formula)
    for col in range(1,100):
        c=ws.cell(row=new_row,column=col)
        if c.value is not None: c.font=Font(name="Arial",size=10)
    try: wb.save(EXCEL_FILE)
    except PermissionError: return jsonify({"success":False,"error":"Close Excel first."}),500
    # ── Write to residents.db (SQLite) ─────────────────────────────────────────
    _db_insert_resident({
        "res_num": res_num, "password": hash_pin(password_raw) if password_raw else "",
        "email": data["email"].strip(), "last_name": data["lastName"].strip(),
        "first_name": data["firstName"].strip(),
        "address": data.get("address","").strip(),
        "year_born": year_born, "sex": sex, "alive": 1,
        "disabled": 1 if disabled else 0,
        "hex_sides": sides or 0, "shared": shared,
        "child1": child_cells[0].isoformat() if child_cells[0] else "",
        "child2": child_cells[1].isoformat() if len(child_cells)>1 and child_cells[1] else "",
        "child3": child_cells[2].isoformat() if len(child_cells)>2 and child_cells[2] else "",
        "child4": child_cells[3].isoformat() if len(child_cells)>3 and child_cells[3] else "",
        "child5": child_cells[4].isoformat() if len(child_cells)>4 and child_cells[4] else "",
        "spouse_id": int(data.get("spouseId","").strip() or 0) if data.get("spouseId","").strip().isdigit() else 0,
        "marriage_date": str(marr_date) if marr_date else "",
        "mort_date": str(mort_date) if mort_date else "",
        "want_jury_duty": str(jury), "deputy": str(1 if deputy else 0),
        "wealth_m": wm or 0, "bch_address": data.get("bchAddress","").strip(),
        "phone": phone or "", "ref1": f"{r1f} {r1l}".strip(),
        "ref2": f"{r2f} {r2l}".strip(), "ref_checked": 0,
        "taxes_owed": 0, "immigration_approved": 0,
        "net_tax": taxes.get("net_tax",0), "payment_ubi": taxes.get("ubi",0),
    })
    print(f"[+] #{res_num} {data['firstName']} {data['lastName']}  net={taxes['net_tax']}")
    return jsonify({"success":True,"residentId":res_num,"taxes":taxes})


@app.route("/verify-pin",methods=["POST"])
def verify_pin():
    """Verify password (PIN removed, uses password). Uses SQLite."""
    try: data=request.get_json(force=True)
    except: return jsonify({"valid":False,"error":"Invalid request"}),400
    res_id=data.get("residentId"); pw_raw=str(data.get("password",data.get("pin",""))).strip()
    ok, rid, name = cal_verify_password(res_id, pw_raw)
    if not ok: return jsonify({"valid":False,"error":name}),401
    return jsonify({"valid":True,"residentId":rid,"firstName":name.split(" ")[0],"lastName":" ".join(name.split(" ")[1:])})


@app.route("/check-references",methods=["POST"])
def check_references():
    """Look up reference residents by name. Uses SQLite."""
    try: data = request.get_json(force=True)
    except: return jsonify({"error":"Invalid request"}),400
    r1f = str(data.get("ref1First","")).strip().lower()
    r1l = str(data.get("ref1Last","")).strip().lower()
    r2f = str(data.get("ref2First","")).strip().lower()
    r2l = str(data.get("ref2Last","")).strip().lower()
    all_res = _get_all_active_residents()
    found1 = None; found2 = None
    for r in all_res:
        fn = str(r.get("first_name","")).strip().lower()
        ln = str(r.get("last_name","")).strip().lower()
        if r1f and r1l and fn == r1f and ln == r1l: found1 = r["res_num"]
        if r2f and r2l and fn == r2f and ln == r2l: found2 = r["res_num"]
    ok1 = bool(found1) if (r1f or r1l) else True
    ok2 = bool(found2) if (r2f or r2l) else True
    # The signup page checks data.success — it was missing from this response,
    # so every reference check read as a failure.
    missing = []
    if not ok1: missing.append(f"{str(data.get('ref1First','')).strip()} {str(data.get('ref1Last','')).strip()}".strip())
    if not ok2: missing.append(f"{str(data.get('ref2First','')).strip()} {str(data.get('ref2Last','')).strip()}".strip())
    err = ""
    if missing:
        err = ("No resident found named " + " or ".join(x for x in missing if x) +
               ". Check the spelling, or leave the reference fields blank to skip this step.")
    return jsonify({"success": ok1 and ok2, "error": err,
                    "ref1Found": found1, "ref2Found": found2,
                    "ref1Ok": ok1, "ref2Ok": ok2})


@app.route("/update",methods=["POST"])
def update_field():
    try:    data=request.get_json(force=True)
    except: return jsonify({"success":False,"error":"Invalid request"}),400
    res_id=data.get("residentId"); field=str(data.get("field","")).strip(); value=data.get("value","")
    target_res_id = data.get("targetResidentId") or res_id  # edit someone else, or yourself
    reason=str(data.get("reason","")).strip()
    pw_raw=str(data.get("password","")).strip()
    if not res_id or not field: return jsonify({"success":False,"error":"Missing fields."}),400
    ALLOWED={k for k in COL if k not in("res_num","alive","ref_checked","taxes_owed","last_paid","election_col")}
    if field not in ALLOWED: return jsonify({"success":False,"error":f"Field '{field}' not updatable."}),400
    wb=load_wb()
    if not wb: return jsonify({"success":False,"error":"Database unavailable."}),500
    ws=wb[RES_SHEET]
    _r = _auth_resident(res_id, pw_raw)
    if not _r: return jsonify({"success":False,"error":"Auth failed."}),401
    # Self-service: an authenticated resident may change their OWN BCH payout
    # address without being on the Hexarchy or an Auditor. Everything else still
    # requires official review.
    SELF_EDITABLE = {"bch"}
    is_self_edit = (str(target_res_id) == str(res_id)) and (field in SELF_EDITABLE)
    # Check caller is Hexarchy or Auditor — use SQLite (fast)
    is_authorized = is_self_edit or _is_hexarchy_only(res_id, pw_raw)
    if not is_authorized:
        conn = _res_db()
        if conn:
            try:
                rows = conn.execute(
                    "SELECT active, position FROM gov_employees WHERE res_num=?", (int(res_id),)
                ).fetchall()
                conn.close()
                for row in rows:
                    if str(row[0] or "").strip().lower() not in ("yes","y","true","1"): continue
                    if "auditor" in str(row[1] or "").lower():
                        is_authorized = True; break
            except: conn.close()
    if not is_authorized:
        return jsonify({"success":False,"error":"You can only change your own BCH address here. Other fields require the Hexarchy or an Auditor."}),403
    # One resident per BCH receiving address (benefits/UBI pay out here, so a
    # shared address misroutes money). Block assigning an address another
    # resident already uses. Editing the target's own record is fine.
    if field == "bch" and str(value).strip():
        _owner = _bch_address_owner(value, exclude_res=int(target_res_id))
        if _owner is not None:
            return jsonify({"success":False,
                "error":f"That BCH address is already assigned to resident #{_owner}. Each resident needs their own address."}),409
    # Find TARGET resident — use SQLite, fall back to Excel
    target_row = None; resident_name = ""
    _t = _get_resident(int(target_res_id))
    if _t:
        resident_name = f"{_t.get('first_name','')} {_t.get('last_name','')}".strip()
        # Still need the Excel row number for the cell write
        for row in ws.iter_rows(min_row=2):
            dr = row[COL["res_num"]-1].value
            if not isinstance(dr,(int,float)): continue
            if int(dr) != int(target_res_id): continue
            target_row = row[0].row; break
    if not target_row: return jsonify({"success":False,"error":f"Target Res#{target_res_id} not found."}),404
    def parse_val(f,raw):
        raw=str(raw).strip()
        if f in("sqft1","sqft2","shared","hex_sides","year_born","jury","deputy","disabled","wealth_m"):
            try: return float(raw) if "." in raw else int(raw)
            except: return None
        if f in("mort_date","marriage_date","child1","child2","child3","child4","child5"):
            return parse_date(raw)
        if f=="password":
            if len(raw)<6: raise ValueError("Password must be at least 6 characters.")
            return hash_pin(raw)
        return raw or None
    try: parsed=parse_val(field,value)
    except ValueError as e: return jsonify({"success":False,"error":str(e)}),400
    cell=ws.cell(row=target_row,column=COL[field])
    old_val=cell.value; cell.value=parsed
    if isinstance(parsed,datetime.date): cell.number_format="MM/DD/YY"
    cell.font=Font(name="Arial",size=10)
    def rv(k):
        v=ws.cell(row=target_row,column=COL[k]).value
        return v.date() if isinstance(v,datetime.datetime) else v
    def rdate(k): v=rv(k); return v if isinstance(v,datetime.date) else None
    taxes=calc_net(rv("year_born") or 1990,bool(rv("disabled")),bool(rv("deputy")),str(rv("sex") or "M"),
        [rdate(k) for k in("child1","child2","child3","child4","child5") if rdate(k)],
        float(rv("sqft1") or 0),float(rv("sqft2") or 0),int(rv("hex_sides") or 0),
        int(rv("shared") or 1),float(rv("wealth_m") or 0),rdate("mort_date"),rdate("marriage_date"))
    try: wb.save(EXCEL_FILE)
    except PermissionError: return jsonify({"success":False,"error":"Close Excel first."}),500
    # ── Mirror to residents.db ─────────────────────────────────────────────────
    _db_write_field(int(target_res_id), field, parsed)
    write_update_log(target_res_id,resident_name,field,old_val,parsed,reason,editor_id=int(res_id))
    # Hex audit log — only when hexarchy makes the change
    if is_authorized and _is_hexarchy_only(res_id, pw_raw):
        try:
            caller_info = _get_lookup_resident(int(res_id))
            caller_name = caller_info["name"] if caller_info else f"Res#{res_id}"
            display_before = str(old_val) if old_val not in (None,"") else "(blank)"
            display_after  = str(value)   if value  not in (None,"") else "(blank)"
            if field in ("password",): display_before = "••••••"; display_after = "••••••"
            hex_audit_log(int(res_id), caller_name, "Field Update",
                          int(target_res_id), resident_name, field, display_before, display_after)
        except Exception as _ae: print(f"[AUDIT LOG WARN] {_ae}")
    return jsonify({"success":True,"taxes":taxes})


def _tax_authenticated_resident(data):
    # The server-side portal session is authoritative. Local-storage metadata
    # may be absent or stale after navigating to another page.
    from flask import g
    session = getattr(g, 'ark_session', None)
    if session:
        return _auth_resident(session['rid'], SESSION_MARKER)
    return _auth_resident(data.get('residentId'), str(data.get('password','')).strip())

@app.route('/api/portal-session')
def portal_session():
    r = _tax_authenticated_resident({})
    if not r: return jsonify(error='Portal session unavailable.'),401
    return jsonify(resId=int(r['res_num']),name=(str(r.get('first_name') or '')+' '+str(r.get('last_name') or '')).strip(),password=SESSION_MARKER)

def _resident_tax_summary(r):
    """Current estimate is separate from the stored accumulated balance."""
    from ark_budget import result_balance
    result = calc_net(r.get('year_born') or 1990, bool(r.get('disabled')), bool(r.get('deputy')),
                      r.get('sex') or 'M', [parse_date(r.get('child'+str(i))) for i in range(1,6)],
                      float(r.get('sqft1') or 0),float(r.get('sqft2') or 0),
                      int(r.get('hex_sides') or 0),int(r.get('shared') or 1),float(r.get('wealth_m') or 0),
                      parse_date(r.get('mort_date')),parse_date(r.get('marriage_date')))
    multiplier = result['a19']
    benefit_keys = [('ubi','UBI'),('disability_pay','Disability'),('deputy_pay','Deputy'),
                    ('maternity','Maternity'),('marriage_bonus','Marriage'),('mort_assist','Mortgage assistance')]
    tax_keys = [('prop_tax','Property'),('sunlight_tax','Sunlight'),('child_tax','Children'),
                ('wealth_tax','Wealth'),('charity_tax','Charity'),('public_projects_tax','Public projects')]
    benefits = [dict(label=label,amount=round(float(result.get(key) or 0),2)) for key,label in benefit_keys]
    taxes = [dict(label=label,amount=round(float(result.get(key) or 0),2)) for key,label in tax_keys]
    gross = round(sum(i['amount'] for i in benefits),2)
    tax_total = round(sum(i['amount'] for i in taxes),2)
    net = result_balance(result,multiplier)
    principal = max(0,round(float(r.get('taxes_owed') or 0),2))
    days, fee_pct, total, months = calc_late_fee(principal,r.get('last_paid') or '')
    return dict(principal=principal,late_fee=round(total-principal,2),total_due=total,fee_pct=fee_pct,
                days_since_payment=days,months_since_payment=months,last_paid=r.get('last_paid') or None,
                as_of=datetime.date.today().isoformat(),benefits=benefits,taxes=taxes,
                gross_benefits=gross,multiplier=multiplier,adjusted_benefits=round(gross*multiplier,2),
                monthly_taxes=tax_total,monthly_balance=net,monthly_tax_due=max(0,-net),monthly_benefit_due=max(0,net))

@app.route("/taxes-owed",methods=["POST"])
def taxes_owed():
    try:    data=request.get_json(force=True)
    except: return jsonify({"error":"Invalid request"}),400
    r = _tax_authenticated_resident(data)
    if not r: return jsonify({"error":"Auth failed"}),401
    res_id = int(r['res_num'])
    taxes_val  = float(r.get("taxes_owed") or 0)
    last_paid  = r.get("last_paid") or ""
    bch_addr   = str(r.get("bch_address") or "").strip()
    summary = _resident_tax_summary(r)
    total, fee_pct = summary['total_due'], summary['fee_pct']
    months_late, days_late = summary['months_since_payment'], summary['days_since_payment']
    fn = str(r.get("first_name") or ""); ln = str(r.get("last_name") or "")
    memo = f"Ark Tax Payment - {fn} {ln}".strip() + f" Res#{res_id}"
    return jsonify({
        "success":         True,
        "taxes_owed_usd":  round(taxes_val, 2),
        "total_with_fee":  round(total, 2),
        "fee_pct":         fee_pct,
        "months_late":     months_late,
        "days_late":       days_late,
        "bch_address":     BCH_SYSTEM_ADDRESS,
        "payment_memo":    memo,
        "summary":         summary,
    })

@app.route("/check-bch-balance", methods=["GET"])
def check_bch_balance():
    """Check BCH system wallet balance via Blockchair."""
    import urllib.request, json as _json
    try:
        url = f"https://blockchair.com/bitcoin-cash/dashboards/address/{BCH_SYSTEM_ADDRESS}?limit=1"
        req = urllib.request.Request(url, headers={"User-Agent": "ArkRegistry/1.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = _json.loads(r.read())
        balance_sat = data.get("data", {}).get(BCH_SYSTEM_ADDRESS, {}).get("address", {}).get("balance", 0)
        return jsonify({"success": True, "balance_bch": balance_sat / 1e8, "address": BCH_SYSTEM_ADDRESS})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 502


@app.route("/verify-bch-payment", methods=["POST"])
def verify_bch_payment():
    return payment_unavailable()


@app.route("/confirm-payment",methods=["POST"])
def confirm_payment():
    return payment_unavailable()


@app.route("/stats")
def stats():
    residents = _get_all_active_residents()
    return jsonify({"total_residents": len(residents)})

@app.route("/payment_history/<int:res_id>")
@app.route("/payment_history/me", defaults={'res_id': None})
def payment_history_page(res_id):
    return Response(open(os.path.join(BASE_DIR,"templates","payment_history.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/payment_history/<int:res_id>", methods=["POST"])
@app.route("/api/payment_history/me", defaults={'res_id': None}, methods=["POST"])
def api_payment_history(res_id):
    """Return payment history for a resident. Private: own res#, Hexarchy, or Auditors."""
    data = request.get_json(force=True)
    viewer_pw  = str(data.get("password", "")).strip()
    # Authenticate viewer
    _r = _tax_authenticated_resident(data)
    if not _r: return jsonify({"error": "Auth failed"}), 401
    viewer_id = int(_r['res_num'])
    from flask import g
    if getattr(g,'ark_session',None): viewer_pw = SESSION_MARKER
    if res_id is None: res_id = viewer_id
    # Permission: own record, Hexarchy, or Auditor
    allowed = (viewer_id == res_id)
    if not allowed:
        allowed = _is_auditor_or_hexarchy(viewer_id,viewer_pw)
    if not allowed: return jsonify({"error": "Access denied"}), 403

    # Get taxes owed, monthly rate, and all rates for percentile
    taxes_owed = 0; monthly_rate = 0; resident_name = ""
    all_rates = []
    _r = _get_resident(res_id)
    if not _r: return jsonify(error='Resident not found.'),404
    summary = _resident_tax_summary(_r)
    if _r:
        fn = str(_r.get("first_name","") or ""); ln = str(_r.get("last_name","") or "")
        resident_name = (fn + " " + ln).strip()
        taxes_owed = float(_r.get("taxes_owed") or 0)
        monthly_rate = summary['monthly_tax_due']

    # Calculate percentile (what % of residents pay less than this resident)
    percentile = None
    if all_rates and monthly_rate > 0:
        below = sum(1 for r in all_rates if r < monthly_rate)
        percentile = round(100.0 * below / len(all_rates), 1)

    # Get payment history from dedicated tax_payments.db
    payments = []
    try:
        conn = sqlite3.connect(TAX_PAYMENTS_DB); conn.row_factory = sqlite3.Row
        conn.execute("""CREATE TABLE IF NOT EXISTS payment_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, res_id INTEGER NOT NULL,
            paid_at TEXT NOT NULL DEFAULT (datetime('now')),
            amount_usd REAL NOT NULL DEFAULT 0, amount_bch REAL NOT NULL DEFAULT 0,
            txhash TEXT NOT NULL DEFAULT '', is_project INTEGER NOT NULL DEFAULT 0,
            project_id INTEGER, receipt_id TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '')""")
        rows = conn.execute("SELECT * FROM payment_history WHERE res_id=? ORDER BY paid_at DESC", (res_id,)).fetchall()
        for r in rows: payments.append(dict(r))
        conn.close()
        tax_service = app.extensions.get('tax_payments')
        if tax_service:
            payments.extend(tax_service.receipts(res_id))
            payments.sort(key=lambda p: str(p.get('paid_at') or ''), reverse=True)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    return jsonify({
        "resId": res_id,
        "name": resident_name,
        "taxes_owed": taxes_owed,
        "monthly_rate": monthly_rate,
        "yearly_rate": round(monthly_rate * 12, 2),
        "percentile": percentile,
        "payments": payments,
        "summary": summary,
    })




# ══════════════════════════════════════════════════════════════════════════════
# COMMUNITY CALENDAR  — /calendar  (SQLite backend, no extra BAT files)
# ══════════════════════════════════════════════════════════════════════════════

CALENDAR_DB  = os.path.join(BASE_DIR, "Calendar.db")
EVENT_IMG_DIR = os.path.join(BULK_DATA, "Event_JPGs")
os.makedirs(EVENT_IMG_DIR, exist_ok=True)

def cal_db():
    """Open calendar DB and ensure schema exists."""
    conn = sqlite3.connect(CALENDAR_DB)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            date          TEXT    NOT NULL,
            time          TEXT    DEFAULT '',
            title         TEXT    NOT NULL,
            location      TEXT    DEFAULT '',
            description   TEXT    DEFAULT '',
            creator_res_id INTEGER NOT NULL,
            creator_name  TEXT    NOT NULL,
            created_at    TEXT    NOT NULL,
            image_filename TEXT   DEFAULT NULL
        );
        CREATE TABLE IF NOT EXISTS interested (
            event_id INTEGER NOT NULL,
            res_id   INTEGER NOT NULL,
            PRIMARY KEY (event_id, res_id)
        );
        CREATE INDEX IF NOT EXISTS idx_events_date ON events(date);
    """)
    if 'price' not in {r[1] for r in c.execute('PRAGMA table_info(events)')}:
        try:c.execute('ALTER TABLE events ADD COLUMN price REAL NOT NULL DEFAULT 0')
        except sqlite3.OperationalError:
            if 'price' not in {r[1] for r in c.execute('PRAGMA table_info(events)')}:raise
    conn.commit()
    return conn

def cal_verify_pin(res_id_raw, pin_raw):
    """PIN auth — now just wraps password auth since PINs are removed."""
    return cal_verify_password(res_id_raw, pin_raw)

def cal_verify_password(res_id_raw, pw_raw):
    r = _auth_resident(res_id_raw, pw_raw)
    if not r: return False, None, 'Invalid credentials or session. Legacy accounts require the offline password upgrade.'
    return True, int(r['res_num']), f"{r.get('first_name','')} {r.get('last_name','')}".strip()


def _verify_resident_auth(data):
    """Try password auth first, fall back to PIN. Returns (ok, res_id, name_or_error)."""
    pw_raw = str(data.get("password", "")).strip()
    if pw_raw:
        return cal_verify_password(data.get("resId") or data.get("residentId"), pw_raw)
    pin_raw = str(data.get("pin", "")).strip()
    return cal_verify_pin(data.get("resId") or data.get("residentId"), pin_raw)

@app.route("/calendar")
def calendar_page():
    return Response(open(os.path.join(BASE_DIR,"templates","calendar.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/cal/auth", methods=["POST"])
def cal_auth():
    try: data = request.get_json(force=True)
    except: return jsonify({"success": False, "error": "Invalid request"}), 400
    ok, res_id, info = _verify_resident_auth(data)
    if not ok:
        return jsonify({"success": False, "error": info}), 401
    return jsonify({"success": True, "resId": res_id, "name": info})

@app.route("/api/cal/month", methods=["GET"])
def cal_month():
    try:
        y = int(request.args.get("y", datetime.date.today().year))
        m = int(request.args.get("m", datetime.date.today().month))
    except:
        return jsonify({"error": "Bad params"}), 400
    start = f"{y:04d}-{m:02d}-01"
    import calendar as _cal
    last_day = _cal.monthrange(y, m)[1]
    end = f"{y:04d}-{m:02d}-{last_day:02d}"
    conn = cal_db()
    rows = conn.execute(
        "SELECT date, COUNT(*) as cnt FROM events WHERE date >= ? AND date <= ? GROUP BY date",
        (start, end)
    ).fetchall()
    conn.close()
    return jsonify({r["date"]: r["cnt"] for r in rows})

@app.route("/api/cal/day", methods=["GET"])
def cal_day():
    try:
        y = int(request.args.get("y")); m = int(request.args.get("m")); d = int(request.args.get("d"))
        date_str = f"{y:04d}-{m:02d}-{d:02d}"
    except:
        return jsonify({"error": "Bad params"}), 400
    res_id = request.args.get("resId", type=int)
    conn = cal_db()
    events = conn.execute(
        "SELECT e.*, (SELECT COUNT(*) FROM interested WHERE event_id=e.id) as interested_count "
        "FROM events e WHERE e.date=? ORDER BY interested_count DESC, e.time ASC, e.id ASC",
        (date_str,)
    ).fetchall()
    result = []
    for ev in events:
        is_int = False
        if res_id:
            row = conn.execute("SELECT 1 FROM interested WHERE event_id=? AND res_id=?", (ev["id"], res_id)).fetchone()
            is_int = row is not None
        result.append({
            "id": ev["id"], "date": ev["date"], "time": ev["time"], "title": ev["title"],
            "location": ev["location"], "description": ev["description"],
            "creator_res_id": ev["creator_res_id"], "creator_name": ev["creator_name"],
            "created_at": ev["created_at"], "image_filename": ev["image_filename"],
            "price": ev["price"], "interested_count": ev["interested_count"], "is_interested": is_int
        })
    conn.close()
    return jsonify(result)

@app.route("/api/cal/event/<int:event_id>", methods=["GET"])
def cal_event(event_id):
    res_id = request.args.get("resId", type=int)
    conn = cal_db()
    ev = conn.execute(
        "SELECT e.*, (SELECT COUNT(*) FROM interested WHERE event_id=e.id) as interested_count "
        "FROM events e WHERE e.id=?", (event_id,)
    ).fetchone()
    if not ev:
        conn.close()
        return jsonify({"error": "Event not found"}), 404
    is_int = False
    if res_id:
        row = conn.execute("SELECT 1 FROM interested WHERE event_id=? AND res_id=?", (event_id, res_id)).fetchone()
        is_int = row is not None
    result = {
        "id": ev["id"], "date": ev["date"], "time": ev["time"], "title": ev["title"],
        "location": ev["location"], "description": ev["description"],
        "creator_res_id": ev["creator_res_id"], "creator_name": ev["creator_name"],
        "created_at": ev["created_at"], "image_filename": ev["image_filename"],
        "price": ev["price"], "interested_count": ev["interested_count"], "is_interested": is_int
    }
    conn.close()
    return jsonify(result)

@app.route("/api/cal/event", methods=["POST"])
def cal_create_event():
    try: data = request.get_json(force=True)
    except: return jsonify({"success": False, "error": "Invalid request"}), 400
    ok, res_id, name = _verify_resident_auth(data)
    if not ok:
        return jsonify({"success": False, "error": name}), 401
    title = str(data.get("title", "")).strip()[:50]
    if not title:
        return jsonify({"success": False, "error": "Title is required."}), 400
    date_str = str(data.get("date", "")).strip()
    try: datetime.date.fromisoformat(date_str)
    except: return jsonify({"success": False, "error": "Invalid date."}), 400
    time_str = str(data.get("time", "")).strip()[:10]
    location = str(data.get("location", "")).strip()[:200]
    description = str(data.get("description", "")).strip()[:1000]
    image_filename = str(data.get("image_filename", "") or "").strip() or None
    try:
        price=float(data.get('price',0))
        if not math.isfinite(price) or price<0 or price>1000000:raise ValueError()
        price=round(price,2)
    except (ValueError,TypeError):return jsonify(error='Enter a valid non-negative price in dollars.'),400
    now = datetime.datetime.now()
    now_str = now.isoformat(timespec="seconds")
    # ── 4-event-per-month limit ──────────────────────────────────────────
    month_start = now.strftime("%Y-%m-01")
    next_m = now.month % 12 + 1
    next_y = now.year + (1 if now.month == 12 else 0)
    month_end = f"{next_y}-{next_m:02d}-01"
    conn = cal_db()
    count = conn.execute(
        "SELECT COUNT(*) as c FROM events WHERE creator_res_id=? AND created_at>=? AND created_at<?",
        (res_id, month_start, month_end)
    ).fetchone()["c"]
    if count >= 4:
        conn.close()
        return jsonify({"success": False, "error": "Limit reached — you may only post 4 events per month."}), 400
    cur = conn.execute(
        "INSERT INTO events (date, time, title, location, description, creator_res_id, creator_name, created_at, image_filename, price) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (date_str, time_str, title, location, description, res_id, name, now_str, image_filename, price)
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return jsonify({"success": True, "id": new_id})

@app.route("/api/cal/event/<int:event_id>/interest", methods=["POST"])
def cal_interest(event_id):
    try: data = request.get_json(force=True)
    except: return jsonify({"success": False, "error": "Invalid request"}), 400
    ok, res_id, _ = _verify_resident_auth(data)
    if not ok:
        return jsonify({"success": False, "error": "Auth failed"}), 401
    conn = cal_db()
    if not conn.execute('SELECT 1 FROM events WHERE id=?',(event_id,)).fetchone():
        conn.close();return jsonify(error='Event not found.'),404
    chosen=data.get('interested')
    if 'interested' in data and type(chosen)!=bool:
        conn.close();return jsonify(error='Interested must be true or false.'),400
    conn.execute('BEGIN IMMEDIATE')
    existing=conn.execute('SELECT 1 FROM interested WHERE event_id=? AND res_id=?',(event_id,res_id)).fetchone()
    interested=chosen if 'interested' in data else not bool(existing)
    if interested:conn.execute('INSERT OR IGNORE INTO interested(event_id,res_id) VALUES(?,?)',(event_id,res_id))
    else:conn.execute('DELETE FROM interested WHERE event_id=? AND res_id=?',(event_id,res_id))
    conn.commit()
    count = conn.execute("SELECT COUNT(*) as c FROM interested WHERE event_id=?", (event_id,)).fetchone()["c"]
    conn.close()
    return jsonify({"success": True, "interested": interested, "count": count})

@app.route("/api/cal/upload", methods=["POST"])
def cal_upload():
    """Receive base64-compressed image (compressed client-side) and save it."""
    import base64, uuid
    try: data = request.get_json(force=True)
    except: return jsonify({"success": False, "error": "Invalid request"}), 400
    ok, res_id, _ = _verify_resident_auth(data)
    if not ok:
        return jsonify({"success": False, "error": "Auth failed"}), 401
    img_data = data.get("imageData", "")
    if not img_data:
        return jsonify({"success": False, "error": "No image data."}), 400
    # Strip data URL prefix if present
    if "," in img_data:
        img_data = img_data.split(",", 1)[1]
    raw = base64.b64decode(img_data)
    if len(raw) > 200 * 1024:   # sanity check: client should compress to <100kb
        return jsonify({"success": False, "error": "Image too large (max 100kb after compression)."}), 400
    fname = f"event_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.jpg"
    fpath = os.path.join(EVENT_IMG_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(raw)
    return jsonify({"success": True, "filename": fname})

@app.route("/api/cal/image/<filename>")
def cal_image(filename):
    # Basic security: only alphanum, underscore, dash, dot
    import re as _re
    if not _re.match(r'^[\w\-\.]+$', filename):
        return "Not found", 404
    return send_from_directory(EVENT_IMG_DIR, filename)


# ══════════════════════════════════════════════════════════════════════════════
# COMMUNITY BONDS  — /bonds + /api/bonds/*
# ══════════════════════════════════════════════════════════════════════════════
BOND_RECEIPT_DIR = os.path.join(BASE_DIR, "Bond_Receipts")
BCH_BOND_ADDRESS = "bitcoincash:qqd0ywgg5s94lxmxjad7hju3adqy6356nvy6szarp6"
BONDS_SHEET      = "Bonds"

os.makedirs(BOND_RECEIPT_DIR, exist_ok=True)

def _fetch_treasury_rate(series_id):
    """Fetch latest rate from FRED CSV endpoint (no API key required)."""
    import urllib.request as _ur
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    req = _ur.Request(url, headers={"User-Agent": "ArkRegistry/1.0"})
    with _ur.urlopen(req, timeout=10) as r:
        lines = r.read().decode("utf-8").strip().splitlines()
    # CSV: DATE,VALUE — walk from end, skip "." (missing) values
    for line in reversed(lines[1:]):
        parts = line.split(",")
        if len(parts) == 2 and parts[1].strip() not in (".", ""):
            return float(parts[1].strip())
    raise ValueError(f"No valid rate found in {series_id}")

@app.route("/bonds")
def bonds_page():
    return Response(open(os.path.join(BASE_DIR,"templates","bonds.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/bonds/rates", methods=["GET"])
def bonds_rates():
    """Return live 10-yr and 20-yr US treasury rates from FRED."""
    results = {}
    fallbacks = {"DGS10": 4.35, "DGS20": 4.65}
    for sid, fallback in fallbacks.items():
        try:
            results[sid] = _fetch_treasury_rate(sid)
        except Exception as e:
            print(f"[BOND] FRED {sid} failed: {e}, using fallback {fallback}")
            results[sid] = fallback
    return jsonify({
        "rate_10yr": results["DGS10"],
        "rate_20yr": results["DGS20"],
        "source": "US Treasury via FRED"
    })

@app.route("/api/bonds/verify-pin", methods=["POST"])
def bonds_verify_pin():
    try: data = request.get_json(force=True)
    except: return jsonify({"success": False, "error": "Invalid request"}), 400
    ok, res_id, name = _verify_resident_auth(data)
    if not ok:
        return jsonify({"success": False, "error": name}), 401
    return jsonify({"success": True, "resId": res_id, "name": name})

@app.route("/api/bonds/purchase", methods=["POST"])
def bonds_purchase():
    return payment_unavailable()


@app.route("/api/bonds/status", methods=["POST"])
def bonds_status():
    """Return all bonds belonging to a resident."""
    try: data = request.get_json(force=True)
    except: return jsonify({"success": False, "error": "Invalid request"}), 400

    ok, res_id, name = _verify_resident_auth(data)
    if not ok:
        return jsonify({"success": False, "error": name}), 401

    tag = f"Res#{res_id}"
    conn = _res_db()
    if not conn: return jsonify({"success": False, "error": "Database unavailable."}), 500
    try:
        rows = conn.execute("""SELECT * FROM bonds WHERE buyer_tag=? ORDER BY id""", (tag,)).fetchall()
        conn.close()
    except Exception as e:
        conn.close(); return jsonify({"success": False, "error": str(e)}), 500

    def _dt(v): return str(v) if v else ""

    bonds = [{"serial": r["serial_num"], "amount_k": r["amount_k"],
               "amount_usd": r["amount_k"] * 1000,
               "rate_pct": r["rate_pct"], "years": r["years"],
               "payment_mo": r["payment_mo"], "interest_mo": r["interest_mo"],
               "repayment_mo": r["repayment_mo"],
               "total_interest_pct": r["total_interest_pct"],
               "interest_yr": r["interest_yr"],
               "date_issued": _dt(r["date_issued"]), "date_maturity": _dt(r["date_maturity"]),
               "outstanding": bool(r["outstanding"]),
               "current_debt": r["current_debt"], "current_payment": r["current_payment"],
              } for r in [dict(row) for row in rows]]
    return jsonify({"success": True, "bonds": bonds, "name": name})


# ── Charities ─────────────────────────────────────────────────────────────────
@app.route("/gov-employees")
def gov_employees_page():
    return Response(open(os.path.join(BASE_DIR,"templates","gov_employees.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/gov-employees")
def api_gov_employees():
    """Return all employees from the Gov Employees sheet."""
    try:
        try:
            wb = openpyxl.load_workbook(EXCEL_FILE, data_only=True)
        except FileNotFoundError:
            return jsonify({"error": "Database file not found on the server."}), 500
        except PermissionError:
            return jsonify({"error": "The database file is open in Excel/LibreOffice. Close it and reload."}), 500
        except Exception as _we:
            # openpyxl raises various errors when the .xlsx is locked/mid-write.
            return jsonify({"error": f"Could not open the database file ({_we.__class__.__name__}). If it's open in Excel, close it and reload."}), 500
        if "Gov Employees" not in wb.sheetnames:
            wb.close(); return jsonify([])
        ws = wb["Gov Employees"]
        employees = []
        for row in ws.iter_rows(min_row=2, values_only=True):
            emp_num, res_num, last_name, first_name, position, salary, date_hired, active, hexarchy = (row + (None,)*9)[:9]
            if not emp_num and not position:
                continue
            date_str = ""
            if date_hired:
                try:
                    import datetime as dt
                    if isinstance(date_hired, (dt.date, dt.datetime)):
                        date_str = date_hired.strftime("%Y-%m-%d")
                    else:
                        date_str = str(date_hired)
                except:
                    date_str = str(date_hired) if date_hired else ""
            # Look up citizen data from Res sheet if res_num given
            citizen_first = ""; citizen_last = ""
            resident_active = True
            ubi_viable = False
            inactive_reason = ""
            if res_num and "Res" in wb.sheetnames:
                ws_res = wb["Res"]
                _rn_i = COL["res_num"]-1
                for rrow in ws_res.iter_rows(min_row=2, values_only=True):
                    # Skip rows too short to even contain the res_num column.
                    if len(rrow) <= _rn_i: continue
                    if isinstance(rrow[_rn_i], (int, float)) and int(rrow[_rn_i]) == int(res_num):
                        def _cell(idx):
                            return rrow[idx] if (idx is not None and len(rrow) > idx) else None
                        citizen_first = str(_cell(COL["first_name"]-1) or "")
                        citizen_last = str(_cell(COL["last_name"]-1) or "")
                        # Check alive
                        alive_val = _cell(COL["alive"]-1)
                        if not is_active(alive_val):
                            resident_active = False
                            inactive_reason = "Deceased/Banned"
                        # Check immigration interview for UBI viability
                        immig_val = _cell(COL["immigration_interview"]-1)
                        ref_val = _cell(COL["ref_checked"]-1)
                        bch_val = _cell(COL["bch"]-1)
                        ubi_val = _cell(12)
                        has_bch = bool(str(bch_val or "").strip())
                        try:
                            ubi_amount = float(ubi_val or 0)
                        except (TypeError, ValueError):
                            ubi_amount = 0.0
                        # A Gov Employee is active only when the resident can
                        # actually receive UBI: alive, approved, BCH-enabled,
                        # and with a positive UBI amount recorded.
                        ubi_viable = (is_active(alive_val) and immig_val == 1 and
                                      ref_val == 1 and has_bch and ubi_amount > 0)
                        if not ubi_viable:
                            resident_active = False
                            if not is_active(alive_val):
                                inactive_reason = "Deceased/Banned"
                            elif not has_bch:
                                inactive_reason = "BCH Address Required"
                            elif ubi_amount <= 0:
                                inactive_reason = "UBI Not Enabled"
                            else:
                                inactive_reason = "UBI Not Live"
                        break
            else:
                # No res# means inactive
                if not res_num:
                    resident_active = False
                    inactive_reason = "No Res#"
            # Use citizen name from Res sheet if available
            display_first = citizen_first if citizen_first else str(first_name or "").strip()
            display_last = citizen_last if citizen_last else str(last_name or "").strip()
            # Override active status
            computed_active = str(active or "").strip()
            if not resident_active:
                computed_active = "No"
            employees.append({
                "_inactiveReason": inactive_reason,
                "empNum":       int(emp_num) if emp_num else None,
                "resNum":       int(res_num) if res_num else None,
                "lastName":     display_last,
                "firstName":    display_first,
                "position":     str(position or "").strip(),
                "salary":       float(salary) if salary else None,
                "dateHired":    date_str,
                "active":       computed_active,
                "hexarchy":     str(hexarchy or "").strip(),
                "citizenName":  f"{display_first} {display_last}".strip(),
                "ubiViable":    ubi_viable and computed_active == "Yes",
            })
        wb.close()
        return jsonify(employees)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/gov-employees/<int:emp_num>", methods=["PUT"])
def api_update_gov_employee(emp_num):
    """Update a gov employee row. Hexarchy can edit most fields.
    The #1 ranked Hexarchy member can also edit salaries."""
    try:
        data = request.get_json(force=True)
        caller_id  = data.get("residentId")
        caller_pw  = str(data.get("password", "")).strip()
        is_hex_caller = bool(caller_id and caller_pw and _is_hexarchy_only(caller_id, caller_pw))

        # Check if caller is the #1 ranked Hexarchy member
        is_hex_rank1 = False
        if is_hex_caller and caller_id:
            try:
                wb_check = load_wb()
                if wb_check and "Gov Employees" in wb_check.sheetnames:
                    ws_g = wb_check["Gov Employees"]
                    for row in ws_g.iter_rows(min_row=2, values_only=True):
                        gr = row[1]; pos = str(row[4] or "").lower()
                        act = str(row[7] if len(row)>7 else "").strip().lower()
                        if (isinstance(gr,(int,float)) and int(gr)==int(caller_id)
                                and "1st place" in pos
                                and act in ("yes","y","true","1")):
                            is_hex_rank1 = True; break
            except Exception: pass

        wb = openpyxl.load_workbook(EXCEL_FILE)
        ws = wb["Gov Employees"]
        changed_fields = []
        for row in ws.iter_rows(min_row=2):
            if row[0].value == emp_num:
                current_pos = str(row[4].value or "").strip().lower()
                # Block editing hexarchy positions (rank, title) for all
                if "hexarchy" in current_pos:
                    new_pos = str(data.get("position", "")).strip().lower()
                    if new_pos and new_pos != current_pos:
                        return jsonify({"error": "Hexarchy positions can only be changed by elections."}), 403
                new_pos = str(data.get("position", "")).strip().lower()
                if new_pos and "hexarchy" in new_pos and new_pos != current_pos:
                    return jsonify({"error": "Hexarchy positions can only be assigned by elections."}), 403
                old_vals = {
                    "resNum": row[1].value, "lastName": row[2].value, "firstName": row[3].value,
                    "position": row[4].value, "salary": row[5].value,
                    "dateHired": row[6].value, "active": row[7].value,
                }
                if "resNum"    in data: row[1].value = data["resNum"] or None
                if "lastName"  in data: row[2].value = data["lastName"] or None
                if "firstName" in data: row[3].value = data["firstName"] or None
                if "position"  in data: row[4].value = data["position"] or None
                if "salary"    in data:
                    if current_pos.find('hexarchy') >= 0 and not is_hex_rank1:
                        return jsonify({"error": "Only the #1 ranked Hexarchy member can edit hexarchy salaries."}), 403
                    row[5].value = data["salary"] or None
                if "dateHired" in data: row[6].value = data["dateHired"] or None
                if "active"    in data: row[7].value = data["active"] or None
                if "hexarchy"  in data: row[8].value = data["hexarchy"] or None
                for fk, fv in old_vals.items():
                    new_fv = data.get(fk, fv)
                    if str(new_fv or "") != str(fv or ""):
                        changed_fields.append((fk, str(fv or "(blank)"), str(new_fv or "(blank)")))
                break
        wb.save(EXCEL_FILE)
        # ── Mirror to residents.db ─────────────────────────────────────────────
        _db_write_gov_employee({
            "emp_num":    emp_num,
            "res_num":    data.get("resNum") or 0,
            "position":   data.get("position") or "",
            "salary":     data.get("salary") or 0,
            "date_hired": data.get("dateHired") or "",
            "active":     data.get("active") or "Yes",
            "hexarchy":   data.get("hexarchy") or "No",
        })
        if is_hex_caller and changed_fields:
            try:
                caller_info = _get_lookup_resident(int(caller_id))
                caller_name = caller_info["name"] if caller_info else f"Res#{caller_id}"
                pos_label = str(data.get("position","")) or "(unknown position)"
                emp_name = f"Emp#{emp_num} [{pos_label}]"
                for fk, old_v, new_v in changed_fields:
                    hex_audit_log(int(caller_id), caller_name, "Gov Employee Updated",
                                  None, emp_name, fk, old_v, new_v)
            except Exception as ae:
                print(f"[AUDIT WARN] {ae}")
        return jsonify({"ok": True, "salaryEditAllowed": is_hex_rank1})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    try:
        data = request.get_json(force=True)
        caller_id = data.get("residentId")
        caller_pw = str(data.get("password", "")).strip()
        is_hex_caller = bool(caller_id and caller_pw and _is_hexarchy_only(caller_id, caller_pw))
        new_pos = str(data.get("position", "")).strip().lower()
        if "hexarchy" in new_pos:
            return jsonify({"error": "Hexarchy positions can only be assigned by elections."}), 403
        wb = openpyxl.load_workbook(EXCEL_FILE)
        ws = wb["Gov Employees"]
        max_num = 0
        for row in ws.iter_rows(min_row=2, values_only=True):
            if row[0] and isinstance(row[0], (int, float)):
                max_num = max(max_num, int(row[0]))
        new_num = max_num + 1
        ws.append([new_num, data.get("resNum"), data.get("lastName",""), data.get("firstName",""),
                   data.get("position",""), data.get("salary"), data.get("dateHired",""),
                   data.get("active","Yes"), data.get("hexarchy","No")])
        wb.save(EXCEL_FILE)
        if is_hex_caller:
            try:
                caller_info = _get_lookup_resident(int(caller_id))
                caller_name = caller_info["name"] if caller_info else f"Res#{caller_id}"
                pos_label = data.get("position","") or "Unknown Position"
                hex_audit_log(int(caller_id), caller_name, "Gov Employee Added",
                              data.get("resNum"), f"Emp#{new_num}", "position",
                              "(new)", pos_label)
            except Exception as ae:
                print(f"[AUDIT WARN] {ae}")
        return jsonify({"ok": True, "empNum": new_num})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/gov-employees/<int:emp_num>", methods=["DELETE"])
def api_delete_gov_employee(emp_num):
    """Remove a gov employee row. Cannot delete hexarchy positions."""
    try:
        data = {}
        try: data = request.get_json(force=True) or {}
        except: pass
        caller_id = data.get("residentId")
        caller_pw = str(data.get("password", "")).strip()
        is_hex_caller = bool(caller_id and caller_pw and _is_hexarchy_only(caller_id, caller_pw))
        wb = openpyxl.load_workbook(EXCEL_FILE)
        ws = wb["Gov Employees"]
        deleted_pos = ""; deleted_res = None
        for row in ws.iter_rows(min_row=2):
            if row[0].value == emp_num:
                current_pos = str(row[4].value or "").strip().lower()
                if "hexarchy" in current_pos:
                    return jsonify({"error": "Hexarchy positions can only be changed by elections."}), 403
                deleted_pos = str(row[4].value or "")
                deleted_res = row[1].value
                ws.delete_rows(row[0].row)
                break
        wb.save(EXCEL_FILE)
        if is_hex_caller:
            try:
                caller_info = _get_lookup_resident(int(caller_id))
                caller_name = caller_info["name"] if caller_info else f"Res#{caller_id}"
                hex_audit_log(int(caller_id), caller_name, "Gov Employee Removed",
                              deleted_res, f"Emp#{emp_num}", "position",
                              deleted_pos or "Unknown", "(removed)")
            except Exception as ae:
                print(f"[AUDIT WARN] {ae}")
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/budget-history")
def budget_history_page():
    return Response(open(os.path.join(BASE_DIR,"templates","budget_history.html"),encoding="utf-8").read(), mimetype="text/html")

# ══════════════════════════════════════════════════════════════════════════════
# TREASURY  (combines last-month budget detail + budget-history trend +
#            the live on-chain BCH treasury balance)
# ══════════════════════════════════════════════════════════════════════════════

# The community treasury wallet. Same address the CHECK_BCH_BALANCE.py updater
# and the payment-verification paths use.
BCH_SYSTEM_ADDRESS = "bitcoincash:qqvvwjw8rns37te6r4a0jzvtu86s3kx6lsykymqj5k"

# ── Treasury funds ───────────────────────────────────────────────────────────
# Each fund is a separate BCH wallet shown on the Treasury page. The first is the
# existing community wallet (formerly the single "Community Reserves" balance),
# now labelled "Monthly Benefits". Fill in the other two addresses with your real
# wallets — leave an address blank and the page will show that fund as
# "not yet configured" rather than displaying a wrong balance.
#
# You can also override any of these without editing code, via env vars:
#   ARK_BCH_MONTHLY_BENEFITS, ARK_BCH_CONSTRUCTION_BONDS, ARK_BCH_PUBLIC_PROJECTS
TREASURY_FUNDS = [
    {"key": "monthly_benefits",   "label": "Monthly Benefits",
     "address": os.environ.get("ARK_BCH_MONTHLY_BENEFITS", BCH_SYSTEM_ADDRESS)},
    {"key": "construction_bonds", "label": "Construction Bonds",
     "address": os.environ.get("ARK_BCH_CONSTRUCTION_BONDS", "bitcoincash:qqd0ywgg5s94lxmxjad7hju3adqy6356nvy6szarp6")},
    {"key": "public_projects",    "label": "Large Public Projects",
     "address": os.environ.get("ARK_BCH_PUBLIC_PROJECTS", ""),
     "sum_projects": True},   # no single wallet — sum each project's own wallet
]

def _project_wallet_addresses():
    """Distinct, non-empty BCH addresses across all public projects."""
    addrs = []
    try:
        conn = sqlite3.connect(PROJECTS_DB); conn.row_factory = sqlite3.Row
        for r in conn.execute("SELECT DISTINCT bch_address FROM public_projects "
                              "WHERE bch_address IS NOT NULL AND bch_address<>''").fetchall():
            a = str(r["bch_address"]).strip()
            # skip the known non-functional placeholder
            if a and "please-set" not in a and a not in addrs:
                addrs.append(a)
        conn.close()
    except Exception as e:
        print(f"[WARN] project wallets: {e}")
    return addrs

def _get_bch_rate():
    """BCH/USD spot price. Cached 5 min; falls back to a static figure so the
    page still renders if CoinGecko is unreachable."""
    cached = _cache.get("bch_rate_usd")
    if cached is not None: return cached
    rate = None
    try:
        import urllib.request as _ur
        req = _ur.Request(
            "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin-cash&vs_currencies=usd",
            headers={"User-Agent": "ArkRegistry/1.0"})
        with _ur.urlopen(req, timeout=6) as r:
            rate = float(json.loads(r.read())["bitcoin-cash"]["usd"])
    except Exception as e:
        print(f"[WARN] treasury BCH rate: {e}")
    if rate and rate > 0:
        _cache.set("bch_rate_usd", rate, ttl=300)
        return rate
    return 462.0  # last-resort fallback; matches the standalone updater

def _get_bch_balance(address):
    """Confirmed+unconfirmed balance of any BCH address, in BCH. Cached 10 min
    per address. Returns None if every explorer is unreachable, so the page can
    say so honestly rather than showing a wrong number."""
    if not address: return None
    ckey = "bch_bal_" + address
    cached = _cache.get(ckey)
    if cached is not None: return cached
    import urllib.request as _ur
    apis = [
        f"https://api.blockchain.info/haskoin-store/bch/address/{address}/balance",
        f"https://bch-chain.api.btc.com/v3/address/{address}",
    ]
    bal = None
    for url in apis:
        try:
            req = _ur.Request(url, headers={"User-Agent": "ArkRegistry/1.0", "Accept": "application/json"})
            with _ur.urlopen(req, timeout=10) as r:
                data = json.loads(r.read())
            if "confirmed" in data:
                bal = (int(data.get("confirmed", 0)) + int(data.get("unconfirmed", 0))) / 1e8; break
            if "data" in data and isinstance(data["data"], dict) and "balance" in data["data"]:
                bal = int(data["data"]["balance"]) / 1e8; break
        except Exception as e:
            print(f"[WARN] balance ({url.split('/')[2]}): {e}"); continue
    if bal is not None:
        _cache.set(ckey, bal, ttl=600)
    return bal

def _get_treasury_balance_bch():
    """Back-compat: the first fund's balance (Monthly Benefits)."""
    return _get_bch_balance(TREASURY_FUNDS[0]["address"])

@app.route("/treasury")
def treasury_page():
    return Response(open(os.path.join(BASE_DIR,"templates","treasury.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/treasury/balance")
def treasury_balance():
    """Live on-chain balances for each treasury fund, plus the BCH/USD rate."""
    rate = _get_bch_rate()
    funds = []
    for f in TREASURY_FUNDS:
        if f.get("sum_projects"):
            # Large Public Projects: sum the balance of every project's own wallet.
            addrs = _project_wallet_addresses()
            if not addrs:
                funds.append({"key": f["key"], "label": f["label"], "address": "",
                              "configured": False, "balanceBch": None, "balanceUsd": None,
                              "available": False, "walletCount": 0})
                continue
            total = 0.0; any_ok = False; got = 0
            for a in addrs:
                b = _get_bch_balance(a)
                if b is not None: total += b; any_ok = True; got += 1
            funds.append({
                "key": f["key"], "label": f["label"],
                "address": "", "configured": True,
                "balanceBch": round(total, 8) if any_ok else None,
                "balanceUsd": round(total * rate, 2) if any_ok else None,
                "available": any_ok,
                "walletCount": len(addrs), "walletsFetched": got,
            })
            continue
        addr = f["address"]
        configured = bool(addr)
        bal = _get_bch_balance(addr) if configured else None
        funds.append({
            "key": f["key"], "label": f["label"], "address": addr,
            "configured": configured,
            "balanceBch": round(bal, 8) if bal is not None else None,
            "balanceUsd": round(bal * rate, 2) if bal is not None else None,
            "available":  bal is not None,
        })
    # Totals across funds that returned a balance
    total_bch = sum(f["balanceBch"] for f in funds if f["balanceBch"] is not None)
    return jsonify({
        "bchRate": round(rate, 2),
        "funds": funds,
        "totalBch": round(total_bch, 8),
        "totalUsd": round(total_bch * rate, 2),
        # legacy fields (first fund) so anything old still works
        "address":    funds[0]["address"],
        "balanceBch": funds[0]["balanceBch"],
        "balanceUsd": funds[0]["balanceUsd"],
        "available":  funds[0]["available"],
    })

@app.route("/build-your-ark")
def build_your_ark_page():
    return Response(open(os.path.join(BASE_DIR,"templates","build_your_ark.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/charities")
def charities_page():
    return Response(open(os.path.join(BASE_DIR,"templates","charities.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/charities")
def api_charities():
    try:
        wb=openpyxl.load_workbook(EXCEL_FILE,data_only=True)
        ws=wb["Charity"]
        import datetime
        year=datetime.date.today().year
        # Rating columns: 2025=col9, 2026=col10, ...
        rating_col=9+(year-2025)
        charities=[]
        for r in range(2,ws.max_row+1):
            cid=ws.cell(r,2).value
            name=ws.cell(r,3).value
            if not cid or not name: continue
            if not isinstance(cid,(int,float)): continue  # skip header/label rows
            emp_val=ws.cell(r,4).value
            emp=int(emp_val) if isinstance(emp_val,(int,float)) else 0
            rating=float(ws.cell(r,rating_col).value or 0)
            desc=str(ws.cell(r,30).value or "")
            bch=str(ws.cell(r,7).value or "")
            charities.append({"id":int(cid),"name":str(name)[:50],"description":desc[:300],
                              "employees":emp,"rating":rating,"bch":bch})
        wb.close()
        charities.sort(key=lambda c:c["rating"],reverse=True)
        total_ratings=sum(c["rating"] for c in charities)
        total_emp=sum(c["employees"] for c in charities)

        # ── Article 8: proper charity budget calculation ──────────────────────
        # Charity tax rate = (voters / eligible_residents) * 20%
        # voters = total weighted votes cast / LIQUID_BASE_STRENGTH (each voter has weight 3)
        # Budget = sum of each resident's non-charity taxes * charity_tax_rate
        try:
            with get_election_db() as ec:
                # Count distinct residents who voted in charity election
                voters_raw = ec.execute(
                    "SELECT COUNT(*) FROM resident_ballots WHERE voted_charity=1").fetchone()[0]
            # Adjust for liquid weight: divide by base strength to get head count
            voters_headcount = max(1, round(voters_raw))  # already in resident units (1 per person)

            _active_r = _get_all_active_residents()
            eligible = sum(1 for r in _active_r
                if isinstance(r.get("year_born"),(int,float)) and 20 <= (datetime.date.today().year - int(r["year_born"])) <= 70)
            tax_base = sum(
                float(r.get("charity_tax",0) or 0) +
                float(r.get("property_tax",0) or 0) +
                float(r.get("sunlight_tax",0) or 0) +
                float(r.get("wealth_tax_amount",0) or 0)
                for r in _active_r)
            # Charity rate = (voters / eligible) * 20%, capped at 20% (mirrors
            # the working calculation used elsewhere). a19 is the budget
            # multiplier read from the spreadsheet.
            participation    = voters_headcount / eligible if eligible > 0 else 0
            charity_rate_pct = min(participation * 20.0, 20.0)
            a19              = float(_read_startup_a19())
            total_budget = round(tax_base * charity_rate_pct / 100.0 * (a19 / 100.0 if a19 > 1 else a19), 2)
        except Exception as _ce:
            print(f"[WARN] charity budget calc: {_ce}")
            total_budget = round(total_ratings * 12.5, 2)  # fallback

        return jsonify({"charities":charities,"total_ratings":total_ratings,
                       "total_employees":total_emp,"total_budget":total_budget,
                       "participation_pct": round(participation*100,1) if 'participation' in dir() else 0,
                       "charity_rate_pct": round(charity_rate_pct,2) if 'charity_rate_pct' in dir() else 0,
                       "voters": voters_headcount if 'voters_headcount' in dir() else 0,
                       "eligible": eligible if 'eligible' in dir() else 0})
    except Exception as e:
        return jsonify({"error":str(e)}),500



@app.route('/api/previous-election')
def api_previous_election():
    """Return the results of the most recently applied election."""
    try:
        with get_election_db() as c:
            row = c.execute(
                "SELECT * FROM previous_elections ORDER BY applied_at DESC LIMIT 1"
            ).fetchone()
        if not row:
            return jsonify({"available": False})
        return jsonify({
            "available": True,
            "election_name": row["election_name"],
            "applied_at": row["applied_at"],
            "hexarchy_results": json.loads(row["hexarchy_results"] or "[]"),
            "charity_results": json.loads(row["charity_results"] or "[]"),
            "proposal_results": json.loads(row["proposal_results"] or "[]"),
        })
    except Exception as e:
        return jsonify({"available": False, "error": str(e)})

# ── Election (Flask-based) ────────────────────────────────────────────────────
@app.route("/election")
@app.route("/election/")
def election_page():
    return Response(open(os.path.join(BASE_DIR,"templates","election_vote.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/last-election")
def last_election_page():
    return Response(open(os.path.join(BASE_DIR,"templates","election_vote.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/election/status")
def election_status():
    try:
        wb=openpyxl.load_workbook(EXCEL_FILE,data_only=True)
        ws_e=wb["Elections"]
        active=int(ws_e.cell(2,14).value or 0)==1
        charities=[]
        if active:
            ws_c=wb["Charity"]
            for r in range(2,ws_c.max_row+1):
                cid=ws_c.cell(r,2).value
                name=ws_c.cell(r,3).value
                if not cid or not name: continue
                if not isinstance(cid,(int,float)): continue  # skip header rows
                emp_val=ws_c.cell(r,4).value
                emp=int(emp_val) if isinstance(emp_val,(int,float)) else 0
                desc=str(ws_c.cell(r,30).value or "")
                charities.append({"id":int(cid),"name":str(name)[:50],
                                 "description":desc[:300],"employees":emp})
        wb.close()
        return jsonify({"active":active,"charities":charities})
    except Exception as e:
        return jsonify({"active":False,"error":str(e)})

@app.route("/api/election/vote",methods=["POST"])
def election_vote():
    return retired_endpoint()



# ══ Admin Panel ═══════════════════════════════════════════════════════════════
@app.route("/admin")
@app.route("/admin/")
def admin_panel():
    """Election admin panel — start/stop elections and manage charity list."""
    return Response(open(os.path.join(BASE_DIR,"templates","admin.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/admin/election/set",methods=["POST"])
def admin_election_set():
    return retired_endpoint()


# ══════════════════════════════════════════════════════════════════════════════
# ELECTION API  (/api/state, /api/vote/*, /api/admin/*)
# ══════════════════════════════════════════════════════════════════════════════

def _get_alliance_results(conn, proposal_id):
    return [dict(r) for r in conn.execute(
        'SELECT option_name, COALESCE(SUM(rating),0) as total_rating, COUNT(*) as vote_count '
        'FROM alliance_votes WHERE proposal_id=? GROUP BY option_name', (proposal_id,)).fetchall()]

@app.route('/api/state')
def election_state_api():
    with get_election_db() as c:
        name   = c.execute("SELECT value FROM election_state WHERE key='election_name'").fetchone()
        hex_o  = c.execute("SELECT value FROM election_state WHERE key='hexarchy_open'").fetchone()
        char_o = c.execute("SELECT value FROM election_state WHERE key='charity_open'").fetchone()
        dem_o  = c.execute("SELECT value FROM election_state WHERE key='democracy_open'").fetchone()
    return jsonify({
        'election_name':  name[0]   if name   else 'Arkology Election',
        'hexarchy_open':  hex_o[0]  == '1' if hex_o  else False,
        'charity_open':   char_o[0] == '1' if char_o else False,
        'democracy_open': dem_o[0]  == '1' if dem_o  else False,
    })

@app.route('/api/session/<sid>')
def election_session(sid):
    res_id = request.args.get('resId')
    with get_election_db() as c:
        c.execute('INSERT OR IGNORE INTO voter_sessions (session_id) VALUES (?)', (sid,))
        sess = c.execute('SELECT * FROM voter_sessions WHERE session_id=?', (sid,)).fetchone()
        demo_votes = [r[0] for r in c.execute(
            "SELECT target_id FROM votes WHERE session_id=? AND vote_type='democracy'", (sid,)).fetchall()]
        alliance_voted = [r[0] for r in c.execute(
            'SELECT DISTINCT proposal_id FROM alliance_votes WHERE session_id=?', (sid,)).fetchall()]
        # Also check resident-level votes if resId provided
        if res_id:
            try:
                rid = int(res_id)
                res_demo = [r[0] for r in c.execute(
                    "SELECT proposal_id FROM resident_demo_votes WHERE resident_id=? AND vote_type='democracy'", (rid,)).fetchall()]
                res_alliance = [r[0] for r in c.execute(
                    "SELECT proposal_id FROM resident_demo_votes WHERE resident_id=? AND vote_type='alliance'", (rid,)).fetchall()]
                # Merge: if resident voted on a proposal (from any session), include it
                for pid in res_demo:
                    if pid not in demo_votes: demo_votes.append(pid)
                for pid in res_alliance:
                    if pid not in alliance_voted: alliance_voted.append(pid)
            except: pass
        c.commit()
    return jsonify({
        'voted_hexarchy': sess['voted_hexarchy']==1,
        'voted_charity':  sess['voted_charity']==1,
        'voted_democracy': demo_votes,
        'voted_alliance':  alliance_voted,
    })

@app.route('/api/candidates')
def election_candidates():
    """Return active candidates — only those with a valid resident number in the spreadsheet."""
    try:
        wb = openpyxl.load_workbook(EXCEL_FILE, data_only=True)
        ws_res = wb["Res"] if "Res" in wb.sheetnames else None
        valid_residents = set()
        resident_names = {}
        if ws_res:
            for rrow in ws_res.iter_rows(min_row=2, values_only=True):
                rid = rrow[COL["res_num"]-1]
                if isinstance(rid, (int, float)):
                    rid_int = int(rid)
                    valid_residents.add(rid_int)
                    fn = str(rrow[COL["first_name"]-1] or "").strip()
                    ln = str(rrow[COL["last_name"]-1] or "").strip()
                    resident_names[rid_int] = f"{fn} {ln}".strip()
        wb.close()
    except Exception:
        valid_residents = set()
        resident_names = {}
    with get_election_db() as c:
        cands = [dict(r) for r in c.execute(
            "SELECT c.*, COALESCE(SUM(v.rating),0) as rating_sum, COUNT(v.id) as vote_count "
            "FROM candidates c LEFT JOIN votes v ON v.target_id=c.id AND v.vote_type='hexarchy' "
            "WHERE c.active=1 GROUP BY c.id ORDER BY c.id").fetchall()]
    result = []
    for cand in cands:
        res_num = cand.get("res_num")
        if res_num and int(res_num) in valid_residents:
            cand["verified_resident"] = True
            cand["resident_name"] = resident_names.get(int(res_num), cand.get("name", ""))
        else:
            cand["verified_resident"] = False
        result.append(cand)
    # Return all active candidates; verified_resident flag indicates res# confirmed in spreadsheet
    # Admin must set res_num on candidates; unverified candidates are shown with a warning flag
    return jsonify(result)

@app.route("/api/election/charities")
def election_charities():
    """Charities for the voting UI. MUST come from the same table that vote
    validation and tallying use (election_charities), otherwise the IDs the UI
    submits won't exist in the allowed set and every ballot is rejected as an
    'invalid ballot option'. Primary finalists (if any) are already linked into
    election_charities, so this one source is correct for all cases."""
    with get_election_db() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT c.id, c.name, c.description, c.min_votes, c.active, "
            "COALESCE(SUM(v.rating),0) AS total_rating, COUNT(v.id) AS vote_count "
            "FROM election_charities c "
            "LEFT JOIN votes v ON v.target_id=c.id AND v.vote_type='charity' "
            "WHERE c.active=1 GROUP BY c.id ORDER BY total_rating DESC, c.id").fetchall()]
    return jsonify(rows)

@app.route("/api/election/charities-legacy-spreadsheet")
def _election_charities_legacy():
    """Kept only for reference; the spreadsheet source caused an id mismatch."""
    return jsonify([])

@app.route('/api/proposals')
def election_proposals():
    with get_election_db() as c:
        props = []
        for r in c.execute("SELECT * FROM proposals WHERE active=1 ORDER BY id").fetchall():
            p = dict(r)
            p['options'] = json.loads(p['options']) if p.get('options') else []
            if p['type'] == 'alliance':
                p['alliance_results'] = _get_alliance_results(c, p['id'])
            props.append(p)
    return jsonify(props)

@app.route('/api/election/eligibility-simple', methods=['POST'])
def election_eligibility_simple():
    """Quick eligibility check: alive + immigration + age 20-70."""
    data = request.get_json(force=True)
    res_id = data.get("residentId")
    if not res_id: return jsonify({"eligible": False, "error": "Missing resident ID"}), 400
    try: res_id = int(res_id)
    except: return jsonify({"eligible": False, "error": "Invalid ID"}), 400
    r = _auth_resident(res_id, data.get("password") or SESSION_MARKER)
    if not r: return jsonify({"eligible": False, "error": "Resident not found"})
    if not is_active(r.get("alive")): return jsonify({"eligible": False, "error": "Account not active"})
    if not r.get("immigration_approved"): return jsonify({"eligible": False, "error": "Immigration interview required to vote. Please complete your immigration interview first."})
    import datetime as _dt
    yb = r.get("year_born") or 0
    age = _dt.date.today().year - int(yb) if yb else 0
    if age < 20: return jsonify({"eligible": False, "error": "Must be at least 20 years old to vote"})
    if age > 70: return jsonify({"eligible": False, "error": "Must be 70 or under to vote"})
    name = f"{r.get('first_name','')} {r.get('last_name','')}".strip()
    return jsonify({"eligible": True, "residentId": res_id, "name": name})

@app.route('/api/election/ballot-check/<int:resident_id>')
def election_ballot_check(resident_id):
    """Check if resident has voted in each category and if any election section is running."""
    with get_election_db() as c:
        rows = c.execute("SELECT key, value FROM election_state WHERE key IN ('hexarchy_open','charity_open','democracy_open')").fetchall()
        election_running = any(r['value'] == '1' for r in rows)
        rb = c.execute("SELECT * FROM resident_ballots WHERE resident_id=?", (resident_id,)).fetchone()
        voted_hex = (rb['voted_hexarchy'] == 1) if rb else False
        voted_char = (rb['voted_charity'] == 1) if rb else False
        voted_dem = (rb['voted_democracy'] == 1) if rb else False
    return jsonify({'electionRunning': election_running,
                    'ballotCast': voted_hex and voted_char and voted_dem,
                    'voted_hexarchy': voted_hex,
                    'voted_charity': voted_char,
                    'voted_democracy': voted_dem})

@app.route('/ballot/<int:resident_id>')
def ballot_page(resident_id):
    return Response(open(os.path.join(BASE_DIR,"templates","ballot_view.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route('/api/election/ballot-lookup/<int:resident_id>')
def election_ballot_lookup(resident_id):
    """Return ballot participation — and actual votes for public representatives."""
    _lr = _get_lookup_resident(resident_id)
    name = _lr["name"] if _lr else 'Res#' + str(resident_id)

    # Check if public representative
    is_public_rep = False
    try:
        with get_election_db() as c2:
            rep_row = c2.execute("SELECT is_rep FROM liquid_representatives WHERE res_id=?", (resident_id,)).fetchone()
            is_public_rep = bool(rep_row and rep_row[0])
    except Exception: pass

    hex_votes = []; char_votes = []; dem_votes = []
    with get_election_db() as c:
        rb = c.execute("SELECT * FROM resident_ballots WHERE resident_id=?", (resident_id,)).fetchone()
        if not rb:
            # Distinguish "no such resident" from "resident exists but hasn't
            # voted yet" so the page shows a meaningful state instead of blank.
            if _lr:
                return jsonify({'resId': resident_id, 'name': name, 'isPublicRep': is_public_rep,
                                'hasVoted': False, 'voted_hexarchy': False, 'voted_charity': False,
                                'voted_democracy': False, 'hex_votes': [], 'char_votes': [], 'dem_votes': [],
                                'message': name + ' has not cast a ballot yet.'})
            return jsonify({'error': 'No resident found for Res#' + str(resident_id)})

        if is_public_rep:
            sid = dict(rb).get('session_id')
            # Votes are stored as (rating x vote_weight); divide back out so the
            # displayed value is the true 0–10 rating, not the weighted total.
            try:
                _w = _get_vote_weight(resident_id)
                _w = _w if isinstance(_w, int) and _w > 0 else 1
            except Exception:
                _w = 1
            if sid:
                # Hexarchy ratings
                cands = c.execute("SELECT id, name FROM candidates").fetchall()
                cand_map = {r[0]: r[1] for r in cands}
                h_rows = c.execute("SELECT target_id, rating FROM votes WHERE session_id=? AND vote_type='hexarchy'", (sid,)).fetchall()
                hex_votes = [{'name': cand_map.get(r[0], 'Candidate '+str(r[0])), 'rating': round(float(r[1])/_w,1)} for r in h_rows]
                hex_votes.sort(key=lambda x: -x['rating'])
                # Charity ratings — names come from election_charities (there is
                # no plain 'charities' table; the wrong name silently blanked these).
                try:
                    chars = c.execute("SELECT id, name FROM election_charities").fetchall()
                    char_map = {r[0]: r[1] for r in chars}
                except Exception: char_map = {}
                ch_rows = c.execute("SELECT target_id, rating FROM votes WHERE session_id=? AND vote_type='charity'", (sid,)).fetchall()
                char_votes = [{'name': char_map.get(r[0], 'Charity '+str(r[0])), 'rating': round(float(r[1])/_w,1)} for r in ch_rows]
                char_votes.sort(key=lambda x: -x['rating'])
                # Democracy votes — show proposal title and the rep's actual
                # choice (yes/no/abstain). Democracy uses a choice, not a rating.
                prop_rows = c.execute("SELECT id, title FROM proposals").fetchall()
                prop_map = {r[0]: r[1] for r in prop_rows}
                d_rows = c.execute("SELECT DISTINCT target_id, choice FROM votes WHERE session_id=? AND vote_type='democracy'", (sid,)).fetchall()
                seen = set()
                for r in d_rows:
                    pid = r[0]; seen.add(pid)
                    dem_votes.append({'proposal_id': pid,
                                      'title': prop_map.get(pid, 'Proposal #'+str(pid)),
                                      'choice': r[1]})
                # Fall back to participation records for anything not in votes.
                dr = c.execute("SELECT proposal_id FROM resident_demo_votes WHERE resident_id=? AND vote_type='democracy'", (resident_id,)).fetchall()
                for r in dr:
                    if r[0] not in seen:
                        dem_votes.append({'proposal_id': r[0],
                                          'title': prop_map.get(r[0], 'Proposal #'+str(r[0])),
                                          'choice': None})

        prev_data = {}
        prev = c.execute("SELECT * FROM previous_elections ORDER BY applied_at DESC LIMIT 1").fetchone()
        if prev:
            import json as _j
            try: hex_r  = _j.loads(prev['hexarchy_results']  or '{}')
            except: hex_r = {}
            try: char_r = _j.loads(prev['charity_results']   or '{}')
            except: char_r = {}
            try: dem_r  = _j.loads(prev['proposal_results']  or '{}')
            except: dem_r = {}
            prev_data = {'hexarchy': hex_r, 'charity': char_r, 'democracy': dem_r}

    return jsonify({
        'resId':           resident_id,
        'name':            name,
        'isPublicRep':     is_public_rep,
        'voted_hexarchy':  bool(rb['voted_hexarchy']),
        'voted_charity':   bool(rb['voted_charity']),
        'voted_democracy': bool(rb['voted_democracy']),
        'hex_votes':       hex_votes,
        'char_votes':      char_votes,
        'dem_votes':       dem_votes,
        'previous_election': prev_data,
        'note': 'This representative has opted in to public ballot transparency.' if is_public_rep else 'Individual vote choices are kept private per the secret ballot. This record shows participation only.'
    })

@app.route('/api/vote/hexarchy', methods=['POST'])
def vote_hexarchy():
    return cast_ballot('hexarchy', globals())

@app.route('/api/vote/charity', methods=['POST'])
def vote_charity():
    return cast_ballot('charity', globals())

@app.route('/api/vote/democracy', methods=['POST'])
def vote_democracy():
    return cast_ballot('democracy', globals())

@app.route('/api/vote/alliance', methods=['POST'])
def vote_alliance():
    return cast_ballot('alliance', globals())

# ── Admin Auth ────────────────────────────────────────────────────────────────
@app.route('/api/admin/auth', methods=['POST'])
def admin_auth():
    d = request.get_json(force=True)
    if not ADMIN_PASSWORD:
        return jsonify({'error':'Admin password is not configured on the server. Set the ARK_ADMIN_PASSWORD environment variable.'}), 503
    if d.get('password') == ADMIN_PASSWORD:
        return jsonify({'ok':True})
    return jsonify({'error':'Incorrect password.'}), 401

@app.route('/api/admin/export-to-excel', methods=['POST'])
def admin_export_to_excel():
    """Write residents.db data back into the Excel spreadsheet. Hexarchy only."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw = str(data.get("password","")).strip()
    if not _is_hexarchy_only(res_id, pw):
        return jsonify({"error": "Hexarchy access required."}), 403
    try:
        wb = openpyxl.load_workbook(EXCEL_FILE)
        ws = wb[RES_SHEET]
        conn = _res_db()
        if not conn:
            return jsonify({"error": "residents.db not found. Run 'Sync from Excel' first (option 19)."}), 500
        residents = conn.execute("SELECT * FROM residents").fetchall()
        conn.close()

        # Build row index: res_num → Excel row number
        row_map = {}
        for row in ws.iter_rows(min_row=2):
            rn = row[COL["res_num"]-1].value
            if isinstance(rn, (int, float)): row_map[int(rn)] = row[0].row

        updated = 0
        for r in residents:
            r = dict(r)
            rn = r["res_num"]
            excel_row = row_map.get(rn)
            if not excel_row: continue  # new resident not in Excel yet — skip (handled by register)
            # Write only raw data columns — leave formula columns untouched
            def W(col_key, val, fmt=None):
                cell = ws.cell(row=excel_row, column=COL[col_key])
                cell.value = val
                if fmt: cell.number_format = fmt
            W("password",             r["password"])
            W("email",                r["email"])
            W("last_name",            r["last_name"])
            W("first_name",           r["first_name"])
            W("address",              r["address"] or None)
            W("year_born",            r["year_born"] or None)
            W("sex",                  r["sex"] or None)
            W("alive",                r["alive"])
            W("disabled",             r["disabled"] or None)
            W("hex_sides",            r["hex_sides"] or None)
            W("shared",               r["shared"] or None)
            W("child1",               r["child1"] or None)
            W("child2",               r["child2"] or None)
            W("child3",               r["child3"] or None)
            W("child4",               r["child4"] or None)
            W("child5",               r["child5"] or None)
            W("spouse_id",            r["spouse_id"] or None)
            W("marriage_date",        r["marriage_date"] or None)
            W("sqft1",                r["sqft1"] or None)
            W("sqft2",                r["sqft2"] or None)
            W("mort_date",            r["mort_date"] or None)
            W("jury",                 r["want_jury_duty"] or None)
            W("deputy",               r["deputy"] or None)
            W("wealth_m",             r["wealth_m"] or None)
            W("bch",                  r["bch_address"] or None)
            W("phone",                r["phone"] or None)
            W("ref1",                 r["ref1"] or None)
            W("ref2",                 r["ref2"] or None)
            W("ref_checked",          r["ref_checked"])
            W("taxes_owed",           r["taxes_owed"])
            W("last_paid",            r["last_paid"] or None)
            W("election_col",         r["election_year_voted"] or None)
            W("immigration_interview",r["immigration_approved"])
            updated += 1

        wb.save(EXCEL_FILE)
        return jsonify({"ok": True, "message": f"{updated} residents written to Excel."})
    except PermissionError:
        return jsonify({"error": "Close Excel first, then try again."}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/admin/export-databases')
@require_admin
def admin_export_databases():
    """Host-only administrator backup; never available through Caddy/public clients."""
    host_ips={x for x in socket.gethostbyname_ex(socket.gethostname())[2] if x}
    forwarded=(request.headers.get('X-Forwarded-For') or '').split(',')[0].strip()
    source=request.remote_addr or ''
    if forwarded:
        source=forwarded
    if source not in host_ips and source not in ('127.0.0.1','::1'):
        return jsonify(error='Database export is available only from the host PC.'),403
    from ark_backups import create_backup
    payload=create_backup(BASE_DIR)
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d-%H%M%S')
    return send_file(payload,mimetype='application/zip',as_attachment=True,download_name=f'ark_databases_{stamp}.zip')



# ── Admin State ───────────────────────────────────────────────────────────────
@app.route('/api/admin/state', methods=['POST'])
@require_admin
def admin_set_state():
    d = request.get_json(force=True)
    key, value = d.get('key'), str(d.get('value',''))
    with get_election_db() as c:
        c.execute('INSERT OR REPLACE INTO election_state (key,value) VALUES (?,?)', (key, value))
        c.commit()
    return jsonify({'ok':True})

@app.route('/api/admin/reset-votes', methods=['POST'])
@require_admin
def admin_reset_votes():
    d = request.get_json(force=True)
    t = d.get('type','all')
    with get_election_db() as c:
        if t in ('hexarchy','all'):
            c.execute("DELETE FROM votes WHERE vote_type='hexarchy'")
            c.execute("UPDATE voter_sessions SET voted_hexarchy=0")
        if t in ('charity','all'):
            c.execute("DELETE FROM votes WHERE vote_type='charity'")
            c.execute("UPDATE voter_sessions SET voted_charity=0")
        if t in ('democracy','all'):
            c.execute("DELETE FROM votes WHERE vote_type='democracy'")
            c.execute("DELETE FROM alliance_votes")
            # These per-resident records also drive the "Vote cast" state; without
            # clearing them a reset leaves ballots looking already-voted.
            c.execute("DELETE FROM resident_demo_votes WHERE vote_type='democracy'")
            c.execute("DELETE FROM resident_demo_votes WHERE vote_type='alliance'")
        if t == 'all':
            c.execute("DELETE FROM voter_sessions")
            c.execute("DELETE FROM resident_ballots")
            # Belt-and-suspenders: wipe any remaining per-resident vote records.
            try: c.execute("DELETE FROM resident_demo_votes")
            except Exception: pass
        c.commit()
    return jsonify({'ok':True})

# ── Admin Candidates ──────────────────────────────────────────────────────────
@app.route('/api/admin/candidates', methods=['GET'])
@require_admin
def admin_get_candidates():
    with get_election_db() as c:
        rows = [dict(r) for r in c.execute('SELECT * FROM candidates ORDER BY id').fetchall()]
    return jsonify(rows)

@app.route('/api/admin/candidates', methods=['POST'])
@require_admin
def admin_add_candidate():
    d = request.get_json(force=True)
    res_num = d.get('res_num') or d.get('resNum')
    res_num = int(res_num) if res_num else None
    with get_election_db() as c:
        cur = c.execute('INSERT INTO candidates (name,platform,res_num) VALUES (?,?,?)',
                        (d.get('name',''), d.get('platform',''), res_num))
        c.commit()
        row = dict(c.execute('SELECT * FROM candidates WHERE id=?',(cur.lastrowid,)).fetchone())
    return jsonify(row), 201

@app.route('/api/admin/candidates/<int:cid>', methods=['PUT'])
@require_admin
def admin_update_candidate(cid):
    d = request.get_json(force=True)
    res_num = d.get('res_num') or d.get('resNum')
    res_num = int(res_num) if res_num else None
    with get_election_db() as c:
        c.execute('UPDATE candidates SET name=?,platform=?,active=?,res_num=? WHERE id=?',
                  (d.get('name'), d.get('platform'), 1 if d.get('active',True) else 0, res_num, cid))
        c.commit()
        row = dict(c.execute('SELECT * FROM candidates WHERE id=?',(cid,)).fetchone())
    return jsonify(row)

@app.route('/api/admin/candidates/<int:cid>', methods=['DELETE'])
@require_admin
def admin_delete_candidate(cid):
    with get_election_db() as c:
        c.execute('DELETE FROM candidates WHERE id=?',(cid,))
        c.commit()
    return jsonify({'ok':True})

# ── Admin Election Charities ──────────────────────────────────────────────────
@app.route('/api/admin/charities', methods=['GET'])
@require_admin
def admin_get_election_charities():
    with get_election_db() as c:
        rows = [dict(r) for r in c.execute('SELECT * FROM election_charities ORDER BY id').fetchall()]
    return jsonify(rows)

@app.route('/api/admin/charities', methods=['POST'])
@require_admin
def admin_add_election_charity():
    d = request.get_json(force=True)
    with get_election_db() as c:
        cur = c.execute('INSERT INTO election_charities (name,description,min_votes) VALUES (?,?,?)',
                        (d.get('name',''), d.get('description',''), int(d.get('min_votes',20))))
        c.commit()
        row = dict(c.execute('SELECT * FROM election_charities WHERE id=?',(cur.lastrowid,)).fetchone())
    return jsonify(row), 201

@app.route('/api/admin/charities/<int:cid>', methods=['PUT'])
@require_admin
def admin_update_election_charity(cid):
    d = request.get_json(force=True)
    with get_election_db() as c:
        c.execute('UPDATE election_charities SET name=?,description=?,min_votes=?,active=? WHERE id=?',
                  (d.get('name'), d.get('description'), int(d.get('min_votes',20)),
                   1 if d.get('active',True) else 0, cid))
        c.commit()
        row = dict(c.execute('SELECT * FROM election_charities WHERE id=?',(cid,)).fetchone())
    return jsonify(row)

@app.route('/api/admin/charities/<int:cid>', methods=['DELETE'])
@require_admin
def admin_delete_election_charity(cid):
    with get_election_db() as c:
        c.execute('DELETE FROM election_charities WHERE id=?',(cid,))
        c.commit()
    return jsonify({'ok':True})

# ── Admin Proposals ───────────────────────────────────────────────────────────
@app.route('/api/admin/proposals', methods=['GET'])
@require_admin
def admin_get_proposals():
    with get_election_db() as c:
        rows = []
        for r in c.execute('SELECT * FROM proposals ORDER BY id').fetchall():
            p = dict(r)
            p['options'] = json.loads(p['options']) if p.get('options') else []
            rows.append(p)
    return jsonify(rows)

@app.route('/api/admin/proposals', methods=['POST'])
@require_admin
def admin_add_proposal():
    d = request.get_json(force=True)
    opts = json.dumps(d.get('options',[])) if d.get('options') else None
    with get_election_db() as c:
        cur = c.execute(
            'INSERT INTO proposals (title,type,description,threshold,threshold_val,options) VALUES (?,?,?,?,?,?)',
            (d.get('title',''), d.get('type','tax'), d.get('description',''),
             d.get('threshold','2/3'), d.get('threshold_val'), opts))
        c.commit()
        row = dict(c.execute('SELECT * FROM proposals WHERE id=?',(cur.lastrowid,)).fetchone())
        row['options'] = json.loads(row['options']) if row.get('options') else []
    return jsonify(row), 201

@app.route('/api/admin/proposals/<int:pid>', methods=['PUT'])
@require_admin
def admin_update_proposal(pid):
    d = request.get_json(force=True)
    opts = json.dumps(d.get('options',[])) if d.get('options') else None
    with get_election_db() as c:
        c.execute(
            'UPDATE proposals SET title=?,type=?,description=?,threshold=?,threshold_val=?,options=?,active=? WHERE id=?',
            (d.get('title'), d.get('type'), d.get('description'),
             d.get('threshold','2/3'), d.get('threshold_val'), opts,
             1 if d.get('active',True) else 0, pid))
        c.commit()
        row = dict(c.execute('SELECT * FROM proposals WHERE id=?',(pid,)).fetchone())
        row['options'] = json.loads(row['options']) if row.get('options') else []
    return jsonify(row)

@app.route('/api/admin/proposals/<int:pid>', methods=['DELETE'])
@require_admin
def admin_delete_proposal(pid):
    with get_election_db() as c:
        c.execute('DELETE FROM proposals WHERE id=?',(pid,))
        c.commit()
    return jsonify({'ok':True})

# ── Admin Results ─────────────────────────────────────────────────────────────
@app.route('/api/admin/results')
@require_admin
def admin_get_results():
    with get_election_db() as c:
        cands = [dict(r) for r in c.execute(
            "SELECT c.*, COALESCE(SUM(v.rating),0) as rating_sum, COUNT(v.id) as vote_count "
            "FROM candidates c LEFT JOIN votes v ON v.target_id=c.id AND v.vote_type='hexarchy' "
            "GROUP BY c.id ORDER BY rating_sum DESC").fetchall()]
        chars = [dict(r) for r in c.execute(
            "SELECT c.*, COALESCE(SUM(v.rating),0) as total_rating, COUNT(v.id) as vote_count "
            "FROM election_charities c LEFT JOIN votes v ON v.target_id=c.id AND v.vote_type='charity' "
            "GROUP BY c.id ORDER BY total_rating DESC").fetchall()]
        props = []
        for r in c.execute("SELECT * FROM proposals GROUP BY id ORDER BY id").fetchall():
            p = dict(r)
            vc = c.execute(
                "SELECT COALESCE(SUM(CASE WHEN choice='yes' THEN 1 ELSE 0 END),0) as yes_votes, "
                "COALESCE(SUM(CASE WHEN choice='no' THEN 1 ELSE 0 END),0) as no_votes "
                "FROM votes WHERE target_id=? AND vote_type='democracy'", (p['id'],)).fetchone()
            p['yes_votes'] = vc['yes_votes'] if vc else 0
            p['no_votes']  = vc['no_votes']  if vc else 0
            p['options']   = json.loads(p['options']) if p.get('options') else []
            if p['type'] == 'alliance':
                p['alliance_results'] = _get_alliance_results(c, p['id'])
            props.append(p)
        total_sess = c.execute('SELECT COUNT(*) as n FROM voter_sessions').fetchone()[0]
    return jsonify({'candidates':cands,'charities':chars,'proposals':props,'total_sessions':total_sess})
# ══════════════════════════════════════════════════════════════════════════════
# PERSONAL BALANCE
# ══════════════════════════════════════════════════════════════════════════════
@app.route("/personal-balance")
def personal_balance_page():
    return Response(open(os.path.join(BASE_DIR,"templates","personal_balance.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/personal-balance", methods=["POST"])
def api_personal_balance():
    """Return a resident's balance; officials may inspect a target Res#."""
    try:    data = request.get_json(force=True)
    except: return jsonify({"error": "Invalid request"}), 400
    res_id  = str(data.get("residentId", "")).strip()
    pw_raw  = str(data.get("password", "")).strip()
    if not res_id or not pw_raw:
        return jsonify({"error": "Missing credentials"}), 400
    try: res_id_int = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    viewer = _tax_authenticated_resident({})
    viewer_id = int(viewer["res_num"]) if viewer else res_id_int
    auth_pw = SESSION_MARKER if viewer else pw_raw
    if not viewer and not _auth_resident(viewer_id, pw_raw): return jsonify({"error": "Auth failed"}), 401
    target_raw = data.get("targetResId", viewer_id)
    try: res_id_int = int(target_raw)
    except: return jsonify({"error": "Invalid target Res#"}), 400
    if res_id_int != viewer_id and not _is_auditor_or_hexarchy(viewer_id, auth_pw):
        return jsonify({"error": "Not authorized — must be Hexarchy or Auditor"}), 403
    _r = _get_resident(res_id_int)
    if not _r: return jsonify({"error": f"Resident Res#{res_id_int} not found"}), 404
    bch_address = str(_r.get("bch_address","") or "").strip()
    import datetime as _dt
    yb  = int(_r.get("year_born") or 0)
    age = _dt.date.today().year - yb if yb else 0
    cdates = []
    for ck in ["child1","child2","child3","child4","child5"]:
        raw = _r.get(ck); cdates.append(parse_date(raw) if raw else None)
    num_children = sum(1 for d in cdates if d)
    sq1  = float(_r.get("sqft1") or 0); sq2  = float(_r.get("sqft2") or 0)
    sides= int(_r.get("hex_sides") or 0); shared=int(_r.get("shared") or 1) or 1
    wm   = float(_r.get("wealth_m") or 0)
    dep  = bool(_r.get("deputy")); dis = bool(_r.get("disabled"))
    sex  = str(_r.get("sex") or "M")
    try:
        result = calc_net(yb, dis, dep, sex, cdates, sq1, sq2, sides, shared, wm,
                          parse_date(_r.get("mort_date")), parse_date(_r.get("marriage_date")))
    except Exception:
        result = {}
    def _rv(k): return round(float(result.get(k) or 0), 2)
    a19 = float(result.get("a19") or 0)
    net = float(result.get("net_tax") or 0)
    from ark_budget import result_balance
    adj = result_balance(result, a19)
    gross_benefits = sum(float(result.get(k) or 0) for k in ("ubi", "maternity", "marriage_bonus", "mort_assist", "disability_pay", "deputy_pay"))
    total_taxes = sum(float(result.get(k) or 0) for k in ("child_tax", "sunlight_tax", "prop_tax", "wealth_tax", "charity_tax", "public_projects_tax"))
    taxes_owed = float(_r.get("taxes_owed") or 0)
    _, fee_pct, total_with_fee, months_late = calc_late_fee(taxes_owed, _r.get("last_paid") or "")
    wealth = _wealth_estimate_data(res_id_int)
    return jsonify({
        "wealthOutside": wealth["wealth_outside"], "wealthInside": wealth["wealth_inside"],
        "wealthComplete": wealth["complete"],
        "resId": res_id_int, "firstName": str(_r.get("first_name") or ""),
        "lastName": str(_r.get("last_name") or ""), "age": age,
        "num_children": num_children, "total_sqft": int(sq1 + sq2),
        "bchAddress": bch_address or None,
        "ubi": _rv("ubi"), "disability_pay": _rv("disability_pay"),
        "deputy_pay": _rv("deputy_pay"), "maternity": _rv("maternity"),
        "marriage_bonus": _rv("marriage_bonus"), "mort_assist": _rv("mort_assist"),
        "child_tax": _rv("child_tax"), "prop_tax": _rv("prop_tax"),
        "sunlight_tax": _rv("sunlight_tax"), "wealth_tax": _rv("wealth_tax"),
        "charity_tax": _rv("charity_tax"), "public_projects_tax": _rv("public_projects_tax"),
        "netPayment": round(net, 2), "a19": round(a19, 6), "adjustedPayment": adj,
        "grossBenefits": round(gross_benefits, 2), "adjustedBenefits": round(gross_benefits * a19, 2), "totalTaxes": round(total_taxes, 2),
        "taxesOwed": round(taxes_owed, 2), "taxesOwedWithFee": round(total_with_fee, 2),
        "lateFee": fee_pct, "monthsLate": months_late,
    })


# ══════════════════════════════════════════════════════════════════════════════
# ARTICLES OF SYNDICATION — Corporation Management
# ══════════════════════════════════════════════════════════════════════════════
SYND_DB = os.path.join(BASE_DIR, "syndication.db")
SYND_MEDIA_DIR = os.path.join(BULK_DATA, "Syndication_Media")

ART_SYN_FILE = os.path.join(BASE_DIR, "Art_Syn.xlsx")

def load_corp_types():
    """Read corporation types dynamically from Art_Syn.xlsx (cols A-D, rows 5+)."""
    try:
        wb = openpyxl.load_workbook(ART_SYN_FILE, data_only=True)
        ws = wb[wb.sheetnames[0]]
        types = {}
        for r in range(5, ws.max_row + 1):
            name = ws.cell(r, 1).value
            coin = ws.cell(r, 2).value
            mind = ws.cell(r, 3).value
            hand = ws.cell(r, 4).value
            if not name or coin is None or mind is None or hand is None:
                continue
            types[str(name).strip()] = {
                "coin": round(float(coin), 2),
                "mind": round(float(mind), 2),
                "hand": round(float(hand), 2),
            }
        return types
    except Exception as e:
        print(f"[!] Failed to load Art_Syn.xlsx: {e}")
        return {}

def _init_synd_db():
    import sqlite3
    conn = sqlite3.connect(SYND_DB)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS corporations (
            corp_id INTEGER PRIMARY KEY AUTOINCREMENT,
            password TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            corp_type TEXT NOT NULL,
            coin_pct REAL NOT NULL DEFAULT 33,
            mind_pct REAL NOT NULL DEFAULT 34,
            hand_pct REAL NOT NULL DEFAULT 33,
            est_monthly_profit REAL NOT NULL DEFAULT 0,
            est_monthly_revenue REAL,
            max_debt_pct REAL NOT NULL DEFAULT 0,
            ceo_res_id INTEGER NOT NULL,
            phone TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            twitter TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            banner TEXT NOT NULL DEFAULT '',
            images TEXT NOT NULL DEFAULT '',
            video TEXT NOT NULL DEFAULT '',
            pdf TEXT NOT NULL DEFAULT '',
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS corp_members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id INTEGER NOT NULL,
            res_id INTEGER NOT NULL,
            coin_amount REAL NOT NULL DEFAULT 0,
            mind_amount REAL NOT NULL DEFAULT 0,
            hand_amount REAL NOT NULL DEFAULT 0,
            salary REAL,
            hand_per_week REAL,
            is_ceo INTEGER NOT NULL DEFAULT 0,
            role TEXT NOT NULL DEFAULT 'member',
            FOREIGN KEY (corp_id) REFERENCES corporations(corp_id),
            UNIQUE(corp_id, res_id)
        );
        CREATE TABLE IF NOT EXISTS corp_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id INTEGER NOT NULL,
            res_id INTEGER NOT NULL,
            month_key TEXT NOT NULL,
            paid_at TEXT DEFAULT (datetime('now')),
            bch_amount REAL,
            txhash TEXT,
            UNIQUE(corp_id, res_id, month_key)
        );
        CREATE TABLE IF NOT EXISTS coin_orders (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id    INTEGER NOT NULL,
            res_id     INTEGER NOT NULL,
            order_type TEXT    NOT NULL CHECK(order_type IN ('buy','sell')),
            price_usd  REAL    NOT NULL,
            coin_qty   REAL    NOT NULL,
            coin_filled REAL   NOT NULL DEFAULT 0,
            status     TEXT    NOT NULL DEFAULT 'open' CHECK(status IN ('open','partial','filled','cancelled')),
            bch_address TEXT   NOT NULL DEFAULT '',
            created_at TEXT    DEFAULT (datetime('now')),
            updated_at TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS coin_trades (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id      INTEGER NOT NULL,
            buy_order_id INTEGER,
            sell_order_id INTEGER,
            buyer_res    INTEGER NOT NULL,
            seller_res   INTEGER NOT NULL,
            coin_qty     REAL    NOT NULL,
            price_usd    REAL    NOT NULL,
            bch_amount   REAL,
            txhash       TEXT    NOT NULL DEFAULT '',
            status       TEXT    NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','confirmed','failed')),
            created_at   TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS coin_price_history (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id  INTEGER NOT NULL,
            price_usd REAL   NOT NULL,
            recorded_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS corp_audit (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id     INTEGER NOT NULL,
            actor_res   INTEGER NOT NULL,
            actor_name  TEXT    NOT NULL DEFAULT '',
            role        TEXT    NOT NULL DEFAULT 'CEO',
            action      TEXT    NOT NULL DEFAULT '',
            field_name  TEXT    NOT NULL DEFAULT '',
            value_before TEXT   NOT NULL DEFAULT '',
            value_after  TEXT   NOT NULL DEFAULT '',
            created_at  TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS corp_profiles (
            corp_id     INTEGER PRIMARY KEY,
            bio         TEXT    NOT NULL DEFAULT '',
            profile_pic TEXT    NOT NULL DEFAULT '',
            banner      TEXT    NOT NULL DEFAULT '',
            slogan      TEXT    NOT NULL DEFAULT '',
            gallery     TEXT    NOT NULL DEFAULT '',
            video       TEXT    NOT NULL DEFAULT '',
            pdf         TEXT    NOT NULL DEFAULT '',
            policy1     TEXT    NOT NULL DEFAULT '',
            policy2     TEXT    NOT NULL DEFAULT '',
            policy3     TEXT    NOT NULL DEFAULT '',
            policy4     TEXT    NOT NULL DEFAULT '',
            policy5     TEXT    NOT NULL DEFAULT '',
            policy6     TEXT    NOT NULL DEFAULT '',
            updated_at  TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS corp_candidates (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id     INTEGER NOT NULL,
            res_id      INTEGER NOT NULL,
            slogan      TEXT    NOT NULL DEFAULT '',
            bio         TEXT    NOT NULL DEFAULT '',
            profile_pic TEXT    NOT NULL DEFAULT '',
            banner      TEXT    NOT NULL DEFAULT '',
            gallery     TEXT    NOT NULL DEFAULT '',
            video       TEXT    NOT NULL DEFAULT '',
            pdf         TEXT    NOT NULL DEFAULT '',
            policy1     TEXT    NOT NULL DEFAULT '',
            policy2     TEXT    NOT NULL DEFAULT '',
            policy3     TEXT    NOT NULL DEFAULT '',
            policy4     TEXT    NOT NULL DEFAULT '',
            policy5     TEXT    NOT NULL DEFAULT '',
            policy6     TEXT    NOT NULL DEFAULT '',
            created_at  TEXT    DEFAULT (datetime('now')),
            UNIQUE(corp_id, res_id)
        );
        CREATE TABLE IF NOT EXISTS corp_person_ratings (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id     INTEGER NOT NULL,
            rater_res   INTEGER NOT NULL,
            subject_res INTEGER NOT NULL,
            rating      INTEGER NOT NULL DEFAULT 5,
            updated_at  TEXT    DEFAULT (datetime('now')),
            UNIQUE(corp_id, rater_res, subject_res)
        );
        CREATE TABLE IF NOT EXISTS corp_person_comments (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id     INTEGER NOT NULL,
            rater_res   INTEGER NOT NULL,
            subject_res INTEGER NOT NULL,
            body        TEXT    NOT NULL DEFAULT '',
            created_at  TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS corp_anon_ratings (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id     INTEGER NOT NULL,
            rater_res   INTEGER NOT NULL,
            rating      INTEGER NOT NULL DEFAULT 5,
            updated_at  TEXT    DEFAULT (datetime('now')),
            UNIQUE(corp_id, rater_res)
        );
        CREATE TABLE IF NOT EXISTS corp_anon_comments (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id     INTEGER NOT NULL,
            rater_res   INTEGER NOT NULL,
            body        TEXT    NOT NULL DEFAULT '',
            created_at  TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS corp_recall_votes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id     INTEGER NOT NULL,
            res_id      INTEGER NOT NULL,
            reason      TEXT    NOT NULL DEFAULT '',
            voted_at    TEXT    DEFAULT (datetime('now')),
            UNIQUE(corp_id, res_id)
        );
        CREATE TABLE IF NOT EXISTS corp_elections (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id     INTEGER NOT NULL,
            status      TEXT    NOT NULL DEFAULT 'active',
            start_time  TEXT    DEFAULT (datetime('now')),
            end_time    TEXT,
            winner_res  INTEGER,
            UNIQUE(corp_id, status)
        );
        CREATE TABLE IF NOT EXISTS corp_election_votes (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            election_id   INTEGER NOT NULL,
            corp_id       INTEGER NOT NULL,
            voter_res     INTEGER NOT NULL,
            candidate_res INTEGER NOT NULL,
            score         INTEGER NOT NULL DEFAULT 5,
            equity_weight REAL    NOT NULL DEFAULT 0,
            created_at    TEXT    DEFAULT (datetime('now')),
            UNIQUE(election_id, voter_res, candidate_res)
        );
        CREATE TABLE IF NOT EXISTS corp_hand_trustees (
            corp_id     INTEGER NOT NULL,
            trustee_res INTEGER NOT NULL,
            assigned_by INTEGER NOT NULL,
            assigned_at TEXT    DEFAULT (datetime('now')),
            PRIMARY KEY(corp_id)
        );
    """)
    # Migrations for existing DBs
    for col in [
        ("est_monthly_revenue","REAL"),
        ("phone","TEXT NOT NULL DEFAULT ''"),
        ("email","TEXT NOT NULL DEFAULT ''"),
        ("twitter","TEXT NOT NULL DEFAULT ''"),
        ("display_name","TEXT NOT NULL DEFAULT ''"),
        ("banner","TEXT NOT NULL DEFAULT ''"),
        ("images","TEXT NOT NULL DEFAULT ''"),
        ("video","TEXT NOT NULL DEFAULT ''"),
        ("pdf","TEXT NOT NULL DEFAULT ''"),
    ]:
        try: c.execute(f"ALTER TABLE corporations ADD COLUMN {col[0]} {col[1]}")
        except: pass
    for col in [("salary","REAL"),("hand_per_week","REAL"),("role","TEXT NOT NULL DEFAULT 'member'")]:
        try: c.execute(f"ALTER TABLE corp_members ADD COLUMN {col[0]} {col[1]}")
        except: pass
    # Migrate corp_profiles — add new fields
    for col in [("gallery","TEXT NOT NULL DEFAULT ''"),("video","TEXT NOT NULL DEFAULT ''"),
                ("pdf","TEXT NOT NULL DEFAULT ''"),("policy1","TEXT NOT NULL DEFAULT ''"),
                ("policy2","TEXT NOT NULL DEFAULT ''"),("policy3","TEXT NOT NULL DEFAULT ''"),
                ("policy4","TEXT NOT NULL DEFAULT ''"),("policy5","TEXT NOT NULL DEFAULT ''"),
                ("policy6","TEXT NOT NULL DEFAULT ''")]:
        try: c.execute(f"ALTER TABLE corp_profiles ADD COLUMN {col[0]} {col[1]}")
        except: pass
    # Migrate corp_candidates — add new fields
    for col in [("gallery","TEXT NOT NULL DEFAULT ''"),("video","TEXT NOT NULL DEFAULT ''"),
                ("pdf","TEXT NOT NULL DEFAULT ''"),("policy1","TEXT NOT NULL DEFAULT ''"),
                ("policy2","TEXT NOT NULL DEFAULT ''"),("policy3","TEXT NOT NULL DEFAULT ''"),
                ("policy4","TEXT NOT NULL DEFAULT ''"),("policy5","TEXT NOT NULL DEFAULT ''"),
                ("policy6","TEXT NOT NULL DEFAULT ''")]:
        try: c.execute(f"ALTER TABLE corp_candidates ADD COLUMN {col[0]} {col[1]}")
        except: pass
    # Add scheduled election date to corporations
    try: c.execute("ALTER TABLE corporations ADD COLUMN election_date TEXT")
    except: pass
    # Coin/Mind trustee tables
    for sql in [
        "CREATE TABLE IF NOT EXISTS corp_coin_trustees (corp_id INTEGER NOT NULL PRIMARY KEY, trustee_res INTEGER NOT NULL, assigned_by INTEGER NOT NULL, assigned_at TEXT DEFAULT (datetime('now')))",
        "CREATE TABLE IF NOT EXISTS corp_mind_trustees (corp_id INTEGER NOT NULL PRIMARY KEY, trustee_res INTEGER NOT NULL, assigned_by INTEGER NOT NULL, assigned_at TEXT DEFAULT (datetime('now')))",
        "CREATE TABLE IF NOT EXISTS corp_mind_votes (id INTEGER PRIMARY KEY AUTOINCREMENT, corp_id INTEGER NOT NULL, created_by INTEGER NOT NULL, achievement TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', date_label TEXT NOT NULL DEFAULT '', nominee_res TEXT NOT NULL DEFAULT '', duration_weeks INTEGER NOT NULL DEFAULT 2, images TEXT NOT NULL DEFAULT '', video TEXT NOT NULL DEFAULT '', pdf TEXT NOT NULL DEFAULT '', end_time TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', created_at TEXT DEFAULT (datetime('now')))",
        "CREATE TABLE IF NOT EXISTS corp_mind_vote_ballots (id INTEGER PRIMARY KEY AUTOINCREMENT, vote_id INTEGER NOT NULL, corp_id INTEGER NOT NULL, voter_res INTEGER NOT NULL, score INTEGER NOT NULL, weight REAL NOT NULL DEFAULT 0, voted_at TEXT DEFAULT (datetime('now')), UNIQUE(vote_id, voter_res))",
        "CREATE TABLE IF NOT EXISTS corp_mind_vote_nominee_scores (id INTEGER PRIMARY KEY AUTOINCREMENT, vote_id INTEGER NOT NULL, voter_res INTEGER NOT NULL, nominee_res INTEGER NOT NULL, score INTEGER NOT NULL DEFAULT 5, voted_at TEXT DEFAULT (datetime('now')), UNIQUE(vote_id, voter_res, nominee_res))",
        "CREATE TABLE IF NOT EXISTS corp_mind_vote_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, vote_id INTEGER NOT NULL, corp_id INTEGER NOT NULL, voter_res INTEGER NOT NULL, comment TEXT NOT NULL DEFAULT '', posted_at TEXT DEFAULT (datetime(\'now\')))",
    ]:
        try: c.execute(sql)
        except Exception as e: print(f"[synd_init] {e}")
    # Audit revert columns
    for col,typ in [("reverted","INTEGER NOT NULL DEFAULT 0"),("reverted_by","INTEGER"),("reverted_at","TEXT"),("reverted_values","TEXT NOT NULL DEFAULT ''")]:
        try: c.execute(f"ALTER TABLE corp_audit ADD COLUMN {col} {typ}")
        except: pass
    # Max debt ceiling (% of revenue)
    try: c.execute("ALTER TABLE corporations ADD COLUMN max_debt_pct REAL NOT NULL DEFAULT 0")
    except: pass
    conn.commit()
    return conn

_init_synd_db().close()
os.makedirs(SYND_MEDIA_DIR, exist_ok=True)

@app.route("/syndication")
def syndication_page():
    return Response(open(os.path.join(BASE_DIR,"templates","syndication.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/syndication/<int:corp_id>/person/<int:res_id>")
def corp_person_page(corp_id, res_id):
    return Response(open(os.path.join(BASE_DIR,"templates","corp_person.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/syndication/<int:corp_id>")
def syndication_corp_page(corp_id):
    return Response(open(os.path.join(BASE_DIR,"templates","syndication_corp.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/syndication/media/<path:filename>")
def synd_media(filename):
    safe = os.path.basename(filename)
    fp = os.path.join(SYND_MEDIA_DIR, safe)
    if not os.path.exists(fp):
        return jsonify({"error":"Not found"}), 404
    ext = os.path.splitext(safe)[1].lower().lstrip(".")
    mime = {"jpg":"image/jpeg","jpeg":"image/jpeg","png":"image/png",
            "mp4":"video/mp4","pdf":"application/pdf"}.get(ext,"application/octet-stream")
    resp = send_from_directory(SYND_MEDIA_DIR, safe, mimetype=mime)
    if ext == "pdf": resp.headers["Content-Disposition"] = "inline"
    return resp

@app.route("/api/syndication/corp/<int:corp_id>")
def synd_get_corp(corp_id):
    """Public: return full info for one corporation."""
    conn = _init_synd_db()
    c = conn.cursor()
    r = c.execute("SELECT * FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not r:
        conn.close(); return jsonify({"error":"Not found"}), 404
    corp = dict(r)
    corp.pop("password", None)
    count = c.execute("SELECT COUNT(*) FROM corp_members WHERE corp_id=?", (corp_id,)).fetchone()[0]
    corp["member_count"] = count
    # Resolve CEO name
    _ceo_r = _get_lookup_resident(corp["ceo_res_id"])
    ceo_name = _ceo_r["name"] if _ceo_r else ("Res#" + str(corp["ceo_res_id"]))
    corp["ceo_name"] = ceo_name
    corp["images"] = [i for i in (corp.get("images","") or "").split(",") if i]
    corp["banner"] = corp.get("banner","") or ""
    conn.close()
    return jsonify({"corp": corp})

@app.route("/api/syndication/delete-corp", methods=["POST"])
def synd_delete_corp():
    """Delete a corporation. Only the CEO (with corp password) or Hexarchy can do this."""
    try:
        data    = request.get_json(force=True)
        corp_id = int(data.get("corp_id", 0))
        password= str(data.get("password","")).strip()
        res_id  = data.get("residentId")
        pw_raw  = str(data.get("resPw","")).strip()
        conn = _init_synd_db()
        c = conn.cursor()
        corp = c.execute("SELECT * FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
        if not corp:
            conn.close(); return jsonify({"error":"Corporation not found."}), 404
        is_hex = res_id and pw_raw and _is_hexarchy_only(res_id, pw_raw)
        is_ceo = password and verify_password(dict(corp)["password"], password)
        if not is_hex and not is_ceo:
            conn.close(); return jsonify({"error":"Not authorized."}), 403
        # Audit before deleting
        if is_hex:
            try:
                ci = _get_lookup_resident(int(res_id)); cn = ci["name"] if ci else f"Res#{res_id}"
                hex_audit_log(int(res_id), cn, "Corporation Deleted", dict(corp)["ceo_res_id"],
                              dict(corp)["name"] or f"Corp#{corp_id}", "corp_id", str(corp_id), "(deleted)")
            except Exception as _ae: print(f"[AUDIT] {_ae}")
        c.execute("DELETE FROM corp_payments WHERE corp_id=?", (corp_id,))
        c.execute("DELETE FROM corp_members WHERE corp_id=?", (corp_id,))
        _delete_media_files(SYND_MEDIA_DIR, dict(corp).get("images"), dict(corp).get("video"),
                            dict(corp).get("pdf"), dict(corp).get("logo"), dict(corp).get("banner"))
        c.execute("DELETE FROM corporations WHERE corp_id=?", (corp_id,))
        conn.commit(); conn.close()
        return jsonify({"success": True})
    except Exception as ex:
        return jsonify({"error": str(ex)}), 500

@app.route("/api/syndication/update-corp", methods=["POST"])
def synd_update_corp():
    """CEO-only: update all editable corporation fields including media."""
    import base64 as _b64, uuid as _uuid
    try:
        data = request.get_json(force=True)
        corp_id  = int(data.get("corp_id", 0))
        password = str(data.get("password", "")).strip()
        res_id   = data.get("residentId") or data.get("res_id")
    except:
        return jsonify({"error":"Bad request"}), 400
    conn = _init_synd_db()
    c = conn.cursor()
    r = c.execute("SELECT * FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not r:
        conn.close(); return jsonify({"error":"Not found"}), 404

    # Accept either (a) corp password OR (b) resident portal password where resident is CEO
    corp_pw_ok = bool(dict(r).get("password")) and verify_password(dict(r)["password"], password)
    res_pw_ok  = False
    if not corp_pw_ok and res_id:
        rid, rname = _hex_auth_resident(res_id, password)
        if rid and int(dict(r)["ceo_res_id"]) == rid:
            res_pw_ok = True
    if not corp_pw_ok and not res_pw_ok:
        conn.close(); return jsonify({"error":"Auth failed — must be CEO with valid portal credentials"}), 401

    def save_file(b64, ext, prefix):
        os.makedirs(SYND_MEDIA_DIR, exist_ok=True)
        raw_data = b64.split(",",1)[1] if "," in b64 else b64
        raw = _b64.b64decode(raw_data)
        fname = f"{prefix}_{_uuid.uuid4().hex[:10]}{ext}"
        with open(os.path.join(SYND_MEDIA_DIR, fname), "wb") as f: f.write(raw)
        return fname

    # Handle banner
    banner = dict(r).get("banner","") or ""
    if data.get("banner") and not str(data["banner"]).startswith("KEEP"):
        banner = save_file(data["banner"], ".jpg" if "jpeg" in (data["banner"].split(",")[0] if "," in data["banner"] else "").lower() else ".png", "synd_banner")

    # Handle images (up to 6, keep existing if not replaced)
    old_imgs = [i for i in (dict(r).get("images","") or "").split(",") if i]
    new_imgs_b64 = data.get("newImages", [])
    new_img_names = []
    for b64 in new_imgs_b64[:6]:
        if not b64: continue
        header = b64.split(",")[0] if "," in b64 else ""
        ext = ".png" if "png" in header.lower() else ".jpg"
        new_img_names.append(save_file(b64, ext, "synd_img"))
    keep_imgs = data.get("keepImages", old_imgs)  # list of filenames to keep
    merged_imgs = [i for i in keep_imgs if i in old_imgs] + new_img_names
    merged_imgs = merged_imgs[:6]

    # Video — keep existing if no new upload
    vid = dict(r).get("video","") or ""
    if data.get("video") and not str(data["video"]).startswith("KEEP"):
        vid = save_file(data["video"], ".mp4", "synd_vid")

    # PDF — keep existing if no new upload
    pdf = dict(r).get("pdf","") or ""
    if data.get("pdf") and not str(data["pdf"]).startswith("KEEP"):
        pdf = save_file(data["pdf"], ".pdf", "synd_pdf")

    fields = {
        "name":               str(data.get("name", dict(r)["name"])).strip()[:120],
        "display_name":       str(data.get("display_name", dict(r).get("display_name",""))).strip()[:120],
        "corp_type":          str(data.get("corp_type", dict(r)["corp_type"])).strip(),
        "est_monthly_profit": float(data["est_monthly_profit"]) if data.get("est_monthly_profit") else dict(r)["est_monthly_profit"],
        "est_monthly_revenue":float(data["est_monthly_revenue"]) if data.get("est_monthly_revenue") else dict(r).get("est_monthly_revenue"),
        "max_debt_pct":       float(data["max_debt_pct"]) if data.get("max_debt_pct") not in (None,"") else (dict(r).get("max_debt_pct") or 0),
        "coin_pct":           float(data.get("coin_pct", dict(r)["coin_pct"])),
        "mind_pct":           float(data.get("mind_pct", dict(r)["mind_pct"])),
        "hand_pct":           float(data.get("hand_pct", dict(r)["hand_pct"])),
        "phone":              str(data.get("phone", dict(r).get("phone",""))).strip()[:60],
        "email":              str(data.get("email", dict(r).get("email",""))).strip()[:120],
        "twitter":            str(data.get("twitter", dict(r).get("twitter",""))).strip()[:80],
        "banner":             banner,
        "images":             ",".join(merged_imgs),
        "video":              vid,
        "pdf":                pdf,
    }
    set_clause = ", ".join(f"{k}=?" for k in fields)
    c.execute(f"UPDATE corporations SET {set_clause} WHERE corp_id=?", (*fields.values(), corp_id))
    conn.commit(); conn.close()
    return jsonify({"success": True})

@app.route("/api/syndication/corp-types")
def synd_corp_types():
    return jsonify({"types": load_corp_types()})

@app.route("/api/syndication/get-corp-members", methods=["POST"])
def synd_get_corp_members():
    """Return member list for a corporation. No password needed — public member info."""
    data = request.get_json(force=True)
    corp_id = data.get("corp_id")
    if not corp_id:
        return jsonify({"error": "Missing corp_id"}), 400
    try: corp_id = int(corp_id)
    except: return jsonify({"error": "Invalid corp_id"}), 400
    try:
        conn = _init_synd_db()
        c = conn.cursor()
        corp = c.execute("SELECT * FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
        if not corp:
            conn.close()
            return jsonify({"error": "Corporation not found"}), 404
        members_raw = c.execute(
            "SELECT * FROM corp_members WHERE corp_id=? ORDER BY is_ceo DESC, res_id",
            (corp_id,)
        ).fetchall()
        totals_r = c.execute("SELECT SUM(coin_amount) tc,SUM(mind_amount) tm,SUM(hand_amount) th FROM corp_members WHERE corp_id=?", (corp_id,)).fetchone()
        conn.close()
        # Enrich with names and BCH addresses from residents.db
        _all_r = {r["res_num"]: r for r in _get_all_active_residents()}
        members = []
        corp_d = dict(corp)
        total_coin = totals_r["tc"] or 0; total_mind = totals_r["tm"] or 0; total_hand = totals_r["th"] or 0
        for m in [dict(row) for row in members_raw]:
            r = _all_r.get(m["res_id"])
            m["name"]        = (r.get("first_name","")+" "+r.get("last_name","")).strip() if r else f"Res#{m['res_id']}"
            m["bch_address"] = r.get("bch_address","") if r else ""
            eq = 0.0
            if total_coin > 0: eq += ((m.get("coin_amount") or 0) / total_coin) * (corp_d.get("coin_pct",0) / 100)
            if total_mind > 0: eq += ((m.get("mind_amount") or 0) / total_mind) * (corp_d.get("mind_pct",0) / 100)
            if total_hand > 0: eq += ((m.get("hand_amount") or 0) / total_hand) * (corp_d.get("hand_pct",0) / 100)
            m["equity_pct"] = round(eq * 100, 4)
            mind_eq = 0.0
            if total_mind > 0: mind_eq = ((m.get("mind_amount") or 0) / total_mind) * (corp_d.get("mind_pct",0) / 100)
            m["mind_equity_pct"] = round(mind_eq * 100, 4)
            members.append(m)
        return jsonify({"members": members, "corp": corp_d})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/syndication/login", methods=["POST"])
def synd_login():
    data = request.get_json(force=True)
    corp_id = data.get("corp_id")
    password = str(data.get("password", "")).strip()
    if not corp_id or not password:
        return jsonify({"error": "Missing credentials"}), 400
    try: corp_id = int(corp_id)
    except: return jsonify({"error": "Invalid Corp#"}), 400
    conn = _init_synd_db()
    c = conn.cursor()
    corp = c.execute("SELECT * FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not corp:
        conn.close()
        return jsonify({"error": "Corporation not found"}), 404
    if not verify_password(dict(corp)["password"], password):
        conn.close()
        return jsonify({"error": "Invalid password"}), 401
    corp_d = dict(corp)
    members = [dict(m) for m in c.execute("SELECT * FROM corp_members WHERE corp_id=? ORDER BY is_ceo DESC, res_id", (corp_id,)).fetchall()]
    # Resolve names from residents.db
    name_map = {r["res_num"]: (r.get("first_name","")+" "+r.get("last_name","")).strip() for r in _get_all_active_residents()}
    for m in members:
        m["name"] = name_map.get(m["res_id"], f"Res#{m['res_id']}")
    conn.close()
    corp_d.pop("password", None)
    return jsonify({"corp": corp_d, "members": members})

@app.route("/api/syndication/create", methods=["POST"])
def synd_create():
    import base64 as _b64, uuid as _uuid
    data = request.get_json(force=True)
    password = str(data.get("password", "")).strip()
    corp_type = str(data.get("corp_type", "")).strip()
    name = str(data.get("name", "")).strip()
    est_profit = float(data.get("est_monthly_profit", 0) or 0)
    est_revenue = data.get("est_monthly_revenue")
    phone        = str(data.get("phone","")).strip()[:60]
    email        = str(data.get("email","")).strip()[:120]
    twitter      = str(data.get("twitter","")).strip()[:80]
    display_name = str(data.get("display_name","")).strip()[:120]
    creator_res  = data.get("creator_res_id")
    if not password or not corp_type or not name:
        return jsonify({"error": "Missing required fields"}), 400
    try: creator_res = int(creator_res)
    except: return jsonify({"error": "Invalid Res#"}), 400
    defaults = load_corp_types().get(corp_type, {"coin": 33, "mind": 34, "hand": 33})
    coin = float(data.get("coin_pct", defaults.get("coin",33)))
    mind = float(data.get("mind_pct", defaults.get("mind",34)))
    hand = float(data.get("hand_pct", defaults.get("hand",33)))
    max_debt = float(data.get("max_debt_pct", 0) or 0)

    def save_file(b64, ext, prefix):
        os.makedirs(SYND_MEDIA_DIR, exist_ok=True)
        raw_data = b64.split(",",1)[1] if "," in b64 else b64
        raw = _b64.b64decode(raw_data)
        fname = f"{prefix}_{_uuid.uuid4().hex[:10]}{ext}"
        with open(os.path.join(SYND_MEDIA_DIR, fname), "wb") as f: f.write(raw)
        return fname

    banner_name = ""
    if data.get("banner"):
        b64 = data["banner"]
        header = b64.split(",")[0] if "," in b64 else ""
        ext = ".png" if "png" in header.lower() else ".jpg"
        banner_name = save_file(b64, ext, "synd_banner")

    img_names = []
    for b64 in (data.get("images") or [])[:6]:
        if not b64: continue
        header = b64.split(",")[0] if "," in b64 else ""
        ext = ".png" if "png" in header.lower() else ".jpg"
        img_names.append(save_file(b64, ext, "synd_img"))

    vid_name = ""
    if data.get("video"):
        vid_name = save_file(data["video"], ".mp4", "synd_vid")

    pdf_name = ""
    if data.get("pdf"):
        pdf_name = save_file(data["pdf"], ".pdf", "synd_pdf")

    conn = _init_synd_db()
    c = conn.cursor()
    ph = hash_pin(password)
    c.execute("""INSERT INTO corporations
                 (password, name, corp_type, coin_pct, mind_pct, hand_pct,
                  est_monthly_profit, est_monthly_revenue, max_debt_pct, ceo_res_id,
                  phone, email, twitter, display_name,
                  banner, images, video, pdf)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (ph, name, corp_type, coin, mind, hand,
               est_profit, float(est_revenue) if est_revenue else None, max_debt, creator_res,
               phone, email, twitter, display_name,
               banner_name, ",".join(img_names), vid_name, pdf_name))
    corp_id = c.lastrowid
    c.execute("""INSERT INTO corp_members (corp_id, res_id, coin_amount, mind_amount, hand_amount, is_ceo, role)
                 VALUES (?,?,0,0,0,1,'ceo')""", (corp_id, creator_res))
    conn.commit()
    conn.close()
    return jsonify({"success": True, "corp_id": corp_id})

@app.route("/api/syndication/update", methods=["POST"])
def synd_update():
    data = request.get_json(force=True)
    corp_id = data.get("corp_id")
    password = str(data.get("password", "")).strip()
    if not corp_id or not password:
        return jsonify({"error": "Missing credentials"}), 400
    try: corp_id = int(corp_id)
    except: return jsonify({"error": "Invalid Corp#"}), 400
    conn = _init_synd_db()
    c = conn.cursor()
    corp = c.execute("SELECT * FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not corp:
        conn.close(); return jsonify({"error": "Not found"}), 404
    if not verify_password(dict(corp)["password"], password):
        conn.close(); return jsonify({"error": "Auth failed"}), 401
    fields = {}
    for key in ["name","corp_type","coin_pct","mind_pct","hand_pct",
                "est_monthly_profit","est_monthly_revenue",
                "phone","email","twitter","display_name"]:
        if key in data:
            fields[key] = data[key]
    if fields:
        set_clause = ", ".join(f"{k}=?" for k in fields)
        c.execute(f"UPDATE corporations SET {set_clause} WHERE corp_id=?", (*fields.values(), corp_id))
        conn.commit()
    conn.close()
    return jsonify({"success": True})

@app.route("/api/syndication/add-member", methods=["POST"])
def synd_add_member():
    data = request.get_json(force=True)
    corp_id = data.get("corp_id")
    password = str(data.get("password", "")).strip()
    res_id = data.get("res_id")
    coin = float(data.get("coin_amount", 0))
    mind = float(data.get("mind_amount", 0))
    hand = float(data.get("hand_amount", 0))
    salary = data.get("salary")
    hand_per_week = data.get("hand_per_week")
    if not corp_id or not password or not res_id:
        return jsonify({"error": "Missing fields"}), 400
    try: corp_id = int(corp_id); res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    conn = _init_synd_db()
    c = conn.cursor()
    corp = c.execute("SELECT * FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not corp:
        conn.close(); return jsonify({"error": "Not found"}), 404
    if not verify_password(dict(corp)["password"], password):
        conn.close(); return jsonify({"error": "Auth failed"}), 401
    try:
        c.execute("""INSERT OR REPLACE INTO corp_members
                     (corp_id, res_id, coin_amount, mind_amount, hand_amount,
                      salary, hand_per_week,
                      is_ceo, role)
                     VALUES (?,?,?,?,?,?,?,
                      COALESCE((SELECT is_ceo FROM corp_members WHERE corp_id=? AND res_id=?),0),
                      COALESCE((SELECT role  FROM corp_members WHERE corp_id=? AND res_id=?),'member'))""",
                  (corp_id, res_id, coin, mind, hand,
                   float(salary) if salary else None,
                   float(hand_per_week) if hand_per_week else None,
                   corp_id, res_id, corp_id, res_id))
        conn.commit()
    except Exception as e:
        conn.close(); return jsonify({"error": str(e)}), 500
    conn.close()
    return jsonify({"success": True})

@app.route("/api/syndication/remove-member", methods=["POST"])
def synd_remove_member():
    data = request.get_json(force=True)
    corp_id = data.get("corp_id")
    password = str(data.get("password", "")).strip()
    res_id = data.get("res_id")
    if not corp_id or not password or not res_id:
        return jsonify({"error": "Missing fields"}), 400
    try: corp_id = int(corp_id); res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    conn = _init_synd_db()
    c = conn.cursor()
    corp = c.execute("SELECT * FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not corp:
        conn.close(); return jsonify({"error": "Not found"}), 404
    if not verify_password(dict(corp)["password"], password):
        conn.close(); return jsonify({"error": "Auth failed"}), 401
    member = c.execute("SELECT * FROM corp_members WHERE corp_id=? AND res_id=?", (corp_id, res_id)).fetchone()
    if not member:
        conn.close(); return jsonify({"error": "Member not found"}), 404
    if dict(member)["is_ceo"]:
        conn.close(); return jsonify({"error": "Cannot remove the CEO"}), 400
    c.execute("DELETE FROM corp_members WHERE corp_id=? AND res_id=?", (corp_id, res_id))
    conn.commit()
    conn.close()
    return jsonify({"success": True})

@app.route("/api/syndication/set-ceo", methods=["POST"])
def synd_set_ceo():
    data = request.get_json(force=True)
    corp_id = data.get("corp_id")
    password = str(data.get("password", "")).strip()
    new_ceo_res = data.get("res_id")
    if not corp_id or not password or not new_ceo_res:
        return jsonify({"error": "Missing fields"}), 400
    try: corp_id = int(corp_id); new_ceo_res = int(new_ceo_res)
    except: return jsonify({"error": "Invalid ID"}), 400
    conn = _init_synd_db()
    c = conn.cursor()
    corp = c.execute("SELECT * FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not corp:
        conn.close(); return jsonify({"error": "Not found"}), 404
    if not verify_password(dict(corp)["password"], password):
        conn.close(); return jsonify({"error": "Auth failed"}), 401
    # Demote old CEO
    c.execute("UPDATE corp_members SET is_ceo=0, role='member' WHERE corp_id=? AND is_ceo=1", (corp_id,))
    # Promote new CEO
    c.execute("UPDATE corp_members SET is_ceo=1, role='ceo' WHERE corp_id=? AND res_id=?", (corp_id, new_ceo_res))
    c.execute("UPDATE corporations SET ceo_res_id=? WHERE corp_id=?", (new_ceo_res, corp_id))
    conn.commit()
    conn.close()
    return jsonify({"success": True})

@app.route("/api/syndication/set-role", methods=["POST"])
def synd_set_role():
    """Set a member's role (coin_manager, hand_manager, member). Only CEO can do this."""
    data = request.get_json(force=True)
    corp_id = data.get("corp_id")
    password = str(data.get("password", "")).strip()
    res_id = data.get("res_id")
    new_role = str(data.get("role", "member")).strip()
    if not corp_id or not password or not res_id:
        return jsonify({"error": "Missing fields"}), 400
    if new_role not in ("member", "coin_manager", "hand_manager"):
        return jsonify({"error": "Invalid role"}), 400
    try: corp_id = int(corp_id); res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    conn = _init_synd_db()
    c = conn.cursor()
    corp = c.execute("SELECT * FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not corp:
        conn.close(); return jsonify({"error": "Not found"}), 404
    if not verify_password(dict(corp)["password"], password):
        conn.close(); return jsonify({"error": "Auth failed"}), 401
    member = c.execute("SELECT * FROM corp_members WHERE corp_id=? AND res_id=?", (corp_id, res_id)).fetchone()
    if not member:
        conn.close(); return jsonify({"error": "Member not found"}), 404
    if dict(member)["is_ceo"]:
        conn.close(); return jsonify({"error": "Cannot change role of CEO"}), 400
    c.execute("UPDATE corp_members SET role=? WHERE corp_id=? AND res_id=?", (new_role, corp_id, res_id))
    conn.commit()
    conn.close()
    return jsonify({"success": True})

@app.route("/api/syndication/view-all")
def synd_view_all():
    """Public endpoint: list all corporations (no password needed)."""
    conn = _init_synd_db()
    c = conn.cursor()
    corps = [dict(r) for r in c.execute(
        """SELECT corp_id, name, display_name, corp_type,
                  coin_pct, mind_pct, hand_pct,
                  est_monthly_profit, est_monthly_revenue, max_debt_pct,
                  ceo_res_id, phone, email, twitter, banner, created_at
           FROM corporations ORDER BY corp_id"""
    ).fetchall()]
    name_map = {r['res_num']: (r.get('first_name','')+' '+r.get('last_name','')).strip() for r in _get_all_active_residents()}
    for corp in corps:
        avg_r = c.execute("SELECT AVG(rating) av, COUNT(*) cnt FROM corp_anon_ratings WHERE corp_id=?", (corp["corp_id"],)).fetchone()
        corp["avg_rating"] = round(avg_r["av"], 1) if avg_r["av"] else None
        corp["rating_count"] = avg_r["cnt"] or 0
        corp.pop("password", None)
    conn.close()
    return jsonify({"corporations": corps})

@app.route("/api/syndication/check-member", methods=["POST"])
def synd_check_member():
    """Check which corporations a resident belongs to (no password needed - public membership)."""
    data = request.get_json(force=True)
    res_id = data.get("res_id")
    try: res_id = int(res_id)
    except: return jsonify({"corps": []})
    conn = _init_synd_db()
    c = conn.cursor()
    rows = c.execute("SELECT corp_id FROM corp_members WHERE res_id=?", (res_id,)).fetchall()
    conn.close()
    return jsonify({"corps": [r["corp_id"] for r in rows]})



@app.route("/api/syndication/payment-status", methods=["POST"])
def synd_payment_status():
    """Return payment status for this month for all members of a corp."""
    import datetime as _dt
    data = request.get_json(force=True)
    corp_id = data.get("corp_id")
    try: corp_id = int(corp_id)
    except: return jsonify({"error":"Invalid"}), 400
    month_key = _dt.date.today().strftime("%Y-%m")
    conn = _init_synd_db()
    c = conn.cursor()
    rows = c.execute("SELECT res_id, bch_amount, txhash FROM corp_payments WHERE corp_id=? AND month_key=?",
                     (corp_id, month_key)).fetchall()
    conn.close()
    paid = {r["res_id"]: {"bch_amount": r["bch_amount"], "txhash": r["txhash"]} for r in rows}
    return jsonify({"month_key": month_key, "paid": paid})

@app.route("/api/syndication/record-payment", methods=["POST"])
def synd_record_payment():
    return payment_unavailable()

# ══════════════════════════════════════════════════════════════════════════════
# IMMIGRATION MANAGEMENT
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/api/immigration/update", methods=["POST"])
def immigration_update():
    """Update ref_checked or immigration_interview for a target resident.
    Only Judges and Hexarchy can use this.
    Values: 0=Processing, 1=Checked/Passed, 2=Declined"""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    target_res = data.get("targetResId")
    ref_val = data.get("refChecked")  # 0, 1, or 2
    immig_val = data.get("immigrationInterview")  # 0, 1, or 2
    if not res_id or not pw_raw: return jsonify({"error":"Missing credentials"}),400
    if not target_res: return jsonify({"error":"Missing target Res#"}),400
    try: res_id = int(res_id); target_res = int(target_res)
    except: return jsonify({"error":"Invalid ID"}),400
    _r = _auth_resident(res_id, pw_raw)
    if not _r: return jsonify({"error": "Auth failed"}), 401
    # Check Judge or Hexarchy — use SQLite
    is_authorized = _is_hexarchy_only(res_id, pw_raw)
    if not is_authorized:
        conn = _res_db()
        if conn:
            try:
                rows = conn.execute(
                    "SELECT active, position FROM gov_employees WHERE res_num=?", (int(res_id),)
                ).fetchall()
                conn.close()
                for row in rows:
                    if str(row[0] or "").strip().lower() not in ("yes","y","true","1"): continue
                    if "judge" in str(row[1] or "").lower():
                        is_authorized = True; break
            except: conn.close()
    if not is_authorized:
        return jsonify({"error":"Only Judges and Hexarchy can update immigration status."}),403
    # Ensure the tri-state column exists before we try to write it (otherwise
    # the UPDATE silently fails and "Declined" is never stored).
    _ensure_immigration_interview_col()
    # Find target using SQLite
    _t = _get_resident(target_res)
    if not _t:
        return jsonify({"error":f"Target Res#{target_res} not found."}),404
    target_name = f"{_t.get('first_name','')} {_t.get('last_name','')}".strip()
    # Update residents.db directly
    changes = []
    if ref_val is not None:
        try: ref_val = int(ref_val)
        except: ref_val = 0
        if ref_val not in (0,1,2): ref_val = 0
        _db_write_field(target_res, "ref_checked", ref_val)
        labels = {0:"Processing",1:"Checked",2:"Declined"}
        changes.append(f"References → {labels.get(ref_val,'?')}")
    if immig_val is not None:
        try: immig_val = int(immig_val)
        except: immig_val = 0
        if immig_val not in (0,1,2): immig_val = 0
        # NOTE: _db_write_field("immigration_interview", ...) remaps via
        # _COL_TO_DB onto the 0/1 immigration_approved column, which would
        # discard the "Declined" (2) state. Write the tri-state directly to
        # the real column so it actually persists.
        _conn = _res_db()
        if _conn:
            try:
                _conn.execute("UPDATE residents SET immigration_interview=?, updated_at=datetime('now') WHERE res_num=?",
                              (immig_val, int(target_res)))
                _conn.commit()
            except Exception as _ie: print(f"[WARN] write immigration_interview: {_ie}")
            finally: _conn.close()
        # immigration_approved mirrors immigration_interview == 1 (drives UBI/access gating)
        _db_write_field(target_res, "immigration_approved", 1 if immig_val == 1 else 0)
        labels = {0:"Processing",1:"Passed",2:"Declined"}
        changes.append(f"Immigration Interview → {labels.get(immig_val,'?')}")
    if not changes: return jsonify({"error":"No changes specified."}),400
    # Also mirror to Excel if available
    try:
        _wb = load_wb()
        if _wb and RES_SHEET in _wb.sheetnames:
            _ws = _wb[RES_SHEET]
            for row in _ws.iter_rows(min_row=2):
                dr = row[COL["res_num"]-1].value
                if not isinstance(dr,(int,float)) or int(dr)!=target_res: continue
                if ref_val is not None:   _ws.cell(row[0].row, COL["ref_checked"]).value = ref_val
                if immig_val is not None: _ws.cell(row[0].row, COL["immigration_interview"]).value = immig_val
                _wb.save(EXCEL_FILE); break
    except Exception as _xe: print(f"[WARN] Excel immigration sync: {_xe}")
    # Audit log — only for hexarchy members
    if _is_hexarchy_only(res_id, pw_raw):
        try:
            caller_info = _get_lookup_resident(res_id)
            caller_name = caller_info["name"] if caller_info else f"Res#{res_id}"
            hex_audit_log(res_id, caller_name, "Immigration Updated",
                          target_res, target_name, "immigration",
                          "(previous)", "; ".join(changes))
        except Exception as _ae:
            print(f"[AUDIT WARN] {_ae}")
    return jsonify({"success":True, "target":target_name, "targetResId":target_res, "changes":changes})

@app.route("/api/immigration/lookup", methods=["POST"])
def immigration_lookup():
    """Look up immigration status for a target resident. Uses SQLite."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    target = data.get("targetResId")
    if not res_id or not pw_raw or not target: return jsonify({"error":"Missing fields"}),400
    if not _is_hexarchy_only(res_id, pw_raw) and not _auth_resident(res_id, pw_raw):
        return jsonify({"error":"Auth failed"}),401
    _ensure_immigration_interview_col()
    r = _get_resident(int(target))
    if not r:
        return jsonify({"found": False, "error": f"Resident #{target} not found"}), 404
    # Prefer the tri-state interview value; fall back to the approved flag for
    # rows that predate the column (approved==1 → Passed, else Processing).
    interview = r.get("immigration_interview")
    if interview is None:
        interview = 1 if int(r.get("immigration_approved", 0) or 0) == 1 else 0
    # The frontend reads: found, name, resId, refChecked, immigrationInterview.
    return jsonify({
        "found": True,
        "resId": r["res_num"],
        "name": f"{r.get('first_name','')} {r.get('last_name','')}".strip(),
        "refChecked": int(r.get("ref_checked", 0) or 0),
        "immigrationInterview": int(interview or 0),
        # keep snake_case aliases for any other caller
        "ref_checked": int(r.get("ref_checked", 0) or 0),
        "immigration_approved": int(r.get("immigration_approved", 0) or 0),
    })


@app.route("/jury-duty")
def jury_duty_page():
    return Response(open(os.path.join(BASE_DIR,"templates","jury_duty.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/maga-rampage")
def maga_rampage_page():
    return Response(open(os.path.join(BASE_DIR,"templates","maga_rampage.html"),encoding="utf-8").read(), mimetype="text/html")

# ── Propaganda ────────────────────────────────────────────────────────────────
PROP_DIR = os.path.join(BULK_DATA, "Propaganda")

def _get_prop_videos():
    """Return sorted list of MP4 files from Propaganda folder, each with an ID."""
    os.makedirs(PROP_DIR, exist_ok=True)
    files = sorted([f for f in os.listdir(PROP_DIR) if f.lower().endswith(".mp4")])
    return [{"id": i + 1, "filename": f} for i, f in enumerate(files)]

@app.route("/prop")
def propaganda_page():
    return Response(open(os.path.join(BASE_DIR,"templates","propaganda.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/prop/<int:video_id>")
def propaganda_video_page(video_id):
    return Response(open(os.path.join(BASE_DIR,"templates","propaganda.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/prop/list")
def prop_list():
    videos = _get_prop_videos()
    return jsonify({"videos": videos, "count": len(videos)})

@app.route("/api/prop/video/<int:video_id>")
def prop_serve_video(video_id):
    videos = _get_prop_videos()
    if not videos or video_id < 1 or video_id > len(videos):
        return jsonify({"error": "Not found"}), 404
    filename = videos[video_id - 1]["filename"]
    return send_from_directory(PROP_DIR, filename, mimetype="video/mp4")

@app.route("/visualizers")
def visualizers_page():
    return Response(open(os.path.join(BASE_DIR,"templates","visualizers.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/asset-visualizer")
def asset_visualizer_page():
    return Response(open(os.path.join(BASE_DIR,"templates","asset_visualizer.html"),encoding="utf-8").read(), mimetype="text/html")

# ── Asset Visualizer API ───────────────────────────────────────────────────────
_ASSET_CACHE = {}
_ASSET_CACHE_TTL = 300  # 5 minutes

def _asset_cached(key, fn):
    import time as _t
    now = _t.time()
    if key in _ASSET_CACHE:
        val, ts = _ASSET_CACHE[key]
        if now - ts < _ASSET_CACHE_TTL:
            return val
    val = fn()
    _ASSET_CACHE[key] = (val, now)
    return val

SP500_TICKERS = [
    "MMM","AOS","ABT","ABBV","ACN","ADBE","AMD","AES","AFL","A","APD","ABNB","AKAM","ALB","ARE",
    "ALGN","ALLE","LNT","ALL","GOOGL","GOOG","MO","AMZN","AMCR","AEE","AAL","AEP","AXP","AIG",
    "AMT","AWK","AMP","AME","AMGN","APH","ADI","ANSS","AON","APA","APO","AAPL","AMAT","APTV",
    "ACGL","ADM","ANET","AJG","AIZ","T","ATO","ADSK","ADP","AZO","AVB","AVY","AXON","BKR","BALL",
    "BAC","BK","BBWI","BAX","BDX","BRK-B","BBY","TECH","BIIB","BLK","BX","BA","BCR","BMY","AVGO",
    "BR","BRO","BF-B","BLDR","BSX","BMI","CHRW","CDNS","CZR","CPT","CPB","COF","CAH","KMX","CCL",
    "CARR","CTLT","CAT","CBOE","CBRE","CDW","CE","COR","CNC","CNX","CDAY","CF","CRL","SCHW","CHTR",
    "CVX","CMG","CB","CHD","CI","CINF","CTAS","CSCO","C","CFG","CLX","CME","CMS","KO","CTSH","CL",
    "CMCSA","CAG","COP","ED","STZ","CEG","COO","CPRT","GLW","CPAY","CTVA","CSGP","COST","CTRA",
    "CRWD","CCI","CSX","CMI","CVS","DHR","DRI","DVA","DAY","DECK","DE","DELL","DAL","DVN","DXCM",
    "FANG","DLR","DFS","DG","DLTR","D","DPZ","DOV","DOW","DHI","DTE","DUK","DD","EMN","ETN","EBAY",
    "ECL","EIX","EW","EA","ELV","EMR","ENPH","ETR","EOG","EPAM","EQT","EFX","EQIX","EQR","ERIE",
    "ESS","EL","EG","EVRST","ES","EXC","EXPE","EXPD","EXR","XOM","FFIV","FDS","FICO","FAST","FRT",
    "FDX","FIS","FITB","FSLR","FE","FI","FMC","F","FTNT","FTV","FOXA","FOX","BEN","FCX","GRMN",
    "IT","GE","GEHC","GEV","GEN","GNRC","GD","GIS","GM","GPC","GILD","GS","HAL","HIG","HAS","HCA",
    "DOC","HSIC","HSY","HES","HPE","HLT","HOLX","HD","HON","HRL","HST","HWM","HPQ","HUBB","HUM",
    "HBAN","HII","IBM","IEX","IDXX","ITW","INCY","IR","PODD","INTC","ICE","IFF","IP","IPG","INTU",
    "ISRG","IVZ","INVH","IQV","IRM","JBHT","JBL","JKHY","J","JNJ","JCI","JPM","JNPR","K","KVUE",
    "KDP","KEY","KEYS","KMB","KIM","KMI","KKR","KLAC","KHC","KR","LHX","LH","LRCX","LW","LVS",
    "LDOS","LEN","LLY","LIN","LYV","LKQ","LMT","L","LOW","LULU","LYB","MTB","MRO","MPC","MKTX",
    "MAR","MMC","MLM","MAS","MA","MTCH","MKC","MCD","MCK","MDT","MRK","META","MET","MTD","MGM",
    "MCHP","MU","MSFT","MAA","MRNA","MHK","MOH","TAP","MDLZ","MPWR","MNST","MCO","MS","MOS","MSI",
    "MSCI","NDAQ","NTAP","NWS","NWSA","NEE","NKE","NEM","NFLX","NWL","NRG","NUE","NVDA","NVR",
    "NXPI","ORLY","OXY","ODFL","OMC","ON","OKE","ORCL","OTIS","PCAR","PKG","PLTR","PANW","PARA",
    "PH","PAYX","PAYC","PYPL","PNR","PEP","PFE","PCG","PM","PSX","PNW","PNC","POOL","PPG","PPL",
    "PFG","PG","PGR","PRU","PEG","PTC","PSA","PHM","QRVO","PWR","QCOM","DGX","RL","RJF","RTX",
    "O","REG","REGN","RF","RSG","RMD","RVTY","ROK","ROL","ROP","ROST","RCL","SPGI","CRM","SBAC",
    "SLB","STX","SRE","NOW","SHW","SPG","SWKS","SJM","SW","SNA","SOLV","SO","LUV","SWK","SBUX",
    "STT","STLD","STE","SYK","SMCI","SYF","SNPS","SYY","TMUS","TROW","TTWO","TPR","TGT","TEL",
    "TDY","TFX","TER","TSLA","TXN","TXT","TMO","TJX","TT","TSCO","TDG","TRV","TRMB","TFC","TYL",
    "TSN","USB","UBER","UDR","ULTA","UNP","UAL","UPS","URI","UNH","UHS","VLO","VTR","VLTO","VRSN",
    "VRSK","VZ","VRTX","VTRS","VICI","V","VST","VMC","WRB","GWW","WAB","WBA","WMT","DIS","WBD",
    "WM","WAT","WEC","WFC","WELL","WST","WDC","WY","WMB","WTW","WYNN","XEL","XYL","YUM","ZBRA",
    "ZBH","ZTS"
]

TOP_STOCKS = ["AAPL","MSFT","NVDA","GOOGL","AMZN","META","TSLA","BRK-B","LLY","AVGO"]
TOP_CRYPTO_IDS = "bitcoin,ethereum,tether,binancecoin,solana,ripple,usd-coin,dogecoin,cardano,avalanche-2"
TOP_FOREX = ["EUR","GBP","JPY","CHF","AUD","CAD","CNY","HKD","SEK","NOK"]
TOP_COMMODITIES = ["GOLD","SILVER","OIL","NATGAS","COPPER","WHEAT","CORN","PLATINUM","COFFEE","SUGAR"]

FOREX_MAP = {
    "EUR":"EURUSD=X","GBP":"GBPUSD=X","JPY":"JPYUSD=X","CHF":"CHFUSD=X",
    "AUD":"AUDUSD=X","CAD":"CADUSD=X","CNY":"CNYUSD=X","HKD":"HKDUSD=X",
    "SEK":"SEKUSD=X","NOK":"NOKUSD=X","MXN":"MXNUSD=X","INR":"INRUSD=X",
    "BRL":"BRLUSD=X","KRW":"KRWUSD=X","SGD":"SGDUSD=X","NZD":"NZDUSD=X",
    "DKK":"DKKUSD=X","TRY":"TRYUSD=X","ZAR":"ZARUSD=X","THB":"THBUSD=X",
}
COMMODITY_MAP = {
    "GOLD":"GC=F","SILVER":"SI=F","PLATINUM":"PL=F","PALLADIUM":"PA=F",
    "OIL":"CL=F","CRUDE":"CL=F","NATGAS":"NG=F","GAS":"NG=F","NATURALGAS":"NG=F",
    "COPPER":"HG=F","WHEAT":"ZW=F","CORN":"ZC=F","SOYBEANS":"ZS=F","SOY":"ZS=F",
    "COFFEE":"KC=F","SUGAR":"SB=F","COCOA":"CC=F","COTTON":"CT=F",
    "LUMBER":"LBS=F","RICE":"ZR=F","OATS":"ZO=F",
}
# Above-ground supply (tonnes) for precious metals — allows "stock value" calculation
_METAL_SUPPLY_T = {
    "GOLD":212000, "SILVER":1700000, "PLATINUM":2500, "PALLADIUM":200,
}
_TROY_OZ_PER_T = 32150.7

def _is_forex(sym):     return sym.upper() in FOREX_MAP
def _is_commodity(sym): return sym.upper() in COMMODITY_MAP

def _commodity_cap(sym, price):
    """Market cap for precious metals = above-ground supply × price. None for others."""
    supply = _METAL_SUPPLY_T.get(sym.upper())
    if not supply or not price: return None
    return round(supply * _TROY_OZ_PER_T * price)

# ── Stooq fallback (free, no API key, decades of daily history) ──────────────
# Used whenever Yahoo/yfinance errors out or returns truncated history
# (Yahoo aggressively rate-limits; old yfinance versions often get only the
# last few weeks/months of data, or nothing at all for forex tickers).
STOOQ_FOREX = {   # symbol -> (stooq pair, invert_to_get_XXX/USD)
    "EUR":("eurusd",False),"GBP":("gbpusd",False),"AUD":("audusd",False),
    "NZD":("nzdusd",False),"JPY":("usdjpy",True),"CHF":("usdchf",True),
    "CAD":("usdcad",True),"CNY":("usdcny",True),"HKD":("usdhkd",True),
    "SEK":("usdsek",True),"NOK":("usdnok",True),"MXN":("usdmxn",True),
    "INR":("usdinr",True),"BRL":("usdbrl",True),"KRW":("usdkrw",True),
    "SGD":("usdsgd",True),"DKK":("usddkk",True),"TRY":("usdtry",True),
    "ZAR":("usdzar",True),"THB":("usdthb",True),
}
STOOQ_COMMODITY = {
    "GOLD":"gc.f","SILVER":"si.f","PLATINUM":"pl.f","PALLADIUM":"pa.f",
    "OIL":"cl.f","CRUDE":"cl.f","NATGAS":"ng.f","GAS":"ng.f","NATURALGAS":"ng.f",
    "COPPER":"hg.f","WHEAT":"zw.f","CORN":"zc.f","SOYBEANS":"zs.f","SOY":"zs.f",
    "COFFEE":"kc.f","SUGAR":"sb.f","COCOA":"cc.f","COTTON":"ct.f",
    "RICE":"zr.f","OATS":"zo.f","LUMBER":"ls.f",
}
_RANGE_DAYS = {"1D":1,"1W":7,"1M":30,"3M":91,"6M":182,"1Y":365,
               "3Y":1095,"5Y":1825,"10Y":3650,"30Y":10950}

def _stooq_symbol(sym, asset_type):
    """Map a display symbol to (stooq_symbol, invert) or raise."""
    s = sym.upper()
    if asset_type == "Currency":
        if s in STOOQ_FOREX: return STOOQ_FOREX[s]
        raise ValueError(f"No Stooq mapping for currency {s}")
    if asset_type == "Commodity":
        if s in STOOQ_COMMODITY: return (STOOQ_COMMODITY[s], False)
        raise ValueError(f"No Stooq mapping for commodity {s}")
    # Stock — US listing (BRK-B -> brk-b.us)
    return (s.lower() + ".us", False)

def _stooq_rows(stooq_sym, interval):
    """Download daily/weekly/monthly CSV from Stooq. interval: d / w / m."""
    import requests as _req, csv as _csv, io as _io
    url = f"https://stooq.com/q/d/l/?s={stooq_sym}&i={interval}"
    r = _req.get(url, headers={"User-Agent":"Mozilla/5.0"}, timeout=15)
    r.raise_for_status()
    text = (r.text or "").strip()
    if not text or text.lower().startswith("no data") or "<html" in text[:200].lower():
        raise ValueError(f"Stooq has no data for {stooq_sym}")
    rows = [row for row in _csv.DictReader(_io.StringIO(text))
            if row.get("Date") and row.get("Close")]
    if not rows:
        raise ValueError(f"Stooq returned empty data for {stooq_sym}")
    return rows

def _stooq_history(sym, range_, asset_type, cap_fn=None):
    """Full-depth history from Stooq (daily granularity or coarser)."""
    import datetime as _dt
    stooq_sym, invert = _stooq_symbol(sym, asset_type)
    interval = "d"
    if range_ in ("3Y","5Y"):   interval = "w"
    if range_ in ("10Y","30Y"): interval = "m"
    rows = _stooq_rows(stooq_sym, interval)
    # Archive full daily history into markets.db so future loads are local
    if interval == "d" and asset_type in ("Stock", "Commodity") and not invert:
        try:
            _db_upsert_history(sym, asset_type,
                               [r["Date"] for r in rows],
                               [float(r["Close"]) for r in rows if r.get("Close")],
                               [r.get("Volume") for r in rows])
        except Exception:
            pass
    cutoff = (_dt.datetime.now() - _dt.timedelta(days=_RANGE_DAYS.get(range_,365))).strftime("%Y-%m-%d")
    rows = [r for r in rows if r["Date"] >= cutoff] or rows[-2:]
    dates, prices, vols = [], [], []
    for r in rows:
        try:    px = float(r["Close"])
        except: continue
        if invert and px: px = 1.0 / px
        dates.append(r["Date"] + " 00:00")
        prices.append(round(px, 6))
        try:    vols.append(int(float(r.get("Volume") or 0)))
        except: vols.append(None)
    if not prices: raise ValueError(f"Stooq parse failed for {stooq_sym}")
    caps = [cap_fn(p) if cap_fn and p else None for p in prices]
    return {"ticker":sym.upper(),"range":range_,"dates":dates,"prices":prices,
            "volumes":vols,"market_caps":caps,
            "mc_rev_ratios":[],"mc_earn_ratios":[],"float_pcts":[],"quarterly":{},
            "source":"stooq"}

def _stooq_quote(sym, asset_type, cap_override=None):
    """Quote built from the last two daily closes on Stooq."""
    stooq_sym, invert = _stooq_symbol(sym, asset_type)
    rows = _stooq_rows(stooq_sym, "d")[-2:]
    closes = []
    for r in rows:
        px = float(r["Close"])
        if invert and px: px = 1.0 / px
        closes.append(px)
    price = round(closes[-1], 6)
    chg = round((closes[-1]-closes[0])/closes[0]*100, 4) if len(closes) == 2 and closes[0] else None
    try:    vol = int(float(rows[-1].get("Volume") or 0)) or None
    except: vol = None
    mc = cap_override(price) if cap_override and price else None
    return {"symbol":sym.upper(),"name":sym.upper(),"price":price,"change_pct":chg,
            "market_cap":mc,"volume":vol,"revenue":None,"earnings":None,
            "pe_ratio":None,"ps_ratio":None,"currency":"USD","sector":asset_type}

# ── Local historical archive (markets.db) ────────────────────────────────────
# Built by build_markets_db.py (BUILD_MARKETS_DB.bat). Holds full daily close
# history — up to ~50 years — for gold, silver, and stocks. Charts are served
# from here first: instant loads, immune to Yahoo/Stooq outages. Live stooq
# fetches also upsert into it, so it stays fresh automatically once built.
MARKETS_DB = os.path.join(BASE_DIR, "markets.db")
_DB_STALE_DAYS = 21   # fall back to live APIs if local data is older than this

def _markets_db():
    import sqlite3
    conn = sqlite3.connect(MARKETS_DB)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS prices (
            symbol TEXT NOT NULL, asset_type TEXT NOT NULL,
            date TEXT NOT NULL, close REAL NOT NULL, volume REAL,
            PRIMARY KEY (symbol, date));
        CREATE INDEX IF NOT EXISTS idx_prices_sym_date ON prices(symbol, date);
        CREATE TABLE IF NOT EXISTS meta (
            symbol TEXT PRIMARY KEY, asset_type TEXT, first_date TEXT,
            last_date TEXT, row_count INTEGER, downloaded_at TEXT);
    """)
    return conn

def _db_upsert_history(sym, asset_type, dates, prices, vols):
    """Store daily closes pulled from a live source into markets.db."""
    try:
        rows = []
        for d, p, v in zip(dates, prices, vols or [None]*len(prices)):
            if p is None: continue
            rows.append((sym.upper(), asset_type, d[:10], float(p),
                         float(v) if v else None))
        if not rows: return
        conn = _markets_db()
        conn.executemany(
            "INSERT OR REPLACE INTO prices(symbol,asset_type,date,close,volume) VALUES (?,?,?,?,?)",
            rows)
        conn.execute(
            "INSERT OR REPLACE INTO meta(symbol,asset_type,first_date,last_date,row_count,downloaded_at) "
            "SELECT symbol, asset_type, MIN(date), MAX(date), COUNT(*), datetime('now') "
            "FROM prices WHERE symbol=? GROUP BY symbol, asset_type",
            (sym.upper(),))
        conn.commit(); conn.close()
    except Exception:
        pass   # archive writes are best-effort, never break a live response

def _db_history(sym, range_, asset_type, cap_fn=None):
    """Serve chart history from markets.db. Raises if missing or stale."""
    import datetime as _dt
    if range_ in ("1D", "1W"):
        raise ValueError("intraday ranges are served live")   # DB is daily-only
    if not os.path.exists(MARKETS_DB):
        raise ValueError("markets.db not built yet")
    conn = _markets_db()
    cutoff = (_dt.datetime.now()
              - _dt.timedelta(days=_RANGE_DAYS.get(range_, 365))).strftime("%Y-%m-%d")
    rows = conn.execute(
        "SELECT date, close, volume FROM prices WHERE symbol=? AND date>=? ORDER BY date",
        (sym.upper(), cutoff)).fetchall()
    if len(rows) < 2:
        # fall back to everything we have (asset younger than the range)
        rows = conn.execute(
            "SELECT date, close, volume FROM prices WHERE symbol=? ORDER BY date",
            (sym.upper(),)).fetchall()
    conn.close()
    if len(rows) < 2:
        raise ValueError(f"No local data for {sym}")
    last = _dt.datetime.strptime(rows[-1][0], "%Y-%m-%d")
    if (_dt.datetime.now() - last).days > _DB_STALE_DAYS:
        raise ValueError(f"Local data for {sym} is stale (last: {rows[-1][0]})")
    step = max(1, len(rows) // 600)          # keep charts snappy on long ranges
    rows = rows[::step] if step > 1 else rows
    dates  = [r[0] + " 00:00" for r in rows]
    prices = [round(r[1], 6) for r in rows]
    vols   = [int(r[2]) if r[2] else None for r in rows]
    caps   = [cap_fn(p) if cap_fn and p else None for p in prices]
    return {"ticker":sym.upper(),"range":range_,"dates":dates,"prices":prices,
            "volumes":vols,"market_caps":caps,
            "mc_rev_ratios":[],"mc_earn_ratios":[],"float_pcts":[],"quarterly":{},
            "source":"markets.db"}

def _db_quote(sym, asset_type, cap_override=None):
    """Last-resort quote from the two most recent closes in markets.db."""
    conn = _markets_db()
    rows = conn.execute(
        "SELECT date, close, volume FROM prices WHERE symbol=? ORDER BY date DESC LIMIT 2",
        (sym.upper(),)).fetchall()
    conn.close()
    if not rows: raise ValueError(f"No local data for {sym}")
    price = round(rows[0][1], 6)
    chg = (round((rows[0][1]-rows[1][1])/rows[1][1]*100, 4)
           if len(rows) == 2 and rows[1][1] else None)
    mc = cap_override(price) if cap_override and price else None
    return {"symbol":sym.upper(),"name":sym.upper(),"price":price,"change_pct":chg,
            "market_cap":mc,"volume":int(rows[0][2]) if rows[0][2] else None,
            "revenue":None,"earnings":None,"pe_ratio":None,"ps_ratio":None,
            "currency":"USD","sector":asset_type}

def _coverage_ok(result, range_):
    """True if the returned history actually spans most of the requested range.
    Yahoo often silently returns only the last few weeks when rate-limited."""
    if range_ in ("1D","1W"): return True
    import datetime as _dt
    ds = result.get("dates") or []
    if len(ds) < 2: return False
    try:
        first = _dt.datetime.strptime(ds[0][:10], "%Y-%m-%d")
        last  = _dt.datetime.strptime(ds[-1][:10], "%Y-%m-%d")
    except Exception:
        return True
    tgt = min(_RANGE_DAYS.get(range_, 365), 5475)  # 30Y: accept >=60% of 15y
    return (last - first).days >= tgt * 0.6

def _span_days(result):
    import datetime as _dt
    ds = result.get("dates") or []
    if len(ds) < 2: return 0
    try:
        return (_dt.datetime.strptime(ds[-1][:10], "%Y-%m-%d")
                - _dt.datetime.strptime(ds[0][:10], "%Y-%m-%d")).days
    except Exception:
        return 0

def _history_with_fallback(primary_fn, sym, range_, asset_type, cap_fn=None):
    """Try yfinance first; fall back to Stooq when Yahoo errors or returns
    truncated data. Keeps whichever result covers more of the range."""
    yf_res, yf_err = None, None
    try:
        yf_res = primary_fn()
    except Exception as e:
        yf_err = e
    if yf_res and _coverage_ok(yf_res, range_):
        return yf_res
    try:
        st_res = _stooq_history(sym, range_, asset_type, cap_fn)
    except Exception as se:
        if yf_res: return yf_res
        raise ValueError(f"Yahoo: {yf_err or 'truncated data'} | Stooq: {se}")
    if yf_res and _span_days(yf_res) >= _span_days(st_res):
        return yf_res
    return st_res

def _yf_quote(yf_sym, display_sym, asset_type, cap_override=None):
    """Fetch current quote from yfinance. Uses history as primary source for price
    since info dict is unreliable for forex/futures tickers."""
    import yfinance as yf
    t = yf.Ticker(yf_sym)
    # Get price + change from recent history — always works, even when info is sparse
    price = None; change_pct = None; volume = None
    try:
        hist = t.history(period="5d", interval="1d")
        if not hist.empty:
            price = round(float(hist["Close"].iloc[-1]), 6)
            if len(hist) >= 2:
                prev  = float(hist["Close"].iloc[-2])
                change_pct = round((price - prev) / prev * 100, 4) if prev else None
            volume = int(hist["Volume"].iloc[-1]) if "Volume" in hist.columns else None
    except Exception: pass
    # Supplement with info dict for name/marketcap (less critical)
    name = display_sym; mc = None; revenue = None; earnings = None
    pe = None; ps = None; currency = "USD"
    try:
        info = t.info
        name     = info.get("longName") or info.get("shortName") or display_sym
        # Only use info price as fallback
        if not price:
            price = info.get("regularMarketPrice") or info.get("currentPrice") or info.get("bid")
        mc       = info.get("marketCap")
        revenue  = info.get("totalRevenue")
        earnings = info.get("netIncomeToCommon")
        pe       = info.get("trailingPE")
        ps       = info.get("priceToSalesTrailing12Months")
        currency = info.get("currency","USD") or "USD"
    except Exception: pass
    # fast_info often still works when .info is rate-limited
    if not price or not mc:
        try:
            fi = t.fast_info
            if not price: price = fi.get("last_price") or fi.get("lastPrice")
            if not mc:    mc    = fi.get("market_cap") or fi.get("marketCap")
        except Exception: pass
    if not price:
        raise ValueError(f"Yahoo returned no price for {yf_sym}")
    if cap_override and price:
        mc = cap_override(price)
    return {"symbol":display_sym,"name":name,"price":price,"change_pct":change_pct,
            "market_cap":mc,"volume":volume,"revenue":revenue,"earnings":earnings,
            "pe_ratio":pe,"ps_ratio":ps,"currency":currency,"sector":asset_type}

def _yf_history(yf_sym, display_sym, range_, asset_type, cap_fn=None):
    """Fetch price history from yfinance using period= parameter (most reliable
    for all ticker types: stocks, forex =X, futures =F)."""
    import yfinance as yf, datetime as _dt
    # period= is more reliable than start=/end= for non-stock tickers
    period_map = {
        "1D":"1d","1W":"5d","1M":"1mo","3M":"3mo",
        "6M":"6mo","1Y":"1y","3Y":"5y","5Y":"5y",
        "10Y":"10y","30Y":"max",
    }
    int_map = {
        "1D":"5m","1W":"1h","1M":"1d","3M":"1d",
        "6M":"1d","1Y":"1wk","3Y":"1wk","5Y":"1mo",
        "10Y":"1mo","30Y":"3mo",
    }
    period   = period_map.get(range_, "1y")
    interval = int_map.get(range_, "1wk")
    # For intraday intervals, Yahoo caps at 60 days — fall back to daily if needed
    try:
        hist = yf.Ticker(yf_sym).history(period=period, interval=interval)
    except Exception:
        hist = yf.Ticker(yf_sym).history(period=period, interval="1d")
    if hist is None or hist.empty:
        # Last resort: try daily with same period
        hist = yf.Ticker(yf_sym).history(period=period, interval="1d")
    if hist is None or hist.empty:
        raise ValueError(f"No data for {yf_sym}")
    # Only trim for ranges where period= was rounded up (3Y→5y)
    if range_ in ("3Y", "5Y") and not hist.empty:
        import datetime as _dt2
        cutoff = (_dt2.datetime.now() - _dt2.timedelta(days={"3Y":1095,"5Y":1825}[range_])).date()
        try:
            trimmed = hist[hist.index.date >= cutoff]
            if not trimmed.empty: hist = trimmed
        except Exception: pass
    if hist.empty: raise ValueError(f"No data in range for {yf_sym}")
    dates  = hist.index.strftime("%Y-%m-%d %H:%M").tolist()
    prices = [round(float(v), 6) for v in hist["Close"].tolist()]
    vols   = hist["Volume"].tolist() if "Volume" in hist.columns else [None]*len(prices)
    caps   = [cap_fn(p) if cap_fn and p else None for p in prices]
    return {"ticker":display_sym,"range":range_,"dates":dates,"prices":prices,
            "volumes":vols,"market_caps":caps,
            "mc_rev_ratios":[],"mc_earn_ratios":[],"float_pcts":[],"quarterly":{}}



# Known crypto symbols → CoinGecko ID mapping for fallback
CRYPTO_MAP = {
    "BTC":"bitcoin","ETH":"ethereum","SOL":"solana","ADA":"cardano",
    "XRP":"ripple","DOGE":"dogecoin","AVAX":"avalanche-2","DOT":"polkadot",
    "MATIC":"matic-network","LINK":"chainlink","LTC":"litecoin","BCH":"bitcoin-cash",
    "UNI":"uniswap","ATOM":"cosmos","ALGO":"algorand","XLM":"stellar",
    "APT":"aptos","ARB":"arbitrum","OP":"optimism","INJ":"injective-protocol",
    "NEAR":"near","FTM":"fantom","TIA":"celestia","SUI":"sui","BNB":"binancecoin",
    "SHIB":"shiba-inu","PEPE":"pepe","TON":"the-open-network","TRX":"tron",
    "USDT":"tether","USDC":"usd-coin","DAI":"dai","BUSD":"binance-usd",
}

COINBASE_HEADERS = {
    "User-Agent": "Arkology/1.0",
    "Accept": "application/json",
    "CB-VERSION": "2023-01-01",
}

def _is_crypto(sym):
    return sym.upper() in CRYPTO_MAP

def _coinbase_quote(sym):
    """Fetch current price and 24h stats from Coinbase Exchange API."""
    import requests as _req
    pair = f"{sym.upper()}-USD"
    r = _req.get(f"https://api.exchange.coinbase.com/products/{pair}/ticker",
                 headers=COINBASE_HEADERS, timeout=8)
    r.raise_for_status()
    t = r.json()
    s = _req.get(f"https://api.exchange.coinbase.com/products/{pair}/stats",
                 headers=COINBASE_HEADERS, timeout=8).json()
    price    = float(t.get("price", 0) or 0)
    open_24h = float(s.get("open", price) or price)
    chg_pct  = ((price - open_24h) / open_24h * 100) if open_24h else 0
    vol_crypto = float(t.get("volume", 0) or 0)
    # Supplement with CoinGecko for market cap
    mc = None
    gecko_id = CRYPTO_MAP.get(sym.upper())
    if gecko_id:
        try:
            import urllib.request as _ur, json as _js
            gr = _ur.urlopen(
                f"https://api.coingecko.com/api/v3/coins/{gecko_id}?localization=false&tickers=false&community_data=false&developer_data=false",
                timeout=6)
            gd = _js.loads(gr.read())
            mc = gd.get("market_data",{}).get("market_cap",{}).get("usd")
        except Exception: pass
    return {
        "symbol": sym.upper(), "name": sym.upper(), "price": price,
        "change_pct": round(chg_pct, 4), "market_cap": mc,
        "volume": round(price * vol_crypto, 2),
        "revenue": None, "earnings": None, "pe_ratio": None, "ps_ratio": None,
        "currency": "USD", "sector": "Cryptocurrency",
    }

def _coingecko_quote(sym):
    """Fallback: fetch crypto quote from CoinGecko."""
    import urllib.request as _ur, json as _js
    gecko_id = CRYPTO_MAP.get(sym.upper())
    if not gecko_id: raise ValueError(f"Unknown crypto: {sym}")
    url = (f"https://api.coingecko.com/api/v3/coins/{gecko_id}"
           f"?localization=false&tickers=false&community_data=false&developer_data=false")
    r = _ur.urlopen(url, timeout=8)
    d = _js.loads(r.read())
    md = d.get("market_data", {})
    def _g(k, sub="usd"): return md.get(k, {}).get(sub)
    return {
        "symbol": sym.upper(), "name": d.get("name", sym.upper()),
        "price": _g("current_price"), "change_pct": _g("price_change_percentage_24h_in_currency"),
        "market_cap": _g("market_cap"), "volume": _g("total_volume"),
        "revenue": None, "earnings": None, "pe_ratio": None, "ps_ratio": None,
        "currency": "USD", "sector": "Cryptocurrency",
    }

def _coinbase_history(sym, range_):
    """Fetch OHLCV candles from Coinbase Exchange. Returns {dates, prices, market_caps, volumes}."""
    import requests as _req, datetime as _dt, json as _js
    pair = f"{sym.upper()}-USD"
    now = _dt.datetime.utcnow()

    # Map range to (granularity_secs, days_back)
    range_cfg = {
        "1D": (300, 1), "1W": (3600, 7),
        # Daily candles for 1M+ so point density matches yfinance stock data
        "1M": (86400, 30), "3M": (86400, 90), "6M": (86400, 180), "1Y": (86400, 365),
        "3Y": (86400, 1095), "5Y": (86400, 1825), "10Y": (86400, 3650), "30Y": (86400, 5475),
    }
    gran, days = range_cfg.get(range_, (86400, 365))

    # Coinbase max 300 candles per request — page if needed
    max_per_req = 300
    all_candles = []
    end_dt = now
    total_needed = int(days * 86400 / gran)

    while len(all_candles) < total_needed:
        needed = min(max_per_req, total_needed - len(all_candles))
        start_dt = end_dt - _dt.timedelta(seconds=gran * needed)
        params = {
            "granularity": gran,
            "start": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        r = _req.get(f"https://api.exchange.coinbase.com/products/{pair}/candles",
                     params=params, headers=COINBASE_HEADERS, timeout=10)
        r.raise_for_status()
        chunk = r.json()
        if not chunk: break
        all_candles.extend(chunk)
        end_dt = start_dt
        if len(chunk) < needed: break

    # candle format: [time, low, high, open, close, volume] — sorted descending
    all_candles.sort(key=lambda c: c[0])

    # Get market cap supplement from CoinGecko (current price * supply approx)
    mc_now = None
    gecko_id = CRYPTO_MAP.get(sym.upper())
    if gecko_id:
        try:
            import urllib.request as _ur
            gr = _ur.urlopen(
                f"https://api.coingecko.com/api/v3/simple/price?ids={gecko_id}&vs_currencies=usd&include_market_cap=true",
                timeout=6)
            gd = _js.loads(gr.read())
            mc_now = gd.get(gecko_id, {}).get("usd_market_cap")
        except Exception: pass

    dates, prices, volumes, market_caps, float_pcts = [], [], [], [], []
    price_now = float(all_candles[-1][4]) if all_candles else 1

    # ── Global volume for % float ──────────────────────────────────────────
    # Coinbase is a single exchange (~5-10% of BTC volume).
    # Using it for % float would give a 10-20x undercount vs stocks where
    # yfinance gives total market volume. Fetch CoinGecko global volume instead.
    gc_vols = {}
    gecko_id = CRYPTO_MAP.get(sym.upper())
    if gecko_id:
        try:
            import urllib.request as _ur2, json as _js2
            gc_days = min(days, 365)  # CoinGecko free tier max
            gc_url = (f"https://api.coingecko.com/api/v3/coins/{gecko_id}"
                      f"/market_chart?vs_currency=usd&days={gc_days}")
            gc_raw = _js2.loads(_ur2.urlopen(gc_url, timeout=8).read())
            for ts_ms, vol in gc_raw.get("total_volumes", []):
                dk = _dt.datetime.utcfromtimestamp(ts_ms/1000).strftime("%Y-%m-%d")
                gc_vols[dk] = vol
        except Exception: pass

    for c in all_candles:
        ts, lo, hi, op, cl, vol = c[0], c[1], c[2], c[3], c[4], c[5]
        dt_str = _dt.datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        dates.append(dt_str)
        prices.append(round(float(cl), 6))
        volumes.append(round(float(vol) * float(cl), 2))
        mc_est = round(mc_now * float(cl) / price_now) if mc_now and price_now else None
        market_caps.append(mc_est)
        # Use CoinGecko global volume for % float (Coinbase volume = single exchange only)
        dk = _dt.datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d")
        gc_vol = gc_vols.get(dk)
        if gc_vol and mc_est and mc_est > 0:
            float_pcts.append(round(gc_vol / mc_est * 100, 4))
        else:
            float_pcts.append(None)

    return {"ticker": sym.upper(), "range": range_, "dates": dates,
            "prices": prices, "volumes": volumes, "market_caps": market_caps,
            "mc_rev_ratios": [], "mc_earn_ratios": [],
            "float_pcts": float_pcts,  # uses CoinGecko global volume
            "quarterly": {}}

def _coingecko_history(sym, range_):
    """Fallback: fetch crypto history from CoinGecko."""
    import urllib.request as _ur, json as _js, datetime as _dt
    gecko_id = CRYPTO_MAP.get(sym.upper())
    if not gecko_id: raise ValueError(f"Unknown crypto: {sym}")
    days_map = {"1D":1,"1W":7,"1M":30,"3M":90,"6M":180,"1Y":365,"3Y":1095,"5Y":1825,"10Y":3650,"30Y":5475}
    # CoinGecko's free/public API rejects days > 365 with 401 Unauthorized.
    # Cap here so the fallback still returns the most recent year instead of
    # failing outright (Coinbase remains the primary source for long ranges).
    days = min(days_map.get(range_, 365), 365)
    # Force daily granularity for ranges > 1 week to match stock data density
    # (CoinGecko auto-uses hourly for ≤90 days, which causes 30x density mismatch)
    interval_param = "&interval=daily" if days > 7 else ""
    url = f"https://api.coingecko.com/api/v3/coins/{gecko_id}/market_chart?vs_currency=usd&days={days}{interval_param}"
    r = _ur.urlopen(url, timeout=10)
    d = _js.loads(r.read())
    prices_raw = d.get("prices", [])
    mc_raw     = d.get("market_caps", [])
    vol_raw    = d.get("total_volumes", [])
    dates, prices, market_caps, volumes = [], [], [], []
    step = max(1, len(prices_raw) // 500)  # cap at 500 points
    for i in range(0, len(prices_raw), step):
        ts, price = prices_raw[i]
        dt_str = _dt.datetime.utcfromtimestamp(ts/1000).strftime("%Y-%m-%d %H:%M")
        dates.append(dt_str)
        prices.append(round(price, 6))
        market_caps.append(round(mc_raw[i][1]) if i < len(mc_raw) else None)
        volumes.append(round(vol_raw[i][1]) if i < len(vol_raw) else None)
    return {"ticker": sym.upper(), "range": range_, "dates": dates,
            "prices": prices, "volumes": volumes, "market_caps": market_caps,
            "mc_rev_ratios": [], "mc_earn_ratios": [],
            "float_pcts": [round(v/mc*100,4) if mc and v and mc>0 else None
                          for mc,v in zip(market_caps,volumes)],
            "quarterly": {}}



@app.route("/api/assets/quote")
def asset_quote():
    tickers = request.args.get("tickers","").upper().replace(" ","").split(",")
    tickers = [t for t in tickers if t][:5]
    if not tickers: return jsonify({"error":"No tickers"}),400
    results = {}
    for sym in tickers:
        try:
            if _is_crypto(sym):
                try:
                    results[sym] = _coinbase_quote(sym)
                except Exception as e1:
                    try:
                        results[sym] = _coingecko_quote(sym)
                    except Exception as e2:
                        results[sym] = {"symbol":sym,"error":f"Coinbase: {e1} | CoinGecko: {e2}"}
            elif _is_forex(sym):
                try:
                    results[sym] = _yf_quote(FOREX_MAP[sym.upper()], sym, "Currency")
                except Exception:
                    results[sym] = _stooq_quote(sym, "Currency")
            elif _is_commodity(sym):
                cap = lambda p, s=sym: _commodity_cap(s, p)
                try:
                    results[sym] = _yf_quote(COMMODITY_MAP[sym.upper()], sym, "Commodity",
                                             cap_override=cap)
                except Exception:
                    try:    results[sym] = _stooq_quote(sym, "Commodity", cap_override=cap)
                    except Exception: results[sym] = _db_quote(sym, "Commodity", cap_override=cap)
            else:
                try:
                    import yfinance as yf
                except ImportError:
                    return jsonify({"error":"yfinance not installed. Run: pip install yfinance"}),500
                try:
                    results[sym] = _yf_quote(sym, sym, "Stock")
                except Exception:
                    try:    results[sym] = _stooq_quote(sym, "Stock")
                    except Exception: results[sym] = _db_quote(sym, "Stock")
        except Exception as e:
            results[sym] = {"symbol": sym, "error": str(e)}
    return jsonify(results)

@app.route("/api/assets/history")
def asset_history():
    ticker = request.args.get("ticker","").upper().strip()
    range_ = request.args.get("range","1Y")
    if not ticker: return jsonify({"error":"No ticker"}),400

    if _is_crypto(ticker):
        errs = []
        try:
            return jsonify(_coinbase_history(ticker, range_))
        except Exception as e:
            errs.append(f"Coinbase: {e}")
        try:
            return jsonify(_coingecko_history(ticker, range_))
        except Exception as e:
            errs.append(f"CoinGecko: {e}")
        return jsonify({"error": " | ".join(errs)}), 500

    if _is_forex(ticker):
        try:
            return jsonify(_history_with_fallback(
                lambda: _yf_history(FOREX_MAP[ticker], ticker, range_, "Currency"),
                ticker, range_, "Currency"))
        except Exception as e: return jsonify({"error": str(e)}), 500

    if _is_commodity(ticker):
        cap_fn = lambda p: _commodity_cap(ticker, p)
        # Local archive first (gold/silver hold ~50 years of daily data)
        try:    return jsonify(_db_history(ticker, range_, "Commodity", cap_fn))
        except Exception: pass
        try:
            return jsonify(_history_with_fallback(
                lambda: _yf_history(COMMODITY_MAP[ticker], ticker, range_, "Commodity", cap_fn),
                ticker, range_, "Commodity", cap_fn))
        except Exception as e: return jsonify({"error": str(e)}), 500

    # Stock — use yfinance with period= (most reliable for all date ranges)
    period_map = {
        "1D":"1d","1W":"5d","1M":"1mo","3M":"3mo",
        "6M":"6mo","1Y":"1y","3Y":"5y","5Y":"5y",
        "10Y":"10y","30Y":"max",
    }
    interval_map = {
        "1D":"5m","1W":"1h","1M":"1d","3M":"1d",
        "6M":"1d","1Y":"1wk","3Y":"1wk","5Y":"1mo",
        "10Y":"1mo","30Y":"3mo",
    }
    # Trim to actual target days when period was rounded up
    target_days = {"1D":1,"1W":7,"1M":30,"3M":91,"6M":182,"1Y":365,"3Y":1095,"5Y":1825,"10Y":3650,"30Y":10950}.get(range_,365)
    period   = period_map.get(range_,"1y")
    interval = interval_map.get(range_,"1wk")
    try:
        import yfinance as yf
        import pandas as pd, datetime as _dt
        t = yf.Ticker(ticker)
        dates, prices, vols, source = [], [], [], "yahoo"
        # 0) Local archive first — instant, and immune to API outages.
        #    (Share counts / financial ratios are still fetched live below.)
        try:
            db = _db_history(ticker, range_, "Stock")
            dates, prices, vols = db["dates"], db["prices"], db["volumes"]
            source = "markets.db"
        except Exception:
            pass
        hist = None
        if not dates:
            try:
                hist = t.history(period=period, interval=interval)
                if hist is None or hist.empty:
                    hist = t.history(period=period, interval="1d")
            except Exception:
                hist = None
            # Only trim when period was rounded up (3Y→5y fetch)
            if hist is not None and not hist.empty and range_ in ("3Y", "5Y"):
                overshoot_days = {"3Y": 1095, "5Y": 1825}[range_]
                cutoff = (_dt.datetime.now() - _dt.timedelta(days=overshoot_days)).date()
                try:
                    trimmed = hist[hist.index.date >= cutoff]
                    if not trimmed.empty: hist = trimmed
                except Exception: pass

        # Build price series from Yahoo, falling back to Stooq when Yahoo is
        # empty or silently truncated (it often returns only recent weeks when
        # rate-limiting). Keep whichever source covers more of the range.
        if not dates and hist is not None and not hist.empty:
            dates  = hist.index.strftime("%Y-%m-%d %H:%M").tolist()
            prices = hist["Close"].round(2).tolist()
            vols   = hist["Volume"].tolist()
        yf_probe = {"dates": dates}
        if source != "markets.db" and (not dates or not _coverage_ok(yf_probe, range_)):
            try:
                st = _stooq_history(ticker, range_, "Stock")
                if _span_days(st) > _span_days(yf_probe):
                    dates, prices, vols = st["dates"], st["prices"], st["volumes"]
                    source = "stooq"
            except Exception as se:
                if not dates:
                    return jsonify({"error": f"Yahoo: no data for {ticker} | Stooq: {se}"}), 404
        if not dates:
            return jsonify({"error":f"No data for {ticker}"}),404
        # Get info — use recent history as fallback for price (more reliable)
        info = {}
        try: info = t.info or {}
        except Exception: pass
        market_cap_now = info.get("marketCap",0) or 0
        price_now = (info.get("regularMarketPrice") or info.get("currentPrice")
                     or float(prices[-1]))
        float_shares = info.get("floatShares",0) or 0
        # fast_info often survives when .info is rate-limited
        if not market_cap_now:
            try:
                fi = t.fast_info
                market_cap_now = fi.get("market_cap") or fi.get("marketCap") or 0
                if not price_now:
                    price_now = fi.get("last_price") or fi.get("lastPrice") or price_now
            except Exception: pass
        shares = market_cap_now / price_now if price_now else 0
        market_caps = [round(p * shares) if p and shares else None for p in prices]

        # ── Quarterly financials (go as far back as yfinance has) ─────────────
        # Use annual statements for longer history, then fill in with quarterly
        rev_q, earn_q = {}, {}
        def _load_stmt(stmt):
            if stmt is None or stmt.empty: return {}, {}
            rr, ee = {}, {}
            for col in stmt.columns:
                d = col.strftime("%Y-%m-%d") if hasattr(col,"strftime") else str(col)[:10]
                try:
                    rv = stmt.loc["Total Revenue", col]
                    if rv is not None and not pd.isna(rv): rr[d] = float(rv)
                except: pass
                try:
                    en = stmt.loc["Net Income", col]
                    if en is not None and not pd.isna(en): ee[d] = float(en)
                except: pass
            return rr, ee
        try:
            rr, ee = _load_stmt(t.income_stmt)          # annual (4 years)
            rev_q.update(rr); earn_q.update(ee)
            rr, ee = _load_stmt(t.quarterly_income_stmt) # quarterly (more recent)
            rev_q.update(rr); earn_q.update(ee)
        except Exception: pass
        rev_sorted  = sorted(rev_q.items())
        earn_sorted = sorted(earn_q.items())

        def ttm(quarters, target_date):
            """Trailing 12-month sum: last 4 quarters up to target_date."""
            recent = [v for d,v in quarters if d <= target_date][-4:]
            return sum(recent) if recent else None

        # ── Build per-date ratio arrays ────────────────────────────────────────
        mc_rev_ratios, mc_earn_ratios, float_pcts = [], [], []
        for i, date in enumerate(dates):
            mc = market_caps[i]
            vol = vols[i] or 0
            d10 = date[:10]
            # MC / Revenue
            if mc and rev_sorted:
                ttm_r = ttm(rev_sorted, d10)
                mc_rev_ratios.append(round(mc / ttm_r, 2) if ttm_r and ttm_r > 0 else None)
            else:
                mc_rev_ratios.append(None)
            # MC / Earnings
            if mc and earn_sorted:
                ttm_e = ttm(earn_sorted, d10)
                mc_earn_ratios.append(round(mc / ttm_e, 2) if ttm_e and ttm_e > 0 else None)
            else:
                mc_earn_ratios.append(None)
            # % Float — dollar volume / market cap (same formula as crypto)
            # This normalises for price: both sides scale together so ratio
            # reflects genuine activity, not price appreciation.
            mc = market_caps[i]
            if mc and vol and prices[i]:
                vol_usd = vol * prices[i]
                float_pcts.append(round(vol_usd / mc * 100, 4))
            else:
                float_pcts.append(None)

        return jsonify({
            "ticker": ticker, "range": range_,
            "dates": dates, "prices": prices, "volumes": vols,
            "market_caps": market_caps,
            "mc_rev_ratios":  mc_rev_ratios,
            "mc_earn_ratios": mc_earn_ratios,
            "float_pcts":     float_pcts,
            "float_shares":   int(float_shares),
            "quarterly": {},
        })
    except ImportError:
        return jsonify({"error":"yfinance not installed. Run: pip install yfinance"}),500
    except Exception as e:
        return jsonify({"error":str(e)}),500

@app.route("/api/assets/top-currencies")
def asset_top_currencies():
    def fetch():
        import yfinance as yf
        results = []
        for sym in TOP_FOREX:
            try:
                yf_sym = FOREX_MAP[sym]
                info = {}
                try: info = yf.Ticker(yf_sym).info or {}
                except Exception: pass
                price = info.get("regularMarketPrice") or info.get("bid")
                if price:
                    results.append({
                        "symbol": sym, "name": info.get("shortName","") or f"{sym}/USD",
                        "price": price, "change_pct": info.get("regularMarketChangePercent"),
                        "market_cap": None, "volume": info.get("regularMarketVolume"),
                        "sector": "Currency",
                    })
                else:
                    q = _stooq_quote(sym, "Currency")
                    q["name"] = f"{sym}/USD"
                    results.append(q)
            except Exception: pass
        return results
    try:
        return jsonify({"currencies": _asset_cached("top_currencies", fetch)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/assets/top-commodities")
def asset_top_commodities():
    def fetch():
        import yfinance as yf
        results = []
        for sym in TOP_COMMODITIES:
            try:
                yf_sym = COMMODITY_MAP[sym]
                info = {}
                try: info = yf.Ticker(yf_sym).info or {}
                except Exception: pass
                price = info.get("regularMarketPrice") or info.get("bid")
                if price:
                    mc = _commodity_cap(sym, price)
                    results.append({
                        "symbol": sym, "name": info.get("shortName","") or sym,
                        "price": price, "change_pct": info.get("regularMarketChangePercent"),
                        "market_cap": mc, "volume": info.get("regularMarketVolume"),
                        "sector": "Commodity",
                        "has_cap": mc is not None,
                    })
                else:
                    q = _stooq_quote(sym, "Commodity",
                                     cap_override=lambda p, s=sym: _commodity_cap(s, p))
                    q["has_cap"] = q.get("market_cap") is not None
                    results.append(q)
            except Exception: pass
        return results
    try:
        return jsonify({"commodities": _asset_cached("top_commodities", fetch)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/assets/top-stocks")
def asset_top_stocks():
    def fetch():
        import yfinance as yf
        results = []
        tickers = yf.Tickers(" ".join(TOP_STOCKS))
        for sym in TOP_STOCKS:
            try:
                tk = tickers.tickers[sym]
                info = {}
                try: info = tk.info or {}
                except Exception: pass
                price = info.get("regularMarketPrice") or info.get("currentPrice")
                mc    = info.get("marketCap")
                if not price or not mc:
                    try:
                        fi = tk.fast_info
                        price = price or fi.get("last_price") or fi.get("lastPrice")
                        mc    = mc or fi.get("market_cap") or fi.get("marketCap")
                    except Exception: pass
                if not price:
                    try:
                        q = _stooq_quote(sym, "Stock")
                        price = q["price"]
                    except Exception: pass
                if not price: continue
                results.append({
                    "symbol":     sym,
                    "name":       info.get("longName") or info.get("shortName","") or sym,
                    "price":      price,
                    "change_pct": info.get("regularMarketChangePercent"),
                    "market_cap": mc,
                    "sector":     info.get("sector",""),
                })
            except Exception: pass
        results.sort(key=lambda x: x.get("market_cap") or 0, reverse=True)
        return results
    try:
        return jsonify({"stocks": _asset_cached("top_stocks", fetch)})
    except ImportError:
        return jsonify({"error":"yfinance not installed"}),500
    except Exception as e:
        return jsonify({"error":str(e)}),500

@app.route("/api/assets/top-crypto")
def asset_top_crypto():
    def fetch():
        import urllib.request as _ur, json as _json
        url = f"https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&ids={TOP_CRYPTO_IDS}&order=market_cap_desc&per_page=10&page=1"
        resp = _ur.urlopen(url, timeout=8)
        data = _json.loads(resp.read())
        return [{"symbol":c["symbol"].upper(),"name":c["name"],
                 "price":c["current_price"],"change_pct":c["price_change_percentage_24h"],
                 "market_cap":c["market_cap"],"volume":c["total_volume"],
                 "image":c["image"]} for c in data]
    try:
        return jsonify({"crypto": _asset_cached("top_crypto", fetch)})
    except Exception as e:
        return jsonify({"error":str(e)}),500

@app.route("/meta-stocks")
def meta_stocks_page():
    return Response(open(os.path.join(BASE_DIR,"templates","Meta_stocks.html"),encoding="utf-8").read(), mimetype="text/html")

# == S&P 500 Meta Screen ====================================================
# ── Meta-screen disk cache ────────────────────────────────────────────────────
# Results are stored as JSON files named by date: meta_cache_1y_2026-06-28.json
# One fetch per day per period. Survives server restarts.
_META_CACHE_DIR = os.path.join(BASE_DIR, "meta_cache")

def _meta_cache_path(period_key):
    today = datetime.date.today().isoformat()
    return os.path.join(_META_CACHE_DIR, f"meta_cache_{period_key}_{today}.json")

def _meta_cache_load(period_key):
    """Return cached results for today if they exist, else None."""
    path = _meta_cache_path(period_key)
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return None

def _meta_cache_save(period_key, data):
    """Write today's results to disk. Also prune files older than 7 days."""
    try:
        os.makedirs(_META_CACHE_DIR, exist_ok=True)
        with open(_meta_cache_path(period_key), "w", encoding="utf-8") as f:
            json.dump(data, f)
        # Prune stale cache files (keep last 7 days)
        cutoff = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
        for fname in os.listdir(_META_CACHE_DIR):
            if fname.startswith("meta_cache_") and fname.endswith(".json"):
                # filename: meta_cache_1y_2026-06-21.json
                parts = fname.replace(".json","").split("_")
                if len(parts) >= 4:
                    file_date = parts[-1]
                    if file_date < cutoff:
                        try:
                            os.remove(os.path.join(_META_CACHE_DIR, fname))
                        except Exception:
                            pass
    except Exception:
        pass

def _meta_screen_fetch(period_key):
    """Fetch quote + history stats for all S&P 500 stocks.
    Uses yf.download() for bulk price history (one network call),
    then threads for individual .info fetches (market cap, P/E, name).
    period_key: '1y' or '5y'
    """
    import yfinance as yf, threading
    yf_period = "1y" if period_key == "1y" else "5y"
    tickers   = SP500_TICKERS

    # Step 1: bulk price download (one HTTP round-trip for all tickers)
    raw = yf.download(
        tickers, period=yf_period, interval="1d",
        group_by="ticker", auto_adjust=True, progress=False, threads=True
    )

    # Build per-ticker close lists
    closes_map = {}
    for sym in tickers:
        try:
            closes = raw[sym]["Close"].dropna().tolist() if len(tickers) > 1 else raw["Close"].dropna().tolist()
            if len(closes) >= 2:
                closes_map[sym] = closes
        except Exception:
            pass

    # Step 2: compute price-based stats from bulk data
    stats = {}
    for sym, closes in closes_map.items():
        last   = closes[-1]
        result = {"symbol": sym, "name": sym, "market_cap": None, "pe_ratio": None}
        if period_key == "1y":
            p3m = closes[max(0, len(closes) - 63)]
            result["chg3m"]    = round((last - p3m)       / p3m       * 100, 2) if p3m       else None
            result["chg1y"]    = round((last - closes[0])  / closes[0] * 100, 2) if closes[0] else None
            w = closes[-200:] if len(closes) >= 200 else closes
            result["vs_ma200"] = round((last - sum(w)/len(w)) / (sum(w)/len(w)) * 100, 2)
        else:
            p1y = closes[max(0, len(closes) - 252)]
            p3y = closes[max(0, len(closes) - 756)]
            result["chg1y"]    = round((last - p1y) / p1y * 100, 2) if p1y else None
            result["chg3y"]    = round((last - p3y) / p3y * 100, 2) if p3y else None
            w = closes[-800:] if len(closes) >= 800 else closes
            result["vs_ma800"] = round((last - sum(w)/len(w)) / (sum(w)/len(w)) * 100, 2)
        stats[sym] = result

    # Step 3: parallel .info fetches for name / market_cap / pe_ratio
    lock = threading.Lock()

    def fetch_info(sym):
        try:
            tk   = yf.Ticker(sym)
            info = tk.info or {}
            name = info.get("longName") or info.get("shortName") or sym
            mc   = info.get("marketCap")
            pe   = info.get("trailingPE")
            if not mc:
                try:
                    fi = tk.fast_info
                    mc = fi.get("market_cap") or fi.get("marketCap")
                except Exception:
                    pass
            with lock:
                if sym in stats:
                    stats[sym]["name"]       = name
                    stats[sym]["market_cap"] = mc
                    stats[sym]["pe_ratio"]   = pe
        except Exception:
            pass

    threads = [threading.Thread(target=fetch_info, args=(sym,), daemon=True)
               for sym in list(stats.keys())]
    for t in threads: t.start()
    for t in threads: t.join(timeout=90)

    return sorted(stats.values(), key=lambda r: r.get("market_cap") or 0, reverse=True)

@app.route("/api/assets/meta-screen")
def asset_meta_screen():
    """Unified S&P 500 screener. ?period=1y (default) or ?period=5y
    Results cached to disk once per day — no re-fetch until tomorrow."""
    period = request.args.get("period", "1y").lower()
    if period not in ("1y", "5y"):
        period = "1y"
    try:
        import yfinance  # noqa
    except ImportError:
        return jsonify({"error": "yfinance not installed"}), 500
    # Try disk cache first (today's date keyed file)
    cached = _meta_cache_load(period)
    if cached is not None:
        return jsonify({"stocks": cached, "cached": True})
    try:
        results = _meta_screen_fetch(period)
        _meta_cache_save(period, results)
        return jsonify({"stocks": results})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/hashtag-visualizer")
def hashtag_visualizer_page():
    return Response(open(os.path.join(BASE_DIR,"templates","hashtag_visualizer.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/music-visualizer")
def music_visualizer_page():
    return Response(open(os.path.join(BASE_DIR,"templates","music_visualizer.html"),encoding="utf-8").read(), mimetype="text/html")

# ── Music Library API ─────────────────────────────────────────────────────────
MUSIC_DIR      = os.path.join(BULK_DATA, "music")
PLAYLISTS_FILE = os.path.join(MUSIC_DIR, "_playlists.json")
MUSIC_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
AUDIO_EXTS = {'.mp3', '.wav', '.ogg', '.flac', '.aac', '.m4a', '.opus', '.weba'}

def _ensure_music_dir():
    os.makedirs(MUSIC_DIR, exist_ok=True)

def _get_duration(filepath):
    """Try to get duration via mutagen if available, else 0."""
    try:
        from mutagen import File as MuFile
        af = MuFile(filepath)
        return round(af.info.length, 2) if af and af.info else 0
    except Exception:
        return 0

@app.route("/api/music/library")
def music_library():
    _ensure_music_dir()
    tracks = []
    for fn in sorted(os.listdir(MUSIC_DIR)):
        if fn.startswith('_'): continue
        ext = os.path.splitext(fn)[1].lower()
        if ext not in AUDIO_EXTS: continue
        fp = os.path.join(MUSIC_DIR, fn)
        name = os.path.splitext(fn)[0]
        tracks.append({"filename": fn, "name": name, "url": f"/api/music/song/{fn}", "duration": _get_duration(fp)})
    playlists = {}
    if os.path.exists(PLAYLISTS_FILE):
        try:
            with open(PLAYLISTS_FILE, 'r') as f: playlists = json.load(f)
        except: pass
    return jsonify({"tracks": tracks, "playlists": playlists})

@app.route("/api/music/song/<path:filename>")
def music_serve(filename):
    _ensure_music_dir()
    safe = os.path.basename(filename)
    fp = os.path.join(MUSIC_DIR, safe)
    if not os.path.exists(fp): return jsonify({"error": "Not found"}), 404
    ext = os.path.splitext(safe)[1].lower()
    mime_map = {'.mp3':'audio/mpeg','.wav':'audio/wav','.ogg':'audio/ogg','.flac':'audio/flac',
                '.aac':'audio/aac','.m4a':'audio/mp4','.opus':'audio/opus','.weba':'audio/webm'}
    mime = mime_map.get(ext, 'audio/mpeg')
    return send_from_directory(MUSIC_DIR, safe, mimetype=mime)

@app.route("/api/music/upload", methods=["POST"])
def music_upload():
    _ensure_music_dir()
    if 'file' not in request.files: return jsonify({"error": "No file"}), 400
    f = request.files['file']
    if not f.filename: return jsonify({"error": "Empty filename"}), 400
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in AUDIO_EXTS: return jsonify({"error": f"Unsupported format: {ext}"}), 400
    # Read and size-check
    data = f.read()
    if len(data) > MUSIC_MAX_BYTES:
        return jsonify({"error": f"File too large (max 10 MB, got {len(data)//1024//1024} MB)"}), 413
    # Sanitize filename
    base = secure_filename(os.path.splitext(f.filename)[0]) or "track"
    safe_fn = base + ext
    # Avoid collisions
    fp = os.path.join(MUSIC_DIR, safe_fn)
    counter = 1
    while os.path.exists(fp):
        safe_fn = f"{base}_{counter}{ext}"; fp = os.path.join(MUSIC_DIR, safe_fn); counter += 1
    with open(fp, 'wb') as out: out.write(data)
    dur = _get_duration(fp)
    name = os.path.splitext(safe_fn)[0]
    return jsonify({"success": True, "filename": safe_fn, "name": name, "url": f"/api/music/song/{safe_fn}", "duration": dur})

@app.route("/api/music/delete", methods=["POST"])
def music_delete():
    _ensure_music_dir()
    data = request.get_json(force=True)
    filename = os.path.basename(str(data.get("filename", "")))
    if not filename or filename.startswith('_'): return jsonify({"error": "Invalid filename"}), 400
    fp = os.path.join(MUSIC_DIR, filename)
    if not os.path.exists(fp): return jsonify({"error": "Not found"}), 404
    os.remove(fp)
    return jsonify({"success": True})

@app.route("/api/music/playlists", methods=["POST"])
def music_save_playlists():
    _ensure_music_dir()
    data = request.get_json(force=True)
    with open(PLAYLISTS_FILE, 'w') as f: json.dump(data, f, indent=2)
    return jsonify({"success": True})

# ── E-Mail API ────────────────────────────────────────────────────────────────
def _get_email_for_res(res_id):
    r = _get_resident(res_id)
    if not r: return None
    em = r.get("email","")
    return str(em).strip() if em else None

def _send_email_raw(to_address, subject, body_html):
    """Send an HTML email via SMTP. Returns (ok, error_msg)."""
    if not SMTP_USER or not SMTP_PASSWORD:
        return False, "SMTP not configured. Edit ARK_SMTP_USER and ARK_SMTP_PASS in ARK.bat."
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"Ark Community <{SMTP_FROM}>"
        msg["To"] = to_address
        msg.attach(MIMEText(body_html, "html"))
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            s.ehlo()
            s.starttls()
            s.login(SMTP_USER, SMTP_PASSWORD)
            s.sendmail(SMTP_FROM, [to_address], msg.as_string())
        return True, ""
    except smtplib.SMTPAuthenticationError as ex:
        return False, f"SMTP authentication failed (code {ex.smtp_code}): {ex.smtp_error.decode() if isinstance(ex.smtp_error, bytes) else ex.smtp_error}"
    except Exception as ex:
        return False, f"{type(ex).__name__}: {ex}"

def _check_is_hexarchy(res_id, pw_raw):
    """Returns (authorized, is_hexarchy, is_auditor) for the given resident."""
    if not _auth_resident(res_id, pw_raw): return False, False, False
    conn = _res_db()
    is_hex = False; is_aud = False
    if conn:
        try:
            rows = conn.execute("SELECT active, hexarchy, position FROM gov_employees WHERE res_num=?", (int(res_id),)).fetchall()
            conn.close()
            for row in rows:
                if str(row[0] or "").strip().lower() not in ("yes","y","true","1"): continue
                if str(row[1] or "").strip().lower() in ("yes","y","true","1"): is_hex = True
                if "auditor" in str(row[2] or "").lower(): is_aud = True
        except: conn.close()
    return True, is_hex, is_aud

@app.route("/api/email/mass", methods=["POST"])
def email_mass_send():
    """Send a mass email to all residents. Hexarchy only."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    authed, is_hex, is_aud = _check_is_hexarchy(res_id, pw_raw)
    if not authed: return jsonify({"error": "Authentication failed"}), 403
    if not is_hex: return jsonify({"error": "Only Hexarchy members can send mass emails."}), 403
    subject = str(data.get("subject", "")).strip()
    body = str(data.get("body", "")).strip()
    if not subject or not body: return jsonify({"error": "Subject and body required."}), 400
    # Gather all resident emails
    recipient_emails = [r.get("email","").strip() for r in _get_all_active_residents() if r.get("email","").strip()]
    if not recipient_emails: return jsonify({"error": "No valid email addresses found."}), 400
    emails = recipient_emails
    html_body = f"<div style='font-family:serif;max-width:600px;margin:0 auto'><h2 style='color:#c9a84c'>Ark Community</h2><hr style='border-color:#c9a84c55'><div style='line-height:1.7;white-space:pre-wrap'>{body}</div><hr style='border-color:#c9a84c55'><p style='color:#999;font-size:0.85em'>This message was sent by the Ark Hexarchy.</p></div>"
    sent = 0; failed = []
    for em in emails:
        ok, err = _send_email_raw(em, subject, html_body)
        if ok: sent += 1
        else: failed.append(em)
    return jsonify({"success": True, "sent": sent, "failed": len(failed), "failedAddresses": failed})

@app.route("/api/email/individual", methods=["POST"])
def email_individual_send():
    """Send an email to a specific resident by Res#. Hexarchy and Auditors."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    authed, is_hex, is_aud = _check_is_hexarchy(res_id, pw_raw)
    if not authed: return jsonify({"error": "Authentication failed"}), 403
    if not is_hex and not is_aud: return jsonify({"error": "Only Hexarchy and Auditors can send individual emails."}), 403
    target_res = data.get("targetResId")
    try: target_res = int(target_res)
    except: return jsonify({"error": "Invalid target Res#"}), 400
    subject = str(data.get("subject", "")).strip()
    body = str(data.get("body", "")).strip()
    if not subject or not body: return jsonify({"error": "Subject and body required."}), 400
    target_email = _get_email_for_res(target_res)
    if not target_email or "@" not in target_email:
        return jsonify({"error": f"No email address on file for Res#{target_res}."}), 404
    html_body = f"<div style='font-family:serif;max-width:600px;margin:0 auto'><h2 style='color:#c9a84c'>Ark Community</h2><hr style='border-color:#c9a84c55'><div style='line-height:1.7;white-space:pre-wrap'>{body}</div><hr style='border-color:#c9a84c55'><p style='color:#999;font-size:0.85em'>This message was sent by Ark administration.</p></div>"
    ok, err = _send_email_raw(target_email, subject, html_body)
    if ok: return jsonify({"success": True, "sentTo": target_email})
    return jsonify({"error": f"Failed to send: {err}"}), 503

JURY_DB = os.path.join(BASE_DIR, "jury_duty.db")
JURY_IMG_DIR = os.path.join(BULK_DATA, "Jury_Images")
os.makedirs(JURY_IMG_DIR, exist_ok=True)

def _get_jury_db():
    """Open jury_duty.db, creating schema if needed."""
    conn = sqlite3.connect(JURY_DB)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS jury_cases (
            case_id              INTEGER PRIMARY KEY AUTOINCREMENT,
            case_type            TEXT    DEFAULT 'Criminal',
            defendant_res_id     INTEGER DEFAULT 0,
            defendant_name       TEXT    DEFAULT '',
            crime_name           TEXT    DEFAULT '',
            description          TEXT    DEFAULT '',
            max_jail_months      REAL    DEFAULT 0,
            max_fine             REAL    DEFAULT 0,
            case_date            TEXT    DEFAULT '',
            case_time            TEXT    DEFAULT '',
            case_location        TEXT    DEFAULT '',
            juror1               INTEGER DEFAULT 0,
            juror2               INTEGER DEFAULT 0,
            juror3               INTEGER DEFAULT 0,
            juror4               INTEGER DEFAULT 0,
            juror5               INTEGER DEFAULT 0,
            juror6               INTEGER DEFAULT 0,
            created_by           INTEGER DEFAULT 0,
            images               TEXT    DEFAULT '',
            status               TEXT    DEFAULT 'Open',
            final_ruling         TEXT    DEFAULT '',
            final_sentence_months REAL   DEFAULT 0,
            final_fine           REAL    DEFAULT 0,
            guilty_count         INTEGER DEFAULT 0,
            not_guilty_count     INTEGER DEFAULT 0,
            resolved_at          TEXT    DEFAULT '',
            created_at           TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS jury_votes (
            vote_id         INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id         INTEGER NOT NULL,
            juror_res_id    INTEGER NOT NULL,
            verdict         TEXT    NOT NULL DEFAULT '',
            sentence_months REAL    DEFAULT 0,
            fine_amount     REAL    DEFAULT 0,
            voted_at        TEXT    DEFAULT (datetime('now')),
            UNIQUE(case_id, juror_res_id)
        );
        CREATE INDEX IF NOT EXISTS idx_jc_status     ON jury_cases(status);
        CREATE INDEX IF NOT EXISTS idx_jv_case       ON jury_votes(case_id);
        CREATE INDEX IF NOT EXISTS idx_jv_juror      ON jury_votes(juror_res_id);
    """)
    conn.commit()
    return conn

def _init_jury_db():
    """Ensure jury_duty.db exists with its schema (called at startup)."""
    _get_jury_db().close()

def _resolve_case(case_id):
    """Finalize a jury case once every assigned juror has voted.

    Returns the resolved case dict, or None if voting is still open. This was
    referenced by the jury-vote route but never defined, so casting the final
    ballot raised NameError (HTTP 500) instead of resolving the case.

    Majority of Guilty votes → Guilty; ties fall to Not Guilty (benefit of the
    doubt). Sentence and fine are the average of the guilty jurors' figures,
    capped at the case maximums.
    """
    conn = _get_jury_db()
    try:
        case = conn.execute("SELECT * FROM jury_cases WHERE case_id=?", (case_id,)).fetchone()
        if not case: return None
        case = dict(case)
        if case.get("status") != "Open":
            return case  # already resolved
        juror_ids = [case.get(f"juror{i}") for i in range(1, 7)]
        assigned = [j for j in juror_ids if j]
        votes = [dict(v) for v in conn.execute(
            "SELECT * FROM jury_votes WHERE case_id=?", (case_id,)).fetchall()]
        # Wait until every assigned juror has cast a ballot.
        if not assigned or len(votes) < len(assigned):
            return None
        guilty = [v for v in votes if v.get("verdict") == "Guilty"]
        not_guilty = [v for v in votes if v.get("verdict") == "Not Guilty"]
        g, ng = len(guilty), len(not_guilty)
        is_guilty = g > ng
        ruling = "Guilty" if is_guilty else "Not Guilty"
        if is_guilty and guilty:
            avg_sentence = sum(float(v.get("sentence_months") or 0) for v in guilty) / len(guilty)
            avg_fine     = sum(float(v.get("fine_amount") or 0)     for v in guilty) / len(guilty)
            final_sentence = round(min(avg_sentence, float(case.get("max_jail_months") or 0)), 2)
            final_fine     = round(min(avg_fine,     float(case.get("max_fine") or 0)), 2)
        else:
            final_sentence = 0; final_fine = 0
        conn.execute("""UPDATE jury_cases SET status='Resolved', final_ruling=?,
                        final_sentence_months=?, final_fine=?, guilty_count=?,
                        not_guilty_count=?, resolved_at=datetime('now') WHERE case_id=?""",
                     (ruling, final_sentence, final_fine, g, ng, case_id))
        conn.commit()
        return dict(conn.execute("SELECT * FROM jury_cases WHERE case_id=?", (case_id,)).fetchone())
    except Exception as e:
        print(f"[WARN] _resolve_case #{case_id}: {e}")
        return None
    finally:
        conn.close()

@app.route("/api/jury/auth-check", methods=["POST"])
def jury_auth_check():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    if not res_id or not pw_raw: return jsonify({"authorized": False, "error": "Missing credentials"}), 400
    try: res_id = int(res_id)
    except: return jsonify({"authorized": False, "error": "Invalid ID"}), 400
    result = _check_jury_auth(res_id, pw_raw)
    return jsonify(result)

@app.route("/api/jury/select-pool", methods=["POST"])
def jury_select_pool():
    """Select 6 random eligible jurors. Only Judges/Hexarchy can call this."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_jury_auth(res_id, pw_raw)
    if not auth["is_judge_or_hex"]:
        return jsonify({"error": "Only Judges and Hexarchy can select a jury pool."}), 403
    defendant_res = data.get("defendantResId")
    try: defendant_res = int(defendant_res) if defendant_res else None
    except: defendant_res = None
    pool = _select_jury_pool(exclude_res_id=defendant_res)
    return jsonify({"pool": pool, "count": len(pool)})

@app.route("/api/jury/create-case", methods=["POST"])
def jury_create_case():
    """Create a new jury case. Only Judges/Hexarchy."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_jury_auth(res_id, pw_raw)
    if not auth["is_judge_or_hex"]:
        return jsonify({"error": "Only Judges and Hexarchy can create cases."}), 403
    case = data.get("case", {})
    jurors = case.get("jurors", [])
    if len(jurors) != 6: return jsonify({"error": "Exactly 6 jurors required."}), 400
    # Look up defendant name if res_id given
    defendant_name = case.get("defendantName", "")
    defendant_res = case.get("defendantResId")
    try:
        defendant_res = int(defendant_res) if defendant_res else None
    except:
        defendant_res = None
    if defendant_res and not defendant_name:
        _defr = _get_lookup_resident(defendant_res)
        if _defr: defendant_name = _defr["name"]
    conn = _get_jury_db()
    c = conn.cursor()
    crime_name = case.get("crimeName", "") or ""
    c.execute("""INSERT INTO jury_cases (case_type, defendant_res_id, defendant_name,
                 max_jail_months, max_fine, description, case_date, case_time, case_location,
                 juror1, juror2, juror3, juror4, juror5, juror6, created_by, images, crime_name)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (case.get("caseType", "Criminal"), defendant_res, defendant_name,
               float(case.get("maxJailMonths", 0)), float(case.get("maxFine", 0)),
               case.get("description", ""), case.get("caseDate", ""),
               case.get("caseTime", ""), case.get("caseLocation", ""),
               jurors[0], jurors[1], jurors[2], jurors[3], jurors[4], jurors[5],
               res_id, case.get("images", ""), crime_name))
    conn.commit()
    new_id = c.lastrowid
    conn.close()
    return jsonify({"success": True, "case_id": new_id})

@app.route("/api/jury/resolve-case", methods=["POST"])
def jury_resolve_case():
    """Manually resolve a case (Judge/Hex only). Adds result to criminal records."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_jury_auth(res_id, pw_raw)
    if not auth["is_judge_or_hex"]:
        return jsonify({"error": "Only Judges and Hexarchy can resolve cases."}), 403
    case_id = data.get("caseId")
    verdict = data.get("verdict", "Not Guilty")
    sentence_months = float(data.get("sentenceMonths", 0) or 0)
    fine_amount = float(data.get("fineAmount", 0) or 0)
    conn = _get_jury_db()
    case = conn.execute("SELECT * FROM jury_cases WHERE case_id=?", (case_id,)).fetchone()
    if not case:
        conn.close(); return jsonify({"error": "Case not found"}), 404
    if case["status"] == "Resolved":
        conn.close(); return jsonify({"error": "Case already resolved"}), 400
    is_guilty = verdict in ("Guilty", "Operation Approved")
    conn.execute("""UPDATE jury_cases SET status='Resolved', final_ruling=?, final_sentence_months=?,
                    final_fine=?, guilty_count=?, not_guilty_count=?, resolved_at=datetime('now')
                    WHERE case_id=?""",
                 (verdict, sentence_months if is_guilty else 0, fine_amount if is_guilty else 0,
                  1 if is_guilty else 0, 0 if is_guilty else 1, case_id))
    conn.commit()
    # Add to criminal records DB
    db_path = os.path.join(BASE_DIR, "criminal_records.db")
    try:
        cr_conn = sqlite3.connect(db_path)
        cr_conn.row_factory = sqlite3.Row
        try: cr_conn.execute("ALTER TABLE crimes ADD COLUMN jury_case_id INTEGER DEFAULT NULL")
        except: pass
        try: cr_conn.execute("ALTER TABLE crimes ADD COLUMN fine_amount REAL DEFAULT 0")
        except: pass
        try: cr_conn.execute("ALTER TABLE crimes ADD COLUMN case_category TEXT DEFAULT ''")
        except: pass
        crime_name = case["crime_name"] if case["crime_name"] else case["description"][:60]
        cr_conn.execute("""INSERT INTO crimes (defendant_res_id, defendant_name, crime_type,
                           defendant_account, jury_ruling, sentence_months, fine_amount,
                           not_guilty, date_filed, case_category, jury_case_id)
                           VALUES (?,?,?,?,?,?,?,?,date('now'),?,?)""",
                        (case["defendant_res_id"], case["defendant_name"], crime_name,
                         case["defendant_name"], verdict,
                         sentence_months if is_guilty else 0,
                         fine_amount if is_guilty else 0,
                         0 if is_guilty else 1,
                         case["case_type"], case_id))
        cr_conn.commit()
        cr_conn.close()
    except Exception as ex:
        print(f"[RESOLVE-CASE] Criminal records error: {ex}")
    conn.close()
    return jsonify({"success": True, "verdict": verdict})

@app.route("/api/jury/cases", methods=["POST"])
def jury_list_cases():
    """List cases relevant to this resident. Jurors see their assigned cases.
    Judges/Hex/Deputies see all cases."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_jury_auth(res_id, pw_raw)
    if not auth["authorized"]: return jsonify({"error": auth["error"]}), 403
    conn = _get_jury_db()
    # Jurors see cases they're assigned to; officials see all
    if auth["is_judge_or_hex"] or auth["is_deputy"]:
        cases = [dict(r) for r in conn.execute("SELECT * FROM jury_cases ORDER BY case_id DESC").fetchall()]
    else:
        cases = [dict(r) for r in conn.execute(
            """SELECT * FROM jury_cases WHERE juror1=? OR juror2=? OR juror3=? OR juror4=? OR juror5=? OR juror6=?
               ORDER BY case_id DESC""", (res_id,res_id,res_id,res_id,res_id,res_id)).fetchall()]
    # Get votes for each case
    for c in cases:
        votes = [dict(r) for r in conn.execute("SELECT * FROM jury_votes WHERE case_id=?", (c["case_id"],)).fetchall()]
        c["votes"] = votes
        c["my_vote"] = None
        for v in votes:
            if v["juror_res_id"] == res_id:
                c["my_vote"] = v
                break
        # Check if this res_id is a juror on this case
        c["is_juror"] = res_id in [c.get(f"juror{i}") for i in range(1,7)]
    conn.close()
    return jsonify({"cases": cases, "role": auth["role"], "is_judge_or_hex": auth["is_judge_or_hex"],
                     "is_deputy": auth["is_deputy"]})

@app.route("/api/jury/vote", methods=["POST"])
def jury_vote():
    """Submit a juror's vote for a case."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_jury_auth(res_id, pw_raw)
    if not auth["authorized"]: return jsonify({"error": auth["error"]}), 403
    case_id = data.get("caseId")
    verdict = data.get("verdict", "").strip()
    sentence_months = float(data.get("sentenceMonths", 0) or 0)
    fine_amount = float(data.get("fineAmount", 0) or 0)
    if verdict not in ("Guilty", "Not Guilty"):
        return jsonify({"error": "Verdict must be 'Guilty' or 'Not Guilty'."}), 400
    if verdict == "Not Guilty":
        sentence_months = 0; fine_amount = 0
    conn = _get_jury_db()
    case = conn.execute("SELECT * FROM jury_cases WHERE case_id=?", (case_id,)).fetchone()
    if not case: conn.close(); return jsonify({"error": "Case not found."}), 404
    case = dict(case)
    if case["status"] != "Open": conn.close(); return jsonify({"error": "This case is already resolved."}), 400
    # Check that res_id is a juror on this case
    juror_ids = [case.get(f"juror{i}") for i in range(1,7)]
    if res_id not in juror_ids:
        conn.close(); return jsonify({"error": "You are not a juror on this case."}), 403
    # Officials can view but NOT vote
    if auth["is_judge_or_hex"] or auth["is_deputy"]:
        if res_id not in juror_ids:
            conn.close(); return jsonify({"error": "Officials can view cases but only jurors can vote."}), 403
    # Cap sentence and fine at maximums
    if sentence_months > case["max_jail_months"]: sentence_months = case["max_jail_months"]
    if fine_amount > case["max_fine"]: fine_amount = case["max_fine"]
    try:
        conn.execute("""INSERT INTO jury_votes (case_id, juror_res_id, verdict, sentence_months, fine_amount)
                        VALUES (?,?,?,?,?)""", (case_id, res_id, verdict, sentence_months, fine_amount))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close(); return jsonify({"error": "You have already voted on this case."}), 400
    conn.close()
    # Check if case is fully resolved
    resolved = _resolve_case(case_id)
    return jsonify({"success": True, "resolved": resolved is not None,
                     "case": resolved if resolved else None})

@app.route("/api/jury/my-open-cases", methods=["POST"])
def jury_my_open_cases():
    """Quick check: does this resident have any open jury cases? Used for portal flashing."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"has_open": False}), 400
    # Lightweight auth — just verify password
    _r = _auth_resident(res_id, pw_raw)
    if not _r: return jsonify({"error": "Auth failed"}), 401
    conn = _get_jury_db()
    cases = [dict(r) for r in conn.execute(
        """SELECT case_id, case_type FROM jury_cases WHERE status='Open'
           AND (juror1=? OR juror2=? OR juror3=? OR juror4=? OR juror5=? OR juror6=?)""",
        (res_id,res_id,res_id,res_id,res_id,res_id)).fetchall()]
    # Check which ones the user hasn't voted on yet
    open_types = {"Criminal": False, "Civil": False, "Military": False}
    has_any = False
    for c in cases:
        vote = conn.execute("SELECT vote_id FROM jury_votes WHERE case_id=? AND juror_res_id=?",
                            (c["case_id"], res_id)).fetchone()
        if not vote:
            open_types[c["case_type"]] = True
            has_any = True
    conn.close()
    return jsonify({"has_open": has_any, "open_types": open_types})

@app.route("/api/jury/upload-image", methods=["POST"])
def jury_upload_image():
    """Upload a JPG image for a jury case."""
    import base64, uuid
    try: data = request.get_json(force=True)
    except: return jsonify({"success": False, "error": "Invalid request"}), 400
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"success": False, "error": "Invalid ID"}), 400
    auth = _check_jury_auth(res_id, pw_raw)
    if not auth["is_judge_or_hex"]:
        return jsonify({"success": False, "error": "Only Judges/Hexarchy can upload images."}), 403
    img_data = data.get("imageData", "")
    if not img_data: return jsonify({"success": False, "error": "No image data."}), 400
    if "," in img_data: img_data = img_data.split(",", 1)[1]
    raw = base64.b64decode(img_data)
    if len(raw) > 500 * 1024:
        return jsonify({"success": False, "error": "Image too large (max 500kb)."}), 400
    fname = f"jury_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.jpg"
    fpath = os.path.join(JURY_IMG_DIR, fname)
    with open(fpath, "wb") as f: f.write(raw)
    return jsonify({"success": True, "filename": fname})

@app.route("/api/jury/image/<filename>")
def jury_image(filename):
    import re as _re
    if not _re.match(r'^[\w\-\.]+$', filename): return "Not found", 404
    return send_from_directory(JURY_IMG_DIR, filename)

@app.route("/api/jury/lookup-resident", methods=["POST"])
def jury_lookup_resident():
    """Look up resident name by Res# for the case form."""
    data = request.get_json(force=True)
    target = data.get("targetResId")
    try: target = int(target)
    except: return jsonify({"error": "Invalid ID"}), 400
    _r = _get_lookup_resident(target)
    if not _r: return jsonify({"found": False, "error": f"Resident #{target} not found"})
    return jsonify({"found": True, "resId": _r["resId"], "name": _r["name"]})

# ══════════════════════════════════════════════════════════════════════════════
# CASE LAW  (judges only can add; everyone with jury access can read)
# ══════════════════════════════════════════════════════════════════════════════

CASE_LAW_MAX_CHARS = 12000

def _is_judge(res_id, pw_raw):
    """True only if the authenticated resident holds an active Judge position.
    Deliberately stricter than _check_jury_auth's is_judge_or_hex — adding case
    law is reserved for Judges, so a Hexarchy seat alone does not qualify."""
    if not _auth_resident(res_id, pw_raw):
        return False
    conn = _res_db()
    if not conn: return False
    try:
        rows = conn.execute(
            "SELECT active, position FROM gov_employees WHERE res_num=?",
            (int(res_id),)).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    for row in rows:
        active = str(row[0] or "").strip().lower()
        pos    = str(row[1] or "").strip().lower()
        if active not in ("yes", "y", "true", "1"): continue
        if "judge" in pos: return True
    return False

def _get_case_law_db():
    """Open case_law.db, creating its schema if needed."""
    conn = sqlite3.connect(os.path.join(BASE_DIR, "case_law.db"))
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS case_law (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            case_num     TEXT    NOT NULL DEFAULT '',
            case_name    TEXT    NOT NULL DEFAULT '',
            crime        TEXT    NOT NULL DEFAULT '',
            law_text     TEXT    NOT NULL DEFAULT '',
            created_by      INTEGER DEFAULT 0,
            created_by_name TEXT    DEFAULT '',
            created_at   TEXT    DEFAULT (datetime('now'))
        )
    """)
    conn.commit()
    return conn

def _init_case_law_db():
    _get_case_law_db().close()

@app.route("/api/jury/case-law/list", methods=["POST"])
def case_law_list():
    """List case law. Open to anyone with jury-database access (judge, hexarchy,
    or deputy); the client uses is_judge to decide whether to show 'Add'."""
    try: data = request.get_json(force=True)
    except: return jsonify({"error": "Invalid request"}), 400
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_jury_auth(res_id, pw_raw)
    if not auth["authorized"]:
        return jsonify({"error": auth.get("error", "Auth failed")}), 401
    conn = _get_case_law_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM case_law ORDER BY id DESC").fetchall()]
    finally:
        conn.close()
    return jsonify({"cases": rows, "is_judge": _is_judge(res_id, pw_raw)})

@app.route("/api/jury/case-law/add", methods=["POST"])
def case_law_add():
    """Add a case-law entry. Judges only."""
    try: data = request.get_json(force=True)
    except: return jsonify({"error": "Invalid request"}), 400
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    if not _is_judge(res_id, pw_raw):
        return jsonify({"error": "Only Judges can add case law."}), 403
    case_num  = str(data.get("caseNum", "") or "").strip()
    case_name = str(data.get("caseName", "") or "").strip()
    crime     = str(data.get("crime", "") or "").strip()
    law_text  = str(data.get("lawText", "") or "").strip()
    if not case_num:  return jsonify({"error": "Case # is required."}), 400
    if not case_name: return jsonify({"error": "Case name is required."}), 400
    if not law_text:  return jsonify({"error": "Case law text is required."}), 400
    if len(law_text) > CASE_LAW_MAX_CHARS:
        return jsonify({"error": f"Case law text exceeds {CASE_LAW_MAX_CHARS:,} characters."}), 400
    info = _get_lookup_resident(res_id)
    author = info["name"] if info else f"Res#{res_id}"
    conn = _get_case_law_db()
    try:
        cur = conn.execute(
            """INSERT INTO case_law (case_num, case_name, crime, law_text, created_by, created_by_name)
               VALUES (?,?,?,?,?,?)""",
            (case_num, case_name, crime, law_text, res_id, author))
        conn.commit()
        new_id = cur.lastrowid
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()
    return jsonify({"success": True, "id": new_id})

# ══════════════════════════════════════════════════════════════════════════════
# CRIMINAL RECORDS
# ══════════════════════════════════════════════════════════════════════════════

def _init_criminal_db():
    db_path = os.path.join(BASE_DIR, "criminal_records.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS crimes (
            crime_id INTEGER PRIMARY KEY AUTOINCREMENT,
            victim_id INTEGER,
            victim_name TEXT NOT NULL DEFAULT '',
            defendant_id INTEGER,
            defendant_name TEXT NOT NULL DEFAULT '',
            crime_type TEXT NOT NULL DEFAULT '',
            victim_account TEXT NOT NULL DEFAULT '',
            defendant_account TEXT NOT NULL DEFAULT '',
            jury_ruling TEXT NOT NULL DEFAULT 'Pending',
            sentence_months REAL NOT NULL DEFAULT 0,
            not_guilty INTEGER NOT NULL DEFAULT 0,
            date_filed TEXT DEFAULT (date('now')),
            created_at TEXT DEFAULT (datetime('now'))
        );
    """)
    conn.commit()
    # Migrate: add fine_amount, case_category, jury_case_id columns
    try: c.execute("ALTER TABLE crimes ADD COLUMN fine_amount REAL DEFAULT 0")
    except: pass
    try: c.execute("ALTER TABLE crimes ADD COLUMN case_category TEXT DEFAULT ''")
    except: pass
    try: c.execute("ALTER TABLE crimes ADD COLUMN jury_case_id INTEGER DEFAULT NULL")
    except: pass
    conn.commit()
    # Seed example crimes if table is empty
    count = c.execute("SELECT COUNT(*) FROM crimes").fetchone()[0]
    if count == 0:
        examples = [
            (3, "Rivera, Sofia", 17, "Chen, Marcus", "Theft", "Defendant stole 0.5 BCH from my wallet through a fraudulent transaction on the community exchange.", "I was borrowing the funds temporarily and intended to return them. This was a misunderstanding.", "Guilty", 3, 0, "2025-08-12"),
            (8, "Okonkwo, Amara", 12, "Petrov, Ivan", "Vandalism", "Defendant damaged the exterior wall panels on Hex Unit 14, causing structural concern and $2,400 in repairs.", "I accidentally backed the construction cart into the wall. It was not intentional damage.", "Guilty", 1.5, 0, "2025-10-03"),
            (None, "Ark Community", 5, "Nakamura, Yuki", "Tax Evasion", "Defendant underreported net worth by $1.2M over two consecutive tax periods, avoiding approximately $14,000 in wealth tax.", "I made an accounting error with my off-Ark assets. I have since corrected the filing.", "Guilty", 6, 0, "2025-11-20"),
            (22, "Mbeki, Thabo", 31, "Santos, Lucia", "Assault", "Defendant struck me during an argument at the community greenhouse, resulting in a minor injury.", "I acted in self-defense after being verbally threatened and cornered.", "Not Guilty", 0, 1, "2026-01-15"),
            (15, "Okafor, James", 9, "Kim, Soo-jin", "Fraud", "Defendant sold me a counterfeit community bond certificate for 0.3 BCH.", "The bond was legitimate when I acquired it. I was unaware it had been previously voided.", "Pending", 0, 0, "2026-02-28"),
        ]
        for (vid, vname, did, dname, ctype, vacc, dacc, ruling, months, ng, filed) in examples:
            c.execute("""INSERT INTO crimes (victim_id, victim_name, defendant_id, defendant_name,
                         crime_type, victim_account, defendant_account, jury_ruling,
                         sentence_months, not_guilty, date_filed)
                         VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                      (vid, vname, did, dname, ctype, vacc, dacc, ruling, months, ng, filed))
        conn.commit()
    return conn

def _check_criminal_auth(res_id, pw_raw):
    """Check criminal records access. Uses SQLite."""
    if not _auth_resident(res_id, pw_raw):
        return {"authorized": False, "can_edit": False, "role": "", "error": "Auth failed"}
    _gc = _res_db(); _groles = []
    if _gc:
        try:
            for _gr in _gc.execute("SELECT active, hexarchy, position FROM gov_employees WHERE res_num=?", (int(res_id),)).fetchall():
                if str(_gr[0] or "").strip().lower() in ("yes","y","true","1"): _groles.append(str(_gr[2] or "").lower())
            _gc.close()
        except: _gc.close()
    is_hex = any("hexarchy" in p for p in _groles) or _is_hexarchy_only(res_id, pw_raw)
    is_judge  = any("judge" in p for p in _groles)
    is_dep    = any("deputy" in p for p in _groles)
    is_aud    = any("auditor" in p for p in _groles)
    if not (is_hex or is_judge or is_dep or is_aud):
        return {"authorized": False, "can_edit": False, "role": "", "error": "Only Hexarchy, Judges, Deputies and Auditors can view criminal records."}
    role = "Hexarchy" if is_hex else ("Judge" if is_judge else ("Deputy" if is_dep else "Auditor"))
    can_edit = is_hex or is_judge
    return {"authorized": True, "can_edit": can_edit, "role": role, "error": ""}

@app.route("/criminal-records")
def criminal_records_page():
    return Response(open(os.path.join(BASE_DIR,"templates","criminal_records.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/criminal-records/auth-check", methods=["POST"])
def criminal_auth_check():
    data = request.get_json(force=True)
    res_id = data.get("residentId")
    pw_raw = str(data.get("password", "")).strip()
    if not res_id or not pw_raw:
        return jsonify({"authorized": False, "error": "Missing credentials"}), 400
    try: res_id = int(res_id)
    except: return jsonify({"authorized": False, "error": "Invalid ID"}), 400
    result = _check_criminal_auth(res_id, pw_raw)
    return jsonify(result)

@app.route("/api/criminal-records/list", methods=["POST"])
def criminal_list():
    data = request.get_json(force=True)
    res_id = data.get("residentId")
    pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_criminal_auth(res_id, pw_raw)
    if not auth["authorized"]:
        return jsonify({"error": auth["error"]}), 403
    conn = _init_criminal_db()
    crimes = [dict(r) for r in conn.execute("SELECT * FROM crimes ORDER BY crime_id DESC").fetchall()]
    conn.close()
    return jsonify({"crimes": crimes, "can_edit": auth["can_edit"], "role": auth["role"]})

@app.route("/api/criminal-records/add", methods=["POST"])
def criminal_add():
    data = request.get_json(force=True)
    res_id = data.get("residentId")
    pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_criminal_auth(res_id, pw_raw)
    if not auth["can_edit"]:
        return jsonify({"error": "Only the Hexarchy and Judges can add criminal records."}), 403
    crime = data.get("crime", {})
    conn = _init_criminal_db()
    c = conn.cursor()
    c.execute("""INSERT INTO crimes (victim_id, victim_name, defendant_id, defendant_name,
                 crime_type, victim_account, defendant_account, jury_ruling,
                 sentence_months, not_guilty, date_filed, fine_amount, case_category, jury_case_id)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (crime.get("victim_id"), crime.get("victim_name", ""),
               crime.get("defendant_id"), crime.get("defendant_name", ""),
               crime.get("crime_type", ""), crime.get("victim_account", ""),
               crime.get("defendant_account", ""), crime.get("jury_ruling", "Pending"),
               float(crime.get("sentence_months", 0)), int(crime.get("not_guilty", 0)),
               crime.get("date_filed", datetime.date.today().isoformat()),
               float(crime.get("fine_amount", 0)), crime.get("case_category", ""),
               crime.get("jury_case_id")))
    conn.commit()
    new_id = c.lastrowid
    conn.close()
    return jsonify({"success": True, "crime_id": new_id})

@app.route("/api/criminal-records/edit", methods=["POST"])
def criminal_edit():
    data = request.get_json(force=True)
    res_id = data.get("residentId")
    pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_criminal_auth(res_id, pw_raw)
    if not auth["can_edit"]:
        return jsonify({"error": "Only the Hexarchy and Judges can edit criminal records."}), 403
    crime = data.get("crime", {})
    crime_id = crime.get("crime_id")
    if not crime_id:
        return jsonify({"error": "Missing crime_id"}), 400
    conn = _init_criminal_db()
    conn.execute("""UPDATE crimes SET victim_id=?, victim_name=?, defendant_id=?, defendant_name=?,
                    crime_type=?, victim_account=?, defendant_account=?, jury_ruling=?,
                    sentence_months=?, not_guilty=?, date_filed=?, fine_amount=?, case_category=? WHERE crime_id=?""",
                 (crime.get("victim_id"), crime.get("victim_name", ""),
                  crime.get("defendant_id"), crime.get("defendant_name", ""),
                  crime.get("crime_type", ""), crime.get("victim_account", ""),
                  crime.get("defendant_account", ""), crime.get("jury_ruling", "Pending"),
                  float(crime.get("sentence_months", 0)), int(crime.get("not_guilty", 0)),
                  crime.get("date_filed", ""), float(crime.get("fine_amount", 0)),
                  crime.get("case_category", ""), crime_id))
    conn.commit(); conn.close()
    return jsonify({"success": True})

@app.route("/api/criminal-records/delete", methods=["POST"])
def criminal_delete():
    data = request.get_json(force=True)
    res_id = data.get("residentId")
    pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_criminal_auth(res_id, pw_raw)
    if not auth["can_edit"]:
        return jsonify({"error": "Only the Hexarchy and Judges can delete criminal records."}), 403
    crime_id = data.get("crime_id")
    if not crime_id: return jsonify({"error": "Missing crime_id"}), 400
    conn = _init_criminal_db()
    conn.execute("DELETE FROM crimes WHERE crime_id=?", (crime_id,))
    conn.commit(); conn.close()
    return jsonify({"success": True})

# ══════════════════════════════════════════════════════════════════════════════
# PROPERTY DATABASE
# ══════════════════════════════════════════════════════════════════════════════
#
# Two separate things live here:
#   * TRANSACTIONS — the running ledger of sales (residents.db, "properties"
#     table).  Transaction numbers are ALWAYS sequential.
#   * PROPERTIES   — the registry of the physical lots themselves, one row per
#     lot (properties.db, below).  Property numbers are NOT sequential; they
#     are typed in by hand (P10, P7b, …).  Typing a property number into a new
#     transaction auto-fills that lot's square footage and address from here.

PROPERTIES_DB = os.path.join(BASE_DIR, "properties.db")

def _prop_db():
    """Open (creating if needed) properties.db."""
    conn = sqlite3.connect(PROPERTIES_DB)
    conn.row_factory = sqlite3.Row
    return conn

def _prop_key(num):
    """Normalise a property number for matching, so that 'P10', 'p-10', '#10'
    and '10' all resolve to the same lot. Display keeps whatever was typed."""
    s = str(num or "").strip().upper()
    for ch in (" ", "-", "_", "#", "."): s = s.replace(ch, "")
    if s.startswith("P"): s = s[1:]
    return s.lstrip("0") or s

def _init_properties_db():
    """Create properties.db and, on first run, seed it from the existing
    transaction ledger so the registry isn't empty on day one."""
    conn = _prop_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS properties (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            property_num TEXT    NOT NULL DEFAULT '',
            property_key TEXT    NOT NULL DEFAULT '',
            sqft         INTEGER NOT NULL DEFAULT 0,
            address      TEXT    NOT NULL DEFAULT '',
            owner_res    INTEGER NOT NULL DEFAULT 0,
            notes        TEXT    NOT NULL DEFAULT '',
            created_at   TEXT    DEFAULT (datetime('now')),
            updated_at   TEXT    DEFAULT (datetime('now'))
        )
    """)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_properties_key ON properties(property_key)")
    conn.commit()
    try:
        if conn.execute("SELECT COUNT(*) FROM properties").fetchone()[0] == 0:
            _seed_properties_from_transactions(conn)
    except Exception as e:
        print(f"[WARN] properties.db seed: {e}")
    return conn

def _seed_properties_from_transactions(conn):
    """Build one registry row per distinct property number found in the
    transaction ledger. Later transactions win, so the newest sale sets the
    current owner. Runs once, only when the registry is empty."""
    rc = _res_db()
    if not rc: return
    try:
        rows = rc.execute("SELECT property_num, address, sqft, owner_id FROM properties ORDER BY id").fetchall()
    except Exception:
        rows = []
    rc.close()
    latest = {}
    for r in rows:
        key = _prop_key(r["property_num"])
        if not key: continue
        # Blank pre-numbered placeholder rows aren't real lots yet.
        if not str(r["address"] or "").strip() and not int(r["sqft"] or 0): continue
        prev = latest.get(key, {})
        latest[key] = {
            "num":     str(r["property_num"] or "").strip() or prev.get("num", ""),
            "sqft":    int(r["sqft"] or 0) or prev.get("sqft", 0),
            "address": str(r["address"] or "").strip() or prev.get("address", ""),
            "owner":   int(r["owner_id"] or 0) or prev.get("owner", 0),
        }
    for key, v in latest.items():
        conn.execute("""INSERT OR IGNORE INTO properties
                        (property_num, property_key, sqft, address, owner_res)
                        VALUES (?,?,?,?,?)""",
                     (v["num"], key, v["sqft"], v["address"], v["owner"]))
    conn.commit()
    if latest: print(f"[INIT] properties.db seeded with {len(latest)} propert{'y' if len(latest)==1 else 'ies'} from the transaction ledger")

try: _init_properties_db().close()
except Exception as _e: print(f"[WARN] properties.db init: {_e}")

def _blank_transaction_slot():
    """The lowest blank, pre-numbered row in the ledger, if there is one.

    The ledger arrived from the spreadsheet with a run of empty rows already
    numbered ahead (T11…T25). A new transaction fills the first of those rather
    than inserting a second row with a number that is already taken."""
    conn = _res_db()
    if not conn: return None
    try:
        row = conn.execute("""SELECT id, trans_id FROM properties
                              WHERE COALESCE(TRIM(address),'')=''
                                AND COALESCE(sqft,0)=0
                                AND COALESCE(amount_k,0)=0
                                AND COALESCE(owner_id,0)=0
                                AND COALESCE(TRIM(trans_id),'')<>''
                              ORDER BY id LIMIT 1""").fetchone()
        return {"id": row["id"], "trans_id": row["trans_id"]} if row else None
    except Exception:
        return None
    finally:
        conn.close()

def _next_transaction_id():
    """Next sequential transaction number. Blank pre-numbered rows are used up
    first; otherwise the highest trailing integer plus one, keeping any prefix
    and zero-padding already in use (T25 -> T26, 0042 -> 0043)."""
    slot = _blank_transaction_slot()
    if slot: return slot["trans_id"]
    vals = []
    conn = _res_db()
    if conn:
        try:
            vals = [str(r[0] or "") for r in conn.execute("SELECT trans_id FROM properties").fetchall()]
        except Exception: vals = []
        conn.close()
    if not vals:
        try:
            wb = load_wb()
            if wb and "Prop" in wb.sheetnames:
                ws = wb["Prop"]
                vals = [str(ws.cell(r, 2).value or "") for r in range(2, ws.max_row + 1)]
        except Exception: pass
    best, prefix, width = 0, "", 0
    for v in vals:
        m = re.search(r"^(.*?)(\d+)\s*$", str(v).strip())
        if not m: continue
        n = int(m.group(2))
        if n >= best:
            best, prefix, width = n, m.group(1).strip(), len(m.group(2))
    nxt = best + 1
    return prefix + (str(nxt).zfill(width) if width > 1 else str(nxt))

def _registry_upsert(prop_num, sqft=None, address=None, owner_res=None):
    """Keep the registry in step with the ledger: create the lot if it is new,
    otherwise update whatever the transaction tells us (typically the owner)."""
    key = _prop_key(prop_num)
    if not key: return
    conn = _init_properties_db()
    try:
        row = conn.execute("SELECT * FROM properties WHERE property_key=?", (key,)).fetchone()
        if row:
            # The registry is the record of the lot itself, so a transaction only
            # hands over ownership. Square footage and address are filled in only
            # where the registry has nothing yet.
            sets, vals = [], []
            if sqft and not row["sqft"]:       sets.append("sqft=?");      vals.append(int(sqft))
            if address and not row["address"]: sets.append("address=?");   vals.append(str(address))
            if owner_res:                      sets.append("owner_res=?"); vals.append(int(owner_res))
            if sets:
                sets.append("updated_at=datetime('now')")
                conn.execute(f"UPDATE properties SET {', '.join(sets)} WHERE property_key=?", vals + [key])
        else:
            conn.execute("""INSERT INTO properties (property_num, property_key, sqft, address, owner_res)
                            VALUES (?,?,?,?,?)""",
                         (str(prop_num).strip(), key, int(sqft or 0), str(address or ""), int(owner_res or 0)))
        conn.commit()
    except Exception as e:
        print(f"[WARN] _registry_upsert {prop_num}: {e}")
    finally:
        conn.close()

# ── Resident property slots (sqft1 / sqft2) & the 2-property limit ─────────────
#
# Each resident has two property slots on residents.db (sqft1, sqft2) that feed
# their property-tax calculation. The rule the community wants:
#   * A resident may own at most 2 properties. A filled slot == an owned property.
#   * Buying puts the property's sqft into whichever slot is blank; if both are
#     full, the sale is rejected ("Resident already owns 2 properties").
#   * Selling clears the slot whose value equals the property's sqft.
# The transaction ledger is the master record; these slots are kept in step with
# it. _reconcile_resident_slots() rebuilds them from the ledger (used once on
# install, and safe to re-run).

def _slot_val(v):
    try: return float(v or 0)
    except: return 0.0

def _resident_slots(conn, res_id):
    row = conn.execute("SELECT sqft1, sqft2 FROM residents WHERE res_num=?", (int(res_id),)).fetchone()
    if not row: return None
    return [_slot_val(row["sqft1"]), _slot_val(row["sqft2"])]

def _slot_add(conn, res_id, sqft):
    """Put sqft into the resident's first blank slot. Returns
    (ok, error_message). ok=False means both slots already full."""
    if not res_id or sqft <= 0: return True, ""
    slots = _resident_slots(conn, res_id)
    if slots is None: return True, ""   # unknown resident (e.g. new construction owner 0)
    if slots[0] <= 0:
        conn.execute("UPDATE residents SET sqft1=? WHERE res_num=?", (sqft, int(res_id)))
        return True, ""
    if slots[1] <= 0:
        conn.execute("UPDATE residents SET sqft2=? WHERE res_num=?", (sqft, int(res_id)))
        return True, ""
    return False, "Resident already owns 2 properties"

def _slot_remove(conn, res_id, sqft):
    """Clear the slot whose value equals sqft (seller side). Tolerant of tiny
    float differences. No-op if the resident doesn't hold that sqft."""
    if not res_id or sqft <= 0: return
    slots = _resident_slots(conn, res_id)
    if slots is None: return
    for i, col in enumerate(("sqft1", "sqft2")):
        if abs(slots[i] - sqft) < 0.5 and slots[i] > 0:
            conn.execute(f"UPDATE residents SET {col}=0 WHERE res_num=?", (int(res_id),))
            return

def _current_ledger_owners():
    """Map each property (by normalized key) to its current owner and sqft,
    latest transaction wins. Skips blank placeholder rows."""
    out = {}
    conn = _res_db()
    if not conn: return out
    try:
        rows = conn.execute(
            "SELECT property_num, owner_id, sqft, address FROM properties "
            "WHERE property_num IS NOT NULL AND property_num<>'' ORDER BY id").fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    for r in rows:
        key = _prop_key(r["property_num"])
        if not key: continue
        sqft = _slot_val(r["sqft"]); owner = int(r["owner_id"] or 0)
        addr = str(r["address"] or "").strip()
        if sqft <= 0 and owner == 0 and not addr: continue   # placeholder
        out[key] = {"owner": owner, "sqft": sqft, "num": str(r["property_num"]).strip()}
    return out

def _reconcile_resident_slots(verbose=True):
    """Rebuild every resident's sqft1/sqft2 from the transaction ledger so the
    slots agree with who owns what. Latest-transaction-wins per property. If a
    resident somehow holds more than two properties in the ledger, the two
    largest are kept in the slots and the surplus is reported. One-time on
    install; safe to re-run."""
    owners = {}   # res_id -> [sqft, sqft, ...]
    for key, info in _current_ledger_owners().items():
        if info["owner"] and info["sqft"] > 0:
            owners.setdefault(info["owner"], []).append(info["sqft"])
    conn = _res_db()
    if not conn: return
    changed = 0; overfull = []
    try:
        # Reset everyone first, then set holders — keeps stale values from lingering.
        conn.execute("UPDATE residents SET sqft1=0, sqft2=0")
        for res_id, sqfts in owners.items():
            sqfts_sorted = sorted(sqfts, reverse=True)
            s1 = sqfts_sorted[0] if len(sqfts_sorted) > 0 else 0
            s2 = sqfts_sorted[1] if len(sqfts_sorted) > 1 else 0
            conn.execute("UPDATE residents SET sqft1=?, sqft2=? WHERE res_num=?", (s1, s2, int(res_id)))
            changed += 1
            if len(sqfts_sorted) > 2:
                overful_extra = sqfts_sorted[2:]
                overfull.append((res_id, len(sqfts_sorted)))
        conn.commit()
    except Exception as e:
        if verbose: print(f"[WARN] reconcile slots: {e}")
        conn.close(); return
    conn.close()
    if verbose:
        print(f"[INIT] resident property slots reconciled from ledger: {changed} owner(s) updated")
        for rid, cnt in overfull:
            print(f"[WARN] Res#{rid} holds {cnt} properties in the ledger (over the 2-property limit) — kept the 2 largest in tax slots")

def _ensure_seller_id_column():
    """Add the seller_id column to the transaction ledger if it's missing.
    Idempotent; safe to call on every startup."""
    conn = _res_db()
    if not conn: return
    try:
        cols = [c[1] for c in conn.execute("PRAGMA table_info(properties)").fetchall()]
        if "seller_id" not in cols:
            conn.execute("ALTER TABLE properties ADD COLUMN seller_id INTEGER DEFAULT 0")
            conn.commit()
            print("[INIT] added seller_id column to transaction ledger")
    except Exception as e:
        print(f"[WARN] seller_id column init: {e}")
    finally:
        conn.close()

try: _ensure_seller_id_column()
except Exception as _e: print(f"[WARN] seller_id init: {_e}")

def _reconcile_slots_once():
    """Run the reconcile a single time ever, guarded by a marker file so it
    doesn't clobber ongoing hand edits on every restart."""
    marker = os.path.join(BASE_DIR, ".slots_reconciled")
    if os.path.exists(marker): return
    try:
        _reconcile_resident_slots(verbose=True)
        with open(marker, "w") as f: f.write("done\n")
    except Exception as e:
        print(f"[WARN] slot reconcile skipped: {e}")

try: _reconcile_slots_once()
except Exception as _e: print(f"[WARN] slot reconcile init: {_e}")

def _check_property_auth(res_id, pw_raw):
    """Check property database access. Uses SQLite."""
    if not _auth_resident(res_id, pw_raw):
        return {"authorized": False, "can_edit": False, "role": "", "error": "Auth failed"}
    _gc = _res_db(); _groles = []
    if _gc:
        try:
            for _gr in _gc.execute("SELECT active, hexarchy, position FROM gov_employees WHERE res_num=?", (int(res_id),)).fetchall():
                if str(_gr[0] or "").strip().lower() in ("yes","y","true","1"): _groles.append(str(_gr[2] or "").lower())
            _gc.close()
        except: _gc.close()
    is_hex = any("hexarchy" in p for p in _groles) or _is_hexarchy_only(res_id, pw_raw)
    is_aud = any("auditor" in p for p in _groles)
    is_dep = any("deputy" in p for p in _groles)
    is_judge = any("judge" in p for p in _groles)
    if not (is_hex or is_aud or is_dep or is_judge):
        return {"authorized": False, "can_edit": False, "role": "", "error": "Only Hexarchy, Auditors and Deputies can access the property database."}
    role = "Hexarchy" if is_hex else ("Auditor" if is_aud else ("Deputy" if is_dep else "Judge"))
    can_edit = is_hex or is_aud
    return {"authorized": True, "can_edit": can_edit, "role": role, "error": ""}

@app.route("/wealth-tax-estimates")
def wealth_tax_estimates_page():
    return Response(open(os.path.join(BASE_DIR,"templates","wealth_tax_estimates.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/wealth-tax-estimate", methods=["POST"])
def wealth_tax_estimate():
    """Auditor/Hexarchy only. Sum a resident's wealth across:
      - property values from the transaction ledger (latest owner per lot),
      - Ark construction bonds they hold,
      - coin aurum invested across live syndication series.
    Returns each component and the total, for a wealth-tax estimate."""
    try: data = request.get_json(force=True)
    except: return jsonify({"error": "Invalid request"}), 400
    caller = data.get("residentId"); pw = str(data.get("password", "")).strip()
    try: caller = int(caller)
    except: return jsonify({"error": "Invalid ID"}), 400
    if not _is_auditor_or_hexarchy(caller, pw):
        return jsonify({"error": "Only an Auditor or Hexarchy member can use this."}), 403
    try:
        raw_target = data.get("targetRes")
        target = int(raw_target)
        if isinstance(raw_target, bool) or str(raw_target).strip() != str(target) or target <= 0:
            raise ValueError()
    except: return jsonify({"error": "Enter a valid resident number."}), 400
    return jsonify(_wealth_estimate_data(target))

def _wealth_estimate_data(target):
    warnings = []

    # 1) Property — current holdings from the transaction ledger. Latest
    #    transaction per property number decides the owner; value = amount_k*1000.
    property_total = 0.0; property_items = []
    conn = _res_db()
    if conn:
        try:
            rows = conn.execute(
                "SELECT property_num, owner_id, amount_k, address FROM properties "
                "WHERE property_num IS NOT NULL AND property_num<>'' ORDER BY id").fetchall()
            latest = {}
            for r in rows:
                key = str(r["property_num"]).strip()
                if key: latest[key] = r   # later row wins = latest transaction
            for key, r in latest.items():
                if int(r["owner_id"] or 0) == target:
                    val = float(r["amount_k"] or 0) * 1000.0
                    property_total += val
                    property_items.append({"property": key, "address": r["address"] or "", "value": round(val, 2)})
        except Exception as e:
            print(f"[WARN] wealth property: {e}")
            property_total = 0.0; property_items = []
            warnings.append('Property records could not be loaded.')
        finally:
            conn.close()
    else:
        warnings.append('Property records could not be loaded.')

    # 2) Construction bonds — bonds table keyed by buyer_tag "Res#N".
    bond_total = 0.0; bond_items = []
    conn = _res_db()
    if conn:
        try:
            brows = conn.execute("SELECT serial_num, amount_k FROM bonds WHERE buyer_tag=?",
                                 (f"Res#{target}",)).fetchall()
            for b in brows:
                val = float(b["amount_k"] or 0) * 1000.0
                bond_total += val
                bond_items.append({"serial": b["serial_num"], "value": round(val, 2)})
        except Exception as e:
            print(f"[WARN] wealth bonds: {e}")
            bond_total = 0.0; bond_items = []
            warnings.append('Construction bond records could not be loaded.')
        finally:
            conn.close()
    else:
        warnings.append('Construction bond records could not be loaded.')

    # 3) Coin aurum — invested across live syndication series.
    aurum_total = 0.0; aurum_items = []
    sconn = None
    try:
        sconn = _init_series_db()
        hrows = sconn.execute(
            "SELECT h.aurum_qty, h.invested_usd, s.name sname, s.corp_id, c.name company "
            "FROM series_holdings h JOIN coin_series s ON s.id=h.series_id "
            "LEFT JOIN corporations c ON c.corp_id=s.corp_id "
            "WHERE h.res_id=? AND h.status!='retired' AND s.status!='retired'", (target,)).fetchall()
        for h in hrows:
            val = float(h["invested_usd"] or 0)
            aurum_total += val
            aurum_items.append({"series": h["sname"], "company": h["company"] or ('Corporation #'+str(h["corp_id"])), "aurum": round(float(h["aurum_qty"] or 0), 2),
                                "value": round(val, 2)})
    except Exception as e:
        print(f"[WARN] wealth aurum: {e}")
        aurum_total = 0.0; aurum_items = []
        warnings.append('Coin Aurum records could not be loaded.')
    finally:
        if sconn: sconn.close()

    # 4) Arena investments — confirmed positions in the durable arena ledger,
    #    linked to this resident via the arena account's res_num. Only counts
    #    arena users who linked their Arkology res#.
    arena_total = 0.0; arena_items = []
    aconn = None
    try:
        aconn = _arena_db()
        arows = aconn.execute(
            "SELECT l.usd, l.company_name, l.type, l.event_name "
            "FROM arena_ledger l JOIN arena_users u ON u.id = l.buyer_id "
            "WHERE u.res_num = ?", (target,)).fetchall()
        for a in arows:
            val = float(a["usd"] or 0)
            arena_total += val
            arena_items.append({"company": a["company_name"] or "", "type": a["type"] or "",
                                "event": a["event_name"] or "", "value": round(val, 2)})
    except Exception as e:
        print(f"[WARN] wealth arena: {e}")
        arena_total = 0.0; arena_items = []
        warnings.append('Arena investment records could not be loaded.')
    finally:
        if aconn: aconn.close()

    info = _get_lookup_resident(target)
    # Sum the displayed cents so the source rows, subtotals and total agree.
    property_total = sum(round(i['value']*100) for i in property_items)/100
    bond_total = sum(round(i['value']*100) for i in bond_items)/100
    aurum_total = sum(round(i['value']*100) for i in aurum_items)/100
    arena_total = sum(round(i['value']*100) for i in arena_items)/100
    total = property_total + bond_total + aurum_total + arena_total
    outside = round(float((_get_resident(target) or {}).get('wealth_m') or 0)*1000000, 2)
    rate, monthly = calc_wealth_tax((outside+total)/1000000)
    return {
        "wealth_outside": outside, "wealth_inside": round(total,2),
        "combined_wealth": round(outside+total,2),
        "estimated_wealth_tax_monthly": monthly, "estimated_wealth_tax_rate": rate,
        "targetRes": target,
        "name": info["name"] if info else "",
        "found": bool(info) or bool(property_items or bond_items or aurum_items or arena_items),
        "property": {"total": round(property_total, 2), "items": property_items},
        "bonds": {"total": round(bond_total, 2), "items": bond_items},
        "aurum": {"total": round(aurum_total, 2), "items": aurum_items},
        "arena": {"total": round(arena_total, 2), "items": arena_items},
        "grand_total": round(total, 2),
        "complete": not warnings, "warnings": warnings,
    }

@app.route("/property-database")
def property_database_page():
    return Response(open(os.path.join(BASE_DIR,"templates","property_database.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/property/auth-check", methods=["POST"])
def property_auth_check():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    if not res_id or not pw_raw: return jsonify({"authorized": False, "error": "Missing credentials"}), 400
    try: res_id = int(res_id)
    except: return jsonify({"authorized": False, "error": "Invalid ID"}), 400
    return jsonify(_check_property_auth(res_id, pw_raw))

@app.route("/api/property/list", methods=["POST"])
def property_list():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_property_auth(res_id, pw_raw)
    if not auth["authorized"]: return jsonify({"error": auth["error"]}), 403
    wb = load_wb()   # only needed for the Excel fallback further down
    # Resolve names from residents.db
    name_map = _owner_name_map()
    conn = _res_db()
    if conn:
        try:
            rows = conn.execute("SELECT * FROM properties ORDER BY id").fetchall()
            conn.close()
            props = []
            for r in [dict(row) for row in rows]:
                owner_name = (str(r.get("first_name") or "") + " " + str(r.get("last_name") or ""))
                owner_name = owner_name.strip() or name_map.get(r.get("owner_id", 0), "")
                seller_id = int(r.get("seller_id") or 0)
                props.append({
                    "row": r["id"], "transaction": r["trans_id"],
                    "property": r["property_num"], "address": r["address"],
                    "sqft": r["sqft"], "amount_k": r["amount_k"],
                    "date": r["date_sold"], "owner_id": r["owner_id"],
                    "owner_name": owner_name, "use": r["use_type"],
                    "prop_tax": r["prop_tax"],
                    "seller_id": seller_id,
                    "seller_name": name_map.get(seller_id, "") if seller_id else "",
                })
            return jsonify({"properties": props, "can_edit": auth["can_edit"], "role": auth["role"]})
        except Exception as e:
            conn.close()
            print(f"[WARN] property_list SQLite failed: {e}")
    # Excel fallback
    if not wb or "Prop" not in wb.sheetnames:
        return jsonify({"error": "Property records unavailable"}), 500
    ws = wb["Prop"]
    props = []
    for r in range(2, ws.max_row + 1):
        trans = ws.cell(r, 2).value  # B: Transaction #
        prop_num = ws.cell(r, 3).value  # C: Property #
        addr = ws.cell(r, 4).value  # D: Address
        sqft = ws.cell(r, 5).value  # E: Square Feet
        amt = ws.cell(r, 6).value   # F: $ Amt (K)
        date_raw = ws.cell(r, 7).value  # G: Date
        owner_id = ws.cell(r, 8).value  # H: Owner ID
        last_name = ws.cell(r, 9).value  # I: Name Last
        first_name = ws.cell(r, 10).value  # J: Name First
        use = ws.cell(r, 11).value  # K: Used For
        prop_tax = ws.cell(r, 12).value  # L: Prop Tax
        if not trans and not addr: continue  # skip fully empty rows
        # Resolve owner name from Res sheet if not in Prop sheet
        owner_name = ""
        if last_name or first_name:
            owner_name = f"{first_name or ''} {last_name or ''}".strip()
        elif owner_id and isinstance(owner_id, (int, float)):
            owner_name = name_map.get(int(owner_id), "")
        props.append({
            "row": r,
            "transaction": str(trans or ""),
            "property": str(prop_num or ""),
            "address": str(addr or ""),
            "sqft": int(sqft) if isinstance(sqft, (int, float)) else None,
            "amount_k": float(amt) if isinstance(amt, (int, float)) else None,
            "date": _excel_date_to_str(date_raw) if isinstance(date_raw, (int, float)) else str(date_raw or ""),
            "owner_id": int(owner_id) if isinstance(owner_id, (int, float)) else None,
            "owner_name": owner_name,
            "use": str(use or ""),
            "prop_tax": float(prop_tax) if isinstance(prop_tax, (int, float)) else None,
        })
    return jsonify({"properties": props, "can_edit": auth["can_edit"], "role": auth["role"]})

@app.route("/api/property/save", methods=["POST"])
def property_save():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_property_auth(res_id, pw_raw)
    if not auth["can_edit"]: return jsonify({"error": "Only the Hexarchy and Auditors can edit property records."}), 403
    prop = data.get("property", {})
    row_id = prop.get("row")
    # Transaction numbers are always sequential and are assigned by the server,
    # never by the client. Existing rows keep the number they already have.
    if not row_id:
        slot = _blank_transaction_slot()
        prop = dict(prop)
        if slot:
            # Fill the blank pre-numbered row instead of inserting a second
            # row that carries a number already in the ledger.
            prop["transaction"] = slot["trans_id"]
            row_id = slot["id"]
        else:
            prop["transaction"] = _next_transaction_id()
    # Record the property number the way the registry spells it, so "p10" typed
    # into the form is filed under P10 rather than as a second, look-alike lot.
    try:
        _pk = _prop_key(prop.get("property_num", ""))
        if _pk:
            _pc = _init_properties_db()
            _pr = _pc.execute("SELECT property_num FROM properties WHERE property_key=?", (_pk,)).fetchone()
            _pc.close()
            if _pr and _pr["property_num"]:
                prop = dict(prop); prop["property_num"] = _pr["property_num"]
    except Exception as _ne: print(f"[REGISTRY WARN] {_ne}")
    try:
        conn = _res_db()
        if not conn: return jsonify({"error": "Database unavailable"}), 500
        fields = {
            "trans_id":    str(prop.get("transaction", "") or ""),
            "property_num":str(prop.get("property_num", "") or ""),
            "address":     str(prop.get("address", "") or ""),
            "sqft":        int(prop.get("sqft", 0) or 0),
            "amount_k":    float(prop.get("amount_k", 0) or 0),
            "date_sold":   str(prop.get("date", "") or ""),
            "owner_id":    int(prop.get("owner_id") or 0),
            "last_name":   str(prop.get("last_name", "") or ""),
            "first_name":  str(prop.get("first_name", "") or ""),
            "use_type":    str(prop.get("use", "") or ""),
        }
        buyer   = fields["owner_id"]
        seller  = int(prop.get("seller_id") or 0)   # blank = new construction
        new_sqft = float(fields["sqft"])

        # If this is an EDIT of an existing row, snapshot its prior effect so we
        # can reverse it before applying the new one (otherwise slots drift).
        old = None
        if row_id:
            try:
                old = conn.execute(
                    "SELECT owner_id, sqft, seller_id FROM properties WHERE id=?",
                    (int(row_id),)).fetchone()
            except Exception:
                # seller_id column may not exist yet on very old rows; fall back
                old = conn.execute(
                    "SELECT owner_id, sqft FROM properties WHERE id=?",
                    (int(row_id),)).fetchone()

        # ── Reverse the previous effect of this transaction (edits only) ──────
        if old is not None:
            old_buyer  = int(old["owner_id"] or 0)
            old_sqft   = float(old["sqft"] or 0)
            try: old_seller = int(old["seller_id"] or 0)
            except (KeyError, IndexError, TypeError): old_seller = 0
            # undo buyer gain: remove old sqft from old buyer
            if old_buyer and old_sqft > 0:
                _slot_remove(conn, old_buyer, old_sqft)
            # undo seller loss: give the old sqft back to the old seller
            if old_seller and old_sqft > 0:
                _slot_add(conn, old_seller, old_sqft)

        # ── Enforce the 2-property limit on the buyer, then apply ────────────
        # (buyer 0 = new construction with no recorded owner, or unknown resident)
        if buyer and new_sqft > 0:
            ok, msg = _slot_add(conn, buyer, new_sqft)
            if not ok:
                # roll back any reversal we just did so the edit is atomic
                conn.rollback(); conn.close()
                return jsonify({"error": msg}), 400
        # seller side: clear the matching slot (blank seller = new construction)
        if seller and new_sqft > 0:
            _slot_remove(conn, seller, new_sqft)

        # ── Write the transaction row ────────────────────────────────────────
        # Make sure the seller_id column exists (older DBs won't have it).
        try:
            cols_now = [c[1] for c in conn.execute("PRAGMA table_info(properties)").fetchall()]
            if "seller_id" not in cols_now:
                conn.execute("ALTER TABLE properties ADD COLUMN seller_id INTEGER DEFAULT 0")
        except Exception as _ce: print(f"[WARN] seller_id column: {_ce}")
        fields["seller_id"] = seller

        if row_id:
            sets = ", ".join(f"{k}=?" for k in fields)
            conn.execute(f"UPDATE properties SET {sets} WHERE id=?",
                        list(fields.values()) + [int(row_id)])
        else:
            cols = ", ".join(fields.keys())
            placeholders = ", ".join(["?"] * len(fields))
            cursor = conn.execute(f"INSERT INTO properties ({cols}) VALUES ({placeholders})",
                                  list(fields.values()))
            row_id = cursor.lastrowid
        conn.commit(); conn.close()
        # Audit log
        if auth.get("role","") == "Hexarchy":
            try:
                caller_info = _get_lookup_resident(res_id)
                caller_name = caller_info["name"] if caller_info else f"Res#{res_id}"
                addr = str(prop.get("address","") or prop.get("property_num","") or f"Row {row_id}")
                txn  = str(prop.get("transaction","edit"))
                owner_id = prop.get("owner_id")
                hex_audit_log(res_id, caller_name, f"Property {txn.title()}",
                              int(owner_id) if owner_id else None,
                              addr, "property", "(previous)" if prop.get("row") else "(new)",
                              f"Sqft:{prop.get('sqft','?')} Amt:{prop.get('amount_k','?')}K")
            except Exception as ae: print(f"[AUDIT WARN] {ae}")
        # Keep the property registry in step: a sale hands the lot to its new
        # owner, and a lot that isn't on the registry yet gets added.
        try:
            _registry_upsert(fields["property_num"], fields["sqft"],
                             fields["address"], fields["owner_id"])
        except Exception as re_: print(f"[REGISTRY WARN] {re_}")
        return jsonify({"success": True, "row": row_id,
                        "transaction": fields["trans_id"]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ── Property registry (properties.db) ─────────────────────────────────────────

def _property_auth_from_request(data, need_edit=False):
    """Shared auth for the registry endpoints. Returns (auth, error_response)."""
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return None, (jsonify({"error": "Invalid ID"}), 400)
    auth = _check_property_auth(res_id, pw_raw)
    if not auth["authorized"]: return None, (jsonify({"error": auth["error"]}), 403)
    if need_edit and not auth["can_edit"]:
        return None, (jsonify({"error": "Only the Hexarchy and Auditors can edit property records."}), 403)
    auth["res_id"] = res_id
    return auth, None

def _owner_name_map():
    return {r["res_num"]: (str(r.get("first_name","") or "") + " " + str(r.get("last_name","") or "")).strip()
            for r in _get_all_active_residents()}

@app.route("/api/property/next-transaction", methods=["POST"])
def property_next_transaction():
    """The next sequential transaction number, for the Add Transaction form."""
    data = request.get_json(force=True)
    auth, err = _property_auth_from_request(data)
    if err: return err
    return jsonify({"transaction": _next_transaction_id()})

@app.route("/api/property/lookup", methods=["POST"])
def property_lookup():
    """Autofill: given a property number such as 'P10', return that lot's
    square footage, address and current owner."""
    data = request.get_json(force=True)
    auth, err = _property_auth_from_request(data)
    if err: return err
    key = _prop_key(data.get("property_num", ""))
    if not key: return jsonify({"found": False})
    conn = _init_properties_db()
    try:
        row = conn.execute("SELECT * FROM properties WHERE property_key=?", (key,)).fetchone()
    finally:
        conn.close()
    if not row: return jsonify({"found": False})
    names = _owner_name_map()
    return jsonify({"found": True, "property": {
        "id": row["id"], "property_num": row["property_num"],
        "sqft": row["sqft"], "address": row["address"],
        "owner_res": row["owner_res"],
        "owner_name": names.get(row["owner_res"], ""),
    }})

@app.route("/api/property/resident-lookup/<int:res_id>", methods=["GET"])
def property_resident_lookup(res_id):
    """Name for an owner resident number, shown beside the owner field."""
    info = _get_lookup_resident(res_id)
    if not info: return jsonify({"error": "Not found"}), 404
    return jsonify({"resId": res_id, "name": info["name"]})

@app.route("/api/property/properties", methods=["POST"])
def property_registry_list():
    """Every lot on the registry, newest transaction count included."""
    data = request.get_json(force=True)
    auth, err = _property_auth_from_request(data)
    if err: return err
    conn = _init_properties_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM properties ORDER BY CAST(property_key AS INTEGER), property_key").fetchall()]
    finally:
        conn.close()
    # How many ledger transactions touch each lot
    counts = {}
    rc = _res_db()
    if rc:
        try:
            for r in rc.execute("SELECT property_num, COUNT(*) c FROM properties GROUP BY property_num").fetchall():
                counts[_prop_key(r[0])] = counts.get(_prop_key(r[0]), 0) + int(r[1] or 0)
        except Exception: pass
        rc.close()
    names = _owner_name_map()
    out = []
    for r in rows:
        out.append({
            "id": r["id"], "property_num": r["property_num"],
            "sqft": r["sqft"], "address": r["address"],
            "owner_res": r["owner_res"],
            "owner_name": names.get(r["owner_res"], ""),
            "notes": r.get("notes", ""),
            "transactions": counts.get(r["property_key"], 0),
        })
    return jsonify({"properties": out, "can_edit": auth["can_edit"], "role": auth["role"]})

@app.route("/api/property/property-save", methods=["POST"])
def property_registry_save():
    """Add a new lot, or edit an existing one."""
    data = request.get_json(force=True)
    auth, err = _property_auth_from_request(data, need_edit=True)
    if err: return err
    p = data.get("property", {})
    num = str(p.get("property_num", "") or "").strip()
    key = _prop_key(num)
    if not key: return jsonify({"error": "A property number is required."}), 400
    try:    sqft = int(float(p.get("sqft", 0) or 0))
    except: return jsonify({"error": "Square feet must be a number."}), 400
    address = str(p.get("address", "") or "").strip()
    try:    owner = int(float(p.get("owner_res", 0) or 0))
    except: return jsonify({"error": "Owner resident # must be a number."}), 400
    notes = str(p.get("notes", "") or "").strip()
    row_id = p.get("id")
    conn = _init_properties_db()
    try:
        clash = conn.execute("SELECT id FROM properties WHERE property_key=?", (key,)).fetchone()
        if clash and (not row_id or int(clash["id"]) != int(row_id)):
            return jsonify({"error": f"Property {num} already exists on the registry."}), 400
        if row_id:
            conn.execute("""UPDATE properties SET property_num=?, property_key=?, sqft=?,
                            address=?, owner_res=?, notes=?, updated_at=datetime('now')
                            WHERE id=?""",
                         (num, key, sqft, address, owner, notes, int(row_id)))
        else:
            cur = conn.execute("""INSERT INTO properties
                                  (property_num, property_key, sqft, address, owner_res, notes)
                                  VALUES (?,?,?,?,?,?)""",
                               (num, key, sqft, address, owner, notes))
            row_id = cur.lastrowid
        conn.commit()
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()
    if auth.get("role", "") == "Hexarchy":
        try:
            info = _get_lookup_resident(auth["res_id"])
            hex_audit_log(auth["res_id"], info["name"] if info else f"Res#{auth['res_id']}",
                          "Property Registry", owner or None, address or num, "property",
                          "(existing)" if p.get("id") else "(new)",
                          f"{num} — {sqft} sqft — owner Res#{owner}")
        except Exception as ae: print(f"[AUDIT WARN] {ae}")
    return jsonify({"success": True, "id": row_id})

@app.route("/api/property/property-delete", methods=["POST"])
def property_registry_delete():
    """Remove a lot from the registry. Transactions in the ledger are untouched."""
    data = request.get_json(force=True)
    auth, err = _property_auth_from_request(data, need_edit=True)
    if err: return err
    row_id = data.get("id")
    if not row_id: return jsonify({"error": "Missing property id"}), 400
    conn = _init_properties_db()
    try:
        conn.execute("DELETE FROM properties WHERE id=?", (int(row_id),))
        conn.commit()
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()
    return jsonify({"success": True})

# ── Property analytics (Data tab) ─────────────────────────────────────────────

# Human-friendly labels for the short use-type codes stored in the ledger.
_USE_LABELS = {
    "res": "Residential", "com": "Commercial", "indus": "Industrial",
    "church": "Church", "public": "Public", "charity": "Charity",
    "school": "School", "gov": "Government", "": "Unspecified",
}
def _use_label(code):
    c = str(code or "").strip()
    return _USE_LABELS.get(c.lower(), c or "Unspecified")

def _parse_trans_date(raw):
    """Normalise a transaction date to a datetime. Handles Excel serial numbers
    (e.g. '45375'), ISO strings, and common slash formats. Returns None if
    unparseable."""
    s = str(raw or "").strip()
    if not s: return None
    # Excel serial (all digits, plausibly a date serial)
    if s.isdigit() and len(s) <= 6:
        try:
            from openpyxl.utils.datetime import from_excel
            d = from_excel(int(s))
            if d: return d
        except Exception: pass
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m/%d/%y", "%d/%m/%Y"):
        try:
            from datetime import datetime as _dt
            return _dt.strptime(s[:10], fmt)
        except Exception: continue
    return None

@app.route("/api/property/analytics", methods=["POST"])
def property_analytics():
    """Everything the Data tab needs for a date range: headline averages,
    a use-case breakdown (by value and by sq-ft) for the pie, and per-month
    series for the line chart. `range` is one of 3m, 1y, 5y, all."""
    data = request.get_json(force=True)
    auth, err = _property_auth_from_request(data)
    if err: return err

    rng = str(data.get("range", "all")).lower()
    from datetime import datetime, timedelta
    now = datetime.now()
    cutoff = None
    if   rng == "3m": cutoff = now - timedelta(days=91)
    elif rng == "1y": cutoff = now - timedelta(days=365)
    elif rng == "5y": cutoff = now - timedelta(days=365*5)
    # "all" leaves cutoff None

    conn = _res_db()
    if not conn: return jsonify({"error": "Database unavailable"}), 500
    try:
        rows = conn.execute(
            "SELECT sqft, amount_k, date_sold, use_type FROM properties "
            "WHERE amount_k>0 AND sqft>0 AND date_sold IS NOT NULL AND date_sold<>''"
        ).fetchall()
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

    txns = []
    for r in rows:
        d = _parse_trans_date(r["date_sold"])
        if not d: continue
        if cutoff and d < cutoff: continue
        usd  = float(r["amount_k"]) * 1000.0   # amount_k is in thousands
        sqft = float(r["sqft"])
        if sqft <= 0: continue
        txns.append({
            "date": d, "month": d.strftime("%Y-%m"),
            "usd": usd, "sqft": sqft, "use": _use_label(r["use_type"]),
        })

    n = len(txns)
    total_usd  = sum(t["usd"]  for t in txns)
    total_sqft = sum(t["sqft"] for t in txns)
    meta = {
        "count":          n,
        "avgAmount":      round(total_usd / n, 2) if n else 0,
        "avgSqft":        round(total_sqft / n, 1) if n else 0,
        "avgPricePerSqft": round(total_usd / total_sqft, 2) if total_sqft else 0,
        "totalValue":     round(total_usd, 2),
    }

    # Pie: per-use totals, both by value and by sq-ft
    by_use = {}
    for t in txns:
        u = by_use.setdefault(t["use"], {"value": 0.0, "sqft": 0.0, "count": 0})
        u["value"] += t["usd"]; u["sqft"] += t["sqft"]; u["count"] += 1
    pie = [{"use": u, "value": round(v["value"], 2), "sqft": round(v["sqft"], 1),
            "count": v["count"]} for u, v in by_use.items()]
    pie.sort(key=lambda x: -x["value"])

    # Line chart: bucket by month (transaction dates converge to nearest month).
    # For each month: avg $/sqft, cumulative total Ark value, and per-category count.
    uses = sorted(by_use.keys())
    months = sorted(set(t["month"] for t in txns))
    per_month = {}
    for t in txns:
        m = per_month.setdefault(t["month"], {"usd": 0.0, "sqft": 0.0, "count": 0,
                                              "byUse": {u: 0 for u in uses}})
        m["usd"] += t["usd"]; m["sqft"] += t["sqft"]; m["count"] += 1
        m["byUse"][t["use"]] += 1
    series = []
    running_value = 0.0
    for m in months:
        b = per_month[m]
        running_value += b["usd"]
        series.append({
            "month": m,
            "avgPricePerSqft": round(b["usd"] / b["sqft"], 2) if b["sqft"] else 0,
            "totalValue": round(running_value, 2),   # cumulative Ark value over time
            "byUse": b["byUse"],
        })

    return jsonify({
        "range": rng, "meta": meta, "pie": pie,
        "line": {"months": months, "uses": uses, "series": series},
    })

# ══════════════════════════════════════════════════════════════════════════════
# DATABASE CHANGES (CHANGELOG)
# ══════════════════════════════════════════════════════════════════════════════

def _check_changelog_auth(res_id, pw_raw):
    """Check changelog access. Uses SQLite."""
    if not _auth_resident(res_id, pw_raw):
        return {"authorized": False, "can_revert": False, "role": "", "error": "Auth failed"}
    _gc = _res_db(); _groles = []
    if _gc:
        try:
            for _gr in _gc.execute("SELECT active, hexarchy, position FROM gov_employees WHERE res_num=?", (int(res_id),)).fetchall():
                if str(_gr[0] or "").strip().lower() in ("yes","y","true","1"): _groles.append(str(_gr[2] or "").lower())
            _gc.close()
        except: _gc.close()
    is_hex = any("hexarchy" in p for p in _groles) or _is_hexarchy_only(res_id, pw_raw)
    is_judge = any("judge" in p for p in _groles)
    is_dep   = any("deputy" in p for p in _groles)
    is_aud   = any("auditor" in p for p in _groles)
    if not (is_hex or is_judge or is_dep or is_aud):
        return {"authorized": False, "can_revert": False, "role": "", "error": "Only Hexarchy, Judges, Deputies and Auditors can view database changes."}
    role = "Hexarchy" if is_hex else ("Judge" if is_judge else ("Deputy" if is_dep else "Auditor"))
    can_revert = is_hex or is_judge
    return {"authorized": True, "can_revert": can_revert, "role": role, "error": ""}

@app.route("/database-changes")
def database_changes_page():
    return Response(open(os.path.join(BASE_DIR,"templates","database_changes.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/changelog/auth-check", methods=["POST"])
def changelog_auth_check():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    if not res_id or not pw_raw: return jsonify({"authorized": False, "error": "Missing credentials"}), 400
    try: res_id = int(res_id)
    except: return jsonify({"authorized": False, "error": "Invalid ID"}), 400
    return jsonify(_check_changelog_auth(res_id, pw_raw))

@app.route("/api/changelog/list", methods=["POST"])
def changelog_list():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_changelog_auth(res_id, pw_raw)
    if not auth["authorized"]: return jsonify({"error": auth["error"]}), 403
    conn = _init_changelog_db()
    changes = [dict(r) for r in conn.execute("SELECT * FROM changes ORDER BY id DESC").fetchall()]
    conn.close()
    return jsonify({"changes": changes, "can_revert": auth["can_revert"], "role": auth["role"]})

@app.route("/api/changelog/revert", methods=["POST"])
def changelog_revert():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password", "")).strip()
    change_id = data.get("change_id")
    try: res_id = int(res_id)
    except: return jsonify({"error": "Invalid ID"}), 400
    auth = _check_changelog_auth(res_id, pw_raw)
    if not auth["can_revert"]:
        return jsonify({"error": "Only the Hexarchy and Judges can revert changes."}), 403
    if not change_id: return jsonify({"error": "Missing change_id"}), 400
    conn = _init_changelog_db()
    change = conn.execute("SELECT * FROM changes WHERE id=?", (change_id,)).fetchone()
    if not change: conn.close(); return jsonify({"error": "Change not found"}), 404
    ch = dict(change)
    if ch["reverted"]: conn.close(); return jsonify({"error": "Already reverted"}), 400
    # Attempt to revert the field in the spreadsheet
    field = ch["field"]
    target_id = ch["target_id"]
    old_val_str = ch["old_val"]
    if field in ("password",):
        conn.close()
        return jsonify({"error": "Cannot revert password/PIN changes."}), 400
    try:
        wb = openpyxl.load_workbook(EXCEL_FILE)
        ws = wb[RES_SHEET]
        reverted = False
        for row in ws.iter_rows(min_row=2):
            dr = row[COL["res_num"]-1].value
            if not isinstance(dr, (int, float)) or int(dr) != target_id: continue
            if field not in COL: conn.close(); return jsonify({"error": f"Field '{field}' not found"}), 400
            cell = ws.cell(row=row[0].row, column=COL[field])
            current_val = cell.value
            # Parse old value back
            if old_val_str == "(blank)":
                cell.value = None
            else:
                # Try numeric
                try: cell.value = int(old_val_str)
                except:
                    try: cell.value = float(old_val_str)
                    except: cell.value = old_val_str
            wb.save(EXCEL_FILE)
            reverted = True
            # Log the revert as a new change
            _log_change(target_id=target_id, target_name=ch["target_name"],
                        editor_id=res_id, field=field,
                        old_val=str(current_val) if current_val is not None else "(blank)",
                        new_val=old_val_str,
                        category="REVERT: " + ch["category"], reason=f"Reverted change #{change_id}")
            break
        if not reverted:
            conn.close(); return jsonify({"error": "Target resident not found in database"}), 404
    except Exception as e:
        conn.close(); return jsonify({"error": str(e)}), 500
    # Mark original change as reverted
    conn.execute("UPDATE changes SET reverted=1, reverted_by=?, reverted_at=datetime('now','localtime') WHERE id=?",
                 (res_id, change_id))
    conn.commit(); conn.close()
    return jsonify({"success": True})

# ══════════════════════════════════════════════════════════════════════════════
# SEED EXAMPLE CORPORATIONS
# ══════════════════════════════════════════════════════════════════════════════

def _seed_example_corps():
    """Seed 3 example corporations if the DB is empty."""
    conn = _init_synd_db()
    c = conn.cursor()
    count = c.execute("SELECT COUNT(*) FROM corporations").fetchone()[0]
    if count == 0:
        corps = [
            (1, hash_pin("ark123"), "Arkadia Farms Co-op", "Farming", 30, 30, 40, 4500.00, 2),
            (2, hash_pin("steel456"), "Ironforge Foundry", "Metal Foundry", 50, 40, 10, 12000.00, 21),
            (3, hash_pin("learn789"), "Lighthouse Academy", "School", 10, 30, 60, 3200.00, 22),
        ]
        for (cid, pw, name, ctype, coin, mind, hand, profit, ceo) in corps:
            c.execute("""INSERT INTO corporations (corp_id, password, name, corp_type,
                         coin_pct, mind_pct, hand_pct, est_monthly_profit, ceo_res_id)
                         VALUES (?,?,?,?,?,?,?,?,?)""", (cid, pw, name, ctype, coin, mind, hand, profit, ceo))
            c.execute("""INSERT INTO corp_members (corp_id, res_id, coin_amount, mind_amount, hand_amount, is_ceo, role)
                         VALUES (?,?,?,?,?,1,'ceo')""", (cid, ceo, 0, 0, 0))
        # Add some members to corp 1
        c.execute("INSERT INTO corp_members (corp_id, res_id, coin_amount, mind_amount, hand_amount, is_ceo, role) VALUES (1,4, 100,50,200, 0,'member')")
        c.execute("INSERT INTO corp_members (corp_id, res_id, coin_amount, mind_amount, hand_amount, is_ceo, role) VALUES (1,8, 50,0,300, 0,'hand_manager')")
        # Add members to corp 2
        c.execute("INSERT INTO corp_members (corp_id, res_id, coin_amount, mind_amount, hand_amount, is_ceo, role) VALUES (2,6, 500,200,0, 0,'coin_manager')")
        c.execute("INSERT INTO corp_members (corp_id, res_id, coin_amount, mind_amount, hand_amount, is_ceo, role) VALUES (2,9, 200,300,50, 0,'member')")
        c.execute("INSERT INTO corp_members (corp_id, res_id, coin_amount, mind_amount, hand_amount, is_ceo, role) VALUES (2,14, 0,100,100, 0,'member')")
        # Add members to corp 3
        c.execute("INSERT INTO corp_members (corp_id, res_id, coin_amount, mind_amount, hand_amount, is_ceo, role) VALUES (3,10, 0,200,100, 0,'member')")
        c.execute("INSERT INTO corp_members (corp_id, res_id, coin_amount, mind_amount, hand_amount, is_ceo, role) VALUES (3,5, 50,150,250, 0,'member')")
        conn.commit()
    conn.close()

# ══════════════════════════════════════════════════════════════════════════════
# HEX CHESS — 3-Player Multiplayer
# ══════════════════════════════════════════════════════════════════════════════

def _init_chess_db():
    db_path = os.path.join(BASE_DIR, "hex_chess.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS chess_ratings (
            res_id INTEGER PRIMARY KEY,
            rating INTEGER NOT NULL DEFAULT 1000,
            wins INTEGER NOT NULL DEFAULT 0,
            losses INTEGER NOT NULL DEFAULT 0,
            games_played INTEGER NOT NULL DEFAULT 0,
            res_name TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS chess_games (
            game_id INTEGER PRIMARY KEY AUTOINCREMENT,
            status TEXT NOT NULL DEFAULT 'waiting',
            player0_res INTEGER, player0_name TEXT DEFAULT '',
            player1_res INTEGER, player1_name TEXT DEFAULT '',
            player2_res INTEGER, player2_name TEXT DEFAULT '',
            board_json TEXT NOT NULL DEFAULT '{}',
            turn INTEGER NOT NULL DEFAULT 0,
            caps_json TEXT NOT NULL DEFAULT '[[],[],[]]',
            dead_json TEXT NOT NULL DEFAULT '[false,false,false]',
            game_over INTEGER NOT NULL DEFAULT 0,
            winner INTEGER DEFAULT NULL,
            promo_json TEXT DEFAULT '',
            move_num INTEGER NOT NULL DEFAULT 0,
            last_json TEXT DEFAULT '',
            log_json TEXT NOT NULL DEFAULT '[]',
            last_activity TEXT DEFAULT (datetime('now')),
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS chess_lobby (
            res_id INTEGER PRIMARY KEY,
            res_name TEXT NOT NULL DEFAULT '',
            rating INTEGER NOT NULL DEFAULT 1000,
            joined_at TEXT DEFAULT (datetime('now'))
        );
    """)
    conn.commit()
    return conn

def _get_chess_db():
    db_path = os.path.join(BASE_DIR, "hex_chess.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn

def _chess_auth(data):
    """Chess auth — returns (res_id, name) tuple, 'immigration_required' string, or (None, None)."""
    res_id = data.get("residentId") or data.get("res_id")
    pw_raw = str(data.get("password","")).strip()
    r = _auth_resident(res_id, pw_raw)
    if not r: return None, None
    if not r.get("immigration_approved"): return "immigration_required"
    name = f"{r.get('first_name','')} {r.get('last_name','')}".strip()
    return int(r["res_num"]), name

def _elo_update(r_winner, r_loser, k=32):
    """Standard ELO update. Returns (new_winner, new_loser)."""
    ew = 1.0 / (1+10**((r_loser-r_winner)/400))
    el = 1.0 / (1+10**((r_winner-r_loser)/400))
    return (round(r_winner + k*(1-ew)), round(r_loser + k*(0-el)))

def _chess_init_board():
    """Build the initial board state as a dict {q,r: {piece, player, moved}}."""
    RAD = 5
    def ok(q,r):
        s=-q-r; return max(abs(q),abs(r),abs(s))<=RAD
    RED_SETUP = [
        {"q":-5,"r":5,"p":"K"},{"q":-5,"r":4,"p":"R"},{"q":-4,"r":5,"p":"R"},
        {"q":-5,"r":3,"p":"N"},{"q":-4,"r":4,"p":"Q"},{"q":-3,"r":5,"p":"N"},
        {"q":-4,"r":3,"p":"B"},{"q":-3,"r":4,"p":"B"},
        {"q":-3,"r":3,"p":"P"},{"q":-2,"r":3,"p":"P"},{"q":-1,"r":3,"p":"P"},
        {"q":-5,"r":2,"p":"P"},{"q":-4,"r":2,"p":"P"},{"q":-3,"r":2,"p":"B"},{"q":-2,"r":2,"p":"P"},{"q":-1,"r":2,"p":"P"},
    ]
    def rot120(q,r):
        s=-q-r; return (s,q)
    def rot240(q,r):
        s=-q-r; return (r,s)
    board = {}
    setups = [
        RED_SETUP,
        [{"q":rot120(s["q"],s["r"])[0],"r":rot120(s["q"],s["r"])[1],"p":s["p"]} for s in RED_SETUP],
        [{"q":rot240(s["q"],s["r"])[0],"r":rot240(s["q"],s["r"])[1],"p":s["p"]} for s in RED_SETUP],
    ]
    for pi in range(3):
        for s in setups[pi]:
            if not ok(s["q"],s["r"]): continue
            k = f'{s["q"]},{s["r"]}'
            if k not in board:
                board[k] = {"piece":s["p"],"player":pi,"moved":False}
    return board

@app.route("/hex-chess")
def hex_chess_page():
    return Response(open(os.path.join(BASE_DIR,"templates","hex_chess.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/chess/ensure-rating", methods=["POST"])
def chess_ensure_rating():
    """Ensure the player has a rating entry. Returns their rating."""
    data = request.get_json(force=True)
    auth = _chess_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, name = auth
    conn = _get_chess_db()
    row = conn.execute("SELECT * FROM chess_ratings WHERE res_id=?", (res_id,)).fetchone()
    if not row:
        conn.execute("INSERT INTO chess_ratings (res_id,rating,res_name) VALUES (?,1000,?)", (res_id,name))
        conn.commit()
        rating = 1000; wins = 0; losses = 0; gp = 0
    else:
        row = dict(row)
        rating = row["rating"]; wins = row["wins"]; losses = row["losses"]; gp = row["games_played"]
        if row["res_name"] != name:
            conn.execute("UPDATE chess_ratings SET res_name=? WHERE res_id=?", (name,res_id))
            conn.commit()
    # Also get leaderboard
    lb = [dict(r) for r in conn.execute("SELECT * FROM chess_ratings ORDER BY rating DESC LIMIT 20").fetchall()]
    conn.close()
    return jsonify({"rating":rating,"wins":wins,"losses":losses,"gamesPlayed":gp,"name":name,"leaderboard":lb})

@app.route("/api/chess/join-lobby", methods=["POST"])
def chess_join_lobby():
    """Join the matchmaking lobby. If 3 players are queued, create a game."""
    data = request.get_json(force=True)
    auth = _chess_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, name = auth
    conn = _get_chess_db()
    # Ensure rating exists
    row = conn.execute("SELECT rating FROM chess_ratings WHERE res_id=?", (res_id,)).fetchone()
    rating = dict(row)["rating"] if row else 1000
    if not row:
        conn.execute("INSERT INTO chess_ratings (res_id,rating,res_name) VALUES (?,1000,?)", (res_id,name))
        conn.commit()
    # Check if already in an active game
    active = conn.execute("""SELECT game_id FROM chess_games WHERE game_over=0 AND status='active'
                             AND (player0_res=? OR player1_res=? OR player2_res=?)""",
                          (res_id,res_id,res_id)).fetchone()
    if active:
        conn.close()
        return jsonify({"status":"in_game","gameId":dict(active)["game_id"]})
    # Clean stale lobby entries (>5 min old)
    conn.execute("DELETE FROM chess_lobby WHERE joined_at < datetime('now','-5 minutes')")
    conn.commit()
    # Add to lobby (upsert)
    conn.execute("INSERT OR REPLACE INTO chess_lobby (res_id,res_name,rating,joined_at) VALUES (?,?,?,datetime('now'))",
                 (res_id,name,rating))
    conn.commit()
    # Check if 3 players in lobby
    lobby = [dict(r) for r in conn.execute("SELECT * FROM chess_lobby ORDER BY joined_at ASC").fetchall()]
    if len(lobby) >= 3:
        p = lobby[:3]
        board = _chess_init_board()
        gid = conn.execute("""INSERT INTO chess_games (status,player0_res,player0_name,player1_res,player1_name,
                              player2_res,player2_name,board_json,log_json) VALUES ('active',?,?,?,?,?,?,?,?)""",
                           (p[0]["res_id"],p[0]["res_name"],p[1]["res_id"],p[1]["res_name"],
                            p[2]["res_id"],p[2]["res_name"],json.dumps(board),
                            json.dumps([f"Game started — {p[0]['res_name']} (Red) moves first."]))).lastrowid
        conn.commit()
        for pp in p:
            conn.execute("DELETE FROM chess_lobby WHERE res_id=?", (pp["res_id"],))
        conn.commit()
        conn.close()
        return jsonify({"status":"game_started","gameId":gid})
    conn.close()
    return jsonify({"status":"waiting","lobby":[{"res_id":l["res_id"],"name":l["res_name"],"rating":l["rating"]} for l in lobby],
                     "count":len(lobby)})

@app.route("/api/chess/leave-lobby", methods=["POST"])
def chess_leave_lobby():
    data = request.get_json(force=True)
    auth = _chess_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, _ = auth
    conn = _get_chess_db()
    conn.execute("DELETE FROM chess_lobby WHERE res_id=?", (res_id,))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/chess/lobby-status", methods=["POST"])
def chess_lobby_status():
    """Poll lobby status."""
    data = request.get_json(force=True)
    auth = _chess_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, name = auth
    conn = _get_chess_db()
    # Check if a game started with us
    active = conn.execute("""SELECT game_id FROM chess_games WHERE game_over=0 AND status='active'
                             AND (player0_res=? OR player1_res=? OR player2_res=?)""",
                          (res_id,res_id,res_id)).fetchone()
    if active:
        conn.close()
        return jsonify({"status":"game_started","gameId":dict(active)["game_id"]})
    lobby = [dict(r) for r in conn.execute("SELECT * FROM chess_lobby ORDER BY joined_at ASC").fetchall()]
    conn.close()
    in_lobby = any(l["res_id"]==res_id for l in lobby)
    return jsonify({"status":"waiting" if in_lobby else "not_in_lobby",
                     "lobby":[{"res_id":l["res_id"],"name":l["res_name"],"rating":l["rating"]} for l in lobby],
                     "count":len(lobby)})

@app.route("/api/chess/game-state", methods=["POST"])
def chess_game_state():
    """Get full game state for polling."""
    data = request.get_json(force=True)
    auth = _chess_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, _ = auth
    game_id = data.get("gameId")
    if not game_id: return jsonify({"error":"Missing gameId"}),400
    conn = _get_chess_db()
    g = conn.execute("SELECT * FROM chess_games WHERE game_id=?", (game_id,)).fetchone()
    if not g: conn.close(); return jsonify({"error":"Game not found"}),404
    g = dict(g)
    # Get ratings
    ratings = {}
    for i in range(3):
        rid = g[f"player{i}_res"]
        if rid:
            rr = conn.execute("SELECT rating FROM chess_ratings WHERE res_id=?", (rid,)).fetchone()
            ratings[rid] = dict(rr)["rating"] if rr else 1000
    conn.close()
    # Determine which player index this user is
    my_idx = -1
    for i in range(3):
        if g[f"player{i}_res"] == res_id: my_idx = i; break
    return jsonify({
        "gameId": g["game_id"], "status": g["status"],
        "players": [{"res_id":g[f"player{i}_res"],"name":g[f"player{i}_name"],"rating":ratings.get(g[f"player{i}_res"],1000)} for i in range(3)],
        "board": json.loads(g["board_json"]),
        "turn": g["turn"], "caps": json.loads(g["caps_json"]),
        "dead": json.loads(g["dead_json"]), "gameOver": bool(g["game_over"]),
        "winner": g["winner"], "promo": json.loads(g["promo_json"]) if g["promo_json"] else None,
        "moveNum": g["move_num"], "last": json.loads(g["last_json"]) if g["last_json"] else None,
        "log": json.loads(g["log_json"]), "myIndex": my_idx
    })

@app.route("/api/chess/move", methods=["POST"])
def chess_do_move():
    """Submit a move. Server validates and applies it."""
    data = request.get_json(force=True)
    auth = _chess_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, _ = auth
    game_id = data.get("gameId")
    fq,fr,tq,tr = data.get("fq"),data.get("fr"),data.get("tq"),data.get("tr")
    if game_id is None or fq is None: return jsonify({"error":"Missing params"}),400
    conn = _get_chess_db()
    g = conn.execute("SELECT * FROM chess_games WHERE game_id=?", (game_id,)).fetchone()
    if not g: conn.close(); return jsonify({"error":"Game not found"}),404
    g = dict(g)
    if g["game_over"]: conn.close(); return jsonify({"error":"Game is over"}),400
    # Check it's this player's turn
    my_idx = -1
    for i in range(3):
        if g[f"player{i}_res"] == res_id: my_idx = i; break
    if my_idx < 0: conn.close(); return jsonify({"error":"Not in this game"}),403
    if g["turn"] != my_idx: conn.close(); return jsonify({"error":"Not your turn"}),400
    # Load state and apply move server-side (trust client for valid moves in this version)
    board = json.loads(g["board_json"])
    caps = json.loads(g["caps_json"])
    dead = json.loads(g["dead_json"])
    log = json.loads(g["log_json"])
    turn = g["turn"]; mnum = g["move_num"]
    PL_NAMES = [g["player0_name"],g["player1_name"],g["player2_name"]]
    SYM = {"K":"♚","Q":"♛","R":"♜","B":"♝","N":"♞","P":"♟"}
    fk = f"{fq},{fr}"; tk = f"{tq},{tr}"
    pc = board.get(fk)
    if not pc: conn.close(); return jsonify({"error":"No piece at source"}),400
    if pc["player"] != my_idx: conn.close(); return jsonify({"error":"Not your piece"}),400
    tgt = board.get(tk)
    if tgt:
        caps[pc["player"]].append(tgt)
        if tgt["piece"]=="K":
            dead[tgt["player"]] = True
            to_del = [k for k in board if board[k]["player"]==tgt["player"]]
            for k in to_del: del board[k]
            log.append(f"💀 {PL_NAMES[pc['player']]} captured {PL_NAMES[tgt['player']]}'s King!")
        else:
            log.append(f"{PL_NAMES[pc['player']]}: {SYM[pc['piece']]}×{SYM[tgt['piece']]}")
    else:
        log.append(f"{PL_NAMES[pc['player']]}: {SYM[pc['piece']]} moved")
    board[tk] = {**pc, "moved":True}
    if fk in board: del board[fk]
    mnum += 1
    last = {"fq":fq,"fr":fr,"tq":tq,"tr":tr}
    # Check for pawn promotion
    PCFG_PROMO = [lambda q,r: q>=3, lambda q,r: r>=3, lambda q,r: q<=-3]
    promo_json = ""
    if pc["piece"]=="P" and PCFG_PROMO[pc["player"]](tq,tr):
        promo_json = json.dumps({"q":tq,"r":tr,"player":pc["player"]})
        # Don't advance turn yet — wait for promotion
        conn.execute("""UPDATE chess_games SET board_json=?,turn=?,caps_json=?,dead_json=?,
                        move_num=?,last_json=?,log_json=?,promo_json=?,last_activity=datetime('now') WHERE game_id=?""",
                     (json.dumps(board),turn,json.dumps(caps),json.dumps(dead),
                      mnum,json.dumps(last),json.dumps(log),promo_json,game_id))
        conn.commit(); conn.close()
        return jsonify({"success":True,"needsPromo":True})
    # Check win
    alive = [i for i in range(3) if not dead[i]]
    game_over = len(alive)<=1
    winner = None
    if game_over and alive:
        winner = alive[0]
        log.append(f"🏆 {PL_NAMES[winner]} WINS THE GAME!")
    # Advance turn
    next_turn = turn
    if not game_over:
        for _ in range(3):
            next_turn = (next_turn+1)%3
            if not dead[next_turn]: break
    conn.execute("""UPDATE chess_games SET board_json=?,turn=?,caps_json=?,dead_json=?,
                    game_over=?,winner=?,move_num=?,last_json=?,log_json=?,promo_json='',
                    last_activity=datetime('now') WHERE game_id=?""",
                 (json.dumps(board),next_turn,json.dumps(caps),json.dumps(dead),
                  1 if game_over else 0, winner, mnum,json.dumps(last),json.dumps(log),game_id))
    conn.commit()
    # Update ratings if game over
    if game_over and winner is not None:
        _chess_update_ratings(conn, g, dead, winner)
    conn.close()
    return jsonify({"success":True,"gameOver":game_over,"winner":winner})

@app.route("/api/chess/promote", methods=["POST"])
def chess_promote():
    """Promote a pawn."""
    data = request.get_json(force=True)
    auth = _chess_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, _ = auth
    game_id = data.get("gameId"); piece_type = data.get("pieceType","Q")
    if piece_type not in ("Q","R","B","N"): return jsonify({"error":"Invalid promotion"}),400
    conn = _get_chess_db()
    g = dict(conn.execute("SELECT * FROM chess_games WHERE game_id=?", (game_id,)).fetchone())
    if not g["promo_json"]: conn.close(); return jsonify({"error":"No pending promotion"}),400
    promo = json.loads(g["promo_json"])
    board = json.loads(g["board_json"])
    dead = json.loads(g["dead_json"])
    log = json.loads(g["log_json"])
    caps = json.loads(g["caps_json"])
    SYM = {"K":"♚","Q":"♛","R":"♜","B":"♝","N":"♞","P":"♟"}
    PL_NAMES = [g["player0_name"],g["player1_name"],g["player2_name"]]
    pk = f'{promo["q"]},{promo["r"]}'
    board[pk] = {"piece":piece_type,"player":promo["player"],"moved":True}
    log.append(f"{PL_NAMES[promo['player']]}: ♟ → {SYM[piece_type]}")
    # Check win after promotion
    alive = [i for i in range(3) if not dead[i]]
    game_over = len(alive)<=1
    winner = None
    if game_over and alive:
        winner = alive[0]
        log.append(f"🏆 {PL_NAMES[winner]} WINS THE GAME!")
    next_turn = g["turn"]
    if not game_over:
        for _ in range(3):
            next_turn = (next_turn+1)%3
            if not dead[next_turn]: break
    conn.execute("""UPDATE chess_games SET board_json=?,turn=?,caps_json=?,dead_json=?,
                    game_over=?,winner=?,log_json=?,promo_json='',last_activity=datetime('now') WHERE game_id=?""",
                 (json.dumps(board),next_turn,json.dumps(caps),json.dumps(dead),
                  1 if game_over else 0,winner,json.dumps(log),game_id))
    conn.commit()
    if game_over and winner is not None:
        _chess_update_ratings(conn, g, dead, winner)
    conn.close()
    return jsonify({"success":True})

@app.route("/api/chess/resign", methods=["POST"])
def chess_resign():
    """Resign from the game (eliminates self)."""
    data = request.get_json(force=True)
    auth = _chess_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, _ = auth
    game_id = data.get("gameId")
    conn = _get_chess_db()
    g = dict(conn.execute("SELECT * FROM chess_games WHERE game_id=?", (game_id,)).fetchone())
    if g["game_over"]: conn.close(); return jsonify({"error":"Game is over"}),400
    my_idx = -1
    for i in range(3):
        if g[f"player{i}_res"]==res_id: my_idx=i; break
    if my_idx<0: conn.close(); return jsonify({"error":"Not in game"}),403
    board = json.loads(g["board_json"])
    dead = json.loads(g["dead_json"])
    log = json.loads(g["log_json"])
    caps = json.loads(g["caps_json"])
    PL_NAMES = [g["player0_name"],g["player1_name"],g["player2_name"]]
    dead[my_idx] = True
    to_del = [k for k in board if board[k]["player"]==my_idx]
    for k in to_del: del board[k]
    log.append(f"🏳️ {PL_NAMES[my_idx]} resigned!")
    alive = [i for i in range(3) if not dead[i]]
    game_over = len(alive)<=1; winner = None
    if game_over and alive:
        winner = alive[0]
        log.append(f"🏆 {PL_NAMES[winner]} WINS THE GAME!")
    next_turn = g["turn"]
    if next_turn == my_idx and not game_over:
        for _ in range(3):
            next_turn = (next_turn+1)%3
            if not dead[next_turn]: break
    conn.execute("""UPDATE chess_games SET board_json=?,turn=?,caps_json=?,dead_json=?,
                    game_over=?,winner=?,log_json=?,promo_json='',last_activity=datetime('now') WHERE game_id=?""",
                 (json.dumps(board),next_turn,json.dumps(caps),json.dumps(dead),
                  1 if game_over else 0,winner,json.dumps(log),game_id))
    conn.commit()
    if game_over and winner is not None:
        _chess_update_ratings(conn, g, dead, winner)
    conn.close()
    return jsonify({"success":True})

@app.route("/api/chess/leaderboard", methods=["POST"])
def chess_leaderboard():
    conn = _get_chess_db()
    lb = [dict(r) for r in conn.execute("SELECT * FROM chess_ratings ORDER BY rating DESC LIMIT 20").fetchall()]
    conn.close()
    return jsonify({"leaderboard":lb})

def _chess_update_ratings(conn, game, dead, winner):
    """Update ELO ratings. Winner gains vs each loser."""
    losers = [i for i in range(3) if i!=winner]
    w_rid = game[f"player{winner}_res"]
    wr = conn.execute("SELECT rating FROM chess_ratings WHERE res_id=?", (w_rid,)).fetchone()
    w_rating = dict(wr)["rating"] if wr else 1000
    for li in losers:
        l_rid = game[f"player{li}_res"]
        lr = conn.execute("SELECT rating FROM chess_ratings WHERE res_id=?", (l_rid,)).fetchone()
        l_rating = dict(lr)["rating"] if lr else 1000
        new_w, new_l = _elo_update(w_rating, l_rating, k=24)
        w_rating = new_w  # cumulative for winner
        conn.execute("UPDATE chess_ratings SET rating=?, losses=losses+1, games_played=games_played+1 WHERE res_id=?",
                     (new_l, l_rid))
    conn.execute("UPDATE chess_ratings SET rating=?, wins=wins+1, games_played=games_played+1 WHERE res_id=?",
                 (w_rating, w_rid))
    conn.commit()

# ══════════════════════════════════════════════════════════════════════════════
# NOTIFICATION SYSTEM
# ══════════════════════════════════════════════════════════════════════════════

NOTIF_IMG_DIR = os.path.join(BULK_DATA, "Notification_Images")
os.makedirs(NOTIF_IMG_DIR, exist_ok=True)

def _init_notif_db():
    db_path = os.path.join(BASE_DIR, "notifications.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS notifications (
            notif_id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            images TEXT NOT NULL DEFAULT '',
            is_active INTEGER NOT NULL DEFAULT 0,
            created_by INTEGER,
            created_by_name TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now'))
        );
    """)
    conn.commit()
    return conn

def _get_notif_db():
    db_path = os.path.join(BASE_DIR, "notifications.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn

@app.route("/api/notifications/active", methods=["POST"])
def notif_get_active():
    """Get the currently active notification (if any)."""
    conn = _get_notif_db()
    row = conn.execute("SELECT * FROM notifications WHERE is_active=1 ORDER BY notif_id DESC LIMIT 1").fetchone()
    conn.close()
    if row:
        return jsonify({"has_active": True, "notification": dict(row)})
    return jsonify({"has_active": False})

@app.route("/api/notifications/history", methods=["POST"])
def notif_history():
    """Get all notifications (history)."""
    conn = _get_notif_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM notifications ORDER BY notif_id DESC").fetchall()]
    conn.close()
    return jsonify({"notifications": rows})

@app.route("/api/notifications/create", methods=["POST"])
def notif_create():
    """Create a notification. Only Hexarchy."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    if not res_id or not pw_raw: return jsonify({"error":"Missing credentials"}),400
    try: res_id = int(res_id)
    except: return jsonify({"error":"Invalid ID"}),400
    # Auth + hexarchy check
    _r = _auth_resident(res_id, pw_raw)
    if not _r: return jsonify({"error":"Auth failed"}), 401
    is_hex = _is_hexarchy_only(res_id, pw_raw)
    if not is_hex: return jsonify({"error":"Only Hexarchy members can create notifications."}),403
    caller_name = f"{_r.get('first_name','')} {_r.get('last_name','')}".strip() or f"Res#{res_id}"
    title = str(data.get("title","")).strip()[:100]
    desc = str(data.get("description","")).strip()[:300]
    images = str(data.get("images","")).strip()
    if not title: return jsonify({"error":"Title is required."}),400
    set_active = data.get("setActive", True)
    conn = _get_notif_db()
    if set_active:
        conn.execute("UPDATE notifications SET is_active=0 WHERE is_active=1")
    nid = conn.execute("INSERT INTO notifications (title,description,images,is_active,created_by,created_by_name) VALUES (?,?,?,?,?,?)",
                       (title, desc, images, 1 if set_active else 0, res_id, caller_name)).lastrowid
    conn.commit(); conn.close()
    return jsonify({"success":True, "notif_id":nid})

@app.route("/api/notifications/deactivate", methods=["POST"])
def notif_deactivate():
    """Deactivate a notification. Only Hexarchy."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error":"Invalid ID"}),400
    _r = _auth_resident(res_id, pw_raw)
    if not _r: return jsonify({"error": "Auth failed"}), 401
    notif_id = data.get("notifId")
    conn = _get_notif_db()
    conn.execute("UPDATE notifications SET is_active=0 WHERE notif_id=?", (notif_id,))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/notifications/upload-image", methods=["POST"])
def notif_upload_image():
    """Upload a JPG for a notification."""
    import base64, uuid
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"success":False,"error":"Invalid ID"}),400
    _r = _auth_resident(res_id, pw_raw)
    if not _r: return jsonify({"error": "Auth failed"}), 401
    img_data = data.get("imageData","")
    if not img_data: return jsonify({"success":False,"error":"No image data"}),400
    if "," in img_data: img_data = img_data.split(",",1)[1]
    raw = base64.b64decode(img_data)
    if len(raw) > 500*1024: return jsonify({"success":False,"error":"Image too large (max 500kb)"}),400
    fname = f"notif_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.jpg"
    with open(os.path.join(NOTIF_IMG_DIR, fname), "wb") as f: f.write(raw)
    return jsonify({"success":True, "filename":fname})

@app.route("/api/notifications/image/<filename>")
def notif_image(filename):
    import re as _re
    if not _re.match(r'^[\w\-\.]+$', filename): return "Not found", 404
    return send_from_directory(NOTIF_IMG_DIR, filename)

# ══════════════════════════════════════════════════════════════════════════════
# LIQUID DEMOCRACY
# ══════════════════════════════════════════════════════════════════════════════

def _init_liquid_db():
    """Init liquid democracy tables."""
    with get_election_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS liquid_endorsements (
                endorser_res_id INTEGER PRIMARY KEY,
                rep_res_id INTEGER,
                updated_at TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS liquid_multi_endorsements (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                endorser_res_id INTEGER NOT NULL,
                slot            INTEGER NOT NULL,
                rep_res_id      INTEGER NOT NULL,
                updated_at      TEXT DEFAULT (datetime('now')),
                UNIQUE (endorser_res_id, rep_res_id)
            );
            CREATE TABLE IF NOT EXISTS liquid_representatives (
                res_id      INTEGER PRIMARY KEY,
                is_rep      INTEGER NOT NULL DEFAULT 0,
                updated_at  TEXT DEFAULT (datetime('now'))
            );
        """)
        # Seed default representatives
        for rid in (3, 15):
            conn.execute("""INSERT OR IGNORE INTO liquid_representatives (res_id, is_rep)
                            VALUES (?, 1)""", (rid,))
        conn.commit()

_init_liquid_db()

LIQUID_BASE_STRENGTH = 3
LIQUID_MAX_SLOTS     = 3

def _get_my_endorsements(res_id):
    with get_election_db() as c:
        rows = c.execute(
            "SELECT slot, rep_res_id FROM liquid_multi_endorsements WHERE endorser_res_id=? ORDER BY slot",
            (res_id,)
        ).fetchall()
    return [{"slot": r[0], "repResId": r[1]} for r in rows]

def _auth_resident(res_id, pw_raw):
    return resident_auth(_get_resident, is_active, res_id, pw_raw)


def _is_immigration_approved(res_id):
    """Returns True if the resident has passed their immigration interview."""
    r = _get_resident(res_id)
    if not r: return False
    return bool(r.get("immigration_approved") == 1)

def _get_vote_weight(resident_id):
    """weight = BASE - given + received, min 0"""
    if not resident_id: return LIQUID_BASE_STRENGTH
    try: rid = int(resident_id)
    except: return LIQUID_BASE_STRENGTH
    with get_election_db() as c:
        given    = c.execute("SELECT COUNT(*) FROM liquid_multi_endorsements WHERE endorser_res_id=?", (rid,)).fetchone()[0]
        received = c.execute("SELECT COUNT(*) FROM liquid_multi_endorsements WHERE rep_res_id=?",      (rid,)).fetchone()[0]
    return max(0, LIQUID_BASE_STRENGTH - given + received)

def _get_lookup_resident(res_id):
    r = _get_resident(res_id)
    if not r: return None
    name = f"{r.get('first_name','')} {r.get('last_name','')}".strip()
    return {"resId": int(r["res_num"]), "name": name, "alive": bool(is_active(r.get("alive")))}

def _liquid_auth(data):
    r = _auth_resident(data.get('residentId'), data.get('password',''))
    if not r: return None
    if not r.get('immigration_approved'): return 'immigration_required'
    return int(r['res_num']), f"{r.get('first_name','')} {r.get('last_name','')}".strip()

@app.route("/api/liquid/set-representative", methods=["POST"])
def liquid_set_representative():
    """Resident opts in or out of being a public representative."""
    data = request.get_json(force=True)
    auth = _liquid_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error": "Auth failed"}), 401
    res_id, _ = auth
    is_rep = 1 if data.get("isRep") else 0
    with get_election_db() as conn:
        conn.execute("""INSERT INTO liquid_representatives (res_id, is_rep, updated_at)
                        VALUES (?, ?, datetime('now'))
                        ON CONFLICT(res_id) DO UPDATE SET is_rep=excluded.is_rep, updated_at=excluded.updated_at""",
                     (res_id, is_rep))
        conn.commit()
    _cache.invalidate('liquid_leaderboard')
    return jsonify({"success": True, "isRep": bool(is_rep)})

@app.route("/api/liquid/rep-status", methods=["POST"])
def liquid_rep_status_check():
    """Check if the current user has opted in as a representative."""
    data = request.get_json(force=True)
    auth = _liquid_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error": "Auth failed"}), 401
    res_id, _ = auth
    with get_election_db() as conn:
        row = conn.execute("SELECT is_rep FROM liquid_representatives WHERE res_id=?", (res_id,)).fetchone()
    is_rep = bool(row and row[0]) if row else False
    return jsonify({"isRep": is_rep})

@app.route("/api/liquid/leaderboard", methods=["GET"])
def liquid_leaderboard_public():
    """Public leaderboard — no auth required."""
    cached = _cache.get('liquid_leaderboard')
    if cached is not None: return jsonify(cached)
    with get_election_db() as conn2:
        lb_rows = conn2.execute("""
            SELECT rep_res_id, COUNT(*) as cnt
            FROM liquid_multi_endorsements
            WHERE rep_res_id IS NOT NULL
            GROUP BY rep_res_id ORDER BY cnt DESC, rep_res_id ASC
        """).fetchall()
        total_slots = conn2.execute("SELECT COUNT(*) FROM liquid_multi_endorsements").fetchone()[0]
        rep_ids = set(r[0] for r in conn2.execute(
            "SELECT res_id FROM liquid_representatives WHERE is_rep=1").fetchall())
    leaderboard = []
    for r in lb_rows:
        rid = int(r[0]); cnt = int(r[1])
        info = _get_lookup_resident(rid)
        is_rep = rid in rep_ids
        endorsers = []
        if is_rep:
            with get_election_db() as conn3:
                erows = conn3.execute("SELECT endorser_res_id FROM liquid_multi_endorsements WHERE rep_res_id=?", (rid,)).fetchall()
                for e in erows:
                    einfo = _get_lookup_resident(int(e[0]))
                    endorsers.append({"resId": e[0], "name": einfo["name"] if einfo else "Res#"+str(e[0])})
        leaderboard.append({
            "resId": rid,
            "name": info["name"] if info else "Res#"+str(rid),
            "endorsements": cnt,
            "voteWeight": _get_vote_weight(rid),
            "pct": round(100.0 * cnt / total_slots, 1) if total_slots else 0,
            "isRep": is_rep,
            "endorsers": endorsers
        })
    data = {"leaderboard": leaderboard, "totalSlotsUsed": total_slots}
    _cache.set('liquid_leaderboard', data, ttl=30)
    return jsonify(data)

@app.route("/api/liquid/status", methods=["POST"])
def liquid_status():
    data = request.get_json(force=True)
    auth = _liquid_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, name = auth

    my_endorsements = _get_my_endorsements(res_id)
    enriched_slots = []
    for e in my_endorsements:
        info = _get_lookup_resident(e["repResId"])
        enriched_slots.append({
            "slot": e["slot"], "repResId": e["repResId"],
            "repName": info["name"] if info else "Res#"+str(e["repResId"])
        })

    with get_election_db() as c:
        lb_rows = c.execute("""
            SELECT rep_res_id, COUNT(*) as cnt
            FROM liquid_multi_endorsements
            WHERE rep_res_id IS NOT NULL
            GROUP BY rep_res_id ORDER BY cnt DESC, rep_res_id ASC
        """).fetchall()
        total_slots = c.execute("SELECT COUNT(*) FROM liquid_multi_endorsements").fetchone()[0]
        my_given    = len(enriched_slots)
        my_received = c.execute("SELECT COUNT(*) FROM liquid_multi_endorsements WHERE rep_res_id=?", (res_id,)).fetchone()[0]

    leaderboard = []
    for r in lb_rows:
        rid = int(r[0]); cnt = int(r[1])
        info = _get_lookup_resident(rid)
        leaderboard.append({
            "resId": rid,
            "name": info["name"] if info else "Res#"+str(rid),
            "endorsements": cnt,
            "voteWeight": _get_vote_weight(rid),
            "pct": round(100.0 * cnt / total_slots, 1) if total_slots else 0
        })

    my_weight = max(0, LIQUID_BASE_STRENGTH - my_given + my_received)

    # Backward-compat fields for election_vote.html
    # In the multi-slot system, giving endorsements boosts others' weight
    # but you ALWAYS vote yourself — isSelfRep is always True
    first_rep = enriched_slots[0] if enriched_slots else None
    rep_res_id = res_id   # always self
    rep_name   = name
    is_self_rep = True    # always — multi-slot endorsements don't delegate your vote

    return jsonify({
        "myResId": res_id, "myName": name,
        "myEndorsements": enriched_slots,
        "slotsUsed": my_given,
        "slotsMax": LIQUID_MAX_SLOTS,
        "myVoteWeight": my_weight,
        "baseStrength": LIQUID_BASE_STRENGTH,
        "myGiven": my_given,
        "myReceived": my_received,
        "leaderboard": leaderboard,
        "totalSlotsUsed": total_slots,
        # When an election is live, endorsement changes are locked (anti-exploit).
        "electionRunning": _election_is_running(),
        # Election page compat
        "repResId":  rep_res_id,
        "repName":   rep_name,
        "isSelfRep": is_self_rep
    })

def _election_is_running():
    """True if ANY election round (hexarchy / charity / democracy) is currently
    open. Used to lock liquid-democracy endorsement changes during voting — a
    resident could otherwise vote with high endorsement weight, then move those
    endorsements to someone who votes again, multiplying their power."""
    try:
        with get_election_db() as c:
            rows = c.execute(
                "SELECT value FROM election_state WHERE key IN ('hexarchy_open','charity_open','democracy_open')"
            ).fetchall()
        return any(str(r[0]) == '1' for r in rows)
    except Exception:
        return False

@app.route("/api/liquid/endorse", methods=["POST"])
def liquid_endorse():
    data = request.get_json(force=True)
    auth = _liquid_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, _ = auth
    # Locked while an election is running (prevents vote-power multiplication by
    # re-assigning endorsements mid-election).
    if _election_is_running():
        return jsonify({"error":"Endorsements are locked while an election is in progress. You can change them after voting closes."}),403

    if data.get("selfRepresent"):
        with get_election_db() as c:
            c.execute("DELETE FROM liquid_multi_endorsements WHERE endorser_res_id=?", (res_id,))
            c.commit()
        return jsonify({"success": True, "cleared": True})

    try: rep_res_id = int(data.get("repResId"))
    except: return jsonify({"error":"Invalid Res#"}),400
    if rep_res_id == res_id:
        return jsonify({"error":"You cannot endorse yourself."}),400
    info = _get_lookup_resident(rep_res_id)
    if not info: return jsonify({"error":"Res#"+str(rep_res_id)+" not found."}),404
    if not info["alive"]: return jsonify({"error":"Res#"+str(rep_res_id)+" is not an active resident."}),400

    with get_election_db() as c:
        already = c.execute(
            "SELECT id FROM liquid_multi_endorsements WHERE endorser_res_id=? AND rep_res_id=?",
            (res_id, rep_res_id)
        ).fetchone()
        if already:
            return jsonify({"error":"You already endorsed "+info["name"]+" (Res#"+str(rep_res_id)+")."}),400
        used_count = c.execute(
            "SELECT COUNT(*) FROM liquid_multi_endorsements WHERE endorser_res_id=?", (res_id,)
        ).fetchone()[0]
        if used_count >= LIQUID_MAX_SLOTS:
            return jsonify({"error":"Maximum "+str(LIQUID_MAX_SLOTS)+" endorsements allowed (base strength is "+str(LIQUID_BASE_STRENGTH)+", minimum is 0)."}),400
        max_slot = c.execute(
            "SELECT COALESCE(MAX(slot),0) FROM liquid_multi_endorsements WHERE endorser_res_id=?", (res_id,)
        ).fetchone()[0]
        next_slot = max_slot + 1
        c.execute(
            "INSERT INTO liquid_multi_endorsements (endorser_res_id, slot, rep_res_id) VALUES (?,?,?)",
            (res_id, next_slot, rep_res_id)
        )
        c.commit()
    _cache.invalidate('liquid_leaderboard')
    return jsonify({"success": True, "slot": next_slot, "repResId": rep_res_id, "repName": info["name"]})

@app.route("/api/liquid/remove-endorsement", methods=["POST"])
def liquid_remove_endorsement():
    data = request.get_json(force=True)
    auth = _liquid_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, _ = auth
    if _election_is_running():
        return jsonify({"error":"Endorsements are locked while an election is in progress. You can change them after voting closes."}),403
    try: slot = int(data.get("slot"))
    except: return jsonify({"error":"Invalid slot"}),400
    with get_election_db() as c:
        c.execute("DELETE FROM liquid_multi_endorsements WHERE endorser_res_id=? AND slot=?", (res_id, slot))
        c.commit()
    _cache.invalidate('liquid_leaderboard')
    return jsonify({"success": True})

def liquid_rep_vote_status():
    """For an election: has my rep already voted in each section?"""
    data = request.get_json(force=True)
    auth = _liquid_auth(data)
    if auth == "immigration_required": return jsonify({"error": "Immigration interview required to participate in liquid democracy."}), 403
    if not auth: return jsonify({"error":"Auth failed"}),401
    res_id, _ = auth
    with get_election_db() as c:
        row = c.execute("SELECT rep_res_id FROM liquid_endorsements WHERE endorser_res_id=?", (res_id,)).fetchone()
        rep_res_id = int(row[0]) if row and row[0] is not None else None
        if not rep_res_id or rep_res_id == res_id:
            return jsonify({"hasRep": False})
        rb = c.execute("SELECT voted_hexarchy, voted_charity, voted_democracy FROM resident_ballots WHERE resident_id=?",
                       (rep_res_id,)).fetchone()
    info = _get_lookup_resident(rep_res_id)
    return jsonify({
        "hasRep": True,
        "repResId": rep_res_id,
        "repName": info["name"] if info else f"Res#{rep_res_id}",
        "votedHexarchy": bool(rb and rb[0] == 1) if rb else False,
        "votedCharity": bool(rb and rb[1] == 1) if rb else False,
        "votedDemocracy": bool(rb and rb[2] == 1) if rb else False,
    })

# ══════════════════════════════════════════════════════════════════════════════
# THE FORUM
# ══════════════════════════════════════════════════════════════════════════════
import base64, mimetypes
FORUM_DB      = os.path.join(BASE_DIR, "forum.db")
FORUM_MEDIA   = os.path.join(BULK_DATA, "Forum_Media")

# ── Artistic Projects ─────────────────────────────────────────────────────────
ART_DIR        = os.path.join(BULK_DATA, "Art_Media")
ART_DB_PATH    = os.path.join(BASE_DIR, "artistic_projects.db")
ART_BCH_ADDR   = "bitcoincash:qzrs6yxdanl9tmeqysgyk3enzwda2c0rzg69xr5erf"
ART_IMG_EXTS   = {".jpg", ".jpeg", ".png"}
ART_VID_EXTS   = {".mp4"}
ART_IMG_MAX    = 2  * 1024 * 1024   # 2 MB per image
ART_VID_MAX    = 20 * 1024 * 1024   # 20 MB per video

def _art_save_file(b64, ext, prefix):
    """Decode a base64 data-URI and save it into the art media folder.
    Mirrors the sibling _dev_save_file / _hex_save_file helpers. Returns the
    generated filename (this helper was referenced everywhere but never defined,
    so every art project image/video upload raised NameError)."""
    os.makedirs(ART_DIR, exist_ok=True)
    data = b64.split(",", 1)[1] if "," in b64 else b64
    fname = f"{prefix}_{uuid.uuid4().hex[:12]}{ext}"
    with open(os.path.join(ART_DIR, fname), "wb") as f:
        f.write(base64.b64decode(data))
    return fname

def _save_project_media(b64, ext, target_dir):
    """Save a base64 data-URI into target_dir (e.g. ART_DIR or DEV_DIR) and
    return the filename. Returns '' for empty input so callers can fall back to
    an existing value. Referenced by the art/dev project update routes but never
    defined, so editing a project's media raised NameError."""
    if not b64: return ""
    os.makedirs(target_dir, exist_ok=True)
    data = b64.split(",", 1)[1] if "," in b64 else b64
    prefix = "img" if ext in (".jpg", ".jpeg", ".png") else ("vid" if ext == ".mp4" else "file")
    fname = f"{prefix}_{uuid.uuid4().hex[:12]}{ext}"
    with open(os.path.join(target_dir, fname), "wb") as f:
        f.write(base64.b64decode(data))
    return fname

def _get_art_db():
    os.makedirs(ART_DIR, exist_ok=True)
    conn = sqlite3.connect(ART_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS art_projects (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            title         TEXT    NOT NULL DEFAULT '',
            description   TEXT    NOT NULL DEFAULT '',
            location      TEXT    NOT NULL DEFAULT '',
            est_cost      REAL    NOT NULL DEFAULT 0,
            est_months    REAL    NOT NULL DEFAULT 0,
            images        TEXT    NOT NULL DEFAULT '',
            video         TEXT    NOT NULL DEFAULT '',
            status        TEXT    NOT NULL DEFAULT 'Active',
            created_by    INTEGER,
            created_at    TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS art_project_artists (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id    INTEGER NOT NULL,
            res_id        INTEGER,
            artist_name   TEXT    NOT NULL DEFAULT '',
            task          TEXT    NOT NULL DEFAULT '',
            points        REAL    NOT NULL DEFAULT 0,
            compensation  REAL    NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS art_contributions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id    INTEGER NOT NULL,
            contributor   TEXT    NOT NULL DEFAULT 'Anonymous',
            amount_usd    REAL    NOT NULL DEFAULT 0,
            tx_note       TEXT    NOT NULL DEFAULT '',
            created_at    TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS art_profiles (
            res_id        INTEGER PRIMARY KEY,
            artist_name   TEXT    NOT NULL DEFAULT '',
            bio           TEXT    NOT NULL DEFAULT '',
            images        TEXT    NOT NULL DEFAULT '',
            video         TEXT    NOT NULL DEFAULT '',
            profile_pic   TEXT    NOT NULL DEFAULT '',
            artist_score  REAL    NOT NULL DEFAULT 0,
            score_history TEXT    NOT NULL DEFAULT '[]',
            updated_at    TEXT    DEFAULT (datetime('now'))
        );
    """)
    conn.commit()
    try: conn.execute("ALTER TABLE art_profiles ADD COLUMN profile_pic TEXT NOT NULL DEFAULT ''")
    except: pass
    # Migrate art_projects for new edit fields
    for col in ["banner TEXT NOT NULL DEFAULT ''","slogan TEXT NOT NULL DEFAULT ''",
                "profile_pic TEXT NOT NULL DEFAULT ''","pdf TEXT NOT NULL DEFAULT ''"]:
        try: conn.execute(f"ALTER TABLE art_projects ADD COLUMN {col}")
        except: pass
    conn.commit()
    # Ensure meetings tables exist
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS art_meetings (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            title        TEXT    NOT NULL DEFAULT '',
            meeting_date TEXT    NOT NULL DEFAULT '',
            description  TEXT    NOT NULL DEFAULT '',
            banner_image TEXT    NOT NULL DEFAULT '',
            youtube_url  TEXT    NOT NULL DEFAULT '',
            created_by   INTEGER,
            created_at   TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS art_schedule (
            id           INTEGER PRIMARY KEY DEFAULT 1,
            meeting_time TEXT    NOT NULL DEFAULT '',
            meeting_day  TEXT    NOT NULL DEFAULT '',
            meeting_location TEXT NOT NULL DEFAULT '',
            updated_by   INTEGER,
            updated_at   TEXT    DEFAULT (datetime('now'))
        );
    """)
    try: conn.execute("INSERT OR IGNORE INTO art_schedule (id) VALUES (1)")
    except: pass
    conn.commit()
    # Seed example projects if DB is empty
    if conn.execute("SELECT COUNT(*) FROM art_projects").fetchone()[0] == 0:
        _seed_example_projects(conn)
    return conn

def _seed_example_projects(conn):
    """Insert 3 example projects to populate the database."""
    projects = [
        {
            "title": "The Ark Mural",
            "description": "A large-scale mural painted on the eastern wall of the common hall depicting the founding of Arkology — the hexagonal landscape, the first residents, and the vision of the community. Inspired by the works of Diego Rivera, rendered in a modern geometric style reflecting the Ark's hexagonal architecture.",
            "location": "Common Hall, East Wall",
            "est_cost": 4200.00,
            "est_months": 3.0,
            "artists": [
                {"name": "Scarlet", "res_id": None, "task": "Lead painter & concept design", "points": 40, "comp": 1500},
                {"name": "Marsi Gerlock", "res_id": 15, "task": "Background & geometric patterns", "points": 25, "comp": 900},
                {"name": "High Tea", "res_id": 3, "task": "Portraiture of founding residents", "points": 20, "comp": 700},
            ]
        },
        {
            "title": "Solstice Sound Installation",
            "description": "An ambient sound sculpture installed in the courtyard for the summer solstice celebration. Twelve resonant steel tubes of varying lengths will be arranged in a circle, each tuned to a note of the chromatic scale. Wind, motion sensors, and occasional live performance will activate the instrument throughout the season.",
            "location": "Central Courtyard",
            "est_cost": 2800.00,
            "est_months": 2.0,
            "artists": [
                {"name": "John Abramowski", "res_id": 348, "task": "Metal fabrication & tuning", "points": 35, "comp": 1200},
                {"name": "Traveling Time", "res_id": 2, "task": "Sound design & sensor programming", "points": 30, "comp": 1000},
            ]
        },
        {
            "title": "Resident Portrait Series",
            "description": "A rotating gallery of oil portraits of Ark residents, painted on commission. Each portrait is 18x24 inches on linen canvas, in the classical realist tradition. Completed portraits hang in the main corridor for 6 months before being gifted to the subject. Up to 12 portraits per year.",
            "location": "Main Corridor Gallery",
            "est_cost": 6000.00,
            "est_months": 12.0,
            "artists": [
                {"name": "Scarlet", "res_id": None, "task": "Oil portraiture, primary artist", "points": 50, "comp": 3600},
                {"name": "Marsi Gerlock", "res_id": 15, "task": "Canvas preparation & framing", "points": 15, "comp": 600},
            ]
        },
    ]
    for p in projects:
        cur = conn.execute(
            "INSERT INTO art_projects (title,description,location,est_cost,est_months,images,video,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,datetime('now'))",
            (p["title"], p["description"], p["location"], p["est_cost"], p["est_months"], "", "", 1)
        )
        proj_id = cur.lastrowid
        for a in p["artists"]:
            conn.execute(
                "INSERT INTO art_project_artists (project_id,res_id,artist_name,task,points,compensation) VALUES (?,?,?,?,?,?)",
                (proj_id, a.get("res_id"), a["name"], a["task"], a["points"], a["comp"])
            )
    conn.commit()

def _is_art_authorized(res_id, pw_raw):
    """Returns True if user is Hexarchy or Artistic Council member."""
    if not _auth_resident(res_id, pw_raw): return False
    return _is_hexarchy_only(res_id, pw_raw) or _is_council_member(res_id, pw_raw, "artistic")

def _is_hexarchy_only(res_id, pw_raw):
    """Returns True only for hexarchy members. Uses SQLite with Excel fallback."""
    try: rid = int(res_id)
    except: return False
    r = _auth_resident(rid, pw_raw)
    if not r: return False
    if not is_active(r.get("alive")): return False
    conn = _res_db()
    if conn:
        try:
            rows = conn.execute("SELECT active, hexarchy FROM gov_employees WHERE res_num=?", (rid,)).fetchall()
            conn.close()
            for row in rows:
                if str(row[0] or "").strip().lower() in ("yes","y","true","1") and                    str(row[1] or "").strip().lower() in ("yes","y","true","1"): return True
            return False
        except: conn.close()
    return False

@app.route("/api/art/auth-check", methods=["POST"])
def art_auth_check():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    authorized = _is_art_authorized(res_id, pw_raw)
    return jsonify({"authorized": authorized})

@app.route("/api/art/media/<path:filename>")
def art_media(filename):
    safe = os.path.basename(filename)
    fp   = os.path.join(ART_DIR, safe)
    if not os.path.exists(fp): return jsonify({"error":"Not found"}), 404
    ext  = os.path.splitext(safe)[1].lower()
    mime = {"jpg":"image/jpeg","jpeg":"image/jpeg","png":"image/png","mp4":"video/mp4"}.get(ext.lstrip("."), "application/octet-stream")
    return send_from_directory(ART_DIR, safe, mimetype=mime)

@app.route("/api/art/projects", methods=["GET"])
def art_list_projects():
    conn = _get_art_db()
    projects = conn.execute("SELECT * FROM art_projects ORDER BY created_at DESC").fetchall()
    out = []
    for p in projects:
        artists = conn.execute("SELECT * FROM art_project_artists WHERE project_id=? ORDER BY id", (p["id"],)).fetchall()
        contribs = conn.execute("SELECT SUM(amount_usd) as total, COUNT(*) as cnt FROM art_contributions WHERE project_id=?", (p["id"],)).fetchone()
        # Look up profile pics for artists
        artist_list = []
        for a in artists:
            pic = ""
            if a["res_id"]:
                profile = conn.execute("SELECT profile_pic FROM art_profiles WHERE res_id=?", (a["res_id"],)).fetchone()
                if profile: pic = profile["profile_pic"] or ""
            artist_list.append({"resId":a["res_id"],"name":a["artist_name"],"task":a["task"],"points":a["points"],"compensation":a["compensation"],"profilePic":pic})
        out.append({
            "id": p["id"], "title": p["title"], "description": p["description"],
            "location": p["location"], "estCost": p["est_cost"], "estMonths": p["est_months"],
            "images": p["images"].split(",") if p["images"] else [],
            "video": p["video"] or "", "status": p["status"],
            "createdAt": p["created_at"],
            "artists": artist_list,
            "totalContributed": contribs["total"] or 0,
            "contributorCount":  contribs["cnt"]   or 0,
        })
    conn.close()
    return jsonify({"projects": out})

@app.route("/api/art/create-project", methods=["POST"])
def art_create_project():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_art_authorized(res_id, pw_raw):
            return jsonify({"error":"Not authorized. Only Hexarchy and Artistic Council can create projects."}), 403
        title    = str(data.get("title","")).strip()
        desc     = str(data.get("description","")).strip()
        location = str(data.get("location","")).strip()
        est_cost   = float(data.get("estCost", 0) or 0)
        est_months = float(data.get("estMonths", 0) or 0)
        if not title: return jsonify({"error":"Title is required."}), 400
        img_names = []
        for b64 in (data.get("images") or [])[:5]:
            if not b64: continue
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > ART_IMG_MAX: return jsonify({"error":"Image too large (max 2 MB each)."}), 413
            img_names.append(_art_save_file(b64, ext, "proj_img"))
        video_name = ""
        vid_b64 = data.get("video","")
        if vid_b64:
            raw = base64.b64decode(vid_b64.split(",",1)[1] if "," in vid_b64 else vid_b64)
            if len(raw) > ART_VID_MAX: return jsonify({"error":"Video too large (max 20 MB)."}), 413
            video_name = _art_save_file(vid_b64, ".mp4", "proj_vid")
        conn = _get_art_db()
        cur = conn.execute(
            "INSERT INTO art_projects (title,description,location,est_cost,est_months,images,video,created_by) VALUES (?,?,?,?,?,?,?,?)",
            (title, desc, location, est_cost, est_months, ",".join(img_names), video_name, int(res_id))
        )
        proj_id = cur.lastrowid
        for a in (data.get("artists") or [])[:18]:
            a_res = a.get("resId"); a_name = str(a.get("name","")).strip()
            a_task = str(a.get("task","")).strip()
            a_pts  = float(a.get("points", 0) or 0)
            a_comp = float(a.get("compensation", 0) or 0)
            if not a_name: continue
            conn.execute("INSERT INTO art_project_artists (project_id,res_id,artist_name,task,points,compensation) VALUES (?,?,?,?,?,?)",
                         (proj_id, a_res, a_name, a_task, a_pts, a_comp))
        conn.commit(); conn.close()
        if _is_hexarchy_only(res_id, pw_raw):
            try:
                ci = _get_lookup_resident(int(res_id))
                cn = ci["name"] if ci else f"Res#{res_id}"
                hex_audit_log(int(res_id), cn, "Art Project Created", None, title, "project", "(new)", f"Cost:${est_cost} Months:{est_months}")
            except Exception as _ae: print(f"[AUDIT] {_ae}")
        return jsonify({"success": True, "projectId": proj_id})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error": f"Server error: {type(ex).__name__}: {ex}"}), 500

@app.route("/api/art/resolve-project", methods=["POST"])
def art_resolve_project():
    """Mark project resolved and award artist points to each artist's profile."""
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_art_authorized(res_id, pw_raw):
            return jsonify({"error":"Not authorized."}), 403
        proj_id = data.get("projectId")
        conn = _get_art_db()
        proj = conn.execute("SELECT * FROM art_projects WHERE id=?", (proj_id,)).fetchone()
        if not proj: conn.close(); return jsonify({"error":"Project not found."}), 404
        if proj["status"] == "Resolved":
            conn.close(); return jsonify({"error":"Project already resolved."}), 400
        artists = conn.execute("SELECT * FROM art_project_artists WHERE project_id=?", (proj_id,)).fetchall()
        import datetime as _dt
        today = _dt.date.today().isoformat()
        for a in artists:
            if not a["res_id"] or not a["points"]: continue
            rid = int(a["res_id"]); pts = float(a["points"])
            profile = conn.execute("SELECT * FROM art_profiles WHERE res_id=?", (rid,)).fetchone()
            history_entry = {"date": today, "points": pts, "reason": f'Project: {proj["title"]}', "projectId": int(proj_id)}
            if profile:
                old_history = json.loads(profile["score_history"] or "[]")
                old_history.append(history_entry)
                new_score = float(profile["artist_score"]) + pts
                conn.execute("UPDATE art_profiles SET artist_score=?, score_history=?, updated_at=datetime('now') WHERE res_id=?",
                             (new_score, json.dumps(old_history), rid))
            else:
                info = _get_lookup_resident(rid)
                name = info["name"] if info else a["artist_name"] or f"Res#{rid}"
                new_score = pts
                conn.execute("INSERT INTO art_profiles (res_id,artist_name,artist_score,score_history) VALUES (?,?,?,?)",
                             (rid, name, pts, json.dumps([history_entry])))
            # Audit log
            artist_name_for_log = a["artist_name"] or f"Res#{rid}"
            conn.execute("INSERT INTO art_score_audit (res_id,artist_name,points_change,new_score,reason,audit_type,changed_by,project_id) VALUES (?,?,?,?,?,?,?,?)",
                         (rid, artist_name_for_log, pts, new_score, f'Completed: {proj["title"]}', 'completed_project', int(res_id), int(proj_id)))
        conn.execute("UPDATE art_projects SET status='Resolved' WHERE id=?", (proj_id,))
        conn.commit(); conn.close()
        return jsonify({"success": True, "artistsAwarded": len([a for a in artists if a["res_id"] and a["points"]])})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error": f"Server error: {type(ex).__name__}: {ex}"}), 500

@app.route("/api/art/adjust-score", methods=["POST"])
def art_adjust_score():
    """Hexarchy only: manually adjust any artist's score."""
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_hexarchy_only(res_id, pw_raw):
            return jsonify({"error":"Only Hexarchy members can adjust scores."}), 403
        target_res = data.get("targetResId")
        try: target_res = int(target_res)
        except: return jsonify({"error":"Invalid target Res#"}), 400
        delta  = float(data.get("points", 0) or 0)
        reason = str(data.get("reason","Hexarchy adjustment")).strip() or "Hexarchy adjustment"
        if delta == 0: return jsonify({"error":"Points change cannot be zero."}), 400
        info = _get_lookup_resident(target_res)
        if not info: return jsonify({"error":f"Res#{target_res} not found."}), 404
        import datetime as _dt; today = _dt.date.today().isoformat()
        conn = _get_art_db()
        profile = conn.execute("SELECT * FROM art_profiles WHERE res_id=?", (target_res,)).fetchone()
        history_entry = {"date": today, "points": delta, "reason": reason}
        if profile:
            old_history = json.loads(profile["score_history"] or "[]")
            old_history.append(history_entry)
            new_score = max(0, float(profile["artist_score"]) + delta)
            conn.execute("UPDATE art_profiles SET artist_score=?,score_history=?,updated_at=datetime('now') WHERE res_id=?",
                         (new_score, json.dumps(old_history), target_res))
            aname = profile["artist_name"] or info["name"]
        else:
            new_score = max(0, delta)
            conn.execute("INSERT INTO art_profiles (res_id,artist_name,artist_score,score_history) VALUES (?,?,?,?)",
                         (target_res, info["name"], new_score, json.dumps([history_entry])))
            aname = info["name"]
        conn.execute("INSERT INTO art_score_audit (res_id,artist_name,points_change,new_score,reason,audit_type,changed_by) VALUES (?,?,?,?,?,?,?)",
                     (target_res, aname, delta, new_score, reason, "hexarchy_adjustment", int(res_id)))
        conn.commit(); conn.close()
        return jsonify({"success": True, "newScore": new_score, "artistName": aname})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error": f"Server error: {ex}"}), 500

@app.route("/api/art/audit-log", methods=["GET"])
def art_audit_log():
    """Return full score audit trail."""
    conn = _get_art_db()
    rows = conn.execute("SELECT * FROM art_score_audit ORDER BY created_at DESC LIMIT 500").fetchall()
    conn.close()
    return jsonify({"entries": [dict(r) for r in rows]})

@app.route("/api/art/resident-lookup/<int:res_id>", methods=["GET"])
def art_resident_lookup(res_id):
    info = _get_lookup_resident(res_id)
    if not info: return jsonify({"error":"Not found"}), 404
    conn = _get_art_db()
    profile = conn.execute("SELECT artist_name, artist_score FROM art_profiles WHERE res_id=?", (res_id,)).fetchone()
    conn.close()
    return jsonify({"resId": res_id, "name": info["name"],
                    "artistName": profile["artist_name"] if profile else "",
                    "currentScore": profile["artist_score"] if profile else 0})

@app.route("/api/art/contribute", methods=["POST"])
def art_contribute():
    data = request.get_json(force=True)
    proj_id    = data.get("projectId")
    amount_usd = float(data.get("amountUsd", 0) or 0)
    contributor = str(data.get("contributor","Anonymous")).strip() or "Anonymous"
    if amount_usd < 20: return jsonify({"error":"Minimum contribution is $20."}), 400
    conn = _get_art_db()
    proj = conn.execute("SELECT id FROM art_projects WHERE id=?", (proj_id,)).fetchone()
    if not proj: conn.close(); return jsonify({"error":"Project not found."}), 404
    conn.execute("INSERT INTO art_contributions (project_id,contributor,amount_usd) VALUES (?,?,?)", (proj_id, contributor, amount_usd))
    conn.commit()
    # Build BCH QR URI (USD amount for reference only — actual BCH rate shown client-side)
    from urllib.parse import quote as _urlquote
    bch_uri = f"{ART_BCH_ADDR}?amount=0&label={_urlquote('Ark Art Project #'+str(proj_id))}&message={_urlquote('Art project contribution')}"
    conn.close()
    return jsonify({"success": True, "bchAddress": ART_BCH_ADDR, "bchUri": bch_uri})

@app.route("/api/art/contributors/<int:proj_id>", methods=["GET"])
def art_contributors(proj_id):
    conn = _get_art_db()
    rows = conn.execute("SELECT contributor, amount_usd, created_at FROM art_contributions WHERE project_id=? ORDER BY created_at DESC", (proj_id,)).fetchall()
    conn.close()
    return jsonify({"contributors": [{"name":r["contributor"],"amount":r["amount_usd"],"date":r["created_at"]} for r in rows]})

@app.route("/api/art/artist-scores", methods=["GET"])
def art_artist_scores():
    """Return all artists with scores — built from profiles + project artists."""
    conn = _get_art_db()
    profiles = conn.execute("SELECT * FROM art_profiles ORDER BY artist_score DESC").fetchall()
    # Also gather all project-artist res_ids without profiles
    proj_artists = conn.execute("""
        SELECT res_id, artist_name, SUM(points) as total_pts
        FROM art_project_artists WHERE res_id IS NOT NULL
        GROUP BY res_id
    """).fetchall()
    conn.close()
    profile_ids = {p["res_id"] for p in profiles}
    scores = [{"resId":p["res_id"],"name":p["artist_name"] or "","score":p["artist_score"],"bio":p["bio"],"profilePic":p["profile_pic"] or "","hasProfile":True} for p in profiles]
    for pa in proj_artists:
        if pa["res_id"] not in profile_ids:
            # Look up name from spreadsheet
            info = _get_lookup_resident(int(pa["res_id"])) if pa["res_id"] else None
            name = info["name"] if info else pa["artist_name"] or "Res#"+str(pa["res_id"])
            scores.append({"resId":pa["res_id"],"name":name,"score":pa["total_pts"] or 0,"bio":"","profilePic":"","hasProfile":False})
    scores.sort(key=lambda x: x["score"], reverse=True)
    return jsonify({"artists": scores})

@app.route("/api/art/profile/<int:res_id>", methods=["GET"])
def art_get_profile(res_id):
    conn = _get_art_db()
    profile = conn.execute("SELECT * FROM art_profiles WHERE res_id=?", (res_id,)).fetchone()
    projects = conn.execute("""
        SELECT ap.* FROM art_projects ap
        JOIN art_project_artists apa ON apa.project_id=ap.id
        WHERE apa.res_id=? ORDER BY ap.created_at DESC
    """, (res_id,)).fetchall()
    conn.close()
    info = _get_lookup_resident(res_id)
    real_name = info["name"] if info else f"Res#{res_id}"
    if profile:
        return jsonify({
            "resId": res_id, "artistName": profile["artist_name"] or real_name,
            "realName": real_name, "bio": profile["bio"],
            "images": profile["images"].split(",") if profile["images"] else [],
            "video": profile["video"] or "",
            "profilePic": profile["profile_pic"] or "",
            "score": profile["artist_score"],
            "scoreHistory": json.loads(profile["score_history"] or "[]"),
            "hasProfile": True,
            "projects": [{"id":p["id"],"title":p["title"],"location":p["location"],"createdAt":p["created_at"]} for p in projects]
        })
    return jsonify({
        "resId": res_id, "artistName": real_name, "realName": real_name,
        "bio": "", "images": [], "video": "", "profilePic": "", "score": 0, "scoreHistory": [],
        "hasProfile": False,
        "projects": [{"id":p["id"],"title":p["title"],"location":p["location"],"createdAt":p["created_at"]} for p in projects]
    })

@app.route("/api/art/save-profile", methods=["POST"])
def art_save_profile():
    data   = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    try: rid = int(res_id)
    except: return jsonify({"error":"Invalid ID"}), 400
    _r = _auth_resident(rid, pw_raw)
    if not _r: return jsonify({"error": "Auth failed"}), 401
    artist_name = str(data.get("artistName","")).strip()
    bio         = str(data.get("bio","")).strip()[:600]
    # Profile picture (single image)
    pic_name = ""
    pic_b64  = data.get("profilePic","")
    if pic_b64:
        header = pic_b64.split(",")[0] if "," in pic_b64 else ""
        ext = ".png" if "png" in header.lower() else ".jpg"
        raw = base64.b64decode(pic_b64.split(",",1)[1] if "," in pic_b64 else pic_b64)
        if len(raw) > ART_IMG_MAX: return jsonify({"error":"Profile picture too large (max 2 MB)."}), 413
        pic_name = _art_save_file(pic_b64, ext, f"pfp_{rid}")
    # Gallery images (up to 6)
    img_names = []
    for b64 in (data.get("images") or [])[:6]:
        if not b64: continue
        header = b64.split(",")[0] if "," in b64 else ""
        ext = ".png" if "png" in header.lower() else ".jpg"
        raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
        if len(raw) > ART_IMG_MAX: return jsonify({"error":"Image too large (max 2 MB)."}), 413
        img_names.append(_art_save_file(b64, ext, f"profile_{rid}"))
    video_name = ""
    vid_b64 = data.get("video","")
    if vid_b64:
        raw = base64.b64decode(vid_b64.split(",",1)[1] if "," in vid_b64 else vid_b64)
        if len(raw) > ART_VID_MAX: return jsonify({"error":"Video too large (max 20 MB)."}), 413
        video_name = _art_save_file(vid_b64, ".mp4", f"profile_vid_{rid}")
    conn = _get_art_db()
    existing = conn.execute("SELECT * FROM art_profiles WHERE res_id=?", (rid,)).fetchone()
    if existing:
        old_imgs = existing["images"].split(",") if existing["images"] else []
        merged = [i for i in old_imgs + img_names if i][:6]
        vname  = video_name or existing["video"] or ""
        pname  = pic_name   or existing["profile_pic"] or ""
        conn.execute("UPDATE art_profiles SET artist_name=?,bio=?,images=?,video=?,profile_pic=?,updated_at=datetime('now') WHERE res_id=?",
                     (artist_name, bio, ",".join(merged), vname, pname, rid))
    else:
        conn.execute("INSERT INTO art_profiles (res_id,artist_name,bio,images,video,profile_pic) VALUES (?,?,?,?,?,?)",
                     (rid, artist_name, bio, ",".join(img_names), video_name, pic_name))
    conn.commit(); conn.close()
    return jsonify({"success": True})

@app.route("/dev-projects")
def dev_projects_page():
    return Response(open(os.path.join(BASE_DIR,"templates","dev_projects.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/artistic-projects")
def artistic_projects_page():
    return Response(open(os.path.join(BASE_DIR,"templates","artistic_projects.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/artist/project/<int:project_id>")
def art_project_detail_page(project_id):
    return Response(open(os.path.join(BASE_DIR,"templates","art_project_detail.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/dev/project/<int:project_id>")
def dev_project_detail_page(project_id):
    return Response(open(os.path.join(BASE_DIR,"templates","dev_project_detail.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/art/project/<int:project_id>", methods=["GET"])
def art_get_project(project_id):
    conn = _get_art_db()
    p = conn.execute("SELECT * FROM art_projects WHERE id=?", (project_id,)).fetchone()
    if not p: conn.close(); return jsonify({"error":"Not found"}), 404
    artists = conn.execute("SELECT * FROM art_project_artists WHERE project_id=? ORDER BY id", (project_id,)).fetchall()
    contribs = conn.execute("SELECT SUM(amount_usd) as total, COUNT(*) as cnt FROM art_contributions WHERE project_id=?", (project_id,)).fetchone()
    artist_list = []
    for a in artists:
        pic = ""
        if a["res_id"]:
            prof = conn.execute("SELECT profile_pic FROM art_profiles WHERE res_id=?", (a["res_id"],)).fetchone()
            if prof: pic = prof["profile_pic"] or ""
        artist_list.append({"resId":a["res_id"],"name":a["artist_name"],"task":a["task"],"points":a["points"],"compensation":a["compensation"],"profilePic":pic})
    conn.close()
    return jsonify({"id":p["id"],"title":p["title"],"description":p["description"],"location":p["location"],
                    "estCost":p["est_cost"],"estMonths":p["est_months"],
                    "banner":p["banner"] or "","slogan":p["slogan"] or "",
                    "profilePic":p["profile_pic"] or "","pdf":p["pdf"] or "",
                    "crimeName":p["crime_name"] if "crime_name" in p.keys() else "",
                    "images":[i for i in (p["images"] or "").split(",") if i],"video":p["video"] or "",
                    "status":p["status"],"createdBy":p["created_by"],"createdAt":p["created_at"],"artists":artist_list,
                    "totalContributed":contribs["total"] or 0,"contributorCount":contribs["cnt"] or 0})

def _project_auth_check(res_id, pw_raw):
    """Auth check for artistic project endpoints. Uses SQLite."""
    r = _auth_resident(res_id, pw_raw)
    if not r: return False
    return _is_hexarchy_only(res_id, pw_raw) or _is_council_member(res_id, pw_raw, "artistic")

@app.route("/api/art/update-project", methods=["POST"])
def art_update_project():
    data = request.get_json(force=True)
    ok, result = _project_auth_check(data, "art")
    if not ok: return jsonify({"error":result}), 401
    pid = int(data.get("projectId",0))
    if not pid: return jsonify({"error":"Missing projectId"}), 400
    conn = _get_art_db()
    ex = conn.execute("SELECT * FROM art_projects WHERE id=?", (pid,)).fetchone()
    if not ex: conn.close(); return jsonify({"error":"Not found"}), 404

    banner     = _save_project_media(data.get("banner",""), ".jpg", ART_DIR) or dict(ex).get("banner","")
    profile_pic= _save_project_media(data.get("profilePic",""), ".jpg", ART_DIR) or dict(ex).get("profile_pic","")
    video      = _save_project_media(data.get("video",""), ".mp4", ART_DIR) or dict(ex).get("video","")
    pdf        = _save_project_media(data.get("pdf",""), ".pdf", ART_DIR) or dict(ex).get("pdf","")

    old_imgs = [i for i in (dict(ex).get("images","") or "").split(",") if i]
    keep_imgs = data.get("keepImages", old_imgs)
    new_imgs  = [_save_project_media(b, ".jpg", ART_DIR) for b in (data.get("newImages") or [])]
    new_imgs  = [f for f in new_imgs if f]
    merged    = ([i for i in keep_imgs if i in old_imgs] + new_imgs)[:6]

    conn.execute("""UPDATE art_projects SET title=?,description=?,slogan=?,location=?,status=?,
                    banner=?,profile_pic=?,images=?,video=?,pdf=? WHERE id=?""",
        (str(data.get("title",dict(ex)["title"])).strip()[:200],
         str(data.get("description",dict(ex)["description"])).strip()[:3600],
         str(data.get("slogan",dict(ex).get("slogan",""))).strip()[:100],
         str(data.get("location",dict(ex)["location"])).strip()[:200],
         str(data.get("status",dict(ex)["status"])).strip(),
         banner, profile_pic, ",".join(merged), video, pdf, pid))
    # Update artists if provided
    if "artists" in data:
        conn.execute("DELETE FROM art_project_artists WHERE project_id=?", (pid,))
        for a in (data["artists"] or []):
            conn.execute("INSERT INTO art_project_artists (project_id,res_id,artist_name,task,points,compensation) VALUES (?,?,?,?,?,?)",
                (pid, a.get("resId") or None, str(a.get("name","")).strip()[:120],
                 str(a.get("task","")).strip()[:200],
                 float(a.get("points",0) or 0), float(a.get("compensation",0) or 0)))
    conn.commit(); conn.close()
    return jsonify({"success":True})
def dev_update_project():
    data = request.get_json(force=True)
    ok, result = _project_auth_check(data, "dev")
    if not ok: return jsonify({"error":result}), 401
    pid = int(data.get("projectId",0))
    if not pid: return jsonify({"error":"Missing projectId"}), 400
    conn = _get_dev_db()
    ex = conn.execute("SELECT * FROM dev_projects WHERE id=?", (pid,)).fetchone()
    if not ex: conn.close(); return jsonify({"error":"Not found"}), 404

    banner     = _save_project_media(data.get("banner",""), ".jpg", DEV_DIR) or dict(ex).get("banner","")
    profile_pic= _save_project_media(data.get("profilePic",""), ".jpg", DEV_DIR) or dict(ex).get("profile_pic","")
    video      = _save_project_media(data.get("video",""), ".mp4", DEV_DIR) or dict(ex).get("video","")
    pdf        = _save_project_media(data.get("pdf",""), ".pdf", DEV_DIR) or dict(ex).get("pdf","")

    old_imgs = [i for i in (dict(ex).get("images","") or "").split(",") if i]
    keep_imgs = data.get("keepImages", old_imgs)
    new_imgs  = [_save_project_media(b, ".jpg", DEV_DIR) for b in (data.get("newImages") or [])]
    new_imgs  = [f for f in new_imgs if f]
    merged    = ([i for i in keep_imgs if i in old_imgs] + new_imgs)[:6]

    conn.execute("""UPDATE dev_projects SET title=?,description=?,slogan=?,location=?,status=?,
                    banner=?,profile_pic=?,images=?,video=?,pdf=? WHERE id=?""",
        (str(data.get("title",dict(ex)["title"])).strip()[:200],
         str(data.get("description",dict(ex)["description"])).strip()[:3600],
         str(data.get("slogan",dict(ex).get("slogan",""))).strip()[:100],
         str(data.get("location",dict(ex)["location"])).strip()[:200],
         str(data.get("status",dict(ex)["status"])).strip(),
         banner, profile_pic, ",".join(merged), video, pdf, pid))
    # Update contractors if provided
    if "contractors" in data:
        conn.execute("DELETE FROM dev_project_contractors WHERE project_id=?", (pid,))
        for c in (data["contractors"] or []):
            conn.execute("INSERT INTO dev_project_contractors (project_id,res_id,contractor_name,task,points,compensation) VALUES (?,?,?,?,?,?)",
                (pid, c.get("resId") or None, str(c.get("name","")).strip()[:120],
                 str(c.get("task","")).strip()[:200],
                 float(c.get("points",0) or 0), float(c.get("compensation",0) or 0)))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/dev/project/<int:project_id>", methods=["GET"])
def dev_get_project(project_id):
    conn = _get_dev_db()
    p = conn.execute("SELECT * FROM dev_projects WHERE id=?", (project_id,)).fetchone()
    if not p: conn.close(); return jsonify({"error":"Not found"}), 404
    contractors = conn.execute("SELECT * FROM dev_project_contractors WHERE project_id=? ORDER BY id", (project_id,)).fetchall()
    contribs = conn.execute("SELECT SUM(amount_usd) as total, COUNT(*) as cnt FROM dev_contributions WHERE project_id=?", (project_id,)).fetchone()
    clist = []
    for a in contractors:
        pic = ""
        if a["res_id"]:
            prof = conn.execute("SELECT profile_pic FROM dev_profiles WHERE res_id=?", (a["res_id"],)).fetchone()
            if prof: pic = prof["profile_pic"] or ""
        clist.append({"resId":a["res_id"],"name":a["contractor_name"],"task":a["task"],"points":a["points"],"compensation":a["compensation"],"profilePic":pic})
    conn.close()
    return jsonify({"id":p["id"],"title":p["title"],"description":p["description"],"location":p["location"],
                    "estCost":p["est_cost"],"estMonths":p["est_months"],
                    "banner":p["banner"] or "","slogan":p["slogan"] or "",
                    "profilePic":p["profile_pic"] or "","pdf":p["pdf"] or "",
                    "images":[i for i in (p["images"] or "").split(",") if i],"video":p["video"] or "",
                    "status":p["status"],"createdBy":p["created_by"],"createdAt":p["created_at"],"contractors":clist,
                    "totalContributed":contribs["total"] or 0,"contributorCount":contribs["cnt"] or 0})

@app.route("/contractor/<int:res_id>")
def contractor_profile_page(res_id):
    return Response(open(os.path.join(BASE_DIR,"templates","contractor_profile.html"),encoding="utf-8").read(), mimetype="text/html")

# ── Development Projects ───────────────────────────────────────────────────────
DEV_DIR       = os.path.join(BULK_DATA, "Dev_Media")
DEV_DB_PATH   = os.path.join(BASE_DIR, "dev_projects.db")
DEV_BCH_ADDR  = "bitcoincash:qzrs6yxdanl9tmeqysgyk3enzwda2c0rzg69xr5erf"
DEV_IMG_MAX   = 2  * 1024 * 1024
DEV_VID_MAX   = 20 * 1024 * 1024

def _get_dev_db():
    os.makedirs(DEV_DIR, exist_ok=True)
    conn = sqlite3.connect(DEV_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS dev_projects (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            title         TEXT    NOT NULL DEFAULT '',
            description   TEXT    NOT NULL DEFAULT '',
            location      TEXT    NOT NULL DEFAULT '',
            est_cost      REAL    NOT NULL DEFAULT 0,
            est_months    REAL    NOT NULL DEFAULT 0,
            images        TEXT    NOT NULL DEFAULT '',
            video         TEXT    NOT NULL DEFAULT '',
            status        TEXT    NOT NULL DEFAULT 'Active',
            created_by    INTEGER,
            created_at    TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS dev_project_contractors (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id    INTEGER NOT NULL,
            res_id        INTEGER,
            contractor_name TEXT  NOT NULL DEFAULT '',
            task          TEXT    NOT NULL DEFAULT '',
            points        REAL    NOT NULL DEFAULT 0,
            compensation  REAL    NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS dev_contributions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id    INTEGER NOT NULL,
            contributor   TEXT    NOT NULL DEFAULT 'Anonymous',
            amount_usd    REAL    NOT NULL DEFAULT 0,
            created_at    TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS dev_profiles (
            res_id        INTEGER PRIMARY KEY,
            contractor_name TEXT  NOT NULL DEFAULT '',
            bio           TEXT    NOT NULL DEFAULT '',
            images        TEXT    NOT NULL DEFAULT '',
            video         TEXT    NOT NULL DEFAULT '',
            profile_pic   TEXT    NOT NULL DEFAULT '',
            dev_score     REAL    NOT NULL DEFAULT 0,
            score_history TEXT    NOT NULL DEFAULT '[]',
            updated_at    TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS dev_score_audit (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            res_id        INTEGER NOT NULL,
            contractor_name TEXT  NOT NULL DEFAULT '',
            points_change REAL    NOT NULL DEFAULT 0,
            new_score     REAL    NOT NULL DEFAULT 0,
            reason        TEXT    NOT NULL DEFAULT '',
            audit_type    TEXT    NOT NULL DEFAULT 'completed_project',
            changed_by    INTEGER,
            project_id    INTEGER,
            created_at    TEXT    DEFAULT (datetime('now'))
        );
    """)
    conn.commit()
    if conn.execute("SELECT COUNT(*) FROM dev_projects").fetchone()[0] == 0:
        _seed_dev_projects(conn)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS dev_meetings (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            title        TEXT    NOT NULL DEFAULT '',
            meeting_date TEXT    NOT NULL DEFAULT '',
            description  TEXT    NOT NULL DEFAULT '',
            banner_image TEXT    NOT NULL DEFAULT '',
            youtube_url  TEXT    NOT NULL DEFAULT '',
            created_by   INTEGER,
            created_at   TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS dev_schedule (
            id           INTEGER PRIMARY KEY DEFAULT 1,
            meeting_time TEXT    NOT NULL DEFAULT '',
            meeting_day  TEXT    NOT NULL DEFAULT '',
            meeting_location TEXT NOT NULL DEFAULT '',
            updated_by   INTEGER,
            updated_at   TEXT    DEFAULT (datetime('now'))
        );
    """)
    try: conn.execute("INSERT OR IGNORE INTO dev_schedule (id) VALUES (1)")
    except: pass
    # Migrate dev_projects for new edit fields
    for col in ["banner TEXT NOT NULL DEFAULT ''","slogan TEXT NOT NULL DEFAULT ''",
                "profile_pic TEXT NOT NULL DEFAULT ''","pdf TEXT NOT NULL DEFAULT ''"]:
        try: conn.execute(f"ALTER TABLE dev_projects ADD COLUMN {col}")
        except: pass
    conn.commit()
    return conn

def _seed_dev_projects(conn):
    projects = [
        {
            "title": "Solar Panel Array — Roof Expansion",
            "desc": "Design and installation of an additional 48-panel solar array on the secondary roof section. This project will increase the Ark's renewable energy capacity by 18kW, reducing reliance on grid power and lowering monthly utility costs. Includes structural assessment, panel mounting, inverter integration, and connection to the existing battery storage system.",
            "loc": "Secondary Roof, Building B",
            "cost": 28500.0, "months": 4.0,
            "contractors": [
                {"name": "Marcus Webb", "res_id": None, "task": "Lead electrical engineer & system design", "pts": 45, "comp": 9000},
                {"name": "John Abramowski", "res_id": 348, "task": "Structural assessment & mounting", "pts": 30, "comp": 5500},
                {"name": "Traveling Time", "res_id": 2, "task": "Inverter integration & battery hookup", "pts": 25, "comp": 4000},
            ]
        },
        {
            "title": "Rainwater Harvesting System",
            "desc": "Construction of a closed-loop rainwater collection and filtration system for grey-water use in irrigation, toilet flushing, and workshop facilities. The system will include rooftop collection channels, underground cisterns with a combined 20,000-litre capacity, sediment filters, UV sterilization, and automated pump controls. Estimated to offset 35% of non-potable water consumption.",
            "loc": "North Courtyard & Underground",
            "cost": 14200.0, "months": 3.0,
            "contractors": [
                {"name": "High Tea", "res_id": 3, "task": "Hydraulic design & cistern specification", "pts": 40, "comp": 6000},
                {"name": "Marsi Gerlock", "res_id": 15, "task": "Excavation & cistern installation", "pts": 35, "comp": 5000},
            ]
        },
        {
            "title": "Hex Workshop Expansion",
            "desc": "Extension of the existing fabrication workshop by 120 square metres, adding a dedicated CNC machining bay, a welding area with ventilation hood, and a materials storage annex. The new wing will be constructed using the Ark's standard hexagonal steel-panel system. Project includes electrical fit-out, compressed-air lines, and a 3-tonne overhead gantry crane.",
            "loc": "East Wing, Workshop Complex",
            "cost": 52000.0, "months": 7.0,
            "contractors": [
                {"name": "Traveling Time", "res_id": 2, "task": "Structural engineering & steel framing", "pts": 50, "comp": 14000},
                {"name": "Marcus Webb", "res_id": None, "task": "Electrical fit-out & compressed air", "pts": 35, "comp": 9000},
                {"name": "John Abramowski", "res_id": 348, "task": "Gantry crane installation", "pts": 25, "comp": 6500},
                {"name": "Marsi Gerlock", "res_id": 15, "task": "Interior fit-out & materials storage", "pts": 20, "comp": 4500},
            ]
        },
    ]
    for p in projects:
        cur = conn.execute(
            "INSERT INTO dev_projects (title,description,location,est_cost,est_months,images,video,created_by) VALUES (?,?,?,?,?,?,?,?)",
            (p["title"], p["desc"], p["loc"], p["cost"], p["months"], "", "", 1)
        )
        proj_id = cur.lastrowid
        for a in p["contractors"]:
            conn.execute(
                "INSERT INTO dev_project_contractors (project_id,res_id,contractor_name,task,points,compensation) VALUES (?,?,?,?,?,?)",
                (proj_id, a.get("res_id"), a["name"], a["task"], a["pts"], a["comp"])
            )
    conn.commit()

def _is_dev_authorized(res_id, pw_raw):
    """Returns True if user is Hexarchy or Development Council member."""
    if not _auth_resident(res_id, pw_raw): return False
    return _is_hexarchy_only(res_id, pw_raw) or _is_council_member(res_id, pw_raw, "dev")

def _dev_save_file(file_data_b64, ext, prefix):
    os.makedirs(DEV_DIR, exist_ok=True)
    if "," in file_data_b64: file_data_b64 = file_data_b64.split(",",1)[1]
    raw = base64.b64decode(file_data_b64)
    fname = f"{prefix}_{uuid.uuid4().hex[:12]}{ext}"
    with open(os.path.join(DEV_DIR, fname), "wb") as f: f.write(raw)
    return fname

@app.route("/api/dev/auth-check", methods=["POST"])
def dev_auth_check():
    data = request.get_json(force=True)
    return jsonify({"authorized": _is_dev_authorized(data.get("residentId"), str(data.get("password","")).strip())})

@app.route("/api/dev/media/<path:filename>")
def dev_media(filename):
    safe = os.path.basename(filename)
    fp = os.path.join(DEV_DIR, safe)
    if not os.path.exists(fp): return jsonify({"error":"Not found"}), 404
    ext = os.path.splitext(safe)[1].lower().lstrip(".")
    mime = {"jpg":"image/jpeg","jpeg":"image/jpeg","png":"image/png","mp4":"video/mp4"}.get(ext,"application/octet-stream")
    return send_from_directory(DEV_DIR, safe, mimetype=mime)

@app.route("/api/dev/projects", methods=["GET"])
def dev_list_projects():
    conn = _get_dev_db()
    projects = conn.execute("SELECT * FROM dev_projects ORDER BY created_at DESC").fetchall()
    out = []
    for p in projects:
        contractors = conn.execute("SELECT * FROM dev_project_contractors WHERE project_id=? ORDER BY id", (p["id"],)).fetchall()
        contribs = conn.execute("SELECT SUM(amount_usd) as total, COUNT(*) as cnt FROM dev_contributions WHERE project_id=?", (p["id"],)).fetchone()
        clist = []
        for a in contractors:
            pic = ""
            if a["res_id"]:
                prof = conn.execute("SELECT profile_pic FROM dev_profiles WHERE res_id=?", (a["res_id"],)).fetchone()
                if prof: pic = prof["profile_pic"] or ""
            clist.append({"resId":a["res_id"],"name":a["contractor_name"],"task":a["task"],"points":a["points"],"compensation":a["compensation"],"profilePic":pic})
        out.append({"id":p["id"],"title":p["title"],"description":p["description"],"location":p["location"],
                    "estCost":p["est_cost"],"estMonths":p["est_months"],
                    "images":p["images"].split(",") if p["images"] else [],
                    "video":p["video"] or "","status":p["status"],"createdAt":p["created_at"],
                    "artists":clist,"totalContributed":contribs["total"] or 0,"contributorCount":contribs["cnt"] or 0})
    conn.close()
    return jsonify({"projects": out})

@app.route("/api/dev/create-project", methods=["POST"])
def dev_create_project():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_dev_authorized(res_id, pw_raw):
            return jsonify({"error":"Not authorized. Only Hexarchy and Development Council can create projects."}), 403
        title = str(data.get("title","")).strip()
        if not title: return jsonify({"error":"Title is required."}), 400
        img_names = []
        for b64 in (data.get("images") or [])[:5]:
            if not b64: continue
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > DEV_IMG_MAX: return jsonify({"error":"Image too large (max 2 MB)."}), 413
            img_names.append(_dev_save_file(b64, ext, "proj_img"))
        video_name = ""
        vid_b64 = data.get("video","")
        if vid_b64:
            raw = base64.b64decode(vid_b64.split(",",1)[1] if "," in vid_b64 else vid_b64)
            if len(raw) > DEV_VID_MAX: return jsonify({"error":"Video too large (max 20 MB)."}), 413
            video_name = _dev_save_file(vid_b64, ".mp4", "proj_vid")
        conn = _get_dev_db()
        cur = conn.execute(
            "INSERT INTO dev_projects (title,description,location,est_cost,est_months,images,video,created_by) VALUES (?,?,?,?,?,?,?,?)",
            (title, str(data.get("description","")).strip(), str(data.get("location","")).strip(),
             float(data.get("estCost",0) or 0), float(data.get("estMonths",0) or 0),
             ",".join(img_names), video_name, int(res_id))
        )
        proj_id = cur.lastrowid
        for a in (data.get("artists") or [])[:18]:
            a_name = str(a.get("name","")).strip()
            if not a_name: continue
            conn.execute("INSERT INTO dev_project_contractors (project_id,res_id,contractor_name,task,points,compensation) VALUES (?,?,?,?,?,?)",
                         (proj_id, a.get("resId"), a_name, str(a.get("task","")).strip(),
                          float(a.get("points",0) or 0), float(a.get("compensation",0) or 0)))
        conn.commit(); conn.close()
        if _is_hexarchy_only(res_id, pw_raw):
            try:
                ci = _get_lookup_resident(int(res_id))
                cn = ci["name"] if ci else f"Res#{res_id}"
                hex_audit_log(int(res_id), cn, "Dev Project Created", None, title, "project", "(new)", f"Cost:${data.get('estCost',0)} Months:{data.get('estMonths',0)}")
            except Exception as _ae: print(f"[AUDIT] {_ae}")
        return jsonify({"success":True,"projectId":proj_id})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error":f"Server error: {ex}"}), 500

@app.route("/api/dev/resolve-project", methods=["POST"])
def dev_resolve_project():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_dev_authorized(res_id, pw_raw): return jsonify({"error":"Not authorized."}), 403
        proj_id = data.get("projectId")
        conn = _get_dev_db()
        proj = conn.execute("SELECT * FROM dev_projects WHERE id=?", (proj_id,)).fetchone()
        if not proj: conn.close(); return jsonify({"error":"Project not found."}), 404
        if proj["status"] == "Resolved": conn.close(); return jsonify({"error":"Already resolved."}), 400
        contractors = conn.execute("SELECT * FROM dev_project_contractors WHERE project_id=?", (proj_id,)).fetchall()
        import datetime as _dt; today = _dt.date.today().isoformat()
        for a in contractors:
            if not a["res_id"] or not a["points"]: continue
            rid = int(a["res_id"]); pts = float(a["points"])
            profile = conn.execute("SELECT * FROM dev_profiles WHERE res_id=?", (rid,)).fetchone()
            entry = {"date":today,"points":pts,"reason":f'Project: {proj["title"]}'}
            if profile:
                hist = json.loads(profile["score_history"] or "[]"); hist.append(entry)
                new_score = float(profile["dev_score"]) + pts
                conn.execute("UPDATE dev_profiles SET dev_score=?,score_history=?,updated_at=datetime('now') WHERE res_id=?",
                             (new_score, json.dumps(hist), rid))
            else:
                info = _get_lookup_resident(rid)
                name = info["name"] if info else a["contractor_name"]
                new_score = pts
                conn.execute("INSERT INTO dev_profiles (res_id,contractor_name,dev_score,score_history) VALUES (?,?,?,?)",
                             (rid, name, pts, json.dumps([entry])))
            conn.execute("INSERT INTO dev_score_audit (res_id,contractor_name,points_change,new_score,reason,audit_type,changed_by,project_id) VALUES (?,?,?,?,?,?,?,?)",
                         (rid, a["contractor_name"], pts, new_score, f'Completed: {proj["title"]}', 'completed_project', int(res_id), int(proj_id)))
        conn.execute("UPDATE dev_projects SET status='Resolved' WHERE id=?", (proj_id,))
        conn.commit(); conn.close()
        return jsonify({"success":True,"artistsAwarded":len([a for a in contractors if a["res_id"] and a["points"]])})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error":f"Server error: {ex}"}), 500

@app.route("/api/dev/contribute", methods=["POST"])
def dev_contribute():
    data = request.get_json(force=True)
    proj_id = data.get("projectId"); amount = float(data.get("amountUsd",0) or 0)
    if amount < 20: return jsonify({"error":"Minimum $20."}), 400
    conn = _get_dev_db()
    if not conn.execute("SELECT id FROM dev_projects WHERE id=?", (proj_id,)).fetchone():
        conn.close(); return jsonify({"error":"Project not found."}), 404
    conn.execute("INSERT INTO dev_contributions (project_id,contributor,amount_usd) VALUES (?,?,?)",
                 (proj_id, str(data.get("contributor","Anonymous")).strip() or "Anonymous", amount))
    conn.commit(); conn.close()
    return jsonify({"success":True,"bchAddress":DEV_BCH_ADDR})

@app.route("/api/dev/contributors/<int:proj_id>", methods=["GET"])
def dev_contributors(proj_id):
    conn = _get_dev_db()
    rows = conn.execute("SELECT contributor, amount_usd, created_at FROM dev_contributions WHERE project_id=? ORDER BY created_at DESC", (proj_id,)).fetchall()
    conn.close()
    return jsonify({"contributors":[{"name":r["contributor"],"amount":r["amount_usd"],"date":r["created_at"]} for r in rows]})

@app.route("/api/dev/artist-scores", methods=["GET"])
def dev_contractor_scores():
    conn = _get_dev_db()
    profiles = conn.execute("SELECT * FROM dev_profiles ORDER BY dev_score DESC").fetchall()
    proj_contractors = conn.execute("SELECT res_id, contractor_name, SUM(points) as total_pts FROM dev_project_contractors WHERE res_id IS NOT NULL GROUP BY res_id").fetchall()
    conn.close()
    profile_ids = {p["res_id"] for p in profiles}
    scores = [{"resId":p["res_id"],"name":p["contractor_name"] or "","score":p["dev_score"],"profilePic":p["profile_pic"] or "","hasProfile":True} for p in profiles]
    for a in proj_contractors:
        if a["res_id"] not in profile_ids:
            info = _get_lookup_resident(int(a["res_id"])) if a["res_id"] else None
            scores.append({"resId":a["res_id"],"name":info["name"] if info else a["contractor_name"],"score":a["total_pts"] or 0,"profilePic":"","hasProfile":False})
    scores.sort(key=lambda x: x["score"], reverse=True)
    return jsonify({"artists":scores})

@app.route("/api/dev/profile/<int:res_id>", methods=["GET"])
def dev_get_profile(res_id):
    conn = _get_dev_db()
    profile = conn.execute("SELECT * FROM dev_profiles WHERE res_id=?", (res_id,)).fetchone()
    projects = conn.execute("SELECT dp.* FROM dev_projects dp JOIN dev_project_contractors dpc ON dpc.project_id=dp.id WHERE dpc.res_id=? ORDER BY dp.created_at DESC", (res_id,)).fetchall()
    conn.close()
    info = _get_lookup_resident(res_id)
    real_name = info["name"] if info else f"Res#{res_id}"
    base = {"resId":res_id,"realName":real_name,"projects":[{"id":p["id"],"title":p["title"],"location":p["location"],"createdAt":p["created_at"]} for p in projects]}
    if profile:
        return jsonify({**base,"contractorName":profile["contractor_name"] or real_name,"bio":profile["bio"],
                        "images":profile["images"].split(",") if profile["images"] else [],
                        "video":profile["video"] or "","profilePic":profile["profile_pic"] or "",
                        "score":profile["dev_score"],"scoreHistory":json.loads(profile["score_history"] or "[]"),"hasProfile":True})
    return jsonify({**base,"contractorName":real_name,"bio":"","images":[],"video":"","profilePic":"","score":0,"scoreHistory":[],"hasProfile":False})

@app.route("/api/dev/save-profile", methods=["POST"])
def dev_save_profile():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    try: rid = int(res_id)
    except: return jsonify({"error":"Invalid ID"}), 400
    _r = _auth_resident(rid, pw_raw)
    if not _r: return jsonify({"error": "Auth failed"}), 401
    name = str(data.get("artistName","")).strip(); bio = str(data.get("bio","")).strip()[:600]
    pic_name = ""
    pic_b64 = data.get("profilePic","")
    if pic_b64:
        header = pic_b64.split(",")[0] if "," in pic_b64 else ""
        ext = ".png" if "png" in header.lower() else ".jpg"
        raw = base64.b64decode(pic_b64.split(",",1)[1] if "," in pic_b64 else pic_b64)
        if len(raw) > DEV_IMG_MAX: return jsonify({"error":"Profile picture too large (max 2 MB)."}), 413
        pic_name = _dev_save_file(pic_b64, ext, f"pfp_{rid}")
    img_names = []
    for b64 in (data.get("images") or [])[:6]:
        if not b64: continue
        header = b64.split(",")[0] if "," in b64 else ""
        ext = ".png" if "png" in header.lower() else ".jpg"
        raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
        if len(raw) > DEV_IMG_MAX: return jsonify({"error":"Image too large (max 2 MB)."}), 413
        img_names.append(_dev_save_file(b64, ext, f"profile_{rid}"))
    video_name = ""
    vid_b64 = data.get("video","")
    if vid_b64:
        raw = base64.b64decode(vid_b64.split(",",1)[1] if "," in vid_b64 else vid_b64)
        if len(raw) > DEV_VID_MAX: return jsonify({"error":"Video too large (max 20 MB)."}), 413
        video_name = _dev_save_file(vid_b64, ".mp4", f"profile_vid_{rid}")
    conn = _get_dev_db()
    existing = conn.execute("SELECT * FROM dev_profiles WHERE res_id=?", (rid,)).fetchone()
    if existing:
        merged = [i for i in (existing["images"].split(",") if existing["images"] else []) + img_names if i][:6]
        conn.execute("UPDATE dev_profiles SET contractor_name=?,bio=?,images=?,video=?,profile_pic=?,updated_at=datetime('now') WHERE res_id=?",
                     (name, bio, ",".join(merged), video_name or existing["video"] or "", pic_name or existing["profile_pic"] or "", rid))
    else:
        conn.execute("INSERT INTO dev_profiles (res_id,contractor_name,bio,images,video,profile_pic) VALUES (?,?,?,?,?,?)",
                     (rid, name, bio, ",".join(img_names), video_name, pic_name))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/dev/audit-log", methods=["GET"])
def dev_audit_log():
    conn = _get_dev_db()
    rows = conn.execute("SELECT * FROM dev_score_audit ORDER BY created_at DESC LIMIT 500").fetchall()
    conn.close()
    return jsonify({"entries":[dict(r) for r in rows]})

@app.route("/api/dev/adjust-score", methods=["POST"])
def dev_adjust_score():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_hexarchy_only(res_id, pw_raw): return jsonify({"error":"Only Hexarchy can adjust scores."}), 403
        target_res = int(data.get("targetResId")); delta = float(data.get("points",0) or 0)
        reason = str(data.get("reason","Hexarchy adjustment")).strip() or "Hexarchy adjustment"
        if delta == 0: return jsonify({"error":"Points cannot be zero."}), 400
        info = _get_lookup_resident(target_res)
        if not info: return jsonify({"error":f"Res#{target_res} not found."}), 404
        import datetime as _dt; today = _dt.date.today().isoformat()
        conn = _get_dev_db()
        profile = conn.execute("SELECT * FROM dev_profiles WHERE res_id=?", (target_res,)).fetchone()
        entry = {"date":today,"points":delta,"reason":reason}
        if profile:
            hist = json.loads(profile["score_history"] or "[]"); hist.append(entry)
            new_score = max(0, float(profile["dev_score"]) + delta)
            conn.execute("UPDATE dev_profiles SET dev_score=?,score_history=?,updated_at=datetime('now') WHERE res_id=?",
                         (new_score, json.dumps(hist), target_res))
            aname = profile["contractor_name"] or info["name"]
        else:
            new_score = max(0, delta)
            conn.execute("INSERT INTO dev_profiles (res_id,contractor_name,dev_score,score_history) VALUES (?,?,?,?)",
                         (target_res, info["name"], new_score, json.dumps([entry])))
            aname = info["name"]
        conn.execute("INSERT INTO dev_score_audit (res_id,contractor_name,points_change,new_score,reason,audit_type,changed_by) VALUES (?,?,?,?,?,?,?)",
                     (target_res, aname, delta, new_score, reason, "hexarchy_adjustment", int(res_id)))
        conn.commit(); conn.close()
        return jsonify({"success":True,"newScore":new_score,"artistName":aname})
    except Exception as ex:
        return jsonify({"error":f"Server error: {ex}"}), 500

@app.route("/api/dev/resident-lookup/<int:res_id>", methods=["GET"])
def dev_resident_lookup(res_id):
    info = _get_lookup_resident(res_id)
    if not info: return jsonify({"error":"Not found"}), 404
    conn = _get_dev_db()
    profile = conn.execute("SELECT contractor_name, dev_score FROM dev_profiles WHERE res_id=?", (res_id,)).fetchone()
    conn.close()
    return jsonify({"resId":res_id,"name":info["name"],
                    "artistName":profile["contractor_name"] if profile else "",
                    "currentScore":profile["dev_score"] if profile else 0})

# ── Shared helper: get council members from Gov Employees ─────────────────────
def _get_council_members(council_type):
    """Returns list of active council members from gov_employees SQLite."""
    keyword_map = {
        "artistic":  ["artistic", "artist"],
        "dev":       ["development council", "dev council", "engineering council"],
        "education": ["education council", "wisdom council"],
        "health":    ["health council", "medical council"],
    }
    keywords = keyword_map.get(council_type, [council_type])
    conn = _res_db()
    if not conn: return []
    try:
        rows = conn.execute("SELECT res_num, position, salary FROM gov_employees WHERE active LIKE 'Yes%'").fetchall()
        conn.close()
    except: conn.close(); return []
    members = []
    for row in rows:
        pos = str(row[1] or "").lower()
        if any(k in pos for k in keywords):
            r = _get_lookup_resident(row[0])
            name = r["name"] if r else f"Res#{row[0]}"
            members.append({"resId": row[0], "name": name, "position": row[1], "salary": row[2]})
    return members



def _is_council_member(res_id, pw_raw, council_type):
    """Returns True if authenticated user is a member of the specified council."""
    r = _auth_resident(res_id, pw_raw)
    if not r: return False
    try: rid = int(res_id)
    except: return False
    members = _get_council_members(council_type)
    member_ids = {m["resId"] for m in members if m["resId"]}
    return rid in member_ids or _is_hexarchy_only(res_id, pw_raw)

# ── Artistic Council endpoints ─────────────────────────────────────────────────
@app.route("/api/art/council-members", methods=["GET"])
def art_council_members():
    return jsonify({"members": _get_council_members("artistic")})

@app.route("/api/art/schedule", methods=["GET"])
def art_get_schedule():
    conn = _get_art_db()
    row = conn.execute("SELECT * FROM art_schedule WHERE id=1").fetchone()
    conn.close()
    if not row: return jsonify({"time":"","day":"","location":""})
    return jsonify({"time":row["meeting_time"],"day":row["meeting_day"],"location":row["meeting_location"]})

@app.route("/api/art/set-schedule", methods=["POST"])
def art_set_schedule():
    data = request.get_json(force=True)
    if not _is_council_member(data.get("residentId"), str(data.get("password","")), "artistic"):
        return jsonify({"error":"Not authorized."}), 403
    conn = _get_art_db()
    conn.execute("UPDATE art_schedule SET meeting_time=?,meeting_day=?,meeting_location=?,updated_by=?,updated_at=datetime('now') WHERE id=1",
                 (str(data.get("time","")).strip(), str(data.get("day","")).strip(),
                  str(data.get("location","")).strip(), int(data.get("residentId"))))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/art/meetings", methods=["GET"])
def art_get_meetings():
    conn = _get_art_db()
    rows = conn.execute("SELECT * FROM art_meetings ORDER BY meeting_date DESC, created_at DESC").fetchall()
    conn.close()
    return jsonify({"meetings":[{"id":r["id"],"title":r["title"],"date":r["meeting_date"],"description":r["description"],"bannerImage":r["banner_image"],"youtubeUrl":r["youtube_url"],"createdAt":r["created_at"]} for r in rows]})

@app.route("/api/art/add-meeting", methods=["POST"])
def art_add_meeting():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_council_member(res_id, pw_raw, "artistic"):
            return jsonify({"error":"Only Artistic Council members can add meetings."}), 403
        title = str(data.get("title","")).strip()
        if not title: return jsonify({"error":"Title is required."}), 400
        banner_name = ""
        b64 = data.get("bannerImage","")
        if b64:
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > ART_IMG_MAX: return jsonify({"error":"Banner too large (max 2 MB)."}), 413
            banner_name = _art_save_file(b64, ext, "meeting_banner")
        conn = _get_art_db()
        conn.execute("INSERT INTO art_meetings (title,meeting_date,description,banner_image,youtube_url,created_by) VALUES (?,?,?,?,?,?)",
                     (title, str(data.get("meetingDate","")).strip(), str(data.get("description","")).strip()[:600],
                      banner_name, str(data.get("youtubeUrl","")).strip(), int(res_id)))
        conn.commit(); conn.close()
        return jsonify({"success":True})
    except Exception as ex:
        return jsonify({"error":f"Server error: {ex}"}), 500

# ── Development Council endpoints ──────────────────────────────────────────────
@app.route("/api/dev/council-members", methods=["GET"])
def dev_council_members():
    return jsonify({"members": _get_council_members("development")})

@app.route("/api/dev/schedule", methods=["GET"])
def dev_get_schedule():
    conn = _get_dev_db()
    row = conn.execute("SELECT * FROM dev_schedule WHERE id=1").fetchone()
    conn.close()
    if not row: return jsonify({"time":"","day":"","location":""})
    return jsonify({"time":row["meeting_time"],"day":row["meeting_day"],"location":row["meeting_location"]})

@app.route("/api/dev/set-schedule", methods=["POST"])
def dev_set_schedule():
    data = request.get_json(force=True)
    if not _is_council_member(data.get("residentId"), str(data.get("password","")), "development"):
        return jsonify({"error":"Not authorized."}), 403
    conn = _get_dev_db()
    conn.execute("UPDATE dev_schedule SET meeting_time=?,meeting_day=?,meeting_location=?,updated_by=?,updated_at=datetime('now') WHERE id=1",
                 (str(data.get("time","")).strip(), str(data.get("day","")).strip(),
                  str(data.get("location","")).strip(), int(data.get("residentId"))))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/dev/meetings", methods=["GET"])
def dev_get_meetings():
    conn = _get_dev_db()
    rows = conn.execute("SELECT * FROM dev_meetings ORDER BY meeting_date DESC, created_at DESC").fetchall()
    conn.close()
    return jsonify({"meetings":[{"id":r["id"],"title":r["title"],"date":r["meeting_date"],"description":r["description"],"bannerImage":r["banner_image"],"youtubeUrl":r["youtube_url"],"createdAt":r["created_at"]} for r in rows]})

@app.route("/api/dev/add-meeting", methods=["POST"])
def dev_add_meeting():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_council_member(res_id, pw_raw, "development"):
            return jsonify({"error":"Only Development Council members can add meetings."}), 403
        title = str(data.get("title","")).strip()
        if not title: return jsonify({"error":"Title is required."}), 400
        banner_name = ""
        b64 = data.get("bannerImage","")
        if b64:
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > DEV_IMG_MAX: return jsonify({"error":"Banner too large (max 2 MB)."}), 413
            banner_name = _dev_save_file(b64, ext, "meeting_banner")
        conn = _get_dev_db()
        conn.execute("INSERT INTO dev_meetings (title,meeting_date,description,banner_image,youtube_url,created_by) VALUES (?,?,?,?,?,?)",
                     (title, str(data.get("meetingDate","")).strip(), str(data.get("description","")).strip()[:600],
                      banner_name, str(data.get("youtubeUrl","")).strip(), int(res_id)))
        conn.commit(); conn.close()
        return jsonify({"success":True})
    except Exception as ex:
        return jsonify({"error":f"Server error: {ex}"}), 500

# ── Art & Dev Project Ratings + Comments ──────────────────────────────────────

def _ensure_rating_tables(conn, prefix):
    conn.executescript(f"""
        CREATE TABLE IF NOT EXISTS {prefix}_project_ratings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL,
            rater_res INTEGER NOT NULL, rating INTEGER NOT NULL,
            created_at TEXT, UNIQUE(project_id, rater_res));
        CREATE TABLE IF NOT EXISTS {prefix}_project_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL,
            rater_res INTEGER NOT NULL, display_name TEXT NOT NULL DEFAULT 'Anonymous',
            body TEXT NOT NULL DEFAULT '', created_at TEXT);
        CREATE TABLE IF NOT EXISTS {prefix}_profile_ratings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, profile_res INTEGER NOT NULL,
            rater_res INTEGER NOT NULL, rating INTEGER NOT NULL,
            created_at TEXT, UNIQUE(profile_res, rater_res));
        CREATE TABLE IF NOT EXISTS {prefix}_profile_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, profile_res INTEGER NOT NULL,
            rater_res INTEGER NOT NULL, display_name TEXT NOT NULL DEFAULT 'Anonymous',
            body TEXT NOT NULL DEFAULT '', created_at TEXT);
    """)

def _ratings_json(conn, tbl_r, tbl_c, id_col, target_id):
    avg_r = conn.execute(f"SELECT AVG(rating) as avg, COUNT(*) as cnt FROM {tbl_r} WHERE {id_col}=?", (target_id,)).fetchone()
    comments = conn.execute(f"SELECT display_name, body, created_at FROM {tbl_c} WHERE {id_col}=? ORDER BY created_at DESC", (target_id,)).fetchall()
    return {
        "avgRating": round(avg_r["avg"], 1) if avg_r["avg"] else None,
        "ratingCount": avg_r["cnt"] or 0,
        "comments": [{"displayName": c["display_name"], "body": c["body"], "createdAt": c["created_at"]} for c in comments],
    }

def _submit_rating(conn, tbl_r, id_col, target_id, rater_res, rating):
    if conn.execute(f"SELECT id FROM {tbl_r} WHERE {id_col}=? AND rater_res=?", (target_id, rater_res)).fetchone():
        conn.execute(f"UPDATE {tbl_r} SET rating=?,created_at=datetime('now') WHERE {id_col}=? AND rater_res=?", (rating, target_id, rater_res))
    else:
        conn.execute(f"INSERT INTO {tbl_r} ({id_col},rater_res,rating,created_at) VALUES (?,?,?,datetime('now'))", (target_id, rater_res, rating))
    conn.commit()

def _submit_comment(conn, tbl_c, id_col, target_id, rater_res, display_name, body):
    count = conn.execute(f"SELECT COUNT(*) FROM {tbl_c} WHERE {id_col}=? AND rater_res=?", (target_id, rater_res)).fetchone()[0]
    if count >= 3:
        return False
    conn.execute(f"INSERT INTO {tbl_c} ({id_col},rater_res,display_name,body,created_at) VALUES (?,?,?,?,datetime('now'))", (target_id, rater_res, display_name, body))
    conn.commit()
    return True

def _get_rater_res(res_id, pw_raw):
    """Auth check for rating endpoints — returns res_id if valid or None."""
    r = _auth_resident(res_id, pw_raw)
    return int(r["res_num"]) if r else None

@app.route("/api/art/rate-project", methods=["POST"])
def art_rate_project():
    data = request.get_json(force=True)
    rid = _get_rater_res(data)
    if not rid: return jsonify({"error":"Authentication failed."}), 401
    project_id = int(data.get("projectId",0)); rating = int(data.get("rating",5))
    if not project_id: return jsonify({"error":"Missing projectId"}), 400
    if not 1 <= rating <= 10: return jsonify({"error":"Rating must be 1–10"}), 400
    conn = _get_art_db(); _ensure_rating_tables(conn, "art")
    _submit_rating(conn, "art_project_ratings", "project_id", project_id, rid, rating)
    conn.close(); return jsonify({"success":True})

@app.route("/api/art/comment-project", methods=["POST"])
def art_comment_project():
    data = request.get_json(force=True)
    rid = _get_rater_res(data)
    if not rid: return jsonify({"error":"Authentication failed."}), 401
    project_id = int(data.get("projectId",0)); body = str(data.get("body","")).strip()[:600]
    display_name = str(data.get("displayName","Anonymous")).strip() or "Anonymous"
    if not project_id or not body: return jsonify({"error":"Missing fields."}), 400
    conn = _get_art_db(); _ensure_rating_tables(conn, "art")
    ok = _submit_comment(conn, "art_project_comments", "project_id", project_id, rid, display_name, body)
    conn.close()
    return jsonify({"success":True}) if ok else jsonify({"error":"Max 3 comments per project."}), 429

# Art profile ratings/comments
@app.route("/api/art/profile-ratings/<int:profile_res>", methods=["GET"])
def art_profile_ratings(profile_res):
    conn = _get_art_db(); _ensure_rating_tables(conn, "art")
    data = _ratings_json(conn, "art_profile_ratings", "art_profile_comments", "profile_res", profile_res)
    conn.close(); return jsonify(data)

@app.route("/api/art/rate-profile", methods=["POST"])
def art_rate_profile():
    data = request.get_json(force=True)
    rid = _get_rater_res(data)
    if not rid: return jsonify({"error":"Authentication failed."}), 401
    profile_res = int(data.get("profileRes",0)); rating = int(data.get("rating",5))
    if not profile_res or rid == profile_res: return jsonify({"error":"Cannot rate yourself."}), 400
    if not 1 <= rating <= 10: return jsonify({"error":"Rating must be 1–10"}), 400
    conn = _get_art_db(); _ensure_rating_tables(conn, "art")
    _submit_rating(conn, "art_profile_ratings", "profile_res", profile_res, rid, rating)
    conn.close(); return jsonify({"success":True})

@app.route("/api/art/comment-profile", methods=["POST"])
def art_comment_profile():
    data = request.get_json(force=True)
    rid = _get_rater_res(data)
    if not rid: return jsonify({"error":"Authentication failed."}), 401
    profile_res = int(data.get("profileRes",0)); body = str(data.get("body","")).strip()[:600]
    display_name = str(data.get("displayName","Anonymous")).strip() or "Anonymous"
    if not profile_res or not body: return jsonify({"error":"Missing fields."}), 400
    conn = _get_art_db(); _ensure_rating_tables(conn, "art")
    ok = _submit_comment(conn, "art_profile_comments", "profile_res", profile_res, rid, display_name, body)
    conn.close()
    return jsonify({"success":True}) if ok else jsonify({"error":"Max 3 comments per profile."}), 429

# Dev project ratings/comments
@app.route("/api/dev/project-ratings/<int:project_id>", methods=["GET"])
def dev_project_ratings(project_id):
    conn = _get_dev_db(); _ensure_rating_tables(conn, "dev")
    data = _ratings_json(conn, "dev_project_ratings", "dev_project_comments", "project_id", project_id)
    conn.close(); return jsonify(data)

@app.route("/api/dev/rate-project", methods=["POST"])
def dev_rate_project():
    data = request.get_json(force=True)
    rid = _get_rater_res(data)
    if not rid: return jsonify({"error":"Authentication failed."}), 401
    project_id = int(data.get("projectId",0)); rating = int(data.get("rating",5))
    if not project_id: return jsonify({"error":"Missing projectId"}), 400
    if not 1 <= rating <= 10: return jsonify({"error":"Rating must be 1–10"}), 400
    conn = _get_dev_db(); _ensure_rating_tables(conn, "dev")
    _submit_rating(conn, "dev_project_ratings", "project_id", project_id, rid, rating)
    conn.close(); return jsonify({"success":True})

@app.route("/api/dev/comment-project", methods=["POST"])
def dev_comment_project():
    data = request.get_json(force=True)
    rid = _get_rater_res(data)
    if not rid: return jsonify({"error":"Authentication failed."}), 401
    project_id = int(data.get("projectId",0)); body = str(data.get("body","")).strip()[:600]
    display_name = str(data.get("displayName","Anonymous")).strip() or "Anonymous"
    if not project_id or not body: return jsonify({"error":"Missing fields."}), 400
    conn = _get_dev_db(); _ensure_rating_tables(conn, "dev")
    ok = _submit_comment(conn, "dev_project_comments", "project_id", project_id, rid, display_name, body)
    conn.close()
    return jsonify({"success":True}) if ok else jsonify({"error":"Max 3 comments per project."}), 429

# Dev profile ratings/comments
@app.route("/api/dev/profile-ratings/<int:profile_res>", methods=["GET"])
def dev_profile_ratings(profile_res):
    conn = _get_dev_db(); _ensure_rating_tables(conn, "dev")
    data = _ratings_json(conn, "dev_profile_ratings", "dev_profile_comments", "profile_res", profile_res)
    conn.close(); return jsonify(data)

@app.route("/api/dev/rate-profile", methods=["POST"])
def dev_rate_profile():
    data = request.get_json(force=True)
    rid = _get_rater_res(data)
    if not rid: return jsonify({"error":"Authentication failed."}), 401
    profile_res = int(data.get("profileRes",0)); rating = int(data.get("rating",5))
    if not profile_res or rid == profile_res: return jsonify({"error":"Cannot rate yourself."}), 400
    if not 1 <= rating <= 10: return jsonify({"error":"Rating must be 1–10"}), 400
    conn = _get_dev_db(); _ensure_rating_tables(conn, "dev")
    _submit_rating(conn, "dev_profile_ratings", "profile_res", profile_res, rid, rating)
    conn.close(); return jsonify({"success":True})

@app.route("/api/dev/comment-profile", methods=["POST"])
def dev_comment_profile():
    data = request.get_json(force=True)
    rid = _get_rater_res(data)
    if not rid: return jsonify({"error":"Authentication failed."}), 401
    profile_res = int(data.get("profileRes",0)); body = str(data.get("body","")).strip()[:600]
    display_name = str(data.get("displayName","Anonymous")).strip() or "Anonymous"
    if not profile_res or not body: return jsonify({"error":"Missing fields."}), 400
    conn = _get_dev_db(); _ensure_rating_tables(conn, "dev")
    ok = _submit_comment(conn, "dev_profile_comments", "profile_res", profile_res, rid, display_name, body)
    conn.close()
    return jsonify({"success":True}) if ok else jsonify({"error":"Max 3 comments per profile."}), 429

@app.route("/artist/<int:res_id>")
def artist_profile_page(res_id):
    return Response(open(os.path.join(BASE_DIR,"templates","artist_profile.html"),encoding="utf-8").read(), mimetype="text/html")

# ── Education System ──────────────────────────────────────────────────────────
EDU_DIR      = os.path.join(BULK_DATA, "Edu_Media")
EDU_DB_PATH  = os.path.join(BASE_DIR, "education.db")
EDU_IMG_MAX  = 2  * 1024 * 1024
EDU_VID_MAX  = 20 * 1024 * 1024
EDU_PDF_MAX  = 10 * 1024 * 1024

def _get_edu_db():
    os.makedirs(EDU_DIR, exist_ok=True)
    conn = sqlite3.connect(EDU_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS schools (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            name           TEXT    NOT NULL DEFAULT '',
            location       TEXT    NOT NULL DEFAULT '',
            sqft           INTEGER NOT NULL DEFAULT 0,
            classrooms     INTEGER NOT NULL DEFAULT 0,
            total_students INTEGER NOT NULL DEFAULT 0,
            grade_min      INTEGER NOT NULL DEFAULT 1,
            grade_max      INTEGER NOT NULL DEFAULT 12,
            description    TEXT    NOT NULL DEFAULT '',
            images         TEXT    NOT NULL DEFAULT '',
            video          TEXT    NOT NULL DEFAULT '',
            curriculum_pdf TEXT    NOT NULL DEFAULT '',
            price_elementary REAL  DEFAULT NULL,
            price_middle     REAL  DEFAULT NULL,
            price_high       REAL  DEFAULT NULL,
            is_public      INTEGER NOT NULL DEFAULT 0,
            created_by     INTEGER,
            created_at     TEXT    DEFAULT (datetime('now')),
            updated_at     TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS school_ratings (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id  INTEGER NOT NULL,
            res_id     INTEGER NOT NULL,
            display_name TEXT  NOT NULL DEFAULT 'Anonymous',
            stars      INTEGER NOT NULL DEFAULT 5,
            comment    TEXT    NOT NULL DEFAULT '',
            created_at TEXT    DEFAULT (datetime('now')),
            UNIQUE(school_id, res_id)
        );
        CREATE TABLE IF NOT EXISTS edu_meetings (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            title        TEXT    NOT NULL DEFAULT '',
            meeting_date TEXT    NOT NULL DEFAULT '',
            description  TEXT    NOT NULL DEFAULT '',
            banner_image TEXT    NOT NULL DEFAULT '',
            youtube_url  TEXT    NOT NULL DEFAULT '',
            created_by   INTEGER,
            created_at   TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS edu_schedule (
            id           INTEGER PRIMARY KEY DEFAULT 1,
            meeting_time TEXT    NOT NULL DEFAULT '',
            meeting_day  TEXT    NOT NULL DEFAULT '',
            meeting_location TEXT NOT NULL DEFAULT '',
            updated_by   INTEGER,
            updated_at   TEXT    DEFAULT (datetime('now'))
        );
    """)
    # Migrations
    try: conn.execute("ALTER TABLE schools ADD COLUMN is_public INTEGER NOT NULL DEFAULT 0")
    except: pass
    try: conn.execute("ALTER TABLE schools ADD COLUMN corp_num INTEGER DEFAULT NULL")
    except: pass
    try: conn.execute("INSERT OR IGNORE INTO edu_schedule (id) VALUES (1)")
    except: pass
    conn.commit()
    if conn.execute("SELECT COUNT(*) FROM schools").fetchone()[0] == 0:
        _seed_example_schools(conn)
    return conn

def _seed_example_schools(conn):
    schools = [
        {
            "name": "Ark Academy of Arts & Sciences",
            "location": "Central Campus, Building A",
            "sqft": 18400, "classrooms": 14, "students": 210,
            "gmin": 1, "gmax": 8,
            "desc": "Ark Academy is the community's primary school, serving students from first through eighth grade. The school follows a project-based learning philosophy, integrating the arts, sciences, and practical skills into every subject. Students participate in weekly community service hours, cooperative garden work, and quarterly Ark heritage studies. The Academy maintains small class sizes — typically 15 students — to ensure every child receives personalised attention. Extracurricular offerings include painting, ceramics, choir, woodworking, chess, and a junior engineering club that works alongside the Development Council on small-scale projects.",
            "elem": 320.00, "mid": 380.00, "high": None,
        },
        {
            "name": "Hexagonal High School",
            "location": "East Wing, Education Complex",
            "sqft": 24800, "classrooms": 18, "students": 185,
            "gmin": 9, "gmax": 12,
            "desc": "Hexagonal High School prepares Ark residents aged 14–18 for adult life within and beyond the community. The curriculum is structured around five pathways: Engineering & Construction, Natural Sciences, Governance & Law, Creative Arts, and Commerce & Trade. Students choose a primary pathway in Grade 10 and complete a capstone project in their final year, many of which have become real contributions to Ark infrastructure or governance. The school has a dual-credit arrangement with an external college, allowing Grade 11 and 12 students to earn transferable university credits. Annual tuition is charged at the high school rate with sliding-scale bursaries available.",
            "elem": None, "mid": None, "high": 450.00,
        },
        {
            "name": "Little Hexes Early Learning Centre",
            "location": "West Courtyard Annex",
            "sqft": 6200, "classrooms": 6, "students": 72,
            "gmin": 1, "gmax": 3,
            "desc": "Little Hexes is the Ark's dedicated early childhood program for students in Grades 1 through 3, aged approximately 5–8. The centre emphasises play-based and Montessori-influenced learning, with large activity zones for sensory exploration, imaginative play, and early literacy. Each classroom is staffed by one lead teacher and one assistant. The outdoor area features a children's garden, a sand and water table, and a small nature trail. Parents and guardians are invited to volunteer one half-day per month as part of the community learning model. Morning and afternoon sessions are available, and full-day enrolment includes a supervised rest period after lunch.",
            "elem": 280.00, "mid": None, "high": None,
        },
    ]
    for s in schools:
        conn.execute("""INSERT INTO schools
            (name,location,sqft,classrooms,total_students,grade_min,grade_max,description,
             images,video,curriculum_pdf,price_elementary,price_middle,price_high,created_by)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (s["name"], s["location"], s["sqft"], s["classrooms"], s["students"],
             s["gmin"], s["gmax"], s["desc"], "", "", "",
             s["elem"], s["mid"], s["high"], 1))
    conn.commit()

def _edu_save_file(b64_or_bytes, ext, prefix, is_bytes=False):
    os.makedirs(EDU_DIR, exist_ok=True)
    if is_bytes:
        raw = b64_or_bytes
    else:
        data = b64_or_bytes
        if "," in data: data = data.split(",",1)[1]
        raw = base64.b64decode(data)
    fname = f"{prefix}_{uuid.uuid4().hex[:12]}{ext}"
    with open(os.path.join(EDU_DIR, fname), "wb") as f: f.write(raw)
    return fname

def _school_dict(s, conn):
    avg_r = conn.execute("SELECT AVG(stars) as avg, COUNT(*) as cnt FROM school_ratings WHERE school_id=?", (s["id"],)).fetchone()
    return {
        "id": s["id"], "name": s["name"], "location": s["location"],
        "sqft": s["sqft"], "classrooms": s["classrooms"], "totalStudents": s["total_students"],
        "gradeMin": s["grade_min"], "gradeMax": s["grade_max"],
        "description": s["description"],
        "images": [i for i in (s["images"] or "").split(",") if i],
        "video": s["video"] or "", "curriculumPdf": s["curriculum_pdf"] or "",
        "priceElementary": s["price_elementary"], "priceMiddle": s["price_middle"], "priceHigh": s["price_high"],
        "isPublic": bool(s["is_public"]),
        "corpNum": s["corp_num"] if "corp_num" in s.keys() else None,
        "createdAt": s["created_at"], "updatedAt": s["updated_at"],
        "avgRating": round(avg_r["avg"],1) if avg_r["avg"] else None,
        "ratingCount": avg_r["cnt"] or 0,
    }

@app.route("/four-councils")
def four_councils_page():
    return Response(open(os.path.join(BASE_DIR,"templates","four_councils.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/hexarchy")
def hexarchy_page():
    return Response(open(os.path.join(BASE_DIR,"templates","hexarchy.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/hexarchy/member/<int:res_id>")
def hexarchy_member_page(res_id):
    return Response(open(os.path.join(BASE_DIR,"templates","hexarchy_member.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/hex/idea/<int:idea_id>")
def hex_idea_detail_page(idea_id):
    return Response(open(os.path.join(BASE_DIR,"templates","hex_idea_detail.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/hex/complaint/<int:cid>")
def hex_complaint_detail_page(cid):
    return Response(open(os.path.join(BASE_DIR,"templates","hex_complaint_detail.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/hex/profile/<int:res_id>", methods=["GET"])
def hex_get_profile(res_id):
    conn = _get_hex_db()  # _get_hex_db creates all tables including ratings
    p = conn.execute("SELECT * FROM hex_profiles WHERE res_id=?", (res_id,)).fetchone()
    try:
        avg_r = conn.execute("SELECT AVG(rating) as avg, COUNT(*) as cnt FROM hex_member_ratings WHERE member_res=?", (res_id,)).fetchone()
        comment_count = conn.execute("SELECT COUNT(*) FROM hex_member_comments WHERE member_res=?", (res_id,)).fetchone()[0]
        rating_data = {"avgRating": round(avg_r["avg"],1) if avg_r["avg"] else None, "ratingCount": avg_r["cnt"] or 0, "commentCount": comment_count}
    except Exception:
        rating_data = {"avgRating": None, "ratingCount": 0, "commentCount": 0}
    conn.close()
    info = _get_lookup_resident(res_id)
    name = info["name"] if info else f"Res#{res_id}"
    if p:
        return jsonify({"resId":res_id,"name":name,"slogan":p["slogan"],"bio":p["bio"],
                        "bannerImage":p["banner_image"],"profilePic":p["profile_pic"],
                        "gallery":[i for i in (p["gallery"] or "").split(",") if i],
                        "video":p["video"] or "",
                        "policies":[p["policy1"],p["policy2"],p["policy3"],p["policy4"],p["policy5"],p["policy6"]],
                        "hasProfile":True, **rating_data})
    return jsonify({"resId":res_id,"name":name,"slogan":"","bio":"","bannerImage":"","profilePic":"",
                    "gallery":[],"video":"","policies":["","","","","",""],"hasProfile":False, **rating_data})

@app.route("/api/hex/member-ratings/<int:member_res>", methods=["GET"])
def hex_member_ratings(member_res):
    """Public: return avg rating, count, and all comments for a hexarchy member."""
    conn = _get_hex_db()
    avg_r = conn.execute(
        "SELECT AVG(rating) as avg, COUNT(*) as cnt FROM hex_member_ratings WHERE member_res=?",
        (member_res,)
    ).fetchone()
    comments = conn.execute(
        "SELECT display_name, body, created_at FROM hex_member_comments WHERE member_res=? ORDER BY created_at DESC",
        (member_res,)
    ).fetchall()
    conn.close()
    return jsonify({
        "avgRating":   round(avg_r["avg"], 1) if avg_r["avg"] else None,
        "ratingCount": avg_r["cnt"] or 0,
        "comments":    [{"displayName":c["display_name"],"body":c["body"],"createdAt":c["created_at"]} for c in comments],
    })

@app.route("/api/hex/rate-member", methods=["POST"])
def hex_rate_member():
    """Submit or update a rating (1–10) for a hexarchy member. 1 rating per rater per member."""
    data    = request.get_json(force=True)
    res_id  = data.get("residentId")
    pw_raw  = str(data.get("password","")).strip()
    rid, _  = _hex_auth_resident(res_id, pw_raw)
    if not rid:
        return jsonify({"error":"Authentication failed."}), 401
    member_res = int(data.get("memberRes",0))
    if not member_res:
        return jsonify({"error":"Missing memberRes"}), 400
    rating = int(data.get("rating",5))
    if rating < 1 or rating > 10:
        return jsonify({"error":"Rating must be 1–10"}), 400
    conn = _get_hex_db()
    existing = conn.execute("SELECT id FROM hex_member_ratings WHERE member_res=? AND rater_res=?", (member_res, rid)).fetchone()
    if existing:
        conn.execute("UPDATE hex_member_ratings SET rating=?,created_at=datetime('now') WHERE member_res=? AND rater_res=?", (rating, member_res, rid))
    else:
        conn.execute("INSERT INTO hex_member_ratings (member_res,rater_res,rating) VALUES (?,?,?)", (member_res, rid, rating))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/hex/comment-member", methods=["POST"])
def hex_comment_member():
    """Add a comment on a hexarchy member. Max 3 per rater per member."""
    data    = request.get_json(force=True)
    res_id  = data.get("residentId")
    pw_raw  = str(data.get("password","")).strip()
    rid, _  = _hex_auth_resident(res_id, pw_raw)
    if not rid:
        return jsonify({"error":"Authentication failed."}), 401
    member_res   = int(data.get("memberRes",0))
    body         = str(data.get("body","")).strip()[:600]
    display_name = str(data.get("displayName","Anonymous")).strip() or "Anonymous"
    if not member_res:
        return jsonify({"error":"Missing memberRes"}), 400
    if not body:
        return jsonify({"error":"Comment cannot be empty."}), 400
    conn = _get_hex_db()
    count = conn.execute("SELECT COUNT(*) FROM hex_member_comments WHERE member_res=? AND rater_res=?", (member_res, rid)).fetchone()[0]
    if count >= 3:
        conn.close()
        return jsonify({"error":"You have already posted 3 comments on this member."}), 429
    conn.execute("INSERT INTO hex_member_comments (member_res,rater_res,display_name,body) VALUES (?,?,?,?)", (member_res, rid, display_name, body))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/hex/my-member-rating/<int:member_res>", methods=["POST"])
def hex_my_member_rating(member_res):
    """Return the calling resident's existing rating for this member, if any."""
    data = request.get_json(force=True)
    try: rid = int(data.get("residentId",0))
    except: return jsonify({"rating":None})
    conn = _get_hex_db()
    r = conn.execute("SELECT rating FROM hex_member_ratings WHERE member_res=? AND rater_res=?", (member_res, rid)).fetchone()
    comment_count = conn.execute("SELECT COUNT(*) FROM hex_member_comments WHERE member_res=? AND rater_res=?", (member_res, rid)).fetchone()[0]
    conn.close()
    return jsonify({"rating": r["rating"] if r else None, "commentCount": comment_count})

@app.route("/api/hex/save-profile", methods=["POST"])
def hex_save_profile():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_hexarchy_only(res_id, pw_raw):
            return jsonify({"error":"Hexarchy only."}), 403
        try: rid = int(res_id)
        except: return jsonify({"error":"Invalid ID"}), 400
        slogan = str(data.get("slogan","")).strip()[:100]
        bio    = str(data.get("bio","")).strip()[:3600]
        policies = [(str(data.get(f"policy{i}","")).strip()[:60]) for i in range(1,7)]
        conn = _get_hex_db()
        existing = conn.execute("SELECT * FROM hex_profiles WHERE res_id=?", (rid,)).fetchone()
        # Profile pic
        pic_name = existing["profile_pic"] if existing else ""
        if data.get("profilePic"):
            b64 = data["profilePic"]
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > HEX_IMG_MAX: return jsonify({"error":"Profile pic too large (2MB)."}), 413
            pic_name = _hex_save_file(b64, ext, f"hexpfp_{rid}")
        # Banner
        banner_name = existing["banner_image"] if existing else ""
        if data.get("bannerImage"):
            b64 = data["bannerImage"]
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > HEX_IMG_MAX: return jsonify({"error":"Banner too large (2MB)."}), 413
            banner_name = _hex_save_file(b64, ext, f"hexbanner_{rid}")
        # Gallery images (up to 6)
        old_gallery = (existing["gallery"] if existing else "").split(",") if existing else []
        old_gallery = [i for i in old_gallery if i]
        new_imgs = []
        for b64 in (data.get("gallery") or [])[:6]:
            if not b64: continue
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > HEX_IMG_MAX: continue
            new_imgs.append(_hex_save_file(b64, ext, f"hexgallery_{rid}"))
        merged_gallery = (old_gallery + new_imgs)[:6]
        # Video
        video_name = existing["video"] if existing else ""
        if data.get("video"):
            vid = data["video"]
            raw = base64.b64decode(vid.split(",",1)[1] if "," in vid else vid)
            if len(raw) > HEX_VID_MAX: return jsonify({"error":"Video too large (20MB)."}), 413
            video_name = _hex_save_file(vid, ".mp4", f"hexvid_{rid}")
        if existing:
            conn.execute("UPDATE hex_profiles SET slogan=?,bio=?,banner_image=?,profile_pic=?,gallery=?,video=?,policy1=?,policy2=?,policy3=?,policy4=?,policy5=?,policy6=?,updated_at=datetime('now') WHERE res_id=?",
                         (slogan,bio,banner_name,pic_name,",".join(merged_gallery),video_name,*policies,rid))
        else:
            conn.execute("INSERT INTO hex_profiles (res_id,slogan,bio,banner_image,profile_pic,gallery,video,policy1,policy2,policy3,policy4,policy5,policy6) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (rid,slogan,bio,banner_name,pic_name,",".join(merged_gallery),video_name,*policies))
        conn.commit(); conn.close()
        return jsonify({"success":True})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error":f"Server error: {ex}"}), 500

@app.route("/api/hex/add-candidate", methods=["POST"])
def hex_add_candidate():
    """Any verified resident can self-nominate as a hexarchy candidate. One per res#."""
    try:
        data   = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        rid, real_name = _hex_auth_resident(res_id, pw_raw)
        if not rid:
            return jsonify({"error":"Authentication failed."}), 401
        primary = app.extensions.get('primary_election')
        if primary and rid not in primary.people():
            return jsonify(error='Pass the immigration interview before submitting a primary candidate profile.'), 403
        slogan   = str(data.get("slogan","")).strip()[:100]
        bio      = str(data.get("bio","")).strip()[:3600]
        policies = [(str(data.get(f"policy{i}","")).strip()[:60]) for i in range(1,7)]
        conn = _get_hex_db()
        existing = conn.execute("SELECT * FROM hex_profiles WHERE res_id=?", (rid,)).fetchone()
        # Profile pic
        pic_name = existing["profile_pic"] if existing else ""
        if data.get("profilePic"):
            b64 = data["profilePic"]
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > HEX_IMG_MAX: conn.close(); return jsonify({"error":"Profile pic too large (2MB)."}), 413
            pic_name = _hex_save_file(b64, ext, f"hexpfp_{rid}")
        # Banner
        banner_name = existing["banner_image"] if existing else ""
        if data.get("bannerImage"):
            b64 = data["bannerImage"]
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > HEX_IMG_MAX: conn.close(); return jsonify({"error":"Banner too large (2MB)."}), 413
            banner_name = _hex_save_file(b64, ext, f"hexbanner_{rid}")
        # Gallery
        old_gallery = [i for i in (existing["gallery"] if existing else "").split(",") if i]
        new_imgs = []
        for b64 in (data.get("gallery") or [])[:6]:
            if not b64: continue
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > HEX_IMG_MAX: continue
            new_imgs.append(_hex_save_file(b64, ext, f"hexgallery_{rid}"))
        merged_gallery = (old_gallery + new_imgs)[:6]
        # Video
        video_name = existing["video"] if existing else ""
        if data.get("video"):
            vid = data["video"]
            raw = base64.b64decode(vid.split(",",1)[1] if "," in vid else vid)
            if len(raw) > HEX_VID_MAX: conn.close(); return jsonify({"error":"Video too large (20MB)."}), 413
            video_name = _hex_save_file(vid, ".mp4", f"hexvid_{rid}")
        if existing:
            conn.execute("UPDATE hex_profiles SET slogan=?,bio=?,banner_image=?,profile_pic=?,gallery=?,video=?,policy1=?,policy2=?,policy3=?,policy4=?,policy5=?,policy6=?,updated_at=datetime('now') WHERE res_id=?",
                         (slogan,bio,banner_name,pic_name,",".join(merged_gallery),video_name,*policies,rid))
        else:
            conn.execute("INSERT INTO hex_profiles (res_id,slogan,bio,banner_image,profile_pic,gallery,video,policy1,policy2,policy3,policy4,policy5,policy6) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (rid,slogan,bio,banner_name,pic_name,",".join(merged_gallery),video_name,*policies))
        conn.commit(); conn.close()
        # Sync to election candidates table (upsert by res_num)
        try:
            with get_election_db() as ec:
                existing_cand = ec.execute("SELECT id FROM candidates WHERE res_num=?", (rid,)).fetchone()
                if existing_cand:
                    ec.execute("UPDATE candidates SET name=?,platform=? WHERE res_num=?",
                               (real_name, slogan or bio[:100], rid))
                else:
                    ec.execute("INSERT INTO candidates (name,platform,res_num,active) VALUES (?,?,?,0)",
                               (real_name, slogan or bio[:100], rid))
                ec.commit()
        except Exception as ce:
            print(f"[CANDIDATE SYNC] {ce}")
        return jsonify({"success":True})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error":f"Server error: {ex}"}), 500

@app.route("/api/hex/candidates", methods=["GET"])
def hex_get_candidates():
    """Return all self-nominated candidates (non-hexarchy residents with a hex profile)."""
    name_map = {r['res_num']: (r.get('first_name','')+' '+r.get('last_name','')).strip() for r in _get_all_active_residents()}
    conn = _get_hex_db()
    profiles = conn.execute("SELECT * FROM hex_profiles ORDER BY res_id").fetchall()
    conn.close()
    hex_ids = set()
    gov_conn = _res_db()
    if gov_conn:
        try:
            hex_ids = {row[0] for row in gov_conn.execute("SELECT res_num FROM gov_employees WHERE LOWER(hexarchy) IN ('yes','y','true','1') AND LOWER(active) IN ('yes','y','true','1')").fetchall()}
        finally:
            gov_conn.close()
    out = []
    for p in profiles:
        p = dict(p)
        rid = p.get("res_id") or p.get("res_num")
        if not rid or rid in hex_ids: continue
        out.append({
            "resId": rid,
            "name": name_map.get(rid, f"Res#{rid}"),
            "slogan": p["slogan"] or "",
            "bio": p["bio"] or "",
            "bannerImage": p["banner_image"] or "",
            "profilePic": p["profile_pic"] or "",
            "gallery": [i for i in (p["gallery"] or "").split(",") if i],
            "video": p["video"] or "",
            "policies": [p[f"policy{i}"] or "" for i in range(1,7)],
        })
    return jsonify({"candidates": out})
HEX_MEDIA_DIR = os.path.join(BULK_DATA, "Hex_Media")
HEX_DB_PATH   = os.path.join(BASE_DIR, "hexarchy.db")
HEX_IMG_MAX   = 2  * 1024 * 1024
HEX_VID_MAX   = 20 * 1024 * 1024

HEX_FORUM_CATEGORIES = [
    "Hexarchy Election","Taxes","Artistic Council","Development Council",
    "Education Council","Health Council","Panarchist Alliance",
    "Dogs and Cats","Criminal Court","Civil Court","Military Court"
]

def _get_hex_db():
    os.makedirs(HEX_MEDIA_DIR, exist_ok=True)
    conn = sqlite3.connect(HEX_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS hex_member_ratings (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            member_res INTEGER NOT NULL,
            rater_res  INTEGER NOT NULL,
            rating     INTEGER NOT NULL DEFAULT 5,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(member_res, rater_res)
        );
        CREATE TABLE IF NOT EXISTS hex_member_comments (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            member_res INTEGER NOT NULL,
            rater_res  INTEGER NOT NULL,
            display_name TEXT NOT NULL DEFAULT 'Anonymous',
            body       TEXT NOT NULL DEFAULT '',
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS hex_meetings (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            title        TEXT NOT NULL DEFAULT '',
            meeting_date TEXT NOT NULL DEFAULT '',
            description  TEXT NOT NULL DEFAULT '',
            banner_image TEXT NOT NULL DEFAULT '',
            youtube_url  TEXT NOT NULL DEFAULT '',
            created_by   INTEGER,
            created_at   TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS hex_schedule (
            id           INTEGER PRIMARY KEY DEFAULT 1,
            meeting_time TEXT NOT NULL DEFAULT '',
            meeting_day  TEXT NOT NULL DEFAULT '',
            meeting_location TEXT NOT NULL DEFAULT '',
            updated_by   INTEGER,
            updated_at   TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS hex_ideas (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            title        TEXT NOT NULL DEFAULT '',
            description  TEXT NOT NULL DEFAULT '',
            category     TEXT NOT NULL DEFAULT '',
            images       TEXT NOT NULL DEFAULT '',
            video        TEXT NOT NULL DEFAULT '',
            posted_by    INTEGER,
            poster_name  TEXT NOT NULL DEFAULT '',
            is_hexarchy  INTEGER NOT NULL DEFAULT 0,
            created_at   TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS hex_idea_comments (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            idea_id   INTEGER NOT NULL,
            res_id    INTEGER,
            name      TEXT NOT NULL DEFAULT 'Anonymous',
            body      TEXT NOT NULL DEFAULT '',
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS hex_profiles (
            res_id      INTEGER PRIMARY KEY,
            slogan      TEXT NOT NULL DEFAULT '',
            bio         TEXT NOT NULL DEFAULT '',
            banner_image TEXT NOT NULL DEFAULT '',
            profile_pic TEXT NOT NULL DEFAULT '',
            gallery     TEXT NOT NULL DEFAULT '',
            video       TEXT NOT NULL DEFAULT '',
            policy1     TEXT NOT NULL DEFAULT '',
            policy2     TEXT NOT NULL DEFAULT '',
            policy3     TEXT NOT NULL DEFAULT '',
            policy4     TEXT NOT NULL DEFAULT '',
            policy5     TEXT NOT NULL DEFAULT '',
            policy6     TEXT NOT NULL DEFAULT '',
            updated_at  TEXT DEFAULT (datetime('now'))
        );
    """)
    try: conn.execute("INSERT OR IGNORE INTO hex_schedule (id) VALUES (1)")
    except: pass
    conn.commit()
    if conn.execute("SELECT COUNT(*) FROM hex_ideas").fetchone()[0] == 0:
        _seed_hex_ideas(conn)
    return conn

def _seed_hex_ideas(conn):
    ideas = [
        ("Introduce a Monthly Community Newsletter","A monthly PDF or web newsletter summarising Ark governance decisions, council meeting notes, upcoming events, and resident spotlights. Editors rotate between willing residents. Costs minimal — one volunteer editor per month.","Hexarchy Election",1),
        ("Reduce Tax Rate for Low-Income Residents","Propose a sliding-scale tax system where residents earning below a threshold pay a reduced rate. Would require amendment to the tax code and approval from the Hexarchy. Supporting data from the last fiscal year shows 18% of residents qualify.","Taxes",0),
        ("Community Dog Park — East Courtyard","Designate the unused east courtyard as an off-leash dog park with a fence, water station, and waste bags. Estimated cost: $2,400. Could be partially funded through the Finance Project system.","Dogs and Cats",0),
        ("Ark Criminal Sentencing Guidelines Review","Current sentencing guidelines were written in Year 1 and have not been updated. Propose a full review by a panel of 3 judges + 2 residents to modernise the code and add proportionality standards.","Criminal Court",1),
        ("Annual Artistic Council Exhibition","A yearly public exhibition showcasing completed artistic projects. Held in the common hall over 3 days. Artists set up booths, the community votes on a favourite project, and the winner receives bonus Artist Points.","Artistic Council",0),
        ("Solar-Powered Street Lighting Expansion","The Development Council has assessed that 40% of walking paths are underlit after sunset. Propose installing 24 solar-powered LED path lights. Estimated cost: $3,800. Reduces safety incidents.","Development Council",1),
        ("Cat Adoption Programme with the Ark Dental Studio","Partner with a local rescue to allow residents to adopt cats. The Health Council would monitor animal welfare, and the Artistic Council would design adoption posters. No cost to the Ark.","Dogs and Cats",0),
        ("Panarchist Alliance Liaison Seat","Create a non-voting Panarchist Alliance liaison seat at Hexarchy meetings. The liaison would represent external partner communities and facilitate inter-community trade and knowledge sharing.","Panarchist Alliance",1),
        ("Mandatory Health Screening for New Residents","All new residents complete a basic health screening within 60 days of arrival. Results stay private but ensure the community health system can plan capacity. Estimated 30 minutes per screening.","Health Council",0),
        ("Civil Dispute Mediation Before Court Filing","Require a 2-session mediation process before any civil dispute can proceed to the Civil Court. Reduces court backlog. Mediators drawn from a trained volunteer pool.","Civil Court",0),
        ("Expand Middle School Curriculum to Include Coding","Add a 2-hour-per-week coding module to the middle school curriculum starting Grade 6. Partner with the Development Council for volunteer instructors. No additional cost if council members volunteer.","Education Council",1),
        ("Military Court Transparency Report","Publish an annual summary of Military Court cases — categories, outcomes, and appeal rates — with all personally identifying information removed. Improves public trust without compromising security.","Military Court",0),
    ]
    for i, (title, desc, cat, is_hex) in enumerate(ideas):
        conn.execute("INSERT INTO hex_ideas (title,description,category,posted_by,poster_name,is_hexarchy) VALUES (?,?,?,?,?,?)",
                     (title, desc, cat, 1, "Community Member" if not is_hex else "Hexarchy", is_hex))
    conn.commit()

def _hex_save_file(b64, ext, prefix):
    os.makedirs(HEX_MEDIA_DIR, exist_ok=True)
    data = b64.split(",",1)[1] if "," in b64 else b64
    fname = f"{prefix}_{uuid.uuid4().hex[:12]}{ext}"
    with open(os.path.join(HEX_MEDIA_DIR, fname), "wb") as f:
        f.write(base64.b64decode(data))
    return fname

def _get_hexarchy_members():
    """Returns list of active hexarchy members from gov_employees SQLite."""
    conn = _res_db()
    if not conn: return []
    try:
        rows = conn.execute(
            "SELECT res_num, position, salary FROM gov_employees WHERE active LIKE 'Yes%' AND LOWER(hexarchy) IN ('yes','y','true','1')"
        ).fetchall()
        conn.close()
    except: conn.close(); return []
    members = []
    for row in rows:
        r = _get_lookup_resident(row[0])
        name = r["name"] if r else f"Res#{row[0]}"
        members.append({"resId": row[0], "name": name, "position": row[1], "salary": row[2]})
    return members



def _hex_auth_resident(res_id, pw_raw):
    """Authenticate any resident. Returns (rid, name) or (None, None)."""
    r = _auth_resident(res_id, pw_raw)
    if not r: return None, None
    name = f"{r.get('first_name','')} {r.get('last_name','')}".strip()
    return int(r["res_num"]), name

# ── Ensure tables on startup ──────────────────────────────────────────────────
def _ensure_hex_idea_tables(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS hex_idea_votes (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            idea_id   INTEGER NOT NULL,
            res_id    INTEGER NOT NULL,
            score     INTEGER NOT NULL DEFAULT 5,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(idea_id, res_id)
        );
        CREATE TABLE IF NOT EXISTS hex_idea_comments_v2 (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            idea_id   INTEGER NOT NULL,
            res_id    INTEGER NOT NULL,
            display_name TEXT NOT NULL DEFAULT 'Anonymous',
            body      TEXT NOT NULL DEFAULT '',
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS hex_complaints (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            title       TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            category    TEXT NOT NULL DEFAULT '',
            images      TEXT NOT NULL DEFAULT '',
            video       TEXT NOT NULL DEFAULT '',
            posted_by   INTEGER,
            poster_name TEXT NOT NULL DEFAULT '',
            is_hexarchy INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS hex_complaint_votes (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            complaint_id INTEGER NOT NULL,
            token     TEXT NOT NULL DEFAULT '',
            score     INTEGER NOT NULL DEFAULT 5,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(complaint_id, token)
        );
        CREATE TABLE IF NOT EXISTS hex_complaint_comments (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            complaint_id INTEGER NOT NULL,
            display_name TEXT NOT NULL DEFAULT 'Anonymous',
            body      TEXT NOT NULL DEFAULT '',
            created_at TEXT DEFAULT (datetime('now'))
        );
    """)
    conn.commit()
    if conn.execute("SELECT COUNT(*) FROM hex_complaints").fetchone()[0] == 0:
        _seed_hex_complaints(conn)

def _seed_hex_complaints(conn):
    complaints = [
        ("Overflowing Bins Near Building C Entrance",
         "The waste bins beside Building C's main entrance have been consistently full for over two weeks, with rubbish spilling onto the path. Residents are walking around the mess. A collection schedule review or additional bin is needed.",
         "Garbage", 5, "Marcus R."),
        ("Noise from Late-Night Hexarchy Meetings",
         "Hexarchy meetings held after 10 PM in the common hall generate amplified discussion that carries into adjacent residential units. Three residents on the east side have reported disrupted sleep. Suggest meetings end by 9:30 PM or move to a soundproofed room.",
         "Noise", 3, "Community Member"),
        ("Website Search Function Returning Wrong Profiles",
         "The resident search on the citizen portal occasionally returns the wrong profile when two residents share a last name. This has caused at least one tax record to be sent to the incorrect party. Requires an urgent fix to the search logic.",
         "Website", 2, "T. Aldridge"),
        ("Chemical Smell from Maintenance Storage Room",
         "A persistent chemical odour has been coming from the maintenance storage room on Floor 2 since the new cleaning products were delivered. The smell permeates the corridor and is causing headaches for nearby residents. Please investigate proper ventilation or product substitution.",
         "Smell", 8, "Anonymous"),
        ("Inadequate Lighting on North Walking Path After Sunset",
         "Two of the three lamp posts along the north perimeter walking path have been out since late last month. Residents using the path after dark report feeling unsafe. Maintenance requests have been logged but no repair has been made.",
         "Misc", 6, "Resident #89"),
        ("Civil Court Filing Fees Are Inaccessible to Low-Income Residents",
         "The current civil court filing fee of $75 effectively prevents lower-income residents from pursuing legitimate grievances. The fee was set in Year 1 and has never been reviewed. Request a sliding-scale fee structure or fee waiver process be introduced.",
         "Civil Court", 4, "J. Novak"),
    ]
    for title, desc, cat, severity_hint, name in complaints:
        conn.execute(
            "INSERT INTO hex_complaints (title,description,category,posted_by,poster_name,is_hexarchy) VALUES (?,?,?,?,?,?)",
            (title, desc, cat, None, name, 0)
        )
    conn.commit()

HEX_COMPLAINT_CATEGORIES = [
    "Policing","Noise","Smell","Garbage",
    "Criminal Court","Civil Court","Military Court",
    "Website","Auditors","Misc"
]

@app.route("/api/hex/idea/<int:idea_id>", methods=["GET"])
def hex_get_idea(idea_id):
    conn = _get_hex_db(); _ensure_hex_idea_tables(conn)
    idea = conn.execute("SELECT * FROM hex_ideas WHERE id=?", (idea_id,)).fetchone()
    if not idea: conn.close(); return jsonify({"error":"Not found"}), 404
    comments = conn.execute("SELECT * FROM hex_idea_comments_v2 WHERE idea_id=? ORDER BY created_at ASC", (idea_id,)).fetchall()
    votes = conn.execute("SELECT AVG(score) as avg, COUNT(*) as cnt FROM hex_idea_votes WHERE idea_id=?", (idea_id,)).fetchone()
    conn.close()
    return jsonify({
        "id":idea["id"],"title":idea["title"],"description":idea["description"],
        "category":idea["category"],
        "images":[i for i in (idea["images"] or "").split(",") if i],
        "video":idea["video"] or "",
        "postedBy":idea["posted_by"],"posterName":idea["poster_name"],
        "isHexarchy":bool(idea["is_hexarchy"]),"createdAt":idea["created_at"],
        "avgScore":round(float(votes["avg"]),1) if votes["avg"] else None,
        "voteCount":votes["cnt"] or 0,
        "comments":[{"name":c["display_name"],"body":c["body"],"date":c["created_at"],"resId":c["res_id"]} for c in comments]
    })

@app.route("/api/hex/idea/vote", methods=["POST"])
def hex_idea_vote():
    data = request.get_json(force=True)
    rid, name = _hex_auth_resident(data.get("residentId"), data.get("password",""))
    if not rid: return jsonify({"error":"Login required to vote on ideas."}), 401
    idea_id = int(data.get("ideaId")); score = max(0, min(10, int(data.get("score",5))))
    conn = _get_hex_db(); _ensure_hex_idea_tables(conn)
    conn.execute("INSERT OR REPLACE INTO hex_idea_votes (idea_id,res_id,score) VALUES (?,?,?)", (idea_id, rid, score))
    conn.commit()
    votes = conn.execute("SELECT AVG(score) as avg, COUNT(*) as cnt FROM hex_idea_votes WHERE idea_id=?", (idea_id,)).fetchone()
    conn.close()
    return jsonify({"success":True,"avgScore":round(float(votes["avg"]),1),"voteCount":votes["cnt"]})

@app.route("/api/hex/idea/my-vote", methods=["POST"])
def hex_idea_my_vote():
    data = request.get_json(force=True)
    rid, _ = _hex_auth_resident(data.get("residentId"), data.get("password",""))
    if not rid: return jsonify({"score":None})
    idea_id = int(data.get("ideaId"))
    conn = _get_hex_db(); _ensure_hex_idea_tables(conn)
    r = conn.execute("SELECT score FROM hex_idea_votes WHERE idea_id=? AND res_id=?", (idea_id, rid)).fetchone()
    conn.close()
    return jsonify({"score": r["score"] if r else None})

@app.route("/api/hex/idea/comment", methods=["POST"])
def hex_idea_comment():
    data = request.get_json(force=True)
    rid, real_name = _hex_auth_resident(data.get("residentId"), data.get("password",""))
    if not rid: return jsonify({"error":"Login required to comment on ideas."}), 401
    idea_id = int(data.get("ideaId"))
    body = str(data.get("body","")).strip()[:600]
    if not body: return jsonify({"error":"Comment cannot be empty."}), 400
    display_name = str(data.get("displayName","Anonymous")).strip() or "Anonymous"
    conn = _get_hex_db(); _ensure_hex_idea_tables(conn)
    # Max 6 comments per res# per idea
    existing = conn.execute("SELECT COUNT(*) FROM hex_idea_comments_v2 WHERE idea_id=? AND res_id=?", (idea_id, rid)).fetchone()[0]
    if existing >= 6: conn.close(); return jsonify({"error":"Maximum 6 comments per idea."}), 400
    conn.execute("INSERT INTO hex_idea_comments_v2 (idea_id,res_id,display_name,body) VALUES (?,?,?,?)", (idea_id, rid, display_name, body))
    conn.commit(); conn.close()
    return jsonify({"success":True})

# ── Complaints ────────────────────────────────────────────────────────────────
@app.route("/api/hex/complaints", methods=["GET"])
def hex_list_complaints():
    conn = _get_hex_db(); _ensure_hex_idea_tables(conn)
    rows = conn.execute("""
        SELECT hc.*, COUNT(hcc.id) as comment_count, AVG(hcv.score) as avg_score
        FROM hex_complaints hc
        LEFT JOIN hex_complaint_comments hcc ON hcc.complaint_id=hc.id
        LEFT JOIN hex_complaint_votes hcv ON hcv.complaint_id=hc.id
        GROUP BY hc.id ORDER BY hc.created_at DESC
    """).fetchall()
    conn.close()
    return jsonify({"complaints":[{
        "id":r["id"],"title":r["title"],"description":r["description"],"category":r["category"],
        "images":[i for i in (r["images"] or "").split(",") if i],
        "video":r["video"] or "","postedBy":r["posted_by"],"posterName":r["poster_name"],
        "isHexarchy":bool(r["is_hexarchy"]),"createdAt":r["created_at"],
        "commentCount":r["comment_count"],"avgScore":round(float(r["avg_score"]),1) if r["avg_score"] else None
    } for r in rows]})

@app.route("/api/hex/complaint/<int:cid>", methods=["GET"])
def hex_get_complaint(cid):
    conn = _get_hex_db(); _ensure_hex_idea_tables(conn)
    c = conn.execute("SELECT * FROM hex_complaints WHERE id=?", (cid,)).fetchone()
    if not c: conn.close(); return jsonify({"error":"Not found"}), 404
    comments = conn.execute("SELECT * FROM hex_complaint_comments WHERE complaint_id=? ORDER BY created_at ASC", (cid,)).fetchall()
    votes = conn.execute("SELECT AVG(score) as avg, COUNT(*) as cnt FROM hex_complaint_votes WHERE complaint_id=?", (cid,)).fetchone()
    conn.close()
    return jsonify({
        "id":c["id"],"title":c["title"],"description":c["description"],"category":c["category"],
        "images":[i for i in (c["images"] or "").split(",") if i],
        "video":c["video"] or "","postedBy":c["posted_by"],"posterName":c["poster_name"],
        "isHexarchy":bool(c["is_hexarchy"]),"createdAt":c["created_at"],
        "avgScore":round(float(votes["avg"]),1) if votes["avg"] else None,
        "voteCount":votes["cnt"] or 0,
        "comments":[{"name":x["display_name"],"body":x["body"],"date":x["created_at"]} for x in comments]
    })

@app.route("/api/hex/complaint/create", methods=["POST"])
def hex_create_complaint():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        rid, poster_name = _hex_auth_resident(res_id, pw_raw)
        if not rid: return jsonify({"error":"Login required."}), 401
        title = str(data.get("title","")).strip()[:60]
        if not title: return jsonify({"error":"Title required."}), 400
        category = str(data.get("category","")).strip()
        if category not in HEX_COMPLAINT_CATEGORIES: return jsonify({"error":"Invalid category."}), 400
        img_names = []
        for b64 in (data.get("images") or [])[:6]:
            if not b64: continue
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > HEX_IMG_MAX: return jsonify({"error":"Image too large (max 2 MB)."}), 413
            img_names.append(_hex_save_file(b64, ext, "complaint_img"))
        video_name = ""
        vid = data.get("video","")
        if vid:
            raw = base64.b64decode(vid.split(",",1)[1] if "," in vid else vid)
            if len(raw) > HEX_VID_MAX: return jsonify({"error":"Video too large (max 20 MB)."}), 413
            video_name = _hex_save_file(vid, ".mp4", "complaint_vid")
        is_hex = 1 if _is_hexarchy_only(res_id, pw_raw) else 0
        conn = _get_hex_db(); _ensure_hex_idea_tables(conn)
        cur = conn.execute("INSERT INTO hex_complaints (title,description,category,images,video,posted_by,poster_name,is_hexarchy) VALUES (?,?,?,?,?,?,?,?)",
                     (title, str(data.get("description","")).strip()[:600], category,
                      ",".join(img_names), video_name, rid, poster_name, is_hex))
        conn.commit(); conn.close()
        return jsonify({"success":True,"complaintId":cur.lastrowid})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error":f"Server error: {ex}"}), 500

@app.route("/api/hex/complaint/vote", methods=["POST"])
def hex_complaint_vote():
    data = request.get_json(force=True)
    cid = int(data.get("complaintId")); score = max(0, min(10, int(data.get("score",5))))
    token = str(data.get("token","")).strip()[:64]
    if not token: return jsonify({"error":"Token required"}), 400
    conn = _get_hex_db(); _ensure_hex_idea_tables(conn)
    conn.execute("INSERT OR REPLACE INTO hex_complaint_votes (complaint_id,token,score) VALUES (?,?,?)", (cid, token, score))
    conn.commit()
    votes = conn.execute("SELECT AVG(score) as avg, COUNT(*) as cnt FROM hex_complaint_votes WHERE complaint_id=?", (cid,)).fetchone()
    conn.close()
    return jsonify({"success":True,"avgScore":round(float(votes["avg"]),1),"voteCount":votes["cnt"]})

@app.route("/api/hex/complaint/comment", methods=["POST"])
def hex_complaint_comment():
    data = request.get_json(force=True)
    cid = int(data.get("complaintId"))
    body = str(data.get("body","")).strip()[:600]
    if not body: return jsonify({"error":"Comment cannot be empty."}), 400
    display_name = str(data.get("name","Anonymous")).strip() or "Anonymous"
    conn = _get_hex_db(); _ensure_hex_idea_tables(conn)
    conn.execute("INSERT INTO hex_complaint_comments (complaint_id,display_name,body) VALUES (?,?,?)", (cid, display_name, body))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/hex/ideas", methods=["GET"])
def hex_list_ideas():
    try:
        conn = _get_hex_db()
        _ensure_hex_idea_tables(conn)
        ideas = conn.execute("""
            SELECT hi.*, COUNT(DISTINCT hic.id) as comment_count,
                   AVG(hiv.score) as avg_score
            FROM hex_ideas hi
            LEFT JOIN hex_idea_comments_v2 hic ON hic.idea_id=hi.id
            LEFT JOIN hex_idea_votes hiv ON hiv.idea_id=hi.id
            GROUP BY hi.id ORDER BY hi.created_at DESC
        """).fetchall()
        conn.close()
        return jsonify({"ideas":[{
            "id":r["id"],"title":r["title"],"description":r["description"],
            "category":r["category"],
            "images":[i for i in (r["images"] or "").split(",") if i],
            "video":r["video"] or "",
            "postedBy":r["posted_by"],"posterName":r["poster_name"],
            "isHexarchy":bool(r["is_hexarchy"]),"createdAt":r["created_at"],
            "commentCount":r["comment_count"],
            "avgScore":round(float(r["avg_score"]),1) if r["avg_score"] else None
        } for r in ideas]})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"ideas":[],"error":str(ex)})

@app.route("/api/hex/create-idea", methods=["POST"])
def hex_create_idea():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        # Must be a logged-in resident
        try: rid = int(res_id)
        except: return jsonify({"error":"Invalid ID"}), 400
        _r = _auth_resident(rid, pw_raw)
        if not _r: return jsonify({"error": "Auth failed"}), 401
        poster_name = f"{_r.get('first_name','')} {_r.get('last_name','')}".strip() or f"Res#{rid}"
        title = str(data.get("title","")).strip()[:60]
        if not title: return jsonify({"error":"Title required."}), 400
        category = str(data.get("category","")).strip()
        if category not in HEX_FORUM_CATEGORIES: return jsonify({"error":"Invalid category."}), 400
        img_names = []
        for b64 in (data.get("images") or [])[:6]:
            if not b64: continue
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > HEX_IMG_MAX: return jsonify({"error":"Image too large (max 2 MB)."}), 413
            img_names.append(_hex_save_file(b64, ext, "idea_img"))
        video_name = ""
        vid = data.get("video","")
        if vid:
            raw = base64.b64decode(vid.split(",",1)[1] if "," in vid else vid)
            if len(raw) > HEX_VID_MAX: return jsonify({"error":"Video too large (max 20 MB)."}), 413
            video_name = _hex_save_file(vid, ".mp4", "idea_vid")
        is_hex = 1 if _is_hexarchy_only(res_id, pw_raw) else 0
        conn = _get_hex_db()
        cur = conn.execute("INSERT INTO hex_ideas (title,description,category,images,video,posted_by,poster_name,is_hexarchy) VALUES (?,?,?,?,?,?,?,?)",
                     (title, str(data.get("description","")).strip()[:600], category,
                      ",".join(img_names), video_name, rid, poster_name, is_hex))
        conn.commit(); conn.close()
        return jsonify({"success":True,"ideaId":cur.lastrowid})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error":f"Server error: {ex}"}), 500

@app.route("/api/hex/media/<path:filename>")
def hex_media(filename):
    safe = os.path.basename(filename)
    fp = os.path.join(HEX_MEDIA_DIR, safe)
    if not os.path.exists(fp): return jsonify({"error":"Not found"}), 404
    ext = os.path.splitext(safe)[1].lower().lstrip(".")
    mime = {"jpg":"image/jpeg","jpeg":"image/jpeg","png":"image/png","mp4":"video/mp4"}.get(ext,"application/octet-stream")
    return send_from_directory(HEX_MEDIA_DIR, safe, mimetype=mime)

@app.route("/api/hex/members", methods=["GET"])
def hex_members():
    """Return all active hexarchy members with ratings."""
    members = _get_hexarchy_members()
    return jsonify({"members": members})

@app.route("/api/hex/highest-member", methods=["GET"])
def hex_highest_member():
    """Return res_id of the #1 ranked hexarchy member."""
    rid = _get_highest_hex_res_id()
    return jsonify({"resId": rid})

@app.route("/api/hex/member-flag-stats", methods=["GET"])
def hex_member_flag_stats():
    """Return flag counts per member from audit log."""
    try:
        conn = _get_audit_db() if '_get_audit_db' in dir() else None
        if not conn: return jsonify({"stats": {}})
        rows = conn.execute(
            "SELECT target_res_id, COUNT(*) cnt FROM hex_audit_log GROUP BY target_res_id"
        ).fetchall()
        conn.close()
        return jsonify({"stats": {str(r[0]): r[1] for r in rows}})
    except Exception as e:
        return jsonify({"stats": {}, "error": str(e)})

@app.route("/api/hex/meetings", methods=["GET"])
def hex_meetings():
    """Return all hexarchy meetings."""
    try:
        conn = _get_hex_db()
        rows = conn.execute(
            "SELECT * FROM hex_meetings ORDER BY meeting_date DESC"
        ).fetchall()
        conn.close()
        return jsonify({"meetings": [dict(r) for r in rows]})
    except Exception as e:
        return jsonify({"meetings": [], "error": str(e)})

@app.route("/api/hex/schedule", methods=["GET"])
def hex_schedule_get():
    """Return current meeting schedule."""
    try:
        conn = _get_hex_db()
        row = conn.execute("SELECT * FROM hex_schedule WHERE id=1").fetchone()
        conn.close()
        if row:
            return jsonify(dict(row))
        return jsonify({"meeting_time": "", "meeting_day": "", "meeting_location": ""})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/hex/set-schedule", methods=["POST"])
def hex_schedule_set():
    """Update meeting schedule. Hexarchy only."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    if not _is_hexarchy_only(res_id, pw_raw):
        return jsonify({"error": "Hexarchy access required."}), 403
    try:
        conn = _get_hex_db()
        conn.execute("""INSERT OR REPLACE INTO hex_schedule
            (id, meeting_time, meeting_day, meeting_location, updated_by)
            VALUES (1, ?, ?, ?, ?)""", (
            str(data.get("meeting_time","")).strip(),
            str(data.get("meeting_day","")).strip(),
            str(data.get("meeting_location","")).strip(),
            int(res_id)
        ))
        conn.commit(); conn.close()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/hex/add-meeting", methods=["POST"])
def hex_add_meeting():
    """Add a meeting record. Hexarchy only."""
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    if not _is_hexarchy_only(res_id, pw_raw):
        return jsonify({"error": "Hexarchy access required."}), 403
    try:
        conn = _get_hex_db()
        cur = conn.execute("""INSERT INTO hex_meetings
            (title, meeting_date, description, banner_image, youtube_url, created_by)
            VALUES (?,?,?,?,?,?)""", (
            str(data.get("title","")).strip(),
            str(data.get("meeting_date","")).strip(),
            str(data.get("description","")).strip(),
            str(data.get("banner_image","")).strip(),
            str(data.get("youtube_url","")).strip(),
            int(res_id)
        ))
        conn.commit()
        new_id = cur.lastrowid
        conn.close()
        return jsonify({"ok": True, "id": new_id})
    except Exception as e:
        return jsonify({"error": str(e)}), 500



# ── Hex Audit System ──────────────────────────────────────────────────────────
HEX_AUDIT_DB = os.path.join(BASE_DIR, "hex_audit.db")

def _get_audit_db():
    conn = sqlite3.connect(HEX_AUDIT_DB)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS hex_audit_log (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            changed_by_res INTEGER NOT NULL,
            changed_by_name TEXT NOT NULL DEFAULT '',
            action        TEXT NOT NULL DEFAULT '',
            target_res_id INTEGER,
            target_name   TEXT NOT NULL DEFAULT '',
            field_name    TEXT NOT NULL DEFAULT '',
            value_before  TEXT NOT NULL DEFAULT '',
            value_after   TEXT NOT NULL DEFAULT '',
            reverted_by   INTEGER,
            reverted_at   TEXT,
            created_at    TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS hex_audit_flags (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            audit_id   INTEGER NOT NULL,
            flagged_by INTEGER NOT NULL,
            flagger_name TEXT NOT NULL DEFAULT '',
            severity   INTEGER NOT NULL DEFAULT 5,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(audit_id, flagged_by)
        );
        CREATE TABLE IF NOT EXISTS hex_audit_comments (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            audit_id   INTEGER NOT NULL,
            display_name TEXT NOT NULL DEFAULT 'Anonymous',
            body       TEXT NOT NULL DEFAULT '',
            created_at TEXT DEFAULT (datetime('now'))
        );
    """)
    conn.commit()
    return conn

def hex_audit_log(changed_by_res, changed_by_name, action, target_res_id, target_name, field_name, value_before, value_after):
    """Call this whenever hexarchy changes something. Logs to hex_audit.db."""
    try:
        conn = _get_audit_db()
        conn.execute("INSERT INTO hex_audit_log (changed_by_res,changed_by_name,action,target_res_id,target_name,field_name,value_before,value_after) VALUES (?,?,?,?,?,?,?,?)",
                     (int(changed_by_res), str(changed_by_name), str(action), target_res_id,
                      str(target_name), str(field_name), str(value_before), str(value_after)))
        conn.commit(); conn.close()
    except Exception as ex:
        print(f"[AUDIT LOG ERROR] {ex}")

def _get_highest_hex_res_id():
    """Return the Res# of the #1 ranked hexarchy member ('1st Place')."""
    conn = _res_db()
    if not conn: return None
    try:
        rows = conn.execute(
            "SELECT res_num FROM gov_employees WHERE active LIKE 'Yes%' AND LOWER(position) LIKE '%1st place%'"
        ).fetchall()
        conn.close()
        return rows[0][0] if rows else None
    except: conn.close(); return None

@app.route("/audit/<int:audit_id>")
def audit_detail_page(audit_id):
    return Response(open(os.path.join(BASE_DIR,"templates","audit_detail.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/hex/audit", methods=["GET"])
def hex_audit_list():
    try:
        conn = _get_audit_db()
        rows = conn.execute("""
            SELECT al.*,
                   COUNT(DISTINCT af.id) as flag_count,
                   COALESCE(AVG(af.severity),0) as avg_severity
            FROM hex_audit_log al
            LEFT JOIN hex_audit_flags af ON af.audit_id=al.id
            GROUP BY al.id ORDER BY al.created_at DESC LIMIT 500
        """).fetchall()
        conn.close()
        return jsonify({"entries":[{
            "id":r["id"],"changedByRes":r["changed_by_res"],"changedByName":r["changed_by_name"],
            "action":r["action"],"targetResId":r["target_res_id"],"targetName":r["target_name"],
            "fieldName":r["field_name"],"valueBefore":r["value_before"],"valueAfter":r["value_after"],
            "revertedBy":r["reverted_by"],"revertedAt":r["reverted_at"],"createdAt":r["created_at"],
            "flagCount":r["flag_count"],"avgSeverity":round(float(r["avg_severity"]),1)
        } for r in rows]})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"entries":[], "error":str(ex)}), 200

@app.route("/api/hex/audit/<int:audit_id>", methods=["GET"])
def hex_audit_entry(audit_id):
    conn = _get_audit_db()
    r = conn.execute("SELECT * FROM hex_audit_log WHERE id=?", (audit_id,)).fetchone()
    if not r: conn.close(); return jsonify({"error":"Not found"}), 404
    flags = conn.execute("SELECT * FROM hex_audit_flags WHERE audit_id=? ORDER BY created_at DESC", (audit_id,)).fetchall()
    comments = conn.execute("SELECT * FROM hex_audit_comments WHERE audit_id=? ORDER BY created_at ASC", (audit_id,)).fetchall()
    conn.close()
    return jsonify({
        "id":r["id"],"changedByRes":r["changed_by_res"],"changedByName":r["changed_by_name"],
        "action":r["action"],"targetResId":r["target_res_id"],"targetName":r["target_name"],
        "fieldName":r["field_name"],"valueBefore":r["value_before"],"valueAfter":r["value_after"],
        "revertedBy":r["reverted_by"],"revertedAt":r["reverted_at"],"createdAt":r["created_at"],
        "flags":[{"flaggedBy":f["flagged_by"],"flaggerName":f["flagger_name"],"severity":f["severity"],"date":f["created_at"]} for f in flags],
        "comments":[{"name":c["display_name"],"body":c["body"],"date":c["created_at"]} for c in comments],
        "flagCount":len(flags),
        "avgSeverity":round(sum(f["severity"] for f in flags)/len(flags),1) if flags else 0,
    })

@app.route("/api/hex/audit/revert", methods=["POST"])
def hex_audit_revert():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    if not _is_hexarchy_only(res_id, pw_raw):
        return jsonify({"error":"Hexarchy only."}), 403
    try: rid = int(res_id)
    except: return jsonify({"error":"Invalid ID"}), 400
    highest = _get_highest_hex_res_id()
    if highest != rid:
        return jsonify({"error":"Only the highest-ranked hexarchy member can revert changes."}), 403
    audit_id = int(data.get("auditId"))
    conn = _get_audit_db()
    entry = conn.execute("SELECT * FROM hex_audit_log WHERE id=?", (audit_id,)).fetchone()
    if not entry: conn.close(); return jsonify({"error":"Audit entry not found."}), 404
    if entry["reverted_by"]: conn.close(); return jsonify({"error":"Already reverted."}), 400
    if int(entry["changed_by_res"]) == rid:
        conn.close(); return jsonify({"error":"You cannot revert your own changes."}), 403
    conn.execute("UPDATE hex_audit_log SET reverted_by=?,reverted_at=datetime('now') WHERE id=?", (rid, audit_id))
    conn.commit(); conn.close()
    # Log the revert itself
    info = _get_lookup_resident(rid)
    hex_name = info["name"] if info else f"Res#{rid}"
    hex_audit_log(rid, hex_name, "Revert", entry["target_res_id"], entry["target_name"],
                  entry["field_name"], entry["value_after"], entry["value_before"])
    return jsonify({"success":True})

@app.route("/api/hex/audit/flag", methods=["POST"])
def hex_audit_flag():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    if not _is_auditor_deputy_judge(res_id, pw_raw):
        return jsonify({"error":"Only auditors, deputies, and judges can flag changes."}), 403
    try: rid = int(res_id)
    except: return jsonify({"error":"Invalid ID"}), 400
    audit_id = int(data.get("auditId"))
    severity = max(1, min(10, int(data.get("severity",5))))
    info = _get_lookup_resident(rid)
    flagger_name = info["name"] if info else f"Res#{rid}"
    conn = _get_audit_db()
    try:
        conn.execute("INSERT OR REPLACE INTO hex_audit_flags (audit_id,flagged_by,flagger_name,severity) VALUES (?,?,?,?)",
                     (audit_id, rid, "Anonymous", severity))
        conn.commit()
    except Exception as ex:
        conn.close(); return jsonify({"error":str(ex)}), 500
    conn.close()
    return jsonify({"success":True})

@app.route("/api/hex/audit/comment", methods=["POST"])
def hex_audit_comment():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    if not res_id or not pw_raw:
        return jsonify({"error":"Login required to comment."}), 401
    if not _is_auditor_deputy_judge(res_id, pw_raw):
        return jsonify({"error":"Only auditors, deputies, and judges can comment."}), 403
    audit_id = int(data.get("auditId"))
    display_name = str(data.get("displayName","Anonymous")).strip() or "Anonymous"
    body = str(data.get("body","")).strip()[:600]
    if not body: return jsonify({"error":"Comment cannot be empty."}), 400
    conn = _get_audit_db()
    conn.execute("INSERT INTO hex_audit_comments (audit_id,display_name,body) VALUES (?,?,?)",
                 (audit_id, display_name, body))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/education-system")
def education_system_page():
    return Response(open(os.path.join(BASE_DIR,"templates","education_system.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/edu/<int:school_id>")
def school_detail_page(school_id):
    return Response(open(os.path.join(BASE_DIR,"templates","school_detail.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/edu/media/<path:filename>")
def edu_media(filename):
    safe = os.path.basename(filename)
    fp = os.path.join(EDU_DIR, safe)
    if not os.path.exists(fp): return jsonify({"error":"Not found"}), 404
    ext = os.path.splitext(safe)[1].lower().lstrip(".")
    mime_map = {"jpg":"image/jpeg","jpeg":"image/jpeg","png":"image/png","mp4":"video/mp4","pdf":"application/pdf"}
    mime = mime_map.get(ext, "application/octet-stream")
    # PDFs open inline in new tab
    resp = send_from_directory(EDU_DIR, safe, mimetype=mime)
    if ext == "pdf": resp.headers["Content-Disposition"] = "inline"
    return resp

@app.route("/api/edu/council-members", methods=["GET"])
def edu_council_members():
    return jsonify({"members": _get_council_members("education")})

def _is_edu_authorized(res_id, pw_raw):
    """Returns True if authenticated user is hexarchy or an education council member."""
    return _is_council_member(res_id, pw_raw, "education")

@app.route("/api/edu/auth-check", methods=["POST"])
def edu_auth_check():
    data = request.get_json(force=True)
    return jsonify({"authorized": _is_edu_authorized(data.get("residentId"), str(data.get("password","")).strip())})

@app.route("/api/edu/schools", methods=["GET"])
def edu_list_schools():
    conn = _get_edu_db()
    schools = conn.execute("SELECT * FROM schools ORDER BY name ASC").fetchall()
    out = [_school_dict(s, conn) for s in schools]
    conn.close()
    return jsonify({"schools": out})

@app.route("/api/edu/school/<int:school_id>", methods=["GET"])
def edu_get_school(school_id):
    conn = _get_edu_db()
    s = conn.execute("SELECT * FROM schools WHERE id=?", (school_id,)).fetchone()
    if not s: conn.close(); return jsonify({"error":"Not found"}), 404
    d = _school_dict(s, conn)
    ratings = conn.execute("SELECT display_name, stars, comment, created_at FROM school_ratings WHERE school_id=? ORDER BY created_at DESC", (school_id,)).fetchall()
    d["ratings"] = [{"name":r["display_name"],"stars":r["stars"],"comment":r["comment"],"date":r["created_at"]} for r in ratings]
    conn.close()
    return jsonify(d)

@app.route("/api/edu/create-school", methods=["POST"])
def edu_create_school():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_edu_authorized(res_id, pw_raw):
            return jsonify({"error":"Not authorized. Hexarchy and Education Council only."}), 403
        name = str(data.get("name","")).strip()
        if not name: return jsonify({"error":"School name required."}), 400
        img_names = []
        for b64 in (data.get("images") or [])[:6]:
            if not b64: continue
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > EDU_IMG_MAX: return jsonify({"error":"Image too large (max 2 MB)."}), 413
            img_names.append(_edu_save_file(b64, ext, "school_img"))
        video_name = ""
        vid = data.get("video","")
        if vid:
            raw = base64.b64decode(vid.split(",",1)[1] if "," in vid else vid)
            if len(raw) > EDU_VID_MAX: return jsonify({"error":"Video too large (max 20 MB)."}), 413
            video_name = _edu_save_file(vid, ".mp4", "school_vid")
        pdf_name = ""
        pdf = data.get("curriculumPdf","")
        if pdf:
            raw = base64.b64decode(pdf.split(",",1)[1] if "," in pdf else pdf)
            if len(raw) > EDU_PDF_MAX: return jsonify({"error":"PDF too large (max 10 MB)."}), 413
            pdf_name = _edu_save_file(pdf, ".pdf", "curriculum")
        conn = _get_edu_db()
        cur = conn.execute("""INSERT INTO schools
            (name,location,sqft,classrooms,total_students,grade_min,grade_max,description,
             images,video,curriculum_pdf,price_elementary,price_middle,price_high,is_public,created_by,corp_num)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (name, str(data.get("location","")).strip(),
             int(data.get("sqft",0) or 0), int(data.get("classrooms",0) or 0),
             int(data.get("totalStudents",0) or 0),
             int(data.get("gradeMin",1) or 1), int(data.get("gradeMax",12) or 12),
             str(data.get("description","")).strip()[:1200],
             ",".join(img_names), video_name, pdf_name,
             float(data["priceElementary"]) if data.get("priceElementary") not in (None,"") else None,
             float(data["priceMiddle"]) if data.get("priceMiddle") not in (None,"") else None,
             float(data["priceHigh"]) if data.get("priceHigh") not in (None,"") else None,
             1 if data.get("isPublic") else 0,
             int(res_id),
             int(data["corpNum"]) if data.get("corpNum") not in (None,"") else None))
        school_id = cur.lastrowid
        conn.commit(); conn.close()
        if _is_hexarchy_only(res_id, pw_raw):
            try:
                ci = _get_lookup_resident(int(res_id))
                cn = ci["name"] if ci else f"Res#{res_id}"
                hex_audit_log(int(res_id), cn, "School Created", None, str(data.get("name","School")), "school", "(new)", str(data.get("location","")))
            except Exception as _ae: print(f"[AUDIT] {_ae}")
        return jsonify({"success":True,"schoolId":school_id})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error":f"Server error: {ex}"}), 500

@app.route("/api/edu/update-school", methods=["POST"])
def edu_update_school():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_edu_authorized(res_id, pw_raw):
            return jsonify({"error":"Not authorized."}), 403
        school_id = int(data.get("schoolId"))
        conn = _get_edu_db()
        existing = conn.execute("SELECT * FROM schools WHERE id=?", (school_id,)).fetchone()
        if not existing: conn.close(); return jsonify({"error":"School not found."}), 404
        # Handle new images (merge with existing)
        old_imgs = [i for i in (existing["images"] or "").split(",") if i]
        new_imgs = []
        for b64 in (data.get("images") or [])[:6]:
            if not b64: continue
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > EDU_IMG_MAX: return jsonify({"error":"Image too large."}), 413
            new_imgs.append(_edu_save_file(b64, ext, "school_img"))
        merged_imgs = (old_imgs + new_imgs)[:6]
        # Replace images if explicitly passed as removeImages
        if data.get("replaceImages"): merged_imgs = new_imgs[:6]
        video_name = existing["video"] or ""
        if data.get("video"):
            raw = base64.b64decode(data["video"].split(",",1)[1] if "," in data["video"] else data["video"])
            if len(raw) > EDU_VID_MAX: return jsonify({"error":"Video too large."}), 413
            video_name = _edu_save_file(data["video"], ".mp4", "school_vid")
        pdf_name = existing["curriculum_pdf"] or ""
        if data.get("curriculumPdf"):
            raw = base64.b64decode(data["curriculumPdf"].split(",",1)[1] if "," in data["curriculumPdf"] else data["curriculumPdf"])
            if len(raw) > EDU_PDF_MAX: return jsonify({"error":"PDF too large."}), 413
            pdf_name = _edu_save_file(data["curriculumPdf"], ".pdf", "curriculum")
        conn.execute("""UPDATE schools SET name=?,location=?,sqft=?,classrooms=?,total_students=?,
            grade_min=?,grade_max=?,description=?,images=?,video=?,curriculum_pdf=?,
            price_elementary=?,price_middle=?,price_high=?,is_public=?,corp_num=?,updated_at=datetime('now') WHERE id=?""",
            (str(data.get("name",existing["name"])).strip(),
             str(data.get("location",existing["location"])).strip(),
             int(data.get("sqft",existing["sqft"]) or 0),
             int(data.get("classrooms",existing["classrooms"]) or 0),
             int(data.get("totalStudents",existing["total_students"]) or 0),
             int(data.get("gradeMin",existing["grade_min"]) or 1),
             int(data.get("gradeMax",existing["grade_max"]) or 12),
             str(data.get("description",existing["description"])).strip()[:1200],
             ",".join(merged_imgs), video_name, pdf_name,
             float(data["priceElementary"]) if data.get("priceElementary") not in (None,"") else None,
             float(data["priceMiddle"]) if data.get("priceMiddle") not in (None,"") else None,
             float(data["priceHigh"]) if data.get("priceHigh") not in (None,"") else None,
             1 if data.get("isPublic") else 0,
             int(data["corpNum"]) if data.get("corpNum") not in (None,"") else None,
             school_id))
        conn.commit(); conn.close()
        if _is_hexarchy_only(res_id, pw_raw):
            try:
                ci = _get_lookup_resident(int(res_id)); cn = ci["name"] if ci else f"Res#{res_id}"
                hex_audit_log(int(res_id), cn, "School Updated", None, str(data.get("name","")), "school", "(previous)", str(data.get("location","")))
            except Exception as _ae: print(f"[AUDIT] {_ae}")
        return jsonify({"success":True})
    except Exception as ex:
        return jsonify({"error":f"Server error: {ex}"}), 500

@app.route("/api/edu/rate-school", methods=["POST"])
def edu_rate_school():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    try: rid = int(res_id)
    except: return jsonify({"error":"Invalid ID"}), 400
    _r = _auth_resident(rid, pw_raw)
    if not _r: return jsonify({"error": "Auth failed"}), 401
    school_id = int(data.get("schoolId"))
    stars = int(data.get("stars",5))
    if stars < 1 or stars > 10: return jsonify({"error":"Rating must be 1–10"}), 400
    display_name = str(data.get("displayName","Anonymous")).strip() or "Anonymous"
    comment = str(data.get("comment","")).strip()[:500]
    conn = _get_edu_db()
    existing = conn.execute("SELECT id FROM school_ratings WHERE school_id=? AND res_id=?", (school_id, rid)).fetchone()
    if existing:
        conn.execute("UPDATE school_ratings SET stars=?,comment=?,display_name=?,created_at=datetime('now') WHERE school_id=? AND res_id=?",
                     (stars, comment, display_name, school_id, rid))
    else:
        conn.execute("INSERT INTO school_ratings (school_id,res_id,display_name,stars,comment) VALUES (?,?,?,?,?)",
                     (school_id, rid, display_name, stars, comment))
    conn.commit(); conn.close()
    return jsonify({"success":True, "updated": bool(existing)})

@app.route("/api/edu/my-rating/<int:school_id>", methods=["POST"])
def edu_my_rating(school_id):
    data = request.get_json(force=True)
    try: rid = int(data.get("residentId"))
    except: return jsonify({"rating":None})
    conn = _get_edu_db()
    r = conn.execute("SELECT * FROM school_ratings WHERE school_id=? AND res_id=?", (school_id, rid)).fetchone()
    conn.close()
    if not r: return jsonify({"rating":None})
    return jsonify({"rating":{"stars":r["stars"],"comment":r["comment"],"displayName":r["display_name"]}})

@app.route("/api/edu/schedule", methods=["GET"])
def edu_get_schedule():
    conn = _get_edu_db()
    row = conn.execute("SELECT * FROM edu_schedule WHERE id=1").fetchone()
    conn.close()
    if not row: return jsonify({"time":"","day":"","location":""})
    return jsonify({"time":row["meeting_time"],"day":row["meeting_day"],"location":row["meeting_location"]})

@app.route("/api/edu/set-schedule", methods=["POST"])
def edu_set_schedule():
    data = request.get_json(force=True)
    if not _is_council_member(data.get("residentId"), str(data.get("password","")), "education"):
        return jsonify({"error":"Not authorized."}), 403
    conn = _get_edu_db()
    conn.execute("UPDATE edu_schedule SET meeting_time=?,meeting_day=?,meeting_location=?,updated_by=?,updated_at=datetime('now') WHERE id=1",
                 (str(data.get("time","")).strip(), str(data.get("day","")).strip(),
                  str(data.get("location","")).strip(), int(data.get("residentId"))))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/edu/meetings", methods=["GET"])
def edu_get_meetings():
    conn = _get_edu_db()
    rows = conn.execute("SELECT * FROM edu_meetings ORDER BY meeting_date DESC, created_at DESC").fetchall()
    conn.close()
    return jsonify({"meetings":[{"id":r["id"],"title":r["title"],"date":r["meeting_date"],"description":r["description"],"bannerImage":r["banner_image"],"youtubeUrl":r["youtube_url"],"createdAt":r["created_at"]} for r in rows]})

@app.route("/api/edu/add-meeting", methods=["POST"])
def edu_add_meeting():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_council_member(res_id, pw_raw, "education"):
            return jsonify({"error":"Only Education Council members can add meetings."}), 403
        title = str(data.get("title","")).strip()
        if not title: return jsonify({"error":"Title is required."}), 400
        banner_name = ""
        b64 = data.get("bannerImage","")
        if b64:
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > EDU_IMG_MAX: return jsonify({"error":"Banner too large (max 2 MB)."}), 413
            banner_name = _edu_save_file(b64, ext, "edu_meeting_banner")
        conn = _get_edu_db()
        conn.execute("INSERT INTO edu_meetings (title,meeting_date,description,banner_image,youtube_url,created_by) VALUES (?,?,?,?,?,?)",
                     (title, str(data.get("meetingDate","")).strip(), str(data.get("description","")).strip()[:600],
                      banner_name, str(data.get("youtubeUrl","")).strip(), int(res_id)))
        conn.commit(); conn.close()
        return jsonify({"success":True})
    except Exception as ex:
        return jsonify({"error":f"Server error: {ex}"}), 500

# Update _get_council_members to also handle 'education'


FORUM_AVATARS = os.path.join(BULK_DATA, "Forum_Avatars")

# ── Health System ─────────────────────────────────────────────────────────────
HEALTH_DIR     = os.path.join(BULK_DATA, "Health_Media")
HEALTH_DB_PATH = os.path.join(BASE_DIR, "health.db")
HEALTH_IMG_MAX = 2  * 1024 * 1024
HEALTH_VID_MAX = 20 * 1024 * 1024
HEALTH_PDF_MAX = 10 * 1024 * 1024

def _get_health_db():
    os.makedirs(HEALTH_DIR, exist_ok=True)
    conn = sqlite3.connect(HEALTH_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS health_facilities (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            name           TEXT    NOT NULL DEFAULT '',
            facility_type  TEXT    NOT NULL DEFAULT 'Clinic',
            location       TEXT    NOT NULL DEFAULT '',
            sqft           INTEGER NOT NULL DEFAULT 0,
            rooms          INTEGER NOT NULL DEFAULT 0,
            patient_cap    INTEGER NOT NULL DEFAULT 0,
            description    TEXT    NOT NULL DEFAULT '',
            images         TEXT    NOT NULL DEFAULT '',
            video          TEXT    NOT NULL DEFAULT '',
            brochure_pdf   TEXT    NOT NULL DEFAULT '',
            price_hospital REAL    DEFAULT NULL,
            price_clinic   REAL    DEFAULT NULL,
            price_dentist  REAL    DEFAULT NULL,
            is_public      INTEGER NOT NULL DEFAULT 0,
            created_by     INTEGER,
            created_at     TEXT    DEFAULT (datetime('now')),
            updated_at     TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS health_ratings (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            facility_id  INTEGER NOT NULL,
            res_id       INTEGER NOT NULL,
            display_name TEXT    NOT NULL DEFAULT 'Anonymous',
            stars        INTEGER NOT NULL DEFAULT 5,
            comment      TEXT    NOT NULL DEFAULT '',
            created_at   TEXT    DEFAULT (datetime('now')),
            UNIQUE(facility_id, res_id)
        );
        CREATE TABLE IF NOT EXISTS health_meetings (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            title        TEXT    NOT NULL DEFAULT '',
            meeting_date TEXT    NOT NULL DEFAULT '',
            description  TEXT    NOT NULL DEFAULT '',
            banner_image TEXT    NOT NULL DEFAULT '',
            youtube_url  TEXT    NOT NULL DEFAULT '',
            created_by   INTEGER,
            created_at   TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS health_schedule (
            id           INTEGER PRIMARY KEY DEFAULT 1,
            meeting_time TEXT    NOT NULL DEFAULT '',
            meeting_day  TEXT    NOT NULL DEFAULT '',
            meeting_location TEXT NOT NULL DEFAULT '',
            updated_by   INTEGER,
            updated_at   TEXT    DEFAULT (datetime('now'))
        );
    """)
    try: conn.execute("INSERT OR IGNORE INTO health_schedule (id) VALUES (1)")
    except: pass
    conn.commit()
    # Migrations for existing DBs
    for col_def in [
        ("facility_type", "TEXT NOT NULL DEFAULT 'Clinic'"),
        ("brochure_pdf",  "TEXT NOT NULL DEFAULT ''"),
    ]:
        try: conn.execute(f"ALTER TABLE health_facilities ADD COLUMN {col_def[0]} {col_def[1]}")
        except: pass
    try: conn.execute("ALTER TABLE health_facilities ADD COLUMN corp_num INTEGER DEFAULT NULL")
    except: pass
    conn.commit()
    if conn.execute("SELECT COUNT(*) FROM health_facilities").fetchone()[0] == 0:
        _seed_health_facilities(conn)
    return conn

def _seed_health_facilities(conn):
    facilities = [
        {"name":"Ark Community Hospital","type":"Hospital","loc":"North Wing, Medical Complex","sqft":32000,"rooms":48,"cap":200,"public":1,
         "desc":"The Ark Community Hospital is the primary acute care facility serving all residents. It provides emergency services, surgical suites, inpatient wards, obstetrics, and a 24-hour emergency department. The hospital operates on a sliding-scale fee model, ensuring all residents have access to essential care regardless of financial situation. Departments include general medicine, surgery, paediatrics, maternity, diagnostics (X-ray, ultrasound, MRI), and a dedicated recovery ward. The hospital maintains a staff of 12 full-time physicians, 28 nurses, and a rotating roster of specialist consultants who visit bi-weekly.",
         "ph":800.0,"pc":None,"pd":None},
        {"name":"Hexagon Wellness Clinic","type":"Clinic","loc":"Central Campus, Ground Floor","sqft":4800,"rooms":12,"cap":60,"public":0,
         "desc":"Hexagon Wellness is a private general practice clinic offering preventive care, routine check-ups, chronic disease management, mental health counselling, and physiotherapy. The clinic operates on a membership model — residents pay a flat monthly fee for unlimited GP consultations, with additional fees for specialist referrals and diagnostic tests. Appointments are available same-day for members. The clinic also offers nutritional counselling, sleep studies, and an on-site dispensary. Hexagon Wellness prides itself on short wait times and a personalised approach to long-term resident health.",
         "ph":None,"pc":320.0,"pd":None},
        {"name":"Ark Dental Studio","type":"Dentist","loc":"East Annex, Building C","sqft":2200,"rooms":6,"cap":30,"public":0,
         "desc":"Ark Dental Studio provides comprehensive dental care including preventive check-ups, fillings, extractions, root canals, crowns, whitening, and orthodontic assessments. The practice is equipped with digital X-ray, an intraoral camera, and a chairside CAD/CAM system for same-day ceramic restorations. Two resident dentists and a dental hygienist operate the studio five days a week. Sedation options are available for anxious patients. The studio participates in the Ark community discount programme, offering reduced rates for children under 12 and elderly residents over 65.",
         "ph":None,"pc":None,"pd":180.0},
    ]
    for f in facilities:
        conn.execute("""INSERT INTO health_facilities
            (name,facility_type,location,sqft,rooms,patient_cap,description,images,video,brochure_pdf,
             price_hospital,price_clinic,price_dentist,is_public,created_by)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f["name"],f["type"],f["loc"],f["sqft"],f["rooms"],f["cap"],f["desc"],"","","",
             f["ph"],f["pc"],f["pd"],f["public"],1))
    conn.commit()

def _is_health_authorized(res_id, pw_raw):
    """Returns True if user is Hexarchy or Health Council member."""
    if not _auth_resident(res_id, pw_raw): return False
    return _is_hexarchy_only(res_id, pw_raw) or _is_council_member(res_id, pw_raw, "health")

def _health_save_file(b64, ext, prefix):
    os.makedirs(HEALTH_DIR, exist_ok=True)
    data = b64.split(",",1)[1] if "," in b64 else b64
    raw = base64.b64decode(data)
    fname = f"{prefix}_{uuid.uuid4().hex[:12]}{ext}"
    with open(os.path.join(HEALTH_DIR, fname), "wb") as f: f.write(raw)
    return fname

def _facility_dict(s, conn):
    avg_r = conn.execute("SELECT AVG(stars) as avg, COUNT(*) as cnt FROM health_ratings WHERE facility_id=?", (s["id"],)).fetchone()
    return {
        "id":s["id"],"name":s["name"],"facilityType":s["facility_type"],
        "location":s["location"],"sqft":s["sqft"],"rooms":s["rooms"],
        "totalStudents":s["patient_cap"],"gradeMin":1,"gradeMax":1,
        "description":s["description"],
        "images":[i for i in (s["images"] or "").split(",") if i],
        "video":s["video"] or "","brochurePdf":s["brochure_pdf"] or "",
        "priceHospital":s["price_hospital"],"priceClinic":s["price_clinic"],"priceDentist":s["price_dentist"],
        "isPublic":bool(s["is_public"]),
        "corpNum": s["corp_num"] if "corp_num" in s.keys() else None,
        "createdAt":s["created_at"],"updatedAt":s["updated_at"],
        "avgRating":round(avg_r["avg"],1) if avg_r["avg"] else None,
        "ratingCount":avg_r["cnt"] or 0,
    }

@app.route("/health")
def health_system_page():
    return Response(open(os.path.join(BASE_DIR,"templates","health_system.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/health/<int:facility_id>")
def health_detail_page(facility_id):
    return Response(open(os.path.join(BASE_DIR,"templates","health_detail.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/health/media/<path:filename>")
def health_media(filename):
    safe = os.path.basename(filename)
    fp = os.path.join(HEALTH_DIR, safe)
    if not os.path.exists(fp): return jsonify({"error":"Not found"}), 404
    ext = os.path.splitext(safe)[1].lower().lstrip(".")
    mime = {"jpg":"image/jpeg","jpeg":"image/jpeg","png":"image/png","mp4":"video/mp4","pdf":"application/pdf"}.get(ext,"application/octet-stream")
    resp = send_from_directory(HEALTH_DIR, safe, mimetype=mime)
    if ext == "pdf": resp.headers["Content-Disposition"] = "inline"
    return resp

@app.route("/api/health/council-members", methods=["GET"])
def health_council_members():
    return jsonify({"members": _get_council_members("health")})

@app.route("/api/health/auth-check", methods=["POST"])
def health_auth_check():
    data = request.get_json(force=True)
    return jsonify({"authorized": _is_health_authorized(data.get("residentId"), str(data.get("password","")).strip())})

@app.route("/api/health/facilities", methods=["GET"])
def health_list_facilities():
    conn = _get_health_db()
    rows = conn.execute("SELECT * FROM health_facilities ORDER BY name ASC").fetchall()
    out = [_facility_dict(r, conn) for r in rows]
    conn.close()
    return jsonify({"schools": out, "facilities": out})

@app.route("/api/health/facility/<int:fid>", methods=["GET"])
def health_get_facility(fid):
    conn = _get_health_db()
    s = conn.execute("SELECT * FROM health_facilities WHERE id=?", (fid,)).fetchone()
    if not s: conn.close(); return jsonify({"error":"Not found"}), 404
    d = _facility_dict(s, conn)
    ratings = conn.execute("SELECT display_name,stars,comment,created_at FROM health_ratings WHERE facility_id=? ORDER BY created_at DESC", (fid,)).fetchall()
    d["ratings"] = [{"name":r["display_name"],"stars":r["stars"],"comment":r["comment"],"date":r["created_at"]} for r in ratings]
    conn.close()
    return jsonify(d)

@app.route("/api/health/create-facility", methods=["POST"])
def health_create_facility():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_health_authorized(res_id, pw_raw):
            return jsonify({"error":"Not authorized. Hexarchy and Health Council only."}), 403
        name = str(data.get("name","")).strip()
        if not name: return jsonify({"error":"Facility name required."}), 400
        img_names = []
        for b64 in (data.get("images") or [])[:6]:
            if not b64: continue
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > HEALTH_IMG_MAX: return jsonify({"error":"Image too large (max 2 MB)."}), 413
            img_names.append(_health_save_file(b64, ext, "health_img"))
        video_name = ""
        if data.get("video"):
            raw = base64.b64decode(data["video"].split(",",1)[1] if "," in data["video"] else data["video"])
            if len(raw) > HEALTH_VID_MAX: return jsonify({"error":"Video too large (max 20 MB)."}), 413
            video_name = _health_save_file(data["video"], ".mp4", "health_vid")
        pdf_name = ""
        if data.get("brochurePdf"):
            raw = base64.b64decode(data["brochurePdf"].split(",",1)[1] if "," in data["brochurePdf"] else data["brochurePdf"])
            if len(raw) > HEALTH_PDF_MAX: return jsonify({"error":"PDF too large (max 10 MB)."}), 413
            pdf_name = _health_save_file(data["brochurePdf"], ".pdf", "health_pdf")
        conn = _get_health_db()
        cur = conn.execute("""INSERT INTO health_facilities
            (name,facility_type,location,sqft,rooms,patient_cap,description,images,video,brochure_pdf,
             price_hospital,price_clinic,price_dentist,is_public,created_by,corp_num)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (name, str(data.get("facilityType","Clinic")),
             str(data.get("location","")).strip(),
             int(data.get("sqft",0) or 0), int(data.get("classrooms",0) or 0),
             int(data.get("totalStudents",0) or 0),
             str(data.get("description","")).strip()[:1200],
             ",".join(img_names), video_name, pdf_name,
             float(data["priceHospital"]) if data.get("priceHospital") not in (None,"") else None,
             float(data["priceClinic"]) if data.get("priceClinic") not in (None,"") else None,
             float(data["priceDentist"]) if data.get("priceDentist") not in (None,"") else None,
             1 if data.get("isPublic") else 0, int(res_id),
             int(data["corpNum"]) if data.get("corpNum") not in (None,"") else None))
        fac_id = cur.lastrowid
        conn.commit(); conn.close()
        if _is_hexarchy_only(res_id, pw_raw):
            try:
                ci = _get_lookup_resident(int(res_id))
                cn = ci["name"] if ci else f"Res#{res_id}"
                hex_audit_log(int(res_id), cn, "Health Facility Created", None, str(data.get("name","Facility")), "facility", "(new)", str(data.get("facilityType","")) + " @ " + str(data.get("location","")))
            except Exception as _ae: print(f"[AUDIT] {_ae}")
        return jsonify({"success":True,"facilityId":fac_id})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error":f"Server error: {ex}"}), 500

@app.route("/api/health/update-facility", methods=["POST"])
def health_update_facility():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_health_authorized(res_id, pw_raw): return jsonify({"error":"Not authorized."}), 403
        fid = int(data.get("schoolId") or data.get("facilityId"))
        conn = _get_health_db()
        ex = conn.execute("SELECT * FROM health_facilities WHERE id=?", (fid,)).fetchone()
        if not ex: conn.close(); return jsonify({"error":"Facility not found."}), 404
        old_imgs = [i for i in (ex["images"] or "").split(",") if i]
        new_imgs = []
        for b64 in (data.get("images") or [])[:6]:
            if not b64: continue
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > HEALTH_IMG_MAX: return jsonify({"error":"Image too large."}), 413
            new_imgs.append(_health_save_file(b64, ext, "health_img"))
        merged = (old_imgs + new_imgs)[:6]
        vname = ex["video"] or ""
        if data.get("video"):
            raw = base64.b64decode(data["video"].split(",",1)[1] if "," in data["video"] else data["video"])
            if len(raw) > HEALTH_VID_MAX: return jsonify({"error":"Video too large."}), 413
            vname = _health_save_file(data["video"], ".mp4", "health_vid")
        pname = ex["brochure_pdf"] or ""
        if data.get("brochurePdf"):
            raw = base64.b64decode(data["brochurePdf"].split(",",1)[1] if "," in data["brochurePdf"] else data["brochurePdf"])
            if len(raw) > HEALTH_PDF_MAX: return jsonify({"error":"PDF too large."}), 413
            pname = _health_save_file(data["brochurePdf"], ".pdf", "health_pdf")
        conn.execute("""UPDATE health_facilities SET name=?,facility_type=?,location=?,sqft=?,rooms=?,patient_cap=?,
            description=?,images=?,video=?,brochure_pdf=?,price_hospital=?,price_clinic=?,price_dentist=?,
            is_public=?,corp_num=?,updated_at=datetime('now') WHERE id=?""",
            (str(data.get("name",ex["name"])).strip(),
             str(data.get("facilityType",ex["facility_type"])),
             str(data.get("location",ex["location"])).strip(),
             int(data.get("sqft",ex["sqft"]) or 0),
             int(data.get("classrooms",ex["rooms"]) or 0),
             int(data.get("totalStudents",ex["patient_cap"]) or 0),
             str(data.get("description",ex["description"])).strip()[:1200],
             ",".join(merged), vname, pname,
             float(data["priceHospital"]) if data.get("priceHospital") not in (None,"") else None,
             float(data["priceClinic"]) if data.get("priceClinic") not in (None,"") else None,
             float(data["priceDentist"]) if data.get("priceDentist") not in (None,"") else None,
             1 if data.get("isPublic") else 0,
             int(data["corpNum"]) if data.get("corpNum") not in (None,"") else None,
             fid))
        conn.commit(); conn.close()
        if _is_hexarchy_only(res_id, pw_raw):
            try:
                ci = _get_lookup_resident(int(res_id)); cn = ci["name"] if ci else f"Res#{res_id}"
                hex_audit_log(int(res_id), cn, "Health Facility Updated", None, str(data.get("name","")), "facility", "(previous)", str(data.get("facilityType",""))+" @ "+str(data.get("location","")))
            except Exception as _ae: print(f"[AUDIT] {_ae}")
        return jsonify({"success":True})
    except Exception as ex:
        return jsonify({"error":f"Server error: {ex}"}), 500

@app.route("/api/health/rate-facility", methods=["POST"])
def health_rate_facility():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    try: rid = int(res_id)
    except: return jsonify({"error":"Invalid ID"}), 400
    _r = _auth_resident(rid, pw_raw)
    if not _r: return jsonify({"error": "Auth failed"}), 401
    fid = int(data.get("schoolId") or data.get("facilityId"))
    stars = max(1,min(10,int(data.get("stars",5))))
    display_name = str(data.get("displayName","Anonymous")).strip() or "Anonymous"
    comment = str(data.get("comment","")).strip()[:500]
    conn = _get_health_db()
    existing = conn.execute("SELECT id FROM health_ratings WHERE facility_id=? AND res_id=?", (fid, rid)).fetchone()
    if existing:
        conn.execute("UPDATE health_ratings SET stars=?,comment=?,display_name=?,created_at=datetime('now') WHERE facility_id=? AND res_id=?",
                     (stars, comment, display_name, fid, rid))
    else:
        conn.execute("INSERT INTO health_ratings (facility_id,res_id,display_name,stars,comment) VALUES (?,?,?,?,?)",
                     (fid, rid, display_name, stars, comment))
    conn.commit(); conn.close()
    return jsonify({"success":True,"updated":bool(existing)})

@app.route("/api/health/my-rating/<int:fid>", methods=["POST"])
def health_my_rating(fid):
    data = request.get_json(force=True)
    try: rid = int(data.get("residentId"))
    except: return jsonify({"rating":None})
    conn = _get_health_db()
    r = conn.execute("SELECT * FROM health_ratings WHERE facility_id=? AND res_id=?", (fid, rid)).fetchone()
    conn.close()
    if not r: return jsonify({"rating":None})
    return jsonify({"rating":{"stars":r["stars"],"comment":r["comment"],"displayName":r["display_name"]}})

@app.route("/api/health/schedule", methods=["GET"])
def health_get_schedule():
    conn = _get_health_db()
    row = conn.execute("SELECT * FROM health_schedule WHERE id=1").fetchone()
    conn.close()
    if not row: return jsonify({"time":"","day":"","location":""})
    return jsonify({"time":row["meeting_time"],"day":row["meeting_day"],"location":row["meeting_location"]})

@app.route("/api/health/set-schedule", methods=["POST"])
def health_set_schedule():
    data = request.get_json(force=True)
    if not _is_council_member(data.get("residentId"), str(data.get("password","")), "health"):
        return jsonify({"error":"Not authorized."}), 403
    conn = _get_health_db()
    conn.execute("UPDATE health_schedule SET meeting_time=?,meeting_day=?,meeting_location=?,updated_by=?,updated_at=datetime('now') WHERE id=1",
                 (str(data.get("time","")).strip(), str(data.get("day","")).strip(),
                  str(data.get("location","")).strip(), int(data.get("residentId"))))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/health/meetings", methods=["GET"])
def health_get_meetings():
    conn = _get_health_db()
    rows = conn.execute("SELECT * FROM health_meetings ORDER BY meeting_date DESC, created_at DESC").fetchall()
    conn.close()
    return jsonify({"meetings":[{"id":r["id"],"title":r["title"],"date":r["meeting_date"],"description":r["description"],"bannerImage":r["banner_image"],"youtubeUrl":r["youtube_url"],"createdAt":r["created_at"]} for r in rows]})

@app.route("/api/health/add-meeting", methods=["POST"])
def health_add_meeting():
    try:
        data = request.get_json(force=True)
        res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
        if not _is_council_member(res_id, pw_raw, "health"):
            return jsonify({"error":"Only Health Council members can add meetings."}), 403
        title = str(data.get("title","")).strip()
        if not title: return jsonify({"error":"Title required."}), 400
        banner_name = ""
        b64 = data.get("bannerImage","")
        if b64:
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > HEALTH_IMG_MAX: return jsonify({"error":"Banner too large."}), 413
            banner_name = _health_save_file(b64, ext, "health_mtg_banner")
        conn = _get_health_db()
        conn.execute("INSERT INTO health_meetings (title,meeting_date,description,banner_image,youtube_url,created_by) VALUES (?,?,?,?,?,?)",
                     (title, str(data.get("meetingDate","")).strip(), str(data.get("description","")).strip()[:600],
                      banner_name, str(data.get("youtubeUrl","")).strip(), int(res_id)))
        conn.commit(); conn.close()
        return jsonify({"success":True})
    except Exception as ex:
        return jsonify({"error":f"Server error: {ex}"}), 500


os.makedirs(FORUM_MEDIA,   exist_ok=True)
os.makedirs(FORUM_AVATARS, exist_ok=True)

def get_forum_db():
    conn = sqlite3.connect(FORUM_DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def _init_forum_db():
    with get_forum_db() as c:
        c.executescript("""
          CREATE TABLE IF NOT EXISTS forum_profiles (
            res_id INTEGER PRIMARY KEY,
            forum_username TEXT NOT NULL,
            avatar_filename TEXT DEFAULT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
          );
          CREATE UNIQUE INDEX IF NOT EXISTS idx_forum_username ON forum_profiles(forum_username);

          CREATE TABLE IF NOT EXISTS forum_posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            res_id INTEGER NOT NULL,
            content TEXT NOT NULL DEFAULT '',
            media_filename TEXT DEFAULT NULL,
            media_type TEXT DEFAULT NULL,
            is_retweet INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
          );
          CREATE INDEX IF NOT EXISTS idx_fp_res ON forum_posts(res_id);
          CREATE INDEX IF NOT EXISTS idx_fp_created ON forum_posts(created_at);

          CREATE TABLE IF NOT EXISTS forum_likes (
            post_id INTEGER NOT NULL,
            res_id INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (post_id, res_id)
          );

          CREATE TABLE IF NOT EXISTS forum_retweets (
            post_id INTEGER NOT NULL,
            res_id INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (post_id, res_id)
          );

          CREATE TABLE IF NOT EXISTS forum_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL,
            res_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
          );
          CREATE INDEX IF NOT EXISTS idx_fc_post ON forum_comments(post_id);

          CREATE TABLE IF NOT EXISTS forum_follows (
            follower_res_id INTEGER NOT NULL,
            following_res_id INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (follower_res_id, following_res_id)
          );

          CREATE TABLE IF NOT EXISTS forum_blocks (
            blocker_res_id INTEGER NOT NULL,
            blocked_res_id INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (blocker_res_id, blocked_res_id)
          );

          CREATE TABLE IF NOT EXISTS forum_dms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_res_id INTEGER NOT NULL,
            receiver_res_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            read INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
          );
          CREATE INDEX IF NOT EXISTS idx_fdm_pair ON forum_dms(sender_res_id, receiver_res_id);
          CREATE INDEX IF NOT EXISTS idx_fdm_recv ON forum_dms(receiver_res_id, read);

          CREATE TABLE IF NOT EXISTS forum_views (
            post_id INTEGER NOT NULL,
            res_id INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (post_id, res_id)
          );
          CREATE INDEX IF NOT EXISTS idx_fv_post ON forum_views(post_id);

          CREATE TABLE IF NOT EXISTS forum_moderators (
            res_id INTEGER PRIMARY KEY,
            appointed_by INTEGER NOT NULL,
            appointed_at TEXT DEFAULT (datetime('now'))
          );

          CREATE TABLE IF NOT EXISTS forum_bans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_res_id INTEGER NOT NULL,
            mod_res_id INTEGER NOT NULL,
            reason TEXT DEFAULT '',
            duration_days INTEGER DEFAULT NULL,
            expires_at TEXT DEFAULT NULL,
            is_permanent INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now')),
            active INTEGER DEFAULT 1
          );
          CREATE INDEX IF NOT EXISTS idx_fb_target ON forum_bans(target_res_id, active);

          CREATE TABLE IF NOT EXISTS forum_mod_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mod_res_id INTEGER NOT NULL,
            action_type TEXT NOT NULL,
            target_res_id INTEGER DEFAULT NULL,
            post_id INTEGER DEFAULT NULL,
            created_at TEXT DEFAULT (datetime('now'))
          );
          CREATE INDEX IF NOT EXISTS idx_fma_mod ON forum_mod_actions(mod_res_id, created_at);
        """)
        try: c.execute("ALTER TABLE forum_profiles ADD COLUMN last_appearance_change TEXT DEFAULT NULL")
        except: pass
        c.commit()

def _forum_auth(data):
    """Forum auth — returns res_id int on success, None on failure."""
    res_id = data.get("residentId") or data.get("resident_id")
    pw_raw = str(data.get("password","")).strip()
    r = _auth_resident(res_id, pw_raw)
    if not r: return None
    return int(r["res_num"])

def _forum_ensure_profile(res_id, conn):
    """Create a default forum profile if not exists."""
    row = conn.execute("SELECT * FROM forum_profiles WHERE res_id=?", (res_id,)).fetchone()
    if row:
        return dict(row)
    # Generate default username from resident data
    _rl = _get_lookup_resident(res_id)
    username = _rl["name"] if _rl else f"Resident{res_id}"

    conn.execute("INSERT INTO forum_profiles (res_id, forum_username) VALUES (?,?)", (res_id, username))
    conn.commit()
    return dict(conn.execute("SELECT * FROM forum_profiles WHERE res_id=?", (res_id,)).fetchone())

def _forum_profile_dict(row):
    if not row: return None
    d = dict(row)
    return {'res_id': d['res_id'], 'forum_username': d['forum_username'], 'avatar_filename': d.get('avatar_filename')}

def _forum_enrich_posts(posts, viewer_res_id, conn):
    """Add counts, profile info, and viewer flags to post list."""
    result = []
    for p in posts:
        pid = p['id']
        likes   = conn.execute("SELECT COUNT(*) FROM forum_likes WHERE post_id=?", (pid,)).fetchone()[0]
        rts     = conn.execute("SELECT COUNT(*) FROM forum_retweets WHERE post_id=?", (pid,)).fetchone()[0]
        cms     = conn.execute("SELECT COUNT(*) FROM forum_comments WHERE post_id=?", (pid,)).fetchone()[0]
        views   = conn.execute("SELECT COUNT(*) FROM forum_views WHERE post_id=?", (pid,)).fetchone()[0]
        liked   = bool(conn.execute("SELECT 1 FROM forum_likes WHERE post_id=? AND res_id=?", (pid, viewer_res_id)).fetchone())
        rted    = bool(conn.execute("SELECT 1 FROM forum_retweets WHERE post_id=? AND res_id=?", (pid, viewer_res_id)).fetchone())
        follows = bool(conn.execute("SELECT 1 FROM forum_follows WHERE follower_res_id=? AND following_res_id=?", (viewer_res_id, p['res_id'])).fetchone())
        profile_row = conn.execute("SELECT * FROM forum_profiles WHERE res_id=?", (p['res_id'],)).fetchone()
        profile = _forum_profile_dict(profile_row) if profile_row else {'res_id': p['res_id'], 'forum_username': f"Resident{p['res_id']}", 'avatar_filename': None}
        # Add moderator badge and follower count for algo scoring
        if profile:
            is_mod = bool(conn.execute("SELECT 1 FROM forum_moderators WHERE res_id=?", (p['res_id'],)).fetchone())
            profile['_is_moderator'] = is_mod
            profile['_follower_count'] = conn.execute(
                "SELECT COUNT(*) FROM forum_follows WHERE following_res_id=?", (p['res_id'],)).fetchone()[0]
        result.append({
            'id': pid, 'res_id': p['res_id'], 'content': p['content'],
            'media_filename': p['media_filename'], 'media_type': p['media_type'],
            'is_retweet': p['is_retweet'], 'created_at': p['created_at'],
            'likes_count': likes, 'retweets_count': rts, 'comments_count': cms, 'views_count': views,
            'user_liked': liked, 'user_retweeted': rted, 'user_follows': follows,
            'profile': profile,
        })
    return result

# ── Routes ─────────────────────────────────────────────────────────────────────
@app.route("/forum")
def forum_page():
    return Response(open(os.path.join(BASE_DIR,"templates","forum.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/forum/profile/get", methods=["POST"])
def forum_profile_get():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    with get_forum_db() as conn:
        profile = _forum_ensure_profile(res_id, conn)
    return jsonify({"profile": _forum_profile_dict(profile)})

@app.route("/api/forum/profile/update", methods=["POST"])
def forum_profile_update():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    username = str(data.get('forumUsername', '')).strip()
    avatar_data = data.get('avatarData')
    if not username: return jsonify({"error": "Username required"}), 400
    if len(username) < 2 or len(username) > 30:
        return jsonify({"error": "Username must be 2-30 characters"}), 400
    import re as _re
    if not _re.match(r'^[\w\s.\-]+$', username):
        return jsonify({"error": "Username contains invalid characters"}), 400
    APPEARANCE_COOLDOWN_DAYS = 90  # 3 months
    with get_forum_db() as conn:
        _forum_ensure_profile(res_id, conn)
        # Check 3-month cooldown
        cooldown_row = conn.execute("SELECT last_appearance_change FROM forum_profiles WHERE res_id=?", (res_id,)).fetchone()
        if cooldown_row and cooldown_row[0]:
            import datetime as _dt
            last_change = _dt.datetime.strptime(cooldown_row[0], "%Y-%m-%d %H:%M:%S")
            days_since = (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - last_change).days
            if days_since < APPEARANCE_COOLDOWN_DAYS:
                days_left = APPEARANCE_COOLDOWN_DAYS - days_since
                return jsonify({"error": f"Appearance can only be changed once every 3 months. {days_left} day(s) remaining."}), 429
        existing = conn.execute("SELECT res_id FROM forum_profiles WHERE forum_username=? AND res_id!=?", (username, res_id)).fetchone()
        if existing: return jsonify({"error": "Username already taken"}), 400
        avatar_filename = None
        if avatar_data:
            try:
                if ',' in avatar_data:
                    header, b64 = avatar_data.split(',', 1)
                else:
                    b64 = avatar_data
                img_bytes = base64.b64decode(b64)
                if len(img_bytes) > 2*1024*1024:
                    return jsonify({"error": "Avatar image too large (max 2MB)"}), 400
                ext = 'jpg'
                ts = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).strftime('%Y%m%d%H%M%S%f')
                avatar_filename = f"av_{res_id}_{ts}.{ext}"
                with open(os.path.join(FORUM_AVATARS, avatar_filename), 'wb') as f:
                    f.write(img_bytes)
                # Remove old avatar
                old = conn.execute("SELECT avatar_filename FROM forum_profiles WHERE res_id=?", (res_id,)).fetchone()
                if old and old[0] and old[0] != avatar_filename:
                    try: os.remove(os.path.join(FORUM_AVATARS, old[0]))
                    except: pass
            except Exception as e:
                return jsonify({"error": f"Avatar error: {e}"}), 400
        if avatar_filename:
            conn.execute("UPDATE forum_profiles SET forum_username=?, avatar_filename=?, updated_at=datetime('now'), last_appearance_change=datetime('now') WHERE res_id=?",
                         (username, avatar_filename, res_id))
        else:
            conn.execute("UPDATE forum_profiles SET forum_username=?, updated_at=datetime('now'), last_appearance_change=datetime('now') WHERE res_id=?",
                         (username, res_id))
        conn.commit()
        profile = dict(conn.execute("SELECT * FROM forum_profiles WHERE res_id=?", (res_id,)).fetchone())
    return jsonify({"profile": _forum_profile_dict(profile)})

@app.route("/api/forum/profile/cooldown", methods=["POST"])
def forum_profile_cooldown():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    COOLDOWN_DAYS = 90
    with get_forum_db() as conn:
        _forum_ensure_profile(res_id, conn)
        row = conn.execute("SELECT last_appearance_change FROM forum_profiles WHERE res_id=?", (res_id,)).fetchone()
    if row and row[0]:
        import datetime as _dt
        last = _dt.datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
        days_since = (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - last).days
        days_left = max(0, COOLDOWN_DAYS - days_since)
        can_change = days_left == 0
        return jsonify({"canChange": can_change, "daysLeft": days_left, "lastChange": row[0]})
    return jsonify({"canChange": True, "daysLeft": 0, "lastChange": None})

@app.route("/api/forum/profile/view", methods=["POST"])
def forum_profile_view():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    target_res_id = int(data.get('targetResId', 0))
    with get_forum_db() as conn:
        _forum_ensure_profile(target_res_id, conn)
        prow = conn.execute("SELECT * FROM forum_profiles WHERE res_id=?", (target_res_id,)).fetchone()
        profile = _forum_profile_dict(prow)
        posts_raw = conn.execute(
            "SELECT * FROM forum_posts WHERE res_id=? ORDER BY created_at DESC LIMIT 10", (target_res_id,)
        ).fetchall()
        posts = _forum_enrich_posts([dict(r) for r in posts_raw], res_id, conn)
        is_following = bool(conn.execute(
            "SELECT 1 FROM forum_follows WHERE follower_res_id=? AND following_res_id=?", (res_id, target_res_id)
        ).fetchone())
        is_blocked = bool(conn.execute(
            "SELECT 1 FROM forum_blocks WHERE blocker_res_id=? AND blocked_res_id=?", (res_id, target_res_id)
        ).fetchone())
        followers_count = conn.execute(
            "SELECT COUNT(*) FROM forum_follows WHERE following_res_id=?", (target_res_id,)
        ).fetchone()[0]
        following_count = conn.execute(
            "SELECT COUNT(*) FROM forum_follows WHERE follower_res_id=?", (target_res_id,)
        ).fetchone()[0]
        # Moderator badge
        is_mod = bool(conn.execute("SELECT 1 FROM forum_moderators WHERE res_id=?", (target_res_id,)).fetchone())
        if profile: profile['_is_moderator'] = is_mod
        # Ban info (for moderators viewing someone)
        now_iso = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).isoformat()
        ban_row = conn.execute("""
            SELECT * FROM forum_bans WHERE target_res_id=? AND active=1
              AND (is_permanent=1 OR expires_at > ?) ORDER BY id DESC LIMIT 1
        """, (target_res_id, now_iso)).fetchone()
        ban_info = dict(ban_row) if ban_row else None
        if profile: profile['_ban'] = ban_info
    return jsonify({"profile": profile, "posts": posts, "is_following": is_following,
                    "is_blocked": is_blocked, "followers_count": followers_count,
                    "following_count": following_count})

@app.route("/api/forum/profile/find", methods=["POST"])
def forum_profile_find():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    username = str(data.get('forumUsername', '')).strip()
    with get_forum_db() as conn:
        row = conn.execute("SELECT * FROM forum_profiles WHERE forum_username=?", (username,)).fetchone()
        if not row: return jsonify({"error": "User not found"}), 404
    return jsonify({"profile": _forum_profile_dict(dict(row))})

@app.route("/api/forum/avatar/<filename>")
def forum_avatar(filename):
    safe = os.path.basename(filename)
    path = os.path.join(FORUM_AVATARS, safe)
    if not os.path.exists(path): return '', 404
    return send_from_directory(FORUM_AVATARS, safe)

@app.route("/api/forum/media/<filename>")
def forum_media(filename):
    safe = os.path.basename(filename)
    path = os.path.join(FORUM_MEDIA, safe)
    if not os.path.exists(path): return '', 404
    mt, _ = mimetypes.guess_type(safe)
    return send_from_directory(FORUM_MEDIA, safe, mimetype=mt or 'application/octet-stream')

@app.route("/api/forum/posts/create", methods=["POST"])
def forum_post_create():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    content = str(data.get('content', '')).strip()
    media_data = data.get('mediaData')
    media_type_raw = str(data.get('mediaType', '')).strip()
    if not content and not media_data:
        return jsonify({"error": "Post must have content or media"}), 400
    if len(content) > 300:
        return jsonify({"error": "Max 300 characters"}), 400
    # Check if user is banned from posting
    ban = _get_ban(res_id)
    if ban:
        if ban['is_permanent']:
            return jsonify({"error": "You are permanently banned from posting.", "banned": True}), 403
        return jsonify({"error": f"You are banned from posting until {ban['expires_at'][:10]}.", "banned": True}), 403
    media_filename = None
    media_type_str = None
    if media_data:
        try:
            if ',' in media_data:
                header, b64 = media_data.split(',', 1)
            else:
                b64 = media_data
            file_bytes = base64.b64decode(b64)
            is_video = media_type_raw == 'video'
            is_png = 'png' in (media_data[:30] if ',' not in media_data else media_data.split(',')[0]).lower() or (isinstance(header if ',' in media_data else '', str) and 'png' in (header if ',' in media_data else '').lower())
            max_size = 10*1024*1024 if is_video else 2*1024*1024
            if len(file_bytes) > max_size:
                return jsonify({"error": f"Media too large (max {'10MB' if is_video else '2MB'})"}), 400
            if is_video: ext = 'mp4'
            elif is_png: ext = 'png'
            else: ext = 'jpg'
            ts = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).strftime('%Y%m%d%H%M%S%f')
            media_filename = f"post_{res_id}_{ts}.{ext}"
            with open(os.path.join(FORUM_MEDIA, media_filename), 'wb') as f:
                f.write(file_bytes)
            media_type_str = 'video' if is_video else 'image'
        except Exception as e:
            return jsonify({"error": f"Media error: {e}"}), 400
    with get_forum_db() as conn:
        _forum_ensure_profile(res_id, conn)
        cur = conn.execute(
            "INSERT INTO forum_posts (res_id, content, media_filename, media_type) VALUES (?,?,?,?)",
            (res_id, content, media_filename, media_type_str)
        )
        post_id = cur.lastrowid
        conn.commit()
        post_row = dict(conn.execute("SELECT * FROM forum_posts WHERE id=?", (post_id,)).fetchone())
        posts = _forum_enrich_posts([post_row], res_id, conn)
    return jsonify({"success": True, "post": posts[0]})

@app.route("/api/forum/posts/feed", methods=["POST"])
def forum_posts_feed():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    feed_type = str(data.get('feedType', 'foryou'))
    offset = int(data.get('offset', 0))
    limit  = int(data.get('limit', 20))
    with get_forum_db() as conn:
        _forum_ensure_profile(res_id, conn)
        # Get blocked users to exclude
        blocked = [r[0] for r in conn.execute(
            "SELECT blocked_res_id FROM forum_blocks WHERE blocker_res_id=?", (res_id,)).fetchall()]
        blocked_by = [r[0] for r in conn.execute(
            "SELECT blocker_res_id FROM forum_blocks WHERE blocked_res_id=?", (res_id,)).fetchall()]
        exclude = set(blocked + blocked_by)
        exclude_sql = ','.join(['?']*len(exclude)) if exclude else '0'

        if feed_type == 'following':
            following = [r[0] for r in conn.execute(
                "SELECT following_res_id FROM forum_follows WHERE follower_res_id=?", (res_id,)).fetchall()]
            if not following:
                return jsonify({"posts": []})
            follow_sql = ','.join(['?']*len(following))
            placeholders = following + list(exclude) + [limit, offset]
            raw = conn.execute(f"""
                SELECT * FROM forum_posts
                WHERE res_id IN ({follow_sql})
                  AND res_id NOT IN ({exclude_sql if exclude else '0'})
                ORDER BY created_at DESC LIMIT ? OFFSET ?
            """, placeholders).fetchall()
        else:
            # "For You" — ranked feed: (likes*1.5 + retweets*2 + comments*1) / (hours_old+2)^0.8
            exclude_params = list(exclude) + [limit, offset]
            raw = conn.execute(f"""
                SELECT p.*,
                  (SELECT COUNT(*) FROM forum_likes WHERE post_id=p.id) as lc,
                  (SELECT COUNT(*) FROM forum_retweets WHERE post_id=p.id) as rc,
                  (SELECT COUNT(*) FROM forum_comments WHERE post_id=p.id) as cc,
                  ((julianday('now') - julianday(p.created_at)) * 24) as hours_old
                FROM forum_posts p
                WHERE p.res_id NOT IN ({exclude_sql if exclude else '0'})
                ORDER BY (lc*1.5 + rc*2.0 + cc*1.0) / ((hours_old+2) * (hours_old+2)) DESC,
                         p.created_at DESC
                LIMIT ? OFFSET ?
            """, exclude_params).fetchall()
        posts = _forum_enrich_posts([dict(r) for r in raw], res_id, conn)
    return jsonify({"posts": posts})

@app.route("/api/forum/posts/mine", methods=["POST"])
def forum_posts_mine():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    offset = int(data.get('offset', 0))
    limit  = int(data.get('limit', 30))
    with get_forum_db() as conn:
        raw = conn.execute(
            "SELECT * FROM forum_posts WHERE res_id=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (res_id, limit, offset)
        ).fetchall()
        posts = _forum_enrich_posts([dict(r) for r in raw], res_id, conn)
    return jsonify({"posts": posts})

@app.route("/api/forum/posts/like", methods=["POST"])
def forum_post_like():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    post_id = int(data.get('postId', 0))
    unlike = bool(data.get('unlike', False))
    with get_forum_db() as conn:
        if unlike:
            conn.execute("DELETE FROM forum_likes WHERE post_id=? AND res_id=?", (post_id, res_id))
        else:
            conn.execute("INSERT OR IGNORE INTO forum_likes (post_id, res_id) VALUES (?,?)", (post_id, res_id))
        conn.commit()
    return jsonify({"success": True})

@app.route("/api/forum/posts/retweet", methods=["POST"])
def forum_post_retweet():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    post_id = int(data.get('postId', 0))
    unretweet = bool(data.get('unretweet', False))
    with get_forum_db() as conn:
        if unretweet:
            conn.execute("DELETE FROM forum_retweets WHERE post_id=? AND res_id=?", (post_id, res_id))
        else:
            conn.execute("INSERT OR IGNORE INTO forum_retweets (post_id, res_id) VALUES (?,?)", (post_id, res_id))
        conn.commit()
    return jsonify({"success": True})

@app.route("/api/forum/posts/comments", methods=["POST"])
def forum_post_comments():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    post_id = int(data.get('postId', 0))
    with get_forum_db() as conn:
        rows = conn.execute(
            "SELECT * FROM forum_comments WHERE post_id=? ORDER BY created_at ASC LIMIT 50", (post_id,)
        ).fetchall()
        comments = []
        for r in rows:
            d = dict(r)
            pr = conn.execute("SELECT * FROM forum_profiles WHERE res_id=?", (d['res_id'],)).fetchone()
            d['profile'] = _forum_profile_dict(dict(pr)) if pr else {'res_id': d['res_id'], 'forum_username': f"Resident{d['res_id']}", 'avatar_filename': None}
            comments.append(d)
    return jsonify({"comments": comments})

@app.route("/api/forum/posts/view", methods=["POST"])
def forum_post_view():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    post_ids = data.get("postIds", [])
    if not isinstance(post_ids, list): post_ids = []
    with get_forum_db() as conn:
        for pid in post_ids[:50]:
            try:
                conn.execute("INSERT OR IGNORE INTO forum_views (post_id, res_id) VALUES (?,?)", (int(pid), res_id))
            except: pass
        conn.commit()
    return jsonify({"success": True})

@app.route("/api/forum/posts/comment", methods=["POST"])
def forum_post_comment():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    post_id = int(data.get('postId', 0))
    content = str(data.get('content', '')).strip()
    if not content: return jsonify({"error": "Comment cannot be empty"}), 400
    if len(content) > 300: return jsonify({"error": "Max 300 characters"}), 400
    with get_forum_db() as conn:
        _forum_ensure_profile(res_id, conn)
        conn.execute("INSERT INTO forum_comments (post_id, res_id, content) VALUES (?,?,?)", (post_id, res_id, content))
        conn.commit()
    return jsonify({"success": True})

@app.route("/api/forum/follow", methods=["POST"])
def forum_follow():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    target = int(data.get('targetResId', 0))
    unfollow = bool(data.get('unfollow', False))
    if target == res_id: return jsonify({"error": "Cannot follow yourself"}), 400
    with get_forum_db() as conn:
        if unfollow:
            conn.execute("DELETE FROM forum_follows WHERE follower_res_id=? AND following_res_id=?", (res_id, target))
        else:
            conn.execute("INSERT OR IGNORE INTO forum_follows (follower_res_id, following_res_id) VALUES (?,?)", (res_id, target))
        conn.commit()
    return jsonify({"success": True})

@app.route("/api/forum/block", methods=["POST"])
def forum_block():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    target = int(data.get('targetResId', 0))
    unblock = bool(data.get('unblock', False))
    with get_forum_db() as conn:
        if unblock:
            conn.execute("DELETE FROM forum_blocks WHERE blocker_res_id=? AND blocked_res_id=?", (res_id, target))
        else:
            conn.execute("INSERT OR IGNORE INTO forum_blocks (blocker_res_id, blocked_res_id) VALUES (?,?)", (res_id, target))
            # Also unfollow both ways if blocking
            conn.execute("DELETE FROM forum_follows WHERE (follower_res_id=? AND following_res_id=?) OR (follower_res_id=? AND following_res_id=?)",
                         (res_id, target, target, res_id))
        conn.commit()
    return jsonify({"success": True})

@app.route("/api/forum/manage/list", methods=["POST"])
def forum_manage_list():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    list_type = str(data.get('listType', 'following'))
    with get_forum_db() as conn:
        if list_type == 'following':
            rows = conn.execute(
                "SELECT following_res_id as other_id FROM forum_follows WHERE follower_res_id=?", (res_id,)
            ).fetchall()
        elif list_type == 'followers':
            rows = conn.execute(
                "SELECT follower_res_id as other_id FROM forum_follows WHERE following_res_id=?", (res_id,)
            ).fetchall()
        else:  # blocked
            rows = conn.execute(
                "SELECT blocked_res_id as other_id FROM forum_blocks WHERE blocker_res_id=?", (res_id,)
            ).fetchall()
        users = []
        for r in rows:
            other_id = r[0]
            pr = conn.execute("SELECT * FROM forum_profiles WHERE res_id=?", (other_id,)).fetchone()
            if not pr:
                _forum_ensure_profile(other_id, conn)
                pr = conn.execute("SELECT * FROM forum_profiles WHERE res_id=?", (other_id,)).fetchone()
            u = _forum_profile_dict(dict(pr)) if pr else {'res_id': other_id, 'forum_username': f"Resident{other_id}", 'avatar_filename': None}
            users.append(u)
    return jsonify({"users": users})

@app.route("/api/forum/users/suggested", methods=["POST"])
def forum_users_suggested():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    with get_forum_db() as conn:
        blocked = [r[0] for r in conn.execute(
            "SELECT blocked_res_id FROM forum_blocks WHERE blocker_res_id=?", (res_id,)).fetchall()]
        following = [r[0] for r in conn.execute(
            "SELECT following_res_id FROM forum_follows WHERE follower_res_id=?", (res_id,)).fetchall()]
        exclude = set(blocked + following + [res_id])
        exclude_sql = ','.join(['?']*len(exclude)) if exclude else '0'
        rows = conn.execute(f"""
            SELECT p.res_id, p.forum_username, p.avatar_filename,
              (SELECT COUNT(*) FROM forum_follows WHERE following_res_id=p.res_id) as fol_count
            FROM forum_profiles p
            WHERE p.res_id NOT IN ({exclude_sql})
            ORDER BY fol_count DESC, RANDOM()
            LIMIT 8
        """, list(exclude)).fetchall()
        users = []
        for r in rows:
            u = {'res_id': r[0], 'forum_username': r[1], 'avatar_filename': r[2], 'is_following': False}
            users.append(u)
    return jsonify({"users": users})

@app.route("/api/forum/users/active", methods=["POST"])
def forum_users_active():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    with get_forum_db() as conn:
        rows = conn.execute("""
            SELECT p.res_id, p.forum_username, p.avatar_filename,
              COUNT(fp.id) as post_count
            FROM forum_profiles p
            LEFT JOIN forum_posts fp ON fp.res_id = p.res_id
            GROUP BY p.res_id
            ORDER BY post_count DESC
            LIMIT 8
        """).fetchall()
        users = [{'res_id': r[0], 'forum_username': r[1], 'avatar_filename': r[2], 'post_count': r[3]} for r in rows]
    return jsonify({"users": users})

@app.route("/api/forum/dm/send", methods=["POST"])
def forum_dm_send():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    receiver = int(data.get('receiverResId', 0))
    content = str(data.get('content', '')).strip()
    if not content: return jsonify({"error": "Message required"}), 400
    if len(content) > 500: return jsonify({"error": "Max 500 characters"}), 400
    if receiver == res_id: return jsonify({"error": "Cannot message yourself"}), 400
    with get_forum_db() as conn:
        # Check if receiver has blocked sender
        if conn.execute("SELECT 1 FROM forum_blocks WHERE blocker_res_id=? AND blocked_res_id=?", (receiver, res_id)).fetchone():
            return jsonify({"error": "Cannot message this user"}), 403
        conn.execute("INSERT INTO forum_dms (sender_res_id, receiver_res_id, content) VALUES (?,?,?)",
                     (res_id, receiver, content))
        conn.commit()
    return jsonify({"success": True})

@app.route("/api/forum/dm/messages", methods=["POST"])
def forum_dm_messages():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    other_id = int(data.get('otherResId', 0))
    with get_forum_db() as conn:
        rows = conn.execute("""
            SELECT * FROM forum_dms
            WHERE (sender_res_id=? AND receiver_res_id=?)
               OR (sender_res_id=? AND receiver_res_id=?)
            ORDER BY created_at ASC LIMIT 100
        """, (res_id, other_id, other_id, res_id)).fetchall()
        # Mark as read
        conn.execute("UPDATE forum_dms SET read=1 WHERE receiver_res_id=? AND sender_res_id=? AND read=0",
                     (res_id, other_id))
        conn.commit()
        messages = [dict(r) for r in rows]
    return jsonify({"messages": messages})

@app.route("/api/forum/dm/conversations", methods=["POST"])
def forum_dm_conversations():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    with get_forum_db() as conn:
        rows = conn.execute("""
            SELECT other_res_id, MAX(created_at) as last_time, last_message,
                   SUM(CASE WHEN unread=1 THEN 1 ELSE 0 END) as unread_count
            FROM (
                SELECT CASE WHEN sender_res_id=? THEN receiver_res_id ELSE sender_res_id END as other_res_id,
                       created_at, content as last_message,
                       CASE WHEN receiver_res_id=? AND read=0 THEN 1 ELSE 0 END as unread
                FROM forum_dms
                WHERE sender_res_id=? OR receiver_res_id=?
            )
            GROUP BY other_res_id
            ORDER BY last_time DESC
        """, (res_id, res_id, res_id, res_id)).fetchall()
        convs = []
        for r in rows:
            other_id = r[0]
            pr = conn.execute("SELECT * FROM forum_profiles WHERE res_id=?", (other_id,)).fetchone()
            convs.append({
                'other_res_id': other_id,
                'other_username': pr['forum_username'] if pr else f"Resident{other_id}",
                'other_profile': _forum_profile_dict(dict(pr)) if pr else None,
                'last_message': r[2],
                'unread_count': r[3]
            })
    return jsonify({"conversations": convs})

@app.route("/api/forum/dm/unread-count", methods=["POST"])
def forum_dm_unread_count():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error": "Auth failed"}), 401
    with get_forum_db() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM forum_dms WHERE receiver_res_id=? AND read=0", (res_id,)
        ).fetchone()[0]
    return jsonify({"count": count})


# ── Moderation helpers ─────────────────────────────────────────────────────────
def _is_moderator(res_id):
    with get_forum_db() as c:
        row = c.execute("SELECT 1 FROM forum_moderators WHERE res_id=?", (res_id,)).fetchone()
        return row is not None

def _is_hexarchy(res_id):
    """Quick check — uses gov_employees in residents.db."""
    conn = _res_db()
    if conn:
        try:
            rows = conn.execute("SELECT active, hexarchy FROM gov_employees WHERE res_num=?", (int(res_id),)).fetchall()
            conn.close()
            for row in rows:
                if str(row[0] or "").strip().lower() in ("yes","y","true","1") and                    str(row[1] or "").strip().lower() in ("yes","y","true","1"):
                    return True
            return False
        except Exception as e: conn.close()
    return _is_hexarchy_only(res_id, "")  # fallback — no-pw check returns False anyway

def _get_ban(res_id):
    """Return active ban row for res_id or None."""
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).isoformat()
    with get_forum_db() as c:
        row = c.execute("""
            SELECT * FROM forum_bans
            WHERE target_res_id=? AND active=1
              AND (is_permanent=1 OR expires_at > ?)
            ORDER BY id DESC LIMIT 1
        """, (res_id, now)).fetchone()
        if not row: return None
        return dict(row)

def _forum_cleanup_old_posts():
    """Delete posts (+ media files) older than 90 days."""
    cutoff = (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(days=90)).isoformat()
    with get_forum_db() as c:
        old = c.execute(
            "SELECT id, media_filename FROM forum_posts WHERE created_at < ?", (cutoff,)
        ).fetchall()
        for row in old:
            pid, mf = row[0], row[1]
            if mf:
                fp = os.path.join(FORUM_MEDIA, mf)
                try:
                    if os.path.exists(fp): os.remove(fp)
                except: pass
            c.execute("DELETE FROM forum_likes   WHERE post_id=?", (pid,))
            c.execute("DELETE FROM forum_retweets WHERE post_id=?", (pid,))
            c.execute("DELETE FROM forum_comments WHERE post_id=?", (pid,))
            c.execute("DELETE FROM forum_views    WHERE post_id=?", (pid,))
            c.execute("DELETE FROM forum_posts    WHERE id=?",      (pid,))
        if old: c.commit()

def _forum_auth_hexarchy(data):
    """Auth + hexarchy check. Returns res_id or None."""
    res_id = _forum_auth(data)
    if not res_id: return None
    if _is_hexarchy(res_id): return res_id
    return None

def _forum_auth_mod(data):
    """Auth + moderator (or hexarchy) check. Returns res_id or None."""
    res_id = _forum_auth(data)
    if not res_id: return None
    if _is_moderator(res_id) or _is_hexarchy(res_id): return res_id
    return None

# ── Moderation endpoints ───────────────────────────────────────────────────────

@app.route("/api/forum/moderation/check", methods=["POST"])
def forum_mod_check():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error":"Auth failed"}), 401
    return jsonify({
        "isModerator": _is_moderator(res_id),
        "isHexarchy":  _is_hexarchy(res_id)
    })

@app.route("/api/forum/moderation/ban-status", methods=["POST"])
def forum_ban_status():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error":"Auth failed"}), 401
    ban = _get_ban(res_id)
    return jsonify({"ban": ban})

@app.route("/api/forum/moderation/list", methods=["POST"])
def forum_mod_list():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error":"Auth failed"}), 401
    if not (_is_hexarchy(res_id) or _is_moderator(res_id)):
        return jsonify({"error":"Not authorized"}), 403
    month_start = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None,day=1,hour=0,minute=0,second=0).isoformat()
    with get_forum_db() as c:
        mods = c.execute("SELECT res_id, appointed_at FROM forum_moderators").fetchall()
        result = []
        for m in mods:
            mid = m[0]
            pr = c.execute("SELECT * FROM forum_profiles WHERE res_id=?", (mid,)).fetchone()
            deletes = c.execute(
                "SELECT COUNT(*) FROM forum_mod_actions WHERE mod_res_id=? AND action_type='delete_post' AND created_at>=?",
                (mid, month_start)).fetchone()[0]
            bans = c.execute(
                "SELECT COUNT(*) FROM forum_mod_actions WHERE mod_res_id=? AND action_type='ban' AND created_at>=?",
                (mid, month_start)).fetchone()[0]
            result.append({
                "res_id": mid,
                "forum_username": pr["forum_username"] if pr else f"Resident{mid}",
                "avatar_filename": pr["avatar_filename"] if pr else None,
                "appointed_at": m[1],
                "deletes_this_month": deletes,
                "bans_this_month": bans
            })
    return jsonify({"moderators": result})

@app.route("/api/forum/moderation/add", methods=["POST"])
def forum_mod_add():
    data = request.get_json(force=True)
    res_id = _forum_auth_hexarchy(data)
    if not res_id: return jsonify({"error":"Hexarchy auth required"}), 403
    target = data.get("targetResId")
    if not target: return jsonify({"error":"targetResId required"}), 400
    try: target = int(target)
    except: return jsonify({"error":"Invalid targetResId"}), 400
    with get_forum_db() as c:
        _forum_ensure_profile(target, c)
        c.execute("INSERT OR REPLACE INTO forum_moderators (res_id, appointed_by) VALUES (?,?)", (target, res_id))
        c.commit()
    return jsonify({"success": True})

@app.route("/api/forum/moderation/remove", methods=["POST"])
def forum_mod_remove():
    data = request.get_json(force=True)
    res_id = _forum_auth_hexarchy(data)
    if not res_id: return jsonify({"error":"Hexarchy auth required"}), 403
    target = int(data.get("targetResId", 0))
    with get_forum_db() as c:
        c.execute("DELETE FROM forum_moderators WHERE res_id=?", (target,))
        c.commit()
    return jsonify({"success": True})

@app.route("/api/forum/moderation/ban", methods=["POST"])
def forum_mod_ban():
    data = request.get_json(force=True)
    mod_id = _forum_auth_mod(data)
    if not mod_id: return jsonify({"error":"Moderator auth required"}), 403
    target = data.get("targetResId")
    duration = data.get("durationDays")   # None or int; None = permanent
    reason   = str(data.get("reason","")).strip()[:300]
    if not target: return jsonify({"error":"targetResId required"}), 400
    try: target = int(target)
    except: return jsonify({"error":"Invalid targetResId"}), 400
    # Expire any existing bans for this user
    with get_forum_db() as c:
        c.execute("UPDATE forum_bans SET active=0 WHERE target_res_id=?", (target,))
        if duration is None:
            # permanent
            c.execute("""INSERT INTO forum_bans (target_res_id, mod_res_id, reason, duration_days, expires_at, is_permanent, active)
                         VALUES (?,?,?,NULL,NULL,1,1)""", (target, mod_id, reason))
        else:
            dur = int(duration)
            expires = (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(days=dur)).isoformat()
            c.execute("""INSERT INTO forum_bans (target_res_id, mod_res_id, reason, duration_days, expires_at, is_permanent, active)
                         VALUES (?,?,?,?,?,0,1)""", (target, mod_id, reason, dur, expires))
        c.execute("INSERT INTO forum_mod_actions (mod_res_id, action_type, target_res_id) VALUES (?,?,?)",
                  (mod_id, 'ban', target))
        c.commit()
    return jsonify({"success": True})

@app.route("/api/forum/moderation/unban", methods=["POST"])
def forum_mod_unban():
    data = request.get_json(force=True)
    mod_id = _forum_auth_mod(data)
    if not mod_id: return jsonify({"error":"Moderator auth required"}), 403
    target = int(data.get("targetResId", 0))
    with get_forum_db() as c:
        c.execute("UPDATE forum_bans SET active=0 WHERE target_res_id=?", (target,))
        c.commit()
    return jsonify({"success": True})

@app.route("/api/forum/moderation/delete-post", methods=["POST"])
def forum_mod_delete_post():
    data = request.get_json(force=True)
    mod_id = _forum_auth_mod(data)
    if not mod_id: return jsonify({"error":"Moderator auth required"}), 403
    post_id = int(data.get("postId", 0))
    with get_forum_db() as c:
        row = c.execute("SELECT media_filename FROM forum_posts WHERE id=?", (post_id,)).fetchone()
        if not row: return jsonify({"error":"Post not found"}), 404
        mf = row[0]
        if mf:
            fp = os.path.join(FORUM_MEDIA, mf)
            try:
                if os.path.exists(fp): os.remove(fp)
            except: pass
        c.execute("DELETE FROM forum_likes    WHERE post_id=?", (post_id,))
        c.execute("DELETE FROM forum_retweets WHERE post_id=?", (post_id,))
        c.execute("DELETE FROM forum_comments WHERE post_id=?", (post_id,))
        c.execute("DELETE FROM forum_views    WHERE post_id=?", (post_id,))
        c.execute("DELETE FROM forum_posts    WHERE id=?",      (post_id,))
        c.execute("INSERT INTO forum_mod_actions (mod_res_id, action_type, post_id) VALUES (?,?,?)",
                  (mod_id, 'delete_post', post_id))
        c.commit()
    return jsonify({"success": True})

@app.route("/api/forum/moderation/is-moderator-profile", methods=["POST"])
def forum_is_moderator_profile():
    """Check if a given res_id is a moderator (for badge display)."""
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error":"Auth failed"}), 401
    target = int(data.get("targetResId", 0))
    return jsonify({"isModerator": _is_moderator(target)})

@app.route("/forum/<int:post_id>")
def forum_post_permalink(post_id):
    """Public read-only permalink page — no login required."""
    with get_forum_db() as c:
        row = c.execute("SELECT * FROM forum_posts WHERE id=?", (post_id,)).fetchone()
    if not row:
        return """<!DOCTYPE html><html><head><meta charset="UTF-8">
<title>Post Not Found — Ark Forum</title>
<style>body{background:#0a0e1a;color:#f0e8d5;font-family:Georgia,serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
.box{text-align:center}.ttl{font-size:1.4rem;color:#c9a84c;margin-bottom:10px}.sub{color:#6b7a9c;font-size:.9rem}
a{color:#c9a84c;text-decoration:none}.a:hover{text-decoration:underline}</style></head>
<body><div class="box"><div class="ttl">Post Not Found</div>
<div class="sub">This post may have been deleted or doesn't exist.</div>
<br><a href="/forum">← Back to Forum</a></div></body></html>""", 404

    post = dict(row)
    with get_forum_db() as c:
        profile_row = c.execute("SELECT * FROM forum_profiles WHERE res_id=?", (post['res_id'],)).fetchone()
        likes   = c.execute("SELECT COUNT(*) FROM forum_likes    WHERE post_id=?", (post_id,)).fetchone()[0]
        rts     = c.execute("SELECT COUNT(*) FROM forum_retweets WHERE post_id=?", (post_id,)).fetchone()[0]
        cms_rows= c.execute("""SELECT fc.*, fp.forum_username, fp.avatar_filename
                                FROM forum_comments fc
                                LEFT JOIN forum_profiles fp ON fp.res_id = fc.res_id
                                WHERE fc.post_id=? ORDER BY fc.created_at ASC LIMIT 50""", (post_id,)).fetchall()
        is_mod  = bool(c.execute("SELECT 1 FROM forum_moderators WHERE res_id=?", (post['res_id'],)).fetchone())

    profile = dict(profile_row) if profile_row else {'forum_username': f"Resident{post['res_id']}", 'avatar_filename': None}
    username = profile.get('forum_username') or f"Resident{post['res_id']}"
    avatar   = profile.get('avatar_filename')
    content  = post.get('content','') or ''
    media_fn = post.get('media_filename')
    media_type = post.get('media_type','')
    created  = post.get('created_at','')

    import html as _html
    def esc(s): return _html.escape(str(s)) if s else ''

    # Format timestamp nicely
    try:
        import datetime as _dt
        dt = _dt.datetime.fromisoformat(created)
        time_str = dt.strftime('%B %d, %Y at %H:%M UTC')
    except Exception:
        time_str = created

    # Avatar HTML
    if avatar:
        av_html = f'<img src="/api/forum/avatar/{esc(avatar)}" alt="" style="width:44px;height:44px;border-radius:50%;object-fit:cover">'
    else:
        initials = esc(username[:2].upper())
        av_html = f'<div style="width:44px;height:44px;border-radius:50%;background:linear-gradient(135deg,#1a2440,#2a3a60);display:flex;align-items:center;justify-content:center;font-family:\'Josefin Sans\',sans-serif;font-size:.75rem;color:#c9a84c;letter-spacing:.05em">{initials}</div>'

    # Media HTML
    media_html = ''
    if media_fn:
        if media_type == 'video':
            media_html = f'<video controls preload="metadata" style="width:100%;max-height:420px;border-radius:6px;margin-top:12px;background:#000"><source src="/api/forum/media/{esc(media_fn)}" type="video/mp4"></video>'
        else:
            media_html = f'<img src="/api/forum/media/{esc(media_fn)}" alt="Post media" style="width:100%;max-height:500px;object-fit:contain;border-radius:6px;margin-top:12px">'

    # Comments HTML
    comments_html = ''
    for cm in cms_rows:
        cm = dict(cm)
        cu = esc(cm.get('forum_username') or f"Resident{cm['res_id']}")
        cc = esc(cm.get('content',''))
        ca = cm.get('avatar_filename')
        if ca:
            cav = f'<img src="/api/forum/avatar/{esc(ca)}" alt="" style="width:28px;height:28px;border-radius:50%;object-fit:cover;flex-shrink:0">'
        else:
            cav = f'<div style="width:28px;height:28px;border-radius:50%;background:#1a2440;display:flex;align-items:center;justify-content:center;font-size:.6rem;color:#c9a84c;flex-shrink:0">{cu[:2].upper()}</div>'
        try:
            cdt = _dt.datetime.fromisoformat(cm.get('created_at',''))
            ct = cdt.strftime('%b %d, %Y')
        except Exception:
            ct = cm.get('created_at','')
        comments_html += f'''<div style="display:flex;gap:10px;padding:12px 0;border-bottom:1px solid rgba(201,168,76,.1)">
          {cav}
          <div style="flex:1;min-width:0">
            <div style="font-family:\'Josefin Sans\',sans-serif;font-size:.58rem;letter-spacing:.1em;color:#c9a84c;margin-bottom:4px">{cu} <span style="color:#6b7a9c;font-weight:300">&middot; {ct}</span></div>
            <div style="font-size:.88rem;color:#f0e8d5;line-height:1.55;white-space:pre-wrap">{cc}</div>
          </div>
        </div>'''

    mod_badge = '<span style="color:#e05555;font-size:.75em;margin-left:5px" title="Moderator">★</span>' if is_mod else ''

    page = f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{esc(username)} on Ark Forum</title>
<link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@400;600;700&family=Spectral:ital,wght@0,300;0,400;0,500;1,300&family=Josefin+Sans:wght@300;400;600&display=swap" rel="stylesheet">
<style>
:root{{--navy:#0a0e1a;--navy-mid:#111827;--navy-light:#1a2440;--navy-card:#141c30;
  --gold:#c9a84c;--gold-light:#e2c87a;--cream:#f0e8d5;--muted:#6b7a9c;
  --border:rgba(201,168,76,.22);--red:#e07070}}
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
body{{background:var(--navy);color:var(--cream);font-family:'Spectral',Georgia,serif;min-height:100vh}}
.bg{{position:fixed;inset:0;z-index:0;background:radial-gradient(ellipse 80% 60% at 15% 20%,rgba(201,168,76,.05),transparent 60%),radial-gradient(ellipse 60% 80% at 85% 80%,rgba(30,60,130,.2),transparent 60%),var(--navy);pointer-events:none}}
.topbar{{position:fixed;top:0;left:0;right:0;height:52px;background:rgba(10,14,26,.92);border-bottom:1px solid var(--border);backdrop-filter:blur(10px);z-index:100;display:flex;align-items:center;padding:0 20px;gap:14px}}
.logo{{font-family:'Playfair Display',serif;font-size:1.1rem;font-weight:700;color:var(--gold-light);letter-spacing:.12em;text-decoration:none}}
.logo span{{color:var(--muted);font-weight:300;font-size:.65rem;letter-spacing:.25em;display:block;margin-top:-3px}}
.join-btn{{margin-left:auto;background:linear-gradient(135deg,rgba(58,47,15,.9),var(--gold));border:1px solid var(--gold);border-radius:3px;color:#0a0a05;font-family:'Josefin Sans',sans-serif;font-size:.6rem;font-weight:700;letter-spacing:.14em;text-transform:uppercase;padding:6px 14px;text-decoration:none;white-space:nowrap}}
.back-link{{font-family:'Josefin Sans',sans-serif;font-size:.58rem;color:var(--muted);text-decoration:none;letter-spacing:.1em;display:flex;align-items:center;gap:4px}}
.back-link:hover{{color:var(--cream)}}
.page{{position:relative;z-index:1;padding-top:52px;display:flex;justify-content:center}}
.card{{max-width:660px;width:100%;padding:24px 16px 60px}}
.post-card{{background:var(--navy-card);border:1px solid var(--border);border-radius:7px;padding:18px;margin-top:20px}}
.post-header{{display:flex;align-items:center;gap:12px;margin-bottom:14px}}
.post-username{{font-family:'Josefin Sans',sans-serif;font-size:.7rem;letter-spacing:.1em;color:var(--gold-light)}}
.post-time{{font-family:'Josefin Sans',sans-serif;font-size:.54rem;color:var(--muted);letter-spacing:.06em;margin-top:3px}}
.post-body{{font-size:.92rem;line-height:1.65;color:var(--cream);white-space:pre-wrap;word-break:break-word}}
.metrics{{display:flex;gap:18px;margin-top:16px;padding-top:14px;border-top:1px solid var(--border)}}
.metric{{font-family:'Josefin Sans',sans-serif;font-size:.62rem;letter-spacing:.06em;color:var(--muted)}}
.metric span{{color:var(--cream)}}
.comments-title{{font-family:'Josefin Sans',sans-serif;font-size:.58rem;letter-spacing:.18em;text-transform:uppercase;color:var(--gold);margin:22px 0 4px;opacity:.85}}
.cta{{margin-top:28px;padding:18px;background:rgba(201,168,76,.06);border:1px solid var(--border);border-radius:6px;text-align:center}}
.cta-text{{font-family:'Josefin Sans',sans-serif;font-size:.62rem;letter-spacing:.1em;color:var(--muted);margin-bottom:10px}}
.cta-btn{{display:inline-block;background:linear-gradient(135deg,rgba(58,47,15,.9),var(--gold));border:1px solid var(--gold);border-radius:3px;color:#0a0a05;font-family:'Josefin Sans',sans-serif;font-size:.62rem;font-weight:700;letter-spacing:.14em;text-transform:uppercase;padding:9px 22px;text-decoration:none}}
</style>
</head>
<body>
<div class="bg"></div>
<div class="topbar">
  <a href="/forum" class="logo">ARK<span>FORUM</span></a>
  <a href="/forum" class="back-link">← Back to Forum</a>
  <a href="/citizen-portal" class="join-btn">Join / Log In</a>
</div>
<div class="page">
  <div class="card">
    <div class="post-card">
      <div class="post-header">
        {av_html}
        <div>
          <div class="post-username">{esc(username)}{mod_badge}</div>
          <div class="post-time">{esc(time_str)}</div>
        </div>
      </div>
      <div class="post-body">{esc(content)}</div>
      {media_html}
      <div class="metrics">
        <div class="metric">❤️ <span>{likes}</span> likes</div>
        <div class="metric">🔁 <span>{rts}</span> reposts</div>
        <div class="metric">💬 <span>{len(cms_rows)}</span> comments</div>
      </div>
    </div>
    {f'<div class="comments-title">Comments</div><div style="padding:0 4px">{comments_html}</div>' if cms_rows else ''}
    <div class="cta">
      <div class="cta-text">Join Arkology to like, comment, and participate</div>
      <a href="/citizen-portal" class="cta-btn">Join the Community →</a>
    </div>
  </div>
</div>
</body>
</html>'''
    return page

@app.route("/api/forum/posts/single", methods=["POST"])
def forum_post_single():
    """Return a single post by ID (for permalink view, logged-in users)."""
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error":"Auth failed"}), 401
    post_id = int(data.get("postId", 0))
    with get_forum_db() as c:
        row = c.execute("SELECT * FROM forum_posts WHERE id=?", (post_id,)).fetchone()
        if not row: return jsonify({"error":"Post not found"}), 404
        posts = _forum_enrich_posts([dict(row)], res_id, c)
    return jsonify({"post": posts[0]})

# ── Auto-cleanup endpoint (called periodically from front-end) ─────────────────
@app.route("/api/forum/cleanup", methods=["POST"])
def forum_cleanup():
    data = request.get_json(force=True)
    res_id = _forum_auth(data)
    if not res_id: return jsonify({"error":"Auth failed"}), 401
    _forum_cleanup_old_posts()
    return jsonify({"ok": True})

# ══════════════════════════════════════════════════════════════════════════════
# ARK MAP
# ══════════════════════════════════════════════════════════════════════════════
ARK_MAP_DIR     = os.path.join(BULK_DATA, "Ark_Media")
ARK_MAP_DB_PATH = os.path.join(BASE_DIR,  "ark_map.db")
ARK_IMG_MAX     = 2  * 1024 * 1024
ARK_VID_MAX     = 20 * 1024 * 1024
ARK_PDF_MAX     = 10 * 1024 * 1024

def _get_ark_map_db():
    os.makedirs(ARK_MAP_DIR, exist_ok=True)
    conn = sqlite3.connect(ARK_MAP_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS arks (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            name             TEXT    NOT NULL DEFAULT '',
            population       INTEGER,
            population_year  INTEGER,
            gdp_per_capita   REAL,
            gdp_year         INTEGER,
            year_established INTEGER,
            bio              TEXT    NOT NULL DEFAULT '',
            land_area        REAL,
            website          TEXT    NOT NULL DEFAULT '',
            phone            TEXT    NOT NULL DEFAULT '',
            email            TEXT    NOT NULL DEFAULT '',
            twitter          TEXT    NOT NULL DEFAULT '',
            status           TEXT    NOT NULL DEFAULT 'Planning',
            profile_pic      TEXT    NOT NULL DEFAULT '',
            images           TEXT    NOT NULL DEFAULT '',
            video            TEXT    NOT NULL DEFAULT '',
            brochure_pdf     TEXT    NOT NULL DEFAULT '',
            latitude         REAL,
            longitude        REAL,
            created_by       INTEGER,
            created_at       TEXT    DEFAULT (datetime('now')),
            updated_at       TEXT    DEFAULT (datetime('now'))
        );
    """)
    # Migrations for existing DBs
    for col in [
        ("phone",   "TEXT NOT NULL DEFAULT ''"),
        ("email",   "TEXT NOT NULL DEFAULT ''"),
        ("twitter", "TEXT NOT NULL DEFAULT ''"),
        ("status",  "TEXT NOT NULL DEFAULT 'Planning'"),
    ]:
        try: conn.execute(f"ALTER TABLE arks ADD COLUMN {col[0]} {col[1]}")
        except: pass
    conn.commit()
    return conn

def _ark_save_file(b64, ext, prefix):
    os.makedirs(ARK_MAP_DIR, exist_ok=True)
    data = b64.split(",", 1)[1] if "," in b64 else b64
    raw  = base64.b64decode(data)
    fname = f"{prefix}_{uuid.uuid4().hex[:12]}{ext}"
    with open(os.path.join(ARK_MAP_DIR, fname), "wb") as f:
        f.write(raw)
    return fname

def _ark_dict(r):
    return {
        "id":            r["id"],
        "name":          r["name"],
        "population":    r["population"],
        "populationYear":r["population_year"],
        "gdpPerCapita":  r["gdp_per_capita"],
        "gdpYear":       r["gdp_year"],
        "yearEstablished": r["year_established"],
        "bio":           r["bio"],
        "landArea":      r["land_area"],
        "website":       r["website"] or "",
        "phone":         r["phone"] or "",
        "email":         r["email"] or "",
        "twitter":       r["twitter"] or "",
        "status":        r["status"] or "Planning",
        "profilePic":    r["profile_pic"] or "",
        "images":        [i for i in (r["images"] or "").split(",") if i],
        "video":         r["video"] or "",
        "brochurePdf":   r["brochure_pdf"] or "",
        "latitude":      r["latitude"],
        "longitude":     r["longitude"],
        "createdBy":     r["created_by"],
        "createdAt":     r["created_at"],
    }

@app.route("/ark-map")
def ark_map_page():
    return Response(open(os.path.join(BASE_DIR,"templates","ark_map.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/ark/<int:ark_id>")
def ark_detail_page(ark_id):
    return Response(open(os.path.join(BASE_DIR,"templates","ark_detail.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/ark/media/<path:filename>")
def ark_media(filename):
    safe = os.path.basename(filename)
    fp   = os.path.join(ARK_MAP_DIR, safe)
    if not os.path.exists(fp):
        return jsonify({"error": "Not found"}), 404
    ext  = os.path.splitext(safe)[1].lower().lstrip(".")
    mime = {"jpg":"image/jpeg","jpeg":"image/jpeg","png":"image/png",
            "mp4":"video/mp4","pdf":"application/pdf"}.get(ext, "application/octet-stream")
    resp = send_from_directory(ARK_MAP_DIR, safe, mimetype=mime)
    if ext == "pdf":
        resp.headers["Content-Disposition"] = "inline"
    return resp

@app.route("/api/arks", methods=["GET"])
def ark_list():
    conn = _get_ark_map_db()
    rows = conn.execute("SELECT * FROM arks ORDER BY name ASC").fetchall()
    conn.close()
    return jsonify({"arks": [_ark_dict(r) for r in rows]})

@app.route("/api/ark/<int:ark_id>", methods=["GET"])
def ark_get(ark_id):
    conn = _get_ark_map_db()
    r = conn.execute("SELECT * FROM arks WHERE id=?", (ark_id,)).fetchone()
    conn.close()
    if not r:
        return jsonify({"error": "Not found"}), 404
    return jsonify(_ark_dict(r))

@app.route("/api/ark/create", methods=["POST"])
def ark_create():
    try:
        data   = request.get_json(force=True)
        res_id = data.get("residentId")
        pw_raw = str(data.get("password", "")).strip()
        # Any authenticated resident may add an ark
        rid, _ = _hex_auth_resident(res_id, pw_raw)
        if not rid:
            return jsonify({"error": "Login required to add an Ark location."}), 401

        # One ark per resident
        conn_check = _get_ark_map_db()
        existing = conn_check.execute("SELECT id FROM arks WHERE created_by=?", (rid,)).fetchone()
        conn_check.close()
        if existing:
            return jsonify({"error": "You have already submitted an Ark. Use Edit Ark to update it.", "existingId": existing["id"]}), 409

        name = str(data.get("name", "")).strip()[:120]
        if not name:
            return jsonify({"error": "Name is required."}), 400

        lat = data.get("latitude")
        lng = data.get("longitude")
        if lat is None or lng is None:
            return jsonify({"error": "Please select a location on the map."}), 400

        # Profile picture
        prof_name = ""
        if data.get("profilePic"):
            b64 = data["profilePic"]
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > ARK_IMG_MAX:
                return jsonify({"error": "Profile picture too large (max 2 MB)."}), 413
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            prof_name = _ark_save_file(b64, ext, "ark_profile")

        # Gallery images (up to 6)
        img_names = []
        for b64 in (data.get("images") or [])[:6]:
            if not b64: continue
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > ARK_IMG_MAX:
                return jsonify({"error": "An image exceeds 2 MB."}), 413
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            img_names.append(_ark_save_file(b64, ext, "ark_img"))

        # Video
        vid_name = ""
        if data.get("video"):
            b64 = data["video"]
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > ARK_VID_MAX:
                return jsonify({"error": "Video exceeds 20 MB."}), 413
            vid_name = _ark_save_file(b64, ".mp4", "ark_vid")

        # Brochure PDF
        pdf_name = ""
        if data.get("brochurePdf"):
            b64 = data["brochurePdf"]
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > ARK_PDF_MAX:
                return jsonify({"error": "Brochure PDF exceeds 10 MB."}), 413
            pdf_name = _ark_save_file(b64, ".pdf", "ark_brochure")

        conn = _get_ark_map_db()
        cur  = conn.execute("""
            INSERT INTO arks
              (name, population, population_year, gdp_per_capita, gdp_year,
               year_established, bio, land_area, website,
               phone, email, twitter, status,
               profile_pic, images, video, brochure_pdf,
               latitude, longitude, created_by)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            name,
            int(data["population"]) if data.get("population") else None,
            int(data["populationYear"]) if data.get("populationYear") else None,
            float(data["gdpPerCapita"]) if data.get("gdpPerCapita") else None,
            int(data["gdpYear"]) if data.get("gdpYear") else None,
            int(data["yearEstablished"]) if data.get("yearEstablished") else None,
            str(data.get("bio","")).strip()[:1200],
            float(data["landArea"]) if data.get("landArea") else None,
            str(data.get("website","")).strip()[:300],
            str(data.get("phone","")).strip()[:60],
            str(data.get("email","")).strip()[:120],
            str(data.get("twitter","")).strip()[:80],
            str(data.get("status","Planning")).strip() if data.get("status") in ("Planning","Building","Complete") else "Planning",
            prof_name,
            ",".join(img_names),
            vid_name,
            pdf_name,
            float(lat), float(lng),
            rid,
        ))
        conn.commit()
        ark_id = cur.lastrowid
        conn.close()
        return jsonify({"success": True, "arkId": ark_id})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error": f"Server error: {ex}"}), 500

@app.route("/api/ark/my-ark", methods=["POST"])
def ark_my_ark():
    """Return the ark submitted by the authenticated resident, or null."""
    data   = request.get_json(force=True)
    res_id = data.get("residentId")
    pw_raw = str(data.get("password", "")).strip()
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid:
        return jsonify({"ark": None, "error": "Auth failed"}), 401
    conn = _get_ark_map_db()
    r = conn.execute("SELECT * FROM arks WHERE created_by=?", (rid,)).fetchone()
    conn.close()
    return jsonify({"ark": _ark_dict(r) if r else None})

@app.route("/api/ark/delete", methods=["POST"])
def ark_delete():
    """Delete an ark. Only the creator or hexarchy may do this."""
    try:
        data      = request.get_json(force=True)
        ark_id    = int(data.get("arkId", 0))
        res_id    = data.get("residentId")
        pw_raw    = str(data.get("password","")).strip()
        if not ark_id:
            return jsonify({"error":"Invalid Ark ID"}), 400
        try: rid = int(res_id)
        except: return jsonify({"error":"Authentication required"}), 401
        # Authenticate
        rid_auth, _ = _hex_auth_resident(rid, pw_raw)
        if not rid_auth:
            return jsonify({"error":"Authentication failed"}), 401
        conn = _get_ark_map_db()
        r = conn.execute("SELECT * FROM arks WHERE id=?", (ark_id,)).fetchone()
        if not r:
            conn.close(); return jsonify({"error":"Ark not found"}), 404
        is_creator  = r["created_by"] and rid_auth == int(r["created_by"])
        is_hexarchy = _is_hexarchy_only(rid, pw_raw)
        if not is_creator and not is_hexarchy:
            conn.close(); return jsonify({"error":"Only the creator or a hexarchy member can delete this Ark."}), 403
        ark_name = r["name"] or f"Ark#{ark_id}"
        conn.execute("DELETE FROM arks WHERE id=?", (ark_id,))
        conn.commit(); conn.close()
        if is_hexarchy:
            try:
                ci = _get_lookup_resident(rid_auth)
                cn = ci["name"] if ci else f"Res#{rid_auth}"
                hex_audit_log(rid_auth, cn, "Ark Location Deleted",
                              r["created_by"], ark_name, "ark_id", str(ark_id), "(deleted)")
            except Exception as _ae:
                print(f"[AUDIT] {_ae}")
        return jsonify({"success": True})
    except Exception as ex:
        return jsonify({"error": str(ex)}), 500

@app.route("/api/ark/update", methods=["POST"])
def ark_update():
    """Update an ark. Only the original submitter may edit."""
    try:
        data   = request.get_json(force=True)
        res_id = data.get("residentId")
        pw_raw = str(data.get("password", "")).strip()
        rid, _ = _hex_auth_resident(res_id, pw_raw)
        if not rid:
            return jsonify({"error": "Login required."}), 401

        ark_id = int(data.get("arkId", 0))
        conn = _get_ark_map_db()
        r = conn.execute("SELECT * FROM arks WHERE id=?", (ark_id,)).fetchone()
        if not r:
            conn.close(); return jsonify({"error": "Ark not found."}), 404
        if r["created_by"] != rid:
            conn.close(); return jsonify({"error": "You can only edit your own Ark."}), 403

        # Handle profile picture (keep existing if not replaced)
        prof_name = r["profile_pic"] or ""
        if data.get("profilePic") and not data["profilePic"].startswith("KEEP:"):
            b64 = data["profilePic"]
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > ARK_IMG_MAX:
                conn.close(); return jsonify({"error": "Profile picture too large (max 2 MB)."}), 413
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            prof_name = _ark_save_file(b64, ext, "ark_profile")

        # Gallery images — new uploads appended to existing (capped at 6)
        old_imgs = [i for i in (r["images"] or "").split(",") if i]
        new_imgs = []
        for b64 in (data.get("images") or [])[:6]:
            if not b64: continue
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > ARK_IMG_MAX:
                conn.close(); return jsonify({"error": "An image exceeds 2 MB."}), 413
            header = b64.split(",")[0] if "," in b64 else ""
            ext = ".png" if "png" in header.lower() else ".jpg"
            new_imgs.append(_ark_save_file(b64, ext, "ark_img"))
        # If replaceImages flag set, use only new; otherwise merge up to 6
        if data.get("replaceImages"):
            merged_imgs = new_imgs[:6]
        else:
            merged_imgs = (old_imgs + new_imgs)[:6]

        # Video — keep existing if no new upload
        vid_name = r["video"] or ""
        if data.get("video") and not data["video"].startswith("KEEP:"):
            b64 = data["video"]
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > ARK_VID_MAX:
                conn.close(); return jsonify({"error": "Video exceeds 20 MB."}), 413
            vid_name = _ark_save_file(b64, ".mp4", "ark_vid")

        # PDF — keep existing if no new upload
        pdf_name = r["brochure_pdf"] or ""
        if data.get("brochurePdf") and not data["brochurePdf"].startswith("KEEP:"):
            b64 = data["brochurePdf"]
            raw = base64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
            if len(raw) > ARK_PDF_MAX:
                conn.close(); return jsonify({"error": "PDF exceeds 10 MB."}), 413
            pdf_name = _ark_save_file(b64, ".pdf", "ark_brochure")

        lat = data.get("latitude", r["latitude"])
        lng = data.get("longitude", r["longitude"])
        status = data.get("status", r["status"])
        if status not in ("Planning", "Building", "Complete"):
            status = r["status"]

        conn.execute("""
            UPDATE arks SET
              name=?, population=?, population_year=?, gdp_per_capita=?, gdp_year=?,
              year_established=?, bio=?, land_area=?, website=?,
              phone=?, email=?, twitter=?, status=?,
              profile_pic=?, images=?, video=?, brochure_pdf=?,
              latitude=?, longitude=?, updated_at=datetime('now')
            WHERE id=?
        """, (
            str(data.get("name", r["name"])).strip()[:120],
            int(data["population"]) if data.get("population") else None,
            int(data["populationYear"]) if data.get("populationYear") else None,
            float(data["gdpPerCapita"]) if data.get("gdpPerCapita") else None,
            int(data["gdpYear"]) if data.get("gdpYear") else None,
            int(data["yearEstablished"]) if data.get("yearEstablished") else None,
            str(data.get("bio", r["bio"] or "")).strip()[:1200],
            float(data["landArea"]) if data.get("landArea") else None,
            str(data.get("website", r["website"] or "")).strip()[:300],
            str(data.get("phone", r["phone"] or "")).strip()[:60],
            str(data.get("email", r["email"] or "")).strip()[:120],
            str(data.get("twitter", r["twitter"] or "")).strip()[:80],
            status,
            prof_name, ",".join(merged_imgs), vid_name, pdf_name,
            float(lat), float(lng),
            ark_id,
        ))
        conn.commit(); conn.close()
        return jsonify({"success": True, "arkId": ark_id})
    except Exception as ex:
        import traceback; traceback.print_exc()
        return jsonify({"error": f"Server error: {ex}"}), 500

# ══════════════════════════════════════════════════════════════════════════════
# STARTUP
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/api/art/delete-project", methods=["POST"])
def art_delete_project():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    pid = int(data.get("projectId",0))
    try: rid = int(res_id)
    except: return jsonify({"error":"Invalid ID"}), 400
    conn = _get_art_db()
    proj = conn.execute("SELECT * FROM art_projects WHERE id=?", (pid,)).fetchone()
    if not proj: conn.close(); return jsonify({"error":"Project not found"}), 404
    is_hex  = _is_hexarchy_only(res_id, pw_raw)
    is_auth = _is_art_authorized(res_id, pw_raw)
    creator = proj["created_by"]
    is_creator = creator and rid == int(creator)
    if not (is_hex or is_auth or is_creator):
        conn.close(); return jsonify({"error":"Not authorized"}), 403
    title = proj["title"]
    _delete_media_files(ART_DIR, dict(proj).get("images"), dict(proj).get("video"),
                        dict(proj).get("pdf"), dict(proj).get("banner"), dict(proj).get("profile_pic"))
    conn.execute("DELETE FROM art_project_artists WHERE project_id=?", (pid,))
    conn.execute("DELETE FROM art_projects WHERE id=?", (pid,))
    conn.commit(); conn.close()
    if is_hex:
        try:
            ci = _get_lookup_resident(rid); cn = ci["name"] if ci else f"Res#{rid}"
            hex_audit_log(rid, cn, "Art Project Deleted", creator, title, "project", str(pid), "(deleted)")
        except Exception as _ae: print(f"[AUDIT] {_ae}")
    return jsonify({"success":True})

@app.route("/api/dev/delete-project", methods=["POST"])
def dev_delete_project():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    pid = int(data.get("projectId",0))
    try: rid = int(res_id)
    except: return jsonify({"error":"Invalid ID"}), 400
    conn = _get_dev_db()
    proj = conn.execute("SELECT * FROM dev_projects WHERE id=?", (pid,)).fetchone()
    if not proj: conn.close(); return jsonify({"error":"Project not found"}), 404
    is_hex  = _is_hexarchy_only(res_id, pw_raw)
    is_auth = _is_dev_authorized(res_id, pw_raw)
    creator = proj["created_by"]
    is_creator = creator and rid == int(creator)
    if not (is_hex or is_auth or is_creator):
        conn.close(); return jsonify({"error":"Not authorized"}), 403
    title = proj["title"]
    _delete_media_files(DEV_DIR, dict(proj).get("images"), dict(proj).get("video"),
                        dict(proj).get("pdf"), dict(proj).get("banner"), dict(proj).get("profile_pic"))
    conn.execute("DELETE FROM dev_project_contractors WHERE project_id=?", (pid,))
    conn.execute("DELETE FROM dev_projects WHERE id=?", (pid,))
    conn.commit(); conn.close()
    if is_hex:
        try:
            ci = _get_lookup_resident(rid); cn = ci["name"] if ci else f"Res#{rid}"
            hex_audit_log(rid, cn, "Dev Project Deleted", creator, title, "project", str(pid), "(deleted)")
        except Exception as _ae: print(f"[AUDIT] {_ae}")
    return jsonify({"success":True})

@app.route("/api/edu/delete-school", methods=["POST"])
def edu_delete_school():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    sid = int(data.get("schoolId",0))
    try: rid = int(res_id)
    except: return jsonify({"error":"Invalid ID"}), 400
    conn = _get_edu_db()
    school = conn.execute("SELECT * FROM schools WHERE id=?", (sid,)).fetchone()
    if not school: conn.close(); return jsonify({"error":"School not found"}), 404
    is_hex  = _is_hexarchy_only(res_id, pw_raw)
    is_auth = _is_edu_authorized(res_id, pw_raw)
    creator = school["created_by"]
    is_creator = creator and rid == int(creator)
    if not (is_hex or is_auth or is_creator):
        conn.close(); return jsonify({"error":"Not authorized"}), 403
    name = school["name"]
    conn.execute("DELETE FROM school_ratings WHERE school_id=?", (sid,))
    _delete_media_files(EDU_DIR, dict(school).get("images"), dict(school).get("video"),
                        dict(school).get("pdf"), dict(school).get("curriculum_pdf"),
                        dict(school).get("banner"), dict(school).get("logo"))
    conn.execute("DELETE FROM schools WHERE id=?", (sid,))
    conn.commit(); conn.close()
    if is_hex:
        try:
            ci = _get_lookup_resident(rid); cn = ci["name"] if ci else f"Res#{rid}"
            hex_audit_log(rid, cn, "School Deleted", creator, name, "school", str(sid), "(deleted)")
        except Exception as _ae: print(f"[AUDIT] {_ae}")
    return jsonify({"success":True})

@app.route("/api/health/delete-facility", methods=["POST"])
def health_delete_facility():
    data = request.get_json(force=True)
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    fid = int(data.get("facilityId",0))
    try: rid = int(res_id)
    except: return jsonify({"error":"Invalid ID"}), 400
    conn = _get_health_db()
    fac = conn.execute("SELECT * FROM health_facilities WHERE id=?", (fid,)).fetchone()
    if not fac: conn.close(); return jsonify({"error":"Facility not found"}), 404
    is_hex  = _is_hexarchy_only(res_id, pw_raw)
    is_auth = _is_health_authorized(res_id, pw_raw)
    creator = fac["created_by"]
    is_creator = creator and rid == int(creator)
    if not (is_hex or is_auth or is_creator):
        conn.close(); return jsonify({"error":"Not authorized"}), 403
    name = fac["name"]
    conn.execute("DELETE FROM health_ratings WHERE facility_id=?", (fid,))
    _delete_media_files(HEALTH_DIR, dict(fac).get("images"), dict(fac).get("video"),
                        dict(fac).get("pdf"), dict(fac).get("brochure_pdf"),
                        dict(fac).get("banner"), dict(fac).get("logo"))
    conn.execute("DELETE FROM health_facilities WHERE id=?", (fid,))
    conn.commit(); conn.close()
    if is_hex:
        try:
            ci = _get_lookup_resident(rid); cn = ci["name"] if ci else f"Res#{rid}"
            hex_audit_log(rid, cn, "Health Facility Deleted", creator, name, "facility", str(fid), "(deleted)")
        except Exception as _ae: print(f"[AUDIT] {_ae}")
    return jsonify({"success":True})



# ══════════════════════════════════════════════════════════════════════════════
# COIN MARKET — Buy/Sell Corp Coin
# ══════════════════════════════════════════════════════════════════════════════

def _coin_market_price(corp_id, conn):
    """Average of best bid and best ask. Returns None if no orders."""
    best_bid = conn.execute(
        "SELECT MAX(price_usd) FROM coin_orders WHERE corp_id=? AND order_type='buy' AND status IN ('open','partial')",
        (corp_id,)).fetchone()[0]
    best_ask = conn.execute(
        "SELECT MIN(price_usd) FROM coin_orders WHERE corp_id=? AND order_type='sell' AND status IN ('open','partial')",
        (corp_id,)).fetchone()[0]
    if best_bid is not None and best_ask is not None:
        return round((best_bid + best_ask) / 2, 4)
    if best_ask is not None: return round(best_ask, 4)
    if best_bid is not None: return round(best_bid, 4)
    return None

@app.route("/api/resident-bch")
def resident_bch():
    """Return a resident's BCH address from the Excel sheet."""
    res_id = request.args.get("res_id")
    try: rid = int(res_id)
    except: return jsonify({"bch":None})
    info = _get_lookup_resident(rid)
    bch = info.get("bch_address","") if info else ""
    return jsonify({"bch": bch or None})

@app.route("/api/coin/orderbook/<int:corp_id>")
def coin_orderbook(corp_id):
    """Public: return order book, price history, and caller's holdings."""
    conn = _init_synd_db()
    bids = [dict(r) for r in conn.execute(
        "SELECT price_usd, SUM(coin_qty-coin_filled) as qty FROM coin_orders WHERE corp_id=? AND order_type='buy' AND status IN ('open','partial') GROUP BY price_usd ORDER BY price_usd DESC LIMIT 20",
        (corp_id,)).fetchall()]
    asks = [dict(r) for r in conn.execute(
        "SELECT price_usd, SUM(coin_qty-coin_filled) as qty, res_id, bch_address FROM coin_orders WHERE corp_id=? AND order_type='sell' AND status IN ('open','partial') GROUP BY price_usd ORDER BY price_usd ASC LIMIT 20",
        (corp_id,)).fetchall()]
    history = [dict(r) for r in conn.execute(
        "SELECT price_usd, recorded_at FROM coin_price_history WHERE corp_id=? ORDER BY recorded_at DESC LIMIT 100",
        (corp_id,)).fetchall()]
    history.reverse()
    market_price = _coin_market_price(corp_id, conn)
    # Recent trades
    trades = [dict(r) for r in conn.execute(
        "SELECT coin_qty, price_usd, created_at FROM coin_trades WHERE corp_id=? AND status='confirmed' ORDER BY created_at DESC LIMIT 20",
        (corp_id,)).fetchall()]
    # Open sell orders detail (for matching buy-at-market)
    sell_orders = [dict(r) for r in conn.execute(
        "SELECT id, res_id, price_usd, coin_qty-coin_filled as available, bch_address FROM coin_orders WHERE corp_id=? AND order_type='sell' AND status IN ('open','partial') AND coin_qty-coin_filled > 0 ORDER BY price_usd ASC",
        (corp_id,)).fetchall()]
    # Caller holdings — passed via query param
    caller_res = request.args.get("res_id")
    holdings = 0
    if caller_res:
        row = conn.execute("SELECT coin_amount FROM corp_members WHERE corp_id=? AND res_id=?",
                           (corp_id, int(caller_res))).fetchone()
        if row: holdings = row["coin_amount"]
    # Open buy orders for this caller (for notification)
    pending_matches = []
    if caller_res:
        caller_best_ask = asks[0]["price_usd"] if asks else None
        if caller_best_ask:
            buyers = conn.execute(
                "SELECT cm.res_id, cm.price_usd, cm.coin_qty-cm.coin_filled as want FROM coin_orders cm WHERE cm.corp_id=? AND cm.order_type='buy' AND cm.status IN ('open','partial') AND cm.price_usd >= ? AND cm.res_id != ?",
                (corp_id, caller_best_ask, int(caller_res))).fetchall()
            for b in buyers:
                bi = _get_lookup_resident(b["res_id"])
                pending_matches.append({"name": bi["name"] if bi else f"Res#{b['res_id']}", "res_id": b["res_id"], "price_usd": b["price_usd"], "want_qty": b["want"]})
    conn.close()
    return jsonify({"bids": bids, "asks": asks, "history": history, "marketPrice": market_price,
                    "trades": trades, "sellOrders": sell_orders, "myHoldings": holdings,
                    "pendingMatches": pending_matches})

@app.route("/api/coin/place-order", methods=["POST"])
def coin_place_order():
    """Place a buy or sell order."""
    data = request.get_json(force=True)
    corp_id    = int(data.get("corpId", 0))
    res_id     = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    order_type = data.get("orderType")  # 'buy' or 'sell'
    price_usd  = float(data.get("priceUsd", 0))
    coin_qty   = float(data.get("coinQty", 0))
    bch_address = str(data.get("bchAddress","")).strip()
    if not corp_id or order_type not in ("buy","sell") or price_usd <= 0 or coin_qty <= 0:
        return jsonify({"error":"Invalid order parameters"}), 400
    rid, rname = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Authentication failed"}), 401
    conn = _init_synd_db()
    # For sell orders: verify caller owns enough coin
    if order_type == "sell":
        # Minimum sell order: 1000 coin (1 kilo-coin)
        if coin_qty < 1000:
            conn.close(); return jsonify({"error":"Minimum sell order is 1,000 coin (1 kilo-coin)."}), 400
        # Maximum 2 open sell orders per res# per corp
        open_sell_count = conn.execute(
            "SELECT COUNT(*) FROM coin_orders WHERE corp_id=? AND res_id=? AND order_type='sell' AND status IN ('open','partial')",
            (corp_id, rid)).fetchone()[0]
        if open_sell_count >= 2:
            conn.close(); return jsonify({"error":"You already have 2 open sell orders. Cancel one before listing more."}), 400
        row = conn.execute("SELECT coin_amount FROM corp_members WHERE corp_id=? AND res_id=?", (corp_id, rid)).fetchone()
        owned = row["coin_amount"] if row else 0
        # Count coin already in open sell orders
        locked = conn.execute(
            "SELECT COALESCE(SUM(coin_qty-coin_filled),0) FROM coin_orders WHERE corp_id=? AND res_id=? AND order_type='sell' AND status IN ('open','partial')",
            (corp_id, rid)).fetchone()[0] or 0
        available = owned - locked
        if coin_qty > available + 0.0001:
            conn.close(); return jsonify({"error":f"Insufficient coin. You own {owned:.4f}, {locked:.4f} already listed. Available: {available:.4f}"}), 400
        # For sell orders, BCH address required
        if not bch_address:
            # Try to get from resident data
            info = _get_lookup_resident(rid)
            if info and info.get("bch_address"): bch_address = info["bch_address"]
    cur = conn.execute(
        "INSERT INTO coin_orders (corp_id,res_id,order_type,price_usd,coin_qty,bch_address) VALUES (?,?,?,?,?,?)",
        (corp_id, rid, order_type, price_usd, coin_qty, bch_address))
    order_id = cur.lastrowid
    # Record price point
    market = _coin_market_price(corp_id, conn)
    if market:
        conn.execute("INSERT INTO coin_price_history (corp_id,price_usd) VALUES (?,?)", (corp_id, market))
    conn.commit(); conn.close()
    return jsonify({"success":True, "orderId": order_id})

@app.route("/api/coin/cancel-order", methods=["POST"])
def coin_cancel_order():
    data = request.get_json(force=True)
    order_id = int(data.get("orderId",0))
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _init_synd_db()
    order = conn.execute("SELECT * FROM coin_orders WHERE id=?", (order_id,)).fetchone()
    if not order: conn.close(); return jsonify({"error":"Order not found"}), 404
    if order["res_id"] != rid and not _is_hexarchy_only(res_id, pw_raw):
        conn.close(); return jsonify({"error":"Not your order"}), 403
    conn.execute("UPDATE coin_orders SET status='cancelled', updated_at=datetime('now') WHERE id=?", (order_id,))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/coin/create-trade", methods=["POST"])
def coin_create_trade():
    """Create a pending trade (buyer pays seller's BCH address). Returns trade id."""
    data = request.get_json(force=True)
    corp_id       = int(data.get("corpId",0))
    buyer_res     = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    sell_order_id = int(data.get("sellOrderId",0))
    coin_qty      = float(data.get("coinQty",0))
    rid, _ = _hex_auth_resident(buyer_res, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    if not math.isfinite(coin_qty) or coin_qty <= 0:
        return jsonify(error="Quantity must be positive and finite."),400
    conn = _init_synd_db()
    sell_order = conn.execute("SELECT * FROM coin_orders WHERE id=? AND order_type='sell' AND status IN ('open','partial')", (sell_order_id,)).fetchone()
    if not sell_order: conn.close(); return jsonify({"error":"Sell order not found or closed"}), 404
    if corp_id != sell_order["corp_id"]:
        conn.close(); return jsonify(error="Order does not belong to this corporation."),403
    corp_id = sell_order["corp_id"]
    available = sell_order["coin_qty"] - sell_order["coin_filled"]
    if coin_qty > available + 0.0001: conn.close(); return jsonify({"error":f"Only {available:.4f} coin available in this order"}), 400
    conn.close()
    return payment_unavailable()

@app.route("/api/coin/confirm-trade", methods=["POST"])
def coin_confirm_trade():
    return payment_unavailable()

@app.route("/api/coin/my-orders/<int:corp_id>")
def coin_my_orders(corp_id):
    """Return caller's open orders for this corp."""
    res_id = request.args.get("res_id")
    if not res_id: return jsonify({"orders":[]})
    conn = _init_synd_db()
    orders = [dict(r) for r in conn.execute(
        "SELECT * FROM coin_orders WHERE corp_id=? AND res_id=? AND status IN ('open','partial') ORDER BY created_at DESC",
        (corp_id, int(res_id))).fetchall()]
    conn.close()
    return jsonify({"orders": orders})


# ══════════════════════════════════════════════════════════════════════════════
# CORPORATION CEO / ELECTION / AUDIT ROUTES
# ══════════════════════════════════════════════════════════════════════════════

def _corp_auth(data):
    """Authenticate as CEO, Coin/Mind/Hand Trustee, or employee. Returns (rid, role, rname)."""
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    corp_pw = str(data.get("corpPassword","")).strip()
    corp_id = int(data.get("corpId",0))
    rid, rname = _hex_auth_resident(res_id, pw_raw)
    if not rid: return None, None, None
    conn = _init_synd_db()
    corp = conn.execute("SELECT * FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not corp: conn.close(); return None, None, None
    is_ceo = (rid == dict(corp)["ceo_res_id"]) or (corp_pw and verify_password(dict(corp)["password"], corp_pw))
    if is_ceo: conn.close(); return rid, "CEO", rname
    try:
        ct = conn.execute("SELECT trustee_res FROM corp_coin_trustees WHERE corp_id=?", (corp_id,)).fetchone()
        if ct and ct["trustee_res"] == rid: conn.close(); return rid, "Coin Trustee", rname
    except: pass
    try:
        mt = conn.execute("SELECT trustee_res FROM corp_mind_trustees WHERE corp_id=?", (corp_id,)).fetchone()
        if mt and mt["trustee_res"] == rid: conn.close(); return rid, "Mind Trustee", rname
    except: pass
    try:
        ht = conn.execute("SELECT trustee_res FROM corp_hand_trustees WHERE corp_id=?", (corp_id,)).fetchone()
        if ht and ht["trustee_res"] == rid: conn.close(); return rid, "Hand Trustee", rname
    except: pass
    conn.close()
    return rid, "employee", rname

def _is_corp_employee(res_id, corp_id, conn):
    row = conn.execute("SELECT 1 FROM corp_members WHERE corp_id=? AND res_id=?", (corp_id, res_id)).fetchone()
    return bool(row)

def _corp_equity(res_id, corp_id, conn):
    """Return this employee's equity fraction (0-1) of the company profit pool."""
    corp = conn.execute("SELECT coin_pct, mind_pct, hand_pct FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not corp: return 0
    me = conn.execute("SELECT coin_amount,mind_amount,hand_amount FROM corp_members WHERE corp_id=? AND res_id=?", (corp_id, res_id)).fetchone()
    if not me: return 0
    totals = conn.execute("SELECT SUM(coin_amount) tc, SUM(mind_amount) tm, SUM(hand_amount) th FROM corp_members WHERE corp_id=?", (corp_id,)).fetchone()
    eq = 0
    if totals["tc"] and totals["tc"] > 0: eq += (me["coin_amount"] / totals["tc"]) * (corp["coin_pct"] / 100)
    if totals["tm"] and totals["tm"] > 0: eq += (me["mind_amount"] / totals["tm"]) * (corp["mind_pct"] / 100)
    if totals["th"] and totals["th"] > 0: eq += (me["hand_amount"] / totals["th"]) * (corp["hand_pct"] / 100)
    return round(eq, 6)

@app.route("/api/corp/trigger-election", methods=["POST"])
def corp_trigger_election():
    """Trigger a new election (CEO-initiated for scheduled elections)."""
    import datetime as _dt
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _init_synd_db()
    corp = conn.execute("SELECT ceo_res_id FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not corp or rid != corp["ceo_res_id"]: conn.close(); return jsonify({"error":"CEO only"}), 403
    existing = conn.execute("SELECT id FROM corp_elections WHERE corp_id=? AND status='active'", (corp_id,)).fetchone()
    if existing: conn.close(); return jsonify({"error":"Election already active"}), 409
    end_time = (_dt.datetime.utcnow() + _dt.timedelta(days=7)).isoformat()
    conn.execute("INSERT INTO corp_elections (corp_id,status,end_time) VALUES (?,?,?)", (corp_id,"active",end_time))
    conn.commit(); conn.close()
    _corp_audit_log(corp_id, rid, str(rid), "CEO", "Scheduled Election Triggered", "election", "(none)", "active 7-day election")
    return jsonify({"success":True})

@app.route("/api/corp/set-election-date", methods=["POST"])
def corp_set_election_date():
    """CEO sets a scheduled election date (ISO format YYYY-MM-DD)."""
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    date_str = str(data.get("electionDate","")).strip()
    res_id = data.get("residentId")
    pw_raw = str(data.get("password","")).strip()
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _init_synd_db()
    corp = conn.execute("SELECT ceo_res_id FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not corp or rid != corp["ceo_res_id"]: conn.close(); return jsonify({"error":"CEO only"}), 403
    conn.execute("UPDATE corporations SET election_date=? WHERE corp_id=?", (date_str or None, corp_id))
    conn.commit(); conn.close()
    _corp_audit_log(corp_id, rid, str(rid), "CEO", "Scheduled Election Date Set", "election_date", "(previous)", date_str)
    return jsonify({"success":True})

@app.route("/api/corp/election-date/<int:corp_id>")
def corp_get_election_date(corp_id):
    conn = _init_synd_db()
    row = conn.execute("SELECT election_date FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    conn.close()
    return jsonify({"electionDate": row["election_date"] if row else None})

@app.route("/api/corp/active-elections")
def corp_active_elections():
    """Return list of corp_ids that have an active election — for citizen portal flash."""
    res_id = request.args.get("res_id")
    if not res_id: return jsonify({"corps":[]})
    conn = _init_synd_db()
    member_corps = [r["corp_id"] for r in conn.execute(
        "SELECT corp_id FROM corp_members WHERE res_id=?", (int(res_id),)).fetchall()]
    active = []
    for cid in member_corps:
        elec = conn.execute("SELECT id FROM corp_elections WHERE corp_id=? AND status='active'", (cid,)).fetchone()
        if elec: active.append(cid)
    conn.close()
    return jsonify({"corps": active})

@app.route("/api/corp/election-voted")
def corp_election_voted():
    """Check if a resident has already voted in a corp's active election."""
    try:
        corp_id = int(request.args.get("corp_id", 0))
        res_id  = int(request.args.get("res_id", 0))
    except: return jsonify({"voted": False})
    conn = _init_synd_db()
    elec = conn.execute("SELECT id FROM corp_elections WHERE corp_id=? AND status='active'", (corp_id,)).fetchone()
    if not elec: conn.close(); return jsonify({"voted": True})  # no active election = no need to vote
    voted = conn.execute("SELECT 1 FROM corp_election_votes WHERE election_id=? AND voter_res=?",
                         (elec["id"], res_id)).fetchone()
    conn.close()
    return jsonify({"voted": bool(voted)})

@app.route("/api/corp/verify-ceo", methods=["POST"])
def corp_verify_ceo():
    """Check if caller is CEO (citizen portal session only — no separate corp password)."""
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    res_id = data.get("residentId")
    pw_raw = str(data.get("password","")).strip()
    if not corp_id: return jsonify({"isCeo":False}), 400
    try: rid = int(res_id)
    except: return jsonify({"isCeo":False})
    rid_auth, _ = _hex_auth_resident(rid, pw_raw)
    if not rid_auth: return jsonify({"isCeo":False})
    conn = _init_synd_db()
    corp = conn.execute("SELECT ceo_res_id FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    conn.close()
    if not corp: return jsonify({"isCeo":False})
    return jsonify({"isCeo": rid_auth == corp["ceo_res_id"], "ceoResId": corp["ceo_res_id"]})

@app.route("/api/corp/audit/<int:corp_id>")
def corp_get_audit(corp_id):
    conn = _init_synd_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM corp_audit WHERE corp_id=? ORDER BY created_at DESC LIMIT 200", (corp_id,)).fetchall()]
    conn.close()
    return jsonify({"entries": rows})

def _corp_audit_log(corp_id, actor_res, actor_name, role, action, field, before, after):
    conn = _init_synd_db()
    conn.execute("INSERT INTO corp_audit (corp_id,actor_res,actor_name,role,action,field_name,value_before,value_after) VALUES (?,?,?,?,?,?,?,?)",
                 (corp_id, actor_res, actor_name, role, action, field, str(before), str(after)))
    conn.commit(); conn.close()

@app.route("/api/corp/update-hand", methods=["POST"])
def corp_update_hand():
    """CEO or Hand Trustee can update hand_amount for a member."""
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    target_res = int(data.get("targetRes",0))
    new_hand = float(data.get("handAmount",0))
    rid, role, rname = _corp_auth(data)
    if not rid or role not in ("CEO","Hand Trustee"):
        return jsonify({"error":"Only the CEO or Hand Trustee can update hand values."}), 403
    conn = _init_synd_db()
    old = conn.execute("SELECT hand_amount FROM corp_members WHERE corp_id=? AND res_id=?", (corp_id, target_res)).fetchone()
    old_val = old["hand_amount"] if old else 0
    conn.execute("UPDATE corp_members SET hand_amount=? WHERE corp_id=? AND res_id=?", (new_hand, corp_id, target_res))
    conn.commit(); conn.close()
    _corp_audit_log(corp_id, rid, rname, role, f"Hand Updated (Res #{target_res})", "hand_amount", old_val, new_hand)
    return jsonify({"success":True})

@app.route("/api/corp/update-tokens", methods=["POST"])
def corp_update_tokens():
    """CEO/Trustees update token amounts, salary, and hand_per_week."""
    data = request.get_json(force=True)
    corp_id    = int(data.get("corpId",0))
    target_res = int(data.get("targetRes",0))
    rid, role, rname = _corp_auth(data)
    if not rid or role not in ("CEO","Hand Trustee","Coin Trustee","Mind Trustee"):
        return jsonify({"error":"Only the CEO or a Trustee can update members."}), 403
    conn = _init_synd_db()
    old = conn.execute("SELECT coin_amount,mind_amount,hand_amount,salary,hand_per_week FROM corp_members WHERE corp_id=? AND res_id=?",
                       (corp_id, target_res)).fetchone()
    if not old: conn.close(); return jsonify({"error":"Member not found."}), 404
    changes = []
    if role in ("CEO","Hand Trustee"):
        salary_raw = data.get("salary"); hpw_raw = data.get("handPerWeek")
        new_sal = float(salary_raw) if salary_raw not in (None,"","null") else None
        new_hpw = float(hpw_raw)    if hpw_raw    not in (None,"","null") else None
        if new_sal != old["salary"]:     changes.append(f"salary {old['salary']}\u2192{new_sal}")
        if new_hpw != old["hand_per_week"]: changes.append(f"hand/wk {old['hand_per_week']}\u2192{new_hpw}")
        conn.execute("UPDATE corp_members SET salary=?,hand_per_week=? WHERE corp_id=? AND res_id=?", (new_sal,new_hpw,corp_id,target_res))
        new_hand = float(data.get("handAmount", old["hand_amount"] or 0))
        if new_hand != (old["hand_amount"] or 0): changes.append(f"hand {old['hand_amount']}\u2192{new_hand}")
        conn.execute("UPDATE corp_members SET hand_amount=? WHERE corp_id=? AND res_id=?", (new_hand,corp_id,target_res))
    if role in ("CEO","Coin Trustee"):
        new_coin = float(data.get("coinAmount", old["coin_amount"] or 0))
        if new_coin != (old["coin_amount"] or 0): changes.append(f"coin {old['coin_amount']}\u2192{new_coin}")
        conn.execute("UPDATE corp_members SET coin_amount=? WHERE corp_id=? AND res_id=?", (new_coin,corp_id,target_res))
    if role in ("CEO","Mind Trustee"):
        new_mind = float(data.get("mindAmount", old["mind_amount"] or 0))
        if new_mind != (old["mind_amount"] or 0): changes.append(f"mind {old['mind_amount']}\u2192{new_mind}")
        conn.execute("UPDATE corp_members SET mind_amount=? WHERE corp_id=? AND res_id=?", (new_mind,corp_id,target_res))
    conn.commit(); conn.close()
    if changes:
        _corp_audit_log(corp_id, rid, rname, role, f"Member Updated (Res #{target_res})", "tokens", "(previous)", ", ".join(changes))
    return jsonify({"success":True})

@app.route("/api/corp/set-trustee", methods=["POST"])
def corp_set_trustee():
    """CEO sets or removes a Coin, Mind, or Hand Trustee."""
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    trustee_type = str(data.get("trusteeType","hand")).lower()
    trustee_res_raw = data.get("trusteeRes")
    rid, role, rname = _corp_auth(data)
    if not rid or role != "CEO": return jsonify({"error":"Only the CEO can assign trustees."}), 403
    table_map = {"coin":"corp_coin_trustees","mind":"corp_mind_trustees","hand":"corp_hand_trustees"}
    table = table_map.get(trustee_type)
    if not table: return jsonify({"error":"Invalid trustee type."}), 400
    conn = _init_synd_db()
    name_map = {r["res_num"]: (r.get("first_name","")+" "+r.get("last_name","")).strip() for r in _get_all_active_residents()}
    if trustee_res_raw is None or str(trustee_res_raw).strip() in ("","null","None"):
        conn.execute(f"DELETE FROM {table} WHERE corp_id=?", (corp_id,))
        conn.commit(); conn.close()
        _corp_audit_log(corp_id, rid, rname, "CEO", f"{trustee_type.title()} Trustee Removed", "trustee", "(previous)", "none")
        return jsonify({"success":True,"trustee_name":""})
    trustee_res = int(trustee_res_raw)
    tname = name_map.get(trustee_res, f"Res#{trustee_res}")
    conn.execute(f"INSERT OR REPLACE INTO {table} (corp_id,trustee_res,assigned_by) VALUES (?,?,?)", (corp_id, trustee_res, rid))
    conn.commit(); conn.close()
    _corp_audit_log(corp_id, rid, rname, "CEO", f"{trustee_type.title()} Trustee Assigned", "trustee_res", "(previous)", f"{tname} (#{trustee_res})")
    return jsonify({"success":True,"trustee_name":tname})

@app.route("/api/corp/save-profile", methods=["POST"])
def corp_save_profile():
    import base64 as _b64, uuid as _uuid
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    rid, role, rname = _corp_auth(data)
    if not rid or role not in ("CEO",): return jsonify({"error":"CEO only."}), 403
    def save_f(b64, ext, prefix="cp"):
        os.makedirs(SYND_MEDIA_DIR, exist_ok=True)
        raw = _b64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
        fn = f"{prefix}_{corp_id}_{_uuid.uuid4().hex[:8]}{ext}"
        open(os.path.join(SYND_MEDIA_DIR,fn),"wb").write(raw); return fn
    conn = _init_synd_db()
    old = conn.execute("SELECT * FROM corp_profiles WHERE corp_id=?", (corp_id,)).fetchone()
    old = dict(old) if old else {}
    pic = old.get("profile_pic","") or ""
    ban = old.get("banner","") or ""
    vid = old.get("video","") or ""
    pdf_f = old.get("pdf","") or ""
    if data.get("profilePic"):
        hdr = data["profilePic"].split(",")[0] if "," in data["profilePic"] else ""
        pic = save_f(data["profilePic"], ".png" if "png" in hdr else ".jpg", "cppic")
    if data.get("banner"):
        hdr = data["banner"].split(",")[0] if "," in data["banner"] else ""
        ban = save_f(data["banner"], ".png" if "png" in hdr else ".jpg", "cpban")
    if data.get("video"):
        vid = save_f(data["video"], ".mp4", "cpvid")
    if data.get("pdf"):
        pdf_f = save_f(data["pdf"], ".pdf", "cppdf")
    # Gallery — merge old + new (max 6)
    old_gallery = [i for i in (old.get("gallery","") or "").split(",") if i]
    new_gallery = []
    for b64 in (data.get("gallery") or [])[:6]:
        if not b64: continue
        hdr = b64.split(",")[0] if "," in b64 else ""
        new_gallery.append(save_f(b64, ".png" if "png" in hdr else ".jpg", "cpgal"))
    gallery = (old_gallery + new_gallery)[:6]
    policies = [str(data.get(f"policy{i}","")).strip()[:60] for i in range(1,7)]
    fields = (data.get("bio",""), pic, ban, data.get("slogan",""),
              ",".join(gallery), vid, pdf_f, *policies)
    if old:
        conn.execute("UPDATE corp_profiles SET bio=?,profile_pic=?,banner=?,slogan=?,gallery=?,video=?,pdf=?,policy1=?,policy2=?,policy3=?,policy4=?,policy5=?,policy6=?,updated_at=datetime('now') WHERE corp_id=?",
                     (*fields, corp_id))
    else:
        conn.execute("INSERT INTO corp_profiles (corp_id,bio,profile_pic,banner,slogan,gallery,video,pdf,policy1,policy2,policy3,policy4,policy5,policy6) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (corp_id, *fields))
    conn.commit(); conn.close()
    _corp_audit_log(corp_id, rid, rname, "CEO", "CEO Profile Updated", "profile", "(previous)", "updated")
    return jsonify({"success":True})

@app.route("/api/corp/get-profile/<int:corp_id>")
def corp_get_profile(corp_id):
    conn = _init_synd_db()
    p = conn.execute("SELECT * FROM corp_profiles WHERE corp_id=?", (corp_id,)).fetchone()
    ht = conn.execute("SELECT trustee_res FROM corp_hand_trustees WHERE corp_id=?", (corp_id,)).fetchone()
    avg = conn.execute("SELECT AVG(rating) av, COUNT(*) cnt FROM corp_anon_ratings WHERE corp_id=?", (corp_id,)).fetchone()
    comments = [dict(r) for r in conn.execute(
        "SELECT body, created_at FROM corp_anon_comments WHERE corp_id=? ORDER BY created_at DESC LIMIT 50", (corp_id,)).fetchall()]
    try: ct = conn.execute("SELECT trustee_res FROM corp_coin_trustees WHERE corp_id=?", (corp_id,)).fetchone()
    except: ct = None
    try: mt_row = conn.execute("SELECT trustee_res FROM corp_mind_trustees WHERE corp_id=?", (corp_id,)).fetchone()
    except: mt_row = None
    conn.close()
    name_map = {r["res_num"]:(r.get("first_name","")+" "+r.get("last_name","")).strip() for r in _get_all_active_residents()}
    return jsonify({
        "profile": dict(p) if p else None,
        "handTrustee": ht["trustee_res"] if ht else None,
        "handTrusteeName": name_map.get(ht["trustee_res"],"") if ht else "",
        "coinTrustee": ct["trustee_res"] if ct else None,
        "coinTrusteeName": name_map.get(ct["trustee_res"],"") if ct else "",
        "mindTrustee": mt_row["trustee_res"] if mt_row else None,
        "mindTrusteeName": name_map.get(mt_row["trustee_res"],"") if mt_row else "",
        "avgRating": round(avg["av"],1) if avg["av"] else None,
        "ratingCount": avg["cnt"] or 0,
        "comments": comments
    })

@app.route("/api/corp/save-candidate", methods=["POST"])
def corp_save_candidate():
    import base64 as _b64, uuid as _uuid
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    rid, rname = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _init_synd_db()
    if not _is_corp_employee(rid, corp_id, conn): conn.close(); return jsonify({"error":"Only employees can self-nominate."}), 403
    def save_f(b64, ext, prefix="cand"):
        os.makedirs(SYND_MEDIA_DIR, exist_ok=True)
        raw = _b64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
        fn = f"{prefix}_{corp_id}_{rid}_{_uuid.uuid4().hex[:8]}{ext}"
        open(os.path.join(SYND_MEDIA_DIR,fn),"wb").write(raw); return fn
    old = conn.execute("SELECT * FROM corp_candidates WHERE corp_id=? AND res_id=?", (corp_id,rid)).fetchone()
    old = dict(old) if old else {}
    pic = old.get("profile_pic","") or ""
    ban = old.get("banner","") or ""
    vid = old.get("video","") or ""
    pdf_f = old.get("pdf","") or ""
    if data.get("profilePic"):
        hdr = data["profilePic"].split(",")[0] if "," in data["profilePic"] else ""
        pic = save_f(data["profilePic"], ".png" if "png" in hdr else ".jpg", "cpic")
    if data.get("banner"):
        hdr = data["banner"].split(",")[0] if "," in data["banner"] else ""
        ban = save_f(data["banner"], ".png" if "png" in hdr else ".jpg", "cban")
    if data.get("video"):
        vid = save_f(data["video"], ".mp4", "cvid")
    if data.get("pdf"):
        pdf_f = save_f(data["pdf"], ".pdf", "cpdf")
    old_gallery = [i for i in (old.get("gallery","") or "").split(",") if i]
    new_gallery = []
    for b64 in (data.get("gallery") or [])[:6]:
        if not b64: continue
        hdr = b64.split(",")[0] if "," in b64 else ""
        new_gallery.append(save_f(b64, ".png" if "png" in hdr else ".jpg", "cgal"))
    gallery = (old_gallery + new_gallery)[:6]
    policies = [str(data.get(f"policy{i}","")).strip()[:60] for i in range(1,7)]
    fields = (data.get("slogan",""), data.get("bio",""), pic, ban,
              ",".join(gallery), vid, pdf_f, *policies)
    if old:
        conn.execute("UPDATE corp_candidates SET slogan=?,bio=?,profile_pic=?,banner=?,gallery=?,video=?,pdf=?,policy1=?,policy2=?,policy3=?,policy4=?,policy5=?,policy6=? WHERE corp_id=? AND res_id=?",
                     (*fields, corp_id, rid))
    else:
        conn.execute("INSERT INTO corp_candidates (corp_id,res_id,slogan,bio,profile_pic,banner,gallery,video,pdf,policy1,policy2,policy3,policy4,policy5,policy6) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (corp_id, rid, *fields))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/corp/candidates/<int:corp_id>")
def corp_get_candidates(corp_id):
    conn = _init_synd_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM corp_candidates WHERE corp_id=? ORDER BY created_at", (corp_id,)).fetchall()]
    conn.close()
    name_map = {r['res_num']: (r.get('first_name','')+' '+r.get('last_name','')).strip() for r in _get_all_active_residents()}
    for r in rows: r["name"] = name_map.get(r["res_id"], f"Res#{r['res_id']}")
    return jsonify({"candidates": rows})

@app.route("/api/corp/rate-person", methods=["POST"])
def corp_rate_person():
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    subject_res = int(data.get("subjectRes",0))
    rating = int(data.get("rating",5))
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _init_synd_db()
    if not _is_corp_employee(rid, corp_id, conn): conn.close(); return jsonify({"error":"Only employees can rate."}), 403
    if rating < 0 or rating > 10: conn.close(); return jsonify({"error":"Rating 0-10"}), 400
    conn.execute("INSERT INTO corp_person_ratings (corp_id,rater_res,subject_res,rating) VALUES (?,?,?,?) ON CONFLICT(corp_id,rater_res,subject_res) DO UPDATE SET rating=excluded.rating, updated_at=datetime('now')",
                 (corp_id,rid,subject_res,rating))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/corp/comment-person", methods=["POST"])
def corp_comment_person():
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    subject_res = int(data.get("subjectRes",0))
    body = str(data.get("body","")).strip()[:600]
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _init_synd_db()
    if not _is_corp_employee(rid, corp_id, conn): conn.close(); return jsonify({"error":"Only employees can comment."}), 403
    cnt = conn.execute("SELECT COUNT(*) FROM corp_person_comments WHERE corp_id=? AND rater_res=? AND subject_res=?", (corp_id,rid,subject_res)).fetchone()[0]
    if cnt >= 3: conn.close(); return jsonify({"error":"Max 3 comments per person."}), 429
    if not body: conn.close(); return jsonify({"error":"Empty comment."}), 400
    conn.execute("INSERT INTO corp_person_comments (corp_id,rater_res,subject_res,body) VALUES (?,?,?,?)", (corp_id,rid,subject_res,body))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/corp/person-ratings/<int:corp_id>/<int:subject_res>")
def corp_person_ratings(corp_id, subject_res):
    conn = _init_synd_db()
    avg = conn.execute("SELECT AVG(rating) av, COUNT(*) cnt FROM corp_person_ratings WHERE corp_id=? AND subject_res=?", (corp_id,subject_res)).fetchone()
    comments = [dict(r) for r in conn.execute("SELECT rater_res, body, created_at FROM corp_person_comments WHERE corp_id=? AND subject_res=? ORDER BY created_at DESC", (corp_id,subject_res)).fetchall()]
    conn.close()
    nmap={r["res_num"]: (r.get("first_name","")+" "+r.get("last_name","")).strip() for r in _get_all_active_residents()}
    for c in comments: c["rater_name"] = nmap.get(c["rater_res"], f"Res#{c['rater_res']}")
    return jsonify({"avgRating": round(avg["av"],1) if avg["av"] else None, "ratingCount": avg["cnt"] or 0, "comments": comments})

@app.route("/api/corp/rate-corp", methods=["POST"])
def corp_rate_corp():
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    rating = int(data.get("rating",5))
    body = str(data.get("body","")).strip()[:600]
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _init_synd_db()
    if not _is_corp_employee(rid, corp_id, conn): conn.close(); return jsonify({"error":"Employees only."}), 403
    if rating < 0 or rating > 10: conn.close(); return jsonify({"error":"Rating 0-10"}), 400
    conn.execute("INSERT INTO corp_anon_ratings (corp_id,rater_res,rating) VALUES (?,?,?) ON CONFLICT(corp_id,rater_res) DO UPDATE SET rating=excluded.rating, updated_at=datetime('now')", (corp_id,rid,rating))
    if body:
        cnt = conn.execute("SELECT COUNT(*) FROM corp_anon_comments WHERE corp_id=? AND rater_res=?", (corp_id,rid)).fetchone()[0]
        if cnt < 3:
            conn.execute("INSERT INTO corp_anon_comments (corp_id,rater_res,body) VALUES (?,?,?)", (corp_id,rid,body))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/corp/recall-status/<int:corp_id>")
def corp_recall_status(corp_id):
    import datetime as _dt
    cutoff = (_dt.datetime.utcnow() - _dt.timedelta(days=30)).isoformat()
    conn = _init_synd_db()
    conn.execute("DELETE FROM corp_recall_votes WHERE corp_id=? AND voted_at < ?", (corp_id, cutoff))
    conn.commit()
    total_emp = conn.execute("SELECT COUNT(*) FROM corp_members WHERE corp_id=?", (corp_id,)).fetchone()[0] or 1
    votes = [dict(r) for r in conn.execute("SELECT res_id, reason, voted_at FROM corp_recall_votes WHERE corp_id=? ORDER BY voted_at DESC", (corp_id,)).fetchall()]
    count = len(votes)
    threshold = total_emp / 3
    passed = count >= threshold
    # Check for active election
    elec = conn.execute("SELECT * FROM corp_elections WHERE corp_id=? AND status='active'", (corp_id,)).fetchone()
    conn.close()
    return jsonify({"count":count,"total":total_emp,"threshold":threshold,"pct":round(count/total_emp*100,1),"passed":passed,"votes":votes,"election":dict(elec) if elec else None})

@app.route("/api/corp/recall-vote", methods=["POST"])
def corp_recall_vote():
    import datetime as _dt
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    reason = str(data.get("reason","")).strip()[:500]
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _init_synd_db()
    if not _is_corp_employee(rid, corp_id, conn): conn.close(); return jsonify({"error":"Only employees can vote."}), 403
    cutoff = (_dt.datetime.utcnow() - _dt.timedelta(days=30)).isoformat()
    conn.execute("DELETE FROM corp_recall_votes WHERE corp_id=? AND voted_at < ?", (corp_id,cutoff))
    conn.execute("INSERT INTO corp_recall_votes (corp_id,res_id,reason,voted_at) VALUES (?,?,?,datetime('now')) ON CONFLICT(corp_id,res_id) DO UPDATE SET reason=excluded.reason,voted_at=excluded.voted_at", (corp_id,rid,reason))
    conn.commit()
    total_emp = conn.execute("SELECT COUNT(*) FROM corp_members WHERE corp_id=?", (corp_id,)).fetchone()[0] or 1
    count = conn.execute("SELECT COUNT(*) FROM corp_recall_votes WHERE corp_id=?", (corp_id,)).fetchone()[0]
    passed = count >= total_emp / 3
    if passed:
        existing_elec = conn.execute("SELECT id FROM corp_elections WHERE corp_id=? AND status='active'", (corp_id,)).fetchone()
        if not existing_elec:
            end_time = (_dt.datetime.utcnow() + _dt.timedelta(days=7)).isoformat()
            conn.execute("INSERT INTO corp_elections (corp_id,status,end_time) VALUES (?,?,?)", (corp_id,"active",end_time))
            conn.commit()
    conn.close()
    return jsonify({"success":True,"count":count,"passed":passed})

@app.route("/api/corp/recall-remove", methods=["POST"])
def corp_recall_remove():
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _init_synd_db()
    conn.execute("DELETE FROM corp_recall_votes WHERE corp_id=? AND res_id=?", (corp_id,rid))
    conn.commit(); conn.close()
    return jsonify({"success":True})

@app.route("/api/corp/election-vote", methods=["POST"])
def corp_election_vote():
    import datetime as _dt
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    candidate_res = int(data.get("candidateRes",0))
    score = int(data.get("score",5))
    res_id = data.get("residentId"); pw_raw = str(data.get("password","")).strip()
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _init_synd_db()
    if not _is_corp_employee(rid, corp_id, conn): conn.close(); return jsonify({"error":"Employees only."}), 403
    elec = conn.execute("SELECT * FROM corp_elections WHERE corp_id=? AND status='active'", (corp_id,)).fetchone()
    if not elec: conn.close(); return jsonify({"error":"No active election."}), 404
    if elec["end_time"] and elec["end_time"] < _dt.datetime.utcnow().isoformat():
        conn.close(); return jsonify({"error":"Election has ended."}), 400
    weight = _corp_equity(rid, corp_id, conn)
    conn.execute("INSERT INTO corp_election_votes (election_id,corp_id,voter_res,candidate_res,score,equity_weight) VALUES (?,?,?,?,?,?) ON CONFLICT(election_id,voter_res,candidate_res) DO UPDATE SET score=excluded.score,equity_weight=excluded.equity_weight",
                 (elec["id"],corp_id,rid,candidate_res,score,weight))
    conn.commit(); conn.close()
    return jsonify({"success":True, "weight":weight})

def _corp_maybe_autostart_election(conn, corp_id):
    """Start a scheduled election automatically when its date passes.

    Previously the election only started if the CEO personally loaded the page
    (the client called /trigger-election, which is CEO-only). Any other viewer
    saw "Election starting now!" stuck forever, because the trigger 403'd. This
    runs on every election-results fetch — no auth, no CEO required — so the
    election actually begins for everyone the moment the date arrives.

    Idempotent: won't start if one is already active, and won't re-run a
    scheduled election that has already been held for the current date. Setting
    a new future date via the CEO tab re-arms it.
    """
    import datetime as _dt
    row = conn.execute("SELECT election_date FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    if not row or not row["election_date"]:
        return
    ed = str(row["election_date"]).strip()
    if ed > _dt.date.today().isoformat():
        return  # scheduled in the future
    if conn.execute("SELECT 1 FROM corp_elections WHERE corp_id=? AND status='active'", (corp_id,)).fetchone():
        return  # already running
    # Already held the scheduled election for this date? (a closed election
    # that started on/after the scheduled date means yes)
    if conn.execute("SELECT 1 FROM corp_elections WHERE corp_id=? AND status='closed' AND date(start_time) >= date(?)",
                    (corp_id, ed)).fetchone():
        return
    end_time = (_dt.datetime.utcnow() + _dt.timedelta(days=7)).isoformat()
    conn.execute("INSERT INTO corp_elections (corp_id,status,end_time) VALUES (?,?,?)",
                 (corp_id, "active", end_time))
    conn.commit()
    try:
        _corp_audit_log(corp_id, 0, "system", "System", "Scheduled Election Auto-Started",
                        "election", "(none)", "active 7-day election")
    except Exception:
        pass


@app.route("/api/corp/election-results/<int:corp_id>")
def corp_election_results(corp_id):
    import datetime as _dt
    conn = _init_synd_db()
    # Auto-start a scheduled election if its date has passed (server-side, no CEO needed)
    try: _corp_maybe_autostart_election(conn, corp_id)
    except Exception as _e: print(f"[WARN] auto-start election corp#{corp_id}: {_e}")
    elec = conn.execute("SELECT * FROM corp_elections WHERE corp_id=? AND status='active'", (corp_id,)).fetchone()
    if not elec: conn.close(); return jsonify({"election":None})
    elec_d = dict(elec)
    # Tally weighted scores per candidate
    rows = conn.execute("SELECT candidate_res, SUM(score*equity_weight) ws, SUM(equity_weight) tw, COUNT(*) votes FROM corp_election_votes WHERE election_id=? GROUP BY candidate_res ORDER BY ws/NULLIF(tw,0) DESC", (elec["id"],)).fetchall()
    results = [{"candidateRes":r["candidate_res"],"weightedScore":round(r["ws"]/r["tw"],2) if r["tw"] else 0,"votes":r["votes"]} for r in rows]
    # If the election's time is up, finalize it.
    now = _dt.datetime.utcnow().isoformat()
    if elec["end_time"] and elec["end_time"] < now:
        # Remove any prior closed election first — corp_elections has
        # UNIQUE(corp_id,status), so a leftover 'closed' row would make the
        # active→closed transition fail and freeze the election permanently.
        conn.execute("DELETE FROM corp_elections WHERE corp_id=? AND status='closed'", (corp_id,))
        if results:
            winner = results[0]["candidateRes"]
            conn.execute("UPDATE corp_elections SET status='closed', winner_res=? WHERE id=?", (winner, elec["id"]))
            conn.execute("UPDATE corporations SET ceo_res_id=? WHERE corp_id=?", (winner, corp_id))
            elec_d["status"] = "closed"; elec_d["winner_res"] = winner
        else:
            # Nobody nominated themselves — close with no winner, keep the current CEO,
            # so the corp doesn't sit in "CEO Election In Progress" forever.
            conn.execute("UPDATE corp_elections SET status='closed', winner_res=NULL WHERE id=?", (elec["id"],))
            elec_d["status"] = "closed"; elec_d["winner_res"] = None
        conn.execute("DELETE FROM corp_recall_votes WHERE corp_id=?", (corp_id,))
        conn.commit()
    conn.close()
    nmap={r["res_num"]: (r.get("first_name","")+" "+r.get("last_name","")).strip() for r in _get_all_active_residents()}
    for r in results: r["name"]=nmap.get(r["candidateRes"],f"Res#{r['candidateRes']}")
    return jsonify({"election":elec_d,"results":results})

# ══════════════════════════════════════════════════════════════════════════════
# RECALL HEXARCHY SYSTEM
# ══════════════════════════════════════════════════════════════════════════════
RECALL_DB_PATH = os.path.join(BASE_DIR, "recall.db")

def _get_recall_db():
    conn = sqlite3.connect(RECALL_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS recall_votes (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            res_id    INTEGER NOT NULL UNIQUE,
            reason    TEXT    NOT NULL DEFAULT '',
            voted_at  TEXT    DEFAULT (datetime('now'))
        );
    """)
    conn.commit()
    return conn

def _count_ubi_residents():
    """Count active residents receiving UBI who have a BCH address."""
    residents = _get_all_active_residents()
    return sum(1 for r in residents if float(r.get("payment_ubi") or 0) > 0 and r.get("bch_address","").strip())


def _is_ubi_resident(res_id):
    """Check if a single resident is receiving UBI and has a BCH address."""
    r = _get_resident(res_id)
    if not r: return False
    return float(r.get("payment_ubi") or 0) > 0 and bool(r.get("bch_address","").strip())


def recall_page():
    return Response(open(os.path.join(BASE_DIR,"templates","recall.html"),encoding="utf-8").read(), mimetype="text/html")

@app.route("/api/recall/status", methods=["GET"])
def recall_status():
    """Public: return current recall vote count, threshold, and recent votes."""
    import datetime as _dt
    cutoff = (_dt.datetime.utcnow() - _dt.timedelta(days=30)).isoformat()
    conn = _get_recall_db()
    # Purge expired votes
    conn.execute("DELETE FROM recall_votes WHERE voted_at < ?", (cutoff,))
    conn.commit()
    rows = conn.execute(
        "SELECT res_id, reason, voted_at FROM recall_votes ORDER BY voted_at DESC LIMIT 100"
    ).fetchall()
    conn.close()
    total_ubi = _count_ubi_residents()
    threshold = total_ubi / 3
    votes = [{"res_id": r["res_id"], "reason": r["reason"], "voted_at": r["voted_at"]} for r in rows]
    count = len(votes)
    passed = count >= threshold
    return jsonify({
        "count": count,
        "total_ubi": total_ubi,
        "threshold": threshold,
        "pct": round(count / total_ubi * 100, 1) if total_ubi > 0 else 0,
        "passed": passed,
        "votes": votes,
    })

@app.route("/api/recall/vote", methods=["POST"])
def recall_vote():
    """Cast or update a recall vote. Requires UBI-eligible resident."""
    import datetime as _dt
    data = request.get_json(force=True)
    res_id  = data.get("residentId")
    pw_raw  = str(data.get("password","")).strip()
    reason  = str(data.get("reason","")).strip()[:500]
    # Authenticate
    try: res_id = int(res_id)
    except: return jsonify({"error":"Invalid Res#"}), 400
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid:
        return jsonify({"error":"Authentication failed."}), 401
    if not _is_ubi_resident(rid):
        return jsonify({"error":"Only UBI-enabled citizens may vote in a recall."}), 403
    # Purge expired first
    cutoff = (_dt.datetime.utcnow() - _dt.timedelta(days=30)).isoformat()
    conn = _get_recall_db()
    conn.execute("DELETE FROM recall_votes WHERE voted_at < ?", (cutoff,))
    # Upsert
    conn.execute(
        "INSERT INTO recall_votes (res_id, reason, voted_at) VALUES (?,?,datetime('now')) "
        "ON CONFLICT(res_id) DO UPDATE SET reason=excluded.reason, voted_at=excluded.voted_at",
        (rid, reason)
    )
    conn.commit()
    # Check if threshold passed → auto-trigger hexarchy election
    rows = conn.execute("SELECT COUNT(*) FROM recall_votes").fetchone()[0]
    conn.close()
    total_ubi = _count_ubi_residents()
    passed = rows >= total_ubi / 3
    if passed:
        _trigger_recall_election()
    return jsonify({"success": True, "count": rows, "passed": passed})

@app.route("/api/recall/remove", methods=["POST"])
def recall_remove():
    """Remove own recall vote."""
    data = request.get_json(force=True)
    res_id = data.get("residentId")
    pw_raw = str(data.get("password","")).strip()
    try: res_id = int(res_id)
    except: return jsonify({"error":"Invalid"}), 400
    rid, _ = _hex_auth_resident(res_id, pw_raw)
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _get_recall_db()
    conn.execute("DELETE FROM recall_votes WHERE res_id=?", (rid,))
    conn.commit()
    conn.close()
    return jsonify({"success": True})

def _trigger_recall_election():
    """Automatically open the hexarchy election when recall threshold is reached."""
    try:
        with get_election_db() as conn:
            current = conn.execute("SELECT value FROM election_state WHERE key='hexarchy_open'").fetchone()
            if current and current["value"] == "1":
                return  # Already open
            conn.execute("INSERT OR REPLACE INTO election_state (key,value) VALUES ('hexarchy_open','1')")
            conn.commit()
    except Exception as e:
        print(f"[RECALL] Failed to trigger election: {e}")


# ── Corp Audit Revert ─────────────────────────────────────────────────────────
@app.route("/api/corp/audit-revert", methods=["POST"])
def corp_audit_revert():
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0)); audit_id = int(data.get("auditId",0))
    rid, role, rname = _corp_auth(data)
    if not rid or role != "CEO": return jsonify({"error":"Only the CEO can revert audit entries."}), 403
    conn = _init_synd_db()
    entry = conn.execute("SELECT * FROM corp_audit WHERE id=? AND corp_id=?", (audit_id, corp_id)).fetchone()
    if not entry: conn.close(); return jsonify({"error":"Audit entry not found."}), 404
    entry = dict(entry)
    if entry.get("reverted"): conn.close(); return jsonify({"error":"Already reverted."}), 400
    conn.execute("UPDATE corp_audit SET reverted=1,reverted_by=?,reverted_at=datetime('now') WHERE id=?", (rid, audit_id))
    conn.commit(); conn.close()
    _corp_audit_log(corp_id, rid, rname, "CEO", f"Reverted: {entry['action']}", entry["field_name"], entry["value_after"], entry["value_before"])
    return jsonify({"success":True})

# ── Depreciate tokens ─────────────────────────────────────────────────────────
@app.route("/api/corp/depreciate", methods=["POST"])
def corp_depreciate():
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0)); token_type = str(data.get("tokenType","mind")).lower()
    rid, role, rname = _corp_auth(data)
    if not rid or role != "CEO": return jsonify({"error":"Only the CEO can apply depreciation."}), 403
    if token_type not in ("mind","hand"): return jsonify({"error":"Invalid token type."}), 400
    rate = 0.05 if token_type == "mind" else 0.10
    col = f"{token_type}_amount"
    conn = _init_synd_db()
    members = conn.execute(f"SELECT res_id, {col} FROM corp_members WHERE corp_id=?", (corp_id,)).fetchall()
    summary = []
    for m in members:
        old_val = m[col] or 0; new_val = round(old_val*(1-rate),4)
        if new_val != old_val:
            conn.execute(f"UPDATE corp_members SET {col}=? WHERE corp_id=? AND res_id=?", (new_val,corp_id,m["res_id"]))
            summary.append(f"Res#{m['res_id']}: {old_val}\u2192{new_val}")
    conn.commit(); conn.close()
    _corp_audit_log(corp_id, rid, rname, "CEO", f"{token_type.title()} Depreciation {int(rate*100)}% Applied", token_type,
                    f"{len(summary)} members", "; ".join(summary[:10])+("\u2026" if len(summary)>10 else ""))
    return jsonify({"success":True,"affected":len(summary)})

# ── Apply Weekly Hand ─────────────────────────────────────────────────────────
@app.route("/api/corp/apply-weekly-hand", methods=["POST"])
def corp_apply_weekly_hand():
    data = request.get_json(force=True)
    corp_id = int(data.get("corpId",0))
    rid, role, rname = _corp_auth(data)
    if not rid or role != "CEO": return jsonify({"error":"Only the CEO can apply weekly hand."}), 403
    conn = _init_synd_db()
    members = conn.execute("SELECT res_id,hand_amount,hand_per_week FROM corp_members WHERE corp_id=? AND hand_per_week IS NOT NULL AND hand_per_week>0", (corp_id,)).fetchall()
    if not members: conn.close(); return jsonify({"success":True,"affected":0})
    summary = []
    for m in members:
        old_val = m["hand_amount"] or 0; new_val = round(old_val+(m["hand_per_week"] or 0),4)
        conn.execute("UPDATE corp_members SET hand_amount=? WHERE corp_id=? AND res_id=?", (new_val,corp_id,m["res_id"]))
        summary.append(f"Res#{m['res_id']}: +{m['hand_per_week']}={new_val}")
    conn.commit(); conn.close()
    _corp_audit_log(corp_id, rid, rname, "CEO", "Weekly Hand Applied", "hand_amount", f"{len(summary)} members", "; ".join(summary[:10])+("\u2026" if len(summary)>10 else ""))
    return jsonify({"success":True,"affected":len(summary)})

# ── Mind Votes ────────────────────────────────────────────────────────────────
@app.route("/api/corp/mind-votes/<int:corp_id>")
def corp_get_mind_votes(corp_id):
    import datetime as _dt
    conn = _init_synd_db()
    name_map = {r["res_num"]:(r.get("first_name","")+" "+r.get("last_name","")).strip() for r in _get_all_active_residents()}
    my_res = request.args.get("res_id")
    try: my_res = int(my_res) if my_res else None
    except: my_res = None
    def enrich(v):
        v = dict(v)
        ids = [int(x) for x in v.get("nominee_res","").split(",") if x.strip().isdigit()]
        v["nominee_names"] = [name_map.get(r,f"Res#{r}") for r in ids]
        b = conn.execute("SELECT SUM(score*weight) sw,SUM(weight) tw,COUNT(*) cnt FROM corp_mind_vote_ballots WHERE vote_id=?", (v["id"],)).fetchone()
        v["avg_score"] = round(b["sw"]/b["tw"],1) if b and b["tw"] and b["tw"]>0 else None
        v["vote_count"] = b["cnt"] if b else 0
        v["my_vote"] = None
        v["my_nominee_scores"] = {}
        if my_res:
            mb = conn.execute("SELECT score FROM corp_mind_vote_ballots WHERE vote_id=? AND voter_res=?", (v["id"],my_res)).fetchone()
            if mb: v["my_vote"] = mb["score"]
            # Per-nominee scores this voter cast
            nom_rows = conn.execute("SELECT nominee_res, score FROM corp_mind_vote_nominee_scores WHERE vote_id=? AND voter_res=?", (v["id"],my_res)).fetchall()
            v["my_nominee_scores"] = {str(r["nominee_res"]): r["score"] for r in nom_rows}
        # Per-nominee weighted avg scores
        nominee_avg = {}
        for nom_id in ids:
            nb = conn.execute("SELECT SUM(ns.score * b.weight) sw, SUM(b.weight) tw FROM corp_mind_vote_nominee_scores ns JOIN corp_mind_vote_ballots b ON b.vote_id=ns.vote_id AND b.voter_res=ns.voter_res WHERE ns.vote_id=? AND ns.nominee_res=?", (v["id"], nom_id)).fetchone()
            nominee_avg[str(nom_id)] = round(nb["sw"]/nb["tw"],2) if nb and nb["tw"] and nb["tw"]>0 else None
        v["nominee_avg_scores"] = nominee_avg
        v["images"] = [x for x in (v.get("images","") or "").split(",") if x]
        # Comments (most recent first, capped at 50 for display)
        cmt_rows = conn.execute(
            "SELECT c.voter_res, c.comment, c.posted_at FROM corp_mind_vote_comments c WHERE c.vote_id=? ORDER BY c.posted_at DESC LIMIT 50",
            (v["id"],)).fetchall()
        cmt_name_map = {r["res_num"]:(r.get("first_name","")+" "+r.get("last_name","")).strip() for r in _get_all_active_residents()}
        comments_out = []
        for c in cmt_rows:
            cd = dict(c)
            vrow = conn.execute("SELECT SUM(CASE WHEN vote=1 THEN 1 ELSE 0 END) ups, SUM(CASE WHEN vote=-1 THEN 1 ELSE 0 END) downs FROM corp_mind_vote_comment_votes WHERE comment_id=?", (cd["id"],)).fetchone()
            my_cv = conn.execute("SELECT vote FROM corp_mind_vote_comment_votes WHERE comment_id=? AND voter_res=?", (cd["id"], my_res or 0)).fetchone()
            cd["upvotes"] = vrow["ups"] or 0 if vrow else 0
            cd["downvotes"] = vrow["downs"] or 0 if vrow else 0
            cd["my_vote"] = my_cv["vote"] if my_cv else 0
            cd["name"] = cmt_name_map.get(cd["voter_res"], f"Res#{cd['voter_res']}")
            comments_out.append(cd)
        v["comments"] = comments_out
        # My comment count
        v["my_comment_count"] = conn.execute("SELECT COUNT(*) FROM corp_mind_vote_comments WHERE vote_id=? AND voter_res=?", (v["id"], my_res)).fetchone()[0] if my_res else 0
        return v
    now = _dt.datetime.utcnow().isoformat()
    active_rows = conn.execute("SELECT * FROM corp_mind_votes WHERE corp_id=? AND status='active' ORDER BY created_at DESC", (corp_id,)).fetchall()
    history_rows = conn.execute("SELECT * FROM corp_mind_votes WHERE corp_id=? AND status!='active' ORDER BY created_at DESC LIMIT 100", (corp_id,)).fetchall()
    for row in active_rows:
        if row["end_time"] < now: conn.execute("UPDATE corp_mind_votes SET status='closed' WHERE id=?", (row["id"],))
    conn.commit()
    result = {"active":[enrich(r) for r in active_rows],"history":[enrich(r) for r in history_rows]}
    conn.close()
    return jsonify(result)

@app.route("/api/corp/mind-vote/create", methods=["POST"])
def corp_create_mind_vote():
    import base64 as _b64, uuid as _uuid, datetime as _dt
    data = request.get_json(force=True)
    corp_id = int(data.get("corp_id",0) or data.get("corpId",0))
    rid, role, rname = _corp_auth(data)
    if not rid or role not in ("CEO","Mind Trustee"): return jsonify({"error":"Only the CEO or Mind Trustee can create mind votes."}), 403
    achievement = str(data.get("achievement","")).strip()[:120]
    if not achievement: return jsonify({"error":"Achievement description required."}), 400
    description = str(data.get("description","")).strip()[:1200]
    date_label  = str(data.get("date","")).strip()[:30]
    nominee_res = data.get("nominee_res",[])
    duration_weeks = max(1,min(4,int(data.get("duration_weeks",2) or 2)))
    end_time = (_dt.datetime.utcnow()+_dt.timedelta(weeks=duration_weeks)).isoformat()
    nominee_str = ",".join(str(int(r)) for r in nominee_res if r)
    def save_f(b64,ext,prefix="mv"):
        os.makedirs(SYND_MEDIA_DIR,exist_ok=True)
        raw = _b64.b64decode(b64.split(",",1)[1] if "," in b64 else b64)
        fn = f"{prefix}_{corp_id}_{_uuid.uuid4().hex[:8]}{ext}"
        open(os.path.join(SYND_MEDIA_DIR,fn),"wb").write(raw); return fn
    img_names=[]
    for b64 in (data.get("images") or [])[:6]:
        if not b64: continue
        hdr = b64.split(",")[0] if "," in b64 else ""
        try: img_names.append(save_f(b64,".png" if "png" in hdr else ".jpg","mvimg"))
        except: pass
    vid_name = ""; pdf_name = ""
    try:
        if data.get("video"): vid_name=save_f(data["video"],".mp4","mvvid")
        if data.get("pdf"):   pdf_name=save_f(data["pdf"],".pdf","mvpdf")
    except: pass
    conn = _init_synd_db()
    conn.execute("INSERT INTO corp_mind_votes (corp_id,created_by,achievement,description,date_label,nominee_res,duration_weeks,images,video,pdf,end_time) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (corp_id,rid,achievement,description,date_label,nominee_str,duration_weeks,",".join(img_names),vid_name,pdf_name,end_time))
    conn.commit(); conn.close()
    _corp_audit_log(corp_id,rid,rname,role,f"Mind Vote Created: {achievement}","mind_vote","(none)",f"nominees={nominee_str} dur={duration_weeks}wk")
    return jsonify({"success":True})

@app.route("/api/corp/mind-vote", methods=["POST"])
def corp_cast_mind_vote():
    data = request.get_json(force=True)
    vote_id = int(data.get("vote_id",0)); score = max(0,min(100,int(data.get("score",50))))
    rid, rname = _hex_auth_resident(data.get("residentId"), str(data.get("password","")).strip())
    if not rid: return jsonify({"error":"Auth failed"}), 401
    conn = _init_synd_db()
    vote = conn.execute("SELECT * FROM corp_mind_votes WHERE id=?", (vote_id,)).fetchone()
    if not vote: conn.close(); return jsonify({"error":"Vote not found"}), 404
    vote = dict(vote)
    import datetime as _dt
    if vote["end_time"] < _dt.datetime.utcnow().isoformat(): conn.close(); return jsonify({"error":"This vote has closed."}), 400
    corp_id = vote["corp_id"]
    member = conn.execute("SELECT * FROM corp_members WHERE corp_id=? AND res_id=?", (corp_id,rid)).fetchone()
    if not member: conn.close(); return jsonify({"error":"You must be a member to vote."}), 403
    member = dict(member)
    nominee_ids = [int(x) for x in vote.get("nominee_res","").split(",") if x.strip().isdigit()]
    if rid in nominee_ids: conn.close(); return jsonify({"error":"Award recipients abstain from rating their own award (Article 14)."}), 403
    exclude = ",".join(str(x) for x in nominee_ids) if nominee_ids else "0"
    corp = conn.execute("SELECT coin_pct,mind_pct,hand_pct FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
    # Mind votes are weighted by Coin+Hand only (Mind doesn't vote on itself)
    totals = conn.execute(f"SELECT SUM(coin_amount) tc,SUM(hand_amount) th FROM corp_members WHERE corp_id=? AND res_id NOT IN ({exclude})", (corp_id,)).fetchone()
    weight = 0.0
    if totals and corp:
        ca = member.get("coin_amount",0) or 0; ha = member.get("hand_amount",0) or 0
        coin_hand_pct = (corp["coin_pct"] or 0) + (corp["hand_pct"] or 0)
        if coin_hand_pct > 0:
            if totals["tc"] and totals["tc"]>0: weight += (ca/totals["tc"])*(corp["coin_pct"]/coin_hand_pct)
            if totals["th"] and totals["th"]>0: weight += (ha/totals["th"])*(corp["hand_pct"]/coin_hand_pct)
    conn.execute("INSERT INTO corp_mind_vote_ballots (vote_id,corp_id,voter_res,score,weight) VALUES (?,?,?,?,?) ON CONFLICT(vote_id,voter_res) DO UPDATE SET score=excluded.score,weight=excluded.weight,voted_at=datetime('now')", (vote_id,corp_id,rid,score,weight))
    # Save per-nominee scores
    nominee_scores = data.get("nominee_scores", {})
    for nom_res_str, nom_score in nominee_scores.items():
        try:
            nom_res = int(nom_res_str)
            nom_score_val = max(1, min(10, int(nom_score)))
            conn.execute("INSERT INTO corp_mind_vote_nominee_scores (vote_id,voter_res,nominee_res,score) VALUES (?,?,?,?) ON CONFLICT(vote_id,voter_res,nominee_res) DO UPDATE SET score=excluded.score,voted_at=datetime('now')", (vote_id,rid,nom_res,nom_score_val))
        except: pass
    conn.commit(); conn.close()
    return jsonify({"success":True,"weight":weight})


@app.route("/api/corp/mind-vote-comment", methods=["POST"])
def corp_mind_vote_comment():
    """Employee posts a comment on a mind vote (max 6 per employee per vote)."""
    data = request.get_json(force=True)
    vote_id = int(data.get("vote_id", 0))
    comment = str(data.get("comment", "")).strip()[:500]
    rid, rname = _hex_auth_resident(data.get("residentId"), str(data.get("password", "")).strip())
    if not rid: return jsonify({"error": "Auth failed"}), 401
    if not comment: return jsonify({"error": "Comment cannot be empty"}), 400
    conn = _init_synd_db()
    vote = conn.execute("SELECT * FROM corp_mind_votes WHERE id=?", (vote_id,)).fetchone()
    if not vote: conn.close(); return jsonify({"error": "Vote not found"}), 404
    corp_id = vote["corp_id"]
    # Check membership
    if not _is_corp_employee(rid, corp_id, conn):
        conn.close(); return jsonify({"error": "Only employees can comment"}), 403
    # Max 6 comments per employee per vote
    count = conn.execute("SELECT COUNT(*) FROM corp_mind_vote_comments WHERE vote_id=? AND voter_res=?", (vote_id, rid)).fetchone()[0]
    if count >= 6:
        conn.close(); return jsonify({"error": "Maximum 6 comments per vote reached"}), 400
    conn.execute("INSERT INTO corp_mind_vote_comments (vote_id, corp_id, voter_res, comment) VALUES (?,?,?,?)",
                 (vote_id, corp_id, rid, comment))
    conn.commit(); conn.close()
    return jsonify({"success": True})


@app.route("/api/corp/mind-vote-comment-vote", methods=["POST"])
def corp_mind_vote_comment_vote():
    data = request.get_json(force=True)
    comment_id = int(data.get("comment_id", 0))
    vote_val = int(data.get("vote", 1))
    if vote_val not in (1, -1, 0): return jsonify({"error": "Invalid vote"}), 400
    rid, rname = _hex_auth_resident(data.get("residentId"), str(data.get("password", "")).strip())
    if not rid: return jsonify({"error": "Auth failed"}), 401
    conn = _init_synd_db()
    cmt = conn.execute("SELECT * FROM corp_mind_vote_comments WHERE id=?", (comment_id,)).fetchone()
    if not cmt: conn.close(); return jsonify({"error": "Comment not found"}), 404
    if not _is_corp_employee(rid, cmt["corp_id"], conn):
        conn.close(); return jsonify({"error": "Must be a member"}), 403
    if vote_val == 0:
        conn.execute("DELETE FROM corp_mind_vote_comment_votes WHERE comment_id=? AND voter_res=?", (comment_id, rid))
    else:
        conn.execute("INSERT INTO corp_mind_vote_comment_votes (comment_id, voter_res, vote) VALUES (?,?,?) ON CONFLICT(comment_id, voter_res) DO UPDATE SET vote=excluded.vote", (comment_id, rid, vote_val))
    conn.commit()
    vrow = conn.execute("SELECT SUM(CASE WHEN vote=1 THEN 1 ELSE 0 END) ups, SUM(CASE WHEN vote=-1 THEN 1 ELSE 0 END) downs FROM corp_mind_vote_comment_votes WHERE comment_id=?", (comment_id,)).fetchone()
    conn.close()
    return jsonify({"success": True, "upvotes": vrow["ups"] or 0, "downvotes": vrow["downs"] or 0})

# ══════════════════════════════════════════════════════════════════════════════
# COIN SERIES — REVENUE-BASED FINANCING  (Articles of Syndication, Article 3 v2)
#
# Each series: fixed price, fixed % of gross revenue, cap multiple (default 3x).
# Aurum extinguishes automatically once a holder's cumulative payouts reach
# invested × multiple. Aggregate royalty across live series is capped at 10%.
# ══════════════════════════════════════════════════════════════════════════════

SERIES_AGG_ROYALTY_MAX = 10.0   # Article 3.1 — hard ceiling on combined revenue share

def _init_series_db():
    conn = _init_synd_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS coin_series (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id       INTEGER NOT NULL,
            name          TEXT    NOT NULL DEFAULT '',
            price_usd     REAL    NOT NULL,
            total_aurum   REAL    NOT NULL,
            aurum_sold    REAL    NOT NULL DEFAULT 0,
            royalty_pct   REAL    NOT NULL,
            cap_multiple  REAL    NOT NULL DEFAULT 3,
            treasury_bch  TEXT    NOT NULL DEFAULT '',
            status        TEXT    NOT NULL DEFAULT 'open' CHECK(status IN ('open','closed','retired')),
            created_at    TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS series_holdings (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            series_id     INTEGER NOT NULL,
            corp_id       INTEGER NOT NULL,
            res_id        INTEGER NOT NULL,
            aurum_qty     REAL    NOT NULL DEFAULT 0,
            invested_usd  REAL    NOT NULL DEFAULT 0,
            paid_out_usd  REAL    NOT NULL DEFAULT 0,
            bch_address   TEXT    NOT NULL DEFAULT '',
            status        TEXT    NOT NULL DEFAULT 'active' CHECK(status IN ('active','retired')),
            UNIQUE(series_id, res_id)
        );
        CREATE TABLE IF NOT EXISTS series_purchases (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            series_id     INTEGER NOT NULL,
            corp_id       INTEGER NOT NULL,
            res_id        INTEGER NOT NULL,
            aurum_qty     REAL    NOT NULL,
            usd_total     REAL    NOT NULL,
            bch_amount    REAL,
            txhash        TEXT    NOT NULL DEFAULT '',
            bch_address   TEXT    NOT NULL DEFAULT '',
            status        TEXT    NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','confirmed','cancelled')),
            created_at    TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS series_payout_batches (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            corp_id       INTEGER NOT NULL,
            quarter_key   TEXT    NOT NULL,
            revenue_usd   REAL    NOT NULL,
            created_by    INTEGER NOT NULL,
            created_at    TEXT    DEFAULT (datetime('now')),
            UNIQUE(corp_id, quarter_key)
        );
        CREATE TABLE IF NOT EXISTS series_payout_items (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id      INTEGER NOT NULL,
            series_id     INTEGER NOT NULL,
            holding_id    INTEGER NOT NULL,
            res_id        INTEGER NOT NULL,
            usd_amount    REAL    NOT NULL,
            bch_amount    REAL,
            txhash        TEXT    NOT NULL DEFAULT '',
            status        TEXT    NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','paid')),
            created_at    TEXT    DEFAULT (datetime('now'))
        );
    """)
    conn.commit()
    return conn

_init_series_db().close()   # create tables at import time

def _series_ceo_auth(data):
    """Return (rid, rname) if caller is this corp's CEO, else (None, None)."""
    rid, rname = _hex_auth_resident(data.get("residentId"), str(data.get("password","")).strip())
    if not rid: return None, None
    conn = _init_series_db()
    corp = conn.execute("SELECT ceo_res_id FROM corporations WHERE corp_id=?",
                        (int(data.get("corpId",0)),)).fetchone()
    conn.close()
    if corp and corp["ceo_res_id"] == rid: return rid, rname
    return None, None

def _series_royalty_load(conn, corp_id, exclude_id=None):
    q = "SELECT COALESCE(SUM(royalty_pct),0) FROM coin_series WHERE corp_id=? AND status!='retired'"
    args = [corp_id]
    if exclude_id: q += " AND id!=?"; args.append(exclude_id)
    return conn.execute(q, args).fetchone()[0] or 0.0

@app.route("/api/series/list/<int:corp_id>")
def series_list(corp_id):
    """Public: all series with aggregates, caller's holdings, payout batches."""
    conn = _init_series_db()
    srs = [dict(r) for r in conn.execute(
        "SELECT * FROM coin_series WHERE corp_id=? ORDER BY id", (corp_id,)).fetchall()]
    load = 0.0; tot_raised = 0.0; tot_paid = 0.0
    for s in srs:
        h = conn.execute(
            "SELECT COALESCE(SUM(invested_usd),0) inv, COALESCE(SUM(paid_out_usd),0) po, COUNT(*) n "
            "FROM series_holdings WHERE series_id=?", (s["id"],)).fetchone()
        s["raised"]    = round(h["inv"], 2)
        s["paid_out"]  = round(h["po"], 2)
        s["holders"]   = h["n"]
        s["cap_total"] = round(h["inv"] * s["cap_multiple"], 2)
        s["pct_remaining"] = round(100.0*(s["cap_total"]-s["paid_out"])/s["cap_total"], 1) if s["cap_total"] > 0 else 100.0
        if s["status"] != "retired": load += s["royalty_pct"]
        tot_raised += s["raised"]; tot_paid += s["paid_out"]
    my = []
    res = request.args.get("res_id")
    if res:
        for r0 in conn.execute(
            "SELECT h.*, s.name sname, s.cap_multiple mult FROM series_holdings h "
            "JOIN coin_series s ON s.id=h.series_id WHERE h.corp_id=? AND h.res_id=? ORDER BY h.id",
            (corp_id, int(res))).fetchall():
            r0 = dict(r0); r0["cap_usd"] = round(r0["invested_usd"]*r0["mult"], 2); my.append(r0)
    batches = []
    for b in conn.execute("SELECT * FROM series_payout_batches WHERE corp_id=? ORDER BY id DESC LIMIT 12",
                          (corp_id,)).fetchall():
        b = dict(b)
        it = conn.execute(
            "SELECT COUNT(*) n, SUM(CASE WHEN status='paid' THEN 1 ELSE 0 END) p, "
            "COALESCE(SUM(CASE WHEN status='paid' THEN usd_amount ELSE 0 END),0) paid_usd, "
            "COALESCE(SUM(usd_amount),0) total_usd FROM series_payout_items WHERE batch_id=?",
            (b["id"],)).fetchone()
        b["items"] = it["n"]; b["items_paid"] = it["p"] or 0
        b["paid_usd"] = round(it["paid_usd"], 2); b["total_usd"] = round(it["total_usd"], 2)
        batches.append(b)
    conn.close()
    return jsonify({"series": srs, "royaltyLoad": round(load,2),
                    "headroom": round(SERIES_AGG_ROYALTY_MAX-load, 2),
                    "aggMax": SERIES_AGG_ROYALTY_MAX,
                    "totals": {"raised": round(tot_raised,2), "paid": round(tot_paid,2)},
                    "my": my, "batches": batches})

@app.route("/api/series/issue", methods=["POST"])
def series_issue():
    """CEO issues a new coin series at a fixed price."""
    data = request.get_json(force=True)
    rid, _ = _series_ceo_auth(data)
    if not rid: return jsonify({"error":"Only the CEO can issue a coin series."}), 403
    corp_id  = int(data.get("corpId", 0))
    name     = str(data.get("name","")).strip() or "Series"
    try:
        yield_pct = float(data.get("yieldPct", 0))
        royalty = float(data.get("royaltyPct", 0))
        multiple = float(data.get("capMultiple", 3))
        if not all(math.isfinite(v) for v in (yield_pct,royalty,multiple)) or yield_pct<=0 or royalty<=0 or not 1<=multiple<=6:
            raise ValueError()
    except (ValueError, TypeError):
        return jsonify({"error":"Enter a positive annual yield and revenue share, and a cap from 1x to 6x."}),400
    treasury = str(data.get("treasuryBch", "")).strip()
    conn = _init_series_db()
    corp = conn.execute("SELECT est_monthly_revenue FROM corporations WHERE corp_id=?",(corp_id,)).fetchone()
    annual = float(corp["est_monthly_revenue"] or 0)*12 if corp else 0
    if not math.isfinite(annual) or annual<=0:
        conn.close()
        return jsonify({"error":"Set the corporation's current monthly revenue before issuing Aurum."}),400
    # Retain the existing unit definition ($1,000 annual revenue at issuance).
    # Derive supply instead of allowing a contradictory independent quantity.
    price = 100000.0/yield_pct
    total = annual*royalty/100/1000
    load = _series_royalty_load(conn, corp_id)
    if load + royalty > SERIES_AGG_ROYALTY_MAX + 1e-9:
        conn.close()
        return jsonify({"error": f"Aggregate revenue share would reach {load+royalty:.1f}%. "
                                 f"Article 3.1 caps combined live series at {SERIES_AGG_ROYALTY_MAX:.0f}%. "
                                 f"Headroom: {SERIES_AGG_ROYALTY_MAX-load:.1f}%."}), 400
    if not treasury:
        corp = conn.execute("SELECT ceo_res_id FROM corporations WHERE corp_id=?", (corp_id,)).fetchone()
        if corp:
            info = _get_lookup_resident(corp["ceo_res_id"])
            if info and info.get("bch_address"): treasury = info["bch_address"]
    if not treasury:
        conn.close(); return jsonify({"error":"Set a treasury BCH address so investors can pay."}), 400
    cur = conn.execute(
        "INSERT INTO coin_series (corp_id,name,price_usd,total_aurum,royalty_pct,cap_multiple,treasury_bch) "
        "VALUES (?,?,?,?,?,?,?)", (corp_id, name, price, total, royalty, multiple, treasury))
    sid = cur.lastrowid
    conn.commit(); conn.close()
    return jsonify({"success": True, "seriesId": sid})

@app.route("/api/series/close", methods=["POST"])
def series_close():
    """CEO closes an offering to new purchases. Existing holders keep receiving payouts."""
    data = request.get_json(force=True)
    rid, _ = _series_ceo_auth(data)
    if not rid: return jsonify({"error":"Only the CEO can close a series."}), 403
    conn = _init_series_db()
    conn.execute("UPDATE coin_series SET status='closed' WHERE id=? AND corp_id=? AND status='open'",
                 (int(data.get("seriesId",0)), int(data.get("corpId",0))))
    conn.commit(); conn.close()
    return jsonify({"success": True})

@app.route("/api/series/purchase", methods=["POST"])
def series_purchase():
    # Settlement for coin series is paused (like the other payment paths); the
    # pause must come BEFORE any input handling so the endpoint is uniformly
    # closed. Re-enable by replacing this with the real purchase flow.
    return payment_unavailable()

@app.route("/api/series/confirm-purchase", methods=["POST"])
def series_confirm_purchase():
    return payment_unavailable()

@app.route("/api/series/payout/start", methods=["POST"])
def series_payout_start():
    return payment_unavailable()

@app.route("/api/series/payout/confirm-items", methods=["POST"])
def series_payout_confirm_items():
    return payment_unavailable()


# ══════════════════════════════════════════════════════════════════════════════
# ARENA AUCTIONS — Collective Capitalism live events (embedded app)
# Serves /arena (frontend: templates/arena.html) and /arena/api/* endpoints.
# Own database (arena.db) and media folder (arena_media/) — fully separate
# from resident/syndication data. BTC purchases are auto-verified by a
# background thread matching unique satoshi amounts on-chain.
# ══════════════════════════════════════════════════════════════════════════════

ARENA_BASE = os.path.dirname(os.path.abspath(__file__))
ARENA_DB = os.path.join(ARENA_BASE, "arena.db")
from ark_media import media_folder
ARENA_MEDIA = str(media_folder(ARENA_BASE, "arena_media"))
os.makedirs(ARENA_MEDIA, exist_ok=True)
ARENA_MAX_IMG = 6
ARENA_MAX_IMG_BYTES = 5 * 1024 * 1024
ARENA_MAX_VID_BYTES = 50 * 1024 * 1024
ARENA_MAX_PDF_BYTES = 10 * 1024 * 1024
ARENA_USERNAME_MIN = 3
ARENA_PASSWORD_MIN = 12

def _arena_db():
    conn = sqlite3.connect(ARENA_DB)
    conn.row_factory = sqlite3.Row
    return conn

def _arena_init():
    c = _arena_db()
    c.execute("CREATE TABLE IF NOT EXISTS arena_attendance(event_id INTEGER NOT NULL,user_id INTEGER NOT NULL,status TEXT NOT NULL CHECK(status IN ('attending','hidden')),PRIMARY KEY(event_id,user_id))")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS arena_users(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL UNIQUE COLLATE NOCASE,
        salt TEXT NOT NULL, hash TEXT NOT NULL,
        first TEXT NOT NULL DEFAULT '', last TEXT NOT NULL DEFAULT '',
        city TEXT NOT NULL DEFAULT '', invest_year REAL NOT NULL DEFAULT 0,
        btc_address TEXT NOT NULL DEFAULT '', bch_address TEXT NOT NULL DEFAULT '',
        created REAL DEFAULT (unixepoch()));
    CREATE TABLE IF NOT EXISTS arena_sessions(
        token TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
        created REAL DEFAULT (unixepoch()));
    CREATE TABLE IF NOT EXISTS arena_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        city TEXT DEFAULT '', venue TEXT DEFAULT '', date TEXT DEFAULT '', time TEXT DEFAULT '',
        owner_id INTEGER NOT NULL, btc_rate REAL DEFAULT 100000, usd_handle TEXT DEFAULT '',
        created REAL DEFAULT (unixepoch()));
    CREATE TABLE IF NOT EXISTS arena_companies(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL, owner_id INTEGER NOT NULL,
        name TEXT NOT NULL, descr TEXT DEFAULT '',
        capital REAL DEFAULT 0, address TEXT DEFAULT '', operating INTEGER DEFAULT 1,
        revenue REAL DEFAULT 0, profit REAL DEFAULT 0, employees INTEGER DEFAULT 0,
        status TEXT DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
        btc_address TEXT DEFAULT '', images TEXT DEFAULT '[]', video TEXT DEFAULT '',
        created REAL DEFAULT (unixepoch()));
    CREATE TABLE IF NOT EXISTS arena_auctions(
        company_id INTEGER PRIMARY KEY,
        type TEXT NOT NULL CHECK(type IN ('bond','rbf')),
        status TEXT DEFAULT 'ready' CHECK(status IN ('ready','live','paused','ended')),
        start_ts REAL, paused_total REAL DEFAULT 0, pause_started REAL, ended_ts REAL,
        interval_min REAL DEFAULT 15,
        start REAL NOT NULL, step REAL NOT NULL, lim REAL NOT NULL,
        total_pct REAL DEFAULT 5, lot_pct REAL DEFAULT 0.25, cap_mult REAL DEFAULT 3);
    CREATE TABLE IF NOT EXISTS arena_purchases(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL, company_id INTEGER NOT NULL, buyer_id INTEGER NOT NULL,
        type TEXT NOT NULL, usd REAL NOT NULL,
        pct REAL, rate REAL, price REAL, cap_mult REAL,
        method TEXT NOT NULL CHECK(method IN ('btc','usd')),
        status TEXT DEFAULT 'pending' CHECK(status IN ('pending','confirmed','void')),
        unverified INTEGER DEFAULT 0,
        addr TEXT DEFAULT '', sats INTEGER, txid TEXT DEFAULT '',
        ts REAL DEFAULT (unixepoch()), confirmed_ts REAL);
    """)
    for col in ("btc_address", "bch_address"):
        try: c.execute(f"ALTER TABLE arena_users ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        except: pass
    # Optional Arkology resident number, to link an arena account to a citizen's
    # wealth (property, bonds, aurum) for the Wealth Tax Estimate tool. 0 = none.
    try: c.execute("ALTER TABLE arena_users ADD COLUMN res_num INTEGER NOT NULL DEFAULT 0")
    except: pass
    # Per-corporation payment details (S: payment is per-corp, not per-event).
    # bch_address + paypal_handle join the existing btc_address column.
    for col in ("bch_address", "paypal_handle"):
        try: c.execute(f"ALTER TABLE arena_companies ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        except: pass
    # Product line-up (1 required, 2–3 optional), prices, and an optional PDF.
    for col in ("product1", "product2", "product3", "price1", "price2", "price3", "pdf"):
        try: c.execute(f"ALTER TABLE arena_companies ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        except: pass
    # Manual pre-event running order the admin sets with Up/Down. During the
    # event, started auctions sort by start time; not-yet-started ones fall back
    # to this. Default 0 -> ties break on id (submission order) until arranged.
    try: c.execute("ALTER TABLE arena_companies ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
    except: pass
    # Rates are FROZEN per auction at start and held for its lifetime. A moving
    # rate would change the quoted amount between invoice and payment, breaking
    # the unique-sats fingerprint match. rate_ts records when they were captured.
    for col in ("btc_rate", "bch_rate"):
        try: c.execute(f"ALTER TABLE arena_auctions ADD COLUMN {col} REAL DEFAULT 0")
        except: pass
    try: c.execute("ALTER TABLE arena_auctions ADD COLUMN pricing_mode TEXT NOT NULL DEFAULT 'price'")
    except sqlite3.OperationalError as exc:
        if 'duplicate column' not in str(exc).lower(): raise
    try: c.execute("ALTER TABLE arena_auctions ADD COLUMN rate_ts REAL DEFAULT 0")
    except: pass
    # The original arena_purchases.method CHECK only allowed ('btc','usd').
    # We now also support 'bch'. SQLite bakes CHECK into the table, so migrate by
    # rebuilding without the restrictive constraint. Runs BEFORE the audit-column
    # add below, and copies columns explicitly (not SELECT *) so it stays correct
    # regardless of how many columns the old table has.
    try:
        ddl = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='arena_purchases'").fetchone()
        if ddl and "CHECK(method IN ('btc','usd'))" in ddl[0]:
            cols = [r[1] for r in c.execute("PRAGMA table_info(arena_purchases)").fetchall()]
            collist = ",".join(cols)
            c.executescript(f"""
                PRAGMA foreign_keys=off;
                BEGIN;
                ALTER TABLE arena_purchases RENAME TO arena_purchases_old;
                CREATE TABLE arena_purchases(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id INTEGER NOT NULL, company_id INTEGER NOT NULL, buyer_id INTEGER NOT NULL,
                    type TEXT NOT NULL, usd REAL NOT NULL,
                    pct REAL, rate REAL, price REAL, cap_mult REAL,
                    method TEXT NOT NULL CHECK(method IN ('btc','bch','usd')),
                    status TEXT DEFAULT 'pending' CHECK(status IN ('pending','confirmed','void')),
                    unverified INTEGER DEFAULT 0,
                    addr TEXT DEFAULT '', sats INTEGER, txid TEXT DEFAULT '',
                    ts REAL DEFAULT (unixepoch()), confirmed_ts REAL);
                INSERT INTO arena_purchases ({collist}) SELECT {collist} FROM arena_purchases_old;
                DROP TABLE arena_purchases_old;
                COMMIT;
                PRAGMA foreign_keys=on;
            """)
    except Exception as _e:
        print("[arena] purchase method migration skipped:", _e)
    # Manual-confirmation audit for USD (PayPal) purchases: who confirmed and when.
    # Added AFTER any rebuild so the columns survive.
    for col in ("confirmed_by", "confirmed_by_name"):
        try: c.execute(f"ALTER TABLE arena_purchases ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        except: pass
    # Durable, append-only investment ledger. A confirmed purchase is copied here
    # with everything needed to honor it on its own — investor identity + payout
    # address, company + event snapshot, terms, amount, txid. This table is NEVER
    # cleared by Reset Auctions or by deleting an event, so a buyer's proof of
    # investment survives. It powers the "My Investments" home card + Investors.
    c.execute("""CREATE TABLE IF NOT EXISTS arena_ledger(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        purchase_id INTEGER UNIQUE,
        buyer_id INTEGER NOT NULL, buyer_name TEXT DEFAULT '',
        buyer_btc TEXT DEFAULT '', buyer_bch TEXT DEFAULT '',
        event_id INTEGER, event_name TEXT DEFAULT '', event_date TEXT DEFAULT '',
        company_id INTEGER, company_name TEXT DEFAULT '', company_owner_id INTEGER DEFAULT 0,
        type TEXT DEFAULT '', usd REAL DEFAULT 0,
        pct REAL, rate REAL, price REAL, cap_mult REAL,
        method TEXT DEFAULT '', txid TEXT DEFAULT '',
        confirmed_ts REAL, recorded_ts REAL DEFAULT (unixepoch()))""")
    try: c.execute("ALTER TABLE arena_ledger ADD COLUMN company_owner_id INTEGER DEFAULT 0")
    except: pass
    c.commit(); c.close()

def _arena_parse_amount(raw):
    """Parse a money amount that may use K/M/B/T shorthand, commas, $ signs, or
    spaces: '1M'->1000000, '500k'->500000, '2.5m'->2500000, '1,250'->1250,
    '$3B'->3000000000. Returns a float. Blank/None -> 0.0. Raises ValueError on
    anything it can't understand, so a typo doesn't silently become 0."""
    if raw is None:
        return 0.0
    s = str(raw).strip().lower().replace(",", "").replace("$", "").replace(" ", "")
    if s == "":
        return 0.0
    mult = 1.0
    if s and s[-1] in ("k", "m", "b", "t"):
        mult = {"k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}[s[-1]]
        s = s[:-1]
    val = float(s)  # raises ValueError if not a number
    if val < 0:
        raise ValueError("amount cannot be negative")
    return val * mult


def _arena_hash(salt, pw):
    return hash_password(salt + ":" + pw)

ARENA_BOND_YEARS = 10
ARENA_BOND_QUARTERS = ARENA_BOND_YEARS * 4   # 40 quarterly payments

def _arena_bond_quarterly(principal, annual_rate_pct, n=ARENA_BOND_QUARTERS):
    """Equal quarterly payment for a fully-amortizing 10-year bond.
    principal = amount lent, annual_rate_pct = the auction rate (annual %).
    payment = P*r / (1 - (1+r)^-n), with r = quarterly rate. r=0 -> P/n."""
    P = float(principal or 0)
    if P <= 0 or n <= 0: return 0.0
    r = (float(annual_rate_pct or 0) / 100.0) / 4.0
    if r <= 0: return P / n
    return P * r / (1.0 - (1.0 + r) ** (-n))

def _arena_user(conn):
    tok = request.headers.get("X-Token", "")
    if not tok: return None
    r = conn.execute("SELECT u.* FROM arena_sessions s JOIN arena_users u ON u.id=s.user_id WHERE s.token=?",
                     (tok,)).fetchone()
    return dict(r) if r else None

def _arena_ticks(a, now):
    if not a or not a["start_ts"] or a["status"] == "ready" or not a["interval_min"] or a["interval_min"]<=0: return 0
    end = a["pause_started"] if a["status"] == "paused" else (a["pause_started"] or a["ended_ts"] or now) if a["status"] == "ended" else now
    return max(0, int((end - a["start_ts"] - (a["paused_total"] or 0)) / (a["interval_min"] * 60)))

def _arena_cur(a, t):
    if a["type"] == "bond": return min(a["lim"], a["start"] + t * a["step"])
    if dict(a).get('pricing_mode')=='yield':
        return 100000.0/min(a['lim'],a['start']+t*a['step'])
    return max(a["lim"], a["start"] - t * a["step"])

def _arena_auto_end(conn):
    """End any LIVE auction that has reached its limit (bond hit max rate, RBF hit
    floor price). Called from the verifier loop, so it happens automatically.
    Payments already in flight still verify because the frozen rate and the
    per-purchase amounts are unchanged; new purchases against an ended auction
    are rejected elsewhere. Returns the number ended."""
    now = _time.time()
    ended = 0
    rows = conn.execute("SELECT * FROM arena_auctions WHERE status='live'").fetchall()
    for a in rows:
        t = _arena_ticks(a, now)
        cur = _arena_cur(a, t)
        at_limit = (cur >= a["lim"]) if a["type"] == "bond" else (cur <= (100000.0/a['lim'] if dict(a).get('pricing_mode')=='yield' else a['lim']))
        if at_limit:
            conn.execute("UPDATE arena_auctions SET status='ended', ended_ts=? WHERE company_id=? AND status='live'",
                         (now, a["company_id"]))
            ended += 1
    if ended: conn.commit()
    return ended

def _arena_sold(conn, cid):
    r = conn.execute("""SELECT COALESCE(SUM(CASE WHEN type='bond' THEN usd ELSE 0 END),0) b,
                               COALESCE(SUM(CASE WHEN type='rbf' THEN pct ELSE 0 END),0) p
                        FROM arena_purchases WHERE company_id=? AND status!='void'""", (cid,)).fetchone()
    return {"bond_usd": r["b"], "rbf_pct": r["p"]}

def _arena_assign_sats(conn, usd_amt, btc_rate, addr):
    base = round((usd_amt / btc_rate) * 1e8)
    used = {r["sats"] for r in conn.execute(
        "SELECT sats FROM arena_purchases WHERE addr=? AND status!='void' AND sats IS NOT NULL", (addr,))}
    for n in range(1, 1000):
        if base + n not in used: return base + n
    return base + 1000 + _secrets.randbelow(9000)

def _arena_ser_company(conn, c, viewer, is_event_admin):
    d = {k: c[k] for k in ("id", "event_id", "name", "capital", "address", "operating",
                           "revenue", "profit", "employees", "status")}
    d["descr"] = c["descr"]
    d["products"] = [
        {"name": c["product1"], "price": c["price1"]},
        {"name": c["product2"], "price": c["price2"]},
        {"name": c["product3"], "price": c["price3"]},
    ]
    d["pdf"] = c["pdf"] or ""
    d["sort_order"] = c["sort_order"]
    d["images"] = json.loads(c["images"] or "[]")
    d["video"] = c["video"]
    d["owner"] = conn.execute("SELECT username FROM arena_users WHERE id=?", (c["owner_id"],)).fetchone()["username"]
    d["mine"] = bool(viewer and viewer["id"] == c["owner_id"])
    d["manageable"] = bool(is_event_admin or d["mine"])
    # Payment channels available to buyers (presence booleans are always safe to
    # expose; full values only to people who manage the company).
    btc = (c["btc_address"] or "").strip()
    bch = (c["bch_address"] or "").strip()
    pp  = (c["paypal_handle"] or "").strip()
    d["pay"] = {"btc": bool(btc), "bch": bool(bch), "paypal": bool(pp)}
    if d["manageable"]:
        d["btc_address"] = btc
        d["bch_address"] = bch
        d["paypal_handle"] = pp
        d["missing_payment"] = not (btc or bch or pp)
        e = conn.execute("SELECT * FROM arena_events WHERE id=?", (c["event_id"],)).fetchone()
        d["edit_locked"] = _arena_company_locked(conn, c, e) if (d["mine"] and not is_event_admin) else None
    else:
        d["btc_address_set"] = bool(btc)
    a = conn.execute("SELECT * FROM arena_auctions WHERE company_id=?", (c["id"],)).fetchone()
    if a:
        d["auction"] = dict(a)
        d["sold"] = _arena_sold(conn, c["id"])
        # Convenience for the Invest page: current value this tick and, for RBF,
        # the current $-per-1%-of-revenue price and how much % is still available.
        t = _arena_ticks(a, _time.time())
        d["auction"]["cur"] = _arena_cur(a, t)
        d["auction"]["ticks"] = t
        if a["type"] == "rbf":
            d["auction"]["price_per_1k"] = _arena_cur(a, t)   # $ per $1,000 of revenue
            d['auction']['yield_pct']=100000.0/d['auction']['price_per_1k'] if d['auction']['price_per_1k']>0 else 0
            d["auction"]["remaining_pct"] = max(0.0, (a["total_pct"] or 0) - d["sold"]["rbf_pct"])
    return d

@app.route("/arena")
def arena_page():
    return send_from_directory(os.path.join(ARENA_BASE, "templates"), "arena.html")

@app.route("/arena/media/<path:fn>")
def arena_media_file(fn):
    return send_from_directory(ARENA_MEDIA, fn)

@app.route("/arena/api/register", methods=["POST"])
def arena_register():
    d = request.get_json(force=True)
    un = str(d.get("username", "")).strip(); pw = str(d.get("password", ""))
    first = str(d.get("first", "")).strip(); last = str(d.get("last", "")).strip()
    city = str(d.get("city", "")).strip()
    try: invest = float(d.get("investYear") or 0)
    except: invest = 0
    btc_addr = str(d.get("btcAddress", "")).strip()
    bch_addr = str(d.get("bchAddress", "")).strip()
    try: res_num = int(d.get("resNum") or 0)
    except: res_num = 0
    if len(un) < ARENA_USERNAME_MIN: return jsonify({"error": f"Username must be at least {ARENA_USERNAME_MIN} characters."}), 400
    if len(pw) < ARENA_PASSWORD_MIN: return jsonify({"error": f"Password must be at least {ARENA_PASSWORD_MIN} characters."}), 400
    if not first or not last: return jsonify({"error": "First and last name are required."}), 400
    if not city: return jsonify({"error": "City is required."}), 400
    conn = _arena_db()
    try:
        if conn.execute("SELECT 1 FROM arena_users WHERE username=? COLLATE NOCASE", (un,)).fetchone():
            return jsonify({"error": "That username is taken."}), 409
        salt = _secrets.token_hex(16)
        cur = conn.execute("INSERT INTO arena_users (username,salt,hash,first,last,city,invest_year,btc_address,bch_address,res_num) VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (un, salt, _arena_hash(salt, pw), first, last, city, invest, btc_addr, bch_addr, res_num))
        tok = _secrets.token_hex(24)
        conn.execute("INSERT INTO arena_sessions (token,user_id) VALUES (?,?)", (tok, cur.lastrowid))
        conn.commit()
        return jsonify({"token": tok, "username": un, "first": first, "last": last, "city": city,
                        "investYear": invest, "btcAddress": btc_addr, "bchAddress": bch_addr, "resNum": res_num})
    finally:
        conn.close()

@app.route("/arena/api/login", methods=["POST"])
def arena_login():
    d = request.get_json(force=True)
    un = str(d.get("username", "")).strip(); pw = str(d.get("password", ""))
    conn = _arena_db()
    try:
        u = conn.execute("SELECT * FROM arena_users WHERE username=? COLLATE NOCASE", (un,)).fetchone()
        if not u or not verify_password(u["hash"], u["salt"] + ":" + pw):
            return jsonify({"error": "Wrong username or password."}), 401
        tok = _secrets.token_hex(24)
        conn.execute("INSERT INTO arena_sessions (token,user_id) VALUES (?,?)", (tok, u["id"]))
        conn.commit()
        return jsonify({"token": tok, "username": u["username"], "first": u["first"], "last": u["last"],
                        "city": u["city"], "investYear": u["invest_year"],
                        "btcAddress": u["btc_address"], "bchAddress": u["bch_address"],
                        "resNum": (u["res_num"] if "res_num" in u.keys() else 0)})
    finally:
        conn.close()

@app.route("/arena/api/profile", methods=["GET"])
def arena_profile_get():
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        return jsonify({"username": u["username"], "first": u["first"], "last": u["last"],
                        "city": u["city"], "investYear": u["invest_year"],
                        "btcAddress": u["btc_address"], "bchAddress": u["bch_address"],
                        "resNum": (u["res_num"] if "res_num" in u.keys() else 0)})
    finally:
        conn.close()

@app.route("/arena/api/profile", methods=["POST"])
def arena_profile_update():
    """Edit the signed-in arena user's profile (name, city, expected investment,
    payout addresses, and optional Arkology resident number)."""
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        d = request.get_json(force=True)
        first = str(d.get("first", u["first"])).strip()
        last  = str(d.get("last", u["last"])).strip()
        city  = str(d.get("city", u["city"])).strip()
        if not first or not last: return jsonify({"error": "First and last name are required."}), 400
        if not city: return jsonify({"error": "City is required."}), 400
        try: invest = float(d.get("investYear") or 0)
        except: invest = 0
        btc = str(d.get("btcAddress", "")).strip()
        bch = str(d.get("bchAddress", "")).strip()
        try: res_num = int(d.get("resNum") or 0)
        except: res_num = 0
        conn.execute("""UPDATE arena_users SET first=?,last=?,city=?,invest_year=?,
                        btc_address=?,bch_address=?,res_num=? WHERE id=?""",
                     (first, last, city, invest, btc, bch, res_num, u["id"]))
        conn.commit()
        return jsonify({"ok": True, "first": first, "last": last, "city": city,
                        "investYear": invest, "btcAddress": btc, "bchAddress": bch, "resNum": res_num})
    finally:
        conn.close()

@app.route("/arena/api/logout", methods=["POST"])
def arena_logout():
    conn = _arena_db()
    try:
        conn.execute("DELETE FROM arena_sessions WHERE token=?", (request.headers.get("X-Token", ""),))
        conn.commit(); return jsonify({"ok": True})
    finally:
        conn.close()

@app.route("/arena/api/events")
def arena_events_list():
    conn = _arena_db()
    try:
        out = []
        viewer=_arena_user(conn)
        attendance={r['event_id']:r['status'] for r in conn.execute('SELECT event_id,status FROM arena_attendance WHERE user_id=?',(viewer['id'],))} if viewer else {}
        for e in conn.execute("SELECT * FROM arena_events ORDER BY id DESC"):
            n = conn.execute("SELECT COUNT(*) c FROM arena_companies WHERE event_id=? AND status='approved'", (e["id"],)).fetchone()["c"]
            owner = conn.execute("SELECT username FROM arena_users WHERE id=?", (e["owner_id"],)).fetchone()["username"]
            out.append({"id": e["id"], "city": e["city"], "venue": e["venue"], "date": e["date"],
                        "time": e["time"], "owner": owner, "companies": n,'attendance':attendance.get(e['id'],'')})
        out.sort(key=lambda e:e['attendance']!='attending')
        return jsonify(out)
    finally:
        conn.close()

@app.route('/arena/api/events/<int:eid>/attendance',methods=['POST'])
def arena_event_attendance(eid):
    conn=_arena_db()
    try:
        user=_arena_user(conn)
        if not user: return jsonify(error='Sign in to save your attendance.'),401
        if not conn.execute('SELECT 1 FROM arena_events WHERE id=?',(eid,)).fetchone(): return jsonify(error='No such event.'),404
        status=(request.get_json() or {}).get('status')
        if status not in ('attending','hidden',''): return jsonify(error='Invalid attendance choice.'),400
        if status:
            conn.execute('INSERT INTO arena_attendance VALUES (?,?,?) ON CONFLICT(event_id,user_id) DO UPDATE SET status=excluded.status',(eid,user['id'],status))
        else: conn.execute('DELETE FROM arena_attendance WHERE event_id=? AND user_id=?',(eid,user['id']))
        conn.commit();return jsonify(ok=True)
    finally: conn.close()

def _arena_attendance_totals(conn,eid):
    amounts=[]
    for row in conn.execute("SELECT u.invest_year FROM arena_attendance a JOIN arena_users u ON u.id=a.user_id WHERE a.event_id=? AND a.status='attending'",(eid,)):
        try: amount=float(row[0] or 0)
        except (ValueError,TypeError): amount=0
        amounts.append(amount if math.isfinite(amount) and amount>0 else 0)
    count=len(amounts);total=sum(amounts)
    return dict(count=count,total=total,average=total/count if count else 0)

@app.route("/arena/api/events", methods=["POST"])
def arena_events_create():
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        d = request.get_json(force=True)
        if not str(d.get("venue", "")).strip(): return jsonify({"error": "Venue is required."}), 400
        cur = conn.execute("INSERT INTO arena_events (city,venue,date,time,owner_id) VALUES (?,?,?,?,?)",
                           (d.get("city", ""), d.get("venue", ""), d.get("date", ""), d.get("time", ""), u["id"]))
        conn.commit(); return jsonify({"id": cur.lastrowid})
    finally:
        conn.close()

@app.route("/arena/api/events/<int:eid>")
def arena_event_detail(eid):
    conn = _arena_db()
    try:
        e = conn.execute("SELECT * FROM arena_events WHERE id=?", (eid,)).fetchone()
        if not e: return jsonify({"error": "No such event."}), 404
        viewer = _arena_user(conn)
        owner = conn.execute("SELECT username FROM arena_users WHERE id=?", (e["owner_id"],)).fetchone()["username"]
        is_admin = bool(viewer and viewer["id"] == e["owner_id"])
        cos = conn.execute("SELECT * FROM arena_companies WHERE event_id=? ORDER BY id", (eid,)).fetchall()
        visible = [_arena_ser_company(conn, c, viewer, is_admin) for c in cos
                   if c["status"] == "approved" or is_admin or (viewer and viewer["id"] == c["owner_id"])]
        # Ordering (Auctions tab + lists): auctions that have STARTED come first,
        # in the order the admin started them (auction.start_ts); everything else
        # follows in the admin's manual pre-event order (sort_order, then id).
        def _order_key(co):
            a = co.get("auction") or {}
            started = a.get("status") in ("live", "paused", "ended") and a.get("start_ts")
            if started:
                return (0, float(a["start_ts"]), co["id"])
            return (1, float(co.get("sort_order") or 0), co["id"])
        visible.sort(key=_order_key)
        out = {"id": e["id"], "city": e["city"], "venue": e["venue"], "date": e["date"], "time": e["time"],
               "owner": owner, "isAdmin": is_admin, "btcRate": e["btc_rate"], "usdHandle": e["usd_handle"],
               "now": _time.time(), "companies": visible}
        if viewer and (is_admin or any(c['owner_id']==viewer['id'] for c in cos)):
            out['attendanceTotals']=_arena_attendance_totals(conn,eid)
        if viewer:
            ps = conn.execute("""SELECT p.*, c.name cname FROM arena_purchases p
                                 JOIN arena_companies c ON c.id=p.company_id
                                 WHERE p.event_id=? AND p.buyer_id=? AND p.status!='void' ORDER BY p.id DESC""",
                              (eid, viewer["id"])).fetchall()
            mp = []
            for p in ps:
                pd = dict(p)
                # Rebuild the wallet URI for pending crypto purchases so the
                # portfolio can offer "copy payment" any time later.
                if pd.get("method") in ("btc", "bch") and pd.get("addr") and pd.get("sats"):
                    scheme = "bitcoin" if pd["method"] == "btc" else "bitcoincash"
                    bare = pd["addr"].split(":", 1)[1] if ":" in pd["addr"] else pd["addr"]
                    pd["uri"] = f"{scheme}:{bare}?amount={pd['sats']/1e8:.8f}"
                    pd["amount"] = f"{pd['sats']/1e8:.8f}"
                mp.append(pd)
            out["myPurchases"] = mp
        if viewer and (is_admin or any(c["owner_id"] == viewer["id"] for c in cos)):
            manage_ids = [c["id"] for c in cos if is_admin or c["owner_id"] == viewer["id"]]
            qm = ",".join("?" * len(manage_ids)) or "0"
            ps = conn.execute(f"""SELECT p.*, u.username buyer, c.name cname FROM arena_purchases p
                                  JOIN arena_users u ON u.id=p.buyer_id
                                  JOIN arena_companies c ON c.id=p.company_id
                                  WHERE p.company_id IN ({qm}) ORDER BY p.id DESC""", manage_ids).fetchall()
            out["managePurchases"] = [dict(p) for p in ps]
        return jsonify(out)
    finally:
        conn.close()

@app.route("/arena/api/events/<int:eid>", methods=["PUT", "DELETE"])
def arena_event_edit(eid):
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        e = conn.execute("SELECT * FROM arena_events WHERE id=?", (eid,)).fetchone()
        if not e: return jsonify({"error": "No such event."}), 404
        if e["owner_id"] != u["id"]: return jsonify({"error": "Only the event admin can do that."}), 403
        if request.method == "DELETE":
            # Require the admin to type "delete" (defense in depth; UI also asks).
            body = request.get_json(silent=True) or {}
            if str(body.get("confirm", "")).strip().lower() != "delete":
                return jsonify({"error": 'Type "delete" to confirm.'}), 400
            conn.execute("DELETE FROM arena_purchases WHERE event_id=?", (eid,))
            conn.execute("DELETE FROM arena_auctions WHERE company_id IN (SELECT id FROM arena_companies WHERE event_id=?)", (eid,))
            # Remove uploaded company media (images/video/pdf) before deleting rows.
            for _co in conn.execute("SELECT images, video, pdf FROM arena_companies WHERE event_id=?", (eid,)).fetchall():
                _delete_media_files(ARENA_MEDIA, dict(_co).get("images"), dict(_co).get("video"), dict(_co).get("pdf"))
            conn.execute("DELETE FROM arena_companies WHERE event_id=?", (eid,))
            conn.execute('DELETE FROM arena_attendance WHERE event_id=?',(eid,))
            conn.execute("DELETE FROM arena_events WHERE id=?", (eid,))
            # NOTE: arena_ledger is intentionally NOT touched — confirmed
            # investments survive event deletion (they represent real money).
            conn.commit(); return jsonify({"ok": True})
        d = request.get_json(force=True)
        for k, col in (("city", "city"), ("venue", "venue"), ("date", "date"), ("time", "time"), ("usdHandle", "usd_handle")):
            if k in d: conn.execute(f"UPDATE arena_events SET {col}=? WHERE id=?", (str(d[k]), eid))
        if "btcRate" in d:
            try: conn.execute("UPDATE arena_events SET btc_rate=? WHERE id=?", (float(d["btcRate"]), eid))
            except: pass
        conn.commit(); return jsonify({"ok": True})
    finally:
        conn.close()

@app.route("/arena/api/events/<int:eid>/reset-auctions", methods=["POST"])
def arena_event_reset_auctions(eid):
    """Admin-only. Fully clear every auction's setup in the event (type, rates,
    clock) so each company owner re-picks Bond/RBF and re-enters terms. Purchases
    and the durable ledger are NOT touched — investors did in fact invest.
    Requires typing 'reset'."""
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        e = conn.execute("SELECT * FROM arena_events WHERE id=?", (eid,)).fetchone()
        if not e: return jsonify({"error": "No such event."}), 404
        if e["owner_id"] != u["id"]: return jsonify({"error": "Only the event admin can do that."}), 403
        body = request.get_json(silent=True) or {}
        if str(body.get("confirm", "")).strip().lower() != "reset":
            return jsonify({"error": 'Type "reset" to confirm.'}), 400
        # Delete the auction setups entirely (not just rewind status), so owners
        # choose Bond/RBF and re-enter rates from scratch. arena_purchases and
        # arena_ledger are separate tables and are deliberately left intact.
        n = conn.execute("""DELETE FROM arena_auctions
            WHERE company_id IN (SELECT id FROM arena_companies WHERE event_id=?)""", (eid,)).rowcount
        conn.commit()
        return jsonify({"ok": True, "reset": n})
    finally:
        conn.close()

@app.route("/arena/api/companies/<int:cid>/investors", methods=["GET"])
def arena_company_investors(cid):
    """Company owner (or event admin) only: the investor roll — name, amount,
    terms, an estimated QUARTERLY payment, and the investor's on-file BTC/BCH
    address for payout URIs. Reads the durable ledger so it works mid/post
    event and even if the event is later deleted."""
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        c = conn.execute("SELECT * FROM arena_companies WHERE id=?", (cid,)).fetchone()
        if not c: return jsonify({"error": "No such company."}), 404
        e = conn.execute("SELECT * FROM arena_events WHERE id=?", (c["event_id"],)).fetchone()
        if u["id"] not in (c["owner_id"], (e["owner_id"] if e else None)):
            return jsonify({"error": "Only the company owner can view investors."}), 403
        rows = conn.execute("SELECT * FROM arena_ledger WHERE company_id=? ORDER BY usd DESC, id", (cid,)).fetchall()
        # RBF quarterly depends on CURRENT revenue, which drifts from the figure
        # given at signup. Let the owner pass ?revenue=... to recalculate; default
        # to the company's stored annual revenue.
        stored_rev = float(c["revenue"] or 0)
        rev_arg = request.args.get("revenue")
        if rev_arg not in (None, ""):
            try: company_rev = _arena_parse_amount(rev_arg)   # accepts 250K, 1M, etc.
            except (TypeError, ValueError): company_rev = stored_rev
        else:
            company_rev = stored_rev
        if company_rev < 0: company_rev = stored_rev
        investors = []
        for r in rows:
            usd = float(r["usd"] or 0)
            if r["type"] == "bond":
                rate = float(r["rate"] or 0)
                quarterly = _arena_bond_quarterly(usd, rate)
                terms = {"kind": "bond", "rate_pct": rate, "years": ARENA_BOND_YEARS,
                         "quarters": ARENA_BOND_QUARTERS,
                         "total_repaid": round(quarterly * ARENA_BOND_QUARTERS, 2)}
            else:
                pct = float(r["pct"] or 0)
                quarterly = company_rev * (pct / 100.0) / 4.0
                terms = {"kind": "rbf", "revenue_pct": pct,
                         "cap_mult": float(r["cap_mult"] or 0),
                         "cap_total": round(usd * float(r["cap_mult"] or 0), 2)}
            investors.append({
                "ledger_id": r["id"], "name": r["buyer_name"] or f"User {r['buyer_id']}",
                "buyer_id": r["buyer_id"], "usd": round(usd, 2),
                "terms": terms, "quarterly": round(quarterly, 2), "method": r["method"],
                "btc": r["buyer_btc"] or "", "bch": r["buyer_bch"] or "", "txid": r["txid"] or "",
            })
        totals = {"count": len(investors),
                  "raised": round(sum(i["usd"] for i in investors), 2),
                  "quarterly": round(sum(i["quarterly"] for i in investors), 2)}
        has_rbf = any(i["terms"]["kind"] == "rbf" for i in investors)
        return jsonify({"company": c["name"], "investors": investors, "totals": totals,
                        "revenue_used": round(company_rev, 2), "stored_revenue": round(stored_rev, 2),
                        "has_rbf": has_rbf})
    finally:
        conn.close()

@app.route("/arena/api/companies/<int:cid>/investor-uri", methods=["POST"])
def arena_investor_uri(cid):
    """Build a payout URI to an investor's on-file address (owner/admin only).
    The owner pays FROM their own wallet; this only formats the link + amount."""
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        c = conn.execute("SELECT * FROM arena_companies WHERE id=?", (cid,)).fetchone()
        e = conn.execute("SELECT * FROM arena_events WHERE id=?", (c["event_id"],)).fetchone() if c else None
        # Authorize via live company if it still exists, else via the durable
        # ledger's snapshot of the company owner (so payouts work post-deletion).
        if c:
            allowed = u["id"] in (c["owner_id"], (e["owner_id"] if e else None))
        else:
            led = conn.execute("SELECT company_owner_id FROM arena_ledger WHERE company_id=? LIMIT 1", (cid,)).fetchone()
            allowed = bool(led) and u["id"] == led["company_owner_id"]
        if not allowed:
            return jsonify({"error": "Only the company owner can do that."}), 403
        d = request.get_json(force=True)
        coin = str(d.get("coin", "")).lower()
        addr = str(d.get("addr", "")).strip()
        try: usd = float(d.get("usd") or 0)
        except: return jsonify({"error": "Bad amount."}), 400
        if coin not in ("btc", "bch") or not addr or usd <= 0:
            return jsonify({"error": "Need a coin, an address, and a positive amount."}), 400
        rate = ((float(e["btc_rate"]) if (e and e["btc_rate"]) else 100000.0) if coin == "btc" else _get_bch_rate())
        amt = usd / rate if rate > 0 else 0
        scheme = "bitcoin" if coin == "btc" else "bitcoincash"
        bare = addr.split(":", 1)[1] if ":" in addr else addr
        return jsonify({"uri": f"{scheme}:{bare}?amount={amt:.8f}", "amount": f"{amt:.8f}",
                        "coin": coin.upper(), "usd": round(usd, 2)})
    finally:
        conn.close()

@app.route("/arena/api/my-investments", methods=["GET"])
def arena_my_investments():
    """The signed-in user's durable investment record, from the ledger. Survives
    Reset Auctions and event deletion; shown on the arena home outside events."""
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"investments": [], "total": 0, "count": 0})
        rows = conn.execute("SELECT * FROM arena_ledger WHERE buyer_id=? ORDER BY confirmed_ts DESC, id DESC",
                            (u["id"],)).fetchall()
        out = []
        for r in rows:
            d = {"company": r["company_name"], "event": r["event_name"], "event_date": r["event_date"],
                 "usd": round(float(r["usd"] or 0), 2), "type": r["type"], "method": r["method"],
                 "txid": r["txid"] or "", "confirmed_ts": r["confirmed_ts"]}
            if r["type"] == "bond":
                d["rate_pct"] = float(r["rate"] or 0)
                # Amortized 10-yr quarterly — self-contained, same as everywhere else.
                d["quarterly"] = round(_arena_bond_quarterly(float(r["usd"] or 0), d["rate_pct"]), 2)
            else:
                d["revenue_pct"] = float(r["pct"] or 0)
                d["cap_total"] = round(float(r["usd"] or 0) * float(r["cap_mult"] or 0), 2)
                # RBF quarterly needs current revenue; use the live company if it
                # still exists (else leave None — it depends on revenue).
                live = conn.execute("SELECT revenue FROM arena_companies WHERE id=?", (r["company_id"],)).fetchone()
                if live and live["revenue"]:
                    d["quarterly"] = round(float(live["revenue"]) * d["revenue_pct"] / 100.0 / 4.0, 2)
                else:
                    d["quarterly"] = None
            out.append(d)
        return jsonify({"investments": out, "total": round(sum(x["usd"] for x in out), 2), "count": len(out)})
    finally:
        conn.close()

@app.route("/arena/api/my-company-investors", methods=["GET"])
def arena_my_company_investors():
    """Every investor across all companies the signed-in user has owned, from
    the durable ledger — grouped by company. Survives event deletion because it
    reads the ledger (which snapshots company_owner_id), not the live tables.
    Powers the owner's Investors view on the arena home, outside events.
    Optional ?revenue= override applies to RBF quarterly across all groups."""
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"companies": []})
        rev_arg = request.args.get("revenue")
        rev_override = None
        if rev_arg not in (None, ""):
            try: rev_override = _arena_parse_amount(rev_arg)
            except (TypeError, ValueError): rev_override = None
        rows = conn.execute("SELECT * FROM arena_ledger WHERE company_owner_id=? ORDER BY company_id, usd DESC",
                            (u["id"],)).fetchall()
        groups = {}
        for r in rows:
            g = groups.setdefault(r["company_id"], {
                "company_id": r["company_id"], "company": r["company_name"],
                "event": r["event_name"], "investors": []})
            usd = float(r["usd"] or 0)
            # For a deleted company we can't know current revenue; use override or
            # 0 for RBF (owner can type current revenue to recompute).
            live = conn.execute("SELECT revenue FROM arena_companies WHERE id=?", (r["company_id"],)).fetchone()
            base_rev = rev_override if rev_override is not None else (float(live["revenue"]) if live and live["revenue"] else 0.0)
            if r["type"] == "bond":
                rate = float(r["rate"] or 0); quarterly = _arena_bond_quarterly(usd, rate)
                terms = {"kind": "bond", "rate_pct": rate, "years": ARENA_BOND_YEARS,
                         "quarters": ARENA_BOND_QUARTERS,
                         "total_repaid": round(quarterly * ARENA_BOND_QUARTERS, 2)}
            else:
                pct = float(r["pct"] or 0); quarterly = base_rev * (pct/100.0)/4.0
                terms = {"kind": "rbf", "revenue_pct": pct,
                         "cap_total": round(usd * float(r["cap_mult"] or 0), 2)}
            g["investors"].append({
                "name": r["buyer_name"] or f"User {r['buyer_id']}", "buyer_id": r["buyer_id"],
                "usd": round(usd, 2), "terms": terms, "quarterly": round(quarterly, 2),
                "method": r["method"], "btc": r["buyer_btc"] or "", "bch": r["buyer_bch"] or "",
                "company_id": r["company_id"]})
        out = []
        for g in groups.values():
            g["totals"] = {"count": len(g["investors"]),
                           "raised": round(sum(i["usd"] for i in g["investors"]), 2),
                           "quarterly": round(sum(i["quarterly"] for i in g["investors"]), 2)}
            g["has_rbf"] = any(i["terms"]["kind"] == "rbf" for i in g["investors"])
            out.append(g)
        return jsonify({"companies": out})
    finally:
        conn.close()

@app.route("/arena/api/events/<int:eid>/companies", methods=["POST"])
def arena_company_submit(eid):
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        if not conn.execute("SELECT 1 FROM arena_events WHERE id=?", (eid,)).fetchone():
            return jsonify({"error": "No such event."}), 404
        f = request.form
        name = str(f.get("name", "")).strip()[:120]
        if not name: return jsonify({"error": "Company title is required."}), 400
        imgs = []
        for file in request.files.getlist("images")[:ARENA_MAX_IMG]:
            ext = os.path.splitext(file.filename or "")[1].lower()
            if ext not in (".jpg", ".jpeg", ".png"): return jsonify({"error": "Images must be JPG or PNG."}), 400
            blob = file.read()
            if len(blob) > ARENA_MAX_IMG_BYTES: return jsonify({"error": "Each image must be ≤5MB."}), 400
            fn = f"img_{_secrets.token_hex(8)}{ext}"
            with open(os.path.join(ARENA_MEDIA, fn), "wb") as output: output.write(blob)
            imgs.append(fn)
        video = ""
        vf = request.files.get("video")
        if vf and vf.filename:
            if os.path.splitext(vf.filename)[1].lower() != ".mp4": return jsonify({"error": "Video must be an MP4."}), 400
            blob = vf.read()
            if len(blob) > ARENA_MAX_VID_BYTES: return jsonify({"error": "Video must be ≤50MB."}), 400
            video = f"vid_{_secrets.token_hex(8)}.mp4"
            with open(os.path.join(ARENA_MEDIA, video), "wb") as output: output.write(blob)
        pdf = ""
        pf = request.files.get("pdf")
        if pf and pf.filename:
            if os.path.splitext(pf.filename)[1].lower() != ".pdf": return jsonify({"error": "Attachment must be a PDF."}), 400
            blob = pf.read()
            if len(blob) > ARENA_MAX_PDF_BYTES: return jsonify({"error": "PDF must be ≤10MB."}), 400
            pdf = f"doc_{_secrets.token_hex(8)}.pdf"
            with open(os.path.join(ARENA_MEDIA, pdf), "wb") as output: output.write(blob)
        # Product line-up: product1 + price1 expected; 2 and 3 optional. Prices
        # accept the same shorthand as other amounts but are stored as text so a
        # company can write "$9.99/mo" etc. if they prefer.
        prod = lambda k: str(f.get(k, "")).strip()[:120]
        def num(k, cast=float):
            v = f.get(k)
            try:
                return _arena_parse_amount(v) if cast is float else cast(v or 0)
            except (ValueError, TypeError):
                raise ValueError(f"'{f.get(k)}' isn't a valid number for {k}. Use e.g. 1000000, 1M, or 500K.")
        try:
            _capital, _revenue, _profit = num("capital"), num("revenue"), num("profit")
            _employees = num("employees", int)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
        cur = conn.execute("""INSERT INTO arena_companies
            (event_id,owner_id,name,descr,capital,address,operating,revenue,profit,employees,
             images,video,btc_address,bch_address,paypal_handle,
             product1,product2,product3,price1,price2,price3,pdf)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (eid, u["id"], name, str(f.get("descr", ""))[:1800], _capital, str(f.get("address", "")).strip(),
             1 if f.get("operating") in ("1", "true", "yes", "on") else 0,
             _revenue, _profit, _employees, json.dumps(imgs), video,
             str(f.get("btcAddress", "")).strip(), str(f.get("bchAddress", "")).strip(),
             str(f.get("paypalHandle", "")).strip(),
             prod("product1"), prod("product2"), prod("product3"),
             prod("price1"), prod("price2"), prod("price3"), pdf))
        conn.commit()
        return jsonify({"id": cur.lastrowid, "status": "pending"})
    finally:
        conn.close()

def _arena_co_roles(conn, cid):
    c = conn.execute("SELECT * FROM arena_companies WHERE id=?", (cid,)).fetchone()
    if not c: return None, None
    e = conn.execute("SELECT * FROM arena_events WHERE id=?", (c["event_id"],)).fetchone()
    return c, e

@app.route("/arena/api/companies/<int:cid>/decide", methods=["POST"])
def arena_company_decide(cid):
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        c, e = _arena_co_roles(conn, cid)
        if not c: return jsonify({"error": "No such company."}), 404
        if e["owner_id"] != u["id"]: return jsonify({"error": "Only the event admin approves companies."}), 403
        st = "approved" if request.get_json(force=True).get("approve") else "rejected"
        if st == "approved":
            # Append to the end of the current approved lineup.
            mx = conn.execute("SELECT COALESCE(MAX(sort_order),0) m FROM arena_companies WHERE event_id=? AND status='approved'",
                              (c["event_id"],)).fetchone()["m"]
            conn.execute("UPDATE arena_companies SET status=?, sort_order=? WHERE id=?", (st, mx + 1, cid))
        else:
            conn.execute("UPDATE arena_companies SET status=? WHERE id=?", (st, cid))
        conn.commit()
        return jsonify({"status": st})
    finally:
        conn.close()

@app.route("/arena/api/companies/<int:cid>/reorder", methods=["POST"])
def arena_company_reorder(cid):
    """Admin-only: move an approved company up or down in the pre-event lineup.
    Swaps sort_order with the adjacent approved company in the requested
    direction. No-op if already at the end. Blocked once that company's auction
    has started (its live position is then fixed by start time)."""
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        c = conn.execute("SELECT * FROM arena_companies WHERE id=?", (cid,)).fetchone()
        if not c: return jsonify({"error": "No such company."}), 404
        e = conn.execute("SELECT * FROM arena_events WHERE id=?", (c["event_id"],)).fetchone()
        if not e or u["id"] != e["owner_id"]:
            return jsonify({"error": "Only the event admin can reorder."}), 403
        if c["status"] != "approved":
            return jsonify({"error": "Only approved companies can be ordered."}), 400
        direction = str((request.get_json(force=True) or {}).get("dir", "")).lower()
        if direction not in ("up", "down"):
            return jsonify({"error": "dir must be 'up' or 'down'."}), 400
        # Normalise: ensure every approved company has a distinct sort_order so
        # swaps are well-defined even if legacy rows share 0.
        approved = conn.execute(
            "SELECT id, sort_order FROM arena_companies WHERE event_id=? AND status='approved' "
            "ORDER BY sort_order, id", (c["event_id"],)).fetchall()
        order = [r["id"] for r in approved]
        for i, rid in enumerate(order):
            conn.execute("UPDATE arena_companies SET sort_order=? WHERE id=?", (i + 1, rid))
        idx = order.index(cid)
        swap = idx - 1 if direction == "up" else idx + 1
        if swap < 0 or swap >= len(order):
            conn.commit()
            return jsonify({"ok": True, "moved": False})   # already at the edge
        a_id, b_id = order[idx], order[swap]
        # swap their sort_order values
        conn.execute("UPDATE arena_companies SET sort_order=? WHERE id=?", (swap + 1, a_id))
        conn.execute("UPDATE arena_companies SET sort_order=? WHERE id=?", (idx + 1, b_id))
        conn.commit()
        return jsonify({"ok": True, "moved": True})
    finally:
        conn.close()


def _arena_event_start_ts(e):
    """Best-effort parse of an event's date+time into a unix timestamp.
    Returns None if the free-text date can't be understood (then callers fall
    back to auction-status-based locking only)."""
    import datetime as _dt
    ds = str(e["date"] or "").strip()
    ts_ = str(e["time"] or "").strip()
    if not ds:
        return None
    for dfmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y"):
        try:
            d = _dt.datetime.strptime(ds, dfmt)
            break
        except ValueError:
            d = None
    if d is None:
        return None
    # try to fold in a time if it parses; otherwise treat as start of day
    for tfmt in ("%H:%M", "%I:%M %p", "%I%p", "%I %p"):
        try:
            t = _dt.datetime.strptime(ts_, tfmt).time()
            d = d.replace(hour=t.hour, minute=t.minute)
            break
        except ValueError:
            continue
    return d.timestamp()


def _arena_company_locked(conn, c, e):
    """Return a reason string if this company may NOT be edited, else None.
    Locked when: any of its auctions is live/paused/ended, OR we're within 7 days of
    a parseable event start time, OR the event start is in the past."""
    a = conn.execute("SELECT status FROM arena_auctions WHERE company_id=?", (c["id"],)).fetchone()
    if a and a["status"] in ("live", "paused", "ended"):
        return "Editing is closed once the auction has started."
    start = _arena_event_start_ts(e)
    if start is not None:
        now = _time.time()
        if now >= start:
            return "Editing is closed during and after the event."
        if start - now <= 7 * 24 * 3600:
            return "Editing is closed within 7 days of the event."
    return None


@app.route("/arena/api/companies/<int:cid>", methods=["PUT"])
def arena_company_edit(cid):
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        c, e = _arena_co_roles(conn, cid)
        if not c: return jsonify({"error": "No such company."}), 404
        if u["id"] not in (c["owner_id"], e["owner_id"]): return jsonify({"error": "Not your company."}), 403
        # The corporation creator is subject to the edit lock; the event admin
        # may still adjust (e.g. approve-time fixes) — but if the creator is the
        # one editing, enforce the 24h/live/after window.
        if u["id"] == c["owner_id"] and u["id"] != e["owner_id"]:
            reason = _arena_company_locked(conn, c, e)
            if reason: return jsonify({"error": reason}), 403
        # Accept either JSON (text-only edits) or multipart (when replacing the PDF).
        if request.content_type and "multipart/form-data" in request.content_type:
            d = {k: request.form.get(k) for k in request.form}
            pf = request.files.get("pdf")
            if pf and pf.filename:
                if os.path.splitext(pf.filename)[1].lower() != ".pdf":
                    return jsonify({"error": "Attachment must be a PDF."}), 400
                blob = pf.read()
                if len(blob) > ARENA_MAX_PDF_BYTES:
                    return jsonify({"error": "PDF must be ≤10MB."}), 400
                newpdf = f"doc_{_secrets.token_hex(8)}.pdf"
                with open(os.path.join(ARENA_MEDIA, newpdf), "wb") as output: output.write(blob)
                # remove the old file if present
                if c["pdf"]:
                    try: os.remove(os.path.join(ARENA_MEDIA, c["pdf"]))
                    except OSError: pass
                conn.execute("UPDATE arena_companies SET pdf=? WHERE id=?", (newpdf, cid))
        else:
            d = request.get_json(force=True)
        for k, col in (("btcAddress", "btc_address"), ("bchAddress", "bch_address"),
                       ("paypalHandle", "paypal_handle"), ("address", "address"), ("name", "name"),
                       ("product1", "product1"), ("product2", "product2"), ("product3", "product3"),
                       ("price1", "price1"), ("price2", "price2"), ("price3", "price3")):
            if k in d and d[k] is not None:
                conn.execute(f"UPDATE arena_companies SET {col}=? WHERE id=?", (str(d[k]).strip()[:120], cid))
        if "descr" in d and d["descr"] is not None:
            conn.execute("UPDATE arena_companies SET descr=? WHERE id=?", (str(d["descr"])[:1800], cid))
        for k, col in (("capital", "capital"), ("revenue", "revenue"), ("profit", "profit")):
            if k in d and d[k] is not None:
                try: conn.execute(f"UPDATE arena_companies SET {col}=? WHERE id=?", (_arena_parse_amount(d[k]), cid))
                except (ValueError, TypeError):
                    return jsonify({"error": f"'{d[k]}' isn't a valid number for {k}. Use e.g. 1000000, 1M, or 500K."}), 400
        if "employees" in d and d["employees"] is not None:
            try: conn.execute("UPDATE arena_companies SET employees=? WHERE id=?", (int(d["employees"]), cid))
            except: pass
        if "operating" in d: conn.execute("UPDATE arena_companies SET operating=? WHERE id=?", (1 if str(d["operating"]) in ("1","true","yes","on","True") else 0, cid))
        conn.commit(); return jsonify({"ok": True})
    finally:
        conn.close()

@app.route("/arena/api/companies/<int:cid>/auction", methods=["POST", "DELETE"])
def arena_auction_config(cid):
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        c, e = _arena_co_roles(conn, cid)
        if not c: return jsonify({"error": "No such company."}), 404
        if u["id"] not in (c["owner_id"], e["owner_id"]): return jsonify({"error": "Not your company."}), 403
        if request.method == "DELETE":
            conn.execute("DELETE FROM arena_auctions WHERE company_id=?", (cid,)); conn.commit()
            return jsonify({"ok": True})
        if c["status"] != "approved": return jsonify({"error": "Company must be approved first."}), 400
        d = request.get_json(force=True)
        typ = d.get("type")
        if typ not in ("bond", "rbf"): return jsonify({"error": "type must be bond or rbf"}), 400
        def num(k, fb):
            try: return float(d.get(k, fb))
            except: return fb
        pricing_mode='price'
        if typ == "bond":
            start, step, lim = num("start", 5), num("step", 0.25), num("lim", 12)
            if not (step > 0 and lim >= start > 0): return jsonify({"error": "Need start>0, step>0, max≥start."}), 400
            vals = (cid, typ, num("intervalMin", 15), start, step, lim, 0, 0, 0)
        else:
            if any(k in d for k in ('yieldStart','yieldStep','yieldMax')) or not any(k in d for k in ('start','step','lim')):
                pricing_mode='yield'
                try: start=float(d.get('yieldStart',3));step=float(d.get('yieldStep',0.25));lim=float(d.get('yieldMax',24))
                except (ValueError,TypeError): return jsonify(error='Enter numeric yield percentages.'),400
                if not (0<start<=lim and step>0): return jsonify(error='Starting yield must be positive, maximum yield must be at least the starting yield, and the yield increment must be positive.'),400
            else:
                start=num('start',100000/3);step=num('step',1000);lim=num('lim',100000/24)
                if not (step>0 and 0<lim<=start): return jsonify(error='Need start≥floor>0, step>0.'),400
            vals = (cid, typ, num("intervalMin", 15), start, step, lim, num("totalPct", 5), num("lotPct", 0.25), num("capMult", 3))
        if not all(math.isfinite(v) for v in vals[2:]) or vals[2]<=0:
            return jsonify(error='Auction values must be finite and the tick interval must be greater than zero.'),400
        if typ=='rbf' and not (0<vals[7]<=vals[6]<=100 and vals[8]>0):
            return jsonify(error='Use a positive lot size no larger than the total percentage (up to 100), and a positive cap multiple.'),400
        conn.execute("""INSERT INTO arena_auctions (company_id,type,interval_min,start,step,lim,total_pct,lot_pct,cap_mult)
                        VALUES (?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(company_id) DO UPDATE SET type=excluded.type, interval_min=excluded.interval_min,
                          start=excluded.start, step=excluded.step, lim=excluded.lim, total_pct=excluded.total_pct,
                          lot_pct=excluded.lot_pct, cap_mult=excluded.cap_mult, status='ready',
                          start_ts=NULL, paused_total=0, pause_started=NULL, ended_ts=NULL""", vals)
        conn.execute('UPDATE arena_auctions SET pricing_mode=? WHERE company_id=?',(pricing_mode,cid))
        conn.commit(); return jsonify({"ok": True})
    finally:
        conn.close()

@app.route("/arena/api/companies/<int:cid>/auction/<action>", methods=["POST"])
def arena_auction_action(cid, action):
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        c, e = _arena_co_roles(conn, cid)
        if not c: return jsonify({"error": "No such company."}), 404
        if u["id"] not in (c["owner_id"], e["owner_id"]): return jsonify({"error": "Not your company."}), 403
        a = conn.execute("SELECT * FROM arena_auctions WHERE company_id=?", (cid,)).fetchone()
        if not a: return jsonify({"error": "No auction configured."}), 404
        now = _time.time()
        if action == "start" and a["status"] == "ready":
            # Freeze the rates now and hold them for this auction's life, so the
            # unique-sats fingerprint stays valid. Re-freeze only if the stored
            # rate is missing or older than 72h (e.g. a re-run long after a reset).
            btc_rate = float(a["btc_rate"] or 0); bch_rate = float(a["bch_rate"] or 0)
            rate_age = now - float(a["rate_ts"] or 0)
            if btc_rate <= 0 or bch_rate <= 0 or rate_age > 72 * 3600:
                ev_rate = conn.execute("SELECT btc_rate FROM arena_events WHERE id=?", (e["id"],)).fetchone()
                btc_rate = float(ev_rate["btc_rate"]) if ev_rate and ev_rate["btc_rate"] else 100000.0
                bch_rate = _get_bch_rate()
            conn.execute("""UPDATE arena_auctions
                SET status='live', start_ts=?, paused_total=0, btc_rate=?, bch_rate=?, rate_ts=?
                WHERE company_id=?""", (now, btc_rate, bch_rate, now, cid))
        elif action == "pause" and a["status"] == "live":
            conn.execute("UPDATE arena_auctions SET status='paused', pause_started=? WHERE company_id=?", (now, cid))
        elif action == "resume" and a["status"] == "paused":
            conn.execute("UPDATE arena_auctions SET status='live', paused_total=paused_total+?, pause_started=NULL WHERE company_id=?",
                         (now - a["pause_started"], cid))
        elif action == "end" and a["status"] in ("live", "paused"):
            conn.execute("UPDATE arena_auctions SET status='ended', ended_ts=? WHERE company_id=?", (now, cid))
        else:
            return jsonify({"error": f"Cannot {action} from state {a['status']}."}), 400
        conn.commit(); return jsonify({"ok": True})
    finally:
        conn.close()

@app.route("/arena/api/companies/<int:cid>/purchase", methods=["POST"])
def arena_purchase(cid):
    """Create a purchase INTENT and return payment instructions.

    This does NOT settle anything. BTC/BCH return a unique amount + address + a
    wallet URI to copy/scan; the existing on-chain verifier confirms BTC later.
    USD returns a PayPal.me link and records the position as UNVERIFIED (no
    machine verification of USD is possible). Payment VERIFICATION for BCH/USD
    is a separate pass; nothing here credits a position on its own."""
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        c = conn.execute("SELECT * FROM arena_companies WHERE id=?", (cid,)).fetchone()
        if not c: return jsonify({"error": "No such company."}), 404
        if c["status"] != "approved": return jsonify({"error": "This company isn't approved yet."}), 400
        a = conn.execute("SELECT * FROM arena_auctions WHERE company_id=?", (cid,)).fetchone()
        if not a or a["status"] not in ("live", "paused"):
            return jsonify({"error": "No live auction to buy into."}), 400

        d = request.get_json(force=True)
        method = str(d.get("method", "")).lower()
        if method not in ("btc", "bch", "usd"):
            return jsonify({"error": "Choose BTC, BCH, or USD."}), 400
        chan_addr = {"btc": c["btc_address"], "bch": c["bch_address"], "usd": c["paypal_handle"]}[method]
        if not (chan_addr or "").strip():
            return jsonify({"error": f"This company hasn't set up {method.upper()} payments."}), 400

        t = _arena_ticks(a, _time.time())
        cur = _arena_cur(a, t)

        fields = {"type": a["type"], "pct": None, "rate": None, "price": None, "cap_mult": None}
        if a["type"] == "bond":
            try: usd_amt = float(d.get("usd") or 0)
            except: usd_amt = 0
            if usd_amt <= 0: return jsonify({"error": "Enter an amount to lend."}), 400
            fields["rate"] = cur
        else:
            # RBF: the auction's falling value is the PRICE PER $1,000 OF ANNUAL
            # REVENUE (comparable across companies of any size). The investor
            # enters DOLLARS; the server derives how much revenue-share that buys
            # at the current authoritative price, then the % of revenue it equals.
            price_per_1k = cur
            if price_per_1k <= 0:
                return jsonify({"error": "The price is currently zero; wait for the next tick."}), 400
            rev = float(c["revenue"] or 0)
            if rev <= 0:
                return jsonify({"error": "This company has no stated revenue, so RBF can't be priced."}), 400
            try: usd_amt = float(d.get("usd") or 0)
            except: usd_amt = 0
            if usd_amt <= 0: return jsonify({"error": "Enter an amount to invest."}), 400
            # units of $1,000-of-revenue purchased, then convert to % of revenue.
            units_1k = usd_amt / price_per_1k          # how many $1,000-rev units
            revenue_dollars = units_1k * 1000.0        # $ of annual revenue owned
            pct = revenue_dollars / rev * 100.0        # as a % of revenue
            sold = _arena_sold(conn, cid)["rbf_pct"]
            if sold + pct > a["total_pct"] + 1e-9:
                remaining = max(0.0, a["total_pct"] - sold)
                # convert remaining % back to a dollar ceiling at the current price
                rem_units = (remaining/100.0) * rev / 1000.0
                max_usd = rem_units * price_per_1k
                return jsonify({"error": f"Only {remaining:.4f}% of revenue remains (about {('$%.2f' % max_usd)}). Lower your amount."}), 400
            fields.update(pct=pct, price=price_per_1k, cap_mult=a["cap_mult"])

        # $360 minimum investment per user per auction, so companies aren't stuck
        # making tiny payouts to thousands of investors. Counts this buyer's
        # existing non-void investment in THIS company plus the amount now.
        ARENA_MIN_INVEST = 360.0
        prior = conn.execute(
            "SELECT COALESCE(SUM(usd),0) s FROM arena_purchases WHERE company_id=? AND buyer_id=? AND status!='void'",
            (cid, u["id"])).fetchone()["s"]
        if (prior + usd_amt) < ARENA_MIN_INVEST - 1e-9:
            need = ARENA_MIN_INVEST - prior
            if prior > 0:
                return jsonify({"error": f"Minimum total investment is ${ARENA_MIN_INVEST:.0f} per company. You've put in ${prior:.2f}; add at least ${need:.2f} more."}), 400
            return jsonify({"error": f"Minimum investment is ${ARENA_MIN_INVEST:.0f} per company."}), 400

        if method in ("btc", "bch"):
            # Use the rate FROZEN at auction start (falls back to live only if,
            # somehow, none was captured — keeps old auctions working).
            if method == "btc":
                rate = float(a["btc_rate"]) if a["btc_rate"] else (
                    float(conn.execute("SELECT btc_rate FROM arena_events WHERE id=?", (c["event_id"],)).fetchone()["btc_rate"] or 100000.0))
            else:
                rate = float(a["bch_rate"]) if a["bch_rate"] else _get_bch_rate()
            sats = _arena_assign_sats(conn, usd_amt, rate, chan_addr)
            scheme = "bitcoin" if method == "btc" else "bitcoincash"
            # Don't double the scheme if the stored address already carries it
            # (e.g. 'bitcoincash:qx...').
            bare = chan_addr.split(":", 1)[1] if ":" in chan_addr else chan_addr
            uri = f"{scheme}:{bare}?amount={sats/1e8:.8f}"
            cur_ins = conn.execute("""INSERT INTO arena_purchases
                (event_id,company_id,buyer_id,type,usd,pct,rate,price,cap_mult,method,status,unverified,addr,sats)
                VALUES (?,?,?,?,?,?,?,?,?,?, 'pending', ?, ?, ?)""",
                (c["event_id"], cid, u["id"], fields["type"], usd_amt, fields["pct"], fields["rate"],
                 fields["price"], fields["cap_mult"], method,
                 0,   # BTC and BCH both auto-verify on-chain now
                 chan_addr, sats))
            conn.commit()
            return jsonify({"id": cur_ins.lastrowid, "method": method, "addr": chan_addr,
                            "sats": sats, "amount": f"{sats/1e8:.8f}", "uri": uri,
                            "coin": method.upper(), "autoverify": True})
        else:
            handle = chan_addr.strip().lstrip("@")
            pp_url = "" if "@" in handle else f"https://www.paypal.com/paypalme/{handle}/{usd_amt:.2f}"
            cur_ins = conn.execute("""INSERT INTO arena_purchases
                (event_id,company_id,buyer_id,type,usd,pct,rate,price,cap_mult,method,status,unverified,addr)
                VALUES (?,?,?,?,?,?,?,?,?, 'usd', 'pending', 1, ?)""",
                (c["event_id"], cid, u["id"], fields["type"], usd_amt, fields["pct"], fields["rate"],
                 fields["price"], fields["cap_mult"], handle))
            conn.commit()
            return jsonify({"id": cur_ins.lastrowid, "method": "usd", "usd": round(usd_amt, 2),
                            "paypal": handle, "paypalUrl": pp_url, "isEmail": "@" in handle,
                            "autoverify": False})
    finally:
        conn.close()

@app.route("/arena/api/purchases/<int:pid>/void", methods=["POST"])
def arena_purchase_void(pid):
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        p = conn.execute("SELECT * FROM arena_purchases WHERE id=?", (pid,)).fetchone()
        if not p: return jsonify({"error": "No such purchase."}), 404
        c = conn.execute("SELECT * FROM arena_companies WHERE id=?", (p["company_id"],)).fetchone()
        e = conn.execute("SELECT * FROM arena_events WHERE id=?", (p["event_id"],)).fetchone()
        if u["id"] not in (c["owner_id"], e["owner_id"]): return jsonify({"error": "Not yours to void."}), 403
        conn.execute("UPDATE arena_purchases SET status='void' WHERE id=?", (pid,)); conn.commit()
        return jsonify({"ok": True})
    finally:
        conn.close()

@app.route("/arena/api/purchases/<int:pid>")
def arena_purchase_status(pid):
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        p = conn.execute("SELECT * FROM arena_purchases WHERE id=? AND buyer_id=?", (pid, u["id"])).fetchone()
        if not p: return jsonify({"error": "No such purchase."}), 404
        return jsonify(dict(p))
    finally:
        conn.close()

def _arena_record_ledger(conn, purchase_id):
    """Copy a confirmed purchase into the durable ledger (idempotent via UNIQUE
    purchase_id). Snapshots investor identity + payout addresses and the
    company/event so the record stands alone even if the event is later deleted."""
    p = conn.execute("SELECT * FROM arena_purchases WHERE id=?", (purchase_id,)).fetchone()
    if not p or p["status"] != "confirmed":
        return
    if conn.execute("SELECT 1 FROM arena_ledger WHERE purchase_id=?", (purchase_id,)).fetchone():
        return
    u = conn.execute("SELECT * FROM arena_users WHERE id=?", (p["buyer_id"],)).fetchone()
    c = conn.execute("SELECT * FROM arena_companies WHERE id=?", (p["company_id"],)).fetchone()
    e = conn.execute("SELECT * FROM arena_events WHERE id=?", (p["event_id"],)).fetchone()
    buyer_name = (f"{u['first']} {u['last']}".strip() or u["username"]) if u else ""
    conn.execute("""INSERT INTO arena_ledger
        (purchase_id,buyer_id,buyer_name,buyer_btc,buyer_bch,event_id,event_name,event_date,
         company_id,company_name,company_owner_id,type,usd,pct,rate,price,cap_mult,method,txid,confirmed_ts)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (purchase_id, p["buyer_id"], buyer_name,
         (u["btc_address"] if u else "") or "", (u["bch_address"] if u else "") or "",
         p["event_id"], (e["venue"] if e else "") or "", (e["date"] if e else "") or "",
         p["company_id"], (c["name"] if c else "") or "", (c["owner_id"] if c else 0),
         p["type"], p["usd"], p["pct"], p["rate"], p["price"], p["cap_mult"],
         p["method"], p["txid"] or "", p["confirmed_ts"]))

@app.route("/arena/api/purchases/<int:pid>/confirm-usd", methods=["POST"])
def arena_purchase_confirm_usd(pid):
    """Manually confirm a USD (PayPal) purchase. Only the company owner or the
    event admin may do this — they check their own PayPal and attest receipt.
    Records WHO confirmed and WHEN (audit trail). Crypto purchases are NOT
    confirmable here; they must verify on-chain, so this can never be used to
    fake a BTC/BCH payment."""
    conn = _arena_db()
    try:
        u = _arena_user(conn)
        if not u: return jsonify({"error": "Sign in required."}), 401
        p = conn.execute("SELECT * FROM arena_purchases WHERE id=?", (pid,)).fetchone()
        if not p: return jsonify({"error": "No such purchase."}), 404
        if p["method"] != "usd":
            return jsonify({"error": "Only USD/PayPal purchases are confirmed manually. Crypto verifies on-chain."}), 400
        if p["status"] == "confirmed":
            return jsonify({"ok": True, "already": True})
        if p["status"] == "void":
            return jsonify({"error": "This purchase was voided."}), 400
        c = conn.execute("SELECT * FROM arena_companies WHERE id=?", (p["company_id"],)).fetchone()
        e = conn.execute("SELECT * FROM arena_events WHERE id=?", (p["event_id"],)).fetchone()
        if u["id"] not in (c["owner_id"], e["owner_id"]):
            return jsonify({"error": "Only the company owner or event admin can confirm a USD payment."}), 403
        who = f"{u['first']} {u['last']}".strip() or u["username"]
        conn.execute("""UPDATE arena_purchases
                        SET status='confirmed', unverified=0, confirmed_ts=?,
                            confirmed_by=?, confirmed_by_name=?
                        WHERE id=? AND status='pending'""",
                     (_time.time(), str(u["id"]), who, pid))
        _arena_record_ledger(conn, pid)
        conn.commit()
        print(f"[arena] USD purchase {pid} manually confirmed by {who} (user {u['id']})")
        return jsonify({"ok": True, "confirmedBy": who})
    finally:
        conn.close()


    import requests as _rq
    for host in ("https://mempool.space/api", "https://blockstream.info/api"):
        try:
            r = _rq.get(f"{host}/address/{addr}/txs", timeout=12)
            if r.status_code != 200: continue
            out = {}
            for tx in r.json():
                for o in tx.get("vout", []):
                    if o.get("scriptpubkey_address") == addr:
                        out[o.get("value")] = tx.get("txid")
            return out
        except Exception:
            continue
    return None

def _arena_fetch_outputs_bch(addr):
    """BCH sibling of _arena_fetch_outputs. Returns {sats: txid} for outputs
    paying `addr`, or None if every explorer is unreachable (so a transient
    outage never causes a false 'no payment'). Two independent explorers are
    tried. Address is normalised to bare cashaddr for the APIs."""
    import requests as _rq
    bare = addr.split(":", 1)[1] if ":" in addr else addr
    # Primary: Blockchair outputs endpoint (value in sats, with tx hash).
    try:
        r = _rq.get(f"https://api.blockchair.com/bitcoin-cash/outputs?q=recipient({bare})&limit=100", timeout=15)
        if r.status_code == 200:
            out = {}
            for o in r.json().get("data", []):
                val, txid = o.get("value"), o.get("transaction_hash")
                if val is not None and txid:
                    out[int(val)] = txid
            if out:
                return out
    except Exception:
        pass
    # Fallback: Haskoin BCH full-transaction listing for the address.
    try:
        r = _rq.get(f"https://api.haskoin.com/bch/address/{bare}/transactions/full?limit=50", timeout=15)
        if r.status_code == 200:
            out = {}
            for tx in r.json():
                for o in tx.get("outputs", []):
                    oaddr = o.get("address")
                    if oaddr and (oaddr == bare or oaddr == addr):
                        out[int(o.get("value"))] = tx.get("txid")
            return out
    except Exception:
        pass
    return None


def _arena_verifier_loop():
    while True:
        try:
            conn = _arena_db()
            try: _arena_auto_end(conn)   # end auctions that hit their limit
            except Exception as _ae: print("[arena-verifier] auto-end:", _ae)
            rows = conn.execute("SELECT id, addr, sats FROM arena_purchases WHERE status='pending' AND method='btc' AND addr!=''").fetchall()
            by_addr = {}
            for r in rows: by_addr.setdefault(r["addr"], []).append(r)
            for addr, ps in by_addr.items():
                outs = _arena_fetch_outputs(addr)
                if outs is None: continue
                for p in ps:
                    if p["sats"] in outs:
                        conn.execute("UPDATE arena_purchases SET status='confirmed', txid=?, confirmed_ts=? WHERE id=? AND status='pending'",
                                     (outs[p["sats"]], _time.time(), p["id"]))
                        _arena_record_ledger(conn, p["id"])
                        print(f"[arena-verifier] BTC purchase {p['id']} confirmed: {outs[p['sats']]}")
            # BCH — same exact-sats fingerprint, on the BCH chain. A confirmed
            # match also clears 'unverified': it is now genuinely verified.
            rows = conn.execute("SELECT id, addr, sats FROM arena_purchases WHERE status='pending' AND method='bch' AND addr!=''").fetchall()
            by_addr = {}
            for r in rows: by_addr.setdefault(r["addr"], []).append(r)
            for addr, ps in by_addr.items():
                outs = _arena_fetch_outputs_bch(addr)
                if outs is None: continue
                for p in ps:
                    if p["sats"] in outs:
                        conn.execute("UPDATE arena_purchases SET status='confirmed', unverified=0, txid=?, confirmed_ts=? WHERE id=? AND status='pending'",
                                     (outs[p["sats"]], _time.time(), p["id"]))
                        _arena_record_ledger(conn, p["id"])
                        print(f"[arena-verifier] BCH purchase {p['id']} confirmed: {outs[p['sats']]}")
            conn.commit(); conn.close()
        except Exception as ex:
            print("[arena-verifier] error:", ex)
        _time.sleep(30)

_arena_init()
# Payment watcher removed: no unverified automatic settlement.


from tribes import install_tribes
install_tribes(app, globals())
from coin_aurum import install_coin_aurum
install_coin_aurum(app, globals())
from tax_payments import install_tax_payments
install_tax_payments(app, globals())
from primary_election import install_primary_election
install_primary_election(app, globals())
from community_jobs import install_community_jobs
install_community_jobs(app, globals())
from unified_messages import install_unified_messages
install_unified_messages(app, globals())
install_security(app, globals())

if __name__=="__main__":
    app.extensions["tribes"].start_scheduler()
    # Example corporations are never seeded into an operational database.
    _init_criminal_db()
    _init_jury_db()
    _init_case_law_db()
    _init_chess_db()
    _init_notif_db()
    _init_changelog_db()
    _init_forum_db()
    _forum_cleanup_old_posts()   # Remove posts older than 14 days on startup
    print("="*56); print("  ARK Citizen Registry  v6.7")
    print("  URL  : http://localhost:5000"); print("  Stop : Ctrl+C"); print("="*56)
    app.run(host="127.0.0.1",port=5000,debug=False)
