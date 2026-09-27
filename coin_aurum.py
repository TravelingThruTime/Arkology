"""Coin Aurum investor reporting and exact-satoshi quarterly BCH payouts."""
import datetime as dt
import json
import math
import re
import secrets
import threading
import time
import urllib.request
from contextlib import closing
from flask import jsonify, request


def quarters():
    now = dt.datetime.now(dt.timezone.utc)
    n = now.year * 4 + (now.month - 1) // 3
    return [f'{(n-i)//4}-Q{(n-i)%4+1}' for i in range(4)]


def get_json(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'Arkology/1.0'})
    with urllib.request.urlopen(req, timeout=12) as response:
        return json.load(response)


def live_rate():
    value = float(get_json('https://api.coingecko.com/api/v3/simple/price?ids=bitcoin-cash&vs_currencies=usd')['bitcoin-cash']['usd'])
    if not math.isfinite(value) or value <= 0:
        raise ValueError('Invalid BCH exchange rate')
    return value


def norm_address(value):
    return str(value or '').strip().lower().removeprefix('bitcoincash:')


def chain_outputs(address):
    """Read confirmed and mempool outputs, retaining their identity and time.

    Haskoin API schema: https://haskoin.com/ . Paginate until exhausted; never
    silently treat an incomplete or unavailable history as no payment.
    """
    bare = norm_address(address)
    result = []
    for offset in range(0, 10000, 100):
        txs = get_json(f'https://api.haskoin.com/bch/address/{bare}/transactions/full?limit=100&offset={offset}')
        if not isinstance(txs, list):
            raise ValueError('Invalid BCH explorer response')
        for tx in txs:
            if tx.get('deleted'):
                continue
            for index, output in enumerate(tx['outputs']):
                if norm_address(output.get('address')) == bare:
                    result.append(dict(txid=tx['txid'], vout=index,
                                       sats=int(output['value']), timestamp=int(tx['time']),
                                       confirmed='height' in tx.get('block', {})))
        if len(txs) < 100:
            return result
    raise ValueError('BCH address history exceeds scan limit; payment not verified')


class CoinAurum:
    def __init__(self, app, ns):
        self.app, self.ns = app, ns
        self.chain, self.rate = chain_outputs, live_rate
        with closing(self.db()) as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS coin_quarter_payments (
                    id INTEGER PRIMARY KEY, corp_id INTEGER NOT NULL,
                    res_id INTEGER NOT NULL, quarter TEXT NOT NULL,
                    usd REAL NOT NULL, revenue_usd REAL NOT NULL,
                    allocations TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    UNIQUE(corp_id,res_id,quarter));
                CREATE TABLE IF NOT EXISTS coin_payment_quotes (
                    id INTEGER PRIMARY KEY, payment_id INTEGER NOT NULL,
                    address TEXT NOT NULL, sats INTEGER NOT NULL, rate REAL NOT NULL,
                    created INTEGER NOT NULL, expires INTEGER NOT NULL,
                    txid TEXT, vout INTEGER, baseline TEXT NOT NULL,
                    UNIQUE(address,sats), UNIQUE(txid,vout));
            ''')
            c.commit()
        app.add_url_rule('/api/coin-aurum/access', 'coin_aurum_access', self.access, methods=['POST'])
        app.add_url_rule('/api/coin-aurum/report', 'coin_aurum_report', self.report, methods=['POST'])
        app.add_url_rule('/api/coin-aurum/payment', 'coin_aurum_payment', self.payment, methods=['POST'])
        self.started = False

    def db(self):
        return self.ns['_init_series_db']()

    def auth(self, data, c):
        rid, _ = self.ns['_hex_auth_resident'](data.get('residentId'), str(data.get('password', '')))
        if not rid:
            raise PermissionError('Log in through the Citizen Portal first.')
        corp = c.execute('SELECT * FROM corporations WHERE corp_id=?', (int(data.get('corpId', 0)),)).fetchone()
        if not corp:
            raise ValueError('Corporation not found.')
        cid = corp['corp_id']
        trustee = c.execute('SELECT trustee_res FROM corp_coin_trustees WHERE corp_id=?', (cid,)).fetchone()
        pay = rid == corp['ceo_res_id'] or bool(trustee and trustee[0] == rid)
        investor = bool(c.execute('SELECT 1 FROM series_holdings WHERE corp_id=? AND res_id=? AND invested_usd>0', (cid, rid)).fetchone())
        official = False
        rc = self.ns['_res_db']()
        if rc:
            with closing(rc):
                official = any(str(r[0]).lower() in ('yes','y','true','1') and
                               any(role in str(r[1]).lower() for role in ('auditor','judge'))
                               for r in rc.execute('SELECT active,position FROM gov_employees WHERE res_num=?', (rid,)))
        return dict(corp), dict(investors=pay or investor, dues=pay or investor or official, pay=pay)

    def reply(self, action):
        try:
            with closing(self.db()) as c:
                data = request.get_json(silent=True) or {}
                corp, rights = self.auth(data, c)
                return jsonify(action(c, data, corp, rights))
        except PermissionError as exc:
            return jsonify(error=str(exc)), 403
        except (ValueError, TypeError) as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            self.app.logger.exception('Coin Aurum request failed')
            return jsonify(error='BCH service or database unavailable. No payment was marked paid. Please try again.'), 503

    def access(self):
        return self.reply(lambda c, d, corp, rights: rights)

    def rows(self, c, corp):
        revenue = max(0, float(corp.get('est_monthly_revenue') or 0)) * 3
        rows = {}
        holdings = c.execute('''SELECT h.*, s.royalty_pct,s.cap_multiple,s.status series_status,
            (SELECT SUM(aurum_qty) FROM series_holdings WHERE series_id=h.series_id AND status='active') denominator
            FROM series_holdings h JOIN coin_series s ON h.series_id=s.id
            WHERE h.corp_id=? AND h.invested_usd>0 ORDER BY h.res_id,h.id''', (corp['corp_id'],)).fetchall()
        for h in holdings:
            rid = h['res_id']
            if rid not in rows:
                resident = self.ns['_get_lookup_resident'](rid) or {}
                rows[rid] = dict(res_id=rid, name=resident.get('name') or f'Res #{rid}', invested=0,
                                 quarterly=0, revenue_pct=0, allocations=[])
            row = rows[rid]
            row['invested'] += h['invested_usd']
            share = (h['royalty_pct'] * h['aurum_qty'] / h['denominator']) if h['status']=='active' and h['series_status']!='retired' and h['denominator'] else 0
            remaining = max(0, h['invested_usd']*h['cap_multiple']-h['paid_out_usd'])
            amount = round(min(revenue * share / 100, remaining), 2)
            row['quarterly'] += amount
            row['revenue_pct'] += share
            if amount > 0:
                row['allocations'].append(dict(holding_id=h['id'], series_id=h['series_id'], usd=amount, address=h['bch_address']))
        for row in rows.values():
            row['quarterly'] = round(row['quarterly'], 2)
            row['yield_pct'] = row['quarterly'] * 4 / row['invested'] * 100 if row['invested'] else 0
        return revenue, list(rows.values())

    def report(self):
        def run(c, data, corp, rights):
            view = data.get('view', 'investors')
            if view not in ('investors','dues') or not rights[view]:
                raise PermissionError('Only this corporation’s CEO, Coin Aurum trustee or investors can view the Investors List. Auditors and judges can also view Dues.')
            revenue, rows = self.rows(c, corp)
            for row in rows:
                row.pop('allocations')
                row['quarters'] = {}
                for q in quarters():
                    p = c.execute('SELECT status,usd FROM coin_quarter_payments WHERE corp_id=? AND res_id=? AND quarter=?', (corp['corp_id'], row['res_id'], q)).fetchone()
                    old = c.execute('''SELECT COUNT(*) n, SUM(CASE WHEN i.status='paid' THEN 1 ELSE 0 END) paid,
                        SUM(i.usd_amount) usd FROM series_payout_items i JOIN series_payout_batches b ON b.id=i.batch_id
                        WHERE b.corp_id=? AND b.quarter_key=? AND i.res_id=?''', (corp['corp_id'], q, row['res_id'])).fetchone()
                    row['quarters'][q] = dict(status=p['status'] if p else ('paid' if old['n'] and old['n']==old['paid'] else 'unpaid'),
                                              usd=p['usd'] if p else old['usd'])
                if view == 'dues':
                    for key in ('invested','revenue_pct','yield_pct'):
                        row.pop(key)
            return dict(rows=rows, quarters=quarters(), revenue=revenue, rights=rights)
        return self.reply(run)

    def verify(self, c, payment):
        if payment['status'] == 'paid':
            return True
        quotes = c.execute('SELECT * FROM coin_payment_quotes WHERE payment_id=? ORDER BY id', (payment['id'],)).fetchall()
        for quote in quotes:
            baseline = set(json.loads(quote['baseline']))
            for output in self.chain(quote['address']):
                if (output['sats'] != quote['sats'] or not output['confirmed'] or
                    f"{output['txid']}:{output['vout']}" in baseline or
                    not quote['created'] <= output['timestamp'] <= quote['expires']):
                    continue
                c.execute('BEGIN IMMEDIATE')
                try:
                    fresh = c.execute('SELECT status FROM coin_quarter_payments WHERE id=?', (payment['id'],)).fetchone()
                    if fresh[0] == 'paid':
                        c.rollback()
                        return True
                    if c.execute('SELECT 1 FROM coin_payment_quotes WHERE txid=? AND vout=?', (output['txid'],output['vout'])).fetchone():
                        c.rollback()
                        continue
                    c.execute('UPDATE coin_payment_quotes SET txid=?,vout=? WHERE id=?', (output['txid'],output['vout'],quote['id']))
                    c.execute("UPDATE coin_quarter_payments SET status='paid' WHERE id=?", (payment['id'],))
                    batch = c.execute('SELECT id FROM series_payout_batches WHERE corp_id=? AND quarter_key=?', (payment['corp_id'],payment['quarter'])).fetchone()
                    if not batch:
                        bid = c.execute('INSERT INTO series_payout_batches(corp_id,quarter_key,revenue_usd,created_by) VALUES(?,?,?,?)', (payment['corp_id'],payment['quarter'],payment['revenue_usd'],0)).lastrowid
                    else:
                        bid = batch[0]
                    for a in json.loads(payment['allocations']):
                        c.execute('UPDATE series_holdings SET paid_out_usd=paid_out_usd+? WHERE id=?', (a['usd'],a['holding_id']))
                        c.execute('''INSERT INTO series_payout_items(batch_id,series_id,holding_id,res_id,usd_amount,bch_amount,txhash,status)
                            VALUES(?,?,?,?,?,?,?,'paid')''', (bid,a['series_id'],a['holding_id'],payment['res_id'],a['usd'],quote['sats']/1e8*a['usd']/payment['usd'],output['txid']))
                        c.execute("UPDATE series_holdings SET status='retired' WHERE id=? AND paid_out_usd>=invested_usd*(SELECT cap_multiple FROM coin_series WHERE id=series_id)-0.005", (a['holding_id'],))
                        c.execute("UPDATE coin_series SET status='retired' WHERE id=? AND (status='closed' OR aurum_sold>=total_aurum) AND NOT EXISTS(SELECT 1 FROM series_holdings WHERE series_id=coin_series.id AND status='active')", (a['series_id'],))
                    c.commit()
                    return True
                except Exception:
                    c.rollback()
                    raise
        return False

    def payment(self):
        def run(c, data, corp, rights):
            if not rights['pay']:
                raise PermissionError('Only the CEO or Coin Aurum trustee can prepare or check payments.')
            rid, q = int(data.get('investorId', 0)), str(data.get('quarter',''))
            if q not in quarters():
                raise ValueError('Choose the current quarter or one of the preceding three quarters.')
            payment = c.execute('SELECT * FROM coin_quarter_payments WHERE corp_id=? AND res_id=? AND quarter=?', (corp['corp_id'],rid,q)).fetchone()
            if payment and self.verify(c, payment):
                return dict(status='paid')
            quote = c.execute('SELECT * FROM coin_payment_quotes WHERE payment_id=? ORDER BY id DESC LIMIT 1', (payment['id'],)).fetchone() if payment else None
            now = int(time.time())
            if quote and quote['expires'] > now:
                return self.quote_reply(quote)
            if data.get('checkOnly'):
                return dict(status='expired' if quote else 'unpaid')
            revenue, rows = self.rows(c, corp)
            row = next((r for r in rows if r['res_id']==rid), None)
            if not row:
                raise ValueError('Investor not found in this corporation.')
            if not payment:
                old = c.execute('''SELECT 1 FROM series_payout_items i JOIN series_payout_batches b ON b.id=i.batch_id
                    WHERE b.corp_id=? AND b.quarter_key=? AND i.res_id=?''', (corp['corp_id'],q,rid)).fetchone()
                if old:
                    raise ValueError('This quarter already has legacy payout records. Review those records before creating another payment.')
                # Reserve the remaining cap across every outstanding quarter.
                reserved = {}
                for p in c.execute("SELECT allocations FROM coin_quarter_payments WHERE corp_id=? AND res_id=? AND status='pending'", (corp['corp_id'],rid)):
                    for a in json.loads(p[0]):
                        reserved[a['holding_id']] = reserved.get(a['holding_id'],0) + a['usd']
                allocations = []
                for a in row['allocations']:
                    h = c.execute('SELECT h.*,s.cap_multiple FROM series_holdings h JOIN coin_series s ON s.id=h.series_id WHERE h.id=?', (a['holding_id'],)).fetchone()
                    a['usd'] = round(min(a['usd'], max(0,h['invested_usd']*h['cap_multiple']-h['paid_out_usd']-reserved.get(h['id'],0))),2)
                    if a['usd'] > 0:
                        allocations.append(a)
            else:
                allocations = json.loads(payment['allocations'])
            amount = round(sum(a['usd'] for a in allocations),2)
            if amount <= 0:
                raise ValueError('No quarterly payment is due at the current revenue, or the remaining return cap is reserved by another quarter.')
            addresses = {norm_address(a['address']) for a in allocations}
            if len(addresses)!=1 or not re.fullmatch(r'[qp][a-z0-9]{41}',next(iter(addresses))):
                raise ValueError('This investor needs one consistent BCH CashAddr on their Coin Aurum holdings before payment.')
            address = next(iter(addresses))
            outputs = self.chain(address)
            if quote and any(o['sats']==quote['sats'] and quote['created']<=o['timestamp']<=quote['expires'] for o in outputs):
                raise ValueError('The previous payment is awaiting confirmation. Do not pay again; use Check Payment shortly.')
            rate = self.rate()
            base = round(amount/rate*1e8)
            c.execute('BEGIN IMMEDIATE')
            try:
                # The write lock prevents concurrent quote creation and cap reservations.
                latest = c.execute('SELECT * FROM coin_quarter_payments WHERE corp_id=? AND res_id=? AND quarter=?', (corp['corp_id'],rid,q)).fetchone()
                if latest and (not payment or latest['status']=='paid'):
                    raise ValueError('Payment changed while preparing. Reopen the payment button.')
                if payment:
                    newer = c.execute('SELECT * FROM coin_payment_quotes WHERE payment_id=? ORDER BY id DESC LIMIT 1', (payment['id'],)).fetchone()
                    if newer and newer['expires']>int(time.time()):
                        c.rollback()
                        return self.quote_reply(newer)
                if not payment:
                    # Recheck pending reservations after acquiring the lock.
                    for a in allocations:
                        pending = sum(x['usd'] for p in c.execute("SELECT allocations FROM coin_quarter_payments WHERE corp_id=? AND res_id=? AND status='pending'",(corp['corp_id'],rid)) for x in json.loads(p[0]) if x['holding_id']==a['holding_id'])
                        h = c.execute('SELECT h.*,s.cap_multiple FROM series_holdings h JOIN coin_series s ON s.id=h.series_id WHERE h.id=?',(a['holding_id'],)).fetchone()
                        if pending+a['usd'] > h['invested_usd']*h['cap_multiple']-h['paid_out_usd']+0.001:
                            raise ValueError('Remaining return cap changed. Please reopen the payment button.')
                    pid = c.execute('INSERT INTO coin_quarter_payments(corp_id,res_id,quarter,usd,revenue_usd,allocations) VALUES(?,?,?,?,?,?)',(corp['corp_id'],rid,q,amount,revenue,json.dumps(allocations))).lastrowid
                else:
                    pid = payment['id']
                for _ in range(10000):
                    sats = base + secrets.randbelow(10000)
                    if sats>=546 and not c.execute('SELECT 1 FROM coin_payment_quotes WHERE address=? AND sats=?',(address,sats)).fetchone():
                        break
                else:
                    raise ValueError('Unable to allocate payment amount; please try again.')
                now = int(time.time())
                qid = c.execute('INSERT INTO coin_payment_quotes(payment_id,address,sats,rate,created,expires,baseline) VALUES(?,?,?,?,?,?,?)',(pid,address,sats,rate,now,now+86400,json.dumps([f"{o['txid']}:{o['vout']}" for o in outputs]))).lastrowid
                c.commit()
                return self.quote_reply(c.execute('SELECT * FROM coin_payment_quotes WHERE id=?',(qid,)).fetchone())
            except Exception:
                c.rollback()
                raise
        return self.reply(run)

    @staticmethod
    def quote_reply(q):
        return dict(status='pending',uri=f"bitcoincash:{q['address']}?amount={q['sats']/1e8:.8f}", expires=q['expires'], sats=q['sats'])

    def start(self):
        if self.started:
            return
        self.started = True
        def loop():
            while True:
                try:
                    with closing(self.db()) as c:
                        for p in c.execute("SELECT * FROM coin_quarter_payments WHERE status='pending'").fetchall():
                            try:
                                self.verify(c,p)
                            except Exception:
                                self.app.logger.warning('Coin Aurum payment %s verification unavailable',p['id'])
                except Exception:
                    self.app.logger.exception('Coin Aurum verifier unavailable')
                time.sleep(60)
        threading.Thread(target=loop,daemon=True,name='coin-aurum-verifier').start()


def install_coin_aurum(app, ns):
    service = CoinAurum(app, ns)
    app.extensions['coin_aurum'] = service
    @app.before_request
    def start_coin_verifier():
        service.start()
