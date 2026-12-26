#!/usr/bin/env bash
# The quality gate: every stage must pass before work counts as done.
#
#   scripts/verify.sh                 run everything
#   scripts/verify.sh --fingerprint   print a hash of the files the gate covers, and exit
#
# Stages 1 to 6 don't depend on each other and run at the same time. Logs go to .verify/logs/.
# Works with macOS's Bash 3.2.
set -u
cd "$(dirname "$0")/.." || exit 1

OUT=.verify
BIN=.venv-dev/bin
SEMGREP="${SEMGREP_BIN:-semgrep}"

# Every tracked or untracked file that isn't ignored.
files() {
  git ls-files -z --cached --others --exclude-standard | sort -zu |
    while IFS= read -r -d '' file; do if [ -f "$file" ]; then printf '%s\0' "$file"; fi; done
}

# Contents and names of those files. Markdown can't change the app, so it is left out.
fingerprint() {
  files | while IFS= read -r -d '' file; do
    case "$file" in *.md) continue ;; esac
    if [ -x "$file" ]; then printf 'x '; fi
    printf '%s %s\n' "$(git hash-object --no-filters -- "$file")" "$file"
  done | shasum -a 256 | cut -d ' ' -f 1
}

case "${1:-}" in
  "") ;;
  --fingerprint) fingerprint; exit 0 ;;
  *) echo "Usage: scripts/verify.sh [--fingerprint]" >&2; exit 2 ;;
esac

if [ ! -x "$BIN/pytest" ]; then
  echo "Set up first: python3 -m venv .venv-dev && .venv-dev/bin/pip install -r requirements-dev.txt" >&2
  exit 1
fi

mkdir -p "$OUT/logs"
LOCK="$OUT/lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  owner=$(cat "$LOCK/pid" 2>/dev/null || true)
  if [ -z "$owner" ] || kill -0 "$owner" 2>/dev/null; then
    echo "Another verify run is in progress (process ${owner:-unknown}). If not, remove $LOCK." >&2; exit 1
  fi
fi
echo $$ >"$LOCK/pid"
SNAPSHOT="$OUT/tree"
trap 'rm -rf "$LOCK" "$SNAPSHOT"' EXIT
trap 'kill $(jobs -p) 2>/dev/null; exit 130' INT TERM

BEFORE=$(fingerprint)
rm -f "$OUT/pass"

# A copy of the files git would see, so scanners and the clean install never touch ignored files
# such as .sense_auth.json.
rm -rf "$SNAPSHOT"; mkdir -p "$SNAPSHOT/src"
files | tar -cf - --null -T - | tar -xf - -C "$SNAPSHOT/src" || exit 1

need() {
  command -v "$1" >/dev/null 2>&1 || { echo "Missing tool: $1. Run: brew install $1"; return 1; }
}

# At least one test must pass, and none may be skipped.
tests() {
  local report="$OUT/$1.xml"
  rm -f "$report"
  "$BIN/pytest" "tests/$1" -p no:cacheprovider --junitxml="$report" || return 1
  "$BIN/python" - "$report" <<'PY'
import sys
import xml.etree.ElementTree as ET
s = ET.parse(sys.argv[1]).getroot().find("testsuite")
total, skipped = int(s.get("tests")), int(s.get("skipped"))
print(f"{total - skipped} passed, {skipped} skipped")
sys.exit(1 if skipped or not total else 0)
PY
}

stage_static() {
  local status=0
  "$BIN/ruff" check . || status=1
  "$BIN/mypy" || status=1
  bash -n scripts/verify.sh || status=1
  bash -n start.sh || status=1
  return $status
}

stage_unit() { tests unit; }
stage_integration() { tests integration; }
stage_e2e() { tests e2e; }

stage_semgrep() {
  need "$SEMGREP" || return 1
  "$SEMGREP" scan --error --strict --metrics=off --no-git-ignore \
    --config p/default --config p/python --config p/javascript --config p/security-audit --config p/secrets \
    "$SNAPSHOT/src"
}

# Fails on any known vulnerability that has a fixed release. Those without one are only listed.
dependencies() {
  rm -f "$OUT/pip-audit.json"
  "$BIN/pip-audit" -r requirements.txt --format json --output "$OUT/pip-audit.json"
  "$BIN/python" - "$OUT/pip-audit.json" <<'PY'
import json
import sys
packages = json.load(open(sys.argv[1]))["dependencies"]
unknown = [p["name"] for p in packages if "vulns" not in p]
found = {(p["name"], p["version"], v["id"], tuple(v["fix_versions"])) for p in packages for v in p.get("vulns", [])}
for name, version, vuln, fixes in sorted(found):
    print(f"{name} {version} {vuln}: {'fixed in ' + ', '.join(fixes) if fixes else 'OPEN, no fixed release yet'}")
print(f"{len(packages)} packages checked, {len(found)} vulnerabilities; not checked: {unknown or 'none'}")
sys.exit(1 if unknown or not packages or any(f[3] for f in found) else 0)
PY
}

stage_audit() {
  local status=0
  need gitleaks || return 1
  gitleaks git --no-banner --redact . || status=1
  gitleaks dir --no-banner --redact "$SNAPSHOT/src" || status=1
  dependencies || status=1
  return $status
}

# There is nothing to compile, so this follows the README on a clean copy: install, start, load the page.
stage_build() {
  cp -R "$SNAPSHOT/src" "$SNAPSHOT/build" || return 1
  python3 -m venv "$SNAPSHOT/build/.venv" || return 1
  "$SNAPSHOT/build/.venv/bin/pip" install -q --disable-pip-version-check -r requirements.txt || return 1
  "$BIN/python" - "$SNAPSHOT/build" <<'PY'
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path
app = Path(sys.argv[1]).resolve()
env = {k: v for k, v in os.environ.items() if not k.startswith(("SENSE_", "WU_", "HDD_"))}
python = str(app / ".venv/bin/python")
version = subprocess.run([python, "server.py", "--version"], cwd=app, env=env, check=True, capture_output=True, text=True).stdout.strip()
server = subprocess.Popen([python, "-u", "server.py", "--port", "0"], cwd=app, env=env, stdout=subprocess.PIPE, text=True)
try:
    line = server.stdout.readline()
    port = re.search(r":(\d+)\s*$", line).group(1)
    page = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10).read()
    status = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=10))
finally:
    server.terminate()
    server.wait(10)
assert b"<title>" in page and status["authenticated"] is False, status
print(f"{version} installed, started and served the page")
PY
}

START=$(date +%s)
STAGES="static unit integration semgrep audit build"

start() {
  ( begin=$(date +%s); "stage_$1"; code=$?; echo "$code $(($(date +%s) - begin))" >"$OUT/logs/$1.result" ) >"$OUT/logs/$1.log" 2>&1 &
}

title() {
  case "$1" in
    static) echo "1 Lint and types" ;;
    unit) echo "2 Unit tests" ;;
    integration) echo "3 Integration tests" ;;
    semgrep) echo "4 Semgrep" ;;
    audit) echo "5 Secrets and dependency audit" ;;
    build) echo "6 Clean install and start" ;;
    e2e) echo "7 End-to-end tests" ;;
  esac
}

rm -f "$OUT"/logs/*.result
echo "Running stages 1 to 6 together, then end-to-end tests..."
for stage in $STAGES; do start "$stage"; done
wait
start e2e
wait

FAILED=0
TABLE=""
for stage in $STAGES e2e; do
  code=1; seconds="?"
  if [ -f "$OUT/logs/$stage.result" ]; then read -r code seconds <"$OUT/logs/$stage.result"; fi
  if [ "$code" -eq 0 ]; then result=PASS; else
    result=FAIL; FAILED=1
    echo "--- last lines of $OUT/logs/$stage.log"; tail -n 40 "$OUT/logs/$stage.log"; echo "---"
  fi
  TABLE="$TABLE$(printf '%-34s %-5s %5s' "$(title "$stage")" "$result" "${seconds}s")"$'\n'
done

printf '\n%-34s %-5s %5s\n%s' "# Stage" Result Time "$TABLE"
grep -h "OPEN, no fixed release" "$OUT/logs/audit.log"
echo "Total: $(($(date +%s) - START))s"

if [ "$FAILED" -ne 0 ]; then echo "FAILED. Full logs: $OUT/logs/"; exit 1; fi
if [ "$(fingerprint)" != "$BEFORE" ]; then
  echo "Passed, but files changed during the run, so it doesn't count. Run it again."
  exit 1
fi
echo "$BEFORE" >"$OUT/pass"
echo "PASSED."
