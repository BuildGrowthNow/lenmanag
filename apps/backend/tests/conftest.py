import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("CELERY_TASK_ALWAYS_EAGER", "1")

# Ensure the backend package root is importable when tests run from IDEs or CI.
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.append(str(BACKEND_ROOT))


def _llm_key_configured() -> bool:
    """True when the test session has an LLM key (repo-root .env or exported)."""
    from app.core.config import get_settings

    return bool(get_settings().gemini_api_key)


# Integration tests that drive the real generation pipeline (LLM-backed site
# code generation). They only run when an LLM key is configured for the test
# session — e.g. when pytest runs from the repository root, where Settings
# loads the root `.env`, or when the key is exported in the environment.
requires_live_llm = pytest.mark.skipif(
    not _llm_key_configured(),
    reason=(
        "integration test needs a configured LLM key: run from the repo root "
        "(where .env defines GEMINI_API_KEY) or export GEMINI_API_KEY"
    ),
)
