"""Opey moves off a model its provider has retired, to the next model of the same size, and says so."""
import pytest

from agent.utils import model_availability
from agent.utils.model_factory import ModelFactory, MODEL_CONFIGS, current_model, model_factory


ALL_CURRENT = frozenset(config.model_id for config in MODEL_CONFIGS.values())


@pytest.fixture
def factory(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_PROVIDER", "anthropic")
    yield ModelFactory()
    model_availability.use_fetcher(None)


def offering(model_ids):
    model_availability.use_fetcher(lambda provider, key: frozenset(model_ids))


def test_the_configured_model_is_used_while_the_provider_offers_it(factory):
    offering(ALL_CURRENT)
    description = factory.describe("claude-sonnet-5.5")
    assert description["model"] == "claude-sonnet-5.5"
    assert description["model_id"] == "claude-sonnet-5-5"
    assert description["fallback"] is False
    assert description["reason"] is None


def test_a_retired_model_is_replaced_by_the_next_of_its_size(factory, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")
    offering(ALL_CURRENT - {"claude-sonnet-5-5"})
    description = factory.describe("claude-sonnet-5.5")
    # The next model in the "medium" list
    assert description["model"] == "gpt-4o"
    assert description["fallback"] is True
    assert "anthropic no longer offers claude-sonnet-5-5" in description["reason"]


def test_a_size_moves_past_a_retired_model(factory):
    offering(ALL_CURRENT - {"claude-haiku-5-5"})
    assert factory.resolve("small") == "claude-haiku-4.5"


def test_nothing_is_ruled_out_when_the_list_cannot_be_had(factory):
    def failing(provider, key):
        raise ConnectionError("provider unreachable")

    model_availability.use_fetcher(failing)
    description = factory.describe("claude-sonnet-5.5")
    assert description["model"] == "claude-sonnet-5.5"
    assert description["models_checked"] is False
    assert "could not list anthropic's models" in description["models_not_checked_because"]


def test_ollama_is_not_a_fallback_unless_it_is_set_up(factory):
    # Sonnet 5.5 retired, no OpenAI key: the rest of the "medium" list is OpenAI and Ollama models.
    offering(ALL_CURRENT - {"claude-sonnet-5-5"})
    description = factory.describe("claude-sonnet-5.5")
    assert description["model"] is None
    assert "Ollama is not set up" in description["reason"]


def test_a_list_with_none_of_our_models_rules_nothing_out(factory):
    offering(frozenset({"some-other-model"}))
    assert factory.resolve("claude-sonnet-5.5") == "claude-sonnet-5.5"


def test_describe_never_raises(factory, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    description = factory.describe("medium")
    assert description["model"] is None
    assert description["fallback"] is False


def test_a_chain_built_at_start_up_picks_the_model_each_time(factory, monkeypatch):
    chosen = []
    monkeypatch.setattr(model_factory, "_create_model", lambda name, **kwargs: chosen.append(name) or _Echo())
    runnable = current_model("small")
    offering(ALL_CURRENT)
    runnable.invoke("hello")
    offering(ALL_CURRENT - {"claude-haiku-5-5"})
    runnable.invoke("hello")
    assert chosen == ["claude-haiku-5.5", "claude-haiku-4.5"]


class _Echo:
    def invoke(self, value, config=None):
        return value


def test_a_model_opey_does_not_know_is_replaced_by_the_default_size(factory):
    offering(ALL_CURRENT)
    description = factory.describe("claude-sonnet-4.5")
    # The first model of the default size, "medium"
    assert description["model"] == "claude-sonnet-5.5"
    assert description["fallback"] is True
    assert "claude-sonnet-4.5 is not a model Opey knows" in description["reason"]


def test_an_unset_model_name_means_the_default_size(monkeypatch):
    from agent.utils.model_factory import DEFAULT_MODEL_SIZE, configured_model_name
    monkeypatch.delenv("MODEL_NAME", raising=False)
    assert configured_model_name() == DEFAULT_MODEL_SIZE == "medium"
    monkeypatch.setenv("MODEL_NAME", '""')
    assert configured_model_name() == "medium"
