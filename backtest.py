"""Replay today's rule over the 59 trades the old bot made in July 2026.

This is NOT proof of an edge. The sample is small, the rule was picked after
looking at it, and it only contains trades the old bot's filters let through. Outcomes are Polymarket's own."""
import csv
from collections import defaultdict
from pathlib import Path

from bot import FEE_RATE, MAX_PRICE, MIN_GAP_F, MIN_PRICE, STATIONS, gap

HISTORY = Path(__file__).parent / "history"


def rows(name):
    with open(HISTORY / name) as f:
        return list(csv.DictReader(f))


def report(label, trades):
    n = len(trades)
    wins = sum(won for won, _ in trades)
    # Per $1 staked: a win pays 1/price - 1, a loss costs 1, both pay the fee.
    pnl = [(1 / p - 1 if won else -1) - FEE_RATE * (1 - p) for won, p in trades]
    up, down = [x for x in pnl if x > 0], [x for x in pnl if x <= 0]
    print(f"{label:28s} {n:3d} trades  {wins / n:4.0%} won  {sum(pnl) / n:+.0%} per $1 staked  "
          f"average win {sum(up) / max(len(up), 1):+.2f}, loss {sum(down) / max(len(down), 1):+.2f}")


if __name__ == "__main__":
    temps = defaultdict(list)
    for r in rows("forecasts.csv"):
        temps[r["t_id"]].append(float(r["forecast_f"]))
    settled, taken = [], []
    for t in rows("trades.csv"):
        trade = (float(t["won"]) == 1, float(t["fill"]))
        settled.append(trade)
        # These forecasts already carry the old bot's warm correction, so
        # HIGH_WARM_F is not added again. Old bucket edges were stored 0.5°F tight.
        forecast = sum(temps[t["t_id"]]) / len(temps[t["t_id"]])
        lo = float(t["lo"]) - 0.5 if t["lo"] else None
        hi = float(t["hi"]) + 0.5 if t["hi"] else None
        if t["city"] not in STATIONS:
            continue
        if gap(forecast, lo, hi) >= MIN_GAP_F and MIN_PRICE <= trade[1] <= MAX_PRICE:
            taken.append((t["era"], *trade))
    report("Everything the old bot did", settled)
    report("What this rule would keep", [t[1:] for t in taken])
    report("  of those, real money", [t[1:] for t in taken if t[0] == "live"])
