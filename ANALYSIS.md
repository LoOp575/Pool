# Analisis Repo `LoOp575/Pool` (Pool Intelligence)

> Branch: `arena/7404d06a-pool` · commit dasar `b965b41` · tanggal analisis 2026-12-29
>
> **Status implementasi:** temuan P0/P1 dan sebagian P2 sudah diperbaiki di `POOL-INTEL-5`,
> lalu scanner diubah menjadi **radar fase** di `POOL-INTEL-6` (lihat README › Perubahan
> `POOL-INTEL-5` dan `POOL-INTEL-6`). Dokumen ini dipertahankan sebagai catatan audit
> awal — angka test di sini (23) adalah kondisi sebelum perbaikan (sekarang 71).
>
> Catatan `POOL-INTEL-6`: baris `rows[]` **tidak lagi** `FILTER_ONLY` — setiap baris punya
> `stage` (`DEAD/SIDEWAY/PRE-PUMP/RUNNING/LATE/NEUTRAL`) dan skor `radar`. Temuan di §"umur
> tidak dipakai" juga sudah tidak berlaku: `age_h`, `fresh_score`, dan filter `max_age_h`
> sekarang ada di baris radar.
> Metode: baca seluruh source (15 file, ~2.700 baris), jalankan test, benchmark mesin Monte Carlo, jalankan `scan()` offline untuk cek jalur error.

## 0. Ringkasan eksekutif

Ini **bukan** proyek mainan/clone template. Isinya satu produk utuh yang koheren: radar pool dari DexScreener → filter → Review satu pool → range LP + Monte Carlo + risk + keputusan MASUK/TUNGGU. Arsitekturnya sengaja minimalis: **Python stdlib saja, tanpa dependency, tanpa API key**, plus dashboard HTML satu file dan handler Vercel.

Kualitasnya **di atas rata-rata repo hackathon**: ada kontrak probabilitas yang eksplisit, degradasi bertingkat (data asli → snapshot, tanpa candle sintetis), harness test DOM berbasis Node, dan dokumentasi yang jujur soal keterbatasan.

Tapi ada **6 masalah nyata** yang bikin sebagian janji produk belum jalan, dan **beberapa drift dokumen vs kode**. Semuanya bisa dibereskan tanpa menambah dependency.

| Status | Hasil verifikasi |
|---|---|
| `python3 -m unittest` | **23 test, OK** (1.1 s) |
| `node test_dashboard_ui.js` | **18 check, PASSED** |
| Benchmark Merton 2000 path × 96 bar | 0.12 s (aman untuk serverless) |
| Benchmark bootstrap historis 2000 × 96 | 0.05 s |
| `scan()` offline (tanpa jaringan) | tidak crash, `discovery_status: NO_PAIRS`, error dilaporkan di `funnel.discovery.errors` |

---

## 1. Peta arsitektur

```
DexScreener token-boosts (2 feed) ──┐
                                    ├─► fetch_pairs_batch (30 token/req, 4 worker)
                                    ▼
                          fetch_dexscreener_pairs()  → unique pairs + diag
                                    ▼
                       scan()  gate: liq≥$10k, buys_1h≥1, vol_1h>0
                                    ▼
         rows[] (gate + skor fase: sideway / prepump / stage / radar)
                                    ▼  (klik REVIEW)
   dex_pair() ──► snapshot live (DexScreener) ──► _live_range() + snapshot_monte_carlo() [Merton]
                                    │
   GeckoTerminal OHLCV (15→5→1m) ───┴─► _historical_block() [math → regime → range → bootstrap MC → risk]
                                    ▼
                       _final_intelligence() → MASUK / TUNGGU / REBALANCE
                                    ▼
                static/index.html (radar + halaman Review) ← api/index.py | web_terminal.py
```

| Modul | Baris | Peran | Catatan |
|---|---|---|---|
| `scanner.py` | 1489 | discovery + Review (inti produk) | 4.000+ baris padat, banyak one-liner |
| `dlmm_lp_engine.py` | 250 | math/range/bin/liquidity/MC/risk/rebalance | dataclass rapi, testable |
| `static/index.html` | 281 | dashboard single-file | CSS+JS inline, tanpa framework |
| `api/index.py` | 48 | handler Vercel | duplikat logika `web_terminal.py` |
| `web_terminal.py` | 31 | server lokal | idem |
| `dlmm_cli.py` | 11 | CLI engine penuh | butuh `--active-bin` |
| `engine/market_data.py` | 61 | **dead code** | tidak diimpor siapa pun |
| `engine/time_range_engine.py` | 58 | **dead code** | tidak diimpor siapa pun |
| `test_*.py` / `test_*.js` | 498 | 23 unit test + 18 check UI | tidak ada test untuk handler HTTP |

---

## 2. Yang sudah bagus (jangan dirusak)

1. **Zero-dependency, standard library.** `urllib`, `http.server`, `dataclasses`, `random`, `statistics`. Tidak ada `requirements.txt`, tidak ada API key — waktu setup ~0, dan tidak ada supply-chain risk. Ini keputusan desain yang kuat untuk alat screening.
2. **Kejujuran data.** Tidak pernah membuat candle sintetis. Kalau OHLCV gagal, `math.atr/z_score/entropy` dibiarkan `null` dan confidence turun ke `LOW · LIVE SNAPSHOT`, bukan diisi angka karangan. Ini jarang ada di proyek sejenis.
3. **Kontrak probabilitas eksplisit dan benar.** `p_below + p_inside + p_above = 1` (terminal) dan `p_out_of_range == p_ever_out_of_range` (pernah menyentuh batas). Ada test yang mengunci kontrak ini di dua mesin (bootstrap & Merton). Pemisahan "posisi akhir" vs "pernah jebol" adalah detail yang biasanya salah diimplementasikan.
4. **`p_ever >= p_below + p_above`** dijaga dan ditest — konsistensi matematis antara dua definisi out-of-range.
5. **Degradasi bertingkat yang deterministik.** Cascade 15→5→1 menit, fallback search pool, budget kuota GeckoTerminal 26/menit + cooldown 45 s saat 429.
6. **Ketahanan jaringan.** `fetch_ohlcv()` tidak pernah melempar error, `scan()` menangkap error per baris dan mengumpulkannya ke `funnel.row_error_samples`.
7. **Test harness DOM tanpa browser.** `test_dashboard_ui.js` menstub DOM dan menjalankan skrip dashboard asli terhadap payload API realistis, termasuk kasus `age_days: null`, dan ada test `node --check` untuk mencegah `<script>` rusak mematikan seluruh dashboard. Cerdas dan murah.
8. **Engine yang well-guarded.** `range_engine` membatasi width 1–90% supaya harga bawah tidak negatif (ada regression test khusus memecoin dengan ATR > 100%), `bin_engine` menolak `bin_step_bps <= 0` dan harga ≤ 0.
9. **Dokumentasi jujur.** Bagian "Keterbatasan yang diketahui" menyebut IL hanya proxy, Merton hanya skenario LOW-confidence, belum ada backtest. Ini yang bikin repo ini bisa dipercaya sebagai alat analisa, bukan jualan sinyal.

---

## 3. Temuan — bug fungsional

### 🔴 P0-1 · Review hanya bisa untuk pool Solana, padahal radar lintas chain
`scanner.py:868-870`
```python
def dex_pair(pair_address):
    url = f"{DEX_URL}/latest/dex/pairs/solana/{urllib.parse.quote(...)}"
```
Chain **di-hardcode `solana`**. `scan()` sengaja tidak membatasi chain (README: "semua chain"), jadi baris BSC/Base/Ethereum muncul di radar — tapi begitu diklik REVIEW, DexScreener tidak menemukan pair → `RuntimeError("Pair tidak ditemukan di DexScreener.")` → dashboard menampilkan "Review gagal".

**Dampak:** fitur utama gagal untuk mayoritas chain yang ditampilkan radar.
**Fix:** simpan `chain` di baris scan (sudah ada: `rows[].chain`), teruskan ke `review_pair(pair, chain=...)` → `dex_pair(pair, chain)`.

### 🔴 P0-2 · `fee_apr` pada `review_pair()` dibuang diam-diam
`scanner.py:1480-1482`
```python
def review_pair(pair_address, fee_apr=0, horizon_bars=96, mc_paths=2000):
    return _live_review(pair_address, horizon_bars=horizon_bars, mc_paths=mc_paths)
```
Parameter `fee_apr` tidak pernah dipakai/diteruskan. Siapa pun yang memanggil `review_pair(pair, fee_apr=7058)` (dan itu ada di contoh README `scanner.py`? — tidak, tapi ada di signature) akan mendapat `fee_yield` berdasarkan APR Meteora atau 0, bukan nilai yang dia berikan. Kontrak fungsi bohong.

**Fix:** teruskan `fee_apr` ke `_live_review()` dan pakai sebagai override bila `fetch_meteora_pool()` gagal, atau hapus parameternya.

### 🟠 P1-3 · `paths` (200–5000) diabaikan di jalur historis
`scanner.py:231`
```python
budget = clamp(400_000 // horizon_bars, 300, max(300, int(mc_paths)))
```
Untuk `horizon=96` hasilnya 4166 → di-clamp ke `mc_paths` (2000): **OK**.
Untuk `horizon=192` → 2083 → tetap `mc_paths`.
Tapi `hist_bars` bisa sampai **720 bar** (lihat P1-4) → budget = 555 path, dan kalau `mc_paths=500`, `clamp(555, 300, 500)` = 500 (jalan), sementara `mc_paths=200` → `clamp(555, 300, 300)` = **300** — lebih besar dari yang diminta.
Efeknya: API bilang "paths 200–5000", UI tidak pernah tahu berapa path yang benar-benar dipakai. Payload sudah memuat `paths`, jadi ini lebih ke soal kejujuran kontrak. Sebaiknya clamp tanpa nilai minimum yang menimpa permintaan user.

### 🟠 P1-4 · Horizon "bar" berubah makna di jalur historis
`scanner.py:1128-1133`
```python
hist_bars = min(720, max(24, int(horizon_bars) * 15 // bar_minutes))
hist = _historical_block(candles, bar_minutes, hist_bars, mc_paths, fee_apr)
```
`horizon_bars` dari API diasumsikan **bar 15 menit**, lalu dikonversi ke bar aktual (1m/5m). Konsekuensinya:
- `horizon=96` di pool 15m → 96 bar (24 jam), di pool 1m → 720 bar (cap) = 12 jam, bukan 24 jam. Horizon yang diminta **tidak** sama dengan horizon yang disimulasikan, dan cap 720 memotongnya diam-diam.
- `fee_yield` ikut memakai `horizon_days` hasil konversi ini, jadi fee/IL ratio berubah tergantung aggregate candle yang kebetulan tersedia.

**Fix:** definisikan horizon di API sebagai **menit** (lebih jelas), atau konversi eksplisit dan laporkan `horizon_requested` vs `horizon_used` di payload. UI sudah membaca `mc.horizon_minutes`, jadi paling tidak tampilannya konsisten — tapi angka fee/IL-nya tidak.

### 🟠 P1-5 · `fee_to_il_ratio` bisa `Infinity` → `JSON.parse` di browser meledak
`dlmm_lp_engine.py:203`
```python
ratio = safe_div(fy, abs(il), float("inf"))
```
Bila `il == 0` persis (harga ekspektasi terminal == harga center), `ratio = inf`. Nilai ini diteruskan ke payload di `scanner.py:1266` (`"fee_il_ratio": hist["risk"].fee_to_il_ratio`) lalu di-`json.dumps` oleh `api/index.py`. Python menulis `Infinity`, yang **bukan JSON valid** → `res.json()` di `index.html` melempar `SyntaxError` → seluruh halaman Review gagal.

Saya verifikasi: `json.dumps({"x": float("inf")})` → `{"x": Infinity}`.
**Fix:** ganti `inf` dengan `None`, atau sanitasi payload (`allow_nan=False` + fallback), atau `min(ratio, 1e9)`.

### 🟠 P1-6 · Dua arti "inside" dalam satu payload
- `mc.p_inside` = probabilitas harga **berakhir** di range (`scanner.py:253`, `:820`)
- `mc.p_survive_range` = 1 − probabilitas **pernah** menyentuh batas (`:257`, `:824`)
- `intelligence.gates.inside_probability` dan gate keputusan (`scanner.py:940`) memakai **`p_survive_range`**
- Dashboard (`static/index.html:160`) menampilkan **`p_inside`** untuk kartu "TETAP DI RANGE" dan alasan "Peluang tetap di range"

Jadi user bisa melihat "BERTAHAN 41%" di kartu angka, tapi keputusan menolak karena survival 20% — dua angka bernama sama, beda arti, tanpa label pembeda. Ini sumber kebingungan yang paling mungkin dilaporkan user sebagai bug.
**Fix:** beri nama eksplisit (`p_terminal_inside` vs `p_never_escaped`) dan tampilkan keduanya dengan label berbeda ("akhir di range" vs "tidak pernah jebol").

### 🟡 P2-7 · Merton MC tidak deterministik, bootstrap deterministik
`scanner.py:772` — `rng = random.Random()` tanpa seed, sedangkan `bootstrap_monte_carlo` memakai `seed=7`.
Efek: dua klik REVIEW berurutan pada pool yang sama (tanpa data historis) memberi **angka berbeda** (p_out, P5/P50/P95). Tidak salah secara statistik, tapi bikin user mengira data berubah, mematikan caching, dan menyulitkan audit.
**Fix:** seed turunan dari `(pair, snapshot_timestamp)` supaya reproducible tapi tetap berubah saat data berubah.

### 🟡 P2-8 · Dua mesin risk yang berbeda, salah satunya ditimpa
`dlmm_lp_engine.risk_engine()` menghitung `risk_score` dari `p_out`, `volatility_ratio`, `z_score`, `trend`, `mean_reversion`. Tapi `_live_review` menghitung ulang `risk_score` sendiri (`scanner.py:1162`) dari `p_out`, likuiditas, `h1`, `buy_ratio` — lalu **menimpa** hasil engine di payload (`"risk": {"score": risk_score, ...}`), sementara `il_proxy`/`fee_yield` tetap diambil dari engine.
Akibat: untuk pool yang sama, `hist["risk"].risk_score` ≠ `payload.risk.score`, dan bobot 0.20×vol_ratio / 0.15×z-score / 0.10×trend hilang di jalur A. Repo punya dua definisi "risk score" yang tidak pernah dibandingkan.
**Fix:** pilih satu sumber (engine), atau ekspos dua nama (`risk_score_engine`, `risk_score_live`) dan jelaskan bedanya di README.

### 🟡 P2-9 · Handler API: error client dibalas 502, pesan internal bocor
`api/index.py:27-31` (sama di `web_terminal.py`): `pair` kosong → `raise ValueError("pair wajib diisi")` → ditangkap `except Exception` → **502**. Idealnya 400. Selain itu `str(exc)` mentah ikut dikirim ke client (bisa memuat URL internal/pesan urllib).

### 🟡 P2-10 · Inkonsistensi default & parameter antar dua server
| | `web_terminal.py` | `api/index.py` |
|---|---|---|
| `/api/scan` | `scan(limit=40, meteora)` — hormati `limit`, `meteora` | `scan()` — **abaikan** `limit`/`meteora` |
| health | `/healthz` | `/api/healthz` |
| error code | 502 untuk semua | 502 untuk semua |

Dua salinan logika yang sama, dua perilaku. Gampang di-extract jadi satu `serve.py`/`router.py` yang dipakai keduanya.

---

## 4. Temuan — drift dokumentasi vs kode

| Klaim dokumen | Kenyataan kode |
|---|---|
| README: "Kandidat muda (1–3 hari) diprioritaskan; token tua di-penalti" | ❌ `scan()` **tidak memakai umur sama sekali**. Sort hanya `transactions_1h → volume_1h → liquidity → tx6h → vol6h` (`scanner.py:1446`). `fresh_entry_score()` ada tapi hanya dipakai saat Review, bukan saat ranking radar. Radar akan memunculkan token tua ber-volume besar di puncak. |
| README: "Diurutkan berdasarkan aktivitas" | ✅ benar |
| `FORMULA_ENGINE.md`: "The intelligence layer **now includes** an estimated range survival duration" + contoh `estimated_duration {min_minutes, max_minutes}` | ❌ `engine/time_range_engine.py` **tidak diimpor siapa pun**; payload Review tidak pernah memuat `estimated_duration`. Fitur ini hanya ada di dokumen. |
| README: "Review memuat `bin: null` + `bin_note`" | ✅ benar dan konsisten (bagus) |
| README: "23 test" | ✅ 23 |
| `DLMM_ENGINE.md`: "cocokkan bin math dengan pool target sebelum modal nyata" | ✅ jujur — dan memang belum dilakukan |

`engine/market_data.py` juga dead code, dan isinya **bertentangan** dengan engine: `liquidity_force()` di situ mengembalikan `liquidity × turnover × aktivitas` (angka dolar besar), sedangkan `MathSnapshot.liquidity_force` adalah nilai `[-1, 1]`. Kalau suatu saat ada yang mengimpor modul ini, semantiknya akan menabrak engine. **Hapus** `engine/` atau integrasikan dengan benar.

---

## 5. Temuan — deployment & keamanan

1. **`static/` bukan direktori publik Vercel.** `vercel.json` me-rewrite `/` → `/static/index.html` dan `/:path*` → `/static/:path*`. Vercel hanya menyajikan file statis dari output build (`public/`), bukan sembarang folder sumber; file di `static/` tidak otomatis jadi output. Risiko nyata: dashboard 404 di produksi. Solusi paling aman: pindahkan ke `public/` (atau tambahkan build step yang meng-copy), dan hapus rewrite `/:path*` yang generik (berpotensi memetakan `/static/x` → `/static/static/x`).
2. **Import lintas-folder di fungsi serverless.** `api/index.py` melakukan `from scanner import scan` dari root repo. Bundling `@vercel/python` tidak selalu menyertakan modul di luar folder fungsi → risiko `ModuleNotFoundError` di produksi. Mitigasi: `includeFiles` di `vercel.json`, atau pindahkan `scanner.py`/`dlmm_lp_engine.py` ke dalam `api/`, atau letakkan handler di root.
3. **Timeout Vercel.** `scan()` = 2 feed + hingga 10 batch HTTP (timeout 5 s masing-masing) berjalan paralel; `review` = DexScreener + GeckoTerminal (6 s) + Meteora + simulasi. Di Hobby (10 s) ini rawan. Tidak ada cache sama sekali — setiap load dashboard memukul DexScreener lagi.
4. **Tanpa rate limit / cache publik.** Endpoint publik tanpa auth yang meneruskan ke API pihak ketiga: satu orang bisa menghabiskan kuota GeckoTerminal dan memicu blokir IP. Cache in-memory 30–60 s (`{pair: (ts, payload)}`) sudah cukup untuk dashboard.
5. **`web_terminal.py` default bind `127.0.0.1`** (aman), tapi README menyuruh `--host 0.0.0.0` yang mengekspos API tanpa auth ke LAN. Wajar untuk tool pribadi — cukup diberi catatan.
6. **Tidak ada `.gitignore`** — `__pycache__/` sudah muncul sebagai untracked di `git status`. Juga tidak ada `LICENSE`, `CI workflow`, `__init__.py` di `engine/`.
7. **XSS:** nama/simbol token di-escape lewat `esc()` di hampir semua tempat — bagus. Sisa yang belum di-escape (`intel.reasons`, `intel.warnings`, `decisionText`) semuanya string konstan dari server, jadi belum exploitable; tetap lebih aman kalau semuanya lewat `esc()`.

---

## 6. Temuan — kualitas kode & model

**Kualitas kode**
- `scanner.py` 1.489 baris dengan beberapa baris > 400 karakter (`web_terminal.py` juga sangat padat: 31 baris untuk seluruh server). Fungsional, tapi susah di-review/di-diff.
- Dead/duplikat: `import os` (`scanner.py:8`), `gmgn_rows()` yang selalu `return []` (`:15`), `fetch_search_pairs()` alias, `as_completed`, `Sequence`, `Tuple`, `pct()`.
- Tidak ada test untuk: handler HTTP (`api/index.py`, `web_terminal.py`), gate/funnel `scan()` (hanya cek signature), `fetch_meteora_pool()`, `_live_range()`, `risk_engine` (langsung), `rebalance_engine`. Yaitu ~40% jalur kode, termasuk justru bagian P0-1.
- Logika duplikat: risk score (P2-8), handler API (P2-10), normalisasi row scan vs `rank_pair`.

**Model / metrik**
- `risk_engine` memakai bobot tetap (0.45/0.20/0.15/0.10/0.10) yang **belum pernah divalidasi** — dan README sudah mengakui ini. Tidak ada backtest; itu pekerjaan terbesar sebelum modal nyata.
- `IL proxy` memakai constant-product `2√q/(1+q) − 1`, bukan IL DLMM. Untuk range sempit, IL sebenarnya bisa jauh lebih kecil; artinya **fee/IL ratio cenderung pesimistis**. Layak disebut eksplisit di UI, bukan hanya di README.
- `bin_engine` memakai `range.center_price` sebagai harga di `active_bin`. Kalau active bin dari on-chain tidak berada tepat di center range, semua harga bin bergeser. Karena engine menolak menebak active bin, sebaiknya `--active-price` juga wajib di `dlmm_cli.py`.
- `width` di-clamp sampai 90% → range bisa selebar 190% harga. Valid secara matematis, tapi secara LP praktis tak berguna (fee tersebar terlalu tipis). Pertimbangkan plafon terpisah untuk "range yang bisa dipasang" vs "range teoretis".
- Merton: parameter (`sigma_step` 0.003–0.045, `jump_prob_step` 0–0.035) dikalibrasi dari state snapshot dengan konstanta buatan. Struktur modelnya benar (Poisson + lognormal + kompensator), kalibrasinya yang belum tervalidasi — dan itu sudah dinyatakan sebagai LOW confidence. Konsisten, jangan dipresentasikan lebih tinggi.

---

## 7. Prioritas perbaikan

### Quick wins (< 1 jam total)
1. `dex_pair(pair, chain)` — teruskan `rows[].chain` dari dashboard. **(P0-1)**
2. Teruskan atau hapus `fee_apr` di `review_pair`. **(P0-2)**
3. Sanitasi `Infinity`/`NaN` sebelum `json.dumps` (`allow_nan=False` + `None`). **(P1-5)**
4. Seed Merton MC dari `(pair, timestamp)` untuk reproducibility. **(P2-7)**
5. Hapus `import os`, `gmgn_rows`, `as_completed`, `Sequence`, `Tuple`; tambah `.gitignore` (`__pycache__/`, `*.pyc`). **(kualitas)**
6. Hapus `engine/` (dead code) **atau** wire `estimate_range_duration` ke `_live_review` dan tampilkan di UI. **(drift)**

### Menengah (½–1 hari)
7. Satu modul router bersama untuk `api/index.py` + `web_terminal.py`; 400 vs 502; pesan error generik. **(P2-9/10)**
8. Cache 30–60 s untuk `scan()`/`review()` + batas `limit` konsisten. **(deploy)**
9. Satukan `risk_score` ke satu sumber. **(P2-8)**
10. Perbaiki `vercel.json` (`public/`) dan pastikan import root ter-bundle. **(deploy)**
11. Tambah test: gate/funnel `scan()` dengan discovery di-monkeypatch, handler HTTP (200/400/404), `fetch_meteora_pool()`.

### Besar (yang benar-benar menentukan)
12. **Backtest** bobot `risk_engine`, threshold keputusan (0.35/0.25/0.55/70), dan fee model terhadap OHLCV panjang.
13. **Kalibrasi probabilitas**: bandingkan `p_ever_out_of_range` prediksi vs realisasi (reliability curve). Tanpa ini, semua angka tetap "skenario", bukan probabilitas terkalibrasi.
14. **Active bin & bin step on-chain** (baca Meteora LB pair) supaya bin plan benar-benar bisa dipakai, bukan hanya di CLI dengan input manual.

---

## 8. Kesimpulan

Sebagai **alat screening dan analisa**, repo ini solid: mesin matematiknya rapi, kontrak probabilitasnya benar dan ditest, tidak pernah mengarang data, dan dokumentasinya jujur. Sebagai **produk yang dipakai orang lain**, ada dua penghalang utama: **Review hanya jalan untuk pool Solana** (P0-1) dan **klaim "kandidat muda diprioritaskan" belum ada di kode** — keduanya akan langsung terasa oleh user pertama.

Sebagai **alat untuk modal nyata**, repo ini sendiri sudah menjawab dengan benar: belum layak, karena belum ada backtest dan IL hanya proxy.

Rekomendasi urutan kerja: bereskan P0-1/P0-2 + sanitasi JSON (setengah hari) → satukan handler & cache → baru masuk ke backtest dan kalibrasi. Jangan menambah fitur baru (mis. time-in-range yang masih dead code) sebelum enam temuan P0/P1 selesai.
