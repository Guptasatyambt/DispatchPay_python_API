"""P01: liveness / readiness probes. Unauthenticated, minimal output, private network only."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/internal/health", tags=["health"])


@router.get("/live")
async def live() -> dict[str, str]:
    return {"status": "live"}


@router.get("/ready", responses={503: {"description": "A required dependency is unavailable."}})
async def ready(request: Request) -> JSONResponse:
    state = request.app.state
    checks = {
        "auth": "ok" if getattr(state, "verifier", None) is not None else "fail",
        "provider": "ok"
        if getattr(state, "provider", None) is not None and state.provider.readiness() is None
        else "fail",
    }
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse(
        status_code=200 if ok else 503, content={"status": "ready" if ok else "not_ready", "checks": checks}
    )
