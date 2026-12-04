"""Pluggable LLM clients.

The default is ``OfflineLLM``: deterministic, no network, and it *reports itself as
unavailable* so LLM-backed agents fail fast and the engine falls back to deterministic
agents. Set ``ANTHROPIC_API_KEY`` or ``OPENAI_API_KEY`` (and optionally ``LLM_MODEL``)
to enable a live model.
"""
from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from typing import Any

from .orchestrator.models import LLMUnavailable, TransientError


@dataclass
class LLMResponse:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0


class LLMClient:
    name = "base"
    available = False

    def __init__(self) -> None:
        self.calls = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self._lock = threading.Lock()

    def complete(self, system: str, prompt: str, *, max_tokens: int = 4000) -> LLMResponse:
        raise NotImplementedError

    def _account(self, r: LLMResponse) -> LLMResponse:
        with self._lock:
            self.calls += 1
            self.tokens_in += r.tokens_in
            self.tokens_out += r.tokens_out
        return r

    def complete_json(self, system: str, prompt: str, *, max_tokens: int = 4000) -> dict[str, Any]:
        """Ask for JSON and parse defensively (models sometimes wrap it in fences)."""
        r = self.complete(system + "\nRespond with a single JSON object and nothing else.", prompt,
                          max_tokens=max_tokens)
        text = r.text.strip()
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise TransientError("LLM did not return JSON")
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError as e:
            raise TransientError(f"LLM returned malformed JSON: {e}") from e


class OfflineLLM(LLMClient):
    name = "offline"
    available = False

    def complete(self, system: str, prompt: str, *, max_tokens: int = 4000) -> LLMResponse:
        raise LLMUnavailable("no LLM configured (offline mode); using deterministic fallback")


class _HTTPClient(LLMClient):
    available = True

    def _post(self, url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
        import httpx  # local import keeps offline mode dependency-free

        try:
            resp = httpx.post(url, headers=headers, json=body, timeout=120)
        except httpx.HTTPError as e:
            raise TransientError(f"LLM transport error: {e}") from e
        if resp.status_code in (429, 500, 502, 503, 529):
            raise TransientError(f"LLM HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise LLMUnavailable(f"LLM HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.json()


class AnthropicLLM(_HTTPClient):
    name = "anthropic"

    def __init__(self, api_key: str, model: str | None = None):
        super().__init__()
        self.api_key = api_key
        self.model = model or os.getenv("LLM_MODEL", "claude-sonnet-5-5")
        self.name = f"anthropic:{self.model}"

    def complete(self, system: str, prompt: str, *, max_tokens: int = 4000) -> LLMResponse:
        data = self._post("https://api.anthropic.com/v1/messages",
                          {"x-api-key": self.api_key, "anthropic-version": "2023-06-01",
                           "content-type": "application/json"},
                          {"model": self.model, "max_tokens": max_tokens, "temperature": 0,
                           "system": system, "messages": [{"role": "user", "content": prompt}]})
        text = "".join(b.get("text", "") for b in data.get("content", []))
        u = data.get("usage", {})
        return self._account(LLMResponse(text, u.get("input_tokens", 0), u.get("output_tokens", 0)))


class OpenAILLM(_HTTPClient):
    name = "openai"

    def __init__(self, api_key: str, model: str | None = None, base_url: str | None = None):
        super().__init__()
        self.api_key = api_key
        self.model = model or os.getenv("LLM_MODEL", "gpt-4o")
        self.base_url = (base_url or os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")).rstrip("/")
        self.name = f"openai:{self.model}"

    def complete(self, system: str, prompt: str, *, max_tokens: int = 4000) -> LLMResponse:
        data = self._post(f"{self.base_url}/chat/completions",
                          {"authorization": f"Bearer {self.api_key}", "content-type": "application/json"},
                          {"model": self.model, "max_tokens": max_tokens, "temperature": 0,
                           "messages": [{"role": "system", "content": system},
                                        {"role": "user", "content": prompt}]})
        text = data["choices"][0]["message"]["content"]
        u = data.get("usage", {})
        return self._account(LLMResponse(text, u.get("prompt_tokens", 0), u.get("completion_tokens", 0)))


def llm_from_env(mode: str = "auto") -> LLMClient:
    if mode == "offline":
        return OfflineLLM()
    if os.getenv("ANTHROPIC_API_KEY") and mode in ("auto", "anthropic"):
        return AnthropicLLM(os.environ["ANTHROPIC_API_KEY"])
    if os.getenv("OPENAI_API_KEY") and mode in ("auto", "openai"):
        return OpenAILLM(os.environ["OPENAI_API_KEY"])
    return OfflineLLM()
