"""Community-tax invoices, exact BCH matching, and atomic balance/receipt updates.

The invoice and its receipt live in residents.db so settling a payment and
reducing the resident's balance commit together, including under SQLite WAL.
"""
import datetime as dt
import json
import math
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from flask import Response, jsonify, request
from coin_aurum import chain_outputs, live_rate, norm_address


class TaxPayments:
    def __init__(self, app, ns):
        self.app, self.ns = app, ns
        self.chain, self.rate = chain_outputs, live_rate
        self.lock = threading.Lock()
        self.started = False
        app.add_url_rule('/taxes','taxes_page',self.page)
        app.add_url_rule('/api/tax-payment/prepare','tax_payment_prepare',self.prepare,methods=['POST'])
        app.add_url_rule('/api/tax-payment/status','tax_payment_status',self.status,methods=['POST'])

    def page(self):
        return Response((Path(self.ns['BASE_DIR'])/'templates'/'taxes.html').read_text(encoding='utf-8'),mimetype='text/html')

    def db(self):
        c = self.ns['_res_db']()
        if c is None:
            raise ValueError('The resident database must be available before tax payments can be prepared.')
        c.executescript('''CREATE TABLE IF NOT EXISTS community_tax_invoices (
            id INTEGER PRIMARY KEY, res_id INTEGER NOT NULL,
            principal REAL NOT NULL, fee REAL NOT NULL, usd REAL NOT NULL,
            address TEXT NOT NULL, sats INTEGER NOT NULL, rate REAL NOT NULL,
            created INTEGER NOT NULL, expires INTEGER NOT NULL, baseline TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','paid')),
            paid_at TEXT, txid TEXT, vout INTEGER, credited_principal REAL,
            unapplied_principal REAL, balance_after REAL,
            UNIQUE(address,sats), UNIQUE(txid,vout));
            CREATE INDEX IF NOT EXISTS tax_invoice_resident ON community_tax_invoices(res_id,status);
        ''')
        c.commit()
        return c

    def auth(self):
        r = self.ns['_tax_authenticated_resident']({})
        if not r:
            raise PermissionError('Your Citizen Portal session is unavailable. Return to the portal to sign in.')
        return r

    def respond(self, action):
        try:
            return jsonify(action(self.auth()))
        except PermissionError as exc:
            return jsonify(error=str(exc)),401
        except ValueError as exc:
            return jsonify(error=str(exc)),400
        except Exception:
            self.app.logger.exception('Community tax payment service unavailable')
            return jsonify(error='The BCH service or database is unavailable. No unverified payment was credited. Please try again.'),503

    @staticmethod
    def describe(invoice):
        d = dict(invoice)
        state = 'paid' if d['status']=='paid' else ('expired' if time.time()>=d['expires'] else 'pending')
        return dict(id=d['id'],status=state,principal=d['principal'],late_fee=d['fee'],amount_usd=d['usd'],
                    bch_rate=d['rate'],sats=d['sats'],amount_bch=d['sats']/1e8,
                    matching_adjustment_usd=round((d['sats']/1e8*d['rate'])-d['usd'],8),
                    address='bitcoincash:'+d['address'],created=d['created'],expires=d['expires'],
                    uri=f"bitcoincash:{d['address']}?amount={d['sats']/1e8:.8f}" if state=='pending' else None,
                    paid_at=d['paid_at'],txid=d['txid'],receipt_id=f"TAX-{d['id']:08d}" if state=='paid' else None,
                    unapplied_principal=d['unapplied_principal'],balance_after=d['balance_after'])

    def verify(self, c, invoice, outputs):
        if invoice['status']=='paid':
            return True,False
        old_outputs = set(json.loads(invoice['baseline']))
        waiting = False
        for out in outputs:
            if (out['sats']!=invoice['sats'] or
                not invoice['created']<=out['timestamp']<=invoice['expires'] or
                f"{out['txid']}:{out['vout']}" in old_outputs):
                continue
            if not out['confirmed']:
                waiting = True
                continue
            if not re.fullmatch('[0-9a-fA-F]{64}',str(out['txid'])):
                continue
            # Legacy tax receipts cannot also pay a new invoice.
            legacy = Path(self.ns['TAX_PAYMENTS_DB'])
            if legacy.exists():
                with closing(sqlite3.connect(str(legacy))) as lc:
                    if lc.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='payment_history'").fetchone():
                        if lc.execute('SELECT 1 FROM payment_history WHERE txhash=?',(out['txid'],)).fetchone():
                            continue
            c.execute('BEGIN IMMEDIATE')
            try:
                fresh=c.execute('SELECT * FROM community_tax_invoices WHERE id=?',(invoice['id'],)).fetchone()
                if fresh['status']=='paid':
                    c.rollback();return True,False
                if c.execute('SELECT 1 FROM community_tax_invoices WHERE txid=? AND vout=?',(out['txid'],out['vout'])).fetchone():
                    c.rollback();continue
                resident=c.execute('SELECT taxes_owed FROM residents WHERE res_num=?',(invoice['res_id'],)).fetchone()
                if resident is None:
                    raise ValueError('The resident record no longer exists.')
                current=max(0,round(float(resident[0] or 0),2))
                applied=min(current,invoice['principal'])
                remaining=round(current-applied,2)
                unapplied=round(invoice['principal']-applied,2)
                stamp=dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
                c.execute('UPDATE residents SET taxes_owed=?,last_paid=? WHERE res_num=?',(remaining,stamp[:10],invoice['res_id']))
                c.execute("""UPDATE community_tax_invoices SET status='paid',paid_at=?,txid=?,vout=?,
                    credited_principal=?,unapplied_principal=?,balance_after=? WHERE id=?""",
                    (stamp,out['txid'],out['vout'],applied,unapplied,remaining,invoice['id']))
                c.commit()
                return True,False
            except Exception:
                c.rollback()
                raise
        return False,waiting

    def check_resident(self,c,rid):
        waiting=False;by_address={}
        for inv in c.execute("SELECT * FROM community_tax_invoices WHERE res_id=? AND status='pending' ORDER BY id",(rid,)).fetchall():
            if inv['address'] not in by_address:
                by_address[inv['address']]=self.chain(inv['address'])
            _,w=self.verify(c,inv,by_address[inv['address']]);waiting=waiting or w
        return waiting

    def prepare(self):
        def run(resident):
            rid=int(resident['res_num'])
            with closing(self.db()) as c:
                waiting=self.check_resident(c,rid)
                existing=c.execute("SELECT * FROM community_tax_invoices WHERE res_id=? AND status='pending' ORDER BY id DESC LIMIT 1",(rid,)).fetchone()
                if existing and existing['expires']>time.time():
                    return dict(invoice=self.describe(existing),awaiting_confirmation=waiting)
                if waiting:
                    raise ValueError('A matching payment is waiting for blockchain confirmation. Do not pay again; use Check Payment.')
                r=c.execute('SELECT * FROM residents WHERE res_num=?',(rid,)).fetchone()
                if r is None:raise ValueError('Resident not found.')
                s=self.ns['_resident_tax_summary'](dict(r))
                if s['principal']<=0:
                    return dict(invoice=None,message='No outstanding taxes.')
                principal,fee,total=s['principal'],s['late_fee'],s['total_due']
                if any(not math.isfinite(v) or v<0 for v in (principal,fee,total)):
                    raise ValueError('The recorded tax balance is invalid.')
                address=norm_address(self.ns['BCH_SYSTEM_ADDRESS'])
                if not re.fullmatch('[qp][a-z0-9]{41}',address):
                    raise ValueError('The community tax wallet is not configured correctly.')
                outputs=self.chain(address)
                rate=float(self.rate())
                if not math.isfinite(rate) or rate<=0:raise ValueError('A current BCH exchange rate is unavailable.')
                base=round(total/rate*1e8)
                if base<546:raise ValueError('The tax balance is too small for a standard BCH payment.')
                baseline=json.dumps([f"{o['txid']}:{o['vout']}" for o in outputs])
                now=int(time.time())
                c.execute('BEGIN IMMEDIATE')
                try:
                    newer=c.execute("SELECT * FROM community_tax_invoices WHERE res_id=? AND status='pending' AND expires>? ORDER BY id DESC LIMIT 1",(rid,now)).fetchone()
                    if newer:
                        c.rollback();return dict(invoice=self.describe(newer))
                    current=c.execute('SELECT * FROM residents WHERE res_num=?',(rid,)).fetchone()
                    current_summary=self.ns['_resident_tax_summary'](dict(current))
                    if current_summary['principal']!=principal or current_summary['late_fee']!=fee:
                        raise ValueError('Your balance changed while preparing payment. Please refresh and try again.')
                    for _ in range(10000):
                        sats=base+1+secrets.randbelow(9999)
                        if not c.execute('SELECT 1 FROM community_tax_invoices WHERE address=? AND sats=?',(address,sats)).fetchone():break
                    else:raise ValueError('Unable to allocate a unique payment amount. Please try again.')
                    iid=c.execute('''INSERT INTO community_tax_invoices(res_id,principal,fee,usd,address,sats,rate,created,expires,baseline)
                        VALUES(?,?,?,?,?,?,?,?,?,?)''',(rid,principal,fee,total,address,sats,rate,now,now+86400,baseline)).lastrowid
                    c.commit()
                    return dict(invoice=self.describe(c.execute('SELECT * FROM community_tax_invoices WHERE id=?',(iid,)).fetchone()))
                except Exception:
                    c.rollback();raise
        return self.respond(run)

    def status(self):
        def run(resident):
            rid=int(resident['res_num']);data=request.get_json(silent=True) or {}
            with closing(self.db()) as c:
                if data.get('invoiceId') is not None:
                    inv=c.execute('SELECT * FROM community_tax_invoices WHERE id=? AND res_id=?',(int(data['invoiceId']),rid)).fetchone()
                    if inv is None:raise ValueError('Payment request not found.')
                else:
                    inv=c.execute('SELECT * FROM community_tax_invoices WHERE res_id=? ORDER BY id DESC LIMIT 1',(rid,)).fetchone()
                if inv is None:return dict(invoice=None)
                waiting=False
                if inv['status']!='paid':
                    _,waiting=self.verify(c,inv,self.chain(inv['address']))
                inv=c.execute('SELECT * FROM community_tax_invoices WHERE id=?',(inv['id'],)).fetchone()
                return dict(invoice=self.describe(inv),awaiting_confirmation=waiting)
        return self.respond(run)

    def receipts(self,rid):
        with closing(self.db()) as c:
            rows=c.execute("SELECT * FROM community_tax_invoices WHERE res_id=? AND status='paid' ORDER BY id DESC",(rid,)).fetchall()
        result=[]
        for r in rows:
            note=f"Confirmed exact BCH amount. Principal credited: ${r['credited_principal']:.2f}; late fee: ${r['fee']:.2f}."
            if r['unapplied_principal']:
                note+=f" Balance changed before payment: ${r['unapplied_principal']:.2f} requires administrator reconciliation; not applied twice."
            note+=f" Satoshi matching adjustment: ${(r['sats']/1e8*r['rate']-r['usd']):.8f}."
            result.append(dict(id='TAX-'+str(r['id']),res_id=rid,paid_at=r['paid_at'],
                amount_usd=round(r['sats']/1e8*r['rate'],2),amount_bch=r['sats']/1e8,txhash=r['txid'],
                is_project=0,project_id=None,receipt_id=f"TAX-{r['id']:08d}",notes=note))
        return result

    def start(self):
        with self.lock:
            if self.started:return
            self.started=True
        def loop():
            while True:
                try:
                    with closing(self.db()) as c:
                        by_address={}
                        for inv in c.execute("SELECT * FROM community_tax_invoices WHERE status='pending'").fetchall():
                            try:
                                if inv['address'] not in by_address:by_address[inv['address']]=self.chain(inv['address'])
                                self.verify(c,inv,by_address[inv['address']])
                            except Exception:self.app.logger.warning('Tax invoice %s verification unavailable',inv['id'])
                except Exception:self.app.logger.warning('Tax payment watcher unavailable')
                time.sleep(60)
        threading.Thread(target=loop,name='community-tax-verifier',daemon=True).start()


def install_tax_payments(app,ns):
    service=TaxPayments(app,ns)
    app.extensions['tax_payments']=service
    @app.before_request
    def start_tax_payment_watcher():
        service.start()
