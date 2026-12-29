# Pool Intelligence Formula Engine — `POOL-INTEL-5`

Dokumen ini menjelaskan **rumus yang benar-benar ada di kode**, bukan rencana. Setiap bagian
menyebut file/fungsi pelaksananya dan status integrasinya.

Status yang dipakai:

- **WIRED** — dipakai di Review/dashboard.
- **CLI-ONLY** — hanya berjalan lewat `dlmm_cli.py` (butuh input on-chain).
- **REMOVED** — dihapus karena menyesatkan/tidak terpakai.

---

## 1. Alur

```
OHLCV asli (GeckoTerminal) ──► math_engine ──► classify_regime ──► range_engine ──┐
                                    │                                            │
                                    └──► bootstrap_monte_carlo (moving-block) ─────┤
                                                                                 ▼
snapshot DexScreener ──► snapshot_monte_carlo (Merton) ──► risk_score ──► _final_intelligence
                                                                                 ▼
                                                        MASUK / TUNGGU / REBALANCE
```

Dua jalur tidak pernah dicampur: jalur historis memakai range & bootstrap dari candle nyata,
jalur snapshot memakai `_live_range` + Merton. Kalau jalur historis aktif, Merton tetap
dijalankan sebagai pembanding (`monte_carlo_merton`) — bukan sebagai primary.

---

## 2. Math snapshot (`dlmm_lp_engine.math_engine`) — WIRED (Jalur A)

| Komponen | Rumus | Catatan |
|---|---|---|
| `atr` | Wilder ATR(14) dari TR = max(H-L, \|H-C₋₁\|, \|L-C₋₁\|) | period di-clamp ke panjang data |
| `atr_pct` | `atr / price` | bisa > 1 untuk memecoin |
| `volatility` | stdev log-return | — |
| `volatility_ratio` | `σ(30 bar terakhir) / median(σ 30 bar sepanjang history)` | baseline pakai median, bukan mean (tahan outlier) |
| `z_score` | `(ln P − mean(ln P₋)) / stdev(ln P₋)` | 0 bila data < 2 |
| `trend_strength` | `\|Σr\| / √(Σr²)` ∈ [0,1] | efisiensi arah |
| `volume_pressure` | `Σ(rᵢ·vᵢ) / Σ(\|rᵢ\|·vᵢ)` ∈ [−1,1] | volume berbobot arah |
| `entropy` | permutation entropy order 3, dinormalisasi `log₂(3!)` | 0 = deterministik, 1 = acak |
| `liquidity_force` | `1/(1+d_high²) − 1/(1+d_low²)`, `d = jarak harga ke high/low dalam satuan ATR` | > 0 = harga dekat puncak rentang |
| `mean_reversion_force` | `−tanh(z/2) · (1 − trend)` | tarikan ke mean, dilemahkan tren |

Regime (`classify_regime`):

```
EXTREME  : |z| ≥ 2.75 atau vol_ratio ≥ 2.0 atau atr_pct ≥ 12%
TRENDING : trend ≥ 0.62 dan entropy ≤ 0.78
CHOPPY   : trend ≤ 0.32 dan entropy ≥ 0.68
NORMAL   : selain itu
```

---

## 3. Range (`range_engine`) — WIRED (Jalur A)

```
fair   = exp(mean(ln close[-72:]))
mrw    = clamp(|mean_reversion_force|, 0, 0.75)
center = price·(1 − mrw) + fair·mrw
width  = clamp(atr_pct · trend · vol · entropy · mean_reversion, 0.01, 0.90)
skew   = clamp(0.12·(volume_pressure + liquidity_force), ±0.20)
lower  = center·(1 − width·(1 + skew))
upper  = center·(1 + width·(1 − skew))
```

Multiplier:

```
trend      = {CHOPPY: 0.85, NORMAL: 1.00, TRENDING: 1.30, EXTREME: 1.65}
vol        = clamp(0.85 + 0.35·vol_ratio, 0.75, 1.70)
entropy    = 0.80 + 0.65·entropy
mean_rev   = 1 − 0.22·|mean_reversion_force|
```

**Aturan containment (POOL-INTEL-5).** Setelah range dihitung, harga sekarang wajib berada di
`[lower, upper]`. Bila `center` tertarik terlalu jauh ke fair value (harga baru pump/dump),
sisi yang kurang dilebarkan `±width` dari harga sekarang dan `multipliers.containment` diisi
`expanded_lower` / `expanded_upper`. Tanpa aturan ini, range bisa seluruhnya berada di bawah
harga dan semua probabilitas menjadi menyesatkan.

`width_pct` = lebar desain relatif **center**; `width_pct_effective` = `(upper−lower)/(2·price)`,
lebihan yang ditampilkan UI.

---

## 4. Range snapshot (`scanner._live_range`) — WIRED (Jalur B)

```
move    = max(|h1|, |h6|, |h24|, 1%) / 100
width   = clamp(0.018 + 0.22·move, 0.025, 0.55)
direction = clamp((0.45·h1 + 0.30·h6 + 0.25·h24)/100, ±0.8)
center  = price·(1 − 0.03·direction)
lower   = center·(1 − width·(1 + max(direction,0)·0.20))
upper   = center·(1 + width·(1 − max(−direction,0)·0.20))
```

Sama seperti jalur A: bila harga berada di luar batas hasil hitung, batas dilebarkan agar range
selalu memuat harga. ATR/z-score/entropy tetap `null` di jalur ini — tidak pernah diisi angka palsu.

---

## 5. Bin (`bin_engine`) — CLI-ONLY

```
step       = ln(1 + bin_step_bps/10 000)
lower_bin  = active_bin + floor(ln(lower/active_price)/step)
upper_bin  = active_bin + ceil (ln(upper/active_price)/step)
price(bin) = active_price · (1 + bin_step_bps/10 000)^(bin − active_bin)
```

`active_price` = harga pasar di active bin (on-chain, `--active-price`). Bila tidak diberikan,
center range dipakai sebagai perkiraan dan itu dicatat. **Active bin tidak pernah ditebak dari harga** —
Review tetap mengirim `bin: null` + `bin_note` sampai pembacaan on-chain tersedia.

---

## 6. Monte Carlo

### 6a. Moving-block bootstrap (`bootstrap_monte_carlo`) — WIRED (Jalur A)

```
block = round(√n)                      # n = jumlah log-return historis
untuk setiap path:
    p = close terakhir
    ulangi sampai horizon:
        start = random(0, n−1)
        ambil log-return berurutan start..start+block−1 (wrap), kalikan ke p
        catat bar pertama saat p < lower atau p > upper
```

Alasan pindah dari i.i.d. per-bar: return pasar punya tren dan klaster volatilitas; sampling
tunggal menghapus autokorelasi dan **meremehkan** peluang range jebol. Blok berurutan mempertahankan
struktur jangka pendek itu.

### 6b. Merton jump-diffusion (`snapshot_monte_carlo`) — WIRED (Jalur B)

```
dS/S = (μ − λκ)dt + σdW + (Y−1)dN ,  Y = exp(N(μ_J, σ_J²)) ,  κ = E[Y−1]
dt   = 15 menit dalam tahun
```

Parameter (`σ_step`, `μ_step`, `jump_prob_step`, `μ_J`, `σ_J`) dikalibrasi dari state live
(momentum, buy ratio, turnover, akselerasi volume, likuiditas tipis). Poisson sampling eksak.
**Seed diturunkan dari snapshot** (harga, volume, likuiditas, tx, m5, h1) sehingga Review yang sama
memberi angka yang sama — dulu `random.Random()` tanpa seed membuat dua klik berurutan berbeda.

### 6c. Kontrak probabilitas — WIRED

- `p_below + p_inside + p_above = 1` (posisi harga **terminal**).
- `p_out_of_range = p_ever_out_of_range` = peluang **pernah** menyentuh batas. Dipakai risk/rebalance/keputusan.
- Jangan menjumlahkan `p_out_of_range` dengan below/inside/above.
- Dua angka "inside" yang berbeda:
  - `p_inside` (`p_inside_definition: "terminal…"`) → dipakai kartu probabilitas UI.
  - `p_survive_range` → dipakai gate keputusan (`gates.inside_probability`).
- `mean_first_escape_bars` dan `median_first_escape_bars` mengukur waktu sentuh pertama (bar).

---

## 7. Time-in-range — WIRED (menggantikan `time_range_engine`)

`engine/time_range_engine.py` (heuristik `5 + stability·20 − |pressure|·8` menit) sudah **dihapus**:
angkanya tidak punya dasar statistik dan tidak pernah dipakai. Penggantinya memakai Monte Carlo
yang sama:

```
expected_escape_minutes = mean_first_escape_bars   × bar_minutes
median_escape_minutes   = median_first_escape_bars × bar_minutes
p_survive_full_horizon  = p_survive_range
status = stabil (≥0.65) / waspada (≥0.40) / rapuh
```

`bar_minutes` dibawa di payload, jadi menitnya benar untuk candle 1m/5m/15m. Ini estimasi
probabilistik, bukan jaminan holding time.

---

## 8. Risk (`risk_score` / `risk_engine`) — WIRED

Satu fungsi untuk kedua jalur:

```
risk = 100 · Σ(wᵢ·komponenᵢ) / Σwᵢ
komponen dan bobot:
  p_ever_out_of_range        0.45   (selalu ada)
  1 − kualitas likuiditas    0.20   (jalur historique & snapshot)
  tekanan arah               0.18   (jalur A: trend/volume/mr; jalur B: |h1|,|h6|,|h24|, buy ratio)
  (vol_ratio − 1)/1.5        0.12   (hanya Jalur A)
  |z_score|/3                0.10   (hanya Jalur A)
```

Semua komponen di-clamp 0–1, bobot dinormalisasi terhadap komponen yang tersedia, sehingga skor
selalu 0–100 dan tidak ada satu istilah yang mendominasi tanpa batas. `risk.score_basis`
melaporkan komponen yang dipakai. Bucket risiko: `<35` rendah, `35–60` perlu pantau, `≥60` tinggi.

---

## 9. Fee & IL (`fee_metrics`) — WIRED

```
q        = expected_terminal_price / center
IL       = 2√q/(1+q) − 1                     # proxy constant-product, bukan IL DLMM
fee_yield = (fee_apr / 100) · (horizon_days / 365)
ratio    = fee_yield / |IL|                  # None bila IL = 0
```

- `fee_apr` **selalu persen** (Meteora datapi atau `?fee_apr=`), `fee_yield` **selalu fraksi**.
- `ratio` tidak pernah `Infinity`; seluruh payload melewati `json_safe()` sebelum di-encode.
- IL masih benchmark constant-product: untuk range sempit, IL DLMM sebenarnya lebih kecil,
  jadi rasio fee/IL cenderung **pesimistis**.

---

## 10. Keputusan (`_final_intelligence`) — WIRED

```
final_score = 0.28·lp_score + 0.20·fee_potential + 0.18·range_quality
            + 0.18·(100·p_survive_range) + 0.16·directional_safety
```

Gate keras (langsung TUNGGU): `lp_score < 50`, `p_ever_out_of_range ≥ 0.35`,
`p_survive_range < 0.55`, `directional_safety < 40`.

```
REBALANCE : p_out ≥ 0.30 atau risk ≥ 60 — hanya bila position_active = true
MASUK     : final_score ≥ 70, p_out < 0.25, survive ≥ 0.55
TUNGGU    : selain itu
```

Tanpa `position_active`, kondisi REBALANCE dilaporkan sebagai TUNGGU: sistem tidak menebak posisi user.

---

## 11. Horizon — WIRED

Kontrak API: `horizon` = jumlah **bar 15 menit**. Konversi:

```
requested_minutes = horizon × 15
bars_dipakai       = clamp(round(requested_minutes / bar_minutes_candle), 24, 720)
used_minutes       = bars_dipakai × bar_minutes_candle
```

Payload `horizon` memuat `requested_minutes`, `used_minutes`, `bar_minutes`, `bars_used`,
`paths_requested`, `paths_used`, `capped` — tidak ada lagi konversi yang diam-diam.

---

## 12. Yang dihapus / tidak dipakai

| Item | Alasan |
|---|---|
| `engine/time_range_engine.py` | heuristik tanpa dasar, tidak pernah dipanggil → diganti `time_in_range` dari Monte Carlo |
| `engine/market_data.py` | dead code; `liquidity_force()`-nya (skala dolar) bertabrakan dengan `MathSnapshot.liquidity_force` (skala −1..1) |
| `gmgn_rows()` | selalu `return []` |
| `pct`, `as_completed`, `Sequence`, `Tuple`, `import os` | impor/helper tak terpakai |
