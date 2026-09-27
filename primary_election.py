"""Annual resident primary. Ratings, results and ballot promotion share elections.db."""
import datetime as dt
import io
import json
import math
import secrets
import threading
import time
from contextlib import closing
from pathlib import Path
from flask import Response, jsonify, request, send_from_directory


class PrimaryElection:
    def __init__(self, app, ns):
        self.app, self.ns = app, ns
        self.now = lambda: dt.datetime.now().astimezone()
        self.lock = threading.Lock(); self.started = False
        self.media = Path(ns['BULK_DATA']) / 'Primary_Media'
        for route, endpoint, func, methods in [
            ('/primary-election','primary_page',self.page,['GET']),
            ('/games','games_page',self.games,['GET']),
            ('/api/primary','primary_report',self.report,['GET']),
            ('/api/primary/nominate','primary_nominate',self.nominate,['POST']),
            ('/api/primary/submit','primary_submit',self.submit,['POST']),
            ('/api/primary/media/<name>','primary_media',self.image,['GET']),
            ('/api/primary/import-now','primary_import_now',self.import_now,['POST'])]:
            app.add_url_rule(route,endpoint,func,methods=methods)

    def page(self):
        return Response((Path(self.ns['BASE_DIR'])/'templates/primary_election.html').read_text(encoding='utf-8'),mimetype='text/html')

    def games(self):
        return Response((Path(self.ns['BASE_DIR'])/'templates/games.html').read_text(encoding='utf-8'),mimetype='text/html')

    def image(self,name):
        return send_from_directory(self.media,name)

    def db(self):
        c=self.ns['get_election_db']()
        c.executescript('''
          CREATE TABLE IF NOT EXISTS primary_cycles(
            year INTEGER PRIMARY KEY, closes INTEGER NOT NULL, finalized INTEGER NOT NULL DEFAULT 0,
            electorate INTEGER, results TEXT);
          CREATE TABLE IF NOT EXISTS primary_entries(
            id INTEGER PRIMARY KEY, year INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('charity','policy')),
            title TEXT NOT NULL, description TEXT NOT NULL, cover TEXT NOT NULL DEFAULT '', creator INTEGER NOT NULL,
            category TEXT NOT NULL DEFAULT 'other');
          CREATE TABLE IF NOT EXISTS primary_ratings(
            year INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('hexarchy','charity','policy')),
            target INTEGER NOT NULL, resident INTEGER NOT NULL, rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 10),
            updated INTEGER NOT NULL, PRIMARY KEY(year,kind,target,resident));
          CREATE TABLE IF NOT EXISTS primary_ballot_links(
            year INTEGER NOT NULL, kind TEXT NOT NULL, target INTEGER NOT NULL, ballot_id INTEGER NOT NULL,
            PRIMARY KEY(year,kind,target));
        ''')
        # Idempotent migration for pre-existing DBs that lack the category column.
        try: c.execute("ALTER TABLE primary_entries ADD COLUMN category TEXT NOT NULL DEFAULT 'other'")
        except Exception: pass
        return c

    def people(self):
        def _approved(r):
            v = r.get('immigration_interview', r.get('immigration_approved'))
            if v is None: return False
            s = str(v).strip().lower()
            # Accept the formats immigration approval actually takes across the
            # SQLite/Excel paths: 1, 1.0, "1", "yes", "y", "true".
            return s in ('1', '1.0', 'yes', 'y', 'true')
        return {int(r['res_num']): r for r in self.ns['_get_all_active_residents']()
                if _approved(r) and self.ns['is_active'](r.get('alive'))}

    def viewer(self):
        return self.ns['_tax_authenticated_resident']({})

    def auth(self,people):
        resident=self.viewer()
        if not resident: raise PermissionError('Sign in through the Citizen Portal first.')
        rid=int(resident['res_num'])
        if rid not in people: raise PermissionError('Only residents who have passed the immigration interview can vote or submit to the primary.')
        return rid

    def candidates(self):
        response=self.app.make_response(self.ns['hex_get_candidates']())
        if response.status_code!=200: raise ValueError('Hexarchy candidate profiles are unavailable.')
        data=response.get_json()
        if not isinstance(data,dict) or 'candidates' not in data: raise ValueError('Hexarchy candidate profiles are unavailable.')
        return [dict(id=int(r['resId']),kind='hexarchy',title=r['name'],description=r.get('bio') or r.get('slogan') or '',
                     cover='/api/hex/media/'+r['profilePic'] if r.get('profilePic') else '',
                     url='/hexarchy/member/'+str(r['resId'])) for r in data['candidates']]

    def entries(self,c,year,candidates):
        return candidates+[dict(id=r['id'],kind=r['kind'],title=r['title'],description=r['description'],
                               cover='/api/primary/media/'+r['cover'] if r['cover'] else '',url='',
                               category=(r['category'] if 'category' in r.keys() else 'other'))
                           for r in c.execute('SELECT * FROM primary_entries WHERE year=?',(year,))]

    def standings(self,c,year,people,candidates,viewer=None):
        scores={}
        for r in c.execute('SELECT * FROM primary_ratings WHERE year=?',(year,)):
            if r['resident'] not in people: continue
            key=(r['kind'],r['target']);scores.setdefault(key,[]).append(r)
        out=[]
        for entry in self.entries(c,year,candidates):
            values=scores.get((entry['kind'],entry['id']),[])
            threshold=10 if entry['kind']=='policy' else 5
            required=max(1,math.ceil(len(people)*threshold/100))
            ratings=[r['rating'] for r in values]
            out.append(dict(entry,votes=len(values),average=sum(ratings)/len(ratings) if ratings else 0,
                            required=required,threshold=threshold,qualified=len(values)>=required,
                            myRating=next((r['rating'] for r in values if r['resident']==viewer),None)))
        return out

    def finalize(self,c,cycle,people,candidates):
        rows=self.standings(c,cycle['year'],people,candidates)
        winners={}
        for kind,limit in [('hexarchy',18),('charity',60),('policy',6)]:
            eligible=sorted([r for r in rows if r['kind']==kind and r['qualified']],
                            key=lambda r:(-r['average'],-r['votes'],r['id']))
            winners[kind]=eligible[:limit] if limit else eligible
        # The ballot and immutable primary result commit together.
        c.execute('UPDATE candidates SET active=0')
        c.execute('UPDATE election_charities SET active=0')
        for row in winners['hexarchy']:
            existing=c.execute('SELECT id FROM candidates WHERE res_num=? ORDER BY id LIMIT 1',(row['id'],)).fetchone()
            if existing:
                bid=existing[0];c.execute('UPDATE candidates SET name=?,platform=?,active=1 WHERE id=?',(row['title'],row['description'][:100],bid))
            else:
                bid=c.execute('INSERT INTO candidates(name,platform,res_num,active) VALUES(?,?,?,1)',(row['title'],row['description'][:100],row['id'])).lastrowid
            c.execute('INSERT INTO primary_ballot_links VALUES(?,?,?,?)',(cycle['year'],'hexarchy',row['id'],bid))
        for row in winners['charity']:
            bid=c.execute('INSERT INTO election_charities(name,description,min_votes,active) VALUES(?,?,?,1)',(row['title'],row['description'],row['required'])).lastrowid
            c.execute('INSERT INTO primary_ballot_links VALUES(?,?,?,?)',(cycle['year'],'charity',row['id'],bid))
        for row in winners['policy']:
            ptype=row.get('category') or 'other'
            bid=c.execute("INSERT INTO proposals(title,type,description,threshold,threshold_val,active) VALUES(?,?,?,'2/3',?,1)",(row['title'],ptype,row['description'],2/3)).lastrowid
            c.execute('INSERT INTO primary_ballot_links VALUES(?,?,?,?)',(cycle['year'],'policy',row['id'],bid))
        c.execute('UPDATE primary_cycles SET finalized=1,electorate=?,results=? WHERE year=?',
                  (len(people),json.dumps(winners),cycle['year']))

    def sync(self,c,people,candidates):
        now=self.now();stamp=int(now.timestamp())
        c.execute('BEGIN IMMEDIATE')
        try:
            for cycle in c.execute('SELECT * FROM primary_cycles WHERE finalized=0 AND closes<=?',(stamp,)).fetchall():
                self.finalize(c,cycle,people,candidates)
            year=now.year+(now.month>=4)
            deadline=dt.datetime(year,4,1).astimezone()
            c.execute('INSERT OR IGNORE INTO primary_cycles(year,closes) VALUES(?,?)',(year,int(deadline.timestamp())))
            c.commit()
        except Exception:
            c.rollback();raise
        return c.execute('SELECT * FROM primary_cycles WHERE year=?',(year,)).fetchone()

    def reply(self,fn):
        try:
            people=self.people();candidates=self.candidates()
            with closing(self.db()) as c:
                cycle=self.sync(c,people,candidates)
                return jsonify(fn(c,cycle,people,candidates))
        except PermissionError as e:return jsonify(error=str(e)),403
        except (ValueError,TypeError) as e:return jsonify(error=str(e)),400
        except Exception:
            self.app.logger.exception('Primary election request failed')
            return jsonify(error='Primary election data is unavailable. Please try again.'),503

    def import_now(self):
        # Admin-triggered: import the current primary standings onto the general
        # election ballot immediately (top 18 hexarchy candidates + slogans,
        # top 60 charities, top 6 policies), instead of waiting for the cycle to
        # close on its own. Gated behind the admin password.
        from flask import request as _rq
        admin_pw = self.ns.get('ADMIN_PASSWORD', '')
        if not admin_pw or _rq.headers.get('x-admin-password') != admin_pw:
            return jsonify(error='Admin password required.'), 403
        try:
            people = self.people(); candidates = self.candidates()
            with closing(self.db()) as c:
                # Ensure a current cycle row exists, then finalize it now.
                self.sync(c, people, candidates)
                c.execute('BEGIN IMMEDIATE')
                try:
                    cycle = c.execute('SELECT * FROM primary_cycles WHERE finalized=0 ORDER BY year DESC LIMIT 1').fetchone()
                    if not cycle:
                        c.rollback()
                        return jsonify(error='No open primary cycle to import.'), 400
                    self.finalize(c, cycle, people, candidates)
                    c.commit()
                    winners = json.loads(c.execute('SELECT results FROM primary_cycles WHERE year=?', (cycle['year'],)).fetchone()['results'])
                except Exception:
                    c.rollback(); raise
            counts = {k: len(v) for k, v in winners.items()}
            return jsonify(ok=True, imported=counts,
                           message=f"Imported {counts.get('hexarchy',0)} candidates, {counts.get('charity',0)} charities, {counts.get('policy',0)} policies to the general election ballot.")
        except PermissionError as e:
            return jsonify(error=str(e)), 403
        except (ValueError, TypeError) as e:
            return jsonify(error=str(e)), 400
        except Exception:
            self.app.logger.exception('Primary import-now failed')
            return jsonify(error='Import failed. Please try again.'), 503

    def report(self):
        def run(c,cycle,people,candidates):
            viewer=self.viewer();rid=int(viewer['res_num']) if viewer else None
            rows=self.standings(c,cycle['year'],people,candidates,rid)
            previous=c.execute('SELECT * FROM primary_cycles WHERE finalized=1 ORDER BY year DESC LIMIT 1').fetchone()
            return dict(year=cycle['year'],closes=cycle['closes'],now=int(self.now().timestamp()),electorate=len(people),
                        canVote=rid in people,residentId=rid,entries=rows,
                        previous=dict(year=previous['year'],electorate=previous['electorate'],winners=json.loads(previous['results'])) if previous else None)
        return self.reply(run)

    def charity_ballot(self):
        with closing(self.db()) as c:
            cycle=c.execute('SELECT year FROM primary_cycles WHERE finalized=1 ORDER BY year DESC LIMIT 1').fetchone()
            if not cycle:return None
            return [dict(r) for r in c.execute('''SELECT e.*,
                COALESCE((SELECT SUM(v.rating) FROM votes v WHERE v.vote_type='charity' AND v.target_id=e.id),0) total_rating,
                (SELECT COUNT(*) FROM votes v WHERE v.vote_type='charity' AND v.target_id=e.id) vote_count
                FROM election_charities e JOIN primary_ballot_links l ON l.ballot_id=e.id
                WHERE l.kind='charity' AND l.year=? AND e.active=1 ORDER BY e.id''',(cycle[0],))]

    def nominate(self):
        def run(c,cycle,people,candidates):
            rid=self.auth(people);data=request.get_json(silent=True) or {}
            year=data.get('year');kind=data.get('kind');target=data.get('target');rating=data.get('rating')
            if type(year)!=int or year!=cycle['year']:raise ValueError('This primary has ended. Refresh to view the current primary.')
            if type(rating)!=int or not 1<=rating<=10:raise ValueError('Choose a whole-number rating from 1 to 10.')
            if type(target)!=int or not any(r['kind']==kind and r['id']==target for r in self.entries(c,year,candidates)):
                raise ValueError('Candidate, charity or policy not found.')
            c.execute('BEGIN IMMEDIATE')
            try:
                fresh=c.execute('SELECT * FROM primary_cycles WHERE year=?',(year,)).fetchone()
                if fresh['finalized'] or self.now().timestamp()>=fresh['closes']:raise ValueError('The primary has ended.')
                c.execute('''INSERT INTO primary_ratings VALUES(?,?,?,?,?,?)
                    ON CONFLICT(year,kind,target,resident) DO UPDATE SET rating=excluded.rating,updated=excluded.updated''',
                    (year,kind,target,rid,rating,int(self.now().timestamp())))
                c.commit()
            except Exception:c.rollback();raise
            return dict(success=True)
        return self.reply(run)

    def upload(self,file):
        try:
            from PIL import Image
        except ImportError:
            raise ValueError('Image uploads are unavailable because Pillow is not installed. Restart through ark.bat to retry image setup. The website can still be used.') from None
        raw=file.read(2*1024*1024+1)
        if len(raw)>2*1024*1024:raise ValueError('Cover photo must be no larger than 2MB.')
        try:
            with Image.open(io.BytesIO(raw)) as im:
                fmt=im.format
                if fmt not in ('JPEG','PNG'):raise ValueError()
                im.verify()
        except Exception:raise ValueError('Upload a valid JPG or PNG cover photo.')
        self.media.mkdir(parents=True,exist_ok=True)
        name=secrets.token_hex(16)+('.jpg' if fmt=='JPEG' else '.png')
        (self.media/name).write_bytes(raw)
        return name

    def submit(self):
        def run(c,cycle,people,candidates):
            rid=self.auth(people);data=request.form
            if str(cycle['year'])!=data.get('year'):raise ValueError('This primary has ended. Refresh the page.')
            kind=data.get('kind');title=data.get('title','').strip();body=data.get('description','').strip()
            if kind not in ('policy','charity'):raise ValueError('Invalid submission type.')
            if not 1<=len(title)<=120:raise ValueError('Title must contain 1–120 characters.')
            if not 1<=len(body)<=600:raise ValueError('Description or policy must contain 1–600 characters.')
            # Policy category (matches the /admin policy types, restricted subset).
            category='other'
            if kind=='policy':
                category=(data.get('category') or 'tax').strip().lower()
                if category not in ('tax','amendment','animals'):category='tax'
            file=request.files.get('cover')
            if kind=='policy' and (not file or not file.filename):raise ValueError('Add a JPG or PNG cover photo.')
            name=self.upload(file) if file and file.filename else ''
            try:
                c.execute('BEGIN IMMEDIATE')
                if self.now().timestamp()>=cycle['closes']:raise ValueError('The primary has ended.')
                iid=c.execute('INSERT INTO primary_entries(year,kind,title,description,cover,creator,category) VALUES(?,?,?,?,?,?,?)',
                              (cycle['year'],kind,title,body,name,rid,category)).lastrowid
                c.commit()
            except Exception:
                c.rollback()
                if name:(self.media/name).unlink(missing_ok=True)
                raise
            return dict(success=True,id=iid)
        return self.reply(run)

    def start(self):
        with self.lock:
            if self.started:return
            self.started=True
        def loop():
            while True:
                try:
                    with self.app.app_context(),closing(self.db()) as c:
                        self.sync(c,self.people(),self.candidates())
                except Exception:self.app.logger.exception('Primary results could not be finalized; will retry')
                time.sleep(60)
        threading.Thread(target=loop,daemon=True,name='primary-election').start()


def install_primary_election(app,ns):
    service=PrimaryElection(app,ns);app.extensions['primary_election']=service
    @app.before_request
    def primary_watcher():service.start()
