"""The real page in a real browser, against the real server with a stubbed Sense."""

import pytest
from playwright.sync_api import expect, sync_playwright

from fakes import EMAIL, MFA_CODE, PASSWORD

HOSTILE = '<img src=x onerror="window.injected=true">'


@pytest.fixture
def page(port):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.problems = []
        page.on("pageerror", lambda e: page.problems.append(str(e)))
        page.on("console", lambda m: page.problems.append(m.text) if "Content Security Policy" in m.text else None)
        page.goto(f"http://127.0.0.1:{port}/")
        yield page
        browser.close()


def sign_in(page):
    page.fill("#email", EMAIL)
    page.fill("#password", PASSWORD)
    page.click("#login-btn")


def test_sign_in_with_mfa_see_data_and_sign_out(page, sense):
    sense.require_mfa = True
    sign_in(page)
    page.fill("#mfa", MFA_CODE)
    page.click("#login-btn")
    expect(page.locator("#login")).to_be_hidden()
    expect(page.locator("#t-power")).to_have_text("1.50kW")
    expect(page.locator("#live-devices")).to_contain_text("Furnace")
    expect(page.locator("#hourly-wrap svg")).to_be_visible()
    page.click("#compare-btn")
    expect(page.locator("#total-tiles")).to_contain_text("Same point last year")
    page.click("#logout-btn")
    expect(page.locator("#login")).to_be_visible()
    assert page.problems == []


def test_markup_from_sense_is_shown_as_text(page, sense):
    sense.device_name = HOSTILE
    sense.solar_percentage = HOSTILE
    sign_in(page)
    expect(page.locator("#live-devices")).to_contain_text("<img")
    page.click("#compare-btn")  # this year's percentage is checked by the library, last year's isn't
    expect(page.locator("#total-tiles")).to_contain_text("Last year <img")
    assert page.locator("main img").count() == 0
    assert page.evaluate("window.injected") is None
    assert page.problems == []


def test_settings_can_be_saved(page):
    sign_in(page)
    expect(page.locator("#t-power")).to_have_text("1.50kW")
    page.click("#settings-btn")
    page.fill("#set-station", "ktest1")
    page.click("#set-save")
    expect(page.locator("#set-msg")).to_contain_text("Saved: KTEST1")
    assert page.problems == []
