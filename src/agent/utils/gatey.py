"""Calling Anthropic's models through Gatey, the OBP AI Gateway, when GATEY_URL is set.

Gatey takes Anthropic's Messages API at GATEY_URL/gatey/v1/messages and calls the model with its own Anthropic key.
Opey sends no Anthropic key: it sends its own OBP access token (its client-credentials service token, the same one
it uses for MCP servers) as "Authorization: Bearer". OBP-API then decides whether Opey may use Gatey (the Role
CanUseGatey, held at SYS as a Scope by Opey's Consumer, which must be a Platform App) and which limits apply.

The token expires, so it is put on each request when it is sent, not once when the model is made.
Without GATEY_URL, Opey calls Anthropic directly with ANTHROPIC_API_KEY, as before.
"""
import logging
import os
from functools import cached_property
from typing import Any, AsyncGenerator, Generator, Optional

import anthropic
# The HTTP library the Anthropic library's clients are built on: from anthropic 2, httpx2, a separate package whose
# clients accept only its own Auth, not httpx's.
import httpx2
from langchain_anthropic import ChatAnthropic

from auth.service_token import service_token_provider

logger = logging.getLogger("opey.agent.gatey")

# What the Anthropic library sends as its key when Opey calls through Gatey: Gatey ignores it, and GateyAuth replaces
# the Authorization header with Opey's OBP token on every request.
PLACEHOLDER_API_KEY = "replaced-by-opey-obp-token"


def gatey_url() -> Optional[str]:
    """Gatey's address, such as http://localhost:8095, or None when Opey calls Anthropic directly."""
    value = (os.getenv("GATEY_URL") or "").strip().strip("\"'").rstrip("/")
    return value or None


def anthropic_base_url() -> str:
    """The base URL for the Anthropic library: it adds /v1/messages, which gives Gatey's /gatey/v1/messages."""
    url = gatey_url()
    if url is None:
        raise RuntimeError("GATEY_URL is not set")
    return f"{url}/gatey"


class GateyTokenMissing(RuntimeError):
    """Opey has no OBP token to send to Gatey."""


class GateyAuth(httpx2.Auth):
    """Puts Opey's current OBP service token on each request to Gatey."""

    def sync_auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response, None]:
        request.headers["Authorization"] = f"Bearer {_required(service_token_provider.get_token_blocking())}"
        yield request

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = f"Bearer {_required(await service_token_provider.get_token())}"
        yield request


def _required(token: Optional[str]) -> str:
    if not token:
        raise GateyTokenMissing(
            "Opey has no OBP token for Gatey: set OPEY_OIDC_TOKEN_URL, OPEY_OIDC_CLIENT_ID and OPEY_OIDC_CLIENT_SECRET, "
            "and check that OBP-OIDC answers"
        )
    return token


class GateyChatAnthropic(ChatAnthropic):
    """ChatAnthropic whose calls go to Gatey with Opey's OBP token. It changes only the HTTP clients, which carry
    GateyAuth; everything else (streaming, tools, token counting) is ChatAnthropic's own."""

    @cached_property
    def _client(self) -> anthropic.Client:
        return anthropic.Client(**self._client_params, http_client=anthropic.DefaultHttpxClient(base_url=self.anthropic_api_url, auth=GateyAuth()))

    @cached_property
    def _async_client(self) -> anthropic.AsyncClient:
        return anthropic.AsyncClient(**self._client_params, http_client=anthropic.DefaultAsyncHttpxClient(base_url=self.anthropic_api_url, auth=GateyAuth()))


def gatey_chat_anthropic(**kwargs: Any) -> ChatAnthropic:
    """A ChatAnthropic for these arguments (model_name and the rest) that calls the model through Gatey."""
    return GateyChatAnthropic(api_key=PLACEHOLDER_API_KEY, base_url=anthropic_base_url(), **kwargs)
