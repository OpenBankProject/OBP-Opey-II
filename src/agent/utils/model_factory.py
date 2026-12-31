import os
import logging
from typing import Optional, Dict, Any, List, Callable
from dataclasses import dataclass

from langchain_openai import ChatOpenAI
from langchain_anthropic import ChatAnthropic
from langchain_ollama import ChatOllama
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_openai import OpenAIEmbeddings
from langchain_core.embeddings import Embeddings
from langchain_core.runnables import Runnable, RunnableLambda
from enum import StrEnum

from dotenv import load_dotenv

from agent.utils import gatey, model_availability

load_dotenv()

logger = logging.getLogger(__name__)

class LLMProviders(StrEnum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    OLLAMA = "ollama"

@dataclass
class ModelConfig:
    """Configuration for a specific model"""
    model_id: str
    provider: LLMProviders
    api_key_env: Optional[str] = None
    base_url_env: Optional[str] = None
    default_max_tokens: int = 4096
    context_window: int = 4096  # Total context window in tokens
    supports_tools: bool = True
    extra_headers: Optional[Dict[str, str]] = None  # Passed as default_headers to the client
    betas: Optional[List[str]] = None  # Anthropic beta flags (e.g. ["context-1m-2025-08-07"])
    thinking: Optional[Dict[str, Any]] = None  # Anthropic `thinking` request field, when the model needs one set


# Current Anthropic models (5.5) bind each thinking block to the conversation before it. Opey edits its history:
# summarization removes earlier turns, and oversized tool results are truncated. For accounts created on or after
# 2026-08-31 that is a 400 on the next request unless the API is told to drop the invalidated blocks instead; the
# model then answers that turn without the earlier reasoning. Requires the thinking-binding-controls beta.
_PRESERVED_THINKING_BETAS = ["thinking-binding-controls-2026-08-01"]
_DROP_INVALIDATED_THINKING = {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}

# Define available models with their configurations
MODEL_CONFIGS = {
    # OpenAI models
    "gpt-4o": ModelConfig(
        "gpt-4o", 
        LLMProviders.OPENAI, 
        "OPENAI_API_KEY", 
        context_window=128000,
        default_max_tokens=16384
    ),
    "gpt-4o-mini": ModelConfig(
        "gpt-4o-mini", 
        LLMProviders.OPENAI, 
        "OPENAI_API_KEY",
        context_window=128000,
        default_max_tokens=16384
    ),
    "gpt-4-turbo": ModelConfig(
        "gpt-4-turbo", 
        LLMProviders.OPENAI, 
        "OPENAI_API_KEY",
        context_window=128000,
        default_max_tokens=4096
    ),
    "gpt-3.5-turbo": ModelConfig(
        "gpt-3.5-turbo", 
        LLMProviders.OPENAI, 
        "OPENAI_API_KEY",
        context_window=16385,
        default_max_tokens=4096
    ),
    
    # Anthropic models. Current: Sonnet 5.5, Opus 5.5, Haiku 5.5. These reject temperature/top_p/top_k and forced
    # tool_choice ("any"/"tool"), so no temperature is sent to Anthropic (see _create_model) and tools are bound
    # with tool_choice "auto". Sonnet 4 and Sonnet 4.5 are retired.
    "claude-sonnet-5.5": ModelConfig(
        "claude-sonnet-5-5",
        LLMProviders.ANTHROPIC,
        "ANTHROPIC_API_KEY",
        context_window=1000000,
        default_max_tokens=16384,
        betas=_PRESERVED_THINKING_BETAS,
        thinking=_DROP_INVALIDATED_THINKING,
    ),
    "claude-opus-5.5": ModelConfig(
        "claude-opus-5-5",
        LLMProviders.ANTHROPIC,
        "ANTHROPIC_API_KEY",
        context_window=1000000,
        default_max_tokens=16384,
        betas=_PRESERVED_THINKING_BETAS,
        thinking=_DROP_INVALIDATED_THINKING,
    ),
    "claude-haiku-5.5": ModelConfig(
        "claude-haiku-5-5",
        LLMProviders.ANTHROPIC,
        "ANTHROPIC_API_KEY",
        context_window=1000000,
        default_max_tokens=16384,
        betas=_PRESERVED_THINKING_BETAS,
        thinking=_DROP_INVALIDATED_THINKING,
    ),
    "claude-haiku-4.5": ModelConfig(
        "claude-haiku-4-5-20251001",
        LLMProviders.ANTHROPIC,
        "ANTHROPIC_API_KEY",
        context_window=200000,
        default_max_tokens=16384
    ),
    
    # Ollama models (no API key required)
    "llama3.1": ModelConfig(
        "llama3.1", 
        LLMProviders.OLLAMA,
        context_window=128000,
        default_max_tokens=4096
    ),
}

# Add embedding model configs
EMBEDDING_MODELS = {
    "text-embedding-3-large": {
        "provider": "openai",
        "api_key_env": "OPENAI_API_KEY",
    },
    "text-embedding-3-small": {
        "provider": "openai", 
        "api_key_env": "OPENAI_API_KEY",
    },
    # Add more embedding models as needed
}

# The size Opey uses when MODEL_NAME is not set, and falls back to when MODEL_NAME names a model it does not know
DEFAULT_MODEL_SIZE = "medium"

# Define size categories with fallback chains
MODEL_SIZE_FALLBACKS = {
    "small": [
        "claude-haiku-5.5",
        "claude-haiku-4.5",
        "gpt-4o-mini", 
        "gpt-3.5-turbo",
        "llama3.1:8b",
        "qwen2.5"
    ],
    "medium": [
        "claude-sonnet-5.5",
        "gpt-4o",
        "gpt-4-turbo", 
        "llama3.1:70b",
        "llama3.1"
    ],
    "large": [
        "claude-opus-5.5",
        "gpt-4o",
        "claude-sonnet-5.5",
        "llama3.1:70b"
    ]
}

class ModelFactory:
    """Factory for creating and managing language models with fallbacks"""
    
    def __init__(self):
        self._model_cache: Dict[str, BaseChatModel] = {}
        # For each name asked for (a model or a size), the model last chosen, so a change is logged once
        self._chosen: Dict[str, str] = {}

    def _unavailable_reason(self, model_name: str) -> Optional[str]:
        """Why a model cannot be used now, or None when it can."""
        if model_name not in MODEL_CONFIGS:
            return f"{model_name} is not a model Opey knows"
        config = MODEL_CONFIGS[model_name]
        if config.provider == LLMProviders.OLLAMA:
            # A local Ollama is used only when it is set up: chosen as the provider, or given an address.
            if (os.getenv("MODEL_PROVIDER") or "").strip().strip("\"'").lower() == "ollama" or os.getenv("OLLAMA_BASE_URL"):
                return None
            return "Ollama is not set up (MODEL_PROVIDER is not ollama and OLLAMA_BASE_URL is not set)"
        if config.provider == LLMProviders.ANTHROPIC and gatey.gatey_url():
            # Through Gatey, Opey sends its own OBP token rather than an Anthropic key; Gatey does not list models.
            from auth.service_token import service_token_provider
            if not service_token_provider.is_configured():
                return "GATEY_URL is set, but Opey has no OBP token to send to Gatey (OPEY_OIDC_TOKEN_URL, OPEY_OIDC_CLIENT_ID and OPEY_OIDC_CLIENT_SECRET)"
            return None
        if config.api_key_env and not os.getenv(config.api_key_env):
            return f"{config.api_key_env} is not set"
        # The provider's own list of models: a model it no longer lists has been retired (or this key may not use it).
        offered = model_availability.offered_models(config.provider.value)
        if offered is None:
            return None
        # A list with none of the models Opey knows says more about the list than about the models (a proxy, or a
        # change in how the provider names them): then nothing is ruled out, rather than every model at once.
        known = {other.model_id for other in MODEL_CONFIGS.values() if other.provider == config.provider}
        if not offered & known:
            return None
        if config.model_id not in offered:
            return f"{config.provider.value} no longer offers {config.model_id}"
        return None

    def _check_model_availability(self, model_name: str) -> bool:
        """Whether a model can be used now: Opey knows it, its key is set and its provider still offers it."""
        return self._unavailable_reason(model_name) is None

    def _candidates(self, model_name: str) -> List[str]:
        """The models to try for a name, in order: a size's list, or the model and then the rest of its size's list."""
        if model_name in MODEL_SIZE_FALLBACKS:
            return list(MODEL_SIZE_FALLBACKS[model_name])
        # The size whose list puts this model nearest the front is the one it stands for.
        sizes = [size for size, names in MODEL_SIZE_FALLBACKS.items() if model_name in names]
        if not sizes:
            # A model in no size's list (one Opey does not know, or an old name): then the default size's list
            return list(dict.fromkeys([model_name, *MODEL_SIZE_FALLBACKS[DEFAULT_MODEL_SIZE]]))
        size = min(sizes, key=lambda name: MODEL_SIZE_FALLBACKS[name].index(model_name))
        return list(dict.fromkeys([model_name, *MODEL_SIZE_FALLBACKS[size]]))

    def resolve(self, model_name: str, use_fallbacks: bool = True) -> str:
        """The model to use for a name (a model or a size): the first that can be used now.

        A model the provider has retired is passed over for the next one in its size's list, with a warning in the
        log, so Opey keeps working; GET /model and /status say which model is in use and why.
        """
        candidates = self._candidates(model_name)
        if not use_fallbacks:
            candidates = candidates[:1]
        reasons = []
        for candidate in candidates:
            reason = self._unavailable_reason(candidate)
            if reason is None:
                if self._chosen.get(model_name) != candidate:
                    if candidate != candidates[0]:
                        logger.warning(f"Using {candidate} for {model_name}, because {'; '.join(reasons)}")
                    else:
                        logger.info(f"Using {candidate} for {model_name}")
                    self._chosen[model_name] = candidate
                return candidate
            reasons.append(reason)
        raise RuntimeError(f"No model can be used for '{model_name}': {'; '.join(reasons)}")

    def describe(self, model_name: str) -> Dict[str, Any]:
        """What Opey uses for a name, for GET /model, /status and Telemetry: never raises."""
        candidates = self._candidates(model_name)
        try:
            chosen = self.resolve(model_name)
        except RuntimeError as error:
            return {"configured": model_name, "model": None, "model_id": None, "provider": None,
                    "fallback": False, "reason": str(error)}
        config = MODEL_CONFIGS[chosen]
        preferred = candidates[0]
        fallback = chosen != preferred
        reason = None
        if fallback:
            reasons = [self._unavailable_reason(name) for name in candidates[:candidates.index(chosen)]]
            reason = "; ".join(r for r in reasons if r)
        return {
            "configured": model_name,
            "model": chosen,
            "model_id": config.model_id,
            "provider": config.provider.value,
            "fallback": fallback,
            "reason": reason,
            "models_checked": model_availability.why_unknown(config.provider.value) is None
            if config.provider != LLMProviders.OLLAMA else False,
            "models_not_checked_because": model_availability.why_unknown(config.provider.value),
        }
    
    def _check_embedding_model_availability(self, model_name: str) -> bool:
        """Check if an embedding model is available"""
        if model_name not in EMBEDDING_MODELS:
            return False
            
        config = EMBEDDING_MODELS[model_name]
        
        # Check if required API key is available
        if config.get("api_key_env") and not os.getenv(config["api_key_env"]):
            return False
            
        return True
    
    def get_embedding_model(self, model_name: str = "text-embedding-3-large") -> Embeddings:
        """
        Get an embedding model instance
        
        Args:
            model_name: Name of the embedding model
            
        Returns:
            An embedding model instance
            
        Raises:
            ValueError: If the model is unknown or unavailable
        """
        if model_name not in EMBEDDING_MODELS:
            raise ValueError(f"Unknown embedding model: {model_name}")
        
        config = EMBEDDING_MODELS[model_name]
        
        if not self._check_embedding_model_availability(model_name):
            raise ValueError(f"Embedding model {model_name} is not available. Is the {config.get('api_key_env')} set?")
        
        if config["provider"] == "openai":
            return OpenAIEmbeddings(model=model_name)
        
        # Add support for other providers here
        raise ValueError(f"Unsupported embedding model provider: {config['provider']}")

    
    def get_available_models(self, provider: Optional[LLMProviders] = None) -> List[str]:
        """The models that can be used now, optionally for one provider. Not kept: the providers' lists are, for an hour."""
        available = [
            model for model, cfg in MODEL_CONFIGS.items()
            if (provider is None or cfg.provider == provider) and self._check_model_availability(model)
        ]
        if not available:
            provider_msg = f" for provider '{provider}'" if provider else ""
            raise RuntimeError(f"No available models found{provider_msg}. Please check your API key configurations.")
        return available
    
    def _create_model(self, model_name: str, **kwargs) -> BaseChatModel:
        """Create a model instance"""
        if model_name not in MODEL_CONFIGS:
            raise ValueError(f"Unknown model: {model_name}")
            
        config = MODEL_CONFIGS[model_name]
        
        # Common parameters
        model_kwargs = {
            "temperature": kwargs.get("temperature", 0),
            **{k: v for k, v in kwargs.items() if k != "temperature"}
        }
        
        if config.provider == LLMProviders.OPENAI:
            return ChatOpenAI(
                model=config.model_id,
                api_key=os.getenv(config.api_key_env),
                max_tokens=kwargs.get("max_tokens", config.default_max_tokens),
                **model_kwargs
            )
        elif config.provider == LLMProviders.ANTHROPIC:
            # Current Anthropic models answer 400 to any temperature (and the API's 2026-10-21 version does so for
            # every model), so it is never sent; the model's own default applies.
            anthropic_kwargs = {k: v for k, v in model_kwargs.items() if k != "temperature"}
            if config.extra_headers:
                merged_headers = {**config.extra_headers, **anthropic_kwargs.get("default_headers", {})}
                anthropic_kwargs["default_headers"] = merged_headers
            if config.betas:
                # Merge config betas with any caller-provided ones, preserving order, de-duped.
                caller_betas = anthropic_kwargs.get("betas") or []
                merged_betas = list(dict.fromkeys([*config.betas, *caller_betas]))
                anthropic_kwargs["betas"] = merged_betas
            logger.info(
                f"Creating ChatAnthropic for {config.model_id} with betas={anthropic_kwargs.get('betas')} default_headers={anthropic_kwargs.get('default_headers')}"
            )
            # langchain-anthropic defaults max_tokens to 1024 when it is not given, which cuts off
            # any long tool call (a set_form_fields with a full report definition, for example)
            # and delivers it with empty arguments. Always pass the configured cap.
            anthropic_kwargs.setdefault("max_tokens", kwargs.get("max_tokens", config.default_max_tokens))
            if config.thinking is not None:
                anthropic_kwargs.setdefault("thinking", config.thinking)
            if gatey.gatey_url():
                # Through Gatey: Opey's OBP token on each request, and no Anthropic key (see agent/utils/gatey.py).
                logger.info(f"{config.model_id} is called through Gatey at {gatey.anthropic_base_url()}")
                return gatey.gatey_chat_anthropic(model_name=config.model_id, **anthropic_kwargs)
            return ChatAnthropic(
                model_name=config.model_id,
                api_key=os.getenv(config.api_key_env),
                **anthropic_kwargs
            )
        elif config.provider == LLMProviders.OLLAMA:
            base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
            return ChatOllama(
                model=config.model_id,
                base_url=base_url,
                **model_kwargs
            )
        else:
            raise ValueError(f"Unsupported provider: {config.provider}")
    
    def get_model(self, 
                  model_name: str, 
                  use_fallbacks: bool = True,
                  cache: bool = True,
                  **kwargs) -> BaseChatModel:
        """
        Get a model instance with optional fallbacks
        
        Args:
            model_name: Specific model name or size category ("small", "medium", "large")
            use_fallbacks: Whether to try fallback models if primary fails
            cache: Whether to cache the model instance
            **kwargs: Additional parameters for the model
        """
        # The model is chosen again on every call (the providers' lists are kept for an hour), so a model retired
        # while Opey runs is replaced the next time one is asked for.
        candidates = self._candidates(model_name) if use_fallbacks else self._candidates(model_name)[:1]
        start = candidates.index(self.resolve(model_name, use_fallbacks))

        for candidate in candidates[start:]:
            if not self._check_model_availability(candidate):
                continue
            cache_key = f"{candidate}:{hash(frozenset(kwargs.items()))}"
            if cache and cache_key in self._model_cache:
                return self._model_cache[cache_key]
            try:
                model = self._create_model(candidate, **kwargs)
                logger.info(f"Successfully created model: {candidate}")
                if cache:
                    self._model_cache[cache_key] = model
                return model
            except Exception as e:
                logger.warning(f"Failed to create model {candidate}: {e}")
                continue

        raise RuntimeError(f"No model could be created for '{model_name}'. Tried: {candidates[start:]}")
    
    def list_models_by_provider(self) -> Dict[str, List[str]]:
        """List available models grouped by provider"""
        available = self.get_available_models()
        by_provider = {}
        
        for model in available:
            provider = MODEL_CONFIGS[model].provider
            if provider not in by_provider:
                by_provider[provider] = []
            by_provider[provider].append(model)
        
        return by_provider

# Global factory instance
model_factory = ModelFactory()

def get_model(model_name: str, **kwargs) -> BaseChatModel:
    """
    Get a model instance with automatic fallbacks
    
    Args:
        model_name: Model name (e.g., "gpt-4o", "claude-sonnet-5.5") 
                   or size category ("small", "medium", "large")
        **kwargs: Additional model parameters (temperature, max_tokens, etc.)
    
    Returns:
        Configured model instance
        
    Examples:
        >>> model = get_model("gpt-4o", temperature=0.7)
        >>> model = get_model("medium", temperature=0.5, max_tokens=2048)
        >>> model = get_model("claude-sonnet-5.5")
    """
    return model_factory.get_model(model_name, **kwargs)


def get_max_tokens(model_name: str) -> int:
    """
    Get the maximum output token limit for a given model
    
    Args:
        model_name: Name of the model
        
    Returns:
        Maximum output token limit for the model
    """
    if model_name not in MODEL_CONFIGS:
        raise ValueError(f"Unknown model: {model_name}")
    
    return MODEL_CONFIGS[model_name].default_max_tokens


def get_context_window(model_name: str) -> int:
    """
    Get the total context window size (input + output) for a given model
    
    Args:
        model_name: Name of the model or size category
        
    Returns:
        Total context window size in tokens
        
    Examples:
        >>> get_context_window("gpt-4o")
        128000
        >>> get_context_window("claude-sonnet-5.5")
        200000
    """
    # If it's a size category, get the first available model
    if model_name in MODEL_SIZE_FALLBACKS:
        available_models = model_factory.get_available_models()
        for candidate in MODEL_SIZE_FALLBACKS[model_name]:
            if candidate in available_models and candidate in MODEL_CONFIGS:
                return MODEL_CONFIGS[candidate].context_window
        raise ValueError(f"No available models found for size category: {model_name}")
    
    if model_name not in MODEL_CONFIGS:
        raise ValueError(f"Unknown model: {model_name}")
    
    return MODEL_CONFIGS[model_name].context_window

def get_max_input_tokens(model_name: str) -> int:
    """
    Get the maximum input token limit for a given model
    Args:
        model_name: Name of the model
    Returns:
        Maximum input token limit for the model
    """
    if model_name not in MODEL_CONFIGS:
        raise ValueError(f"Unknown model: {model_name}")
    
    config = MODEL_CONFIGS[model_name]
    return config.context_window - config.default_max_tokens 
        

def get_embedding_model(model_name: str = "text-embedding-3-large") -> Embeddings:
    """
    Get an embedding model instance
    
    Args:
        model_name: Name of the embedding model
        
    Returns:
        An embedding model instance
    """
    return model_factory.get_embedding_model(model_name)

def get_available_models(provider: Optional[LLMProviders] = None) -> List[str]:
    """
    Get list of currently available models
    provider: Optional[LLMProviders] specifies filtering by provider
    
    """
    return model_factory.get_available_models(provider)

def list_models_by_provider() -> Dict[str, List[str]]:
    """List available models grouped by provider"""
    return model_factory.list_models_by_provider()

# Backward compatibility
def get_llm(size: str, **kwargs) -> BaseChatModel:
    """Legacy function for backward compatibility"""
    logger.warning("get_llm() is deprecated. Use get_model() instead.")
    return get_model(size, **kwargs)

def configured_model_name() -> str:
    """The model or size Opey is set to use (MODEL_NAME), DEFAULT_MODEL_SIZE when it is not set."""
    return (os.getenv("MODEL_NAME") or "").strip().strip("\"'") or DEFAULT_MODEL_SIZE


def resolve_model(model_name: str) -> str:
    """The model to use now for a model or size name, passing over any its provider no longer offers."""
    return model_factory.resolve(model_name)


def describe_model(model_name: Optional[str] = None) -> Dict[str, Any]:
    """Which model Opey uses for a name (MODEL_NAME by default), and why when it is not the one configured."""
    return model_factory.describe(model_name or configured_model_name())


def current_model(model_name: str, configure: Optional[Callable[[BaseChatModel], Runnable]] = None, **kwargs) -> Runnable:
    """A runnable that picks the model each time it runs, for chains built once when Opey starts.

    A model built at start-up would keep calling a retired model until Opey restarts; this one moves to the next
    model in the size's list as soon as the provider stops listing it. `configure` wraps the model, for example
    with .with_structured_output(...).
    """
    def pick() -> Runnable:
        model = get_model(model_name, **kwargs)
        return configure(model) if configure else model

    def run(value, config=None):
        return pick().invoke(value, config)

    async def run_async(value, config=None):
        return await pick().ainvoke(value, config)

    return RunnableLambda(run, afunc=run_async, name=f"current_model({model_name})")
