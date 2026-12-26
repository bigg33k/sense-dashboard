from datetime import date

import pytest

import server
import weather
from fakes import EMAIL, PASSWORD, TZ, FakeWeather

MONTH, TODAY = date(2025, 3, 1), date(2025, 12, 26)


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1_000_000.0

        def time(self):
            return self.now

    c = Clock()
    monkeypatch.setattr(server.time, "time", c.time)
    return c


def test_failed_usage_month_is_fetched_again(dash, sense, clock):
    dash.login(EMAIL, PASSWORD)
    sense.fail_usage = True
    assert dash._month_usage(MONTH, TZ, TODAY) == {}
    sense.fail_usage = False
    clock.now += server.HOURLY_TTL + 1
    assert len(dash._month_usage(MONTH, TZ, TODAY)) == 31


def test_empty_usage_month_is_not_refetched_straight_away(dash, sense, clock):
    dash.login(EMAIL, PASSWORD)
    sense.fail_usage = True
    dash._month_usage(MONTH, TZ, TODAY)
    before = len(sense.requests)
    dash._month_usage(MONTH, TZ, TODAY)
    assert len(sense.requests) == before


def test_empty_usage_month_saved_by_an_older_version_is_repaired(dash):
    dash.login(EMAIL, PASSWORD)
    dash._usage_disk.put("42:2025-03-01", {})
    assert len(dash._month_usage(MONTH, TZ, TODAY)) == 31


def test_complete_usage_month_is_fetched_once(dash, sense, clock):
    dash.login(EMAIL, PASSWORD)
    dash._month_usage(MONTH, TZ, TODAY)
    before = len(sense.requests)
    clock.now += 10 * 86400
    assert len(dash._month_usage(MONTH, TZ, TODAY)) == 31
    assert len(sense.requests) == before


def observation(day):
    return {"obsTimeLocal": f"{day} 23:59:00", "imperial": {"tempHigh": 50, "tempLow": 30, "tempAvg": 40}}


def test_empty_weather_month_is_fetched_again_later(clock):
    wx = weather.PWSWeather(station="KTEST1", api_key="fake")
    wx.http = FakeWeather([])
    assert wx.daily(MONTH, date(2025, 3, 31), TODAY) == {}
    wx.daily(MONTH, date(2025, 3, 31), TODAY)
    assert wx.http.calls == 1
    wx.http.observations = [observation("2025-03-02")]
    clock.now += weather.TODAY_TTL + 1
    assert wx.daily(MONTH, date(2025, 3, 31), TODAY) == {"2025-03-02": {"high": 50, "low": 30, "avg": 40}}


def test_complete_weather_month_is_fetched_once(clock):
    wx = weather.PWSWeather(station="KTEST1", api_key="fake")
    wx.http = FakeWeather([observation("2025-03-02")])
    wx.daily(MONTH, date(2025, 3, 31), TODAY)
    clock.now += 10 * 86400
    wx.daily(MONTH, date(2025, 3, 31), TODAY)
    assert wx.http.calls == 1
