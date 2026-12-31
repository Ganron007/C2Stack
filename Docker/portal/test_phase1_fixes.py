"""Regression tests for the Phase 1 standalone C2Stack fixes."""

from __future__ import annotations

import asyncio
import base64
import json
import ssl

import c2backends as cb
import havoc_client as hv
import labconfig
import lagrender
import pytest
import sliver_client as sc
import websockets
from app import _havoc_fields, _vhost_fields, app
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _isolated_labconfig(monkeypatch, tmp_path):
    monkeypatch.setattr(labconfig, "CONFIG_PATH",
                        str(tmp_path / "lab-config.json"))
    monkeypatch.setattr(labconfig, "_overrides", {})
    monkeypatch.setattr(labconfig, "_observed", {})


# BUG-04: probe the redirector's container-internal port, not the published one.
def test_redirector_internal_port_defaults():
    assert cb._default_redirector_internal_port("redirector", 8080) == 80
    assert cb._default_redirector_internal_port("127.0.0.1", 8080) == 8080
    assert cb._default_redirector_internal_port("localhost", 8080) == 8080
    assert cb._default_redirector_internal_port("::1", 8080) == 8080


def test_probe_redirector_uses_internal_port_not_published_port(monkeypatch):
    monkeypatch.setattr(cb, "REDIRECTOR_HOST", "redirector")
    monkeypatch.setattr(cb, "REDIRECTOR_PORT", 8080)
    monkeypatch.setattr(cb, "REDIRECTOR_INTERNAL_PORT", 80)
    captured = {}

    class _Response:
        status = 200
        headers = {"Content-Type": "text/plain"}

        def read(self):
            return b"backend-body"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=6.0):
        captured["url"] = req.full_url
        return _Response()

    monkeypatch.setattr(cb.urllib.request, "urlopen", fake_urlopen)
    result = cb.probe_redirector("/gateway/v1/telemetry")
    assert captured["url"] == "http://redirector:80/gateway/v1/telemetry"
    assert result["ok"] is True
    assert result["verdict"] == "backend"


# BUG-05: render_meridian must carry prefix + header gate on the HTTP listener.
def test_render_meridian_emits_prefix_and_header_gate(monkeypatch):
    values = {
        "meridian_dns_domain": "c3.example.org",
        "meridian_uri_prefix": "/rotated/meridian",
        "c2_header_name": "X-Rotated-Gate",
        "c2_header_value": "rotated-token",
    }

    def fake_get(key, fallback=None):
        return values.get(key, fallback if fallback is not None else "")

    monkeypatch.setattr(labconfig, "get", fake_get)
    cfg = lagrender.render_meridian()
    http_listener = next(li for li in cfg["listeners"]
                         if li["transport"] == "http")
    assert http_listener["uri_prefix"] == "/rotated/meridian"
    assert http_listener["expect_header_name"] == "X-Rotated-Gate"
    assert http_listener["expect_header_value"] == "rotated-token"


# BUG-03: non-80 published redirector port must not move backend bind ports.
def test_havoc_template_binds_internal_port_and_connects_host_port():
    from pathlib import Path
    template = (Path(__file__).resolve().parents[1] / "havoc" / "havoc.yaotl").read_text(
        encoding="utf-8")
    assert "PortBind     = 80" in template
    assert "PortConn     = __REDIRECTOR_HTTP_PORT__" in template


def test_adaptix_listener_defaults_to_internal_backend_port(monkeypatch):
    import adaptix_client as ax

    monkeypatch.delenv("C2STACK_API_KEY", raising=False)
    monkeypatch.delenv("PORTAL_API_KEY", raising=False)
    monkeypatch.setenv("ADAPTIX_BACKEND_PORT", "80")
    labconfig.set_overrides({"redirector_http_port": "8080"})
    captured = {}

    class FakeAdaptixClient:
        def login(self):
            return "token"

        def create_listener(self, name, config):
            captured["name"] = name
            captured["config"] = config
            return {"ok": True}

        def list_listeners(self):
            return []

    monkeypatch.setattr(ax, "AdaptixClient", FakeAdaptixClient)
    client = TestClient(app, client=("127.0.0.1", 50000))
    response = client.post("/api/ops/adaptix/listener", json={})
    assert response.status_code == 200
    assert captured["config"]["port_bind"] == 80
    assert captured["config"]["port_bind"] != 8080


# TRAP-06: Sliver's path-only gate stays the default.
def test_sliver_gate_defaults_off(monkeypatch):
    monkeypatch.delenv("SLIVER_HEADER_GATE", raising=False)
    monkeypatch.setattr(labconfig, "get", lambda key, fallback=None: "gate")
    assert lagrender._sliver_gate() == r"%{REQUEST_URI} ^/"


# BUG-06: WebSocket/connection failures become BackendError, not a 500.
@pytest.mark.parametrize("error", [
    OSError("connection refused"),
    ssl.SSLError("bad certificate"),
    websockets.WebSocketException("websocket failure"),
    TimeoutError(),
])
def test_havoc_session_wraps_connection_errors(monkeypatch, error):
    def fail_connect(*args, **kwargs):
        raise error

    monkeypatch.setattr(hv.websockets, "connect", fail_connect)
    client = hv.HavocClient(host="127.0.0.1", password="test-password")
    with pytest.raises(hv.BackendError, match="havoc: connection failed"):
        asyncio.run(client._session(lambda msg: None))


def test_mythic_non_numeric_ids_return_400(monkeypatch):
    monkeypatch.delenv("C2STACK_API_KEY", raising=False)
    monkeypatch.delenv("PORTAL_API_KEY", raising=False)
    client = TestClient(app, client=("127.0.0.1", 50000))

    task_resp = client.post("/api/ops/task", json={
        "session_id": "not-a-number",
        "backend": "mythic",
        "command": "whoami",
    })
    assert task_resp.status_code == 400

    results_resp = client.get("/api/ops/results", params={
        "backend": "mythic",
        "session_id": "not-a-number",
    })
    assert results_resp.status_code == 400


# BUG-07: Meridian results include decoded stderr.
def test_meridian_results_decodes_stderr(monkeypatch):
    payload = [{
        "task_id": "task-1",
        "module": "builtin/exec",
        "status": "completed",
        "exit_code": 1,
        "ts": 1.0,
        "stdout_b64": base64.b64encode(b"partial stdout").decode(),
        "stderr_b64": base64.b64encode(b"command failed").decode(),
        "data_b64": None,
    }]
    monkeypatch.setattr(
        cb, "_meridian_cli",
        lambda args, container="c2stack-meridian-1": json.dumps(payload),
    )
    rows = cb.meridian_results("session-1")
    assert rows[0]["stdout"] == "partial stdout"
    assert rows[0]["stderr"] == "command failed"


# BUG-09: live config parsers.
def test_vhost_fields_unescapes_regex_literals():
    text = "\n".join([
        r"RewriteCond %{REQUEST_URI} ^/cdn/media\.stream(/|$)",
        r"RewriteCond %{REQUEST_URI} ^/media/uploads(/|$)",
        r"RewriteCond %{REQUEST_URI} ^/cloud/storage/objects(/|$)",
        r"RewriteCond %{REQUEST_URI} ^/edge/cache/assets(/|$)",
        r"RewriteCond %{REQUEST_URI} ^/api/v1/sync(/|$)",
        r"RewriteCond %{REQUEST_URI} ^/gateway/v1/telemetry(/|$)",
        r"RewriteCond %{HTTP:X-Request-ID} ^cadre\-c2$ [NC]",
    ])
    fields = _vhost_fields(text)
    assert fields["mythic_uri_prefix"] == "/cdn/media.stream"
    assert fields["mythic_httpx_uri_prefix"] == "/media/uploads"
    assert fields["sliver_uri_prefix"] == "/cloud/storage/objects"
    assert fields["meridian_uri_prefix"] == "/gateway/v1/telemetry"
    assert fields["c2_header_name"] == "X-Request-ID"
    assert fields["c2_header_value"] == "cadre-c2"


def test_havoc_fields_scopes_headers_and_uses_portconn():
    profile = """Listeners {
    Http {
        Hosts = [ "192.0.2.10" ]
        PortBind = 80
        PortConn = 8080
        Uris = [ "/edge/cache/assets/" ]
        Headers = [ "X-Custom-Gate: gate-value" ]
        Response {
            Headers = [ "Content-Type: text/plain", "Server: nginx" ]
        }
    }
}
"""
    fields = _havoc_fields(profile)
    assert fields == {
        "victim_redirector_ip": "192.0.2.10",
        "redirector_http_port": "8080",
        "havoc_uri_prefix": "/edge/cache/assets",
        "c2_header_name": "X-Custom-Gate",
        "c2_header_value": "gate-value",
    }

    response_only = """Listeners {
    Http {
        Hosts = [ "192.0.2.10" ]
        PortBind = 80
        PortConn = 80
        Response {
            Headers = [ "Content-Type: text/plain", "Server: nginx" ]
        }
    }
}
"""
    fields = _havoc_fields(response_only)
    assert "c2_header_name" not in fields
    assert "c2_header_value" not in fields


# BUG-10: beacon tasking preserves shell quoting.
def test_sliver_task_beacon_quotes_arguments(monkeypatch):
    calls = []

    def fake_run_rc(commands, timeout=90):
        calls.append(commands)
        return "Tasked beacon abc (deadbeef)"

    monkeypatch.setattr(sc, "run_rc", fake_run_rc)
    result = sc.task_beacon("abc", 'cmd.exe "/c whoami"')
    assert result["queued"] == "deadbeef"
    assert calls == [[
        "beacons -i abc",
        "execute -o cmd.exe '/c whoami'",
    ]]
