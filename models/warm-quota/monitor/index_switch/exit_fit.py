"""Incremental holding risk, 480 sessions and an eight-session label embargo."""
from collections import deque
import numpy as np

H=8
LOOKBACK=480
STEP=5
SCALE=120
KEYS=('hold','down','gap','overnight','blocked')
L2=.25

def size(price):
    return ((1000000+price*100-1)//(price*100))*100

def cash_after_sale(px,qty,dates):
    """Vectorized ledger.charge in fen. The actual sale date selects the fee schedule."""
    amount=px.astype(np.int64)*qty
    commission=np.maximum(500,(amount*30+50000)//100000)
    transfer=(amount*np.where(dates>='2022-04-29',1,2)+50000)//100000
    stamp=(amount*np.where(dates>='2023-08-28',50,100)+50000)//100000
    return amount-commission-transfer-stamp


def label_arrays(cal,op,cl,active,sellable,action):
    """Create outcome-only matrices. Prefix at k can train only through k-H."""
    T,N=op.shape
    assert T>H and cl.shape==active.shape==sellable.shape==action.shape==(T,N)
    n=T-H
    y=np.full((T,N,len(KEYS)),np.nan,np.float32)
    usable=active[:n]&(cl[:n]>0)
    p0=np.maximum(1,cl[:n].astype(np.int64))
    qty=size(p0)
    ok_gap=usable&active[1:n+1]&(op[1:n+1]>0)&~action[1:n+1]
    gap=op[1:n+1]/p0-1
    y[:n,:,2]=np.where(ok_gap,np.clip(gap,-.08,.08),np.nan)
    y[:n,:,3]=np.where(ok_gap,op[1:n+1].astype('int64')*100<=98*p0,np.nan)
    y[:n,:,4]=np.where(usable&~action[1:n+1],~sellable[1:n+1],np.nan)
    start=np.zeros((n,N),np.int8)
    before=np.zeros((n,N),np.int64)
    lo=np.zeros_like(before)
    hi=np.zeros_like(before)
    dead=np.zeros_like(usable)
    drop=np.zeros_like(usable)
    for k in range(1,H+1):
        sel=sellable[k:k+n]
        dead|=(hi==0)&action[k:k+n]
        money=cash_after_sale(op[k:k+n],qty,cal[k:k+n,None])
        first=(start==0)&sel
        start[first]=k
        before[first]=money[first]
        later=(start>0)&(start<k)&sel&(hi==0)
        drop|=later&(money*100<=before*97)
        early=later&(k>=start+2)&(lo==0)
        late=later&(k>=start+3)
        lo[early]=money[early]
        hi[late]=money[late]
    done=usable&~dead&(before>0)&(lo>0)&(hi>0)
    denom=np.maximum(1,before)
    value=.5*(np.clip(lo/denom-1,-.10,.10)+np.clip(hi/denom-1,-.10,.10))
    y[:n,:,0]=np.where(done,value,np.nan)
    y[:n,:,1]=np.where(done,drop,np.nan)
    return y


def moments(x,active):
    """120-session expanding/rolling normalization, including the current close only."""
    T,N,P=x.shape
    stats=np.zeros((T,3,P))
    for t in range(T):
        v=x[t,active[t]].astype('float64')
        ok=np.isfinite(v)
        v[~ok]=0
        stats[t]=np.stack((ok.sum(axis=0),v.sum(axis=0),(v*v).sum(axis=0)))
    total=stats.cumsum(axis=0)
    total[SCALE:]-=total[:-SCALE].copy()
    den=np.maximum(total[:,0],1)
    mean=total[:,1]/den
    sd=np.sqrt(np.maximum(total[:,2]/den-mean*mean,0))
    sd[(sd<1.e-7)|(den<50)]=np.inf
    return mean,sd,stats


def design(row,mu,sd):
    """Missing factors are centered. Keep the sparse-history flag as a control."""
    ok=np.isfinite(row)
    z=np.clip((np.where(ok,row,mu)-mu)/sd,-3,3)
    return np.column_stack((np.ones(len(row)),1-ok.mean(axis=1),z))


def equations(f,y):
    """Day-weighted ridge normal equations. Separate masks for delayed sale, gap and lock."""
    p=f.shape[1]
    out=np.zeros((3,p,p+5))
    for j,(a,b) in enumerate(((0,2),(2,4),(4,5))):
        ok=np.isfinite(y[:,a])
        if ok.sum()<100:continue
        z=f[ok]
        out[j,:,:p]=z.T@z/len(z)
        out[j,:,p+a:p+b]=z.T@y[ok,a:b]/len(z)
    return out


def solve(gram):
    p=gram.shape[2]
    result=np.zeros((3,p,5))
    total=gram.sum(axis=0)
    for state in range(3):
        for j,(a,b) in enumerate(((0,2),(2,4),(4,5))):
            v=total[j]+.5*gram[state,j]
            assert v[0,0]>100
            ridge=np.eye(p)*L2*v[0,0]
            ridge[0,0]=1e-8
            result[state,:,a:b]=np.linalg.solve(v[:,:p]+ridge,v[:,p+a:p+b])
    return result


def score(features,valid,state,mean,sd,beta):
    raw=design(features,mean,sd)@beta[int(state)+1]
    raw[:,[1,3,4]]=np.clip(raw[:,[1,3,4]],0,1)
    raw[:,0]=np.clip(raw[:,0],-.10,.10)
    raw[:,2]=np.clip(raw[:,2],-.08,.08)
    raw[~valid]=np.nan
    return raw.astype('float32')


def walk(x,state,y,active,first):
    T,N,P=x.shape
    mu,sd,stats=moments(x,active)
    gram=np.zeros((3,3,P+2,P+7))
    decay=.5**(1/240)
    queue=deque()
    pred=np.full((T,N,5),np.nan,np.float32)
    logs=[]
    assert first>=LOOKBACK+H-1
    for t in range(first-LOOKBACK+1,T):
        old=t-H
        mat=equations(design(x[old],mu[old],sd[old]),y[old])
        s=int(state[old])+1
        gram*=decay
        gram[s]+=mat
        queue.append((old,s,mat))
        if len(queue)>LOOKBACK:
            k,i,g=queue.popleft()
            assert k==old-LOOKBACK
            gram[i]-=g*(decay**LOOKBACK)
        if t<first:continue
        if (t-first)%STEP==0:
            assert queue[-1][0]+H==t and queue[0][0]==t-H-LOOKBACK+1
            beta=solve(gram)
            logs.append((t,queue[0][0],old,old+H))
        pred[t]=score(x[t],active[t],state[t],mu[t],sd[t],beta)
    # Separate, latest refit for a forward export. Never backfill the OOS series.
    latest=solve(gram)
    return pred,dict(beta=beta,latest_beta=latest,latest_mean=mu[-1],latest_sd=sd[-1],
                     recent_moments=stats[-(SCALE-1):],fit_indices=np.array(logs,dtype='int32'))
