"""
Tune rate_cards.json against real Uber and Lyft quotes.

1. Fill in calibration_quotes.csv (one row per quote you saw in the Uber or
   Lyft app). Only record quotes when the app showed NO surge or busy notice.
   Use the trip miles and minutes the app showed, or Google Maps' numbers.
2. Run:  python calibrate.py              (report only)
         python calibrate.py --write      (also saves the new values)

The script sets each service's "calibration" multiplier so the model's
typical estimate matches the median real quote. Median, not average, so one
odd quote doesn't throw everything off. Aim for at least 10 quotes per service
per city, across short, medium and long trips.
"""

import argparse
import csv
import json
import statistics
from pathlib import Path

HERE = Path(__file__).parent
CARDS_PATH = HERE / "rate_cards.json"
QUOTES_PATH = HERE / "calibration_quotes.csv"


def ride_part(card, miles, minutes):
    return card["base"] + card["per_mile"] * miles + card["per_minute"] * minutes


def predict(card, miles, minutes, calibration):
    return max(ride_part(card, miles, minutes) * calibration + card["booking_fee"], card["minimum"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="save new calibration values")
    ap.add_argument("--quotes", default=str(QUOTES_PATH))
    args = ap.parse_args()

    cards = json.loads(CARDS_PATH.read_text())
    rows = []
    with open(args.quotes, newline="") as f:
        for r in csv.DictReader(f):
            if (r.get("date") or "").startswith("#") or not r.get("quoted_price"):
                continue
            rows.append(r)
    if not rows:
        print("No quotes found. Add rows to calibration_quotes.csv first.")
        return

    groups = {}
    for r in rows:
        key = (r.get("metro") or "default", r["service"])
        groups.setdefault(key, []).append(r)

    for (metro, service), quotes in sorted(groups.items()):
        services = cards["default"] if metro == "default" else cards["metros"][metro]["services"]
        card = services[service]
        ratios, data = [], []
        for q in quotes:
            miles, minutes, price = float(q["miles"]), float(q["minutes"]), float(q["quoted_price"])
            part = ride_part(card, miles, minutes)
            if part > 0 and price > card["booking_fee"]:
                ratios.append((price - card["booking_fee"]) / part)
                data.append((miles, minutes, price))
        if not ratios:
            continue
        old = card.get("calibration", 1.0)
        new = round(statistics.median(ratios), 3)

        def mean_err(cal):
            return statistics.mean(abs(predict(card, m, t, cal) - p) / p for m, t, p in data) * 100

        print(f"{metro} / {service}: {len(data)} quotes")
        print(f"  calibration {old} -> {new}")
        print(f"  average error {mean_err(old):.1f}% -> {mean_err(new):.1f}%")
        if len(data) < 10:
            print("  note: fewer than 10 quotes, treat this as rough")
        card["calibration"] = new

    if args.write:
        CARDS_PATH.write_text(json.dumps(cards, indent=2) + "\n")
        print(f"\nSaved to {CARDS_PATH.name}. Commit it and redeploy the backend.")
    else:
        print("\nReport only. Run with --write to save.")


if __name__ == "__main__":
    main()
