import unittest
from datetime import datetime, timezone

from langgraph.runtime import Runtime

from backend.rag.pipeline import _emit
from backend.runs.request_context import RunRequestContext
from backend.web_research.contracts import WebEvidence, WebResearchResult


class RunRequestContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_tenant_binding_is_normalized_immutable_and_fail_closed(self):
        context = RunRequestContext.create(
            user_id="a",
            thread_id="s1",
            tenant_id=" tenant-a ",
        )
        tenantless = RunRequestContext.create(user_id="b", thread_id="s2")
        try:
            self.assertEqual("tenant-a", context.tenant_id)
            self.assertEqual("tenant-a", context.require_tenant_id())
            with self.assertRaises(AttributeError):
                context.tenant_id = "tenant-b"
            with self.assertRaisesRegex(ValueError, "tenant_id"):
                tenantless.require_tenant_id()
        finally:
            context.close()
            tenantless.close()

    async def test_rag_retrieval_snapshot_is_resolved_once_per_context(self):
        context = RunRequestContext.create(
            user_id="a",
            thread_id="s1",
            tenant_id="tenant-a",
        )
        snapshot = object()
        calls = 0

        def resolve():
            nonlocal calls
            calls += 1
            return snapshot

        try:
            self.assertIs(
                snapshot, context.get_or_resolve_rag_retrieval_snapshot(resolve)
            )
            self.assertIs(
                snapshot, context.get_or_resolve_rag_retrieval_snapshot(resolve)
            )
            self.assertEqual(1, calls)
        finally:
            context.close()

    async def test_two_request_contexts_do_not_share_rag_steps(self):
        ctx_a = RunRequestContext.create(user_id="a", thread_id="s1")
        ctx_b = RunRequestContext.create(user_id="b", thread_id="s2")
        self.addCleanup(ctx_a.close)
        self.addCleanup(ctx_b.close)
        events_a, events_b = [], []
        _emit(
            Runtime(context=ctx_a, stream_writer=events_a.append),
            {"rag_step_group": "group A", "rag_step_group_label": "真实子问题 A"},
            "A",
            "from A",
            "detail A",
        )
        _emit(
            Runtime(context=ctx_b, stream_writer=events_b.append),
            {"rag_step_group": "group B"},
            "B",
            "from B",
            "detail B",
        )
        [event_a] = events_a
        [event_b] = events_b
        self.assertEqual(event_a["type"], "rag_step")
        self.assertEqual(event_a["step"]["icon"], "A")
        self.assertEqual(event_a["step"]["group"], "group A")
        self.assertEqual(event_a["step"]["group_label"], "真实子问题 A")
        self.assertGreaterEqual(event_a["step"]["elapsed_ms"], 0)
        self.assertGreaterEqual(event_a["step"]["stage_elapsed_ms"], 0)
        self.assertEqual(event_b["type"], "rag_step")
        self.assertEqual(event_b["step"]["icon"], "B")
        self.assertEqual(event_b["step"]["group"], "group B")

    async def test_web_source_ids_are_request_owned(self):
        ctx_a = RunRequestContext.create(user_id="a", thread_id="s1")
        ctx_b = RunRequestContext.create(user_id="b", thread_id="s2")
        evidence = WebEvidence.create(
            url="https://research.dev/article",
            title="Research",
            content="Evidence body",
            retrieved_at=datetime(2026, 7, 16, tzinfo=timezone.utc),
        )
        url = evidence.url

        source_ids = ctx_a.record_web_search_result(
            WebResearchResult.create([evidence]),
            query="research question",
        )

        self.assertEqual(("S1",), source_ids)
        source = ctx_a.resolve_web_source("S1")
        assert source is not None
        self.assertEqual(url, source.url)
        self.assertEqual("research question", source.default_query)
        self.assertIsNone(ctx_b.resolve_web_source("S1"))
        self.assertNotIn(url, repr(ctx_a))

        ctx_a.close()
        self.assertIsNone(ctx_a.resolve_web_source("S1"))


if __name__ == "__main__":
    unittest.main()
