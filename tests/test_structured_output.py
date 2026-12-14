from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from langchain_openai import ChatOpenAI
from pydantic import BaseModel

from backend.agent.models import ModelRegistry, ModelRole
from backend.core.settings import ModelSettings
from backend.providers import ProviderError
from backend.rag import pipeline
from backend.runs.request_context import RunRequestContext


class Decision(BaseModel):
    relevant: bool


@pytest.mark.parametrize("method", ["json_schema", "function_calling"])
@pytest.mark.parametrize("reject", [False, True])
def test_configured_method_controls_wire_protocol_without_automatic_fallback(
    monkeypatch, method, reject
):
    requests = []

    def transport(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if reject:
            return httpx.Response(400, json={"error": {"message": "unsupported mode"}})
        message = {"role": "assistant", "content": '{"relevant": true}'}
        finish_reason = "stop"
        if method == "function_calling":
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_check",
                        "type": "function",
                        "function": {
                            "name": "Decision",
                            "arguments": '{"relevant": true}',
                        },
                    }
                ],
            }
            finish_reason = "tool_calls"
        return httpx.Response(
            200,
            json={
                "id": "check",
                "object": "chat.completion",
                "created": 0,
                "model": "test-model",
                "choices": [
                    {"index": 0, "message": message, "finish_reason": finish_reason}
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:

        def initialize(**kwargs):
            kwargs.pop("model_provider")
            return ChatOpenAI(**kwargs, http_client=client)

        settings = ModelSettings(
            _env_file=None,
            MODEL="main",
            GRADE_MODEL="grader",
            ARK_API_KEY="offline-test",
            BASE_URL="https://models.test/v1",
            MODEL_STRUCTURED_OUTPUT_METHOD=method,
        )
        registry = ModelRegistry(settings=settings, initializer=initialize)
        model = registry.get(ModelRole.GRADER)
        monkeypatch.setattr(
            pipeline, "get_settings", lambda: SimpleNamespace(models=settings)
        )

        def invoke():
            return pipeline._invoke_structured_model(
                ctx,
                model,
                Decision,
                "Is this relevant?",
            )

        ctx = RunRequestContext.create(user_id="u", thread_id="test")
        if reject:
            with pytest.raises(ProviderError):
                invoke()
        else:
            assert invoke() == Decision(relevant=True)
    assert len(requests) == 1
    assert requests[0]["model"] == "grader"
    if method == "json_schema":
        assert requests[0]["response_format"]["type"] == "json_schema"
        assert "tools" not in requests[0]
    else:
        assert requests[0]["tool_choice"]["function"]["name"] == "Decision"
        assert "response_format" not in requests[0]


@pytest.mark.parametrize("method", ["json_schema", "function_calling"])
def test_query_rewrite_uses_configured_fast_mode(monkeypatch, method):
    observed = []

    class Model:
        def with_structured_output(self, schema, *, method):
            observed.append(method)
            self.schema = schema
            return self

        def invoke(self, messages):
            return self.schema(
                method="step_back",
                step_back_question="What is deployment?",
                hyde_document="",
            )

    settings = ModelSettings(
        _env_file=None, MODEL="main", MODEL_STRUCTURED_OUTPUT_METHOD=method
    )
    monkeypatch.setattr(
        pipeline, "get_settings", lambda: SimpleNamespace(models=settings)
    )
    ctx = RunRequestContext.create(user_id="u", thread_id="test")

    def get_model(role):
        assert role == ModelRole.FAST
        return Model()

    monkeypatch.setattr(pipeline.model_registry, "get", get_model)
    result = pipeline.rewrite_query_once("How do I deploy?", ctx)
    assert result["rewrite_method"] == "step_back"
    assert observed == [method]
