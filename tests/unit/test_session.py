import io
import json
import os
import stat

import server
from fakes import EMAIL, PASSWORD


def saved():
    return json.loads(server.AUTH_FILE.read_text())


def test_token_file_is_never_readable_by_others(dash, monkeypatch):
    """Checks the mode when the file is opened, before any tokens are in it."""
    modes = []
    real_open = io.open

    def watching(file, *args, **kwargs):
        f = real_open(file, *args, **kwargs)
        if f.writable():
            modes.append(stat.S_IMODE(os.fstat(f.fileno()).st_mode))
        return f

    monkeypatch.setattr(io, "open", watching)
    monkeypatch.setattr("builtins.open", watching)
    monkeypatch.setattr(os, "fdopen", watching)
    old = os.umask(0o022)
    try:
        dash.login(EMAIL, PASSWORD)
    finally:
        os.umask(old)
    assert modes == [0o600]


def test_saving_replaces_a_file_with_loose_permissions(dash):
    server.AUTH_FILE.write_text("{}")
    server.AUTH_FILE.chmod(0o644)
    dash.login(EMAIL, PASSWORD)
    assert stat.S_IMODE(server.AUTH_FILE.stat().st_mode) == 0o600
    assert [p.name for p in server.AUTH_FILE.parent.glob("auth.json*")] == ["auth.json"]


def test_renewed_tokens_are_saved(dash, sense):
    dash.login(EMAIL, PASSWORD)
    assert saved()["refresh_token"] == "refresh-1"
    sense.expire_token()
    dash.realtime()
    assert (saved()["access_token"], saved()["refresh_token"]) == ("access-2", "refresh-2")


def test_restore_resumes_the_saved_session(dash):
    dash.login(EMAIL, PASSWORD)
    dash.sense = None
    dash.restore()
    assert dash.status()["authenticated"] is True


def test_logout_identifies_the_session_to_sense(dash, sense):
    dash.login(EMAIL, PASSWORD)
    dash.logout()
    assert sense.requests[-1] == ("GET", "logout", "bearer access-1")
    assert not server.AUTH_FILE.exists()


def test_logout_clears_local_state_even_if_sense_fails(dash, sense, monkeypatch):
    dash.login(EMAIL, PASSWORD)
    monkeypatch.setattr(sense, "get", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    dash.logout()
    assert dash.status()["authenticated"] is False
    assert not server.AUTH_FILE.exists()
