"""Community job listings. Media stays in Bulk Data; records in community_jobs.db."""
import io,json,math,re,secrets,sqlite3,threading
from contextlib import closing
from pathlib import Path
from flask import jsonify,request,send_file,Response

class JobError(ValueError):
    def __init__(self,message,status=400):super().__init__(message);self.status=status

class Jobs:
    def __init__(self,app,ns):
        self.app,self.ns=app,ns
        self.path=Path(ns['BASE_DIR'])/'community_jobs.db'
        self.media=Path(ns['BULK_DATA'])/'Community_Jobs'
        app.add_url_rule('/community-jobs','jobs_page',lambda:Response((Path(ns['BASE_DIR'])/'templates/community_jobs.html').read_text(encoding='utf-8'),mimetype='text/html'))
        app.add_url_rule('/api/community-jobs','jobs_list',lambda:self.reply(self.listing),methods=['GET'])
        app.add_url_rule('/api/community-jobs','jobs_create',lambda:self.reply(self.create),methods=['POST'])
        app.add_url_rule('/api/community-jobs/<int:jid>','jobs_detail',lambda jid:self.reply(lambda rid:self.detail(jid)),methods=['GET'])
        app.add_url_rule('/api/community-jobs/<int:jid>/delete','jobs_delete',lambda jid:self.reply(lambda rid:self.close(jid,rid)),methods=['POST'])
        app.add_url_rule('/api/community-jobs/<int:jid>/close','jobs_close',lambda jid:self.reply(lambda rid:self.close(jid,rid)),methods=['POST'])
        app.add_url_rule('/api/community-jobs/<int:jid>/media/<kind>','jobs_media',self.file)
    def db(self):
        c=sqlite3.connect(self.path,timeout=15);c.row_factory=sqlite3.Row
        c.execute('''CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY,creator INTEGER NOT NULL,
          category TEXT NOT NULL,kind TEXT NOT NULL,corp_id INTEGER,position TEXT NOT NULL,
          salary REAL NOT NULL,hours REAL NOT NULL,skills TEXT NOT NULL,experience REAL NOT NULL,
          days INTEGER,contact_mode TEXT NOT NULL,contact TEXT NOT NULL,description TEXT NOT NULL,
          banner TEXT NOT NULL,pdf TEXT NOT NULL,closed INTEGER NOT NULL DEFAULT 0,
          created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
        cols={r[1] for r in c.execute('PRAGMA table_info(jobs)')}
        for key,definition in [('title',"TEXT NOT NULL DEFAULT ''"),('job_hours','REAL'),('hours_given','INTEGER NOT NULL DEFAULT 1')]:
            if key not in cols:c.execute(f'ALTER TABLE jobs ADD COLUMN {key} {definition}')
        c.execute("UPDATE jobs SET title=substr(position,1,60) WHERE title=''")
        c.execute("UPDATE jobs SET job_hours=days*24 WHERE category='freelance' AND job_hours IS NULL AND days IS NOT NULL")
        c.commit();self.cleanup(c);return c
    def cleanup(self,c):
        rows=c.execute("SELECT id,banner,pdf FROM jobs WHERE created<=datetime('now','-90 days')").fetchall()
        for row in rows:
            for kind in ('banner','pdf'):
                if row[kind]:(self.media/Path(row[kind]).name).unlink(missing_ok=True)
            c.execute('DELETE FROM jobs WHERE id=?',(row['id'],))
        c.commit()
    def listing_limit(self,rid):
        with closing(self.ns['_init_synd_db']()) as c:
            if c.execute('SELECT 1 FROM corporations WHERE ceo_res_id=?',(rid,)).fetchone():return 18
            for table in ('corp_mind_trustees','corp_hand_trustees'):
                if c.execute(f'SELECT 1 FROM {table} WHERE trustee_res=?',(rid,)).fetchone():return 18
        return 3
    def auth(self):
        resident=self.ns['_tax_authenticated_resident']({})
        if not resident:raise JobError('Sign in through the Citizen Portal first.',401)
        return int(resident['res_num'])
    def reply(self,action):
        try:return jsonify(action(self.auth()))
        except JobError as e:return jsonify(error=str(e)),e.status
        except Exception:
            self.app.logger.exception('Community jobs request failed')
            return jsonify(error='Jobs could not be loaded or saved. Please try again.'),503
    def corp(self,cid,rid=None):
        with closing(self.ns['_init_synd_db']()) as c:
            row=c.execute('SELECT corp_id,name,ceo_res_id,coin_pct,mind_pct,hand_pct FROM corporations WHERE corp_id=?',(cid,)).fetchone()
            if not row:raise JobError('Corporation ID not found.',404)
            if rid is not None:
                allowed=int(row['ceo_res_id'])==rid
                for table in ('corp_mind_trustees','corp_hand_trustees'):
                    holder=c.execute(f'SELECT trustee_res FROM {table} WHERE corp_id=?',(cid,)).fetchone()
                    allowed=allowed or bool(holder and int(holder['trustee_res'])==rid)
                if not allowed:raise JobError('Only this corporation’s CEO, Mind trustee or Hand trustee can post its jobs.',403)
            return dict(row)
    def present(self,row):
        d=dict(row);d['hours']=d['hours'] if d['hours_given'] else None;d['skills']=json.loads(d['skills']);d['corporation']=None
        if d['corp_id']:
            try:d['corporation']=self.corp(d['corp_id'])
            except JobError:pass
        d['banner']=f"/api/community-jobs/{d['id']}/media/banner" if d['banner'] else ''
        d['pdf']=f"/api/community-jobs/{d['id']}/media/pdf" if d['pdf'] else ''
        return d
    def detail(self,jid):
        with closing(self.db()) as c:row=c.execute('SELECT * FROM jobs WHERE id=?',(jid,)).fetchone()
        if not row:raise JobError('Job not found.',404)
        return self.present(row)
    def listing(self,rid):
        with closing(self.db()) as c:rows=c.execute('SELECT * FROM jobs WHERE closed=0 ORDER BY created DESC,id DESC').fetchall()
        return dict(me=rid,limit=self.listing_limit(rid),jobs=[self.present(row) for row in rows])
    def create(self,rid):
        d=request.form
        def text(key,limit,required=True):
            value=d.get(key,'').strip()
            if len(value)>limit or (required and not value):raise JobError(f'{key.replace("_"," ").title()} is required and must be at most {limit} characters.')
            return value
        def number(key,maximum,integer=False):
            try:
                value=float(d.get(key,''))
                if not math.isfinite(value) or value<0 or value>maximum or (integer and value!=int(value)):raise ValueError()
                return int(value) if integer else value
            except (ValueError,TypeError):raise JobError(f'Enter a valid {key} between 0 and {maximum}.')
        category=d.get('category');kind=d.get('kind','offer')
        if category not in ('corporate','freelance') or kind not in ('request','offer'):raise JobError('Choose Corporation or Free-Lance, and Job Request or Job Offer.')
        cid=None;days=None;job_hours=None;free=category=='freelance'
        if category=='corporate':
            cid=number('corp_id',2147483647,True);self.corp(cid,rid);kind='offer'
        else:
            job_hours=number('job_hours',876000)
            if job_hours<=0:raise JobError('Length of job must be greater than zero hours.')
        title=text('title',60);position=text('position',120,not free);description=text('description',600,not free)
        salary=number('salary',1000000);hours_given=bool(d.get('hours','').strip());hours=number('hours',168) if hours_given or not free else 0;experience=number('experience',100) if d.get('experience','').strip() or not free else 0
        skills=[s.strip() for s in text('skills',1000,not free).split(',') if s.strip()]
        mode=d.get('contact_mode') or 'message';contact=text('contact',200,False)
        if mode=='email' and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',contact):raise JobError('Enter a valid contact e-mail.')
        if mode=='phone' and (not re.fullmatch(r'[+\d() .\-]{7,40}',contact) or len(re.sub(r'\D','',contact))<7):raise JobError('Enter a valid phone number.')
        if mode not in ('phone','email','message'):raise JobError('Choose phone, e-mail or Arkology messaging.')
        if mode=='message':contact=''
        saved=[]
        try:
            banner=self.upload('banner',2*1024*1024,saved)
            pdf=self.upload('pdf',10*1024*1024,saved)
            limit=self.listing_limit(rid)
            with closing(self.db()) as c:
                c.execute('BEGIN IMMEDIATE')
                if c.execute('SELECT count(*) FROM jobs WHERE creator=? AND closed=0',(rid,)).fetchone()[0]>=limit:raise JobError(f'Maximum of {limit} active job listings per Res#.',409)
                cur=c.execute('''INSERT INTO jobs(creator,category,kind,corp_id,position,salary,hours,skills,experience,days,contact_mode,contact,description,banner,pdf,title,job_hours,hours_given)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(rid,category,kind,cid,position,salary,hours,json.dumps(skills),experience,days,mode,contact,description,banner,pdf,title,job_hours,int(hours_given)));c.commit()
                return dict(success=True,id=cur.lastrowid)
        except Exception:
            for path in saved:path.unlink(missing_ok=True)
            raise
    def upload(self,kind,limit,saved):
        f=request.files.get(kind)
        if not f or not f.filename:return ''
        raw=f.read(limit+1)
        if len(raw)>limit:raise JobError(f'{kind.title()} exceeds {limit//1024//1024}MB.')
        if kind=='banner':
            try:from PIL import Image
            except ImportError:raise JobError('Image support is unavailable. Restart through ark.bat to complete Pillow setup.',503)
            try:
                with Image.open(io.BytesIO(raw)) as im:
                    if im.format not in ('JPEG','PNG') or im.width*im.height>25000000:raise ValueError()
                    ext='.jpg' if im.format=='JPEG' else '.png';im.verify()
            except Exception:raise JobError('Upload a valid JPG or PNG banner.')
        else:
            if not raw.startswith(b'%PDF-') or b'%%EOF' not in raw[-2048:]:raise JobError('Upload a valid PDF document.')
            ext='.pdf'
        self.media.mkdir(parents=True,exist_ok=True);name=secrets.token_hex(20)+ext
        p=self.media/name;p.write_bytes(raw);saved.append(p);return name
    def file(self,jid,kind):
        try:
            self.auth()
            if kind not in ('banner','pdf'):raise JobError('File not found.',404)
            with closing(self.db()) as c:r=c.execute('SELECT banner,pdf FROM jobs WHERE id=?',(jid,)).fetchone()
            if not r or not r[kind]:raise JobError('File not found.',404)
            return send_file(self.media/r[kind],as_attachment=kind=='pdf',download_name='job-details.pdf' if kind=='pdf' else None)
        except JobError as e:return jsonify(error=str(e)),e.status
    def close(self,jid,rid):
        if (request.get_json(silent=True) or {}).get('confirmation')!='delete':raise JobError('Type delete to confirm deletion.')
        with closing(self.db()) as c:
            row=c.execute('SELECT * FROM jobs WHERE id=?',(jid,)).fetchone()
            if not row:raise JobError('Job not found.',404)
            if row['creator']!=rid:raise JobError('Only the posting resident can delete this listing.',403)
            for kind in ('banner','pdf'):
                if row[kind]:(self.media/Path(row[kind]).name).unlink(missing_ok=True)
            c.execute('DELETE FROM jobs WHERE id=?',(jid,));c.commit()
        return dict(success=True)

def install_community_jobs(app,ns):
    jobs=app.extensions['community_jobs']=Jobs(app,ns)
    def expire():
        while True:
            try:
                if jobs.path.exists():
                    with closing(jobs.db()):pass
            except Exception:app.logger.exception('Job expiration failed; retrying next hour')
            threading.Event().wait(3600)
    threading.Thread(target=expire,daemon=True,name='job-expiration').start()
