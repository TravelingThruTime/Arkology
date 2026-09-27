"""One resident inbox, retaining the forum DM API and importing its history once."""
import sqlite3,io,secrets,threading
from contextlib import closing
from pathlib import Path
from flask import jsonify,request,Response,send_file

def compress_message_image(raw):
    """Keep image format and PNG transparency; target at most 100,000 bytes."""
    from PIL import Image,ImageOps
    target=100000
    with Image.open(io.BytesIO(raw)) as source:
        if source.format not in ('JPEG','PNG') or source.width*source.height>25000000:raise ValueError('Invalid image')
        kind='jpg' if source.format=='JPEG' else 'png'
        source.load()
        im=ImageOps.exif_transpose(source).convert('RGB' if kind=='jpg' else 'RGBA')
        im.info.clear()
    aspect=im.width/im.height
    while True:
        for quality in ((92,85,75,65) if kind=='jpg' else (None,)):
            out=io.BytesIO()
            im.save(out,format='JPEG' if kind=='jpg' else 'PNG',optimize=True,**({'quality':quality} if quality else {}))
            payload=out.getvalue()
            if len(payload)<=target:return kind,payload
        # Only reduce dimensions when compression at this resolution is insufficient.
        scale=min(.9,(target/len(payload))**.5*.95)
        if aspect>=1:
            width=max(1,int(im.width*scale));size=(width,max(1,round(width/aspect)))
        else:
            height=max(1,int(im.height*scale));size=(max(1,round(height*aspect)),height)
        im=im.resize(size,Image.Resampling.LANCZOS)

class MessageError(ValueError):
    def __init__(self,text,status=400):super().__init__(text);self.status=status

class Messages:
    def __init__(self,app,ns):
        self.app,self.ns=app,ns;self.path=Path(ns['BASE_DIR'])/'messages.db';self.media=Path(ns.get('BULK_DATA',Path(ns['BASE_DIR'])/'Bulk Data'))/'Messages'
        app.add_url_rule('/messages','unified_inbox',self.page)
        app.add_url_rule('/viewmessages','viewmessages',lambda:self.page(True))
        app.add_url_rule('/api/messages/attachments/<int:aid>','message_attachment',self.file)
        app.add_url_rule('/messages/admin','unified_admin',lambda:self.page(True))
        for name in ('status','search','conversations','thread','send','block'):
            app.add_url_rule('/api/messages/'+name,'unified_'+name,lambda name=name:self.reply(name),methods=['POST'])
        for endpoint,action in [('forum_dm_send','send'),('forum_dm_messages','thread'),('forum_dm_conversations','conversations'),('forum_dm_unread_count','status')]:
            app.view_functions[endpoint]=lambda action=action:self.reply(action)
        @app.after_request
        def allow_portal_frame(response):
            if request.path in ('/messages','/messages/admin','/viewmessages'):
                response.headers['X-Frame-Options']='SAMEORIGIN'
                policy=response.headers.get('Content-Security-Policy','')
                response.headers['Content-Security-Policy']=policy.replace("frame-ancestors 'none'","frame-ancestors 'self'") if 'frame-ancestors' in policy else policy+"; frame-ancestors 'self'"
            return response
    def db(self):
        c=sqlite3.connect(self.path,timeout=20);c.row_factory=sqlite3.Row
        try:
            c.executescript('''CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,sender_res_id INTEGER NOT NULL,receiver_res_id INTEGER NOT NULL,content TEXT NOT NULL,read INTEGER NOT NULL DEFAULT 0,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,legacy_id INTEGER UNIQUE);
              CREATE INDEX IF NOT EXISTS messages_receiver ON messages(receiver_res_id,read);
              CREATE INDEX IF NOT EXISTS messages_pair ON messages(sender_res_id,receiver_res_id,id);
              CREATE TABLE IF NOT EXISTS message_attachments(id INTEGER PRIMARY KEY,message_id INTEGER NOT NULL,path TEXT NOT NULL,kind TEXT NOT NULL,expires_at TEXT NOT NULL,expired INTEGER NOT NULL DEFAULT 0);
              CREATE INDEX IF NOT EXISTS message_attachment_message ON message_attachments(message_id);
              CREATE TABLE IF NOT EXISTS message_upload_usage(res INTEGER NOT NULL,day TEXT NOT NULL,bytes INTEGER NOT NULL,PRIMARY KEY(res,day));
              CREATE TABLE IF NOT EXISTS message_meta(key TEXT PRIMARY KEY);
              CREATE TABLE IF NOT EXISTS message_access(id INTEGER PRIMARY KEY,viewer INTEGER,subject INTEGER,action TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP);''')
            c.execute('BEGIN IMMEDIATE')
            if not c.execute("SELECT 1 FROM message_meta WHERE key='forum_imported'").fetchone():
                old=Path(self.ns['FORUM_DB'])
                if old.exists():
                    with closing(sqlite3.connect(old)) as src:
                        if src.execute("SELECT 1 FROM sqlite_master WHERE name='forum_dms'").fetchone():
                            for row in src.execute('SELECT sender_res_id,receiver_res_id,content,COALESCE(read,0),created_at,id FROM forum_dms ORDER BY id'):
                                c.execute('INSERT OR IGNORE INTO messages(sender_res_id,receiver_res_id,content,read,created_at,legacy_id) VALUES(?,?,?,?,?,?)',row)
                c.execute("INSERT INTO message_meta VALUES('forum_imported')")
            c.commit();self.cleanup(c);return c
        except Exception:c.rollback();c.close();raise
    def block_db(self):
        c=self.ns['get_forum_db']()
        c.execute("CREATE TABLE IF NOT EXISTS forum_blocks(blocker_res_id INTEGER NOT NULL,blocked_res_id INTEGER NOT NULL,created_at TEXT DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(blocker_res_id,blocked_res_id))")
        c.commit();return c
    def cleanup(self,c):
        for row in c.execute("SELECT id,path FROM message_attachments WHERE expired=0 AND expires_at<=datetime('now')").fetchall():
            (self.media/Path(row['path']).name).unlink(missing_ok=True)
            c.execute('UPDATE message_attachments SET expired=1 WHERE id=?',(row['id'],))
        c.commit()
    def attachments(self,c,mid):
        return [dict(id=r['id'],kind=r['kind'],expired=bool(r['expired']),url='/api/messages/attachments/'+str(r['id']) if not r['expired'] else None) for r in c.execute('SELECT id,kind,expired FROM message_attachments WHERE message_id=?',(mid,))]
    def file(self,aid):
        try:
            rid=int(self.auth()['res_num'])
            with closing(self.db()) as c:
                row=c.execute('SELECT a.*,m.sender_res_id,m.receiver_res_id FROM message_attachments a JOIN messages m ON m.id=a.message_id WHERE a.id=?',(aid,)).fetchone()
                if not row:raise MessageError('Attachment not found.',404)
                if rid not in (row['sender_res_id'],row['receiver_res_id']):
                    if not self.can_view(rid):raise MessageError('Not authorized.',403)
                    c.execute('INSERT INTO message_access(viewer,subject,action) VALUES(?,?,?)',(rid,row['sender_res_id'],'attachment:'+str(aid)));c.commit()
                if row['expired']:raise MessageError('This attachment has expired.',410)
                path=self.media/Path(row['path']).name
                if not path.is_file():raise MessageError('Attachment not found.',404)
                response=send_file(path,mimetype={'jpg':'image/jpeg','png':'image/png','mp4':'video/mp4'}[row['kind']],conditional=True)
                response.headers['Cache-Control']='private, no-store'
                response.headers['X-Content-Type-Options']='nosniff'
                return response
        except MessageError as e:return jsonify(error=str(e)),e.status
    def prepare_uploads(self):
        uploads=[];total=0
        for f in request.files.getlist('attachments'):
            if not f.filename:continue
            raw=f.read(10*1024*1024+1);total+=len(raw)
            if total>20*1024*1024:raise MessageError('Maximum of 20MB/day per res#',413)
            ext=Path(f.filename).suffix.lower()
            if ext in ('.jpg','.jpeg','.png'):
                if len(raw)>2*1024*1024:raise MessageError('JPG/PNG files must be 2MB or smaller.',413)
                try:
                    kind,payload=compress_message_image(raw)
                except ImportError:raise MessageError('Image support is unavailable. Restart through ark.bat to complete image setup.',503)
                except Exception:raise MessageError('Upload a valid JPG or PNG image.')
                days=360
            elif ext=='.mp4':
                if len(raw)>10*1024*1024:raise MessageError('MP4 files must be 10MB or smaller.',413)
                # Validate the MP4 container instead of trusting the supplied filename.
                offset=0;boxes=set()
                while offset+8<=len(raw):
                    size=int.from_bytes(raw[offset:offset+4],'big');tag=raw[offset+4:offset+8];header=8
                    if size==1:
                        if offset+16>len(raw):break
                        size=int.from_bytes(raw[offset+8:offset+16],'big');header=16
                    elif size==0:size=len(raw)-offset
                    if size<header or offset+size>len(raw):break
                    boxes.add(tag);offset+=size
                if offset!=len(raw) or not {b'ftyp',b'moov',b'mdat'}.issubset(boxes):raise MessageError('Upload a valid MP4 video.')
                kind='mp4';payload=raw;days=30
            else:raise MessageError('Attachments must be JPG, PNG or MP4.')
            uploads.append((kind,payload,days))
        return uploads,total
    def auth(self):
        r=self.ns['_tax_authenticated_resident']({})
        if not r:raise MessageError('Sign in through the Citizen Portal.',401)
        return r
    def can_view(self,rid):
        if self.ns['_is_auditor_or_hexarchy'](rid,self.ns['SESSION_MARKER']):return True
        c=self.ns['_res_db']()
        if c is None:return False
        try:
            rows=c.execute('SELECT position,active FROM gov_employees WHERE res_num=?',(rid,)).fetchall()
            return any('judge' in str(row[0]).casefold() and str(row[1]).strip().casefold() in ('1','yes','y','true') for row in rows)
        except sqlite3.OperationalError:return False
        finally:c.close()
    def page(self,admin=False):
        try:
            resident=self.auth()
            if admin and not self.can_view(int(resident['res_num'])):raise MessageError('Only Hexarchy, auditors and judges may view resident message histories.',403)
            return Response((Path(self.ns['BASE_DIR'])/'templates/messages.html').read_text(encoding='utf-8'),mimetype='text/html')
        except MessageError as e:return Response(str(e),status=e.status,mimetype='text/plain')
    def person(self,rid):
        r=self.ns['_get_resident'](rid)
        return {'res':rid,'name':(' '.join(str(r.get(k) or '') for k in ('first_name','last_name')).strip() if r else '') or f'Res#{rid}'}
    def approved(self,r):return str(r.get('immigration_interview',r.get('immigration_approved')) or '').strip()=='1'
    def reply(self,action):
        try:
            r=self.auth();rid=int(r['res_num']);d=request.form if request.mimetype=='multipart/form-data' else (request.get_json(silent=True) or {})
            with closing(self.db()) as c:
                if action=='status':
                    count=c.execute('SELECT count(*) FROM messages WHERE receiver_res_id=? AND read=0',(rid,)).fetchone()[0]
                    return jsonify(count=count,can_send=self.approved(r),can_view=self.can_view(rid),me=self.person(rid))
                if action=='search':
                    if d.get('audit') and not self.can_view(rid):raise MessageError('Not authorized.',403)
                    q=str(d.get('query','')).strip().casefold()[:100]
                    if not q:return jsonify(residents=[])
                    rows=[]
                    candidates=self.ns['_get_all_active_residents']()
                    if d.get('audit'):
                        rc=self.ns['_res_db']()
                        if rc is not None:
                            try:candidates=[dict(row) for row in rc.execute('SELECT * FROM residents')]
                            finally:rc.close()
                    for candidate in candidates:
                        person={'res':int(candidate['res_num']),'name':(' '.join(str(candidate.get(k) or '') for k in ('first_name','last_name')).strip())}
                        if q.lstrip('#') in str(person['res']) or all(word in person['name'].casefold() for word in q.split()):rows.append(person)
                    rows.sort(key=lambda x:(str(x['res'])!=q.lstrip('#'),not x['name'].casefold().startswith(q),x['name']))
                    return jsonify(residents=rows[:30])
                audit=d.get('audit') is True
                subject=int(d.get('subject',rid)) if audit else rid
                if audit:
                    if not self.can_view(rid):raise MessageError('Only Hexarchy, auditors and judges may view message histories.',403)
                    if not self.ns['_get_resident'](subject):raise MessageError('Resident not found.',404)
                    c.execute('INSERT INTO message_access(viewer,subject,action) VALUES(?,?,?)',(rid,subject,action));c.commit()
                if action=='block':
                    if audit:raise MessageError('The administration view is read-only.',403)
                    other=int(d.get('otherResId',0));blocked=d.get('blocked')
                    if type(blocked) is not bool:raise MessageError('Choose Block or Unblock.')
                    if other==rid or not self.ns['_get_resident'](other):raise MessageError('Choose another resident.')
                    with closing(self.block_db()) as f:
                        if blocked:
                            f.execute('INSERT OR IGNORE INTO forum_blocks(blocker_res_id,blocked_res_id) VALUES(?,?)',(rid,other))
                        else:f.execute('DELETE FROM forum_blocks WHERE blocker_res_id=? AND blocked_res_id=?',(rid,other))
                        f.commit()
                    return jsonify(success=True,blocked=blocked)
                if action=='send':
                    if audit:raise MessageError('The administration view is read-only.',403)
                    if not self.approved(r):raise MessageError('You must pass the immigration interview before sending messages.',403)
                    other=int(d.get('receiverResId',0));body=str(d.get('content','')).strip()
                    if other==rid:raise MessageError('Choose another resident.')
                    receiver=self.ns['_get_resident'](other)
                    if not receiver or not self.ns['is_active'](receiver.get('alive')):raise MessageError('Resident not found.',404)
                    uploads,total=self.prepare_uploads()
                    if (not body and not uploads) or len(body)>500:raise MessageError('Add a message (up to 500 characters) or an attachment.')
                    with closing(self.block_db()) as f:
                        if f.execute('SELECT 1 FROM forum_blocks WHERE (blocker_res_id=? AND blocked_res_id=?) OR (blocker_res_id=? AND blocked_res_id=?)',(other,rid,rid,other)).fetchone():raise MessageError('Messaging is blocked for this conversation.',403)
                    saved=[]
                    try:
                        c.execute('BEGIN IMMEDIATE')
                        used=c.execute("SELECT bytes FROM message_upload_usage WHERE res=? AND day=date('now')",(rid,)).fetchone()
                        if total+(used[0] if used else 0)>20*1024*1024:raise MessageError('Maximum of 20MB/day per res#',413)
                        mid=c.execute('INSERT INTO messages(sender_res_id,receiver_res_id,content) VALUES(?,?,?)',(rid,other,body)).lastrowid
                        for kind,payload,days in uploads:
                            self.media.mkdir(parents=True,exist_ok=True);name=secrets.token_hex(20)+'.'+kind;path=self.media/name;path.write_bytes(payload);saved.append(path)
                            c.execute("INSERT INTO message_attachments(message_id,path,kind,expires_at) VALUES(?,?,?,datetime('now',?))",(mid,name,kind,f'+{days} days'))
                        if total:c.execute("INSERT INTO message_upload_usage(res,day,bytes) VALUES(?,date('now'),?) ON CONFLICT(res,day) DO UPDATE SET bytes=bytes+excluded.bytes",(rid,total))
                        c.commit()
                    except Exception:
                        c.rollback()
                        for path in saved:path.unlink(missing_ok=True)
                        raise
                    return jsonify(success=True)
                if action=='conversations':
                    rows=c.execute('''SELECT m.* FROM messages m JOIN (
                      SELECT MAX(id) id FROM messages WHERE sender_res_id=? OR receiver_res_id=?
                      GROUP BY CASE WHEN sender_res_id=? THEN receiver_res_id ELSE sender_res_id END
                    ) latest ON latest.id=m.id ORDER BY m.id DESC''',(subject,subject,subject)).fetchall()
                    result=[];query=str(d.get('query','')).strip().casefold()[:200]
                    for row in rows:
                        other=row['receiver_res_id'] if row['sender_res_id']==subject else row['sender_res_id']
                        snippet=''
                        if query:
                            # instr treats % and _ as ordinary search characters.
                            match=c.execute('SELECT content FROM messages WHERE ((sender_res_id=? AND receiver_res_id=?) OR (sender_res_id=? AND receiver_res_id=?)) AND instr(lower(content),?)>0 ORDER BY id DESC LIMIT 1',(subject,other,other,subject,query)).fetchone()
                            if not match:continue
                            snippet=match[0]
                        unread=c.execute('SELECT count(*) FROM messages WHERE sender_res_id=? AND receiver_res_id=? AND read=0',(other,subject)).fetchone()[0]
                        result.append(dict(other_res_id=other,other_username=self.person(other)['name'],other_profile=None,last_message=row['content'] or '[Attachment]',match_snippet=snippet,last_time=row['created_at'],unread_count=unread))
                    return jsonify(conversations=result,subject=self.person(subject))
                if action=='thread':
                    other=int(d.get('otherResId',0));before=int(d.get('before') or 9223372036854775807)
                    rows=c.execute('''SELECT * FROM messages WHERE ((sender_res_id=? AND receiver_res_id=?) OR (sender_res_id=? AND receiver_res_id=?)) AND id<? ORDER BY id DESC LIMIT 100''',(subject,other,other,subject,before)).fetchall()
                    if not audit and rows:
                        c.executemany('UPDATE messages SET read=1 WHERE id=? AND receiver_res_id=?',[(row['id'],rid) for row in rows]);c.commit()
                    with closing(self.block_db()) as f:
                        blocked=bool(f.execute('SELECT 1 FROM forum_blocks WHERE blocker_res_id=? AND blocked_res_id=?',(subject,other)).fetchone())
                    return jsonify(blocked=blocked,messages=[dict(row,attachments=self.attachments(c,row['id'])) for row in reversed(rows)],other=self.person(other),before=rows[-1]['id'] if len(rows)==100 else None)
            raise MessageError('Unknown action.')
        except MessageError as e:return jsonify(error=str(e)),e.status
        except (ValueError,TypeError):return jsonify(error='Enter a valid resident number.'),400
        except Exception:
            self.app.logger.exception('Unified messages failed')
            return jsonify(error='Messages are temporarily unavailable.'),503

def install_unified_messages(app,ns):
    service=app.extensions['unified_messages']=Messages(app,ns)
    def expire():
        while True:
            try:
                if service.path.exists():
                    with closing(service.db()):pass
            except Exception:app.logger.exception('Message attachment expiration failed; retrying next hour')
            threading.Event().wait(3600)
    threading.Thread(target=expire,daemon=True,name='message-expiration').start()
