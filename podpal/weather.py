"""
The weather outside the Coffee House window.

GET /geo/weather  ->  {"sky": "snow", "temp_f": 31, "temp_c": -1, "day": false}

Where the visitor is comes from CloudFront: requests to www.podblendz.com/geo/*
are passed to this backend with the CloudFront-Viewer-Latitude and
CloudFront-Viewer-Longitude headers (city-level, worked out from the IP address).
Nothing about the visitor is stored or logged. Coordinates are rounded to about
10 km before the lookup, and the weather is cached for 30 minutes per area.

Weather data: MET Norway (api.met.no), free under CC BY 4.0, which requires
credit with a link to the license, gzip support, an identifying User-Agent,
and no repeat request for the same spot before the Expires time MET sends.

If the headers are missing (request did not come through CloudFront) or the
lookup fails, the answer is {} and the window falls back to the season clips.
"""

import gzip
import json
import time
import urllib.request
from email.utils import parsedate_to_datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()

MET_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={lat}&lon={lon}"
USER_AGENT = "PodBlendz/1.0 (https://www.podblendz.com; carl@podblendz.com)"
CACHE_SECONDS = 30 * 60
_cache = {}  # (lat, lon) -> (expires_at, answer)


def _sky(symbol):
    """MET symbol codes (e.g. 'lightsnowshowers_night') -> one of our window clips."""
    s = (symbol or "").lower()
    if "thunder" in s:
        return "storm"
    if "snow" in s or "sleet" in s:
        return "snow"
    if "rain" in s:
        return "rain"
    if "fog" in s:
        return "fog"
    if s.startswith("clearsky") or s.startswith("fair"):
        return "clear"
    if "cloudy" in s:
        return "cloudy"
    return ""


def _lookup(lat, lon):
    """Returns (answer, expires_at). Follows MET's terms: identify ourselves, accept
    gzip, and never ask again for the same spot before their Expires time."""
    req = urllib.request.Request(MET_URL.format(lat=lat, lon=lon),
                                 headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"})
    with urllib.request.urlopen(req, timeout=6) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding", "").lower() == "gzip":
            raw = gzip.decompress(raw)
        expires = time.time() + CACHE_SECONDS
        try:
            expires = max(expires, parsedate_to_datetime(r.headers.get("Expires")).timestamp())
        except Exception:
            pass
    data = json.loads(raw)
    now = data["properties"]["timeseries"][0]["data"]
    temp_c = now["instant"]["details"].get("air_temperature")
    nxt = now.get("next_1_hours") or now.get("next_6_hours") or {}
    symbol = (nxt.get("summary") or {}).get("symbol_code", "")
    answer = {"sky": _sky(symbol)}
    if temp_c is not None:
        answer["temp_c"] = round(temp_c)
        answer["temp_f"] = round(temp_c * 9 / 5 + 32)
    if symbol.endswith("_day"):
        answer["day"] = True
    elif symbol.endswith("_night") or symbol.endswith("_polartwilight"):
        answer["day"] = False
    return answer, expires


@router.get("/geo/weather")
def window_weather(request: Request):
    headers = {"Cache-Control": "private, max-age=900"}
    try:
        lat = round(float(request.headers.get("cloudfront-viewer-latitude", "")), 1)
        lon = round(float(request.headers.get("cloudfront-viewer-longitude", "")), 1)
    except ValueError:
        return JSONResponse({}, headers=headers)

    key = (lat, lon)
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return JSONResponse(hit[1], headers=headers)
    try:
        answer, expires = _lookup(lat, lon)
    except Exception:
        # keep serving a stale answer if we have one (and wait before asking again);
        # otherwise the season clips take over
        _cache[key] = (time.time() + 600, hit[1] if hit else {})
        return JSONResponse(hit[1] if hit else {}, headers=headers)
    if len(_cache) > 5000:
        _cache.clear()
    _cache[key] = (expires, answer)
    return JSONResponse(answer, headers=headers)
