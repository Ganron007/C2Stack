"""Render sibling containers' config files from the portal's lab settings.

Why this exists
---------------
Stack-scope settings were previously consumed by the other containers at
boot via `docker compose` environment variables. That works, but it means an
operator who edits a route prefix in the UI is told to hand-edit `.env` and
recreate containers - a manual, error-prone step that silently does nothing
if skipped. Worse, the same value then has two sources of truth.

This module renders those config files directly and hands them to the
containers through a shared volume, so the portal becomes the single writer.
Each container's entrypoint prefers the rendered file and falls back to its
own environment rendering when the file is absent - so a plain `docker
compose up` with no portal involvement still works exactly as before.

Deliberate design points:

- Only `portal` mounts the render volume read-write. The consumers mount it
  read-only, so a compromised sibling cannot rewrite the routing policy.
- Rendering is pure: same settings in, same bytes out. That makes it
  testable and means "did my change take effect" is answerable by diffing.
- The redirector renderer mirrors the shell entrypoint's variable list
  EXACTLY, and both refuse to emit a config with an unsubstituted reference.
  A silently-unsubstituted route matches nothing and every request falls
  through to the decoy - the failure mode that cost the httpx route once.

This is a lab control panel for authorised red-team use against systems you
own or have written permission to test.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import labconfig

RENDER_DIR = os.environ.get("LAB_RENDER_DIR", "/render")
# Source templates must live outside RENDER_DIR: /render is a persistent
# named volume, so image updates mounted underneath it are hidden by an older
# volume. Keep the immutable inputs beside the application image instead.
TEMPLATE_DIR = os.environ.get(
    "LAB_TEMPLATE_DIR", os.path.join(os.path.dirname(__file__), "templates")
)

REDIRECTOR_CONF = os.path.join(RENDER_DIR, "redirector", "c2stack.conf")
MERIDIAN_CONFIG = os.path.join(RENDER_DIR, "meridian", "config.json")
HAVOC_PROFILE = os.path.join(RENDER_DIR, "havoc", "havoc.yaotl")

# Backend wiring. These are container-network coordinates (Docker service
# names), not operator-facing addresses, so they stay as compose defaults
# rather than UI settings - a lab cannot sensibly move a backend onto a
# different Docker network from a browser form.
BACKENDS = {
    "mythic": ("MYTHIC_BACKEND_HOST", "mythic_http", 80),
    "mythic_httpx": ("MYTHIC_HTTPX_BACKEND_HOST", "mythic_httpx", 82),
    "sliver": ("SLIVER_BACKEND_HOST", "sliver", 80),
    "havoc": ("HAVOC_BACKEND_HOST", "havoc", 80),
    "adaptix": ("ADAPTIX_BACKEND_HOST", "adaptix", 80),
    "meridian": ("MERIDIAN_BACKEND_HOST", "meridian", 8080),
}

# The httpx profile has its own prefix (mythic_httpx is a second Mythic
# profile container), and it is NOT one of the five UI prefix settings in
# the original schema; it is exposed via labconfig as
# `mythic_httpx_uri_prefix`.
MYTHIC_HTTPX_PREFIX_DEFAULT = "/media/uploads"


class RenderError(Exception):
    """A rendered config would be unsafe to ship (unsubstituted var, etc)."""


def _backend(name: str) -> tuple[str, int]:
    env_key, default_host, default_port = BACKENDS[name]
    host = os.environ.get(env_key, default_host)
    port_env = env_key.replace("_HOST", "_PORT")
    try:
        port = int(os.environ.get(port_env, str(default_port)))
    except ValueError:
        port = default_port
    return host, port


def _httpx_prefix() -> str:
    return labconfig.get("mythic_httpx_uri_prefix")


def _escape_regex(val: str) -> str:
    """Escape regex metacharacters in literal values used in Apache RewriteCond regexes."""
    if any(ord(char) < 32 or ord(char) == 127 for char in val):
        raise RenderError("routing values cannot contain control characters")
    # `re.escape` handles alternation, quantifiers, grouping, and anchors too.
    # Apache's directive parser also treats unescaped spaces as argument
    # separators, so quote those before placing the expression on one line.
    return re.escape(val).replace(" ", r"\ ")


def _header_name() -> str:
    """Validate an environment- or UI-provided HTTP token before interpolation."""
    value = labconfig.get("c2_header_name")
    if not re.fullmatch(r"[A-Za-z0-9!#$%&'*+\-.^_`|~]+", value):
        raise RenderError("C2 header name must be a valid HTTP token")
    return value


def _sliver_gate() -> str:
    """The Sliver route's header condition.

    Sliver's HTTP implant sends no custom headers (its beacon is just
    `<prefix>/<session-id>`), so requiring the C2 header there silently
    blocked every Sliver request while looking correctly configured. The
    always-true condition is therefore the default. A previous version
    gated the route on a header no vanilla request carries, which made
    the route match nothing (observed 2026-10-11: implant ESTABLISHED on
    the redirector, zero Sliver sessions).

    The default is OFF (path-only): a vanilla Sliver implant can never
    carry the gate header, so gating the route on it guarantees silence.
    Set SLIVER_HEADER_GATE=on only if you run a header-aware implant that
    sends the C2 header on the Sliver route.
    """
    if os.environ.get("SLIVER_HEADER_GATE", "off") == "on":
        return r"%{HTTP:" + _header_name() + r"} ^" + \
            _escape_regex(labconfig.get("c2_header_value")) + r"$ [NC]"
    return r"%{REQUEST_URI} ^/"


def render_redirector(template: str) -> str:
    """Fill the Apache vhost template.

    APACHE_LOG_DIR is Apache's own variable and is expanded at runtime, so
    it is the one reference allowed to survive.
    """
    values: dict[str, str] = {
        "C2_HEADER_NAME": _header_name(),
        "C2_HEADER_VALUE": _escape_regex(labconfig.get("c2_header_value")),
        "SLIVER_HEADER_GATE": _sliver_gate(),
        "MYTHIC_URI_PREFIX": _escape_regex(labconfig.get("mythic_uri_prefix")),
        "MYTHIC_HTTPX_URI_PREFIX": _escape_regex(_httpx_prefix()),
        "SLIVER_URI_PREFIX": _escape_regex(labconfig.get("sliver_uri_prefix")),
        "HAVOC_URI_PREFIX": _escape_regex(labconfig.get("havoc_uri_prefix")),
        "ADAPTIX_URI_PREFIX": _escape_regex(labconfig.get("adaptix_uri_prefix")),
        "MERIDIAN_URI_PREFIX": _escape_regex(labconfig.get("meridian_uri_prefix")),
    }
    for name in BACKENDS:
        host, port = _backend(name)
        values[f"{name.upper()}_BACKEND_HOST"] = host
        values[f"{name.upper()}_BACKEND_PORT"] = str(port)

    out = template
    for key, value in values.items():
        # Plain str.replace, not regex: values can contain characters that
        # are meaningful in a replacement pattern ($ and \ especially, which
        # are entirely plausible inside a header value).
        out = out.replace("${" + key + "}", value)

    leftover = sorted({m for m in re.findall(r"\$\{([A-Z_]+)\}", out)
                       if m != "APACHE_LOG_DIR"})
    if leftover:
        # A surviving reference means a route that can never match: the
        # request falls through to the decoy with no error anywhere.
        raise RenderError(
            "unsubstituted variables in the rendered vhost: "
            + ", ".join(leftover))
    return out


def render_meridian() -> dict[str, Any]:
    """The seeded listener config.

    Only the DNS domain is operator-facing here; host/port are the in-container
    binds the redirector proxies to. `interval`/`jitter` are not UI settings
    because they are implant-visible tuning, not lab topology. The HTTP
    listener carries the configured route prefix and C2 header gate so rotating
    either from Lab Config keeps backend and redirector in sync.
    """
    return {
        "interval": 30,
        "jitter": 0.2,
        "store_results": "encrypted",
        "listeners": [
            {"name": "http-c2", "transport": "http", "host": "0.0.0.0",
             "port": 8080, "domain": labconfig.get("meridian_dns_domain"),
             "uri_prefix": labconfig.get("meridian_uri_prefix"),
             "expect_header_name": labconfig.get("c2_header_name"),
             "expect_header_value": labconfig.get("c2_header_value")},
            {"name": "dns-c2", "transport": "dns", "host": "0.0.0.0",
             "port": 5353, "domain": labconfig.get("meridian_dns_domain")},
        ],
    }


def render_havoc_profile(template: str) -> str:
    """The Havoc teamserver profile template.

    The teamserver bakes Hosts/ports/URIs/headers into every Demon at BUILD
    time, so a wrong value here fails silently: beacons dial a dead address
    and nothing reports an error.
    """
    operator_password = os.environ.get("HAVOC_OPERATOR_PASSWORD", "")
    service_password = os.environ.get("HAVOC_SERVICE_PASSWORD", "")
    if not operator_password or not service_password:
        raise RenderError(
            "HAVOC_OPERATOR_PASSWORD and HAVOC_SERVICE_PASSWORD must be configured"
        )
    if not re.fullmatch(r"[A-Za-z0-9._-]+", operator_password + service_password):
        raise RenderError("Havoc password values contain unsupported characters")
    values = {
        "VICTIM_REDIRECTOR_IP": labconfig.get("victim_redirector_ip"),
        "REDIRECTOR_HTTP_PORT": labconfig.get("redirector_http_port"),
        "HAVOC_TS_PORT": labconfig.get("havoc_ts_port"),
        "HAVOC_URI_PREFIX": labconfig.get("havoc_uri_prefix"),
        "C2_HEADER_NAME": labconfig.get("c2_header_name"),
        "C2_HEADER_VALUE": labconfig.get("c2_header_value"),
        "HAVOC_OPERATOR_PASSWORD": operator_password,
        "HAVOC_SERVICE_PASSWORD": service_password,
    }
    out = template
    for key, value in values.items():
        out = out.replace(f"__{key}__", value)
    leftover = sorted(set(re.findall(r"__[A-Z_]+__", out)))
    if leftover:
        raise RenderError(
            "unsubstituted placeholders in the rendered Havoc profile: "
            + ", ".join(leftover))
    return out


def _write(path: str, content: str) -> int:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    # Atomic so a consumer can never read a half-written config - that would
    # look exactly like a broken route.
    os.replace(tmp, path)
    return len(content.encode("utf-8"))


def _read(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def render_all(templates: dict[str, str] | None = None) -> dict[str, Any]:
    """Render every config the portal owns.

    `templates` supplies the source templates (redirector vhost + havoc
    profile). They are read from disk when omitted. A missing template is
    reported per-target rather than aborting the whole render, so one
    unavailable template doesn't hide a successful redirector write.
    """
    results: dict[str, Any] = {"ok": True, "written": [], "errors": []}

    tdir = TEMPLATE_DIR

    def _template(name: str) -> str | None:
        if templates and name in templates:
            return templates[name]
        return _read(os.path.join(tdir, name))

    redirector_tpl = _template("c2stack.conf.template")
    if redirector_tpl is None:
        results["errors"].append(
            "redirector: template c2stack.conf.template not found "
            f"(looked in {tdir})")
    else:
        try:
            size = _write(REDIRECTOR_CONF,
                          render_redirector(redirector_tpl))
            results["written"].append({"target": "redirector",
                                       "path": REDIRECTOR_CONF,
                                       "bytes": size})
        except RenderError as exc:
            results["errors"].append(f"redirector: {exc}")

    try:
        size = _write(MERIDIAN_CONFIG,
                      json.dumps(render_meridian(), indent=2) + "\n")
        results["written"].append({"target": "meridian",
                                   "path": MERIDIAN_CONFIG, "bytes": size})
    except (RenderError, OSError) as exc:
        results["errors"].append(f"meridian: {exc}")

    havoc_tpl = _template("havoc.yaotl")
    if havoc_tpl is None:
        results["errors"].append(
            f"havoc: profile template not found (looked in {tdir})")
    else:
        try:
            size = _write(HAVOC_PROFILE, render_havoc_profile(havoc_tpl))
            results["written"].append({"target": "havoc",
                                       "path": HAVOC_PROFILE, "bytes": size})
        except (RenderError, OSError) as exc:
            results["errors"].append(f"havoc: {exc}")

    results["ok"] = not results["errors"]
    return results
