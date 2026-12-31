"""Backward-compatible portal task contracts (NEW-04 / NEW-06)."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

import c2backends as cb
import sliver_client as sc
from app import app


def _client(monkeypatch):
    monkeypatch.delenv("C2STACK_API_KEY", raising=False)
    monkeypatch.delenv("PORTAL_API_KEY", raising=False)
    return TestClient(app, client=("127.0.0.1", 50000))


def test_mythic_default_shell_and_non_shell_task_command(monkeypatch):
    client = _client(monkeypatch)
    captured = []

    class FakeMythicClient:
        def post(self, path, payload):
            captured.append((path, payload))
            return {"id": 501, "status": "submitted"}

    monkeypatch.setattr(cb, "MythicClient", FakeMythicClient)

    # Existing caller shape: no task_command/params -> shell alias + raw command.
    resp = client.post("/api/ops/task", json={
        "backend": "mythic", "session_id": "7", "command": "whoami",
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["task_id"] == 501
    assert body["result"]["id"] == 501
    path, payload = captured[-1]
    assert path == "/api/v1.4/create_task_webhook"
    assert payload == {
        "input": {"command": "shell", "params": "whoami", "callback_id": 7}
    }

    # Explicit command + string params pass through untouched.
    resp = client.post("/api/ops/task", json={
        "backend": "mythic",
        "session_id": "7",
        "command": "unused-for-non-shell",
        "task_command": " execute_assembly ",
        "params": "Rubeus.exe triage",
    })
    assert resp.status_code == 200
    path, payload = captured[-1]
    assert payload["input"] == {
        "command": "execute_assembly",
        "params": "Rubeus.exe triage",
        "callback_id": 7,
    }

    # Non-string params are JSON-encoded for Mythic.
    structured = {"assembly": "Rubeus.exe", "args": ["triage", "/nowrap"]}
    resp = client.post("/api/ops/task", json={
        "backend": "mythic",
        "session_id": "7",
        "command": "unused-for-non-shell",
        "task_command": "execute_assembly",
        "params": structured,
    })
    assert resp.status_code == 200
    path, payload = captured[-1]
    assert payload["input"]["command"] == "execute_assembly"
    assert json.loads(payload["input"]["params"]) == structured
    assert payload["input"]["callback_id"] == 7

    # Whitespace-only task_command falls back to the backward-compatible shell.
    resp = client.post("/api/ops/task", json={
        "backend": "mythic",
        "session_id": "7",
        "command": "hostname",
        "task_command": "   ",
    })
    assert resp.status_code == 200
    path, payload = captured[-1]
    assert payload["input"] == {
        "command": "shell", "params": "hostname", "callback_id": 7
    }


def test_meridian_task_response_includes_top_level_task_id(monkeypatch):
    client = _client(monkeypatch)
    result = {"queued": "task-meridian-1", "session_id": "sess-1"}

    def fake_meridian_exec(session_id, command):
        assert (session_id, command) == ("sess-1", "whoami")
        return result

    monkeypatch.setattr(cb, "meridian_exec", fake_meridian_exec)
    resp = client.post("/api/ops/task", json={
        "backend": "meridian", "session_id": "sess-1", "command": "whoami",
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["backend"] == "meridian"
    assert body["task_id"] == "task-meridian-1"
    assert body["result"] == result


def test_sliver_task_response_includes_top_level_task_id_and_async(monkeypatch):
    client = _client(monkeypatch)
    beacon_result = {
        "ok": True,
        "backend": "sliver",
        "session_id": "beacon-1",
        "command": "whoami",
        "queued": "task-beacon-9",
        "async": True,
        "output": "",
    }

    monkeypatch.setattr(sc, "task", lambda session_id, command: beacon_result)
    resp = client.post("/api/ops/task", json={
        "backend": "sliver", "session_id": "beacon-1", "command": "whoami",
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["backend"] == "sliver"
    assert body["task_id"] == "task-beacon-9"
    assert body["async"] is True
    assert body["result"] == beacon_result

    sync_result = {
        "ok": True,
        "backend": "sliver",
        "session_id": "session-1",
        "command": "whoami",
        "output": "analyst",
        "raw": "analyst",
    }
    monkeypatch.setattr(sc, "task", lambda session_id, command: sync_result)
    resp = client.post("/api/ops/task", json={
        "backend": "sliver", "session_id": "session-1", "command": "whoami",
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["task_id"] is None
    assert body["async"] is False
    assert body["result"] == sync_result


def test_adaptix_results_exact_task_id_filter(monkeypatch):
    client = _client(monkeypatch)
    import adaptix_client as ax

    calls = []
    rows = [
        {"a_task_id": 101, "a_message": "one"},
        {"a_task_id": "202", "a_message": "two"},
        {"a_task_id": None, "a_message": "none"},
        {"a_task_id": "101", "a_message": "one-b"},
    ]

    class FakeAdaptixClient:
        def login(self):
            return "token"

        def completed_tasks(self, agent_id, limit=50):
            calls.append((agent_id, limit))
            return list(rows)

    monkeypatch.setattr(ax, "AdaptixClient", FakeAdaptixClient)

    resp = client.get("/api/ops/adaptix/results",
                      params={"agent_id": "agent-1", "task_id": "101"})
    assert resp.status_code == 200
    assert calls[-1] == ("agent-1", 100)
    assert [t["a_message"] for t in resp.json()["tasks"]] == ["one", "one-b"]

    resp = client.get("/api/ops/adaptix/results",
                      params={"agent_id": "agent-1", "limit": 10})
    assert resp.status_code == 200
    assert calls[-1] == ("agent-1", 10)
    assert len(resp.json()["tasks"]) == 4

    resp = client.get("/api/ops/adaptix/results",
                      params={"agent_id": "agent-1", "limit": 150,
                              "task_id": "202"})
    assert resp.status_code == 200
    assert calls[-1] == ("agent-1", 150)
    assert [t["a_message"] for t in resp.json()["tasks"]] == ["two"]
