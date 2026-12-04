"""Ollama HTTP inference adapter.

This module implements the existing InferenceAdapter contract. It talks only
to Ollama's /api/chat endpoint; it does not execute tools or authorize actions.
Model output remains untrusted data for the caller to validate.
"""
from __future__ import annotations

import json
import math
import time
from http.client import HTTPException\nfrom urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from trackA.models.runtime import InferenceAdapter, InferenceRequest, InferenceResult, ModelBinding

_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_DEFAULT_TIMEOUT_SECONDS = 120.0
_MAX_TIMEOUT_SECONDS = 600.0


class _NoRedirectHandler(HTTPRedirectHandler):
    """Do not forward prompts to a different host through an HTTP redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class OllamaAdapter(InferenceAdapter):
    """Call a locally or explicitly hosted Ollama server through /api/chat.

    Required binding.connection fields:
      - model: Ollama model tag

    Optional fields:
      - base_url: server origin; defaults to http://127.0.0.1:11434
      - timeout_s: request timeout; defaults to 120 and is capped at 600

    The adapter never copies connection settings into InferenceResult.raw.
    """

    backend = "ollama"

    def infer(self, request: InferenceRequest, *, binding: ModelBinding) -> InferenceResult:
        connection = binding.connection
        model = connection.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("ModelBinding.connection['model'] must be a non-empty string")

        base_url = connection.get("base_url", "http://127.0.0.1:11434")
        if not isinstance(base_url, str):
            raise ValueError("ModelBinding.connection['base_url'] must be a URL string")
        try:
            parsed_url = urlsplit(base_url)
            # Accessing .port validates malformed port values.
            _ = parsed_url.port
        except ValueError as exc:
            raise ValueError("Ollama base_url is invalid") from exc
        if (
            parsed_url.scheme not in {"http", "https"}
            or not parsed_url.hostname
            or parsed_url.username is not None
            or parsed_url.password is not None
            or parsed_url.path not in {"", "/"}
            or parsed_url.query
            or parsed_url.fragment
        ):
            raise ValueError(
                "Ollama base_url must be an HTTP(S) origin without credentials, path, query or fragment"
            )
        endpoint = base_url.rstrip("/") + "/api/chat"

        timeout = connection.get("timeout_s", _DEFAULT_TIMEOUT_SECONDS)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
            or timeout > _MAX_TIMEOUT_SECONDS
        ):
            raise ValueError(f"timeout_s must be greater than 0 and at most {_MAX_TIMEOUT_SECONDS:g}")

        policy = request.generation_policy
        options = policy.get("options", {})
        if not isinstance(options, dict):
            raise ValueError("generation_policy['options'] must be an object")

        body = {
            "model": model.strip(),
            "messages": [{"role": "user", "content": request.prompt}],
            "stream": False,
            "options": {"temperature": 0, **options},
        }
        if "format" in policy:
            body["format"] = policy["format"]
        if "think" in policy:
            body["think"] = policy["think"]

        http_request = Request(
            endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            method="POST",
        )

        started = time.monotonic()
        try:
            opener = build_opener(_NoRedirectHandler())
            with opener.open(http_request, timeout=float(timeout)) as response:
                response_bytes = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            return self._failure(f"Ollama returned HTTP {exc.code}", started)
        except (URLError, TimeoutError, OSError, HTTPException) as exc:
            # Do not copy exception text or URLs into persisted run artifacts.
            return self._failure(f"Ollama request failed ({type(exc).__name__})", started)

        if len(response_bytes) > _MAX_RESPONSE_BYTES:
            return self._failure("Ollama response exceeded the 8 MiB limit", started)

        try:
            payload = json.loads(response_bytes)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self._failure("Ollama returned malformed JSON", started)

        if not isinstance(payload, dict):
            return self._failure("Ollama response must be a JSON object", started)

        provider_error = payload.get("error")
        if provider_error:
            message = str(provider_error).replace("\n", " ")[:300]
            return self._failure(f"Ollama error: {message}", started)

        message = payload.get("message")
        output_text = message.get("content") if isinstance(message, dict) else None
        if not isinstance(output_text, str) or not output_text.strip():
            return self._failure("Ollama response did not contain message.content", started)

        parsed_output = None
        try:
            candidate_output = json.loads(output_text)
            if isinstance(candidate_output, dict):
                parsed_output = candidate_output
        except json.JSONDecodeError:
            # Raw text is still useful evidence; schema/JSON validation belongs
            # to the calling worker or specialist.
            pass

        return InferenceResult(
            success=True,
            output_text=output_text,
            raw=parsed_output,
            latency_ms=(time.monotonic() - started) * 1000,
        )

    @staticmethod
    def _failure(message: str, started: float) -> InferenceResult:
        return InferenceResult(
            success=False,
            error=message,
            latency_ms=(time.monotonic() - started) * 1000,
        )
