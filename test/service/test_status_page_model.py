"""The status page's LLM row says which model is used, or why none can be."""
from service import status_probes


def _page(llm: dict) -> str:
    return status_probes.render_status_html({"overall": "degraded", "components": {"llm": llm}})


def test_the_row_says_why_no_model_can_be_used():
    page = _page({"up": False, "detail": "the API key works", "model": None,
                  "configured_model": "claude-sonnet-4.5", "model_fallback": False,
                  "model_detail": "No model can be used for 'claude-sonnet-4.5': claude-sonnet-4.5 is not a model Opey knows"})
    assert "No model can be used for &#x27;claude-sonnet-4.5&#x27;: claude-sonnet-4.5 is not a model Opey knows · the API key works" in page


def test_the_row_names_the_model_in_use():
    page = _page({"up": True, "detail": "the API key works", "model": "claude-sonnet-5-5",
                  "configured_model": "claude-sonnet-5.5", "model_fallback": False})
    assert "the API key works · model: claude-sonnet-5-5" in page
