#!/usr/bin/env python3
"""
Does a calendar-aware hook actually drive the fee, or would any pool with a
stock-tracking token show the same pattern regardless of the hook?

Design: run the identical measurement on a treatment pool (hook should matter
— both assets track real markets that close weekends) and a control pool
(hook attached, but the pair shares no real-world market signal — e.g. a meme
token paired with a stock token). If both show the same open-bell spike and
skew drawdown, the calendar isn't the driver. If only the treatment pool does,
it is.

Per pool, per specified "market open" timestamp, four numbers:
  1. fee_open_bps   — the fee actually charged on the first swap at/after open
  2. fee_quiet_bps  — median fee on swaps far from any open (the baseline)
  3. price_gap_bps  — that first swap's own price impact (pre- vs post-trade)
  4. skew_before / skew_after — LP inventory skew right before and after it
     (reuses src/lp_inventory_replay.py — the identical replay used for the
     Oscillon LP-inventory work, not a different method)

Before trusting any of the above: verify_dynamic_fee_hook() (src/v4_hook_flags.py)
checks, from the pool's own Initialize event, whether the attached hook can
even control the fee at all — a label ("Fables stock hook") is a claim; the
on-chain hook address and the pool's fee-tier sentinel are facts.

Everything here is parameterized by pool id / chain / timestamps so the exact
same run is reproducible by a stranger — same window, same block range, same
event decoding.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.fetch_v4_lp_state import Dune, MODIFY_SQL  # noqa: E402
from src.lp_inventory_replay import replay  # noqa: E402
from src.v4_hook_flags import verify_dynamic_fee_hook  # noqa: E402

OUT_DIR = ROOT / "fables-stock-hook"
DATA_DIR = ROOT / "data" / "fables_stock_hook"

SWAP_WITH_FEE_SQL = """
SELECT evt_block_time AS ts, evt_block_number AS blk, evt_index AS idx,
       amount0, amount1, sqrtPriceX96, tick, liquidity, fee
FROM uniswap_v4_{chain}.PoolManager_evt_Swap
WHERE id = {pool_id}
AND evt_block_time >= TIMESTAMP '{start}' AND evt_block_time < TIMESTAMP '{end}'
ORDER BY evt_block_number, evt_index
"""

INIT_SQL = """
SELECT evt_block_time AS ts, currency0, currency1, fee, hooks, tickSpacing, sqrtPriceX96, tick
FROM uniswap_v4_{chain}.PoolManager_evt_Initialize
WHERE id = {pool_id}
"""


def fetch_pool(dune: Dune, pool_id: str, chain: str, start: str, end: str) -> dict:
    init_rows = dune.rows(INIT_SQL.format(chain=chain, pool_id=pool_id))
    if not init_rows:
        raise SystemExit(f"No Initialize event for pool {pool_id} on chain {chain} — wrong id or wrong chain?")
    init = init_rows[0]

    swaps = pd.DataFrame(dune.rows(SWAP_WITH_FEE_SQL.format(chain=chain, pool_id=pool_id, start=start, end=end)))
    mods = pd.DataFrame(dune.rows(MODIFY_SQL.format(chain=chain, pool_id=pool_id, start=start, end=end)))
    for df in (swaps, mods):
        if len(df):
            df["blk"] = df["blk"].astype(int)
            df["idx"] = df["idx"].astype(int)
    if len(swaps):
        swaps["tick"] = swaps["tick"].astype(int)
    return {"init": init, "swaps": swaps, "mods": mods}


def decimals_guess(symbol_hint: str | None) -> int:
    # Caller should pass real decimals read on-chain; 18 is the common default
    # for non-USDC/USDT ERC20s and is only used if the caller didn't supply one.
    return 18


def measure_pool(pool: dict, label: str, market_opens: list[str], decimals0: int, decimals1: int,
                  quiet_hours_buffer_h: float) -> dict:
    swaps, mods, init = pool["swaps"], pool["mods"], pool["init"]
    hook_check = verify_dynamic_fee_hook(init["hooks"], int(init["fee"]))

    out = {"label": label, "pool_id": None, "hook_check": hook_check, "n_swaps": len(swaps),
           "n_modify_events": len(mods), "per_open": [], "fee_quiet_bps": None}
    if not len(swaps):
        out["error"] = "no swaps fetched for this pool/window"
        return out

    swaps = swaps.sort_values(["blk", "idx"]).reset_index(drop=True)
    ts = pd.to_datetime(swaps["ts"].astype(str).str.replace(" UTC", "", regex=False), utc=True)
    fee_bps = swaps["fee"].astype(float) / 100.0  # v4 fee is in pips (1 bps = 100 pips)

    opens = [pd.Timestamp(o, tz="UTC") for o in market_opens]
    near_open = pd.Series(False, index=swaps.index)
    buf = pd.Timedelta(hours=quiet_hours_buffer_h)
    for o in opens:
        near_open |= (ts - o).abs() <= buf
    quiet = fee_bps[~near_open]
    out["fee_quiet_bps"] = {"median": float(quiet.median()) if len(quiet) else None,
                            "n_swaps": int((~near_open).sum())}

    res = replay(swaps, mods, int(init["sqrtPriceX96"]), decimals0, decimals1)
    f = res.frame
    out["liquidity_match_rate"] = res.liquidity_match_rate
    out["n_positions"] = res.n_positions

    for o in opens:
        after = ts >= o
        if not after.any():
            out["per_open"].append({"market_open": str(o), "error": "no swap at/after this timestamp in fetched window"})
            continue
        i = int(np.argmax(after.to_numpy()))
        row_f, row_s = f.iloc[i], swaps.iloc[i]
        sqrt_pre = int(f.iloc[i - 1]["liq_event"]) if i > 0 else None  # placeholder guard, not used
        price_pre = (int(swaps.iloc[i - 1]["sqrtPriceX96"]) / 2**96) ** 2 if i > 0 else None
        price_post = (int(row_s["sqrtPriceX96"]) / 2**96) ** 2
        price_gap_bps = None if price_pre is None or price_pre == 0 else (price_post / price_pre - 1) * 10_000
        tvl_pre = row_f["v0_pre"] + row_f["v1_pre"]
        tvl_post = row_f["v0_post"] + row_f["v1_post"]
        out["per_open"].append({
            "market_open": str(o),
            "swap_ts": str(row_f["ts"]),
            "swaps_since_open": int(after.sum()),
            "fee_open_bps": float(row_s["fee"]) / 100.0,
            "price_gap_bps_this_swap": price_gap_bps,
            "skew_before": float(row_f["v0_pre"] / tvl_pre - 0.5) if tvl_pre > 0 else None,
            "skew_after": float(row_f["v0_post"] / tvl_post - 0.5) if tvl_post > 0 else None,
            "tvl_before_usd": float(tvl_pre),
        })
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="JSON file: see --write-example-config")
    ap.add_argument("--write-example-config", metavar="PATH", help="Write a template config and exit")
    args, _ = ap.parse_known_args()

    if args.write_example_config:
        example = {
            "chain": "ethereum",
            "start": "2026-09-01",
            "end": "2026-10-08",
            "quiet_hours_buffer_h": 2,
            "market_opens": [
                "2026-09-07T13:30:00Z",
                "2026-09-14T13:30:00Z",
                "2026-09-21T13:30:00Z",
                "2026-09-28T13:30:00Z"
            ],
            "pools": [
                {"label": "SPY/USDG (treatment)", "pool_id": "0x...", "role": "treatment",
                 "decimals0": 18, "decimals1": 18},
                {"label": "NVDA/USDG (treatment)", "pool_id": "0x...", "role": "treatment",
                 "decimals0": 18, "decimals1": 18},
                {"label": "INU/AAPL (control)", "pool_id": "0x...", "role": "control",
                 "decimals0": 18, "decimals1": 18}
            ]
        }
        Path(args.write_example_config).write_text(json.dumps(example, indent=2))
        print(f"Wrote {args.write_example_config} — fill in real pool_id values, then run with --config")
        return

    ap.add_argument("--dune-api-key", default="")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text())

    import os
    key = args.dune_api_key or os.environ.get("DUNE_API_KEY", "")
    if not key:
        raise SystemExit("Set DUNE_API_KEY in env/.env")
    dune = Dune(key)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    results = {"config": cfg, "pools": []}
    for p in cfg["pools"]:
        print(f"Fetching {p['label']} ({p['pool_id']}) on {cfg['chain']} ...", flush=True)
        pool = fetch_pool(dune, p["pool_id"], cfg["chain"], cfg["start"], cfg["end"])
        (DATA_DIR / f"{p['label'].split()[0].replace('/', '_')}_init.json").write_text(
            json.dumps(pool["init"], indent=2, default=str)
        )
        pool["swaps"].to_csv(DATA_DIR / f"{p['label'].split()[0].replace('/', '_')}_swaps.csv.gz", index=False, compression="gzip")
        pool["mods"].to_csv(DATA_DIR / f"{p['label'].split()[0].replace('/', '_')}_modify.csv.gz", index=False, compression="gzip")
        m = measure_pool(pool, p["label"], cfg["market_opens"], p.get("decimals0", 18), p.get("decimals1", 18),
                         cfg.get("quiet_hours_buffer_h", 2))
        m["pool_id"] = p["pool_id"]
        m["role"] = p.get("role", "unspecified")
        results["pools"].append(m)

        hc = m["hook_check"]
        print(f"  hook {hc['hook_address']}: before_swap={hc['hook_has_before_swap']} "
              f"dynamic_fee_flag={hc['pool_fee_is_dynamic_flag']} "
              f"-> fee_can_actually_be_hook_controlled={hc['fee_can_actually_be_hook_controlled']}")
        if not hc["fee_can_actually_be_hook_controlled"]:
            print("  ** WARNING: this pool's fee cannot be hook-controlled — any 'open-bell fee spike' "
                  "here would have to come from something other than the calendar hook. **")

    (OUT_DIR / "results.json").write_text(json.dumps(results, indent=2, default=float))

    print("\n=== Treatment vs. control comparison ===")
    rows = []
    for m in results["pools"]:
        if m.get("error") or not m["per_open"]:
            continue
        opens = [o for o in m["per_open"] if "error" not in o]
        if not opens:
            continue
        rows.append({
            "label": m["label"], "role": m["role"],
            "fee_open_bps_mean": np.mean([o["fee_open_bps"] for o in opens]),
            "fee_quiet_bps": m["fee_quiet_bps"]["median"],
            "price_gap_bps_mean": np.nanmean([o["price_gap_bps_this_swap"] for o in opens if o["price_gap_bps_this_swap"] is not None]),
            "skew_drawdown_mean": np.mean([abs(o["skew_after"]) - abs(o["skew_before"]) for o in opens
                                          if o["skew_before"] is not None and o["skew_after"] is not None]),
        })
    if rows:
        df = pd.DataFrame(rows)
        print(df.to_string(index=False))
        df.to_csv(OUT_DIR / "comparison.csv", index=False)
    print(f"\nFull detail: {OUT_DIR / 'results.json'}")


if __name__ == "__main__":
    main()
