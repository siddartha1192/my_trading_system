from fastapi import APIRouter, Depends, FastAPI
from sqlalchemy import text

from trading.api import (
    alerts,
    auth,
    autoruns,
    backtests,
    brokers,
    builder,
    copilot,
    fundamentals,
    fyers,
    instruments,
    lab,
    market_data,
    oi,
    risk,
    scanner,
    signals,
    simulator,
    system,
    trading,
)
from trading.api.deps import Db, current_user

# The interactive docs are off because they would describe the API to anyone who can reach it.
app = FastAPI(title="Trading System", docs_url=None, openapi_url=None, redoc_url=None)

public = APIRouter(prefix="/api")
public.include_router(auth.router)


@public.get("/health", tags=["system"])
def health(db: Db) -> dict[str, str]:
    db.execute(text("SELECT 1"))
    return {"status": "ok"}


# Everything on this router needs a signed-in user, so a new endpoint is private by default.
private = APIRouter(prefix="/api", dependencies=[Depends(current_user)])
private.include_router(instruments.router)
private.include_router(system.router)
private.include_router(fyers.router)
private.include_router(brokers.router)
private.include_router(market_data.router)
private.include_router(scanner.router)
private.include_router(fundamentals.router)
private.include_router(alerts.router)
private.include_router(trading.router)
private.include_router(risk.router)
private.include_router(backtests.router)
private.include_router(simulator.router)
private.include_router(builder.router)
private.include_router(oi.router)
private.include_router(autoruns.router)
private.include_router(signals.router)
private.include_router(lab.router)
private.include_router(copilot.router)

app.include_router(public)
app.include_router(private)
