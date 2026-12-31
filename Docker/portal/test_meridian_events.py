"""Tests for FEAT-01: bounded live Meridian DNS frame endpoint."""

from __future__ import annotations

import json

import c2backends as cb
from app import app
from fastapi.testclient import TestClient


def _line(ts: str, marker: str, status: str, **extra) -> str:
    obj = {
        "ts": ts,
        "level": "INFO",
        "logger": "meridian.listener",
        "event": "dns_frame",
        "marker": marker,
        "msgid": "abc12345",
        "status": status,
        **extra,
    }
    return json.dumps(obj)


def test_parse_meridian_dns_events_filters_bounds_and_sanitizes():
    text = "\n".join([
        json.dumps({"ts": "2027-01-01T00:00:00+00:00", "event": "session_up"}),
        _line("2027-01-01T00:00:02+00:00", "g", "response", chunks=2,
              ip="192.0.2.10:53000", chunk_b32="SHOULD_NOT_LEAK"),
        "not json",
        _line("2027-01-01T00:00:01+00:00", "uk", "dispatched", seq=0,
              chunk_len=36, msgid="a" * 200),
        _line("2027-01-01T00:00:03+00:00", "uc", "buffered", seq=-1,
              chunk_len=999999999, chunks=True),
        json.dumps({"ts": "2027-01-01T00:00:04+00:00", "event": "dns_frame",
                    "marker": "evil"}),
    ])
    events = cb.parse_meridian_dns_events(text)
    assert [e["marker"] for e in events] == ["uk", "g", "uc"]
    assert events[0]["msgid"] == "a" * 64
    assert events[0]["seq"] == 0
    assert events[0]["chunk_len"] == 36
    assert events[1]["chunks"] == 2
    assert events[1]["ip"] == "192.0.2.10:53000"
    assert "chunk_b32" not in events[1]
    assert "seq" not in events[2]  # negative/out-of-range values dropped
    assert "chunk_len" not in events[2]
    assert "chunks" not in events[2]  # bool is not an int here

    after = cb.parse_meridian_dns_events(text, since="2027-01-01T00:00:01+00:00")
    assert [e["marker"] for e in after] == ["g", "uc"]
    limited = cb.parse_meridian_dns_events(text, limit=1)
    assert len(limited) == 1 and limited[0]["marker"] == "uc"


def test_meridian_events_uses_bounded_readonly_docker_exec(monkeypatch):
    calls = []

    class Done:
        returncode = 0
        stdout = (
            _line("2027-01-01T00:00:01+00:00", "uk", "dispatched", seq=0,
                  chunk_len=3) + "\n"
        ).encode()
        stderr = b""

    monkeypatch.setattr(cb, "resolve_container", lambda svc: "meridian-ctr")
    monkeypatch.setattr(cb.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or Done())
    result = cb.meridian_events(limit=10)
    assert result["ok"] is True
    assert result["count"] == 1
    assert result["events"][0]["marker"] == "uk"
    assert result["bounded_bytes"] == cb.MERIDIAN_EVENTS_MAX_BYTES
    assert len(calls) == 1
    cmd = calls[0]
    assert cmd[:4] == ["docker", "exec", "meridian-ctr", "python3"]
    assert cb.MERIDIAN_EVENTS_PATH in cmd
    assert str(cb.MERIDIAN_EVENTS_MAX_BYTES) in cmd
    assert "sys.stdout.buffer.write" in cmd[5]
    assert "open(path" in cmd[5]


def test_meridian_events_endpoint_bounded_and_since(monkeypatch):
    payload = "\n".join([
        _line("2027-01-01T00:00:01+00:00", "uk", "dispatched", seq=0, chunk_len=3),
        _line("2027-01-01T00:00:02+00:00", "g", "response", chunks=1),
    ])
    tail_calls = []

    def fake_tail(container, max_bytes=cb.MERIDIAN_EVENTS_MAX_BYTES):
        tail_calls.append((container, max_bytes))
        return payload

    monkeypatch.setattr(cb, "resolve_container", lambda svc: "meridian-ctr")
    monkeypatch.setattr(cb, "_meridian_events_tail", fake_tail)
    monkeypatch.delenv("C2STACK_API_KEY", raising=False)
    monkeypatch.delenv("PORTAL_API_KEY", raising=False)
    client = TestClient(app, client=("127.0.0.1", 50000))

    response = client.get("/api/ops/meridian/events?limit=1")
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["events"][0]["marker"] == "g"
    assert data["cursor"] == "2027-01-01T00:00:02+00:00"
    assert tail_calls == [("meridian-ctr", cb.MERIDIAN_EVENTS_MAX_BYTES)]

    response = client.get(
        "/api/ops/meridian/events?since=2027-01-01T00:00:01%2B00:00")
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["events"][0]["marker"] == "g"

    assert client.get("/api/ops/meridian/events?limit=0").status_code == 422
    assert client.get("/api/ops/meridian/events?limit=501").status_code == 422


def test_meridian_events_endpoint_errors_and_auth(monkeypatch):
    monkeypatch.delenv("C2STACK_API_KEY", raising=False)
    monkeypatch.delenv("PORTAL_API_KEY", raising=False)
    monkeypatch.setattr(
        cb, "meridian_events",
        lambda limit=100, since=None: (_ for _ in ()).throw(
            cb.BackendError("events unavailable")))
    client = TestClient(app, client=("127.0.0.1", 50000))
    response = client.get("/api/ops/meridian/events")
    assert response.status_code == 502
    assert "events unavailable" in response.json()["detail"]

    monkeypatch.setenv("C2STACK_API_KEY", "events-test-key")
    monkeypatch.setattr(cb, "meridian_events", lambda limit=100, since=None: {
        "ok": True, "events": [], "count": 0, "cursor": None})
    assert client.get("/api/ops/meridian/events").status_code == 401
    ok = client.get("/api/ops/meridian/events",
                    headers={"X-API-Key": "events-test-key"})
    assert ok.status_code == 200
    assert ok.json()["ok"] is True
