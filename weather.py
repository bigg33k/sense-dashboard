"""Weather Underground personal weather station (PWS) data via the official PWS API.

Needs an API key (free for PWS owners: wunderground.com -> Member Settings -> API Keys),
set as WU_API_KEY or saved in .wu_api_key. Pick the station in the dashboard's Settings (or WU_STATION).
"""

import os
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from typing import Optional
from zoneinfo import ZoneInfo

import requests

from diskcache import DiskCache

BASE = "https://api.weather.com/v2/pws/"
CURRENT_TTL = 300  # stations report every few minutes
TODAY_TTL = 600
TIMEOUT = 10
RATE_PER_MINUTE = 25  # free PWS keys allow 30 calls/minute


def month_chunks(start: date, end: date):
    """Yield (first, last) calendar-month chunks covering start..end inclusive (the API caps ranges at 31 days)."""
    d = start.replace(day=1)
    while d <= end:
        nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        yield d, nxt - timedelta(days=1)
        d = nxt


KEY_FILE = Path(__file__).resolve().parent / ".wu_api_key"


def _key_from_file() -> str:
    try:
        return KEY_FILE.read_text().strip()
    except OSError:
        return ""


class WeatherError(Exception):
    pass


class PWSWeather:
    def __init__(self, station: Optional[str] = None, api_key: Optional[str] = None, units: Optional[str] = None,
                 hdd_base: Optional[float] = None):
        self.station = station or os.environ.get("WU_STATION", "")
        self.api_key = api_key or os.environ.get("WU_API_KEY", "") or _key_from_file()
        self.units = units or os.environ.get("WU_UNITS", "e")  # e = imperial (°F), m = metric (°C)
        self._units_key = {"e": "imperial", "m": "metric", "h": "uk_hybrid", "s": "metric_si"}.get(self.units, "imperial")
        self.http = requests.Session()
        self.lock = threading.Lock()
        self._cache: dict = {}  # key -> (fetched_at, value)
        self._calls: deque = deque()
        self._rate_lock = threading.Lock()
        self._daily_disk = DiskCache(f"wu_daily_{self.station}_{self.units}")
        base = hdd_base if hdd_base is not None else os.environ.get("HDD_BASE")
        self.hdd_base = float(base) if base not in (None, "") else (18.0 if self.temp_unit == "°C" else 65.0)

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.station)

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)

    @property
    def temp_unit(self) -> str:
        return "°C" if self.units in ("m", "s", "h") else "°F"

    def _get(self, path: str, **params):
        if not self.api_key:
            raise WeatherError("Weather is off: set WU_API_KEY to your Weather Underground API key.")
        if not self.station:
            raise WeatherError("Weather is off: choose a weather station in Settings.")
        params.update(stationId=self.station, format="json", units=self.units, apiKey=self.api_key)
        self._throttle()
        try:
            resp = self.http.get(BASE + path, params=params, timeout=TIMEOUT)
        except requests.RequestException as e:
            raise WeatherError(f"Weather Underground unreachable: {type(e).__name__}") from e
        if resp.status_code == 204:
            return {"observations": []}  # no data for that date
        if resp.status_code in (401, 403):
            raise WeatherError("Weather Underground rejected the API key (WU_API_KEY).")
        if resp.status_code != 200:
            raise WeatherError(f"Weather Underground returned HTTP {resp.status_code}.")
        return resp.json()

    def _throttle(self):
        """Stay under the key's per-minute call limit."""
        with self._rate_lock:
            while True:
                now = time.time()
                while self._calls and now - self._calls[0] > 60:
                    self._calls.popleft()
                if len(self._calls) < RATE_PER_MINUTE:
                    self._calls.append(now)
                    return
                time.sleep(60 - (now - self._calls[0]) + 0.1)

    def _cached(self, key, ttl, fn):
        with self.lock:
            hit = self._cache.get(key)
            if hit and (ttl is None or time.time() - hit[0] < ttl):
                return hit[1]
        value = fn()
        with self.lock:
            self._cache[key] = (time.time(), value)
        return value

    def _units(self, obs: dict) -> dict:
        return obs.get(self._units_key) or {}

    @staticmethod
    def _when(obs: dict) -> Optional[datetime]:
        if isinstance(obs.get("epoch"), (int, float)):
            return datetime.fromtimestamp(obs["epoch"], timezone.utc)
        for k in ("obsTimeUtc",):
            if obs.get(k):
                try:
                    return datetime.fromisoformat(obs[k].replace("Z", "+00:00"))
                except ValueError:
                    pass
        return None

    def current(self) -> dict:
        def fetch():
            obs = (self._get("observations/current").get("observations") or [{}])[0]
            u = self._units(obs)
            when = self._when(obs)
            return {
                "station": self.station,
                "neighborhood": obs.get("neighborhood"),
                "observed_at": when.isoformat() if when else None,
                "temp": u.get("temp"),
                "heat_index": u.get("heatIndex"),
                "wind_chill": u.get("windChill"),
                "humidity": obs.get("humidity"),
                "wind_speed": u.get("windSpeed"),
                "precip_total": u.get("precipTotal"),
                "solar_radiation": obs.get("solarRadiation"),
                "unit": self.temp_unit,
                "lat": obs.get("lat"),
                "lon": obs.get("lon"),
            }

        return self._cached(("current",), CURRENT_TTL, fetch)

    def hourly(self, day: date, tz: ZoneInfo, today: date) -> dict:
        """Average temperature per local hour of `day` at the station."""

        def fetch():
            if day == today:
                # history/* covers completed days; today's hours come from the 7-day feed.
                data = self._get("observations/hourly/7day")
            else:
                data = self._get("history/hourly", date=day.strftime("%Y%m%d"))
            buckets = {}
            for obs in data.get("observations") or []:
                when = self._when(obs)
                if not when:
                    continue
                local = when.astimezone(tz)
                if local.date() != day:
                    continue
                u = self._units(obs)
                t = u.get("tempAvg", u.get("temp"))
                if isinstance(t, (int, float)):
                    b = buckets.setdefault(local.hour, {"temp": [], "high": [], "low": []})
                    b["temp"].append(t)
                    if isinstance(u.get("tempHigh"), (int, float)):
                        b["high"].append(u["tempHigh"])
                    if isinstance(u.get("tempLow"), (int, float)):
                        b["low"].append(u["tempLow"])
            hours = [
                {
                    "local_hour": h,
                    "temp": round(mean(b["temp"]), 1),
                    "high": max(b["high"]) if b["high"] else None,
                    "low": min(b["low"]) if b["low"] else None,
                }
                for h, b in sorted(buckets.items())
            ]
            temps = [h["temp"] for h in hours]
            return {
                "date": day.isoformat(),
                "station": self.station,
                "unit": self.temp_unit,
                "hours": hours,
                "avg": round(mean(temps), 1) if temps else None,
                "high": max((h["high"] if h["high"] is not None else h["temp"]) for h in hours) if hours else None,
                "low": min((h["low"] if h["low"] is not None else h["temp"]) for h in hours) if hours else None,
            }

        # Past days are final, so they are cached for the life of the server.
        return self._cached(("hourly", day.isoformat()), TODAY_TTL if day == today else None, fetch)

    # ---------- forecast ----------

    def forecast(self) -> list:
        """Daily forecast highs/lows for the station's location (PWS keys include the 5-day daily forecast)."""

        def fetch():
            cur = self.current()
            if cur.get("lat") is None or cur.get("lon") is None:
                raise WeatherError("The station doesn't report its location, so there's no forecast.")
            self._throttle()
            try:
                resp = self.http.get(
                    "https://api.weather.com/v3/wx/forecast/daily/5day",
                    params={
                        "geocode": f"{cur['lat']:.2f},{cur['lon']:.2f}",
                        "format": "json",
                        "units": self.units,
                        "language": "en-US",
                        "apiKey": self.api_key,
                    },
                    timeout=TIMEOUT,
                )
            except requests.RequestException as e:
                raise WeatherError(f"Weather Underground unreachable: {type(e).__name__}") from e
            if resp.status_code in (401, 403):
                raise WeatherError("This API key can't read the forecast.")
            if resp.status_code != 200:
                raise WeatherError(f"Forecast returned HTTP {resp.status_code}.")
            j = resp.json()

            def col(name, i):
                v = j.get(name) or []
                return v[i] if i < len(v) else None

            days = []
            for i, when in enumerate(j.get("validTimeLocal") or []):
                days.append(
                    {
                        "date": when[:10],
                        # Calendar-day values cover midnight to midnight, as degree days do.
                        "high": col("calendarDayTemperatureMax", i) if col("calendarDayTemperatureMax", i) is not None else col("temperatureMax", i),
                        "low": col("calendarDayTemperatureMin", i) if col("calendarDayTemperatureMin", i) is not None else col("temperatureMin", i),
                        "narrative": col("narrative", i),
                    }
                )
            return days

        return self._cached(("forecast",), 1800, fetch)

    # ---------- daily summaries & heating degree days ----------

    def _month_daily(self, first: date, last: date, yesterday: date) -> dict:
        """Daily {high, low, avg} for one calendar month, keyed by ISO date. Only days up to yesterday."""
        last = min(last, yesterday)
        key = first.isoformat()
        complete = last == (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        if complete and (hit := self._daily_disk.get(key)):
            return hit

        def fetch():
            data = self._get("history/daily", startDate=first.strftime("%Y%m%d"), endDate=last.strftime("%Y%m%d"))
            days = {}
            for obs in data.get("observations") or []:
                local = (obs.get("obsTimeLocal") or "")[:10]
                u = self._units(obs)
                hi, lo = u.get("tempHigh"), u.get("tempLow")
                if local and isinstance(hi, (int, float)) and isinstance(lo, (int, float)):
                    days[local] = {"high": hi, "low": lo, "avg": u.get("tempAvg")}
            return days

        days = self._cached(("daily", key, last.isoformat()), TODAY_TTL, fetch)
        # An empty month may be a passing problem, so it is only kept for a few minutes.
        if complete and days:
            self._daily_disk.put(key, days)
        return days

    def daily(self, start: date, end: date, today: date) -> dict:
        """Daily temperature summaries for start..end (inclusive, completed days only)."""
        yesterday = today - timedelta(days=1)
        end = min(end, yesterday)
        out: dict = {}
        if start > end:
            return out
        for first, last in month_chunks(start, end):
            out.update(self._month_daily(first, last, yesterday))
        return {k: v for k, v in out.items() if start.isoformat() <= k <= end.isoformat()}

    def hdd_of(self, rec: dict) -> float:
        return max(0.0, self.hdd_base - (rec["high"] + rec["low"]) / 2)

    def degree_hours(self, day: date, tz, today: date, upto_hour: int) -> tuple:
        """Heating degree days from hourly temps for hours before upto_hour: (hdd, hours with data)."""
        hours = [h for h in self.hourly(day, tz, today)["hours"] if h["local_hour"] < upto_hour]
        return sum(max(0.0, self.hdd_base - h["temp"]) for h in hours) / 24, len(hours)

    def hdd_between(self, t0: datetime, t1: datetime, tz, today: date) -> dict:
        """Heating degree days from local time t0 (a midnight) to t1.

        Whole days come from daily summaries; the partial last day from hourly readings.
        """
        d0, d1 = t0.astimezone(tz).date(), t1.astimezone(tz)
        whole_end = d1.date() - timedelta(days=1)
        daily = self.daily(d0, whole_end, today) if d0 <= whole_end else {}
        total = sum(self.hdd_of(r) for r in daily.values())
        want = max(0, (whole_end - d0).days + 1)
        partial_hours = d1.hour
        got_hours = 0
        if partial_hours:
            dh, got_hours = self.degree_hours(d1.date(), tz, today, partial_hours)
            total += dh
        return {
            "hdd": round(total, 1),
            "days": len(daily),
            "days_expected": want,
            "partial_hours": got_hours,
            "partial_hours_expected": partial_hours,
        }
