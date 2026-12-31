"""Tests for FEAT-02: unified artifact/loot metadata and blob downloads."""

from __future__ import annotations

import base64

import c2backends as cb
import pytest
from app import app
from fastapi.testclient import TestClient


def _client(monkeypatch):
    monkeypatch.delenv("C2STACK_API_KEY", raising=False)
    monkeypatch.delenv("PORTAL_API_KEY", raising=False)
    return TestClient(app, client=("127.0.0.1", 50000))


def test_meridian_artifacts_and_download(monkeypatch):
    row = {
        "id": "r" * 32,
        "result_id": "r" * 32,
        "session_id": "s" * 32,
        "task_id": "t" * 32,
        "module": "builtin/download",
        "status": "ok",
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "ts": 1700000000.0,
        "data_b64": base64.b64encode(b"hosts-bytes").decode(),
        "data_size": 11,
    }
    monkeypatch.setattr(cb, "meridian_results", lambda *a, **k: [
        row, {"result_id": "empty", "task_id": "empty", "module": "builtin/exec",
              "data_b64": None, "data_size": 0, "ts": 1},
    ])
    items = cb.meridian_artifacts()
    assert len(items) == 1
    item = items[0]
    assert item["id"] == "r" * 32
    assert item["backend"] == "meridian"
    assert item["size"] == 11
    assert item["bytes_available"] is True
    assert item["name"].startswith("meridian-builtin-download-")
    assert "data_b64" not in item and "stdout" not in item

    data, name = cb.meridian_artifact_bytes("r" * 32)
    assert data == b"hosts-bytes"
    assert name == item["name"]
    with pytest.raises(cb.ArtifactNotFound):
        cb.meridian_artifact_bytes("missing")
    monkeypatch.setattr(cb, "meridian_results", lambda *a, **k: [
        {"result_id": "r" * 32, "task_id": "t" * 32,
         "module": "builtin/download", "data_b64": None, "ts": 1},
    ])
    with pytest.raises(cb.ArtifactUnavailable):
        cb.meridian_artifact_bytes("r" * 32)
    monkeypatch.setattr(cb, "ARTIFACT_MAX_BYTES", 3)
    monkeypatch.setattr(cb, "meridian_results", lambda *a, **k: [row])
    with pytest.raises(cb.ArtifactTooLarge):
        cb.meridian_artifact_bytes("r" * 32)


def _havoc_raw() -> bytes:
    root = cb.HAVOC_LOOT_ROOT
    good = (
        f"{root}/2026.10.03._14:00:52/agents/4555ab0e/Download/C:/Windows/hosts"
    )
    traversal = f"{root}/2026.10.03._14:00:52/agents/abc/Download/../../secrets"
    not_download = f"{root}/2026.10.03._14:00:52/agents/abc/Console_abc.log"
    parts = []
    for mtime, size, path in (
        ("1700000000.0", "824", good),
        ("1700000001.0", "10", traversal),
        ("1700000002.0", "5", not_download),
    ):
        parts += [mtime.encode(), size.encode(), path.encode()]
    return b"\x00".join(parts) + b"\x00"


def test_parse_havoc_loot_output_filters_safely():
    entries = cb.parse_havoc_loot_output(_havoc_raw())
    assert len(entries) == 1
    entry = entries[0]
    assert entry["name"] == "hosts"
    assert entry["size"] == 824
    assert entry["agent_id"] == "4555ab0e"
    assert entry["bytes_available"] is True
    assert entry["id"].startswith("h-")
    assert entry["_full_path"].endswith("/agents/4555ab0e/Download/C:/Windows/hosts")


def test_havoc_artifacts_and_download(monkeypatch):
    raw = _havoc_raw()

    class Done:
        returncode = 0
        stderr = b""

        def __init__(self, stdout=b""):
            self.stdout = stdout

    monkeypatch.setattr(cb, "resolve_container", lambda svc: "havoc-ctr")

    def fake_run(cmd, **kw):
        if "find" in cmd:
            return Done(raw)
        if "cat" in cmd:
            assert cmd[:4] == ["docker", "exec", "havoc-ctr", "cat"]
            assert cmd[-1].endswith("/Download/C:/Windows/hosts")
            return Done(b"hosts-content")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(cb.subprocess, "run", fake_run)
    items = cb.havoc_artifacts()
    assert len(items) == 1
    assert "_full_path" not in items[0]
    data, name = cb.havoc_artifact_bytes(items[0]["id"])
    assert data == b"hosts-content"
    assert name == "hosts"
    with pytest.raises(cb.ArtifactNotFound):
        cb.havoc_artifact_bytes("h-" + "0" * 24)
    with pytest.raises(cb.ArtifactNotFound):
        cb.havoc_artifact_bytes("../bad")


def test_mythic_artifacts_and_download(monkeypatch):
    file_id = "1514ea74-582a-4a87-a43a-475f0c972b3b"
    filename_hex = b"cadre-src.txt".hex()
    calls: list[str] = []

    def fake_psql(sql, columns=None):
        calls.append(sql)
        if "ORDER BY f.timestamp" in sql:
            return [{
                "id": "70", "file_id": file_id, "host": "WS01", "size": "13",
                "ts": "2026-10-03T20:49:41", "filename_hex": filename_hex,
                "has_bytes": "t",
            }]
        if "SELECT coalesce(f.size, 0), coalesce(encode(f.filename" in sql:
            return [{"size": "13", "filename_hex": filename_hex, "has_bytes": "t"}]
        if "SELECT encode(data" in sql:
            return [{"data_hex": b"mythic-bytes".hex()}]
        raise AssertionError(f"unexpected SQL: {sql}")

    monkeypatch.setattr(cb, "mythic_psql", fake_psql)
    items = cb.mythic_artifacts()
    assert len(items) == 1
    item = items[0]
    assert item["id"] == "y-" + file_id
    assert item["name"] == "cadre-src.txt"
    assert item["path"] == "WS01"
    assert item["bytes_available"] is True
    assert "data_hex" not in item
    data, name = cb.mythic_artifact_bytes(item["id"])
    assert data == b"mythic-bytes"
    assert name == "cadre-src.txt"
    assert all("ORDER BY" in sql or "agent_file_id = '" in sql or
               "unique_id = '" in sql for sql in calls)

    before = len(calls)
    for bad in ("portal", "y-not-a-uuid", "y-1' OR 1=1--"):
        with pytest.raises(cb.ArtifactNotFound):
            cb.mythic_artifact_bytes(bad)
    assert len(calls) == before, "invalid IDs must not reach SQL"

    monkeypatch.setattr(cb, "mythic_psql", lambda sql, columns=None: (
        [{"size": "13", "filename_hex": filename_hex, "has_bytes": "f"}]
        if "SELECT coalesce(f.size" in sql else []))
    with pytest.raises(cb.ArtifactUnavailable):
        cb.mythic_artifact_bytes("y-" + file_id)


def test_artifacts_endpoint_and_download_mapping(monkeypatch):
    monkeypatch.setattr(cb, "meridian_artifacts", lambda: [{
        "id": "r" * 32, "backend": "meridian", "name": "meridian.bin",
        "size": 5, "modified": "2027-01-01T00:00:00+00:00",
        "bytes_available": True,
    }])
    monkeypatch.setattr(cb, "havoc_artifacts",
                        lambda: (_ for _ in ()).throw(cb.BackendError("havoc down")))
    monkeypatch.setattr(cb, "mythic_artifacts", lambda: [{
        "id": "y-" + "1514ea74-582a-4a87-a43a-475f0c972b3b",
        "backend": "mythic", "name": "metadata.txt", "size": 13,
        "modified": "2026-10-03T20:49:41Z", "bytes_available": False,
    }])
    client = _client(monkeypatch)

    response = client.get("/api/ops/artifacts")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["count"] == 2
    assert data["backends"]["meridian"] == {"ok": True, "count": 1}
    assert data["backends"]["havoc"]["ok"] is False
    assert "havoc down" in data["backends"]["havoc"]["error"]
    by_id = {item["id"]: item for item in data["artifacts"]}
    assert by_id["r" * 32]["download_url"] == "/api/ops/artifacts/meridian/" + "r" * 32
    assert by_id["y-1514ea74-582a-4a87-a43a-475f0c972b3b"]["download_url"] is None
    assert "data_b64" not in response.text

    monkeypatch.setattr(
        cb, "meridian_artifact_bytes",
        lambda aid: (b"hello", "../evil name?.bin"))
    download = client.get("/api/ops/artifacts/meridian/" + "r" * 32)
    assert download.status_code == 200
    assert download.content == b"hello"
    assert 'filename="evil_name_.bin"' in download.headers["content-disposition"]

    assert client.get("/api/ops/artifacts/unknown/x").status_code == 404
    monkeypatch.setattr(
        cb, "meridian_artifact_bytes",
        lambda aid: (_ for _ in ()).throw(cb.ArtifactNotFound("missing")))
    assert client.get("/api/ops/artifacts/meridian/x").status_code == 404
    monkeypatch.setattr(
        cb, "meridian_artifact_bytes",
        lambda aid: (_ for _ in ()).throw(cb.ArtifactUnavailable("no bytes")))
    assert client.get("/api/ops/artifacts/meridian/x").status_code == 409
    monkeypatch.setattr(
        cb, "meridian_artifact_bytes",
        lambda aid: (_ for _ in ()).throw(cb.ArtifactTooLarge("too big")))
    assert client.get("/api/ops/artifacts/meridian/x").status_code == 413
    monkeypatch.setattr(
        cb, "meridian_artifact_bytes",
        lambda aid: (_ for _ in ()).throw(cb.BackendError("backend down")))
    assert client.get("/api/ops/artifacts/meridian/x").status_code == 502


def test_artifacts_auth(monkeypatch):
    monkeypatch.setenv("C2STACK_API_KEY", "artifact-test-key")
    monkeypatch.setattr(cb, "meridian_artifacts", lambda: [])
    monkeypatch.setattr(cb, "havoc_artifacts", lambda: [])
    monkeypatch.setattr(cb, "mythic_artifacts", lambda: [])
    client = TestClient(app, client=("127.0.0.1", 50000))
    assert client.get("/api/ops/artifacts").status_code == 401
    ok = client.get("/api/ops/artifacts",
                    headers={"X-API-Key": "artifact-test-key"})
    assert ok.status_code == 200
    assert ok.json()["ok"] is True
