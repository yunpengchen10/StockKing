"""Isolated fake-tape tests. No real notifications, DB, browser, or network."""
import sys,sqlite3,json,unittest
from pathlib import Path
from unittest.mock import patch,Mock
from datetime import datetime,timedelta
from contextlib import closing
base=Path(__file__).resolve().parents[1]/'monitor'
sys.path[:0]=[str(base/'watch-v1'),str(base)]
import os
os.environ['APPDATA']=os.environ['LOCALAPPDATA']=str(base.parent/'tests'/'nonexistent')
import watch_main as w
from watch import rotation as v
def deny(event,args):
    if event in ('socket.connect','subprocess.Popen','os.startfile','os.system'):raise AssertionError(event)
    if event=='sqlite3.connect' and args[0]!=':memory:':raise AssertionError('live store')
sys.addaudithook(deny)
t=datetime.fromisoformat('2026-12-17T10:16:20+08:00')
slot=t.isoformat(timespec='minutes')
ts=t.isoformat()
codes=[str(600001+i) for i in range(15)]
sample=[str(601001+i) for i in range(300)]
industries={c:'行业'+str(i) for i,c in enumerate(codes)}
def quote(c):
    return dict(code=c,name='样本',source='tencent',source_time=ts,price=10.2,pre_close=10.,
                open_price=10.,low=9.9,high=10.3,volume=100000,amount=1010000,limit_down=9,limit_up=11,
                bid1=10.19,ask1=10.21,ask_size=600)
def bars():
    m=t.replace(second=0).isoformat()
    return dict(prices=[10.,10.12,10.17,10.12,10.11,10.2],bar_time=m,
                flow3=500,flow5=800,flow15=1200,flow_time=m)
def inputs():
    o=dict(firstAt=ts,detailAt=ts,endAt=ts,order=codes,industries=industries.copy(),
           close=dict.fromkeys(codes,10.),sample=sample,groups={i:sample[:25] for i in industries.values()},
           prior={},universe=3000,quotes={c:quote(c) for c in codes+sample},
           minutes={c:bars() for c in codes},final={c:quote(c) for c in codes})
    ctx=dict(base=1,held=0,seen=[],skip={},unavailable='',quality=dict.fromkeys(codes,3),
             conflicts={c:[] for c in codes},allocation=dict(state=0,equity=100000,room=90000,
                                                        peak=100000,residual=100000))
    return o,ctx
def run(o,x):
    info=v.initial(t,x['seen']);info.update(close='2026-12-16')
    out,_=v.decide(o,x,info)
    return [i['code'] for i in out],info
class TestRotation(unittest.TestCase):
    def test_completed_empty_day(self):
        o,x=inputs()
        o.update(order=[],industries={},sample=[],groups={},quotes={},minutes={},final={})
        out,info=run(o,x)
        self.assertFalse(out)
        self.assertEqual((info['status'],info['checked'],info['candidates']),('reviewed',0,0))
        self.assertIn('收盘筛选无候选',info['reason'])
        o['order']=codes
        self.assertEqual(run(o,x)[1]['status'],'no_current_candidates')
    def test_all_and_last(self):
        o,x=inputs()
        for c in codes[:-1]:o['quotes'][c]['price']=10.
        a,i=run(o,x)
        self.assertEqual(a,codes[-1:])
        self.assertEqual((i['checked'],i['qualified'],i['cap']),(15,1,1))
        self.assertEqual(i['rejections'],{'未高于开盘价':14})
    def test_score_and_risk(self):
        o,x=inputs()
        o['minutes'][codes[0]]['flow3']=1
        a,i=run(o,x)
        self.assertEqual(a,codes[1:2])
        o['prior']=dict.fromkeys(sample,10.1)
        a,i=run(o,x)
        self.assertEqual(i['cap'],2)
        self.assertEqual(i['mode'],'均衡')
        x['base']=2
        x['allocation']['equity']=200000;x['allocation']['room']=180000;x['allocation']['residual']=200000
        a,i=run(o,x)
        self.assertEqual((i['mode'],i['cap']),('积极',3))
        o['prior']=dict.fromkeys(sample,10.4)
        a,i=run(o,x)
        self.assertEqual((i['mode'],i['cap']),('保守',1))
        self.assertFalse(a)
    def test_real_holdings_not_notices(self):
        o,x=inputs()
        x['seen']=codes[:1]
        self.assertFalse(run(o,x)[0])
        x['base']=2
        self.assertEqual(run(o,x)[0],codes[1:2])
        self.assertEqual(run(o,x)[1]['primary'][0]['amount'],49980)
        x['skip']={codes[1]:'已登记持仓'}
        self.assertEqual(run(o,x)[0],codes[2:3])
        x['held']=5
        self.assertFalse(run(o,x)[0])
    def test_skip_unaffordable(self):
        o,x=inputs()
        x['allocation']['room']=10100
        self.assertFalse(run(o,x)[0])
        x['allocation']['room']=10220
        self.assertEqual(run(o,x)[0],codes[:1])
        x['unavailable']='预算无效'
        self.assertFalse(run(o,x)[0])
    def test_no_displacement(self):
        o,x=inputs()
        x['base']=2
        x['conflicts'][codes[0]].append(codes[1])
        o['industries'][codes[2]]=o['industries'][codes[0]]
        self.assertEqual(run(o,x)[0],[codes[0],codes[3]])
        o['quotes'][codes[0]]['price']=9.99
        self.assertEqual(run(o,x)[0],codes[1:3])
    def test_safeguards(self):
        o,x=inputs()
        o['quotes'][codes[0]]['high']=11.
        o['quotes'][codes[1]]['source_time']=(t-timedelta(seconds=35)).isoformat()
        o['minutes'][codes[2]]['flow5']=0
        o['minutes'][codes[3]]['prices']=[10,10,10]
        o['minutes'][codes[4]]['flow_time']=None
        o['final'][codes[5]]['source_time']=(t-timedelta(seconds=21)).isoformat()
        del o['industries'][codes[6]]
        o['final'][codes[7]]['bid1']=0
        self.assertEqual(run(o,x)[0],codes[8:9])
        for c in sample[:75]:del o['quotes'][c]
        a,i=run(o,x)
        self.assertFalse(a)
        self.assertEqual(i['status'],'insufficient_market')
    def test_replay_checks(self):
        o,x=inputs()
        event=dict(strategy=v.VERSION,close='2026-12-16',obs=o,context=x,expected=codes[:1])
        with closing(sqlite3.connect(':memory:')) as db:
            v.archive(db,slot,event)
            _,d,b=db.execute("SELECT * FROM replay_440_v2").fetchone()
            self.assertTrue(v.replay(slot,d,b)['consistent'])
            with self.assertRaises(ValueError):v.replay(slot,'wrong',b)
    def test_minute_cutoff(self):
        rows=[dict(day=t.replace(second=0,minute=i).strftime('%Y-%m-%d %H:%M:%S'),
              open=10,high=11,low=9,close=10,volume=100,amount=1000) for i in range(11,18)]
        rows[-1]['close']=99
        def parsed():return v.completed_bars(b'=(' + json.dumps(rows).encode()+b');',t)
        self.assertEqual(parsed(),([10.]*6,t.replace(second=0)))
        rows[2]['volume']=0
        self.assertEqual(parsed(),([],None))
        rows.append(rows[0])
        with self.assertRaises(ValueError):parsed()
    def test_transactional_quota(self):
        o,x=inputs()
        info=v.initial(t,set());info['close']='2026-12-16'
        items,_=v.decide(o,x,info)
        sink=Mock(return_value={'status':'submitted','submitted':True})
        with closing(sqlite3.connect(':memory:')) as db,patch.object(w,'same_version',return_value=True),patch.object(w,'APP',base):
            w.table(db)
            db.execute('INSERT INTO notices VALUES(?,?,?,?)',('2026-12-17','600000','earlier','pending'));db.commit()
            self.assertEqual(w.submit(db,items,slot,info,sink,lambda:t,version='a')['status'],'quota_changed')
            sink.assert_not_called()
            info['cap']=2
            self.assertTrue(w.submit(db,items,slot,info,sink,lambda:t,version='a')['submitted'])
            self.assertEqual(sink.call_count,1)
            doc=json.loads(db.execute('SELECT document FROM transmissions').fetchone()[0])
            self.assertEqual(doc['strategy'],v.VERSION)
            self.assertEqual(doc['items'][0]['dailyRank'],1)
if __name__=='__main__':unittest.main()
