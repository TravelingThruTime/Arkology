"""Private Tribal Treaty workspaces and durable, automatically resolved elections."""
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
import datetime as dt
import io
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import urlsplit, parse_qs
import uuid

from flask import Blueprint, abort, g, jsonify, request, send_file
from ark_security import SESSION_MARKER

ROLES = {'chief':'Tribe Chief','tribe_mother':'Tribe Mother','mystic':'Mystic',
         'healer':'Healer','treasurer':'Treasurer','chef':'Chef','teacher':'Teacher',
         'inventory_manager':'Inventory Manager','event_planner':'Event Planner'}
WEEK = 3 * 24 * 3600


class TribeError(Exception):
    def __init__(self, message, status=400):
        self.message, self.status = message, status


def text(value, maximum, required=False):
    if not isinstance(value, str): raise TribeError('Text is required.')
    value = value.strip()
    if len(value)>maximum or (required and not value):
        raise TribeError(f'Use {"1–" if required else "at most "}{maximum} characters.')
    return value


def resnum(value):
    if isinstance(value,bool) or not re.fullmatch(r'[1-9][0-9]{0,11}',str(value)):
        raise TribeError('Enter a valid resident number.')
    return int(value)


def youtube_id(value):
    try:
        url=urlsplit(value.strip()); host=(url.hostname or '').lower()
        if url.scheme not in ('https','http') or url.username or url.password: raise ValueError()
        if host in ('youtu.be','www.youtu.be'): ident=url.path.strip('/')
        elif host in ('youtube.com','www.youtube.com','m.youtube.com','youtube-nocookie.com','www.youtube-nocookie.com'):
            if url.path=='/watch': ident=parse_qs(url.query).get('v',[''])[0]
            elif url.path.startswith(('/embed/','/shorts/','/live/')): ident=url.path.split('/')[2]
            else: raise ValueError()
        else: raise ValueError()
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}',ident): raise ValueError()
        return ident
    except (ValueError,AttributeError,IndexError): raise TribeError('Enter a valid YouTube video URL.')


def normalized_sex(person):
    value=str(person.get('sex') or '').strip().casefold()
    return 'female' if value in ('w','f','female','woman') else 'male' if value in ('m','male','man') else ''


class TribeService:
    def __init__(self, base, resident, active, now=time.time):
        self.base=Path(base); self.path=self.base/'tribes.db'
        from ark_media import media_folder
        self.media=media_folder(self.base,'tribe_media')
        self.resident=resident; self.active=active; self.now=now; self.stop=threading.Event(); self.worker=None
        with self.db(True) as c:
            c.executescript('''
              CREATE TABLE IF NOT EXISTS tribes(id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT 'Unnamed Tribe', address TEXT NOT NULL,
                cover_filename TEXT NOT NULL DEFAULT '', creator INTEGER NOT NULL, mode TEXT NOT NULL DEFAULT 'proxy', created REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS members(tribe INTEGER REFERENCES tribes(id),res INTEGER,
                salary INTEGER NOT NULL DEFAULT 0, preference TEXT NOT NULL DEFAULT 'proxy',PRIMARY KEY(tribe,res));
              CREATE TABLE IF NOT EXISTS roles(tribe INTEGER REFERENCES tribes(id),role TEXT,res INTEGER,
                slogan TEXT NOT NULL DEFAULT '',description TEXT NOT NULL DEFAULT '',PRIMARY KEY(tribe,role));
              CREATE TABLE IF NOT EXISTS ratings(tribe INTEGER,role TEXT,res INTEGER,score INTEGER NOT NULL,
                PRIMARY KEY(tribe,role,res));
              CREATE TABLE IF NOT EXISTS comments(id INTEGER PRIMARY KEY,tribe INTEGER,role TEXT,res INTEGER,
                month TEXT NOT NULL,body TEXT NOT NULL,created REAL NOT NULL);
              CREATE INDEX IF NOT EXISTS comments_quota ON comments(tribe,role,res,month);
              CREATE TABLE IF NOT EXISTS media(id TEXT PRIMARY KEY,tribe INTEGER,role TEXT,kind TEXT,slot INTEGER,
                filename TEXT NOT NULL,UNIQUE(tribe,role,kind,slot));
              CREATE TABLE IF NOT EXISTS meetings(id INTEGER PRIMARY KEY,tribe INTEGER,title TEXT,description TEXT,
                date REAL NOT NULL,video TEXT NOT NULL DEFAULT '');
              CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,tribe INTEGER,title TEXT,description TEXT,
                date REAL NOT NULL,ends REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS requests(tribe INTEGER,res INTEGER,PRIMARY KEY(tribe,res));
              CREATE TABLE IF NOT EXISTS invitations(tribe INTEGER,res INTEGER,PRIMARY KEY(tribe,res));
              CREATE TABLE IF NOT EXISTS tribe_dues(tribe INTEGER PRIMARY KEY,amount INTEGER NOT NULL DEFAULT 0);
              CREATE TABLE IF NOT EXISTS dues(tribe INTEGER,res INTEGER,month TEXT NOT NULL,paid REAL NOT NULL,PRIMARY KEY(tribe,res,month));
              CREATE TABLE IF NOT EXISTS kick_elections(id INTEGER PRIMARY KEY,tribe INTEGER,target INTEGER,opened REAL,closes REAL,status TEXT DEFAULT 'open');
              CREATE TABLE IF NOT EXISTS kick_ballots(election INTEGER,res INTEGER,PRIMARY KEY(election,res));
              CREATE TABLE IF NOT EXISTS elections(id INTEGER PRIMARY KEY,tribe INTEGER,mode TEXT NOT NULL,
                opened REAL NOT NULL,closes REAL NOT NULL,status TEXT NOT NULL DEFAULT 'open',
                electorate TEXT NOT NULL,result TEXT NOT NULL DEFAULT '{}');
              CREATE UNIQUE INDEX IF NOT EXISTS one_open_election ON elections(tribe) WHERE status='open';
              CREATE TABLE IF NOT EXISTS ballots(election INTEGER,res INTEGER,candidate INTEGER,
                PRIMARY KEY(election,res));
              CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,tribe INTEGER,res INTEGER,
                action TEXT NOT NULL,detail TEXT NOT NULL,created REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS additional_roles(tribe INTEGER,role TEXT,res INTEGER,
                PRIMARY KEY(tribe,role,res));
            ''')
            for statement in ("ALTER TABLE tribes ADD COLUMN name TEXT NOT NULL DEFAULT 'Unnamed Tribe'", "ALTER TABLE tribes ADD COLUMN cover_filename TEXT NOT NULL DEFAULT ''"):
                try: c.execute(statement)
                except sqlite3.OperationalError as exc:
                    if 'duplicate column name' not in str(exc).lower(): raise

    @contextmanager
    def db(self, write=False):
        c=sqlite3.connect(self.path,timeout=20); c.row_factory=sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON')
        if write: c.execute('BEGIN IMMEDIATE')
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback(); raise
        finally: c.close()

    def member(self,c,tid,rid):
        row=c.execute('SELECT * FROM members WHERE tribe=? AND res=?',(tid,rid)).fetchone()
        if not row: raise TribeError('Tribe not found or you are not a member.',404)
        return row

    def require_role(self,c,tid,rid,*roles):
        self.member(c,tid,rid)
        held={r[0] for r in c.execute('SELECT role FROM roles WHERE tribe=? AND res=? UNION SELECT role FROM additional_roles WHERE tribe=? AND res=?',(tid,rid,tid,rid))}
        if not held.intersection(roles): raise TribeError('Your tribe role does not permit this change.',403)

    def person(self,rid):
        r=self.resident(rid)
        return {'res':rid,'name':f"{r.get('first_name','')} {r.get('last_name','')}".strip() or f'Res #{rid}'} if r else {'res':rid,'name':f'Res #{rid}'}

    def valid_person(self,rid):
        r=self.resident(rid)
        if not r or not self.active(r.get('alive')): raise TribeError(f'Res #{rid} is not an active resident.')
        return r

    def audit(self,c,tid,rid,action,detail):
        c.execute('INSERT INTO audit(tribe,res,action,detail,created) VALUES (?,?,?,?,?)',
                  (tid,rid,action,json.dumps(detail),self.now()))

    def _jpg(self, raw):
        if not raw: raise TribeError('Choose a cover JPG or PNG.')
        try:
            # Validate by signature first so covers still work when the optional
            # Pillow package is absent on a small deployment.
            is_jpeg=raw[:2]==b'\xff\xd8' and raw[-2:]==b'\xff\xd9'
            is_png=raw.startswith(b'\x89PNG\r\n\x1a\n')
            if not (is_jpeg or is_png) or len(raw)>25*1024*1024: raise ValueError()
            try:
                from PIL import Image
                with Image.open(io.BytesIO(raw)) as im:
                    if im.format not in ('JPEG','PNG') or im.width*im.height>25000000: raise ValueError()
                    im.load()
            except ImportError:
                pass
            return raw
        except Exception: raise TribeError('Upload a valid JPG or PNG image, no larger than 25 megapixels.')

    def create(self,rid,data,cover=None):
        ids=data.get('members')
        if not isinstance(ids,list) or not 2<=len(ids)<=1000: raise TribeError('Add between 2 and 1000 residents.')
        ids=[resnum(x) for x in ids]
        if len(set(ids))!=len(ids): raise TribeError('Each resident number must be unique.')
        if rid not in ids: ids.insert(0,rid)
        for member in ids: self.valid_person(member)
        name=text(data.get('name','Unnamed Tribe'),120,True)
        address=text(data.get('address',''),240,True)
        cover_raw=self._jpg(cover) if cover is not None else None
        with self.db(True) as c:
            tid=c.execute('INSERT INTO tribes(name,address,creator,created) VALUES (?,?,?,?)',(name,address,rid,self.now())).lastrowid
            if cover_raw:
                filename=uuid.uuid4().hex+'.jpg'; (self.media/filename).write_bytes(cover_raw)
                c.execute('UPDATE tribes SET cover_filename=? WHERE id=?',(filename,tid))
            c.executemany('INSERT INTO members(tribe,res) VALUES (?,?)',[(tid,r) for r in ids])
            if data.get('invite_only'):
                c.executemany('INSERT INTO invitations(tribe,res) VALUES (?,?)',[(tid,r) for r in ids if r!=rid])
            c.executemany('INSERT INTO roles(tribe,role,res) VALUES (?,?,?)',[(tid,k,rid if k=='chief' else None) for k in ROLES])
            self.audit(c,tid,rid,'create',{'members':ids,'name':name,'cover':bool(cover_raw)})
        return {'id':tid}

    def edit(self,tid,rid,data,cover=None):
        with self.db(True) as c:
            self.require_role(c,tid,rid,'chief')
            row=c.execute('SELECT * FROM tribes WHERE id=?',(tid,)).fetchone()
            name=text(data.get('name',''),120,True); address=text(data.get('address',''),240,True)
            raw=self._jpg(cover) if cover is not None else None
            filename=row['cover_filename'] or ''
            if raw:
                filename=uuid.uuid4().hex+'.jpg'; (self.media/filename).write_bytes(raw)
            c.execute('UPDATE tribes SET name=?,address=?,cover_filename=? WHERE id=?',(name,address,filename,tid))
            self.audit(c,tid,rid,'edit',{'name':name,'cover_changed':bool(raw)})
        if raw and row['cover_filename']: (self.media/row['cover_filename']).unlink(missing_ok=True)
        return {'ok':True}

    def listing(self,rid):
        self.resolve_due()
        with self.db() as c:
            rows=c.execute('SELECT t.* FROM tribes t JOIN members m ON m.tribe=t.id LEFT JOIN invitations i ON i.tribe=t.id AND i.res=? WHERE m.res=? AND i.res IS NULL ORDER BY t.created DESC,t.id DESC',(rid,rid)).fetchall()
            invites=[{'id':r['id'],'name':r['name'],'address':r['address'],'cover':f"/api/tribes/{r['id']}/cover" if r['cover_filename'] else ''} for r in c.execute('SELECT t.* FROM tribes t JOIN invitations i ON i.tribe=t.id WHERE i.res=? ORDER BY t.created DESC',(rid,))]
            return [{'id':r['id'],'name':r['name'],'address':r['address'],'cover':f"/api/tribes/{r['id']}/cover" if r['cover_filename'] else '','created':r['created'],
                     'members':c.execute('SELECT count(*) FROM members WHERE tribe=?',(r['id'],)).fetchone()[0],
                     'chief':self.person(ch[0]) if (ch:=c.execute("SELECT res FROM roles WHERE tribe=? AND role='chief'",(r['id'],)).fetchone()) and ch[0] else None} for r in rows]

    def invitations(self,rid):
        with self.db() as c:
            return [{'id':r['id'],'name':r['name'],'address':r['address'],'cover':f"/api/tribes/{r['id']}/cover" if r['cover_filename'] else ''} for r in c.execute('SELECT t.* FROM tribes t JOIN invitations i ON i.tribe=t.id WHERE i.res=? ORDER BY t.created DESC',(rid,))]

    def invitation(self,tid,rid,accept):
        with self.db(True) as c:
            if not c.execute('SELECT 1 FROM invitations WHERE tribe=? AND res=?',(tid,rid)).fetchone(): raise TribeError('Invitation not found.',404)
            c.execute('DELETE FROM invitations WHERE tribe=? AND res=?',(tid,rid))
            if accept:
                # Accepting must actually add the resident to the tribe. (Previously
                # the invite was only deleted, so the person vanished from invites
                # but never appeared as a member and couldn't be assigned roles.)
                c.execute('INSERT OR IGNORE INTO members(tribe,res) VALUES (?,?)',(tid,rid))
            self.audit(c,tid,rid,'invitation_'+('accepted' if accept else 'declined'),{})
        return {'ok':True}

    def invite(self,tid,rid,data):
        target=resnum(data.get('res'))
        with self.db(True) as c:
            self.require_role(c,tid,rid,'chief'); self.valid_person(target)
            if c.execute('SELECT 1 FROM members WHERE tribe=? AND res=?',(tid,target)).fetchone(): raise TribeError('That resident is already a tribe member.')
            c.execute('INSERT OR IGNORE INTO invitations(tribe,res) VALUES (?,?)',(tid,target)); self.audit(c,tid,rid,'invite',{'res':target})
        return {'ok':True}

    def role_rows(self,c,tid):
        rows=[]
        for row in c.execute('SELECT * FROM roles WHERE tribe=?',(tid,)):
            holders=([row['res']] if row['res'] else [])+[r[0] for r in c.execute('SELECT res FROM additional_roles WHERE tribe=? AND role=? ORDER BY res',(tid,row['role']))]
            for holder in dict.fromkeys(holders or [None]): rows.append({**dict(row),'res':holder})
        return rows

    def remove_role(self,tid,rid,data):
        role=data.get('role'); target=resnum(data.get('res'))
        if role not in ROLES: raise TribeError('Role not found.',404)
        with self.db(True) as c:
            self.require_role(c,tid,rid,'chief')
            c.execute('DELETE FROM additional_roles WHERE tribe=? AND role=? AND res=?',(tid,role,target))
            c.execute('UPDATE roles SET res=NULL WHERE tribe=? AND role=? AND res=?',(tid,role,target))
            self.promote_roles(c,tid)
            self.audit(c,tid,rid,'remove_role',{'role':role,'res':target})
        return {'ok':True}

    def promote_roles(self,c,tid):
        for row in c.execute('SELECT role FROM roles WHERE tribe=? AND res IS NULL',(tid,)).fetchall():
            replacement=c.execute('SELECT res FROM additional_roles WHERE tribe=? AND role=? ORDER BY res LIMIT 1',(tid,row['role'])).fetchone()
            if replacement:
                c.execute('UPDATE roles SET res=? WHERE tribe=? AND role=?',(replacement[0],tid,row['role']))
                c.execute('DELETE FROM additional_roles WHERE tribe=? AND role=? AND res=?',(tid,row['role'],replacement[0]))

    def leave(self,tid,rid):
        with self.db(True) as c:
            self.member(c,tid,rid); c.execute('DELETE FROM members WHERE tribe=? AND res=?',(tid,rid)); c.execute('UPDATE roles SET res=NULL WHERE tribe=? AND res=?',(tid,rid)); c.execute('DELETE FROM requests WHERE tribe=? AND res=?',(tid,rid)); self.audit(c,tid,rid,'leave',{})
            c.execute('DELETE FROM additional_roles WHERE tribe=? AND res=?',(tid,rid)); self.promote_roles(c,tid)
        return {'ok':True}

    def detail(self,tid,rid):
        self.resolve_due()
        with self.db() as c:
            me=self.member(c,tid,rid)
            if c.execute('SELECT 1 FROM invitations WHERE tribe=? AND res=?',(tid,rid)).fetchone(): raise TribeError('Accept the tribe invitation before entering.',403)
            t=dict(c.execute('SELECT * FROM tribes WHERE id=?',(tid,)).fetchone())
            role_rows=self.role_rows(c,tid)
            members=[]
            for m in c.execute('SELECT * FROM members WHERE tribe=? ORDER BY res',(tid,)):
                members.append({**self.person(m['res']),'salary':m['salary']/100,
                                'roles':[r['role'] for r in role_rows if r['res']==m['res']]})
            for row in role_rows:
                score=c.execute('SELECT avg(score),count(*) FROM ratings WHERE tribe=? AND role=?',(tid,row['role'])).fetchone()
                row.update(rating=round(score[0],2) if score[0] is not None else None,ratingCount=score[1])
                row.update(label=ROLES[row['role']],person=self.person(row['res']) if row['res'] else None)
            t['cover']=f"/api/tribes/{tid}/cover" if t.get('cover_filename') else ''
            total=len(members); pref=c.execute("SELECT count(*) FROM members WHERE tribe=? AND preference='direct'",(tid,)).fetchone()[0]
            election=c.execute("SELECT * FROM elections WHERE tribe=? AND status='open'",(tid,)).fetchone()
            active=None
            if election:
                active={k:election[k] for k in ('id','mode','opened','closes')}
                vote=c.execute('SELECT candidate FROM ballots WHERE election=? AND res=?',(election['id'],rid)).fetchone()
                active.update(myVote=vote[0] if vote else None,cast=c.execute('SELECT count(*) FROM ballots WHERE election=?',(election['id'],)).fetchone()[0])
            kick=c.execute("SELECT * FROM kick_elections WHERE tribe=? AND status='open'",(tid,)).fetchone()
            kick_total,kick_votes=self.kick_counts(c,kick) if kick else (0,0)
            history=[]
            for row in c.execute("SELECT id,mode,opened,closes,result FROM elections WHERE tribe=? AND status='closed' ORDER BY closes DESC LIMIT 12",(tid,)):
                history.append({**dict(row),'result':json.loads(row['result'])})
            requests=c.execute('SELECT count(*) FROM requests WHERE tribe=?',(tid,)).fetchone()[0]
            month_now=dt.datetime.fromtimestamp(self.now(),dt.timezone.utc).date().replace(day=1)
            months=[month_now.strftime('%Y-%m')]
            for _ in range(5): month_now=(month_now-dt.timedelta(days=1)).replace(day=1); months.append(month_now.strftime('%Y-%m'))
            dues_amount=c.execute('SELECT amount FROM tribe_dues WHERE tribe=?',(tid,)).fetchone(); dues_amount=(dues_amount[0] if dues_amount else 0)/100
            dues=[{'res':m['res'],'person':self.person(m['res']),'months':{month:bool(c.execute('SELECT 1 FROM dues WHERE tribe=? AND res=? AND month=? AND paid=1',(tid,m['res'],month)).fetchone()) for month in months}} for m in c.execute('SELECT res FROM members WHERE tribe=? ORDER BY res',(tid,))]
            return {**t,'me':rid,'members':members,'duesAmount':dues_amount,'duesMonths':months,'dues':dues,'roles':role_rows,'meetings':[dict(r) for r in c.execute('SELECT * FROM meetings WHERE tribe=? ORDER BY date,id',(tid,))],
                    'events':[dict(r) for r in c.execute('SELECT * FROM events WHERE tribe=? ORDER BY date,id',(tid,))],
                    'election':active,'history':history,'preferences':{'mine':me['preference'],'direct':pref,'proxy':total-pref},
                    'requests':requests,'requested':bool(c.execute('SELECT 1 FROM requests WHERE tribe=? AND res=?',(tid,rid)).fetchone()),
                    'kickElection':({'id':kick['id'],'target':self.person(kick['target']),'closes':kick['closes'],'cast':kick_votes,'eligible':kick_total,'threshold':math.ceil(kick_total*5/6),'canVote':rid!=kick['target'],'voted':bool(c.execute('SELECT 1 FROM kick_ballots WHERE election=? AND res=?',(kick['id'],rid)).fetchone())} if kick else None),
                    'threshold':math.ceil(total/3),'now':self.now()}

    def salary(self,tid,rid,data):
        target=resnum(data.get('res'))
        try:
            amount=Decimal(str(data.get('salary')))
            if not amount.is_finite() or amount<0 or amount>Decimal('1000000000') or amount.as_tuple().exponent < -2: raise ValueError()
            cents=int(amount*100)
        except (InvalidOperation,ValueError,TypeError,OverflowError): raise TribeError('Use a nonnegative monthly salary with at most two decimal places.')
        with self.db(True) as c:
            self.require_role(c,tid,rid,'chief','treasurer'); self.member(c,tid,target)
            c.execute('UPDATE members SET salary=? WHERE tribe=? AND res=?',(cents,tid,target))
            self.audit(c,tid,rid,'salary',{'res':target,'cents':cents})
        return {'ok':True}

    def set_dues(self,tid,rid,data):
        try:
            amount=Decimal(str(data.get('amount')))
            if not amount.is_finite() or amount<0 or amount>Decimal('1000000') or amount.as_tuple().exponent < -2: raise ValueError()
            cents=int(amount*100)
        except (InvalidOperation,ValueError,TypeError,OverflowError): raise TribeError('Use a nonnegative monthly dues amount with at most two decimal places.')
        with self.db(True) as c:
            self.require_role(c,tid,rid,'treasurer'); c.execute('INSERT INTO tribe_dues(tribe,amount) VALUES (?,?) ON CONFLICT(tribe) DO UPDATE SET amount=excluded.amount',(tid,cents)); self.audit(c,tid,rid,'dues_amount',{'cents':cents})
        return {'ok':True}

    def mark_due(self,tid,rid,data):
        month=str(data.get('month',''))
        if not re.fullmatch(r'\d{4}-\d{2}',month): raise TribeError('Choose a valid month.')
        target=resnum(data.get('res'))
        if str(data.get('status','')).strip().lower()!='paid': raise TribeError('Type paid to confirm this month.')
        with self.db(True) as c:
            self.require_role(c,tid,rid,'treasurer'); self.member(c,tid,target); c.execute('INSERT INTO dues(tribe,res,month,paid) VALUES (?,?,?,1) ON CONFLICT(tribe,res,month) DO UPDATE SET paid=1',(tid,target,month)); self.audit(c,tid,rid,'dues_paid',{'res':target,'month':month})
        return {'ok':True}

    def assign(self,tid,rid,data,mother=False):
        target=resnum(data.get('res')); role='chief' if mother else data.get('role')
        if role not in ROLES or role=='tribe_mother': raise TribeError('Tribe Mother is assigned only through an election.',403)
        with self.db(True) as c:
            self.require_role(c,tid,rid,'tribe_mother' if mother else 'chief'); self.member(c,tid,target)
            person=self.valid_person(target); tribe=c.execute('SELECT * FROM tribes WHERE id=?',(tid,)).fetchone()
            if mother and tribe['mode']!='proxy': raise TribeError('Appoint Chief is available in Proxy mode only.',409)
            if role=='chief':
                if c.execute("SELECT 1 FROM elections WHERE tribe=? AND status='open'",(tid,)).fetchone(): raise TribeError('Chief appointments pause during an open election.',409)
                if tribe['mode']=='proxy' and normalized_sex(person) != 'male' and (mother or target!=tribe['creator']):
                    raise TribeError('A Proxy-appointed chief must be male. The founding creator exception applies only to Chief assignments.')
            current=c.execute('SELECT res FROM roles WHERE tribe=? AND role=?',(tid,role)).fetchone()[0]
            if current is None: c.execute('UPDATE roles SET res=? WHERE tribe=? AND role=?',(target,tid,role))
            elif current!=target: c.execute('INSERT OR IGNORE INTO additional_roles(tribe,role,res) VALUES (?,?,?)',(tid,role,target))
            self.audit(c,tid,rid,'assign',{'role':role,'res':target})
        return {'ok':True}

    def role_page(self,tid,rid,role):
        if role not in ROLES: raise TribeError('Role not found.',404)
        month=dt.datetime.fromtimestamp(self.now(),dt.timezone.utc).strftime('%Y-%m')
        with self.db() as c:
            self.member(c,tid,rid); row=dict(c.execute('SELECT * FROM roles WHERE tribe=? AND role=?',(tid,role)).fetchone())
            rating=c.execute('SELECT avg(score),count(*) FROM ratings WHERE tribe=? AND role=?',(tid,role)).fetchone()
            mine=c.execute('SELECT score FROM ratings WHERE tribe=? AND role=? AND res=?',(tid,role,rid)).fetchone()
            used=c.execute('SELECT count(*) FROM comments WHERE tribe=? AND role=? AND res=? AND month=?',(tid,role,rid,month)).fetchone()[0]
            holders=[r['res'] for r in self.role_rows(c,tid) if r['role']==role and r['res']]
            return {**row,'label':ROLES[role],'people':[self.person(r) for r in holders],'person':self.person(row['res']) if row['res'] else None,'editable':rid in holders,
                    'rating':round(rating[0],2) if rating[0] is not None else None,'ratingCount':rating[1],'myRating':mine[0] if mine else None,'commentsRemaining':3-used,
                    'comments':[dict(r) for r in c.execute('SELECT id,body,created FROM comments WHERE tribe=? AND role=? ORDER BY created DESC,id DESC LIMIT 300',(tid,role))],
                    'media':[{'id':r['id'],'kind':r['kind'],'slot':r['slot'],'url':f"/api/tribes/{tid}/media/{r['id']}"} for r in c.execute('SELECT * FROM media WHERE tribe=? AND role=? ORDER BY kind,slot',(tid,role))]}

    def role_edit(self,tid,rid,role,data):
        with self.db(True) as c:
            self.require_role(c,tid,rid,role)
            c.execute('UPDATE roles SET slogan=?,description=? WHERE tribe=? AND role=?',
                      (text(data.get('slogan',''),180),text(data.get('description',''),1200),tid,role))
        return {'ok':True}

    def feedback(self,tid,rid,role,data):
        if role not in ROLES: raise TribeError('Role not found.',404)
        with self.db(True) as c:
            self.member(c,tid,rid)
            if data.get('kind')=='rating':
                score=data.get('score')
                if isinstance(score,bool) or not isinstance(score,int) or not 1<=score<=10: raise TribeError('Choose a whole-number rating from 1 to 10.')
                c.execute('INSERT INTO ratings VALUES (?,?,?,?) ON CONFLICT(tribe,role,res) DO UPDATE SET score=excluded.score',(tid,role,rid,score))
            elif data.get('kind')=='comment':
                body=text(data.get('body',''),1200,True); month=dt.datetime.fromtimestamp(self.now(),dt.timezone.utc).strftime('%Y-%m')
                count=c.execute('SELECT count(*) FROM comments WHERE tribe=? AND role=? AND res=? AND month=?',(tid,role,rid,month)).fetchone()[0]
                if count>=3: raise TribeError('You have used your three anonymous comments for this role this month.',429)
                c.execute('INSERT INTO comments(tribe,role,res,month,body,created) VALUES (?,?,?,?,?,?)',(tid,role,rid,month,body,self.now()))
            else: raise TribeError('Unknown feedback type.')
        return {'ok':True}

    def meeting(self,tid,rid,data):
        with self.db(True) as c:
            self.require_role(c,tid,rid,'chief')
            if data.get('id') is not None:
                ident=resnum(data['id']); row=c.execute('SELECT * FROM meetings WHERE tribe=? AND id=?',(tid,ident)).fetchone()
                if not row: raise TribeError('Meeting not found.',404)
                if row['date']>self.now(): raise TribeError('A recording can be added after the meeting.')
                c.execute('UPDATE meetings SET video=? WHERE tribe=? AND id=?',(youtube_id(data.get('youtube','')),tid,ident))
            else:
                date=self.date(data.get('date')); video=youtube_id(data['youtube']) if data.get('youtube') else ''
                if video and date>self.now(): raise TribeError('A recorded meeting must be in the past.')
                c.execute('INSERT INTO meetings(tribe,title,description,date,video) VALUES (?,?,?,?,?)',
                          (tid,text(data.get('title',''),180,True),text(data.get('description',''),1200),date,video))
        return {'ok':True}

    def date(self,value):
        try:
            date=dt.datetime.fromisoformat(str(value).replace('Z','+00:00'))
            if date.tzinfo is None: raise ValueError()
            return date.timestamp()
        except (ValueError,TypeError,OverflowError): raise TribeError('Enter a valid date and time with a time zone.')

    def event(self,tid,rid,data,delete=False):
        with self.db(True) as c:
            self.require_role(c,tid,rid,'event_planner')
            ident=resnum(data['id']) if data.get('id') else None
            if ident and not c.execute('SELECT 1 FROM events WHERE tribe=? AND id=?',(tid,ident)).fetchone(): raise TribeError('Event not found.',404)
            if delete:
                if not ident: raise TribeError('Select an event.')
                c.execute('DELETE FROM events WHERE tribe=? AND id=?',(tid,ident))
            else:
                title=text(data.get('title',''),180,True); description=text(data.get('description',''),1200)
                date=self.date(data.get('date')); ends=self.date(data.get('ends'))
                if ends<date: raise TribeError('The end must follow the start.')
                if ident: c.execute('UPDATE events SET title=?,description=?,date=?,ends=? WHERE tribe=? AND id=?',(title,description,date,ends,tid,ident))
                else: c.execute('INSERT INTO events(tribe,title,description,date,ends) VALUES (?,?,?,?,?)',(tid,title,description,date,ends))
        return {'ok':True}

    def preference(self,tid,rid,data):
        mode=data.get('mode')
        if mode not in ('direct','proxy'): raise TribeError('Choose Direct or Proxy.')
        with self.db(True) as c:
            self.member(c,tid,rid); c.execute('UPDATE members SET preference=? WHERE tribe=? AND res=?',(mode,tid,rid))
            total=c.execute('SELECT count(*) FROM members WHERE tribe=?',(tid,)).fetchone()[0]
            direct=c.execute("SELECT count(*) FROM members WHERE tribe=? AND preference='direct'",(tid,)).fetchone()[0]
            selected='direct' if direct>total/2 else 'proxy' if direct<total/2 else None
            if selected: c.execute('UPDATE tribes SET mode=? WHERE id=?',(selected,tid))
        return {'ok':True}

    def force(self,tid,rid,remove=False):
        self.resolve_due()
        with self.db(True) as c:
            self.member(c,tid,rid)
            if c.execute("SELECT 1 FROM elections WHERE tribe=? AND status='open'",(tid,)).fetchone(): raise TribeError('An election is already open for three days.',409)
            if remove: c.execute('DELETE FROM requests WHERE tribe=? AND res=?',(tid,rid))
            else: c.execute('INSERT OR IGNORE INTO requests VALUES (?,?)',(tid,rid))
            voters=[r[0] for r in c.execute('SELECT res FROM members WHERE tribe=? ORDER BY res',(tid,))]
            count=c.execute('SELECT count(*) FROM requests WHERE tribe=?',(tid,)).fetchone()[0]
            if count>=math.ceil(len(voters)/3):
                mode=c.execute('SELECT mode FROM tribes WHERE id=?',(tid,)).fetchone()[0]; now=self.now()
                c.execute('INSERT INTO elections(tribe,mode,opened,closes,electorate) VALUES (?,?,?,?,?)',(tid,mode,now,now+WEEK,json.dumps(voters)))
                self.audit(c,tid,rid,'election_opened',{'mode':mode,'closes':now+WEEK})
        return {'ok':True}

    def kick(self,tid,rid,data):
        target=resnum(data.get('res'))
        with self.db(True) as c:
            self.require_role(c,tid,rid,'chief'); self.member(c,tid,target)
            if target==rid: raise TribeError('The Chief cannot start a vote to remove himself.')
            if c.execute("SELECT 1 FROM kick_elections WHERE tribe=? AND status='open'",(tid,)).fetchone(): raise TribeError('A member removal election is already open.',409)
            now=self.now(); c.execute('INSERT INTO kick_elections(tribe,target,opened,closes) VALUES (?,?,?,?)',(tid,target,now,now+WEEK)); self.audit(c,tid,rid,'kick_opened',{'target':target,'closes':now+WEEK})
        return {'ok':True}

    def kick_counts(self,c,election):
        total=c.execute('SELECT count(*) FROM members WHERE tribe=? AND res<>?',(election['tribe'],election['target'])).fetchone()[0]
        votes=c.execute('SELECT count(*) FROM kick_ballots b JOIN members m ON m.res=b.res AND m.tribe=? WHERE b.election=? AND b.res<>?',(election['tribe'],election['id'],election['target'])).fetchone()[0]
        return total,votes

    def kick_vote(self,tid,rid):
        self.resolve_due()
        with self.db(True) as c:
            self.member(c,tid,rid); e=c.execute("SELECT * FROM kick_elections WHERE tribe=? AND status='open'",(tid,)).fetchone()
            if not e or e['closes']<=self.now(): raise TribeError('There is no open removal election.',409)
            if rid==e['target']: raise TribeError('You cannot vote in your own removal election.',403)
            c.execute('INSERT OR IGNORE INTO kick_ballots VALUES (?,?)',(e['id'],rid))
        return {'ok':True}

    def vote(self,tid,rid,data):
        self.resolve_due(); candidate=resnum(data.get('res'))
        with self.db(True) as c:
            self.member(c,tid,rid); self.member(c,tid,candidate); person=self.valid_person(candidate)
            election=c.execute("SELECT * FROM elections WHERE tribe=? AND status='open'",(tid,)).fetchone()
            if not election or election['closes']<=self.now(): raise TribeError('There is no open election.',409)
            if rid not in json.loads(election['electorate']): raise TribeError('You are not in this election’s electorate.',403)
            if election['mode']=='proxy' and normalized_sex(person) != 'female': raise TribeError('A Tribe Mother candidate must be female.')
            c.execute('INSERT INTO ballots VALUES (?,?,?) ON CONFLICT(election,res) DO UPDATE SET candidate=excluded.candidate',(election['id'],rid,candidate))
        return {'ok':True}

    def resolve_due(self):
        with self.db(True) as c:
            for election in c.execute("SELECT * FROM kick_elections WHERE status='open' AND closes<=?",(self.now(),)).fetchall():
                total,votes=self.kick_counts(c,election); passed=total>0 and votes*6>=total*5
                if passed: c.execute('DELETE FROM members WHERE tribe=? AND res=?',(election['tribe'],election['target'])); c.execute('UPDATE roles SET res=NULL WHERE tribe=? AND res=?',(election['tribe'],election['target']))
                if passed:
                    c.execute('DELETE FROM additional_roles WHERE tribe=? AND res=?',(election['tribe'],election['target'])); self.promote_roles(c,election['tribe'])
                c.execute("UPDATE kick_elections SET status='closed' WHERE id=?",(election['id'],))
            for election in c.execute("SELECT * FROM elections WHERE status='open' AND closes<=?",(self.now(),)).fetchall():
                tid=election['tribe']; role='chief' if election['mode']=='direct' else 'tribe_mother'
                totals={}
                for row in c.execute('SELECT candidate,count(*) n FROM ballots WHERE election=? GROUP BY candidate',(election['id'],)):
                    person=self.resident(row['candidate'])
                    if not person or not self.active(person.get('alive')): continue
                    if not c.execute('SELECT 1 FROM members WHERE tribe=? AND res=?',(tid,row['candidate'])).fetchone(): continue
                    if election['mode']=='proxy' and normalized_sex(person) != 'female': continue
                    totals[row['candidate']]=row['n']
                winners=[r for r,n in totals.items() if n==max(totals.values())] if totals else []
                winner=winners[0] if len(winners)==1 else None
                outcome='elected' if winner else 'tie' if winners else 'no_valid_votes'
                if winner:
                    previous=c.execute('SELECT res FROM roles WHERE tribe=? AND role=?',(tid,role)).fetchone()[0]
                    if previous and previous!=winner:
                        c.execute('INSERT OR IGNORE INTO additional_roles(tribe,role,res) VALUES (?,?,?)',(tid,role,previous))
                    c.execute('DELETE FROM additional_roles WHERE tribe=? AND role=? AND res=?',(tid,role,winner))
                    c.execute('UPDATE roles SET res=? WHERE tribe=? AND role=?',(winner,tid,role))
                result={'outcome':outcome,'role':role,'winner':self.person(winner) if winner else None,'counts':totals}
                c.execute("UPDATE elections SET status='closed',result=? WHERE id=?",(json.dumps(result),election['id']))
                c.execute('DELETE FROM requests WHERE tribe=?',(tid,))
                self.audit(c,tid,None,'election_resolved',result)

    def start_scheduler(self):
        if self.worker and self.worker.is_alive(): return
        def work():
            while not self.stop.is_set():
                try: self.resolve_due()
                except Exception:
                    import logging; logging.exception('Tribe election resolution failed; will retry')
                self.stop.wait(60)
        self.worker=threading.Thread(target=work,name='tribe-elections',daemon=True); self.worker.start()


def install_tribes(app,ns):
    service=TribeService(ns['BASE_DIR'],lambda rid:ns['_get_resident'](rid),lambda value:ns['is_active'](value))
    app.extensions['tribes']=service
    bp=Blueprint('tribes',__name__)

    @bp.errorhandler(TribeError)
    def problem(exc): return jsonify(error=exc.message),exc.status

    @bp.before_request
    def authenticated():
        if not request.path.startswith('/api/tribes'): return
        session=getattr(g,'ark_session',None)
        person=ns['_auth_resident'](session['rid'],SESSION_MARKER) if session else None
        if not person: return jsonify(error='Sign in through the Citizen Portal to view your tribes.'),401
        g.tribe_res=int(person['res_num'])
        service.resolve_due()

    @bp.route('/tribes')
    @bp.route('/tribes/<int:tid>')
    @bp.route('/tribes/<int:tid>/roles/<role>')
    def page(tid=None,role=None): return send_file(Path(ns['BASE_DIR'])/'templates'/'tribes.html')

    @bp.route('/api/tribes',methods=['GET','POST'])
    def tribes_list():
        if request.method=='GET': return jsonify({'tribes':service.listing(g.tribe_res),'invitations':service.invitations(g.tribe_res),'me':g.tribe_res})
        if request.mimetype=='multipart/form-data':
            data=request.form.to_dict(); data['members']=request.form.getlist('members'); cover=request.files.get('cover')
            return jsonify(service.create(g.tribe_res,data,cover.read() if cover else None))
        return jsonify(service.create(g.tribe_res,request.get_json() or {}))

    @bp.route('/api/tribes/<int:tid>')
    def detail(tid): return jsonify(service.detail(tid,g.tribe_res))

    @bp.route('/api/tribes/<int:tid>/<action>',methods=['POST'])
    def action(tid,action):
        rid=g.tribe_res
        if action=='edit':
            data=request.form.to_dict() if request.mimetype=='multipart/form-data' else (request.get_json() or {})
            cover=request.files.get('cover') if request.mimetype=='multipart/form-data' else None
            return jsonify(service.edit(tid,rid,data,cover.read() if cover else None))
        data=request.get_json() or {}
        if action=='leave' and data.get('confirmation')!='leave': raise TribeError('Type leave to confirm leaving the tribe.')
        actions={'remove-role':lambda:service.remove_role(tid,rid,data),'salary':lambda:service.salary(tid,rid,data),'set-dues':lambda:service.set_dues(tid,rid,data),'mark-due':lambda:service.mark_due(tid,rid,data),'assign':lambda:service.assign(tid,rid,data),
                 'appoint-chief':lambda:service.assign(tid,rid,data,True),'meetings':lambda:service.meeting(tid,rid,data),
                 'events':lambda:service.event(tid,rid,data),'delete-event':lambda:service.event(tid,rid,data,True),
                 'preference':lambda:service.preference(tid,rid,data),'force-election':lambda:service.force(tid,rid),
                 'remove-request':lambda:service.force(tid,rid,True),'vote':lambda:service.vote(tid,rid,data),
                 'accept':lambda:service.invitation(tid,rid,True),'decline':lambda:service.invitation(tid,rid,False),'leave':lambda:service.leave(tid,rid),'invite':lambda:service.invite(tid,rid,data),
                 'kick':lambda:service.kick(tid,rid,data),'kick-vote':lambda:service.kick_vote(tid,rid)}
        if action not in actions: raise TribeError('Action not found.',404)
        return jsonify(actions[action]())

    @bp.route('/api/tribes/<int:tid>/cover')
    def cover(tid):
        with service.db() as c:
            service.member(c,tid,g.tribe_res)
            row=c.execute('SELECT cover_filename FROM tribes WHERE id=?',(tid,)).fetchone()
            if not row or not row['cover_filename']: raise TribeError('Cover picture not found.',404)
            return send_file(service.media/row['cover_filename'],mimetype='image/jpeg',conditional=True)

    @bp.route('/api/tribes/<int:tid>/roles/<role>',methods=['GET','POST'])
    def role_page(tid,role):
        if role not in ROLES: raise TribeError('Role not found.',404)
        if request.method=='POST': return jsonify(service.role_edit(tid,g.tribe_res,role,request.get_json() or {}))
        return jsonify(service.role_page(tid,g.tribe_res,role))

    @bp.route('/api/tribes/<int:tid>/roles/<role>/feedback',methods=['POST'])
    def feedback(tid,role): return jsonify(service.feedback(tid,g.tribe_res,role,request.get_json() or {}))

    @bp.route('/api/tribes/<int:tid>/roles/<role>/media',methods=['POST'])
    def upload(tid,role):
        if role not in ROLES: raise TribeError('Role not found.',404)
        with service.db(True) as c:
            service.require_role(c,tid,g.tribe_res,role)
            kind=request.form.get('kind'); slot=request.form.get('slot','')
            if kind not in ('jpg','mp4') or not re.fullmatch('[1-6]',slot) or kind=='mp4' and slot!='1': raise TribeError('Choose one of six JPG slots or the MP4 slot.')
            slot=int(slot); file=request.files.get('file')
            if not file: raise TribeError('Choose a file.')
            limit=5*1024*1024 if kind=='jpg' else 20*1024*1024
            raw=file.read(limit+1)
            if len(raw)>limit: raise TribeError('File is too large (JPG 5 MB; MP4 20 MB).',413)
            if kind=='jpg':
                try:
                    from PIL import Image
                    with Image.open(io.BytesIO(raw)) as im:
                        if im.format!='JPEG' or im.width*im.height>25000000: raise ValueError()
                        im.load(); out=io.BytesIO(); im.convert('RGB').save(out,format='JPEG',quality=90); raw=out.getvalue()
                except Exception: raise TribeError('Upload a valid JPG image, no larger than 25 megapixels.')
            elif len(raw)<16 or raw[4:8]!=b'ftyp' or not any(brand in raw[8:40] for brand in (b'isom',b'iso2',b'avc1',b'mp41',b'mp42',b'M4V ')):
                raise TribeError('Upload a valid MP4 video.')
            ident=uuid.uuid4().hex; filename=ident+'.'+kind
            old=c.execute('SELECT filename FROM media WHERE tribe=? AND role=? AND kind=? AND slot=?',(tid,role,kind,slot)).fetchone()
            path=service.media/filename
            try:
                path.write_bytes(raw)
                c.execute('DELETE FROM media WHERE tribe=? AND role=? AND kind=? AND slot=?',(tid,role,kind,slot))
                c.execute('INSERT INTO media VALUES (?,?,?,?,?,?)',(ident,tid,role,kind,slot,filename)); c.commit()
            except Exception:
                path.unlink(missing_ok=True); raise
            if old: (service.media/old['filename']).unlink(missing_ok=True)
        return jsonify(ok=True)

    @bp.route('/api/tribes/<int:tid>/media/<ident>',methods=['GET','DELETE'])
    def media(tid,ident):
        with service.db(request.method=='DELETE') as c:
            service.member(c,tid,g.tribe_res)
            row=c.execute('SELECT * FROM media WHERE tribe=? AND id=?',(tid,ident)).fetchone()
            if not row: raise TribeError('Media not found.',404)
            if request.method=='DELETE':
                service.require_role(c,tid,g.tribe_res,row['role']);c.execute('DELETE FROM media WHERE id=?',(ident,));c.commit()
                (service.media/row['filename']).unlink(missing_ok=True);return jsonify(ok=True)
            return send_file(service.media/row['filename'],mimetype='image/jpeg' if row['kind']=='jpg' else 'video/mp4',conditional=True)
    app.register_blueprint(bp)
    return service
