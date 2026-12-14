"""Shared LLM client (resume-extractor, matcher, jd-parser) with a disk cache, so re-runs do not pay twice.

Works with any server that speaks the OpenAI chat-completions format. Pick one with env vars:

  Local open model (Ollama, free, nothing leaves your laptop):
      OPENAI_BASE_URL=http://localhost:11434/v1  OPENAI_API_KEY=ollama  OPENAI_MODEL=<model you pulled>
  Hosted open model (Together, Groq, Fireworks, OpenRouter, ...):
      OPENAI_BASE_URL=<provider's OpenAI-compatible URL>  OPENAI_API_KEY=<provider token>  OPENAI_MODEL=<model name>
  Open model on Google Cloud (Vertex AI Model Garden, "MaaS"):
      OPENAI_BASE_URL=https://aiplatform.googleapis.com/v1/projects/<PROJECT_ID>/locations/<MODEL_REGION>/endpoints/openapi
      OPENAI_MODEL=<model id from the model card, e.g. an openai/gpt-oss-... or qwen/... id>
      (no API key: the token comes from `gcloud auth application-default login`, refreshed automatically)
  OpenAI itself:
      OPENAI_API_KEY=<key>  OPENAI_MODEL=<model name>     (no base URL needed)

The openai package reads OPENAI_BASE_URL and OPENAI_API_KEY by itself.
JSON mode (response_format) is OFF by default: with gpt-oss on Vertex it made the model loop on
"jsoncjsonc..." until the token limit. The prompt asks for JSON and parse_json() extracts it.
Set LLM_JSON_MODE=1 to turn it on for models that handle it well.
LLM_MAX_TOKENS (default 8192) caps the answer length; reasoning models spend part of it thinking.
Set LLM_REASONING_EFFORT=low to make reasoning models (gpt-oss) think less and answer faster,
if your server supports the parameter. NOT recommended for the matcher: on our 54 hand-labeled
judgments, low effort over-claimed 11% of the time vs 2% at the default effort.

Settings can live in a .env file at the repo root (KEY=VALUE lines, never committed). Variables
already set in the terminal win over the file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

def _load_dotenv() -> None:
    env = Path(__file__).resolve().parents[1] / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()

# Cache lives in the folder you run from (e.g. src/resume-extractor/.cache) unless LLM_CACHE_DIR is set.
CACHE_DIR = Path(os.environ.get("LLM_CACHE_DIR", Path.cwd() / ".cache"))


def parse_json(text: str) -> dict:
    """Accept plain JSON, or JSON wrapped in ```json fences / extra words (smaller open models do this).
    Reasoning models (e.g. Qwen3) may put a <think>...</think> block first; drop it."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            raise
        return json.loads(match.group())


def _vertex_token() -> str:
    """Google Cloud access token (valid ~1 hour) from your gcloud login. Needs `pip install google-auth`."""
    import google.auth
    import google.auth.transport.requests

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token


def _create_with_backoff(client, attempts: int = 6, telemetry: dict | None = None, **kwargs):
    """Vertex MaaS answers 429 'too many concurrent requests' when several calls run at once, and
    sometimes hangs. Wait and retry (5, 10, 20, 40, 60 s) instead of crashing the whole batch."""
    from openai import APIConnectionError, APITimeoutError, InternalServerError, RateLimitError
    for attempt in range(attempts):
        try:
            if telemetry is not None:
                telemetry["retries"] = attempt
            return client.chat.completions.create(**kwargs)
        except (RateLimitError, APITimeoutError, APIConnectionError, InternalServerError) as e:
            if attempt == attempts - 1:
                raise
            wait = min(60, 5 * 2 ** attempt)
            what = {RateLimitError: "rate limited (429)", APITimeoutError: "no answer before LLM_TIMEOUT"}.get(type(e), type(e).__name__)
            print(f"{what}, retry {attempt + 1}/{attempts - 1} in {wait} s ...", flush=True)
            time.sleep(wait)


def chat_client(*, timeout: float):
    """Build the configured client. Callers control retries and whether a response is cached."""
    from openai import OpenAI

    if "aiplatform.googleapis.com" in os.environ.get("OPENAI_BASE_URL", ""):
        return OpenAI(api_key=_vertex_token(), timeout=timeout, max_retries=0)
    return OpenAI(timeout=timeout, max_retries=0)


def call_json(messages: list[dict], model: str, *, telemetry: dict | None = None) -> dict:
    base_url = os.environ.get("OPENAI_BASE_URL", "")
    # Settings that change the answer are part of the cache key (so effort=low and effort=medium
    # answers are not mixed up).
    settings = [os.environ.get("LLM_REASONING_EFFORT", ""), os.environ.get("LLM_JSON_MODE", "0")]
    key_parts = [base_url, model, messages] + ([settings] if any(x not in ("", "0") for x in settings) else [])
    key = hashlib.sha256(json.dumps(key_parts, sort_keys=True).encode()).hexdigest()[:16]
    cached = CACHE_DIR / f"{key}.json"
    if cached.exists():
        if telemetry is not None:
            telemetry.update(cache_hit=True, retries=0, request_seconds=0.0,
                             prompt_tokens=None, completion_tokens=None)
        return json.loads(cached.read_text(encoding="utf-8"))

    print(f"calling {model} ... (usually a few seconds; later runs use the cache)", flush=True)
    if "aiplatform.googleapis.com" in base_url:
        print("  getting a Google access token (gcloud application-default credentials) ...", flush=True)
    # max_retries=0: the OpenAI library would otherwise retry silently; we retry ourselves and say so.
    timeout = float(os.environ.get("LLM_TIMEOUT", "60"))
    client = chat_client(timeout=timeout)
    extra = {"response_format": {"type": "json_object"}} if os.environ.get("LLM_JSON_MODE", "0") == "1" else {}
    if os.environ.get("LLM_REASONING_EFFORT"):
        extra["reasoning_effort"] = os.environ["LLM_REASONING_EFFORT"]
    start = time.time()
    max_tokens = int(os.environ.get("LLM_MAX_TOKENS", "8192"))
    http_retries = 0
    for empty_retry in range(3):
        attempt_telemetry: dict = {}
        try:
            resp = _create_with_backoff(client, telemetry=attempt_telemetry, model=model,
                                        messages=messages, temperature=0, max_tokens=max_tokens, **extra)
        finally:
            http_retries += attempt_telemetry.get("retries", 0)
            if telemetry is not None:
                telemetry.update(retries=http_retries + empty_retry,
                                 empty_response_retries=empty_retry)
        if (resp.choices[0].message.content or "").strip() or resp.choices[0].finish_reason == "length":
            break
        if empty_retry == 2:
            raise RuntimeError("Model returned empty content after 3 successful HTTP responses")
        print(f"Model returned empty content, retry {empty_retry + 1}/2 in 5 s ...", flush=True)
        time.sleep(5)
    usage = getattr(resp, "usage", None)
    if telemetry is not None:
        telemetry.update(cache_hit=False, request_seconds=round(time.time() - start, 3),
                         prompt_tokens=getattr(usage, "prompt_tokens", None),
                         completion_tokens=getattr(usage, "completion_tokens", None),
                         finish_reason=resp.choices[0].finish_reason)
    print(f"LLM answered in {time.time() - start:.0f} s"
          + (f", {usage.prompt_tokens} prompt + {usage.completion_tokens} output tokens" if usage else ""), flush=True)
    choice = resp.choices[0]
    content = choice.message.content or ""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    raw_path = CACHE_DIR / "last_raw_response.txt"
    raw_path.write_text(content, encoding="utf-8")
    if choice.finish_reason == "length":
        raise RuntimeError(f"The model hit the {max_tokens}-token limit before finishing its JSON. "
                           f"Raise LLM_MAX_TOKENS (e.g. 16000) or set LLM_REASONING_EFFORT=low. "
                           f"Partial answer saved to {raw_path}")
    try:
        data = parse_json(content)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"The model's answer is not valid JSON ({e}). Raw answer saved to {raw_path}") from e
    cached.write_text(json.dumps(data, indent=2))
    return data
