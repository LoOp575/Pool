#!/usr/bin/env python3
"""Backtest & kalibrasi radar fase (POOL-INTEL-6).

Yang diuji: apakah `prepump_score` (dan `sideway_score`) benar-benar mendahului
pump, atau cuma terlihat bagus di atas kertas.

Definisi pump (dipilih user): dalam 24 jam ke depan harga menyentuh
**+100%** dari harga saat sinyal, diukur dari `max(high)` candle berikutnya.

Cara pakai:

    # offline: deret sintetis, untuk memastikan harness-nya jalan
    python3 backtest_radar.py --synthetic 60 --out /tmp/bt.json

    # ambil pool dari radar lalu deep-scan OHLCV (butuh jaringan)
    python3 backtest_radar.py --scan 40 --out /tmp/bt.json

    # ulangi evaluasi dari file candle yang sudah disimpan
    python3 backtest_radar.py --pools /tmp/bt.json --sweep

Keluaran: presisi/recall per threshold + probabilitas empiris (dengan interval
Wilson) bahwa sinyal berujung pump. Tidak ada angka yang dikarang: kalau
sampelnya sedikit, `notes` akan bilang sampelnya sedikit.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from pathlib import Path

from dlmm_lp_engine import Candle
from scanner import candle_features, prepump_score, sideway_score, scan, fetch_ohlcv, json_safe

PUMP_MULTIPLIER = 2.0          # +100%
DEFAULT_HORIZON_BARS = 96      # 96 x 15m = 24 jam
MIN_HISTORY_BARS = 80
WINDOW_BARS = 240              # fitur dihitung dari jendela terakhir saja


def candles_from_dicts(rows):
    """Ubah dict OHLCV (t,o,h,l,c,v) menjadi Candle."""
    out = []
    for r in rows:
        try:
            out.append(Candle(float(r["t"]), float(r["o"]), float(r["h"]),
                              float(r["l"]), float(r["c"]), float(r["v"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def candles_to_dicts(candles):
    return [{"t": int(c.timestamp), "o": c.open, "h": c.high, "l": c.low,
             "c": c.close, "v": c.volume} for c in candles]


def forward_pump(candles, index, horizon_bars, multiplier=PUMP_MULTIPLIER):
    """True bila max(high) horizon bar ke depan >= multiplier x close sekarang."""
    entry = candles[index].close
    if entry <= 0:
        return False
    future = candles[index + 1:index + 1 + horizon_bars]
    if not future:
        return False
    return max(c.high for c in future) >= multiplier * entry


def score_at(candles, index, kind="prepump"):
    """Skor fase memakai hanya candle sampai `index` (tanpa data masa depan)."""
    window = candles[max(0, index + 1 - WINDOW_BARS):index + 1]
    feats = candle_features(window)
    if not feats:
        return None
    return prepump_score(feats) if kind == "prepump" else sideway_score(feats)


def evaluate(series_list, kind="prepump", thresholds=(40, 45, 50, 55, 60, 65, 70, 75, 80),
             horizon_bars=DEFAULT_HORIZON_BARS, step=4, multiplier=PUMP_MULTIPLIER):
    """Jalankan walk-forward: tiap bar dievaluasi hanya dengan data sebelumnya.

    `series_list`: list of dict {"label": str, "candles": [Candle, ...]}.
    """
    posts = []      # (score, pump_bool, label, bar_index)
    skipped = 0
    for item in series_list:
        candles = item.get("candles") or []
        label = item.get("label") or item.get("pair") or "?"
        if len(candles) < MIN_HISTORY_BARS + 1:
            skipped += 1
            continue
        last_testable = len(candles) - horizon_bars - 1
        for i in range(MIN_HISTORY_BARS, last_testable + 1, max(1, int(step))):
            score = score_at(candles, i, kind)
            if score is None:
                continue
            posts.append({
                "score": float(score),
                "pump": forward_pump(candles, i, horizon_bars, multiplier),
                "label": label,
                "bar": i,
            })

    pumps = sum(1 for p in posts if p["pump"])
    base_rate = (pumps / len(posts)) if posts else None

    sweep = []
    for cut in thresholds:
        signals = [p for p in posts if p["score"] >= cut]
        hits = sum(1 for p in signals if p["pump"])
        tp, fp = hits, len(signals) - hits
        fn = pumps - hits
        precision = (tp / len(signals)) if signals else None
        recall = (tp / pumps) if pumps else None
        f1 = None
        if precision is not None and recall is not None and (precision + recall) > 0:
            f1 = 2 * precision * recall / (precision + recall)
        sweep.append({
            "threshold": cut,
            "signals": len(signals),
            "hits": tp,
            "precision": round(precision, 4) if precision is not None else None,
            "recall": round(recall, 4) if recall is not None else None,
            "f1": round(f1, 4) if f1 is not None else None,
            "prob_pump": round(precision, 4) if precision is not None else None,
            "prob_pump_ci95": wilson_interval(tp, len(signals)),
            "lift": round(precision / base_rate, 3) if precision is not None and base_rate else None,
        })

    best = None
    scored = [s for s in sweep if s["f1"] is not None]
    if scored:
        best = max(scored, key=lambda s: (s["f1"], s["signals"]))

    notes = []
    if len(posts) < 200:
        notes.append(f"sampel kecil ({len(posts)} pengamatan) - angka belum stabil")
    if pumps < 20:
        notes.append(f"hanya {pumps} event pump; recall & lift belum bisa dipercaya")
    if skipped:
        notes.append(f"{skipped} pool dilewati karena candle < {MIN_HISTORY_BARS + 1}")
    notes.append("semua skor dihitung hanya dari candle sebelum bar yang diuji (walk-forward)")

    return {
        "kind": kind,
        "definition": f"pump = max(high) {horizon_bars} bar ke depan >= +{int((multiplier - 1) * 100)}%",
        "horizon_bars": horizon_bars,
        "posts": len(posts),
        "pumps": pumps,
        "base_rate": round(base_rate, 4) if base_rate is not None else None,
        "sweep": sweep,
        "best": best,
        "notes": notes,
    }


def wilson_interval(successes, total, z=1.96):
    """Interval kepercayaan 95% untuk proporsi (Wilson)."""
    if not total:
        return None
    p = successes / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return [round(max(0.0, center - margin), 4), round(min(1.0, center + margin), 4)]


def synthetic_series(n_pools=40, bars=400, seed=11, pump_rate=0.18, bar_minutes=15):
    """Deret sintetis: sebagian pool punya pump +100% supaya harness teruji."""
    rnd = random.Random(seed)
    out = []
    step_ms = bar_minutes * 60 * 1000
    now = int(time.time() * 1000) - bars * step_ms
    for p in range(n_pools):
        price = 1.0
        candles = []
        pump_at = rnd.randrange(MIN_HISTORY_BARS + 20, bars - 10) if rnd.random() < pump_rate else None
        for i in range(bars):
            vol = 5000 * (1 + 0.4 * rnd.random())
            drift = 0.0
            if pump_at is not None and pump_at - 12 <= i < pump_at:
                # volume naik lebih dulu, harga masih diam -> inilah pola pre-pump
                vol *= 1 + 5 * (1 - (pump_at - i) / 12)
            elif pump_at is not None and pump_at <= i < pump_at + 8:
                drift = 0.09            # +9% per bar -> tembus +100% dalam ~1 jam
                vol *= 6
            price *= max(0.7, 1 + drift + rnd.gauss(0, 0.006))
            high = price * (1 + abs(rnd.gauss(0, 0.004)))
            low = price * (1 - abs(rnd.gauss(0, 0.004)))
            candles.append(Candle(now + i * step_ms, price * 0.999, high, low, price, vol))
        out.append({"label": f"SYN{p}", "pair": f"SYN{p}", "chain": "synthetic",
                    "candles": candles, "pump_bar": pump_at})
    return out


def fetch_series(via_scan=40, deep=None, limit_pools=None):
    """Ambil pool dari radar lalu deep-scan candle-nya (butuh jaringan)."""
    radar = scan(limit=via_scan, deep=deep if deep is not None else max(1, via_scan // 5))
    series = []
    for row in radar.get("rows", []):
        if not row.get("pair") or not row.get("chain"):
            continue
        candles, diag = fetch_ohlcv(row["chain"], row["pair"], row.get("token"))
        if len(candles) >= MIN_HISTORY_BARS + DEFAULT_HORIZON_BARS + 1:
            series.append({"label": f"{row.get('base')}/{row.get('chain')}",
                           "pair": row["pair"], "chain": row["chain"],
                           "dex": row.get("dex"), "candles": candles})
        if limit_pools and len(series) >= limit_pools:
            break
    return series


def load_pools(path):
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw.get("pools") if isinstance(raw, dict) else raw
    series = []
    for item in items or []:
        candles = candles_from_dicts(item.get("candles") or [])
        if candles:
            series.append({"label": item.get("label") or item.get("pair") or "?",
                           "pair": item.get("pair"), "candles": candles})
    return series


def save_pools(path, series):
    payload = {"saved_at": int(time.time()),
               "pools": [{"label": s.get("label"), "pair": s.get("pair"), "chain": s.get("chain"),
                          "candles": candles_to_dicts(s["candles"])} for s in series]}
    Path(path).write_text(json.dumps(json_safe(payload)), encoding="utf-8")
    return len(payload["pools"])


def run(series, kind="prepump", horizon_bars=DEFAULT_HORIZON_BARS, step=4, thresholds=None):
    result = evaluate(series, kind=kind, horizon_bars=horizon_bars, step=step,
                      thresholds=thresholds or (40, 45, 50, 55, 60, 65, 70, 75, 80))
    result["pools"] = len(series)
    result["candles_total"] = sum(len(s["candles"]) for s in series)
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description="Backtest radar fase koin meme (POOL-INTEL-6)")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--pools", help="file JSON berisi candle (hasil --save-pools)")
    src.add_argument("--scan", type=int, help="ambil N pool dari radar (butuh jaringan)")
    src.add_argument("--synthetic", type=int, nargs="?", const=40,
                     help="pakai deret sintetis (offline)")
    ap.add_argument("--kind", default="prepump", choices=["prepump", "sideway"])
    ap.add_argument("--horizon-bars", type=int, default=DEFAULT_HORIZON_BARS)
    ap.add_argument("--step", type=int, default=4, help="uji tiap N bar (default 4)")
    ap.add_argument("--sweep", action="store_true", help="cetak tabel threshold")
    ap.add_argument("--save-pools", help="simpan candle yang dipakai agar bisa diulang")
    ap.add_argument("--out", help="tulis hasil JSON ke file")
    args = ap.parse_args(argv)

    if args.pools:
        series = load_pools(args.pools)
        print(f"[i] {len(series)} pool dari {args.pools}", file=sys.stderr)
    elif args.scan:
        print(f"[i] mengambil {args.scan} pool dari radar...", file=sys.stderr)
        series = fetch_series(args.scan)
    else:
        series = synthetic_series(args.synthetic or 40)
        print(f"[i] mode sintetis: {len(series)} pool", file=sys.stderr)

    if not series:
        print("[!] tidak ada candle yang bisa diuji", file=sys.stderr)
        return 2

    result = run(series, kind=args.kind, horizon_bars=args.horizon_bars, step=args.step)
    if args.save_pools:
        result["saved_pools"] = save_pools(args.save_pools, series)

    print(f"\n{result['definition']}")
    print(f"pool={result['pools']} pengamatan={result['posts']} pump={result['pumps']} "
          f"base_rate={result['base_rate']}")
    if True:  # tabel sweep selalu dicetak; --sweep dipertahankan untuk kompatibilitas
        print(f"\n{'thr':>4} {'sinyal':>7} {'hit':>5} {'presisi':>8} {'recall':>7} {'f1':>6} {'lift':>6}  CI95 presisi")
        for s in result["sweep"]:
            ci = s["prob_pump_ci95"]
            ci_txt = f"[{ci[0]:.2f}-{ci[1]:.2f}]" if ci else "-"
            print(f"{s['threshold']:>4} {s['signals']:>7} {s['hits']:>5} "
                  f"{fmt(s['precision']):>8} {fmt(s['recall']):>7} {fmt(s['f1']):>6} "
                  f"{fmt(s['lift']):>6}  {ci_txt}")
    if result["best"]:
        b = result["best"]
        print(f"\n[=] threshold terbaik (f1): {b['threshold']} · presisi {fmt(b['precision'])} "
              f"· recall {fmt(b['recall'])} · sinyal {b['signals']}")
    for note in result["notes"]:
        print(f"[!] {note}")

    if args.out:
        Path(args.out).write_text(json.dumps(json_safe(result), indent=2), encoding="utf-8")
        print(f"\n[i] hasil ditulis ke {args.out}")
    return 0


def fmt(value, digits=2):
    return "-" if value is None else f"{value:.{digits}f}"


if __name__ == "__main__":
    raise SystemExit(main())
