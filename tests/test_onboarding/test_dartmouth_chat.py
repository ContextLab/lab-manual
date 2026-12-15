"""
Tests for the bot's Dartmouth Chat client and its local-model fallback.

No mocks. The outage tests make real connections: to a port nothing listens
on, and to a small HTTP server on this machine that answers the way
chat.dartmouth.edu does while it is down (a 302 to an outage page). The
local-model tests make real calls to the model on this machine and skip where
none is being served (CI runners have none).

The tests that need the LIVE Dartmouth service are in test_bio_service.py
(TestBioServiceInit), behind DARTMOUTH_CHAT_SKIPPED in conftest.py.
"""

from pathlib import Path
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

# Ensure scripts package is importable
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from cdl_bot.config import LLMConfig
from cdl_bot.services import dartmouth_chat as dc
from cdl_bot.services.bio_service import BioService, stated_pronouns

# A port nothing listens on: a real connection, really refused.
CLOSED_PORT = "http://127.0.0.1:9"


def _read_body(handler: BaseHTTPRequestHandler) -> None:
    """Take the request body off the socket before answering. Closing a
    connection with the body unread resets it, and the client then reports a
    broken connection instead of the status that was sent."""
    handler.rfile.read(int(handler.headers.get("Content-Length") or 0))


class _Redirect(BaseHTTPRequestHandler):
    """Answers every request the way the Dartmouth outage does."""

    def _redirect(self):
        _read_body(self)
        self.send_response(302)
        self.send_header("Location", "http://outage.example/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = _redirect
    do_POST = _redirect

    def log_message(self, *args):
        pass


class _ServerError(BaseHTTPRequestHandler):
    def do_POST(self):
        _read_body(self)
        body = b"Service Unavailable"
        self.send_response(503)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def outage_server():
    """A real local server that redirects every request to an outage page."""
    server = HTTPServer(("127.0.0.1", 0), _Redirect)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def failing_server():
    """A real local server that answers every POST with a 503."""
    server = HTTPServer(("127.0.0.1", 0), _ServerError)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


class TestConfiguration:
    """Settings and their defaults (no network)."""

    def test_local_defaults_match_the_website(self):
        """Unless overridden by CDL_LOCAL_LLM_URL / CDL_LOCAL_LLM_MODEL."""
        import os

        if not os.environ.get(dc.LOCAL_URL_VAR) and not dc._load_dotenv_value(dc.LOCAL_URL_VAR):
            assert dc.LOCAL_BASE_URL == "http://localhost:11434/v1"
        if not os.environ.get(dc.LOCAL_MODEL_VAR) and not dc._load_dotenv_value(dc.LOCAL_MODEL_VAR):
            assert dc.LOCAL_MODEL == "qwen3.8:27b"
        assert dc.LOCAL_URL_VAR == "CDL_LOCAL_LLM_URL"
        assert dc.LOCAL_MODEL_VAR == "CDL_LOCAL_LLM_MODEL"

    def test_missing_key_raises_with_instructions(self, monkeypatch):
        monkeypatch.setattr(dc, "get_api_key", lambda: None)
        with pytest.raises(dc.DartmouthChatError, match="Settings"):
            dc.chat("hello")

    def test_llm_config_needs_no_key(self, monkeypatch):
        """The bio step is built without a key; it then uses the local model."""
        monkeypatch.delenv("DARTMOUTH_CHAT_API_KEY", raising=False)
        monkeypatch.delenv("DARTMOUTH_CHAT_MODEL", raising=False)
        config = LLMConfig.from_env()
        assert config.api_key is None
        assert config.model == dc.DEFAULT_MODEL

    def test_llm_config_reads_the_key(self, monkeypatch):
        monkeypatch.setenv("DARTMOUTH_CHAT_API_KEY", "not-a-real-key")
        assert LLMConfig.from_env().api_key == "not-a-real-key"

    def test_no_llm_message_names_both_remedies(self):
        message = dc.no_llm_message()
        assert dc.API_KEY_VAR in message
        assert dc.LOCAL_BASE_URL in message
        assert dc.LOCAL_MODEL in message


class TestStripReasoning:
    """Pure text handling; no network."""

    def test_removes_a_think_block(self):
        assert dc.strip_reasoning(
            "<think>hmm, what to say</think>Alex studies memory."
        ) == "Alex studies memory."

    def test_unterminated_block_does_not_leak_the_monologue(self):
        assert dc.strip_reasoning("The bio.<think>still thinking") == "The bio."


class TestServiceDown:
    """What a caller is told when a service cannot answer. No model needed."""

    def test_a_redirect_is_reported_as_an_outage(self, monkeypatch, outage_server):
        """chat.dartmouth.edu answers an outage with a 302 to a status page.
        Followed, that is a 200 of HTML and an error about its 'shape'."""
        monkeypatch.setattr(dc, "BASE_URL", outage_server)
        with pytest.raises(dc.DartmouthChatError) as raised:
            dc.chat("hello", api_key="not-a-real-key")

        assert "redirected" in str(raised.value)
        assert "http://outage.example/" in str(raised.value)

    def test_listing_models_reports_a_redirect(self, monkeypatch, outage_server):
        monkeypatch.setattr(dc, "BASE_URL", outage_server)
        with pytest.raises(dc.DartmouthChatError, match="redirected"):
            dc.list_models(api_key="not-a-real-key", timeout=5)

    def test_listing_models_reports_an_unreachable_service(self, monkeypatch):
        monkeypatch.setattr(dc, "BASE_URL", CLOSED_PORT)
        with pytest.raises(dc.DartmouthChatError, match="Could not reach"):
            dc.list_models(api_key="not-a-real-key", timeout=5)

    def test_local_chat_says_which_server_it_could_not_reach(self, monkeypatch):
        monkeypatch.setattr(dc, "LOCAL_BASE_URL", CLOSED_PORT + "/v1")
        with pytest.raises(dc.DartmouthChatError, match="local model server"):
            dc.local_chat("hello", timeout=5)

    def test_local_model_is_not_available_on_a_closed_port(self, monkeypatch):
        monkeypatch.setattr(dc, "LOCAL_BASE_URL", CLOSED_PORT + "/v1")
        assert dc.local_model_available() is False

    def test_fallback_names_both_failures(self, monkeypatch):
        monkeypatch.setattr(dc, "BASE_URL", CLOSED_PORT)
        monkeypatch.setattr(dc, "LOCAL_BASE_URL", CLOSED_PORT + "/v1")
        with pytest.raises(dc.DartmouthChatError) as raised:
            dc.chat_with_local_fallback("hello", api_key="not-a-real-key")
        assert "Dartmouth Chat:" in str(raised.value)
        assert "local model:" in str(raised.value)

    def test_fallback_is_tried_after_a_redirect(self, monkeypatch, outage_server):
        monkeypatch.setattr(dc, "BASE_URL", outage_server)
        monkeypatch.setattr(dc, "LOCAL_BASE_URL", CLOSED_PORT + "/v1")
        with pytest.raises(dc.DartmouthChatError) as raised:
            dc.chat_with_local_fallback("hello", api_key="not-a-real-key")
        assert "redirected" in str(raised.value)
        assert "local model: Could not reach the local model server" in str(raised.value)

    def test_fallback_is_tried_after_a_server_error(self, monkeypatch, failing_server):
        monkeypatch.setattr(dc, "BASE_URL", failing_server)
        monkeypatch.setattr(dc, "LOCAL_BASE_URL", CLOSED_PORT + "/v1")
        with pytest.raises(dc.DartmouthChatError) as raised:
            dc.chat_with_local_fallback("hello", api_key="not-a-real-key")
        assert "returned 503" in str(raised.value)
        assert "local model:" in str(raised.value)

    def test_fallback_is_tried_when_no_key_is_configured(self, monkeypatch):
        monkeypatch.setattr(dc, "get_api_key", lambda: None)
        monkeypatch.setattr(dc, "LOCAL_BASE_URL", CLOSED_PORT + "/v1")
        with pytest.raises(dc.DartmouthChatError) as raised:
            dc.chat_with_local_fallback("hello")
        assert f"Dartmouth Chat: {dc.API_KEY_VAR} is not set" in str(raised.value)
        assert "local model:" in str(raised.value)

    def test_bio_service_reports_both_failures_without_raising(self, monkeypatch):
        """No key and no local model: a message for the admin, not a crash."""
        monkeypatch.setattr(dc, "get_api_key", lambda: None)
        monkeypatch.setattr(dc, "LOCAL_BASE_URL", CLOSED_PORT + "/v1")

        edited, error = BioService().edit_bio("I study memory.", "Jamie Rivera")

        assert edited == ""
        assert "Dartmouth Chat:" in error
        assert "local model:" in error

        suggestions, error = BioService().suggest_improvements("I study memory.", "Jamie Rivera")
        assert suggestions == ""
        assert "local model:" in error


class TestLocalModel:
    """Real calls to the model on this machine. Skipped where none runs."""

    def test_the_local_server_lists_the_model(self, local_model):
        assert dc.local_model_available() is True

    def test_a_one_word_reply_is_just_that_word(self, local_model):
        out = dc.local_chat("Reply with exactly one word: OK", max_tokens=50)
        assert out.strip().strip(".").upper() == "OK"

    def test_reasoning_does_not_leak_into_the_reply(self, local_model):
        out = dc.local_chat("What is 17 + 25? Answer with the number only.",
                            max_tokens=50)
        assert "<think>" not in out.lower()
        assert "42" in out

    def test_fallback_answers_when_dartmouth_is_unreachable(self, local_model, monkeypatch):
        monkeypatch.setattr(dc, "BASE_URL", CLOSED_PORT)
        out = dc.chat_with_local_fallback(
            "Reply with exactly one word: OK", max_tokens=50,
            api_key="not-a-real-key",
        )
        assert out.strip().strip(".").upper() == "OK"

    def test_fallback_answers_when_dartmouth_redirects(
        self, local_model, monkeypatch, outage_server
    ):
        monkeypatch.setattr(dc, "BASE_URL", outage_server)
        out = dc.chat_with_local_fallback(
            "Reply with exactly one word: OK", max_tokens=50,
            api_key="not-a-real-key",
        )
        assert out.strip().strip(".").upper() == "OK"

    def test_fallback_answers_when_no_key_is_configured(self, local_model, monkeypatch):
        monkeypatch.setattr(dc, "get_api_key", lambda: None)
        out = dc.chat_with_local_fallback(
            "Reply with exactly one word: OK", max_tokens=50
        )
        assert out.strip().strip(".").upper() == "OK"

    def test_the_log_says_the_local_model_wrote_the_text(
        self, local_model, monkeypatch, caplog
    ):
        monkeypatch.setattr(dc, "BASE_URL", CLOSED_PORT)
        with caplog.at_level("INFO", logger=dc.logger.name):
            dc.chat_with_local_fallback(
                "Reply with exactly one word: OK", max_tokens=50,
                api_key="not-a-real-key",
            )
        assert f"Text written by the local model {local_model}" in caplog.text
        assert "Dartmouth Chat is unavailable" in caplog.text

    def test_bio_service_edits_a_bio_without_dartmouth(self, local_model, monkeypatch):
        monkeypatch.setattr(dc, "BASE_URL", CLOSED_PORT)
        submitted = (
            "Jamie is a '29 from Austin, Texas. He studys memory and enjoys "
            "hiking. Call him at 555-123-4567."
        )
        out, error = BioService("not-a-real-key").edit_bio(submitted, "Jamie Rivera")
        assert error is None
        assert out != submitted, "the bio came back unedited"
        assert out.startswith("Jamie")
        assert "555-123-4567" not in out
        assert stated_pronouns(out) == {"he"}

    def test_bio_service_edits_a_bio_with_no_key(self, local_model, monkeypatch):
        """How the bot runs with DARTMOUTH_CHAT_API_KEY unset."""
        monkeypatch.setattr(dc, "get_api_key", lambda: None)
        out, error = BioService(LLMConfig().api_key).edit_bio(
            "I study neural networks and machine learning.", "Maria Garcia"
        )
        assert error is None
        assert "maria" in out.lower()
