"""CLI engine DLMM penuh: candle JSON -> math -> range -> bin -> MC -> risk."""
import argparse
import json

from dlmm_lp_engine import Candle, Distribution, PoolConfig, analyze, format_report

parser = argparse.ArgumentParser(description="Meteora DLMM LP engine (stdlib only)")
parser.add_argument("json", help="file candle JSON (minimal 30 candle)")
parser.add_argument("--active-bin", type=int, required=True,
                    help="active bin pool dari on-chain (jangan ditebak dari harga)")
parser.add_argument("--bin-step-bps", type=float, required=True,
                    help="bin step pool, mis. 200 = 2%% per bin")
parser.add_argument("--active-price", type=float, default=None,
                    help="harga pasar di active bin (on-chain); default = center range")
parser.add_argument("--fee-apr", type=float, default=0,
                    help="fee APR pool dalam PERSEN (mis. 7058), bukan fraksi")
parser.add_argument("--horizon", type=int, default=24)
parser.add_argument("--paths", type=int, default=2000)
parser.add_argument("--distribution", choices=[x.value for x in Distribution])
parser.add_argument("--bar-minutes", type=int, default=15,
                    help="interval 1 candle dalam menit (default 15)")
args = parser.parse_args()

with open(args.json, encoding="utf-8") as fh:
    rows = json.load(fh)
candles = [Candle(**row) for row in rows]

position = analyze(
    candles,
    PoolConfig(args.active_bin, args.bin_step_bps, active_price=args.active_price),
    args.fee_apr,
    args.horizon,
    args.paths,
    Distribution(args.distribution) if args.distribution else None,
    bar_minutes=args.bar_minutes,
)
print(format_report(position))
print(json.dumps(position.to_dict(), indent=2, allow_nan=False))
