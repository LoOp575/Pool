"""Pump-to-DLMM opportunity scanner. Stdlib only."""
from __future__ import annotations
import json, math, random, statistics, time, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dlmm_lp_engine import (
    Candle, math_engine, classify_regime, range_engine,
    bootstrap_monte_carlo, risk_engine, risk_score, fee_metrics,
)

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

FORMULA_ENGINE_VERSION = "POOL-INTEL-5"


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


def scan(limit=None, meteora=None):
    """Tool-Trade radar -> Pool formula pipeline.

    Tool-Trade supplies discovery and pair selection. Pool Review supplies
    the actual intelligence, Monte Carlo, range and LP analysis.

    limit   -> optional cap on returned rows (used by the local web terminal)
    meteora -> when truthy, keep only Meteora DLMM pairs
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
    }

    # Match Tool-Trade: group by chain + base token, then keep the pair with
    # the highest liquidity before applying eligibility filters.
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

    for p in grouped.values():
        try:
            chain = str(p.get("chainId") or "").strip().lower()
            base = p.get("baseToken") or {}
            token = str(base.get("address") or "").strip()
            symbol = str(base.get("symbol") or "").strip()
            name = str(base.get("name") or "").strip()
            pair = str(p.get("pairAddress") or "").strip()

            if not chain or not token or not symbol or not pair:
                continue
            funnel["chains"] += 1
            funnel["token_data"] += 1

            # Exact Tool-Trade server-side eligibility gates.
            liquidity = float((p.get("liquidity") or {}).get("usd") or 0)
            if liquidity < 10_000:
                continue
            funnel["liquidity"] += 1

            volume = p.get("volume") or {}
            txns = p.get("txns") or {}
            changes = p.get("priceChange") or {}
            v1 = float(volume.get("h1") or 0)
            v6 = float(volume.get("h6") or 0)
            v24 = float(volume.get("h24") or 0)

            t1 = txns.get("h1") or {}
            t6 = txns.get("h6") or {}
            t24 = txns.get("h24") or {}
            buys_1h = int(t1.get("buys") or 0)
            sells_1h = int(t1.get("sells") or 0)
            buys_6h = int(t6.get("buys") or 0)
            sells_6h = int(t6.get("sells") or 0)
            buys_24h = int(t24.get("buys") or 0)
            sells_24h = int(t24.get("sells") or 0)

            # Dua gate terpisah supaya funnel jujur: volume dulu, lalu aktivitas.
            if v1 <= 0:
                continue
            funnel["volume"] += 1
            if buys_1h < 1:
                continue
            funnel["activity"] += 1

            created = p.get("pairCreatedAt")
            age_h = (
                max(0.0, (time.time() * 1000 - float(created)) / 3_600_000)
                if created else None
            )

            total_1h = buys_1h + sells_1h
            total_6h = buys_6h + sells_6h
            total_24h = buys_24h + sells_24h
            buy_ratio = safe_div(buys_1h, total_1h, 0.5)

            rows = {
                "token": token,
                "chain": chain,
                "base": symbol,
                "name": name,
                "quote": (p.get("quoteToken") or {}).get("symbol"),
                "pair": pair,
                "dex": p.get("dexId"),
                "url": p.get("url"),
                "price": float(p.get("priceUsd") or 0),
                "age_h": round(age_h, 2) if age_h is not None else None,
                "age_days": round(age_h / 24, 2) if age_h is not None else None,
                "volume_1h": v1,
                "volume_6h": v6,
                "volume_24h": v24,
                "buys_1h": buys_1h,
                "sells_1h": sells_1h,
                "buys_6h": buys_6h,
                "sells_6h": sells_6h,
                "buys_24h": buys_24h,
                "sells_24h": sells_24h,
                "transactions_1h": total_1h,
                "transactions_6h": total_6h,
                "transactions_24h": total_24h,
                "buy_ratio_1h": round(buy_ratio, 4),
                "liquidity": liquidity,
                "h1": float(changes.get("h1") or 0),
                "h6": float(changes.get("h6") or 0),
                "h24": float(changes.get("h24") or 0),
                "scan_tier": "TOOL_TRADE_RADAR",
                "scanner_role": "FILTER_ONLY",
                "source": "Tool-Trade / DexScreener",
                "history_available": False,
                "data_confidence": "LIVE",
                "meteora": str(p.get("dexId") or "").lower() in {
                    "meteora", "meteora-dlmm", "meteora-dlmm2"
                },
                "gmgn_url": gmgn_url(token),
            }

            # Simpan baris apa adanya untuk Review. Tidak ada formula Pool di
            # tahap scan (scanner_role = FILTER_ONLY).
            funnel.setdefault("_rows", []).append(rows)

        except Exception as exc:
            funnel["row_errors"] += 1
            if len(funnel["row_error_samples"]) < 8:
                funnel["row_error_samples"].append(str(exc)[:180])

    rows = funnel.pop("_rows", [])
    if meteora:
        rows = [r for r in rows if r.get("meteora")]
    rows.sort(
        key=lambda x: (
            x["transactions_1h"],
            x["volume_1h"],
            x["liquidity"],
            x["transactions_6h"],
            x["volume_6h"],
        ),
        reverse=True,
    )
    funnel["final"] = len(rows)
    if limit is not None:
        try:
            rows = rows[:max(1, int(limit))]
        except (TypeError, ValueError):
            pass

    return {
        "generated_at": int(time.time()),
        "count": len(rows),
        "rows": rows,
        "source": "Tool-Trade / DexScreener" if rows else "none",
        "filters": {
            "discovery_source": "Tool-Trade pipeline",
            "min_liquidity_usd": 10_000,
            "requires_h1_buy": True,
            "requires_h1_volume": True,
            "scanner_role": "FILTER_ONLY",
        },
        "funnel": funnel,
        "discovery_status": "OK" if discovery_diag.get("pairs", 0) else "NO_PAIRS",
    }


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.parse_args()
    print(json.dumps(scan(), indent=2))