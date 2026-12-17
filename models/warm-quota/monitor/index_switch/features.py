"""Features computed only from completed sessions."""
import numpy as np
import pandas as pd
from . import peer

def classify(index_ret_5,index_ret_20,breadth_5,breadth_1,tail_down_1,breadth_ma20,volume_breadth_1):
    """Scalar or vector. Ratios are decimal fractions. Pass NaN when fewer than 150 valid names."""
    a,b,c,d,e,f,g=np.broadcast_arrays(index_ret_5,index_ret_20,breadth_5,breadth_1,
                                       tail_down_1,breadth_ma20,volume_breadth_1)
    bad=(~np.isfinite(a+b))|(a<=-.015)|(b<=-.04)
    market=np.where(bad,-1,np.where((a>=.01)&(b>=0),1,0)).astype(np.int8)
    cautious=(~np.isfinite(c+d+e+f+g))|(market<0)|(c<=.43)|(d<=.25)|(e>=.10)|(f<=.30)
    strong=(market>0)&(c>=.52)&(f>=.55)&(g>=.50)
    trade=np.where(cautious,-1,np.where(strong,1,0)).astype(np.int8)
    return market,trade

def lag(a,n=1):
    z=np.full_like(a,np.nan,dtype=float)
    z[n:]=a[:-n]
    return z

def roll(a,n,op='mean',minimum=None):
    data=pd.Series(a) if a.ndim==1 else pd.DataFrame(a)
    return getattr(data.rolling(n,min_periods=minimum or n),op)().to_numpy()

def ratio(x,y):
    return np.divide(x,y,out=np.full(np.broadcast_shapes(np.shape(x),np.shape(y)),np.nan),
                     where=np.isfinite(y)&(np.abs(y)>1.e-12))

def breadth(valid,yes):
    n=valid.sum(1)
    return np.where(n>=150,(valid&yes).sum(1)/np.maximum(n,1),np.nan)

def build(dates,codes,data):
    op,cl,hi,lo,v=(data[k] for k in ('open','close','high','low','volume'))
    t,n=cl.shape
    base=ratio(lag(cl)-data['cash'],data['shares'])
    raw=ratio(cl,base)-1
    good=(v>0)&(lag(v)>0)&(lo>0)&(hi>=lo)&(base>0)&(np.abs(raw)<.11)
    r=np.where(good,raw,np.nan)
    # Chained adjusted returns, each price observed no later than its own close.
    price=np.where(good,np.cumprod(np.where(good,1+r,1.),axis=0),np.nan)
    vol=np.where(good,v/np.cumprod(data['shares'],axis=0),np.nan)
    vr=ratio(vol,lag(roll(vol,20,minimum=16))).clip(0,5)
    names=[];groups=[];blocks=[]
    def add(group,**kwargs):
        for k,val in kwargs.items():
            assert k not in names
            names.append(k);groups.append(group)
            if val.ndim==1:val=val[:,None]
            a=np.broadcast_to(val,(t,n))
            if val.shape[1]==n:a=np.where(good,a,np.nan)
            assert not np.isinf(a).any(),k
            blocks.append(a.astype(np.float32))
    returns={k:np.expm1(roll(np.log1p(r),k,'sum')) for k in [2,5,10,20,60]}
    ma5=roll(price,5)
    ma20=roll(price,20)
    top=roll(price,20,'max')
    bottom=roll(price,20,'min')
    gap=ratio(op,base)-1
    vol20=roll(r,20,'std')
    add('price',ret_1=r,ret_2=returns[2],ret_5=returns[5],ret_10=returns[10],ret_20=returns[20],
        ret_60=returns[60],open_gap=gap,intraday_return=ratio(cl,op)-1,
        price_ma5=ratio(price,ma5)-1,price_ma20=ratio(price,ma20)-1,
        position_20=ratio(price-bottom,top-bottom),drawdown_20=ratio(price,top)-1,
        volatility_5=roll(r,5,'std'),volatility_20=vol20,
        downside_20=np.sqrt(roll(np.minimum(r,0)**2,20).clip(min=0)),
        rsi_14=ratio(roll(r.clip(min=0),14),roll(abs(r),14)),
        gap_avg_5=roll(np.where(good,gap,np.nan),5))
    ix1=data['csi300'];ix2=data['shanghai']
    def index_ret(x,k):
        return x[:,1]/lag(x[:,1],k)-1
    def idx(k):
        return (index_ret(ix1,k)+index_ret(ix2,k))/2
    m1=idx(1);m5=idx(5);m20=idx(20)
    cov=roll(r*m1[:,None],60)-roll(r,60)*roll(m1,60)[:,None]
    beta=ratio(cov,roll(m1,60,'var')[:,None]*(59/60)).clip(-5,5)
    add('market',index_ret_1=m1,index_ret_5=m5,index_ret_20=m20,index_volatility_20=roll(m1,20,'std'),
        index_spread_5=index_ret(ix1,5)-index_ret(ix2,5),
        index_intraday=((ix1[:,1]/ix1[:,0]-1)+(ix2[:,1]/ix2[:,0]-1))/2,
        index_gap=(ix1[:,0]/lag(ix1[:,1])+ix2[:,0]/lag(ix2[:,1]))/2-1,
        beta_60=beta,relative_5=returns[5]-m5[:,None],relative_20=returns[20]-m20[:,None])
    # Calculate all breadth inputs on the known cross-section. No future-universe reweighting.
    b1=breadth(good,r>0)
    b5=roll(b1,5)
    b20=breadth(np.isfinite(ma20)&good,price>ma20)
    tail=breadth(good,r<=-.05+1e-12)
    vb=ratio(np.nansum(np.where(r>0,vr,0),axis=1),np.nansum(vr,axis=1))
    vb[np.isfinite(vr).sum(1)<150]=np.nan
    market,trade=classify(m5,m20,b5,b1,tail,b20,vb)
    peers=[np.full_like(r,np.nan) for _ in range(3)]
    for first in range(60,t,20):
        last=min(first+20,t)
        graph=peer.form(r[first-60:first])
        assert not np.any(graph==np.arange(n)[:,None])
        for dst,values in zip(peers,peer.indicators(r[:last],graph,first,last)):
            dst[first:last]=values
    p1,p5,pb=peers
    cross=pd.DataFrame(r)
    median=cross.median(axis=1).to_numpy()
    add('sentiment',breadth_1=b1,breadth_5=b5,breadth_ma20=b20,
        tail_down_1=tail,tail_up_1=breadth(good,r>=.05-1e-12),
        extreme_down_1=breadth(good,r<=-.095),extreme_up_1=breadth(good,r>=.095),
        volume_breadth_1=vb,dispersion_1=cross.std(axis=1).to_numpy(),
        median_minus_index=median-m1,ew_ret_5=roll(cross.mean(axis=1).to_numpy(),5,'sum'),
        peer_ret_1=p1,peer_ret_5=p5,peer_breadth_1=pb,peer_relative_5=returns[5]-p5,
        momentum_rank_5=pd.DataFrame(returns[5]).rank(pct=True,axis=1).to_numpy())
    width=hi-lo
    where=ratio(cl-lo,width)
    pressure=np.where(good&(width>0),2*where-1,np.nan)
    amplitude=np.where(good,ratio(width,base),np.nan)
    volume_z=ratio(vol-lag(roll(vol,20,minimum=16)),lag(roll(vol,20,'std',16))).clip(-8,8)
    v5=ratio(vol,lag(roll(vol,5))).clip(0,5)
    impact=ratio(abs(r),vr).clip(0,.5)
    amount=np.where(good,v*(hi+lo+cl)/3,np.nan)
    signed=ratio(roll(amount*np.sign(r),5,'sum'),roll(amount,5,'sum'))
    add('flow',amplitude_1=amplitude,amplitude_5=roll(amplitude,5),
        amplitude_shock=ratio(amplitude,lag(roll(amplitude,20,minimum=16))).clip(0,6),
        close_location=where,upper_shadow=ratio(hi-np.maximum(op,cl),width),
        lower_shadow=ratio(np.minimum(op,cl)-lo,width),
        volume_ratio_5=v5,volume_ratio_20=vr,volume_z_20=volume_z,
        close_pressure=pressure*vr,money_flow_5=ratio(roll(pressure*vol,5),roll(vol,5)),
        signed_amount_5=signed,volume_return_5=roll(r*vr,5),price_impact_5=roll(impact,5),
        gap_fade=gap*(1-2*where),volume_rank_1=pd.DataFrame(vr).rank(pct=True,axis=1).to_numpy())
    return dict(x=np.stack(blocks,axis=2),names=np.asarray(names),groups=np.asarray(groups),dates=dates,codes=codes,
                market_state=market,trade_state=trade)
