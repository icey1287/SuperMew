import time
import unittest
from contextlib import contextmanager

from backend.core.errors import AppError, ErrorCode
from backend.providers.core import ProviderCallContext, ProviderError, ProviderOperation

from backend.indexing import milvus_writer as module


class FakeEmbeddingService:
    def __init__(self, events):
        self.events = events

    def embed_documents(self, texts, *, deadline=None, scope=None):
        self.events.append(("embed", list(texts)))
        return [[float(idx)] for idx, _ in enumerate(texts, start=1)]


class ShortEmbeddingService:
    def embed_documents(self, texts, *, deadline=None, scope=None):
        return [[1.0]] * max(len(texts) - 1, 0)


class VersionedStore:
    def __init__(self, events, collection_name="documents", registry=None):
        self.events = events
        self.collection_name = collection_name
        self.registry = registry if registry is not None else {}
        self.registry[collection_name] = self
        self.insert_responses = []
        self.verify_result = object()
        self.records = []

    def with_collection(self, name):
        self.events.append(("with_collection", name))
        if name not in self.registry:
            VersionedStore(self.events, name, self.registry)
        return self.registry[name]

    def init_versioned_collection(self, dense_dim):
        self.events.append(("versioned_init", self.collection_name, dense_dim))

    def insert(self, data):
        self.events.append(("versioned_insert", self.collection_name, data))
        if self.insert_responses:
            response = self.insert_responses.pop(0)
            if response.get("insert_count") == len(data):
                self.records.extend(data)
            return response
        self.records.extend(data)
        return {"insert_count": len(data)}

    def verify_version(self, **kwargs):
        self.events.append(("verify", self.collection_name, kwargs))
        return self.verify_result

    def delete_by_version(self, **kwargs):
        self.events.append(("delete_version", self.collection_name, kwargs))
        retained = []
        deleted = 0
        for record in self.records:
            if all(record.get(field) == value for field, value in kwargs.items()):
                deleted += 1
            else:
                retained.append(record)
        self.records = retained
        return deleted


class FailSecondEmbeddingOnce:
    def __init__(self):
        self.calls = 0

    def embed_documents(self, texts, *, deadline=None, scope=None):
        self.calls += 1
        if self.calls == 2:
            raise RuntimeError("synthetic embedding failure")
        return [[float(self.calls)]] * len(texts)


def versioned_document(index, *, version="version-1", document="doc-1"):
    return {
        "text": f"text {index}",
        "filename": "doc.pdf",
        "file_type": "PDF",
        "chunk_id": f"{version}::doc.pdf::p1::l3::{index}",
        "tenant_id": "tenant-1",
        "knowledge_base_id": "kb-1",
        "document_id": document,
        "document_version_id": version,
        "section_id": "section-1",
        "acl_tags": ["team:legal", "team:legal", ""],
        "index_version": "index-v2",
        "content_hash": f"{index + 1:064x}",
        "chunk_level": 3,
        "chunk_idx": index,
    }


class MilvusWriterTests(unittest.TestCase):
    def test_local_length_sorting_keeps_vectors_paired_with_their_original_rows(self):
        store = VersionedStore([])
        batches = []

        class IdentifyText:
            def embed_documents(self, texts, **kwargs):
                batches.append(list(texts))
                return [[float(len(text))] for text in texts]

        texts = ["中文标题很长", "一", "一二三", "一二", "一", "一二三四五", "七"]
        documents = [
            dict(versioned_document(i), text=text) for i, text in enumerate(texts)
        ]
        settings = module.provider_runtime.settings.embedding.model_copy(
            update={"document_batch_size": 2}
        )
        writer = module.MilvusWriter(IdentifyText(), store, embedding_settings=settings)
        receipt = writer.write_versioned_documents(documents, batch_size=5)

        self.assertEqual(
            batches,
            [["一", "一"], ["一二", "一二三"], ["中文标题很长"], ["七", "一二三四五"]],
        )
        rows = store.registry[receipt.collection_name].records
        self.assertEqual([row["text"] for row in rows], texts)
        self.assertEqual([row["chunk_id"] for row in rows], list(receipt.chunk_ids))
        self.assertEqual(
            [row["dense_embedding"][0] for row in rows], list(map(len, texts))
        )

    def test_default_write_batch_confirms_progress_before_50_leaves(self):
        store = VersionedStore([])
        settings = module.provider_runtime.settings.embedding.model_copy(
            update={"document_batch_size": 4}
        )
        writer = module.MilvusWriter(
            FakeEmbeddingService([]), store, embedding_settings=settings
        )
        progress = []
        writer.write_versioned_documents(
            [versioned_document(i) for i in range(38)],
            progress_callback=lambda encoded, written, *_: progress.append(
                (encoded, written)
            ),
        )
        self.assertIn((4, 0), progress)
        self.assertIn((32, 32), progress)
        self.assertEqual((38, 38), progress[-1])

    def test_slow_encoding_shrinks_only_the_unwritten_slice_and_keeps_order(self):
        store = VersionedStore([])
        calls = []
        started = time.monotonic()

        class SlowBatch:
            def embed_documents(self, texts, *, deadline=None, scope=None):
                assert scope.tenant_id == "tenant-1"
                calls.append((texts, deadline))
                if len(calls) == 2:
                    raise ProviderError.deadline_exceeded(
                        ProviderCallContext("local", ProviderOperation.EMBEDDING)
                    )
                return [[float(text.split()[-1])] for text in texts]

        settings = module.provider_runtime.settings.embedding.model_copy(
            update={"document_batch_size": 4, "document_timeout_seconds": 120}
        )
        writer = module.MilvusWriter(SlowBatch(), store, embedding_settings=settings)
        progress = []
        receipt = writer.write_versioned_documents(
            [versioned_document(i) for i in range(15)],
            batch_size=10,
            progress_callback=lambda encoded, written, retry_size=None: progress.append(
                (encoded, written, retry_size)
            ),
        )
        self.assertEqual(
            [
                (4, 0, None),
                (4, 0, 2),
                (6, 0, None),
                (8, 0, None),
                (10, 0, None),
                (10, 10, None),
                (12, 10, None),
                (14, 10, None),
                (15, 10, None),
                (15, 15, None),
            ],
            progress,
        )

        self.assertEqual([4, 4, 2, 2, 2, 2, 2, 1], [len(batch) for batch, _ in calls])
        self.assertTrue(all(end >= started + 120 for _, end in calls))
        self.assertEqual(2, receipt.batch_count)
        rows = store.registry[receipt.collection_name].records
        self.assertEqual([row["chunk_id"] for row in rows], list(receipt.chunk_ids))
        self.assertEqual([row["dense_embedding"][0] for row in rows], list(range(15)))

    def test_one_slow_leaf_becomes_a_retryable_index_error_without_inserting(self):
        store = VersionedStore([])

        class SlowLeaf:
            def embed_documents(self, texts, *, deadline=None, scope=None):
                raise ProviderError.deadline_exceeded(
                    ProviderCallContext("local", ProviderOperation.EMBEDDING)
                )

        writer = module.MilvusWriter(SlowLeaf(), store)
        with self.assertRaises(AppError) as caught:
            writer.write_versioned_documents([versioned_document(0)])
        self.assertEqual(ErrorCode.EMBEDDING_TIMEOUT, caught.exception.code)
        self.assertEqual("embedding", caught.exception.stage)
        self.assertTrue(caught.exception.retryable)
        self.assertFalse(any(event[0] == "versioned_insert" for event in store.events))

    def test_only_storage_mutations_hold_the_write_lock(self):
        events = []

        @contextmanager
        def guard():
            events.append(("enter",))
            try:
                yield
            finally:
                events.append(("leave",))

        writer = module.MilvusWriter(
            FakeEmbeddingService(events), VersionedStore(events)
        )
        writer.write_versioned_documents(
            [versioned_document(0), versioned_document(1)],
            batch_size=1,
            write_guard=guard,
            progress_callback=lambda *_: events.append(("progress",)),
        )
        steps = [event[0] for event in events]
        self.assertEqual(
            ["versioned_init", "enter", "delete_version", "leave"]
            + ["embed", "progress", "enter", "versioned_insert", "leave", "progress"]
            * 2,
            steps,
        )

    def test_lost_lease_during_encoding_does_not_allow_an_insert(self):
        events = []
        store = VersionedStore(events)

        @contextmanager
        def guard():
            if any(event[0] == "embed" for event in events):
                raise RuntimeError("lease lost")
            yield

        writer = module.MilvusWriter(FakeEmbeddingService(events), store)
        with self.assertRaisesRegex(RuntimeError, "lease lost"):
            writer.write_versioned_documents([versioned_document(0)], write_guard=guard)
        self.assertFalse(any(event[0] == "versioned_insert" for event in events))

    def test_versioned_write_uses_configured_collection_and_returns_receipt(self):
        events = []
        base_store = VersionedStore(events)
        writer = module.MilvusWriter(
            embedding_service=FakeEmbeddingService(events),
            milvus_manager=base_store,
        )

        receipt = writer.write_versioned_documents(
            [versioned_document(0), versioned_document(1), versioned_document(2)],
            batch_size=2,
        )

        self.assertEqual(base_store.collection_name, receipt.collection_name)
        self.assertIn(("versioned_init", "documents", 384), events)
        self.assertEqual("tenant-1", receipt.tenant_id)
        self.assertEqual("kb-1", receipt.knowledge_base_id)
        self.assertEqual("doc-1", receipt.document_id)
        self.assertEqual("version-1", receipt.document_version_id)
        self.assertEqual("index-v2", receipt.index_version)
        self.assertEqual(3, receipt.attempted_count)
        self.assertEqual(3, receipt.inserted_count)
        self.assertEqual(2, receipt.batch_count)
        self.assertEqual(
            (
                "version-1::doc.pdf::p1::l3::0",
                "version-1::doc.pdf::p1::l3::1",
                "version-1::doc.pdf::p1::l3::2",
            ),
            receipt.chunk_ids,
        )
        versioned_inserts = [
            event for event in events if event[0] == "versioned_insert"
        ]
        self.assertEqual(2, len(versioned_inserts))
        self.assertTrue(
            all(event[1] == base_store.collection_name for event in versioned_inserts)
        )
        first_payload = versioned_inserts[0][2][0]
        self.assertNotIn("file_path", first_payload)
        self.assertEqual(["team:legal"], first_payload["acl_tags"])
        self.assertEqual("version-1", first_payload["document_version_id"])
        self.assertEqual("index-v2", first_payload["index_version"])
        self.assertFalse(any(event[0] == "with_collection" for event in events))
        cleanup_index = next(
            index for index, event in enumerate(events) if event[0] == "delete_version"
        )
        insert_index = next(
            index
            for index, event in enumerate(events)
            if event[0] == "versioned_insert"
        )
        self.assertLess(cleanup_index, insert_index)

    def test_versioned_write_rejects_mixed_scope_and_duplicate_ids(self):
        events = []
        writer = module.MilvusWriter(
            embedding_service=FakeEmbeddingService(events),
            milvus_manager=VersionedStore(events),
        )
        mixed = [versioned_document(0), versioned_document(1, version="version-2")]
        with self.assertRaisesRegex(ValueError, "one version scope"):
            writer.write_versioned_documents(mixed)

        duplicate = [versioned_document(0), versioned_document(0)]
        with self.assertRaisesRegex(ValueError, "duplicate versioned chunk_id"):
            writer.write_versioned_documents(duplicate)

        self.assertFalse(any(event[0] == "versioned_init" for event in events))

    def test_versioned_write_rejects_embedding_and_insert_count_mismatches(self):
        events = []
        writer = module.MilvusWriter(
            embedding_service=ShortEmbeddingService(),
            milvus_manager=VersionedStore(events),
        )
        with self.assertRaisesRegex(RuntimeError, "vector count"):
            writer.write_versioned_documents(
                [versioned_document(0), versioned_document(1)]
            )

        events = []
        store = VersionedStore(events)
        store.insert_responses = [{"insert_count": 1}]
        writer = module.MilvusWriter(
            embedding_service=FakeEmbeddingService(events),
            milvus_manager=store,
        )
        with self.assertRaisesRegex(RuntimeError, "expected 2"):
            writer.write_versioned_documents(
                [versioned_document(0), versioned_document(1)]
            )

    def test_versioned_write_rejects_missing_or_invalid_insert_counts(self):
        for response in (
            {},
            {"upsert_count": 2},
            {"insert_count": None},
            {"insert_count": True},
            {"insert_count": -1},
            {"insert_count": "2"},
        ):
            with self.subTest(response=response):
                events = []
                store = VersionedStore(events)
                store.insert_responses = [response]
                writer = module.MilvusWriter(
                    embedding_service=FakeEmbeddingService(events),
                    milvus_manager=store,
                )
                with self.assertRaisesRegex(RuntimeError, "invalid insert count"):
                    writer.write_versioned_documents(
                        [versioned_document(0), versioned_document(1)]
                    )

    def test_receipt_verify_and_delete_use_the_receipt_collection_and_scope(self):
        events = []
        store = VersionedStore(events)
        writer = module.MilvusWriter(
            embedding_service=FakeEmbeddingService(events),
            milvus_manager=store,
        )
        receipt = writer.write_versioned_documents(
            [versioned_document(0)], collection_name="archive"
        )
        self.assertEqual("archive", receipt.collection_name)
        candidate = store.registry[receipt.collection_name]

        self.assertIs(candidate.verify_result, writer.verify_receipt(receipt))
        self.assertEqual(1, writer.delete_by_version(receipt))
        verify_event = next(event for event in events if event[0] == "verify")
        delete_event = [event for event in events if event[0] == "delete_version"][-1]
        self.assertEqual(receipt.collection_name, verify_event[1])
        self.assertEqual(receipt.chunk_ids, verify_event[2]["expected_chunk_ids"])
        self.assertEqual("version-1", delete_event[2]["document_version_id"])

    def test_partial_failure_retry_replaces_same_scope_without_duplicate_auto_ids(self):
        events = []
        store = VersionedStore(events)
        embedding = FailSecondEmbeddingOnce()
        writer = module.MilvusWriter(
            embedding_service=embedding,
            milvus_manager=store,
        )
        documents = [versioned_document(0), versioned_document(1)]
        scope = writer.build_version_scope(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="index-v2",
        )

        with self.assertRaisesRegex(RuntimeError, "synthetic embedding failure"):
            writer.write_versioned_documents(documents, batch_size=1)
        candidate = store.registry[scope.collection_name]
        self.assertEqual(1, len(candidate.records))

        receipt = writer.write_versioned_documents(documents, batch_size=1)

        self.assertEqual(scope.collection_name, receipt.collection_name)
        self.assertEqual(2, len(candidate.records))
        self.assertEqual(
            receipt.chunk_ids,
            tuple(record["chunk_id"] for record in candidate.records),
        )

    def test_scope_can_cleanup_partial_candidate_when_no_receipt_exists(self):
        events = []
        store = VersionedStore(events)
        writer = module.MilvusWriter(
            embedding_service=FailSecondEmbeddingOnce(),
            milvus_manager=store,
        )
        scope = writer.build_version_scope(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="index-v2",
        )

        with self.assertRaises(RuntimeError):
            writer.write_versioned_documents(
                [versioned_document(0), versioned_document(1)],
                batch_size=1,
            )
        candidate = store.registry[scope.collection_name]
        self.assertEqual(1, len(candidate.records))

        self.assertEqual(1, writer.delete_by_version(scope))
        self.assertEqual([], candidate.records)


if __name__ == "__main__":
    unittest.main()
