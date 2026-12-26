# sense-dashboard

A local web dashboard for the [Sense Energy Monitor](https://sense.com), built on the
[`sense_energy`](https://github.com/scottbonline/sense) Python library. It adds
year-over-year comparisons and weather from a Weather Underground personal weather
station, including heating degree days.

It runs on your own computer. Your Sense password goes only to Sense, and nothing is
sent anywhere else except requests to Weather Underground for weather.

## Features

- **Live:** current usage, solar (if you have it), line voltage and frequency, and what's
  running now. Refreshes every 15 seconds.
- **Energy by hour:** any day's hourly usage (and solar), with hover details and a
  table view.
- **Totals:** day, week, month, year and billing cycle, with grid import/export and the top
  devices.
- **Compare to last year:** one toggle adds last year to everything. Changes are measured
  against the *same point* in last year's period (e.g. 15 days into December), not
  last year's whole period.
- **This year vs last year by day, week or month:** usage beside the same dates a year
  earlier, with heating degree days underneath.
- **Weather:** current conditions, an hourly temperature strip under the energy chart,
  heating degree days and kWh per degree day.
- **Today's heating estimate:** today's forecast high/low drawn on the temperature strip,
  projected degree days for the day, and expected usage.
- **Settings:** pick any Weather Underground station, °F or °C, and the degree-day base.

## Requirements

- Python 3.11+
- A Sense account
- Optional, for weather: a Weather Underground API key. Keys are free for anyone who
  contributes a personal weather station: wunderground.com → Member Settings → API Keys.

## Install and run

```sh
git clone https://github.com/bigg33k/sense-dashboard.git
cd sense-dashboard
./start.sh
```

`start.sh` installs what's needed in `.venv`, starts the server and opens the page. Ctrl-C stops
it. Or do it by hand:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python server.py
```

Open http://127.0.0.1:8765 and sign in with your Sense account. MFA codes are supported.
Or set `SENSE_EMAIL` and `SENSE_PASSWORD` before starting it.

### Weather

1. Save your Weather Underground API key in a file named `.wu_api_key` next to
   `server.py` (or set `WU_API_KEY`).
2. Restart the server.
3. Open **Settings** and enter a station ID. Find one near you on the
   [Wunderground map](https://www.wunderground.com/wundermap). The station is checked
   before it's saved.

## Configuration

| Setting | Where | Default |
|---|---|---|
| Port / host | `--port`, `--host` | `8765`, `127.0.0.1` |
| Extra host names to answer to | `--allow-host NAME` (repeatable) | none |
| Sense login | sign-in page, or `SENSE_EMAIL` + `SENSE_PASSWORD` | – |
| Weather API key | `.wu_api_key` or `WU_API_KEY` | none (weather off) |
| Station, units, degree-day base | **Settings** in the page (`.settings.json`) | none, °F, 65 °F / 18 °C |
| Same, from the environment | `WU_STATION`, `WU_UNITS` (`e`/`m`), `HDD_BASE` | used when Settings hasn't been saved |
| Local `sense_energy` checkout | `SENSE_LIB_PATH=/path/to/sense` | installed package |

## How the numbers work

- **Same point last year:** Sense reports each period broken into hours (day), days
  (week, month, billing cycle) or months (year). The dashboard adds up last year's breakdown
  to the same point into the period as now.
- **Heating degree days (HDD)** per day = max(0, base − (high + low) / 2), the standard US
  method, from the station's daily summaries. Today's partial day uses hourly readings.
- **kWh per degree day** divides usage by HDD. It includes baseload, so it's only a rough
  weather-adjusted measure. It's hidden below 10 HDD, where it swings wildly.
- **Today's estimate:** the projected high and low are whichever is more extreme: what the
  station has recorded so far or the forecast's calendar-day high/low. That gives today's
  projected HDD. Expected usage fits the last 30 days as *kWh = always-on usage + kWh per
  degree day × HDD*. It's shown only when the fit explains enough of the variation (R² ≥ 0.3).
  Hover it for the fit. The forecast is the 5-day daily forecast included with PWS keys.
  There's no hourly forecast, so it's shown as a range, not a line.
- **Gaps:** a summary only counts periods with data in both years. If the station is
  missing days, the page says how many days a figure covers rather than filling them in.

## Data and privacy

Files the server writes next to `server.py`. All of them are git-ignored:

| File | Contents |
|---|---|
| `.sense_auth.json` | Sense session tokens (not your password), mode 600. **Sign out** deletes it and asks Sense to end the session. |
| `.wu_api_key` | your Weather Underground key, if you saved it there |
| `.settings.json` | station, units, degree-day base |
| `.cache/` | past days' usage and weather, which never change, so they're fetched once. **Sign out** keeps it; delete the folder to remove it. |

The server has no login of its own and listens only on `127.0.0.1`. Don't expose it on a
network without putting authentication in front of it. It answers only to `localhost`, IP
addresses and names given with `--allow-host`, so other websites can't reach it by pointing
their own name at your computer. Behind a proxy, pass the proxy's host name.

Sense's API is unofficial and can change. Totals and hourly data are cached for 5 minutes
to go easy on it. Weather requests are paced to stay under the free key's 30 calls a
minute.

## Development

```sh
python3 -m venv .venv-dev
.venv-dev/bin/pip install -r requirements-dev.txt
.venv-dev/bin/playwright install chromium
scripts/verify.sh
```

`scripts/verify.sh` runs lint, types, unit, integration and browser tests, Semgrep, secret and
dependency checks, and a clean install. It also needs `semgrep` and `gitleaks`. Tests use
made-up data and never contact Sense or Weather Underground.

## Versioning

The project follows [Semantic Versioning](https://semver.org). The version is in
`version.py`, shown in the page footer, and printed by `python server.py --version`.
Releases are tagged `vMAJOR.MINOR.PATCH`, and changes are listed in
[CHANGELOG.md](CHANGELOG.md).

To release: bump `__version__` in `version.py`, add a CHANGELOG entry, commit, then
`git tag vX.Y.Z && git push --follow-tags`.

## License

[MIT](LICENSE), the same license as `sense_energy`.

## Credits

Uses [`sense_energy`](https://github.com/scottbonline/sense) (MIT) by scottbonline and
contributors, and the Weather Underground PWS API from The Weather Company. Not affiliated
with Sense or Weather Underground.
