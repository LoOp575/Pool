"""Router API bersama untuk dashboard lokal dan Vercel.

Sebelumnya `web_terminal.py` dan `api/index.py` masing-masing punya salinan
logika yang sama dengan perilaku berbeda (default limit beda, semua error
dibalas 502). Sekarang keduanya hanya memanggil `dispatch()` di sini:

- parameter divalidasi -> 400 bila salah
- pool tidak ditemukan -> 404
- kegagalan sumber data -> 502
- payload selalu bebas NaN/Infinity sebelum di-encode
"""
from __future__ import annotations

import json
import time
from urllib.parse import parse_qs

from scanner import NotFound, json_safe, review_pair, scan

ENGINE_VERSION = "POOL-INTEL-6"
DEFAULT_SCAN_LIMIT = 40
DEFAULT_DEEP_SCAN = 8
DEFAULT_HORIZON = 96
DEFAULT_PATHS = 2000


def _first(params, key, default=None):
    values = params.get(key)
    return values[0] if values else default


def _int_param(params, key, default, low, high):
    raw = _first(params, key)
    if raw in (None, ""):
        return default
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        raise ValueError(f"{key} harus angka bulat")
    return max(low, min(high, value))


def _float_param(params, key, default=0.0, low=0.0):
    raw = _first(params, key)
    if raw in (None, ""):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key} harus angka")
    return max(low, value)


def _opt_float(params, key, low=0.0, high=1e12):
    """Parameter float opsional: kosong -> None (tanpa filter)."""
    raw = _first(params, key)
    if raw in (None, ""):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key} harus angka")
    return max(low, min(high, value))


def _flag(params, key):
    return str(_first(params, key, "0")).strip().lower() in {"1", "true", "yes", "on"}


def dispatch(path, query=""):
    """Kembalikan (status, payload) untuk satu request GET."""
    if path in ("/api/healthz", "/healthz"):
        return 200, {"ok": True, "engine": ENGINE_VERSION, "time": int(time.time())}

    params = parse_qs(query or "")

    if path == "/api/scan":
        try:
            limit = _int_param(params, "limit", DEFAULT_SCAN_LIMIT, 1, 100)
            deep = _int_param(params, "deep", DEFAULT_DEEP_SCAN, 0, 20)
            max_age_h = _opt_float(params, "max_age_h", 0.0, 24 * 365)
            min_liq = _opt_float(params, "min_liq", 0.0, 1e9)
            max_liq = _opt_float(params, "max_liq", 0.0, 1e9)
        except ValueError as exc:
            return 400, {"error": str(exc)}
        stage = str(_first(params, "stage", "") or "").strip() or None
        try:
            return 200, scan(
                limit,
                _flag(params, "meteora"),
                meme=_flag(params, "meme"),
                stage=stage,
                deep=deep,
                max_age_h=max_age_h,
                min_liq=min_liq,
                max_liq=max_liq,
            )
        except Exception as exc:  # sumber data eksternal
            return 502, {"error": "scan gagal", "detail": str(exc)[:200]}

    if path == "/api/review":
        pair = str(_first(params, "pair", "") or "").strip()
        if not pair:
            return 400, {"error": "pair wajib diisi"}
        try:
            horizon = _int_param(params, "horizon", DEFAULT_HORIZON, 1, 192)
            paths = _int_param(params, "paths", DEFAULT_PATHS, 200, 5000)
            fee_apr = _float_param(params, "fee_apr", 0.0, 0.0)
        except ValueError as exc:
            return 400, {"error": str(exc)}
        chain = str(_first(params, "chain", "") or "").strip() or None
        try:
            payload = review_pair(
                pair, fee_apr=fee_apr, horizon_bars=horizon, mc_paths=paths,
                chain=chain, position_active=_flag(params, "active"),
            )
            return 200, payload
        except NotFound as exc:
            return 404, {"error": str(exc)}
        except Exception as exc:
            return 502, {"error": "review gagal", "detail": str(exc)[:200]}

    return 404, {"error": "not found"}


def encode(payload):
    """JSON bytes yang pasti bisa di-parse browser (tanpa NaN/Infinity)."""
    clean = json_safe(payload)
    try:
        return json.dumps(clean, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        # Jaring pengaman terakhir: jangan pernah kirim body yang tak valid.
        return json.dumps({"error": "payload tidak bisa diserialisasi"}).encode("utf-8")


def handle(path, query=""):
    """dispatch + encode, siap dipakai handler HTTP apa pun."""
    try:
        status, payload = dispatch(path, query)
    except Exception as exc:  # bug internal: jangan bocorkan traceback
        status, payload = 500, {"error": "internal error", "detail": str(exc)[:160]}
    return status, encode(payload)
