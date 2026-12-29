# Meteora DLMM LP Engine — catatan teknis (`POOL-INTEL-5`)

Pipeline: OHLCV → math → regime → adaptive range → bin → liquidity → Monte Carlo → risk → rebalance.

## Rumus inti

```
Range Width = ATR% × Trend × Volatility × Entropy × Mean-Reversion multiplier
center      = price·(1−mrw) + fair_value·mrw
lower/upper = center ± width·(1 ∓ skew)
```

Dua aturan yang wajib dijaga (lihat `dlmm_lp_engine.range_engine`):

1. `width` di-clamp 1–90% dan `lower > 0` — ATR% memecoin bisa > 100%.
2. **Range harus memuat harga sekarang.** Bila center tertarik ke fair value sampai harga keluar
   dari `[lower, upper]`, sisi itu dilebarkan dan `multipliers.containment` menandainya.

## Bin mapping

```
step      = ln(1 + bin_step_bps / 10 000)
bin       = active_bin + round(ln(harga_target / active_price) / step)
harga bin = active_price · (1 + bin_step_bps/10 000)^(bin − active_bin)
```

- `active_bin` **tidak boleh** ditebak dari harga.
- `active_price` (harga pasar di active bin) sebaiknya ikut diberikan; tanpa itu center range
  dipakai sebagai perkiraan dan harga-harga bin bergeser sesuai selisih center vs harga nyata.
- Review tidak menghitung bin plan (`bin: null` + `bin_note`); pakai `dlmm_cli.py`
  dengan `--active-bin` (dan `--active-price`) bila data on-chain sudah ada.

## Monte Carlo

- Jalur A: moving-block bootstrap atas log-return asli (blok ~√n) — menjaga tren & klaster volatilitas.
- Jalur B: Merton jump-diffusion dengan parameter dikalibrasi dari snapshot, seed deterministik.
- Kontrak: `p_below + p_inside + p_above = 1` (terminal); `p_out_of_range = p_ever_out_of_range`
  dipakai risk/rebalance/keputusan. `p_survive_range` berbeda dari `p_inside`.

## Fee & IL

```
IL        = 2√q/(1+q) − 1,  q = expected_terminal / center
fee_yield = (fee_apr/100) · hari/365          # fee_apr persen, fee_yield fraksi
ratio     = fee_yield / |IL|                  # None bila IL = 0
```

IL adalah **proxy constant-product**, bukan IL DLMM on-chain. Token A/B weights pada distribusi
likuiditas adalah bobot inventory-side ter-normalisasi, bukan jumlah liquidity on-chain. Untuk range
sempit, IL sebenarnya lebih kecil → rasio fee/IL cenderung pesimistis.

## Sebelum modal nyata

Kode belum layak dipakai untuk modal tanpa:

1. **Backtest** bobot `risk_score`, threshold keputusan (`p_out ≥ 0.30`, `survive ≥ 0.55`,
   `final_score ≥ 70`), dan fee model terhadap data historis panjang.
2. **Kalibrasi probabilitas**: bandingkan `p_ever_out_of_range` prediksi vs realisasi.
3. **Bin math on-chain**: cocokkan `bin_engine` dengan pool Meteora target (active bin + active price).
4. **Validasi fee model**: bandingkan `fee_yield` horizon dengan fee aktual posisi.
