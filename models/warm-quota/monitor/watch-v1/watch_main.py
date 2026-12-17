"""Independent, user-session Windows task for Stock King. No desktop GUI launch."""
import sys,os,sqlite3,json,traceback
from pathlib import Path
from datetime import timedelta
from contextlib import closing
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
sys.path.append(str(HERE.parent))
from watch.review import APP,HOME,REPORTS,session,clock,send_notice,fresh,stamp
from watch import rotation

from index_switch import pilot
from index_switch.registered import same_version

def jsonstr(x):
    return json.dumps(x,ensure_ascii=False,allow_nan=False,separators=(',',':'))

def table(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS reviews (
        slot TEXT PRIMARY KEY, at TEXT NOT NULL, status TEXT NOT NULL, info TEXT, snapshot TEXT);
    CREATE TABLE IF NOT EXISTS notices (
        day TEXT NOT NULL, code TEXT NOT NULL, slot TEXT NOT NULL, status TEXT NOT NULL,
        PRIMARY KEY(day,code));
    CREATE TABLE IF NOT EXISTS transmissions (
        slot TEXT PRIMARY KEY, document TEXT NOT NULL, receipt TEXT NOT NULL);
    """)

def collect(db):
    raw=db.execute("SELECT document,receipt FROM transmissions ORDER BY slot")
    return [json.loads(doc) for doc,res in raw if json.loads(res).get('submitted') is True]

def review_slot(t):
    if not session(t) or t.minute%5!=1 or t.second>=55:return None
    return t.isoformat(timespec='minutes')

def prior_snapshot(db,t):
    row=db.execute('SELECT at,snapshot FROM reviews WHERE at<? AND snapshot IS NOT NULL ORDER BY at DESC LIMIT 1',
                   (t.replace(second=0,microsecond=0).isoformat(),)).fetchone()
    if not row:return {}
    dt=stamp(row[0])
    if not dt or dt.date()!=t.date() or session(dt)!=session(t) or not 255<=(t-dt).total_seconds()<=345:return {}
    return json.loads(row[1])

def submit(db,items,slot,rec,notify=send_notice,nowfun=clock,*,version=None,folder=None):
    at=nowfun()
    day=at.date().isoformat()
    def timely(t):
        return (session(t) and t.isoformat(timespec='minutes')==slot and t.second<55 and
                fresh(rec['sourceTime'],t,30) and all(fresh(i['sourceTime'],t,20)
                and fresh(i['timing']['through'],t,119) for i in items))
    folder=folder or REPORTS
    def current(t):
        return (version and not (APP/'config/auto-recommendations.disabled').exists()
                and same_version(folder,version,t))
    if not items or not timely(at):return dict(status='stale_or_empty')
    if not current(at):return dict(status='book_changed')
    # Preclaim the names transactionally. An ambiguous submit is never retried automatically.
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            if rec.get('strategy')==rotation.VERSION:
                reserved=db.execute("SELECT count(*) FROM notices WHERE day=?",(day,)).fetchone()[0]
                if reserved+len(items)>rec['cap']:
                    return dict(status='quota_changed')
            db.executemany('INSERT INTO notices VALUES(?,?,?,?)',[(day,x['code'],slot,'pending') for x in items])
    except sqlite3.IntegrityError:
        return dict(status='duplicate')
    text='\n'.join(f"{x['name'][:8]} {x['code']}  {x['price']:.2f}元  参考{x['referenceWeight']:.0%}  {x['sourceTime'][11:19]}" for x in items)
    source='回暖递补' if (rec.get('selection') or {}).get('route')=='fallback' else '动态分批试算'
    title=f"Stock King  {at:%H:%M}  {source} · 新推荐"
    body=text+'\n腾讯参考价，未登记按未买入处理'
    event='coreadd/'+day+'/'+','.join(sorted(x['code'] for x in items))
    deadline=min([at.replace(second=55,microsecond=0),stamp(rec['sourceTime'])+timedelta(seconds=30)]
        +[stamp(x['sourceTime'])+timedelta(seconds=20) for x in items]
        +[stamp(x['timing']['through'])+timedelta(seconds=119) for x in items]
        +[stamp(x)+timedelta(seconds=20) for x in rec.get('markTimes',[])])
    for attempt in range(2):
        observed=nowfun()
        if observed>=deadline or not timely(observed) or not current(observed):
            receipt=dict(status='failed',submitted=False,reason='book_changed_or_expired')
            break
        try:
            receipt=notify(title,body,notice_id=event,deadline=deadline)
        except Exception:
            receipt=dict(status='unknown',submitted=False,reason='delivery_unconfirmed')
        if not isinstance(receipt,dict) or receipt.get('status') not in ('failed','submitted','unknown'):
            receipt=dict(status='unknown',submitted=False,reason='bad_acknowledgement')
        if not (receipt.get('status')=='failed' and receipt.get('submitted') is False and receipt.get('retryable') is True):break
    receipt['attempts']=attempt+1
    completed=nowfun()
    doc=dict(runId='watch-'+slot,version='timing-watch-v1',scanSlot='watch',official=False,strategy=rec.get('strategy'),
        strategyId='timing-watch',status='published' if receipt.get('submitted') else 'not_published',
        publishedAt=completed.isoformat(),asOf=observed.isoformat(),items=items,market=rec.get('market'))
    # The adapter reports pre-submit rejections (including expiry) as failed.
    # Keep exact text in SQLite only, out of review logs and feedback documents.
    if rec.get('selection'):doc['selection']=rec['selection']
    saved=receipt.copy()
    if receipt['status'] in ('submitted','unknown'):
        saved.update(title=title,body=body,event=event)
    with db:
        db.execute('INSERT INTO transmissions VALUES(?,?,?)',(slot,jsonstr(doc),jsonstr(saved)))
        if receipt.get('status')=='failed':
            db.execute('DELETE FROM notices WHERE slot=?',(slot,))
        else:db.execute('UPDATE notices SET status=? WHERE slot=?',(receipt['status'],slot))
    return receipt

def poll(db,simulate=False):
    now=clock()
    slot=review_slot(now)
    if not session(now) or (not simulate and not slot):return dict(status='outside_window')
    if (APP/'config/auto-recommendations.disabled').is_file():return dict(status='disabled')
    if not simulate:
        with db:
            if not db.execute("INSERT OR IGNORE INTO reviews(slot,at,status) VALUES(?,?,'running')",
                              (slot,now.isoformat())).rowcount:return dict(status='already_reviewed')
    seen={r[0] for r in db.execute('SELECT code FROM notices WHERE day=?',(now.date().isoformat(),))}
    try:
        items,info,panel,version,packet=rotation.assess(now,REPORTS,prior_snapshot(db,now),seen,simulate)
    except Exception as exc:
        if simulate:raise
        info=rotation.initial(now,seen)
        info.update(status='review_error',reason='盘中数据或复核异常，本轮未推荐',error=type(exc).__name__)
        items,panel,version,packet=[],{},None,None
        with (REPORTS/'errors.log').open('a',encoding='utf8') as f:
            f.write(now.isoformat()+'\n')
            traceback.print_exc(file=f)
    info['wouldNotify']=[i['code'] for i in items]
    if simulate:return info
    if items:
        info['notice']=submit(db,items,slot,info,version=version)
        info['reason']={'submitted':'本轮新推荐已提交通知中心','duplicate':'本轮标的今日已提醒',
            'book_changed':'持仓、预算或自动推荐设置已变化，未提交',
            'quota_changed':'今日可用名额已变化，未提交','unknown':'通知送达待确认，暂不重复提交',
            'stale_or_empty':'行情已过期，等待新一轮'}.get(info['notice']['status'],'未能提交新推荐，请查看通知状态')
    if items and info.get('selection'):
        info['reason']=rotation.quota.headline(info['selection'])+'。'+info['reason']
    info['used']=db.execute('SELECT count(*) FROM notices WHERE day=?',(now.date().isoformat(),)).fetchone()[0]
    info['finishedAt']=clock().isoformat()
    with db:
        db.execute('UPDATE reviews SET status=?,info=?,snapshot=?,at=? WHERE slot=?',
            (info['status'],jsonstr(info),jsonstr(panel),info['sourceTime'],slot))
        # Retain timing and diagnostic metadata. Only the last few market samples are needed for momentum.
        db.execute('UPDATE reviews SET snapshot=NULL WHERE at<? AND snapshot IS NOT NULL',
                   ((now-timedelta(hours=1)).isoformat(),))
    # The page must be able to see a completed review even if research storage fails.
    if version and same_version(REPORTS,version,clock()):
        pilot.record(db,slot,info)
    if packet:
        with db:
            rotation.archive(db,slot,packet)
    return info

def feedback(db):
    from feedback.publication_feedback import update_publication_feedback
    from feedback.intraday_observations import update_intraday
    now=clock()
    records=collect(db)
    out={}
    for name,fn in [('local',update_publication_feedback),('public',update_intraday)]:
        try:
            value=fn(HOME,now,REPORTS,extra=records)
            out[name]=value.get('status','ok') if isinstance(value,dict) else 'ok'
        except Exception as err:out[name]='failed '+repr(err)[:320]
    if now.hour >= 15 and not (APP/'config/auto-recommendations.disabled').exists():
        try:
            for key in ('OPENBLAS_NUM_THREADS','MKL_NUM_THREADS','OMP_NUM_THREADS','NUMEXPR_NUM_THREADS'):
                os.environ[key]='2'
            from index_switch.compute import refresh_close
            out['indexSwitch']=refresh_close(REPORTS/'index-switch-v1',now)
        except Exception as err:
            out['indexSwitch']='failed '+type(err).__name__
        try:
            from index_switch.registered_close import refresh
            out['registered440']=refresh(REPORTS,clock())
            if out['registered440']['status']=='ready':
                out['comparisonMarks']=pilot.observe_close(db,REPORTS,now.date().isoformat())
        except Exception as err:
            out['registered440']='failed '+type(err).__name__
    return out

def main(mode):
    simulate=mode=='check'
    if mode not in ('poll','feedback','check'):raise ValueError('unsupported mode')
    if not simulate:REPORTS.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(':memory:' if simulate else REPORTS/'monitor.sqlite3',timeout=5)) as db:
        table(db)
        out=feedback(db) if mode=='feedback' else poll(db,simulate)
        if simulate:print(jsonstr(out))
        else:
            with (REPORTS/('feedback.log' if mode=='feedback' else 'review.log')).open('a',encoding='utf8') as f:
                f.write(clock().isoformat()+' '+jsonstr(out)+'\n')
        if (any(str(v).startswith('failed') for v in out.values())
                or out.get('status') in ('ledger_unavailable','awaiting_verified_close','quota_unavailable','review_error')
                or (out.get('notice') or {}).get('status') in ('failed','unknown')):return 1
    return 0

if __name__=='__main__':
    try:
        sys.exit(main(sys.argv[1]))
    except Exception:
        if sys.argv[1:]!=['check'] and REPORTS.exists():
            with (REPORTS/'errors.log').open('a',encoding='utf8') as f:
                f.write(clock().isoformat()+'\n')
                traceback.print_exc(file=f)
        raise
