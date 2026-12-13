# Fare engine v2

FairFare now estimates real dollar ranges for UberX and Lyft Standard on the server, using the rider's local time, road distance, and nearby events.

## What changed

| Before | Now |
| --- | --- |
| Rush hour judged in UTC (2–4 AM Eastern counted as rush hour; the 5–7 PM rush counted as "late night") | Rush hour judged in the rider's local time zone |
| Pickup wait times were random numbers | Typical wait for the current demand level, labeled "typical" in the app |
| Prices computed on the phone from one fixed formula, with Lyft assumed 5% cheaper | Prices computed on the server from per-city rate cards you can tune without an app update |
| Straight-line distance | Road distance and traffic-aware drive time from the Google Routes API |
| Price alerts fired on random simulated prices | Price alerts compare against the server's current estimate |
| No event awareness | Games, concerts and major events (Super Bowl, playoffs) raise demand for nearby trips |

## Files

- `backend/fare_engine.py`: pricing and demand logic. No dependencies; fully tested.
- `backend/events.py`: Ticketmaster event parsing and the rules for when an event raises prices.
- `backend/rate_cards.json`: per-city fare inputs. Starting values are approximations, not published rates.
- `backend/calibrate.py` and `backend/calibration_quotes.csv`: tune rate cards against real quotes.
- `backend/tests/test_fare_engine.py`: 15 tests. Run `python -m unittest tests.test_fare_engine -v` from `backend/`.

## Setup before deploying

1. **Google Cloud:** enable the **Routes API** and **Time Zone API** on the project that owns `GOOGLE_PLACES_API_KEY`. If either is off, the server still works with approximate distance and time zone.
2. **Ticketmaster:** create a free key at developer.ticketmaster.com and add it in Render as `TICKETMASTER_API_KEY`. Without it, event detection is simply skipped.
3. **Calibrate:** collect at least 10 real quotes per service in Atlanta (short, medium and long trips, no surge showing), add them to `calibration_quotes.csv`, run `python calibrate.py --write`, and commit the updated `rate_cards.json`.

## Rollout

- **Backend first.** Deploy on Render. Current app versions keep working: they ignore the new fields, and their existing labels now use local time.
- **App update second.** The app changes in `frontend/src/App.js` (server prices, honest wait label, real price alerts, sending the phone's time zone) need a new build for the App Store and Google Play.

## Response fields added to `POST /api/compare-rides`

Per estimate: `estimated_price_min`, `estimated_price_max`, `surge_reason`.
Per response: `local_time`, `timezone`, `demand_level` (0–3), `events`, `distance_source` (`road` or `approximate`), `pricing_note`.
Request accepts an optional `timezone` (IANA name, e.g. `America/New_York`).

## Known limits

- Airport pickup and drop-off fees are not modeled separately yet. Calibrating with airport trips folds some of that in; a dedicated airport fee is a good next step.
- Uber and Lyft get the same demand level. There is no public data on which one is surging.
- Event end times are estimated from event type (for example, 3 h 15 min for sports).
- Caches are in memory and reset when the server restarts.
