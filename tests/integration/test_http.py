import base64
import hashlib
import http.client
import json
import re
import socket

import pytest

import server
from fakes import EMAIL, MFA_CODE, PASSWORD

JSON = {"Content-Type": "application/json"}


@pytest.fixture
def call(port):
    def request(method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body, headers or {})
            resp = conn.getresponse()
            return resp.status, resp.headers, resp.read()
        finally:
            conn.close()

    return request


def raw(port, text):
    with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
        s.sendall(text.replace("\n", "\r\n").encode())
        return s.recv(4096).decode()


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8765", "localhost.evil.example", "127.0.0.1.evil.example", "a@127.0.0.1", ""])
@pytest.mark.parametrize("path", ["/", "/api/status", "/api/settings"])
def test_get_with_a_foreign_host_is_refused(call, host, path):
    assert call("GET", path, headers={"Host": host})[0] == 403


def test_post_with_a_foreign_host_is_refused(call, dash):
    dash.login(EMAIL, PASSWORD)
    evil = {**JSON, "Host": "evil.example", "Origin": "http://evil.example"}
    assert call("POST", "/api/logout", "{}", evil)[0] == 403
    assert call("POST", "/api/settings", '{"station": "KTEST1"}', evil)[0] == 403
    assert dash.status()["authenticated"] is True
    assert not server.SETTINGS_FILE.exists()


@pytest.mark.parametrize("origin", ["http://evil.example", "null", "http://127.0.0.1:1"])
def test_post_from_another_origin_is_refused(call, origin):
    assert call("POST", "/api/logout", "{}", {**JSON, "Origin": origin})[0] == 403


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST:8765", "127.0.0.1:8765", "192.168.1.20:8765", "[::1]:8765"])
def test_local_names_and_addresses_are_accepted(call, host):
    assert call("GET", "/api/status", headers={"Host": host})[0] == 200
    assert call("POST", "/api/logout", "{}", {**JSON, "Host": host, "Origin": f"http://{host}"})[0] == 200


def test_allowed_host_names_can_be_added(call, monkeypatch):
    monkeypatch.setattr(server.Handler, "allowed_hosts", server.allowed_hosts("127.0.0.1", ["Sense.home.example"]))
    assert call("GET", "/api/status", headers={"Host": "sense.home.example"})[0] == 200
    assert call("GET", "/api/status", headers={"Host": "evil.example"})[0] == 403


@pytest.mark.parametrize(("length", "status"), [("-1", 400), ("abc", 400), ("99999999", 413)])
def test_bad_content_length_is_answered(port, length, status):
    reply = raw(port, f"POST /api/logout HTTP/1.1\nHost: localhost\nContent-Type: application/json\nContent-Length: {length}\n\n")
    assert reply.split()[1] == str(status)


@pytest.mark.parametrize("body", [b"{", b"[1]", b"\xff\xfe\xff"])
def test_bad_json_is_refused(call, body):
    assert call("POST", "/api/logout", body, JSON)[0] == 400


def test_form_posts_are_refused(call):
    assert call("POST", "/api/logout", "{}", {"Content-Type": "text/plain"})[0] == 415


def test_page_has_protective_headers_and_its_script_is_allowed(call):
    _, headers, body = call("GET", "/")
    policy = headers["Content-Security-Policy"]
    script = re.search(rb"<script>(.*?)</script>", body, re.S).group(1)
    digest = base64.b64encode(hashlib.sha256(script).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in policy
    assert "default-src 'none'" in policy
    assert "frame-ancestors 'none'" in policy
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"


def test_sign_in_with_mfa_then_read_data(call, sense):
    sense.require_mfa = True
    status, _, body = call("POST", "/api/login", json.dumps({"email": EMAIL, "password": PASSWORD}), JSON)
    assert (status, json.loads(body)) == (200, {"ok": False, "mfa_required": True})
    assert call("POST", "/api/mfa", json.dumps({"code": "000000"}), JSON)[0] == 401
    assert call("POST", "/api/mfa", json.dumps({"code": MFA_CODE}), JSON)[0] == 200
    for path in ("status", "realtime", "trends", "hourly?compare=1", "last_year", "compare?by=month", "settings"):
        status, _, body = call("GET", f"/api/{path}")
        assert status == 200, (path, body)
        assert b"access-1" not in body and b"refresh-1" not in body


def test_data_needs_a_session(call):
    for path in ("realtime", "trends", "hourly", "last_year", "compare"):
        assert call("GET", f"/api/{path}")[0] == 401
