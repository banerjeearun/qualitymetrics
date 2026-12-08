"""Models, dates and caps in one place."""

import os

from agents import ModelSettings
from agents.extensions.models.litellm_model import LitellmModel

# The data was generated on 2026-12-07 and contains a few future-dated rows (up to 2026-12-10),
# so every metric is anchored to this fixed date instead of "today".
AS_OF_DATE = os.getenv("AS_OF_DATE", "2026-12-07")
DEFAULT_WINDOW_MONTHS = 12

SPEC_MODEL = os.getenv("SPEC_MODEL", "gemini-3.5-flash")
SQL_MODEL = os.getenv("SQL_MODEL", "gemini-3.5-flash")
SPEC_REASONING_EFFORT = os.getenv("SPEC_REASONING_EFFORT", "low")
SQL_REASONING_EFFORT = os.getenv("SQL_REASONING_EFFORT", "low")

# Provider goes in custom_llm_provider (not a "vertex_ai/" prefix) so Langfuse can price the model name.
VERTEX = {"custom_llm_provider": "vertex_ai", "vertex_location": "global", "timeout": 90, "num_retries": 2}

SPEC_MAX_TURNS = 10
SQL_MAX_RETRIES = 2  # guardrail fix-it retries after the first attempt


def model(name: str) -> LitellmModel:
    # api_key is unused: Vertex AI authenticates with gcloud ADC / the Cloud Run service account.
    return LitellmModel(model=name, api_key="unused")


def settings(**kw) -> ModelSettings:
    return ModelSettings(extra_args=VERTEX, **kw)
