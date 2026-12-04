"""Model Serving Layer (docs/02_COMPONENT_SPECS.md component 5).

Inference adapters keep model-provider transport separate from model
registries and orchestration. Model output is untrusted data; adapters do
not authorize actions or execute tools.
"""
from __future__ import annotations

from trackA.models.ollama import OllamaAdapter
from trackA.models.runtime import (
    InferenceAdapter,
    InferenceRequest,
    InferenceResult,
    MockAdapter,
    ModelBinding,
    RuntimeRegistry,
)

__all__ = [
    "InferenceAdapter",
    "InferenceRequest",
    "InferenceResult",
    "ModelBinding",
    "RuntimeRegistry",
    "MockAdapter",
    "OllamaAdapter",
]
