"""
FairFare fare engine v2.

Produces estimated Uber and Lyft price ranges and demand levels for a trip.

Design rules:
- Everything here is an ESTIMATE. Uber and Lyft do not offer public price data
  for comparison apps, so prices come from per-city rate cards (rate_cards.json)
  that are tuned against real quotes with calibrate.py.
- Time-of-day logic always uses the rider's LOCAL time, never UTC.
- No random numbers. The same trip at the same time gives the same answer.
- This module has no third-party dependencies, so it can be tested on its own.
  Network calls (Google, Ticketmaster) live in server.py and are passed in.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

RATE_CARD_PATH = Path(__file__).parent / "rate_cards.json"

# How far off an uncalibrated rate card can be. Narrows after calibration.
MODEL_UNCERTAINTY = 0.06

# Demand levels. Labels match what the app already displays.
DEMAND_LEVELS = {
    0: {"label": "Good time to ride", "surge": "Low", "availability": "Good",
        "multiplier": (1.00, 1.08), "typical_wait": 4},
    1: {"label": "Normal demand", "surge": "Low", "availability": "Good",
        "multiplier": (1.00, 1.15), "typical_wait": 5},
    2: {"label": "Busy — expect delays", "surge": "Moderate", "availability": "Limited",
        "multiplier": (1.00, 1.30), "typical_wait": 8},
    3: {"label": "High demand — consider waiting", "surge": "High", "availability": "Busy",
        "multiplier": (1.25, 1.80), "typical_wait": 11},
}

PROVIDER_FOR_SERVICE = {"UberX": "Uber", "Lyft Standard": "Lyft"}
RIDE_TYPE_FOR_SERVICE = {"UberX": "UberX", "Lyft Standard": "Standard"}


# ---------------------------------------------------------------- geometry

def haversine_miles(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def fallback_road_estimate(straight_miles: float) -> Tuple[float, int]:
    """Road distance and drive time when the Routes API is unavailable.
    Roads run longer than a straight line; 1.3x is a common rule of thumb."""
    road = straight_miles * 1.3
    speed = 22 if road < 8 else 32 if road < 30 else 45
    return road, max(5, round(road / speed * 60))


# ---------------------------------------------------------------- time

def approximate_us_timezone(lat: float, lng: float) -> str:
    """Rough US time zone from coordinates. Used only when neither the app
    nor Google's Time Zone API gives one. Good for metro areas, not borders."""
    if lat < 23:
        return "Pacific/Honolulu"
    if lat > 51:
        return "America/Anchorage"
    if lat < 37.1 and -114.9 < lng < -109.0:
        return "America/Phoenix"
    if lng > -86.5:
        return "America/New_York"
    if lng > -102.0:
        return "America/Chicago"
    if lng > -114.5:
        return "America/Denver"
    return "America/Los_Angeles"


def to_local(now_utc: datetime, tz_name: str) -> datetime:
    try:
        return now_utc.astimezone(ZoneInfo(tz_name))
    except Exception:
        return now_utc.astimezone(ZoneInfo("America/New_York"))


URBAN_CORE_MILES = 10  # nightlife surges cluster near downtown, not the suburbs


def time_of_day_demand(local: datetime, urban_core: bool = True) -> Tuple[int, Optional[str]]:
    """Demand level from local day and hour, with a plain-English reason.
    Weekend nightlife only counts as busy near a city center; real quotes showed
    no surge for suburban pickups on a Saturday night."""
    h, wd = local.hour, local.weekday()  # Monday = 0
    weekday = wd < 5
    if weekday and (7 <= h < 10 or 16 <= h < 19):
        return 2, "Rush hour"
    if (wd == 4 and h >= 21) or (wd == 5 and (h >= 21 or h < 3)) or (wd == 6 and h < 3):
        return (2, "Weekend nightlife hours") if urban_core else (1, "Weekend night")
    if 1 <= h < 5:
        return 1, "Late night, fewer drivers on the road"
    if not weekday:
        return 1, None
    return 0, None


# ---------------------------------------------------------------- rate cards

def load_rate_cards(path: Path = RATE_CARD_PATH) -> dict:
    with open(path) as f:
        return json.load(f)


def services_for(lat: float, lng: float, cards: dict) -> Tuple[str, Dict[str, dict]]:
    for name, metro in cards.get("metros", {}).items():
        c = metro["center"]
        if haversine_miles(lat, lng, c[0], c[1]) <= metro["radius_miles"]:
            return name, metro["services"]
    return "default", cards["default"]


def base_fare(card: dict, miles: float, minutes: float) -> float:
    ride = card["base"] + card["per_mile"] * miles + card["per_minute"] * minutes
    total = ride * card.get("calibration", 1.0) + card["booking_fee"]
    return max(total, card["minimum"])


# ---------------------------------------------------------------- result

@dataclass
class ServiceEstimate:
    provider: str
    ride_type: str
    estimated_price_min: int
    estimated_price_max: int
    price_level: str
    surge_likelihood: str
    availability: str
    eta_minutes: int  # typical pickup wait for this demand level, not live
    surge_reason: Optional[str]


@dataclass
class TripEstimate:
    estimates: List[ServiceEstimate]
    demand_level: int
    reasons: List[str]
    decision_hint: str
    recommendation: str
    local_time: str
    timezone: str
    metro: str
    events: List[dict] = field(default_factory=list)


def estimate_trip(
    *,
    pickup: Tuple[float, float],
    destination: Tuple[float, float],
    road_miles: float,
    drive_minutes: int,
    tz_name: str,
    now_utc: Optional[datetime] = None,
    event_level: int = 0,
    event_reasons: Optional[List[str]] = None,
    event_advice: Optional[str] = None,
    events: Optional[List[dict]] = None,
    cards: Optional[dict] = None,
) -> TripEstimate:
    now_utc = now_utc or datetime.now(timezone.utc)
    cards = cards or load_rate_cards()
    local = to_local(now_utc, tz_name)

    urban_core = any(
        haversine_miles(pickup[0], pickup[1], m["center"][0], m["center"][1]) <= URBAN_CORE_MILES
        for m in cards.get("metros", {}).values()
    )
    time_level, time_reason = time_of_day_demand(local, urban_core)
    level = max(time_level, event_level)
    if time_level >= 2 and event_level >= 2:
        level = 3  # rush hour plus a big event stacks up
    level = min(level, 3)

    reasons = [r for r in ([time_reason] + list(event_reasons or [])) if r]
    info = DEMAND_LEVELS[level]
    lo_mult, hi_mult = info["multiplier"]

    metro, services = services_for(pickup[0], pickup[1], cards)
    surge_reason = "; ".join(reasons) if level >= 2 and reasons else None

    estimates = []
    for service, card in services.items():
        fare = base_fare(card, road_miles, drive_minutes)
        estimates.append(ServiceEstimate(
            provider=PROVIDER_FOR_SERVICE.get(service, service),
            ride_type=RIDE_TYPE_FOR_SERVICE.get(service, service),
            estimated_price_min=math.floor(fare * (1 - MODEL_UNCERTAINTY) * lo_mult),
            estimated_price_max=math.ceil(fare * (1 + MODEL_UNCERTAINTY) * hi_mult),
            price_level=info["label"],
            surge_likelihood=info["surge"],
            availability=info["availability"],
            eta_minutes=info["typical_wait"],
            surge_reason=surge_reason,
        ))

    hint, advice = _messages(level, reasons, local, event_advice)
    return TripEstimate(
        estimates=estimates,
        demand_level=level,
        reasons=reasons,
        decision_hint=hint,
        recommendation=advice,
        local_time=local.isoformat(),
        timezone=tz_name,
        metro=metro,
        events=events or [],
    )


def _messages(level: int, reasons: List[str], local: datetime,
              event_advice: Optional[str]) -> Tuple[str, str]:
    hint = ". ".join(reasons) + "." if reasons else "Normal conditions for this time of day."
    if event_advice:
        return hint, event_advice
    if level >= 2 and reasons and reasons[0] == "Rush hour":
        return hint, "Prices often ease after rush hour. If you can wait, check again in 30–60 minutes."
    if level >= 2:
        return hint, "Demand is high. Compare both apps before you book."
    if level == 1 and 1 <= local.hour < 5:
        return hint, "Fewer drivers this late. Book now rather than waiting."
    return hint, "Good time to book. Compare both apps for the lowest price."
