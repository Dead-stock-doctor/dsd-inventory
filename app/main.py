"""inventory (A, :8002): Inventory: stock, batches, sales, proposals (+ Watchdog worker). Stub: endpoints answer 501 until A builds them."""
from typing import Literal

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse

from dsd_contracts import StockItem
from dsd_contracts import api as A

SERVICE, OWNER = "inventory", "A"
app = FastAPI(title="inventory", description="Inventory: stock, batches, sales, proposals (+ Watchdog worker)")


def todo() -> JSONResponse:
    return JSONResponse(status_code=501, content={"todo": OWNER})


@app.get("/health")
async def health() -> dict:
    return {"service": SERVICE, "status": "ok"}


@app.get("/stock", response_model=list[StockItem])
async def stock():
    return todo()


@app.get("/batches", response_model=list[A.BatchRecord])
async def batches(at_risk: bool | None = None):
    return todo()


@app.get("/batches/{batch_id}", response_model=A.BatchRecord)
async def batch(batch_id: str):
    return todo()


@app.post("/sales", response_model=A.Ack, status_code=201)
async def record_sale(body: A.SaleIn):
    return todo()


@app.get("/proposals", response_model=list[A.ProposalView])
async def proposals(status: Literal["pending", "approved", "overridden", "auto"] | None = None):
    return todo()


@app.post("/proposals", response_model=A.ProposalView, status_code=201)
async def create_proposal(body: A.ProposalCreate):
    """The orchestrator records every decision; status "auto" updates batch.price at once."""
    return todo()


@app.post("/proposals/{proposal_id}/approve", response_model=A.ProposalView)
async def approve(proposal_id: str, body: A.ApproveIn, x_user_email: str = Header(alias="X-User-Email")):
    return todo()
