"""Tests for read-only config drift HUD and confirmed restart orchestration."""

from __future__ import annotations

import json
import re
from pathlib import Path

import app as app_module
import drift
import labconfig
import lagrender
import pytest
from app import app
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(labconfig, "CONFIG_PATH", str(tmp_path / "lab-config.json"))
    monkeypatch.setattr(labconfig, "_overrides", {})
    monkeypatch.setattr(labconfig, "_observed", {})
    monkeypatch.setattr(lagrender, "RENDER_DIR", str(tmp_path / "render"))
    monkeypatch.setattr(lagrender, "TEMPLATE_DIR", str(tmp_path / "templates"))
    monkeypatch.setattr(
        lagrender, "REDIRECTOR_CONF",
        str(tmp_path / "render" / "redirector" / "c2stack.conf"))
    monkeypatch.setattr(
        lagrender, "MERIDIAN_CONFIG",
        str(tmp_path / "render" / "meridian" / "config.json"))
    monkeypatch.setattr(
        lagrender, "HAVOC_PROFILE",
        str(tmp_path / "render" / "havoc" / "havoc.yaotl"))
    for env_key in (
        "C2STACK_API_KEY", "PORTAL_API_KEY",
        "VICTIM_REDIRECTOR_IP", "REDIRECTOR_HTTP_PORT",
        "C2_HEADER_NAME", "C2_HEADER_VALUE",
        "MERIDIAN_URI_PREFIX", "MERIDIAN_DNS_DOMAIN", "MERIDIAN_DNS_PORT",
        "SLIVER_URI_PREFIX", "HAVOC_URI_PREFIX", "ADAPTIX_URI_PREFIX",
        "MYTHIC_URI_PREFIX", "MYTHIC_HTTPX_URI_PREFIX",
        "SLIVER_CTRL_PORT", "HAVOC_TS_PORT", "ADAPTIX_TS_PORT",
        "MYTHIC_UI_PORT", "SLIVER_HEADER_GATE",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("HAVOC_OPERATOR_PASSWORD", "test-operator-password")
    monkeypatch.setenv("HAVOC_SERVICE_PASSWORD", "test-service-password")
    templates = tmp_path / "templates"
    templates.mkdir(parents=True)
    repo = Path(__file__).resolve().parents[1]
    (templates / "c2stack.conf.template").write_text(
        (repo / "redirector" / "apache" / "c2stack.conf.template").read_text(
            encoding="utf-8"),
        encoding="utf-8")
    (templates / "havoc.yaotl").write_text(
        (repo / "havoc" / "havoc.yaotl").read_text(encoding="utf-8"),
        encoding="utf-8")


def _client(monkeypatch):
    monkeypatch.delenv("C2STACK_API_KEY", raising=False)
    monkeypatch.delenv("PORTAL_API_KEY", raising=False)
    return TestClient(app, client=("127.0.0.1", 50000))


def _write_render(path: str, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _container(service: str, cid: str, ports) -> dict:
    return {
        "Id": cid,
        "Names": [f"/c2stack-{service}-1"],
        "State": "running",
        "Labels": {
            "com.docker.compose.project": "c2stack",
            "com.docker.compose.service": service,
        },
        "Ports": ports,
    }


def _mock_containers() -> list[dict]:
    return [
        _container("redirector", "id-redirector",
                   [{"PrivatePort": 80, "PublicPort": 80, "Type": "tcp"}]),
        _container("meridian", "id-meridian",
                   [{"PrivatePort": 5353, "PublicPort": 15353, "Type": "udp"}]),
        _container("havoc", "id-havoc",
                   [{"PrivatePort": 40056, "PublicPort": 40056, "Type": "tcp"}]),
        _container("sliver", "id-sliver",
                   [{"PrivatePort": 31337, "PublicPort": 31337, "Type": "tcp"}]),
        _container("adaptix", "id-adaptix",
                   [{"PrivatePort": 4321, "PublicPort": 4321, "Type": "tcp"}]),
        _container("mythic_server", "id-mythic",
                   [{"PrivatePort": 17443, "PublicPort": 7443, "Type": "tcp"}]),
        _container("mythic_httpx", "id-httpx", []),
    ]


def test_target_drift_state_machine():
    assert drift.target_drift("a", "a", "a")["state"] == "in_sync"
    assert drift.target_drift("a", "old", "old")["state"] == "render_required"
    assert drift.target_drift("a", "a", "old")["state"] == "restart_required"
    assert drift.target_drift("a", "a", None)["state"] == "unknown"
    assert drift.target_drift("a", None, "a")["state"] == "in_sync"
    assert drift.target_drift("a", None, "old")["state"] == "render_required"
    assert drift.target_drift(None, "a", "a",
                              expected_error="render failed")["state"] == "unknown"
    assert drift.target_drift(None, None, None)["state"] == "unknown"


def test_parse_published_port_handles_api_and_cli_formats():
    api = {"Ports": [
        {"PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},
        {"PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},
    ]}
    assert drift.parse_published_port(api, 80, "tcp") == 8080
    conflict = {"Ports": [
        {"PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},
        {"PrivatePort": 80, "PublicPort": 8081, "Type": "tcp"},
    ]}
    assert drift.parse_published_port(conflict, 80, "tcp") is None
    cli = {"Ports": "0.0.0.0:8080->80/tcp, [::]:8080->80/tcp, 127.0.0.1:15353->5353/udp"}
    assert drift.parse_published_port(cli, 80, "tcp") == 8080
    assert drift.parse_published_port(cli, 5353, "udp") == 15353
    assert drift.parse_published_port(cli, 9999, "tcp") is None


def test_compose_port_drift_reports_recreate_required():
    container = {"Ports": [{"PrivatePort": 5353, "PublicPort": 15353, "Type": "udp"}]}
    assert drift.compose_port_drift(15353, container, 5353, "udp")["state"] == "in_sync"
    changed = drift.compose_port_drift(15400, container, 5353, "udp")
    assert changed["state"] == "recreate_required"
    assert changed["live"] == 15353
    assert "Compose recreate" in changed["reason"]
    assert drift.compose_port_drift(15400, None, 5353, "udp")["state"] == "unknown"


def test_httpx_seed_drift_detects_header_and_prefix_drift():
    good = {
        "cadre_media": {
            "name": "cadre_media",
            "get": {
                "uris": ["/media/uploads/index"],
                "client": {"headers": {"X-Request-ID": "cadre-c2"}},
            },
            "post": {
                "uris": ["/media/uploads/data"],
                "client": {"headers": {"X-Request-ID": "cadre-c2"}},
            },
        }
    }
    assert drift.httpx_seed_drift(
        json.dumps(good), "X-Request-ID", "cadre-c2", "/media/uploads")["state"] == "in_sync"
    changed = drift.httpx_seed_drift(
        json.dumps(good), "X-Request-ID", "rotated", "/rotated/prefix")
    assert changed["state"] == "manual_sync_required"
    assert changed["changed_fields"] == [
        "c2_header_value", "mythic_httpx_uri_prefix"]
    assert drift.httpx_seed_drift(None, "X", "Y", "/z")["state"] == "unknown"
    assert drift.httpx_seed_drift(
        "not-json", "X", "Y", "/z")["state"] == "manual_sync_required"


def test_validate_restart_targets_allowlist():
    assert drift.validate_restart_targets(["redirector", "Redirector", "meridian"]) == (
        ["redirector", "meridian"], [])
    targets, errors = drift.validate_restart_targets(["redirector", "portal"])
    assert targets == ["redirector"]
    assert errors and "portal" in errors[0]
    _, errors = drift.validate_restart_targets([])
    assert errors


def test_get_config_drift_endpoint_reports_all_layers(monkeypatch):
    expected, errors = app_module._expected_drift_configs()
    assert not errors
    assert expected["redirector"] and expected["meridian"] and expected["havoc"]

    old_meridian = json.dumps({
        "interval": 30,
        "jitter": 0.2,
        "store_results": "encrypted",
        "listeners": [
            {"name": "http-c2", "transport": "http", "host": "0.0.0.0",
             "port": 8080, "domain": "c2.lab.local"},
            {"name": "dns-c2", "transport": "dns", "host": "0.0.0.0",
             "port": 5353, "domain": "c2.lab.local"},
        ],
    }, indent=2) + "\n"
    changed_havoc = re.sub(
        r'Hosts\s*=\s*\[\s*"[^"]+"',
        'Hosts = [ "192.0.2.99"',
        expected["havoc"],
        count=1,
    )
    _write_render(lagrender.REDIRECTOR_CONF, expected["redirector"])
    _write_render(lagrender.MERIDIAN_CONFIG, old_meridian)
    _write_render(lagrender.HAVOC_PROFILE, expected["havoc"])

    seed = json.dumps({"cadre_media": {
        "get": {"uris": ["/media/uploads/index"],
                "client": {"headers": {"X-Request-ID": "cadre-c2"}}},
        "post": {"uris": ["/media/uploads/data"],
                 "client": {"headers": {"X-Request-ID": "cadre-c2"}}},
    }})
    live_files = {
        ("id-redirector", "/etc/apache2/sites-available/c2stack.conf"):
            expected["redirector"],
        ("id-meridian", "/root/.meridian/config.json"): old_meridian,
        ("id-havoc", "/opt/havoc/teamserver/data/havoc.yaotl"): changed_havoc,
        ("id-httpx", "/Mythic/httpx/c2_code/agent_configs.json"): seed,
    }
    monkeypatch.setattr(app_module, "get_docker_containers", _mock_containers)
    monkeypatch.setattr(
        app_module, "_read_container_text_file",
        lambda cid, path, timeout=10: live_files.get((cid, path)))
    applied, errors = labconfig.set_overrides({"meridian_dns_port": "15400"})
    assert not errors and applied

    client = _client(monkeypatch)
    response = client.get("/api/config/drift")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["targets"]["redirector"]["state"] == "in_sync"
    meridian = data["targets"]["meridian"]
    assert meridian["state"] == "render_required"
    assert "meridian_uri_prefix" in meridian["changed_fields"]
    assert "c2_header_name" in meridian["changed_fields"]
    havoc = data["targets"]["havoc"]
    assert havoc["state"] == "restart_required"
    assert "victim_redirector_ip" in havoc["changed_fields"]
    assert data["render_required_targets"] == ["meridian"]
    assert data["restart_required_targets"] == ["havoc"]
    assert data["compose"]["settings"]["meridian_dns_port"]["state"] == "recreate_required"
    assert data["compose"]["settings"]["meridian_dns_port"]["live"] == 15353
    assert data["compose"]["recreate_required"] == ["meridian_dns_port"]
    assert data["static_seed"]["state"] == "in_sync"
    # Havoc template holds per-deployment passwords; drift must never echo them.
    assert "test-operator-password" not in response.text
    assert "test-service-password" not in response.text


def test_get_config_drift_auth(monkeypatch):
    monkeypatch.setenv("C2STACK_API_KEY", "drift-test-key")
    monkeypatch.setattr(app_module, "build_drift_report", lambda: {"ok": True})
    client = TestClient(app, client=("127.0.0.1", 50000))
    assert client.get("/api/config/drift").status_code == 401
    ok = client.get("/api/config/drift", headers={"X-API-Key": "drift-test-key"})
    assert ok.status_code == 200
    assert ok.json() == {"ok": True}


def test_restart_endpoint_requires_confirm_and_allowlist(monkeypatch):
    monkeypatch.setattr(app_module, "get_docker_containers", _mock_containers)
    calls = []

    def fake_restart(cid, action):
        calls.append((cid, action))
        return True

    monkeypatch.setattr(app_module, "run_container_lifecycle", fake_restart)
    client = _client(monkeypatch)

    assert client.post(
        "/api/config/restart",
        json={"targets": ["redirector"], "confirm": False},
    ).status_code == 400
    assert client.post(
        "/api/config/restart",
        json={"targets": ["portal"], "confirm": True},
    ).status_code == 400
    assert client.post(
        "/api/config/restart",
        json={"targets": [], "confirm": True},
    ).status_code == 400
    assert calls == []

    response = client.post(
        "/api/config/restart",
        json={"targets": ["redirector", "meridian", "redirector"], "confirm": True},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["restarted"] == ["redirector", "meridian"]
    assert data["failed"] == []
    assert calls == [("id-redirector", "restart"), ("id-meridian", "restart")]


def test_restart_endpoint_reports_missing_and_failed_containers(monkeypatch):
    monkeypatch.setattr(app_module, "get_docker_containers", lambda: [])
    monkeypatch.setattr(
        app_module, "run_container_lifecycle",
        lambda cid, action: pytest.fail("must not restart a missing container"))
    client = _client(monkeypatch)
    response = client.post(
        "/api/config/restart",
        json={"targets": ["havoc"], "confirm": True},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is False
    assert data["failed"] == ["havoc"]
    assert "No unambiguous container" in data["results"][0]["error"]


def test_apply_lab_config_reports_only_changed_targets(monkeypatch):
    monkeypatch.setattr(app_module, "_observe_live_stack", lambda: {})
    first = app_module.apply_lab_config()
    assert first["ok"] is True
    assert set(first["changed_targets"]) == {"redirector", "meridian", "havoc"}
    assert set(first["restart_required"]) == {"redirector", "meridian", "havoc"}
    second = app_module.apply_lab_config()
    assert second["ok"] is True
    assert second["changed_targets"] == []
    assert second["restart_required"] == []
