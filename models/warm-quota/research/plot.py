"""Rebuild the README figures from the published CSVs with a local CJK font."""
from pathlib import Path
import sys
import os
from datetime import datetime
import matplotlib
matplotlib.use('Agg')
from matplotlib import pyplot as plt, font_manager
from matplotlib.ticker import FuncFormatter
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import verify

RED = '#BF3339'
GREEN = '#06735C'
BLUE = '#295DA6'
OCHRE = '#A26712'
SLATE = '#65778C'
INK = '#152B45'
TEXT = '#43566C'
GRID = '#E1E7EE'
ZERO = '#8593A4'
OUT = HERE.parent / 'figures'
NAMES = ['仅行情回暖递补', '原日线前 15', '沪深 300', '上证综指']

def fonts():
    if 'CJK_FONT' in os.environ:
        path = os.environ['CJK_FONT']
        font_manager.fontManager.addfont(path)
        return font_manager.FontProperties(fname=path).get_name()
    known = font_manager.get_font_names()
    for name in ['Microsoft YaHei', 'Noto Sans CJK SC', 'Noto Sans SC', 'PingFang SC', 'WenQuanYi Zen Hei', 'SimHei']:
        if name in known:
            return name
    raise RuntimeError('Set CJK_FONT to a Chinese .ttf or .otf font file')

def page(num, title, foot, h=5.9):
    f = plt.figure(figsize=(12, h), facecolor='white')
    f.text(.047, 1-.33/h, 'STOCK KING     /     WARM QUOTA                                   日线模拟      2023.01.03 — 2026.12.16',
           fontsize=10.5, color=SLATE, weight='bold')
    f.text(.945, 1-.33/h, num, fontsize=11, color=RED, ha='right', weight='bold')
    f.text(.047, 1-.79/h, title, color=INK, fontsize=20, weight='bold')
    f.text(.047, .19/h, foot, fontsize=10.6, color=TEXT)
    return f

def axis(ax, which='y'):
    for s in ax.spines.values():
        s.set_visible(False)
    ax.set_axisbelow(True)
    ax.grid(axis=which, color=GRID, linewidth=.8)
    ax.tick_params(labelsize=11.6, colors=TEXT, length=0, pad=8)
    if which == 'y':
        ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f'{v:g}%'))
        ax.axhline(0, lw=1.1, color=ZERO, zorder=1)

def save(f, name):
    f.savefig(OUT / (name + '.png'), dpi=135, metadata={'Software':'Stock King'})
    plt.close(f)

def legend(f, hs, top, space=2.4):
    f.legend(handles=hs, loc='upper left', bbox_to_anchor=(.04,top), ncol=len(hs), fontsize=11.6,
             frameon=False, borderpad=0, handlelength=1.5, columnspacing=space, handletextpad=.55, labelcolor=TEXT)

def annual(years, daily):
    f = page('01', '逐年收益率与同期指数', '按上年末权益连续结转。2023 年从首个交易日开盘起算，2026 年截至 12 月 16 日。指数为价格指数。')
    ax = f.add_axes([.094,.163,.88,.598])
    axis(ax)
    colors = [RED, SLATE, BLUE, OCHRE]
    legend(f,[Patch(color=c,label=l) for c,l in zip(colors,NAMES)],.838)
    x = np.arange(4)
    balances = [10000000] + [int(next(d['legacy_fen'] for d in daily if d['date']==r['end'])) for r in years]
    legacy = np.array(balances[1:])/balances[:-1]-1
    data = [[float(r[k]) for r in years] for k in ('ret','csi','sh')]
    data.insert(1,legacy)
    for i, series in enumerate(data):
        pos = x+(i-1.5)*.212
        ax.bar(pos,np.array(series)*100,.174,color=colors[i])
        for a,v in zip(pos,series):
            ax.text(a,v*100+(1.45 if v>=0 else -1.25),f'{v*100:+.1f}',fontsize=10.6,
                    color=colors[i],weight='bold',ha='center',va='bottom' if v>=0 else 'top')
    ax.set_xticks(x, ['2023','2024','2025','2026 至 12/16'])
    ax.set_xlim(-.5,3.5)
    ax.set_ylim(-23,71)
    ax.set_yticks([-20,0,20,40,60])
    save(f,'annual')

def path(daily):
    f = page('02','10 万元起步的模拟权益曲线','按每日收盘估值，含未平仓浮盈亏。两项价格指数按相同起点换算，虚线表示原日线前 15 的模拟账户。')
    ax = f.add_axes([.10,.158,.77,.593])
    axis(ax)
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v,_: f'{v:g} 万'))
    ax.set_ylim(6,25)
    ax.set_yticks([7.5,10,12.5,15,17.5,20,22.5,25])
    ax.axhline(10, color=ZERO,lw=.9)
    xs = np.arange(len(daily)+1)
    years = [0]+[next(i for i,r in enumerate(daily,1) if r['date'].startswith(str(y))) for y in (2024,2025,2026)]
    ax.set_xticks(years+[len(daily)],['2023','2024','2025','2026','12/16'])
    for i in years[1:]:
        ax.axvline(i,color=GRID,lw=.8)
    ax.set_xlim(0,len(daily))
    lines=[]
    for i,(key,c) in enumerate(zip(['equity_fen','legacy_fen','csi300_factor','shanghai_factor'],[RED,SLATE,BLUE,OCHRE])):
        vals = [10]+[float(r[key])*(1e-6 if i<2 else 10) for r in daily]
        line,=ax.plot(xs,vals,color=c,lw=2 if not i else 1.45,ls='--' if i==1 else '-',label=NAMES[i],zorder=8-i)
        lines.append(line)
        ax.text(xs[-1]+13,vals[-1],f'{vals[-1]:.2f} 万',color=c,va='center',fontsize=11.5,weight='bold')
    legend(f,lines,.838)
    save(f,'equity')

def months(rows):
    f = page('03','48 个月的涨跌分布','数值为模型当月收益率，单位为 %。菱形标记为沪深 300 同期涨跌幅。最后一月只计至 12 月 16 日。',10.1)
    legend(f,[Patch(color=RED,label='盈利月'),Patch(color=GREEN,label='亏损月'),
              Line2D([],[],marker='D',color=BLUE,ls='',markersize=7,label='沪深 300')],.902)
    byyear = [[r for r in rows if r['period'].startswith(str(y))] for y in range(2023,2027)]
    v = np.array([[100*float(r[k]) for r in rows] for k in ['ret','csi']])
    floor = 5*np.floor((v.min()-2.8)/5)
    ceiling = 5*np.ceil((v.max()+2.8)/5)
    for i,batch in enumerate(byyear):
        ax=f.add_axes([.125,.679-.203*i,.841,.171])
        axis(ax)
        ax.set_ylim(floor,ceiling)
        ax.set_xlim(-.5,11.5)
        ax.set_yticks(np.arange(10*np.ceil(floor/10),ceiling+1,10))
        ax.tick_params(axis='y',labelsize=9)
        f.text(.022,.757-.203*i,str(2023+i),color=INK,fontsize=12.7,weight='bold',va='center')
        ax.set_xticks(range(12),[str(k)+'月' for k in range(1,13)] if i==3 else ['']*12)
        for j,r in enumerate(batch):
            val,market=(100*float(r[k]) for k in ('ret','csi'))
            c=RED if val>=0 else GREEN
            ax.bar(j-.10,val,.43,color=c)
            ax.scatter(j+.245,market,marker='D',s=34,edgecolors='white',linewidth=.7,color=BLUE,zorder=5)
            ax.text(j-.10,val+(1 if val>=0 else -1),f'{val:+.1f}',va='bottom' if val>=0 else 'top',
                    color=c,ha='center',fontsize=10,weight='bold')
    save(f,'months')

def compare(models):
    f=page('04','改变筛选规则后，收益和风险如何变化','各组按相同日期、10 万元独立账户和同一组费用假设运行。左图越高代表收益越高，右图越低代表回撤越小。',5.8)
    ids=['legacy','all','loose','fallback','quota','warm']
    names=['原日线前 15','取消名次限制','放宽日线门槛','空榜就递补','仅行情回暖递补','回暖递补并扩容']
    values={r['model']:r for r in models}
    for i,(metric,title,limit,ticks) in enumerate([('ret','累计收益率',143,[0,40,80,120]),('dd','最大回撤幅度',17,[0,5,10,15])]):
        left=[.212,.652][i]
        f.text(left,.77,title,fontsize=12.5,color=INK,weight='bold')
        ax=f.add_axes([left,.16,[.396,.313][i],.58])
        axis(ax,'x')
        ax.set_xlim(0,limit)
        ax.set_xticks(ticks,[f'{k}%' for k in ticks])
        ax.set_ylim(5.6,-.6)
        ax.set_yticks(range(6),names if not i else ['']*6)
        for y,tag in enumerate(ids):
            v=100*float(values[tag][metric])
            c=(RED if i==0 else BLUE) if tag=='quota' else '#ABBBCB'
            ax.barh(y,v,height=.5,color=c)
            ax.text(v+limit*.017,y,f'{v:.2f}%',color=c if tag=='quota' else TEXT,fontsize=11,va='center',
                    weight='bold' if tag=='quota' else 'normal')
        if not i:
            label=ax.get_yticklabels()[4]
            label.set_weight('bold')
            label.set_color(RED)
    save(f,'compare')

if __name__=='__main__':
    verify.main()
    plt.rcParams.update({'font.family':fonts(), 'axes.unicode_minus':False,'text.parse_math':False})
    OUT.mkdir(exist_ok=True)
    daily, rows = verify.load('daily'),verify.load('periods')
    annual([r for r in rows if r['scope']=='year'],daily)
    path(daily)
    months([r for r in rows if r['scope']=='month'])
    compare(verify.load('variants'))
