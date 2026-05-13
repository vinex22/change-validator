# How to use change-validator

A small tool that takes a ServiceNow change ticket, looks at what was
actually done in Azure during the change window, and writes a report a
change manager can sign off on (or not).

## TL;DR

```pwsh
.\.venv\Scripts\Activate.ps1
uvicorn mock_servicenow:app --reload --reload-include "*.json" --port 8001  # in another shell
python validator_agent.py CHG0030007 --source mock
```

Open the file path it prints. Done.

---

## What's in the box

There's one main agent and a few helpers around it.

**`validator_agent.py`** is the agent. You give it a change number; it
fetches the ticket, queries Azure Activity Log filtered by the requester,
inventories the resources in the affected resource groups, asks an LLM to
reconcile what was promised against what actually happened, and writes a
Markdown report to `reports/`.

**`mock_servicenow.py`** is a tiny FastAPI server that pretends to be
ServiceNow. It serves the fixtures in `tickets.json` so you can develop and
demo offline. The shape mirrors the real ServiceNow `change_request` table.

**`fetch_servicenow_changes.py`** lists recent change tickets, mostly so
you can find a ticket number to feed into the agent. It works against
either the mock or the real instance.

**`servicenow_source.py`** is shared plumbing — it decides whether the
above tools talk to the mock or the real instance, based on `--source` or
the `SERVICENOW_SOURCE` env var. You don't run it directly.

---

## First-time setup

You need Python 3.11+, Azure CLI, and to be logged in:

```pwsh
cd c:\Users\vinayjain\repos\change-validator
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
az login
az extension add --name resource-graph
```

Then create a `.env` (one already exists in the repo for the active demo;
copy it as a template):

```env
SERVICENOW_SOURCE=mock
SERVICENOW_MOCK_URL=http://localhost:8001

SERVICENOW_REAL_URL=https://your-instance.service-now.com
SERVICENOW_REAL_USER=svc_account_name
SERVICENOW_REAL_PASS=your-password

AZURE_OPENAI_ENDPOINT=https://your-foundry-endpoint.cognitiveservices.azure.com/
AZURE_OPENAI_DEPLOYMENT=gpt-5.4
AZURE_OPENAI_API_VERSION=2024-10-21
```

`.env` is gitignored — never commit it.

---

## The offline path (mock ServiceNow)

This is what you'll use 95% of the time. Two terminals.

In one terminal, start the mock and leave it running:

```pwsh
uvicorn mock_servicenow:app --reload --reload-include "*.json" --port 8001
```

The reload flag means edits to `tickets.json` are picked up automatically.

In a second terminal, run the agent:

```pwsh
python validator_agent.py CHG0030007 --source mock
```

You'll watch it walk through the ticket, the activity log, the resource
inventory, and an optional follow-up Resource Graph round if the model
wants more evidence. At the end you get a verdict (PASS / PARTIAL / FAIL),
an executive summary, three colour-coded tables (**Expected**, **Missing**,
**Extra**), and a path to a Markdown report.

If you want to look at the ticket without burning any LLM calls, add
`--no-clarify` to skip the optional follow-up Resource Graph round.
The agent always prints the activity-log count and inventory size before
the LLM call, so you can sanity-check the inputs first.

---

## The real path (live ServiceNow)

Once the `SERVICENOW_REAL_*` values are set in `.env`, find a ticket:

```pwsh
python fetch_servicenow_changes.py --days 7 --source real
```

Pick a number from that list and feed it to the agent:

```pwsh
python validator_agent.py CHG0060581 --source real
```

The agent runs the same flow, but now it queries Azure against whatever
subscription `az login` is currently on, with the **real** ticket's
window. Reports land in `reports/` just like the mock case.

If you want `real` to be the default for a session, set
`$env:SERVICENOW_SOURCE = "real"` and drop the `--source` flag.

---

## Editing fixtures

`tickets.json` is the source of truth for the mock server. Each ticket
mirrors the fields you'd see on the real ServiceNow `change_request`
table — `CHG0030007` is a fully-populated example to copy from.

The agent only really cares about a handful of fields: the free-text
ones the LLM reads claims from (`description`, `implementation_plan`,
`backout_plan`, `test_plan`, `risk_impact_analysis`), the change window
(`start_date`, `end_date`), and `sys_created_by`. That last one is the
UPN/email used to filter Activity Log by caller — it must match the
identity that actually performed the change. If `sys_created_by` is
empty, the agent falls back to `requested_by`.

Save the file and the running mock picks it up. No restart needed if you
launched it with `--reload --reload-include "*.json"`.

---

## Reading a report

Reports live in `reports/<ticket>-<UTC timestamp>.md` and stack up over
time. The LLM writes the whole document directly, so what you see in the
terminal is what's saved on disk.

The **Verdict** at the top is PASS / PARTIAL / FAIL with a short
rationale. The **Executive summary** that follows is two to four
sentences a reviewer can paste straight into an audit response.

Then come three sections — **Expected**, **Missing**, **Extra** — each
with a paragraph plus a Markdown table. "Expected" is what was promised
and delivered. "Missing" splits into two flavours: *data-plane gaps*
(operations Azure doesn't expose to control-plane audit, like blob
container creation) and *real omissions* (things that should have
happened and didn't). "Extra" likewise distinguishes *auto-generated
children* (the NIC Azure auto-creates for a private endpoint, for
example) from *unplanned changes* (a real finding).

After that there's a **Recommended actions** list aimed at the change
manager, a **Timing** review, and an **Evidence** section with three
tables: every Activity Log event, every inventoried resource, and any
Resource Graph follow-up queries the model asked us to run. Those last
tables are for when someone disputes a finding and you need to show the
receipts.

---

## When something goes sideways

A few common ones, in rough order of how often they bite:

If the agent reports zero activity events for a recent change, check
`sys_created_by` on the ticket. It must match the Entra UPN that did the
work, exactly. If that's right, Activity Log can lag a few minutes —
re-run with `--buffer-minutes 60` to widen the search.

If the LLM call fails with a 401, your `az` token is for a different
tenant than the Foundry resource. Check `az account show` and re-login
to the right tenant.

If the mock keeps serving an old version of `tickets.json`, you started
uvicorn without watching JSON. Kill it and relaunch with
`--reload --reload-include "*.json"`. (Default `--reload` only watches
`.py` files.)

If port 8001 is already in use, another uvicorn is still running. Pick a
new port and update `SERVICENOW_MOCK_URL` in `.env` to match.

If `az graph query` returns 403, you need at least Reader on the
subscription — and on a fresh CLI install, run
`az extension add --name resource-graph` first.

---

## Reference (if you want it)

`validator_agent.py` flags:

```
--source {mock,real}    Which ServiceNow to talk to.
--buffer-minutes N      Minutes either side of the ticket window (default 15).
--no-clarify            Skip the LLM's optional ARG follow-up round.
--report-dir <path>     Where to write reports (default ./reports/).
```

`fetch_servicenow_changes.py` flags:

```
--source {mock,real}    Which ServiceNow source.
--days N                How many days back (default 4).
--limit N               Max rows (default 500).
--state STATE           Filter by ServiceNow state, e.g. Closed, Implement.
--json out.json         Also dump the raw response JSON.
```

LLM cost per validator run:

- Common case: 1 call. The model gets the ticket, the activity log, and
  the resource inventory in one shot, and writes the entire Markdown
  report.
- With ARG clarification: 2 calls. The model can ask for up to 5
  read-only Resource Graph queries; if it does, we run them and call
  the model once more for the final report.

The Python is intentionally thin: it fetches data, runs the LLM, and
saves the file. The LLM writes the report — verdict, executive summary,
all three sections, every Markdown table — directly. If you don't trust
a verdict, the **Evidence** tables at the bottom of the report show
exactly what the model saw.
