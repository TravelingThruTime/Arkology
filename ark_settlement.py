"""
Arkology payment settlement — Option B (unique-amount matching).

SAFETY MODEL (read before touching):
  * The browser NEVER authorizes a credit. Only settle_confirmed_payments(),
    driven by an on-chain watcher, moves an invoice to 'paid' and applies the
    obligation effect. There is deliberately no client-callable "mark paid".
  * A payment is bound to an invoice by its EXACT satoshi amount. The amount is
    made unique per open invoice and LOCKED at issue time (no rate drift).
  * Every consumed transaction output (txid, vout) is recorded once in
    spent_outputs; it can never be credited twice (kills replay / S7).
  * Settlement is a single atomic SQLite transaction: spent-output insert +
    invoice paid + obligation effect all commit together or not at all.
  * Chain access is injected (a "chain" object). Tests use a mock; production
    passes a real multi-explorer reader. This module makes no network calls
    itself, so it is fully testable without real BCH.

This module does NOT hold private keys and never spends funds. It only reads
the chain and updates the local ledger.
"""

import os
import time
import json
import math
import secrets
import sqlite3

SATS = 100_000_000                 # satoshis per BCH
DUST_TOLERANCE_SAT = 500           # forgive shortfalls up to this (fee rounding)
DEFAULT_EXPIRY_MIN = 30
DEFAULT_CONFIRMATIONS = 2
UNIQUE_TAG_MAX_SAT = 999           # random 0..999 sat appended for uniqueness

VALID_KINDS = ("tax", "bond", "project", "coin", "series")


# ── schema ────────────────────────────────────────────────────────────────────

def init_db(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS invoices (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            kind          TEXT NOT NULL,
            ref_id        TEXT NOT NULL,           -- the obligation being paid
            resident_id   INTEGER NOT NULL,
            amount_sat    INTEGER NOT NULL,        -- exact, unique-while-open, locked at issue
            base_sat      INTEGER NOT NULL,        -- owed amount before uniqueness tag
            amount_usd    REAL NOT NULL,
            bch_rate      REAL NOT NULL,
            address       TEXT NOT NULL,           -- static treasury receiving address
            status        TEXT NOT NULL DEFAULT 'pending',  -- pending|paid|expired|cancelled
            created_at    INTEGER NOT NULL,
            expires_at    INTEGER NOT NULL,
            paid_txid     TEXT,
            paid_vout     INTEGER,
            paid_sat      INTEGER,
            confirmations INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS spent_outputs (
            txid       TEXT NOT NULL,
            vout       INTEGER NOT NULL,
            invoice_id INTEGER,
            amount_sat INTEGER,
            seen_at    INTEGER,
            PRIMARY KEY (txid, vout)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS unmatched_payments (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            txid       TEXT NOT NULL,
            vout       INTEGER NOT NULL,
            amount_sat INTEGER NOT NULL,
            address    TEXT,
            seen_at    INTEGER,
            resolved   INTEGER DEFAULT 0,
            note       TEXT DEFAULT '',
            UNIQUE (txid, vout)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settlement_audit (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            ts        INTEGER NOT NULL,
            event     TEXT NOT NULL,
            invoice_id INTEGER,
            detail    TEXT
        )
    """)
    # one live invoice per obligation
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_live_obligation
                    ON invoices(kind, ref_id) WHERE status IN ('pending','paid')""")
    conn.commit()
    return conn


def _audit(conn, event, invoice_id=None, detail=""):
    conn.execute("INSERT INTO settlement_audit(ts,event,invoice_id,detail) VALUES (?,?,?,?)",
                 (int(time.time()), event, invoice_id, detail))


# ── issuing invoices ────────────────────────────────────────────────────────────

def usd_to_sat(amount_usd, bch_rate):
    """Convert a server-computed USD amount to integer satoshis at a given rate."""
    if not (isinstance(amount_usd, (int, float)) and math.isfinite(amount_usd) and amount_usd > 0):
        raise ValueError("amount_usd must be a positive finite number")
    if not (isinstance(bch_rate, (int, float)) and math.isfinite(bch_rate) and bch_rate > 0):
        raise ValueError("bch_rate must be a positive finite number")
    return int(round((amount_usd / bch_rate) * SATS))


def create_invoice(conn, kind, ref_id, resident_id, amount_usd, bch_rate, address,
                   expiry_min=DEFAULT_EXPIRY_MIN):
    """Create a pending invoice with a UNIQUE, LOCKED satoshi amount.

    amount_usd and bch_rate are computed by the server (never the client). The
    returned amount_sat is what the payer must send exactly. Raises if a live
    invoice already exists for this obligation."""
    if kind not in VALID_KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    base_sat = usd_to_sat(amount_usd, bch_rate)
    if base_sat <= 0:
        raise ValueError("computed amount is zero")

    now = int(time.time())
    expires = now + expiry_min * 60

    # Expire stale invoices first so their amounts free up for reuse.
    expire_stale(conn, now)

    # Find a uniqueness tag so no other OPEN invoice shares this exact amount.
    for _ in range(5000):
        tag = secrets.randbelow(UNIQUE_TAG_MAX_SAT + 1)
        amount_sat = base_sat + tag
        clash = conn.execute(
            "SELECT 1 FROM invoices WHERE amount_sat=? AND status='pending'",
            (amount_sat,)).fetchone()
        if not clash:
            break
    else:
        raise RuntimeError("could not allocate a unique payment amount; too many open invoices")

    try:
        cur = conn.execute("""
            INSERT INTO invoices(kind,ref_id,resident_id,amount_sat,base_sat,amount_usd,
                                 bch_rate,address,status,created_at,expires_at)
            VALUES (?,?,?,?,?,?,?,?, 'pending', ?, ?)
        """, (kind, str(ref_id), int(resident_id), amount_sat, base_sat,
              float(amount_usd), float(bch_rate), address, now, expires))
    except sqlite3.IntegrityError:
        raise RuntimeError("an invoice for this obligation already exists")
    inv_id = cur.lastrowid
    _audit(conn, "invoice_created", inv_id,
           f"{kind}:{ref_id} res#{resident_id} {amount_sat} sat (base {base_sat}+tag {tag})")
    conn.commit()
    return dict(conn.execute("SELECT * FROM invoices WHERE id=?", (inv_id,)).fetchone())


def expire_stale(conn, now=None):
    now = now or int(time.time())
    rows = conn.execute("SELECT id FROM invoices WHERE status='pending' AND expires_at<?", (now,)).fetchall()
    for r in rows:
        conn.execute("UPDATE invoices SET status='expired' WHERE id=?", (r["id"],))
        _audit(conn, "invoice_expired", r["id"])
    if rows:
        conn.commit()
    return len(rows)


# ── settlement (watcher-driven) ─────────────────────────────────────────────────

def settle_confirmed_payments(conn, chain, apply_effect, min_conf=DEFAULT_CONFIRMATIONS,
                              treasury_address=None):
    """The ONLY path that credits obligations. Call from a background watcher.

    `chain` must provide:
        chain.received_outputs(address) -> list of dicts, each:
            {txid, vout, amount_sat, confirmations}
    `apply_effect(conn, invoice)` applies the obligation effect (clear tax,
        issue bond, ...) using the SAME connection/transaction. It must raise on
        failure so the whole settlement rolls back.
    Returns a summary dict.
    """
    settled, unmatched, skipped = [], [], 0
    now = int(time.time())
    expire_stale(conn, now)

    # Gather the set of addresses we care about (treasury + any invoice address).
    addrs = set()
    if treasury_address:
        addrs.add(treasury_address)
    for r in conn.execute("SELECT DISTINCT address FROM invoices WHERE status='pending'"):
        addrs.add(r["address"])

    for address in addrs:
        try:
            outputs = chain.received_outputs(address)
        except Exception as e:
            _audit(conn, "chain_error", None, f"{address}: {e}")
            conn.commit()
            continue

        for o in outputs:
            txid = str(o["txid"]); vout = int(o["vout"])
            amount_sat = int(o["amount_sat"]); confs = int(o.get("confirmations", 0))

            # Already consumed? (replay guard — the heart of S7's fix)
            if conn.execute("SELECT 1 FROM spent_outputs WHERE txid=? AND vout=?", (txid, vout)).fetchone():
                skipped += 1
                continue
            # Not enough confirmations yet — leave it for a later pass.
            if confs < min_conf:
                continue

            # Matching, in strict priority order. `paid` = amount_sat received.
            #   1. EXACT: invoice.amount == paid. Unambiguous; always preferred.
            #   2. OVERPAYMENT: invoice.amount <= paid. Payer covered it fully;
            #      surplus becomes a treasury donation. Pick the largest such
            #      invoice (closest to the payment) so a big payment settles the
            #      matching big invoice, not a cheap one.
            #   3. DUST SHORTFALL: paid < invoice.amount <= paid + dust. Forgives
            #      fee rounding. Only if exactly one invoice falls in that window
            #      (never guess between two).
            # Exact is checked first so a dust/overpay window can never capture a
            # payment that precisely matches a different invoice.
            inv = conn.execute("""
                SELECT * FROM invoices WHERE status='pending' AND address=? AND amount_sat=? LIMIT 1
            """, (address, amount_sat)).fetchone()
            if not inv:
                # Overpayment: invoice fully covered, largest-at-or-below wins.
                inv = conn.execute("""
                    SELECT * FROM invoices WHERE status='pending' AND address=? AND amount_sat<=?
                    ORDER BY amount_sat DESC LIMIT 1
                """, (address, amount_sat)).fetchone()
            if not inv:
                # Dust shortfall: invoice just above the payment, within tolerance.
                candidates = conn.execute("""
                    SELECT * FROM invoices WHERE status='pending' AND address=?
                      AND amount_sat > ? AND amount_sat <= ?
                    ORDER BY amount_sat ASC
                """, (address, amount_sat, amount_sat + DUST_TOLERANCE_SAT)).fetchall()
                if len(candidates) == 1:
                    inv = candidates[0]
                elif len(candidates) > 1:
                    _audit(conn, "ambiguous_dust_match", None,
                           f"txid {txid}:{vout} {amount_sat} sat matches {len(candidates)} invoices; queued")
                    inv = None

            if not inv:
                # No invoice this payment can satisfy -> unmatched queue, hold funds.
                _record_unmatched(conn, txid, vout, amount_sat, address, now)
                unmatched.append({"txid": txid, "vout": vout, "amount_sat": amount_sat})
                conn.commit()
                continue

            # ── atomic settlement ────────────────────────────────────────────
            try:
                conn.execute("BEGIN IMMEDIATE")
                # Re-check inside the transaction (guards concurrent workers).
                still = conn.execute("SELECT * FROM invoices WHERE id=? AND status='pending'",
                                     (inv["id"],)).fetchone()
                dup = conn.execute("SELECT 1 FROM spent_outputs WHERE txid=? AND vout=?",
                                   (txid, vout)).fetchone()
                if not still or dup:
                    conn.rollback(); skipped += 1; continue

                conn.execute("""INSERT INTO spent_outputs(txid,vout,invoice_id,amount_sat,seen_at)
                                VALUES (?,?,?,?,?)""", (txid, vout, inv["id"], amount_sat, now))
                overpay = amount_sat - inv["amount_sat"]
                conn.execute("""UPDATE invoices SET status='paid', paid_txid=?, paid_vout=?,
                                paid_sat=?, confirmations=? WHERE id=?""",
                             (txid, vout, amount_sat, confs, inv["id"]))

                invoice = dict(still)
                invoice["paid_sat"] = amount_sat
                invoice["overpay_sat"] = max(0, overpay)
                # Apply the real-world effect in the SAME transaction.
                apply_effect(conn, invoice)

                _audit(conn, "settled", inv["id"],
                       f"txid {txid}:{vout} paid {amount_sat} sat "
                       f"(owed {inv['amount_sat']}, overpay {max(0,overpay)})")
                if overpay > DUST_TOLERANCE_SAT:
                    _audit(conn, "overpay_donation", inv["id"], f"{overpay} sat kept as treasury donation")
                conn.commit()
                settled.append({"invoice_id": inv["id"], "kind": inv["kind"],
                                "ref_id": inv["ref_id"], "amount_sat": amount_sat})
            except Exception as e:
                if conn.in_transaction:
                    conn.rollback()
                _audit(conn, "settle_error", inv["id"], str(e))
                conn.commit()

    return {"settled": settled, "unmatched": unmatched, "skipped": skipped}


def _record_unmatched(conn, txid, vout, amount_sat, address, now):
    conn.execute("""INSERT OR IGNORE INTO unmatched_payments(txid,vout,amount_sat,address,seen_at)
                    VALUES (?,?,?,?,?)""", (txid, vout, amount_sat, address, now))
    # Mark consumed so it isn't re-queued every pass; admin resolves it out of band.
    conn.execute("""INSERT OR IGNORE INTO spent_outputs(txid,vout,invoice_id,amount_sat,seen_at)
                    VALUES (?,?,?,?,?)""", (txid, vout, None, amount_sat, now))
    _audit(conn, "unmatched_payment", None, f"txid {txid}:{vout} {amount_sat} sat to {address}")


# ── admin helpers (read-mostly) ─────────────────────────────────────────────────

def list_invoices(conn, status=None, limit=200):
    if status:
        rows = conn.execute("SELECT * FROM invoices WHERE status=? ORDER BY id DESC LIMIT ?",
                            (status, limit)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM invoices ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def list_unmatched(conn):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM unmatched_payments WHERE resolved=0 ORDER BY id DESC").fetchall()]


def cancel_invoice(conn, invoice_id, admin_note=""):
    """Admin may cancel a PENDING invoice only. Never touches a paid one."""
    row = conn.execute("SELECT status FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    if not row:
        raise ValueError("no such invoice")
    if row["status"] != "pending":
        raise ValueError(f"cannot cancel an invoice in status {row['status']}")
    conn.execute("UPDATE invoices SET status='cancelled' WHERE id=?", (invoice_id,))
    _audit(conn, "invoice_cancelled", invoice_id, admin_note)
    conn.commit()
