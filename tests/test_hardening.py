"""Regression tests with synthetic data, isolated copies, and network disabled."""
import concurrent.futures
from contextlib import closing
import datetime
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ark_security import SESSION_MARKER, hash_password, verify_password, wrap_legacy_hash
from upgrade_password_storage import migrate


class PasswordTests(unittest.TestCase):
    def test_new_hashes_are_salted_and_check_password(self):
        one, two = hash_password('a long test password'), hash_password('a long test password')
        self.assertNotEqual(one, two)
        self.assertTrue(verify_password(one, 'a long test password'))
        self.assertFalse(verify_password(one, 'wrong'))
        self.assertFalse(verify_password(one, SESSION_MARKER))

    def test_fast_hashes_rejected_until_wrapped(self):
        digest = hashlib.sha256(b'a long test password').hexdigest()
        self.assertFalse(verify_password(digest, 'a long test password'))
        self.assertTrue(verify_password(wrap_legacy_hash(digest), 'a long test password'))

    def test_offline_migration_is_repeatable_and_preserves_mirrors(self):
        import openpyxl
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = hashlib.sha256(b'old test password').hexdigest()
            with closing(sqlite3.connect(root/'residents.db')) as conn:
                conn.execute('CREATE TABLE residents (res_num INTEGER,password TEXT)')
                conn.execute('INSERT INTO residents VALUES (42,?)',(old,))
                conn.commit()
            wb = openpyxl.Workbook(); wb.active.title='Res'
            wb.active.append(['row','resident','password'])
            wb.active.append([1,42,old]); wb.save(root/'Ark_Database_v6-1.xlsx'); wb.close()
            self.assertEqual(migrate(root),2)
            self.assertEqual(migrate(root,True),2)
            self.assertEqual(migrate(root,True),0)
            with closing(sqlite3.connect(root/'residents.db')) as conn:
                value=conn.execute('SELECT password FROM residents').fetchone()[0]
            wb=openpyxl.load_workbook(root/'Ark_Database_v6-1.xlsx')
            self.assertEqual(value,wb['Res']['C2'].value); wb.close()
            self.assertTrue(verify_password(value,'old test password'))


class ApplicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory()
        cls.root=Path(cls.tmp.name)/'app'
        shutil.copytree(ROOT,cls.root,ignore=shutil.ignore_patterns('__pycache__','*.db','*.xlsx','*.bak','tests'))
        cls.network=patch.object(socket,'create_connection',side_effect=AssertionError('Network prohibited in tests'))
        cls.network.start()
        cls.connect=patch.object(socket.socket,'connect',side_effect=AssertionError('Network prohibited in tests'))
        cls.connect.start()
        cls.env=patch.dict(os.environ,{'ARK_PUBLIC_ORIGIN':'https://localhost','ARK_ADMIN_PASSWORD':'synthetic-administrator-password'})
        cls.env.start()
        spec=importlib.util.spec_from_file_location('ark_test_server',cls.root/'server.py')
        cls.server=importlib.util.module_from_spec(spec)
        sys.modules[spec.name]=cls.server
        spec.loader.exec_module(cls.server)
        cls.server.app.config.update(TESTING=True)
        cls.pw=hash_password('synthetic resident password')

    @classmethod
    def tearDownClass(cls):
        sqlite3.connect=cls.server._sqlite3_connect_orig
        cls.env.stop(); cls.connect.stop(); cls.network.stop(); cls.tmp.cleanup()

    def setUp(self):
        self.records={42:dict(res_num=42,password=self.pw,alive=1,immigration_approved=1,
                             year_born=datetime.date.today().year-30,first_name='Test',last_name='Resident')}
        self.records[43]=dict(self.records[42],res_num=43)
        self.lookup=patch.object(self.server,'_get_resident',side_effect=lambda rid:self.records.get(int(rid)))
        self.lookup.start()
        self.weight=patch.object(self.server,'_get_vote_weight',return_value=3); self.weight.start()
        self.client=self.server.app.test_client()
        with self.server.app.extensions['ark_security'].connect() as conn:
            conn.execute('DELETE FROM limits'); conn.execute('DELETE FROM sessions')
        conn=self.server.get_election_db()
        for table in ['votes','alliance_votes','voter_sessions','resident_ballots','resident_demo_votes','candidates','election_charities','proposals']:
            conn.execute('DELETE FROM '+table)
        conn.execute("INSERT INTO candidates(id,name,platform,active) VALUES(1,'Candidate','Platform',1)")
        conn.execute("INSERT INTO election_charities(id,name,description,active) VALUES(1,'Charity','Description',1)")
        conn.execute("INSERT INTO proposals(id,title,type,description,options,active) VALUES(1,'Alliance','alliance','Description','[\"A\",\"B\"]',1)")
        conn.execute("INSERT INTO proposals(id,title,type,description,active) VALUES(2,'Policy','tax','Description',1)")
        for key in ('hexarchy_open','charity_open','democracy_open'):
            conn.execute('UPDATE election_state SET value=? WHERE key=?',('1',key))
        conn.commit(); conn.close()

    def tearDown(self):
        self.lookup.stop(); self.weight.stop()

    def post(self,path,data=None,client=None,headers=None):
        return (client or self.client).post(path,json=data or {},base_url='https://localhost',
                    headers={'X-Ark-Request':'1',**(headers or {})})

    def login(self,client=None):
        response=self.post('/verify-password',dict(residentId=42,password='synthetic resident password'),client)
        self.assertEqual(response.status_code,200,response.get_data(as_text=True))
        return response

    def ballot(self,kind='hexarchy',**changes):
        data=dict(resident_id=42,session_id='ignored-browser-id',ratings={'1':8})
        if kind=='charity': data['votes']={'1':8}
        if kind=='alliance': data.update(proposal_id=1,ratings={'A':8})
        if kind=='democracy': data.update(proposal_id=2,choice='yes')
        data.update(changes)
        return self.post('/api/vote/'+kind,data)

    def test_cookie_is_protected_and_not_a_plain_password(self):
        response=self.login()
        cookie=response.headers['Set-Cookie']
        for flag in ('Secure','HttpOnly','SameSite=Strict'): self.assertIn(flag,cookie)
        self.assertNotIn('synthetic resident password',cookie)

    def test_anonymous_ballots_rejected(self):
        for kind in ('hexarchy','charity','democracy','alliance'):
            with self.subTest(kind=kind): self.assertEqual(self.ballot(kind).status_code,401)

    def test_each_authorized_ballot_works_once(self):
        self.login()
        for kind in ('hexarchy','charity','democracy','alliance'):
            with self.subTest(kind=kind):
                self.assertEqual(self.ballot(kind).status_code,200)
                self.assertEqual(self.ballot(kind,session_id='different-browser-id').status_code,409)

    def test_session_cannot_vote_as_another_resident(self):
        self.login()
        self.assertEqual(self.ballot(resident_id=43).status_code,401)

    def test_eligibility_rechecked_at_write(self):
        self.login()
        for changes in [dict(alive=0),dict(immigration_approved=0),dict(year_born=datetime.date.today().year-19),dict(year_born=datetime.date.today().year-71)]:
            old=self.records[42].copy(); self.records[42].update(changes)
            self.assertIn(self.ballot().status_code,(401,403)); self.records[42]=old

    def test_invalid_targets_choices_and_scores_rejected(self):
        self.login()
        self.assertEqual(self.ballot(ratings={'999':8}).status_code,400)
        self.assertEqual(self.ballot(ratings={'1':-1}).status_code,400)
        self.assertEqual(self.ballot(ratings={'1':float('nan')}).status_code,400)
        self.assertEqual(self.ballot('alliance',ratings={'Unknown':3}).status_code,400)
        self.assertEqual(self.ballot('democracy',choice='invalid').status_code,400)
        self.assertEqual(self.ballot().status_code,200)  # rejected writes never consume eligibility

    def test_closed_election_rejected(self):
        self.login()
        conn=self.server.get_election_db();conn.execute("UPDATE election_state SET value='0' WHERE key='hexarchy_open'");conn.commit();conn.close()
        self.assertEqual(self.ballot().status_code,409)

    def test_logout_expiry_and_password_changes_revoke_access(self):
        self.login(); self.post('/api/security/logout')
        self.assertEqual(self.ballot().status_code,401)
        self.login()
        with self.server.app.extensions['ark_security'].connect() as conn: conn.execute('UPDATE sessions SET expires=0')
        self.assertEqual(self.ballot().status_code,401)
        self.login(); self.records[42]['password']=hash_password('changed password')
        self.assertEqual(self.ballot().status_code,401)

    def test_simultaneous_ballots_have_one_winner(self):
        self.login()
        token=self.client.get_cookie('ark_session').value
        def submit(_):
            client=self.server.app.test_client();client.set_cookie('ark_session',token,domain='localhost')
            return self.post('/api/vote/hexarchy',dict(resident_id=42,ratings={'1':9}),client).status_code
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit,range(2))),[200,409])

    def test_known_payment_paths_fail_closed_without_changes(self):
        # These SETTLEMENT paths must stay closed (no crediting without real payment).
        # NOTE: /arena/api/companies/<id>/purchase was intentionally re-enabled to
        # ISSUE payment intents (BTC/BCH URIs, PayPal links). It never credits a
        # position on its own — BTC confirms via the on-chain verifier; BCH/USD
        # record as 'unverified'. It is covered by test_arena_purchase_intent below.
        paths=['/confirm-payment','/verify-bch-payment','/api/bonds/purchase',
               '/api/projects/init-payment','/api/projects/verify-payment','/api/coin/confirm-trade',
               '/api/series/purchase','/api/series/confirm-purchase','/api/series/payout/start',
               '/api/series/payout/confirm-items','/api/syndication/record-payment']
        for path in paths:
            with self.subTest(path=path):
                response=self.post(path,dict(itemIds=[1],corpId=7,txhash='not-payment-proof'))
                self.assertEqual(response.status_code,503)
                self.assertFalse(response.json['verified'])

    def test_arena_purchase_intent_requires_auth_and_never_auto_credits(self):
        # Without a signed-in arena user, the purchase-intent endpoint must refuse.
        r = self.post('/arena/api/companies/1/purchase', dict(method='btc', usd=500))
        self.assertIn(r.status_code, (401, 400, 404))
        # It must not report a confirmed/verified position from the request alone.
        body = r.get_json() or {}
        self.assertNotEqual(body.get('status'), 'confirmed')
        self.assertFalse(body.get('verified', False))

    def test_legacy_mutations_retired(self):
        for path in ('/api/admin/election/set','/api/election/vote'):
            self.assertEqual(self.post(path).status_code,410)

    def test_csrf_host_and_query_credentials_rejected(self):
        self.assertEqual(self.client.post('/verify-password',json={},base_url='https://localhost').status_code,403)
        self.assertEqual(self.post('/verify-password',headers={'Origin':'https://untrusted.example'}).status_code,403)
        self.assertEqual(self.client.get('/',base_url='https://untrusted.example').status_code,400)
        self.assertEqual(self.client.get('/api/admin/export-databases?password=secret',base_url='https://localhost').status_code,400)

    def test_music_requires_administrator(self):
        self.assertEqual(self.post('/api/music/delete',dict(filename='test.mp3')).status_code,403)
        self.login()
        self.assertEqual(self.post('/api/music/delete',dict(filename='test.mp3')).status_code,403)

    def test_map_urls_rejected_before_storage(self):
        self.assertEqual(self.post('/api/ark/update',dict(website='javascript:invalid')).status_code,400)

    def test_new_password_minimum_and_legacy_export(self):
        self.assertEqual(self.post('/register',dict(password='short')).status_code,400)
        self.assertEqual(self.client.get('/api/admin/export-databases',base_url='https://localhost').status_code,401)

    def test_email_login_with_sqlite_without_workbook(self):
        conn=sqlite3.connect(':memory:')
        conn.execute('CREATE TABLE residents(res_num INTEGER,email TEXT)')
        conn.execute("INSERT INTO residents VALUES (42,'resident@example.test')")
        conn.commit()
        with patch.object(self.server,'_res_db',return_value=conn):
            response=self.post('/login-by-email',dict(email='resident@example.test',password='synthetic resident password'))
        self.assertEqual(response.status_code,200)
        self.assertEqual(self.ballot().status_code,200)

    def test_login_throttling_shared_across_endpoints(self):
        # Counter fixtures avoid spending seconds deliberately hashing incorrect passwords.
        store=self.server.app.extensions['ark_security']
        for _ in range(30): store.allow('resident:42',30)
        for path in ('/verify-password','/verify-pin'):
            response=self.post(path,dict(residentId=42,password='wrong'))
            self.assertEqual(response.status_code,429)

    def test_html_and_status_available(self):
        for path in ('/','/citizen-portal','/ark-map','/static/ark-security.js'):
            response=self.client.get(path,base_url='https://localhost')
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.headers['Cache-Control'],'no-store')
        self.assertEqual(self.client.get('/api/security/status',base_url='https://localhost').json['payments'],'paused')


if __name__=='__main__':
    unittest.main(verbosity=2)
