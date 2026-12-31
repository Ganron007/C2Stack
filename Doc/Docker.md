# C2Stack Docker Practice Guide

## Overview

C2Stack is deployed as Docker containers: a header-aware **redirector** in front of the
**Mythic**, **Sliver**, **Havoc**, **Adaptix**, and **Meridian** C2 frameworks, plus the
integrated **Flight Control** portal, with your existing **Kali VM** as the operator
workstation (or the optional containerized Kali overlay). This collapses the old
two-VM / two-network design into containers while keeping the core workflow intact.

Current release: **C2Stack v3.2.0** (`APP_VERSION`). The Compose stack defines
**12 containers without Kali** (5 default: redirector, meridian, sliver, havoc, portal;
6 `mythic` profile services: server, postgres, rabbitmq, apollo, http, httpx; 1 `adaptix`
service) and **13 with the optional Kali overlay**. The redirector template defines
**6 routes** for the 5 frameworks: Mythic `http`, Mythic `httpx`, Sliver, Havoc, Adaptix,
and Meridian.

The operator workflow and C2 workflow are unchanged — only the infrastructure changed
from VMs to containers.

## What Must Stay True

The practice build should still preserve these behaviors:

- Victim-facing entry point remains separate from the real C2 backend.
- Redirector logic still requires a valid header before proxying to the backend.
- Mythic, Sliver, Havoc, Adaptix, and Meridian remain usable as distinct frameworks.
- Loki-style "living off the cloud" C2 is *not implemented in this repo*; target
  agents call back through the redirector (HTTP) or Meridian's published DNS listener.
- Operator state should persist across restarts.

## What Can Be Containerized

These components are reasonable Docker candidates:

- Redirector Apache proxy.
- Meridian C2 daemon (HTTP + DNS TXT listeners).
- Mythic teamserver and its supporting services.
- Sliver server.
- Havoc teamserver.
- Adaptix teamserver.
- Supporting web UI and service glue.

These can also be mounted into volumes so they survive restart without rebuilding the image.

## What Is Harder To Replace

The following parts are where Docker-only becomes less faithful to the current setup:

- The VM trust boundary between victim-facing redirector and C2 backend.
- The Kali operator workstation as a dense tool host.
- The clean separation that comes from hypervisor-level isolation.

If the goal is realistic operator practice, the missing isolation matters more than the service count.

## Recommended Docker-First Practice Layout

Use a single Docker host and split the lab into three logical layers:

1. `redirector` container on the victim-facing network.
2. `meridian`, `sliver`, `havoc`, `adaptix`, and `mythic` containers on the back-end network.
3. One operator workstation, either as the host itself or as a lightweight Kali VM, for tools and hands-on interaction.

This keeps the deployment quick without forcing every tool into a separate container.

### Suggested shape

```text
Host
├─ docker compose
│  ├─ redirector
│  ├─ meridian
│  ├─ sliver
│  ├─ havoc
│  ├─ adaptix (optional profile)
│  └─ mythic (optional profile)
└─ optional operator VM or host shell
   └─ nmap, hashcat, certipy, netexec, smb tools, browser access
```

## Why Not Pure Docker Everywhere

Pure Docker is possible, but it comes with tradeoffs:

- Weaker isolation than VMs.
- More manual volume and permission handling.
- Less natural separation between lab services and operator tooling.
- Harder to model a realistic compromised-redirector scenario.

For quick practice, that is acceptable.
For stronger realism, it is a downgrade.

## Best Option By Constraint

### Fastest setup

Docker-only services plus host-based tooling.

Use this when the goal is to practice workflow, callbacks, and operator muscle memory with minimal setup time.

### Best balance

Docker services plus one lightweight operator VM.

Use this when you want most of the speed of Docker but still want a familiar Kali-like working environment.

### Strongest isolation

Keep the current two-VM design.

Use this when you care most about realistic containment and the redirector/C2 trust boundary.

## Recommendation

For a standalone practice build, I would choose the **Docker-first + single operator workstation** approach.

That gives the best speed-to-learning ratio without forcing the whole stack into a fragile all-container layout. It is the cleanest compromise if the goal is efficient repetition rather than production-grade isolation.

## Implementation (Docker-first)

The stack is implemented under `C2Stack/Docker/`. The Kali VM is the operator
workstation; the redirector and the five C2 frameworks run as containers.

### Layout

```
C2Stack/Docker/
├── docker-compose.yml        # redirector + meridian + sliver + havoc + portal (+ mythic/adaptix profiles)
├── .env.example              # copy to .env and adjust
├── docker-bootstrap.ps1      # Windows host bootstrap (Docker Desktop)
├── docker-bootstrap.sh       # Linux/macOS host bootstrap
├── redirector/
│   ├── Dockerfile
│   ├── apache/
│   │   ├── c2stack.conf.template   # header-based routing, env-driven, 6 routes
│   │   └── decoy.html              # CloudEdge CDN decoy page
│   └── entrypoint.sh
├── meridian/                 # zero-dep Go implant + async Python C2 daemon
│   ├── Dockerfile            # multi-stage build (golang builder + python server)
│   ├── entrypoint.sh         # starts HTTP (:8080) & DNS (:5353) listeners
│   ├── meridian/             # python server package
│   └── implant/              # parallax Go implant source (stdlib only)
├── sliver/                   # v1.7.7 release binaries (SHA-256 pinned at build; optional local cache) + Dockerfile
│   └── bootstrap.sh          # daemon + operator config + HTTP listener (auto at start;
│                             # writes its own boot.rc: --lhost must be the explicit
│                             # container IPv4, 0.0.0.0 binds [::]-only and refuses IPv4)
├── havoc/                    # vendored Havoc source (GPL-3.0) + Dockerfile (toolchains baked)
│   ├── havoc.yaotl           # teamserver profile TEMPLATE: listener host/port,
│   │                          #   URI prefix and C2 header are placeholders
│   └── entrypoint.sh         # renders the template into the data volume at start
├── adaptix/                  # vendored Adaptix source (GPL-3.0) + Dockerfile (built in-repo)
├── mythic/                   # (optional) Mythic profile config + Apollo/HTTP/httpx containers
│   ├── apollo/rabbitmq_config.template.json   # non-secret payload self-registration template
│   ├── apollo/rabbitmq_config.generated.json # ignored runtime config rendered by bootstrap
│   └── httpx/agent_config.json               # static httpx seed listener config (:82)
└── portal/                   # Flight Control dashboard (:8000) + tests
    ├── labconfig.py          # UI-editable lab settings store (override > env > default)
    └── test_labconfig.py     # validation/persistence rules for those settings
```

### Configuring the lab (no hardcoded addresses)

Every IP, port, prefix and header resolves through
`Docker/portal/labconfig.py` in the order **UI override → deliberately-set env
(value differing from schema default) → discovered live value → env/default →
documented default**. No lab addresses are hardcoded in first-party code (the
static httpx seed noted below is the exception).

- **Portal scope** (`victim_redirector_ip`, `victim_ssh_target`) applies
  instantly to stagers for all five frameworks, Havoc/Adaptix listener callback
  addresses, Mythic `callback_host`, and the Sliver generate URL. One caveat:
  `victim_redirector_ip` is also baked into `havoc.yaotl` `Hosts`, so after
  changing it press **Render config for the stack** and restart `havoc` before
  new Havoc Demon builds.
- **Stack scope** (header name/value, prefixes including `mythic_httpx_uri_prefix`,
  control ports, `meridian_dns_port`, DNS domain): header/prefix/DNS settings are
  written by the portal into a shared `lab_render` volume as the real files the
  consumers read: the Apache vhost, the Meridian listener config, and the Havoc
  profile. The flow is **edit → Save → "Render config for the stack" → restart
  the named containers**. The portal is the only writer (consumers mount the
  volume read-only); each consumer prefers the rendered file and falls back to
  its own environment rendering when absent, so a plain `docker compose up` is
  unaffected. Host-published port settings (`redirector_http_port` mapping,
  `meridian_dns_port`, `sliver_ctrl_port`, `havoc_ts_port`, `adaptix_ts_port`,
  `mythic_ui_port`) are Compose mappings: a `docker restart` cannot change them,
  so the drift HUD reports **Recreate Required** and they need a Compose
  recreate. The static `Docker/mythic/httpx/agent_config.json` seed is not
  templated: header or `mythic_httpx_uri_prefix` rotations require editing that
  JSON to match and are reported as **Manual Seed Sync**.
- **Drift HUD & confirmed restart:** `GET /api/config/drift` compares
  expected output from current settings/templates against the last rendered
  `lab_render` file and the live container file for `redirector`, `meridian`,
  and `havoc`. `POST /api/config/restart` requires `confirm: true` and an
  explicit target subset of those three; it refuses other targets. Drift
  checks are read-only and never return rendered file contents or Havoc
  credentials.
- **Sliver route gate:** `SLIVER_HEADER_GATE` defaults to `off` (path-only)
  because vanilla Sliver HTTP implants send no custom header; set `on` only for
  a header-aware Sliver implant.

| Where | What it configures |
|---|---|
| Portal → **⚙️ Lab Config** | All 17 settings, live, with validation + provenance badges |
| `POST /api/config/apply` | Render the vhost + Meridian config + Havoc profile into `lab_render` |
| `GET /api/config/rendered` | The actual file contents the consumers will read |
| `GET /api/config/drift` | Read-only status per rendered consumer (in sync / render / restart / recreate / manual seed sync) |
| `POST /api/config/restart` | Confirmation-gated restart of explicit restartable targets (`redirector`, `meridian`, `havoc`) |
| `GET /api/config/env-file` | `Docker/.env` lines (optional alternative: file-only setup) |
| `Docker/.env` | Fallback for both scopes; still works with the UI untouched |

Two subtleties worth knowing:

- **Discovery, not defaults.** Before rendering, the portal reads back what
  the running containers actually use (Havoc's baked-in profile, Meridian's
  seeded `config.json`, the active vhost) and treats compose `:-default`
  values as *not chosen*. Without this, rendering would stamp the documented
  default over genuine live state — e.g. the Meridian DNS domain is baked
  into its state volume on first boot, so a lab using `c2.cadre.local` would
  get silently re-pointed at `c2.lab.local`.
- **Discovery never adopts the portal's own output.** Live values identical
  to the last render are skipped, otherwise clearing a setting ("back to
  default") would re-learn the stale value still present in the
  not-yet-recreated containers and stamp it straight back in.

Unknown keys, non-numeric ports, prefixes without a leading `/`, and a
`host:port` in the victim IP are all rejected with a reason - a silently
ignored typo would leave an operator believing they had re-pointed their
implants.

### Portal API, Auth & Downloads (v3.2.0)

- **Single API policy:** `authenticate_api_requests` protects every `/api` and
  `/api/*` route. When `C2STACK_API_KEY` (or fallback `PORTAL_API_KEY`) is set,
  callers must send `X-API-Key` or `Authorization: Bearer <key>`; keyless
  access is limited to loopback only when no key is configured. `GET /api/status`
  exposes `"version": "3.2.0"` (`APP_VERSION`).
- **Authenticated browser downloads:** Lab Config `.env` export
  (`GET /api/config/env-file`) and Mythic payload downloads
  (`GET /api/ops/mythic/payload/{uuid}`) use the portal's wrapped `fetch()` ->
  `Blob` -> temporary object-URL link so the `X-API-Key` header is attached;
  direct browser navigation to those authenticated URLs returns 401 in
  bootstrapped stacks.
- **Tasking contract:** `POST /api/ops/task` keeps the existing
  `command`/`result` shape and adds top-level `task_id` for Meridian and Sliver
  (`async` boolean for Sliver). Mythic accepts optional `task_command` (default
  `"shell"`) and `params` (string passed through; non-string JSON-encoded).
  `GET /api/ops/adaptix/results?agent_id=...&task_id=...` filters exact
  `a_task_id` matches and fetches `max(limit, 100)` tasks internally when
  filtering.
- **Fleet queries:** `GET /api/ops/sessions` probes all five backends
  concurrently (`ThreadPoolExecutor(max_workers=5)`) with a bounded per-backend
  wait (`OPS_SESSION_BACKEND_TIMEOUT`, default 12s), returning `count`,
  `sessions`, and per-backend `backends` status. `GET /api/sessions` is a
  backward-compatible alias returning the same keys plus `note`.
- **Live Meridian DNS frames:** the Meridian DNS listener writes structured
  `dns_frame` events (`marker` `uk`/`uc`/`ue`/`g`, `msgid`, optional `seq`,
  `chunk_len`, `chunks`, `status`, `ip`) to `/root/.meridian/events.jsonl`; no
  encoded chunk payload is logged. `GET /api/ops/meridian/events?limit=&since=`
  reads a bounded tail (256 KiB, max 500 events) via read-only `docker exec`
  and returns only sanitized framing metadata. Tab 3 renders this live feed
  alongside the static dissector.
- **Artifact / loot browser:** `GET /api/ops/artifacts` concurrently lists
  safe metadata for Meridian `builtin/download` results, Havoc Download loot
  under `/opt/havoc/teamserver/data/loot/.../agents/*/Download`, and Mythic
  agent-downloaded files from `filemeta`/`agentstorage`. Only metadata is
  returned (no base64/file bytes). Per-backend failures are
  reported in `backends`; `GET /api/ops/artifacts/{backend}/{artifact_id}`
  returns an authenticated blob download with a sanitized filename and 10 MiB
  cap. Mythic rows with metadata but no stored `agentstorage` bytes report
  `bytes_available: false` (download returns 409).
- **Portal Docker Socket Trust Boundary:** the portal also mounts
  `/var/run/docker.sock:ro` and uses `docker exec` for headless C2 management;
  see the security note below and in `README.md`.

### Networks

- `c2_edge` — a non-internal Docker bridge attached to the redirector and the
  framework/portal services. Several framework and operator-control ports are
  host-published, so these services can have direct host access and internet egress.
- `c2_core` — an `internal: true` back-channel with no external route of its own.
  Services that also join `c2_edge` retain that network's access; this network
  does not isolate their published ports. Apply host/network ACLs to control access.

### Portal Docker Socket Trust Boundary

The `portal` service mounts `/var/run/docker.sock:ro` and invokes `docker exec` for headless C2 management (Mythic `psql`, Meridian/Sliver CLIs, and container lifecycle/logs). Docker socket access is host-equivalent: even with the read-only bind mount, a compromised portal process can reach Docker control-plane operations on the host, so this is a deliberate local-lab trade-off. `PORTAL_BIND` defaults to `127.0.0.1` and `docker-bootstrap` generates a mandatory `C2STACK_API_KEY`; keeping the portal on loopback is the primary control. Exposing `:8000` beyond loopback requires host firewalling or VPN isolation — never publish the portal directly to an untrusted network.

### Run it

```powershell
# Windows (Docker Desktop)
cd C2Stack\Docker
.\docker-bootstrap.ps1               # redirector + meridian + sliver + havoc + portal (default)
.\docker-bootstrap.ps1 -Mythic       # also bring up Mythic
.\docker-bootstrap.ps1 -Adaptix      # also bring up Adaptix (builds from source)
.\docker-bootstrap.ps1 -All          # all five frameworks + portal
```

```bash
# Linux/macOS
cd C2Stack/Docker
./docker-bootstrap.sh                # redirector + meridian + sliver + havoc + portal (default)
./docker-bootstrap.sh --mythic       # also bring up Mythic
./docker-bootstrap.sh --adaptix      # also bring up Adaptix (builds from source)
./docker-bootstrap.sh --all          # all five frameworks + portal
```

The bootstrap generates per-deployment Havoc, Adaptix, Mythic admin/database/
RabbitMQ, and Kali VNC passwords in the ignored `Docker/.env`. It does not
print them. Run it once before starting optional profiles directly with Compose.
Mythic persists database and admin credentials; if the bootstrap detects an
existing database volume and Mythic credentials are missing, it stops without
changing them. Restore the credentials matching that installation in `.env`
before proceeding. Preserve the volume and follow Mythic's credential-rotation
procedure before changing persisted credentials.

### Verified state (Oct 2026 — historical cold-boot snapshot)

Historical cold-boot verification from 2026-10-02 (11 containers at the time;
the current Compose stack has **12 containers without Kali / 13 with the Kali
overlay**). Brought up with
`docker compose --env-file .env --profile mythic --profile adaptix up -d`
(equivalently `.\docker-bootstrap.ps1 -All -NoBuild`); no rebuild needed, all
images and the named volumes were intact. Re-verified after boot:

| Check | Result |
|---|---|
| 11 containers (historical; current stack is 12 without Kali / 13 with Kali) | all `running`, `mythic_server` `healthy` |
| Redirector matrix (4 routes tested in that historical snapshot; current template has 6 routes incl. `mythic_httpx`) | identical to baseline: with-header → backend 404 (meridian 14 B, sliver/havoc/mythic 0 B), no-header → Apache decoy 404 (311 B) |
| Sliver | daemon up, `:80` bound (`0050`), `cadre` operator config present |
| Havoc | profile parsed, `Started "c2stack - http" listener: http://0.0.0.0:80`, `payloads/Demon/src` + `*.bin` present, compilers resolved |
| Adaptix | `The AdaptixC2 server is ready`, extenders + toolchain present |
| Meridian | HTTP :8080 + DNS :5353/udp bound; DNS TXT `ping.c2.lab.local` → `pong` through the published host port 15353 |
| Mythic DB | `c2profile` = `1 http t`, `payloadtype` = `1 apollo t`, 81 commands, `c2stack-http` instance intact, last 2 payload builds `success` |
| Portal | `/api/status` → all six services `port_live: true` |

> Note: `restart: unless-stopped` does **not** survive a host shutdown — after a
> reboot, bring the stack up again with the command above.

- **Redirector** - vhost-level header+prefix routing to all 5 backends across
  **6 routes** (Mythic http, Mythic httpx, Sliver, Havoc, Adaptix, Meridian; no longer
  `<Location>`-based); matrix tested: correct `X-Request-ID` proxies, missing/wrong
  header falls through to the decoy page (404). Distinguishable live probes:
  with-header requests return empty-404 from the backend listener; no-header
  probes return the Apache-styled decoy page.
- **Meridian** — full E2E proven through the redirector: KEX → beacon → task → result
  (`whoami` round-trip on a Windows host implant), and the DNS transport proven
  (chunked TXT over UDP 5353 in-container via host port 15353). All Go unit tests pass.
- **Sliver** — v1.7.7 (SHA256-pinned), bootstrap at container start mints the
  `cadre` operator config and creates the HTTP listener (bind :80; v1.7.7 has no
  `--rootpath` flag and the server serves a catch-all route, so no root-path
  configuration is needed or possible) — verified live: path-only Sliver requests
  hit the listener, decoy without the matching prefix. Full garble `generate` proven on v1.7.7 (47s build);
  headless generation works: `sliver-client console --rc gen.rc` where the rc file
  contains `generate --http <C2STACK_IP>:80 --os windows --arch amd64 --name X` + `exit`.
- **Havoc** — v0.7 teamserver with the C2Stack HTTP listener in the profile template
  (`Docker/havoc/havoc.yaotl`, rendered by `entrypoint.sh` from `VICTIM_REDIRECTOR_IP`):
  bind :80, Uris `/edge/cache/assets/`,
  header `X-Request-ID: cadre-c2`, Hosts = the redirector IP. Live-verified
  through the redirector. Demon payloads are compiled SERVER-SIDE by the teamserver —
  the image now ships `payloads/Demon` (sources) + `payloads/DllLdr.x64.bin` +
  `Shellcode.x64/x86.bin` and the musl cross-gcc/nasm toolchains (this was a real gap:
  the Dockerfile never copied payloads, so every Demon build would have failed
  client-side build request; smoke-compile through the baked include tree now passes).
- **Adaptix** — teamserver :4321 published and reachable from the host; the service
  is on `c2_edge` because Docker drops port publishing for containers that sit only
  on the internal `c2_core` network (see the compose comment). All listener/agent
  extenders ship in-image (`/app/extenders`: HTTP/SMB/TCP/DNS + beacon/gopher agents);
  operator connects with the Qt packet client on Kali (teamserver password from
  `ADAPTIX_TEAMSERVER_PASSWORD` in the ignored `.env`), creates the HTTP Beacon listener
  on :80 with URI `/api/v1/sync` (redirector prefix) and builds beacons — beacon
  compilation happens CLIENT-side in the packet GUI (the Go/mingw/gcc/make/git
  toolchains in the image are the documented teamserver runtime deps).
- **Mythic** — server+postgres+rabbitmq healthy (latest stable 3.4.0.61). The Apollo
  payload type is registered **without mythic-cli**: it self-registers over RabbitMQ
  sync queues as a sibling container (`mythic_apollo`, reads the ignored runtime
  config rendered from `MYTHIC_RABBITMQ_PASSWORD`). The HTTP C2 profile is resolved too —
  as a mixed Go/Python ecosystem: the `http` profile container
  (`ghcr.io/mythicc2profiles/http:v0.0.3.2`, `mythic_http` service) self-registers the
  same way and serves the agent-facing :80 listener. REST `/auth` + webhooks verified
  on :7443, full payload build proven (Apollo .exe with the http profile, callback
  through the redirector).

### Operator (Kali VM) next steps

- Callback endpoint: `http://<redirector-host>:<REDIRECTOR_HTTP_PORT>` with header
  `X-Request-ID: cadre-c2`.
- Mythic REST: `http://<redirector-host>:7443` (JWT via `POST /auth`, webhooks under
  `/api/v1.4`) — enable `--profile mythic`.
- Sliver operator: connect `sliver-client` to `<host-ip>:31337` with the operator config
  pre-minted at container start as `/tmp/cadre.op.cfg` (name `cadre`):
  `docker cp c2stack-sliver-1:/tmp/cadre.op.cfg ./cadre.op.cfg`, then import and
  open a console with `sliver-client` on the Kali box.
- Havoc teamserver: `<host-ip>:40056`.
- Adaptix operator: Qt GUI client → `<host-ip>:4321` (enable `--profile adaptix`).

### Framework listener tuning

The redirector forwards each URI prefix to the matching backend **preserving the full
path**, exactly like the VM setup. Two listeners are configured by the stack itself;
the rest are created from the operator consoles:

- **Sliver** — automatic: `Docker/sliver/bootstrap.sh` reconciles the persisted
  listener in `sliver.db` (repoints a stale bind IP after subnet reshuffles),
  then runs the HTTP listener on the explicit container IPv4 `:80`
  (`--lhost` must never be `0.0.0.0` — that binds `[::]`-only and refuses
  IPv4) with `--website edge`. Payloads are generated with
  `generate --http <redirector-host>:80/cloud/storage/objects ...`
  so they call back through the redirector. The implant sends no custom
  headers, so the redirector matches this route on path alone
  (`SLIVER_HEADER_GATE=off`).
- **Havoc** — automatic: `Docker/havoc/havoc.yaotl` is a **template** bind-mounted
  read-only at `/templates/havoc.yaotl`. Precedence at start: (1) the portal's
  rendered profile from the `lab_render` volume, (2) otherwise the entrypoint
  renders every network value from the environment (`VICTIM_REDIRECTOR_IP`,
  `REDIRECTOR_HTTP_PORT`, `HAVOC_TS_PORT`, `HAVOC_URI_PREFIX`, `C2_HEADER_NAME`,
  `C2_HEADER_VALUE`) into the `havoc_data` volume. The teamserver runs
  `./havoc server -d` with no `-profile` flag, so it always reads the volume
  copy — rendering at start means neither the committed file nor a stale volume
  copy can silently misdirect beacons (the previous failure mode).
  Any placeholder surviving rendering is fatal at boot, not best-effort; note the
  template's own comments must not spell the token syntax literally or the guard
  would match the documentation itself. Configure from the portal's Lab Config
  tab (Render button) or via `Docker/.env`. No GUI needed for
  operation: `Docker/portal/havoc_client.py` speaks the raw WebSocket protocol
  (SHA3-256 auth, numeric CommandIDs) for builds, sessions, and the full Demon
  command catalogue.

### Key environment variables (`Docker/.env`, see `.env.example`)

| Variable | Default | Used for |
|---|---|---|
| `VICTIM_REDIRECTOR_IP` | `192.168.100.1` | Victim-facing redirector IP used by portal stagers, payload callbacks and the rendered Havoc profile. **Portal scope** for stagers, but it also bakes into `havoc.yaotl` `Hosts`: after changing it, press **Render config for the stack** and restart `havoc` for new Havoc Demon builds |
| `REDIRECTOR_HTTP_PORT` | `80` | Host-published callback port. Internal backend listeners stay on container `:80` (Havoc `PortBind=80`, Adaptix `port_bind=80`; Apache proxies to internal `:80`); Havoc `PortConn`/Demon callbacks use this external port, and the portal's internal probe targets container `:80` (or the published port for a loopback `REDIRECTOR_HOST`) |
| `C2_HEADER_NAME` / `C2_HEADER_VALUE` | `X-Request-ID` / `cadre-c2` | Redirector gate header (+ Meridian backend gate) |
| `MERIDIAN_REQUIRE_HEADER_NAME/VALUE` | (same as C2 header) | Meridian backend header gate (unset = disabled) |
| `SLIVER_HEADER_GATE` | `off` | `off` = path-only match (required: Sliver sends no headers); `on` is opt-in only for header-aware implants |
| `MERIDIAN_DNS_DOMAIN` / `MERIDIAN_DNS_PORT` | `c2.lab.local` / `15353` | DNS listener domain + host UDP port (container listener `5353/udp`); both editable as `meridian_dns_domain` / `meridian_dns_port` in Lab Config |
| `MYTHIC_HTTPX_URI_PREFIX` | `/media/uploads` | Redirector route for the second Mythic httpx profile (`mythic_httpx`, listener `:82`); editable as `mythic_httpx_uri_prefix`; static seed JSON must match |
| `*_URI_PREFIX` | (per-framework paths) | Redirector route prefixes; must match agent configs exactly (6 routes total) |

Every row above is also exposed in the portal's **⚙️ Lab Config** tab. Rows
marked portal scope apply on save; the rest are stack scope (read by the other
containers at boot) and the tab emits the matching `.env` lines for you.
- **Mythic** — the `http` C2 profile container is registered and the listener is live
  inside `mythic_http` (:80). Create the profile instance via the REST API:
  `POST /api/v1.4/create_c2parameter_instance_webhook` with a JSON-string `c2_instance`.
  Payload builds go through `POST /api/v1.4/createpayload_webhook` (`payloadDefinition`
  as JSON **string**, `build_parameters` as a LIST). Working C2 shape: BARE
  `callback_host` (`http://<redirector>`, no port — OPSEC rejects ports) +
  FULL-path `post_uri` (`/cdn/media/stream/data`) — a rooted post_uri REPLACES
  any base path, so a path-carrying host silently phones the wrong URL. Task
  output lives in the `response` table, not `task.stdout` (always empty here).
  See `Docker/mythic/README.md` for the full worked reference (sweep, keying,
  COFF chain — all verified).
- **Adaptix** — the HTTP Beacon listener binds port `80` inside the container.
  No GUI needed: create it headlessly via `POST https://adaptix:4321/endpoint/listener/create`
  (`type: BeaconHTTP`, URI `/api/v1/sync`, request header `X-Request-ID: cadre-c2`,
  empty `host_header` list, `jitter: 0`) — or from the portal
  (`/api/ops/adaptix/listener`). Teamserver password authenticates every
  operator (`only_password: true`); a 404 means "rejected", not "missing".
  Beacons build server-side (`/agent/generate`) and task with AxScript
  (`getuid`, `shell …` — never bare shell syntax). Results read without
  WebSocket via `/agent/task/list`.
  The DNS, SMB, and TCP listeners operate out-of-band (not through the redirector).
- **Meridian** — the HTTP listener binds port `8080` on `c2_core`; it accepts both the
  plain API paths and the redirector's `/gateway/v1/telemetry` prefixed path. The DNS
  listener listens on `0.0.0.0:5353/udp` inside the container (domain `c2.lab.local`);
  the host-facing UDP port is `MERIDIAN_DNS_PORT` (default `15353` — Windows mDNS
  occupies 5353).

  **DNS domain migration note.** `MERIDIAN_DNS_DOMAIN` is baked into
  `<state>/config.json` when the `meridian_data` volume is first created; an
  existing volume keeps the domain it was created with even if you change the
  env var later. The server logs a `dns_domain_drift` warning in that case.
  To move domains, either edit `config.json` inside the volume or recreate it
  (`docker compose down -v` — destroys sessions/tasks too).

  Implants configured for the redirector must set
  `MERIDIAN_HTTP=http://<redirector>:80` (scheme required),
  `MERIDIAN_URI_PREFIX=/gateway/v1/telemetry`, and the
  `X-Request-ID: cadre-c2` header (defaults in `implant/main.go`).
  The implant requests `MERIDIAN_HTTP + MERIDIAN_URI_PREFIX + /api/v1/...`, so
  the route path must appear in exactly ONE of the two vars — putting it in
  both doubles the prefix and the implant never checks in (verified:
  single prefix → backend 400, doubled prefix → backend 404).

### Runtime dependency & implant-generation verification

Run these after any Dockerfile/dependency change so pruned packages can't
silently break payload generation (as happened when `git` was dropped from
the sliver image and every `generate` failed; fixed in 93ac840):

```powershell
# Sliver — garble needs git (git apply for linker patches) + Go toolchain
docker exec c2stack-sliver-1 sh -c "which git; which go"
# verify an actual build: sliver-client -> generate (garble) succeeds

# Havoc — generation compiles Demon SERVER-SIDE with the baked cross-gcc + nasm;
# the source/include tree MUST be present (was missing and silently broke builds)
docker exec c2stack-havoc-1 sh -c "ls /opt/havoc/teamserver/payloads/Demon/src /opt/havoc/teamserver/payloads/*.bin"
docker exec c2stack-havoc-1 sh -c 'cd /opt/havoc/teamserver && PATH="data/x86_64-w64-mingw32-cross/bin:$PATH" x86_64-w64-mingw32-gcc -Ipayloads/Demon/include -Os -o /tmp/t.exe /tmp/t.c'
docker exec c2stack-havoc-1 sh -c 'printf "BITS 64\nsection .text\nglobal f\nf: ret\n" > /tmp/t.asm && nasm -f win64 /tmp/t.asm -o /tmp/t.o && ls /tmp/t.o'

# Adaptix — teamserver runtime needs go + mingw + gcc + make + git
docker exec c2stack-adaptix-1 sh -c "which go gcc make git x86_64-w64-mingw32-gcc"
# ...and the extenders (listeners/agents) must be present in-image
docker exec c2stack-adaptix-1 sh -c "ls /app/extenders"

# Meridian — payloads are pre-built in the image (no runtime compiler needed)
docker exec c2stack-meridian-1 ls /opt/meridian/payloads
```

### Further Reading & Field Practice

- See the **[Field Practice & Study Guide](PRACTICE-GUIDE.md)** for detailed lab exercises, DNS covert tunneling walk-through, and DFIR-Nexus threat hunting queries.

### Known tradeoffs vs the VM design

- Container isolation is weaker than the hypervisor trust boundary between redirector
  and C2 backend. `c2_core` isolates its own subnet, while dual-homed services still
  have `c2_edge` access and published control ports.
- Mythic and Adaptix are profile-gated to keep the default stack lightweight. Mythic
  pulls upstream images; Adaptix builds from source (first build ~5-10 min).
- Havoc is built from source at image-build time (needs network); Sliver pulls a
  prebuilt binary. Both persist data via named volumes.
