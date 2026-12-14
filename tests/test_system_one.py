import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from langchain_openai import ChatOpenAI

from backend.rag import pipeline
from langgraph.runtime import Runtime
from backend.runs.request_context import RunRequestContext
from tests.support import TEST_MODEL_SNAPSHOT


@pytest.fixture
def request_context():
    ctx = RunRequestContext.create(
        user_id="alice",
        thread_id="one",
        tenant_id="a",
        model_snapshot=TEST_MODEL_SNAPSHOT,
    )
    yield ctx
    ctx.close()


def decide(
    monkeypatch,
    request_context,
    payload,
    *,
    question="月光蓝外壳保修多久？",
    model="intern-decision-4b",
    endpoint="https://unit.test/v1",
    stream_writer=None,
    **state,
):
    requests = []

    def respond(request):
        assert request.url.path == "/v1/systemone"
        assert request.headers["authorization"] == "Bearer test-only"
        assert request.extensions["timeout"]["read"] <= 1
        requests.append(json.loads(request.content))
        if isinstance(payload, int):
            return httpx.Response(payload, json={"error": {"message": "unavailable"}})
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        grader = ChatOpenAI(
            model="main",
            base_url="https://unit.test/v1",
            api_key="test-only",
            http_client=client,
            max_retries=0,
        )
        monkeypatch.setattr(pipeline.model_registry, "get", lambda *_, **__: grader)
        monkeypatch.setattr(
            pipeline,
            "get_settings",
            lambda: SimpleNamespace(
                models=SimpleNamespace(system_one_model=model, base_url=endpoint)
            ),
        )
        slow = Mock(
            return_value=pipeline.EvidenceGrade(
                relevance="strong",
                answerability="partial",
                ambiguity="missing_slot",
                route="clarify",
                missing_slots=["型号"],
                hitl_prompt="需要查询哪个型号？",
            )
        )
        monkeypatch.setattr(pipeline, "_invoke_structured_model", slow)
        result = pipeline.grade_documents_node(
            {
                "docs": [{"filename": "手册", "text": "月光蓝外壳的保修期为三年。"}],
                "question": question,
                **state,
            },
            Runtime(context=request_context, stream_writer=stream_writer or Mock()),
        )
    return result, requests, slow


def scores(covered=0.99, clear=0.98):
    return {"answers": {"covered": {"noul": covered}, "clear": {"noul": clear}}}


def test_system_one_accepts_only_confident_unambiguous_evidence(
    monkeypatch, request_context
):
    result, requests, slow = decide(monkeypatch, request_context, scores())
    assert result["route"] == "answer"
    assert result["retrieval_status"] == "answerable"
    assert "System One" in result["rag_trace"]["evidence_reason"]
    slow.assert_not_called()
    assert len(requests) == 1
    request = requests[0]
    assert request["model"] == "intern-decision-4b"
    assert "保修期为三年" in request["state"]["原文"]
    assert all(
        q["type"] == "noul" and "criteria" in q for q in request["questions"].values()
    )


@pytest.mark.parametrize(
    "args",
    [
        {"model": ""},
        {"endpoint": "https://other.service/v1"},
        {"question": "它的载荷是多少？"},
        {"question": "这个产品保修几年？"},
        {"hitl_answers": ["蓝色"]},
        {"rewrite_count": 1},
    ],
)
def test_existing_grader_keeps_ownership_of_ambiguity_and_followups(
    monkeypatch, args, request_context
):
    result, requests, slow = decide(monkeypatch, request_context, scores(), **args)
    assert not requests
    slow.assert_called_once()
    assert result["route"] == "clarify"


@pytest.mark.parametrize(
    "payload",
    [
        scores(clear=0.4),
        scores(covered=0.2),
        scores(covered=1.1),
        scores(covered=True),
        {"answers": {}},
        429,
        503,
    ],
)
def test_uncertainty_or_failure_uses_normal_grader_once(
    monkeypatch, payload, request_context
):
    result, requests, slow = decide(monkeypatch, request_context, payload)
    assert len(requests) == 1
    slow.assert_called_once()
    assert result["route"] == "clarify"
    assert result["hitl_prompt"] == "需要查询哪个型号？"


def test_provider_failure_is_visible_and_cancellation_is_not_retried(
    monkeypatch, request_context
):
    ctx = request_context
    events = []
    decide(monkeypatch, request_context, 503, stream_writer=events.append)
    [warning] = [e["warning"] for e in events if e["type"] == "rag_warning"]
    assert warning["stage"] == "system_one"
    assert warning["fallback_applied"] is True
    ctx.configure_provider_runtime(cancellation_probe=lambda: True)
    with pytest.raises(asyncio.CancelledError):
        decide(monkeypatch, request_context, scores())
