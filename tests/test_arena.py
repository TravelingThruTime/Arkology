"""Test the actual Arena routes in isolation with temporary databases."""
import ast
import io
import json
import math
import re
import datetime
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from flask import Flask,request,jsonify,send_from_directory

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from ark_security import hash_password,verify_password,payment_unavailable
from ark_media import media_folder

def arena_app(base):
    app=Flask(__name__);app.config['TESTING']=True
    ns=dict(app=app,__file__=str(Path(base)/'server.py'),BASE_DIR=str(base),os=os,json=json,math=math,sqlite3=sqlite3,_time=time,_secrets=secrets,request=request,jsonify=jsonify,send_from_directory=send_from_directory,hash_password=hash_password,verify_password=verify_password,payment_unavailable=payment_unavailable,media_folder=media_folder,_get_bch_rate=lambda:500.0,_delete_media_files=lambda *a,**k:None)
    tree=ast.parse((ROOT/'server.py').read_text(encoding='utf-8'))
    ns.update(re=re,datetime=datetime)
    nodes=[n for n in tree.body if (isinstance(n,ast.FunctionDef) and n.name.startswith(('arena_','_arena_'))) or (isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id.startswith('ARENA_') for t in n.targets))]
    exec(compile(ast.Module(body=nodes,type_ignores=[]),'server.py','exec'),ns)
    ns['_arena_init']()
    return app,ns

class ArenaTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.app,self.ns=arena_app(self.tmp.name);self.client=self.app.test_client()
        self.token=self.client.post('/arena/api/register',json=dict(username='owner',password='long-test-password',first='Test',last='Owner',city='City')).json['token']
        self.headers={'X-Token':self.token}
        self.eid=self.client.post('/arena/api/events',headers=self.headers,json=dict(city='City',venue='Test venue',date='2026-10-01',time='12:00')).json['id']

    def company(self):
        r=self.client.post(f'/arena/api/events/{self.eid}/companies',headers=self.headers,data={'name':'Test company','capital':'1000','revenue':'12000','images':(io.BytesIO(b'test-image'),'photo.png')})
        self.assertEqual(r.status_code,200)
        cid=r.json['id']
        self.assertEqual(self.client.post(f'/arena/api/companies/{cid}/decide',headers=self.headers,json={'approve':True}).status_code,200)
        return cid

    def test_event_company_and_clock_lifecycle(self):
        self.assertEqual(self.client.get('/arena/api/events').json[0]['venue'],'Test venue')
        cid=self.company();path=f'/arena/api/companies/{cid}/auction'
        self.assertEqual(self.client.post(path,headers=self.headers,json={'type':'bond'}).status_code,200)
        with patch.object(time,'time',return_value=1000):self.assertEqual(self.client.post(path+'/start',headers=self.headers).status_code,200)
        with patch.object(time,'time',return_value=1900):self.client.post(path+'/pause',headers=self.headers)
        with patch.object(time,'time',return_value=3700):self.client.post(path+'/end',headers=self.headers)
        detail=self.client.get(f'/arena/api/events/{self.eid}',headers=self.headers).json
        auction=detail['companies'][0]['auction']
        self.assertEqual(self.ns['_arena_ticks'](auction,5000),1)
        self.assertTrue(list((Path(self.tmp.name)/'Bulk Data'/'arena_media').glob('*.png')))
        # Delete now requires typing "delete" (guard against accidental wipes).
        self.assertEqual(self.client.delete(f'/arena/api/events/{self.eid}',headers=self.headers).status_code,400)
        self.assertEqual(self.client.delete(f'/arena/api/events/{self.eid}',headers=self.headers,json={'confirm':'delete'}).status_code,200)
        self.assertEqual(self.client.get(f'/arena/api/events/{self.eid}').status_code,404)

    def test_invalid_intervals_and_roles(self):
        cid=self.company();path=f'/arena/api/companies/{cid}/auction'
        for value in (0,-1):self.assertEqual(self.client.post(path,headers=self.headers,json={'type':'bond','intervalMin':value}).status_code,400)
        self.assertEqual(self.client.post(path,headers=self.headers,json={'type':'rbf','lotPct':10,'totalPct':5}).status_code,400)
        self.assertEqual(self.client.post('/arena/api/events',json={'venue':'No login'}).status_code,401)
        other=self.client.post('/arena/api/register',json=dict(username='other',password='long-test-password',first='Other',last='User',city='City')).json['token']
        self.assertEqual(self.client.put(f'/arena/api/events/{self.eid}',headers={'X-Token':other},json={'venue':'No'}).status_code,403)
        self.assertEqual(self.client.post(path,headers={'X-Token':other},json={'type':'bond'}).status_code,403)

    def test_legacy_media_preserved_in_bulk_data(self):
        legacy=Path(self.tmp.name)/'tribe_media';legacy.mkdir();(legacy/'cover.png').write_bytes(b'old')
        target=media_folder(self.tmp.name,'tribe_media')
        self.assertEqual((target/'cover.png').read_bytes(),b'old')
        (target/'cover.png').write_bytes(b'new');media_folder(self.tmp.name,'tribe_media')
        self.assertEqual((target/'cover.png').read_bytes(),b'new')

    def test_advertised_video_size_through_request_guard(self):
        from ark_security import install_security
        app,ns=arena_app(self.tmp.name)
        with patch.dict(os.environ,{'ARK_PUBLIC_ORIGIN':'https://localhost'}):
            install_security(app,ns)
            response=app.test_client().post(f'/arena/api/events/{self.eid}/companies',base_url='https://localhost',headers={**self.headers,'X-Ark-Request':'1'},data={'name':'Video company','video':(io.BytesIO(b'0'*(26*1024*1024)),'pitch.mp4')})
        self.assertEqual(response.status_code,200)

if __name__=='__main__':unittest.main()
