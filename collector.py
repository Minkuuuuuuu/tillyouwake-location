#!/usr/bin/env python3
"""TillyouWake location collector: iCloud Find My -> one atomic latest.json.

Reads /etc/tillyouwake-location/config.json every loop. Disabled, unconfigured or
a changed generation = exit 0 / drop the result; nothing is queued or replayed.
Logs carry kinds only: never coordinates, addresses, account names or keys.
"""
from __future__ import annotations

import argparse
import calendar
import datetime
import fcntl
import json
import logging
import math
import os
import re
import signal
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zoneinfo
from pathlib import Path
from typing import Any, Callable

CONFIG = Path("/etc/tillyouwake-location/config.json")
STATE_DIR = Path("/var/lib/tillyouwake-location")
POLL_SECONDS = 60
# Weather (Open-Meteo, keyless, since 2026-11-26 — AMap's personal key is 5,000 weather calls a month and
# ran dry twice: the 80% text on 11-15 at 10-min double asks, the 100% text on 11-26 even at 20 min). One
# Open-Meteo request carries the live reading (实况, refreshed every 15 min upstream) and the days ahead;
# the free tier allows 10,000 a day, so 20 min ≈ 72 a day is nothing. The address still goes to AMap
# (逆地理 has its own 150,000/month). The cadence shape is kept: live at most every 20 min, the forecast
# rides on a live ask (free with Open-Meteo, so it always comes along), both at once in a new district,
# a failed ask waits 15 min. Shares the poll loop.
WEATHER_SECONDS = 1200
FORECAST_SECONDS = 3 * 3600
WEATHER_RETRY = 900
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
FORECAST_DAYS = 4
FRESH_SECONDS = 300
GOOD_ACCURACY_M = 100
ADDRESS_REUSE_M = 100
ADDRESS_MIN_GAP = 60
# 在路上 (travel mode, her 2026-11-26 ask from a 高铁): speed from two consecutive samples; two fast
# readings in a row put her on the road, half an hour of standing still takes her off it quietly,
# the App's 【到了】 button ends it out loud. While on the road the move wake is off and the
# address only needs to name the city; the gateway tells 祂 once per new city instead.
TRAVEL_FAST_KMH = 80.0
TRAVEL_SLOW_KMH = 15.0
TRAVEL_FAST_STREAK = 2
TRAVEL_STILL_SECONDS = 30 * 60
TRAVEL_SPEED_GAP_MAX = 600       # two samples further apart than this say nothing about speed
TRAVEL_SPEED_GAP_MIN = 30        # ...and two closer than this neither: a 180 m GPS hop over 4 s read as 135 km/h
TRAVEL_ADDRESS_ACCURACY_M = 2000
_HEADINGS = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")
# 11-29 additions (her picks from the follow-up list): the trip keeps a ``route`` of the cities she passed and
# the top speed, guesses the ``vehicle`` from the speeds (高铁 / 车 / 飞机: a long silence that ends hundreds
# of kilometres away is a flight landing), and notices the ride ``homeward`` when the distance to her home
# place (宿舍 in places.json) has clearly started shrinking. The gateway only words things differently.
TRAVEL_TRAIN_KMH = 200.0         # top speed at or above this: 高铁
TRAVEL_CAR_KMH = 60.0            # top speed at or above this (but below the train line): 车 (大巴或普铁)
FLIGHT_GAP_MIN_SECONDS = 20 * 60  # a jump counts as a flight only after this much silence …
FLIGHT_JUMP_MIN_KM = 300.0        # … and at least this far …
FLIGHT_MIN_KMH = 300.0            # … at least this fast on average
HOMEWARD_MIN_KM = 30.0            # trips that never got this far from home are not "homeward" ones
HOMEWARD_SHRINK_FRACTION = 0.2    # home distance down by a fifth of the trip's max (and ≥ 20 km): heading home
HOMEWARD_SHRINK_MIN_KM = 20.0
ROUTE_MAX = 40
# 里程账 (her 2026-11-29 pick): when a trip ends, one line is appended to trips.jsonl in the state dir — date,
# times, start/end city, cities passed, kilometres (the per-minute points chained, silences bridged straight),
# top speed, vehicle, homeward. Append-only; nothing is ever rewritten. A quiet end (standing still) under
# TRIP_MIN_KM is a false start by two noisy readings and is not written; a 「到了」 press always is. The gateway's
# depart/arrive wakes and 月轮's 「里程」 tab read it; she chose to count from the first trip after install.
TRIPS_FILE = "trips.jsonl"
TRIP_MIN_KM = 1.0
LEDGER_ZONE = zoneinfo.ZoneInfo("Asia/Shanghai")  # the ledger's "date" column
PLACES = Path("/etc/tillyouwake-location/places.json")
HOME_PLACE_NAMES = ("宿舍", "家")
ADDRESS_RETRY = 300
FUTURE_SLACK = 30
CRS = ("wgs84", "gcj02")
HTTP_TIMEOUT = (10, 30)  # (connect, read) seconds for every iCloud request; pyicloud's default is None
AMAP = "https://restapi.amap.com/v3"
log = logging.getLogger("tillyouwake-location")


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6371008.8 * math.asin(min(1.0, math.sqrt(a)))


def read_config(path: Path = CONFIG) -> dict | None:
    """Config, or None when missing/corrupt (treated as disabled)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def runnable(config: dict | None) -> bool:
    return bool(config and config.get("enabled") is True and config.get("device_id")
                and config.get("source_crs") in CRS and isinstance(config.get("generation"), int))


def classify_error(exc: BaseException) -> str:
    """"network" when any link of the cause chain is a connection/timeout failure
    (pyicloud wraps those as login or API errors), "auth" for account/2FA problems, else "other"."""
    import http.client
    import socket
    network_names = ("ConnectionError", "Timeout", "ProtocolError", "RemoteDisconnected",
                     "NewConnectionError", "MaxRetryError", "SSLError")
    seen, link, chain = set(), exc, []
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        chain.append(link)
        link = link.__cause__ or link.__context__
    for item in chain:
        if (isinstance(item, (ConnectionError, TimeoutError, socket.timeout, http.client.HTTPException))
                or any(name in type(item).__name__ for name in network_names)
                or (type(item).__name__ == "PyiCloudAPIResponseException" and "Request failed to iCloud" in str(item))):
            return "network"
    auth_names = ("Login", "2FA", "2SA", "AuthRequired", "Password", "TrustedDevice", "AcceptTerms", "Token")
    if any(any(name in type(item).__name__ for name in auth_names) for item in chain):
        return "auth"
    return "other"


_last_path = {"path": None}  # path of the last Apple request (no host, no query): where a sign-in stopped


def bound_timeouts(session: Any, token_only: bool = False) -> None:
    """Give this pyicloud session (only) a finite default timeout; explicit timeouts win."""
    original = session.request
    if token_only:
        session.trust_env = False

    def request(method, url, **kwargs):
        _last_path["path"] = urllib.parse.urlsplit(str(url)).path[:80]
        if token_only:
            kwargs["allow_redirects"] = False  # 307/308 must not resend the token POST
            kwargs["verify"] = True
            kwargs["timeout"] = HTTP_TIMEOUT
        kwargs.setdefault("timeout", HTTP_TIMEOUT)
        return original(method, url, **kwargs)

    session.request = request


_EDGE = re.compile(r"(setup|p\d{1,3}-fmipweb)\.icloud\.com\.cn")


def use_global_edge() -> None:
    """This process only: connect setup / pNN-fmipweb .icloud.com.cn through Apple's global
    setup edge; CN-only shards need not exist in global DNS. URL, Host, TLS SNI and certificate
    check all stay on the .cn name; no proxy, no hosts file, every other name untouched."""
    import socket
    original = socket.getaddrinfo
    if getattr(original, "_tillyou_global_edge", False):
        return

    def getaddrinfo(host, *args, **kwargs):
        if isinstance(host, str):
            match = _EDGE.fullmatch(host.lower().rstrip("."))
            if match:
                host = "setup.icloud.com"  # CN-only shards (e.g. p229) have no global DNS namesake
        return original(host, *args, **kwargs)

    getaddrinfo._tillyou_global_edge = True
    socket.getaddrinfo = getaddrinfo


def normalize_fix(location: Any, now: float) -> dict | None:
    """Find My location dict -> {latitude, longitude, accuracy_m, sampled_at} or None."""
    if not isinstance(location, dict):
        return None
    try:
        lat, lon = float(location["latitude"]), float(location["longitude"])
        acc = float(location["horizontalAccuracy"])
        ts = float(location["timeStamp"])
    except (KeyError, TypeError, ValueError):
        return None
    if ts > 1e11:  # Find My reports epoch milliseconds
        ts /= 1000.0
    if (not all(math.isfinite(v) for v in (lat, lon, acc, ts)) or not -90 <= lat <= 90
            or not -180 <= lon <= 180 or acc < 0 or ts <= 0 or ts > now + FUTURE_SLACK):
        return None
    return {"latitude": lat, "longitude": lon, "accuracy_m": acc, "sampled_at": ts}


def normalize_battery(content: Any, now: float) -> dict | None:
    """Device content dict -> {level, charging, at} or None. Level is 0–1 float or None when invalid;
    charging is True/False/None (None when status unclear); at is the normalization timestamp."""
    if not isinstance(content, dict):
        return None
    level_raw = content.get("batteryLevel")
    status_raw = content.get("batteryStatus")
    try:
        level = float(level_raw) if level_raw is not None else None
        if level is not None and not (math.isfinite(level) and 0 <= level <= 1):
            level = None
    except (TypeError, ValueError):
        level = None
    charging = None
    if isinstance(status_raw, str):
        status_lower = status_raw.lower()
        if "discharging" in status_lower or "notcharging" in status_lower or "not charging" in status_lower:
            charging = False
        elif "charging" in status_lower:
            charging = True
    return {"level": level, "charging": charging, "at": now} if level is not None else None


def _travelling(travel: Any) -> bool:
    return isinstance(travel, dict) and bool(travel.get("active") or travel.get("fast_streak"))


def bearing_text(lat1: float, lon1: float, lat2: float, lon2: float) -> str:
    """Eight-point compass direction of travel from the first point to the second."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    deg = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    return _HEADINGS[int(round(deg / 45.0)) % 8]


def speed_between(before: dict | None, fix: dict) -> tuple[float | None, str | None]:
    """(km/h, heading) between the previous sample and this one, or (None, None) when the two say
    nothing: same sample, too close or too far apart in time, or a move smaller than the two error radii."""
    if not before or not all(k in before for k in ("latitude", "longitude", "accuracy_m", "sampled_at")):
        return None, None
    gap = float(fix["sampled_at"]) - float(before["sampled_at"])
    if gap < TRAVEL_SPEED_GAP_MIN or gap > TRAVEL_SPEED_GAP_MAX:
        return None, None
    dist = distance_m(before["latitude"], before["longitude"], fix["latitude"], fix["longitude"])
    sure = dist - (float(before["accuracy_m"]) + float(fix["accuracy_m"]))
    if sure <= 0:
        return 0.0, None
    heading = bearing_text(before["latitude"], before["longitude"], fix["latitude"], fix["longitude"])
    return round(sure / gap * 3.6, 1), heading


def home_point(path: Path | None = None) -> dict | None:
    """Her home from places.json (the first place named 宿舍/家): {"lat", "lon", "name"}; None when absent."""
    try:
        data = json.loads(Path(path or PLACES).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    places = data.get("places") if isinstance(data, dict) else None
    for place in places if isinstance(places, list) else []:
        if isinstance(place, dict) and place.get("name") in HOME_PLACE_NAMES:
            try:
                return {"lat": float(place["lat"]), "lon": float(place["lon"]), "name": str(place["name"])}
            except (KeyError, TypeError, ValueError):
                continue
    return None


def jump_between(before: dict | None, fix: dict) -> dict | None:
    """A flight landing seen from the ground: the two samples are a long silence apart and hundreds of
    kilometres away from each other, fast enough on average that nothing on rails explains it.
    {"km", "gap_s", "kmh", "from": (lat, lon)} or None."""
    if not before or not all(k in before for k in ("latitude", "longitude", "sampled_at")):
        return None
    gap = float(fix["sampled_at"]) - float(before["sampled_at"])
    if gap < FLIGHT_GAP_MIN_SECONDS:
        return None
    km = distance_m(before["latitude"], before["longitude"], fix["latitude"], fix["longitude"]) / 1000.0
    kmh = km / gap * 3600.0
    if km < FLIGHT_JUMP_MIN_KM or kmh < FLIGHT_MIN_KMH:
        return None
    return {"km": round(km, 1), "gap_s": round(gap), "kmh": round(kmh),
            "from": (before["latitude"], before["longitude"])}


def _vehicle_guess(max_kmh: Any) -> str | None:
    if not isinstance(max_kmh, (int, float)):
        return None
    if max_kmh >= TRAVEL_TRAIN_KMH:
        return "高铁"
    if max_kmh >= TRAVEL_CAR_KMH:
        return "车"
    return None


def _travel_step(snap: dict, before: dict | None, switch: dict | None, now: float, home: dict | None = None) -> dict:
    """Her 在路上 state, kept in the snapshot. ``before`` is the previous sample (for speed), ``switch`` the
    App's ``travel_switch`` from config.json ({"state": "on"|"arrived", "at": ts}), consumed once by ``at``,
    ``home`` her home place ({"lat", "lon"}) for the homeward reading.

    Enter: TRAVEL_FAST_STREAK fast readings in a row (auto), the switch (manual), or a flight landing (auto,
    ``vehicle`` 飞机). Leave: the switch says arrived (``ended_by`` "button" — the gateway tells 祂) or
    TRAVEL_STILL_SECONDS below the slow speed (``ended_by`` "still" — quiet). ``entered_city``/``left_city``
    follow the address's city while active; ``route`` keeps every city in order, ``max_kmh`` the top speed,
    ``vehicle`` the guess (高铁 / 车 / 飞机), ``home_km`` the distance home and ``homeward`` whether that
    distance has clearly started shrinking on this trip.
    """
    t = dict(snap.get("travel") or {}) if isinstance(snap.get("travel"), dict) else {}
    t.setdefault("active", False)
    t.setdefault("fast_streak", 0)
    t.setdefault("switch_at", 0)
    fix = {k: snap.get(k) for k in ("latitude", "longitude", "accuracy_m", "sampled_at")}
    new_sample = before is None or fix["sampled_at"] != before.get("sampled_at")
    landing = None
    if new_sample and fix["sampled_at"] is not None:
        speed, heading = speed_between(before, fix)
        if speed is not None:
            t.update(speed_kmh=speed, heading=heading or t.get("heading"), speed_at=now)
            t["fast_streak"] = t["fast_streak"] + 1 if speed >= TRAVEL_FAST_KMH else 0
            if t["active"]:
                if speed < TRAVEL_SLOW_KMH:
                    t.setdefault("still_since", None)
                    t["still_since"] = t["still_since"] or now
                else:
                    t["still_since"] = None
                if speed > float(t.get("max_kmh") or 0):
                    t["max_kmh"] = speed
        else:
            landing = jump_between(before, fix)
        if t["active"] and landing is None:
            # The ledger's kilometres: this leg's straight line, whatever the silence between the two points
            # (a tunnel is bridged straight); nothing when the move hides inside the two error radii.
            t["km"] = round(float(t.get("km") or 0.0) + _leg_km(before, fix), 2)
    addr = snap.get("address") if isinstance(snap.get("address"), dict) else {}
    city = addr.get("city") if isinstance(addr.get("city"), str) and addr.get("city") else None
    home_km = None
    if home and fix["latitude"] is not None and fix["longitude"] is not None:
        home_km = round(distance_m(fix["latitude"], fix["longitude"], home["lat"], home["lon"]) / 1000.0, 1)

    def start(mode: str) -> None:
        t.update(active=True, mode=mode, since=now, still_since=None, entered_city=city, entered_at=now,
                 left_city=None, start_city=city, ended_at=None, ended_by=None, end_city=None, end_text=None,
                 route=[{"city": city, "at": now}] if city else [], max_kmh=t.get("speed_kmh") if mode == "auto" else None,
                 vehicle=None, flight=None, homeward=False, homeward_at=None,
                 home_km_start=home_km, home_km_max=home_km, end_home_km=None, km=0.0)

    def end(by: str) -> None:
        t.update(active=False, mode=None, mode_was=t.get("mode"), still_since=None, fast_streak=0, ended_at=now, ended_by=by,
                 end_city=city, end_text=str(addr.get("text") or "")[:80] or None, end_home_km=home_km)

    # The App's switch, once per write.
    if switch and isinstance(switch.get("at"), (int, float)) and float(switch["at"]) > float(t["switch_at"] or 0):
        t["switch_at"] = float(switch["at"])
        if switch.get("state") == "on" and not t["active"]:
            start("manual")
        elif switch.get("state") == "arrived" and t["active"]:
            end("button")
        elif switch.get("state") == "arrived":
            t["fast_streak"] = 0  # pressed while already off: just make sure auto does not re-enter at once
    if not t["active"] and t["fast_streak"] >= TRAVEL_FAST_STREAK:
        start("auto")
    if landing and not t["active"] and t.get("ended_at") != now:
        # She was last seen hundreds of kilometres away a long silence ago: she has just landed. A trip that
        # the button ended in this same poll stays ended; otherwise the landing opens one.
        start("auto")
        t["max_kmh"] = None  # the stale ground speed from before the silence is not this trip's
    if landing and t["active"]:
        t.update(vehicle="飞机", flight={**landing, "landed_at": now}, still_since=None,
                 km=round(float(t.get("km") or 0.0) + float(landing["km"]), 2))
    if t["active"]:
        if city and city != t.get("entered_city"):
            t.update(left_city=t.get("entered_city"), entered_city=city, entered_at=now)
            route = list(t.get("route") or [])
            if not route or route[-1].get("city") != city:
                route.append({"city": city, "at": now})
            t["route"] = route[-ROUTE_MAX:]
        elif city and not t.get("route"):
            t["route"] = [{"city": city, "at": now}]
        if t.get("vehicle") != "飞机":
            t["vehicle"] = _vehicle_guess(t.get("max_kmh"))
        if home_km is not None:
            t["home_km"] = home_km
            if t.get("home_km_start") is None:
                t["home_km_start"] = home_km
            t["home_km_max"] = max(float(t.get("home_km_max") or 0), home_km)
            far = float(t["home_km_max"])
            if (not t.get("homeward") and far >= HOMEWARD_MIN_KM
                    and far - home_km >= max(HOMEWARD_SHRINK_MIN_KM, HOMEWARD_SHRINK_FRACTION * far)):
                t.update(homeward=True, homeward_at=now)
        if t.get("still_since") and now - float(t["still_since"]) >= TRAVEL_STILL_SECONDS:
            end("still")
    return t


def _leg_km(before: dict | None, fix: dict) -> float:
    """Kilometres between two samples for the ledger: the straight line, but only the part that is not
    explained by the two error radii (so a phone lying still adds nothing)."""
    if not before or any(before.get(k) is None for k in ("latitude", "longitude")) \
            or any(fix.get(k) is None for k in ("latitude", "longitude")):
        return 0.0
    dist = distance_m(before["latitude"], before["longitude"], fix["latitude"], fix["longitude"])
    radii = float(before.get("accuracy_m") or 0) + float(fix.get("accuracy_m") or 0)
    return dist / 1000.0 if dist > radii else 0.0


def trip_ended(previous: dict | None, snap: dict) -> bool:
    """True on the poll where a trip went from active to ended (either way)."""
    was = previous.get("travel") if isinstance(previous, dict) and isinstance(previous.get("travel"), dict) else {}
    now_t = snap.get("travel") if isinstance(snap.get("travel"), dict) else {}
    return bool(was.get("active")) and not now_t.get("active") and now_t.get("ended_at") is not None


def trip_record(travel: dict) -> dict | None:
    """One ledger line for a trip that has just ended, or None when it was a quiet false start."""
    km = round(float(travel.get("km") or 0.0), 1)
    if travel.get("ended_by") != "button" and km < TRIP_MIN_KM:
        return None
    route = travel.get("route") if isinstance(travel.get("route"), list) else []
    cities: list[str] = []
    for stop in route:
        city = stop.get("city") if isinstance(stop, dict) else None
        if isinstance(city, str) and city and (not cities or cities[-1] != city):
            cities.append(city)
    since = travel.get("since")
    ended = travel.get("ended_at")
    flight = travel.get("flight") if isinstance(travel.get("flight"), dict) else None
    max_kmh = travel.get("max_kmh")
    if travel.get("vehicle") == "飞机" and flight and isinstance(flight.get("kmh"), (int, float)):
        max_kmh = max(float(max_kmh or 0), float(flight["kmh"]))  # an average over the silence: 约
    day = (datetime.datetime.fromtimestamp(float(since), LEDGER_ZONE).strftime("%Y-%m-%d")
           if isinstance(since, (int, float)) else None)
    return {
        "date": day,
        "since": since, "ended_at": ended, "ended_by": travel.get("ended_by"),
        "mode": travel.get("mode") or travel.get("mode_was"),  # end() has already cleared ``mode``
        "minutes": round((float(ended) - float(since)) / 60.0) if isinstance(since, (int, float)) and isinstance(ended, (int, float)) else None,
        "start_city": travel.get("start_city"), "end_city": travel.get("end_city"),
        "cities": cities, "cities_passed": max(0, len(cities) - 1),
        "km": km, "max_kmh": round(float(max_kmh), 1) if isinstance(max_kmh, (int, float)) else None,
        "max_is_average": bool(travel.get("vehicle") == "飞机"),
        "vehicle": travel.get("vehicle"),
        "homeward": bool(travel.get("homeward")), "end_home_km": travel.get("end_home_km"),
    }


def append_trip(path: Path, record: dict) -> None:
    """Append one JSON line; the file is created 0640 like the snapshot."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def _address_needed(snap: dict, now: float) -> bool:
    # On the road a fix is often hundreds of metres wide (train, tunnel, moving cell); the address
    # is still wanted there, if only for the city she is passing.
    limit = TRAVEL_ADDRESS_ACCURACY_M if _travelling(snap.get("travel")) else GOOD_ACCURACY_M
    if now - snap["sampled_at"] > FRESH_SECONDS or snap["accuracy_m"] > limit:
        return False
    addr = snap.get("address") or {}
    if now < float(addr.get("retry_at") or 0) or now - float(addr.get("queried_at") or 0) < ADDRESS_MIN_GAP:
        return False
    if not addr.get("text") or addr.get("crs") != snap["source_crs"]:
        return True
    return distance_m(addr["lat"], addr["lon"], snap["latitude"], snap["longitude"]) > ADDRESS_REUSE_M


def poll_once(config: dict, previous: dict | None, now: float,
              fetch: Callable[[], Any], geocode: Callable[[float, float, str], str] | None,
              weather: Callable[..., dict] | None = None, travel_switch: dict | None = None,
              home: dict | None = None) -> dict:
    """One poll. ``fetch`` returns the raw Find My location dict or device content dict (with 'location' key);
    ``geocode`` -> address text (and, when it is the AMap one, leaves the district code on ``geocode.last_adcode``,
    its name on ``geocode.last_district`` and the city on ``geocode.last_city``); ``weather(lat, lon, forecast=)``
    -> the sky over her point, asked only when the stored one is stale and only once the district is known;
    ``travel_switch`` is the App's 在路上 switch from the live config and ``home`` her home place from
    places.json (see ``_travel_step``)."""
    gen, device, crs = config["generation"], config["device_id"], config["source_crs"]
    prev = previous if (isinstance(previous, dict) and previous.get("generation") == gen
                        and previous.get("device_id") == device and previous.get("source_crs") == crs) else None
    since = float(config.get("enabled_since") or 0)
    snap: dict[str, Any] = {"generation": gen, "device_id": device, "source_crs": crs,
                            "checked_at": now, "status": "waiting_fresh", "error": None}
    for key in ("latitude", "longitude", "accuracy_m", "sampled_at", "fetched_at", "address", "weather", "battery",
                "travel"):
        if prev and key in prev:
            snap[key] = prev[key]
    before = {k: snap[k] for k in ("latitude", "longitude", "accuracy_m", "sampled_at")} if "sampled_at" in snap else None
    try:
        raw = fetch()
        # Accept both old shape (pure location dict) and new shape (device content dict with 'location' key)
        location = raw.get("location") if isinstance(raw, dict) and "location" in raw else raw
        fix = normalize_fix(location, now)
        if fix is None:
            snap["error"] = "no_valid_fix"
        elif fix["sampled_at"] < since - FUTURE_SLACK:
            snap["error"] = "older_than_enable"
        elif "sampled_at" not in snap or fix["sampled_at"] > snap["sampled_at"]:
            snap.update(fix, fetched_at=now)
        # Battery: extract when raw is device content dict
        if isinstance(raw, dict) and "batteryLevel" in raw:
            battery = normalize_battery(raw, now)
            if battery is not None:
                # Not ``before``: that name is the previous *fix*, which the travel step below still needs
                # for speed and kilometres (reusing it here once left every live trip at 0 km, no speed).
                prev_battery = snap.get("battery") if isinstance(snap.get("battery"), dict) else None
                if (prev_battery is None or prev_battery.get("charging") != battery["charging"]
                        or abs(float(prev_battery.get("level") or 0) - battery["level"]) >= 0.05):
                    log.info("location battery level=%s charging=%s", battery["level"], battery["charging"])
                snap["battery"] = battery
    except Exception as exc:  # noqa: BLE001 - one failed poll must not kill the loop
        snap["error"] = f"fetch_failed:{classify_error(exc)}:{type(exc).__name__}"
    if "sampled_at" in snap:
        snap["status"] = "ok" if now - snap["sampled_at"] <= FRESH_SECONDS else "stale"
        if geocode is not None and _address_needed(snap, now):
            addr = dict(snap.get("address") or {})
            try:
                text = str(geocode(snap["latitude"], snap["longitude"], crs) or "").strip()[:200]
                if not text:
                    raise ValueError("empty address")
                addr = {"text": text, "lat": snap["latitude"], "lon": snap["longitude"], "crs": crs,
                        "queried_at": now, "retry_at": 0, "error": None,
                        "adcode": getattr(geocode, "last_adcode", None),
                        "district": getattr(geocode, "last_district", None),
                        "city": getattr(geocode, "last_city", None)}
            except Exception as exc:  # noqa: BLE001 - coordinates stay valid without an address
                addr.update(retry_at=now + ADDRESS_RETRY, error="geocode_failed:" + type(exc).__name__)
            snap["address"] = addr
        snap["travel"] = _travel_step(snap, before, travel_switch, now, home=home)
        if weather is not None:
            sky = _weather_step(snap, now, weather)
            if sky is not None:
                snap["weather"] = sky
    return snap


def _weather_wants(snap: dict, adcode: str, now: float) -> tuple[bool, bool]:
    """(ask the live reading, ask the forecast too). The forecast only ever rides on a live ask, so the
    two never wake AMap at different minutes; a new district asks for both at once."""
    current = snap.get("weather") if isinstance(snap.get("weather"), dict) else None
    if current is None:
        return True, True
    if now < float(current.get("retry_at") or 0):
        return False, False
    if current.get("adcode") != adcode:
        return True, True
    live = now - float(current.get("fetched_at") or 0) >= WEATHER_SECONDS
    forecast = not current.get("days") or now - float(current.get("forecast_at") or 0) >= FORECAST_SECONDS
    return live, live and forecast


def _district_of(text: Any) -> str:
    """The 区/县 inside an AMap formatted address ("广东省广州市天河区五山街道…" -> "天河区"), for addresses
    stored before the geocoder started leaving ``district`` beside them. Empty when there is none."""
    match = re.search(r"(?:省|自治区|市)([^省市区县]{1,8}(?:区|县))", str(text or ""))
    return match.group(1) if match else ""


def _weather_step(snap: dict, now: float, weather: Callable[..., dict]) -> dict | None:
    """The sky over her point, kept in the snapshot next to the address. A failed ask keeps the last
    answer and marks it (kinds only); no district code yet means nothing to ask (the district is the
    sky's identity downstream). When the answer carries no days ahead, they are carried over from the
    last forecast. The district name comes from the address, not the weather service."""
    addr = snap.get("address") if isinstance(snap.get("address"), dict) else {}
    adcode = addr.get("adcode") if isinstance(addr.get("adcode"), str) else None
    current = snap.get("weather") if isinstance(snap.get("weather"), dict) else None
    if not adcode:
        return current
    live, forecast = _weather_wants(snap, adcode, now)
    if not live:
        return current
    try:
        fresh = weather(snap["latitude"], snap["longitude"], forecast=forecast)
        if not isinstance(fresh, dict) or not fresh.get("text"):
            raise ValueError("empty weather")
        carried = current if current and current.get("adcode") == adcode else {}
        days = fresh.get("days") or carried.get("days")
        forecast_at = now if fresh.get("days") else carried.get("forecast_at")
        city = fresh.get("city") or addr.get("district") or _district_of(addr.get("text")) or carried.get("city") or ""
        return {**fresh, "city": str(city)[:24], "days": days or [], "forecast_at": forecast_at,
                "adcode": adcode, "fetched_at": now, "retry_at": 0, "error": None}
    except Exception as exc:  # noqa: BLE001 - the location stays valid without a sky
        kept = dict(current or {"adcode": adcode})
        kept.update(retry_at=now + WEATHER_RETRY, error="weather_failed:" + type(exc).__name__)
        return kept


def write_snapshot(path: Path, snapshot: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".latest-", dir=path.parent)
    try:
        os.fchmod(fd, 0o640)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(snapshot, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _amap_get(endpoint: str, params: dict, key: str) -> dict:
    url = f"{AMAP}/{endpoint}?" + urllib.parse.urlencode({**params, "key": key})
    with urllib.request.urlopen(url, timeout=8) as resp:
        data = json.loads(resp.read(65536))
    if str(data.get("status")) != "1":
        raise RuntimeError("amap_" + str(data.get("infocode") or "error")[:12])
    return data


def amap_geocoder(key: str) -> Callable[[float, float, str], str]:
    def geocode(lat: float, lon: float, crs: str) -> str:
        loc = f"{lon:.6f},{lat:.6f}"  # AMap wants lng,lat
        if crs == "wgs84":
            loc = _amap_get("assistant/coordinate/convert", {"locations": loc, "coordsys": "gps"}, key)["locations"]
            loc = loc.split(";")[0]
        regeo = _amap_get("geocode/regeo", {"location": loc, "extensions": "base"}, key)
        text = regeo.get("regeocode", {}).get("formatted_address")
        component = regeo.get("regeocode", {}).get("addressComponent") or {}
        adcode = component.get("adcode") if isinstance(component, dict) else None
        geocode.last_adcode = str(adcode) if isinstance(adcode, str) and adcode.isdigit() else None
        district = (component.get("district") or component.get("city")) if isinstance(component, dict) else None
        geocode.last_district = str(district)[:24] if isinstance(district, str) and district else None
        # AMap gives 直辖市 an empty ``city`` ([]) and the name under ``province``.
        city = (component.get("city") or component.get("province")) if isinstance(component, dict) else None
        geocode.last_city = str(city)[:24] if isinstance(city, str) and city else None
        return text if isinstance(text, str) else ""
    return geocode


# WMO weather codes (what Open-Meteo reports) in AMap's own words, so the downstream line and the
# rain-start check (雨/雪/雹 in the text) read exactly as before.
_WMO_TEXT = {0: "晴", 1: "晴", 2: "多云", 3: "阴", 45: "雾", 48: "雾", 51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨",
             56: "冻雨", 57: "冻雨", 61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
             71: "小雪", 73: "中雪", 75: "大雪", 77: "小雪", 80: "阵雨", 81: "阵雨", 82: "强阵雨",
             85: "阵雪", 86: "阵雪", 95: "雷阵雨", 96: "雷阵雨伴有冰雹", 99: "雷阵雨伴有冰雹"}
_WIND_DIRS = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")
_BEAUFORT_MS = (0.3, 1.6, 3.4, 5.5, 8.0, 10.8, 13.9, 17.2, 20.8, 24.5, 28.5, 32.7)


def wmo_text(code: Any) -> str:
    try:
        return _WMO_TEXT.get(int(code), "")
    except (TypeError, ValueError):
        return ""


def wind_dir_text(degrees: Any) -> str:
    deg = _num(degrees)
    return _WIND_DIRS[int(round(deg / 45.0)) % 8] if deg is not None else ""


def wind_power_text(speed_ms: Any) -> str:
    """Beaufort number from m/s, written the way AMap does: ≤3 for a light wind, the number above that."""
    speed = _num(speed_ms)
    if speed is None:
        return ""
    bft = sum(1 for limit in _BEAUFORT_MS if speed >= limit)
    return "≤3" if bft <= 3 else str(bft)


def _local_epoch(stamp: Any, utc_offset: Any, fmt: str) -> float | None:
    """An Open-Meteo local timestamp ("2026-11-26T03:45" in the point's own zone) as epoch seconds."""
    try:
        return float(calendar.timegm(time.strptime(str(stamp), fmt)) - int(utc_offset or 0))
    except (TypeError, ValueError, OverflowError):
        return None


def parse_open_meteo(data: dict) -> dict:
    """One forecast answer -> the sky dict the snapshot keeps (no ``city``: that is the address's job)."""
    current = data.get("current") if isinstance(data.get("current"), dict) else {}
    text = wmo_text(current.get("weather_code"))
    if not text:
        raise ValueError("no live weather")
    offset = data.get("utc_offset_seconds")
    sky = {"text": text, "temp": _num(current.get("temperature_2m")),
           "humidity": _num(current.get("relative_humidity_2m")),
           "wind_dir": wind_dir_text(current.get("wind_direction_10m")),
           "wind_power": wind_power_text(current.get("wind_speed_10m")),
           "reported_at": _local_epoch(current.get("time"), offset, "%Y-%m-%dT%H:%M")}
    daily = data.get("daily") if isinstance(data.get("daily"), dict) else {}
    days = []
    for i, date in enumerate(daily.get("time") or []):
        def col(name: str) -> Any:
            values = daily.get(name) or []
            return values[i] if i < len(values) else None
        sky_text = wmo_text(col("weather_code"))
        days.append({"date": str(date)[:10], "day": sky_text, "night": sky_text,
                     "high": _num(col("temperature_2m_max")), "low": _num(col("temperature_2m_min")),
                     "wind": wind_dir_text(col("wind_direction_10m_dominant")),
                     "power": wind_power_text(col("wind_speed_10m_max"))})
    return {**sky, "days": days[:FORECAST_DAYS]}


def open_meteo_weather() -> Callable[..., dict]:
    """Open-Meteo: the live reading and the days ahead for a point, one keyless request. ``forecast`` is
    accepted for the step's cadence contract but costs nothing here, so the days always come along."""
    def weather(lat: float, lon: float, forecast: bool = True) -> dict:
        params = {"latitude": f"{float(lat):.4f}", "longitude": f"{float(lon):.4f}", "timezone": "auto",
                  "forecast_days": FORECAST_DAYS, "wind_speed_unit": "ms",
                  "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m,wind_direction_10m",
                  "daily": "weather_code,temperature_2m_max,temperature_2m_min,wind_speed_10m_max,"
                           "wind_direction_10m_dominant"}
        with urllib.request.urlopen(OPEN_METEO + "?" + urllib.parse.urlencode(params), timeout=8) as resp:
            data = json.loads(resp.read(65536))
        if not isinstance(data, dict) or data.get("error"):
            raise RuntimeError("open_meteo_error")
        return parse_open_meteo(data)
    return weather


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class ResumeLoginRefused(Exception):
    """pyicloud tried to re-authenticate (e.g. Find My 450); token-only paths never do that."""


class SavedLoginMissing(ResumeLoginRefused):
    """No trusted saved session (session_token + trust_token) to continue."""


def _token_session(config: dict):
    """A pyicloud instance that can only continue the saved trusted session: no password,
    locked transport (no redirects, TLS verify, timeout, no env proxies) and every
    re-authentication refused. The caller does the single accountLogin."""
    from pyicloud import PyiCloudService
    apple_id = os.environ.get("ICLOUD_APPLE_ID", "").strip()
    if not apple_id:
        raise RuntimeError("apple_id_missing")
    api = PyiCloudService(apple_id, None, cookie_directory=str(STATE_DIR / "cookies"), with_family=False,
                          china_mainland=config.get("icloud_region") == "cn", authenticate=False)
    bound_timeouts(api.session, token_only=True)

    def refuse(*_args, **_kwargs):
        raise ResumeLoginRefused()

    api.authenticate = refuse  # no SRP / 2FA fallback, also not via Find My's 450 re-auth
    if not (api.session.data.get("session_token") and api.session.data.get("trust_token")):
        raise SavedLoginMissing()
    return api


def _service(config: dict, interactive: bool = False, fresh: bool = False, password: str | None = None):
    if config.get("icloud_edge") == "global":
        use_global_edge()
    if not interactive:
        # probe / run: saved token only, one accountLogin, Find My then on this same instance.
        api = _token_session(config)
        api._authenticate_with_token()  # ponytail: private pyicloud==2.7.0 step; re-check on upgrade
        return api
    from pyicloud import PyiCloudService
    apple_id = os.environ.get("ICLOUD_APPLE_ID", "").strip()
    if not apple_id:
        raise RuntimeError("apple_id_missing")
    password = password or os.environ.get("ICLOUD_PASSWORD") or None
    if interactive and password is None:
        import getpass
        password = getpass.getpass("Apple ID 密码（不会保存）：")
    cookies = STATE_DIR / "cookies"
    cookies.mkdir(mode=0o700, parents=True, exist_ok=True)
    api = PyiCloudService(apple_id, password, cookie_directory=str(cookies), with_family=False,
                          china_mainland=config.get("icloud_region") == "cn", authenticate=False)
    bound_timeouts(api.session)
    if interactive:
        print(f"正在连接 Apple 验证账号（每一步最多等约 {sum(HTTP_TIMEOUT)} 秒）……", flush=True)
    api.authenticate(force_refresh=fresh)  # fresh: skip the saved web cookie, sign in with the password
    return api


_LOGIN_FAILURE = {
    "network": (3, "连不上 Apple 的服务器，网络中断或超时（这是网络问题，不是密码或验证码错误）。"
                   "不要马上重试，把这句话告诉 Codex。"),
    "auth": (4, "Apple 没有接受这次登录（账号、密码或验证需要重新确认）。先别重试，把这句话告诉 Codex。"),
    "other": (5, "登录中途出错了。先别重试，把这句话告诉 Codex。"),
}


def _login_lock():
    """One sign-in at a time (SSH --login and the App's --login-pipe share the cookie files).
    Returns the held lock file, or None when another sign-in holds it."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(STATE_DIR / ".login.lock", "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _mark_login_ok() -> None:
    """When the last re-login succeeded: an older needs_login snapshot no longer asks for one."""
    write_snapshot(STATE_DIR / "login-ok.json", {"at": time.time()})


def login(config: dict, fresh: bool = False) -> int:
    """Interactive, run by her: password + 2FA, then list devices (ids/names only).
    ``fresh`` (re-login keeping the settings): always a new sign-in, then only confirm that the
    configured device is still on the account; prints no ids.

    Prints each stage and one classified line on failure; never a traceback, never secrets.
    """
    lock = _login_lock()
    if lock is None:
        print("另一处正在登录 Apple（比如 App 里），等它结束再试。")
        return 9
    try:
        api = _service(config, interactive=True, fresh=fresh)
        if api.requires_2fa:
            code = input("请输入 Apple 发到你设备上的 6 位验证码，然后按回车：").strip()
            print("正在提交验证码并建立会话……", flush=True)
            if not api.validate_2fa_code(code):
                print("验证码没有通过（Apple 明确拒绝了这个验证码）。")
                return 1
            if not api.is_trusted_session:
                api.trust_session()
        print("登录成功，正在读取设备列表……", flush=True)
        if fresh:
            if config.get("device_id") in api.devices.devices:
                _mark_login_ok()
                print("找到了原来设置的那台设备。", flush=True)
                return 0
            print("账号里没有找到原来设置的那台设备。登录本身成功了，但定位还用不了，把这句话告诉 Codex。")
            return 8
        for device_id, device in api.devices.devices.items():
            print(device_id, "|", getattr(device, "name", "?"), "|", getattr(device, "model_name", "?"))
        return 0
    except KeyboardInterrupt:
        print("\n已取消。")
        return 130
    except Exception as exc:  # noqa: BLE001 - one readable line instead of a traceback
        kind = classify_error(exc)
        code, message = _LOGIN_FAILURE[kind]
        print(f"{message}（类型：{kind}/{type(exc).__name__}）")
        return code
    finally:
        lock.close()


def login_pipe(config: dict, stdin=None, stdout=None) -> int:
    """The App's re-login, keeping every setting: the same steps as login(fresh=True), but the
    password (first line) and, only if Apple asks, the 6-digit code (next line) arrive on stdin,
    and each stage goes out as one JSON line on stdout. Nothing typed is echoed, logged or stored;
    no ids, no location. A closed stdin or a malformed code ends the attempt; never retried."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout

    def say(stage: str, kind: str | None = None, **detail) -> None:
        stdout.write(json.dumps({"stage": stage, "kind": kind, **detail}) + "\n")
        stdout.flush()

    password = stdin.readline().rstrip("\n")
    if not password:
        say("failed", "cancelled")
        return 130
    lock = _login_lock()
    if lock is None:
        say("failed", "busy")
        return 9
    try:
        say("signing_in")
        api = _service(config, interactive=True, fresh=True, password=password)
        password = None
        if api.requires_2fa:
            say("need_code")
            code = stdin.readline().strip()
            if not re.fullmatch(r"\d{6}", code):
                say("failed", "cancelled")
                return 130
            say("verifying")
            if not api.validate_2fa_code(code):
                say("failed", "code_rejected")
                return 1
            if not api.is_trusted_session:
                api.trust_session()
        say("checking_device")
        if config.get("device_id") not in api.devices.devices:
            say("failed", "device_missing")
            return 8
        _mark_login_ok()
        say("done")
        return 0
    except Exception as exc:  # noqa: BLE001 - one kind, never a message (it may carry URLs/bodies)
        kind = classify_error(exc)
        # where it stopped, for the App's log: Apple's HTTP status, request path, exception types only
        say("failed", kind, http=_http_code(exc), at=_last_path["path"], chain=_error_chain(exc)[:4])
        return _LOGIN_FAILURE[kind][0]
    finally:
        lock.close()


def _error_chain(exc: BaseException) -> list[str]:
    """Exception type names along the cause chain (no messages: they may carry URLs/bodies)."""
    names, seen, link = [], set(), exc
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        names.append(type(link).__name__)
        link = link.__cause__ or link.__context__
    return names


def _http_code(exc: BaseException) -> int | None:
    """First Apple/HTTP status number on the cause chain (never a body): 421 expired vs 5xx outage."""
    seen, link = set(), exc
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        code = getattr(link, "code", None)
        if str(code).isdigit():
            return int(code)
        link = link.__cause__ or link.__context__
    return None


def _save_resume_diagnostic(stage: str, host: str, routed: bool | None, exc: BaseException | None) -> None:
    """Privacy-free metadata for the next fix: stage, Apple host, route, error types. No account,
    no URL path/query, no headers, no body, no token."""
    try:
        write_snapshot(STATE_DIR / "last-resume-diagnostic.json", {
            "at": time.time(), "stage": stage, "host": host, "via_global_edge": routed,
            "error_kind": classify_error(exc) if exc else None,
            "error_chain": _error_chain(exc) if exc else []})
    except OSError:
        pass


def resume(config: dict) -> int:
    """Interactive, run by her: finish the accountLogin that broke after 2FA, using the saved
    trusted session. No password, no 2FA, exactly one token request; then list devices."""
    print("续接已保存的可信会话：不需要密码和验证码，只向 Apple 发一次会话登录请求。", flush=True)
    if config.get("icloud_edge") == "global":
        use_global_edge()
        print("中国区原域名和证书不变，改经 Apple 全球边缘节点连接；这条路是否适用于你的中国区账号，以这次结果为准。",
              flush=True)
    stage, host, routed = "会话登录", "setup.icloud.com.cn", config.get("icloud_edge") == "global"
    try:
        try:
            api = _token_session(config)
        except SavedLoginMissing:
            print("没有找到可续接的可信会话，需要本人重新完整登录。")
            return 6
        print(f"正在完成会话登录（最多约 {sum(HTTP_TIMEOUT)} 秒）……", flush=True)
        # ponytail: private pyicloud==2.7.0 step (POST {setup}/accountLogin); re-check on upgrade
        api._authenticate_with_token()
        findme = ((getattr(api, "data", None) or {}).get("webservices") or {}).get("findme") or {}
        stage = "读取设备列表"
        host = (urllib.parse.urlsplit(str(findme.get("url") or "")).hostname or "").lower()
        routed = config.get("icloud_edge") == "global" and bool(_EDGE.fullmatch(host))
        print(f"登录成功。Find My 服务器：{host or '未知'}（{'经全球边缘' if routed else '直连'}）", flush=True)
        if config.get("icloud_edge") == "global" and host.endswith(".icloud.com.cn") and not routed:
            _save_resume_diagnostic(stage, host, routed, None)
            print("这个 Find My 服务器不在已验证的全球边缘范围内，为免直连超时，先停下，没有发请求。把上一行告诉 Codex。")
            return 7
        print("正在读取设备列表……", flush=True)
        for device_id, device in api.devices.devices.items():
            print(device_id, "|", getattr(device, "name", "?"), "|", getattr(device, "model_name", "?"))
        return 0
    except KeyboardInterrupt:
        print("\n已取消。")
        return 130
    except Exception as exc:  # noqa: BLE001 - one readable line, then stop; never fall back
        kind = classify_error(exc)
        code, message = _LOGIN_FAILURE[kind]
        print(f"{message}（类型：{kind}/{type(exc).__name__}）")
        print(f"出错阶段：{stage}；服务器：{host or '未知'}（{'经全球边缘' if routed else '直连'}）；"
              f"原因链：{' <- '.join(_error_chain(exc))}")
        _save_resume_diagnostic(stage, host, routed, exc)
        if kind == "auth":
            print("已保存的会话没能续接；不会改用密码或验证码重试。")
        return code


def auth_lost(snapshot: dict) -> bool:
    """A poll that failed on authentication: stop instead of re-logging in every minute
    (each attempt may push a verification prompt to her phone)."""
    return str(snapshot.get("error") or "").startswith("fetch_failed:auth:")


def probe(config: dict) -> int:
    """Interactive, with her present: print one raw fix of the chosen device to the
    terminal (never to a log) so the coordinate system can be checked against a known place."""
    api = _service(config)
    api.devices.refresh(locate=True)
    fix = normalize_fix(api.devices.devices[config["device_id"]].location, time.time())
    print(json.dumps(fix, ensure_ascii=False) if fix else "这台设备暂时没有有效定位。")
    return 0


def run(config_path: Path = CONFIG) -> int:
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    latest = STATE_DIR / "latest.json"
    config = read_config(config_path)
    if not runnable(config):
        log.info("location disabled_or_unconfigured; exiting")
        return 0
    try:
        api = _service(config)
        if api.requires_2fa or api.requires_2sa:
            raise RuntimeError("login_required")
    except Exception as exc:  # noqa: BLE001
        kind = classify_error(exc)
        log.warning("location login_failed kind=%s type=%s code=%s", kind, type(exc).__name__, _http_code(exc))
        write_snapshot(latest, {"generation": config["generation"], "device_id": config["device_id"],
                                "source_crs": config["source_crs"], "checked_at": time.time(),
                                "status": "network_error" if kind == "network" else "needs_login",
                                "error": f"login_failed:{kind}"})
        return 0  # ponytail: no automatic re-login against her main account; she switches on again
    key = os.environ.get("AMAP_KEY", "").strip()
    geocode = amap_geocoder(key) if key else None
    weather = open_meteo_weather()  # keyless; still waits for the district the geocoder names
    while not stop["flag"]:
        try:
            previous = json.loads(latest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = None

        def fetch():
            api.devices.refresh(locate=True)
            device = api.devices.devices[config["device_id"]]
            return device.data  # Return full device content dict (includes location and battery)

        live = read_config(config_path) or {}
        switch = live.get("travel_switch") if isinstance(live.get("travel_switch"), dict) else None
        snap = poll_once(config, previous, time.time(), fetch, geocode, weather, travel_switch=switch,
                         home=home_point())
        current = read_config(config_path)  # a late result never crosses a toggle
        if not runnable(current) or current["generation"] != config["generation"]:
            log.info("location config_changed; exiting without publishing")
            return 0
        if trip_ended(previous, snap):
            record = trip_record(snap["travel"])
            if record is not None:
                try:
                    append_trip(STATE_DIR / TRIPS_FILE, record)
                    log.info("location trip_recorded by=%s km=%s vehicle=%s", record["ended_by"], record["km"],
                             record["vehicle"] or "none")
                except OSError as exc:
                    log.warning("location trip_record_failed type=%s", type(exc).__name__)
        if auth_lost(snap):
            snap.update(status="needs_login")
            write_snapshot(latest, snap)
            log.warning("location login_lost; exiting")
            return 0
        write_snapshot(latest, snap)
        log.info("location poll status=%s error=%s", snap["status"], snap.get("error") or "none")
        for _ in range(POLL_SECONDS):
            if stop["flag"]:
                break
            time.sleep(1)
            if not runnable(read_config(config_path)):
                return 0
    return 0


def main(argv: list[str] | None = None) -> int:
    global STATE_DIR
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--state-dir", type=Path, default=STATE_DIR)
    parser.add_argument("--login", action="store_true")
    parser.add_argument("--login-pipe", action="store_true")
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--global-edge", action="store_true")
    args = parser.parse_args(argv)
    STATE_DIR = args.state_dir
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.login:
        return login(read_config(args.config) or {}, fresh=args.fresh)
    if args.login_pipe:
        logging.getLogger().setLevel(logging.WARNING)  # stdout is the stage protocol; stderr is discarded
        return login_pipe(read_config(args.config) or {})
    if args.probe:
        return probe(read_config(args.config) or {})
    if args.resume:
        config = read_config(args.config) or {}
        if args.global_edge:
            config["icloud_edge"] = "global"
        return resume(config)
    return run(args.config)


if __name__ == "__main__":
    sys.exit(main())
