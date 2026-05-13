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

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# Ticket model — fields match ServiceNow's `change_request` table where they
# overlap. Free-text fields the validator agent reads: short_description,
# description, justification, implementation_plan, backout_plan, work_notes.
# ---------------------------------------------------------------------------

def _now() -> str:
    """Current UTC time formatted the way ServiceNow renders datetimes."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _hours_from_now(hours: float) -> str:
    """UTC time `hours` from now, ServiceNow-formatted (negative = past)."""
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


class ChangeRequest(BaseModel):
    # Allow any additional ServiceNow fields to flow through unchanged so
    # tickets.json can carry a realistic shape (approval_history, cab_*,
    # u_loc_reg_cab, sys_created_by, etc.) without requiring schema edits.
    model_config = ConfigDict(extra="allow")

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
# Fixture data — loaded from tickets.json so dates are stable across restarts.
# Override the path with the TICKETS_JSON env var.
# ---------------------------------------------------------------------------

_DEFAULT_TICKETS_PATH = Path(__file__).resolve().parent / "tickets.json"


def _load_tickets(path: Path) -> dict[str, ChangeRequest]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)
    out: dict[str, ChangeRequest] = {}
    for number, fields in raw.items():
        out[number] = ChangeRequest(number=number, **fields)
    return out


_TICKETS_PATH = Path(os.environ.get("TICKETS_JSON", str(_DEFAULT_TICKETS_PATH)))
_TICKETS: dict[str, ChangeRequest] = _load_tickets(_TICKETS_PATH)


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
    """Liveness probe — returns `{\"status\": \"ok\"}` if the server is up."""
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
    """List change_request rows, supporting a tiny subset of ServiceNow's
    encoded-query syntax via `sysparm_query` (e.g. `number=CHG0030001`).
    """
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
    """Create a new in-memory ticket. Number is auto-assigned. Note: this
    is NOT persisted back to tickets.json — it lives only until uvicorn
    restarts. Use this for ad-hoc experiments only; for stable fixtures,
    edit tickets.json directly.
    """
    next_num = f"CHG{30004 + len(_TICKETS):07d}"  # naive auto-number
    data = payload.model_dump()
    if not data.get("start_date"):
        data["start_date"] = _now()
    if not data.get("end_date"):
        data["end_date"] = _hours_from_now(2)
    ticket = ChangeRequest(number=next_num, **data)
    _TICKETS[next_num] = ticket
    return {"result": _ticket_to_record(ticket)}
