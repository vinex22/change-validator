"""Validator agent — plan, execute, and verdict.

Given a ServiceNow change number:
  1. Fetch the ticket from the mock ServiceNow API.
  2. Ask gpt-5.4 (Azure AI Foundry) to read the natural-language ticket and
     produce a structured list of READ-ONLY validation commands.
  3. Execute each command locally (with a safety filter), capture output.
  4. Send results back to gpt-5.4 for a final verdict (PASS / PARTIAL / FAIL)
     with per-check status and reasoning.

Auth: DefaultAzureCredential (no API keys). Run `az login` first.

Usage:
    python validator_agent.py CHG0030001              # plan + execute + verdict
    python validator_agent.py CHG0030001 --plan-only  # just show the plan
    python validator_agent.py CHG0030001 --dry-run    # show plan + safety check
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess

import httpx
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from dotenv import load_dotenv
from openai import AzureOpenAI
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

load_dotenv()
console = Console()


# ---------------------------------------------------------------------------
# 1. Fetch ticket from mock ServiceNow
# ---------------------------------------------------------------------------

def fetch_ticket(number: str) -> dict:
    base = os.environ.get("SERVICENOW_BASE_URL", "http://localhost:8001")
    url = f"{base}/api/now/table/change_request/{number}"
    r = httpx.get(url, timeout=15.0)
    r.raise_for_status()
    return r.json()["result"]


# ---------------------------------------------------------------------------
# 2. Plan: ask gpt-5.4 for validation commands
# ---------------------------------------------------------------------------

PLAN_SYSTEM = """\
You are an Azure change-validation planner.

Input: a ServiceNow change_request ticket as JSON (with free-text fields like
short_description, description, implementation_plan, backout_plan).

Output: a JSON object with two keys:
  - "summary": one short sentence describing what the change is supposed to do.
  - "checks":  an array of validation steps. Each step has:
       "title":       short human title
       "intent":      what evidence this check produces
       "command":     a single read-only shell command (prefer `az ... -o json`)
       "expected":    string describing how to interpret success
       "category":    one of "existence", "configuration", "rbac", "network",
                      "secret", "audit"

Rules:
  - Read-only commands ONLY. No create/update/delete. Use `az ... show`,
    `list`, `monitor activity-log list`, `role assignment list`, etc.
  - Cover EVERY concrete claim in the ticket.
  - If the ticket mentions a time window (start_date/end_date), use it when
    querying the activity log.
  - Quote string values in commands. Use the requester email when filtering
    activity log by caller.
  - For Azure Activity Log queries, query at SUBSCRIPTION scope and filter
    with --query JMESPath. Do NOT pass `--resource-group` for resource-group
    *creation* events (the RG didn't exist when it was created, so the event
    is recorded at subscription scope and `--resource-group` would drop it).
    Pattern:
        az monitor activity-log list \
          --start-time "<start>" --end-time "<end>" \
          --caller "<email>" \
          --query "[?resourceGroupName=='<rg>' && operationName.value=='Microsoft.Resources/subscriptions/resourcegroups/write']" \
          -o json
  - Output STRICT JSON. No prose, no markdown fences.
"""


def _openai_client() -> tuple[AzureOpenAI, str]:
    endpoint = os.environ["AZURE_OPENAI_ENDPOINT"]
    deployment = os.environ["AZURE_OPENAI_DEPLOYMENT"]
    api_version = os.environ.get("AZURE_OPENAI_API_VERSION", "2024-10-21")
    token_provider = get_bearer_token_provider(
        DefaultAzureCredential(),
        "https://cognitiveservices.azure.com/.default",
    )
    client = AzureOpenAI(
        azure_endpoint=endpoint,
        api_version=api_version,
        azure_ad_token_provider=token_provider,
    )
    return client, deployment


def plan_validation(ticket: dict) -> dict:
    client, deployment = _openai_client()
    response = client.chat.completions.create(
        model=deployment,
        messages=[
            {"role": "system", "content": PLAN_SYSTEM},
            {
                "role": "user",
                "content": (
                    "Ticket JSON:\n```json\n"
                    + json.dumps(ticket, indent=2)
                    + "\n```\nProduce the validation plan."
                ),
            },
        ],
        response_format={"type": "json_object"},
    )
    return json.loads(response.choices[0].message.content or "{}")


# ---------------------------------------------------------------------------
# 3. Execute commands safely
# ---------------------------------------------------------------------------

# Allow only these top-level commands. Anything else is refused.
_ALLOWED_PROGRAMS = {"az"}

# Reject any token that looks mutating, even if the program is allowed.
_FORBIDDEN_TOKEN = re.compile(
    r"\b(create|delete|update|add|remove|deploy|grant|revoke|"
    r"assign|reset|restart|stop|enable|disable|purge|recover|"
    r"rotate|put|post|patch|set-)\b",
    re.IGNORECASE,
)


def is_safe(command: str) -> tuple[bool, str]:
    """Reject anything we wouldn't want the LLM to execute."""
    cmd = command.strip()
    if not cmd:
        return False, "empty command"
    for bad in [";", "&&", "||", "|", "`", "$(", ">", ">>", "<", "\n"]:
        if bad in cmd:
            return False, f"shell metacharacter not allowed: {bad!r}"
    try:
        tokens = shlex.split(cmd)
    except ValueError as exc:
        return False, f"unparseable: {exc}"
    if tokens[0] not in _ALLOWED_PROGRAMS:
        return False, f"program not allowed: {tokens[0]!r}"
    # Examine the subcommand verbs (positional args before flags)
    verbs: list[str] = []
    skip_value_for_flag = False
    for t in tokens[1:]:
        if skip_value_for_flag:
            skip_value_for_flag = False
            continue
        if t.startswith("-"):
            skip_value_for_flag = "=" not in t
            continue
        verbs.append(t)
    verbs_str = " ".join(verbs)
    if _FORBIDDEN_TOKEN.search(verbs_str):
        return False, f"mutating verb in: {verbs_str!r}"
    return True, "ok"


def _truncate(s: str, limit: int = 4000) -> str:
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n... [truncated {len(s) - limit} chars]"


def run_command(command: str, timeout: float = 60.0) -> dict:
    ok, reason = is_safe(command)
    if not ok:
        return {"command": command, "skipped": True, "reason": reason,
                "exit_code": None, "stdout": "", "stderr": ""}
    try:
        proc = subprocess.run(
            shlex.split(command),
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        return {
            "command": command, "skipped": False,
            "exit_code": proc.returncode,
            "stdout": _truncate(proc.stdout),
            "stderr": _truncate(proc.stderr),
        }
    except subprocess.TimeoutExpired:
        return {"command": command, "skipped": True, "reason": "timeout",
                "exit_code": None, "stdout": "", "stderr": ""}
    except FileNotFoundError as exc:
        return {"command": command, "skipped": True,
                "reason": f"program not found: {exc}",
                "exit_code": None, "stdout": "", "stderr": ""}


# ---------------------------------------------------------------------------
# 4. Verdict: send results back to gpt-5.4
# ---------------------------------------------------------------------------

VERDICT_SYSTEM = """\
You are an Azure change-validation auditor.

You receive:
  - The original ticket JSON.
  - The plan (summary + checks).
  - The actual outputs from running each check's command (exit_code, stdout,
    stderr, or skipped+reason).

Output STRICT JSON:
{
  "verdict": "PASS" | "PARTIAL" | "FAIL",
  "summary": "1-3 sentences operator-facing.",
  "checks": [
    {
      "title": "<from plan>",
      "category": "<from plan>",
      "status": "matched" | "missing" | "extra" | "warning" | "skipped",
      "evidence": "Cite specific bytes from the command output. Be brief."
    }
  ]
}

Rules:
  - PASS: every relevant check matched; no concerning extras.
  - PARTIAL: some missing or unplanned activity, no security-impacting drift.
  - FAIL: a planned change is missing, or unplanned security-impacting change.
  - NEVER fabricate output. If a command was skipped or errored, mark
    "skipped" or "warning" and explain.
"""


def render_verdict(ticket: dict, plan: dict, results: list[dict]) -> dict:
    client, deployment = _openai_client()
    payload = {
        "ticket": ticket,
        "plan": plan,
        "results": [
            {
                "check": {
                    "title": c.get("title"),
                    "category": c.get("category"),
                    "expected": c.get("expected"),
                },
                "result": r,
            }
            for c, r in zip(plan.get("checks", []), results)
        ],
    }
    response = client.chat.completions.create(
        model=deployment,
        messages=[
            {"role": "system", "content": VERDICT_SYSTEM},
            {"role": "user", "content": json.dumps(payload)},
        ],
        response_format={"type": "json_object"},
    )
    return json.loads(response.choices[0].message.content or "{}")


# ---------------------------------------------------------------------------
# Pretty-print
# ---------------------------------------------------------------------------

def print_plan(ticket: dict, plan: dict) -> None:
    console.rule(f"[bold]{ticket['number']}[/bold] · {ticket['short_description']}")
    console.print(f"requested_by: {ticket.get('requested_by','')}")
    console.print(f"window:       {ticket.get('start_date','')}  ->  {ticket.get('end_date','')}\n")
    console.print(Panel(plan.get("summary", ""), title="Plan summary", expand=False))
    table = Table(show_lines=True)
    table.add_column("#", justify="right")
    table.add_column("category")
    table.add_column("title")
    table.add_column("command", overflow="fold")
    for i, c in enumerate(plan.get("checks", []), 1):
        table.add_row(str(i), c.get("category", ""), c.get("title", ""),
                      f"[cyan]{c.get('command','')}[/cyan]")
    console.print(table)


def print_results(plan: dict, results: list[dict]) -> None:
    table = Table(show_lines=True, title="Execution results")
    table.add_column("#", justify="right")
    table.add_column("title")
    table.add_column("status")
    table.add_column("output", overflow="fold")
    for i, (c, r) in enumerate(zip(plan.get("checks", []), results), 1):
        if r.get("skipped"):
            status = f"[yellow]skipped[/yellow] ({r.get('reason','')})"
            out = ""
        elif r.get("exit_code") == 0:
            status = "[green]ok[/green]"
            out = r.get("stdout", "")[:400]
        else:
            status = f"[red]exit={r.get('exit_code')}[/red]"
            out = (r.get("stderr") or r.get("stdout", ""))[:400]
        table.add_row(str(i), c.get("title", ""), status, out)
    console.print(table)


def print_verdict(verdict: dict) -> None:
    color = {"PASS": "green", "PARTIAL": "yellow", "FAIL": "red"}.get(
        verdict.get("verdict", ""), "white"
    )
    console.print()
    console.print(Panel(
        f"[bold {color}]{verdict.get('verdict','UNKNOWN')}[/bold {color}]\n\n"
        f"{verdict.get('summary','')}",
        title="Verdict", expand=False,
    ))
    table = Table(show_lines=True, title="Findings")
    table.add_column("status")
    table.add_column("category")
    table.add_column("title")
    table.add_column("evidence", overflow="fold")
    sc = {
        "matched": "green", "missing": "red", "extra": "yellow",
        "warning": "magenta", "skipped": "dim",
    }
    for f in verdict.get("checks", []):
        s = f.get("status", "")
        table.add_row(
            f"[{sc.get(s,'white')}]{s}[/{sc.get(s,'white')}]",
            f.get("category", ""),
            f.get("title", ""),
            f.get("evidence", ""),
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    p = argparse.ArgumentParser(description="Plan, execute, and verdict an Azure change validation.")
    p.add_argument("number", help="ServiceNow change number, e.g. CHG0030001")
    p.add_argument("--plan-only", action="store_true",
                   help="Print the plan and exit; do not execute.")
    p.add_argument("--dry-run", action="store_true",
                   help="Print plan + safety verdict per command; do not execute.")
    args = p.parse_args()

    try:
        ticket = fetch_ticket(args.number)
    except httpx.HTTPStatusError as exc:
        console.print(f"[red]ServiceNow:[/red] {exc.response.status_code} {exc.response.text}")
        return 1

    plan = plan_validation(ticket)
    print_plan(ticket, plan)

    if args.plan_only:
        return 0

    if args.dry_run:
        for i, c in enumerate(plan.get("checks", []), 1):
            ok, reason = is_safe(c.get("command", ""))
            tag = "[green]safe[/green]" if ok else f"[red]blocked[/red] ({reason})"
            console.print(f"  {i}. {tag}  {c.get('command','')}")
        return 0

    console.print("\n[bold]Executing checks…[/bold]")
    results: list[dict] = []
    for i, c in enumerate(plan.get("checks", []), 1):
        cmd = c.get("command", "")
        console.print(f"  [{i}/{len(plan['checks'])}] {cmd}")
        results.append(run_command(cmd))

    print_results(plan, results)

    console.print("\n[bold]Asking gpt-5.4 for the verdict…[/bold]")
    verdict = render_verdict(ticket, plan, results)
    print_verdict(verdict)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
