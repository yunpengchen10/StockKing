"""Trial sizing against the same registered holdings. No simulated fills or broker."""
from .registered import read_registered,same_version
from .registered_close import load
from .registered_overlay import supplement
from .registered_plan import allocation,shortlist,plan,CAPITAL
from .decisions import candidate_rows
from .index_snapshot import root
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def _stored_peak(path,book):
    if not path.exists():return 0.
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.4)) as db:
        db.execute('PRAGMA query_only=ON')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='registered_marks'").fetchone():
            return 0.
        return db.execute('SELECT max(value) FROM registered_marks WHERE budget_key=?',(book['peakKey'],)).fetchone()[0] or 0.


def peak(folder,book):
    return max(_stored_peak(Path(folder)/p,book) for p in ('monitor.sqlite3','holdings-signals.sqlite3'))


def mark(db,slot,a):
    db.execute('CREATE TABLE IF NOT EXISTS registered_marks(slot TEXT PRIMARY KEY,value REAL,revision INTEGER,budget_key TEXT)')
    db.execute('INSERT OR IGNORE INTO registered_marks VALUES(?,?,?,?)',
               (slot,a['equity'],a['revision'],a['peakKey']))


def record(db,slot,context):
    with db:
        db.execute('CREATE TABLE IF NOT EXISTS registered_trials(slot TEXT,model TEXT,code TEXT,'
                   'revision INTEGER,at TEXT,ref REAL,shares INTEGER,amount REAL,day_close REAL,'
                   'PRIMARY KEY(slot,model,code))')
        if context.get('allocation'):
            mark(db,slot,context['allocation'])
        for item in context['primary']+context['shadow']:
            db.execute('INSERT OR IGNORE INTO registered_trials VALUES(?,?,?,?,?,?,?,?,NULL)',
                       (slot,item['model'],item['code'],context['revision'],item['sourceTime'],
                        item['price'],item['shares'],item['amount']))


def observe_close(db,folder,day):
    # Price movement of research signals only. Never book a buy, a sale, or a P/L.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='registered_trials'").fetchone():return 0
    import hashlib
    doc=json.loads((Path(folder)/'registered-close-v1/latest.json').read_bytes())
    if hashlib.sha256(doc['payload'].encode()).hexdigest()!=doc['sha256']:return 0
    snap=json.loads(doc['payload'])
    if snap['asof']!=day:return 0
    with db:
        start=db.total_changes
        for code,stock in snap['stocks'].items():
            db.execute('UPDATE registered_trials SET day_close=? WHERE code=? AND substr(slot,1,10)=? '
                       'AND day_close IS NULL',(stock['close'],code,day))
        return db.total_changes-start


def assess(now,folder,prior,seen,roster,evaluate,clock,simulate=False):
    info=dict(sourceTime=now.isoformat(),strategy='registered-440-v1',primary=[],shadow=[])
    book=read_registered(folder,now)
    if not book['ok']:return [],dict(info,status='ledger_unavailable',error=book['error']),{},None
    info.update(revision=book['revision'],heldCount=len(book['positions']))
    snap=load(now,folder)
    if not snap:return [],dict(info,status='awaiting_verified_close'),{},None
    extra=supplement(snap,book,folder,fetch=not simulate)
    primary=shortlist(book,snap,extra)
    side=shortlist(book,snap,extra,True)
    info.update(close=snap['asof'],coreCandidates=primary,fixedCandidates=side,
                outsideCount=len(set(book['positions'])-set(snap['codes'])),outsideVerified=len(extra))
    union=list(dict.fromkeys(primary+side))
    if not union:
        return [],dict(info,status='no_candidates_or_no_capacity'),{},None
    e,sec,uni=roster(now,candidate_rows(snap,union))
    if not e:return [],dict(info,status='no_current_candidates'),{},None
    # Notification suppression must not be mistaken for ownership or a reserved budget.
    items,market,panel=evaluate(e,sec,uni,prior,set(),held=book['positions'],trial=True)
    marks=market.pop('marks',{})
    info.update(market)
    if not same_version(folder,book['version'],clock()):
        return [],dict(info,status='book_changed'),panel,None
    if not items:return [],info,panel,None
    a=allocation(book,snap,extra,marks,peak(folder,book))
    if not a:return [],dict(info,status='unverified_exposure'),panel,None
    info['allocation']=a
    def screen(order):
        bycode={x['code']:x for x in items}
        sectors=set()
        selected={}
        for code in order:
            if code not in bycode or code in book['positions']:continue
            hit=bycode[code]
            if hit['industry'] in sectors:continue
            sectors.add(hit['industry']);selected[code]=hit
            if len(selected)==3:break
        return selected
    hits=screen(primary)
    info['primary']=plan(primary,hits,a,snap)
    info['shadow']=plan(side,screen(side),a,snap,fixed=True)
    outgoing=[]
    for idea in info['primary']:
        code=idea['code']
        if code in seen:continue
        outgoing.append(dict(hits[code],model='coreadd',trial=True,rank=len(outgoing)+1,
                             referenceTarget=idea['target'],referenceShares=idea['shares'],
                             referenceWeight=idea['amount']/a['equity'],registrationRequired=True))
    return outgoing,info,panel,book['version']
