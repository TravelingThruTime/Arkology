#!/usr/bin/env python3
"""
build_markets_db.py — download full historical daily closes into markets.db

Pulls complete history (up to ~50 years where it exists) from Stooq
(free, no API key) for gold, silver, and a list of stocks, and stores it
in a local SQLite database. The Ark asset visualizer reads markets.db
first, so charts load instantly and keep working even when Yahoo /
Stooq / CoinGecko are down or rate-limiting.

Usage:
    python build_markets_db.py                  # default symbol list
    python build_markets_db.py AAPL MSFT KO     # extra/custom stock tickers
    python build_markets_db.py --refresh        # re-download everything

Re-running only re-downloads symbols whose data is older than 3 days
(unless --refresh is given). Stooq throttles heavy anonymous use, so the
script pauses politely between symbols.
"""
import sys, os, csv, io, time, sqlite3, datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH  = os.path.join(BASE_DIR, "markets.db")

# ── What to download ──────────────────────────────────────────────────────────
COMMODITIES = {          # display symbol -> stooq symbol
    "GOLD":   "gc.f",    # COMEX gold futures, daily data back to the 1970s
    "SILVER": "si.f",    # COMEX silver futures
}
DEFAULT_STOCKS = [
    "AAPL","MSFT","NVDA","GOOGL","AMZN","META","TSLA","BRK-B","LLY","AVGO",
    "JPM","V","XOM","WMT","JNJ","PG","KO","DIS","INTC","IBM","GE","BA",
]

HEADERS = {"User-Agent": "Mozilla/5.0"}

def stooq_symbol(sym, asset_type):
    if asset_type == "Commodity":
        return COMMODITIES[sym]
    return sym.lower() + ".us"

def fetch_stooq(stooq_sym):
    """Download the complete daily CSV for one symbol."""
    import urllib.request
    url = f"https://stooq.com/q/d/l/?s={stooq_sym}&i=d"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as r:
        text = r.read().decode("utf-8", "replace").strip()
    if not text or text.lower().startswith("no data") or "<html" in text[:200].lower():
        raise ValueError(f"Stooq has no data for {stooq_sym}")
    rows = [r for r in csv.DictReader(io.StringIO(text))
            if r.get("Date") and r.get("Close")]
    if not rows:
        raise ValueError(f"Stooq returned empty CSV for {stooq_sym}")
    return rows

def init_db(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS prices (
            symbol     TEXT NOT NULL,
            asset_type TEXT NOT NULL,
            date       TEXT NOT NULL,          -- YYYY-MM-DD
            close      REAL NOT NULL,
            volume     REAL,
            PRIMARY KEY (symbol, date)
        );
        CREATE INDEX IF NOT EXISTS idx_prices_sym_date ON prices(symbol, date);
        CREATE TABLE IF NOT EXISTS meta (
            symbol       TEXT PRIMARY KEY,
            asset_type   TEXT,
            first_date   TEXT,
            last_date    TEXT,
            row_count    INTEGER,
            downloaded_at TEXT
        );
    """)
    conn.commit()

def needs_update(conn, sym, force):
    if force: return True
    row = conn.execute("SELECT last_date FROM meta WHERE symbol=?", (sym,)).fetchone()
    if not row or not row[0]: return True
    last = datetime.datetime.strptime(row[0], "%Y-%m-%d").date()
    return (datetime.date.today() - last).days > 3

def store(conn, sym, asset_type, rows):
    data = []
    for r in rows:
        try:
            close = float(r["Close"])
        except (ValueError, TypeError):
            continue
        try:
            vol = float(r.get("Volume") or 0) or None
        except (ValueError, TypeError):
            vol = None
        data.append((sym, asset_type, r["Date"], close, vol))
    if not data:
        raise ValueError(f"No parseable rows for {sym}")
    conn.executemany(
        "INSERT OR REPLACE INTO prices(symbol,asset_type,date,close,volume) VALUES (?,?,?,?,?)",
        data)
    conn.execute(
        "INSERT OR REPLACE INTO meta(symbol,asset_type,first_date,last_date,row_count,downloaded_at) "
        "VALUES (?,?,?,?,?,?)",
        (sym, asset_type, data[0][2], data[-1][2], len(data),
         datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()
    return len(data), data[0][2], data[-1][2]

def main():
    args   = [a for a in sys.argv[1:] if not a.startswith("-")]
    force  = "--refresh" in sys.argv
    stocks = sorted(set(DEFAULT_STOCKS + [a.upper() for a in args]))

    targets  = [(s, "Commodity") for s in COMMODITIES] + [(s, "Stock") for s in stocks]
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    print(f"markets.db -> {DB_PATH}")
    print(f"Downloading {len(targets)} symbols from Stooq (full daily history)...\n")
    ok = skip = fail = 0
    for sym, atype in targets:
        if not needs_update(conn, sym, force):
            print(f"  [skip] {sym:8s} already up to date")
            skip += 1
            continue
        try:
            rows = fetch_stooq(stooq_symbol(sym, atype))
            n, first, last = store(conn, sym, atype, rows)
            years = (datetime.datetime.strptime(last, "%Y-%m-%d")
                     - datetime.datetime.strptime(first, "%Y-%m-%d")).days / 365.25
            print(f"  [ ok ] {sym:8s} {n:6d} rows  {first} .. {last}  (~{years:.1f} years)")
            ok += 1
        except Exception as e:
            print(f"  [FAIL] {sym:8s} {e}")
            fail += 1
        time.sleep(1.5)   # be polite — Stooq throttles heavy anonymous use

    total = conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
    print(f"\nDone: {ok} downloaded, {skip} up to date, {fail} failed.")
    print(f"markets.db now holds {total:,} daily price rows.")
    if fail:
        print("Failed symbols can be retried by re-running this script —")
        print("Stooq enforces a daily anonymous download quota; if several fail")
        print("in a row, wait a few hours (or until tomorrow) and re-run.")
    conn.close()

if __name__ == "__main__":
    main()
