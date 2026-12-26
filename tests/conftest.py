import os
import socket
import threading
from http.server import ThreadingHTTPServer

import pytest

import diskcache
import server
import weather
from fakes import FakeSense


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """No test may read or write the developer's own tokens, settings or cache, or leave this machine."""
    for name in list(os.environ):
        if name.startswith(("SENSE_", "WU_", "HDD_")):
            monkeypatch.delenv(name)
    monkeypatch.setattr(diskcache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(weather, "KEY_FILE", tmp_path / "wu_api_key")
    monkeypatch.setattr(server, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(server, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(server, "WEATHER", server.make_weather({}))
    real_connect = socket.socket.connect

    def local_only(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError(f"test tried to reach {address}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)


@pytest.fixture
def sense():
    return FakeSense()


@pytest.fixture
def dash(isolated, sense, monkeypatch):
    dashboard = server.Dashboard()
    make = dashboard._new_client

    def with_fake_session(device_id=None):
        client = make(device_id)
        client.s = sense
        return client

    monkeypatch.setattr(dashboard, "_new_client", with_fake_session)
    monkeypatch.setattr(server, "DASH", dashboard)
    return dashboard


@pytest.fixture
def port(dash):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()
    thread.join()
