"""Real C2 backend integrations for the portal.

Every function here talks to an ACTUAL backend over the network and returns real
data or an explicit error. Nothing fabricates sessions, HTTP statuses or build
results - the previous implementation returned invented hosts when a backend
was unreachable, which made the UI lie about the lab's state.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from typing import Any

# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------
MYTHIC_ENDPOINT = os.environ.get("MYTHIC_ENDPOINT", "http://mythic_server:17443")
MYTHIC_UI_PORT = os.environ.get("MYTHIC_UI_PORT", "7443")
MYTHIC_USER = os.environ.get("MYTHIC_USERNAME", "mythic_admin")
MYTHIC_PASS = os.environ.get("MYTHIC_PASSWORD", "")
# Empty means resolve dynamically from Compose labels / COMPOSE_PROJECT_NAME.
MYTHIC_DB_CONTAINER = os.environ.get("MYTHIC_DB_CONTAINER", "")

MERIDIAN_HOST = os.environ.get("MERIDIAN_BACKEND_HOST", "meridian")
MERIDIAN_PORT = int(os.environ.get("MERIDIAN_BACKEND_PORT", "8080"))


def _project_name() -> str:
    return (os.environ.get("COMPOSE_PROJECT_NAME") or "c2stack").strip() or "c2stack"


def default_container_name(service: str, project_name: str | None = None) -> str:
    """Canonical Compose container name fallback for this project/service."""
    project = (project_name or _project_name()).strip() or "c2stack"
    return f"{project}-{service}-1"


def resolve_container(service: str, project_name: str | None = None) -> str:
    """Resolve a Compose service container via labels, with a name fallback.

    Uses Compose labels so non-default ``COMPOSE_PROJECT_NAME`` deployments and
    custom container names work. Falls back to
    ``${COMPOSE_PROJECT_NAME:-c2stack}-<service>-1`` when Docker is unavailable
    or does not return exactly one match.
    """
    project = (project_name or _project_name()).strip() or "c2stack"
    try:
        done = subprocess.run(
            [
                "docker", "ps", "--all",
                "--filter", f"label=com.docker.compose.project={project}",
                "--filter", f"label=com.docker.compose.service={service}",
                "--format", "{{.Names}}",
            ],
            capture_output=True, text=True, timeout=3, check=False,
        )
        names = [line.strip() for line in (done.stdout or "").splitlines()
                 if line.strip()]
        if done.returncode == 0 and len(names) == 1:
            return names[0]
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return default_container_name(service, project)


REDIRECTOR_HOST = os.environ.get("REDIRECTOR_HOST", "redirector")
_REDIRECTOR_HOST_BASELINE = REDIRECTOR_HOST
REDIRECTOR_PORT = int(os.environ.get("REDIRECTOR_HTTP_PORT", "80"))
_REDIRECTOR_PORT_BASELINE = REDIRECTOR_PORT


def _default_redirector_internal_port(host: str, published_port: int) -> int:
    """Port the redirector listens on inside its container / loopback host.

    The published ``REDIRECTOR_HTTP_PORT`` maps host:published -> container:80.
    When the portal talks to the redirector service over Docker DNS, the
    container-internal port is 80 regardless of the host port. A loopback host
    (host-side portal or test) still uses the published port.
    """
    normalized = (host or "").strip().strip("[]").lower()
    if normalized == "localhost":
        return published_port
    try:
        if ipaddress.ip_address(normalized).is_loopback:
            return published_port
    except ValueError:
        pass
    return 80


def _labconfig_get(key: str, fallback: str = "") -> str:
    try:
        import labconfig
        value = labconfig.get(key)
        if value is not None:
            return str(value)
    except Exception:
        pass
    return fallback


def get_redirector_host() -> str:
    """Resolve redirector host dynamically, honoring test-patched attributes."""
    if REDIRECTOR_HOST != _REDIRECTOR_HOST_BASELINE:
        return REDIRECTOR_HOST
    return os.environ.get("REDIRECTOR_HOST", "redirector")


def get_redirector_port() -> int:
    """Resolve the host-published redirector port dynamically."""
    if REDIRECTOR_PORT != _REDIRECTOR_PORT_BASELINE:
        try:
            return int(REDIRECTOR_PORT)
        except (TypeError, ValueError):
            pass
    value = _labconfig_get(
        "redirector_http_port",
        os.environ.get("REDIRECTOR_HTTP_PORT", "80"),
    )
    try:
        return int(value)
    except (TypeError, ValueError):
        return 80


def _redirector_internal_port() -> int:
    raw = os.environ.get("REDIRECTOR_INTERNAL_PORT", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return _default_redirector_internal_port(REDIRECTOR_HOST, REDIRECTOR_PORT)


REDIRECTOR_INTERNAL_PORT = _redirector_internal_port()
_REDIRECTOR_INTERNAL_PORT_BASELINE = REDIRECTOR_INTERNAL_PORT


def get_redirector_internal_port() -> int:
    """Resolve the container-internal/loopback redirector port dynamically."""
    if REDIRECTOR_INTERNAL_PORT != _REDIRECTOR_INTERNAL_PORT_BASELINE:
        try:
            return int(REDIRECTOR_INTERNAL_PORT)
        except (TypeError, ValueError):
            pass
    raw = os.environ.get("REDIRECTOR_INTERNAL_PORT", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return _default_redirector_internal_port(
        get_redirector_host(), get_redirector_port())


# Victim/target host the operator drives over SSH (user@host). No defaults:
# a lab on other addressing must configure these explicitly.
VICTIM_SSH = os.environ.get("VICTIM_SSH_TARGET", "")
_VICTIM_SSH_BASELINE = VICTIM_SSH
VICTIM_SSH_KEY = os.environ.get("VICTIM_SSH_KEY", "")
_VICTIM_SSH_KEY_BASELINE = VICTIM_SSH_KEY


def get_victim_ssh() -> str:
    """Resolve VICTIM_SSH_TARGET dynamically from labconfig/env."""
    if VICTIM_SSH != _VICTIM_SSH_BASELINE:
        return VICTIM_SSH
    return _labconfig_get(
        "victim_ssh_target",
        os.environ.get("VICTIM_SSH_TARGET", ""),
    )


def get_victim_ssh_key() -> str:
    """Resolve the victim SSH key path dynamically from env."""
    if VICTIM_SSH_KEY != _VICTIM_SSH_KEY_BASELINE:
        return VICTIM_SSH_KEY
    return (os.environ.get("VICTIM_SSH_KEY", "")
            or os.environ.get("VICTIM_SSH_KEY_PATH", ""))


class BackendError(RuntimeError):
    """A backend was unreachable or returned an error. Never swallowed."""


class ArtifactNotFound(BackendError):
    """The requested artifact does not exist (or is no longer present)."""


class ArtifactUnavailable(BackendError):
    """The artifact metadata exists but its bytes are not stored."""


class ArtifactTooLarge(BackendError):
    """The artifact exceeds the bounded download size."""


ARTIFACT_MAX_BYTES = 10 * 1024 * 1024
HAVOC_LOOT_ROOT = "/opt/havoc/teamserver/data/loot"
_ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MYTHIC_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")


def _iso_ts(value: Any) -> str:
    try:
        stamp = float(value)
        if stamp > 10**12:
            stamp /= 1000.0
        return datetime.fromtimestamp(stamp, tz=UTC).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return str(value or "")[:64]


# --------------------------------------------------------------------------
# generic helpers
# --------------------------------------------------------------------------
def _json_or_raise(raw: bytes, what: str) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BackendError(f"{what}: response was not JSON ({exc})") from exc
    if isinstance(data, dict) and data.get("status") == "error":
        raise BackendError(str(data.get("error") or "unknown backend error"))
    return data if isinstance(data, dict) else {"data": data}


# --------------------------------------------------------------------------
# Mythic
# --------------------------------------------------------------------------
class MythicClient:
    """Minimal Mythic REST client (JWT auth, v1.4 webhooks)."""

    def __init__(self, endpoint: str = MYTHIC_ENDPOINT) -> None:
        self.endpoint = endpoint.rstrip("/")
        self._token: str | None = None

    def _login(self) -> str:
        if self._token:
            return self._token
        if not MYTHIC_PASS:
            raise BackendError(
            "MYTHIC_PASSWORD is required; configure the generated Mythic admin password"
        )
        body = json.dumps({"username": MYTHIC_USER, "password": MYTHIC_PASS}).encode()
        req = urllib.request.Request(
            f"{self.endpoint}/auth", data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = _json_or_raise(resp.read(), "mythic /auth")
        except BackendError:
            raise
        except Exception as exc:
            raise BackendError(f"mythic /auth unreachable: {exc}") from exc
        token = data.get("access_token")
        if not token:
            raise BackendError("mythic /auth returned no access_token")
        self._token = token
        return token

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        token = self._login()
        body = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"{self.endpoint}{path}", data=body,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {token}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return _json_or_raise(resp.read(), f"mythic {path}")
        except BackendError:
            raise
        except Exception as exc:
            raise BackendError(f"mythic {path} failed: {exc}") from exc

    def get(self, path: str, timeout: int = 30) -> bytes:
        token = self._login()
        req = urllib.request.Request(
            f"{self.endpoint}{path}",
            headers={"Authorization": f"Bearer {token}"}, method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            raise BackendError(f"mythic GET {path} failed: {exc}") from exc


def mythic_task_output(task_id: int) -> list[str]:
    """Response texts for one Mythic task, oldest first.

    In this stack task.stdout only ever holds the creation-time notice (the
    agent's process_response sets no output, so the server never overwrites
    it). The agent's REAL output lives in the `response` table (bytea) — see
    matrix §1.3. Read that instead of pretending stdout has the answer.
    """
    rows = mythic_psql(
        "SELECT convert_from(response, 'UTF8') FROM response "
        f"WHERE task_id={int(task_id)} ORDER BY id;",
        ["text"])
    return [r["text"] for r in rows if r.get("text")]


def mythic_psql(sql: str, columns: list[str] | None = None) -> list[dict[str, str]]:
    """Run a query inside the Mythic postgres container. Returns [] on failure
    so callers can distinguish 'no rows' from 'unreachable' via is_available()."""
    container = MYTHIC_DB_CONTAINER or resolve_container("mythic_postgres")
    cmd = [
        "docker", "exec", container,
        "psql", "-U", "mythic_user", "-d", "mythic_db",
        "-t", "-A", "-F", "\t", "-c", sql,
    ]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=25, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise BackendError(f"psql unavailable: {exc}") from exc
    if done.returncode != 0:
        raise BackendError(done.stderr.decode("utf-8", "replace")[:200])
    out = done.stdout.decode("utf-8", "replace").strip()
    if not out:
        return []
    rows = []
    for line in out.split("\n"):
        if not line.strip():
            continue
        vals = line.split("\t")
        if columns:
            # Map positionally onto the requested column names. psql -t -A
            # emits bare values, so positional mapping is the only reliable
            # way (dict(zip(vals, vals)) silently collapses every row to one
            # key/value pair).
            rows.append({c: (vals[i] if i < len(vals) else "") for i, c in enumerate(columns)})
        else:
            rows.append({"value": vals[0]} if len(vals) == 1
                        else dict(zip(vals[0::2], vals[1::2], strict=False)))
    return rows


# --------------------------------------------------------------------------
# Meridian
# --------------------------------------------------------------------------
MERIDIAN_EVENTS_PATH = "/root/.meridian/events.jsonl"
MERIDIAN_EVENTS_MAX_BYTES = 262144

_MERIDIAN_TAIL_SCRIPT = (
    "import sys\n"
    "path, max_bytes = sys.argv[1], int(sys.argv[2])\n"
    "with open(path, 'rb') as fh:\n"
    "    fh.seek(0, 2)\n"
    "    size = fh.tell()\n"
    "    start = max(0, size - max_bytes)\n"
    "    fh.seek(start)\n"
    "    data = fh.read()\n"
    "if start > 0:\n"
    "    nl = data.find(b'\\n')\n"
    "    data = data[nl + 1:] if nl != -1 else b''\n"
    "sys.stdout.buffer.write(data)\n"
)


def _meridian_events_tail(container: str, max_bytes: int = MERIDIAN_EVENTS_MAX_BYTES) -> str:
    """Read a bounded tail of Meridian's JSONL events file (read-only)."""
    try:
        done = subprocess.run(
            [
                "docker", "exec", container, "python3", "-c",
                _MERIDIAN_TAIL_SCRIPT, MERIDIAN_EVENTS_PATH, str(max_bytes),
            ],
            capture_output=True, timeout=10, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        raise BackendError(f"meridian events unavailable: {exc}") from exc
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace")[:200].strip()
        raise BackendError(f"meridian events unavailable: {detail or done.returncode}")
    return done.stdout.decode("utf-8", "replace")


def parse_meridian_dns_events(
    text: str,
    since: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Parse only safe, bounded framing metadata from dns_frame JSONL lines."""
    events: list[dict[str, Any]] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("event") != "dns_frame":
            continue
        marker = str(obj.get("marker") or "").lower()
        if marker not in ("uk", "uc", "ue", "g"):
            continue
        ts = str(obj.get("ts") or "")
        if not ts or (since and ts <= since):
            continue
        item: dict[str, Any] = {"ts": ts[:64], "marker": marker}
        for key, max_len in (("msgid", 64), ("status", 40), ("ip", 64)):
            value = obj.get(key)
            if value is not None:
                item[key] = str(value)[:max_len]
        for key in ("seq", "chunk_len", "chunks"):
            value = obj.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 1_000_000:
                item[key] = value
        events.append(item)
    events.sort(key=lambda item: item["ts"])
    limit = max(1, min(int(limit), 500))
    if len(events) > limit:
        events = events[-limit:]
    return events


def meridian_events(limit: int = 100, since: str | None = None) -> dict[str, Any]:
    """Bounded read-only DNS frame events from Meridian's events.jsonl."""
    try:
        limit_int = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit_int = 100
    since_clean = str(since).strip() if since else None
    if since_clean and len(since_clean) > 64:
        raise BackendError("since cursor too long")
    container = resolve_container("meridian")
    raw = _meridian_events_tail(container, MERIDIAN_EVENTS_MAX_BYTES)
    events = parse_meridian_dns_events(raw, since=since_clean, limit=limit_int)
    cursor = events[-1]["ts"] if events else since_clean
    return {
        "ok": True,
        "events": events,
        "count": len(events),
        "cursor": cursor,
        "since": since_clean,
        "source": "meridian.events.jsonl",
        "bounded_bytes": MERIDIAN_EVENTS_MAX_BYTES,
    }


def _meridian_cli(args: list[str], container: str | None = None) -> str:
    container = container or resolve_container("meridian")
    cmd = ["docker", "exec", container, "meridian", *args]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise BackendError(f"meridian CLI unavailable: {exc}") from exc
    if done.returncode != 0:
        raise BackendError(done.stderr.decode("utf-8", "replace")[:200])
    return done.stdout.decode("utf-8", "replace")


def meridian_sessions() -> list[dict[str, Any]]:
    raw = _meridian_cli(["sessions", "--json"])
    try:
        data = json.loads(raw[raw.index("["):raw.rindex("]") + 1])
    except (ValueError, IndexError):
        # last line is the JSON array
        for line in reversed(raw.strip().split("\n")):
            line = line.strip()
            if line.startswith("["):
                try:
                    data = json.loads(line)
                except ValueError as exc:
                    raise BackendError(f"meridian sessions JSON: {exc}") from exc
                break
        else:
            raise BackendError("meridian sessions: no JSON array in output")
    out = []
    for s in data if isinstance(data, list) else []:
        out.append({
            "id": s.get("id", ""),
            "backend": "meridian",
            "hostname": s.get("hostname") or s.get("host") or "?",
            "username": s.get("user") or s.get("username") or "?",
            "os": f"{s.get('os','?')} {s.get('arch','')}".strip(),
            # meridian's session record has no process-name field (verified
            # against `meridian sessions --json`), only a pid. Showing the pid
            # alone beats a bare "?" which read as missing data.
            "process": "",
            "pid": s.get("pid") or s.get("process_id") or "",
            "transport": "HTTP" if s.get("listener") == "http" else "DNS TXT",
            "interval": s.get("interval"),
            "last_seen": s.get("last_seen", 0),
            "is_alive": bool(s.get("alive", s.get("is_alive", False))),
        })
    return out


def meridian_exec(session_id: str, command_line: str) -> dict[str, Any]:
    """Queue a command. Meridian's CLI takes the raw command line positionally."""
    raw = _meridian_cli(["exec", session_id, command_line, "--json"])
    for line in reversed(raw.strip().split("\n")):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError as exc:
                raise BackendError(f"meridian exec JSON: {exc}") from exc
    raise BackendError("meridian exec: no JSON in output")


def meridian_results(session_id: str | None = None) -> list[dict[str, Any]]:
    args = ["results", "--json"] + ([session_id] if session_id else [])
    raw = _meridian_cli(args)
    for line in reversed(raw.strip().split("\n")):
        line = line.strip()
        if line.startswith("["):
            try:
                data = json.loads(line)
            except ValueError as exc:
                raise BackendError(f"meridian results JSON: {exc}") from exc
            break
    else:
        raise BackendError("meridian results: no JSON array")
    out = []
    for r in data if isinstance(data, list) else []:
        stdout = _decode_b64_text(r.get("stdout_b64"))
        stderr = _decode_b64_text(r.get("stderr_b64"))
        data_b64 = r.get("data_b64")
        try:
            data_size = len(base64.b64decode(data_b64)) if data_b64 else 0
        except Exception:
            data_size = len(data_b64 or "") * 3 // 4
        out.append({
            "id": r.get("id", ""),
            "result_id": r.get("id", ""),
            "session_id": r.get("session_id", ""),
            "task_id": r.get("task_id", ""),
            "module": r.get("module", ""),
            "status": r.get("status", ""),
            "exit_code": r.get("exit_code"),
            "stdout": stdout,
            "stderr": stderr,
            "ts": r.get("ts"),
            # builtin/download file bytes (None for other modules). Surfaced
            # so retrieved files are actually reachable from the portal.
            "data_b64": data_b64,
            "data_size": data_size,
        })
    return out


def _meridian_artifact_id(row: dict[str, Any]) -> str:
    raw = str(row.get("result_id") or row.get("task_id") or "")
    if _ARTIFACT_ID_RE.fullmatch(raw):
        return raw
    return "h-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _meridian_artifact_name(row: dict[str, Any]) -> str:
    module = str(row.get("module") or "download").replace("/", "-")
    task = str(row.get("task_id") or "")[:8]
    aid = _meridian_artifact_id(row)[:8]
    return f"meridian-{module}-{task or aid}.bin"


def meridian_artifacts() -> list[dict[str, Any]]:
    """Metadata for Meridian builtin/download results (never raw base64)."""
    out: list[dict[str, Any]] = []
    for row in meridian_results():
        if not row.get("data_b64"):
            continue
        aid = _meridian_artifact_id(row)
        task_id = str(row.get("task_id") or "")
        session_id = str(row.get("session_id") or "")
        size = int(row.get("data_size") or 0)
        out.append({
            "id": aid,
            "backend": "meridian",
            "name": _meridian_artifact_name(row),
            "path": f"session {session_id or '?'} / task {task_id or '?'}",
            "size": size,
            "modified": _iso_ts(row.get("ts")),
            "bytes_available": True,
            "session_id": session_id,
            "task_id": task_id,
            "module": str(row.get("module") or ""),
        })
    out.sort(key=lambda item: (item["modified"], item["id"]), reverse=True)
    return out[:200]


def meridian_artifact_bytes(artifact_id: str) -> tuple[bytes, str]:
    """Return (bytes, filename) for one Meridian download result."""
    if not _ARTIFACT_ID_RE.fullmatch(str(artifact_id or "")):
        raise ArtifactNotFound("invalid Meridian artifact id")
    for row in meridian_results():
        if _meridian_artifact_id(row) != artifact_id:
            continue
        data_b64 = row.get("data_b64")
        if not data_b64:
            raise ArtifactUnavailable("Meridian result has no stored file bytes")
        try:
            data = base64.b64decode(data_b64, validate=True)
        except Exception as exc:
            raise BackendError(f"Meridian artifact decode failed: {exc}") from exc
        if len(data) > ARTIFACT_MAX_BYTES:
            raise ArtifactTooLarge(
                f"artifact is {len(data)} bytes; limit is {ARTIFACT_MAX_BYTES}")
        return data, _meridian_artifact_name(row)
    raise ArtifactNotFound("Meridian artifact not found")


def _decode_b64_text(value: str | None) -> str:
    if not value:
        return ""
    try:
        return base64.b64decode(value).decode("utf-8", "replace")
    except Exception:
        return ""


# --------------------------------------------------------------------------
# Artifacts / loot (Meridian download results, Havoc loot, Mythic downloads)
# --------------------------------------------------------------------------
def parse_havoc_loot_output(raw: bytes, root: str = HAVOC_LOOT_ROOT) -> list[dict[str, Any]]:
    """Parse NUL-separated find -printf output into safe loot metadata."""
    parts = raw.split(b"\x00")
    root_prefix = root.rstrip("/") + "/"
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx in range(0, len(parts) - 2, 3):
        mtime_b, size_b, path_b = parts[idx], parts[idx + 1], parts[idx + 2]
        if not path_b:
            continue
        path = path_b.decode("utf-8", "replace")
        if not path.startswith(root_prefix):
            continue
        rel = path[len(root_prefix):]
        if not rel or rel.startswith("/"):
            continue
        components = rel.split("/")
        if any(part in ("", ".", "..") for part in components):
            continue
        if "agents" not in components or "Download" not in components:
            continue
        try:
            mtime = float(mtime_b.decode("ascii", "replace"))
        except (TypeError, ValueError):
            mtime = 0.0
        try:
            size = int(size_b.decode("ascii", "replace"))
        except (TypeError, ValueError):
            continue
        if size < 0:
            continue
        aid = "h-" + hashlib.sha256(rel.encode("utf-8")).hexdigest()[:24]
        if aid in seen:
            continue
        seen.add(aid)
        agent = components[components.index("agents") + 1] if (
            components.index("agents") + 1 < len(components)) else ""
        entries.append({
            "id": aid,
            "backend": "havoc",
            "name": components[-1] or f"havoc-{aid}",
            "path": rel,
            "size": size,
            "modified": _iso_ts(mtime),
            "bytes_available": True,
            "agent_id": agent,
            "_full_path": path,
        })
    entries.sort(key=lambda item: (item["modified"], item["id"]), reverse=True)
    return entries[:200]


def _havoc_loot_entries(container: str | None = None) -> list[dict[str, Any]]:
    container = container or resolve_container("havoc")
    cmd = [
        "docker", "exec", container, "find", HAVOC_LOOT_ROOT,
        "-path", "*/agents/*/Download/*", "-type", "f",
        "-printf", "%T@\\0%s\\0%p\\0",
    ]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        raise BackendError(f"havoc loot unavailable: {exc}") from exc
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace")[:200].strip()
        raise BackendError(f"havoc loot unavailable: {detail or done.returncode}")
    return parse_havoc_loot_output(done.stdout)


def havoc_artifacts() -> list[dict[str, Any]]:
    entries = _havoc_loot_entries()
    return [{key: value for key, value in item.items() if not key.startswith("_")}
            for item in entries]


def havoc_artifact_bytes(artifact_id: str) -> tuple[bytes, str]:
    if not _ARTIFACT_ID_RE.fullmatch(str(artifact_id or "")):
        raise ArtifactNotFound("invalid Havoc artifact id")
    entries = _havoc_loot_entries()
    match = next((item for item in entries if item["id"] == artifact_id), None)
    if match is None:
        raise ArtifactNotFound("Havoc artifact not found")
    if match["size"] > ARTIFACT_MAX_BYTES:
        raise ArtifactTooLarge(
            f"artifact is {match['size']} bytes; limit is {ARTIFACT_MAX_BYTES}")
    container = resolve_container("havoc")
    try:
        done = subprocess.run(
            ["docker", "exec", container, "cat", match["_full_path"]],
            capture_output=True, timeout=20, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        raise BackendError(f"havoc artifact read failed: {exc}") from exc
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace")[:200].strip()
        raise BackendError(f"havoc artifact read failed: {detail or done.returncode}")
    data = done.stdout
    if len(data) > ARTIFACT_MAX_BYTES:
        raise ArtifactTooLarge(
            f"artifact is {len(data)} bytes; limit is {ARTIFACT_MAX_BYTES}")
    return data, match["name"]


def _decode_hex_text(value: str) -> str:
    if not value:
        return ""
    try:
        return bytes.fromhex(value).decode("utf-8", "replace")
    except ValueError:
        return ""


def mythic_artifacts() -> list[dict[str, Any]]:
    """Metadata for Mythic agent-downloaded files stored in filemeta."""
    rows = mythic_psql(
        "SELECT f.id, f.agent_file_id, coalesce(f.host, ''), "
        "coalesce(f.size, 0), "
        "coalesce(to_char(f.timestamp, 'YYYY-MM-DD\"T\"HH24:MI:SS'), ''), "
        "coalesce(encode(f.filename, 'hex'), ''), "
        "EXISTS(SELECT 1 FROM agentstorage a WHERE a.unique_id = f.agent_file_id) "
        "FROM filemeta f "
        "WHERE f.deleted = false AND f.complete = true "
        "AND f.is_download_from_agent = true "
        "ORDER BY f.timestamp DESC NULLS LAST, f.id DESC LIMIT 100;",
        ["id", "file_id", "host", "size", "ts", "filename_hex", "has_bytes"])
    out: list[dict[str, Any]] = []
    for row in rows:
        file_id = str(row.get("file_id") or "")
        if not _MYTHIC_UUID_RE.fullmatch(file_id):
            continue
        try:
            size = int(str(row.get("size") or "0"))
        except ValueError:
            size = 0
        timestamp = str(row.get("ts") or "")[:64]
        if timestamp and not timestamp.endswith("Z"):
            timestamp += "Z"
        filename = _decode_hex_text(str(row.get("filename_hex") or ""))
        has_bytes = str(row.get("has_bytes") or "").lower() in ("t", "true", "1")
        aid = "y-" + file_id.lower()
        out.append({
            "id": aid,
            "backend": "mythic",
            "name": filename or f"mythic-download-{aid[2:10]}.bin",
            "path": str(row.get("host") or ""),
            "size": size,
            "modified": timestamp,
            "bytes_available": has_bytes,
            "host": str(row.get("host") or ""),
        })
    return out


def mythic_artifact_bytes(artifact_id: str) -> tuple[bytes, str]:
    if not str(artifact_id or "").startswith("y-"):
        raise ArtifactNotFound("invalid Mythic artifact id")
    file_id = artifact_id[2:]
    if not _MYTHIC_UUID_RE.fullmatch(file_id):
        raise ArtifactNotFound("invalid Mythic artifact id")
    rows = mythic_psql(
        "SELECT coalesce(f.size, 0), coalesce(encode(f.filename, 'hex'), ''), "
        "EXISTS(SELECT 1 FROM agentstorage a WHERE a.unique_id = f.agent_file_id) "
        "FROM filemeta f "
        "WHERE f.deleted = false AND f.complete = true "
        "AND f.is_download_from_agent = true "
        f"AND f.agent_file_id = '{file_id}' LIMIT 1;",
        ["size", "filename_hex", "has_bytes"])
    if not rows:
        raise ArtifactNotFound("Mythic artifact not found")
    row = rows[0]
    if str(row.get("has_bytes") or "").lower() not in ("t", "true", "1"):
        raise ArtifactUnavailable(
            "Mythic artifact metadata exists but no bytes are stored in agentstorage")
    try:
        size = int(str(row.get("size") or "0"))
    except ValueError:
        size = 0
    if size > ARTIFACT_MAX_BYTES:
        raise ArtifactTooLarge(
            f"artifact is {size} bytes; limit is {ARTIFACT_MAX_BYTES}")
    data_rows = mythic_psql(
        f"SELECT encode(data, 'hex') FROM agentstorage "
        f"WHERE unique_id = '{file_id}' LIMIT 1;",
        ["data_hex"])
    if not data_rows or not data_rows[0].get("data_hex"):
        raise ArtifactUnavailable("Mythic artifact bytes are unavailable")
    try:
        data = bytes.fromhex(str(data_rows[0].get("data_hex") or ""))
    except ValueError as exc:
        raise BackendError(f"Mythic artifact decode failed: {exc}") from exc
    if len(data) > ARTIFACT_MAX_BYTES:
        raise ArtifactTooLarge(
            f"artifact is {len(data)} bytes; limit is {ARTIFACT_MAX_BYTES}")
    filename = _decode_hex_text(str(row.get("filename_hex") or ""))
    return data, filename or f"mythic-{file_id}.bin"


# --------------------------------------------------------------------------
# Redirector - REAL probe, no simulation
# --------------------------------------------------------------------------
def probe_redirector(path: str, headers: dict[str, str] | None = None,
                     method: str = "GET", timeout: float = 6.0) -> dict[str, Any]:
    """Actually issue an HTTP request through the redirector and report the real
    status, byte length and whether the CloudEdge decoy came back.

    Decoy detection is by content, not by a hardcoded size: the decoy page is
    ~406 bytes and contains 'CloudEdge'. A backend 404 is 0 or 14 bytes.
    """
    url = (
        f"http://{get_redirector_host()}:{get_redirector_internal_port()}"
        f"{path if path.startswith('/') else '/' + path}"
    )
    req = urllib.request.Request(url, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        body = exc.read()
        status = exc.code
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
    except Exception as exc:
        return {
            "ok": False, "url": url, "error": str(exc),
            "status": None, "bytes": 0, "is_decoy": None,
            "verdict": "unreachable",
            "explanation": "redirector did not respond",
        }
    text = body.decode("utf-8", errors="replace")
    is_decoy = "CloudEdge" in text
    if is_decoy:
        verdict = "decoy"
        explanation = "CloudEdge decoy page served - request did NOT reach a C2 backend"
    elif status in (502, 503, 504):
        verdict = "backend_down"
        explanation = f"route matched but the backend refused the connection (HTTP {status})"
    else:
        verdict = "backend"
        explanation = f"routed to a C2 backend (HTTP {status}, {len(body)} bytes)"
    return {
        "ok": True, "url": url, "status": status, "bytes": len(body),
        "content_type": ctype, "is_decoy": is_decoy,
        "verdict": verdict, "explanation": explanation,
        "preview": text[:160],
    }


# --------------------------------------------------------------------------
# victim/target host, over SSH
# --------------------------------------------------------------------------
def _victim_host() -> str:
    """Host part of the configured VICTIM_SSH target (user@host → host)."""
    target = get_victim_ssh().rsplit("@", 1)[-1].strip()
    return target.split(":")[0] if target else ""


def victim_exec(command: str, timeout: int = 30) -> dict[str, Any]:
    """Run a command on the configured victim/target host over SSH.

    Detached launch uses WMI Win32_Process.Create so the process is not
    killed when the SSH session closes.
    """
    target = get_victim_ssh()
    if not target:
        return {"ok": False, "error": "VICTIM_SSH_TARGET is not configured"}
    key_path = get_victim_ssh_key()
    key = key_path if key_path and os.path.exists(key_path) else None
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12"]
    if key:
        cmd += ["-i", key]
    cmd += [target, command]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"ssh timed out after {timeout}s"}
    except FileNotFoundError:
        return {"ok": False, "error": "ssh client not found in the portal container"}
    return {
        "ok": done.returncode == 0,
        "returncode": done.returncode,
        "stdout": done.stdout.decode("utf-8", "replace"),
        "stderr": done.stderr.decode("utf-8", "replace"),
    }


def victim_reachable() -> bool:
    host = _victim_host()
    if not host:
        return False
    try:
        with socket.create_connection((host, 22), timeout=3):
            return True
    except OSError:
        return False
