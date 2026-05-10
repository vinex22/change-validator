"""Mock ServiceNow Table API for `change_request`.

Endpoints (mirroring the real ServiceNow shape so a real instance can be
swapped in later with no client changes):

  GET  /api/now/table/change_request                  -> list, supports
                                                          ?sysparm_query=number=CHGxxxx
                                                          ?sysparm_limit=N
  GET  /api/now/table/change_request/{number}         -> convenience: by number
  POST /api/now/table/change_request                  -> create a new ticket
  GET  /health                                        -> liveness

Run:
    uvicorn mock_servicenow:app --reload --port 8001

Auth: none (it's a mock). Real ServiceNow uses Basic auth or OAuth.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Ticket model — fields match ServiceNow's `change_request` table where they
# overlap. Free-text fields the validator agent reads: short_description,
# description, justification, implementation_plan, backout_plan, work_notes.
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _hours_from_now(hours: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


class ChangeRequest(BaseModel):
    sys_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    number: str
    short_description: str
    description: str = ""
    justification: str = ""
    implementation_plan: str = ""
    backout_plan: str = ""
    test_plan: str = ""
    work_notes: str = ""
    state: str = "Implement"
    type: str = "Standard"
    risk: str = "Low"
    impact: str = "3 - Low"
    requested_by: str = ""
    assigned_to: str = ""
    cmdb_ci: str = ""              # configuration item, free-text in mock
    start_date: str = Field(default_factory=_now)                  # planned_start
    end_date: str = Field(default_factory=lambda: _hours_from_now(2))  # planned_end
    sys_created_on: str = Field(default_factory=_now)
    sys_updated_on: str = Field(default_factory=_now)


# ---------------------------------------------------------------------------
# Fixture data
# ---------------------------------------------------------------------------

_TICKETS: dict[str, ChangeRequest] = {
    "CHG0030001": ChangeRequest(
        number="CHG0030001",
        short_description="Provision sandbox resource group for change-validator pilot",
        description=(
            "We need a dedicated empty resource group for the change-validator "
            "pilot work. The RG will hold short-lived test resources and "
            "should be tagged for cleanup tracking."
        ),
        justification=(
            "Pilot of a new compliance tool that compares declared change "
            "tickets to actual Azure activity."
        ),
        implementation_plan=(
            "1) Create a new resource group named `rg-changeval-demo` in the "
            "East US region under the current subscription.\n"
            "2) Tag it with `purpose=change-validator-demo` and "
            "`created-by=vinex22`.\n"
            "3) Do not deploy any resources inside it as part of this CR."
        ),
        backout_plan="az group delete -n rg-changeval-demo --yes",
        test_plan="Confirm `az group show -n rg-changeval-demo` returns the RG with the expected tags.",
        requested_by="vinex22@hotmail.com",
        assigned_to="vinex22@hotmail.com",
        cmdb_ci="rg-changeval-demo",
        start_date=_hours_from_now(-1),
        end_date=_hours_from_now(1),
    ),
    "CHG0030002": ChangeRequest(
        number="CHG0030002",
        short_description="Open port 443 from app subnet + rotate external API key",
        description=(
            "Expose the prod web tier on 443 to the application subnet, and "
            "rotate the shared external API key in the prod Key Vault."
        ),
        implementation_plan=(
            "1) Add inbound NSG rule `Allow-HTTPS-From-AppSubnet` (priority 200, "
            "TCP 443, source 10.10.1.0/24) to nsg-app-prod in rg-network.\n"
            "2) Set a new value for secret `external-api-key` in vault "
            "kv-shared-prod (rg-shared)."
        ),
        backout_plan=(
            "Delete the NSG rule; restore the previous secret version in Key Vault."
        ),
        requested_by="vinex22@hotmail.com",
        assigned_to="vinex22@hotmail.com",
        cmdb_ci="nsg-app-prod, kv-shared-prod",
        start_date=_hours_from_now(-2),
        end_date=_hours_from_now(2),
    ),
    "CHG0030003": ChangeRequest(
        number="CHG0030003",
        short_description="Grant analytics team Storage Blob Data Contributor on rg-analytics",
        description=(
            "Analytics team needs read/write access to blobs in the analytics "
            "resource group. Grant the role at the RG scope."
        ),
        implementation_plan=(
            "Assign the `Storage Blob Data Contributor` role on the "
            "`rg-analytics` resource group to the `analytics-team` Entra group."
        ),
        backout_plan="Remove the role assignment.",
        requested_by="vinex22@hotmail.com",
        assigned_to="vinex22@hotmail.com",
        cmdb_ci="rg-analytics",
        start_date=_hours_from_now(-1),
        end_date=_hours_from_now(1),
    ),
}


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Mock ServiceNow",
    version="0.1.0",
    description="A tiny stand-in for the real ServiceNow Table API.",
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _parse_sysparm_query(q: str) -> dict[str, str]:
    """Parse a small subset of ServiceNow's encoded query syntax (k=v^k=v)."""
    out: dict[str, str] = {}
    if not q:
        return out
    for clause in q.split("^"):
        if "=" in clause:
            k, v = clause.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _ticket_to_record(t: ChangeRequest) -> dict[str, Any]:
    """Render a ticket the way ServiceNow returns table rows (flat JSON)."""
    return t.model_dump()


@app.get("/api/now/table/change_request")
def list_change_requests(
    sysparm_query: str = Query("", description="ServiceNow encoded query, e.g. number=CHG0030001"),
    sysparm_limit: int = Query(100, ge=1, le=1000),
    sysparm_offset: int = Query(0, ge=0),
) -> dict[str, list[dict[str, Any]]]:
    filters = _parse_sysparm_query(sysparm_query)
    rows = list(_TICKETS.values())
    for k, v in filters.items():
        rows = [r for r in rows if str(getattr(r, k, "")) == v]
    sliced = rows[sysparm_offset : sysparm_offset + sysparm_limit]
    return {"result": [_ticket_to_record(r) for r in sliced]}


@app.get("/api/now/table/change_request/{number}")
def get_change_request(number: str) -> dict[str, dict[str, Any]]:
    """Convenience endpoint — by ticket number rather than sys_id."""
    ticket = _TICKETS.get(number)
    if not ticket:
        raise HTTPException(status_code=404, detail=f"No change request {number}")
    return {"result": _ticket_to_record(ticket)}


class CreateChangeRequest(BaseModel):
    short_description: str
    description: str = ""
    justification: str = ""
    implementation_plan: str = ""
    backout_plan: str = ""
    test_plan: str = ""
    work_notes: str = ""
    state: str = "New"
    type: str = "Standard"
    risk: str = "Low"
    impact: str = "3 - Low"
    requested_by: str = ""
    assigned_to: str = ""
    cmdb_ci: str = ""
    start_date: str | None = None
    end_date: str | None = None


@app.post("/api/now/table/change_request", status_code=201)
def create_change_request(payload: CreateChangeRequest) -> dict[str, dict[str, Any]]:
    next_num = f"CHG{30004 + len(_TICKETS):07d}"  # naive auto-number
    data = payload.model_dump()
    if not data.get("start_date"):
        data["start_date"] = _now()
    if not data.get("end_date"):
        data["end_date"] = _hours_from_now(2)
    ticket = ChangeRequest(number=next_num, **data)
    _TICKETS[next_num] = ticket
    return {"result": _ticket_to_record(ticket)}
