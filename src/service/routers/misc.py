from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi import HTTPException
from langsmith import Client as LangsmithClient
from pathlib import Path
from schema import Feedback, FeedbackResponse, UsageInfoResponse
from typing import Any, Annotated
from ..opey_session import OpeySession
from ..dependencies import get_opey_session
from ..status_probes import get_cached_status, render_status_html
from auth.session import session_cookie
import logging

logger = logging.getLogger('opey.service.routers.misc')

router = APIRouter()

@router.get("/health")
async def get_health() -> dict[str, Any]:
    """Minimal liveness check. No dependency probes — safe for load-balancer polling."""
    return {"status": "ok"}


@router.get("/alive")
async def get_alive() -> Response:
    """Liveness check modelled on OBP-API's /alive: the body is `true` while the process serves HTTP. No dependency probes."""
    return Response("true", media_type="application/json", headers={"Cache-Control": "no-store"})


@router.get("/status")
async def get_status(request: Request) -> Response:
    """Public status page: reports component health. Cached to prevent DoS amplification.

    Content-negotiates on Accept: returns HTML for browsers, JSON otherwise.
    """
    status = await get_cached_status()
    accept = request.headers.get("accept", "")
    if "text/html" in accept and "application/json" not in accept:
        return HTMLResponse(render_status_html(status))
    return JSONResponse(status)

@router.get("/model")
async def get_model_in_use() -> Response:
    """Public: which model Opey uses, so people and monitors (Senti, the Portal) can see it.

    "configured" is MODEL_NAME (a model or a size), "model" and "model_id" the model in use. "fallback" is true when
    the provider no longer offers the configured model (or it cannot be used) and Opey moved to the next model of its
    size; "reason" says why. The providers' lists of models are kept for an hour, so this asks them at most hourly.
    """
    import asyncio
    from agent.utils.model_factory import describe_model
    description = await asyncio.to_thread(describe_model)
    return JSONResponse(description, headers={"Cache-Control": "no-store"})


@router.get("/mermaid_diagram", dependencies=[Depends(session_cookie)])
async def get_mermaid_diagram(opey_session: Annotated[OpeySession, Depends(get_opey_session)]) -> FileResponse:
    svg_path = Path("../resources/mermaid_diagram.svg")
    
    try:
        if not svg_path.parent.exists():
            svg_path.parent.mkdir(parents=True, exist_ok=True)
            
        import mermaid
        mermaid_graph = opey_session.graph.get_graph().draw_mermaid()
        
        mermaid_svg = mermaid.Mermaid(mermaid_graph).to_svg(svg_path)
        logger.info(f"Generated mermaid diagram at {svg_path}")
        
    except Exception as e:
        logger.error(f"Error generating mermaid diagram: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to generate mermaid diagram")

    return FileResponse(svg_path, media_type="image/svg+xml")

@router.post("/feedback", dependencies=[Depends(session_cookie)])#
async def feedback(feedback: Feedback) -> FeedbackResponse:
    """
    Record feedback for a run to LangSmith.

    This is a simple wrapper for the LangSmith create_feedback API, so the
    credentials can be stored and managed in the service rather than the client.
    See: https://api.smith.langchain.com/redoc#tag/feedback/operation/create_feedback_api_v1_feedback_post
    """
    client = LangsmithClient()
    kwargs = feedback.kwargs or {}
    client.create_feedback(
        run_id=feedback.run_id,
        key=feedback.key,
        score=feedback.score,
        **kwargs,
    )
    return FeedbackResponse()


@router.get("/usage", dependencies=[Depends(session_cookie)])
async def get_usage(opey_session: Annotated[OpeySession, Depends(get_opey_session)]) -> UsageInfoResponse:
    """
    Get detailed usage information for the current session.
    """
    usage_info = opey_session.get_usage_info()
    return UsageInfoResponse(**usage_info)