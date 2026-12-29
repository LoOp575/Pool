import inspect
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import scanner
from dlmm_lp_engine import Candle
from scanner import (
    _final_intelligence,
    _live_review,
    fetch_ohlcv,
    parse_ohlcv,
    scan,
    snapshot_monte_carlo,
)


class TestFinalIntelligence(unittest.TestCase):
    def base_row(self, lp=80, fee=80, rq=80, ds=80):
        return {
            "lp_score": lp,
            "lp_components": {
                "fee_potential": fee,
                "range_quality_proxy": rq,
                "directional_safety": ds,
            },
            "live_metrics": {
                "h1": 2, "h6": 5, "h24": 12,
                "volume_acceleration": 1.2,
                "buy_ratio": 0.52,
            },
            "risk": {"score": 20},
            "lp_strategy": "BALANCED",
        }

    def test_merton_probabilities(self):
        mc = snapshot_monte_carlo(
            1.0, 1.0, 2.0, 5.0, 12.0,
            10000, 120000, 50000, 120, 100, 220,
            0.8, 1.25, horizon_bars=24, paths=300
        )
        self.assertEqual(mc["paths"], 300)
        self.assertGreaterEqual(mc["p_ever_out_of_range"], 0)
        self.assertLessEqual(mc["p_ever_out_of_range"], 1)
        self.assertAlmostEqual(
            mc["p_below"] + mc["p_inside"] + mc["p_above"], 1.0, places=9
        )

    def test_final_intelligence_enters_only_with_survival(self):
        row = self.base_row()
        mc = {
            "p_below": 0.10, "p_inside": 0.70, "p_above": 0.20,
            "p_ever_out_of_range": 0.18, "p_survive_range": 0.82,
            "p05": 0.9, "p50": 1.02, "p95": 1.16,
        }
        r = {"lower": 0.8, "center": 1.0, "upper": 1.25, "width_pct": .25}
        out = _final_intelligence({}, row, mc, r)
        self.assertEqual(out["decision"], "MASUK")
        self.assertGreaterEqual(out["score"], 70)

    def test_final_intelligence_blocks_range_break(self):
        row = self.base_row()
        mc = {
            "p_below": 0.20, "p_inside": 0.45, "p_above": 0.35,
            "p_ever_out_of_range": 0.62, "p_survive_range": 0.38,
            "p05": 0.5, "p50": 0.9, "p95": 1.5,
        }
        r = {"lower": 0.8, "center": 1.0, "upper": 1.25, "width_pct": .25}
        out = _final_intelligence({}, row, mc, r)
        self.assertEqual(out["decision"], "TUNGGU")
        self.assertTrue(out["gates"]["out_of_range_probability"] >= .35)


def _fake_dex_pair():
    """Pasangan DexScreener palsu untuk test review tanpa jaringan."""
    return {
        "chainId": "solana",
        "dexId": "pumpswap",
        "pairAddress": "FAKEPAIR",
        "baseToken": {"address": "FAKETOKEN", "symbol": "FAKE", "name": "Fake Cat"},
        "quoteToken": {"symbol": "SOL"},
        "priceUsd": "0.001",
        "priceChange": {"m5": 1.2, "h1": 5.0, "h6": 12.0, "h24": 30.0},
        "volume": {"h1": 120000, "h6": 700000, "h24": 2000000},
        "txns": {
            "h1": {"buys": 300, "sells": 200},
            "h6": {"buys": 1500, "sells": 1100},
            "h24": {"buys": 6000, "sells": 5000},
        },
        "liquidity": {"usd": 90000},
        "pairCreatedAt": (time.time() - 48 * 3600) * 1000,
        "url": "https://dexscreener.com/solana/FAKEPAIR",
    }


def _fake_candles(n=140):
    """Deret candle memecoin sintetis (untuk test offline; bukan data pasar)."""
    candles = []
    p = 1.0
    for i in range(n):
        p *= 1 + (0.03 if i % 9 == 0 else -0.02 if i % 7 == 0 else 0.01 * ((i % 5) - 2))
        p = max(p, 1e-9)
        candles.append(Candle(i, p * 0.99, p * 1.03, p * 0.97, p, 1000 + i * 10))
    return candles


def _ohlcv_rows(n, step_seconds=300):
    """Payload gaya GeckoTerminal: [ts, o, h, l, c, v], terbaru dulu."""
    rows = []
    p = 1.0
    for i in range(n):
        p *= 1 + (0.02 if i % 6 == 0 else -0.015 if i % 5 == 0 else 0.005)
        ts = 1_700_000_000 + (n - i) * step_seconds
        rows.append([ts, p * 0.99, p * 1.02, p * 0.98, p, 500 + i * 7])
    return rows


class TestOhlcv(unittest.TestCase):
    def test_parse_ohlcv_sorts_and_skips_bad_rows(self):
        rows = [
            [3000, 1.0, 1.2, 0.9, 1.1, 10],
            "bad",
            [2000, 1.0, 1.1, 0.9, 1.0, 5],
            [1000, 0, 1.1, 0.9, 1.0, 5],           # harga 0 -> dilewati
            [4000, float("nan"), 1, 1, 1, 1],       # NaN -> dilewati
            [2500, 1.0, 1.3, 0.8, 1.2, -1],         # volume < 0 -> dilewati
            None,
        ]
        candles = parse_ohlcv(rows)
        self.assertEqual([c.timestamp for c in candles], [2000, 3000])
        self.assertTrue(all(c.close > 0 for c in candles))

    def test_fetch_ohlcv_never_raises_on_network_failure(self):
        orig = scanner._ext_json
        scanner._ext_json = lambda *a, **k: (_ for _ in ()).throw(OSError("offline"))
        try:
            candles, diag = fetch_ohlcv("solana", "PAIR123", "TOKEN123")
            empty, diag2 = fetch_ohlcv("solana", "")
        finally:
            scanner._ext_json = orig
        self.assertEqual(candles, [])
        self.assertTrue(diag["error"])
        self.assertEqual(empty, [])
        self.assertTrue(diag2["error"])

    def test_fetch_ohlcv_cascade_falls_back_to_search_and_finer_aggregate(self):
        """Pool tidak ditemukan langsung + pool muda -> cari via search, aggregate 15 -> 5."""
        def fake_ext(url, timeout=0):
            if "/search/pools" in url:
                return {"data": [{
                    "id": "solana_PAIR2",
                    "attributes": {"address": "PAIR2"},
                    "relationships": {"base_token": {"data": {"id": "solana_TOKEN123"}}},
                }]}
            if "/ohlcv/minute" in url:
                if "/pools/PAIR123/" in url:
                    raise OSError("404 pool tidak ada")
                if "aggregate=15" in url:
                    return {"data": {"attributes": {"ohlcv_list": _ohlcv_rows(13, 900)}}}
                return {"data": {"attributes": {"ohlcv_list": _ohlcv_rows(40, 300)}}}
            raise OSError("unexpected url: " + url)

        orig = scanner._ext_json
        scanner._ext_json = fake_ext
        try:
            candles, diag = fetch_ohlcv("solana", "PAIR123", "TOKEN123")
        finally:
            scanner._ext_json = orig
        self.assertEqual(len(candles), 40)
        self.assertEqual(diag["network"], "solana")
        self.assertEqual(diag["pool"], "PAIR2")
        self.assertEqual(diag["aggregate"], 5)
        self.assertIsNone(diag["error"])
        self.assertEqual(diag["candles"], 40)


class TestReviewHistoricalPath(unittest.TestCase):
    """Review dengan OHLCV asli harus mengaktifkan jalur A (tanpa jaringan)."""

    def _run(self, candles, diag):
        orig_pair, orig_fetch = scanner.dex_pair, scanner.fetch_ohlcv
        scanner.dex_pair = lambda a, c=None: _fake_dex_pair()
        scanner.fetch_ohlcv = lambda c, a, t=None: (candles, diag)
        try:
            return _live_review("FAKEPAIR", horizon_bars=96, mc_paths=400)
        finally:
            scanner.dex_pair, scanner.fetch_ohlcv = orig_pair, orig_fetch

    def test_real_ohlcv_activates_historical_path(self):
        candles = _fake_candles(140)
        diag = {"source": "GeckoTerminal", "network": "solana", "pool": "FAKEPAIR",
                "aggregate": 15, "candles": len(candles), "error": None}
        out = self._run(candles, diag)

        self.assertEqual(out["history"], 140)
        self.assertEqual(out["history_status"], "REAL_OHLCV_GECKOTERMINAL")
        self.assertTrue(out["confidence"].startswith("MEDIUM"))
        self.assertEqual(out["math"]["atr"] is not None, True)
        self.assertGreater(out["math"]["atr"], 0)
        self.assertGreater(out["range"]["lower"], 0)
        self.assertLess(out["range"]["lower"], out["range"]["upper"])

        mc = out["monte_carlo"]
        self.assertAlmostEqual(mc["p_below"] + mc["p_inside"] + mc["p_above"], 1.0, places=9)
        self.assertIn("bootstrap", mc["model"])
        self.assertAlmostEqual(mc["p_out_of_range"], mc["p_ever_out_of_range"])
        self.assertGreaterEqual(mc["p_ever_out_of_range"],
                                mc["p_below"] + mc["p_above"] - 1e-9)
        self.assertIsNotNone(mc["mean_first_escape_bars"])

        # Merton snapshot tetap dibawa sebagai pembanding.
        self.assertIsNotNone(out["monte_carlo_merton"])
        self.assertEqual(out["monte_carlo_status"], "BOOTSTRAP_HISTORICAL")
        self.assertEqual(out["analysis"]["prediction_status"], "HISTORICAL_BOOTSTRAP_ACTIVE")
        self.assertEqual(out["intelligence"]["data_quality"]["confidence"], "MEDIUM")
        self.assertTrue(out["intelligence"]["data_quality"]["real_ohlcv_available"])
        self.assertIn(out["intelligence"]["regime"],
                      {"CHOPPY", "NORMAL", "TRENDING", "EXTREME"})
        self.assertIn(out["decision"], {"MASUK", "TUNGGU", "REBALANCE"})
        # Fee yield terisi (fee APR 0 karena bukan pool Meteora -> tetap valid).
        self.assertIsNotNone(out["risk"]["fee_yield"])
        self.assertEqual(out["risk"]["out_of_range_source"],
                         "BOOTSTRAP_P_EVER_OUT_OF_RANGE")

    def test_snapshot_path_unchanged_without_ohlcv(self):
        diag = {"source": "GeckoTerminal", "network": None, "pool": None,
                "aggregate": None, "candles": 0, "error": "pool muda: 12 candle < 30"}
        out = self._run([], diag)

        self.assertEqual(out["history"], 0)
        self.assertEqual(out["history_status"], "NO_REAL_HISTORY")
        self.assertEqual(out["confidence"], "LOW · LIVE SNAPSHOT")
        self.assertIsNone(out["math"]["atr"])
        self.assertIn("Merton", out["monte_carlo"]["model"])
        self.assertEqual(out["monte_carlo_status"], "ACTIVE")
        self.assertEqual(out["model_status"], "FINAL_INTELLIGENCE_SNAPSHOT")
        self.assertFalse(out["intelligence"]["data_quality"]["real_ohlcv_available"])
        self.assertEqual(out["range"]["multipliers"]["source"], "DexScreener live proxy")

    def test_review_survives_fetch_raising(self):
        orig_pair, orig_fetch = scanner.dex_pair, scanner.fetch_ohlcv
        scanner.dex_pair = lambda a, c=None: _fake_dex_pair()
        scanner.fetch_ohlcv = lambda c, a, t=None: (_ for _ in ()).throw(OSError("offline"))
        try:
            out = _live_review("FAKEPAIR", horizon_bars=96, mc_paths=300)
        finally:
            scanner.dex_pair, scanner.fetch_ohlcv = orig_pair, orig_fetch
        self.assertEqual(out["history"], 0)
        self.assertTrue(out["confidence"].startswith("LOW"))
        self.assertIn(out["decision"], {"MASUK", "TUNGGU", "REBALANCE"})


class TestProbabilityContract(unittest.TestCase):
    def test_merton_out_of_range_is_ever_touched(self):
        mc = snapshot_monte_carlo(
            1.0, 1.0, 2.0, 5.0, 12.0,
            10000, 120000, 50000, 120, 100, 220,
            0.8, 1.25, horizon_bars=24, paths=300
        )
        self.assertAlmostEqual(mc["p_out_of_range"], mc["p_ever_out_of_range"])
        self.assertGreaterEqual(
            mc["p_out_of_range"], mc["p_below"] + mc["p_above"] - 1e-9
        )


class TestScannerContract(unittest.TestCase):
    def test_scan_accepts_web_terminal_arguments(self):
        """web_terminal.py calls scan(limit, meteora); the API calls scan()."""
        params = list(inspect.signature(scan).parameters)
        self.assertEqual(params[:2], ["limit", "meteora"])


class TestDashboardScript(unittest.TestCase):
    def test_dashboard_script_parses(self):
        """A broken <script> silently kills the whole dashboard (regression)."""
        if shutil.which("node") is None:
            self.skipTest("node tidak tersedia")
        html = (Path(__file__).resolve().parent / "static" / "index.html").read_text(encoding="utf-8")
        script = html.split("<script>", 1)[1].split("</script>", 1)[0]
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
            fh.write(script)
            path = fh.name
        proc = subprocess.run(["node", "--check", path], capture_output=True, text=True)
        Path(path).unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_dashboard_renders_scan_and_review(self):
        """Run the dashboard script against realistic API payloads (stub DOM)."""
        if shutil.which("node") is None:
            self.skipTest("node tidak tersedia")
        script = Path(__file__).resolve().parent / "test_dashboard_ui.js"
        proc = subprocess.run(
            ["node", str(script), str(Path(__file__).resolve().parent / "static" / "index.html")],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------------- #
# POOL-INTEL-5 regression: chain, fee unit, horizon contract, risk, time-in-range
# --------------------------------------------------------------------------- #

import json as _json

import server
from dlmm_lp_engine import (
    MathSnapshot, PoolConfig, Regime, bin_engine, bootstrap_monte_carlo, risk_engine,
    risk_score, range_engine,
)
from scanner import _live_range


class TestChainRouting(unittest.TestCase):
    def test_dex_pair_uses_the_requested_chain(self):
        seen = {}

        def fake_get(url):
            seen["url"] = url
            return {"pairs": [{"pairAddress": "PAIR", "chainId": "base"}]}

        orig = scanner.get_json
        scanner.get_json = fake_get
        try:
            out = scanner.dex_pair("PAIR", "base")
        finally:
            scanner.get_json = orig
        self.assertIn("/pairs/base/PAIR", seen["url"])
        self.assertEqual(out["chainId"], "base")

    def test_dex_pair_defaults_to_solana(self):
        seen = {}
        orig = scanner.get_json
        scanner.get_json = lambda url: (seen.setdefault("url", url),
                                        {"pairs": [{"pairAddress": "P"}]})[1]
        try:
            scanner.dex_pair("P")
        finally:
            scanner.get_json = orig
        self.assertIn("/pairs/solana/P", seen["url"])

    def test_missing_pair_raises_not_found(self):
        orig = scanner.get_json
        scanner.get_json = lambda url: {"pairs": []}
        try:
            with self.assertRaises(scanner.NotFound):
                scanner.dex_pair("NOPE", "bsc")
        finally:
            scanner.get_json = orig

    def test_review_forwards_chain_to_dex_pair(self):
        seen = {}

        def fake_pair(pair, chain=None):
            seen["chain"] = chain
            return _fake_dex_pair()

        orig_pair, orig_fetch = scanner.dex_pair, scanner.fetch_ohlcv
        scanner.dex_pair = fake_pair
        scanner.fetch_ohlcv = lambda c, a, t=None: ([], {"source": "GeckoTerminal"})
        try:
            _live_review("FAKEPAIR", horizon_bars=24, mc_paths=200, chain="base")
        finally:
            scanner.dex_pair, scanner.fetch_ohlcv = orig_pair, orig_fetch
        self.assertEqual(seen["chain"], "base")


def _meteora_pair():
    pair = _fake_dex_pair()
    pair["dexId"] = "meteora-dlmm"
    return pair


class TestFeeUnits(unittest.TestCase):
    """fee APR memakai persen; fee yield horizon adalah fraksi."""

    def _review(self, **kwargs):
        orig = (scanner.dex_pair, scanner.fetch_ohlcv, scanner.fetch_meteora_pool)
        scanner.dex_pair = lambda a, c=None: _meteora_pair()
        scanner.fetch_ohlcv = lambda c, a, t=None: ([], {"source": "GeckoTerminal"})
        scanner.fetch_meteora_pool = lambda a: {"apr": 100.0, "bin_step": 25}
        try:
            return _live_review("FAKEPAIR", horizon_bars=96, mc_paths=200, **kwargs)
        finally:
            scanner.dex_pair, scanner.fetch_ohlcv, scanner.fetch_meteora_pool = orig

    def test_caller_fee_apr_overrides_meteora(self):
        out = self._review(fee_apr_override=730.0)
        self.assertEqual(out["risk"]["fee_source"], "caller_override")
        self.assertAlmostEqual(out["risk"]["fee_apr"], 730.0)
        # 96 bar x 15 menit = 1 hari -> 730% / 365 = 2% = 0.02 fraksi.
        self.assertAlmostEqual(out["risk"]["fee_yield"], 0.02, places=9)

    def test_meteora_apr_is_used_when_caller_has_none(self):
        out = self._review()
        self.assertEqual(out["risk"]["fee_source"], "Meteora datapi")
        self.assertAlmostEqual(out["risk"]["fee_apr"], 100.0)
        self.assertAlmostEqual(out["risk"]["fee_yield"], 100 / 100 / 365, places=12)


class TestPayloadAlwaysJsonSafe(unittest.TestCase):
    def test_review_payload_has_no_nan_or_infinity(self):
        orig_pair, orig_fetch = scanner.dex_pair, scanner.fetch_ohlcv
        scanner.dex_pair = lambda a, c=None: _fake_dex_pair()
        scanner.fetch_ohlcv = lambda c, a, t=None: ([], {"source": "GeckoTerminal"})
        try:
            out = _live_review("FAKEPAIR", horizon_bars=24, mc_paths=200)
        finally:
            scanner.dex_pair, scanner.fetch_ohlcv = orig_pair, orig_fetch
        # allow_nan=False -> raise bila masih ada Infinity/NaN di payload.
        text = _json.dumps(out, allow_nan=False)
        self.assertIn('"monte_carlo"', text)

    def test_flat_market_fee_ratio_is_none_not_infinity(self):
        m = MathSnapshot(1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.5, 0.0, 0.0, 1.0)
        r = range_engine(m, Regime.NORMAL, [1.0] * 80)
        res = bootstrap_monte_carlo([1.0] * 80, r.lower_price, r.upper_price, 24, 100)
        risk = risk_engine(m, r, res, fee_apr=100.0, horizon_days=1)
        self.assertIsNone(risk.fee_to_il_ratio)
        _json.dumps({"ratio": risk.fee_to_il_ratio}, allow_nan=False)


class TestHorizonContract(unittest.TestCase):
    def test_one_minute_candles_report_the_real_horizon_and_path_count(self):
        candles = _fake_candles(400)
        diag = {"source": "GeckoTerminal", "network": "solana", "pool": "FAKEPAIR",
                "aggregate": 1, "candles": len(candles), "error": None}
        orig_pair, orig_fetch = scanner.dex_pair, scanner.fetch_ohlcv
        scanner.dex_pair = lambda a, c=None: _fake_dex_pair()
        scanner.fetch_ohlcv = lambda c, a, t=None: (candles, diag)
        try:
            out = _live_review("FAKEPAIR", horizon_bars=96, mc_paths=2000)
        finally:
            scanner.dex_pair, scanner.fetch_ohlcv = orig_pair, orig_fetch

        horizon = out["horizon"]
        self.assertEqual(horizon["requested_minutes"], 96 * 15)
        self.assertEqual(horizon["bar_minutes"], 1)
        self.assertEqual(horizon["used_minutes"], 720)   # cap 720 bar x 1 menit
        self.assertTrue(horizon["capped"])
        self.assertLessEqual(horizon["paths_used"], horizon["paths_requested"])
        self.assertEqual(out["monte_carlo"]["bar_minutes"], 1)
        self.assertEqual(out["monte_carlo"]["horizon_minutes"], 720)

    def test_fifteen_minute_candles_keep_the_requested_horizon(self):
        candles = _fake_candles(140)
        diag = {"source": "GeckoTerminal", "network": "solana", "pool": "FAKEPAIR",
                "aggregate": 15, "candles": len(candles), "error": None}
        orig_pair, orig_fetch = scanner.dex_pair, scanner.fetch_ohlcv
        scanner.dex_pair = lambda a, c=None: _fake_dex_pair()
        scanner.fetch_ohlcv = lambda c, a, t=None: (candles, diag)
        try:
            out = _live_review("FAKEPAIR", horizon_bars=96, mc_paths=400)
        finally:
            scanner.dex_pair, scanner.fetch_ohlcv = orig_pair, orig_fetch
        self.assertEqual(out["horizon"]["used_minutes"], 96 * 15)
        self.assertFalse(out["horizon"]["capped"])
        self.assertLessEqual(out["monte_carlo"]["paths"], 400)


class TestTimeInRange(unittest.TestCase):
    def test_time_in_range_is_derived_from_monte_carlo_minutes(self):
        candles = _fake_candles(140)
        diag = {"source": "GeckoTerminal", "network": "solana", "pool": "FAKEPAIR",
                "aggregate": 15, "candles": len(candles), "error": None}
        orig_pair, orig_fetch = scanner.dex_pair, scanner.fetch_ohlcv
        scanner.dex_pair = lambda a, c=None: _fake_dex_pair()
        scanner.fetch_ohlcv = lambda c, a, t=None: (candles, diag)
        try:
            out = _live_review("FAKEPAIR", horizon_bars=96, mc_paths=600)
        finally:
            scanner.dex_pair, scanner.fetch_ohlcv = orig_pair, orig_fetch
        tir = out["time_in_range"]
        mean_bars = out["monte_carlo"]["mean_first_escape_bars"]
        self.assertEqual(tir["bar_minutes"], 15)
        if mean_bars is None:
            self.assertIsNone(tir["expected_escape_minutes"])
        else:
            self.assertEqual(tir["expected_escape_minutes"], int(round(mean_bars * 15)))
        self.assertIn(tir["status"], {"stabil", "waspada", "rapuh"})

    def test_snapshot_path_still_reports_time_in_range_units(self):
        orig_pair, orig_fetch = scanner.dex_pair, scanner.fetch_ohlcv
        scanner.dex_pair = lambda a, c=None: _fake_dex_pair()
        scanner.fetch_ohlcv = lambda c, a, t=None: ([], {"source": "GeckoTerminal"})
        try:
            out = _live_review("FAKEPAIR", horizon_bars=24, mc_paths=300)
        finally:
            scanner.dex_pair, scanner.fetch_ohlcv = orig_pair, orig_fetch
        self.assertEqual(out["time_in_range"]["bar_minutes"], 15)
        self.assertEqual(out["monte_carlo"]["bar_minutes"], 15)


class TestRangeAlwaysContainsPrice(unittest.TestCase):
    def test_historical_range_contains_current_price_after_a_pump(self):
        # Harga melonjak jauh di atas fair value -> center tertarik ke bawah.
        closes = [100.0 + i * 0.5 for i in range(70)] + [400.0]
        m = MathSnapshot(400.0, 3.0, 0.02, 0.04, 1.4, 3.5, 0.85, 0.7, 0.3, 0.4, -0.8, 1.2)
        r = range_engine(m, Regime.EXTREME, closes)
        self.assertLess(r.lower_price, 400.0)
        self.assertGreater(r.upper_price, 400.0)
        self.assertEqual(r.multipliers["containment"], "expanded_upper")

    def test_live_range_contains_price_on_extreme_move(self):
        for h1, h6, h24 in [(0, 0, 0), (300, 900, 2500), (-95, -90, -80)]:
            r = _live_range(1.0, h1, h6, h24)
            self.assertLess(r["lower"], 1.0)
            self.assertGreater(r["upper"], 1.0)

    def test_bin_engine_uses_on_chain_active_price(self):
        m = MathSnapshot(1.05, 0.005, 0.005, 0.01, 1.0, 0.5, 0.2, 0.0, 0.5, 0.0, 0.0, 1.0)
        r = range_engine(m, Regime.NORMAL, [1.0 + i * 0.001 for i in range(80)])
        guessed = bin_engine(r, PoolConfig(1000, 25))
        real = bin_engine(r, PoolConfig(1000, 25, active_price=1.02))
        self.assertAlmostEqual(guessed.active_price, r.center_price)
        self.assertAlmostEqual(real.active_price, 1.02)
        # Harga bin dihitung dari active price on-chain, bukan dari center range.
        ratio = 1 + 25 / 10000
        self.assertAlmostEqual(real.upper_price, 1.02 * ratio ** (real.upper_bin - real.active_bin))
        # Active price 2% di bawah center pada bin step 25 bps menggeser rentang
        # bin sekitar 8 bin: mapping tidak boleh mengabaikan harga nyata.
        self.assertNotEqual(guessed.upper_bin, real.upper_bin)
        self.assertGreaterEqual(real.upper_bin, guessed.upper_bin)
        # Range tetap harus tercakup oleh rencana bin.
        self.assertLessEqual(real.lower_price, r.lower_price * 1.0001)
        self.assertGreaterEqual(real.upper_price, r.upper_price * 0.9999)


class TestRiskScoreIsBoundedAndSingle(unittest.TestCase):
    def test_extreme_z_does_not_add_unbounded_risk(self):
        self.assertAlmostEqual(risk_score(0.2, 0.5, 0.5, 1.0, 3.0),
                               risk_score(0.2, 0.5, 0.5, 1.0, 50.0))
        for value in (risk_score(0.0), risk_score(1.0), risk_score(0.5, 0.0, 1.0, 3.0, 9.0)):
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 100.0)

    def test_more_out_of_range_means_more_risk(self):
        self.assertGreater(risk_score(0.8, 0.5, 0.5), risk_score(0.1, 0.5, 0.5))

    def test_review_risk_score_comes_from_the_same_rule(self):
        orig_pair, orig_fetch = scanner.dex_pair, scanner.fetch_ohlcv
        scanner.dex_pair = lambda a, c=None: _fake_dex_pair()
        scanner.fetch_ohlcv = lambda c, a, t=None: ([], {"source": "GeckoTerminal"})
        try:
            out = _live_review("FAKEPAIR", horizon_bars=24, mc_paths=300)
        finally:
            scanner.dex_pair, scanner.fetch_ohlcv = orig_pair, orig_fetch
        self.assertIn("risk_score", out["risk"]["score_basis"])
        self.assertGreaterEqual(out["risk"]["score"], 0.0)
        self.assertLessEqual(out["risk"]["score"], 100.0)


class TestBootstrapDeterminism(unittest.TestCase):
    def test_same_seed_same_numbers(self):
        closes = [1.0 * (1.01 ** ((i % 11) - 5)) for i in range(120)]
        a = bootstrap_monte_carlo(closes, 0.95, 1.05, 48, 300, seed=11)
        b = bootstrap_monte_carlo(closes, 0.95, 1.05, 48, 300, seed=11)
        self.assertEqual(a, b)

    def test_blocks_keep_short_term_drift(self):
        # Deret yang naik terus: blok berurutan harus mempertahankan drift,
        # sedangkan sampling per-bar acak menghapusnya.
        closes = [100.0 * (1.004 ** i) for i in range(120)]
        mc = bootstrap_monte_carlo(closes, 90.0, 400.0, 72, 400, seed=3, block=6)
        self.assertGreater(mc.p50, closes[-1])


class TestScanFunnelGates(unittest.TestCase):
    def _pair(self, **overrides):
        pair = {
            "chainId": "solana", "dexId": "meteora-dlmm", "pairAddress": "PAIR",
            "baseToken": {"address": "TOKEN", "symbol": "TOK", "name": "Tok"},
            "quoteToken": {"symbol": "SOL"}, "priceUsd": "0.01",
            "priceChange": {"h1": 5, "h6": 12, "h24": 30},
            "volume": {"h1": 1000, "h6": 4000, "h24": 12000},
            "txns": {"h1": {"buys": 6, "sells": 4}, "h6": {"buys": 40, "sells": 20},
                     "h24": {"buys": 120, "sells": 90}},
            "liquidity": {"usd": 50000},
            "pairCreatedAt": (time.time() - 30 * 3600) * 1000,
            "url": "https://dexscreener.com/x",
        }
        pair.update(overrides)
        return pair

    def _scan(self, pairs):
        diag = {"source": "Tool-Trade", "pairs": len(pairs),
                "chains": {"solana": len(pairs)}, "errors": []}
        orig = scanner.fetch_dexscreener_pairs
        scanner.fetch_dexscreener_pairs = lambda: (pairs, diag)
        try:
            return scanner.scan(50)
        finally:
            scanner.fetch_dexscreener_pairs = orig

    def test_gates_are_ordered_and_reported(self):
        pairs = [
            self._pair(pairAddress="GOOD", baseToken={"address": "T1", "symbol": "GOOD", "name": "G"}),
            self._pair(pairAddress="THIN", baseToken={"address": "T2", "symbol": "THIN", "name": "T"},
                       liquidity={"usd": 100}),
            self._pair(pairAddress="DEAD", baseToken={"address": "T3", "symbol": "DEAD", "name": "D"},
                       volume={"h1": 0, "h6": 0, "h24": 0}),
            self._pair(pairAddress="NOBUY", baseToken={"address": "T4", "symbol": "NOBUY", "name": "N"},
                       txns={"h1": {"buys": 0, "sells": 9}, "h6": {"buys": 1, "sells": 9},
                             "h24": {"buys": 2, "sells": 20}}),
        ]
        out = self._scan(pairs)
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["rows"][0]["pair"], "GOOD")
        funnel = out["funnel"]
        self.assertEqual(funnel["discovered"], 4)
        self.assertEqual(funnel["liquidity"], 3)   # THIN gugur
        self.assertEqual(funnel["volume"], 2)      # DEAD gugur
        self.assertEqual(funnel["activity"], 1)    # NOBUY gugur
        self.assertEqual(funnel["final"], 1)

    def test_meteora_filter_only_keeps_dlmm(self):
        pairs = [self._pair(pairAddress="A", baseToken={"address": "T1", "symbol": "A", "name": "A"}),
                 self._pair(pairAddress="B", baseToken={"address": "T2", "symbol": "B", "name": "B"},
                            dexId="raydium")]
        out = self._scan(pairs)
        self.assertEqual(out["count"], 2)
        diag = {"source": "Tool-Trade", "pairs": 2, "chains": {"solana": 2}, "errors": []}
        orig = scanner.fetch_dexscreener_pairs
        scanner.fetch_dexscreener_pairs = lambda: (pairs, diag)
        try:
            only = scanner.scan(50, True)
        finally:
            scanner.fetch_dexscreener_pairs = orig
        self.assertEqual(only["count"], 1)
        self.assertTrue(only["rows"][0]["meteora"])


class TestApiRouter(unittest.TestCase):
    def test_missing_pair_is_400(self):
        status, payload = server.dispatch("/api/review", "")
        self.assertEqual(status, 400)
        self.assertIn("pair", payload["error"])

    def test_bad_numeric_param_is_400(self):
        status, payload = server.dispatch("/api/review", "pair=X&horizon=abc")
        self.assertEqual(status, 400)

    def test_unknown_route_is_404(self):
        self.assertEqual(server.dispatch("/api/nope", "")[0], 404)

    def test_health_is_200_and_versioned(self):
        status, payload = server.dispatch("/api/healthz", "")
        self.assertEqual(status, 200)
        self.assertEqual(payload["engine"], "POOL-INTEL-5")

    def test_handle_encodes_strict_json(self):
        status, body = server.handle("/api/review", "")
        self.assertEqual(status, 400)
        self.assertEqual(_json.loads(body.decode())["error"], "pair wajib diisi")

    def test_scan_route_does_not_network_in_tests(self):
        orig = scanner.fetch_dexscreener_pairs
        scanner.fetch_dexscreener_pairs = lambda: ([], {"pairs": 0, "chains": {}, "errors": []})
        try:
            status, payload = server.dispatch("/api/scan", "limit=5")
        finally:
            scanner.fetch_dexscreener_pairs = orig
        self.assertEqual(status, 200)
        self.assertEqual(payload["count"], 0)


class TestLivePriceVsHistoricalRange(unittest.TestCase):
    def _run(self, live_price):
        candles = _fake_candles(140)
        diag = {"source": "GeckoTerminal", "network": "solana", "pool": "FAKEPAIR",
                "aggregate": 15, "candles": len(candles), "error": None}
        pair = _fake_dex_pair()
        pair["priceUsd"] = str(live_price)
        orig = (scanner.dex_pair, scanner.fetch_ohlcv)
        scanner.dex_pair = lambda a, c=None: pair
        scanner.fetch_ohlcv = lambda c, a, t=None: (candles, diag)
        try:
            return _live_review("FAKEPAIR", horizon_bars=96, mc_paths=400)
        finally:
            scanner.dex_pair, scanner.fetch_ohlcv = orig

    def test_flags_when_live_price_is_outside_the_historical_range(self):
        out = self._run(50.0)   # candle terakhir ~1.x, harga live 50
        self.assertFalse(out["range"]["contains_current_price"])
        self.assertTrue(any("keluar dari range historis" in n for n in out["risk"]["notes"]))

    def test_normal_case_reports_price_inside_range(self):
        candles_close = _fake_candles(140)[-1].close
        out = self._run(candles_close)
        self.assertTrue(out["range"]["contains_current_price"])
        self.assertFalse(any("keluar dari range historis" in n for n in out["risk"]["notes"]))
