"""Stand-ins for the Sense and Weather Underground HTTP sessions. All data is made up."""

from calendar import monthrange
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/New_York")
EMAIL, PASSWORD, MFA_CODE = "someone@example.com", "not-a-real-password", "123456"


class Response:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.body = body

    def json(self):
        return self.body


class FakeSense:
    """Answers the calls sense_energy makes, at the requests.Session level."""

    def __init__(self):
        self.valid_token = "access-1"
        self.refresh = 1
        self.require_mfa = False
        self.fail_usage = False
        self.solar_percentage = 25
        self.device_name = "Furnace"
        self.requests = []  # (method, path, Authorization header)

    def _tokens(self):
        return {
            "access_token": self.valid_token,
            "user_id": 7,
            "refresh_token": f"refresh-{self.refresh}",
            "monitors": [{"id": 42}],
        }

    def expire_token(self):
        self.refresh += 1
        self.valid_token = f"access-{self.refresh}"

    def _log(self, method, url, headers):
        path = url.split("/api/v1/")[1]
        self.requests.append((method, path, (headers or {}).get("Authorization")))
        return path

    def post(self, url, data=None, headers=None, timeout=None):
        path = self._log("POST", url, headers)
        if path == "authenticate":
            if (data["email"], data["password"]) != (EMAIL, PASSWORD):
                return Response(401, {"error_reason": "bad login"})
            if self.require_mfa:
                return Response(401, {"mfa_token": "mfa", "error_reason": "MFA required"})
            return Response(200, self._tokens())
        if path == "authenticate/mfa":
            return Response(200, self._tokens()) if data["totp"] == MFA_CODE else Response(401, {"error_reason": "bad code"})
        if path == "renew":
            return Response(200, self._tokens())
        raise AssertionError(f"unexpected POST {path}")

    def get(self, url, headers=None, timeout=None, params=None):
        path = self._log("GET", url, headers)
        if path == "logout":
            return Response(200, {})
        if (headers or {}).get("Authorization") != f"bearer {self.valid_token}":
            return Response(401, {})
        if path.endswith("/overview"):
            return Response(200, {"monitor_overview": {"monitor": {"time_zone": TZ.key, "solar_configured": True}}})
        if path.endswith("/status"):
            return Response(200, {"monitor_info": {"version": "1.70"}})
        if path.endswith("/realtime_update"):
            device = {"id": "d1", "name": self.device_name, "icon": "heat", "w": 1200}
            return Response(200, {"w": 1500, "solar_w": 300, "voltage": [120, 121], "hz": 60, "devices": [device]})
        if "/history/usage" in path:
            if self.fail_usage:
                return Response(500, {"status": "error"})
            return Response(200, self._usage(path))
        raise AssertionError(f"unexpected GET {path}")

    def _usage(self, path):
        query = dict(p.split("=") for p in path.split("?")[1].split("&"))
        local = datetime.fromisoformat(query["start"]).replace(tzinfo=timezone.utc).astimezone(TZ)
        day = local.replace(hour=0, minute=0, second=0, microsecond=0)
        start, n = {
            "DAY": (day, 24),
            "WEEK": (day - timedelta(days=day.weekday()), 7),
            "MONTH": (day.replace(day=1), monthrange(day.year, day.month)[1]),
            "YEAR": (day.replace(month=1, day=1), 12),
            "CYCLE": (day.replace(day=1), 30),
        }[query["scale"]]
        iso = start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        if "/usage/solar" in path:
            total = {"production_kwh": 5, "from_grid_kwh": 20, "to_grid_kwh": 1, "net_kwh": -19, "solar_percentage": self.solar_percentage}
            return {"start": iso, "total": total, "breakdown": {"production_kwh": [0.2] * n}}
        used = {"usage_total_kwh": float(n), "usage_breakdown_kwh": [1.0] * n}
        device = {"id": "d1", "name": self.device_name, "icon": "heat", "consumption": used}
        return {"start": iso, "consumption": used, "device_breakdown": [device]}


class FakeWeather:
    """Answers every daily-history call with the given observations."""

    def __init__(self, observations):
        self.observations = observations
        self.calls = 0

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        return Response(200, {"observations": self.observations})
