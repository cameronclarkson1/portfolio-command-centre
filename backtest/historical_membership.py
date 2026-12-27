"""
historical_membership.py — Approximate point-in-time S&P 500 membership reconstruction.

Method:
  1. Fetch the current S&P 500 constituent list (Wikipedia or FMP).
  2. Scrape the "Selected changes to the list" table from the same Wikipedia page,
     which lists add/remove dates going back ~10 years.
  3. Walk backwards from today: for each quarterly cohort date, undo all add/remove
     events that occurred after that date to reconstruct approximate membership.

Limitations (documented here and in the report):
  - "Selected changes" is curated, not exhaustive — very small-cap adds/removes
    may be missing. The list is approximately correct, not exact.
  - Wikipedia itself may have errors or missing dates.
  - Corporate actions (spin-offs, reclassifications) are not modelled.
  - Tickers that changed symbol (e.g. FB → META) are handled with a known-alias map.
  - This is an APPROXIMATION suitable for a cheap early read (Design C), not a
    research-grade point-in-time database.

Run standalone to generate and audit membership files:
  python -m backtest.historical_membership
"""

import json, re
from datetime import date, timedelta
from io import StringIO
from pathlib import Path

import requests
import pandas as pd

RETRO_DIR = Path(__file__).parent / "retro"

# Quarterly cohort dates — must be ≥ 12 months in the past so 12M returns are available.
# Starting Q4-2021 gives 16 cohorts through Q3-2025, covering ~4 full years.
COHORT_DATES: list[str] = [
    "2021-12-31",
    "2022-03-31", "2022-06-30", "2022-09-30", "2022-12-31",
    "2023-03-31", "2023-06-30", "2023-09-30", "2023-12-31",
    "2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31",
    "2025-03-31", "2025-06-30", "2025-09-30",
]

# Known ticker alias map: old_symbol → new_symbol (used when a company renamed its ticker)
TICKER_ALIASES: dict[str, str] = {
    "FB":   "META",
    "TWTR": "TWTR",   # delisted Oct 2022 — kept as-is; will show as delisted
    "BRK.B": "BRK-B",
    "BF.B":  "BF-B",
}


def _normalise(ticker: str) -> str:
    t = ticker.strip().upper().replace(".", "-")
    return TICKER_ALIASES.get(t, t)


def fetch_wikipedia_sp500() -> tuple[list[str], list[dict]]:
    """
    Fetch current S&P 500 members and historical add/remove events from Wikipedia.

    Returns:
      current_members: list of current ticker symbols (normalised)
      changes: list of dicts with keys: date, action ('added'|'removed'), ticker, name
    """
    url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    r.raise_for_status()
    html = r.text

    tables = pd.read_html(StringIO(html))

    # Table 0: current constituents
    current_df = tables[0]
    ticker_col = next(
        (c for c in current_df.columns if "symbol" in c.lower() or "ticker" in c.lower()),
        current_df.columns[0],
    )
    current_members = [_normalise(str(t)) for t in current_df[ticker_col].dropna()]

    # Table 1: "Selected changes to the list"
    changes = []
    if len(tables) > 1:
        chg_df = tables[1]
        # Flatten multi-level columns if present
        if isinstance(chg_df.columns, pd.MultiIndex):
            chg_df.columns = [" ".join(str(c) for c in col).strip() for col in chg_df.columns]

        for _, row in chg_df.iterrows():
            # Try to extract date — it's usually the first column
            row_vals = [str(v).strip() for v in row.values]
            date_str = row_vals[0]

            # Parse date — Wikipedia uses "Month DD, YYYY" or "YYYY-MM-DD"
            parsed_date = None
            for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d", "%B %Y"):
                try:
                    parsed_date = pd.to_datetime(date_str, format=fmt).date().isoformat()
                    break
                except (ValueError, TypeError):
                    pass
            if parsed_date is None:
                try:
                    parsed_date = pd.to_datetime(date_str, dayfirst=False, errors="coerce")
                    if pd.isna(parsed_date):
                        continue
                    parsed_date = parsed_date.date().isoformat()
                except Exception:
                    continue

            # Added ticker is usually col 1 or 2; removed ticker col 3 or 4
            # Wikipedia format varies — search for ticker-like tokens (1-5 uppercase chars)
            added_ticker   = None
            removed_ticker = None

            for i, val in enumerate(row_vals[1:], start=1):
                ticker_match = re.match(r"^([A-Z]{1,5}(?:-[A-Z])?)\b", val)
                if ticker_match:
                    sym = _normalise(ticker_match.group(1))
                    if added_ticker is None:
                        added_ticker = sym
                    elif removed_ticker is None:
                        removed_ticker = sym
                    else:
                        break

            if added_ticker:
                changes.append({"date": parsed_date, "action": "added",   "ticker": added_ticker})
            if removed_ticker:
                changes.append({"date": parsed_date, "action": "removed", "ticker": removed_ticker})

    return current_members, changes


def reconstruct_membership(
    current_members: list[str],
    changes: list[dict],
    cohort_date: str,
) -> list[str]:
    """
    Walk backwards from the current membership to approximate membership on cohort_date.

    Logic:
      - If a ticker was ADDED after cohort_date  → remove it (it wasn't in the index yet)
      - If a ticker was REMOVED after cohort_date → add it back (it was still in the index)
    """
    membership = set(current_members)
    cutoff = date.fromisoformat(cohort_date)

    # Sort changes newest-first so we undo in reverse chronological order
    sorted_changes = sorted(changes, key=lambda c: c["date"], reverse=True)

    for chg in sorted_changes:
        chg_date = date.fromisoformat(chg["date"])
        if chg_date <= cutoff:
            break   # past the cohort date — stop undoing

        ticker = chg["ticker"]
        if chg["action"] == "added":
            # Was added after cohort_date → undo: remove from reconstructed set
            membership.discard(ticker)
        elif chg["action"] == "removed":
            # Was removed after cohort_date → undo: add back to reconstructed set
            membership.add(ticker)

    return sorted(membership)


def run() -> None:
    RETRO_DIR.mkdir(exist_ok=True)

    print("=" * 70)
    print("HISTORICAL MEMBERSHIP RECONSTRUCTION")
    print("=" * 70)

    print("\nFetching Wikipedia S&P 500 data...")
    current_members, changes = fetch_wikipedia_sp500()

    print(f"  Current members:  {len(current_members)}")
    print(f"  Change events:    {len(changes)}")

    # Show sample of changes (newest first)
    print("\n  Sample of most recent add/remove events:")
    recent = sorted(changes, key=lambda c: c["date"], reverse=True)[:10]
    for chg in recent:
        print(f"    {chg['date']}  {chg['action']:<8}  {chg['ticker']}")

    # Reconstruct and persist per cohort
    print(f"\n  Reconstructing {len(COHORT_DATES)} quarterly cohorts...")
    summary_rows = []

    for cohort_date in COHORT_DATES:
        members = reconstruct_membership(current_members, changes, cohort_date)
        out = {
            "cohort_date":     cohort_date,
            "member_count":    len(members),
            "tickers":         members,
            "methodology":     "Wikipedia current + walk-back of add/remove events",
            "limitations": [
                "Selected changes table is curated, not exhaustive",
                "Very small-cap adds/removes may be missing",
                "Corporate actions (spin-offs) not modelled",
                "Treat as approximate — not a research-grade PIT database",
            ],
        }
        out_path = RETRO_DIR / f"membership_{cohort_date}.json"
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2)

        summary_rows.append((cohort_date, len(members)))
        print(f"    {cohort_date}  →  {len(members):>3} members  [{out_path.name}]")

    # Spot-check: known add/remove events to verify
    print("\n  SPOT-CHECK — known historical add/remove events:")
    spot_checks = [
        # (cohort_before, cohort_after, ticker, expected_before, expected_after, note)
        ("2022-06-30", "2022-12-31", "TWTR",  True,  False, "Twitter delisted Oct 2022"),
        ("2022-06-30", "2022-12-31", "META",  True,  True,  "Meta stayed in S&P 500"),
        ("2021-12-31", "2022-03-31", "META",  True,  True,  "Meta/FB ticker change period"),
    ]

    all_memberships: dict[str, set] = {}
    for cohort_date in COHORT_DATES:
        out_path = RETRO_DIR / f"membership_{cohort_date}.json"
        with open(out_path, encoding="utf-8") as f:
            data = json.load(f)
        all_memberships[cohort_date] = set(data["tickers"])

    for before_date, after_date, ticker, exp_before, exp_after, note in spot_checks:
        if before_date not in all_memberships or after_date not in all_memberships:
            continue
        got_before = ticker in all_memberships[before_date]
        got_after  = ticker in all_memberships[after_date]
        ok_b = "OK" if got_before == exp_before else "FAIL"
        ok_a = "OK" if got_after  == exp_after  else "FAIL"
        print(f"    {ticker:<6}  {before_date}: in_index={got_before} [{ok_b}]  "
              f"{after_date}: in_index={got_after} [{ok_a}]  — {note}")

    # Print summary table
    print("\n  MEMBERSHIP COUNT BY COHORT DATE:")
    for cohort_date, count in summary_rows:
        bar = "=" * (count // 10)
        print(f"    {cohort_date}  {count:>3}  {bar}")

    print(f"\n  Files saved to: {RETRO_DIR}/")
    print("=" * 70)
    print("Step 1 complete. Spot-check the counts and events above before proceeding to Step 2.")
    print("=" * 70)


if __name__ == "__main__":
    run()
