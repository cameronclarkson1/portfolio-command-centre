"""
retro_snapshot.py — Design C Step 2: Score historical S&P 500 cohorts.

Architecture (three phases — each is independently resumable):

  Phase A — Fair Value Cache
    Run the valuation engine ONCE per unique ticker using current fundamentals.
    Saves to retro/fv_cache.jsonl (append on resume).
    fair_value_base is price-independent (built from fundamentals); we reuse
    it across all 16 cohort dates with different historical prices.

  Phase B — Price Cache
    Download full price history (2020-01-01 → today) per ticker from yfinance.
    For each cohort date, extract:
      hist_price   — closing price on or before cohort_date (CLEAN)
      drawdown_52w — (price - 252-day rolling max) / 252-day max   (CLEAN)
    Saves to retro/price_cache.csv (append on resume).

  Phase C — Score Cohorts (fast, no API calls)
    Join fv_cache + price_cache, compute upside_pct and rating per cohort date,
    tag contamination tier on every field, write scored_{cohort_date}.jsonl.

CONTAMINATION TIERS:
  CLEAN       — derived entirely from historical prices (no fundamental data)
  HALF-CLEAN  — CLEAN price ÷ CONTAMINATED fair value (or derived from it)
  CONTAMINATED — current restated FMP fundamentals, NOT point-in-time

⚠  Both survivorship bias and restatement bias FAVOUR the signal.
   A positive IC is INCONCLUSIVE — biases may be doing the work.
   A negative IC is a genuine read that the engine adds no edge.

Usage:
  python -m backtest.retro_snapshot                      # full run
  python -m backtest.retro_snapshot --skip-fv            # reuse Phase A cache
  python -m backtest.retro_snapshot --skip-price         # reuse Phase B cache
  python -m backtest.retro_snapshot --skip-fv --skip-price  # only redo Phase C
"""

import sys, os, json, time, argparse
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'repo'))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'repo', '.env'))

import yfinance as yf
import pandas as pd

from services.valuation_engine import run_valuation

RETRO_DIR = Path(__file__).parent / "retro"

COHORT_DATES: list[str] = [
    "2021-12-31",
    "2022-03-31", "2022-06-30", "2022-09-30", "2022-12-31",
    "2023-03-31", "2023-06-30", "2023-09-30", "2023-12-31",
    "2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31",
    "2025-03-31", "2025-06-30", "2025-09-30",
]

SLEEP_PHASE_A = 2.5   # seconds between tickers (FMP free-tier pacing)
SLEEP_PHASE_B = 0.5   # seconds between tickers (yfinance courtesy delay)

# Every record carries this dict so Step 3 can filter by contamination tier.
CONTAMINATION_LEGEND: dict[str, str] = {
    "hist_price":       "CLEAN",
    "drawdown_52w":     "CLEAN",
    "upside_pct":       "HALF-CLEAN",
    "valuation_rating": "HALF-CLEAN",
    "fair_value_base":  "CONTAMINATED",
    "fair_value_low":   "CONTAMINATED",
    "fair_value_high":  "CONTAMINATED",
    "overall_confidence": "CONTAMINATED",
    "sector":           "CONTAMINATED",
    "bucket":           "CONTAMINATED",
    "models_ok":        "CONTAMINATED",
}

# Rating thresholds — must match _blend_results() in valuation_engine.py
def _apply_rating(upside_pct: float | None) -> str:
    if upside_pct is None:
        return "Insufficient data"
    if upside_pct > 0.20:   return "Undervalued"
    if upside_pct > 0.05:   return "Slightly Undervalued"
    if upside_pct > -0.05:  return "Fairly Valued"
    if upside_pct > -0.20:  return "Slightly Overvalued"
    return "Overvalued"


# ── Helpers ───────────────────────────────────────────────────────────────────

def load_all_memberships() -> dict[str, list[str]]:
    """Load the cohort files produced by historical_membership.py."""
    memberships: dict[str, list[str]] = {}
    for cd in COHORT_DATES:
        p = RETRO_DIR / f"membership_{cd}.json"
        if not p.exists():
            raise FileNotFoundError(
                f"Missing: {p}\nRun 'python -m backtest.historical_membership' first."
            )
        with open(p, encoding="utf-8") as f:
            memberships[cd] = json.load(f)["tickers"]
    return memberships


def _load_fv_cache(fv_cache_path: Path) -> dict[str, dict]:
    done: dict[str, dict] = {}
    if fv_cache_path.exists():
        with open(fv_cache_path, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if r.get("ticker"):
                        done[r["ticker"]] = r
                except json.JSONDecodeError:
                    pass
    return done


def _get_current_price(ticker: str) -> float | None:
    try:
        info = yf.Ticker(ticker).fast_info
        price = float(getattr(info, "last_price", None) or 0)
        if price > 0:
            return round(price, 4)
    except Exception:
        pass
    try:
        hist = yf.download(ticker, period="2d", progress=False, auto_adjust=True)
        if not hist.empty:
            return round(float(hist["Close"].iloc[-1]), 4)
    except Exception:
        pass
    return None


# ── Phase A: Fair Value Cache ─────────────────────────────────────────────────

def build_fv_cache(all_tickers: list[str], fv_cache_path: Path) -> dict[str, dict]:
    done = _load_fv_cache(fv_cache_path)
    remaining = [t for t in all_tickers if t not in done]

    print(f"\nPHASE A  Fair Value Cache")
    print(f"  {len(done)}/{len(all_tickers)} tickers already cached, {len(remaining)} to score")

    if not remaining:
        print("  All tickers cached — skipping.")
        return done

    with open(fv_cache_path, "a", encoding="utf-8") as fv_f:
        for i, ticker in enumerate(remaining, 1):
            print(f"  [{i:>3}/{len(remaining)}]  {ticker:<8}", end="  ", flush=True)
            try:
                current_price = _get_current_price(ticker)
                if not current_price:
                    rec = {
                        "ticker": ticker, "error": "no_current_price",
                        "fair_value_base": None, "fair_value_low": None,
                        "fair_value_high": None,
                    }
                    print("NO PRICE")
                else:
                    result = run_valuation(ticker, current_price)
                    models_run = result.get("models_run", {})
                    models_ok  = sorted(k for k, v in models_run.items() if v.get("fair_value"))
                    rec = {
                        "ticker":             ticker,
                        "fair_value_base":    result.get("fair_value_base"),
                        "fair_value_low":     result.get("fair_value_low"),
                        "fair_value_high":    result.get("fair_value_high"),
                        "sector":             result.get("sector", ""),
                        "industry":           result.get("industry", ""),
                        "bucket":             result.get("bucket", ""),
                        "overall_confidence": result.get("overall_confidence"),
                        "models_ok":          ",".join(models_ok),
                        "model_count_ok":     len(models_ok),
                        "error":              None,
                    }
                    fvb = rec["fair_value_base"]
                    print(
                        f"FV={'N/A' if fvb is None else f'${fvb:.2f}':<10} "
                        f"bucket={rec['bucket']:<25} "
                        f"models={rec['model_count_ok']}"
                    )

                fv_f.write(json.dumps(rec, default=str) + "\n")
                fv_f.flush()
                done[ticker] = rec

            except Exception as e:
                rec = {"ticker": ticker, "error": str(e)[:200], "fair_value_base": None}
                fv_f.write(json.dumps(rec, default=str) + "\n")
                fv_f.flush()
                done[ticker] = rec
                print(f"ERROR: {e}")

            time.sleep(SLEEP_PHASE_A)

    return done


# ── Phase B: Price Cache ──────────────────────────────────────────────────────

def build_price_cache(
    all_tickers: list[str],
    price_cache_path: Path,
) -> pd.DataFrame:
    cohort_dates_dt = [date.fromisoformat(cd) for cd in COHORT_DATES]

    # We need 252 trading days before the earliest cohort for drawdown.
    # ~400 calendar days is a safe buffer.
    earliest = min(cohort_dates_dt) - timedelta(days=400)
    end_date = date.today() + timedelta(days=1)

    done_tickers: set[str] = set()
    if price_cache_path.exists():
        existing = pd.read_csv(price_cache_path, dtype={"ticker": str, "cohort_date": str})
        done_tickers = set(existing["ticker"].unique())

    remaining = [t for t in all_tickers if t not in done_tickers]

    print(f"\nPHASE B  Price Cache")
    print(f"  {len(done_tickers)}/{len(all_tickers)} tickers already priced, {len(remaining)} to fetch")

    if not remaining:
        print("  All tickers priced — skipping.")
        return pd.read_csv(price_cache_path, dtype={"ticker": str, "cohort_date": str})

    new_rows: list[dict] = []

    for i, ticker in enumerate(remaining, 1):
        print(f"  [{i:>3}/{len(remaining)}]  {ticker:<8}", end="  ", flush=True)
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
                for cd in COHORT_DATES:
                    new_rows.append({"ticker": ticker, "cohort_date": cd,
                                     "hist_price": None, "drawdown_52w": None})
                time.sleep(SLEEP_PHASE_B)
                continue

            # Flatten multi-index columns if present (yfinance ≥0.2.x)
            close = hist["Close"]
            if isinstance(close, pd.DataFrame):
                close = close.iloc[:, 0]
            close = close.dropna()

            # 252-day rolling max for drawdown computation
            rolling_max = close.rolling(252, min_periods=1).max()

            # Normalise index to date objects for comparison
            try:
                idx_dates = close.index.normalize().date
            except Exception:
                idx_dates = [d.date() if hasattr(d, "date") else d for d in close.index]

            n_found = 0
            for cd, cd_dt in zip(COHORT_DATES, cohort_dates_dt):
                mask = [d <= cd_dt for d in idx_dates]
                available_close = close[mask]
                if available_close.empty:
                    new_rows.append({"ticker": ticker, "cohort_date": cd,
                                     "hist_price": None, "drawdown_52w": None})
                    continue

                last_idx = available_close.index[-1]
                hist_price = round(float(available_close.iloc[-1]), 4)
                rmax = float(rolling_max.loc[last_idx])
                drawdown = round((hist_price - rmax) / rmax, 4) if rmax > 0 else None

                new_rows.append({
                    "ticker":       ticker,
                    "cohort_date":  cd,
                    "hist_price":   hist_price,
                    "drawdown_52w": drawdown,
                })
                n_found += 1

            print(f"{n_found}/16 cohort prices found")

        except Exception as e:
            print(f"ERROR: {e}")
            for cd in COHORT_DATES:
                new_rows.append({"ticker": ticker, "cohort_date": cd,
                                 "hist_price": None, "drawdown_52w": None})

        time.sleep(SLEEP_PHASE_B)

    new_df = pd.DataFrame(new_rows)
    if price_cache_path.exists():
        new_df.to_csv(price_cache_path, mode="a", header=False, index=False)
    else:
        new_df.to_csv(price_cache_path, index=False)

    return pd.read_csv(price_cache_path, dtype={"ticker": str, "cohort_date": str})


# ── Phase C: Score Cohorts ────────────────────────────────────────────────────

def score_cohorts(
    memberships: dict[str, list[str]],
    fv_cache: dict[str, dict],
    price_df: pd.DataFrame,
) -> list[tuple]:
    print(f"\nPHASE C  Score Cohorts (join + rate — no API calls)")

    # Index price data: (ticker, cohort_date) → row
    price_idx: dict[tuple[str, str], dict] = {}
    for _, row in price_df.iterrows():
        key = (str(row["ticker"]), str(row["cohort_date"]))
        price_idx[key] = {
            "hist_price":   row.get("hist_price"),
            "drawdown_52w": row.get("drawdown_52w"),
        }

    summary: list[tuple] = []

    for cd in COHORT_DATES:
        members = memberships[cd]
        out_path = RETRO_DIR / f"scored_{cd}.jsonl"

        records: list[dict] = []
        n_fully_scored = 0
        n_missing_price = 0
        n_missing_fv = 0

        for ticker in members:
            fv    = fv_cache.get(ticker, {})
            prices = price_idx.get((ticker, cd), {})

            raw_hp  = prices.get("hist_price")
            raw_dd  = prices.get("drawdown_52w")
            fv_base = fv.get("fair_value_base")
            fv_low  = fv.get("fair_value_low")
            fv_high = fv.get("fair_value_high")

            # Coerce from string (CSV) to float where needed
            hist_price = float(raw_hp) if raw_hp not in (None, "", "nan", "None") else None
            drawdown   = float(raw_dd) if raw_dd not in (None, "", "nan", "None") else None
            if fv_base is not None:
                try: fv_base = float(fv_base)
                except (ValueError, TypeError): fv_base = None
            if fv_low is not None:
                try: fv_low = float(fv_low)
                except (ValueError, TypeError): fv_low = None
            if fv_high is not None:
                try: fv_high = float(fv_high)
                except (ValueError, TypeError): fv_high = None

            # Compute upside and rating using historical price + current fair value
            if hist_price and hist_price > 0 and fv_base and fv_base > 0:
                upside_pct = round((fv_base - hist_price) / hist_price, 4)
                rating     = _apply_rating(upside_pct)
                n_fully_scored += 1
            elif hist_price and hist_price > 0:
                upside_pct = None
                rating     = "Insufficient data"
                n_missing_fv += 1
            else:
                upside_pct = None
                rating     = "Insufficient data"
                n_missing_price += 1

            records.append({
                "cohort_date":        cd,
                "ticker":             ticker,
                "hist_price":         round(hist_price, 4) if hist_price else None,
                "drawdown_52w":       round(drawdown, 4)   if drawdown   else None,
                "fair_value_base":    round(fv_base, 2)    if fv_base    else None,
                "fair_value_low":     round(fv_low, 2)     if fv_low     else None,
                "fair_value_high":    round(fv_high, 2)    if fv_high    else None,
                "upside_pct":         upside_pct,
                "valuation_rating":   rating,
                "sector":             fv.get("sector",   ""),
                "bucket":             fv.get("bucket",   ""),
                "models_ok":          fv.get("models_ok",""),
                "overall_confidence": fv.get("overall_confidence"),
                "contamination":      CONTAMINATION_LEGEND,
            })

        with open(out_path, "w", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec, default=str) + "\n")

        n_total   = len(members)
        coverage  = round(n_fully_scored / n_total * 100, 1) if n_total else 0
        print(
            f"  {cd}  {n_total:>3} members  {n_fully_scored:>3} scored ({coverage:>5.1f}%)"
            f"  missing_price={n_missing_price}  missing_fv={n_missing_fv}"
        )
        summary.append((cd, n_total, n_fully_scored, coverage))

    return summary


# ── Entry point ───────────────────────────────────────────────────────────────

def run(skip_fv: bool = False, skip_price: bool = False, limit: int | None = None) -> None:
    RETRO_DIR.mkdir(exist_ok=True)

    fv_cache_path    = RETRO_DIR / "fv_cache.jsonl"
    price_cache_path = RETRO_DIR / "price_cache.csv"

    print("=" * 70)
    print("DESIGN C — STEP 2: RETRO SNAPSHOT")
    print("=" * 70)
    print()
    print("  *** CONTAMINATION WARNING ***")
    print("  Fundamental data (fair values, sector, models) is CURRENT-DATE,")
    print("  restated FMP data — NOT point-in-time as-filed data.")
    print("  Survivorship bias + restatement bias FAVOUR the signal.")
    print("  A positive IC is INCONCLUSIVE. A negative IC is a genuine signal.")
    print("=" * 70)

    # Load Step 1 outputs
    memberships = load_all_memberships()
    all_tickers = sorted({t for members in memberships.values() for t in members})

    if limit:
        all_tickers = all_tickers[:limit]
        # Trim memberships to only include tickers in the limited set
        ticker_set  = set(all_tickers)
        memberships = {cd: [t for t in m if t in ticker_set] for cd, m in memberships.items()}
        print(f"\n  [TEST MODE] Limited to first {limit} tickers")

    print(f"\n  Unique tickers across all {len(COHORT_DATES)} cohorts: {len(all_tickers)}")

    # Phase A
    if skip_fv:
        fv_cache = _load_fv_cache(fv_cache_path)
        print(f"\nPHASE A  Skipped — loaded {len(fv_cache)} cached FV records.")
    else:
        fv_cache = build_fv_cache(all_tickers, fv_cache_path)

    # Phase B
    if skip_price:
        if not price_cache_path.exists():
            raise FileNotFoundError(
                "Price cache not found. Run without --skip-price first."
            )
        price_df = pd.read_csv(price_cache_path, dtype={"ticker": str, "cohort_date": str})
        print(f"\nPHASE B  Skipped — loaded {len(price_df)} price rows.")
    else:
        price_df = build_price_cache(all_tickers, price_cache_path)

    # Phase C
    summary = score_cohorts(memberships, fv_cache, price_df)

    # Print summary
    print("\n" + "=" * 70)
    print("STEP 2 COMPLETE — Coverage by Cohort")
    print("=" * 70)
    print(f"\n  {'Cohort Date':<14} {'Members':>8} {'Scored':>8} {'Coverage':>10}")
    print(f"  {'-'*14} {'-'*8} {'-'*8} {'-'*10}")
    for cd, n_total, n_scored, pct in summary:
        ok = "" if pct >= 80 else " <-- LOW"
        print(f"  {cd:<14} {n_total:>8} {n_scored:>8} {pct:>9.1f}%{ok}")

    total_scored  = sum(s[2] for s in summary)
    total_members = sum(s[1] for s in summary)
    overall_pct   = round(total_scored / total_members * 100, 1) if total_members else 0
    print(f"\n  Total (ticker, cohort) pairs : {total_members}")
    print(f"  Fully scored (price + FV)   : {total_scored}  ({overall_pct}%)")
    print(f"\n  Files: {RETRO_DIR}/scored_*.jsonl")
    print(f"         {RETRO_DIR}/fv_cache.jsonl")
    print(f"         {RETRO_DIR}/price_cache.csv")
    print()
    print("  *** REVIEW CHECKPOINT ***")
    print("  Pause here. Check coverage pct above and eyeball a few scored files.")
    print("  If coverage looks right, proceed to:")
    print("    python -m backtest.retro_score")
    print("=" * 70)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Design C Step 2: retro snapshot")
    parser.add_argument(
        "--skip-fv", action="store_true",
        help="Skip Phase A — reuse fv_cache.jsonl (fair values already computed)",
    )
    parser.add_argument(
        "--skip-price", action="store_true",
        help="Skip Phase B — reuse price_cache.csv (prices already downloaded)",
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Limit to first N tickers for testing",
    )
    args = parser.parse_args()
    run(skip_fv=args.skip_fv, skip_price=args.skip_price, limit=args.limit)
