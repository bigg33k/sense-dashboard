# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- `start.sh`, which installs, starts and opens the dashboard in one step.

## [0.1.1] - 2026-12-26

### Added
- MIT license, matching `sense_energy`.
- Today's forecast high/low as a band on the temperature strip.
- Today's heating estimate: projected heating degree days from readings so far plus the
  forecast, beside the same date last year.
- Expected usage for today from a fit of the last 30 days' usage against degree days.
  Shown only when usage clearly follows the temperature.
- `--allow-host` for host names the server should answer to, such as a proxy's.
- Tests and `scripts/verify.sh`.

### Fixed
- A month that failed to load, or came back empty, is fetched again instead of staying blank.
- Renewed Sense tokens are saved, so a restart keeps the session.

### Security
- Requests for unknown host names, and posts from other sites, are refused (DNS rebinding).
- The token file is created readable only by you, rather than restricted just after.
- Sign out sends the session token, so Sense can tell which session to end.
- Added a Content-Security-Policy and anti-framing headers, a request size limit and a timeout.
- Solar percentage and forecast values are escaped before they're shown.

## [0.1.0] - 2026-12-16

First release.

### Added
- Local web server on top of `sense_energy`, with sign-in (including MFA) from the page and
  cached session tokens.
- Live usage, solar, voltage and frequency, and the devices running now.
- Hourly energy chart for any day, with a table view.
- Totals for day, week, month, year and billing cycle, with the top devices.
- "Compare to last year": last year's numbers to the same point in each period, last year's
  hourly usage on the hourly chart, and device changes.
- Weather from a Weather Underground personal weather station: current conditions and an
  hourly temperature strip, with last year's temperatures when comparing.
- Heating degree days and kWh per degree day in the totals.
- "This year vs last year" by day, week or month, with heating degree days.
- Settings for the weather station, units and degree-day base. A new station is checked
  before it's saved.
- Disk cache for past days, and pacing for Weather Underground's rate limit.

[Unreleased]: https://github.com/bigg33k/sense-dashboard/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/bigg33k/sense-dashboard/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/bigg33k/sense-dashboard/releases/tag/v0.1.0
