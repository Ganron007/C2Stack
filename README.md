# C2Stack

<p align="center">
  <img src="assets/c2stack-logo.svg" alt="C2Stack Logo" width="620">
</p>

<p align="center">
  <a href="https://github.com/Ganron007/C2Stack"><img src="https://img.shields.io/badge/Status-v3.2.0-blue.svg" alt="Status"></a>
  <a href="https://github.com/Ganron007/C2Stack"><img src="https://img.shields.io/badge/Platform-Docker%20Compose-amber.svg" alt="Platform"></a>
  <a href="https://github.com/Ganron007/C2Stack"><img src="https://img.shields.io/badge/Redirector-Apache%20Proxy-red.svg" alt="Redirector"></a>
  <a href="https://github.com/Ganron007/C2Stack"><img src="https://img.shields.io/badge/DNS%20C2-Meridian%20Tunnel-green.svg" alt="DNS C2"></a>
</p>

C2Stack runs a header-aware **Apache redirector** in front of five C2 frameworks as Docker containers. Your existing **Kali VM** is the operator workstation — it runs the C2 clients and attack tooling, reaching the frameworks through published control ports.

- **Meridian + Sliver + Havoc** — start by default. No extra flags needed.
- **Mythic** — profile-gated (`--profile mythic`). Pulls upstream image.
- **Adaptix** — profile-gated (`--profile adaptix`). Builds from source (~5 min first run).

> [!NOTE]
> **Docker-First C2 Framework Training Environment** — a containerized practice range that turns any lab into a safe, multi-tier C2 playground with zero VM management overhead for backends.

---

## Architecture

<p align="center">
  <img src="assets/c2stack-architecture.svg" alt="C2Stack Architecture" width="960">
</p>

### Traffic Flow & OPSEC Boundaries

1. **Callback Initiation**: A payload on a victim calls back to `http://<redirector-host>:<REDIRECTOR_HTTP_PORT>/<prefix>` with header `X-Request-ID: cadre-c2`, or sends UDP DNS TXT queries to `<redirector-host>:<MERIDIAN_DNS_PORT>` (default `15353`, mapped to the container's `5353/udp` — Windows mDNS occupies 5353 on the host).
2. **Header Inspection**: The Apache redirector validates the header:
   - **Valid Header**: Proxies to the matching C2 container over the Docker networks based on the URI prefix.
   - **Missing / Invalid Header**: Serves a benign **CloudEdge CDN Decoy Page** for that redirector request. The decoy does not protect separately published operator ports.
3. **Network Boundaries**: `c2_core` is an internal back-channel. Framework and portal services are also attached to the non-internal `c2_edge` network, and operator ports are host-published. They can have direct egress and direct host access, so protect those ports with host/network ACLs. The redirector is the intended victim-facing HTTP callback path; Meridian DNS is separately host-published.
4. **Out-of-band cloud C2 (Loki-style Azure Blob)**: *not part of this stack*. Configured HTTP callbacks use the redirector and DNS callbacks use the separately published Meridian listener; the Docker network still permits service egress.

---

## Quick Start

Prerequisites:
- Docker Desktop running on the host (Windows / Linux / macOS).
- A Kali VM as the operator workstation (or host shell).
- Host reachable from your lab network.

```powershell
# Windows (Docker Desktop)
cd C2Stack\Docker
.\docker-bootstrap.ps1               # redirector + meridian + sliver + havoc (default)
.\docker-bootstrap.ps1 -Mythic       # also bring up Mythic
.\docker-bootstrap.ps1 -Adaptix      # also bring up Adaptix (builds from source)
.\docker-bootstrap.ps1 -All          # all frameworks
```

```bash
# Linux / macOS
cd C2Stack/Docker
./docker-bootstrap.sh               # redirector + meridian + sliver + havoc (default)
./docker-bootstrap.sh --mythic      # also bring up Mythic
./docker-bootstrap.sh --adaptix     # also bring up Adaptix (builds from source)
./docker-bootstrap.sh --all         # all frameworks
```

This copies `.env.example` → `.env`, generates unique framework, database,
broker, and optional Kali VNC passwords into the ignored `.env` without
printing them, then builds the images and starts the stack. Run the bootstrap
before invoking Compose directly; Mythic and Kali Compose profiles require
their generated credentials. On an existing Mythic database volume, bootstrap
stops if the Mythic credentials are absent from `.env`; restore the credentials
that match that volume before continuing.

### Point it at your network

Nothing is hardcoded to one lab. Open the portal at `http://localhost:8000`
→ **⚙️ Lab Config** and set:

| Setting | Why |
|---|---|
| **Victim-facing C2 / redirector IP** | The address implants call back to. Everything else derives from it: Havoc `Hosts`, Sliver `c2_url`, Adaptix `callback_address`, Mythic `callback_host`, and every generated stager. Set it to this host **as seen from the victim network**. Changing it also requires pressing **Render config for the stack** and restarting `havoc` for new Havoc Demon builds (`havoc.yaotl` `Hosts`). |
| **C2 header name / value** | The redirector returns the decoy to anything missing it, so these must match across the redirector, all five framework listeners, and the stagers. Meridian's rendered HTTP listener receives the same gate; the static `mythic/httpx` seed JSON is not templated and must be edited to match rotations. |
| **Per-framework URI prefixes** | The redirector routes each framework is proxied on, including the separate `mythic_httpx_uri_prefix` route (6 routes total, 5 frameworks). |
| **Ports** | Redirector HTTP, Sliver/Havoc/Adaptix control, Mythic REST, and Meridian DNS UDP (`meridian_dns_port`). |
| **Meridian DNS domain** | The DNS TXT C2 zone. |
| **Victim SSH target** | `user@host` for the `/api/ops/victim` helper. |

Settings marked **PORTAL** apply immediately. For settings marked **STACK**,
press **"Render config for the stack"** in the same tab — the portal writes
the real Apache vhost, Meridian listener config and Havoc profile into a
shared volume — then restart the named containers:

```powershell
cd C2Stack\Docker
docker compose --env-file .env up -d --force-recreate redirector meridian havoc
```

`VICTIM_REDIRECTOR_IP` is portal-scope for stagers and teamserver API defaults,
but Havoc bakes `Hosts` into `havoc.yaotl`, so render + restart `havoc` before
new Demon builds; `SLIVER_HEADER_GATE` defaults to `off` (path-only) because
vanilla Sliver HTTP implants send no custom header. Non-default
`REDIRECTOR_HTTP_PORT` changes only the host-published/callback port: Apache,
Havoc (`PortBind=80`), Adaptix (`port_bind=80`), and the portal's internal
probe stay on container port `80`.

The same tab's **Stack Config Drift** panel is a read-only check of current
settings, the last `lab_render` files, and live containers. It reports
`render_required`, `restart_required`, `recreate_required` (host-published
ports need a Compose recreate), and `manual_sync_required` for the static
`mythic_httpx` seed, and offers an explicitly confirmed restart of
`redirector`, `meridian`, and `havoc` only.

You can also configure everything up front by editing `Docker/.env` directly —
the portal reads it as its fallback, so the UI is an override, not a
requirement. And if you would rather run file-only, the tab still emits the
matching `.env` lines.

---

## Components

| Container | Role | C2 Port (Internal) | Operator / Control Port | Egress Transports |
|---|---|:---:|:---:|:---|
| **`portal`** | Flight Control & Visual Learning Hub | — | 8000 (Web UI / API) | Container control, OPSEC tracer, DNS dissector |
| **`redirector`** | Apache header-based proxy + decoy CDN | 80 (published) | — | HTTP / HTTPS Proxy |
| **`meridian`** | Dual-transport Go stdlib C2 + async Python daemon | 8080 (internal) | 15353/udp (DNS egress) | **HTTP(S) / WS + Chunked DNS TXT** |
| **`havoc`** | Havoc teamserver (C++ Demon evasion payload) | 80 | 40056 (Qt GUI) | HTTP / HTTPS / SMB |
| **`sliver`** | Sliver teamserver (Go implant + extensions) | 80 | 31337 (CLI / RPC) | mTLS / WireGuard / HTTP / DNS |
| **`adaptix`** | Adaptix teamserver (Multiplayer Go + Qt GUI) | 80 | 4321 (Qt GUI) | HTTP/S / DNS / SMB / TCP Gopher |
| **`mythic`** | Mythic profile: server + postgres + rabbitmq + Apollo + http + httpx (6 services) | 80 / 82 | 7443 (REST API) | HTTP C2 profiles via sibling containers |

Current Compose layout: **12 containers without Kali** (5 default + 6 `mythic` profile + 1 `adaptix` profile) and **13 with the Kali overlay**; the redirector template defines **6 routes** for the 5 frameworks (Mythic `http` + `httpx`, Sliver, Havoc, Adaptix, Meridian).

---

## Flight Control & Learning Hub (`http://localhost:8000`)

<p align="center">
  <img src="assets/c2stack-flight-control.png" alt="C2Stack Flight Control Web Portal" width="850">
</p>

C2Stack ships with an integrated web management and educational portal:
- **Container Stack Controller**: Real-time health monitoring and 1-click lifecycle controls (start, stop, restart, logs) for all six monitored services (redirector, Meridian, Sliver, Havoc, Adaptix, Mythic) via Docker socket integration.
- **Live Redirector Visualizer**: Interactive packet flow tracing showing how a matching configured header and URI prefix route a request to a framework service, while a request without the configured header receives the **CloudEdge CDN Decoy Page**. The header is a routing gate, not operator authentication.
- **Meridian DNS Covert Channel Dissector & Live Frame Stream**: Educational waterfall showing Base32 chunking (RFC 1035 labels), sequence tracking, and wire encryption over UDP 5353, plus a bounded live feed of real `uk`/`uc`/`ue`/`g` frames from Meridian's event log.
- **Cross-Framework Payload Studio**: One-click copy for PowerShell stagers, bash commands, and binary compilations across all 5 frameworks with detection metadata (Sysmon Event IDs, Sigma signatures).
- **Artifact / Loot Browser**: Unified Operations Console drawer for Meridian downloads, Havoc loot, and Mythic agent-downloaded files, using authenticated blob downloads and explicit unavailable/error states.
- **Active Fleet Radar**: Unified live session table aggregating active beacons across Meridian, Sliver, Havoc, Adaptix, and Mythic. Portal API details (authenticated downloads, task correlation, parallel sessions, alias endpoint, live DNS events, artifact browser, Docker socket trust boundary) are documented in [Doc/Docker.md](Doc/Docker.md).

### Portal Docker Socket Trust Boundary

> [!WARNING]
> The `portal` container mounts `/var/run/docker.sock:ro` and invokes `docker exec` for headless C2 management (Mythic `psql`, Meridian/Sliver CLIs, and container lifecycle/logs). Docker socket access is host-equivalent: a compromised portal process can reach Docker control-plane operations on the host, so this is a deliberate local-lab trade-off. `PORTAL_BIND` defaults to `127.0.0.1` and `docker-bootstrap` generates a mandatory `C2STACK_API_KEY` for API access. Exposing `:8000` beyond loopback requires host firewalling or VPN isolation; never publish the portal directly to an untrusted network.

---

## Framework Highlights


### 1. Meridian C2 — Lightweight Dual-Transport & DNS Tunneling
- **Zero-Dependency Implant**: Pure Go (`parallax`), stdlib only (`crypto/ecdh`, `crypto/aes`). Compiles anywhere in seconds.
- **Native DNS TXT Tunneling**: Uppercase Base32 chunking (36-byte packets) over UDP (container `5353/udp`, host default `15353`). Ideal for restricted network egress practice and DFIR-Nexus DNS telemetry evaluation.
- **Wire Cryptography**: X25519 Diffie-Hellman + HKDF-SHA256 derivation + AES-256-GCM AEAD envelopes binding messages to session IDs.
- **Encrypted-at-Rest Results**: SQLite results encrypted under the server master key.

### 2. Havoc C2 — Windows Endpoint Evasion
- C++ Demon payload with indirect syscalls, API hashing, in-memory execution, and sleep obfuscation (Ekko/Zilean).
- Connects to the published teamserver port (`40056`) using the Havoc Qt5 client, **or** fully headlessly via the portal's Operations Console (`/api/ops/havoc/*`): builds, sessions, and the entire command vocabulary (shell, file, process, tokens, `inline-execute`, `dotnet`, `dll-spawn`, `shellcode-*`, `dll-inject`, `socks`, `rportfwd`, `pivot`, `luid`/`klist`/`purge`/`ptt`) run through the browser — no Qt client required.

### 3. Sliver C2 — General Lateral Movement
- Feature-rich Go implants supporting Armory extensions, BOFs, and pivot listeners (TCP / SMB).
- Controlled via `sliver-client` on port `31337`, or headlessly through the portal (sessions listed and tasked via `execute`; beacons listed and queued asynchronously via `/api/ops/sliver/beacons` and `/api/ops/sliver/tasks`; `generate` via `/api/ops/sliver/*`).

### 4. Adaptix C2 — Multiplayer Operations
- Go/C++ post-exploitation framework with a Qt GUI client (`:4321`), **or** headlessly via the REST API (`/agent/...`) that the portal's Operations Console speaks natively.
- Multi-listener matrix: HTTP/S, DNS/DoH, SMB, TCP Beacon + TCP/mTLS Gopher.

---

## Documentation & Guides

- **[Field Practice & Study Guide](Doc/PRACTICE-GUIDE.md)** — Complete step-by-step tutorial, Flight Control visual cockpit walkthrough, hands-on lab modules, DNS covert tunneling dissection, and DFIR-Nexus detection synergy.
- **[Docker Architecture Reference](Doc/Docker.md)** — In-depth container layout, listener tuning, volume persistence, and isolation mechanics.

## Acknowledgments & Credits

C2Stack stands on the shoulders of the offensive security and open-source research community:

- **Meridian C2**: Created by [s1d9e](https://github.com/s1d9e).
- **Havoc C2**: Created by Paul Ungur ([@C5pider](https://github.com/C5pider)) and the Havoc Framework contributors.
- **Sliver C2**: Created by [Bishop Fox](https://github.com/BishopFox/sliver).
- **Adaptix C2**: Created by the [Adaptix-Framework](https://github.com/Adaptix-Framework/AdaptixC2) team.
- **Mythic C2**: Created by Cody Thomas ([@its_a_feature_](https://github.com/its-a-feature/Mythic)).


## Licensing

This project vendors or references third-party C2 software with distinct
license terms (GPL-3.0 for Havoc, Adaptix, and Sliver; BSD-3-Clause for
Mythic; MIT for Meridian). Upstream license texts ship inside the vendored trees; see
**[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)** for the full
attribution and modification notices. C2Stack original code is MIT (with
Commons Clause) per the root `LICENSE`.

