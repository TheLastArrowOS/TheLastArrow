# TheLastArrow

Governed YouTube production system for AI, technology, business, psychology, future, science, and world-affairs storytelling.

## Foundations

- Pydantic contracts with strict payload validation
- Research claim ledger with source provenance
- Deterministic state machine
- PostgreSQL 15+ schema with pgvector support
- Brand Guardian issue routing
- Human approval and analytics contracts
- Agent charters and anti-drift governance

## Development

```powershell
python -m pip install -r requirements.txt
python -m pytest -q
```

## Local services

Start PostgreSQL:

```powershell
docker compose up -d
Get-Content .\schema.sql -Raw | docker exec -i thelastarrow-postgres psql -v ON_ERROR_STOP=1 -U thelastarrow -d thelastarrow
```

The Docker Compose service uses port `54329`. Copy `.env.example` to `.env` and
set the exact pinned model IDs and credentials. Never commit `.env`.

Run the mocked end-to-end topic:

```powershell
python main.py mock
```

Run the approval API:

```powershell
python main.py api
```

API routes:

- `GET /runs`
- `GET /runs/{run_id}/approval-card`
- `POST /runs/{run_id}/approve`
- `POST /runs/{run_id}/request-revision`
- `POST /runs/{run_id}/reject`

## Architecture

The pipeline uses the existing typed contracts:

1. `CREATED -> RESEARCH -> DEEP_RESEARCH`
2. Research and claims use fetched evidence.
3. `PRODUCTION -> GROWTH -> GUARDIAN`
4. Deterministic checks and isolated Guardian judgment produce a review.
5. `GUARDIAN -> AWAITING_HUMAN` requires human approval.
6. Publishing remains a manual upload step.

The database owns state transitions, and the Python state machine mirrors and
uses that contract.

## Operational controls

- Set `THELASTARROW_KILL_SWITCH=1` to pause orchestrator and scheduled runs.
- Langfuse credentials are optional; tracing is disabled unless both keys are set.
- YouTube credentials are not read by default and must be supplied through the
  analytics adapter.
- Only aggregate YouTube Analytics is written to memory.

## Known limitations

- No live model provider is integrated; model calls use exact configuration and
  the mocked adapter.
- The YouTube Analytics job accepts an injected data source rather than storing
  OAuth credentials or claiming live API access.
- Langfuse tracing is a no-op facade until its SDK/provider integration is
  configured by the owner.
- The FastAPI service depends on a running PostgreSQL database.
- Human upload is manual; v1 does not publish to YouTube.
