"""Meteora DLMM LP Position Engine.
OHLCV -> math -> regime -> adaptive range -> bins -> liquidity -> risk -> rebalance.
"""
from __future__ import annotations
import math, random, statistics
from dataclasses import dataclass, asdict
from enum import Enum
from typing import Dict, List, Sequence, Tuple

EPS=1e-12
def clamp(x,lo,hi): return max(lo,min(hi,x))
def safe_div(a,b,default=0.0): return a/b if abs(b)>EPS else default
def mean(xs,default=0.0): return statistics.fmean(xs) if xs else default
def stdev(xs): return statistics.stdev(xs) if len(xs)>=2 else 0.0

def log_returns(prices):
    if len(prices)<2 or any(p<=0 or not math.isfinite(p) for p in prices): raise ValueError("prices must contain >=2 finite positive values")
    return [math.log(prices[i]/prices[i-1]) for i in range(1,len(prices))]

def atr(high,low,close,period=14):
    if not close: return 0.0
    tr=[high[0]-low[0]]
    for i in range(1,len(close)): tr.append(max(high[i]-low[i],abs(high[i]-close[i-1]),abs(low[i]-close[i-1])))
    period=max(2,min(period,len(tr))); a=mean(tr[:period])
    for x in tr[period:]: a=(a*(period-1)+x)/period
    return a

def permutation_entropy(prices,order=3):
    if len(prices)<order: return 0.5
    counts={}; total=0
    for i in range(len(prices)-order+1):
        w=prices[i:i+order]; pat=tuple(sorted(range(order),key=lambda j:(w[j],j)))
        counts[pat]=counts.get(pat,0)+1; total+=1
    h=-sum((n/total)*math.log2(n/total) for n in counts.values())
    return clamp(h/math.log2(math.factorial(order)),0,1)

def z_score(price,reference):
    logs=[math.log(p) for p in reference if p>0]
    return safe_div(math.log(price)-mean(logs),stdev(logs)) if len(logs)>=2 else 0.0

def volume_pressure(returns,volumes):
    if len(returns)!=len(volumes) or not returns: return 0.0
    return clamp(safe_div(sum(r*v for r,v in zip(returns,volumes)),sum(abs(r)*v for r,v in zip(returns,volumes))),-1,1)

def trend_strength(returns):
    if len(returns)<3: return 0.0
    return clamp(safe_div(abs(sum(returns)),math.sqrt(sum(r*r for r in returns))),0,1)

def mean_reversion_force(z,trend): return -math.tanh(z/2)*(1-clamp(trend,0,1))

def liquidity_force(price,high,low,atr_pct):
    if high<=low or price<=0:return 0.0
    u=max(atr_pct,1e-9); dh=max(high-price,0)/price/u; dl=max(price-low,0)/price/u
    return clamp(1/(1+dh*dh)-1/(1+dl*dl),-1,1)

class Regime(str,Enum): CHOPPY="CHOPPY"; NORMAL="NORMAL"; TRENDING="TRENDING"; EXTREME="EXTREME"
class Distribution(str,Enum): SPOT="SPOT"; CURVE="CURVE"; BID_ASK="BID-ASK"

@dataclass(frozen=True)
class Candle: timestamp:int; open:float; high:float; low:float; close:float; volume:float
@dataclass(frozen=True)
class PoolConfig:
    active_bin_id:int; bin_step_bps:float; min_bin_id:int|None=None; max_bin_id:int|None=None
    # Harga pasar di active bin (on-chain). Bila diisi, semua harga bin dihitung
    # dari harga ini. Bila kosong, range center dipakai sebagai perkiraan.
    active_price:float|None=None
@dataclass
class MathSnapshot:
    price:float; atr:float; atr_pct:float; volatility:float; volatility_ratio:float; z_score:float
    trend_strength:float; volume_pressure:float; entropy:float; liquidity_force:float
    mean_reversion_force:float; rvol:float
@dataclass
class RangePlan:
    center_price:float; lower_price:float; upper_price:float; width_pct:float; multipliers:Dict[str,float]
@dataclass
class BinPlan:
    lower_bin:int; active_bin:int; upper_bin:int; lower_price:float; active_price:float; upper_price:float; bin_step_ratio:float
@dataclass
class BinLiquidity:
    bin_id:int; price:float; weight:float; token_a_weight:float; token_b_weight:float
@dataclass
class MonteCarloResult:
    paths:int; horizon_bars:int; p_below:float; p_above:float; p_out_of_range:float
    expected_terminal_price:float; p5:float; p50:float; p95:float
    # Rata-rata bar pertama saat boundary tersentuh (None bila tak pernah keluar).
    mean_first_escape_bars:float|None=None
    # Median bar pertama saat boundary tersentuh: lebih tahan outlier daripada mean.
    median_first_escape_bars:float|None=None
@dataclass
class RiskPlan:
    risk_score:float; probability_out_of_range:float; il_proxy:float
    expected_fee_yield:float; fee_to_il_ratio:float; notes:List[str]
@dataclass
class RebalancePlan: rebalance:bool; urgency:str; reasons:List[str]
@dataclass
class DLMMPosition:
    math:MathSnapshot; regime:Regime; range:RangePlan; bins:BinPlan
    distribution:Distribution; liquidity:List[BinLiquidity]; monte_carlo:MonteCarloResult
    risk:RiskPlan; rebalance:RebalancePlan
    def to_dict(self):
        return {"math":asdict(self.math),"regime":self.regime.value,"range":asdict(self.range),
                "bins":asdict(self.bins),"distribution":self.distribution.value,
                "liquidity":[asdict(x) for x in self.liquidity],"monte_carlo":asdict(self.monte_carlo),
                "risk":asdict(self.risk),"rebalance":asdict(self.rebalance)}

def extract(candles):
    if len(candles)<30: raise ValueError("minimal 30 candle untuk DLMM engine")
    return ([c.open for c in candles],[c.high for c in candles],[c.low for c in candles],
            [c.close for c in candles],[c.volume for c in candles])

def math_engine(candles,atr_period=14):
    _,highs,lows,closes,volumes=extract(candles); rs=log_returns(closes); price=closes[-1]
    a=atr(highs,lows,closes,atr_period); atr_pct=safe_div(a,price)
    sigma=stdev(rs); cur=stdev(rs[-min(30,len(rs)):])
    base=[stdev(rs[i-29:i+1]) for i in range(29,len(rs))]
    baseline=statistics.median(base) if base else sigma
    vr=safe_div(cur,baseline,1.0); rvol=safe_div(mean(volumes[-3:]),mean(volumes[:-3]),1.0)
    rsw=rs[-min(72,len(rs)):]; trend=trend_strength(rsw); z=z_score(price,closes[:-1])
    n=min(len(rs),len(volumes)-1); vp=volume_pressure(rs[-n:],volumes[1:][-n:])
    ent=permutation_entropy(closes[-min(120,len(closes)):]); mr=mean_reversion_force(z,trend)
    lf=liquidity_force(price,max(highs[-72:]),min(lows[-72:]),atr_pct)
    return MathSnapshot(price,a,atr_pct,sigma,vr,z,trend,vp,ent,lf,mr,rvol)

def classify_regime(m):
    if abs(m.z_score)>=2.75 or m.volatility_ratio>=2.0 or m.atr_pct>=0.12:return Regime.EXTREME
    if m.trend_strength>=0.62 and m.entropy<=0.78:return Regime.TRENDING
    if m.trend_strength<=0.32 and m.entropy>=0.68:return Regime.CHOPPY
    return Regime.NORMAL

def range_engine(m,regime,closes):
    fair=math.exp(mean([math.log(p) for p in closes[-min(72,len(closes)):]]))
    mrw=clamp(abs(m.mean_reversion_force),0,.75); center=m.price*(1-mrw)+fair*mrw
    tm={Regime.CHOPPY:.85,Regime.NORMAL:1,Regime.TRENDING:1.30,Regime.EXTREME:1.65}[regime]
    vm=clamp(.85+.35*m.volatility_ratio,.75,1.70); em=.80+.65*m.entropy; mm=1-.22*abs(m.mean_reversion_force)
    # ATR% memecoin bisa menembus 100%+. Tanpa batas, width>1 membuat lower price negatif
    # dan bin_engine gagal di math.log. Width dibatasi agar range selalu valid (lower > 0).
    raw_width=m.atr_pct*tm*vm*em*mm
    width=clamp(raw_width,.01,.90)
    skew=clamp(.12*(m.volume_pressure+m.liquidity_force),-.20,.20)
    lo_f=clamp(width*(1+skew),.01,.95); hi_f=clamp(width*(1-skew),.01,.95)
    lower=center*(1-lo_f); upper=center*(1+hi_f)
    # Kontrak paling dasar sebuah range LP: harga sekarang HARUS berada di dalamnya.
    # Saat harga menjauh dari fair value (mean_reversion_force besar), center bisa
    # bergeser cukup jauh sehingga price < lower atau price > upper. Range seperti
    # itu tidak bisa dipasang dan membuat semua probabilitas menyesatkan, jadi
    # lebarkan sisi yang kurang (tanpa mengubah lebar desain lebih dari perlu).
    containment="inside"
    if m.price<=lower:
        lower=min(lower,m.price*(1-width)); containment="expanded_lower"
    if m.price>=upper:
        upper=max(upper,m.price*(1+width)); containment="expanded_upper"
    if containment!="inside":
        lower=min(lower,m.price*(1-width)); upper=max(upper,m.price*(1+width))
    effective_width=safe_div(upper-lower,2*m.price,width)
    multipliers={"atr_pct":m.atr_pct,"trend":tm,"volatility":vm,"entropy":em,"mean_reversion":mm,
                 "directional_skew":skew,"raw_width":raw_width,"containment":containment,
                 "width_pct_effective":effective_width}
    if raw_width!=width: multipliers["width_clamped_from"]=raw_width
    return RangePlan(center,lower,upper,width,multipliers)

def price_at_bin(active_price,active_bin,bin_id,step_bps):
    return active_price*(1+step_bps/10000)**(bin_id-active_bin)

def bin_engine(r,pool):
    if pool.bin_step_bps<=0: raise ValueError("bin_step_bps must be > 0")
    if r.center_price<=0 or r.lower_price<=0 or r.upper_price<=0:
        raise ValueError("range price harus > 0 (cek range_engine / ATR%)")
    # Harga acuan = harga pasar di active bin. Menebak active bin dari harga tetap
    # dilarang; kalau harga on-chain tidak diberikan, center range dipakai sebagai
    # perkiraan dan itu dicatat di multipliers caller.
    active_price=float(pool.active_price or r.center_price)
    if active_price<=0: raise ValueError("active_price harus > 0")
    step=math.log1p(pool.bin_step_bps/10000)
    lo=pool.active_bin_id+math.floor(math.log(r.lower_price/active_price)/step)
    hi=pool.active_bin_id+math.ceil(math.log(r.upper_price/active_price)/step)
    lo=min(lo,pool.active_bin_id); hi=max(hi,pool.active_bin_id)
    if pool.min_bin_id is not None: lo=max(lo,pool.min_bin_id)
    if pool.max_bin_id is not None: hi=min(hi,pool.max_bin_id)
    ratio=1+pool.bin_step_bps/10000
    return BinPlan(lo,pool.active_bin_id,hi,price_at_bin(active_price,pool.active_bin_id,lo,pool.bin_step_bps),
                   active_price,price_at_bin(active_price,pool.active_bin_id,hi,pool.bin_step_bps),ratio)

def liquidity_distribution(b,m,distribution,max_bins=201):
    ids=list(range(b.lower_bin,b.upper_bin+1)); half=max_bins//2
    if len(ids)>max_bins: ids=list(range(max(b.lower_bin,b.active_bin-half),min(b.upper_bin,b.active_bin+half)+1))
    width=max(abs(b.upper_bin-b.lower_bin),1); skew=clamp(.8*m.volume_pressure+.6*m.liquidity_force,-1,1)
    raw=[]
    for bid in ids:
        x=(bid-b.active_bin)/width
        if distribution==Distribution.SPOT:w=math.exp(-5*x*x)
        elif distribution==Distribution.CURVE:w=max(0,1-abs(x)*1.35)**2
        else:w=math.exp(-7*(x-.22*skew)**2)
        raw.append(max(w,1e-12))
    total=sum(raw); out=[]
    for bid,w in zip(ids,raw):
        price=b.active_price*b.bin_step_ratio**(bid-b.active_bin); weight=w/total
        ta=clamp(.5-.5*math.tanh((price/b.active_price-1)*12),0,1); tb=1-ta
        out.append(BinLiquidity(bid,price,weight,ta*weight,tb*weight))
    return out

def bootstrap_monte_carlo(closes,lower,upper,horizon_bars=24,paths=2000,seed=7,block=None):
    """Moving-block bootstrap atas log-return historis.

    Return pasar tidak i.i.d.: tren dan klaster volatilitas membuat sampling
    per-bar tunggal meremehkan peluang range jebol. Karena itu sampel diambil
    sebagai blok berurutan (overlapping blocks) yang panjangnya ~sqrt(n),
    sehingga autokorelasi jangka pendek tetap terbawa.

    p_below / p_above adalah probabilitas TERMINAL (harga di akhir horizon)
    sehingga p_below + p_inside + p_above == 1, sama dengan mesin Merton.
    p_out_of_range adalah probabilitas PERNAH menyentuh batas selama horizon,
    angka yang dipakai risk / rebalance engine.
    mean/median_first_escape_bars melaporkan waktu sentuh pertama (bar).
    """
    rs=log_returns(closes); n=len(rs)
    block=int(block or 0) or max(1,min(n,int(round(math.sqrt(n)))))
    block=clamp(block,1,n)
    rng=random.Random(seed); terminals=[]; below=above=0; escapes=[]
    for _ in range(max(1,int(paths))):
        p=closes[-1]; escape=None; step=0
        while step<horizon_bars:
            start=rng.randrange(n); take=min(block,horizon_bars-step)
            for k in range(take):
                p*=math.exp(rs[(start+k)%n]); step+=1
                if escape is None and (p<lower or p>upper): escape=step
        terminals.append(p)
        if escape is not None: escapes.append(escape)
        if p<lower: below+=1
        elif p>upper: above+=1
    terminals.sort(); m=len(terminals)
    return MonteCarloResult(paths,horizon_bars,below/m,above/m,len(escapes)/m,mean(terminals),
                            terminals[max(0,int(.05*m)-1)],terminals[max(0,int(.50*m)-1)],terminals[max(0,min(m-1,int(.95*m)-1))],
                            mean(escapes) if escapes else None,
                            statistics.median(escapes) if escapes else None)

def risk_score(p_out_of_range,liquidity_quality=None,directional_pressure=None,
               volatility_ratio=None,z_score=None):
    """Satu-satunya definisi risk score 0..100 yang dipakai semua jalur.

    Setiap komponen dinormalisasi ke 0..1 lalu bobotnya dinormalisasi ulang
    terhadap komponen yang benar-benar tersedia (jalur snapshot tidak punya
    ATR/z-score, jalur historis tidak selalu punya data likuiditas dalam
    MathSnapshot). Versi lama memakai `0.15*abs(z)/3` tanpa clamp sehingga satu
    komponen bisa menembus batas dan skor akhir bergantung pada urutan
    pemotongan; sekarang tidak ada komponen yang tak terbatas.
    """
    parts=[(0.45,clamp(float(p_out_of_range or 0.0),0.0,1.0))]
    if liquidity_quality is not None: parts.append((0.20,1.0-clamp(float(liquidity_quality),0.0,1.0)))
    if directional_pressure is not None: parts.append((0.18,clamp(float(directional_pressure),0.0,1.0)))
    if volatility_ratio is not None: parts.append((0.12,clamp((float(volatility_ratio)-1.0)/1.5,0.0,1.0)))
    if z_score is not None: parts.append((0.10,clamp(abs(float(z_score))/3.0,0.0,1.0)))
    total=sum(w for w,_ in parts) or 1.0
    return clamp(100.0*sum(w*v for w,v in parts)/total,0.0,100.0)

def fee_metrics(expected_terminal_price,center_price,fee_apr=0,horizon_days=1):
    """IL proxy (constant-product) + fee yield horizon + rasio fee/IL.

    `fee_apr` dalam PERSEN per tahun (mis. 7058 = 7058% APR, format Meteora
    datapi), dibagi 100 agar sebanding dengan IL yang berupa fraksi. Versi lama
    memakai fee_apr apa adanya sehingga yield bisa tampil 1.900% untuk satu hari
    dan rasio fee/IL menjadi tidak bermakna.

    Satu implementasi untuk jalur historis (engine) maupun jalur snapshot
    (Review): rasio fee/IL tidak pernah Infinity, hanya None bila IL = 0.
    """
    q=safe_div(expected_terminal_price,center_price,1)
    il=2*math.sqrt(max(q,0))/(1+max(q,0))-1 if q>0 else 0.0
    fy=max(float(fee_apr or 0),0)/100.0*max(float(horizon_days or 0),0)/365
    ratio=(min(safe_div(fy,abs(il),0.0),1e9) if abs(il)>1e-15 else None)
    return il,fy,ratio

def risk_engine(m,r,mc,fee_apr=0,horizon_days=1,liquidity_quality=None):
    il,fy,ratio=fee_metrics(mc.expected_terminal_price,r.center_price,fee_apr,horizon_days)
    directional=clamp(.5*m.trend_strength+.3*abs(m.volume_pressure)+.2*(1-abs(m.mean_reversion_force)),0,1)
    score=risk_score(mc.p_out_of_range,liquidity_quality,directional,m.volatility_ratio,m.z_score)
    notes=[]
    if mc.p_out_of_range>=.35:notes.append("probabilitas out-of-range tinggi")
    if m.volatility_ratio>=1.5:notes.append("volatilitas meningkat")
    if abs(m.z_score)>=2:notes.append("harga jauh dari mean")
    if fee_apr>0 and ratio is not None and ratio<1:notes.append("fee proyeksi belum menutup IL proxy")
    return RiskPlan(score,mc.p_out_of_range,il,fy,ratio,notes)

def rebalance_engine(m,r,mc,regime):
    reasons=[]
    # Posisi harga di dalam range 0..1 (0 = batas bawah, 1 = batas atas).
    # Versi lama membandingkan jarak relatif harga dengan 20% x width_pct, yang
    # mencampur satuan dan membuat hasilnya bergantung pada skew range.
    span=max(r.upper_price-r.lower_price,1e-12)
    pos=clamp((m.price-r.lower_price)/span,0,1)
    if min(pos,1-pos)<=.20: reasons.append("harga mendekati boundary range")
    if regime==Regime.EXTREME: reasons.append("regime EXTREME")
    if m.volatility_ratio>=1.75: reasons.append("volatilitas melonjak")
    if mc.p_out_of_range>=.30: reasons.append("P(out-of-range) tinggi")
    if abs(m.volume_pressure)>=.75 and m.trend_strength>=.60: reasons.append("tekanan volume + trend kuat")
    urgency="HIGH" if len(reasons)>=3 or mc.p_out_of_range>=.50 else "MEDIUM" if reasons else "NONE"
    return RebalancePlan(bool(reasons),urgency,reasons)

def choose_distribution(m,regime):
    if regime==Regime.CHOPPY and abs(m.z_score)<1:return Distribution.CURVE
    if regime==Regime.TRENDING or abs(m.volume_pressure)>.65:return Distribution.BID_ASK
    return Distribution.SPOT

def analyze(candles,pool,fee_apr=0,horizon_bars=24,mc_paths=2000,distribution=None,bar_minutes=15):
    _,_,_,closes,_=extract(candles); m=math_engine(candles); regime=classify_regime(m)
    r=range_engine(m,regime,closes); b=bin_engine(r,pool); dist=distribution or choose_distribution(m,regime)
    liq=liquidity_distribution(b,m,dist); mc=bootstrap_monte_carlo(closes,r.lower_price,r.upper_price,horizon_bars,mc_paths)
    # horizon_bars adalah bar (default 15 menit), sedangkan risk_engine butuh hari.
    horizon_days=max(1,horizon_bars)*max(1,bar_minutes)/1440.0
    risk=risk_engine(m,r,mc,fee_apr,horizon_days); rb=rebalance_engine(m,r,mc,regime)
    return DLMMPosition(m,regime,r,b,dist,liq,mc,risk,rb)

def format_report(p,top_bins=9):
    m,r,b,mc,risk,rb=p.math,p.range,p.bins,p.monte_carlo,p.risk,p.rebalance
    ranked=sorted(p.liquidity,key=lambda x:x.weight,reverse=True)[:top_bins]
    lines=["=== METEORA DLMM LP ENGINE ===",f"REGIME       : {p.regime.value}",f"PRICE        : {m.price:.10g}",
           f"ATR / ATR%   : {m.atr:.10g} / {m.atr_pct*100:.3f}%",f"VOL / RATIO  : {m.volatility:.6f} / {m.volatility_ratio:.2f}x",
           f"Z-SCORE      : {m.z_score:.3f}",f"TREND        : {m.trend_strength:.3f}",f"VOL PRESSURE : {m.volume_pressure:+.3f}",
           f"ENTROPY      : {m.entropy:.3f}",f"LIQ FORCE    : {m.liquidity_force:+.3f}",f"MEAN REVERT  : {m.mean_reversion_force:+.3f}",
           "",f"RANGE        : {r.lower_price:.10g} -> {r.center_price:.10g} -> {r.upper_price:.10g}",f"WIDTH        : {r.width_pct*100:.3f}%",
           f"BINS         : {b.lower_bin} -> {b.active_bin} -> {b.upper_bin}",f"DISTRIBUTION : {p.distribution.value}","",
           f"MC P(OUT)    : {mc.p_out_of_range*100:.2f}% (pernah menyentuh batas)",
           f"MC P(INSIDE) : {max(0.0,1-mc.p_below-mc.p_above)*100:.2f}% di akhir horizon | P(BELOW): {mc.p_below*100:.2f}% | P(ABOVE): {mc.p_above*100:.2f}%",
           f"ESCAPE (bar) : mean={mc.mean_first_escape_bars if mc.mean_first_escape_bars is not None else 'tidak jebol'}"
           f" | median={mc.median_first_escape_bars if mc.median_first_escape_bars is not None else 'tidak jebol'}",
           f"RISK SCORE   : {risk.risk_score:.1f}/100",f"IL PROXY     : {risk.il_proxy*100:.3f}%",f"FEE YIELD    : {risk.expected_fee_yield*100:.4f}%",
           "",f"REBALANCE    : {'YES' if rb.rebalance else 'NO'} ({rb.urgency})",f"REASONS      : {', '.join(rb.reasons) if rb.reasons else 'range masih sehat'}","",
           "TOP LIQUIDITY BINS:"]
    lines += [f"  {x.bin_id:>8} price={x.price:.10g} weight={x.weight*100:6.2f}%" for x in ranked]
    return "\n".join(lines)
