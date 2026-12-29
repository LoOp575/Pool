"""State radar: cache candle OHLCV + histori snapshot antar scan.

Dua fungsi:

1. `OhlcvCache` — cache hasil GeckoTerminal per pool dengan TTL, supaya deep
   scan berikutnya tidak memakan kuota lagi.
2. `SnapshotStore` — menyimpan snapshot ringkas (likuiditas, volume 1h, harga)
   per pair sehingga delta bisa dihitung tanpa API tambahan. Inflow likuiditas
   saat harga diam adalah sinyal akumulasi yang tidak tersedia dari satu
   snapshot DexScreener.

Semua operasi file bersifat best-effort: filesystem read-only (mis. Vercel)
hanya membuat fitur histori nonaktif, bukan membuat scan gagal.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

DEFAULT_TTL_SECONDS = 120
STATE_MAX_ENTRIES = 3000
STATE_MAX_AGE_SECONDS = 7 * 24 * 3600


def state_path():
    """Lokasi file state. Bisa dioverride lewat POOL_STATE_FILE."""
    env = os.environ.get("POOL_STATE_FILE")
    if env:
        return Path(env)
    return Path(tempfile.gettempdir()) / "pool_radar_state.json"


class SnapshotStore:
    """Histori snapshot ringkas per pair (best-effort, thread-safe)."""

    def __init__(self, path=None, max_age_seconds=STATE_MAX_AGE_SECONDS):
        self.path = Path(path) if path else state_path()
        self.max_age = max_age_seconds
        self._lock = threading.Lock()
        self.entries = self._load()

    def _load(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except Exception:
            pass
        return {}

    @staticmethod
    def _pct(new, old):
        try:
            new, old = float(new or 0), float(old or 0)
        except (TypeError, ValueError):
            return None
        if old <= 0:
            return None
        return round((new - old) / old, 6)

    def observe(self, key, snapshot, now=None):
        """Simpan snapshot dan kembalikan delta terhadap pengamatan sebelumnya."""
        now = time.time() if now is None else float(now)
        with self._lock:
            prev = self.entries.get(key)
            if prev:
                delta = {
                    "samples": int(prev.get("n") or 1) + 1,
                    "age_minutes": round(max((now - float(prev.get("t") or now)) / 60.0, 0.0), 2),
                    "liquidity_inflow_pct": self._pct(snapshot.get("liquidity"), prev.get("liq")),
                    "volume_delta_pct": self._pct(snapshot.get("volume_1h"), prev.get("v1")),
                    "price_delta_pct": self._pct(snapshot.get("price"), prev.get("price")),
                }
            else:
                delta = {"samples": 1, "age_minutes": 0.0, "liquidity_inflow_pct": None,
                         "volume_delta_pct": None, "price_delta_pct": None}
            self.entries[key] = {
                "t": now,
                "n": delta["samples"],
                "liq": snapshot.get("liquidity"),
                "v1": snapshot.get("volume_1h"),
                "price": snapshot.get("price"),
            }
            self._trim(now)
            return delta

    def _trim(self, now):
        cutoff = now - self.max_age
        for key in [k for k, v in self.entries.items() if float(v.get("t") or 0) < cutoff]:
            self.entries.pop(key, None)
        if len(self.entries) > STATE_MAX_ENTRIES:
            newest = sorted(self.entries.items(),
                            key=lambda item: float(item[1].get("t") or 0), reverse=True)
            self.entries = dict(newest[:STATE_MAX_ENTRIES])

    def save(self):
        """Tulis state atomik. Mengembalikan False bila filesystem tidak bisa ditulis."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(self.entries, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self.path)
            return True
        except Exception:
            return False


class OhlcvCache:
    """Cache candle per pool dengan TTL pendek, thread-safe."""

    def __init__(self, ttl=DEFAULT_TTL_SECONDS):
        self.ttl = ttl
        self._lock = threading.Lock()
        self._data = {}

    def get(self, key):
        with self._lock:
            hit = self._data.get(key)
        if not hit:
            return None
        ts, payload = hit
        if time.time() - ts > self.ttl:
            return None
        return payload

    def put(self, key, payload):
        with self._lock:
            self._data[key] = (time.time(), payload)

    def clear(self):
        with self._lock:
            self._data.clear()
