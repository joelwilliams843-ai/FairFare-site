"""
Event-aware surge detection using the Ticketmaster Discovery API.

server.py fetches events for an area (cached), then this module decides
whether any of them is likely to raise prices for a given trip right now.

Rules (deliberately simple and explainable):
- Arrival surge: from 75 minutes before an event starts until it starts,
  for trips that end near the venue.
- Departure surge: from 15 minutes before an event's estimated end until
  75 minutes after, for trips that start near the venue.
- "Near" means within 2 miles of the venue.
- Major events (Super Bowl, playoffs, championships, big festivals) also raise
  demand across the whole metro on the day of the event, and count as near
  within 5 miles.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from fare_engine import haversine_miles

NEAR_MILES = 2.0
MAJOR_NEAR_MILES = 5.0
METRO_MILES = 25.0
ARRIVAL_WINDOW = timedelta(minutes=75)
DEPARTURE_BEFORE = timedelta(minutes=15)
DEPARTURE_AFTER = timedelta(minutes=75)

MAJOR_KEYWORDS = (
    "super bowl", "playoff", "championship", "final four", "world series",
    "nba finals", "stanley cup", "all-star", "world cup", "college football playoff",
    "peach bowl", "sec championship", "music midtown", "festival",
)

# Estimated event length when Ticketmaster gives no end time.
DURATION_BY_SEGMENT = {
    "Sports": timedelta(hours=3, minutes=15),
    "Music": timedelta(hours=3),
    "Arts & Theatre": timedelta(hours=2, minutes=30),
}
DEFAULT_DURATION = timedelta(hours=2, minutes=30)


@dataclass
class Event:
    name: str
    venue: str
    lat: float
    lng: float
    start_utc: datetime
    end_utc: datetime
    segment: str
    major: bool

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "venue": self.venue,
            "start": self.start_utc.isoformat(),
            "estimated_end": self.end_utc.isoformat(),
            "major": self.major,
        }


def parse_ticketmaster(payload: dict) -> List[Event]:
    """Turn a Discovery API /events.json response into Event objects.
    Events without a start time or venue location are skipped."""
    out: List[Event] = []
    for e in (payload or {}).get("_embedded", {}).get("events", []):
        try:
            start_raw = e["dates"]["start"].get("dateTime")
            if not start_raw:
                continue
            start = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
            venue = e["_embedded"]["venues"][0]
            loc = venue["location"]
            lat, lng = float(loc["latitude"]), float(loc["longitude"])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        segment = ""
        cls = e.get("classifications") or []
        if cls and cls[0].get("segment"):
            segment = cls[0]["segment"].get("name", "")
        name = e.get("name", "Event")
        major = any(k in name.lower() for k in MAJOR_KEYWORDS)
        end = start + DURATION_BY_SEGMENT.get(segment, DEFAULT_DURATION)
        out.append(Event(name, venue.get("name", "the venue"), lat, lng, start, end, segment, major))
    return out


def ticketmaster_params(lat: float, lng: float, now_utc: datetime, api_key: str) -> dict:
    """Query for events within 25 miles that start between 6 hours ago and
    18 hours from now (so events already underway are included)."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return {
        "apikey": api_key,
        "latlong": f"{lat:.3f},{lng:.3f}",
        "radius": "25",
        "unit": "miles",
        "startDateTime": (now_utc - timedelta(hours=6)).strftime(fmt),
        "endDateTime": (now_utc + timedelta(hours=18)).strftime(fmt),
        "size": "100",
        "sort": "date,asc",
    }


def _clock(dt: datetime, tz) -> str:
    return dt.astimezone(tz).strftime("%I:%M %p").lstrip("0")


def event_impact(
    events: List[Event],
    pickup: Tuple[float, float],
    destination: Tuple[float, float],
    now_utc: datetime,
    local_tz,
) -> Tuple[int, List[str], Optional[str], List[dict]]:
    """Return (demand level 0-3, reasons, advice, events that matter)."""
    level, reasons, advice, used = 0, [], None, []
    local_today = now_utc.astimezone(local_tz).date()

    for ev in events:
        d_pick = haversine_miles(pickup[0], pickup[1], ev.lat, ev.lng)
        d_dest = haversine_miles(destination[0], destination[1], ev.lat, ev.lng)
        near = MAJOR_NEAR_MILES if ev.major else NEAR_MILES

        arriving = d_dest <= near and ev.start_utc - ARRIVAL_WINDOW <= now_utc <= ev.start_utc
        leaving = (d_pick <= near and
                   ev.end_utc - DEPARTURE_BEFORE <= now_utc <= ev.end_utc + DEPARTURE_AFTER)
        same_day_major = (ev.major and min(d_pick, d_dest) <= METRO_MILES and
                          ev.start_utc.astimezone(local_tz).date() == local_today)

        if not (arriving or leaving or same_day_major):
            continue

        if arriving or leaving:
            ev_level = 3 if ev.major else 2
        else:
            ev_level = 2

        if leaving:
            reasons.append(f"{ev.name} at {ev.venue} lets out around {_clock(ev.end_utc, local_tz)}")
            if now_utc < ev.end_utc:
                advice = f"Book before {_clock(ev.end_utc - DEPARTURE_BEFORE, local_tz)} to beat the post-event surge, or wait until after {_clock(ev.end_utc + DEPARTURE_AFTER, local_tz)}."
            else:
                advice = f"Prices near {ev.venue} usually ease by about {_clock(ev.end_utc + DEPARTURE_AFTER, local_tz)}. Walking a few blocks away from the venue can also help."
        elif arriving:
            reasons.append(f"{ev.name} at {ev.venue} starts at {_clock(ev.start_utc, local_tz)}")
            advice = advice or "Lots of riders are heading to the venue. Book now, and consider a drop-off a few blocks away."
        else:
            reasons.append(f"{ev.name} in town today")

        level = max(level, ev_level)
        used.append(ev.to_dict())

    return level, reasons[:2], advice, used[:3]
