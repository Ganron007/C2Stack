"""Read-only configuration drift helpers for the C2Stack portal.

The portal renders sibling-container configs into the shared ``lab_render``
volume, but rendering is not applying: the live container keeps its old config
until it is restarted.  These helpers compare three layers:

1. expected config computed from the *current* settings + templates;
2. the last file the portal wrote into ``lab_render``;
3. the file actually inside the running container.

Keeping the state machine pure makes the HUD testable without Docker and keeps
the endpoint read-only.  Nothing in this module writes files or talks to
Docker.
"""

from __future__ import annotations

import json
import re
from typing import Any

# Only these rendered consumers have a config file the portal can restart into
# effect.  Never add `portal`, data stores, or arbitrary containers here.
RESTARTABLE_TARGETS: tuple[str, ...] = ("redirector", "meridian", "havoc")

TARGET_SPECS: dict[str, dict[str, str]] = {
    "redirector": {
        "service": "redirector",
        "render_attr": "REDIRECTOR_CONF",
        "live_path": "/etc/apache2/sites-available/c2stack.conf",
    },
    "meridian": {
        "service": "meridian",
        "render_attr": "MERIDIAN_CONFIG",
        "live_path": "/root/.meridian/config.json",
    },
    "havoc": {
        "service": "havoc",
        "render_attr": "HAVOC_PROFILE",
        "live_path": "/opt/havoc/teamserver/data/havoc.yaotl",
    },
}

# Host-published Compose ports.  These are read-only inventories of the
# container's actual port binding; changing one requires a Compose recreate,
# not `docker restart`.
PORT_SETTINGS: dict[str, dict[str, Any]] = {
    "redirector_http_port": {
        "service": "redirector",
        "private_port": 80,
        "protocol": "tcp",
    },
    "meridian_dns_port": {
        "service": "meridian",
        "private_port": 5353,
        "protocol": "udp",
    },
    "sliver_ctrl_port": {
        "service": "sliver",
        "private_port": 31337,
        "protocol": "tcp",
    },
    "havoc_ts_port": {
        "service": "havoc",
        "private_port": 40056,
        "protocol": "tcp",
    },
    "adaptix_ts_port": {
        "service": "adaptix",
        "private_port": 4321,
        "protocol": "tcp",
    },
    "mythic_ui_port": {
        "service": "mythic",
        "private_port": 17443,
        "protocol": "tcp",
    },
}


def target_drift(
    expected: str | None,
    rendered: str | None,
    live: str | None,
    *,
    expected_error: str | None = None,
) -> dict[str, Any]:
    """Classify one rendered consumer from its three config layers.

    State precedence is deliberate: a stale/missing render is reported first
    because restarting a container cannot fix it; only once the render matches
    current settings does a live-file mismatch become ``restart_required``.
    """
    out: dict[str, Any] = {
        "state": "unknown",
        "reason": "",
        "rendered_present": rendered is not None,
        "live_readable": live is not None,
    }
    if expected is None:
        out["reason"] = expected_error or "could not compute expected config"
        return out
    if rendered is None:
        if live is None:
            out["reason"] = "render file absent and live container config unavailable"
            return out
        if live == expected:
            out["state"] = "in_sync"
            out["reason"] = (
                "live container matches expected config (render file absent; "
                "container is using its entrypoint/env fallback)"
            )
            return out
        out["state"] = "render_required"
        out["reason"] = "render file absent and live container differs from expected config"
        return out
    if rendered != expected:
        out["state"] = "render_required"
        out["reason"] = "last rendered file differs from current settings"
        return out
    if live is None:
        out["reason"] = "live container config unavailable"
        return out
    if live != expected:
        out["state"] = "restart_required"
        out["reason"] = "container is still running the previously rendered config"
        return out
    out["state"] = "in_sync"
    out["reason"] = "live container matches rendered config"
    return out


def parse_published_port(
    container: dict[str, Any] | None,
    private_port: int,
    protocol: str,
) -> int | None:
    """Return the published host port for a container private port.

    Accepts both Docker Engine API ``Ports`` lists (used through the Unix
    socket) and the CLI ``{{json .}}`` string fallback.  Multiple bindings are
    fine only when they agree on one public port (IPv4 + IPv6); conflicting
    bindings are treated as unknown rather than guessing.
    """
    if not isinstance(container, dict):
        return None
    want_proto = protocol.lower()
    ports = container.get("Ports")
    public: set[int] = set()
    if isinstance(ports, list):
        for entry in ports:
            if not isinstance(entry, dict):
                continue
            try:
                if int(entry.get("PrivatePort")) != int(private_port):
                    continue
            except (TypeError, ValueError):
                continue
            if str(entry.get("Type", "")).lower() != want_proto:
                continue
            try:
                pub = int(entry.get("PublicPort"))
            except (TypeError, ValueError):
                continue
            if pub > 0:
                public.add(pub)
    elif isinstance(ports, str):
        pattern = re.compile(
            r"(?:^|,\s*)[^,\s]*?:(\d+)->(\d+)/(tcp|udp)\b",
            re.IGNORECASE,
        )
        for match in pattern.finditer(ports):
            try:
                pub = int(match.group(1))
                priv = int(match.group(2))
            except (TypeError, ValueError):
                continue
            if priv == int(private_port) and match.group(3).lower() == want_proto:
                public.add(pub)
    if len(public) != 1:
        return None
    return next(iter(public))


def compose_port_drift(
    saved_value: int,
    container: dict[str, Any] | None,
    private_port: int,
    protocol: str,
) -> dict[str, Any]:
    """Compare one saved host-port setting against its live container binding."""
    if container is None:
        return {
            "state": "unknown",
            "live": None,
            "reason": "container unavailable or ambiguous",
        }
    live = parse_published_port(container, private_port, protocol)
    if live is None:
        return {
            "state": "unknown",
            "live": None,
            "reason": "could not read published port mapping",
        }
    if live == saved_value:
        return {"state": "in_sync", "live": live, "reason": ""}
    return {
        "state": "recreate_required",
        "live": live,
        "reason": (
            "saved port differs from the live container binding; "
            "a Compose recreate is required (docker restart cannot change port mappings)"
        ),
    }


def httpx_seed_drift(
    config_text: str | None,
    header_name: str,
    header_value: str,
    uri_prefix: str,
) -> dict[str, Any]:
    """Check the static Mythic httpx seed against Lab Config header/prefix.

    The seed is a bind-mounted host file that the portal does not render or
    rewrite.  Drift here is therefore ``manual_sync_required`` rather than
    restartable.  Only field names are reported; no config contents are echoed.
    """
    if config_text is None:
        return {
            "state": "unknown",
            "changed_fields": [],
            "reason": "static httpx seed config unavailable",
        }
    try:
        config = json.loads(config_text)
    except (ValueError, TypeError):
        return {
            "state": "manual_sync_required",
            "changed_fields": ["seed_json"],
            "reason": "static httpx seed is not valid JSON",
        }
    if not isinstance(config, dict) or not config:
        return {
            "state": "manual_sync_required",
            "changed_fields": ["seed_json"],
            "reason": "static httpx seed is not a non-empty variation map",
        }

    want_name = header_name.lower()
    want_value = header_value.lower()
    normalized_prefix = uri_prefix.rstrip("/")
    changed: set[str] = set()

    for variation in config.values():
        if not isinstance(variation, dict):
            changed.add("seed_json")
            continue
        for method in ("get", "post"):
            block = variation.get(method)
            if not isinstance(block, dict):
                changed.add("seed_json")
                continue
            uris = block.get("uris") or []
            if not isinstance(uris, list):
                changed.add("mythic_httpx_uri_prefix")
                uris = []
            for uri in uris:
                uri_text = str(uri)
                if normalized_prefix and not (
                    uri_text == normalized_prefix
                    or uri_text.startswith(normalized_prefix + "/")
                ):
                    changed.add("mythic_httpx_uri_prefix")
            client = block.get("client")
            headers = client.get("headers") if isinstance(client, dict) else None
            if not isinstance(headers, dict):
                changed.add("c2_header_name")
                changed.add("c2_header_value")
                continue
            match_key = next(
                (key for key in headers if str(key).lower() == want_name),
                None,
            )
            if match_key is None:
                changed.add("c2_header_name")
                changed.add("c2_header_value")
            elif str(headers.get(match_key)).lower() != want_value:
                changed.add("c2_header_value")

    if changed:
        return {
            "state": "manual_sync_required",
            "changed_fields": sorted(changed),
            "reason": (
                "static httpx seed does not match Lab Config; edit "
                "Docker/mythic/httpx/agent_config.json and agent_variation.json "
                "manually and restart mythic_httpx"
            ),
        }
    return {
        "state": "in_sync",
        "changed_fields": [],
        "reason": "static httpx seed matches Lab Config header and prefix",
    }


def validate_restart_targets(targets: Any) -> tuple[list[str], list[str]]:
    """Validate and normalise an explicit restart request target list."""
    if not isinstance(targets, list) or not targets:
        return [], ["targets must be a non-empty list"]
    normalized: list[str] = []
    errors: list[str] = []
    for raw in targets:
        if not isinstance(raw, str):
            errors.append("target names must be strings")
            continue
        name = raw.strip().lower()
        if not name:
            errors.append("target names must not be empty")
            continue
        if name not in RESTARTABLE_TARGETS:
            errors.append(
                f"target '{raw}' is not restartable; allowed: "
                + ", ".join(RESTARTABLE_TARGETS)
            )
            continue
        if name not in normalized:
            normalized.append(name)
    return normalized, errors
