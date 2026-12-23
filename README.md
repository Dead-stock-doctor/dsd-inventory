# inventory

Inventory: stock, batches, sales, proposals (+ Watchdog worker).

- **Owner:** A
- **Port:** 8002

## Endpoints

- `GET /health`
- `GET /stock`
- `GET /batches`
- `GET /batches/{batch_id}`
- `POST /sales`
- `GET /proposals`
- `POST /proposals`
- `POST /proposals/{proposal_id}/approve`

Stub endpoints answer **501** `{"todo": "A"}`; request and response models come from `dsd_contracts.api` (see `docs/spec/03-http-apis.md`).

## Run

```bash
uv sync --all-packages            # from the repo root
cd services/inventory
uv run pytest
uv run uvicorn app.main:app --reload --port 8002
```
