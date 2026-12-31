"""Regression tests for Phase 2 standalone architecture, reliability and hygiene."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import app as app_module
import c2backends as cb
import labconfig
import lagrender
import pytest
import sliver_client as sc
from app import app
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _isolated_labconfig(monkeypatch, tmp_path):
    monkeypatch.setattr(labconfig, "CONFIG_PATH",
                        str(tmp_path / "lab-config.json"))
    monkeypatch.setattr(labconfig, "_overrides", {})
    monkeypatch.setattr(labconfig, "_observed", {})


def _loopback_client(monkeypatch):
    monkeypatch.delenv("C2STACK_API_KEY", raising=False)
    monkeypatch.delenv("PORTAL_API_KEY", raising=False)
    return TestClient(app, client=("127.0.0.1", 50000))


# NEWDES-01 / DES-07: concurrent session probes with isolation + bounded wait.
def test_ops_sessions_runs_backends_concurrently_and_isolates_errors(monkeypatch):
    calls = []

    def make_probe(name, delay=0.2, rows=None, fail=False):
        def probe():
            calls.append(name)
            time.sleep(delay)
            if fail:
                raise RuntimeError(f"{name} exploded")
            return rows or []
        return probe

    monkeypatch.setattr(app_module, "_probe_mythic_sessions", make_probe(
        "mythic", rows=[{"id": "m1", "backend": "mythic"}]))
    monkeypatch.setattr(app_module, "_probe_meridian_sessions", make_probe(
        "meridian", rows=[{"id": "me1", "backend": "meridian"}]))
    monkeypatch.setattr(app_module, "_probe_havoc_sessions", make_probe(
        "havoc", fail=True))
    monkeypatch.setattr(app_module, "_probe_adaptix_sessions", make_probe(
        "adaptix", rows=[{"id": "a1", "backend": "adaptix"}]))
    monkeypatch.setattr(app_module, "_probe_sliver_sessions", make_probe(
        "sliver", rows=[{"id": "s1", "backend": "sliver"}]))
    monkeypatch.setattr(app_module, "SESSION_BACKEND_TIMEOUT", 2.0)

    start = time.monotonic()
    result = app_module.ops_sessions()
    elapsed = time.monotonic() - start

    assert elapsed < 0.75, f"expected parallel probes, took {elapsed:.2f}s"
    assert set(result) == {"count", "sessions", "backends"}
    assert result["count"] == 4
    assert {s["id"] for s in result["sessions"]} == {"m1", "me1", "a1", "s1"}
    assert result["backends"]["mythic"] == {"ok": True, "count": 1}
    assert result["backends"]["havoc"]["ok"] is False
    assert "havoc exploded" in result["backends"]["havoc"]["error"]
    assert set(calls) == {"mythic", "meridian", "havoc", "adaptix", "sliver"}


def test_ops_sessions_bounds_slow_backend(monkeypatch):
    monkeypatch.setattr(app_module, "_probe_mythic_sessions", lambda: [])
    monkeypatch.setattr(app_module, "_probe_meridian_sessions", lambda: [])
    monkeypatch.setattr(app_module, "_probe_havoc_sessions", lambda: [])
    monkeypatch.setattr(app_module, "_probe_adaptix_sessions", lambda: [])

    def slow_sliver():
        time.sleep(0.5)
        return [{"id": "late", "backend": "sliver"}]

    monkeypatch.setattr(app_module, "_probe_sliver_sessions", slow_sliver)
    monkeypatch.setattr(app_module, "SESSION_BACKEND_TIMEOUT", 0.05)

    start = time.monotonic()
    result = app_module.ops_sessions()
    elapsed = time.monotonic() - start

    assert elapsed < 0.35
    assert result["backends"]["sliver"]["ok"] is False
    assert "timed out" in result["backends"]["sliver"]["error"]
    assert result["backends"]["mythic"] == {"ok": True, "count": 0}
    assert result["count"] == 0


def test_mythic_liveness_uses_last_checkin_age(monkeypatch):
    from datetime import UTC, datetime

    fresh = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    rows = [
        {"id": "26", "host": "old", "user": "u", "pid": "1", "os": "Windows",
         "architecture": "x64", "active": "t", "dead": "f",
         "process_name": "p.exe", "description": "",
         "last_checkin": "2026-10-11 20:07:14.001215", "sleep_info": ""},
        {"id": "27", "host": "fresh", "user": "u", "pid": "2", "os": "Windows",
         "architecture": "x64", "active": "t", "dead": "f",
         "process_name": "p.exe", "description": "",
         "last_checkin": fresh, "sleep_info": '{"interval": 10}'},
        {"id": "28", "host": "dead", "user": "u", "pid": "3", "os": "Windows",
         "architecture": "x64", "active": "f", "dead": "t",
         "process_name": "p.exe", "description": "",
         "last_checkin": fresh, "sleep_info": ""},
        {"id": "29", "host": "unknown", "user": "u", "pid": "4", "os": "Windows",
         "architecture": "x64", "active": "t", "dead": "f",
         "process_name": "p.exe", "description": "",
         "last_checkin": "", "sleep_info": ""},
    ]
    monkeypatch.setattr(cb, "mythic_psql", lambda sql, columns=None: rows)
    sessions = {s["id"]: s for s in app_module._probe_mythic_sessions()}
    assert sessions["26"]["is_alive"] is False
    assert sessions["27"]["is_alive"] is True
    assert sessions["28"]["is_alive"] is False
    assert sessions["29"]["is_alive"] is None


# DES-03: dynamic container resolution + dynamic config accessors.
def test_resolve_container_uses_labels_and_compose_project_fallback(monkeypatch):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "mylab")

    def docker_unavailable(*args, **kwargs):
        raise FileNotFoundError("docker missing")

    monkeypatch.setattr(cb.subprocess, "run", docker_unavailable)
    assert cb.resolve_container("sliver") == "mylab-sliver-1"
    assert cb.default_container_name("mythic_postgres") == "mylab-mythic_postgres-1"
    monkeypatch.setattr(sc, "SLIVER_CONTAINER", "")
    assert sc._container() == "mylab-sliver-1"

    class _Done:
        returncode = 0
        stdout = "custom-sliver-9\n"
        stderr = ""

    monkeypatch.setattr(cb.subprocess, "run", lambda *a, **k: _Done())
    assert cb.resolve_container("sliver") == "custom-sliver-9"


def test_dynamic_config_accessors_use_labconfig_and_env(monkeypatch):
    monkeypatch.setattr(cb, "REDIRECTOR_HOST", cb._REDIRECTOR_HOST_BASELINE)
    monkeypatch.setattr(cb, "REDIRECTOR_PORT", cb._REDIRECTOR_PORT_BASELINE)
    monkeypatch.setattr(
        cb, "REDIRECTOR_INTERNAL_PORT", cb._REDIRECTOR_INTERNAL_PORT_BASELINE)
    monkeypatch.setattr(cb, "VICTIM_SSH", cb._VICTIM_SSH_BASELINE)
    monkeypatch.setattr(cb, "VICTIM_SSH_KEY", cb._VICTIM_SSH_KEY_BASELINE)

    monkeypatch.delenv("VICTIM_SSH_TARGET", raising=False)
    monkeypatch.setenv("VICTIM_SSH_KEY", "/tmp/lab-key")
    monkeypatch.setenv("REDIRECTOR_HTTP_PORT", "9443")

    assert cb.get_redirector_port() == 9443
    assert cb.get_redirector_internal_port() == cb._default_redirector_internal_port(
        cb._REDIRECTOR_HOST_BASELINE, 9443)
    assert cb.get_victim_ssh_key() == "/tmp/lab-key"
    assert cb.get_victim_ssh() == ""

    labconfig.set_overrides({"victim_ssh_target": "analyst@10.0.0.9"})
    assert cb.get_victim_ssh() == "analyst@10.0.0.9"
    assert cb._victim_host() == "10.0.0.9"

    labconfig.clear("victim_ssh_target")
    monkeypatch.setenv("VICTIM_SSH_TARGET", "envuser@10.0.0.10")
    assert cb.get_victim_ssh() == "envuser@10.0.0.10"


# CODE-03: shared Adaptix task dispatch helper.
def test_dispatch_adaptix_task_shared_by_both_routes(monkeypatch):
    client = _loopback_client(monkeypatch)
    import adaptix_client as ax

    calls = []

    class FakeAdaptixClient:
        def login(self):
            return "token"

        def agent_command_raw(self, agent_id, cmdline):
            calls.append((agent_id, cmdline))
            return {"ok": True, "task_id": "task-77"}

    monkeypatch.setattr(ax, "AdaptixClient", FakeAdaptixClient)

    r_task = client.post("/api/ops/task", json={
        "backend": "adaptix", "session_id": "agent-1", "command": "shell whoami",
    })
    r_direct = client.post("/api/ops/adaptix/task", json={
        "agent_id": "agent-2", "cmdline": "getuid",
    })

    assert r_task.status_code == 200
    assert r_direct.status_code == 200
    assert r_task.json()["task_id"] == "task-77"
    assert r_direct.json()["task_id"] == "task-77"
    assert calls == [("agent-1", "shell whoami"), ("agent-2", "getuid")]

    class MissingTaskId(FakeAdaptixClient):
        def agent_command_raw(self, agent_id, cmdline):
            return {"ok": True, "task_id": ""}

    monkeypatch.setattr(ax, "AdaptixClient", MissingTaskId)
    failed = client.post("/api/ops/adaptix/task", json={
        "agent_id": "agent-3", "cmdline": "whoami",
    })
    assert failed.status_code == 502
    assert "correlated task ID" in failed.json()["detail"]


# DES-04: /api/sessions aliases /api/ops/sessions with backward-compatible keys.
def test_api_sessions_alias_matches_ops_sessions(monkeypatch):
    client = _loopback_client(monkeypatch)
    monkeypatch.setattr(app_module, "SESSION_BACKEND_TIMEOUT", 2.0)
    monkeypatch.setattr(app_module, "_probe_mythic_sessions",
                        lambda: [{"id": "m", "backend": "mythic"}])
    monkeypatch.setattr(app_module, "_probe_meridian_sessions", lambda: [])
    monkeypatch.setattr(app_module, "_probe_havoc_sessions", lambda: [])
    monkeypatch.setattr(app_module, "_probe_adaptix_sessions", lambda: [])
    monkeypatch.setattr(app_module, "_probe_sliver_sessions",
                        lambda: [{"id": "s", "backend": "sliver"}])

    ops_resp = client.get("/api/ops/sessions")
    alias_resp = client.get("/api/sessions")
    assert ops_resp.status_code == 200
    assert alias_resp.status_code == 200

    ops = ops_resp.json()
    alias = alias_resp.json()
    assert set(ops) == {"count", "sessions", "backends"}
    assert alias["count"] == ops["count"] == 2
    assert alias["sessions"] == ops["sessions"]
    assert alias["backends"] == ops["backends"]
    assert "note" in alias
    assert set(alias["backends"]) == {
        "mythic", "meridian", "havoc", "adaptix", "sliver"}


# DES-05: labconfig schema parity for Meridian DNS port + httpx prefix.
def test_labconfig_des05_schema_parity(monkeypatch):
    assert "meridian_dns_port" in labconfig.SETTINGS
    assert "mythic_httpx_uri_prefix" in labconfig.SETTINGS

    applied, errors = labconfig.set_overrides({
        "meridian_dns_port": "15400",
        "mythic_httpx_uri_prefix": "/custom/httpx",
    })
    assert errors == []
    assert applied["meridian_dns_port"] == "15400"
    assert labconfig.get("meridian_dns_port") == "15400"
    assert labconfig.get("mythic_httpx_uri_prefix") == "/custom/httpx"
    assert "MERIDIAN_DNS_PORT=15400" in labconfig.render_env_file()
    assert "MYTHIC_HTTPX_URI_PREFIX=/custom/httpx" in labconfig.render_env_file()
    assert labconfig.get_int("meridian_dns_port", 0) == 15400
    assert lagrender._httpx_prefix() == "/custom/httpx"
    assert app_module._ports()["meridian"]["dns"] == 15400

    bad_port, errors = labconfig.set_overrides({"meridian_dns_port": "70000"})
    assert bad_port == {} and errors
    bad_prefix, errors = labconfig.set_overrides(
        {"mythic_httpx_uri_prefix": "missing-slash"})
    assert bad_prefix == {} and errors


# DES-01: victim IP help text + note is explicit about Havoc render/restart.
def test_victim_ip_help_mentions_havoc_render_and_restart():
    help_text = labconfig.SETTINGS["victim_redirector_ip"]["help"]
    assert "Render config for the stack" in help_text
    assert "restarting havoc" in help_text
    assert "havoc.yaotl" in help_text


# DES-04 / CODE-07: legacy redirector test route delegates to real probe.
def test_redirector_test_route_delegates_to_probe(monkeypatch):
    client = _loopback_client(monkeypatch)
    captured = {}

    def fake_probe(path, headers, method):
        captured.update(path=path, headers=headers, method=method)
        return {
            "ok": True, "url": "http://redirector:80/unknown",
            "status": 404, "bytes": 406, "is_decoy": True,
            "verdict": "decoy", "explanation": "CloudEdge decoy page served",
            "preview": "<html>CloudEdge</html>",
        }

    monkeypatch.setattr(cb, "probe_redirector", fake_probe)
    response = client.post("/api/redirector/test", json={
        "url_path": "/unknown",
        "headers": {"User-Agent": "scanner"},
        "method": "GET",
    })
    assert response.status_code == 200
    assert response.json()["verdict"] == "decoy"
    assert "via redirector" not in response.text
    assert captured == {
        "path": "/unknown",
        "headers": {"User-Agent": "scanner"},
        "method": "GET",
    }


# CODE-06: report.py writes explicit UTF-8 for markdown and json.
def test_report_writes_utf8(monkeypatch, tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "meridian"))
    from meridian.reporting.report import write_report

    class Session:
        id = "session-1"
        hostname = "tést-host-☃"
        os = "linux"
        arch = "amd64"
        user = "usér"
        uid = 1000
        kernel = "6.x"
        pid = 42
        first_seen = 0.0
        last_seen = 1.0
        listener = "http"
        interval = 30
        jitter = 0.2
        ips = []

        def to_dict(self, full=False):
            return {"id": self.id, "hostname": self.hostname}

    class Result:
        task_id = "task-1"
        session_id = "session-1"
        status = "completed"
        exit_code = 0
        stdout = b"h\xc3\xa9llo"
        ts = 1.0

    encodings = []
    original = Path.write_text

    def spy_write_text(self, data, *args, **kwargs):
        encodings.append(kwargs.get("encoding"))
        return original(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", spy_write_text)

    md_path = write_report(None, [Session()], [], tmp_path / "report.md", "markdown")
    json_path = write_report(None, [Session()], [Result()],
                             tmp_path / "report.json", "json")

    assert encodings == ["utf-8", "utf-8"]
    assert "tést-host-☃" in md_path.read_text(encoding="utf-8")
    import json
    report_json = json.loads(json_path.read_text(encoding="utf-8"))
    assert report_json["sessions"][0]["hostname"] == "tést-host-☃"


# DES-06: Sliver image bakes bootstrap.sh for standalone docker run.
def test_sliver_dockerfile_bakes_bootstrap_script():
    dockerfile = (Path(__file__).resolve().parents[1] / "sliver" / "Dockerfile").read_text(
        encoding="utf-8")
    assert "COPY bootstrap.sh /bootstrap.sh" in dockerfile
    assert "RUN chmod +x /bootstrap.sh" in dockerfile
