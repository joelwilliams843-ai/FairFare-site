from fastapi import FastAPI, APIRouter, HTTPException
from contextlib import asynccontextmanager
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
from pathlib import Path
from pydantic import BaseModel, Field, ConfigDict
from typing import List, Optional
import uuid
from datetime import datetime, timezone
import math
import time
import httpx
from dataclasses import asdict
from zoneinfo import ZoneInfo

from fare_engine import (
    approximate_us_timezone,
    estimate_trip,
    fallback_road_estimate,
    load_rate_cards,
)
from events import event_impact, parse_ticketmaster, ticketmaster_params


ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# MongoDB connection - optional for FairFare (not needed for core functionality)
mongo_url = os.environ.get('MONGO_URL', '')
mongo_client = None
db = None
if mongo_url:
    try:
        mongo_client = AsyncIOMotorClient(mongo_url)
        db = mongo_client[os.environ.get('DB_NAME', 'fairfare')]
    except Exception as e:
        logging.warning(f"MongoDB connection failed (non-critical): {e}")

# Google Places API key
GOOGLE_PLACES_API_KEY = os.environ.get('GOOGLE_PLACES_API_KEY', '')

# Shared HTTP client - initialized at startup, reused across all requests
# This prevents memory bloat from creating new connection pools per request
http_client: httpx.AsyncClient = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifecycle - startup and shutdown"""
    global http_client
    
    # Startup: Create shared HTTP client with connection limits
    # These limits prevent memory exhaustion under load
    http_client = httpx.AsyncClient(
        limits=httpx.Limits(
            max_connections=20,          # Max total connections
            max_keepalive_connections=10, # Max idle connections to keep
            keepalive_expiry=30.0        # Close idle connections after 30s
        ),
        timeout=httpx.Timeout(
            connect=5.0,    # Connection timeout
            read=15.0,      # Read timeout (Google APIs can be slow)
            write=10.0,     # Write timeout
            pool=10.0       # Wait for connection from pool
        )
    )
    logging.info("Shared HTTP client initialized with connection limits")
    
    yield  # Application runs here
    
    # Shutdown: Clean up resources
    if http_client:
        await http_client.aclose()
        logging.info("Shared HTTP client closed")
    if mongo_client:
        mongo_client.close()
        logging.info("MongoDB client closed")

# Create the main app with lifespan manager
app = FastAPI(lifespan=lifespan)

# Create a router with the /api prefix
api_router = APIRouter(prefix="/api")


# Define Models
class StatusCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")
    
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    client_name: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class StatusCheckCreate(BaseModel):
    client_name: str

class Location(BaseModel):
    address: str
    lat: Optional[float] = None
    lng: Optional[float] = None

class CompareRequest(BaseModel):
    pickup: Location
    destination: Location
    timezone: Optional[str] = None  # IANA name from the rider's phone, e.g. "America/New_York"

class RideEstimate(BaseModel):
    provider: str
    ride_type: str
    eta_minutes: int  # Typical pickup wait for current demand (not live)
    price_level: str  # Demand label shown in the app
    surge_likelihood: str  # "Low", "Moderate", "High"
    availability: str  # "Good", "Limited", "Busy"
    deep_link: str
    web_link: str
    estimated_price_min: Optional[int] = None  # USD, estimate
    estimated_price_max: Optional[int] = None  # USD, estimate
    surge_reason: Optional[str] = None

class CompareResponse(BaseModel):
    local_time: Optional[str] = None
    timezone: Optional[str] = None
    demand_level: Optional[int] = None
    events: List[dict] = []
    distance_source: Optional[str] = None  # "road" or "approximate"
    pricing_note: str = "Estimates, not quotes. The final price is set in the Uber or Lyft app."
    estimates: List[RideEstimate]
    distance_miles: float
    duration_minutes: int
    pickup_coords: dict
    destination_coords: dict
    route_status: str  # "valid", "long_trip", "too_short"
    decision_hint: str  # Contextual situation info
    recommendation: str  # Actionable advice for the user
    requires_confirmation: bool = False  # True if user should confirm long trip


def calculate_distance(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Calculate distance in miles using Haversine formula"""
    
    # Validate coordinates
    if not (-90 <= lat1 <= 90) or not (-90 <= lat2 <= 90):
        raise ValueError(f"Invalid latitude: pickup={lat1}, destination={lat2}")
    if not (-180 <= lng1 <= 180) or not (-180 <= lng2 <= 180):
        raise ValueError(f"Invalid longitude: pickup={lng1}, destination={lng2}")
    
    R = 3959  # Earth's radius in miles
    
    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lng = math.radians(lng2 - lng1)
    
    a = math.sin(delta_lat / 2) ** 2 + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lng / 2) ** 2
    c = 2 * math.asin(math.sqrt(a))
    
    distance = R * c
    
    # Log the calculation
    logging.info(f"Distance calculation: ({lat1}, {lng1}) to ({lat2}, {lng2}) = {distance:.2f} miles")
    
    return distance


def build_deep_links(pickup: Location, destination: Location) -> dict:
    """Deep links that open Uber or Lyft with the trip filled in."""
    # Create deep links with coordinates AND address labels
    pickup_lat = pickup.lat or 0
    pickup_lng = pickup.lng or 0
    dest_lat = destination.lat or 0
    dest_lng = destination.lng or 0
    
    from urllib.parse import quote
    
    # Smart address shortening for labels
    def shorten_address(address, max_len=50):
        if not address or len(address) <= max_len:
            return address
        # Check for airport
        import re
        airport_match = re.search(r'(.+?(?:Airport|International|Regional))', address, re.IGNORECASE)
        if airport_match:
            code_match = re.search(r'\(([A-Z]{3})\)', address)
            if code_match:
                return f"{airport_match.group(1)} ({code_match.group(1)})"
            return airport_match.group(1)
        # Regular address - first part
        parts = address.split(',')
        if parts[0] and len(parts[0]) <= max_len:
            return ', '.join(parts[:2]).strip() if len(parts) > 1 else parts[0]
        return address[:max_len-3] + '...'
    
    pickup_label = quote(shorten_address(pickup.address))
    dest_label = quote(shorten_address(destination.address))
    
    # Uber deep link format with labels (nickname parameter)
    uber_deeplink = f"uber://?action=setPickup&pickup[latitude]={pickup_lat}&pickup[longitude]={pickup_lng}&pickup[nickname]={pickup_label}&dropoff[latitude]={dest_lat}&dropoff[longitude]={dest_lng}&dropoff[nickname]={dest_label}"
    uber_web = f"https://m.uber.com/ul/?action=setPickup&pickup[latitude]={pickup_lat}&pickup[longitude]={pickup_lng}&pickup[nickname]={pickup_label}&dropoff[latitude]={dest_lat}&dropoff[longitude]={dest_lng}&dropoff[nickname]={dest_label}"
    
    # Lyft deep link format with labels (address parameter)
    lyft_deeplink = f"lyft://ridetype?id=lyft&pickup[latitude]={pickup_lat}&pickup[longitude]={pickup_lng}&pickup[address]={pickup_label}&destination[latitude]={dest_lat}&destination[longitude]={dest_lng}&destination[address]={dest_label}"
    lyft_web = f"https://ride.lyft.com/?pickup[latitude]={pickup_lat}&pickup[longitude]={pickup_lng}&pickup[address]={pickup_label}&destination[latitude]={dest_lat}&destination[longitude]={dest_lng}&destination[address]={dest_label}"
    
    return {
        "Uber": (uber_deeplink, uber_web),
        "Lyft": (lyft_deeplink, lyft_web),
    }


# ============== Fare engine v2 helpers ==============

RATE_CARDS = load_rate_cards()
TICKETMASTER_API_KEY = os.environ.get('TICKETMASTER_API_KEY', '')

# Small in-memory caches. They reset when the server restarts, which is fine.
_route_cache: dict = {}
_tz_cache: dict = {}
_event_cache: dict = {}
ROUTE_TTL = 15 * 60
TZ_TTL = 7 * 24 * 3600
EVENT_TTL = 3 * 3600


def _cache_get(cache: dict, key, ttl: int):
    hit = cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    return None


def _cache_put(cache: dict, key, value, max_items: int = 5000):
    if len(cache) >= max_items:
        cache.clear()
    cache[key] = (time.time(), value)


async def get_road_route(plat, plng, dlat, dlng, straight_miles):
    """Road miles and drive minutes from Google Routes API (traffic-aware).
    Falls back to an approximation if the API is off or fails."""
    key = (round(plat, 3), round(plng, 3), round(dlat, 3), round(dlng, 3))
    cached = _cache_get(_route_cache, key, ROUTE_TTL)
    if cached:
        return cached
    if GOOGLE_PLACES_API_KEY and http_client is not None:
        try:
            r = await http_client.post(
                "https://routes.googleapis.com/directions/v2:computeRoutes",
                headers={
                    "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
                    "X-Goog-FieldMask": "routes.distanceMeters,routes.duration",
                },
                json={
                    "origin": {"location": {"latLng": {"latitude": plat, "longitude": plng}}},
                    "destination": {"location": {"latLng": {"latitude": dlat, "longitude": dlng}}},
                    "travelMode": "DRIVE",
                    "routingPreference": "TRAFFIC_AWARE",
                },
            )
            if r.status_code == 200 and r.json().get("routes"):
                route = r.json()["routes"][0]
                miles = route["distanceMeters"] / 1609.344
                minutes = max(1, round(int(route["duration"].rstrip("s")) / 60))
                result = (miles, minutes, "road")
                _cache_put(_route_cache, key, result)
                return result
            logging.warning(f"Routes API returned {r.status_code}: {r.text[:200]}")
        except Exception as e:
            logging.warning(f"Routes API failed: {e}")
    miles, minutes = fallback_road_estimate(straight_miles)
    return miles, minutes, "approximate"


def _valid_tz(name: Optional[str]) -> bool:
    if not name:
        return False
    try:
        ZoneInfo(name)
        return True
    except Exception:
        return False


async def resolve_timezone(client_tz, lat, lng, now_utc) -> str:
    """The rider's phone time zone, else Google Time Zone API, else a guess."""
    if _valid_tz(client_tz):
        return client_tz
    key = (round(lat, 1), round(lng, 1))
    cached = _cache_get(_tz_cache, key, TZ_TTL)
    if cached:
        return cached
    if GOOGLE_PLACES_API_KEY and http_client is not None:
        try:
            r = await http_client.get(
                "https://maps.googleapis.com/maps/api/timezone/json",
                params={"location": f"{lat},{lng}", "timestamp": int(now_utc.timestamp()),
                        "key": GOOGLE_PLACES_API_KEY},
            )
            tz = r.json().get("timeZoneId") if r.status_code == 200 else None
            if _valid_tz(tz):
                _cache_put(_tz_cache, key, tz)
                return tz
        except Exception as e:
            logging.warning(f"Time Zone API failed: {e}")
    return approximate_us_timezone(lat, lng)


async def get_area_events(lat, lng, now_utc):
    """Events within 25 miles, cached per ~15-mile grid cell for 3 hours."""
    if not TICKETMASTER_API_KEY or http_client is None:
        return []
    key = (round(lat * 4) / 4, round(lng * 4) / 4)
    cached = _cache_get(_event_cache, key, EVENT_TTL)
    if cached is not None:
        return cached
    r = await http_client.get(
        "https://app.ticketmaster.com/discovery/v2/events.json",
        params=ticketmaster_params(key[0], key[1], now_utc, TICKETMASTER_API_KEY),
    )
    if r.status_code != 200:
        logging.warning(f"Ticketmaster returned {r.status_code}")
        return []
    events = parse_ticketmaster(r.json())
    _cache_put(_event_cache, key, events, max_items=500)
    return events


# Add your routes to the router instead of directly to app
@api_router.get("/")
async def root():
    return {"message": "FairFare API"}

@api_router.post("/compare-rides", response_model=CompareResponse)
async def compare_rides(request: CompareRequest):
    """Compare ride estimates between Uber and Lyft - Decision Engine"""
    
    # Validate that we have coordinates
    if not request.pickup.lat or not request.pickup.lng:
        logging.warning(f"Missing pickup coordinates for: {request.pickup.address}")
        raise HTTPException(
            status_code=400,
            detail=f"Could not determine coordinates for pickup location: {request.pickup.address}"
        )
    
    if not request.destination.lat or not request.destination.lng:
        logging.warning(f"Missing destination coordinates for: {request.destination.address}")
        raise HTTPException(
            status_code=400,
            detail=f"Could not determine coordinates for destination: {request.destination.address}"
        )
    
    pickup_lat = request.pickup.lat
    pickup_lng = request.pickup.lng
    dest_lat = request.destination.lat
    dest_lng = request.destination.lng
    
    # Log the request
    logging.info(f"Compare request: {request.pickup.address} ({pickup_lat}, {pickup_lng}) -> {request.destination.address} ({dest_lat}, {dest_lng})")
    
    # Calculate distance
    try:
        distance = calculate_distance(pickup_lat, pickup_lng, dest_lat, dest_lng)
    except ValueError as e:
        logging.error(f"Distance calculation error: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    
    # ROUTE VALIDATION: Flag (don't reject) long routes
    route_status = "valid"
    requires_confirmation = False
    
    # Sanity check: Reject obviously bad coordinates (> 1000 miles likely geocoding error)
    if distance > 1000:
        logging.error(f"Route appears invalid: {distance:.2f} miles. Likely geocoding error.")
        raise HTTPException(
            status_code=400,
            detail=f"Route distance ({distance:.0f} miles) appears incorrect. Please verify your pickup and destination locations."
        )
    
    # Long trip (> 150 miles) - allow but flag for confirmation
    if distance > 150:
        logging.info(f"Long trip detected: {distance:.2f} miles. Flagging for confirmation.")
        route_status = "long_trip"
        requires_confirmation = True
    
    if distance < 0.1:
        logging.warning(f"Very short distance: {distance:.2f} miles.")
        route_status = "too_short"
    
    # Road distance and drive time (Google Routes API, with a fallback)
    road_miles, duration, distance_source = await get_road_route(
        pickup_lat, pickup_lng, dest_lat, dest_lng, distance
    )

    # Rider's local time zone: phone first, then Google, then a rough guess
    now_utc = datetime.now(timezone.utc)
    tz_name = await resolve_timezone(request.timezone, pickup_lat, pickup_lng, now_utc)

    # Events near the trip (Ticketmaster), if a key is configured
    ev_level, ev_reasons, ev_advice, ev_used = 0, [], None, []
    try:
        area_events = await get_area_events(pickup_lat, pickup_lng, now_utc)
        ev_level, ev_reasons, ev_advice, ev_used = event_impact(
            area_events, (pickup_lat, pickup_lng), (dest_lat, dest_lng), now_utc, ZoneInfo(tz_name)
        )
    except Exception as e:
        logging.warning(f"Event check skipped: {e}")

    trip = estimate_trip(
        pickup=(pickup_lat, pickup_lng),
        destination=(dest_lat, dest_lng),
        road_miles=road_miles,
        drive_minutes=duration,
        tz_name=tz_name,
        now_utc=now_utc,
        event_level=ev_level,
        event_reasons=ev_reasons,
        event_advice=ev_advice,
        events=ev_used,
        cards=RATE_CARDS,
    )

    links = build_deep_links(request.pickup, request.destination)
    estimates = []
    for est in trip.estimates:
        deep, web = links.get(est.provider, ("", ""))
        estimates.append(RideEstimate(**asdict(est), deep_link=deep, web_link=web))

    decision_hint, recommendation = trip.decision_hint, trip.recommendation
    if route_status == "too_short":
        decision_hint = "Very short trip — consider walking or biking."
        recommendation = "Tip: Save money and time by walking this short distance."
    elif route_status == "long_trip":
        decision_hint = f"Long trip ({road_miles:.0f} miles) — plan for extended travel time."
        recommendation = "Recommended: Book now and confirm driver before starting."

    return CompareResponse(
        estimates=estimates,
        distance_miles=round(road_miles, 2),
        duration_minutes=duration,
        pickup_coords={
            "lat": pickup_lat,
            "lng": pickup_lng,
            "address": request.pickup.address
        },
        destination_coords={
            "lat": dest_lat,
            "lng": dest_lng,
            "address": request.destination.address
        },
        route_status=route_status,
        decision_hint=decision_hint,
        recommendation=recommendation,
        requires_confirmation=requires_confirmation,
        local_time=trip.local_time,
        timezone=tz_name,
        demand_level=trip.demand_level,
        events=trip.events,
        distance_source=distance_source,
    )

@api_router.post("/status", response_model=StatusCheck)
async def create_status_check(input: StatusCheckCreate):
    status_dict = input.model_dump()
    status_obj = StatusCheck(**status_dict)
    
    # Convert to dict and serialize datetime to ISO string for MongoDB
    doc = status_obj.model_dump()
    doc['timestamp'] = doc['timestamp'].isoformat()
    
    _ = await db.status_checks.insert_one(doc)
    return status_obj

@api_router.get("/status", response_model=List[StatusCheck])
async def get_status_checks():
    # Exclude MongoDB's _id field from the query results
    status_checks = await db.status_checks.find({}, {"_id": 0}).to_list(1000)
    
    # Convert ISO string timestamps back to datetime objects
    for check in status_checks:
        if isinstance(check['timestamp'], str):
            check['timestamp'] = datetime.fromisoformat(check['timestamp'])
    
    return status_checks


# ============== Google Places API Endpoints ==============

class PlacesAutocompleteRequest(BaseModel):
    input: str
    location_lat: Optional[float] = None
    location_lng: Optional[float] = None
    session_token: Optional[str] = None

def calculate_distance_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance between two points in miles using Haversine formula"""
    R = 3959  # Earth's radius in miles
    
    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)
    
    a = math.sin(delta_lat/2)**2 + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon/2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))
    
    return R * c

class PlaceSuggestion(BaseModel):
    place_id: str
    main_text: str
    secondary_text: str
    full_address: str
    types: List[str] = []
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    distance_miles: Optional[float] = None

class PlacesAutocompleteResponse(BaseModel):
    suggestions: List[PlaceSuggestion]
    session_token: str

class PlaceDetailsRequest(BaseModel):
    place_id: str
    session_token: Optional[str] = None

class PlaceDetailsResponse(BaseModel):
    place_id: str
    formatted_address: str
    latitude: float
    longitude: float
    name: Optional[str] = None
    types: List[str] = []

class ReverseGeocodeRequest(BaseModel):
    latitude: float
    longitude: float

class ReverseGeocodeResponse(BaseModel):
    formatted_address: str
    place_id: Optional[str] = None
    address_components: dict = {}

@api_router.post("/places/reverse-geocode", response_model=ReverseGeocodeResponse)
async def reverse_geocode(request: ReverseGeocodeRequest):
    """Reverse geocode coordinates to get formatted address using Google Geocoding API"""
    
    if not GOOGLE_PLACES_API_KEY:
        raise HTTPException(status_code=500, detail="Google Places API key not configured")
    
    try:
        # Use shared http_client instead of creating new one per request
        response = await http_client.get(
            "https://maps.googleapis.com/maps/api/geocode/json",
            params={
                "latlng": f"{request.latitude},{request.longitude}",
                "key": GOOGLE_PLACES_API_KEY,
                "result_type": "street_address|premise|subpremise|route"
            }
        )
        
        if response.status_code != 200:
            logger.error(f"Google Geocoding API error: {response.status_code} - {response.text}")
            raise HTTPException(status_code=502, detail="Failed to reverse geocode")
        
        data = response.json()
        
        if data.get("status") != "OK" or not data.get("results"):
            # Fallback: try without result_type filter
            response = await http_client.get(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={
                    "latlng": f"{request.latitude},{request.longitude}",
                    "key": GOOGLE_PLACES_API_KEY
                }
            )
            data = response.json()
        
        if data.get("status") == "OK" and data.get("results"):
            result = data["results"][0]
            
            # Parse address components
            components = {}
            for comp in result.get("address_components", []):
                types = comp.get("types", [])
                if "street_number" in types:
                    components["street_number"] = comp["long_name"]
                elif "route" in types:
                    components["street"] = comp["long_name"]
                elif "locality" in types:
                    components["city"] = comp["long_name"]
                elif "administrative_area_level_1" in types:
                    components["state"] = comp["short_name"]
                elif "postal_code" in types:
                    components["zip"] = comp["long_name"]
            
            return ReverseGeocodeResponse(
                formatted_address=result.get("formatted_address", ""),
                place_id=result.get("place_id"),
                address_components=components
            )
        
        # If no results, return coordinates as fallback
        return ReverseGeocodeResponse(
            formatted_address=f"Location ({request.latitude:.4f}, {request.longitude:.4f})",
            address_components={}
        )
            
    except httpx.TimeoutException:
        logger.error("Google Geocoding API timeout")
        raise HTTPException(status_code=504, detail="Geocoding request timed out")
    except Exception as e:
        logger.error(f"Reverse geocode error: {e}")
        raise HTTPException(status_code=500, detail="Error during reverse geocoding")

class ForwardGeocodeRequest(BaseModel):
    address: str
    location_lat: Optional[float] = None
    location_lng: Optional[float] = None

class ForwardGeocodeResponse(BaseModel):
    latitude: float
    longitude: float
    formatted_address: str
    place_id: Optional[str] = None

@api_router.post("/places/geocode", response_model=ForwardGeocodeResponse)
async def forward_geocode(request: ForwardGeocodeRequest):
    """Forward geocode address to coordinates using Google Geocoding API"""
    
    if not GOOGLE_PLACES_API_KEY:
        raise HTTPException(status_code=500, detail="Google Places API key not configured")
    
    try:
        params = {
            "address": request.address,
            "key": GOOGLE_PLACES_API_KEY,
            "region": "us"
        }
        
        # Add location bias if provided
        if request.location_lat and request.location_lng:
            params["bounds"] = f"{request.location_lat - 0.5},{request.location_lng - 0.5}|{request.location_lat + 0.5},{request.location_lng + 0.5}"
        
        # Use shared http_client instead of creating new one per request
        response = await http_client.get(
            "https://maps.googleapis.com/maps/api/geocode/json",
            params=params
        )
        
        if response.status_code != 200:
            logger.error(f"Google Geocoding API error: {response.status_code}")
            raise HTTPException(status_code=502, detail="Failed to geocode address")
        
        data = response.json()
        
        if data.get("status") == "OK" and data.get("results"):
            result = data["results"][0]
            location = result["geometry"]["location"]
            
            return ForwardGeocodeResponse(
                latitude=location["lat"],
                longitude=location["lng"],
                formatted_address=result.get("formatted_address", request.address),
                place_id=result.get("place_id")
            )
        
        raise HTTPException(status_code=404, detail="Address not found")
            
    except httpx.TimeoutException:
        logger.error("Google Geocoding API timeout")
        raise HTTPException(status_code=504, detail="Geocoding request timed out")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Forward geocode error: {e}")
        raise HTTPException(status_code=500, detail="Error during geocoding")

@api_router.post("/places/autocomplete", response_model=PlacesAutocompleteResponse)
async def places_autocomplete(request: PlacesAutocompleteRequest):
    """Google Places Autocomplete for address search"""
    
    if not GOOGLE_PLACES_API_KEY:
        raise HTTPException(status_code=500, detail="Google Places API key not configured")
    
    if len(request.input) < 2:
        return PlacesAutocompleteResponse(suggestions=[], session_token=request.session_token or str(uuid.uuid4()))
    
    session_token = request.session_token or str(uuid.uuid4())
    
    # Build request for Google Places API (New)
    payload = {
        "input": request.input,
        "includedRegionCodes": ["us"],
        "languageCode": "en",
        "sessionToken": session_token,
    }
    
    # Add location bias if provided (16km radius = ~10 miles for local business searches)
    # Using locationBias instead of locationRestriction to still allow broader results as fallback
    if request.location_lat and request.location_lng:
        payload["locationBias"] = {
            "circle": {
                "center": {
                    "latitude": request.location_lat,
                    "longitude": request.location_lng
                },
                "radius": 16000.0  # 16km radius (~10 miles) - prioritizes local but doesn't exclude
            }
        }
        # Add origin for distance calculation
        payload["origin"] = {
            "latitude": request.location_lat,
            "longitude": request.location_lng
        }
    
    try:
        # Use shared http_client instead of creating new one per request
        response = await http_client.post(
            "https://places.googleapis.com/v1/places:autocomplete",
            json=payload,
            headers={
                "Content-Type": "application/json",
                "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
                "X-Goog-FieldMask": "suggestions.placePrediction.placeId,suggestions.placePrediction.text,suggestions.placePrediction.structuredFormat,suggestions.placePrediction.types,suggestions.placePrediction.distanceMeters"
            }
        )
        
        if response.status_code != 200:
            logger.error(f"Google Places API error: {response.status_code} - {response.text}")
            raise HTTPException(status_code=502, detail="Failed to get suggestions from Google Places API")
        
        data = response.json()
        suggestions = []
        
        for suggestion in data.get("suggestions", []):
            if "placePrediction" in suggestion:
                place = suggestion["placePrediction"]
                structured = place.get("structuredFormat", {})
                
                # Get distance if available (in meters from Google)
                distance_meters = place.get("distanceMeters")
                distance_miles = None
                if distance_meters is not None:
                    distance_miles = round(distance_meters / 1609.34, 1)  # Convert to miles
                
                suggestions.append(PlaceSuggestion(
                    place_id=place.get("placeId", ""),
                    main_text=structured.get("mainText", {}).get("text", ""),
                    secondary_text=structured.get("secondaryText", {}).get("text", ""),
                    full_address=place.get("text", {}).get("text", ""),
                    types=place.get("types", []),
                    distance_miles=distance_miles
                ))
        
        # Sort by distance if we have location-based results
        if request.location_lat and request.location_lng:
            suggestions.sort(key=lambda x: x.distance_miles if x.distance_miles is not None else 9999)
        
        return PlacesAutocompleteResponse(
            suggestions=suggestions,
            session_token=session_token
        )
            
    except httpx.TimeoutException:
        logger.error("Google Places API timeout")
        raise HTTPException(status_code=504, detail="Google Places API request timed out")
    except Exception as e:
        logger.error(f"Google Places API error: {e}")
        raise HTTPException(status_code=500, detail="Error communicating with Google Places API")

@api_router.post("/places/details", response_model=PlaceDetailsResponse)
async def get_place_details(request: PlaceDetailsRequest):
    """Get detailed place information including exact coordinates"""
    
    if not GOOGLE_PLACES_API_KEY:
        raise HTTPException(status_code=500, detail="Google Places API key not configured")
    
    try:
        # Use shared http_client instead of creating new one per request
        response = await http_client.get(
            f"https://places.googleapis.com/v1/places/{request.place_id}",
            headers={
                "Content-Type": "application/json",
                "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
                "X-Goog-FieldMask": "id,displayName,formattedAddress,location,types"
            }
        )
        
        if response.status_code != 200:
            logger.error(f"Google Places Details API error: {response.status_code} - {response.text}")
            raise HTTPException(status_code=502, detail="Failed to get place details from Google Places API")
        
        data = response.json()
        location = data.get("location", {})
        
        return PlaceDetailsResponse(
            place_id=data.get("id", request.place_id),
            formatted_address=data.get("formattedAddress", ""),
            latitude=location.get("latitude", 0.0),
            longitude=location.get("longitude", 0.0),
            name=data.get("displayName", {}).get("text"),
            types=data.get("types", [])
        )
            
    except httpx.TimeoutException:
        logger.error("Google Places Details API timeout")
        raise HTTPException(status_code=504, detail="Google Places API request timed out")
    except Exception as e:
        logger.error(f"Google Places Details API error: {e}")
        raise HTTPException(status_code=500, detail="Error getting place details")


# IP Geolocation endpoint - proxies to ipapi.co to avoid CORS issues
class IPGeoResponse(BaseModel):
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    city: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None

@api_router.get("/ip-geolocation", response_model=IPGeoResponse)
async def get_ip_geolocation():
    """Get approximate location based on IP address - for location-biased search fallback"""
    try:
        # Use shared http_client instead of creating new one per request
        # Try ip-api.com first (no rate limit issues, allows 45 requests/minute)
        response = await http_client.get("http://ip-api.com/json/?fields=status,lat,lon,city,regionName,country")
        if response.status_code == 200:
            data = response.json()
            if data.get("status") == "success":
                return IPGeoResponse(
                    latitude=data.get("lat"),
                    longitude=data.get("lon"),
                    city=data.get("city"),
                    region=data.get("regionName"),
                    country=data.get("country")
                )
        
        # Fallback to ipapi.co
        response = await http_client.get("https://ipapi.co/json/")
        if response.status_code == 200:
            data = response.json()
            return IPGeoResponse(
                latitude=data.get("latitude"),
                longitude=data.get("longitude"),
                city=data.get("city"),
                region=data.get("region"),
                country=data.get("country_name")
            )
        else:
            logger.warning("IP geolocation APIs returned errors")
            raise HTTPException(status_code=502, detail="IP geolocation service unavailable")
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="IP geolocation service timeout")
    except Exception as e:
        logger.error(f"IP geolocation error: {e}")
        raise HTTPException(status_code=500, detail="IP geolocation failed")


# Include the router in the main app
app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)


# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)