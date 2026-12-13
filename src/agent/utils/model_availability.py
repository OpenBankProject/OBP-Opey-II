"""Which models each LLM provider still offers, so Opey never asks for a model the provider has retired.

Anthropic and OpenAI each list the models an API key may use (GET /v1/models), which costs no tokens. The answer is
kept for an hour, so the providers are asked at most once an hour each, however many sessions start. When the list
cannot be had (no key, the provider cannot be reached, an error), nothing is ruled out: Opey then behaves as it did
before this check, and the reason is kept for the status page.
"""
import logging
import os
import threading
import time
from typing import Callable, Optional

import httpx

logger = logging.getLogger("opey.agent.model_availability")

# How long a provider's list of models is kept when it was fetched, and when fetching it failed
_OK_TTL_SEC = 3600.0
_FAILED_TTL_SEC = 120.0
_TIMEOUT_SEC = 5.0

_KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}

# A fetcher returns the model IDs a provider offers this key. Replaceable in tests.
Fetcher = Callable[[str, str], frozenset[str]]


class _Answer:
    """One provider's list of models (None when unknown), why it is unknown, when it was fetched and when it expires."""

    def __init__(self, model_ids: Optional[frozenset[str]], detail: str, fetched_at: float, expires_at: float):
        self.model_ids = model_ids
        self.detail = detail
        self.fetched_at = fetched_at
        self.expires_at = expires_at


_lock = threading.Lock()
_answers: dict[str, _Answer] = {}
_fetcher: Optional[Fetcher] = None


def _fetch_anthropic(key: str) -> frozenset[str]:
    base = os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    model_ids: set[str] = set()
    params: dict[str, str | int] = {"limit": 1000}
    with httpx.Client(timeout=_TIMEOUT_SEC) as client:
        while True:
            response = client.get(f"{base}/v1/models", headers=headers, params=params)
            response.raise_for_status()
            body = response.json()
            model_ids.update(model["id"] for model in body.get("data", []))
            if not body.get("has_more") or not body.get("last_id"):
                return frozenset(model_ids)
            params = {"limit": 1000, "after_id": body["last_id"]}


def _fetch_openai(key: str) -> frozenset[str]:
    base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    with httpx.Client(timeout=_TIMEOUT_SEC) as client:
        response = client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"})
        response.raise_for_status()
        return frozenset(model["id"] for model in response.json().get("data", []))


def _fetch(provider: str, key: str) -> frozenset[str]:
    if provider == "anthropic":
        return _fetch_anthropic(key)
    return _fetch_openai(key)


def offered_models(provider: str) -> Optional[frozenset[str]]:
    """The model IDs the provider offers Opey's key, or None when that is not known (then nothing is ruled out)."""
    return _answer(provider).model_ids


def why_unknown(provider: str) -> Optional[str]:
    """Why the provider's list of models is not known, or None when it is."""
    answer = _answer(provider)
    return None if answer.model_ids is not None else answer.detail


def checked_at(provider: str) -> Optional[float]:
    """When the provider's list was last fetched (time.time()), or None if never."""
    with _lock:
        answer = _answers.get(provider)
    return answer.fetched_at if answer else None


def _answer(provider: str) -> _Answer:
    if provider not in _KEY_ENV:
        # Ollama and other local providers have no list to check.
        return _Answer(None, f"{provider} models are not checked", 0.0, float("inf"))
    if provider == "anthropic" and os.getenv("GATEY_URL", "").strip().strip("\"'"):
        # Through Gatey, Opey has no Anthropic key to list models with, and Gatey does not list them.
        return _Answer(None, "Opey calls Anthropic's models through Gatey, which does not list them", 0.0, float("inf"))
    with _lock:
        cached = _answers.get(provider)
        if cached and cached.expires_at > time.monotonic():
            return cached
        key = (os.getenv(_KEY_ENV[provider]) or "").strip().strip("\"'")
        now = time.monotonic()
        if not key:
            answer = _Answer(None, f"{_KEY_ENV[provider]} is not set", time.time(), now + _FAILED_TTL_SEC)
        else:
            try:
                model_ids = (_fetcher or _fetch)(provider, key)
                answer = _Answer(model_ids, "", time.time(), now + _OK_TTL_SEC)
                logger.info(f"{provider} offers {len(model_ids)} models")
            except Exception as error:
                detail = f"could not list {provider}'s models: {type(error).__name__}"
                logger.warning(f"{detail}; no model is ruled out until the next try")
                answer = _Answer(None, detail, time.time(), now + _FAILED_TTL_SEC)
        _answers[provider] = answer
        return answer


def forget() -> None:
    """Drop every kept list, so the next question asks the providers again."""
    with _lock:
        _answers.clear()


def use_fetcher(fetcher: Optional[Fetcher]) -> None:
    """Tests: answer from this function instead of the providers (None restores the real one)."""
    global _fetcher
    _fetcher = fetcher
    forget()
