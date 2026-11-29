"""Her latest location as current-turn context for the App text lane and, since 2026-10-19, the phone lane."""
from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

CONFIG = Path("/etc/tillyouwake-location/config.json")
LATEST = Path("/var/lib/tillyouwake-location/latest.json")
PLACES = Path("/etc/tillyouwake-location/places.json")
FRESH_SECONDS = 300
GOOD_ACCURACY_M = 100
WEATHER_FRESH_SECONDS = 2 * 3600  # a sky reading older than this is not worth telling
ADDRESS_REUSE_M = 100
TRAVEL_ADDRESS_REUSE_M = 5000  # on the road the address is from the last minute's point, kilometres back
SH = ZoneInfo("Asia/Shanghai")
CRS_LABEL = {"wgs84": "WGS-84", "gcj02": "GCJ-02"}


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _distance_m(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6371008.8 * math.asin(min(1.0, math.sqrt(a)))


def current(config: Any, snapshot: Any) -> dict | None:
    """The snapshot when location is on and it belongs to this generation/device, else None.

    Returns ``{}`` when switched on but no usable sample of this generation exists yet.
    """
    if not isinstance(config, dict) or config.get("enabled") is not True:
        return None
    if (not isinstance(snapshot, dict) or snapshot.get("generation") != config.get("generation")
            or snapshot.get("device_id") != config.get("device_id")
            or snapshot.get("source_crs") != config.get("source_crs")
            or not isinstance(snapshot.get("sampled_at"), (int, float))):
        return {}
    return snapshot


def load_places(path: Path | None = None) -> list:
    """Her named places (name + centre + radius); unreadable or malformed entries are ignored."""
    data = _load(path or PLACES)
    items = data.get("places") if isinstance(data, dict) else None
    return [p for p in items if isinstance(p, dict) and isinstance(p.get("name"), str)
            and all(isinstance(p.get(k), (int, float)) for k in ("lat", "lon", "radius_m"))] \
        if isinstance(items, list) else []


def place_names(snapshot: dict, places: list) -> list:
    """Names of saved places this fix lies inside; a fix whose error exceeds a place's radius never names it."""
    acc = float(snapshot.get("accuracy_m") or 0)
    lat, lon = float(snapshot["latitude"]), float(snapshot["longitude"])
    return [p["name"] for p in places if p.get("crs") == snapshot.get("source_crs") and acc <= p["radius_m"]
            and _distance_m(p["lat"], p["lon"], lat, lon) <= p["radius_m"]]


def _when(ts: float, now: float) -> str:
    moment = dt.datetime.fromtimestamp(ts, SH)
    today = dt.datetime.fromtimestamp(now, SH).date()
    return moment.strftime("%H:%M" if moment.date() == today else "%m月%d日 %H:%M")


def format_location(snapshot: dict | None, now: float, places: list | None = None) -> str:
    if snapshot is None:
        return ""
    if not snapshot:
        return "[位置] 当前位置暂不可用。"
    lat, lon = float(snapshot["latitude"]), float(snapshot["longitude"])
    crs = CRS_LABEL.get(snapshot.get("source_crs"), str(snapshot.get("source_crs")))
    coords = f"{lat:.6f},{lon:.6f}（{crs}）"
    addr = snapshot.get("address") or {}
    near = None
    if addr.get("text") and addr.get("crs") == snapshot.get("source_crs"):
        if _distance_m(addr["lat"], addr["lon"], lat, lon) <= ADDRESS_REUSE_M:
            near = str(addr["text"])[:200]
    when = _when(float(snapshot["sampled_at"]), now)
    if now - float(snapshot["sampled_at"]) > FRESH_SECONDS:
        return f"[位置] 最后已知：{near or coords}；设备定位：{when}，已超过 5 分钟，不能据此判断现在仍在这里。"
    accuracy = float(snapshot.get("accuracy_m") or 0)
    travel = snapshot.get("travel") if isinstance(snapshot.get("travel"), dict) else None
    if travel and travel.get("active"):
        return _format_travel(snapshot, travel, addr, lat, lon, when, accuracy, now)
    head = f"附近：{near}" if near else "地址未更新"
    names = place_names(snapshot, places or [])
    if len(names) == 1:
        head += f"；常用地点：「{names[0]}」附近"
    elif names:
        head += "；常用地点：" + "".join(f"「{n}」" for n in names) + "都在附近，分不清是哪个"
    text = f"[位置] {head}；坐标：{coords}；设备定位：{when}；误差约{round(accuracy)}米"
    # Battery level and charging status (only when fresh, within 1 hour)
    battery = snapshot.get("battery") if isinstance(snapshot.get("battery"), dict) else None
    if battery and isinstance(battery.get("at"), (int, float)) and now - float(battery["at"]) <= 3600:
        level = battery.get("level")
        if isinstance(level, (int, float)):
            level_pct = round(level * 100)
            text += f"；电量 {level_pct}%"
            if battery.get("charging") is True:
                text += "（充电中）"
    text += "。"
    if accuracy > GOOD_ACCURACY_M:
        text = text[:-1] + "，误差较大，不可靠。"
    return text


def _battery_part(snapshot: dict, now: float) -> str:
    battery = snapshot.get("battery") if isinstance(snapshot.get("battery"), dict) else None
    if not (battery and isinstance(battery.get("at"), (int, float)) and now - float(battery["at"]) <= 3600):
        return ""
    level = battery.get("level")
    if not isinstance(level, (int, float)):
        return ""
    return f"；电量 {round(level * 100)}%" + ("（充电中）" if battery.get("charging") is True else "")


def _format_travel(snapshot: dict, travel: dict, addr: dict, lat: float, lon: float, when: str,
                   accuracy: float, now: float) -> str:
    """在路上 (her 2026-11-26 ask): where she is, how fast and which way, the city she just left, when.
    On the road the address may be a few kilometres behind the fix and still worth naming."""
    near = None
    if addr.get("text") and addr.get("crs") == snapshot.get("source_crs"):
        if _distance_m(addr["lat"], addr["lon"], lat, lon) <= TRAVEL_ADDRESS_REUSE_M:
            near = str(addr["text"])[:200]
    # 11-29: the collector also guesses the vehicle, keeps the cities passed and notices the ride home.
    vehicle = {"高铁": "高铁", "车": "大巴或普铁", "飞机": "飞机"}.get(str(travel.get("vehicle") or ""), "")
    homeward = bool(travel.get("homeward"))
    parts = [("回家路上" if homeward else "在路上") + ("（她自己点的）" if travel.get("mode") == "manual" else "")
             + (f"，坐的是{vehicle}" if vehicle else ""),
             f"附近：{near}" if near else "地址未更新"]
    speed = travel.get("speed_kmh")
    if isinstance(speed, (int, float)) and isinstance(travel.get("speed_at"), (int, float)) \
            and now - float(travel["speed_at"]) <= FRESH_SECONDS:
        pace = f"约 {round(float(speed))} km/h" if speed >= 1 else "暂时停着"
        if speed >= 1 and travel.get("heading"):
            pace += f" 往{travel['heading']}"
        parts.append(pace)
    if travel.get("left_city") and isinstance(travel.get("entered_at"), (int, float)):
        parts.append(f"刚过{travel['left_city']}（{_when(float(travel['entered_at']), now)} 进{travel.get('entered_city') or '下一个市'}）")
    elif travel.get("start_city"):
        parts.append(f"从{travel['start_city']}出发")
    route = travel.get("route") if isinstance(travel.get("route"), list) else []
    cities = [s.get("city") for s in route if isinstance(s, dict) and isinstance(s.get("city"), str) and s.get("city")]
    if len(cities) > 2:
        parts.append("一路经过" + "、".join(cities[1:-1]))
    home_km = travel.get("home_km")
    if homeward and isinstance(home_km, (int, float)) and home_km >= 1:
        parts.append(f"离宿舍还有约 {round(float(home_km))} 公里")
    parts.append(f"设备定位：{when}；误差约{round(accuracy)}米")
    return "[位置] " + "；".join(parts) + _battery_part(snapshot, now) + "。"


def _deg(value: Any) -> str:
    try:
        return f"{round(float(value))}°"
    except (TypeError, ValueError):
        return ""


def format_weather(snapshot: dict | None, now: float) -> str:
    """The sky over her district, from the collector's AMap reading beside the address (since 2026-10-22,
    the shared-weather line she asked for). Empty when there is none or it is hours old."""
    weather = snapshot.get("weather") if isinstance(snapshot, dict) else None
    if not isinstance(weather, dict) or not weather.get("text"):
        return ""
    fetched = float(weather.get("fetched_at") or 0)
    if now - fetched > WEATHER_FRESH_SECONDS:
        return ""
    parts = [f"{weather.get('city') or '她那儿'} {weather['text']}"]
    temp = _deg(weather.get("temp"))
    if temp:
        parts[0] += f" {temp}"
    if weather.get("humidity") is not None:
        parts.append(f"湿度{round(float(weather['humidity']))}%")
    if weather.get("wind_dir") and weather.get("wind_power"):
        parts.append(f"{weather['wind_dir']}风{weather['wind_power']}级")
    days = [d for d in (weather.get("days") or []) if isinstance(d, dict)]
    today = dt.datetime.fromtimestamp(now, SH).date().isoformat()
    for d in days[:2]:
        label = "今天" if d.get("date") == today else "明天" if d.get("date") == (dt.date.fromisoformat(today) + dt.timedelta(days=1)).isoformat() else d.get("date", "")[5:]
        sky = d.get("day", "") if d.get("day") == d.get("night") else f"{d.get('day', '')}转{d.get('night', '')}"
        parts.append(f"{label}{sky} {_deg(d.get('high'))}/{_deg(d.get('low'))}")
    reported = weather.get("reported_at")
    tail = f"（{_when(float(reported), now)} 实况）" if isinstance(reported, (int, float)) else ""
    return "[天气] " + "；".join(parts) + "。" + tail


def pre_llm_call(*_args: Any, platform: Any = None, app_lane: Any = None, **_kwargs: Any) -> dict | None:
    # Both App lanes: her typed turns and each turn of a call (she asked for calls to carry it too).
    if str(getattr(platform, "value", platform) or "").lower() != "tillyouwake_app" or app_lane not in {"text", "phone", "short"}:
        return None
    import time
    now = time.time()
    snapshot = current(_load(CONFIG), _load(LATEST))
    text = format_location(snapshot, now, load_places())
    sky = format_weather(snapshot, now)
    text = "\n".join(part for part in (text, sky) if part)
    return {"context": text} if text else None


def register(ctx: Any) -> None:
    ctx.register_hook("pre_llm_call", pre_llm_call)


__all__ = ["register", "pre_llm_call", "format_location", "format_weather", "current", "load_places", "place_names"]
