"""Validator agent — fetch the ticket and the evidence, hand it to the LLM,
let the LLM write the entire Markdown report (including all tables).

Pipeline:
  1. Fetch the ServiceNow ticket (mock or real).
  2. Pull the requester's Azure Activity Log slice for the change window.
  3. Compute candidate resource groups from the ticket + activity, then run
     ONE Azure Resource Graph inventory query against them.
  4. Ask the LLM to produce a complete Markdown audit report — verdict,
     executive summary, three sections (Expected / Missing / Extra),
     recommended actions, timing, and evidence tables. The LLM may ask for
     up to 5 read-only ARG follow-up queries; if it does, we run them and
     call the LLM one more time for the final report.
  5. Save the Markdown to ./reports/ and pretty-print it to the terminal.

Auth: AzureCliCredential (no API keys). Run `az login` first.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from azure.identity import AzureCliCredential, get_bearer_token_provider
from dotenv import load_dotenv
from openai import AzureOpenAI
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel

from servicenow_source import ServiceNowConfig, add_source_arg, resolve_servicenow

load_dotenv()
console = Console()


# ---------------------------------------------------------------------------
# ServiceNow
# ---------------------------------------------------------------------------

def fetch_ticket(number: str, sn: ServiceNowConfig) -> dict:
    """GET a change_request by `number` from the chosen source."""
    base = f"{sn.base_url}/api/now/table/change_request"
    if sn.source == "mock":
        r = httpx.get(f"{base}/{number}", auth=sn.auth, timeout=20.0)
        r.raise_for_status()
        return r.json()["result"]
    params = {
        "sysparm_query":                  f"number={number}",
        "sysparm_display_value":          "true",
        "sysparm_exclude_reference_link": "true",
        "sysparm_limit":                  "1",
    }
    r = httpx.get(base, params=params, auth=sn.auth, timeout=20.0)
    r.raise_for_status()
    rows = r.json().get("result", [])
    if not rows:
        raise RuntimeError(f"No change_request {number!r} on {sn.base_url}")
    return rows[0]


# ---------------------------------------------------------------------------
# Azure CLI helpers
# ---------------------------------------------------------------------------

_ACTIVITY_QUERY = (
    "[].{time:eventTimestamp, caller:caller,"
    " op:operationName.localizedValue, opValue:operationName.value,"
    " resourceId:resourceId, resourceGroup:resourceGroupName,"
    " resourceType:resourceType.value,"
    " status:status.value, subStatus:subStatus.value,"
    " action:authorization.action}"
)


def _az() -> str:
    az = shutil.which("az")
    if not az:
        raise RuntimeError("az CLI not found on PATH.")
    return az


def _parse_dt(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def _fmt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_activity(caller: str, start: str, end: str,
                   buffer_minutes: float = 15.0) -> dict:
    """Run `az monitor activity-log list` filtered by caller + window."""
    s = _parse_dt(start) - timedelta(minutes=buffer_minutes)
    e = _parse_dt(end) + timedelta(minutes=buffer_minutes)
    cmd = [
        _az(), "monitor", "activity-log", "list",
        "--start-time", _fmt(s), "--end-time", _fmt(e),
        "--caller", caller, "--max-events", "500",
        "--query", _ACTIVITY_QUERY, "-o", "json",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          timeout=120, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"az activity-log: {proc.stderr.strip()}")
    events = sorted(json.loads(proc.stdout or "[]"),
                    key=lambda ev: ev.get("time") or "")
    return {
        "queried_window":  {"start": _fmt(s), "end": _fmt(e)},
        "ticket_window":   {"start": start, "end": end},
        "caller":          caller,
        "buffer_minutes":  buffer_minutes,
        "events":          events,
    }


# ---------------------------------------------------------------------------
# Resource Graph
# ---------------------------------------------------------------------------

_ARG_TABLES = {
    "resources", "resourcecontainers", "policyresources",
    "authorizationresources", "recoveryservicesresources",
    "securityresources", "maintenanceresources", "healthresources",
    "kubernetesconfigurationresources", "advisorresources",
}
MAX_ARG_QUERIES = 10
MAX_ARG_ROWS = 100


def run_arg(query: str, rows: int = MAX_ARG_ROWS) -> dict:
    """Run one ARG query with light read-only safety checks."""
    q = (query or "").strip().rstrip(";").strip()
    if not q:
        return {"query": query, "skipped": True, "reason": "empty", "rows": []}
    if ";" in q:
        return {"query": query, "skipped": True,
                "reason": "multi-statement", "rows": []}
    head = q.split("|", 1)[0].strip().split()[0].lower()
    if head not in _ARG_TABLES:
        return {"query": query, "skipped": True,
                "reason": f"unknown table {head!r}", "rows": []}
    if "| take " not in q.lower() and "|take " not in q.lower():
        q += f" | take {rows}"
    proc = subprocess.run(
        [_az(), "graph", "query", "-q", q, "--first", str(rows), "-o", "json"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if proc.returncode != 0:
        return {"query": q, "skipped": True,
                "reason": proc.stderr.strip()[:200], "rows": []}
    try:
        data = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        data = []
    if isinstance(data, dict) and "data" in data:
        data = data["data"]
    return {"query": q, "skipped": False, "rows": data}


def _quote(s: str) -> str:
    return "'" + s.replace("'", "\\'") + "'"


def candidate_rgs(ticket: dict, activity: dict) -> list[str]:
    """Resource group names the validator should sweep.

    Pulled from `cmdb_ci` (comma-separated) plus any `resourceGroup` field
    appearing in the activity-log slice. The ARG inventory call later
    filters this set down to the names that are actually resource groups,
    so over-collection here is harmless.
    """
    out: set[str] = set()
    for item in (ticket.get("cmdb_ci") or "").split(","):
        item = item.strip().strip("`")
        if item:
            out.add(item)
    for ev in activity.get("events", []):
        rg = ev.get("resourceGroup")
        if rg:
            out.add(rg)
    return sorted(out)


def fetch_inventory(rgs: list[str]) -> dict:
    """Confirm which candidates are real RGs and list every resource inside."""
    if not rgs:
        return {"candidate_rgs": [], "resource_groups": [], "resources": []}
    name_list = ", ".join(_quote(n) for n in rgs)
    rg_rows = run_arg(
        f"ResourceContainers "
        f"| where type =~ 'microsoft.resources/subscriptions/resourcegroups' "
        f"  and name in~ ({name_list}) "
        f"| project name, location, tags, id"
    )["rows"]
    confirmed = ", ".join(_quote(r["name"]) for r in rg_rows) if rg_rows else None
    res_rows: list[dict] = []
    if confirmed:
        res_rows = run_arg(
            f"Resources | where resourceGroup in~ ({confirmed}) "
            f"| project name, type, resourceGroup, location, id",
            rows=500,
        )["rows"]
    return {"candidate_rgs": rgs, "resource_groups": rg_rows,
            "resources": res_rows}


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------

REPORT_PROMPT = """\
You are an Azure change-validation auditor. You write a single Markdown
report a non-developer change manager can sign off (or not).

Inputs (in the user message):
  - `ticket`: the ServiceNow change_request JSON.
  - `activity`: Azure Activity Log events filtered by the requester for
    the change window (with a small buffer on each side).
  - `inventory`: the list of resources currently in the ticket's
    candidate resource groups, plus the RG metadata.
  - `arg_results` (only on a second pass): the results of read-only KQL
    queries you previously requested.

Output STRICT JSON:
{
  "verdict": "PASS" | "PARTIAL" | "FAIL",
  "arg_queries": ["KQL", ...],
  "report_markdown": "<the full Markdown report>"
}

`arg_queries` is up to 5 read-only Azure Resource Graph queries you'd like
the system to run before producing the final report. On the SECOND pass
(when `arg_results` is present), `arg_queries` MUST be []. Each query
must be a single Kusto statement, must start with one of `Resources`,
`ResourceContainers`, `PolicyResources`, `AuthorizationResources`, must
use `| project` to keep payload small, and must end with `| take <=100`.
If you don't need any clarification, return [].

`report_markdown` MUST contain, in this order:
  - `# Change Validation Report — <ticket number>`
  - `## Verdict` with PASS / PARTIAL / FAIL and a one-paragraph rationale.
  - `## Executive summary` — 2-4 sentences for an exec or auditor.
  - `## Ticket` — restate description and implementation plan in plain
    English.
  - `## Expected — promised AND done`
       Paragraph + Markdown table of matched claims (status, claim,
       evidence). Include resources + activity-log events that were the
       expected effects of the ticket. Auto-generated children
       (e.g. NIC backing a private endpoint) belong here, marked clearly.
  - `## Missing — promised but not (fully) evidenced`
       Paragraph + Markdown table. Distinguish *data-plane gaps*
       (operations the control plane cannot see, e.g. blob container
       creates) from *real omissions*.
  - `## Extra — done but not declared in the ticket`
       Paragraph + Markdown table. Distinguish *auto-generated children*
       (acceptable side effects) from *unplanned changes* (a finding).
  - `## Recommended actions for the change manager` — bulleted list,
    most important first.
  - `## Timing` — paragraph stating in/out-of-window counts and notes.
  - `## Evidence` — three small Markdown tables: Activity Log events,
    Inventory rows, ARG query results (if any).

Style:
  - Plain professional English; gloss any jargon on first use.
  - Cite specific evidence: resource ids, operation names, timestamps,
    ARG row fields.
  - NEVER fabricate. If something is silent, say so.
  - Standard Markdown only — no HTML, no emoji.
  - Keep prose tight.
"""


def _client() -> tuple[AzureOpenAI, str]:
    endpoint = os.environ["AZURE_OPENAI_ENDPOINT"]
    deployment = os.environ["AZURE_OPENAI_DEPLOYMENT"]
    token_provider = get_bearer_token_provider(
        AzureCliCredential(),
        "https://cognitiveservices.azure.com/.default",
    )
    return (
        AzureOpenAI(
            azure_endpoint=endpoint,
            api_version=os.environ.get("AZURE_OPENAI_API_VERSION", "2024-10-21"),
            azure_ad_token_provider=token_provider,
        ),
        deployment,
    )


def ask_for_report(payload: dict) -> dict:
    client, deployment = _client()
    response = client.chat.completions.create(
        model=deployment,
        messages=[
            {"role": "system", "content": REPORT_PROMPT},
            {"role": "user",   "content": json.dumps(payload)},
        ],
        response_format={"type": "json_object"},
    )
    return json.loads(response.choices[0].message.content or "{}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    """Fetch ticket → activity → inventory → LLM-written Markdown report."""
    p = argparse.ArgumentParser(
        description="Reconcile a ServiceNow change against Azure activity."
    )
    p.add_argument("number", help="ServiceNow change number, e.g. CHG0030001")
    p.add_argument("--buffer-minutes", type=float, default=15.0)
    p.add_argument("--report-dir", default="reports")
    p.add_argument("--no-clarify", action="store_true",
                   help="Skip the optional ARG clarification round.")
    add_source_arg(p)
    args = p.parse_args()

    sn = resolve_servicenow(args.source)
    console.print(
        f"[dim]ServiceNow source: [bold]{sn.source}[/bold] → {sn.base_url}[/dim]"
    )

    try:
        ticket = fetch_ticket(args.number, sn)
    except (httpx.HTTPStatusError, RuntimeError) as exc:
        console.print(f"[red]ServiceNow:[/red] {exc}")
        return 1

    console.rule(f"[bold]{ticket['number']}[/bold] · {ticket.get('short_description','')}")

    caller = ticket.get("sys_created_by") or ticket.get("requested_by", "")
    if not caller:
        console.print("[red]Ticket has no sys_created_by/requested_by.[/red]")
        return 1

    try:
        activity = fetch_activity(
            caller, ticket["start_date"], ticket["end_date"],
            buffer_minutes=args.buffer_minutes,
        )
    except RuntimeError as exc:
        console.print(f"[red]Activity log fetch failed:[/red] {exc}")
        return 1
    console.print(
        f"Activity log: [bold]{len(activity['events'])}[/bold] event(s) "
        f"for [bold]{caller}[/bold] in {activity['queried_window']['start']}"
        f" → {activity['queried_window']['end']}"
    )

    rgs = candidate_rgs(ticket, activity)
    inventory = fetch_inventory(rgs)
    console.print(
        f"Inventory: [bold]{len(inventory['resources'])}[/bold] resource(s) "
        f"across [bold]{len(inventory['resource_groups'])}[/bold] confirmed RG(s)"
        f" (candidates: {rgs or '[]'})"
    )

    payload: dict = {"ticket": ticket, "activity": activity, "inventory": inventory}
    console.print("\n[bold]Asking gpt-5.4 to draft the report…[/bold]")
    result = ask_for_report(payload)

    queries = (result.get("arg_queries") or [])[:MAX_ARG_QUERIES]
    if queries and not args.no_clarify:
        console.print(
            f"[bold]Running {len(queries)} Resource Graph follow-up "
            f"quer{'y' if len(queries)==1 else 'ies'}…[/bold]"
        )
        arg_results = []
        for q in queries:
            console.print(f"  [cyan]{q}[/cyan]")
            arg_results.append(run_arg(q))
        payload["arg_results"] = arg_results
        console.print("[bold]Asking gpt-5.4 for the final report…[/bold]")
        result = ask_for_report(payload)

    md = result.get("report_markdown", "").strip()
    verdict = result.get("verdict", "UNKNOWN")
    color = {"PASS": "green", "PARTIAL": "yellow", "FAIL": "red"}.get(verdict, "white")

    console.print()
    console.print(Panel(
        f"[bold {color}]{verdict}[/bold {color}]",
        title="Verdict", expand=False,
    ))
    if md:
        console.print(Markdown(md))

    Path(args.report_dir).mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = Path(args.report_dir) / f"{ticket['number']}-{ts}.md"
    path.write_text(md, encoding="utf-8")
    console.print(f"\nReport saved to [bold]{path}[/bold]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
