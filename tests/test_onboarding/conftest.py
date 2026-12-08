"""
Pytest configuration and fixtures for onboarding tests.

IMPORTANT: These tests use REAL API calls. Ensure credentials are configured.

Environment variables required for full test suite:
- GITHUB_TOKEN: For GitHub API tests
- DARTMOUTH_CHAT_API_KEY: For the bio tests that need the live Dartmouth Chat
  (the other bio tests also run on a local model; see `bio_service` below)
- HF_ORG_TOKEN: For Hugging Face organization tests (read-only calls)
- GOOGLE_CREDENTIALS_FILE: For Calendar tests (optional)

Tests will skip if required credentials are not available.
"""

import functools
import os
import tempfile
from pathlib import Path

import pytest

# Ensure scripts package is importable
import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))


@pytest.fixture
def github_token():
    """Get GitHub token from environment."""
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        pytest.skip("GITHUB_TOKEN not set - skipping GitHub API tests")
    return token


@pytest.fixture
def hf_org_token():
    """Get the Hugging Face organization token from environment."""
    token = os.environ.get("HF_ORG_TOKEN")
    if not token:
        pytest.skip("HF_ORG_TOKEN not set - skipping Hugging Face organization tests")
    return token


# Dartmouth Chat is down, so the tests that need the live service skip even
# with a key. They are not deleted and not changed. CDL_RUN_DARTMOUTH_TESTS=1
# runs them anyway, which is how to find out that the service is back; to end
# the skip, set DARTMOUTH_CHAT_SKIPPED to "". The text is the reason pytest
# prints. Tests that only need a working LLM (the `bio_service` fixture) run
# on the local model meanwhile, where one is being served.
DARTMOUTH_CHAT_SKIPPED = (
    "Dartmouth Chat is down until further notice (Jeremy, 2026-12-08); "
    "set CDL_RUN_DARTMOUTH_TESTS=1 to run this test"
)
RUN_DARTMOUTH_ENV = "CDL_RUN_DARTMOUTH_TESTS"


@pytest.fixture
def anthropic_api_key():
    """The Dartmouth Chat API key, skipping the suite when it is absent.

    Named for history: the bot's bio calls used to go to Anthropic and every
    one of them failed with "Your credit balance is too low to access the
    Anthropic API." They now go to Dartmouth's own service, which the lab
    already pays for.
    """
    if DARTMOUTH_CHAT_SKIPPED and not os.environ.get(RUN_DARTMOUTH_ENV, "").strip():
        pytest.skip(DARTMOUTH_CHAT_SKIPPED)
    key = os.environ.get("DARTMOUTH_CHAT_API_KEY")
    if not key:
        pytest.skip(
            "DARTMOUTH_CHAT_API_KEY not set - create one at chat.dartmouth.edu "
            "-> Settings -> Account -> API Keys and add it to cdl_bot/.env"
        )
    return key


@pytest.fixture
def google_credentials_file():
    """Get Google credentials file path from environment."""
    path = os.environ.get("GOOGLE_CREDENTIALS_FILE")
    if not path or not Path(path).exists():
        pytest.skip("GOOGLE_CREDENTIALS_FILE not set or file not found - skipping Calendar tests")
    return path


@pytest.fixture
def temp_dir():
    """Create a temporary directory for test outputs."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def sample_image(temp_dir):
    """Create a sample test image."""
    from PIL import Image

    # Create a simple test image
    img = Image.new("RGB", (400, 400), color=(100, 150, 200))
    img_path = temp_dir / "test_photo.png"
    img.save(img_path)
    return img_path


@pytest.fixture
def test_email():
    """Get test email address from environment or use default."""
    return os.environ.get("TEST_EMAIL", "contextualdynamicslab@gmail.com")


@pytest.fixture
def github_service(github_token):
    """Create a GitHubService instance for testing."""
    from cdl_bot.services.github_service import GitHubService
    return GitHubService(github_token, "ContextLab")


@pytest.fixture
def hf_service(hf_org_token):
    """Create a HuggingFaceService instance for testing."""
    from cdl_bot.services.huggingface_service import HuggingFaceService
    return HuggingFaceService(
        hf_org_token,
        os.environ.get("HF_ORG_NAME", "contextlab"),
        os.environ.get("HF_SHARED_GROUP", "lab-shared"),
        os.environ.get("HF_BACKUP_GROUP", "lab-backups"),
    )


@pytest.fixture
def image_service():
    """Create an ImageService instance for testing."""
    from cdl_bot.services.image_service import ImageService
    return ImageService()


def _dartmouth_tests_enabled() -> bool:
    """Whether the tests that need the live Dartmouth Chat are switched on."""
    return not DARTMOUTH_CHAT_SKIPPED or bool(
        os.environ.get(RUN_DARTMOUTH_ENV, "").strip()
    )


@functools.lru_cache(maxsize=None)
def local_model_skip_reason() -> str:
    """Why the local-model tests cannot run here, or "" when they can.

    One real request to the local server per session.
    """
    from cdl_bot.services import dartmouth_chat as dc

    if dc.local_model_available():
        return ""
    return (
        f"no local server at {dc.LOCAL_BASE_URL} serving {dc.LOCAL_MODEL} -- "
        f"start Ollama and run `ollama pull {dc.LOCAL_MODEL}`"
    )


@pytest.fixture
def local_model():
    """The local model's name, skipping where no local server serves it."""
    from cdl_bot.services import dartmouth_chat as dc

    reason = local_model_skip_reason()
    if reason:
        pytest.skip(reason)
    return dc.LOCAL_MODEL


@pytest.fixture
def bio_service():
    """A BioService backed by whichever LLM can answer here.

    The service is the one the bot builds: Dartmouth Chat first, then the
    local model. These tests need a working LLM, not Dartmouth specifically,
    so while Dartmouth Chat is down they run on the local model. They skip
    only when neither is available, and while the outage switch is on the
    reason starts with DARTMOUTH_CHAT_SKIPPED, which is what the guard step
    in .github/workflows/test-bot.yml allows (CI runners have no local model).
    """
    from cdl_bot.services.bio_service import BioService

    key = os.environ.get("DARTMOUTH_CHAT_API_KEY")
    dartmouth_usable = _dartmouth_tests_enabled() and bool(key)
    if not dartmouth_usable:
        no_local = local_model_skip_reason()
        if no_local:
            if not _dartmouth_tests_enabled():
                pytest.skip(f"{DARTMOUTH_CHAT_SKIPPED}; and {no_local}")
            pytest.skip(
                "DARTMOUTH_CHAT_API_KEY not set - create one at chat.dartmouth.edu "
                "-> Settings -> Account -> API Keys and add it to cdl_bot/.env; "
                f"and {no_local}"
            )
    return BioService(key)
