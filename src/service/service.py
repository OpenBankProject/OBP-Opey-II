import os
import uuid
import logging
from typing import Any, Annotated

from fastapi import FastAPI, HTTPException, Request, Response, status, Depends
from fastapi.responses import StreamingResponse, JSONResponse, FileResponse

from langgraph.graph.state import CompiledStateGraph
from langsmith import Client as LangsmithClient

from auth.session import session_cookie, backend, SessionData
from auth.auth import AuthConfig

from service.opey_session import OpeySession

from .streaming import StreamManager
from .streaming_legacy import _parse_input
from .lifecycle import lifespan
from .dependencies import get_auth_config

from schema import (
    ChatMessage,
    Feedback,
    FeedbackResponse,
    StreamInput,
    UserInput,
    convert_message_content_to_string,
    ToolCallApproval,
    SessionCreateResponse,
    UsageInfoResponse,
    SessionUpgradeResponse,
)

from pathlib import Path

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('opey.service')

# Keep log lines for GET /monitoring/log-cache (after basicConfig, which does nothing once the root logger has a handler)
from utils import monitoring
monitoring.start("opey")


def _model_meters() -> list[dict]:
    """The model Opey uses, as Telemetry meters: opey.llm.model (always 1, the model in its tags) and
    opey.llm.model_fallback (1 when the provider no longer offers the configured model and Opey uses the next)."""
    from agent.utils.model_factory import describe_model
    model = describe_model()
    tags = {"configured": model["configured"], "model": model["model_id"] or "none", "provider": model["provider"] or "none"}
    return [
        {"name": "opey.llm.model", "type": "gauge", "base_unit": "", "tags": tags, "measurements": {"value": 1}},
        {"name": "opey.llm.model_fallback", "type": "gauge", "base_unit": "", "tags": tags,
         "measurements": {"value": 1 if model["fallback"] or model["model"] is None else 0}},
    ]


monitoring.add_meter_source(_model_meters)

# Initialize FastAPI app
app = FastAPI(lifespan=lifespan)

# Setup configuration
from .config import get_cors_config, setup_rate_limiting, get_obp_base_url
from .middleware import setup_middleware

cors_allowed_origins, cors_allowed_methods, cors_allowed_headers = get_cors_config()

# Setup all middleware (includes CORS, rate limiting, error handling, logging, etc.)
setup_middleware(
    app=app,
    cors_allowed_origins=cors_allowed_origins,
    cors_allowed_methods=cors_allowed_methods,
    cors_allowed_headers=cors_allowed_headers
)


from .routers import session, chat, misc
app.include_router(session.router)
app.include_router(chat.router)
app.include_router(misc.router)

# This app's log cache and Telemetry for a monitor such as Senti, guarded by OBP Roles (see utils/monitoring.py)
app.add_route("/monitoring/log-cache/{level}", monitoring.log_cache_endpoint, methods=["GET"])
app.add_route("/monitoring/telemetry", monitoring.telemetry_endpoint, methods=["GET"])

# Get OBP base URL for endpoints
obp_base_url = get_obp_base_url()

# Setup rate limiting
setup_rate_limiting(app)
# Rate limiter instance for endpoint decorators
from slowapi import Limiter
limiter: Limiter = app.state.limiter
# Define Exemptions
limiter.exempt(session.create_session)
limiter.exempt(chat.stop_stream)
limiter.exempt(misc.get_status)
limiter.exempt(misc.get_health)
limiter.exempt(misc.get_alive)
limiter.exempt(misc.get_model_in_use)
limiter.exempt(misc.get_mermaid_diagram)
limiter.exempt(misc.feedback)
limiter.exempt(monitoring.log_cache_endpoint)
limiter.exempt(monitoring.telemetry_endpoint)

# Added last, so it is the outermost middleware and times every request, refused ones too
app.add_middleware(monitoring.RequestTelemetry)
