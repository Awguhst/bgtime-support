from __future__ import annotations

from fastapi import APIRouter, Request, Response

from .. import __version__
from ..schemas import HealthResponse

router = APIRouter(tags=["health"])


@router.get("/healthz", response_model=HealthResponse, summary="Liveness: the process is up")
async def healthz() -> HealthResponse:
    return HealthResponse(status="ok", version=__version__)


@router.get("/readyz", response_model=HealthResponse, summary="Readiness: configuration and context documents are in place",
            responses={503: {"model": HealthResponse}})
async def readyz(request: Request, response: Response) -> HealthResponse:
    state = request.app.state
    try:
        state.context.check()
    except FileNotFoundError:
        response.status_code = 503
        return HealthResponse(status="context documents missing", version=__version__)
    return HealthResponse(status="ok", version=__version__, model=state.settings.anthropic_model,
                          channels_loaded=state.site.channels_loaded, account_source=state.accounts.mode,
                          auth="api key" if state.settings.api_key_set else "none")
