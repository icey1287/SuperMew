import asyncio
import json
import threading

import httpx
import pytest

from backend.core.settings import RerankSettings, get_settings
from backend.providers import HttpxRerankerAdapter, ProviderLoopBridge, ProviderPolicy
from backend.providers.runtime import ProviderRuntime
from backend.rag.reranking import rerank_documents


@pytest.fixture
def make_runtime(request):
    def make(handler, **limits):
        settings = get_settings().model_copy(deep=True)
        settings.embedding.warmup_on_start = False
        settings.rerank = RerankSettings(
            _env_file=None,
            binding_host="https://rerank.example.test",
            model="rerank" if handler else "",
            api_key="test",
            **limits,
        )
        runtime = ProviderRuntime(
            bridge=ProviderLoopBridge(),
            settings=settings,
            reranker_factory=lambda options: HttpxRerankerAdapter(
                options,
                transport=httpx.MockTransport(handler),
                policy=ProviderPolicy(max_attempts=2, initial_backoff_seconds=0),
            ),
        )
        request.addfinalizer(runtime.close_sync)
        return runtime

    return make


def test_stage_bounds_candidates_and_characters_then_applies_threshold(make_runtime):
    calls = []
    threads = []

    def handler(request):
        calls.append(json.loads(request.content))
        threads.append(threading.get_ident())
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.8},
                    {"index": 0, "relevance_score": 0.4},
                ]
            },
        )

    runtime = make_runtime(
        handler,
        candidate_limit=3,
        max_document_characters=4,
        max_total_characters=7,
        min_score=0.5,
    )
    documents, meta = rerank_documents(
        "question",
        [
            {"chunk_id": "c1", "text": "abcdef", "score": 0.99},
            {"chunk_id": "c2", "text": "12345", "score": 0.01, "rrf_rank": 7},
            {"chunk_id": "c3", "text": "tail", "score": 0.5},
            {"chunk_id": "c4", "text": "outside", "score": 0.8},
        ],
        2,
        runtime=runtime,
    )

    assert threads == [runtime.bridge.thread_ident]
    assert threads[0] != threading.get_ident()
    assert calls[0]["documents"] == ["abcd", "123"]
    assert calls[0]["top_n"] == 2
    assert [item["chunk_id"] for item in documents] == ["c2"]
    assert documents[0]["rrf_rank"] == 7
    assert documents[0]["candidate_rank"] == 2
    assert documents[0]["rerank_score"] == 0.8
    assert documents[0]["text"] == "12345"
    assert meta["rerank_applied"] is True
    assert meta["rerank_threshold_applied"] is True
    assert meta["post_rerank_count"] == 2
    assert meta["post_threshold_count"] == 1
    assert meta["rerank_candidate_count"] == 2
    assert meta["rerank_payload_characters"] == 7
    assert meta["rerank_truncated_document_count"] == 2
    assert meta["rerank_candidate_limit_applied"] is True


def test_provider_failure_preserves_recall_order_and_skips_threshold(make_runtime):
    def timeout(_):
        raise httpx.ReadTimeout("timeout")

    runtime = make_runtime(timeout, candidate_limit=1, min_score=0.95)
    source = [
        {"chunk_id": "first", "text": "a", "score": 0.1},
        {"chunk_id": "second", "text": "b", "score": 0.99},
        {"chunk_id": "third", "text": "c", "score": 0.8},
    ]

    documents, meta = rerank_documents("question", source, 2, runtime=runtime)

    assert [item["chunk_id"] for item in documents] == ["first", "second"]
    assert [item["candidate_rank"] for item in documents] == [1, 2]
    assert all("rrf_rank" not in doc for doc in documents)
    assert meta["rerank_applied"] is False
    assert meta["rerank_fallback_applied"] is True
    assert meta["rerank_threshold_applied"] is False
    assert meta["rerank_error_code"] == "RERANK_TIMEOUT"
    assert meta["rerank_retryable"] is True
    assert meta["rerank_attempts"] == 2
    assert meta["post_threshold_count"] == 2


@pytest.mark.parametrize(
    "results",
    [
        [],
        [{"index": True, "relevance_score": 0.7}],
        [{"index": 1.0, "relevance_score": 0.7}],
        [{"index": -1, "relevance_score": 0.7}],
        [{"index": 2, "relevance_score": 0.7}],
        [{"index": 1, "relevance_score": "0.7"}],
        [{"index": 1, "relevance_score": False}],
        [{"index": 1, "relevance_score": 10**320}],
        [{"index": 0, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.7}],
    ],
)
def test_invalid_wire_response_preserves_all_candidates_and_skips_threshold(
    results,
    make_runtime,
):
    runtime = make_runtime(
        lambda _: httpx.Response(200, json={"results": results}),
        candidate_limit=2,
        min_score=1.0,
    )
    original = [{"chunk_id": str(i), "text": str(i), "score": 0.1} for i in range(3)]
    documents, meta = rerank_documents("question", original, 3, runtime=runtime)
    assert [d["chunk_id"] for d in documents] == ["0", "1", "2"]
    assert meta["rerank_error_code"] == "RERANK_INVALID_RESPONSE"
    assert meta["rerank_attempts"] == 1
    assert meta["rerank_fallback_applied"] is True
    assert meta["rerank_threshold_applied"] is False


def test_disabled_provider_skips_the_loop_and_threshold(make_runtime):
    runtime = make_runtime(None, min_score=0.99)
    documents, meta = rerank_documents(
        "question",
        [
            {"chunk_id": "c1", "text": "a", "score": 0.01},
            {"chunk_id": "c2", "text": "b", "score": 0.02},
        ],
        1,
        runtime=runtime,
    )

    assert not runtime.bridge.running
    assert [item["chunk_id"] for item in documents] == ["c1"]
    assert meta["rerank_enabled"] is False
    assert meta["rerank_skip_reason"] == "disabled"
    assert meta["rerank_fallback_applied"] is False
    assert meta["rerank_threshold_applied"] is False


def test_empty_candidates_skip_the_loop(make_runtime):
    runtime = make_runtime(lambda _: pytest.fail("unexpected HTTP call"))
    documents, meta = rerank_documents("q", [], 1, runtime=runtime)
    assert not runtime.bridge.running
    assert not documents
    assert meta["rerank_skip_reason"] == "no_candidates"


def test_cancelled_error_propagates_instead_of_falling_back(make_runtime):
    def cancelled(_):
        raise asyncio.CancelledError("cancelled")

    with pytest.raises(asyncio.CancelledError):
        rerank_documents(
            "question",
            [{"chunk_id": "c1", "text": "evidence"}],
            1,
            runtime=make_runtime(cancelled),
        )


def test_pre_cancelled_skip_path_still_propagates_cancellation(make_runtime):
    with pytest.raises(asyncio.CancelledError):
        rerank_documents(
            "question", [], 1, runtime=make_runtime(None), cancellation=lambda: True
        )
