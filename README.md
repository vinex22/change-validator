# change-validator

LLM-driven Azure change-validation agent. Given a ServiceNow change number, it
fetches the ticket, asks **gpt-5.4** (Azure AI Foundry) to plan the read-only
`az` commands needed to verify the change, executes them with a safety filter,
then asks the model for a final verdict (PASS / PARTIAL / FAIL).

## Pieces

| File | What it is |
| --- | --- |
| [mock_servicenow.py](mock_servicenow.py) | FastAPI app mimicking the ServiceNow `change_request` Table API, with a few fixture tickets. |
| [validator_agent.py](validator_agent.py) | Plan → execute → verdict agent. Uses the OpenAI SDK against an Azure AI Foundry deployment with `DefaultAzureCredential`. |
| [requirements.txt](requirements.txt) | Runtime deps. |
| [.env.example](.env.example) | Configure ServiceNow URL + Foundry endpoint/deployment. |

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env       # edit if your endpoint/deployment differ
az login                   # DefaultAzureCredential picks this up
```

### `.env`

```env
# Mock ServiceNow
SERVICENOW_BASE_URL=http://localhost:8001

# Azure AI Foundry — vinex22-sandbox project, gpt-5.4 deployment
AZURE_OPENAI_ENDPOINT=https://foundry-multimodel.cognitiveservices.azure.com/
AZURE_OPENAI_DEPLOYMENT=gpt-5.4
AZURE_OPENAI_API_VERSION=2024-10-21
```

No secrets here — auth is via `DefaultAzureCredential` (Entra ID), so an
`az login` is the only credential the agent needs.

## Run

Two terminals.

```bash
# 1) Mock ServiceNow
uvicorn mock_servicenow:app --port 8001
```

```bash
# 2) Agent
python validator_agent.py CHG0030001              # plan + execute + verdict
python validator_agent.py CHG0030001 --plan-only  # just show the plan
python validator_agent.py CHG0030001 --dry-run    # plan + per-command safety check
```

## Safety

The agent will only execute commands that:

- Start with `az`
- Contain no shell metacharacters (`;`, `&&`, `|`, backticks, redirects, etc.)
- Have no mutating verbs (`create`, `delete`, `update`, `add`, `remove`, `assign`, …)

Anything else is reported as `skipped` and never run.

## Auth

`DefaultAzureCredential` against scope `https://cognitiveservices.azure.com/.default`.
No API keys.
