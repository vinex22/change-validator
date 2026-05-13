"""Shared helpers for picking which ServiceNow source to talk to.

Two modes, set via:
  - env var SERVICENOW_SOURCE = "mock" | "real"
  - CLI flag --source mock|real (overrides env)

In `mock` mode (default): point at the local FastAPI mock, no auth.
In `real` mode: hit the real ServiceNow instance with HTTP Basic auth
using SERVICENOW_REAL_USER / SERVICENOW_REAL_PASS.
"""
from __future__ import annotations

import argparse
import os
from typing import NamedTuple


class ServiceNowConfig(NamedTuple):
    source: str            # "mock" or "real"
    base_url: str          # rstripped, no trailing slash
    auth: tuple[str, str] | None  # None for mock; (user, pass) for real


def add_source_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--source",
        choices=["mock", "real"],
        default=None,
        help="Which ServiceNow source to use. Overrides SERVICENOW_SOURCE in .env.",
    )


def resolve_servicenow(source: str | None = None) -> ServiceNowConfig:
    """Resolve the chosen ServiceNow source to a (url, auth) pair.

    Precedence: explicit `source` arg → SERVICENOW_SOURCE env → "mock".
    Backwards compatibility: if neither is set but SERVICENOW_BASE_URL is,
    we honour it as a mock URL.
    """
    chosen = (source or os.environ.get("SERVICENOW_SOURCE") or "mock").lower()
    if chosen not in ("mock", "real"):
        raise SystemExit(f"Invalid ServiceNow source: {chosen!r}")

    if chosen == "mock":
        url = (os.environ.get("SERVICENOW_MOCK_URL")
               or os.environ.get("SERVICENOW_BASE_URL")
               or "http://localhost:8001").rstrip("/")
        return ServiceNowConfig(source="mock", base_url=url, auth=None)

    # real
    url = (os.environ.get("SERVICENOW_REAL_URL") or "").rstrip("/")
    user = os.environ.get("SERVICENOW_REAL_USER", "")
    pwd = os.environ.get("SERVICENOW_REAL_PASS", "")
    if not url or not user or not pwd:
        raise SystemExit(
            "Real ServiceNow requested but SERVICENOW_REAL_URL / "
            "SERVICENOW_REAL_USER / SERVICENOW_REAL_PASS are not all set."
        )
    return ServiceNowConfig(source="real", base_url=url, auth=(user, pwd))
