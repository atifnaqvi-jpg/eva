"""Anthropic's Messages API client (CONV-11 extension, 2026-12-25).

Anthropic does not speak the OpenAI chat-completions wire format: authentication
is an ``x-api-key`` header rather than a bearer token, the system prompt is a
top-level field rather than a message, and the stream is a sequence of typed
events rather than one delta shape. Rather than forcing it through
``OpenAiCompatibleProvider``, this adapter implements the same ``LlmProvider``
protocol with those differences handled here.

Same two properties as the OpenAI-compatible client: streaming is the primitive,
and a failed completion becomes the turn loop's normal degradation path instead
of an exception that escapes the SSE stream.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx

from app.conversation.llm import ChatMessage, Completion, CompletionChunk

logger = logging.getLogger(__name__)

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_BASE_URL = "https://api.anthropic.com"

CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 60.0


def _url(base_url: str, path: str) -> str:
    """Join ``path`` onto a base that may or may not already end in ``/v1``.

    A custom Anthropic-compatible endpoint is often written both ways
    (``https://api.anthropic.com`` and ``https://api.anthropic.com/v1``); this
    accepts either without doubling the version segment.
    """
    base = base_url.rstrip("/")
    if base.endswith("/v1"):
        return base + path
    return base + "/v1" + path


def _split_messages(messages: list[ChatMessage]) -> tuple[str | None, list[dict]]:
    """Anthropic takes the system prompt as a top-level field and the rest as turns.

    Consecutive same-role turns are merged: the API expects alternation, and a
    bounded history window can start or end on a repeated role.
    """
    system_parts: list[str] = []
    turns: list[dict] = []
    for message in messages:
        if message.role == "system":
            if message.content:
                system_parts.append(message.content)
            continue
        role = "assistant" if message.role == "assistant" else "user"
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] += "\n\n" + message.content
        else:
            turns.append({"role": role, "content": message.content})
    return ("\n\n".join(system_parts) if system_parts else None, turns)


def _payload(
    messages: list[ChatMessage], *, model: str, max_tokens: int, stream: bool
) -> dict:
    system, turns = _split_messages(messages)
    body = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": turns,
        # Same product decision as the OpenAI-compatible client: answers come from
        # retrieved passages, so a high temperature can only add invention.
        "temperature": 0.2,
        "stream": stream,
    }
    if system:
        body["system"] = system
    return body


def parse_event(line: str) -> tuple[str, object] | None:
    """One Anthropic SSE line -> (kind, payload), or None.

    Kinds: ``delta`` (text), ``usage`` ((input, output)), ``error`` (message),
    ``done`` (terminator). The ``event:`` lines are skipped: every frame carries
    its own ``type`` so the payload is the only thing needed.
    """
    if not line or not line.startswith("data:"):
        return None
    data = line[len("data:"):].strip()
    if not data:
        return None
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError:
        logger.debug("unparseable Anthropic SSE frame: %r", data[:120])
        return None
    if not isinstance(parsed, dict):
        return None
    kind = parsed.get("type")
    if kind == "content_block_delta":
        delta = parsed.get("delta") or {}
        if delta.get("type") == "text_delta":
            return ("delta", delta.get("text") or "")
        return None
    if kind == "message_start":
        usage = (parsed.get("message") or {}).get("usage") or {}
        return ("usage", (usage.get("input_tokens"), usage.get("output_tokens")))
    if kind == "message_delta":
        usage = parsed.get("usage") or {}
        return ("usage", (None, usage.get("output_tokens")))
    if kind == "error":
        error = parsed.get("error") or {}
        message = error.get("message") if isinstance(error, dict) else str(error)
        return ("error", message or "provider_error")
    if kind == "message_stop":
        return ("done", None)
    return None


@dataclass
class AnthropicProvider:
    """One Anthropic Messages API endpoint. Stateless apart from its HTTP client."""

    api_key: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL
    key: str = "anthropic"
    model_prefix: str = "anthropic/"
    transport: httpx.AsyncBaseTransport | None = None
    connect_timeout: float = CONNECT_TIMEOUT
    read_timeout: float = READ_TIMEOUT
    _client: httpx.AsyncClient | None = field(default=None, repr=False, compare=False)

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

    def _client_(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.read_timeout, connect=self.connect_timeout),
                transport=self.transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _bare(self, model: str) -> str:
        if self.model_prefix and model.startswith(self.model_prefix):
            return model[len(self.model_prefix):]
        return model

    def stream(
        self, messages: list[ChatMessage], *, model: str, max_tokens: int = 1024
    ) -> AsyncIterator[CompletionChunk]:
        return self._stream(messages, model=model, max_tokens=max_tokens)

    async def _stream(
        self, messages: list[ChatMessage], *, model: str, max_tokens: int = 1024
    ) -> AsyncIterator[CompletionChunk]:
        client = self._client_()
        body = _payload(
            messages,
            model=self._bare(model),
            max_tokens=max_tokens,
            stream=True,
        )
        prompt_tokens: int | None = None
        completion_tokens: int | None = None
        async with client.stream(
            "POST", _url(self.base_url, "/messages"), json=body, headers=self._headers()
        ) as response:
            if response.status_code >= 400:
                detail = (await response.aread()).decode(errors="replace")[:300]
                raise RuntimeError(
                    f"{self.key} returned {response.status_code}: {detail}"
                )
            async for line in response.aiter_lines():
                event = parse_event(line)
                if event is None:
                    continue
                kind, payload = event
                if kind == "done":
                    break
                if kind == "error":
                    raise RuntimeError(f"{self.key}: {payload}")
                if kind == "usage":
                    in_tokens, out_tokens = payload  # type: ignore[misc]
                    if in_tokens is not None:
                        prompt_tokens = int(in_tokens)
                    if out_tokens is not None:
                        completion_tokens = int(out_tokens)
                    continue
                yield CompletionChunk(text=str(payload))
        if prompt_tokens is not None or completion_tokens is not None:
            # Carried on a trailing empty-text chunk: a stream has no return value.
            yield CompletionChunk(
                text="", prompt_tokens=prompt_tokens, completion_tokens=completion_tokens
            )

    def complete(
        self, messages: list[ChatMessage], *, model: str, max_tokens: int = 1024
    ) -> Completion:
        body = _payload(
            messages, model=self._bare(model), max_tokens=max_tokens, stream=False
        )
        try:
            with httpx.Client(
                timeout=httpx.Timeout(self.read_timeout, connect=self.connect_timeout),
                transport=self.transport,
            ) as client:
                response = client.post(
                    _url(self.base_url, "/messages"),
                    json=body,
                    headers=self._headers(),
                )
        except httpx.HTTPError as exc:
            return Completion(error=f"{self.key}: {exc}", model=model)
        if response.status_code >= 400:
            return Completion(
                error=f"{self.key}: HTTP {response.status_code}", model=model
            )
        try:
            parsed = response.json()
        except ValueError:
            return Completion(error=f"{self.key}: invalid JSON", model=model)
        if parsed.get("type") == "error":
            error = parsed.get("error") or {}
            return Completion(
                error=f"{self.key}: {error.get('message') or 'provider_error'}",
                model=model,
            )
        blocks = parsed.get("content") or []
        text = "".join(
            block.get("text") or ""
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        )
        usage = parsed.get("usage") or {}
        return Completion(
            text=text,
            model=parsed.get("model") or model,
            prompt_tokens=usage.get("input_tokens"),
            completion_tokens=usage.get("output_tokens"),
        )
