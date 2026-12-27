"""
retro_score.py — Design C Step 3: Forward returns + IC analysis.

Reads the 16 scored cohort files (retro/scored_*.jsonl) and:

  Phase D — Forward Price Cache
    For each ticker, downloads full price history once and extracts the
    closing price at approximately T+252 trading days after each cohort date.
    Saves to retro/forward_price_cache.csv (resumable).

    Survivorship note: tickers delisted between cohort date and T+252 will
    have no forward price. These are EXCLUDED from analysis — this creates
    an UPWARD bias on mean returns (biases favour the signal).

  Phase E — Analysis + Report
    Joins scored records with forward returns, then computes:
      1. Spearman IC per cohort (upside_pct → 12M return)
      2. Rating bucket spread (mean return per rating level, pooled)
      3. Full disconfirmation report

DISCONFIRMATION RULE (non-negotiable):
  Both survivorship bias and restatement bias FAVOUR the signal.
  Positive IC → INCONCLUSIVE (biases may explain the result)
  Negative IC → TRUSTWORTHY (genuine finding that engine adds no edge)
  Mean IC ≈ 0 → engine adds no detectable edge

Usage:
  python -m backtest.retro_score                # full run
  python -m backtest.retro_score --skip-fwd     # reuse forward_price_cache.csv
"""

import sys, os, json, time, math, argparse
from datetime import date, timedelta
from pathlib import Path
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'repo'))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'repo', '.env'))

import yfinance as yf
import pandas as pd

RETRO_DIR = Path(__file__).parent / "retro"

COHORT_DATES: list[str] = [
    "2021-12-31",
    "2022-03-31", "2022-06-30", "2022-09-30", "2022-12-31",
    "2023-03-31", "2023-06-30", "2023-09-30", "2023-12-31",
    "2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31",
    "2025-03-31", "2025-06-30", "2025-09-30",
]

RATING_ORDER = [
    "Undervalued", "Slightly Undervalued", "Fairly Valued",
    "Slightly Overvalued", "Overvalued",
]

TRADING_DAYS_12M = 252
SLEEP_BETWEEN    = 0.4   # yfinance courtesy delay


# ── Helpers ───────────────────────────────────────────────────────────────────

def eligible_cohorts() -> list[str]:
    """Cohort dates where T+252 trading days ≈ T+12M has already passed."""
    today = date.today()
    return [
        cd for cd in COHORT_DATES
        if date.fromisoformat(cd) + timedelta(days=370) <= today
    ]


def load_scored_cohort(cohort_date: str) -> list[dict]:
    """Load rated records for one cohort (upside_pct must be present)."""
    p = RETRO_DIR / f"scored_{cohort_date}.jsonl"
    records = []
    with open(p, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
                if r.get("upside_pct") is not None and r.get("hist_price"):
                    records.append(r)
            except json.JSONDecodeError:
                pass
    return records


def spearman_ic(x: list[float], y: list[float]) -> tuple[float | None, float | None]:
    """
    Spearman rank IC between x and y.
    Returns (ic, t_stat). t_stat > 1.96 ≈ p < 0.05 for large n.
    """
    n = len(x)
    if n < 10:
        return None, None

    def rank_avg(arr: list[float]) -> list[float]:
        sorted_idx = sorted(range(n), key=lambda i: arr[i])
        ranks = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j < n - 1 and arr[sorted_idx[j + 1]] == arr[sorted_idx[j]]:
                j += 1
            avg = (i + j) / 2.0 + 1.0
            for k in range(i, j + 1):
                ranks[sorted_idx[k]] = avg
            i = j + 1
        return ranks

    rx = rank_avg(x)
    ry = rank_avg(y)
    mx = sum(rx) / n
    my = sum(ry) / n
    num  = sum((rx[i] - mx) * (ry[i] - my) for i in range(n))
    denx = sum((rx[i] - mx) ** 2 for i in range(n))
    deny = sum((ry[i] - my) ** 2 for i in range(n))
    den  = (denx * deny) ** 0.5
    if den < 1e-10:
        return 0.0, 0.0
    ic     = num / den
    t_stat = ic * math.sqrt((n - 2) / max(1.0 - ic ** 2, 1e-10))
    return round(ic, 4), round(t_stat, 3)


# ── Phase D: Forward Price Cache ──────────────────────────────────────────────

def build_forward_price_cache(
    eligible: list[str],
    fwd_cache_path: Path,
) -> pd.DataFrame:
    # Collect all (ticker, cohort_date) pairs from scored files
    all_pairs: set[tuple[str, str]] = set()
    ticker_to_cohorts: dict[str, list[str]] = defaultdict(list)
    for cd in eligible:
        for rec in load_scored_cohort(cd):
            ticker = rec["ticker"]
            all_pairs.add((ticker, cd))
            ticker_to_cohorts[ticker].append(cd)

    # Load already-cached pairs
    done: set[tuple[str, str]] = set()
    if fwd_cache_path.exists():
        df_existing = pd.read_csv(fwd_cache_path, dtype={"ticker": str, "cohort_date": str})
        for _, row in df_existing.iterrows():
            done.add((str(row["ticker"]), str(row["cohort_date"])))

    remaining_tickers = sorted({t for t, cd in all_pairs if (t, cd) not in done})

    print(f"\nPHASE D  Forward Price Cache")
    print(f"  Eligible cohorts : {len(eligible)}  ({eligible[0]} → {eligible[-1]})")
    print(f"  Total pairs      : {len(all_pairs)}")
    print(f"  Already cached   : {len(done)}")
    print(f"  Tickers to fetch : {len(remaining_tickers)}")

    if not remaining_tickers:
        print("  All pairs cached — skipping.")
        return pd.read_csv(fwd_cache_path, dtype={"ticker": str, "cohort_date": str})

    earliest = date.fromisoformat(min(eligible))
    end_date = date.today() + timedelta(days=1)
    new_rows: list[dict] = []

    for i, ticker in enumerate(remaining_tickers, 1):
        cohorts = [cd for cd in ticker_to_cohorts[ticker] if (ticker, cd) not in done]
        print(f"  [{i:>3}/{len(remaining_tickers)}]  {ticker:<8}", end="  ", flush=True)

        try:
            hist = yf.download(
                ticker,
                start=earliest.isoformat(),
                end=end_date.isoformat(),
                progress=False,
                auto_adjust=True,
            )

            if hist.empty:
                print("NO DATA")
                for cd in cohorts:
                    new_rows.append({"ticker": ticker, "cohort_date": cd,
                                     "hist_price_d0": None, "forward_price": None,
                                     "forward_return_12m": None, "trading_days_avail": 0})
                time.sleep(SLEEP_BETWEEN)
                continue

            close = hist["Close"]
            if isinstance(close, pd.DataFrame):
                close = close.iloc[:, 0]
            close = close.dropna()

            # Normalise index to date objects
            try:
                idx_dates = list(close.index.normalize().date)
            except Exception:
                idx_dates = [d.date() if hasattr(d, "date") else d for d in close.index]

            n_found = 0
            for cd in cohorts:
                cd_dt = date.fromisoformat(cd)

                # Day-0 price: last available on or before cohort_date
                d0_mask = [d <= cd_dt for d in idx_dates]
                d0_close = close[d0_mask]
                p0 = round(float(d0_close.iloc[-1]), 4) if not d0_close.empty else None

                # Forward price: 252nd trading day AFTER cohort_date
                fwd_mask  = [d > cd_dt for d in idx_dates]
                fwd_close = close[fwd_mask]
                n_avail   = len(fwd_close)

                if n_avail == 0:
                    new_rows.append({"ticker": ticker, "cohort_date": cd,
                                     "hist_price_d0": p0, "forward_price": None,
                                     "forward_return_12m": None, "trading_days_avail": 0})
                    continue

                # Use trading day 252 (index 251), or last available if short
                take_idx  = min(TRADING_DAYS_12M - 1, n_avail - 1)
                fwd_price = round(float(fwd_close.iloc[take_idx]), 4)
                fwd_ret   = round((fwd_price - p0) / p0, 4) if (p0 and p0 > 0) else None

                new_rows.append({
                    "ticker":             ticker,
                    "cohort_date":        cd,
                    "hist_price_d0":      p0,
                    "forward_price":      fwd_price,
                    "forward_return_12m": fwd_ret,
                    "trading_days_avail": n_avail,
                })
                if fwd_ret is not None:
                    n_found += 1

            print(f"{n_found}/{len(cohorts)} returns computed  (avail={n_avail} td)")

        except Exception as e:
            print(f"ERROR: {e}")
            for cd in cohorts:
                new_rows.append({"ticker": ticker, "cohort_date": cd,
                                 "hist_price_d0": None, "forward_price": None,
                                 "forward_return_12m": None, "trading_days_avail": 0})

        time.sleep(SLEEP_BETWEEN)

    new_df = pd.DataFrame(new_rows)
    if fwd_cache_path.exists():
        new_df.to_csv(fwd_cache_path, mode="a", header=False, index=False)
    else:
        new_df.to_csv(fwd_cache_path, index=False)

    return pd.read_csv(fwd_cache_path, dtype={"ticker": str, "cohort_date": str})


# ── Phase E: Analysis ─────────────────────────────────────────────────────────

def analyse(
    eligible: list[str],
    fwd_df: pd.DataFrame,
) -> tuple[list[dict], list[dict]]:
    """Join scored records + forward returns; compute IC per cohort."""

    # Index forward returns: (ticker, cohort_date) → float
    fwd_idx: dict[tuple[str, str], float] = {}
    for _, row in fwd_df.iterrows():
        val = row.get("forward_return_12m")
        if val not in (None, "", "nan", "None"):
            try:
                fwd_idx[(str(row["ticker"]), str(row["cohort_date"]))] = float(val)
            except (ValueError, TypeError):
                pass

    ic_rows: list[dict]  = []
    all_joined: list[dict] = []

    for cd in eligible:
        scored = load_scored_cohort(cd)

        paired = []
        n_missing_fwd = 0
        for rec in scored:
            fwd_ret = fwd_idx.get((rec["ticker"], cd))
            if fwd_ret is None:
                n_missing_fwd += 1
                continue
            paired.append({**rec, "forward_return_12m": fwd_ret})
            all_joined.append({**rec, "forward_return_12m": fwd_ret, "cohort_date_used": cd})

        if len(paired) < 10:
            ic_rows.append({
                "cohort_date": cd, "n": len(paired),
                "ic": None, "t_stat": None, "n_missing_fwd": n_missing_fwd,
            })
            continue

        upside_vals = [r["upside_pct"] for r in paired]
        ret_vals    = [r["forward_return_12m"] for r in paired]
        ic, t_stat  = spearman_ic(upside_vals, ret_vals)

        ic_rows.append({
            "cohort_date": cd, "n": len(paired), "ic": ic,
            "t_stat": t_stat, "n_missing_fwd": n_missing_fwd,
        })

    return ic_rows, all_joined


def print_report(ic_rows: list[dict], all_joined: list[dict]) -> None:
    """Print the full disconfirmation report to stdout."""

    print("\n" + "=" * 70)
    print("DESIGN C — RETROSPECTIVE ANALYSIS REPORT")
    print("=" * 70)
    print()
    print("  DISCONFIRMATION FRAMING")
    print("  " + "─" * 65)
    print("  Fundamental data (fair values, sector) = current restated FMP.")
    print("  Universe = Wikipedia survivorship-biased S&P 500 walk-back.")
    print("  Both biases FAVOUR the signal.")
    print()
    print("  Positive IC → INCONCLUSIVE (bias may explain the result)")
    print("  Negative IC → TRUSTWORTHY  (genuine: engine adds no edge)")
    print("  Mean IC ≈ 0 → engine adds no detectable edge")
    print()

    # ── IC table ──────────────────────────────────────────────────────────────
    print("  SPEARMAN IC — upside_pct → 12M forward return")
    print("  Signal tier: HALF-CLEAN (historical price / current fair value)")
    print()
    print(f"  {'Cohort':<14} {'N':>5} {'IC':>7} {'t-stat':>8}  Sig")
    print(f"  {'-'*14} {'-'*5} {'-'*7} {'-'*8}  ---")

    valid_ics = [r["ic"] for r in ic_rows if r["ic"] is not None]

    for row in ic_rows:
        cd, n, ic, t, nmiss = (
            row["cohort_date"], row["n"], row["ic"],
            row["t_stat"], row["n_missing_fwd"],
        )
        if ic is None:
            print(f"  {cd:<14} {n:>5} {'N/A':>7} {'':>8}")
            continue
        sig = "**" if t is not None and abs(t) > 1.96 else (
              "*"  if t is not None and abs(t) > 1.65 else "")
        print(
            f"  {cd:<14} {n:>5} {ic:>+7.3f} {t:>+8.2f}  {sig:<3}"
            f"   ({nmiss} missing fwd)"
        )

    print()
    if valid_ics:
        mean_ic  = sum(valid_ics) / len(valid_ics)
        n_pos    = sum(1 for ic in valid_ics if ic > 0)
        n_neg    = sum(1 for ic in valid_ics if ic < 0)
        print(f"  Mean IC   : {mean_ic:+.3f}")
        print(f"  Positive  : {n_pos}/{len(valid_ics)}")
        print(f"  Negative  : {n_neg}/{len(valid_ics)}")
        print()

        if mean_ic > 0.05:
            conclusion = (
                "INCONCLUSIVE — mean IC is positive, but survivorship + "
                "restatement biases both favour the signal. Cannot attribute "
                "this result to engine skill alone."
            )
        elif mean_ic < -0.02:
            conclusion = (
                "NEGATIVE — mean IC is negative even with biases favouring "
                "the signal. This is a trustworthy finding: the engine's "
                "upside_pct signal is inversely related to actual returns."
            )
        else:
            conclusion = (
                "NEAR ZERO — mean IC is not meaningfully different from zero. "
                "The engine adds no detectable predictive edge over this "
                "period and universe, even with pro-signal biases."
            )
        print(f"  CONCLUSION: {conclusion}")

    # ── Rating bucket spread ───────────────────────────────────────────────────
    print()
    print("  RATING BUCKET SPREAD  (pooled across all eligible cohorts)")
    print("  Signal tier: HALF-CLEAN   Return tier: CLEAN")
    print()
    print(f"  {'Rating':<25} {'N':>6} {'Mean 12M':>10} {'Median':>10} {'%+ve':>7}")
    print(f"  {'-'*25} {'-'*6} {'-'*10} {'-'*10} {'-'*7}")

    for rating in RATING_ORDER:
        group = [
            r["forward_return_12m"]
            for r in all_joined
            if r.get("valuation_rating") == rating
        ]
        if not group:
            continue
        gs     = sorted(group)
        mean_r = sum(group) / len(group)
        med_r  = gs[len(gs) // 2]
        pos    = sum(1 for r in group if r > 0) / len(group)
        print(
            f"  {rating:<25} {len(group):>6} "
            f"{mean_r*100:>+9.1f}% "
            f"{med_r*100:>+9.1f}% "
            f"{pos*100:>6.0f}%"
        )

    # ── Contamination legend ───────────────────────────────────────────────────
    print()
    print("  CONTAMINATION SUMMARY")
    print("  " + "─" * 65)
    print("  hist_price        CLEAN       — yfinance historical close")
    print("  drawdown_52w      CLEAN       — rolling 252d max from price series")
    print("  forward_return    CLEAN       — yfinance close at T+252 td")
    print("  upside_pct        HALF-CLEAN  — CLEAN price / CONTAMINATED FV")
    print("  valuation_rating  HALF-CLEAN  — threshold applied to upside_pct")
    print("  fair_value_base   CONTAMINATED— current restated FMP fundamentals")
    print("  sector / bucket   CONTAMINATED— current FMP company profile")
    print()
    print("  Survivorship note: tickers delisted at T+252 excluded from IC.")
    print("  This creates upward bias on group returns — biases favour signal.")
    print("=" * 70)


# ── Entry point ───────────────────────────────────────────────────────────────

def run(skip_fwd: bool = False) -> None:
    fwd_cache_path = RETRO_DIR / "forward_price_cache.csv"

    print("=" * 70)
    print("DESIGN C — STEP 3: RETRO SCORE")
    print("=" * 70)
    print()
    print("  *** DISCONFIRMATION RULE ***")
    print("  Positive IC = INCONCLUSIVE   Negative IC = TRUSTWORTHY")
    print("=" * 70)

    elg = eligible_cohorts()
    print(f"\n  Eligible cohorts (12M horizon complete): {len(elg)}")
    for cd in elg:
        print(f"    {cd}")
    excluded = [cd for cd in COHORT_DATES if cd not in elg]
    if excluded:
        print(f"\n  Excluded (12M not yet complete): {', '.join(excluded)}")

    # Phase D
    if skip_fwd:
        if not fwd_cache_path.exists():
            raise FileNotFoundError("No forward price cache. Run without --skip-fwd first.")
        fwd_df = pd.read_csv(fwd_cache_path, dtype={"ticker": str, "cohort_date": str})
        fwd_df = fwd_df[fwd_df["cohort_date"].isin(elg)]
        print(f"\nPHASE D  Skipped — loaded {len(fwd_df)} cached forward price rows.")
    else:
        fwd_df = build_forward_price_cache(elg, fwd_cache_path)
        fwd_df = fwd_df[fwd_df["cohort_date"].isin(elg)]

    # Phase E
    print(f"\nPHASE E  Analysis")
    ic_rows, all_joined = analyse(elg, fwd_df)
    print(f"  Joined {len(all_joined)} (ticker, cohort) pairs with forward returns")

    # Save joined dataset for further analysis
    joined_path = RETRO_DIR / "retro_joined.jsonl"
    with open(joined_path, "w", encoding="utf-8") as f:
        for rec in all_joined:
            # Don't serialise the nested contamination dict into the joined file
            rec_out = {k: v for k, v in rec.items() if k != "contamination"}
            f.write(json.dumps(rec_out, default=str) + "\n")

    print(f"  Joined dataset saved: {joined_path.name}")

    # Print report
    print_report(ic_rows, all_joined)

    # Save IC summary as JSON
    ic_path = RETRO_DIR / "ic_summary.json"
    with open(ic_path, "w", encoding="utf-8") as f:
        json.dump({
            "eligible_cohorts": elg,
            "ic_by_cohort": ic_rows,
            "mean_ic": round(
                sum(r["ic"] for r in ic_rows if r["ic"] is not None)
                / max(sum(1 for r in ic_rows if r["ic"] is not None), 1),
                4,
            ),
        }, f, indent=2)
    print(f"\n  IC summary saved: {ic_path.name}")
    print("=" * 70)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Design C Step 3: retro IC analysis")
    parser.add_argument(
        "--skip-fwd", action="store_true",
        help="Skip Phase D — reuse forward_price_cache.csv",
    )
    args = parser.parse_args()
    run(skip_fwd=args.skip_fwd)
