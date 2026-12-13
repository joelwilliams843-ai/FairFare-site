"""Tests for fare engine v2. Run from the backend folder:
    python -m unittest tests.test_fare_engine -v
"""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fare_engine import (  # noqa: E402
    approximate_us_timezone, base_fare, estimate_trip, load_rate_cards, time_of_day_demand,
)
from events import Event, event_impact, parse_ticketmaster  # noqa: E402

ATL_AIRPORT = (33.6407, -84.4277)
MIDTOWN = (33.7837, -84.3831)
STADIUM = (33.7554, -84.4008)  # Mercedes-Benz Stadium
NY = ZoneInfo("America/New_York")
CARDS = load_rate_cards()


def utc(y, m, d, h, mi=0):
    """Build a UTC datetime from Eastern wall-clock time."""
    return datetime(y, m, d, h, mi, tzinfo=NY).astimezone(timezone.utc)


def trip(now, **kw):
    return estimate_trip(pickup=kw.pop("pickup", ATL_AIRPORT), destination=kw.pop("destination", MIDTOWN),
                         road_miles=kw.pop("miles", 12.0), drive_minutes=kw.pop("minutes", 20),
                         tz_name="America/New_York", now_utc=now, cards=CARDS, **kw)


class LocalTimeTests(unittest.TestCase):
    def test_evening_rush_uses_local_time(self):
        # 5:30 PM Eastern on a Tuesday is 22:30 UTC. The old code called this "late night".
        t = trip(utc(2026, 12, 15, 17, 30))
        self.assertEqual(t.demand_level, 2)
        self.assertIn("Rush hour", t.reasons)

    def test_3am_is_not_rush_hour(self):
        # 3 AM Eastern is 8 AM UTC. The old code called this rush hour.
        level, reason = time_of_day_demand(utc(2026, 12, 15, 3).astimezone(NY))
        self.assertEqual(level, 1)
        self.assertNotEqual(reason, "Rush hour")

    def test_weekend_morning_is_not_rush_hour(self):
        level, _ = time_of_day_demand(datetime(2026, 12, 12, 8, 0, tzinfo=NY))  # Saturday
        self.assertLess(level, 2)

    def test_timezone_fallback(self):
        self.assertEqual(approximate_us_timezone(*ATL_AIRPORT), "America/New_York")
        self.assertEqual(approximate_us_timezone(36.16, -86.78), "America/Chicago")   # Nashville
        self.assertEqual(approximate_us_timezone(33.45, -112.07), "America/Phoenix")  # Phoenix
        self.assertEqual(approximate_us_timezone(34.05, -118.24), "America/Los_Angeles")


class NightlifeTests(unittest.TestCase):
    def test_suburban_saturday_night_is_not_busy(self):
        mcdonough = (33.447, -84.147)
        t = trip(utc(2026, 12, 12, 22, 51), pickup=mcdonough, destination=ATL_AIRPORT)
        self.assertEqual(t.demand_level, 1)

    def test_midtown_saturday_night_is_busy(self):
        t = trip(utc(2026, 12, 12, 22, 51), pickup=MIDTOWN, destination=ATL_AIRPORT)
        self.assertEqual(t.demand_level, 2)

    def test_real_lyft_quote_falls_in_range(self):
        # Real quote, Sat Dec 12 2026 10:51 PM: McDonough to ATL, 29.03 mi, 38 min, Lyft Standard $41.91
        t = trip(utc(2026, 12, 12, 22, 51), pickup=(33.447, -84.147), destination=ATL_AIRPORT,
                 miles=29.03, minutes=38)
        lyft = next(e for e in t.estimates if e.provider == "Lyft")
        self.assertLessEqual(lyft.estimated_price_min, 41.91)
        self.assertGreaterEqual(lyft.estimated_price_max, 41.91)

    def test_real_uber_quote_falls_in_range_and_lyft_flagged_cheaper(self):
        # Same trip, 10:52 PM: UberX $52.93 (Lyft $41.91)
        t = trip(utc(2026, 12, 12, 22, 52), pickup=(33.447, -84.147), destination=ATL_AIRPORT,
                 miles=29.03, minutes=38)
        uber = next(e for e in t.estimates if e.provider == "Uber")
        lyft = next(e for e in t.estimates if e.provider == "Lyft")
        self.assertLessEqual(uber.estimated_price_min, 52.93)
        self.assertGreaterEqual(uber.estimated_price_max, 52.93)
        uber_mid = (uber.estimated_price_min + uber.estimated_price_max) / 2
        lyft_mid = (lyft.estimated_price_min + lyft.estimated_price_max) / 2
        self.assertGreaterEqual(uber_mid - lyft_mid, max(3, 0.08 * lyft_mid))


class PricingTests(unittest.TestCase):
    def test_returns_dollar_ranges_for_both_services(self):
        t = trip(utc(2026, 12, 15, 13))
        self.assertEqual({e.provider for e in t.estimates}, {"Uber", "Lyft"})
        for e in t.estimates:
            self.assertGreater(e.estimated_price_min, 0)
            self.assertGreater(e.estimated_price_max, e.estimated_price_min)

    def test_same_input_same_output(self):
        now = utc(2026, 12, 15, 13)
        self.assertEqual(trip(now), trip(now))

    def test_longer_trip_costs_more(self):
        now = utc(2026, 12, 15, 13)
        short = trip(now, miles=3, minutes=8).estimates[0]
        long = trip(now, miles=25, minutes=35).estimates[0]
        self.assertGreater(long.estimated_price_min, short.estimated_price_max)

    def test_minimum_fare_applies(self):
        card = CARDS["default"]["UberX"]
        self.assertEqual(base_fare(card, 0.2, 1), card["minimum"])

    def test_high_demand_widens_the_range(self):
        calm = trip(utc(2026, 12, 15, 13)).estimates[0]
        busy = trip(utc(2026, 12, 15, 17, 30)).estimates[0]
        self.assertGreater(busy.estimated_price_max, calm.estimated_price_max)


class EventTests(unittest.TestCase):
    def game(self, name="Falcons vs. Saints", start=None, major=False):
        start = start or utc(2026, 12, 13, 13)
        return Event(name, "Mercedes-Benz Stadium", *STADIUM, start,
                     start + timedelta(hours=3, minutes=15), "Sports", major)

    def test_leaving_a_game_raises_demand(self):
        ev = self.game()
        now = ev.end_utc + timedelta(minutes=10)
        level, reasons, advice, used = event_impact([ev], STADIUM, MIDTOWN, now, NY)
        self.assertEqual(level, 2)
        self.assertIn("lets out", reasons[0])
        self.assertTrue(advice)
        self.assertEqual(len(used), 1)

    def test_arriving_before_kickoff_raises_demand(self):
        ev = self.game()
        level, reasons, _, _ = event_impact([ev], ATL_AIRPORT, STADIUM, ev.start_utc - timedelta(minutes=30), NY)
        self.assertEqual(level, 2)
        self.assertIn("starts at", reasons[0])

    def test_far_away_trip_is_unaffected(self):
        ev = self.game()
        far = (34.07, -84.29)  # Alpharetta
        level, _, _, _ = event_impact([ev], far, (34.02, -84.36), ev.end_utc, NY)
        self.assertEqual(level, 0)

    def test_super_bowl_raises_the_whole_metro_all_day(self):
        sb = self.game(name="Super Bowl LXII", start=utc(2028, 2, 6, 18, 30), major=True)
        morning = utc(2028, 2, 6, 10)
        level, reasons, _, _ = event_impact([sb], ATL_AIRPORT, MIDTOWN, morning, NY)
        self.assertGreaterEqual(level, 2)
        self.assertIn("in town today", reasons[0])

    def test_event_plus_rush_hour_stacks_to_high(self):
        ev = self.game(start=utc(2026, 12, 15, 19, 30))  # Tuesday night game
        now = ev.start_utc - timedelta(minutes=60)          # 6:30 PM, rush hour
        lvl, rs, adv, used = event_impact([ev], ATL_AIRPORT, STADIUM, now, NY)
        t = trip(now, destination=STADIUM, event_level=lvl, event_reasons=rs, event_advice=adv, events=used)
        self.assertEqual(t.demand_level, 3)
        self.assertTrue(t.estimates[0].surge_reason)

    def test_parse_ticketmaster_payload(self):
        payload = {"_embedded": {"events": [
            {"name": "Hawks vs. Celtics",
             "dates": {"start": {"dateTime": "2026-12-14T00:30:00Z"}},
             "classifications": [{"segment": {"name": "Sports"}}],
             "_embedded": {"venues": [{"name": "State Farm Arena",
                                       "location": {"latitude": "33.7573", "longitude": "-84.3963"}}]}},
            {"name": "TBA show", "dates": {"start": {"localDate": "2026-12-20"}}},
        ]}}
        events = parse_ticketmaster(payload)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].venue, "State Farm Arena")
        self.assertEqual(events[0].end_utc - events[0].start_utc, timedelta(hours=3, minutes=15))


if __name__ == "__main__":
    unittest.main()
