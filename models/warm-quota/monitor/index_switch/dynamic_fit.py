"""Compute the auxiliary dynamic sizing inputs from verified session bars.

Pure in-memory transforms. No account access, external data, I/O or notifications.
The daily ranking and incremental hold forecasts are supplied by the snapshot.
"""
import numpy as np
import pandas as pd

from . import ranking

H=(5,10,20)
BARRIER=(.02,.03,.04)
START='2022-12-30'
W=(.50,.30,.20)

def average(x):
    return np.nansum(x,axis=1)/np.maximum(1,np.isfinite(x).sum(1))
def lag(x,k=1):
    out=np.zeros_like(x)
    out[k:]=x[:-k]
    return out

def _market_panel(data, model):
    dates=data['dates']
    fields=list(model['names'])
    tensor=model['x']
    if tensor.shape[:2] != (len(dates), 440):
        raise ValueError('Invalid panel size')
    def f(key):return tensor[:,:,fields.index(key)].astype(float)
    x=pd.DataFrame(index=dates)
    for key in ('index_ret_1','index_ret_5','index_ret_20','index_volatility_20','index_spread_5',
        'index_intraday','index_gap','breadth_1','breadth_5','breadth_ma20',
        'tail_down_1','tail_up_1','extreme_down_1','extreme_up_1','volume_breadth_1',
        'dispersion_1','median_minus_index','ew_ret_5'):
        x[key]=f(key)[:,0]
    trend=[]
    intraday_index=[]
    close_index=[]
    for key in ['csi300','shanghai']:
        b=pd.DataFrame(data[key],index=dates,columns=['open','close'])
        if not np.isfinite(b.values).all() or not (b.values>0).all():
            raise ValueError('Missing index prices')
        m=b.close.rolling(20).mean()
        trend.append((b.close>m)&(m>m.shift(5)))
        x[key+'_gapma20']=b.close/m-1
        x[key+'_ma20slope']=m/m.shift(5)-1
        for k in (5,20,60):x[f'{key}_{k}']=b.close.pct_change(k,fill_method=None)
        intraday_index.append((b.close/b.open-1).to_numpy())
        close_index.append(b.close.pct_change(fill_method=None).to_numpy())
    x['trend']=(trend[0]&trend[1]).astype(int)
    x['breadth_change5']=x.breadth_ma20.diff(5)
    x['volume_breadth_5']=x.volume_breadth_1.rolling(5).mean()
    x['net_tail_5']=(x.tail_up_1-x.tail_down_1).rolling(5).mean()
    r=f('ret_1');intraday=f('intraday_return')
    vol=f('volume_ratio_20')
    rank=f('momentum_rank_5')
    x['mean_volume_ratio']=average(vol)
    x['vol_up_ratio']=average(np.where(np.isfinite(vol),(r>0)&(vol>=1.2),np.nan))
    x['flow']=average(f('money_flow_5'))
    x['close_pressure']=average(f('close_pressure'))
    x['new_highs']=average(np.where(np.isfinite(f('drawdown_20')),f('drawdown_20')>=-.0001,np.nan))
    x['leaders_ret']=average(np.where(lag(rank)>.9,r,np.nan))
    x['leaders_up']=average(np.where((lag(rank)>.9)&np.isfinite(r),r>0,np.nan))
    x['leaders_cont_5']=x.leaders_up.rolling(5).mean()
    x['peer_hot']=average(np.where(np.isfinite(f('peer_breadth_1')),(f('peer_breadth_1')>=.65)&(f('peer_ret_5')>=.02)&(r>0),np.nan))
    x['peer_hot_5']=x.peer_hot.rolling(5).mean()
    # Prior close price/peer/volume rank, value at the following close. No selected return is used on ranking day.
    proxy=f('ret_5')+.5*f('peer_ret_5')+.01*(vol-1).clip(-1,1)-f('volatility_20')
    valid=np.isfinite(proxy)&(np.abs(r)<.095)
    top=np.argsort(-np.where(valid,proxy,-np.inf),axis=1,kind='stable')[:,:5]
    picks=np.zeros_like(valid)
    np.put_along_axis(picks,top,True,axis=1)
    mark=average(np.where(lag(picks&valid),r,np.nan))
    x['proxy_5']=pd.Series(mark,index=dates).rolling(5).mean()
    x['proxy_20']=pd.Series(mark,index=dates).rolling(20).mean()
    x['proxy_hit_10']=pd.Series((mark>0).astype(float),index=dates).rolling(10).mean()
    x['proxy_excess_5']=x.proxy_5-pd.Series(average(r),index=dates).rolling(5).mean()
    if not np.isfinite(x.iloc[90:].values).all() or not (np.isfinite(r[90:]).sum(1)>=150).all():
        raise ValueError('Insufficient market model coverage')
    day=.5*average(r)+.25*(close_index[0]+close_index[1])
    open_day=.5*average(intraday)+.25*(intraday_index[0]+intraday_index[1])
    return x,day,open_day
def targets(day,open_day):
    n=len(day)
    labels=np.full((n,3,3),np.nan)
    for j,(h,barrier) in enumerate(zip(H,BARRIER)):
        steps=np.vstack([open_day[1:1+n-h]]+[day[k:k+n-h] for k in range(2,h+1)])
        path=np.cumprod(1+steps,axis=0)-1
        labels[:n-h,j]=np.column_stack([path[-1]>0,path.min(axis=0)<=-barrier,path[-1]])
    return labels

def classify(x,signal):
    a=x.loc[signal.index]
    s=signal.copy()
    s['trend']=a.trend
    for name,field in [('prob','p'),('risk','risk'),('ret','ret')]:
        s[name]=sum(w*s[field+str(h)] for w,h in zip(W,H))
    bull=a.trend.eq(1)
    weak_index=(a.index_ret_5<=-.015)|(a.index_ret_20<=-.04)
    rebound=(~weak_index)&weak_index.shift(fill_value=False)&((a.csi300_60+a.shanghai_60)>0)&(a.breadth_1>=.50)
    support=((a.breadth_ma20>=.50).astype(int)+(a.volume_breadth_5>=.50).astype(int)
            +(a.leaders_cont_5>=.50).astype(int)+(a.peer_hot_5>=.08).astype(int)
            +(a.proxy_5>0).astype(int))
    advance=(bull|rebound)&(support>=2)&(s.prob>=.48)&(s.risk<.34)
    strong=bull&(a.index_ret_5>0)&(support>=3)&(a.breadth_ma20>=.55)&(s.prob>=.53)&(s.risk<.28)
    caution=weak_index|(a.breadth_ma20<.36)|(a.breadth_5<.43)|(s.prob<.43)|(s.risk>=.37)
    defend=(a.index_ret_20<=-.04)|(a.index_ret_5<=-.035)|(a.tail_down_1>=.10)|(a.breadth_ma20<.22)|(s.risk>=.50)
    hot=(a.index_ret_5>=.05)|((a.breadth_ma20>=.82)&(a.mean_volume_ratio>=1.3))|((a.tail_up_1>.12)&(a.leaders_up<.45))
    initial=np.select([defend,caution,strong,advance],[-2,-1,2,1],default=0)
    s['state']=np.maximum(-2,initial-hot.astype(int))
    s['hot']=hot.astype(int);s['rebound']=rebound.astype(int);s['support']=support
    s.index.name='date'
    return s[['state','prob','risk','trend']+[k for k in s if k not in ['state','prob','risk','trend']]]

def _market_forecast(x,y,first,fit,last):
    from sklearn.ensemble import ExtraTreesRegressor

    z=x.values.astype(np.float32)
    # Include yesterday's observed state for the rebound decision. Only the
    # final row is returned, so no earlier row receives today's prediction.
    frame=pd.DataFrame(index=x.index[max(first,last-1):last+1])
    for j,h in enumerate(H):
        end=fit-h
        begin=end-599
        train=y[begin:end+1,j,:].copy()
        if begin<90 or train.shape!=(600,3) or not np.isfinite(train).all():
            raise ValueError('Missing market labels')
        train[:,2]*=10
        model=ExtraTreesRegressor(n_estimators=64,min_samples_leaf=20,max_depth=6,
            max_features=.5,random_state=20261216,n_jobs=1)
        model.fit(z[begin:end+1],train)
        pred=model.predict(z[last:last+1])[0]
        for key,val in zip(('p','risk','ret'),(pred[0],pred[1],pred[2]/10)):
            frame[key+str(h)]=val
    return classify(x,frame).iloc[-1]

def prepare(f):
    raw=f['x'].astype('float32',copy=False)
    keep=np.isfinite(raw)
    x=np.where(keep,raw,0)
    def roll(v):return pd.DataFrame(v).rolling(120,min_periods=1).sum().to_numpy()
    count=roll(keep.sum(axis=1)).clip(min=1)
    mu=roll(x.sum(axis=1,dtype='float64'))/count
    sd=np.sqrt(np.maximum(0,roll((x*x).sum(axis=1,dtype='float64'))/count-mu**2)).clip(min=1e-6)
    z=np.where(keep,(x-mu[:,None])/sd[:,None],0).clip(-3.,3.).astype('float32')
    return z,mu,sd
def nonlinear(base,names):
    k={name:i for i,name in enumerate(names)}
    a=['ret_1','ret_5','ret_20','open_gap','volatility_20','relative_5','peer_ret_5','peer_breadth_1','volume_ratio_20','close_location','upper_shadow','money_flow_5']
    b=['index_ret_20','breadth_5','tail_down_1','volume_breadth_1']
    pairs=[(k[m],k[n]) for m in a for n in b]
    pairs.extend([(k[m],k[n]) for m in ['ret_1','ret_5','gap_fade','upper_shadow','price_ma20'] for n in ['volume_z_20','money_flow_5','peer_ret_1']])
    ii,jj=np.asarray(pairs).T
    def design(z):
        return np.column_stack([np.ones(len(z),dtype='float32'),z,np.tanh(z)**2,z[:,ii]*z[:,jj]])
    return design,np.array(pairs)


def _entry_mask(data, first):
    o,c,h,low,v = [pd.DataFrame(data[k],dtype=float) for k in ('open','close','high','low','volume')]
    prev=c.ffill().shift()
    r=(c/prev-1).to_numpy()
    gap=(o/prev-1).to_numpy()
    valid=(v.to_numpy()>0)&(np.abs(r)<.11)
    off,ids,_=ranking._features(o,c,h,low,v,r,gap,valid,first)
    mask=np.zeros_like(valid)
    mask[np.repeat(np.arange(len(r)),np.diff(off)),ids]=True
    return mask


def _entry_inputs(data, first):
    dates=data['dates']
    op,cl=[np.rint(np.nan_to_num(data[k])*100).astype(np.int64) for k in ('open','close')]
    active=(data['volume']>0)&(cl>0)
    # The training archive starts recognising ordinary dividends on 1 Dec 2022.
    # Earlier event crossings and non-cash actions have no reliable cash label.
    regular=(dates[:,None]>='2022-12-01')&np.isfinite(data['cash'])&(data['cash']>0)&(data['shares']==1)
    cash=np.where(regular,data['cash'],0.)
    weird=data['action']&~regular
    base=np.roll(cl,1,axis=0)
    base[0]=0
    base=np.floor(base-cash*100+.5+1e-8).astype(np.int64)
    dividend=np.rint(cash*10_000_000).astype(np.int64)
    clean=active&(op>0)&(base>0)&~weird&(np.abs(op/np.maximum(1,base)-1)<=.11)
    before=(dates<'2026-07-06')[:,None]
    sell=clean&(op>(base*90+50)//100)&~(before&(op==(base*95+50)//100))
    buy=sell&(op<(base*110+50)//100)&~(before&(op==(base*105+50)//100))
    return _entry_mask(data, first),op,active,buy,sell,weird,dividend


def _label(t,data,inputs):
    allowed,op,active,buy,sell,weird,dividend=inputs
    dates=data['dates']
    a=t+1
    ok=allowed[t]&buy[a]&active[a+1]&(op[a+1]>0)
    price=np.maximum(1,op[a])
    qty=(1_000_000+price*100-1)//(price*100)*100
    value=qty*price
    cost=value+ranking._fees(value,dates[a],False)
    cash=np.zeros(len(qty),np.int64)
    fails=np.zeros(len(qty),bool)
    path=[]
    for k in range(a+1,t+9):
        fails|=weird[k]
        cash+=(dividend[k]*qty+50000)//100000
        gross=op[k]*qty
        value=gross-ranking._fees(gross,dates[k],True)+cash-(cash+2)//5
        path.append(np.where(sell[k]&~fails,value/cost-1,np.nan))
    path=np.stack(path)
    outcomes=[]
    for k in (3,4,5):
        prices=path[k-2:]
        good=np.isfinite(prices)
        ok&=good.any(axis=0)
        outcomes.append(prices[good.argmax(axis=0),np.arange(len(qty))])
    if ok.sum()<150:
        return np.zeros_like(ok),np.zeros((0,3),np.float32)
    z=np.array(outcomes)[:,ok]
    edge=z.clip(-.15,.15).mean(axis=0)
    excess=edge-.5*edge.mean()
    excess=excess-.25*sum((data[key][t+3:t+6,0]/data[key][a,0]-1).mean() for key in ('csi300','shanghai'))
    risk=(np.vstack((path[0,ok],z))<=-.05).any(axis=0)|~np.isfinite(path[0,ok])
    return ok,np.column_stack((edge,excess,risk)).astype(np.float32)


def _entry_forecast(data, model, fit, last):
    first=fit-487
    offset=first-119
    z,_,_=prepare({'x':model['x'][offset:last+1]})
    design,_=nonlinear(z,model['names'])
    inputs=_entry_inputs(data,first)
    k=design(z[0,:1]).shape[1]
    gram=np.zeros((k,k+3))
    for t in range(first,fit-7):
        valid,y=_label(t,data,inputs)
        if len(y):
            x=design(z[t-offset,valid]).astype('float64')
            gram+=x.T@np.column_stack((x,y))/len(y)
    if gram[0,0]<400:
        raise ValueError('Insufficient completed signals')
    penalty=np.eye(k)*.12*gram[0,0]
    penalty[0,0]=1e-7
    beta=np.linalg.solve(gram[:,:k]+penalty,gram[:,k:])
    predictions=design(z[last-offset])@beta
    predictions[:,:2]=predictions[:,:2].clip(-.15,.15)
    predictions[:,2]=predictions[:,2].clip(0,1)
    return predictions.astype(np.float32)


def evaluate(data, snapshot, model=None):
    """Return the last completed close's market state and per-name sizing inputs."""
    dates,codes=data['dates'],data['codes']
    first=int(np.searchsorted(dates,START))
    last=len(dates)-1
    if (last<first or dates[first]!=START or dates[0]!='2020-01-02' or
            np.any(dates[1:]<=dates[:-1]) or len(codes)!=440 or np.any(codes[1:]<=codes[:-1]) or
            snapshot.get('asof')!=dates[-1] or snapshot.get('codes')!=codes.tolist()):
        raise ValueError('Snapshot and panel have inconsistent origins')
    fit=last-(last-first)%5
    if model is None:
        from . import features
        model=features.build(dates,codes,data)
    if not np.array_equal(model['dates'],dates) or not np.array_equal(model['codes'],codes):
        raise ValueError('Mismatched feature rows')
    x,day,open_day=_market_panel(data,model)
    market=_market_forecast(x,targets(day,open_day),first,fit,last)
    predictions=_entry_forecast(data,model,fit,last)
    ma=model['x'][last,:,list(model['names']).index('price_ma5')]
    stocks={}
    for j,symbol in enumerate(codes):
        code=str(symbol)
        stock=snapshot['stocks'].get(code)
        if not stock:continue
        h=float(stock['hold']);risk=float(stock['downRisk'])
        edge,excess,loss=map(float,predictions[j])
        if not np.isfinite([h,risk,edge,excess,loss]).all() or not 0<=risk<=1:
            raise ValueError('Nonfinite holding inputs')
        base=stock.get('base')
        q=None
        if base:
            if not np.isfinite([base['p'],base['m'],base['l']]).all():
                raise ValueError('Invalid ranking inputs')
            q=int(base['p']>=.54)+int(base['m']>=.007)+int(base['l']<=.065)
            q+=int(h>0 and risk<.17)+int(edge>0 and excess>0 and loss<.15)
        stocks[code]=dict(q=q,ma5=float(ma[j]) if np.isfinite(ma[j]) else None,
                          hold=h,downRisk=risk,edge=edge,excess=excess,risk=loss)
    return dict(asof=str(dates[last]),fitDate=str(dates[fit]),state=int(market.state),
                trend=bool(market.trend),prob=float(market.prob),risk=float(market.risk),stocks=stocks)
