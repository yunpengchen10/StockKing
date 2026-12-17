"""Point-in-time return co-movement groups."""
import numpy as np
LOOKBACK,STEP,K=60,20,20
MIN_HISTORY,MIN_OVERLAP,MIN_PEERS=48,45,10

def form(history):
    """Exactly 60 preceding sessions. Estimate stock-specific market betas with an intercept."""
    assert history.shape[0]==LOOKBACK
    width=history.shape[1]
    members=np.full((width,K),width,dtype=np.int32)
    good=np.isfinite(history)
    days=good.sum(axis=0)
    idx=np.flatnonzero(days>=MIN_HISTORY)
    if len(idx)<=MIN_PEERS:
        return members
    market=np.nansum(history,axis=1)/good.sum(axis=1).clip(min=1)
    mask=good[:,idx].T
    y=np.where(mask,history[:,idx].T,0.)
    y-=mask*(y.sum(axis=1)/days[idx])[:,None]
    m=mask*market[None,:]
    m-=mask*(m.sum(axis=1)/days[idx])[:,None]
    beta=(y*m).sum(axis=1)/np.maximum((m*m).sum(axis=1),1.e-16)
    z=y-beta[:,None]*m
    valid=(z*z).sum(axis=1)>1.e-12
    idx=idx[valid]
    if len(idx)<=MIN_PEERS:
        return members
    z=np.ascontiguousarray(z[valid],np.float32)
    mask=np.ascontiguousarray(mask[valid],np.float32)
    # Pairwise-complete Pearson correlations. Zero padding is masked out from
    # the count, both means and each sum of squares on the common dates.
    n=mask@mask.T
    cross=z@z.T
    sums=z@mask.T
    ss=(z*z)@mask.T
    cross-=(sums*sums.T)/n
    ss-=(sums*sums)/n
    denominator=np.sqrt(np.maximum(ss,0)*np.maximum(ss.T,0))
    cross/=np.maximum(denominator,1.e-15)
    cross[(n<MIN_OVERLAP)|(denominator<=1.e-12)|(cross<=0)]=-np.inf
    np.fill_diagonal(cross,-np.inf)
    limit=min(K,len(idx)-1)
    chosen=np.argpartition(cross,-limit,axis=1)[:,-limit:].copy()
    values=np.take_along_axis(cross,chosen,axis=1)
    order=np.argsort(-values,axis=1,kind='stable')
    selected=np.take_along_axis(np.where(np.isfinite(values),idx[chosen],width),order,axis=1)
    selected[(selected!=width).sum(axis=1)<MIN_PEERS]=width
    members[idx,:limit]=selected
    assert not np.any(members==np.arange(width)[:,None])
    return members


def indicators(returns, members, first, end):
    """Heat of the frozen other stocks only, computed through the close of each t."""
    assert 4<=first<end<=len(returns)
    k=(members!=returns.shape[1]).sum(axis=1)
    minimum=np.maximum(MIN_PEERS,(3*k+3)//4)
    raw=returns[first:end]
    five=np.ones(raw.shape,dtype=np.float64)
    for lag in range(5):
        five *= 1+returns[first-lag:end-lag]
    five-=1
    def grouped(values, breadth=False):
        extended=np.pad(values,((0,0),(0,1)),constant_values=np.nan)
        picked=extended[:,members]
        counts=np.isfinite(picked).sum(axis=2)
        allowed=(counts>=minimum[None,:]) & np.isfinite(raw)
        mean=np.nansum(picked,axis=2)/np.maximum(counts,1)
        result=[np.where(allowed,mean,np.nan).astype(np.float32)]
        if breadth:
            up=(picked>0).sum(axis=2)/np.maximum(counts,1)
            result.append(np.where(allowed,up,np.nan).astype(np.float32))
        return result
    p1,b=grouped(raw,True)
    p5,=grouped(five)
    return p1,p5,b
