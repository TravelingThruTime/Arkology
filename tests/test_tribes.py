import datetime as dt
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from tribes import TribeService,TribeError,ROLES,WEEK,install_tribes,youtube_id
from ark_security import hash_password,install_security,resident_auth
from flask import Flask


class TribeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.clock=[1800000000.0]
        self.people={i:dict(res_num=i,first_name='Member',last_name=str(i),sex='Female' if i%2==0 else 'Male',alive=1) for i in range(1,13)}
        self.s=TribeService(self.temp.name,lambda rid:self.people.get(rid),lambda x:x==1,lambda:self.clock[0])
        self.t=self.s.create(1,dict(members=[1,2,3,4,5,6],address='Shared home'))['id']

    def tearDown(self):self.temp.cleanup()
    def error(self,status,call):
        with self.assertRaises(TribeError) as raised:call()
        self.assertEqual(raised.exception.status,status)
    def direct(self):
        for rid in (1,2,3,4):self.s.preference(self.t,rid,{'mode':'direct'})
    def open(self):
        self.s.force(self.t,1);self.s.force(self.t,2)
    def close(self):self.clock[0]+=WEEK+1;self.s.resolve_due()

    def test_create_private_lists_and_creator_chief(self):
        self.assertEqual(len(self.s.listing(1)),1);self.assertEqual(self.s.listing(7),[])
        self.error(404,lambda:self.s.detail(self.t,7))
        detail=self.s.detail(self.t,1)
        self.assertEqual(next(r['res'] for r in detail['roles'] if r['role']=='chief'),1)
        self.error(400,lambda:self.s.create(1,dict(members=[1,1],address='A')))
        self.error(400,lambda:self.s.create(1,dict(members=[1,99],address='A')))
        self.error(400,lambda:self.s.create(1,dict(members=[1,2],address='')))

    def test_shared_roles_permissions_removal_and_restart(self):
        for rid in (2,3,3): self.s.assign(self.t,1,dict(role='treasurer',res=rid))
        self.assertEqual([p['res'] for p in self.s.role_page(self.t,1,'treasurer')['people']],[2,3])
        self.s.role_edit(self.t,3,'treasurer',dict(slogan='Shared',description='Profile'))
        self.assertTrue(self.s.role_page(self.t,3,'treasurer')['editable'])
        self.error(403,lambda:self.s.remove_role(self.t,3,dict(role='treasurer',res=2)))
        self.s.remove_role(self.t,1,dict(role='treasurer',res=2))
        self.assertFalse(self.s.role_page(self.t,2,'treasurer')['editable'])
        self.assertEqual(self.s.role_page(self.t,1,'treasurer')['slogan'],'Shared')
        restarted=TribeService(self.temp.name,lambda rid:self.people.get(rid),lambda x:x==1,lambda:self.clock[0])
        self.assertEqual([p['res'] for p in restarted.role_page(self.t,1,'treasurer')['people']],[3])
        self.assertEqual(len(restarted.detail(self.t,1)['members']),6)
        self.s.assign(self.t,1,dict(role='treasurer',res=4))
        self.s.leave(self.t,4)
        self.assertEqual([p['res'] for p in self.s.role_page(self.t,1,'treasurer')['people']],[3])

    def test_multiple_chiefs_and_elected_mothers(self):
        self.s.assign(self.t,1,dict(role='chief',res=3))
        self.s.assign(self.t,3,dict(role='chef',res=2))
        self.open(); self.s.vote(self.t,1,dict(res=2)); self.close()
        self.open(); self.s.vote(self.t,1,dict(res=4)); self.close()
        self.assertEqual({p['res'] for p in self.s.role_page(self.t,1,'tribe_mother')['people']},{2,4})

    def test_removal_uses_other_members_only(self):
        tid=self.s.create(1,dict(members=list(range(1,8)),address='Seven members'))['id']
        self.s.kick(tid,1,dict(res=7))
        self.error(403,lambda:self.s.kick_vote(tid,7))
        state=self.s.detail(tid,7)['kickElection']
        self.assertEqual((state['eligible'],state['threshold'],state['canVote']),(6,5,False))
        for rid in range(1,6): self.s.kick_vote(tid,rid)
        self.assertEqual(self.s.detail(tid,1)['kickElection']['cast'],5)
        self.close()
        self.assertNotIn(7,[m['res'] for m in self.s.detail(tid,1)['members']])

    def test_removal_ignores_old_self_vote(self):
        tid=self.s.create(1,dict(members=list(range(1,8)),address='Seven members'))['id']
        self.s.kick(tid,1,dict(res=7))
        for rid in range(1,5): self.s.kick_vote(tid,rid)
        with self.s.db(True) as c:
            election=c.execute('SELECT id FROM kick_elections WHERE tribe=?',(tid,)).fetchone()[0]
            c.execute('INSERT INTO kick_ballots VALUES (?,?)',(election,7))
        self.assertEqual(self.s.detail(tid,1)['kickElection']['cast'],4)
        self.close()
        self.assertIn(7,[m['res'] for m in self.s.detail(tid,1)['members']])

    def test_tribe_name_cover_and_chief_edit(self):
        from PIL import Image
        out=io.BytesIO(); Image.new('RGB',(10,10),'green').save(out,'JPEG')
        tid=self.s.create(1,dict(members=[1,2],name='Green Hearth',address='Oak Road'),out.getvalue())['id']
        listed=self.s.listing(1)[0]
        self.assertEqual(listed['name'],'Green Hearth'); self.assertTrue(listed['cover'].endswith('/cover'))
        self.s.edit(tid,1,dict(name='New Hearth',address='Pine Road'))
        detail=self.s.detail(tid,1); self.assertEqual(detail['name'],'New Hearth'); self.assertEqual(detail['address'],'Pine Road'); self.assertTrue(detail['cover'])
        self.error(403,lambda:self.s.edit(tid,2,dict(name='Nope',address='Nope')))

    def test_female_creator_and_multiple_roles(self):
        tid=self.s.create(2,dict(members=[2,3],address='Another home'))['id']
        self.assertEqual(next(r['res'] for r in self.s.detail(tid,2)['roles'] if r['role']=='chief'),2)
        for role in ('chef','healer','treasurer'):self.s.assign(self.t,1,dict(role=role,res=2))
        roles=next(m['roles'] for m in self.s.detail(self.t,2)['members'] if m['res']==2)
        self.assertEqual(set(roles),{'chef','healer','treasurer'})
        self.error(403,lambda:self.s.assign(self.t,1,dict(role='tribe_mother',res=2)))
        self.error(403,lambda:self.s.assign(self.t,3,dict(role='chef',res=3)))
        self.error(404,lambda:self.s.assign(self.t,1,dict(role='chef',res=7)))

    def test_salaries_chief_or_treasurer_only(self):
        self.s.salary(self.t,1,dict(res=2,salary='123.45'))
        self.error(403,lambda:self.s.salary(self.t,2,dict(res=1,salary=999)))
        self.s.assign(self.t,1,dict(role='treasurer',res=2))
        self.s.salary(self.t,2,dict(res=1,salary='200.00'))
        for value in ('NaN','Infinity','-1','1.001'):
            self.error(400,lambda value=value:self.s.salary(self.t,1,dict(res=2,salary=value)))
        self.assertEqual(next(m['salary'] for m in self.s.detail(self.t,1)['members'] if m['res']==2),123.45)

    def test_role_profile_only_assignee(self):
        self.s.assign(self.t,1,dict(role='chef',res=2))
        self.s.role_edit(self.t,2,'chef',dict(slogan='Shared meals',description='Together'))
        self.error(403,lambda:self.s.role_edit(self.t,1,'chef',dict(slogan='Override')))
        self.s.assign(self.t,1,dict(role='chef',res=3))
        self.assertTrue(self.s.role_page(self.t,2,'chef')['editable'])
        self.s.remove_role(self.t,1,dict(role='chef',res=2))
        self.error(403,lambda:self.s.role_edit(self.t,2,'chef',dict(slogan='Former role')))
        self.assertTrue(self.s.role_page(self.t,3,'chef')['editable'])

    def test_anonymous_ratings_and_monthly_comment_quota(self):
        self.s.feedback(self.t,2,'chief',dict(kind='rating',score=8))
        self.s.feedback(self.t,2,'chief',dict(kind='rating',score=10))
        for _ in range(3):self.s.feedback(self.t,2,'chief',dict(kind='comment',body='Feedback'))
        self.error(429,lambda:self.s.feedback(self.t,2,'chief',dict(kind='comment',body='Fourth')))
        page=self.s.role_page(self.t,1,'chief')
        self.assertEqual(page['rating'],10);self.assertEqual(page['ratingCount'],1)
        self.assertTrue(all('res' not in c for c in page['comments']))
        self.error(400,lambda:self.s.feedback(self.t,2,'chief',dict(kind='rating',score=11)))
        now=dt.datetime.fromtimestamp(self.clock[0],dt.timezone.utc)
        next_month=(now.replace(day=28)+dt.timedelta(days=4)).replace(day=1)
        self.clock[0]=next_month.timestamp()
        self.s.feedback(self.t,2,'chief',dict(kind='comment',body='New month'))

    def test_concurrent_comment_limit(self):
        def post(_):
            try:self.s.feedback(self.t,2,'chief',dict(kind='comment',body='Feedback'));return 200
            except TribeError as e:return e.status
        with ThreadPoolExecutor(max_workers=5) as pool:results=list(pool.map(post,range(5)))
        self.assertEqual(results.count(200),3);self.assertEqual(results.count(429),2)

    def test_meetings_order_limits_and_youtube(self):
        future=dt.datetime.fromtimestamp(self.clock[0]+3600,dt.timezone.utc).isoformat()
        past=dt.datetime.fromtimestamp(self.clock[0]-3600,dt.timezone.utc).isoformat()
        self.s.meeting(self.t,1,dict(title='Upcoming',description='Agenda',date=future))
        self.s.meeting(self.t,1,dict(title='Recorded',date=past,youtube='https://youtu.be/abcdefghijk'))
        self.error(403,lambda:self.s.meeting(self.t,2,dict(title='No',date=future)))
        self.error(400,lambda:self.s.meeting(self.t,1,dict(title='X'*181,date=future)))
        self.error(400,lambda:self.s.meeting(self.t,1,dict(title='X',description='X'*1201,date=future)))
        self.error(400,lambda:self.s.meeting(self.t,1,dict(title='Bad URL',date=past,youtube='https://example.com/abcdefghijk')))
        self.assertEqual(self.s.detail(self.t,1)['meetings'][0]['title'],'Recorded')
        self.assertEqual(youtube_id('https://www.youtube.com/watch?v=abcdefghijk'),'abcdefghijk')

    def test_event_planner_only_and_cross_tribe_edit_denied(self):
        self.s.assign(self.t,1,dict(role='event_planner',res=2))
        data=dict(title='Shared dinner',description='Bring food',date='2030-01-01T18:00:00Z',ends='2030-01-01T19:00:00Z')
        self.error(403,lambda:self.s.event(self.t,1,data))
        self.s.event(self.t,2,data);event=self.s.detail(self.t,1)['events'][0]
        other=self.s.create(3,dict(members=[3,4],address='Other'))['id']
        self.s.assign(other,3,dict(role='event_planner',res=3))
        self.error(404,lambda:self.s.event(other,3,{**data,'id':event['id']}))
        self.s.event(self.t,2,{'id':event['id']},True)
        self.assertEqual(self.s.detail(self.t,1)['events'],[])

    def test_preference_majority_and_tie_retains_mode(self):
        for rid in (1,2,3):self.s.preference(self.t,rid,dict(mode='direct'))
        self.assertEqual(self.s.detail(self.t,1)['mode'],'proxy')
        self.s.preference(self.t,4,dict(mode='direct'))
        self.assertEqual(self.s.detail(self.t,1)['mode'],'direct')
        self.s.preference(self.t,4,dict(mode='proxy'))
        self.assertEqual(self.s.detail(self.t,1)['mode'],'direct')

    def test_force_threshold_remove_and_no_double_request(self):
        self.s.force(self.t,1);self.s.force(self.t,1)
        self.assertIsNone(self.s.detail(self.t,1)['election'])
        self.assertEqual(self.s.detail(self.t,1)['requests'],1)
        self.s.force(self.t,1,True);self.assertEqual(self.s.detail(self.t,1)['requests'],0)
        self.open();e=self.s.detail(self.t,1)['election']
        self.assertEqual(e['closes']-e['opened'],WEEK)
        self.error(409,lambda:self.s.force(self.t,1,True))

    def test_direct_chief_gender_neutral_and_automatic_resolution(self):
        self.direct();self.open();self.s.vote(self.t,1,dict(res=2));self.s.vote(self.t,3,dict(res=2))
        self.close();state=self.s.detail(self.t,1)
        self.assertEqual(next(r['res'] for r in state['roles'] if r['role']=='chief'),2)
        self.assertIsNone(state['election']);self.assertEqual(state['requests'],0)
        self.s.resolve_due();self.assertEqual(len(self.s.detail(self.t,1)['history']),1)

    def test_proxy_female_mother_then_male_chief_appointment(self):
        self.open();self.error(400,lambda:self.s.vote(self.t,1,dict(res=3)))
        self.s.vote(self.t,1,dict(res=2));self.close()
        self.error(400,lambda:self.s.assign(self.t,2,dict(res=4),True))
        self.s.assign(self.t,2,dict(res=3),True)
        state=self.s.detail(self.t,1)
        self.assertEqual({r['res'] for r in state['roles'] if r['role']=='chief'},{1,3})
        self.assertEqual(next(r['res'] for r in state['roles'] if r['role']=='tribe_mother'),2)

    def test_election_mode_frozen_and_vote_changes_count_once(self):
        self.open();self.direct()
        self.error(400,lambda:self.s.vote(self.t,1,dict(res=3)))
        self.s.vote(self.t,1,dict(res=2));self.s.vote(self.t,1,dict(res=4))
        self.assertEqual(self.s.detail(self.t,1)['election']['cast'],1)
        self.close();self.assertEqual(self.s.detail(self.t,1)['history'][0]['result']['winner']['res'],4)

    def test_tie_no_votes_nonmember_and_expired_vote(self):
        self.open();self.error(404,lambda:self.s.vote(self.t,1,dict(res=8)))
        self.s.vote(self.t,1,dict(res=2));self.s.vote(self.t,2,dict(res=4));self.close()
        self.assertEqual(self.s.detail(self.t,1)['history'][0]['result']['outcome'],'tie')
        self.open();self.close();self.assertEqual(self.s.detail(self.t,1)['history'][0]['result']['outcome'],'no_valid_votes')
        self.error(409,lambda:self.s.vote(self.t,1,dict(res=2)))

    def test_restart_recovers_due_election_without_page_visit(self):
        self.open();self.s.vote(self.t,1,dict(res=2));self.clock[0]+=WEEK+1
        restarted=TribeService(self.temp.name,lambda rid:self.people.get(rid),lambda x:x==1,lambda:self.clock[0])
        restarted.start_scheduler()
        import time
        for _ in range(40):
            with restarted.db() as c:status=c.execute('SELECT status FROM elections').fetchone()[0]
            if status=='closed':break
            time.sleep(.05)
        restarted.stop.set();restarted.worker.join(2)
        self.assertEqual(status,'closed')


class TribeRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.password=hash_password('synthetic-long-password')
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.people={i:dict(res_num=i,first_name='Member',last_name=str(i),sex='Female' if i==2 else 'Male',alive=1,password=self.password) for i in (1,2,3)}
        self.app=Flask(__name__);self.app.config['TESTING']=True
        ns={'BASE_DIR':self.temp.name,'_get_resident':lambda rid:self.people.get(rid),'is_active':lambda a:a==1,'_is_hexarchy_only':lambda *args:False}
        ns['_auth_resident']=lambda rid,pw:resident_auth(ns['_get_resident'],ns['is_active'],rid,pw)
        self.env=patch.dict('os.environ',{'ARK_PUBLIC_ORIGIN':'https://localhost'});self.env.start()
        self.s=install_tribes(self.app,ns);install_security(self.app,ns)
        self.t=self.s.create(1,dict(members=[1,2],address='Private'))['id']
        self.client=self.app.test_client();self.login(1)
    def tearDown(self):self.env.stop();self.temp.cleanup()
    def login(self,rid):
        from ark_security import credential_version
        token=self.app.extensions['ark_security'].issue(rid,credential_version(self.password))
        self.client.set_cookie('ark_session',token,domain='localhost')
    def call(self,path,method='GET',**kwargs):return self.client.open('/api/tribes'+path,method=method,base_url='https://localhost',headers={'X-Ark-Request':'1'},**kwargs)
    def test_session_auth_and_private_scope(self):
        self.login(3);self.assertEqual(self.call('').json['tribes'],[])
        self.assertEqual(self.call('/'+str(self.t)).status_code,404)

    def test_leave_requires_typed_confirmation(self):
        for data in ({},{'confirmation':'yes'}):
            self.assertEqual(self.call(f'/{self.t}/leave','POST',json=data).status_code,400)
        self.assertEqual(self.call(f'/{self.t}').status_code,200)
        self.assertEqual(self.call(f'/{self.t}/leave','POST',json={'confirmation':'leave'}).status_code,200)
        self.assertEqual(self.call(f'/{self.t}').status_code,404)
        self.client.delete_cookie('ark_session');self.assertEqual(self.call('').status_code,401)
    def test_jpg_slots_access_and_actual_content_validation(self):
        from PIL import Image
        out=io.BytesIO();Image.new('RGB',(10,10),'blue').save(out,'JPEG');raw=out.getvalue()
        def upload(slot,content=raw):return self.call(f'/{self.t}/roles/chief/media','POST',data={'kind':'jpg','slot':str(slot),'file':(io.BytesIO(content),'image.jpg')},content_type='multipart/form-data')
        for slot in range(1,7):self.assertEqual(upload(slot).status_code,200)
        self.assertEqual(upload(7).status_code,400);self.assertEqual(upload(1,b'not an image').status_code,400)
        media=self.call(f'/{self.t}/roles/chief').json['media'];self.assertEqual(len(media),6)
        ident=media[0]['id'];response=self.call(f'/{self.t}/media/{ident}');self.assertEqual(response.status_code,200);response.close()
        self.login(3);self.assertEqual(self.call(f'/{self.t}/media/{ident}').status_code,404)
        self.login(2);self.assertEqual(upload(1).status_code,403)
        self.assertEqual(self.call(f'/{self.t}/media/{ident}','DELETE').status_code,403)
        self.login(1);self.assertEqual(self.call(f'/{self.t}/media/{ident}','DELETE').status_code,200)

    def test_cover_route_and_chief_edit_route(self):
        from PIL import Image
        out=io.BytesIO(); Image.new('RGB',(10,10),'red').save(out,'JPEG'); raw=out.getvalue()
        response=self.client.post('/api/tribes',base_url='https://localhost',headers={'X-Ark-Request':'1'},data={'name':'Route Tribe','address':'Route Home','members':['1','2'],'cover':(io.BytesIO(raw),'cover.jpg')},content_type='multipart/form-data')
        self.assertEqual(response.status_code,200); tid=response.json['id']
        self.assertEqual(self.call(f'/{tid}/cover').status_code,200)
        response=self.client.post(f'/api/tribes/{tid}/edit',base_url='https://localhost',headers={'X-Ark-Request':'1'},data={'name':'Edited Route Tribe','address':'Edited Home'},content_type='multipart/form-data')
        self.assertEqual(response.status_code,200); self.assertEqual(self.call(f'/{tid}').json['name'],'Edited Route Tribe')
        self.login(2); response=self.client.post(f'/api/tribes/{tid}/edit',base_url='https://localhost',headers={'X-Ark-Request':'1'},data={'name':'Denied','address':'Denied'},content_type='multipart/form-data'); self.assertEqual(response.status_code,403)
    def test_invalid_mp4_and_cross_origin_rejected(self):
        response=self.call(f'/{self.t}/roles/chief/media','POST',data={'kind':'mp4','slot':'1','file':(io.BytesIO(b'bad video'),'v.mp4')},content_type='multipart/form-data')
        self.assertEqual(response.status_code,400)
        response=self.client.post('/api/tribes',json={},base_url='https://localhost',headers={'Origin':'https://untrusted.example','X-Ark-Request':'1'})
        self.assertEqual(response.status_code,403)


if __name__=='__main__':unittest.main(verbosity=2)
