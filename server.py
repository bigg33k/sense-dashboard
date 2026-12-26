"""Local web dashboard for a Sense Energy Monitor, built on the sense_energy library.

Run:  python server.py          (then open http://127.0.0.1:8765)

Sign in from the page itself (MFA supported), or set SENSE_EMAIL / SENSE_PASSWORD.
The session tokens (not your password) are cached in .sense_auth.json so a restart
does not need to sign in again. The server only listens on localhost.
"""

import argparse
import base64
import hashlib
import ipaddress
import json
import os
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse, urlsplit
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
# sense_energy comes from pip; SENSE_LIB_PATH points at a local checkout instead (for library development).
if os.environ.get("SENSE_LIB_PATH"):
    sys.path.insert(0, os.environ["SENSE_LIB_PATH"])

from sense_energy import (  # noqa: E402
    Scale,
    Senseable,
    SenseAuthenticationException,
    SenseMFARequiredException,
    TREND_SCALES,
)
from sense_energy.sense_api import API_URL  # noqa: E402

from diskcache import DiskCache  # noqa: E402
from version import __version__  # noqa: E402
from weather import PWSWeather, WeatherError, month_chunks  # noqa: E402

SETTINGS_FILE = HERE / ".settings.json"


def load_settings() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text())
    except (OSError, ValueError):
        return {}


def make_weather(settings: dict) -> PWSWeather:
    return PWSWeather(
        station=settings.get("station"),
        units=settings.get("units") or "e",
        hdd_base=settings.get("hdd_base"),
    )


WEATHER = make_weather(load_settings())
AUTH_FILE = HERE / ".sense_auth.json"
LAST_YEAR_TTL = 6 * 3600  # last year's numbers don't change; refetch only as "today" moves
STATIC_DIR = HERE / "static"
TREND_TTL = 300  # seconds between trend refreshes from the Sense API
HOURLY_TTL = 300
REALTIME_RATE_LIMIT = 15  # seconds; the library returns cached data in between
MAX_BODY = 64 * 1024  # bytes; the page only posts small JSON objects


def write_private(path: Path, text: str) -> None:
    """Replace a file with one that only this user could ever read, even while it's being written."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)
    tmp.replace(path)


class SenseClient(Senseable):
    """Senseable that reports when it has swapped its tokens for new ones."""

    on_renew = None

    def renew_auth(self):
        super().renew_auth()
        if self.on_renew:
            self.on_renew(self)


class Dashboard:
    """Holds one Senseable session and caches what the page asks for."""

    def __init__(self):
        self.lock = threading.RLock()
        self.sense = None
        self.pending = None  # Senseable waiting on an MFA code
        self._trends = None
        self._trends_at = 0.0
        self._hourly = {}  # date iso -> (fetched_at, payload)
        self._last_year = {}  # (scale, date) -> (fetched_at, (usage, solar))
        self._month_usage_mem = {}  # month iso -> (fetched_at, {date iso: kWh})
        self._usage_disk = DiskCache("sense_daily")

    # ---------- auth ----------

    def _new_client(self, device_id=None):
        client = SenseClient(device_id=device_id)
        client.rate_limit = REALTIME_RATE_LIMIT
        client.on_renew = self._renewed
        return client

    def _finish_login(self, client):
        self.sense = client
        self.pending = None
        self._trends = None
        self._hourly = {}
        self._last_year = {}
        client.get_monitor_data()
        self._save_auth()

    def _renewed(self, client):
        # The old refresh token may stop working, so a restart needs the new one.
        if client is self.sense:
            self._save_auth()

    def _save_auth(self):
        s = self.sense
        data = {
            "access_token": s.sense_access_token,
            "user_id": s.sense_user_id,
            "device_id": s.device_id,
            "refresh_token": s.refresh_token,
            "monitor_id": s.sense_monitor_id,
        }
        write_private(AUTH_FILE, json.dumps(data))

    def restore(self):
        """Resume a cached session, or sign in from environment variables."""
        with self.lock:
            if AUTH_FILE.exists():
                try:
                    data = json.loads(AUTH_FILE.read_text())
                    client = self._new_client(data["device_id"])
                    client.load_auth(
                        data["access_token"], data["user_id"], data["device_id"], data["refresh_token"]
                    )
                    client.set_monitor_id(data["monitor_id"])
                    self._finish_login(client)
                    print("Resumed cached Sense session.")
                    return
                except Exception as e:  # stale or broken cache: fall through
                    print(f"Cached session unusable ({e}); sign in again.")
                    self.sense = None
            email, password = os.environ.get("SENSE_EMAIL"), os.environ.get("SENSE_PASSWORD")
            if email and password:
                try:
                    result = self.login(email, password)
                    print("Signed in from environment." if result["ok"] else "MFA code needed: enter it in the page.")
                except Exception as e:
                    print(f"Sign-in from environment failed: {e}")

    def login(self, email, password):
        with self.lock:
            client = self._new_client()
            try:
                client.authenticate(email, password)
            except SenseMFARequiredException:
                self.pending = client
                return {"ok": False, "mfa_required": True}
            self._finish_login(client)
            return {"ok": True}

    def validate_mfa(self, code):
        with self.lock:
            if not self.pending:
                raise SenseAuthenticationException("No sign-in is waiting for a code.")
            self.pending.validate_mfa(code)
            self._finish_login(self.pending)
            return {"ok": True}

    def logout(self):
        with self.lock:
            if self.sense:
                try:
                    # Not self.sense.logout(): it doesn't send the token, so Sense can't tell which session to end.
                    self.sense.s.get(API_URL + "logout", headers=self.sense.headers, timeout=self.sense.api_timeout)
                except Exception:
                    pass
            self.sense = None
            self.pending = None
            AUTH_FILE.unlink(missing_ok=True)

    def require(self):
        if not self.sense:
            raise SenseAuthenticationException("Not signed in.")
        return self.sense

    # ---------- data ----------

    def status(self):
        with self.lock:
            if not self.sense:
                return {"authenticated": False, "mfa_pending": self.pending is not None, "version": __version__}
            m = self.sense._monitor or {}
            return {
                "authenticated": True,
                "version": __version__,
                "monitor_id": self.sense.sense_monitor_id,
                "time_zone": self.sense.time_zone,
                "solar_configured": bool(m.get("solar_configured")),
                "weather": {
                    "configured": WEATHER.configured,
                    "has_key": WEATHER.has_key,
                    "station": WEATHER.station,
                    "unit": WEATHER.temp_unit,
                    "hdd_base": WEATHER.hdd_base,
                },
            }

    def realtime(self):
        with self.lock:
            s = self.require()
            s.update_realtime()
            raw = s.get_realtime() or {}
            names = {d.id: d for d in s.devices}
            devices = []
            for d in raw.get("devices", []) or []:
                known = names.get(d.get("id"))
                devices.append(
                    {
                        "id": d.get("id"),
                        "name": d.get("name") or (known.name if known else d.get("id")),
                        "icon": d.get("icon") or (known.icon if known else ""),
                        "w": float(d.get("w", 0) or 0),
                    }
                )
            devices.sort(key=lambda d: d["w"], reverse=True)
            return {
                "fetched_at": datetime.fromtimestamp(s.last_realtime_call, timezone.utc).isoformat(),
                "power_w": s.active_power,
                "solar_w": s.active_solar_power,
                "voltage": s.active_voltage,
                "hz": s.active_frequency,
                "grid_w": raw.get("grid_w"),
                "devices": devices,
            }

    def trends(self, force=False):
        with self.lock:
            s = self.require()
            if force or not self._trends or time.time() - self._trends_at > TREND_TTL:
                s.update_trend_data()
                scales = {}
                for scale in TREND_SCALES:
                    scales[scale.name] = {
                        "start": (st.isoformat() if (st := s.trend_start(scale)) else None),
                        "usage": s.get_stat(scale, "consumption"),
                        "production": s.get_stat(scale, "production"),
                        "from_grid": s.get_stat(scale, "from_grid"),
                        "to_grid": s.get_stat(scale, "to_grid"),
                        "net_production": s.get_stat(scale, "net_production"),
                        "solar_powered": s.get_stat(scale, "solar_powered"),
                        "devices": sorted(
                            (
                                {"id": d.id, "name": d.name, "kwh": d.energy_kwh[scale]}
                                for d in s.devices
                                if d.energy_kwh[scale] > 0
                            ),
                            key=lambda d: d["kwh"],
                            reverse=True,
                        ),
                    }
                self._trends = {"fetched_at": datetime.now(timezone.utc).isoformat(), "scales": scales}
                self._trends_at = time.time()
            return self._trends

    def hourly(self, day: str | None):
        with self.lock:
            s = self.require()
            tz = ZoneInfo(s.time_zone) if s.time_zone else timezone.utc
            today = datetime.now(tz).date()
            target = date.fromisoformat(day) if day else today
            if target > today:
                raise ValueError("That day has not happened yet.")
            key = target.isoformat()
            cached = self._hourly.get(key)
            # Past days do not change; today's hours keep growing.
            ttl = HOURLY_TTL if target == today else 86400
            if not cached or time.time() - cached[0] > ttl:
                noon = datetime(target.year, target.month, target.day, 12, tzinfo=tz)
                hours = s.get_hourly_trends(noon.astimezone(timezone.utc))
                payload = {
                    "date": key,
                    "time_zone": str(tz),
                    "hours": [
                        {
                            "start": h.start.isoformat(),
                            "local_hour": h.start.astimezone(tz).hour,
                            "consumption": h.consumption,
                            "production": h.production,
                            "net_production": h.net_production,
                        }
                        for h in sorted(hours.values(), key=lambda h: h.start)
                    ],
                }
                self._hourly[key] = (time.time(), payload)
                cached = self._hourly[key]
            return cached[1]

    # ---------- last year ----------

    def tz(self):
        s = self.require()
        return ZoneInfo(s.time_zone) if s.time_zone else timezone.utc

    def hourly_compare(self, day: str | None):
        """The day's hours plus the same calendar date one year earlier."""
        with self.lock:
            result = dict(self.hourly(day))
            result["last_year"] = self.hourly(year_ago(date.fromisoformat(result["date"])).isoformat())
            return result

    def _raw_period(self, scale: Scale, dt: datetime, with_solar: bool = True):
        """Fetch a period's raw usage (and solar) response without touching the library's stored trends."""
        s = self.require()
        if not s._monitor:
            s.get_monitor_data()
        start = s._format_trend_start(dt)
        base = f"app/monitors/{s.sense_monitor_id}/history/usage"
        usage = s._api_call(f"{base}?scale={scale.name}&start={start}")
        solar = None
        if with_solar and s._monitor.get("solar_configured"):
            solar = s._api_call(f"{base}/solar?scale={scale.name}&start={start}")
        return usage, solar

    # ---------- daily usage & comparisons ----------

    def _month_usage(self, first: date, tz, today: date) -> dict:
        """kWh per local day of one calendar month, from the MONTH breakdown."""
        nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        complete = nxt <= today
        key = f"{self.require().sense_monitor_id}:{first.isoformat()}"
        if complete and (hit := self._usage_disk.get(key)):
            return hit
        mem = self._month_usage_mem.get(key)
        if mem and time.time() - mem[0] < HOURLY_TTL:
            return mem[1]
        mid = datetime(first.year, first.month, 15, 12, tzinfo=tz).astimezone(timezone.utc)
        usage, _ = self._raw_period(Scale.MONTH, mid, with_solar=False)
        days = {}
        try:
            start = datetime.fromisoformat(usage["start"].replace("Z", "+00:00")).astimezone(tz).date()
        except (KeyError, ValueError, AttributeError):
            start = first
        values = (usage.get("consumption") or {}).get("usage_breakdown_kwh") or []
        for i, v in enumerate(values):
            d = start + timedelta(days=i)
            if d < today and isinstance(v, (int, float)):
                days[d.isoformat()] = v
        # An empty month may be a failed response, so it is only kept for a few minutes.
        if complete and days:
            self._usage_disk.put(key, days)
        else:
            self._month_usage_mem[key] = (time.time(), days)
        return days

    def usage_days(self, start: date, end: date, tz, today: date) -> dict:
        out = {}
        for first, _ in month_chunks(start, end):
            out.update(self._month_usage(first, tz, today))
        return {k: v for k, v in out.items() if start.isoformat() <= k <= end.isoformat()}

    def compare(self, by: str):
        """This year's days, weeks or months beside the same dates last year, with heating degree days."""
        if by not in ("day", "week", "month"):
            raise ValueError("by must be day, week or month")
        with self.lock:
            tz = self.tz()
        today = datetime.now(tz).date()
        yesterday = today - timedelta(days=1)
        buckets = []  # (start, end) inclusive, completed days only
        if by == "day":
            buckets = [(today - timedelta(days=i),) * 2 for i in range(30, 0, -1)]
        elif by == "week":
            for i in range(11, -1, -1):
                end = yesterday - timedelta(days=7 * i)
                buckets.append((end - timedelta(days=6), end))
        else:
            first = today.replace(day=1)
            months = []
            for _ in range(12):
                months.append(first)
                first = (first - timedelta(days=1)).replace(day=1)
            for m in reversed(months):
                end = min((m.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1), yesterday)
                if end >= m:
                    buckets.append((m, end))
        ly_buckets = [(year_ago(a), year_ago(b)) for a, b in buckets]
        lo, hi = buckets[0][0], buckets[-1][1]
        with self.lock:
            usage = self.usage_days(lo, hi, tz, today)
            usage_ly = self.usage_days(year_ago(lo), year_ago(hi), tz, today)
        wx, wx_ly, wx_err = {}, {}, None
        if WEATHER.configured:
            try:
                wx = WEATHER.daily(lo, hi, today)
                wx_ly = WEATHER.daily(year_ago(lo), year_ago(hi), today)
            except WeatherError as e:
                wx_err = str(e)

        def summarize(a: date, b: date, use: dict, weather: dict):
            days = [(a + timedelta(days=i)).isoformat() for i in range((b - a).days + 1)]
            kwh = [use[d] for d in days if d in use]
            temps = [weather[d] for d in days if d in weather]
            return {
                "start": a.isoformat(),
                "end": b.isoformat(),
                "days": len(days),
                "kwh": round(sum(kwh), 2) if kwh else None,
                "kwh_days": len(kwh),
                "hdd": round(sum(WEATHER.hdd_of(t) for t in temps), 1) if temps else None,
                "hdd_days": len(temps),
                "temp_avg": round(sum((t["high"] + t["low"]) / 2 for t in temps) / len(temps), 1) if temps else None,
            }

        return {
            "by": by,
            "hdd_base": WEATHER.hdd_base,
            "unit": WEATHER.temp_unit,
            "weather": WEATHER.configured,
            "weather_error": wx_err,
            "buckets": [
                {"this": summarize(a, b, usage, wx), "last_year": summarize(c, d, usage_ly, wx_ly)}
                for (a, b), (c, d) in zip(buckets, ly_buckets, strict=True)
            ],
        }

    def today_estimate(self):
        """Projected heating degree days and usage for today, from readings so far plus the forecast."""
        if not WEATHER.configured:
            raise WeatherError("Weather is off: add an API key and choose a station.")
        with self.lock:
            tz = self.tz()
            hours_today = self.hourly(None)["hours"]
        today = datetime.now(tz).date()
        ly_date = year_ago(today)
        fc = next((d for d in WEATHER.forecast() if d["date"] == today.isoformat()), None)
        if not fc:
            raise WeatherError("No forecast for today yet.")

        obs = WEATHER.hourly(today, tz, today)["hours"]
        obs_hi = max(((h["high"] if h["high"] is not None else h["temp"]) for h in obs), default=None)
        obs_lo = min(((h["low"] if h["low"] is not None else h["temp"]) for h in obs), default=None)
        # The day's high and low are whichever is more extreme: what's happened or what's forecast.
        hi = max(v for v in (fc["high"], obs_hi) if v is not None) if (fc["high"] is not None or obs_hi is not None) else None
        lo = min(v for v in (fc["low"], obs_lo) if v is not None) if (fc["low"] is not None or obs_lo is not None) else None
        hdd = WEATHER.hdd_of({"high": hi, "low": lo}) if hi is not None and lo is not None else None

        ly_wx = WEATHER.daily(ly_date, ly_date, today).get(ly_date.isoformat())
        with self.lock:
            ly_kwh = self.usage_days(ly_date, ly_date, tz, today).get(ly_date.isoformat())

        # Fit usage = base + slope * HDD over the last 30 complete days.
        pts = [
            (b["this"]["hdd"], b["this"]["kwh"])
            for b in self.compare("day")["buckets"]
            if b["this"]["hdd"] is not None and b["this"]["kwh"] is not None
        ]
        model = None
        if len(pts) >= 14:
            n = len(pts)
            mx, my = sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n
            sxx = sum((x - mx) ** 2 for x, _ in pts)
            if sxx > 0:
                slope = sum((x - mx) * (y - my) for x, y in pts) / sxx
                base = my - slope * mx
                ss_tot = sum((y - my) ** 2 for _, y in pts)
                ss_res = sum((y - (base + slope * x)) ** 2 for x, y in pts)
                r2 = 1 - ss_res / ss_tot if ss_tot else 0.0
                model = {
                    "days": n,
                    "base_kwh": round(base, 1),
                    "kwh_per_hdd": round(slope, 2),
                    "r2": round(r2, 2),
                    "hdd_range": [min(p[0] for p in pts), max(p[0] for p in pts)],
                    # Only trust it when heating clearly drives usage.
                    "usable": slope > 0 and r2 >= 0.3,
                    "estimate_kwh": round(base + slope * hdd, 1) if hdd is not None else None,
                }
        return {
            "date": today.isoformat(),
            "unit": WEATHER.temp_unit,
            "hdd_base": WEATHER.hdd_base,
            "forecast": fc,
            "observed": {"high": obs_hi, "low": obs_lo, "hours": len(obs)},
            "projected": {"high": hi, "low": lo, "hdd": round(hdd, 1) if hdd is not None else None},
            "so_far_kwh": round(sum(h["consumption"] for h in hours_today), 1),
            "last_year": {
                "date": ly_date.isoformat(),
                "high": ly_wx and ly_wx["high"],
                "low": ly_wx and ly_wx["low"],
                "hdd": round(WEATHER.hdd_of(ly_wx), 1) if ly_wx else None,
                "kwh": round(ly_kwh, 1) if ly_kwh is not None else None,
            },
            "model": model,
        }

    def degree_days(self):
        """Heating degree days so far in each current period, and to the same point last year."""
        if not WEATHER.configured:
            raise WeatherError("Weather is off: add an API key and choose a station.")
        ly = self.last_year()["scales"]
        with self.lock:
            tz = self.tz()
            current = self.trends()["scales"]
        now = datetime.now(timezone.utc)
        today = now.astimezone(tz).date()
        out = {}
        for scale in TREND_SCALES:
            this_start, ly_start = current[scale.name]["start"], ly[scale.name]["start"]
            if not this_start or not ly_start:
                continue
            t0 = datetime.fromisoformat(this_start)
            l0 = datetime.fromisoformat(ly_start.replace("Z", "+00:00"))
            out[scale.name] = {
                "this": WEATHER.hdd_between(t0, now, tz, today),
                "last_year": WEATHER.hdd_between(l0, l0 + (now - t0), tz, today),
            }
        return {"hdd_base": WEATHER.hdd_base, "unit": WEATHER.temp_unit, "scales": out}

    def last_year(self):
        """Each period's same-time-last-year totals: the whole period, and up to the same point."""
        with self.lock:
            tz = self.tz()
            now = datetime.now(timezone.utc)
            current = self.trends()["scales"]
            key = year_ago(now.astimezone(tz).date()).isoformat()
            out = {}
            for scale in TREND_SCALES:
                cache_key = (scale.name, key)
                hit = self._last_year.get(cache_key)
                if not hit or time.time() - hit[0] > LAST_YEAR_TTL:
                    usage, solar = self._raw_period(scale, year_ago_dt(now, tz))
                    self._last_year[cache_key] = (time.time(), (usage, solar))
                    hit = self._last_year[cache_key]
                usage, solar = hit[1]
                this_start = current[scale.name]["start"]
                out[scale.name] = summarize_last_year(
                    scale, usage, solar, datetime.fromisoformat(this_start) if this_start else None, now, tz
                )
            return {"fetched_at": now.isoformat(), "scales": out}

    # ---------- weather ----------

    def weather_day(self, day: str | None, compare: bool):
        with self.lock:
            tz = self.tz()
        today = datetime.now(tz).date()
        target = date.fromisoformat(day) if day else today
        if target > today:
            raise ValueError("That day has not happened yet.")
        result = dict(WEATHER.hourly(target, tz, today))
        if compare:
            result["last_year"] = WEATHER.hourly(year_ago(target), tz, today)
        return result


def get_settings():
    return {
        "station": WEATHER.station,
        "units": WEATHER.units,
        "unit": WEATHER.temp_unit,
        "hdd_base": WEATHER.hdd_base,
        "weather_configured": WEATHER.configured,
    }


def save_settings(body: dict):
    """Validate and apply weather settings. A new station must answer with current conditions."""
    global WEATHER
    station = str(body.get("station") or WEATHER.station).strip().upper()
    if not station:
        raise ValueError("Enter a Weather Underground station ID.")
    if not re.fullmatch(r"[A-Z0-9_-]{3,24}", station):
        raise ValueError("A station ID is letters and digits only, like KXXCITY12.")
    units = body.get("units") or WEATHER.units
    if units not in ("e", "m"):
        raise ValueError("Units must be e (°F) or m (°C).")
    base = body.get("hdd_base")
    if base in (None, ""):
        base = None
    else:
        try:
            base = float(base)
        except (TypeError, ValueError):
            raise ValueError("Degree-day base must be a number.") from None
        if not -30 <= base <= 100:
            raise ValueError("Degree-day base is out of range.")
    candidate = make_weather({"station": station, "units": units, "hdd_base": base})
    if candidate.configured:
        info = candidate.current()  # raises WeatherError if the key or station is wrong
        if info.get("observed_at") is None and info.get("temp") is None:
            raise ValueError(f"Weather Underground has no current data for station {station}.")
    else:
        info = None
    settings = {"station": station, "units": units}
    if base is not None:
        settings["hdd_base"] = base
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2))
    WEATHER = candidate
    return {**get_settings(), "current": info}


def year_ago(d: date) -> date:
    """Same calendar date a year earlier (Feb 29 -> Feb 28)."""
    try:
        return d.replace(year=d.year - 1)
    except ValueError:
        return d.replace(year=d.year - 1, day=28)


def year_ago_dt(now: datetime, tz) -> datetime:
    local = now.astimezone(tz)
    d = year_ago(local.date())
    return local.replace(year=d.year, month=d.month, day=d.day).astimezone(timezone.utc)


def _elapsed_units(scale: Scale, length: int, this_start: datetime, now: datetime, tz) -> float | None:
    """How far into the current period we are, in units of its breakdown (hours, days or months).

    The unit is inferred from how many entries last year's breakdown has.
    """
    start, local_now = this_start.astimezone(tz), now.astimezone(tz)
    if scale == Scale.DAY and 23 <= length <= 25:
        return (now - this_start).total_seconds() / 3600
    if scale == Scale.YEAR and length == 12:
        nxt = (local_now.replace(day=28) + timedelta(days=4)).replace(day=1)
        days_in_month = (nxt - local_now.replace(day=1)).days
        frac = (local_now.day - 1 + local_now.hour / 24) / days_in_month
        return (local_now.year - start.year) * 12 + local_now.month - start.month + frac
    if scale in (Scale.WEEK, Scale.MONTH, Scale.CYCLE) and 7 <= length <= 35:
        return (local_now - start).total_seconds() / 86400
    return None


def _to_date(values, units: float | None):
    if units is None or not isinstance(values, list) or not values:
        return None
    whole = int(units)
    nums = [v if isinstance(v, (int, float)) else 0.0 for v in values]
    total = sum(nums[: min(whole, len(nums))])
    if whole < len(nums):
        total += nums[whole] * (units - whole)
    return total


def summarize_last_year(scale, usage, solar, this_start, now, tz):
    legacy = Senseable._transform_usage_response(usage, solar)
    breakdown = (usage.get("consumption") or {}).get("usage_breakdown_kwh")
    units = None
    if this_start and isinstance(breakdown, list):
        units = _elapsed_units(scale, len(breakdown), this_start, now, tz)
    solar_bd = (solar or {}).get("breakdown") or {}
    devices = []
    for d in usage.get("device_breakdown", []) or []:
        c = d.get("consumption") or {}
        devices.append(
            {
                "id": d.get("id"),
                "name": d.get("name"),
                "kwh": c.get("usage_total_kwh", 0),
                "kwh_to_date": _to_date(c.get("usage_breakdown_kwh"), units),
            }
        )
    stat = Senseable._stat
    return {
        "start": legacy.get("start"),
        "usage": stat(legacy, "consumption"),
        "production": stat(legacy, "production"),
        "from_grid": legacy.get("from_grid"),
        "to_grid": legacy.get("to_grid"),
        "solar_powered": legacy.get("solar_powered"),
        "to_date": None
        if units is None
        else {
            "usage": _to_date(breakdown, units),
            "production": _to_date(solar_bd.get("production_kwh"), units),
        },
        "devices": devices,
    }


DASH = Dashboard()


def allowed_hosts(bind_host: str, extra=()) -> frozenset:
    """Host names the server answers to, besides IP addresses."""
    return frozenset(h.lower() for h in ("localhost", bind_host, *extra))


def page_policy(page: bytes) -> str:
    """Content-Security-Policy that runs the page's own inline script and nothing else."""
    scripts = re.findall(rb"<script>(.*?)</script>", page, re.S)
    hashes = " ".join(f"'sha256-{base64.b64encode(hashlib.sha256(s).digest()).decode()}'" for s in scripts)
    return (
        f"default-src 'none'; script-src {hashes}; style-src 'unsafe-inline'; img-src 'self'; connect-src 'self'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )


class Handler(BaseHTTPRequestHandler):
    server_version = f"SenseDashboard/{__version__}"
    timeout = 30  # seconds a client may stall while sending or receiving
    allowed_hosts = allowed_hosts("127.0.0.1")

    def log_message(self, fmt, *args):
        if os.environ.get("SENSE_DASH_VERBOSE"):
            super().log_message(fmt, *args)

    def _host_ok(self) -> bool:
        """Refuse unknown host names: a site can point its own name at 127.0.0.1 to read this server (DNS rebinding).

        That trick needs a name, so plain IP addresses are fine.
        """
        host = self.headers.get("Host", "")
        if not re.fullmatch(r"[A-Za-z0-9._-]+(:\d+)?|\[[0-9A-Fa-f:.]+\](:\d+)?", host):
            return False
        try:
            name = urlsplit(f"//{host}").hostname or ""
            if name in self.allowed_hosts:
                return True
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return False

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:  # not a browser
            return True
        host = self.headers.get("Host", "").lower()
        return origin.lower() in (f"http://{host}", f"https://{host}")

    def _send(self, status, body: bytes, ctype="application/json", policy="default-src 'none'; frame-ancestors 'none'"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", policy)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, obj):
        self._send(status, json.dumps(obj).encode())

    def _body(self):
        """The request's JSON object. Raises ValueError if it isn't one."""
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0:
            raise ValueError("negative length")
        if not length:
            return {}
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise ValueError("not an object")
        return body

    def _guard(self, fn):
        try:
            self._json(200, fn())
        except SenseAuthenticationException as e:
            self._json(401, {"error": str(e) or "Authentication failed."})
        except WeatherError as e:
            self._json(503, {"error": str(e)})
        except ValueError as e:
            self._json(400, {"error": str(e)})
        except Exception as e:
            self._json(502, {"error": f"{type(e).__name__}: {e}"})

    def do_GET(self):
        if not self._host_ok():
            return self._json(403, {"error": "Unknown host name. See --allow-host."})
        url = urlparse(self.path)
        q = parse_qs(url.query)
        routes = {
            "/api/status": DASH.status,
            "/api/realtime": DASH.realtime,
            "/api/trends": lambda: DASH.trends(force="refresh" in q),
            "/api/hourly": lambda: (DASH.hourly_compare if "compare" in q else DASH.hourly)(
                (q.get("date") or [None])[0]
            ),
            "/api/last_year": DASH.last_year,
            "/api/compare": lambda: DASH.compare((q.get("by") or ["day"])[0]),
            "/api/degree_days": DASH.degree_days,
            "/api/today_estimate": DASH.today_estimate,
            "/api/settings": get_settings,
            "/api/weather/current": WEATHER.current,
            "/api/weather": lambda: DASH.weather_day((q.get("date") or [None])[0], "compare" in q),
        }
        if url.path in routes:
            return self._guard(routes[url.path])
        if url.path in ("/", "/index.html"):
            page = (STATIC_DIR / "index.html").read_bytes()
            return self._send(200, page, "text/html; charset=utf-8", page_policy(page))
        self._json(404, {"error": "Not found"})

    def do_POST(self):
        if not self._host_ok():
            return self._json(403, {"error": "Unknown host name. See --allow-host."})
        if not self._origin_ok():
            return self._json(403, {"error": "Requests from other sites are not accepted."})
        # Reject cross-site form posts: only same-origin JSON requests are accepted.
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self._json(415, {"error": "JSON body required"})
        path = urlparse(self.path).path
        length = self.headers.get("Content-Length") or "0"
        if length.isdecimal() and int(length) > MAX_BODY:
            return self._json(413, {"error": "Request too large"})
        try:
            body = self._body()
        except ValueError:
            return self._json(400, {"error": "Bad JSON"})
        if path == "/api/login":
            return self._guard(lambda: DASH.login(body.get("email", ""), body.get("password", "")))
        if path == "/api/mfa":
            return self._guard(lambda: DASH.validate_mfa(str(body.get("code", "")).strip()))
        if path == "/api/settings":
            return self._guard(lambda: save_settings(body))
        if path == "/api/logout":
            return self._guard(lambda: (DASH.logout(), {"ok": True})[1])
        self._json(404, {"error": "Not found"})


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"sense-dashboard {__version__}")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1", help="Keep on localhost unless you add your own auth.")
    parser.add_argument(
        "--allow-host", action="append", default=[], metavar="NAME", help="Also answer to this host name, e.g. behind a proxy. Repeatable."
    )
    args = parser.parse_args()
    Handler.allowed_hosts = allowed_hosts(args.host, args.allow_host)
    DASH.restore()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Sense dashboard {__version__} on http://{args.host}:{httpd.server_address[1]}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
