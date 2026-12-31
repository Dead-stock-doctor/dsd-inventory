<!-- repo-header -->
# dsd-inventory

Part of Dead Stock Doctor: the whole system, its docs and how to run it are in [dead-stock-doctor/dsd-platform](https://github.com/dead-stock-doctor/dsd-platform).

**In short:**

- Batches, stock, shelf labels and the proposal queue, plus the Watchdog.
- The Watchdog flags batches that will not sell by expiry at today's price (`checkpoint.due`).
- Guardrails decide every proposal: small cuts auto-approve, larger ones wait for a manager.
- Refuses prices below the floor (400) and below cost without confirmation (428).
- Approving a proposal changes the shelf label at once (checkpoint 1: 60 → 42).

- **Owner:** Dev Tank (A), team `@dead-stock-doctor/team-data`
- **Port:** 8002
- **Image:** `ghcr.io/dead-stock-doctor/dsd-inventory:<git sha>` (and `:main`)

## Endpoints

- `GET /batches`
- `GET /batches/{batch_id}`
- `GET /health`
- `GET /proposals`
- `POST /proposals`
- `POST /proposals/{proposal_id}/approve`
- `GET /reports/approvals`
- `POST /sales`
- `GET /stock`
- `GET /stock/popular`
- `POST /stock/{sku}/restock`

## Run

```sh
docker build -t dsd-inventory . && docker run --env-file .env -p 8002:8002 dsd-inventory
# or the whole system: see dsd-platform (make clone-all && make up)
```

## Test

```sh
uv sync
uv run ruff check .
uv run pytest -q
```

The database tests need Postgres with pgvector: set `DATABASE_URL` and `TEST_DATABASE_URL` to `postgresql+asyncpg://dsd:dsd@localhost:5432/dsd` (CI starts `pgvector/pgvector:pg16`); without them they skip or use SQLite.

<!-- /repo-header -->

# inventory

Stock, batches, sales, the approval queue and the Watchdog worker.

- **Owner:** A
- **Port:** 8002 (the Watchdog has none; it is the compose service `watchdog`, same image)

| Endpoint | Notes |
|---|---|
| `GET /stock` | every SKU; 0 units when out of stock |
| `GET /stock/popular?days=` | units sold per SKU, most first |
| `POST /stock/{sku}/restock` | a new batch at the original price; needs an `Idempotency-Key` |
| `GET /batches?at_risk=`, `GET /batches/{id}` | batches delivered so far; `hours_to_expiry` follows the sim clock |
| `POST /sales` | 409 when there are not enough units. One shelf sale per batch and hour; other channels can send an `Idempotency-Key` header |
| `GET /proposals?status=` | newest first |
| `POST /proposals` | one row per `proposal_id`; a retry returns the stored row |
| `POST /proposals/{id}/approve` | needs `X-User-Email`; approving again returns the first decision |

## Rules

- A new proposal withdraws the batch's older pending one. So does the batch selling out or expiring. A withdrawn
  proposal is no longer listed, and approving it answers 409.
- Only `markdown` and `bundle` change `batch.price`. Offers and B2B deals are private.
- An automatic decision may lower `batch.price`, never raise it or take it below the batch's floor. If a manager set a
  lower price while the run was going, the stored proposal and the answer carry that price.
- A manager may go below the floor, not above the list price. `override` is true when the price really changed.
- `price.proposed` adds nothing when the proposal is already stored, which is the normal case.
- Events are written to the `outbox` table in the transaction they describe, then published in order. If Redis is
  down they wait.

## Watchdog

After each simulated hour it computes `units - velocity x hours_to_expiry` with the velocity of the last three hours.
A batch is judged after three hours on the shelf and within 48 hours of expiry (`app/risk.py`), and is not reported
again for two hours. At 22:00 it publishes one `outcome.recorded` for each batch that sold out or expired that day,
then `day.closed`. Batches still on sale get theirs on the day they finish. `revenue`, `units_sold` and `actions`
cover that last day, which is what `/replay` answers for.

## Store

`app/catalogue.py` holds the 20 SKUs. An empty database stocks itself with 30 days of deliveries;
`uv run python scripts/seed.py --reset` starts again.

## Test

```bash
uv run pytest                                             # SQLite and fakeredis
TEST_DATABASE_URL=postgresql+asyncpg://... uv run pytest  # adds the race tests; EMPTIES that database's store
```
