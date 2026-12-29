"""Pump-to-DLMM opportunity scanner. Stdlib only."""
from __future__ import annotations
import json, math, random, statistics, time, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dlmm_lp_engine import (
    Candle, atr, mean, stdev, math_engine, classify_regime, range_engine,
    bootstrap_monte_carlo, risk_engine, risk_score, fee_metrics,
)
from pathlib import Path

from radar_state import OhlcvCache, SnapshotStore

UA="pool-dlmm-dashboard/1.0"; DEX_URL="https://api.dexscreener.com"; TIMEOUT=5

GMGN_WEB_URL="https://gmgn.ai/sol/token/"

def gmgn_url(token):
    return GMGN_WEB_URL + urllib.parse.quote(str(token or ""), safe="")

def json_safe(value):
    """Bersihkan payload dari NaN/Infinity.

    JSON Python menerima float('inf')/nan, tapi JSON.parse di browser tidak:
    satu Infinity saja membuat seluruh halaman Review gagal. Nilai tak hingga
    dikirim sebagai None (tidak ada), bukan angka palsu.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value

def get_json(url):
    req=urllib.request.Request(url,headers={"User-Agent":UA,"Accept":"application/json;version=20230203"})
    with urllib.request.urlopen(req,timeout=TIMEOUT) as r:return json.loads(r.read().decode())

def clamp(x,a,b):return max(a,min(b,x))
def score01(x):return clamp(float(x),0,1)
def safe_div(a,b,d=0):return a/b if b else d

FORMULA_ENGINE_VERSION = "POOL-INTEL-6"


class NotFound(RuntimeError):
    """Pair/pool tidak ada di sumber data (dipetakan ke HTTP 404)."""

# --- Jalur A: OHLCV asli (GeckoTerminal + Meteora) -----------------------------
# GeckoTerminal menyediakan candle OHLCV publik tanpa API key. Review memakai
# sumber ini untuk mengaktifkan jalur historical (math/range/bootstrap dari
# candle nyata). Bila gagal, Review tetap jalan di jalur snapshot — tidak
# pernah membuat candle sintetis.
GT_URL = "https://api.geckoterminal.com/api/v2"
METEORA_DLMM_URL = "https://dlmm.datapi.meteora.ag"
EXT_TIMEOUT = 6
MIN_HISTORICAL_CANDLES = 30

# DexScreener chainId -> GeckoTerminal network id (yang berbeda dari chainId).
GT_NETWORKS = {
    "ethereum": "eth", "bsc": "bsc", "polygon": "polygon_pos",
    "avax": "avalanche", "avalanche": "avalanche", "fantom": "fantom",
    "cronos": "cronos", "celo": "celo", "harmony": "harmony",
    "linea": "linea", "scroll": "scroll", "zksync": "zksync",
    "mantle": "mantle", "aurora": "aurora", "klaytn": "kaia", "kaia": "kaia",
    "moonbeam": "moonbeam", "berachain": "berachain", "sui": "sui",
    "aptos": "aptos", "sei": "sei", "tron": "tron", "near": "near",
    "injective": "injective", "stellar": "stellar", "monad": "monad",
    "hyperliquid": "hyperliquid", "solana": "solana",
}

def gt_network(chain):
    c = str(chain or "").strip().lower()
    return GT_NETWORKS.get(c, c)

def _ext_json(url, timeout=EXT_TIMEOUT):
    if url.startswith(GT_URL) and not _gt_budget_ok():
        raise RuntimeError("GeckoTerminal rate limit: kuota per menit tercapai")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as exc:
        # HTTP 429 -> jeda agresif supaya review berikutnya langsung fallback snapshot.
        if getattr(exc, "code", None) == 429 and url.startswith(GT_URL):
            _GT_WINDOW["cooldown_until"] = time.time() + 45
        raise

# Kuota hemat untuk API publik GeckoTerminal (tanpa API key): ~30 call/menit.
_GT_WINDOW = {"start": 0.0, "count": 0, "cooldown_until": 0.0}
_GT_MAX_PER_MIN = 26

def _gt_budget_ok():
    now = time.time()
    if now < _GT_WINDOW["cooldown_until"]:
        return False
    if now - _GT_WINDOW["start"] >= 60:
        _GT_WINDOW["start"] = now
        _GT_WINDOW["count"] = 0
    if _GT_WINDOW["count"] >= _GT_MAX_PER_MIN:
        _GT_WINDOW["cooldown_until"] = _GT_WINDOW["start"] + 60
        return False
    _GT_WINDOW["count"] += 1
    return True

def parse_ohlcv(rows):
    """GeckoTerminal ohlcv_list: [unix_ts, open, high, low, close, volume] (descending).

    Baris rusak/invalid dilewati; hasil diurutkan menaik per timestamp.
    """
    out = []
    for row in rows or []:
        try:
            ts, o, h, l, c, v = (float(row[i]) for i in range(6))
        except (TypeError, ValueError, IndexError):
            continue
        if min(o, h, l, c) <= 0 or v < 0:
            continue
        if not all(map(math.isfinite, (o, h, l, c, v))):
            continue
        out.append(Candle(int(ts), o, h, l, c, v))
    out.sort(key=lambda x: x.timestamp)
    return out

def _gt_search_candidates(pair_address, token_address, net0, limit=2):
    """Kandidat cadangan dari pencarian GeckoTerminal (network pool + base token cocok)."""
    out = []
    seen = set()
    for query in (pair_address, token_address):
        if not query or len(out) >= limit:
            continue
        try:
            data = _ext_json(
                f"{GT_URL}/search/pools?query={urllib.parse.quote(str(query), safe='')}"
            )
        except Exception:
            continue
        hits = []
        for item in (data.get("data") or []):
            attrs = item.get("attributes") or {}
            addr = attrs.get("address")
            rels = item.get("relationships") or {}
            base_id = str(((rels.get("base_token") or {}).get("data") or {}).get("id") or "")
            pid = str(item.get("id") or "")
            net = pid.split("_", 1)[0] if "_" in pid else pid
            if token_address and base_id and not base_id.lower().endswith(str(token_address).lower()):
                continue
            if not net or not addr:
                continue
            hits.append((0 if net == net0 else 1, net, addr))
        hits.sort()
        for _, net, addr in hits:
            key = (net, str(addr).lower())
            if key in seen:
                continue
            seen.add(key)
            out.append((net, str(addr)))
            if len(out) >= limit:
                break
    return out

def fetch_ohlcv(chain, pair_address, token_address=None):
    """Ambil candle OHLCV asli dari GeckoTerminal. Tidak pernah melempar error.

    - Coba pool langsung; hanya resolve via pencarian bila pool tidak ditemukan.
    - Cascade aggregate 15 -> 5 -> 1 menit supaya pool muda pun tetap >= 30 candle.
    - Ada kuota per-menit: bila tercapai/429, Review langsung fallback snapshot.
    Mengembalikan (candles, diag); bila candles kosong, diag['error'] menjelaskan alasannya.
    """
    diag = {"source": "GeckoTerminal", "network": None, "pool": None,
            "aggregate": None, "candles": 0, "error": None}
    if not pair_address:
        diag["error"] = "pair kosong"
        return [], diag
    net0 = gt_network(chain)
    candidates = [(net0, str(pair_address))] if net0 else []
    tried, searched, got_any = set(), False, False
    last_error = None
    idx = 0
    while idx < len(candidates):
        net, pool = candidates[idx]
        idx += 1
        key = (net, pool.lower())
        if key in tried:
            continue
        tried.add(key)
        for aggregate in (15, 5, 1):
            url = (f"{GT_URL}/networks/{net}/pools/{urllib.parse.quote(pool, safe='')}"
                   f"/ohlcv/minute?aggregate={aggregate}&limit=300")
            try:
                data = _ext_json(url)
            except Exception as exc:
                # 404 = pool tidak ada di network ini; jangan coba aggregate lain.
                last_error = str(exc)[:160]
                break
            rows = ((data.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
            candles = parse_ohlcv(rows)
            if candles:
                got_any = True
            if len(candles) >= MIN_HISTORICAL_CANDLES:
                diag.update(network=net, pool=pool, aggregate=aggregate,
                            candles=len(candles), error=None)
                return candles, diag
            last_error = f"pool muda: {len(candles)} candle < {MIN_HISTORICAL_CANDLES}"
        # Pool tidak ditemukan/tidak ada candle sama sekali -> sekali resolve via pencarian.
        if not searched and not got_any:
            searched = True
            for net2, addr2 in _gt_search_candidates(pair_address, token_address, net0):
                if (net2, addr2.lower()) not in tried:
                    candidates.append((net2, addr2))
    diag["error"] = str(last_error or "OHLCV tidak tersedia")
    return [], diag

def fetch_meteora_pool(pair_address):
    """Metadata pool DLMM asli dari Meteora (fee APR, bin_step, TVL).

    Mengembalikan None bila pair bukan pool DLMM Meteora atau API tidak
    menemukannya. Dipakai untuk fee APR aktual + bin_step (tanpa menebak
    active bin).
    """
    if not pair_address:
        return None
    data = _ext_json(f"{METEORA_DLMM_URL}/pools/{urllib.parse.quote(str(pair_address), safe='')}")
    config = data.get("pool_config") or {}
    out = {
        "source": "Meteora datapi",
        "address": data.get("address"),
        "apr": data.get("apr"),
        "apy": data.get("apy"),
        "tvl": data.get("tvl"),
        "current_price": data.get("current_price"),
        "base_fee_pct": config.get("base_fee_pct"),
        "bin_step": config.get("bin_step"),
    }
    if out["apr"] is None and out["bin_step"] is None:
        return None
    return out

def _historical_block(candles, bar_minutes, horizon_bars, mc_paths, fee_apr=0.0,
                      liquidity_quality=None):
    """Jalur A: OHLCV asli -> math -> regime -> range -> bootstrap MC -> risk."""
    m = math_engine(candles)
    regime = classify_regime(m)
    closes = [c.close for c in candles]
    r = range_engine(m, regime, closes)
    horizon_bars = max(1, int(horizon_bars))
    requested_paths = max(1, int(mc_paths))
    # Budget komputasi (paths x bars) dibatasi supaya Review tetap responsif,
    # tetapi tidak pernah MELEBIHI jumlah path yang diminta caller. Jumlah
    # yang benar-benar dipakai selalu ikut di payload (monte_carlo.paths).
    budget = clamp(400_000 // horizon_bars, 1, requested_paths)
    res = bootstrap_monte_carlo(closes, r.lower_price, r.upper_price, horizon_bars, int(budget))
    p_inside = max(0.0, 1.0 - res.p_below - res.p_above)
    horizon_minutes = horizon_bars * max(1, int(bar_minutes))
    horizon_days = horizon_minutes / 1440.0
    risk = risk_engine(m, r, res, fee_apr, horizon_days, liquidity_quality)
    return {
        "candles": len(candles),
        "bar_minutes": int(bar_minutes),
        "horizon_bars": horizon_bars,
        "horizon_minutes": horizon_minutes,
        "paths_requested": requested_paths,
        "regime": regime.value,
        "math": {
            "price": m.price, "atr": m.atr, "atr_pct": m.atr_pct,
            "volatility": m.volatility, "volatility_ratio": m.volatility_ratio,
            "z_score": m.z_score, "trend_strength": m.trend_strength,
            "volume_pressure": m.volume_pressure, "entropy": m.entropy,
            "liquidity_force": m.liquidity_force,
            "mean_reversion_force": m.mean_reversion_force, "rvol": m.rvol,
        },
        "range": {
            "lower": r.lower_price, "center": r.center_price, "upper": r.upper_price,
            "width_pct": r.width_pct,
            "width_pct_effective": (r.upper_price - r.lower_price) / (2 * m.price),
            "multipliers": r.multipliers,
            "source": "Jalur A: range_engine (ATR% x multiplier)",
        },
        "monte_carlo": {
            "paths": res.paths,
            "paths_requested": requested_paths,
            "horizon_bars": res.horizon_bars,
            "bar_minutes": int(bar_minutes),
            "horizon_minutes": horizon_minutes,
            "p_below": res.p_below,
            "p_inside": p_inside,
            "p_inside_definition": "terminal (harga di akhir horizon)",
            "p_above": res.p_above,
            "p_out_of_range": res.p_out_of_range,
            "p_ever_out_of_range": res.p_out_of_range,
            "p_survive_range": 1.0 - res.p_out_of_range,
            "expected_terminal_price": res.expected_terminal_price,
            "p05": res.p5,
            "p50": res.p50,
            "p95": res.p95,
            "mean_first_escape_bars": res.mean_first_escape_bars,
            "median_first_escape_bars": res.median_first_escape_bars,
            "current_price": m.price,
            "historical_candles": len(candles),
            "historical_source": "GeckoTerminal OHLCV",
            "model": "moving-block bootstrap Monte Carlo (historical log-returns)",
            "model_equation": "S(t+dt) = S(t) * exp(blok log-return riil berurutan)",
            "confidence": "MEDIUM",
            "range": {"lower": r.lower_price, "upper": r.upper_price},
        },
        "risk": risk,
    }


def fetch_seed_tokens():
    """Tool-Trade discovery: boosted tokens from DexScreener, all chains."""
    paths = (
        "/token-boosts/latest/v1",
        "/token-boosts/top/v1",
    )

    def one(path):
        try:
            data = get_json(DEX_URL + path)
            return data if isinstance(data, list) else [], None
        except Exception as exc:
            return [], str(exc)[:180]

    seen = set()
    out = []
    errors = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(one, paths))

    for items, err in results:
        if err:
            errors.append({"stage": "seed-feed", "error": err})
        for item in items:
            if not isinstance(item, dict):
                continue
            chain = str(item.get("chainId") or "").strip().lower()
            address = item.get("tokenAddress")
            if not chain or not address:
                continue
            address = str(address)
            key = f"{chain}:{address.lower()}"
            if key in seen:
                continue
            seen.add(key)
            out.append({"chainId": chain, "tokenAddress": address})

    return out[:300], errors


def fetch_pairs_batch(tokens):
    """Tool-Trade discovery: resolve tokens in DexScreener batches."""
    if not tokens:
        return [], 0, []

    batches = [tokens[i:i + 30] for i in range(0, len(tokens), 30)]
    all_pairs = []
    errors = []
    cursor = 0

    def worker():
        nonlocal cursor
        while True:
            idx = cursor
            cursor += 1
            if idx >= len(batches):
                return
            batch = batches[idx]
            addresses = ",".join(t["tokenAddress"] for t in batch)
            try:
                data = get_json(
                    DEX_URL + "/latest/dex/tokens/" +
                    urllib.parse.quote(addresses, safe=",")
                )
                pairs = data.get("pairs") or [] if isinstance(data, dict) else []
                all_pairs.extend(pairs)
            except Exception as exc:
                if len(errors) < 8:
                    errors.append({"stage": "token-batch", "error": str(exc)[:180]})

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: worker(), range(4)))

    return all_pairs, len(errors), errors


def fetch_dexscreener_pairs():
    """Tool-Trade radar source. No keyword search and no chain restriction."""
    diag = {
        "source": "Tool-Trade",
        "feed_tokens": 0,
        "pairs": 0,
        "chains": {},
        "errors": [],
    }

    tokens, feed_errors = fetch_seed_tokens()
    diag["feed_tokens"] = len(tokens)
    diag["errors"].extend(feed_errors[:8])

    pairs, batch_failures, batch_errors = fetch_pairs_batch(tokens)
    diag["errors"].extend(batch_errors[:8])
    diag["batch_failures"] = batch_failures

    unique = {}
    for pair in pairs:
        if not isinstance(pair, dict):
            continue
        chain = str(pair.get("chainId") or "").strip().lower()
        address = str(pair.get("pairAddress") or "").strip()
        if not chain or not address:
            continue
        unique[f"{chain}:{address.lower()}"] = pair

    for pair in unique.values():
        chain = str(pair.get("chainId") or "").strip().lower()
        diag["chains"][chain] = int(diag["chains"].get(chain, 0)) + 1

    diag["pairs"] = len(unique)
    return list(unique.values()), diag

def continuation_score(price_change,volume,liquidity,txns,buys,sells,age_h,price_change_5m=0):
    pump=score01((price_change-.12)/1.20)
    vol=score01(math.log1p(max(volume,0))/math.log1p(5_000_000))
    liq=score01(math.log1p(max(liquidity,0))/math.log1p(1_000_000))
    activity=score01(math.log1p(max(txns,0))/math.log1p(10_000))
    buy_ratio=safe_div(buys,buys+sells,.5); pressure=score01((buy_ratio-.35)/.30)
    age=score01(1-math.exp(-max(age_h,0)/12))
    cooldown=1 if price_change_5m<=.08 else score01(1-(price_change_5m-.08)/.20)
    return 100*(.28*pump+.23*vol+.12*liq+.12*activity+.13*pressure+.07*age+.05*cooldown)

MEME_BLOCKLIST = {
    "SOL","WSOL","USDC","USDT","USDE","DAI","USD1","PYUSD","FDUSD",
    "BTC","WBTC","ETH","WETH","JITOSOL","MSOL","JUP","JTO","RAY","ORCA",
    "PYTH","LINK","UNI","AAVE","WEN","DRIFT","JUPSOL"
}

MEME_WORDS = {
    "meme","pepe","dog","doge","cat","frog","inu","shib","wif","bonk",
    "wojak","chad","trump","moon","pump","baby","goat","mog","popcat",
    "slerf","pnut","brett","based","kitty","ape","bear","bull",
    "elon","samoyed","floki","toshi","bobo","turbo","andy","giga","sigma",
    "npc","ponke","michi","myro","nosana","wen"
}

UTILITY_WORDS = {
    "protocol","network","finance","swap","dex","oracle","wallet","staking",
    "governance","bridge","index","vault","dao","market","exchange","lend",
    "liquid","yield","restake","perps","perpetual","infrastructure"
}

def _token_text(p):
    base=p.get("baseToken") or {}
    symbol=str(base.get("symbol") or "").strip()
    name=str(base.get("name") or "").strip()
    return symbol, name

def memecoin_score(p):
    """Heuristic score 0..100 for meme-like Solana launches."""
    symbol, name = _token_text(p)
    sym=symbol.lower()
    nm=name.lower()
    hay=(sym+" "+nm).strip()
    dex=str(p.get("dexId") or "").lower()

    if not symbol or symbol.upper() in MEME_BLOCKLIST:
        return 0, ["blocked asset"]

    score=0.0
    reasons=[]

    if any(w in hay for w in MEME_WORDS):
        score += 42
        reasons.append("meme keyword")

    if "pump" in dex and "fun" in dex:
        score += 42
        reasons.append("pump.fun origin")

    if len(symbol) <= 6:
        score += 5
        reasons.append("short ticker")
    if any(ch.isdigit() for ch in symbol):
        score += 2

    ch=p.get("priceChange") or {}
    vol=p.get("volume") or {}
    tx=p.get("txns") or {}
    v1=float(vol.get("h1") or 0)
    liq=float((p.get("liquidity") or {}).get("usd") or 0)
    t1=tx.get("h1") or {}
    buys=int(t1.get("buys") or 0)
    sells=int(t1.get("sells") or 0)
    txns=buys+sells
    created=p.get("pairCreatedAt") or 0
    age_h=max(0,(time.time()*1000-created)/3600000) if created else 999
    h1=abs(float(ch.get("h1") or 0))
    h24=abs(float(ch.get("h24") or 0))

    if age_h <= 24 and txns >= 30:
        score += 18
        reasons.append("new + active")
    elif age_h <= 72 and txns >= 50:
        score += 12
        reasons.append("young + active")
    elif age_h <= 168 and txns >= 100:
        score += 6
        reasons.append("recent + active")

    if liq and liq <= 500_000 and v1 >= max(500, liq*0.10):
        score += 10
        reasons.append("small-liquidity/high-turnover")

    if txns >= 200:
        score += 6
        reasons.append("high transaction activity")

    if h1 >= 8 or h24 >= 15:
        score += 6
        reasons.append("momentum")

    if any(w in hay for w in UTILITY_WORDS):
        score -= 30
        reasons.append("utility keyword")

    return clamp(score,0,100), reasons

def is_memecoin_pair(p):
    score,_=memecoin_score(p)
    return score >= 35

def lp_opportunity_score(h1, h24, m5, volume_1h, liquidity, txns, buy_ratio, strategy="balanced"):
    """
    Balanced LP score 0..100.

    This is a discovery-stage proxy, not an estimated fee APR:
    - Fee potential: turnover relative to liquidity.
    - Range quality: rewards activity without extreme directional movement.
    - Volatility quality: moderate movement beats both dead and explosive markets.
    - Liquidity quality: larger pools get more stability weight.
    - Activity: transaction density.
    - Directional risk: strong one-way moves are penalized.
    """
    vol_liq = safe_div(volume_1h, max(liquidity, 1), 0)
    fee_potential = score01(math.log1p(max(vol_liq, 0)) / math.log1p(20))

    abs_move = abs(h1)
    short_move = abs(m5)
    # Sweet spot for a balanced LP: active but not already running away.
    range_quality = (
        0.55 * (1 - score01(max(abs_move - 4, 0) / 46)) +
        0.25 * (1 - score01(max(short_move - 2, 0) / 18)) +
        0.20 * (1 - score01(max(abs(h24) - 20, 0) / 120))
    )
    range_quality = clamp(range_quality, 0, 1)

    # Each LP mode has a different volatility sweet spot.
    movement = 0.45 * abs_move + 0.25 * short_move + 0.30 * abs(h24)
    target_vol = {"conservative": 10, "balanced": 18, "aggressive": 28}.get(strategy, 18)
    volatility_quality = clamp(1 - abs(movement - target_vol) / 45, 0, 1)

    liquidity_quality = score01(math.log1p(max(liquidity, 0)) / math.log1p(2_000_000))
    activity = score01(math.log1p(max(txns, 0)) / math.log1p(10_000))

    balance = 1 - min(abs(buy_ratio - 0.5) / 0.5, 1)
    directional_risk = 1 - score01(
        max(abs(h1) - 8, 0) / 42 +
        max(abs(m5) - 5, 0) / 25
    )

    components = {
        "fee_potential": round(100 * fee_potential, 2),
        "range_quality_proxy": round(100 * range_quality, 2),
        "volatility_quality": round(100 * volatility_quality, 2),
        "liquidity_quality": round(100 * liquidity_quality, 2),
        "activity": round(100 * activity, 2),
        "directional_safety": round(100 * directional_risk, 2),
    }

    weights = {
        "conservative": (0.18, 0.30, 0.17, 0.20, 0.05, 0.10),
        "balanced":     (0.25, 0.25, 0.15, 0.15, 0.10, 0.10),
        "aggressive":   (0.32, 0.18, 0.10, 0.10, 0.15, 0.15),
    }.get(strategy, (0.25, 0.25, 0.15, 0.15, 0.10, 0.10))
    score = 100 * (
        weights[0] * fee_potential +
        weights[1] * range_quality +
        weights[2] * volatility_quality +
        weights[3] * liquidity_quality +
        weights[4] * activity +
        weights[5] * directional_risk
    )
    # Balanced LP prefers two-sided flow. Do not destroy the score for momentum.
    score *= 0.92 + 0.08 * balance
    return clamp(score, 0, 100), components


def fresh_entry_score(p, meme_score, age_h, h1, h6, h24, v1, v24, liq, txns, buy_ratio):
    """Fresh Meme Entry Score: young + active + early momentum."""
    if age_h < 0.5 or age_h > 168:
        return 0, ["outside fresh window"]

    # Main LP discovery zone is 1-3 days. Very young launches remain
    # eligible, but they do not receive the same freshness bonus.
    if age_h < 6:
        freshness = 0.60
    elif age_h < 24:
        freshness = 0.60 + 0.25 * ((age_h - 6) / 18)
    elif age_h <= 48:
        freshness = 1.00
    elif age_h <= 72:
        freshness = 0.90
    elif age_h <= 96:
        freshness = 0.65
    else:
        freshness = 0.65 * (1 - ((age_h - 96) / 72))
    freshness = clamp(freshness, 0, 1)

    v1_liq = safe_div(v1, max(liq, 1), 0)
    v24_liq = safe_div(v24, max(liq, 1), 0)
    turnover = clamp(
        0.55 * score01(math.log1p(v1_liq) / math.log1p(8)) +
        0.45 * score01(math.log1p(v24_liq) / math.log1p(25)), 0, 1
    )

    h1_signal = score01((h1 - 1) / 24)
    h6_signal = score01((h6 - 5) / 90)
    h24_signal = score01((h24 - 10) / 180)
    momentum = 0.42 * h1_signal + 0.33 * h6_signal + 0.25 * h24_signal

    activity = score01(math.log1p(txns) / math.log1p(1200))
    pressure = score01((buy_ratio - 0.43) / 0.24)
    liquidity_band = (
        score01(math.log1p(max(liq, 0)) / math.log1p(250_000))
        if liq <= 250_000 else
        score01(1 - (liq - 250_000) / 1_500_000)
    )
    meme_identity = score01(meme_score / 70)

    score = 100 * (
        0.20 * freshness + 0.24 * turnover + 0.22 * momentum +
        0.13 * activity + 0.10 * pressure + 0.06 * liquidity_band +
        0.05 * meme_identity
    )

    runaway_penalty = (
        0.18 * score01((h1 - 35) / 80) +
        0.10 * score01((h24 - 250) / 750)
    )
    score *= (1 - runaway_penalty)

    reasons=[]
    if age_h <= 24: reasons.append("fresh <24h")
    elif age_h <= 72: reasons.append("young <3d")
    else: reasons.append("recent <7d")
    if v1_liq >= 0.25: reasons.append("volume ignition")
    if h1 >= 3 or h6 >= 10: reasons.append("momentum")
    if buy_ratio >= 0.56: reasons.append("buy pressure")
    if txns >= 100: reasons.append("active flow")
    if h24 >= 30: reasons.append("already moving")
    if h1 > 35: reasons.append("runaway penalty")
    return clamp(score, 0, 100), reasons


def rank_pair(p, strategy="balanced"):
    ch=p.get("priceChange") or {}; vol=p.get("volume") or {}; tx=p.get("txns") or {}
    h1=float(ch.get("h1") or 0); m5=float(ch.get("m5") or 0)
    h6=float(ch.get("h6") or 0); h24=float(ch.get("h24") or 0)
    v1=float(vol.get("h1") or 0); v24=float(vol.get("h24") or 0)
    liq=float((p.get("liquidity") or {}).get("usd") or 0)
    t1=tx.get("h1") or {}; buys=int(t1.get("buys") or 0); sells=int(t1.get("sells") or 0)
    txns=buys+sells
    created=p.get("pairCreatedAt") or int(time.time()*1000); age_h=max(0,(time.time()*1000-created)/3600000)
    buy_ratio=safe_div(buys,buys+sells,.5); vol_liq=v1/max(liq,1)

    lp_score, lp_components = lp_opportunity_score(h1, h24, m5, v1, liq, txns, buy_ratio, strategy=strategy)
    meme_score,meme_reasons=memecoin_score(p)
    fresh_score,fresh_reasons=fresh_entry_score(p,meme_score,age_h,h1,h6,h24,v1,v24,liq,txns,buy_ratio)

    discovery_score=clamp(0.68*fresh_score + 0.20*lp_score + 0.12*meme_score, 0, 100)
    return discovery_score,{
      "price":float(p.get("priceUsd") or 0),"h1":h1,"m5":m5,
      "h6":float(ch.get("h6") or 0),"h24":h24,"v1":v1,
      "v24":float(vol.get("h24") or 0),"liquidity":liq,"buy_ratio":buy_ratio,
      "vol_liq":vol_liq,"age_h":age_h,"pair":p.get("pairAddress"),"dex":p.get("dexId"),
      "url":p.get("url"),"base":p.get("baseToken",{}).get("symbol"),
      "name":p.get("baseToken",{}).get("name"),"quote":p.get("quoteToken",{}).get("symbol"),
      "score":discovery_score,"lp_score":lp_score,"lp_strategy":strategy.upper(),
      "lp_components":lp_components,
      "memecoin_score":meme_score,"meme_reasons":meme_reasons,
      "fresh_score":fresh_score,"fresh_reasons":fresh_reasons,
      "meteora":str(p.get("dexId","")).lower() in {"meteora","meteora-dlmm","meteora-dlmm2"},
      "token":(p.get("baseToken") or {}).get("address"),
      "gmgn_url":gmgn_url((p.get("baseToken") or {}).get("address"))
    }

def fetch_search_pairs():
    """Backward-compatible alias for the rebuilt DexScreener discovery."""
    return fetch_dexscreener_pairs()

def _poisson_sample(rng, lam):
    """Exact Poisson sampler for the Merton jump-count process."""
    lam = max(0.0, float(lam))
    if lam == 0.0:
        return 0
    if lam < 30.0:
        limit = math.exp(-lam)
        k = 0
        p = 1.0
        while p > limit:
            k += 1
            p *= rng.random()
        return k - 1
    # Stable normal approximation for very large Poisson means.
    return max(0, int(round(rng.gauss(lam, math.sqrt(lam)))))


def snapshot_monte_carlo(price, m5, h1, h6, h24, volume_1h, volume_24h, liquidity,
                          buys, sells, transactions, lower, upper, horizon_bars=96, paths=2000,
                          seed=None):
    """
    Merton (1976) jump-diffusion Monte Carlo driven by the live DexScreener state.

    The stochastic process is the original Merton structure:
        dS/S = (mu - lambda*k)dt + sigma*dW + (Y - 1)dN
        Y = exp(N(mu_J, sigma_J^2))
        k = E[Y - 1] = exp(mu_J + sigma_J^2/2) - 1
        N ~ Poisson(lambda*dt)

    We estimate the model parameters from the current snapshot because this
    repository intentionally has no synthetic/historical candles. The
    parameter-estimation layer is Pool-specific; the Merton simulation itself
    follows the standard jump-diffusion equation.
    """
    if price <= 0:
        raise ValueError("Harga live tidak valid.")

    total = max(1, int(buys) + int(sells))
    buy_ratio = clamp(safe_div(buys, total, 0.5), 0, 1)
    buy_pressure = (buy_ratio - 0.5) * 2.0

    volume_liq = safe_div(float(volume_1h or 0), max(float(liquidity or 0), 1), 0)
    volume_24_liq = safe_div(float(volume_24h or 0), max(float(liquidity or 0), 1), 0)
    volume_acceleration = safe_div(float(volume_1h or 0), max(float(volume_24h or 0) / 24.0, 1.0), 0)
    volume_force = clamp(
        0.65 * score01(math.log1p(max(volume_liq, 0)) / math.log1p(20)) +
        0.35 * score01(math.log1p(max(volume_24_liq, 0)) / math.log1p(60)),
        0, 1
    )
    acceleration_force = score01(volume_acceleration / 3.0)
    activity_force = score01(math.log1p(max(int(transactions), 0)) / math.log1p(1000))

    # Thin liquidity increases jump intensity and jump dispersion.
    liquidity_force = 1 - score01(
        math.log1p(max(float(liquidity or 0), 0)) / math.log1p(2_000_000)
    )

    momentum = clamp(
        0.40 * math.tanh(float(m5 or 0) / 8.0) +
        0.30 * math.tanh(float(h1 or 0) / 25.0) +
        0.20 * math.tanh(float(h6 or 0) / 60.0) +
        0.10 * math.tanh(float(h24 or 0) / 180.0),
        -1, 1
    )
    directional_pressure = clamp(
        0.58 * buy_pressure + 0.42 * momentum, -1, 1
    )

    # Pool-specific calibration layer: current state -> Merton parameters.
    # These are annualized parameters required by the continuous-time model.
    dt = 15.0 / (365.0 * 24.0 * 60.0)
    steps_per_year = 1.0 / dt

    sigma_step = clamp(
        0.003 +
        0.010 * volume_force +
        0.006 * activity_force +
        0.004 * acceleration_force +
        0.012 * liquidity_force +
        0.006 * abs(momentum),
        0.003, 0.045
    )
    sigma = sigma_step * math.sqrt(steps_per_year)

    # Physical-measure drift estimate. Merton's compensator below removes the
    # expected jump contribution, so mu remains the total expected drift.
    mu_step = clamp(
        0.0045 * directional_pressure +
        0.0015 * buy_pressure * volume_force,
        -0.008, 0.008
    )
    mu = mu_step * steps_per_year

    # Merton jump parameters: Poisson intensity and lognormal jump size.
    # The state layer only estimates them; the simulation uses the exact
    # Poisson/lognormal structure from the model.
    jump_prob_step = clamp(
        0.008 * volume_force +
        0.006 * acceleration_force +
        0.010 * liquidity_force +
        0.008 * abs(directional_pressure),
        0, 0.035
    )
    lambda_year = -math.log(max(1e-12, 1.0 - jump_prob_step)) * steps_per_year
    mu_j = clamp(0.012 * directional_pressure, -0.06, 0.06)
    sigma_j = clamp(0.018 + 0.020 * liquidity_force, 0.018, 0.05)
    kappa = math.exp(mu_j + 0.5 * sigma_j * sigma_j) - 1.0

    # Seed diturunkan dari keadaan pasar, bukan dari jam: dua Review pada
    # snapshot yang sama harus memberi angka yang sama (reproducible), tapi
    # tetap berubah begitu harga/volume/tx berubah.
    if seed is None:
        seed = (
            int(abs(price) * 1e9) ^ (int(volume_1h or 0) << 3) ^ (int(volume_24h or 0) << 11)
            ^ (int(liquidity or 0) << 7) ^ (int(buys or 0) << 5) ^ int(sells or 0)
            ^ int(round(abs(m5 or 0) * 100)) ^ int(round(abs(h1 or 0) * 100))
        )
    seed = int(seed) & 0x7FFFFFFF
    rng = random.Random(seed)
    terminals = []
    below = above = 0
    first_escape_bars = []

    for _ in range(max(1, int(paths))):
        px = price
        escaped = None
        for bar in range(max(1, int(horizon_bars))):
            # Standard Merton discretization:
            # S(t+dt) = S(t) * exp((mu-lambda*kappa-0.5*sigma^2)dt
            #                         + sigma*sqrt(dt)*Z) * product(Y_i)
            n_jumps = _poisson_sample(rng, lambda_year * dt)
            z = rng.gauss(0.0, 1.0)
            log_return = (
                (mu - lambda_year * kappa - 0.5 * sigma * sigma) * dt
                + sigma * math.sqrt(dt) * z
            )
            if n_jumps:
                for _jump in range(n_jumps):
                    log_return += rng.gauss(mu_j, sigma_j)
            px *= math.exp(log_return)

            if escaped is None and (px < lower or px > upper):
                escaped = bar + 1

        terminals.append(px)
        if px < lower:
            below += 1
        elif px > upper:
            above += 1
        if escaped is not None:
            first_escape_bars.append(escaped)

    terminals.sort()
    n = len(terminals)
    q = lambda p: terminals[min(n - 1, max(0, int(round((n - 1) * p))))]

    p_below = below / n
    p_above = above / n
    # Kontrak payload review: p_out_of_range == p_ever_out_of_range (pernah
    # menyentuh batas); posisi harga akhir horizon hanya oleh below/inside/above.
    p_ever = len(first_escape_bars) / n
    result = {
        "paths": n,
        "horizon_bars": int(horizon_bars),
        "bar_minutes": 15,
        "horizon_minutes": int(horizon_bars) * 15,
        "p_below": p_below,
        "p_inside": max(0, 1 - p_below - p_above),
        "p_inside_definition": "terminal (harga di akhir horizon)",
        "p_above": p_above,
        "p_out_of_range": p_ever,
        "p_ever_out_of_range": p_ever,
        "p_survive_range": 1.0 - p_ever,
        "mean_first_escape_bars": (
            sum(first_escape_bars) / len(first_escape_bars) if first_escape_bars else None
        ),
        "median_first_escape_bars": (
            statistics.median(first_escape_bars) if first_escape_bars else None
        ),
        "expected_terminal_price": sum(terminals) / n,
        "p05": q(0.05),
        "p50": q(0.50),
        "p95": q(0.95),
        "current_price": price,
        "historical_candles": 0,
        "historical_source": "DexScreener live snapshot",
        "model": "Merton 1976 jump-diffusion Monte Carlo",
        "model_equation": "dS/S=(mu-lambda*kappa)dt+sigma*dW+(Y-1)dN",
        "confidence": "LOW",
        "inputs": {
            "m5_pct": float(m5 or 0),
            "h1_pct": float(h1 or 0),
            "h6_pct": float(h6 or 0),
            "h24_pct": float(h24 or 0),
            "buy_ratio": buy_ratio,
            "buy_pressure": buy_pressure,
            "volume_force": volume_force,
            "volume_24_liq": volume_24_liq,
            "volume_acceleration": volume_acceleration,
            "acceleration_force": acceleration_force,
            "activity_force": activity_force,
            "liquidity_force": liquidity_force,
            "momentum": momentum,
            "directional_pressure": directional_pressure,
            "dt_years": dt,
            "drift_annualized": mu,
            "volatility_annualized": sigma,
            "jump_intensity_annualized": lambda_year,
            "jump_mean_log": mu_j,
            "jump_volatility_log": sigma_j,
            "jump_expected_multiplier_minus_one": kappa,
            "jump_probability_per_step": jump_prob_step,
            "drift_compensator_annualized": lambda_year * kappa,
            "calibration": "Pool snapshot state -> Merton parameters",
            "seed": seed
        },
        "range": {"lower": lower, "upper": upper},
    }
    return result

def dex_pair(pair_address, chain=None):
    """Ambil satu pair live dari DexScreener pada chain yang benar.

    Radar sengaja lintas chain, jadi endpoint Review juga harus mengikuti chain
    baris yang diklik. Versi lama mengunci "solana" sehingga Review pair BSC /
    Base / Ethereum selalu gagal "Pair tidak ditemukan".
    """
    chain_id = str(chain or "solana").strip().lower() or "solana"
    url = (f"{DEX_URL}/latest/dex/pairs/{urllib.parse.quote(chain_id, safe='')}/"
           f"{urllib.parse.quote(str(pair_address), safe='')}")
    data = get_json(url)
    pairs = data.get("pairs") or []
    if not pairs:
        raise NotFound(f"Pair tidak ditemukan di DexScreener (chain {chain_id}).")
    # Prefer the exact pair address when the endpoint returns multiple markets.
    for p in pairs:
        if p.get("pairAddress") == pair_address:
            return p
    return pairs[0]


def _live_range(price, h1, h6, h24):
    """Conservative live range proxy using only current DexScreener movement."""
    move = max(abs(h1) / 100, abs(h6) / 100, abs(h24) / 100, 0.01)
    width = clamp(0.018 + 0.22 * move, 0.025, 0.55)
    directional = clamp((0.45 * h1 + 0.30 * h6 + 0.25 * h24) / 100, -0.8, 0.8)
    # Pergeseran center dibatasi 3%: dengan bobot lama (8%) harga sekarang bisa
    # duduk terlalu dekat (bahkan di luar) batas atas/bawah saat range sempit.
    center = price * (1 - 0.03 * directional)
    lower = center * (1 - width * (1 + max(directional, 0) * 0.20))
    upper = center * (1 + width * (1 - max(-directional, 0) * 0.20))
    # Jaminan kontrak: harga live wajib berada di dalam range yang dilaporkan.
    if price <= lower:
        lower = price * (1 - width)
    if price >= upper:
        upper = price * (1 + width)
    return {
        "lower": lower,
        "center": center,
        "upper": upper,
        "width_pct": width,
        "multipliers": {
            "source": "DexScreener live proxy",
            "movement": move,
            "directional_bias": directional,
        },
    }


def _live_analysis(p, strategy="balanced"):
    """Run the same custom formulas on the live candidate snapshot."""
    discovery_score, row = rank_pair(p, strategy)
    return {
        "formula_engine": FORMULA_ENGINE_VERSION,
        "mode": "LIVE_SNAPSHOT",
        "score": round(discovery_score, 2),
        "fresh_score": round(row["fresh_score"], 2),
        "lp_score": round(row["lp_score"], 2),
        "meme_score": round(row["memecoin_score"], 2),
        "lp_components": row["lp_components"],
        "fresh_reasons": row["fresh_reasons"],
        "meme_reasons": row["meme_reasons"],
        "history_required": [
            "ATR", "historical volatility", "volatility_ratio", "z_score",
            "trend_strength", "entropy", "mean_reversion_force"
        ],
        "prediction_status": "LIVE_SNAPSHOT_MERTON_ACTIVE",
        "prediction_note": "Monte Carlo aktif sebagai snapshot-state scenario model; historical calibration belum tersedia.",
    }, row


def _final_intelligence(p, row, mc, range_plan, strategy="balanced",
                        data_quality=None, regime=None):
    """Single decision layer for the LP objective.

    Scanner scores discovery only. This layer combines the live market state,
    Monte Carlo range-survival scenario, LP quality proxies, and safety gates
    into one human-facing decision. No historical OHLCV or Meteora bin metadata
    is invented here: data_quality/regime come from the caller so that the
    historical path (real candles) can report what it actually used.
    """
    lm = row["live_metrics"]
    lp = float(row["lp_score"])
    fee = float(row["lp_components"].get("fee_potential", 0))
    range_quality = float(row["lp_components"].get("range_quality_proxy", 0))
    directional_safety = float(row["lp_components"].get("directional_safety", 0))
    inside = float(mc.get("p_survive_range", 1.0 - mc.get("p_ever_out_of_range", 1))) if mc else 0.0
    terminal_inside = float(mc.get("p_inside", max(0.0, 1.0 - (mc.get("p_below", 0) if mc else 0) - (mc.get("p_above", 0) if mc else 0)))) if mc else 0.0
    escape = float(mc.get("p_ever_out_of_range", mc.get("p_out_of_range", 1))) if mc else 1.0
    below = float(mc.get("p_below", 0)) if mc else 0.0
    above = float(mc.get("p_above", 0)) if mc else 0.0

    reasons = []
    warnings = []
    hard_wait = []

    if lp < 50:
        hard_wait.append("kualitas LP belum cukup")
    if escape >= 0.35:
        hard_wait.append("range terlalu mudah ditembus")
    if inside < 0.55:
        hard_wait.append("peluang bertahan di range rendah")
    if directional_safety < 40:
        hard_wait.append("gerakan terlalu satu arah")

    if fee >= 70:
        reasons.append("aktivitas volume mendukung peluang fee")
    if inside >= 0.65:
        reasons.append("sebagian besar simulasi bertahan di range")
    elif inside >= 0.55:
        reasons.append("peluang bertahan di range masih layak")
    if directional_safety >= 70:
        reasons.append("tekanan arah relatif aman")
    if abs(above - below) < 0.12:
        reasons.append("gerakan dua arah lebih cocok untuk LP")
    if range_quality >= 70:
        reasons.append("kualitas range mendukung fee capture")

    h1 = float(lm.get("h1", 0))
    h6 = float(lm.get("h6", 0))
    h24 = float(lm.get("h24", 0))
    if abs(h1) >= 20 or abs(h6) >= 50:
        warnings.append("momentum sedang agresif")
    if float(lm.get("volume_acceleration", 0)) >= 3:
        warnings.append("volume sedang berakselerasi")
    if float(lm.get("buy_ratio", 0.5)) >= 0.68 or float(lm.get("buy_ratio", 0.5)) <= 0.32:
        warnings.append("arus buyer/seller terlalu berat sebelah")
    if escape >= 0.25:
        warnings.append("probabilitas range keluar mulai tinggi")

    # The decision score is deliberately gated by survival. A high-fee,
    # high-volatility pool must not win merely because it is active.
    survival = clamp(100 * inside, 0, 100)
    final_score = clamp(
        0.28 * lp +
        0.20 * fee +
        0.18 * range_quality +
        0.18 * survival +
        0.16 * directional_safety,
        0, 100
    )

    if hard_wait:
        decision = "TUNGGU"
        action_reason = " / ".join(hard_wait[:2])
    elif escape >= 0.30 or float((row.get("risk") or {}).get("score", 0)) >= 60:
        decision = "REBALANCE"
        action_reason = "risiko range sudah meningkat"
    elif final_score >= 70 and escape < 0.25 and inside >= 0.55:
        decision = "MASUK"
        action_reason = "fee opportunity cukup kuat dengan range yang masih bertahan"
    else:
        decision = "TUNGGU"
        action_reason = "belum ada keunggulan yang cukup kuat"

    # Rebalance has priority only when a position is assumed to already exist.
    # For a fresh candidate, the same condition is presented as WAIT rather
    # than pretending an LP position is currently open.
    if decision == "REBALANCE" and not row.get("position_active", False):
        decision = "TUNGGU"
        action_reason = "range berisiko; jangan buka posisi baru sekarang"

    regime = regime or (
        "EXTREME" if escape >= 0.35 or abs(h1) >= 25 else
        "TRENDING" if abs(h1) >= 8 or abs(h6) >= 20 else
        "CHOPPY" if abs(h1) <= 3 and abs(h6) <= 10 else
        "NORMAL"
    )

    return {
        "decision": decision,
        "score": round(final_score, 2),
        "regime": regime,
        "action_reason": action_reason,
        "reasons": reasons[:5],
        "warnings": warnings[:5],
        "gates": {
            "lp_score": round(lp, 2),
            "fee_opportunity": round(fee, 2),
            "range_quality": round(range_quality, 2),
            "directional_safety": round(directional_safety, 2),
            # inside_probability = peluang TIDAK PERNAH menyentuh batas (yang
            # dipakai gate keputusan). inside_terminal_probability = peluang
            # harga berakhir di dalam range. Dua angka berbeda, dua label.
            "inside_probability": round(inside, 4),
            "inside_terminal_probability": round(terminal_inside, 4),
            "out_of_range_probability": round(escape, 4),
        },
        "range": range_plan,
        "probability": {
            "below": below,
            "inside": inside,
            "inside_terminal": terminal_inside,
            "above": above,
            "ever_out_of_range": escape,
            "p05": mc.get("p05") if mc else None,
            "p50": mc.get("p50") if mc else None,
            "p95": mc.get("p95") if mc else None,
        },
        "data_quality": data_quality or {
            "source": "DexScreener live snapshot",
            "historical_candles": 0,
            "confidence": "LOW",
            "real_ohlcv_available": False,
            "meteora_bin_metadata_available": False,
            "fee_is_actual": False,
        },
        "strategy": str(strategy).upper(),
    }


def _live_review(pair, horizon_bars=96, mc_paths=2000, chain=None, fee_apr_override=0.0,
                 position_active=False):
    """Run the complete live Pool Intelligence pipeline.

    Jalur B (snapshot) selalu jalan. Bila OHLCV asli >= 30 candle tersedia
    (GeckoTerminal), jalur A (math/range/bootstrap dari candle nyata) menjadi
    primary dan Merton tetap dibawa sebagai pembanding.

    chain             -> chainId baris radar (default "solana"); radar lintas
                         chain, jadi Review wajib mengikuti chain yang diklik
    fee_apr_override  -> fee APR (%) dari caller, dipakai bila > 0
    position_active   -> True bila posisi LP memang sedang terbuka, sehingga
                         keputusan REBALANCE bisa muncul tanpa menebak posisi
    """
    p = dex_pair(pair, chain)
    analysis, row = _live_analysis(p)
    ch = p.get("priceChange") or {}
    vol = p.get("volume") or {}
    tx = p.get("txns") or {}
    liq = float((p.get("liquidity") or {}).get("usd") or 0)
    price = float(p.get("priceUsd") or 0)
    h1 = float(ch.get("h1") or 0)
    m5 = float(ch.get("m5") or 0)
    h6 = float(ch.get("h6") or 0)
    h24 = float(ch.get("h24") or 0)
    v1 = float(vol.get("h1") or 0)
    v24 = float(vol.get("h24") or 0)
    t1 = tx.get("h1") or {}
    buys = int(t1.get("buys") or 0)
    sells = int(t1.get("sells") or 0)
    total_tx = buys + sells
    buy_ratio = safe_div(buys, total_tx, 0.5)
    vol_liq = safe_div(v1, liq, 0)
    volume_24_liq = safe_div(v24, liq, 0)
    volume_acceleration = safe_div(v1, max(v24 / 24.0, 1.0), 0)
    volume_persistence = clamp(
        0.55 * score01(volume_24_liq / 0.15) +
        0.45 * score01(vol_liq / 0.03), 0, 1
    )

    # Komponen yang tersedia di SEMUA jalur (dipakai risk score & final intel).
    liquidity_quality = score01(math.log1p(max(liq, 0)) / math.log1p(2_000_000))
    directional = clamp(
        0.42 * abs(h1) / 40 +
        0.28 * abs(h6) / 80 +
        0.20 * abs(h24) / 150 +
        0.10 * abs(buy_ratio - 0.5) / 0.5, 0, 1
    )

    # Kontrak horizon API: horizon_bars = jumlah bar 15 menit.
    horizon_minutes_requested = max(1, int(horizon_bars)) * 15

    live_range = _live_range(price, h1, h6, h24)
    merton_mc = None
    mc_error = None
    try:
        merton_mc = snapshot_monte_carlo(
            price, m5, h1, h6, h24, v1, v24, liq, buys, sells, total_tx,
            live_range["lower"], live_range["upper"],
            max(1, int(horizon_bars)), max(200, int(mc_paths))
        )
    except Exception as exc:
        mc_error = str(exc)

    # ---- Jalur A: OHLCV asli (GeckoTerminal) + fee APR asli (Meteora) ----
    # Bila candle nyata >= 30 tersedia, engine historical menjadi primary dan
    # snapshot Merton tetap dibawa sebagai pembanding (monte_carlo_merton).
    # Kegagalan fetch = jalur snapshot biasa; tidak pernah ada candle sintetis.
    ohlcv_diag = {"source": "GeckoTerminal", "network": None, "pool": None,
                  "aggregate": None, "candles": 0, "error": None}
    candles = []
    try:
        candles, ohlcv_diag = fetch_ohlcv(
            p.get("chainId"), pair, (p.get("baseToken") or {}).get("address")
        )
    except Exception as exc:
        ohlcv_diag["error"] = str(exc)[:160]

    fee_pool = None
    if row.get("meteora"):
        try:
            fee_pool = fetch_meteora_pool(pair)
        except Exception:
            fee_pool = None
    fee_apr_actual = float((fee_pool or {}).get("apr") or 0)
    fee_apr = float(fee_apr_override or 0.0) or fee_apr_actual
    fee_source = ("caller_override" if fee_apr_override else
                  "Meteora datapi" if fee_pool and fee_apr_actual > 0 else None)

    hist = None
    bar_minutes_used = 15
    if len(candles) >= MIN_HISTORICAL_CANDLES:
        try:
            bar_minutes_used = int(ohlcv_diag.get("aggregate") or 15)
            # Menit yang diminta -> jumlah bar candle asli. Cap 720 bar menjaga
            # biaya simulasi tetap wajar; nilai yang benar-benar dipakai selalu
            # dilaporkan di payload (horizon.used_minutes).
            hist_bars = clamp(
                int(round(horizon_minutes_requested / max(1, bar_minutes_used))), 24, 720
            )
            hist = _historical_block(
                candles, bar_minutes_used, hist_bars, mc_paths, fee_apr, liquidity_quality
            )
        except Exception as exc:
            hist = None
            ohlcv_diag["error"] = "historical engine: " + str(exc)[:160]

    # Primary = data terbaik yang benar-benar tersedia.
    range_plan = dict(hist["range"]) if hist else dict(live_range)
    mc = hist["monte_carlo"] if hist else merton_mc

    # Range historis memuat harga candle terakhir, bukan harga snapshot live.
    # Kalau pasar sudah bergerak melewati batas range, itu fakta yang harus
    # dilaporkan (dan dipakai UI), bukan ditutupi dengan melebarkan range.
    live_in_range = bool(range_plan.get("lower", 0) < price < range_plan.get("upper", 0))
    range_plan["current_price"] = price
    range_plan["contains_current_price"] = live_in_range

    if hist:
        analysis["prediction_status"] = "HISTORICAL_BOOTSTRAP_ACTIVE"
        analysis["prediction_note"] = (
            f"Monte Carlo dikalibrasi dari OHLCV nyata ({hist['candles']} candle "
            f"{hist['bar_minutes']}m, GeckoTerminal); Merton snapshot tetap sebagai pembanding."
        )

    mc_out = float(mc.get("p_ever_out_of_range", mc.get("p_out_of_range", 1))) if mc else 1.0
    mc_survival = float(mc.get("p_survive_range", 1.0 - mc_out)) if mc else 0.0

    # ---- Risiko: satu rumus (dlmm_lp_engine.risk_score) untuk kedua jalur ----
    # Jalur A mengisi komponen volatility_ratio & z-score dari candle asli,
    # jalur snapshot hanya p_ever + kualitas likuiditas + tekanan arah.
    if hist:
        risk_value = float(hist["risk"].risk_score)
        risk_basis = "risk_engine: p_ever + likuiditas + arah + vol ratio + z-score"
        horizon_days_used = hist["horizon_minutes"] / 1440.0
        il_proxy, fee_yield, fee_il_ratio = fee_metrics(
            mc.get("expected_terminal_price") or price,
            hist["range"]["center"], fee_apr, horizon_days_used,
        )
    else:
        risk_value = risk_score(mc_out, liquidity_quality, directional)
        risk_basis = "risk_score: p_ever + likuiditas + arah (tanpa ATR/z-score: tidak ada candle)"
        horizon_days_used = horizon_minutes_requested / 1440.0
        il_proxy, fee_yield, fee_il_ratio = fee_metrics(
            (mc or {}).get("expected_terminal_price") or price,
            (live_range.get("center") or price), fee_apr, horizon_days_used,
        )

    row["live_metrics"] = {
        "h1": h1, "h6": h6, "h24": h24, "m5": m5,
        "v1": v1, "v24": v24, "liquidity": liq,
        "buy_ratio": buy_ratio, "transactions_1h": total_tx,
        "vol_liq": vol_liq, "volume_24_liq": volume_24_liq,
        "volume_acceleration": volume_acceleration,
        "volume_persistence": volume_persistence,
        "price_usd": price, "buys_1h": buys, "sells_1h": sells,
        "buy_pressure": round((buy_ratio - 0.5) * 2, 4),
    }
    row["risk"] = {"score": risk_value, "out_of_range": mc_out}
    # REBALANCE hanya untuk posisi yang benar-benar terbuka; tanpa flag ini
    # keputusan tetap MASUK / TUNGGU (tidak menebak posisi user).
    row["position_active"] = bool(position_active)

    intelligence = _final_intelligence(
        p, row, mc, range_plan, strategy=row.get("lp_strategy", "BALANCED"),
        data_quality={
            "source": ("GeckoTerminal OHLCV + DexScreener snapshot" if hist
                       else "DexScreener live snapshot"),
            "historical_candles": hist["candles"] if hist else 0,
            "confidence": "MEDIUM" if hist else "LOW",
            "real_ohlcv_available": bool(hist),
            "ohlcv_source": ohlcv_diag.get("source"),
            "meteora_bin_metadata_available": False,
            "fee_is_actual": bool(fee_pool and fee_apr_actual > 0),
            "fee_source": fee_source,
        },
        regime=hist["regime"] if hist else None,
    )

    # Waktu di range: diturunkan dari Monte Carlo yang sama (first-touch),
    # bukan heuristik terpisah. bar_minutes ikut supaya menitnya benar walau
    # candle historis 1m/5m/15m.
    mc_bar_minutes = int((mc or {}).get("bar_minutes") or bar_minutes_used or 15)
    escape_mean = (mc or {}).get("mean_first_escape_bars")
    escape_median = (mc or {}).get("median_first_escape_bars")

    def _to_minutes(bars):
        return None if bars is None else int(round(float(bars) * mc_bar_minutes))

    time_in_range = {
        "basis": "Monte Carlo first-touch (p_ever_out_of_range)",
        "bar_minutes": mc_bar_minutes,
        "horizon_minutes": (mc or {}).get("horizon_minutes"),
        "expected_escape_minutes": _to_minutes(escape_mean),
        "median_escape_minutes": _to_minutes(escape_median),
        "p_survive_full_horizon": (mc or {}).get("p_survive_range"),
        "status": ("tidak tersedia" if not mc else
                   "stabil" if mc_survival >= 0.65 else
                   "waspada" if mc_survival >= 0.40 else "rapuh"),
        "note": "Estimasi waktu, bukan jaminan holding time.",
    }

    horizon = {
        "requested_minutes": horizon_minutes_requested,
        "used_minutes": (hist["horizon_minutes"] if hist else horizon_minutes_requested),
        "bar_minutes": (hist["bar_minutes"] if hist else 15),
        "bars_used": (hist["horizon_bars"] if hist else max(1, int(horizon_bars))),
        "paths_requested": max(200, int(mc_paths)),
        "paths_used": (mc or {}).get("paths"),
        "capped": bool(hist and hist["horizon_minutes"] != horizon_minutes_requested),
    }

    rebalance_reasons = []
    if mc_out >= 0.30:
        rebalance_reasons.append("P(out-of-range) tinggi")
    if risk_value >= 60:
        rebalance_reasons.append("risiko pasar tinggi")
    if abs(buy_ratio - 0.5) >= 0.25 and abs(h1) >= 8:
        rebalance_reasons.append("tekanan arah kuat")
    rebalance = bool(rebalance_reasons)

    risk_notes = [
        "Risk, range, and decision use the same probability model (p_ever_out_of_range).",
        "Skor discovery memakai fee opportunity proxy turnover; fee APR asli hanya bila pool Meteora.",
    ]
    if hist:
        risk_notes.append(
            f"Jalur A aktif: {hist['candles']} candle OHLCV asli (GeckoTerminal), regime {hist['regime']}."
        )
        if fee_apr <= 0:
            risk_notes.append("Fee APR pool tidak tersedia; fee yield dihitung 0.")
    else:
        risk_notes.append(
            "Historical OHLCV tidak tersedia; ATR/Z-score/entropy asli tidak diisi (tanpa candle sintetis)."
        )
        risk_notes.append(
            "Monte Carlo memakai Merton jump-diffusion dengan kalibrasi state live."
        )
    if fee_source == "caller_override":
        risk_notes.append("Fee APR memakai nilai dari caller (bukan pembacaan Meteora).")
    if hist and not live_in_range:
        risk_notes.append(
            "Harga live sudah keluar dari range historis (candle terakhir lebih lama dari snapshot); "
            "range tetap dilaporkan apa adanya."
        )

    payload = {
        "price": price,
        "formula_engine": FORMULA_ENGINE_VERSION,
        "regime": intelligence["regime"],
        "analysis": analysis,
        "intelligence": intelligence,
        "decision": intelligence["decision"],
        "confidence": (
            "MEDIUM · REAL OHLCV" if hist else
            "LOW · LIVE SNAPSHOT" if mc else "LIVE"
        ),
        "data_source": "DexScreener + GeckoTerminal" if hist else "DexScreener",
        "pair": p.get("pairAddress"),
        "chain": str(p.get("chainId") or chain or "solana"),
        "token": (p.get("baseToken") or {}).get("address"),
        "dex": p.get("dexId"),
        "math": hist["math"] if hist else {
            "price": price, "atr": None, "atr_pct": None,
            "volatility": None, "volatility_ratio": None, "z_score": None,
            "trend_strength": None, "volume_pressure": round((buy_ratio - 0.5) * 2, 4),
            "entropy": None, "liquidity_force": None,
            "mean_reversion_force": None, "rvol": None,
        },
        "live_metrics": row["live_metrics"],
        "range": range_plan,
        "range_live": live_range if hist else None,
        "monte_carlo": mc,
        "monte_carlo_merton": merton_mc if hist else None,
        "monte_carlo_status": (
            "BOOTSTRAP_HISTORICAL" if hist else
            "ACTIVE" if merton_mc else "UNAVAILABLE"
        ),
        "monte_carlo_error": mc_error,
        "time_in_range": time_in_range,
        "horizon": horizon,
        "risk": {
            "score": risk_value,
            "score_basis": risk_basis,
            "out_of_range": mc_out,
            "out_of_range_source": (
                "BOOTSTRAP_P_EVER_OUT_OF_RANGE" if hist else
                "MERTON_P_EVER_OUT_OF_RANGE" if mc else "UNAVAILABLE"
            ),
            "il_proxy": il_proxy,
            "fee_yield": fee_yield,
            "fee_il_ratio": fee_il_ratio,
            "fee_apr": fee_apr if fee_apr > 0 else None,
            "fee_source": fee_source,
            "notes": risk_notes,
        },
        "rebalance": {
            "rebalance": rebalance,
            "urgency": "HIGH" if mc_out >= 0.50 or risk_value >= 75 else "MEDIUM" if rebalance else "NONE",
            "reasons": rebalance_reasons,
        },
        "position_active": bool(position_active),
        "history": hist["candles"] if hist else 0,
        "history_status": "REAL_OHLCV_GECKOTERMINAL" if hist else "NO_REAL_HISTORY",
        "model_status": (
            "HISTORICAL_BOOTSTRAP_ACTIVE" if hist else
            "FINAL_INTELLIGENCE_SNAPSHOT" if merton_mc else "LIVE_ONLY"
        ),
        "ohlcv": ohlcv_diag,
        "fee_pool": fee_pool,
        "bin": None,
        "bin_step_bps": (fee_pool or {}).get("bin_step"),
        "bin_note": (
            f"bin_step {fee_pool['bin_step']} bps diketahui dari Meteora; "
            "active bin butuh pembacaan on-chain, jadi bin_engine tidak dijalankan (tidak menebak)."
            if (fee_pool or {}).get("bin_step") is not None else
            "Bin Meteora belum dihitung tanpa active bin + bin step metadata pool."
        ),
    }
    # Satu gerbang terakhir: tidak ada NaN/Infinity yang boleh lolos ke JSON.
    return json_safe(payload)


def review_pair(pair_address, fee_apr=0, horizon_bars=96, mc_paths=2000,
                chain=None, position_active=False):
    """Review satu pool: snapshot live + OHLCV asli bila tersedia.

    chain mengikuti baris radar (radar lintas chain), fee_apr dipakai sebagai
    override bila caller sudah tahu APR pool, position_active menandai posisi
    LP yang memang sedang terbuka (agar REBALANCE bisa muncul).
    """
    return _live_review(
        pair_address, horizon_bars=horizon_bars, mc_paths=mc_paths, chain=chain,
        fee_apr_override=fee_apr, position_active=position_active,
    )


# --- Radar POOL-INTEL-6: fase koin (sideway / pre-pump) ------------------------
# Scanner lama hanya menyaring "ramai". Blok ini menambah dimensi waktu:
# snapshot multi-jendela (m5/h1/h6/h24) + candle OHLCV top-N + histori snapshot
# lokal, lalu memberi label fase dan skor radar.
# Semua bobot di bawah adalah pilihan desain yang BELUM dikalibrasi backtest
# (lihat backtest_radar.py) — jangan dibaca sebagai probabilitas.

RADAR_DEEP_DEFAULT = 8
RADAR_DEEP_MAX = 20
RADAR_MIN_LIQUIDITY = 10_000
MEME_PAIR_THRESHOLD = 35
# Penalti skor radar per fase (lihat FORMULA_ENGINE.md).
STAGE_MULTIPLIER = {
    "DEAD": 0.30, "LATE": 0.65, "NEUTRAL": 0.85,
    "RUNNING": 0.95, "SIDEWAY": 1.00, "PRE-PUMP": 1.00,
}

_STATE_STORE = None
_OHLCV_CACHE = OhlcvCache()


def _state_store():
    global _STATE_STORE
    if _STATE_STORE is None:
        _STATE_STORE = SnapshotStore()
    return _STATE_STORE


def flow_metrics(p):
    """Ringkas snapshot DexScreener menjadi fitur aliran (tanpa API tambahan)."""
    vol = p.get("volume") or {}
    txns = p.get("txns") or {}
    liq = float((p.get("liquidity") or {}).get("usd") or 0)

    def window(name):
        t = txns.get(name) or {}
        buys = int(t.get("buys") or 0)
        sells = int(t.get("sells") or 0)
        total = buys + sells
        return buys, sells, total, safe_div(buys, total, 0.5)

    b5, s5, t5, r5 = window("m5")
    b1, s1, t1, r1 = window("h1")
    b6, s6, t6, r6 = window("h6")
    b24, s24, t24, r24 = window("h24")

    v5 = float(vol.get("m5") or 0)
    v1 = float(vol.get("h1") or 0)
    v6 = float(vol.get("h6") or 0)
    v24 = float(vol.get("h24") or 0)

    vol_accel = safe_div(v1, max(v24 / 24.0, 1e-9), 0.0)
    tx_accel = safe_div(t1, max(t24 / 24.0, 1e-9), 0.0)
    turnover = safe_div(v1, max(liq, 1.0), 0.0)
    if t5:
        buy_slope = r5 - r6
    else:
        buy_slope = r1 - r6

    return {
        "volume_m5": v5, "volume_1h": v1, "volume_6h": v6, "volume_24h": v24,
        "txns_m5": t5, "txns_1h": t1, "txns_6h": t6, "txns_24h": t24,
        "buys_1h": b1, "sells_1h": s1,
        "buy_ratio_m5": r5, "buy_ratio_1h": r1, "buy_ratio_6h": r6, "buy_ratio_24h": r24,
        "vol_accel": vol_accel, "tx_accel": tx_accel,
        "turnover": turnover, "buy_slope": buy_slope,
    }


def candle_features(candles, bar_minutes=15):
    """Fitur fase dari candle OHLCV asli. None bila data kurang dari 30 bar."""
    if not candles or len(candles) < 30:
        return None
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    closes = [c.close for c in candles]
    vols = [c.volume for c in candles]
    price = closes[-1]
    if price <= 0:
        return None

    atr_short = atr(highs[-30:], lows[-30:], closes[-30:], 14)
    atr_long = atr(highs, lows, closes, 50)
    compression = safe_div(atr_short, max(atr_long, 1e-12), 1.0)

    n = min(48, len(closes) - 1)
    net = abs(closes[-1] - closes[-n - 1])
    path = sum(abs(closes[i] - closes[i - 1]) for i in range(len(closes) - n, len(closes)))
    drift = safe_div(net, max(path, 1e-12), 1.0)

    hi = max(highs[-n:])
    lo = min(lows[-n:])
    range_pos = clamp(safe_div(price - lo, max(hi - lo, 1e-12), 0.5), 0, 1)

    base = vols[-80:-20] or vols[:-20] or vols
    base_mean = mean(base)
    base_std = stdev(base)
    recent = mean(vols[-5:])
    # Lantai dispersi 5% dari rata-rata: baseline volume yang hampir konstan
    # membuat stdev ~0 dan z-score meledak (mis. 300 sigma) hanya karena
    # pembaginya kecil, bukan karena lonjakan volumenya nyata.
    denom = max(base_std, 0.05 * base_mean, 1e-9)
    vol_z = clamp(safe_div(recent - base_mean, denom, 0.0), -10.0, 10.0)
    vol_dryup = safe_div(mean(vols[-20:]), max(base_mean, 1e-12), 1.0)
    vol_thrust = safe_div(mean(vols[-5:]), max(mean(vols[-20:]), 1e-12), 1.0)

    ret_6 = safe_div(price - closes[-7], closes[-7], 0.0) if len(closes) >= 7 else 0.0
    bars_24h = max(1, int(round(1440 / max(1, int(bar_minutes)))))
    high_24h = max(highs[-bars_24h:])
    breakout = clamp(safe_div(price, max(high_24h, 1e-12), 1.0), 0, 1)

    return {
        "candles": len(candles), "bar_minutes": int(bar_minutes), "price": price,
        "atr_pct": safe_div(atr_short, price, 0.0),
        "compression": compression, "drift": drift, "range_pos": range_pos,
        "vol_z": vol_z, "vol_dryup": vol_dryup, "vol_thrust": vol_thrust,
        "ret_6": ret_6, "breakout": breakout, "high_24h": high_24h,
    }


def sideway_score(f):
    """0-100: seberapa cocok untuk fee farming.

    Empat hal yang dinilai:
    - kompresi ATR (ATR14 vs ATR50) turun -> pasar sedang mengkerut;
    - drift rendah -> harga bolak-balik, bukan tren;
    - volatilitas absolut rendah (ATR% per bar kecil) -> range tidak melebar;
    - harga tidak menempel di tepi range dan volume tidak meledak.
    """
    if not f:
        return None
    comp = clamp((f["compression"] - 0.5) / 0.6, 0, 1)
    chop = clamp(f["drift"] / 0.6, 0, 1)
    calm = 1 - clamp(f["atr_pct"] / 0.06, 0, 1)
    center = 1 - min(abs(f["range_pos"] - 0.5) * 2, 1)
    quiet = 1 - clamp(f["vol_z"] / 3.0, 0, 1)
    return clamp(100 * (0.30 * (1 - comp) + 0.25 * (1 - chop) + 0.20 * calm
                        + 0.15 * center + 0.10 * quiet), 0, 100)


def prepump_score(f, flow=None):
    """0-100: volume mendahului harga (lonjakan volume, harga masih kalem)."""
    if not f:
        return None
    thrust = clamp(f["vol_z"] / 3.0, 0, 1)
    lag = 1 - clamp(abs(f["ret_6"]) / 0.15, 0, 1)
    spring = clamp(f["breakout"], 0, 1)
    slope = (flow or {}).get("buy_slope") or 0.0
    buy = clamp(slope * 2.0 + 0.5, 0, 1)
    return clamp(100 * (0.40 * thrust + 0.25 * lag + 0.15 * spring + 0.20 * buy), 0, 100)


def _snapshot_sideway(flow, h1, h6, h24):
    calm = 1 - clamp((abs(h1) / 12 + abs(h6) / 30 + abs(h24) / 80) / 3.0, 0, 1)
    balanced = 1 - min(abs(flow["buy_ratio_1h"] - 0.5) * 4, 1)
    steady = 1 - clamp(abs(math.log(max(flow["vol_accel"], 1e-6))), 0, 1)
    return clamp(100 * (0.45 * calm + 0.30 * balanced + 0.25 * steady), 0, 100)


def _snapshot_prepump(flow, h1):
    accel = clamp((flow["vol_accel"] - 1) / 2.0, 0, 1)
    lag = 1 - clamp(abs(h1) / 12.0, 0, 1)
    buy = clamp((flow["buy_ratio_1h"] - 0.5) * 4, 0, 1)
    return clamp(100 * (0.45 * accel + 0.30 * lag + 0.25 * buy), 0, 100)


def _flow_score(flow):
    accel = clamp(math.log1p(max(flow["vol_accel"], 0)) / math.log1p(3), 0, 1)
    tx = clamp(math.log1p(max(flow["tx_accel"], 0)) / math.log1p(3), 0, 1)
    buy = clamp(flow["buy_ratio_1h"], 0, 1)
    return clamp(0.45 * accel + 0.25 * tx + 0.30 * buy, 0, 1)


def _accumulation(snapshot, h1, h6):
    """Likuiditas masuk saat harga diam = akumulasi (butuh histori scan)."""
    inflow = (snapshot or {}).get("liquidity_inflow_pct")
    if inflow is None:
        return 0.5
    inflow_score = clamp(inflow / 0.15, 0, 1)
    flat = 1 - clamp((abs(h1) + abs(h6)) / 40.0, 0, 1)
    return clamp(0.65 * inflow_score + 0.35 * flat, 0, 1)


def _safety(h1, h24, turnover):
    late = clamp((abs(h1) - 10) / 40.0, 0, 1)
    wild = clamp((abs(h24) - 40) / 160.0, 0, 1)
    wash = 1 if turnover > 10 else 0
    return clamp(1 - 0.45 * late - 0.35 * wild - 0.20 * wash, 0, 1)


def _stage_label(row, sideway, prepump, has_ohlcv):
    liq = float(row.get("liquidity") or 0)
    tx24 = int(row.get("txns_24h") or 0)
    v24 = float(row.get("volume_24h") or 0)
    h1 = float(row.get("h1") or 0)
    h24 = float(row.get("h24") or 0)
    turnover = float(row.get("turnover") or 0)
    if liq <= 0 or v24 <= 0 or turnover <= 0.005 or (tx24 < 5 and v24 < 1000):
        return "DEAD"
    if h1 >= 30 or h24 >= 120:
        return "LATE"
    if h1 >= 10 or h24 >= 30:
        return "RUNNING"
    # Range mati bukan target fee farming: butuh aktivitas minimum agar fee
    # benar-benar terkumpul (turnover 1h >= 2% likuiditas).
    if turnover < 0.02:
        return "NEUTRAL"
    prepump_cut = 60 if has_ohlcv else 55
    if prepump >= prepump_cut and prepump >= sideway:
        return "PRE-PUMP"
    if sideway >= (55 if has_ohlcv else 50):
        return "SIDEWAY"
    return "NEUTRAL"


def _row_reasons(row, features, flow):
    out = []
    if row.get("vol_accel", 0) >= 1.5:
        out.append(f"volume 1h {row['vol_accel']:.1f}x rata-rata harian")
    if row.get("buy_slope", 0) >= 0.05:
        out.append(f"tekanan beli naik (buy {row['buy_ratio_1h'] * 100:.0f}%)")
    if features:
        if features["compression"] <= 0.75:
            out.append(f"ATR mengkerut {features['compression']:.2f}x (coiling)")
        if features["vol_z"] >= 2:
            out.append(f"lonjakan volume {features['vol_z']:.1f} sigma")
        if features["breakout"] >= 0.95:
            out.append(f"harga menempel 24h high ({features['breakout'] * 100:.0f}%)")
        if abs(features["ret_6"]) <= 0.03:
            out.append("harga belum bergerak dalam 6 bar terakhir")
    inflow = (row.get("snapshot") or {}).get("liquidity_inflow_pct")
    if inflow is not None and inflow >= 0.05:
        out.append(f"likuiditas masuk +{inflow * 100:.1f}% sejak scan sebelumnya")
    if row.get("age_h") is not None:
        out.append(f"umur {row['age_h']:.1f} jam")
    return out[:5]


def _row_warnings(row, features):
    out = []
    if row.get("turnover", 0) > 10:
        out.append("turnover ekstrem - waspada wash trading")
    if row.get("volume_1h", 0) <= 0:
        out.append("tidak ada volume 1 jam")
    if abs(row.get("buy_ratio_1h", 0.5) - 0.5) >= 0.30:
        out.append("arus buy/sell terlalu berat sebelah")
    if row.get("h1", 0) >= 25:
        out.append("harga sudah bergerak jauh - risiko masuk terlambat")
    if features is None:
        out.append("candle historis belum tersedia - fase dibaca dari snapshot")
    return out[:4]


def score_radar_row(row):
    """(Re)hitung skor & label fase dari field dasar + fitur candle (bila ada)."""
    flow = row.get("_flow") or {}
    features = row.get("features")
    h1, h6, h24 = float(row.get("h1") or 0), float(row.get("h6") or 0), float(row.get("h24") or 0)
    turnover = flow.get("turnover", 0.0)

    sideway = sideway_score(features) if features else _snapshot_sideway(flow, h1, h6, h24)
    prepump = prepump_score(features, flow) if features else _snapshot_prepump(flow, h1)
    sideway = 0.0 if sideway is None else sideway
    prepump = 0.0 if prepump is None else prepump

    liquidity_quality = score01(math.log1p(max(float(row.get("liquidity") or 0), 0)) / math.log1p(2_000_000))
    fee_potential = score01(math.log1p(max(turnover, 0)) / math.log1p(20))
    flow_score = _flow_score(flow)
    safety = _safety(h1, h24, turnover)
    accumulation = _accumulation(row.get("snapshot"), h1, h6)
    meme = float(row.get("meme_score") or 0)

    raw_radar = clamp(100 * (
        0.28 * max(sideway, prepump) / 100.0 +
        0.18 * fee_potential +
        0.14 * flow_score +
        0.12 * liquidity_quality +
        0.10 * meme / 100.0 +
        0.10 * safety +
        0.08 * accumulation
    ), 0, 100)

    row.update({
        "sideway": round(sideway, 2),
        "prepump": round(prepump, 2),
        "flow_score": round(100 * flow_score, 2),
        "fee_potential": round(100 * fee_potential, 2),
        "liquidity_quality": round(100 * liquidity_quality, 2),
        "safety": round(100 * safety, 2),
        "accumulation": round(100 * accumulation, 2),
        "radar_raw": round(raw_radar, 2),
        "vol_accel": round(flow.get("vol_accel", 0.0), 3),
        "tx_accel": round(flow.get("tx_accel", 0.0), 3),
        "turnover": round(turnover, 4),
        "buy_slope": round(flow.get("buy_slope", 0.0), 4),
    })
    row["stage"] = _stage_label(row, sideway, prepump, features is not None)
    row["stage_basis"] = "ohlcv" if features else "snapshot"
    row["stage_confidence"] = "MEDIUM" if features else "LOW"
    # Skor radar dikalikan penalti fase: pool mati atau yang sudah lari tidak
    # boleh mengalahkan kandidat sehat hanya karena skor komponennya tinggi.
    row["radar"] = round(raw_radar * STAGE_MULTIPLIER.get(row["stage"], 1.0), 2)
    row["reasons"] = _row_reasons(row, features, flow)
    row["warnings"] = _row_warnings(row, features)
    return row


def enrich_rows_with_ohlcv(rows, workers=4, cache=None):
    """Deep scan top-N: tarik candle (via cache) lalu hitung ulang fase."""
    cache = cache or _OHLCV_CACHE
    if not rows:
        return rows

    def work(row):
        key = f"{row.get('chain')}:{row.get('pair')}"
        hit = cache.get(key)
        if hit is not None:
            candles, diag = hit
        else:
            try:
                candles, diag = fetch_ohlcv(row.get("chain"), row.get("pair"), row.get("token"))
            except Exception as exc:
                candles, diag = [], {"source": "GeckoTerminal", "aggregate": None,
                                     "error": str(exc)[:120]}
            cache.put(key, (candles, diag))
        row["ohlcv"] = {"candles": len(candles), "aggregate": diag.get("aggregate"),
                        "error": diag.get("error")}
        if len(candles) >= MIN_HISTORICAL_CANDLES:
            bar_minutes = int(diag.get("aggregate") or 15)
            features = candle_features(candles, bar_minutes)
            if features:
                row["features"] = features
                row["has_ohlcv"] = True
                row["candles"] = len(candles)
                score_radar_row(row)
        return row

    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(rows)))) as pool:
        list(pool.map(work, rows))
    return rows


def _normalize_stage(value):
    text = str(value or "").strip().upper().replace("_", "-")
    if not text or text in {"ALL", "ANY", "*"}:
        return None
    aliases = {"PRE-PUMP": "PRE-PUMP", "PREPUMP": "PRE-PUMP", "IGNITION": "PRE-PUMP",
               "SIDEWAY": "SIDEWAY", "SIDEWAYS": "SIDEWAY", "ACCUMULATION": "SIDEWAY",
               "RUNNING": "RUNNING", "LATE": "LATE", "DEAD": "DEAD", "NEUTRAL": "NEUTRAL"}
    return aliases.get(text, text)


def scan(limit=None, meteora=None, meme=None, stage=None, deep=RADAR_DEEP_DEFAULT,
         max_age_h=None, min_liq=None, max_liq=None):
    """Radar discovery + klasifikasi fase koin meme.

    Tahapan:
      1. discovery DexScreener (semua chain/DEX)
      2. gate likuiditas/volume/aktivitas (tetap FILTER, tanpa formula)
      3. fitur aliran snapshot + identitas meme + delta histori lokal
      4. deep scan top-N: candle GeckoTerminal -> sideway/pre-pump
      5. filter (meteora/meme/stage/umur/likuiditas) + urut skor radar

    limit / meteora / meme / stage / deep / max_age_h / min_liq / max_liq
    mengatur keluaran; None berarti tanpa filter.
    """
    discovered, discovery_diag = fetch_dexscreener_pairs()

    funnel = {
        "discovered": len(discovered),
        "chains": 0,
        "token_data": 0,
        "liquidity": 0,
        "volume": 0,
        "activity": 0,
        "final": 0,
        "row_errors": 0,
        "row_error_samples": [],
        "discovery": discovery_diag,
        "deep_requested": 0,
        "deep_scanned": 0,
        "with_ohlcv": 0,
        "stages": {},
    }
    store = _state_store()

    # Group per chain + base token, ambil pair dengan likuiditas tertinggi.
    grouped = {}
    for p in discovered:
        if not isinstance(p, dict):
            continue
        chain = str(p.get("chainId") or "").strip().lower()
        token = str((p.get("baseToken") or {}).get("address") or "").strip()
        if not chain or not token:
            continue
        key = f"{chain}:{token.lower()}"
        liq = float((p.get("liquidity") or {}).get("usd") or 0)
        old = grouped.get(key)
        old_liq = float((old.get("liquidity") or {}).get("usd") or 0) if old else -1
        if old is None or liq > old_liq:
            grouped[key] = p

    rows = []
    for p in grouped.values():
        try:
            chain = str(p.get("chainId") or "").strip().lower()
            base = p.get("baseToken") or {}
            token = str(base.get("address") or "").strip()
            symbol = str(base.get("symbol") or "").strip()
            name = str(base.get("name") or "").strip()
            pair = str(p.get("pairAddress") or "").strip()
            price = float(p.get("priceUsd") or 0)

            if not chain or not token or not symbol or not pair:
                continue
            funnel["chains"] += 1
            funnel["token_data"] += 1

            liquidity = float((p.get("liquidity") or {}).get("usd") or 0)
            if liquidity < RADAR_MIN_LIQUIDITY:
                continue
            funnel["liquidity"] += 1

            flow = flow_metrics(p)
            if flow["volume_1h"] <= 0:
                continue
            funnel["volume"] += 1
            if flow["buys_1h"] < 1:
                continue
            funnel["activity"] += 1

            created = p.get("pairCreatedAt")
            age_h = (max(0.0, (time.time() * 1000 - float(created)) / 3_600_000)
                     if created else None)

            h1, h6, h24, m5 = _change(p, "h1"), _change(p, "h6"), _change(p, "h24"), _change(p, "m5")
            meme_score, meme_reasons = memecoin_score(p)
            if age_h is None:
                fresh_score, fresh_reasons = 0.0, ["umur tidak diketahui"]
            else:
                fresh_score, fresh_reasons = fresh_entry_score(
                    p, meme_score, age_h, h1, h6, h24,
                    flow["volume_1h"], flow["volume_24h"], liquidity,
                    flow["txns_1h"], flow["buy_ratio_1h"],
                )

            delta = store.observe(
                f"{chain}:{pair.lower()}",
                {"liquidity": liquidity, "volume_1h": flow["volume_1h"], "price": price},
            )

            row = {
                "token": token,
                "token_address": token,
                "chain": chain,
                "base": symbol,
                "name": name,
                "quote": (p.get("quoteToken") or {}).get("symbol"),
                "pair": pair,
                "pair_address": pair,
                "dex": p.get("dexId"),
                "url": p.get("url"),
                "price": price,
                "age_h": round(age_h, 2) if age_h is not None else None,
                "age_days": round(age_h / 24, 2) if age_h is not None else None,
                "volume_m5": flow["volume_m5"],
                "volume_1h": flow["volume_1h"],
                "volume_6h": flow["volume_6h"],
                "volume_24h": flow["volume_24h"],
                "txns_m5": flow["txns_m5"],
                "txns_1h": flow["txns_1h"],
                "txns_6h": flow["txns_6h"],
                "txns_24h": flow["txns_24h"],
                "buys_1h": flow["buys_1h"],
                "sells_1h": flow["sells_1h"],
                "transactions_1h": flow["txns_1h"],
                "transactions_6h": flow["txns_6h"],
                "transactions_24h": flow["txns_24h"],
                "buy_ratio_m5": round(flow["buy_ratio_m5"], 4),
                "buy_ratio_1h": round(flow["buy_ratio_1h"], 4),
                "buy_ratio_6h": round(flow["buy_ratio_6h"], 4),
                "buy_ratio_24h": round(flow["buy_ratio_24h"], 4),
                "liquidity": liquidity,
                "h1": h1,
                "h6": h6,
                "h24": h24,
                "m5": m5,
                "meme_score": round(meme_score, 2),
                "meme_reasons": meme_reasons,
                "fresh_score": round(fresh_score, 2),
                "fresh_reasons": fresh_reasons,
                "meteora": str(p.get("dexId") or "").lower() in {"meteora", "meteora-dlmm", "meteora-dlmm2"},
                "gmgn_url": gmgn_url(token),
                "history_available": False,
                "has_ohlcv": False,
                "candles": 0,
                "scan_tier": "RADAR_V2",
                "scanner_role": "FILTER_PLUS_PHASE",
                "source": "Tool-Trade / DexScreener",
                "data_confidence": "LIVE",
                "snapshot": {
                    "samples": delta["samples"],
                    "age_minutes": delta["age_minutes"],
                    "liquidity_inflow_pct": delta["liquidity_inflow_pct"],
                    "volume_delta_pct": delta["volume_delta_pct"],
                    "price_delta_pct": delta["price_delta_pct"],
                },
                "_flow": flow,
            }
            rows.append(score_radar_row(row))
        except Exception as exc:
            funnel["row_errors"] += 1
            if len(funnel["row_error_samples"]) < 8:
                funnel["row_error_samples"].append(str(exc)[:180])

    # Deep scan top-N berdasarkan skor snapshot (kuota GeckoTerminal dijaga).
    try:
        deep_n = int(clamp(deep if deep is not None else RADAR_DEEP_DEFAULT, 0, RADAR_DEEP_MAX))
    except (TypeError, ValueError):
        deep_n = RADAR_DEEP_DEFAULT
    funnel["deep_requested"] = deep_n
    if deep_n and rows:
        top = sorted(rows, key=lambda r: r.get("radar", 0), reverse=True)[:deep_n]
        enrich_rows_with_ohlcv(top)
        funnel["deep_scanned"] = len(top)
        funnel["with_ohlcv"] = sum(1 for r in rows if r.get("has_ohlcv"))

    for row in rows:
        row["history_available"] = bool(row.get("has_ohlcv"))
        row["data_confidence"] = "OHLCV" if row.get("has_ohlcv") else "LIVE"

    funnel["stages"] = {}
    for row in rows:
        label = row.get("stage", "NEUTRAL")
        funnel["stages"][label] = int(funnel["stages"].get(label, 0)) + 1

    stage_filter = _normalize_stage(stage)
    if meteora:
        rows = [r for r in rows if r.get("meteora")]
    if meme:
        rows = [r for r in rows if float(r.get("meme_score") or 0) >= MEME_PAIR_THRESHOLD]
    if stage_filter:
        rows = [r for r in rows if r.get("stage") == stage_filter]
    if max_age_h is not None:
        rows = [r for r in rows if r.get("age_h") is None or float(r["age_h"]) <= float(max_age_h)]
    if min_liq is not None:
        rows = [r for r in rows if float(r.get("liquidity") or 0) >= float(min_liq)]
    if max_liq is not None:
        rows = [r for r in rows if float(r.get("liquidity") or 0) <= float(max_liq)]

    rows.sort(key=lambda r: r.get("radar", 0), reverse=True)
    funnel["final"] = len(rows)

    store.save()

    if limit is not None:
        try:
            rows = rows[:max(1, int(limit))]
        except (TypeError, ValueError):
            pass

    rows = [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]

    return {
        "generated_at": int(time.time()),
        "count": len(rows),
        "rows": rows,
        "source": "Tool-Trade / DexScreener" if rows else "none",
        "engine": FORMULA_ENGINE_VERSION,
        "filters": {
            "discovery_source": "Tool-Trade pipeline",
            "min_liquidity_usd": RADAR_MIN_LIQUIDITY,
            "requires_h1_buy": True,
            "requires_h1_volume": True,
            "scanner_role": "FILTER_PLUS_PHASE",
            "meteora_only": bool(meteora),
            "meme_only": bool(meme),
            "stage": stage_filter,
            "deep_scanned": funnel["deep_scanned"],
            "max_age_h": max_age_h,
            "min_liq": min_liq,
            "max_liq": max_liq,
        },
        "funnel": funnel,
        "discovery_status": "OK" if discovery_diag.get("pairs", 0) else "NO_PAIRS",
    }


def _change(p, window):
    ch = p.get("priceChange") or {}
    try:
        return float(ch.get(window) or 0)
    except (TypeError, ValueError):
        return 0.0


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Radar fase koin meme (POOL-INTEL-6)")
    ap.add_argument("--limit", type=int, default=None, help="jumlah baris maksimum")
    ap.add_argument("--deep", type=int, default=RADAR_DEEP_DEFAULT,
                    help=f"jumlah pool yang di-deep-scan OHLCV (0-{RADAR_DEEP_MAX})")
    ap.add_argument("--stage", default=None,
                    help="sideway | pre-pump | running | late | dead | neutral")
    ap.add_argument("--meme", action="store_true", help="hanya koin meme (meme_score >= 35)")
    ap.add_argument("--meteora", action="store_true", help="hanya pool Meteora DLMM")
    ap.add_argument("--max-age-h", type=float, default=None)
    ap.add_argument("--min-liq", type=float, default=None)
    ap.add_argument("--max-liq", type=float, default=None)
    ap.add_argument("--out", default=None, help="tulis JSON ke file (default: stdout)")
    args = ap.parse_args()

    payload = scan(
        limit=args.limit, meteora=args.meteora, meme=args.meme, stage=args.stage,
        deep=args.deep, max_age_h=args.max_age_h, min_liq=args.min_liq, max_liq=args.max_liq,
    )
    text = json.dumps(json_safe(payload), indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"{len(payload['rows'])} baris ditulis ke {args.out}")
    else:
        print(text)