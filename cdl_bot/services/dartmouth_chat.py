"""Client for Dartmouth's LLM service at chat.dartmouth.edu.

chat.dartmouth.edu runs Open WebUI. Bios are rewritten through it rather than
a paid third-party API, so onboarding costs the lab nothing and works for any
member with a Dartmouth account -- including Windows and Linux members, who
could not run the previous local mlx-lm path at all.

Endpoint choice is not arbitrary. Open WebUI publishes two surfaces, and on
this deployment only one of them is open to us:

    GET /api/models        -> 200
    GET /openai/v1/models  -> 403

So this uses Open WebUI's native /api/chat/completions rather than the
OpenAI-compatible /openai/v1 path, and takes no dependency on the `openai`
package. The request and response bodies are OpenAI-shaped regardless.

Get a key from chat.dartmouth.edu -> Settings -> Account -> API Keys, then put
it in the environment or a .env file as DARTMOUTH_CHAT_API_KEY.

When the service cannot answer, or no key is set, chat_with_local_fallback()
sends the same prompt to the same model on this machine (local_chat()). The
website repo's scripts/dartmouth_chat.py does the same, with the same
CDL_LOCAL_LLM_URL and CDL_LOCAL_LLM_MODEL settings.
"""
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

BASE_URL = os.environ.get("DARTMOUTH_CHAT_BASE_URL", "https://chat.dartmouth.edu")

# Confirmed present on the deployment. `list_models()` shows the other 42.
DEFAULT_MODEL = "qwen.qwen3.8-27b"

DEFAULT_TIMEOUT = 180

API_KEY_VAR = "DARTMOUTH_CHAT_API_KEY"


class DartmouthChatError(RuntimeError):
    """The service could not be reached, or refused the request."""


def _load_dotenv_value(name: str) -> Optional[str]:
    """Read `name` from a .env file next to the repo, without a dependency.

    python-dotenv is not part of this repo's build requirements, and pulling
    one in for a handful of KEY=value lines is not worth it. Searched in order:
    the repo root, then the user's ~/.cdl/.env.
    """
    candidates = [
        # cdl_bot/.env, then the repo root -- the same two places
        # cdl_bot/config.py already looks in.
        Path(__file__).resolve().parent.parent / ".env",
        Path(__file__).resolve().parent.parent.parent / ".env",
        Path.home() / ".cdl" / ".env",
    ]
    for path in candidates:
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key.strip() != name:
                continue
            value = value.strip()
            # Tolerate KEY="value" and KEY='value'.
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if value:
                return value
    return None


# The local stand-in for when the Dartmouth service is down: any
# OpenAI-compatible server on this machine. The defaults are Ollama's
# address and its name for the model DEFAULT_MODEL names above. Read from the
# environment, then from the same .env files as the API key, so the settings
# work whether or not cdl_bot.config has been imported yet.
LOCAL_URL_VAR = "CDL_LOCAL_LLM_URL"
LOCAL_MODEL_VAR = "CDL_LOCAL_LLM_MODEL"
LOCAL_BASE_URL = (
    os.environ.get(LOCAL_URL_VAR)
    or _load_dotenv_value(LOCAL_URL_VAR)
    or "http://localhost:11434/v1"
).rstrip("/")
LOCAL_MODEL = (
    os.environ.get(LOCAL_MODEL_VAR)
    or _load_dotenv_value(LOCAL_MODEL_VAR)
    or "qwen3.8:27b"
)
# Loading 17GB of weights into memory can take most of a minute on first use.
LOCAL_TIMEOUT = 600


def get_api_key() -> Optional[str]:
    """The API key from the environment, falling back to a .env file."""
    return os.environ.get(API_KEY_VAR) or _load_dotenv_value(API_KEY_VAR)


def is_configured() -> bool:
    return bool(get_api_key())


def _headers(api_key: str) -> dict:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def list_models(api_key: Optional[str] = None, timeout: int = 60) -> List[str]:
    """Every model id this account can reach, sorted."""
    api_key = api_key or get_api_key()
    if not api_key:
        raise DartmouthChatError(
            f"{API_KEY_VAR} is not set. Create a key at "
            f"{BASE_URL} -> Settings -> Account -> API Keys."
        )

    try:
        response = requests.get(
            f"{BASE_URL}/api/models", headers=_headers(api_key),
            timeout=timeout, allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise DartmouthChatError(f"Could not reach {BASE_URL}: {exc}") from exc
    if response.is_redirect:
        raise DartmouthChatError(
            f"{BASE_URL} redirected the request to "
            f"{response.headers.get('Location', 'an unnamed page')} "
            f"({response.status_code}) -- the service is probably down"
        )
    if response.status_code != 200:
        raise DartmouthChatError(
            f"GET /api/models returned {response.status_code}: {response.text[:200]}"
        )
    try:
        return sorted(m.get("id", "") for m in response.json().get("data", []))
    except ValueError as exc:
        raise DartmouthChatError(
            f"Unexpected response shape: {response.text[:300]}"
        ) from exc


def strip_reasoning(text: str) -> str:
    """Remove an inline chain of thought, if a model emits one.

    qwen3.5-122b keeps its scratchpad out of `content` entirely -- see the
    note on `reasoning` in chat() -- but other models on this deployment wrap
    it in <think>...</think> inline. Left in, that monologue would be written
    into people.xlsx as somebody's bio.
    """
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    # An unterminated block means the model was cut off mid-thought; keep
    # whatever preceded the opening tag rather than returning the monologue.
    if "<think>" in text.lower():
        text = re.split(r"<think>", text, flags=re.IGNORECASE)[0]
    return text.strip()


def chat(
    prompt: str,
    model: str = DEFAULT_MODEL,
    system: Optional[str] = None,
    max_tokens: int = 300,
    temperature: float = 0.7,
    timeout: int = DEFAULT_TIMEOUT,
    api_key: Optional[str] = None,
    reasoning: bool = False,
) -> str:
    """Send one prompt and return the assistant's reply as text.

    `reasoning=False` matters more than it looks. qwen3.5-122b is a reasoning
    model: it writes its chain of thought into a separate `reasoning_content`
    field and leaves `content` null until it is finished thinking. Asked for a
    one-sentence bio it will happily spend the entire token budget deliberating
    -- measured here at 2000 tokens and 6883 characters of reasoning, still
    returning `finish_reason: "length"` and a null `content`. Turning thinking
    off answers the same prompt in about 20 tokens and 2 seconds.

    Two switches were tested against the live service. `reasoning_effort:
    "none"` and `chat_template_kwargs: {"enable_thinking": false}` each work;
    `reasoning_effort: "low"` and `think: false` are ignored and still burn the
    budget. Both working switches are sent, since the first is the OpenAI
    spelling and the second is Qwen's, and whichever model this points at
    later will recognise one of them.

    Raises DartmouthChatError rather than returning a sentinel, so a caller
    that wants to fall back has to say so explicitly.
    """
    api_key = api_key or get_api_key()
    if not api_key:
        raise DartmouthChatError(
            f"{API_KEY_VAR} is not set. Create a key at "
            f"{BASE_URL} -> Settings -> Account -> API Keys, then export it or "
            f"add it to a .env file in the repo root."
        )

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    if not reasoning:
        payload["reasoning_effort"] = "none"
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    return _complete(
        f"{BASE_URL}/api/chat/completions", _headers(api_key), payload,
        timeout, BASE_URL, model,
    )


def _complete(
    url: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    timeout: int,
    where: str,
    model: str,
) -> str:
    """POST one chat-completions request and return the reply text.

    Shared by the Dartmouth service and the local model: both speak the
    OpenAI chat-completions shape, and both can fail the same ways.
    """
    try:
        # A service that is down may answer with a redirect to an outage
        # page. Followed, that is a 200 full of HTML; refused, it is a 302
        # that says where it points, which is the more useful error.
        response = requests.post(
            url, headers=headers, data=json.dumps(payload), timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise DartmouthChatError(f"Could not reach {where}: {exc}") from exc

    if response.is_redirect:
        raise DartmouthChatError(
            f"{where} redirected the request to "
            f"{response.headers.get('Location', 'an unnamed page')} "
            f"({response.status_code}) -- the service is probably down"
        )

    if response.status_code != 200:
        raise DartmouthChatError(
            f"chat/completions returned {response.status_code}: "
            f"{response.text[:300]}"
        )

    try:
        body = response.json()
        choice = body["choices"][0]
        content = choice["message"].get("content")
    except (ValueError, KeyError, IndexError) as exc:
        raise DartmouthChatError(
            f"Unexpected response shape: {response.text[:300]}"
        ) from exc

    finish_reason = choice.get("finish_reason")
    text = strip_reasoning(content or "")

    if not text:
        # `content` comes back null when a reasoning model runs out of budget
        # mid-thought. Returning "" here would quietly write an empty bio into
        # people.xlsx, so this is an error rather than a silent blank.
        message = choice["message"]
        reasoning_chars = len(
            message.get("reasoning_content") or message.get("reasoning") or ""
        )
        detail = f"finish_reason={finish_reason!r}"
        if reasoning_chars:
            detail += (
                f", {reasoning_chars} characters of reasoning and no answer"
                " -- raise max_tokens or keep reasoning off"
            )
        raise DartmouthChatError(f"{model} returned no content ({detail})")

    return text


def local_chat(
    prompt: str,
    model: Optional[str] = None,
    system: Optional[str] = None,
    max_tokens: int = 300,
    temperature: float = 0.7,
    timeout: int = LOCAL_TIMEOUT,
) -> str:
    """Send one prompt to a model running on this machine.

    The stand-in for chat() while chat.dartmouth.edu is down. It talks to an
    OpenAI-compatible server on localhost -- Ollama by default, serving the
    same Qwen 3.8 27B the Dartmouth service runs -- and needs no API key.
    Point it elsewhere with CDL_LOCAL_LLM_URL and CDL_LOCAL_LLM_MODEL (LM
    Studio: http://localhost:1234/v1 and qwen/qwen3.8-27b).

    Reasoning is switched off with `reasoning_effort: "none"`, which Ollama
    honours for Qwen. Left on, the model spends the token budget thinking.
    """
    model = model or LOCAL_MODEL
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
        "reasoning_effort": "none",
    }
    return _complete(
        f"{LOCAL_BASE_URL}/chat/completions",
        {"Content-Type": "application/json"},
        payload, timeout, f"the local model server at {LOCAL_BASE_URL}", model,
    )


def local_model_available(timeout: int = 5) -> bool:
    """Whether the local server answers and lists LOCAL_MODEL."""
    try:
        response = requests.get(f"{LOCAL_BASE_URL}/models", timeout=timeout)
        ids = [m.get("id") for m in response.json().get("data", [])]
    except (requests.RequestException, ValueError, AttributeError):
        return False
    return LOCAL_MODEL in ids


def no_llm_message() -> str:
    """What to tell the admin when neither service can edit a bio."""
    return (
        f"{API_KEY_VAR} is not set and no local server at {LOCAL_BASE_URL} is "
        f"serving {LOCAL_MODEL}, so bios are left as submitted. Add a key from "
        f"{BASE_URL} -> Settings -> Account -> API Keys to cdl_bot/.env, or "
        f"start Ollama and run `ollama pull {LOCAL_MODEL}`."
    )


def chat_with_local_fallback(prompt: str, **kwargs: Any) -> str:
    """chat(), then local_chat() if the Dartmouth service cannot answer.

    The bio service calls this, so a bio is still edited by the same model
    when chat.dartmouth.edu is down or no key is configured. `model`,
    `api_key` and `reasoning` apply to the Dartmouth call only.

    Any DartmouthChatError from chat() leads to the local model: no key, a
    connection error or timeout, a redirect to the outage page, a 5xx, and
    also a 4xx or an empty reply. That is the website's rule
    (scripts/dartmouth_chat.py in contextlab.github.io), kept so the two
    behave alike. The Dartmouth failure is logged as a warning either way,
    so a rejected key is still visible. Raises DartmouthChatError naming both
    failures if neither can answer.

    Logs which model wrote the text that is returned.
    """
    try:
        text = chat(prompt, **kwargs)
    except DartmouthChatError as remote_error:
        logger.warning(
            "Dartmouth Chat is unavailable (%s); trying the local model %s at %s",
            remote_error, LOCAL_MODEL, LOCAL_BASE_URL,
        )
        local_kwargs = {
            key: value for key, value in kwargs.items()
            if key in ("system", "max_tokens", "temperature")
        }
        try:
            text = local_chat(prompt, **local_kwargs)
        except DartmouthChatError as local_error:
            raise DartmouthChatError(
                f"Dartmouth Chat: {remote_error}; local model: {local_error}"
            ) from local_error
        logger.info(
            "Text written by the local model %s at %s", LOCAL_MODEL, LOCAL_BASE_URL
        )
        return text
    logger.info(
        "Text written by %s on Dartmouth Chat (%s)",
        kwargs.get("model", DEFAULT_MODEL), BASE_URL,
    )
    return text


def main():
    """`python dartmouth_chat.py [--local] [prompt]` -- a quick manual check."""
    import sys

    local = len(sys.argv) > 1 and sys.argv[1] == "--local"
    if local:
        prompt = " ".join(sys.argv[2:]) or "Say hello in exactly four words."
        print(local_chat(prompt, max_tokens=100))
        return

    if not is_configured():
        print(f"{API_KEY_VAR} is not set.")
        raise SystemExit(1)

    if len(sys.argv) > 1 and sys.argv[1] == "--models":
        for model in list_models():
            print(model)
        return

    prompt = " ".join(sys.argv[1:]) or "Say hello in exactly four words."
    print(chat(prompt, max_tokens=100))


if __name__ == "__main__":
    main()
