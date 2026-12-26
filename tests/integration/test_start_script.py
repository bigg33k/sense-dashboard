"""start.sh in a clean copy, with stand-ins for pip and the browser."""

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def script(path, text):
    path.write_text("#!/bin/sh\n" + text)
    path.chmod(0o755)


def listening(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def wait_for(condition):
    deadline = time.monotonic() + 15
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


@pytest.fixture
def launch(tmp_path):
    app, tools, elsewhere = tmp_path / "my app", tmp_path / "tools", tmp_path / "elsewhere"
    for d in (app / ".venv/bin", tools, elsewhere):
        d.mkdir(parents=True)
    for name in ("start.sh", "server.py", "weather.py", "diskcache.py", "version.py", "requirements.txt"):
        shutil.copy(ROOT / name, app)
    shutil.copytree(ROOT / "static", app / "static")
    script(app / ".venv/bin/python", f'exec "{sys.executable}" "$@"\n')
    script(app / ".venv/bin/pip", "exit 0\n")
    opened = tmp_path / "opened"
    # Records whether the page was really there when the browser was asked to open it.
    script(tools / "open", f'curl -sf -o /dev/null "$1" && echo "$1" >>"{opened}"\n')
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "PORT": str(port)}
    started = []

    def run():
        started.append(subprocess.Popen([str(app / "start.sh")], cwd=elsewhere, env=env))
        return started[-1]

    run.port, run.opened = port, lambda: opened.read_text().split() if opened.exists() else []
    yield run
    for p in started:
        p.kill()
        p.wait()


def test_starts_from_any_folder_and_opens_the_page_once_ready(launch):
    process = launch()
    wait_for(launch.opened)
    assert launch.opened() == [f"http://127.0.0.1:{launch.port}"]
    process.terminate()
    process.wait(10)
    assert not listening(launch.port), "the server outlived the script"


def test_second_start_opens_the_running_dashboard(launch):
    first = launch()
    wait_for(launch.opened)
    assert launch().wait(10) == 0
    assert len(launch.opened()) == 2
    assert first.poll() is None
