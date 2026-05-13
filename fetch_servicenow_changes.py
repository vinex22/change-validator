"""Fetch recent change_request tickets from a real ServiceNow instance.

Auth + URL come from environment (or .env), resolved by servicenow_source:
  SERVICENOW_REAL_URL    e.g. https://your-instance.service-now.com
  SERVICENOW_REAL_USER
  SERVICENOW_REAL_PASS

Usage:
    python fetch_servicenow_changes.py                 # last 4 days, table view
    python fetch_servicenow_changes.py --days 7        # last 7 days
    python fetch_servicenow_changes.py --state Implement
    python fetch_servicenow_changes.py --json out.json # also dump raw JSON
    python fetch_servicenow_changes.py --limit 200

Notes:
  - Uses the ServiceNow Table API: GET /api/now/table/change_request
  - Filters with sysparm_query and limits the returned columns with
    sysparm_fields to keep payloads small.
  - For exact paging, --limit is a hard cap. ServiceNow's max per page is
    10_000; we page in chunks of 100.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import httpx
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

from servicenow_source import ServiceNowConfig, add_source_arg, resolve_servicenow

load_dotenv()
console = Console()


_DEFAULT_FIELDS = [
    "number",
    "short_description",
    "state",
    "type",
    "risk",
    "requested_by.user_name",
    "assigned_to.user_name",
    "start_date",
    "end_date",
    "sys_created_on",
    "sys_updated_on",
    "cmdb_ci.name",
]


def _config(sn: ServiceNowConfig) -> tuple[str, tuple[str, str] | None]:
    """Pull the (base_url, auth) pair from the resolved source. Exits with
    a friendly error if `real` is requested without credentials.
    """
    if sn.source == "real" and not sn.auth:
        console.print(
            "[red]Real ServiceNow requires SERVICENOW_REAL_USER / "
            "SERVICENOW_REAL_PASS in .env.[/red]"
        )
        sys.exit(2)
    return sn.base_url, sn.auth


def fetch_recent_changes(
    sn: ServiceNowConfig,
    days: int = 4,
    limit: int = 500,
    state: str | None = None,
    fields: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return change_request rows created in the last `days` days."""
    base, auth = _config(sn)
    fields = fields or _DEFAULT_FIELDS

    # Use ServiceNow's server-side date helper so timezone matches the instance.
    query_parts = [f"sys_created_on>=javascript:gs.daysAgoStart({days})"]
    if state:
        query_parts.append(f"state={state}")
    sysparm_query = "^".join(query_parts) + "^ORDERBYDESCsys_created_on"

    url = f"{base}/api/now/table/change_request"
    page_size = 100
    out: list[dict[str, Any]] = []
    offset = 0

    headers = {"Accept": "application/json"}
    with httpx.Client(timeout=30.0, auth=auth, headers=headers) as client:
        while len(out) < limit:
            params = {
                "sysparm_query":  sysparm_query,
                "sysparm_fields": ",".join(fields),
                "sysparm_limit":  min(page_size, limit - len(out)),
                "sysparm_offset": offset,
                # display_value=true returns referenced fields like
                # requested_by.user_name as the *display* string, not sys_id.
                "sysparm_display_value": "true",
                "sysparm_exclude_reference_link": "true",
            }
            r = client.get(url, params=params)
            if r.status_code == 401:
                console.print(
                    "[red]ServiceNow returned 401. Check user/pass; "
                    "this account may also need MFA bypass or a ServiceNow "
                    "REST role (e.g. itil, change_user).[/red]"
                )
                sys.exit(1)
            r.raise_for_status()
            page = r.json().get("result", [])
            if not page:
                break
            out.extend(page)
            if len(page) < page_size:
                break
            offset += len(page)
    return out[:limit]


def print_changes(rows: list[dict[str, Any]], days: int) -> None:
    """Render fetched change tickets as a Rich table."""
    if not rows:
        console.print(f"No change_request rows created in the last {days} day(s).")
        return
    console.rule(f"[bold]ServiceNow change_request — last {days} day(s)[/bold]")
    console.print(f"Returned [bold]{len(rows)}[/bold] row(s).\n")
    t = Table(show_lines=True)
    t.add_column("#", overflow="fold")
    t.add_column("state")
    t.add_column("created", overflow="fold")
    t.add_column("window (start → end)", overflow="fold")
    t.add_column("requested_by", overflow="fold")
    t.add_column("short_description", overflow="fold")
    for r in rows:
        t.add_row(
            r.get("number", ""),
            r.get("state", ""),
            r.get("sys_created_on", ""),
            f"{r.get('start_date','')} → {r.get('end_date','')}",
            r.get("requested_by.user_name", "") or r.get("requested_by", ""),
            r.get("short_description", ""),
        )
    console.print(t)


def main() -> int:
    """CLI entry point for the recent-changes fetcher."""
    p = argparse.ArgumentParser(
        description="Fetch recent change_request tickets from ServiceNow."
    )
    p.add_argument("--days", type=int, default=4,
                   help="How many days back to query (default: 4).")
    p.add_argument("--limit", type=int, default=500,
                   help="Hard cap on rows returned (default: 500).")
    p.add_argument("--state", default=None,
                   help="Filter by ServiceNow state value (e.g. -1, 0, "
                        "Implement, Closed). Optional.")
    p.add_argument("--json", dest="json_path", default=None,
                   help="Also write the raw JSON result to this path.")
    add_source_arg(p)
    args = p.parse_args()

    sn = resolve_servicenow(args.source)
    console.print(
        f"[dim]ServiceNow source: [bold]{sn.source}[/bold] → {sn.base_url}[/dim]"
    )

    rows = fetch_recent_changes(
        sn, days=args.days, limit=args.limit, state=args.state
    )
    print_changes(rows, args.days)

    if args.json_path:
        with open(args.json_path, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=2)
        console.print(f"\nWrote raw JSON to [bold]{args.json_path}[/bold]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
