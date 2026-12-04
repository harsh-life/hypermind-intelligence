from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from trackA.models import InferenceRequest, ModelBinding, OllamaAdapter, RuntimeRegistry
from trackA.registries.models import ModelRegistry


@contextmanager
def ollama_stub(response, *, status=200, headers=None):
    captured = {}
    response_bytes = response if isinstance(response, bytes) else json.dumps(response).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            captured["path"] = self.path
            captured["headers"] = dict(self.headers)
            length = int(self.headers.get("Content-Length", "0"))
            captured["request"] = json.loads(self.rfile.read(length))
            self.send_response(status)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response_bytes)))
            self.end_headers()
            self.wfile.write(response_bytes)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", captured
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def _binding(base_url, **extra):
    connection = {"model": "tiny-test-model", "base_url": base_url, **extra}
    return ModelBinding(candidate_id="test-model", backend="ollama", connection=connection)


def test_ollama_adapter_sends_chat_request_and_parses_json_without_leaking_connection():
    with ollama_stub(
        {"message": {"role": "assistant", "content": '{"endpoint": "/api/users/{id}"}'}, "done": True}
    ) as (base_url, captured):
        binding = _binding(base_url, api_key="do-not-persist")
        runtime = RuntimeRegistry()
        runtime.register_adapter(OllamaAdapter())
        runtime.bind(binding)

        result = runtime.invoke(
            "test-model",
            InferenceRequest(
                role="endpoint_mapper",
                prompt="Return one endpoint as JSON.",
                generation_policy={
                    "format": "json",
                    "think": False,
                    "options": {"temperature": 0.2, "num_predict": 96},
                },
            ),
        )

    assert result.success is True
    assert result.output_text == '{"endpoint": "/api/users/{id}"}'
    assert result.raw == {"endpoint": "/api/users/{id}"}
    assert result.latency_ms is not None and result.latency_ms >= 0
    assert captured["path"] == "/api/chat"
    assert captured["request"]["model"] == "tiny-test-model"
    assert captured["request"]["messages"] == [
        {"role": "user", "content": "Return one endpoint as JSON."}
    ]
    assert captured["request"]["stream"] is False
    assert captured["request"]["options"] == {"temperature": 0.2, "num_predict": 96}
    assert captured["request"]["format"] == "json"
    assert captured["request"]["think"] is False
    assert "do-not-persist" not in repr(result.model_dump(mode="json"))


def test_ollama_adapter_accepts_plain_text_output():
    with ollama_stub({"message": {"content": "plain text"}}) as (base_url, captured):
        # Exercise the documented default by patching only the default endpoint
        # through the test server's host/port, without changing the adapter.
        assert base_url.startswith("http://127.0.0.1:")
        binding = _binding(base_url)

        result = OllamaAdapter().infer(
            InferenceRequest(role="worker", prompt="hello"), binding=binding
        )

    assert result.success is True
    assert result.raw is None
    assert result.output_text == "plain text"


def test_ollama_adapter_requires_a_model_tag():
    with pytest.raises(ValueError, match="model"):
        OllamaAdapter().infer(
            InferenceRequest(role="worker", prompt="hello"),
            binding=ModelBinding(candidate_id="test", backend="ollama"),
        )


@pytest.mark.parametrize(
    "base_url",
    [
        "file:///tmp/model",
        "http://user:password@127.0.0.1:11434",
        "http://127.0.0.1:11434/api",
        "http://127.0.0.1:11434?token=secret",
        "http://127.0.0.1:99999",
    ],
)
def test_ollama_adapter_rejects_unsafe_or_malformed_origins(base_url):
    with pytest.raises(ValueError, match="base_url"):
        OllamaAdapter().infer(
            InferenceRequest(role="worker", prompt="hello"),
            binding=_binding(base_url),
        )


@pytest.mark.parametrize("timeout", [0, -1, 601, float("inf"), True, "30"])
def test_ollama_adapter_validates_timeout(timeout):
    with pytest.raises(ValueError, match="timeout_s"):
        OllamaAdapter().infer(
            InferenceRequest(role="worker", prompt="hello"),
            binding=_binding("http://127.0.0.1:11434", timeout_s=timeout),
        )


def test_ollama_adapter_turns_provider_error_into_failure():
    with ollama_stub({"error": "model is not loaded"}) as (base_url, _):
        result = OllamaAdapter().infer(
            InferenceRequest(role="worker", prompt="hello"), binding=_binding(base_url)
        )

    assert result.success is False
    assert result.error == "Ollama error: model is not loaded"


def test_ollama_adapter_turns_http_error_into_failure():
    with ollama_stub({"error": "internal"}, status=503) as (base_url, _):
        result = OllamaAdapter().infer(
            InferenceRequest(role="worker", prompt="hello"), binding=_binding(base_url)
        )

    assert result.success is False
    assert result.error == "Ollama returned HTTP 503"


def test_ollama_adapter_rejects_malformed_response_shapes():
    with ollama_stub({"message": {"role": "assistant"}}) as (base_url, _):
        result = OllamaAdapter().infer(
            InferenceRequest(role="worker", prompt="hello"), binding=_binding(base_url)
        )

    assert result.success is False
    assert "message.content" in result.error


def test_ollama_adapter_rejects_invalid_json_response():
    with ollama_stub(b"not-json") as (base_url, _):
        result = OllamaAdapter().infer(
            InferenceRequest(role="worker", prompt="hello"), binding=_binding(base_url)
        )

    assert result.success is False
    assert result.error == "Ollama returned malformed JSON"


def test_ollama_adapter_does_not_follow_redirects():
    target_called = threading.Event()

    class TargetHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            target_called.set()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"message":{"content":"should not be reached"}}')

        def log_message(self, format, *args):
            return

    target = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
    target_thread = threading.Thread(target=target.serve_forever, daemon=True)
    target_thread.start()
    try:
        redirect_headers = {"Location": f"http://127.0.0.1:{target.server_port}/api/chat"}
        with ollama_stub({"message": {"content": "redirected"}}, status=307, headers=redirect_headers) as (
            base_url,
            _,
        ):
            result = OllamaAdapter().infer(
                InferenceRequest(role="worker", prompt="hello"), binding=_binding(base_url)
            )
        assert result.success is False
        assert result.error == "Ollama returned HTTP 307"
        assert not target_called.is_set()
    finally:
        target.shutdown()
        target_thread.join(timeout=2)
        target.server_close()


def test_ollama_adapter_fails_closed_on_oversized_response():
    oversized = b"x" * (8 * 1024 * 1024 + 1)
    with ollama_stub(oversized) as (base_url, _):
        result = OllamaAdapter().infer(
            InferenceRequest(role="worker", prompt="hello"), binding=_binding(base_url)
        )

    assert result.success is False
    assert "8 MiB" in result.error
