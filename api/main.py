"""
MuleNet API.

    uvicorn api.main:app --reload --port 8000

Serves the last pipeline run. Everything is read-only; the only write endpoint
is /reload, which re-reads artifacts/ after a fresh run.

Every route is registered twice, at the root and under /api. In development
vite proxies /api here and strips the prefix; in a one-port deployment (Colab,
a single container) the built frontend is served from this same app and calls
/api directly with nothing in between. Same handlers either way.
"""

from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .routers_infra import infra_router
from .routers_trace import trace_router
from .store import STORE, records

app = FastAPI(title="MuleNet", version="0.4.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

api = APIRouter()


def _guard():
    if not STORE.ready:
        raise HTTPException(503, STORE.error or "artifacts not loaded")


@api.get("/health")
def health():
    return {"ready": STORE.ready, "error": STORE.error}


@api.post("/reload")
def reload_():
    STORE.reload()
    return {"ready": STORE.ready, "error": STORE.error}


@api.get("/overview")
def overview():
    _guard()
    m = STORE.meta
    return {
        "meta": m,
        "results": records(STORE.results),
        "cleaning": records(STORE.cleaning),
        "federated": records(STORE.transcript),
        "importance": records(STORE.importance),
        "banks": m["banks"],
        "counts": {
            "accounts": m["n_accounts"],
            "transactions": m["n_transactions"],
            "alerts": len(STORE.alerts),
            "rings": len(STORE.rings),
        },
    }


@api.get("/alerts")
def alerts(
    bank: str | None = None,
    cluster: int | None = None,
    limit: int = Query(100, le=500),
    offset: int = 0,
):
    _guard()
    total, rows = STORE.queue(bank, cluster, limit, offset)
    return {"total": total, "offset": offset, "items": rows}


@api.get("/rings")
def ring_list():
    _guard()
    return records(STORE.rings)


@api.get("/rings/{cluster}")
def ring_detail(cluster: int):
    _guard()
    return STORE.ring(cluster)


@api.get("/accounts/{account_id}")
def account(account_id: str):
    _guard()
    a = STORE.account(account_id)
    if a is None:
        raise HTTPException(404, "unknown account")
    return a


@api.get("/accounts/{account_id}/network")
def network(account_id: str, hops: int = 2, cap: int = Query(60, le=200)):
    _guard()
    return STORE.network(account_id, hops, cap)


@api.get("/accounts/{account_id}/note", response_class=PlainTextResponse)
def note(account_id: str):
    _guard()
    case = STORE.cases.get(account_id)
    if not case:
        raise HTTPException(404, "no case note rendered for this account")
    return case["note"]


app.include_router(api)
app.include_router(api, prefix="/api")
app.include_router(infra_router)
app.include_router(infra_router, prefix="/api")
app.include_router(trace_router)
app.include_router(trace_router, prefix="/api")

# if the dashboard has been built, serve it from here too so the whole thing
# runs on one port. mounted last, otherwise it swallows the api routes.
DIST = Path(__file__).resolve().parents[1] / "dashboard" / "dist"
if DIST.is_dir():
    app.mount("/", StaticFiles(directory=str(DIST), html=True), name="dashboard")
