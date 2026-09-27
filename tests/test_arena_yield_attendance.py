import math
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
from test_arena import arena_app

class YieldAttendanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.app,self.ns=arena_app(self.tmp.name);self.client=self.app.test_client()
        with closing(sqlite3.connect(Path(self.tmp.name)/'arena.db')) as c:
            for uid,budget in ((1,10000),(2,20000),(3,0),(4,90000)):
                c.execute('INSERT INTO arena_users(id,username,salt,hash,invest_year) VALUES (?,?,?,?,?)',(uid,f'user{uid}','salt','test',budget))
                c.execute('INSERT INTO arena_sessions(token,user_id) VALUES (?,?)',(f'token{uid}',uid))
            c.execute("INSERT INTO arena_events(id,venue,owner_id) VALUES(1,'First event',1),(2,'Second event',4)")
            c.execute("INSERT INTO arena_companies(id,event_id,owner_id,name,revenue,status,paypal_handle) VALUES(1,1,2,'Company',5000000,'approved','test')")
            c.commit()
        self.owner={'X-Token':'token1'};self.company={'X-Token':'token2'}

    def attendance(self,user,event,status):
        return self.client.post(f'/arena/api/events/{event}/attendance',headers={'X-Token':f'token{user}'},json={'status':status})

    def test_attendance_totals_privacy_and_persistence(self):
        self.assertEqual(self.attendance(1,1,'attending').status_code,200)
        self.attendance(2,1,'attending');self.attendance(3,1,'attending');self.attendance(4,1,'hidden')
        self.attendance(1,1,'attending') # repeat does not count twice
        for headers in (self.owner,self.company):
            self.assertEqual(self.client.get('/arena/api/events/1',headers=headers).json['attendanceTotals'],dict(count=3,total=30000,average=10000))
        self.assertNotIn('attendanceTotals',self.client.get('/arena/api/events/1',headers={'X-Token':'token3'}).json)
        self.assertNotIn('attendanceTotals',self.client.get('/arena/api/events/1').json)
        listing=self.client.get('/arena/api/events',headers=self.owner).json
        self.assertEqual(listing[0]['id'],1)
        self.assertEqual(self.client.get('/arena/api/events',headers={'X-Token':'token4'}).json[1]['attendance'],'hidden')
        self.attendance(1,1,'hidden')
        totals=self.client.get('/arena/api/events/1',headers=self.company).json['attendanceTotals']
        self.assertEqual(totals,dict(count=2,total=20000,average=10000))
        app,_=arena_app(self.tmp.name)
        self.assertEqual(app.test_client().get('/arena/api/events',headers=self.owner).json[1]['attendance'],'hidden')
        self.assertEqual(self.client.get('/arena/api/events/2',headers={'X-Token':'token4'}).json['attendanceTotals'],dict(count=0,total=0,average=0))

    def test_attendance_validation(self):
        self.assertEqual(self.client.post('/arena/api/events/1/attendance',json={'status':'attending'}).status_code,401)
        self.assertEqual(self.attendance(1,999,'attending').status_code,404)
        self.assertEqual(self.attendance(1,1,'invalid').status_code,400)

    def test_yield_math_purchase_tick_and_auto_end(self):
        path='/arena/api/companies/1/auction'
        r=self.client.post(path,headers=self.company,json={'type':'rbf','yieldStart':3,'yieldStep':1,'yieldMax':5,'intervalMin':1})
        self.assertEqual(r.status_code,200,r.json)
        with patch.object(time,'time',return_value=1000):
            self.assertEqual(self.client.post(path+'/start',headers=self.company).status_code,200)
            self.assertEqual(self.client.post('/arena/api/companies/1/purchase',headers={'X-Token':'token3'},json={'method':'usd','usd':1000/0.03}).status_code,200)
            detail=self.client.get('/arena/api/events/1',headers=self.company).json['companies'][0]['auction']
            self.assertAlmostEqual(detail['cur'],33333.3333333333)
            self.assertAlmostEqual(detail['yield_pct'],3)
        with closing(self.ns['_arena_db']()) as c:
            purchase=c.execute('SELECT * FROM arena_purchases').fetchone()
            self.assertAlmostEqual(purchase['pct'],0.02)
            self.assertAlmostEqual(purchase['pct']/100*5000000,1000)
        with patch.object(time,'time',return_value=1060):
            a=self.client.get('/arena/api/events/1',headers=self.owner).json['companies'][0]['auction']
            self.assertAlmostEqual(a['yield_pct'],4);self.assertAlmostEqual(a['cur'],25000)
        with patch.object(time,'time',return_value=1120):
            with closing(self.ns['_arena_db']()) as c:self.assertEqual(self.ns['_arena_auto_end'](c),1)

    def test_legacy_prices_unchanged_and_invalid_yields_rejected(self):
        path='/arena/api/companies/1/auction'
        self.client.post(path,headers=self.company,json={'type':'rbf','start':40000,'step':1000,'lim':20000})
        with closing(self.ns['_arena_db']()) as c:
            a=c.execute('SELECT * FROM arena_auctions').fetchone()
            self.assertEqual(self.ns['_arena_cur'](a,2),38000)
        for data in ({'yieldStart':0},{'yieldStep':0},{'yieldStart':5,'yieldMax':3},{'yieldMax':float('inf')},{'yieldStep':'bad'}):
            self.assertEqual(self.client.post(path,headers=self.company,json={'type':'rbf',**data}).status_code,400)
        self.assertEqual(self.client.post(path,headers=self.company,json={'type':'rbf'}).status_code,200)
        a=self.client.get('/arena/api/events/1',headers=self.owner).json['companies'][0]['auction']
        self.assertEqual(a['yield_pct'],3)

if __name__=='__main__':unittest.main()
