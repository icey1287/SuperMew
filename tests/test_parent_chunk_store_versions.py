from hashlib import sha256
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.db.models import ParentChunk
from backend.indexing import parent_chunk_store


class FakeCache:
    def __init__(self):
        self.values = {}
        self.deleted = []
        self.fail_on_delete = None
        self.failed_once = False

        self.reads = []
        self.writes = []

    def get_many_json(self, keys):
        self.reads.append(keys)
        return {key: self.values[key] for key in keys if key in self.values}

    def set_many_json(self, values):
        self.writes.append(list(values))
        self.values.update(values)

    def delete_strict(self, *keys):
        self.deleted.extend(keys)
        if self.fail_on_delete in keys and not self.failed_once:
            self.failed_once = True
            raise ConnectionError("cache unavailable")
        for key in keys:
            self.values.pop(key, None)
        return len(keys)


def parent_chunk(chunk_id, *, version="version-1", tenant="tenant-1", index="v2"):
    return ParentChunk(
        chunk_id=chunk_id,
        tenant_id=tenant,
        knowledge_base_id="kb-1",
        document_id="doc-1",
        document_version_id=version,
        section_id="section-1",
        index_version=index,
        acl_tags=["team:legal"],
        content_hash="a" * 64,
        text=f"text {chunk_id}",
        filename="doc.pdf",
        file_type="PDF",
        page_number=1,
        parent_chunk_id="",
        root_chunk_id=chunk_id,
        chunk_level=1,
        chunk_idx=0,
    )


class ParentChunkStoreVersionTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        ParentChunk.__table__.create(self.engine)
        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.cache = FakeCache()
        self.enterContext(patch.object(parent_chunk_store, "cache", self.cache))
        self.enterContext(
            patch.object(parent_chunk_store, "SessionLocal", self.session_factory)
        )
        self.store = parent_chunk_store.ParentChunkStore()

    def tearDown(self):
        self.engine.dispose()

    def _same_text_pair(self, suffix):
        root = self.store._to_dict(parent_chunk(f"root-{suffix}"))
        root["text"] = "云帆复核周期为 17 天。"
        root["content_hash"] = sha256(root["text"].encode()).hexdigest()
        child = {
            **root,
            "chunk_id": f"child-{suffix}",
            "parent_chunk_id": root["chunk_id"],
            "chunk_level": 2,
            "chunk_idx": 1,
        }
        return root, child

    def test_identical_levels_share_only_the_text_and_keep_every_logical_id(self):
        root, child = self._same_text_pair("a")
        root2, child2 = self._same_text_pair("b")
        child2["text"] += "另一段"
        child2["content_hash"] = sha256(child2["text"].encode()).hexdigest()
        docs = [child, root, root2, child2]
        self.assertEqual(4, self.store.upsert_documents(docs))
        with self.session_factory() as db:
            self.assertIsNone(db.get(ParentChunk, "child-a").text)
            self.assertEqual(root["text"], db.get(ParentChunk, "root-a").text)
            self.assertEqual(root2["text"], db.get(ParentChunk, "root-b").text)
            self.assertEqual(child2["text"], db.get(ParentChunk, "child-b").text)
        self.assertIsNone(self.cache.values["parent_chunk:child-a"]["text"])
        self.assertEqual(
            docs, self.store.get_documents_by_ids([d["chunk_id"] for d in docs])
        )
        self.assertEqual(1, len(self.cache.reads))
        self.assertIsNone(self.cache.values["parent_chunk:child-a"]["text"])
        self.assertTrue(
            self.store.verify_version(
                tenant_id="tenant-1",
                knowledge_base_id="kb-1",
                document_id="doc-1",
                document_version_id="version-1",
                index_version="v2",
                expected_chunk_ids=[d["chunk_id"] for d in docs],
            ).exact
        )

    def test_shared_text_is_read_in_batches_with_one_cold_query_and_one_refill(self):
        roots, children = zip(*(self._same_text_pair(i) for i in range(8)))
        self.store.upsert_documents([*children, *roots])
        ids = [c["chunk_id"] for c in children]
        ordered = [ids[-1], *ids, ids[0]]
        expected = [children[-1], *children, children[0]]
        with patch.object(
            parent_chunk_store, "SessionLocal", side_effect=AssertionError
        ):
            self.assertEqual(expected, self.store.get_documents_by_ids(ordered))
        self.assertEqual([8, 8], list(map(len, self.cache.reads)))

        self.cache.values.clear()
        self.cache.writes.clear()
        self.cache.reads.clear()
        sql = []
        event.listen(
            self.engine,
            "before_cursor_execute",
            lambda _c, _u, stmt, *_: sql.append(stmt),
        )
        self.assertEqual(expected, self.store.get_documents_by_ids(ordered))
        self.assertEqual(1, len(self.cache.reads))
        self.assertEqual(1, len(sql))
        self.assertEqual(1, len(self.cache.writes))
        self.assertEqual(16, len(self.cache.values))
        self.assertIsNone(self.cache.values["parent_chunk:child-2"]["text"])
        self.cache.values.pop("parent_chunk:root-2")
        self.assertEqual([children[2]], self.store.get_documents_by_ids(["child-2"]))
        self.assertEqual(2, len(sql))

    def test_same_text_in_another_scope_is_stored_independently(self):
        root, child = self._same_text_pair("a")
        for field, value in [
            ("tenant_id", "other"),
            ("knowledge_base_id", "other"),
            ("document_id", "other"),
            ("document_version_id", "other"),
            ("index_version", "other"),
            ("acl_tags", ["private"]),
            ("filename", "other.pdf"),
            ("section_id", "other"),
            ("page_number", 2),
            ("content_hash", "e" * 64),
            ("root_chunk_id", "wrong"),
        ]:
            with self.subTest(field=field):
                updated = {**child, "chunk_id": field, field: value}
                self.store.upsert_documents([root, updated])
                with self.session_factory() as db:
                    self.assertEqual(child["text"], db.get(ParentChunk, field).text)

    def test_shared_text_never_resolves_a_different_or_missing_root(self):
        root, child = self._same_text_pair("a")
        self.store.upsert_documents([root, child])
        self.cache.values["parent_chunk:root-a"] = {
            **root,
            "tenant_id": "other",
            "text": "private",
        }
        self.assertEqual([child], self.store.get_documents_by_ids(["child-a"]))
        self.cache.values.clear()
        with self.session_factory.begin() as db:
            db.delete(db.get(ParentChunk, "root-a"))
        with self.assertRaisesRegex(ValueError, "父块"):
            self.store.get_documents_by_ids(["child-a"])
        result = self.store.verify_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="v2",
            expected_chunk_ids=["child-a", "root-a"],
        )
        self.assertFalse(result.exact)
        self.assertEqual(("child-a",), result.metadata_mismatch_ids)

    def test_invalid_cached_pair_cannot_return_foreign_text_after_removal(self):
        root, child = self._same_text_pair("gone")
        self.cache.values = {
            "parent_chunk:child-gone": {**child, "text": None},
            "parent_chunk:root-gone": {
                **root,
                "tenant_id": "another",
                "text": "private",
            },
        }
        self.assertEqual([], self.store.get_documents_by_ids(["child-gone"]))
        self.assertNotIn("parent_chunk:child-gone", self.cache.values)

    def test_shared_body_must_still_match_the_alias_after_independent_cache_expiry(
        self,
    ):
        root, child = self._same_text_pair("a")
        self.store.upsert_documents([root, child])
        self.cache.values["parent_chunk:root-a"] = {**root, "text": "corrupt"}
        self.assertEqual([child], self.store.get_documents_by_ids(["child-a"]))
        self.assertEqual(root, self.cache.values["parent_chunk:root-a"])

    def test_upsert_persists_and_caches_complete_artifact_metadata(self):
        document = {
            "chunk_id": "version-1::doc.pdf::p1::l1::0",
            "text": "parent text",
            "filename": "doc.pdf",
            "file_type": "PDF",
            "file_path": "/tmp/doc.pdf",
            "page_number": 1,
            "parent_chunk_id": "",
            "root_chunk_id": "version-1::doc.pdf::p1::l1::0",
            "chunk_level": 1,
            "chunk_idx": 0,
            "tenant_id": "tenant-1",
            "knowledge_base_id": "kb-1",
            "document_id": "doc-1",
            "document_version_id": "version-1",
            "section_id": "section-1",
            "index_version": "index-v2",
            "acl_tags": ["team:legal"],
            "content_hash": "b" * 64,
        }

        self.assertEqual(1, self.store.upsert_documents([document]))

        with self.session_factory() as db:
            row = db.get(ParentChunk, document["chunk_id"])
            self.assertEqual("tenant-1", row.tenant_id)
            self.assertEqual("kb-1", row.knowledge_base_id)
            self.assertEqual("doc-1", row.document_id)
            self.assertEqual("version-1", row.document_version_id)
            self.assertEqual("section-1", row.section_id)
            self.assertEqual("index-v2", row.index_version)
            self.assertEqual(["team:legal"], row.acl_tags)
            self.assertEqual("b" * 64, row.content_hash)
        cached = self.cache.values[f"parent_chunk:{document['chunk_id']}"]
        self.assertEqual("version-1", cached["document_version_id"])
        self.assertEqual("b" * 64, cached["content_hash"])
        self.assertNotIn("file_path", cached)

    def test_invalid_persisted_identity_cannot_masquerade_as_a_cache_miss(self):
        row = parent_chunk("invalid")
        row.content_hash = "bad"
        with self.session_factory.begin() as db:
            db.add(row)
        with self.assertRaisesRegex(ValueError, "content_hash"):
            self.store.get_documents_by_ids(["invalid"])
        self.assertFalse(self.cache.writes)

    def test_batch_upsert_inserts_and_updates_without_a_read_per_chunk(self):
        docs = [self.store._to_dict(parent_chunk(str(i))) for i in range(10)]
        self.store.upsert_documents(docs[:5])
        for doc in docs:
            doc["text"] += " updated"

        queries = []
        event.listen(
            self.engine,
            "before_cursor_execute",
            lambda _c, _u, sql, *_: queries.append(sql),
        )
        self.assertEqual(10, self.store.upsert_documents(docs))
        self.assertEqual(1, len(queries))
        self.assertEqual(2, len(self.cache.writes))
        self.assertEqual(10, len(self.cache.writes[1]))
        self.cache.values.clear()
        self.assertEqual(
            docs, self.store.get_documents_by_ids([str(i) for i in range(10)])
        )

    def test_batch_upsert_does_not_overwrite_another_version_or_warm_on_rollback(self):
        original = self.store._to_dict(parent_chunk("same"))
        self.store.upsert_documents([original])
        for key in (
            "tenant_id",
            "knowledge_base_id",
            "document_id",
            "document_version_id",
            "index_version",
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.store.upsert_documents(
                    [
                        self.store._to_dict(parent_chunk("new")),
                        {**original, key: "different"},
                    ]
                )
        self.assertEqual(1, len(self.cache.writes))
        self.cache.values.clear()
        self.assertEqual([original], self.store.get_documents_by_ids(["same", "new"]))

    def test_get_by_ids_discards_cache_payload_without_document_version_identity(self):
        with self.session_factory() as db:
            db.add(parent_chunk("db-chunk"))
            db.commit()
        stale_payload = {"chunk_id": "stale", "text": "stale cached text"}
        self.cache.values["parent_chunk:stale"] = stale_payload

        results = self.store.get_documents_by_ids(["stale", "db-chunk"])

        self.assertEqual(["db-chunk"], [item["chunk_id"] for item in results])
        self.assertEqual("version-1", results[0]["document_version_id"])
        self.assertEqual("a" * 64, results[0]["content_hash"])
        self.assertEqual(["parent_chunk:stale"], self.cache.deleted)

    def test_mixed_hits_misses_and_repeated_ids_fetch_and_fill_once(self):
        with self.session_factory() as db:
            db.add_all([parent_chunk("a"), parent_chunk("b"), parent_chunk("c")])
            db.commit()
        self.cache.values["parent_chunk:b"] = self.store._to_dict(parent_chunk("b"))
        self.cache.values["parent_chunk:c"] = self.store._to_dict(
            parent_chunk("wrong", tenant="another-tenant")
        )

        rows = self.store.get_documents_by_ids(
            [" c ", "b", "", "b", "missing", "a", "a"]
        )
        self.assertEqual(["c", "b", "b", "a", "a"], [row["chunk_id"] for row in rows])
        self.assertTrue(all(row["tenant_id"] == "tenant-1" for row in rows))
        self.assertEqual(
            [
                [
                    "parent_chunk:c",
                    "parent_chunk:b",
                    "parent_chunk:missing",
                    "parent_chunk:a",
                ]
            ],
            self.cache.reads,
        )
        self.assertEqual(["parent_chunk:c"], self.cache.deleted)
        self.assertEqual(1, len(self.cache.writes))
        self.assertCountEqual(
            ["parent_chunk:a", "parent_chunk:c"], self.cache.writes[0]
        )

        with patch.object(
            parent_chunk_store, "SessionLocal", side_effect=AssertionError
        ):
            self.assertEqual(
                rows, self.store.get_documents_by_ids(["c", "b", "b", "a", "a"])
            )
            self.assertEqual([], self.store.get_documents_by_ids([" ", ""]))
        self.assertEqual(2, len(self.cache.reads))
        self.assertEqual(1, len(self.cache.writes))

    def test_invalid_cache_entries_must_be_invalidated_before_refill(self):
        self.cache.values["parent_chunk:a"] = ["bad shape"]
        self.cache.values["parent_chunk:b"] = {"text": "old format"}
        self.cache.fail_on_delete = "parent_chunk:b"
        with self.assertRaises(ConnectionError):
            self.store.get_documents_by_ids(["a", "b", "b"])
        self.assertEqual(["parent_chunk:a", "parent_chunk:b"], self.cache.deleted)
        self.assertFalse(self.cache.writes)

    def test_count_and_delete_are_isolated_to_exact_version_scope(self):
        rows = [
            parent_chunk("target-1"),
            parent_chunk("target-2"),
            parent_chunk("other-version", version="version-2"),
            parent_chunk("other-tenant", tenant="tenant-2"),
            parent_chunk("other-index", index="v3"),
        ]
        with self.session_factory() as db:
            db.add_all(rows)
            db.commit()
        for row in rows:
            self.cache.values[f"parent_chunk:{row.chunk_id}"] = {
                "chunk_id": row.chunk_id
            }

        count = self.store.count_by_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="v2",
        )
        deleted = self.store.delete_by_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="v2",
        )

        self.assertEqual(2, count)
        self.assertEqual(2, deleted)
        self.assertCountEqual(
            ["parent_chunk:target-1", "parent_chunk:target-2"],
            self.cache.deleted,
        )
        with self.session_factory() as db:
            self.assertIsNone(db.get(ParentChunk, "target-1"))
            self.assertIsNone(db.get(ParentChunk, "target-2"))
            self.assertIsNotNone(db.get(ParentChunk, "other-version"))
            self.assertIsNotNone(db.get(ParentChunk, "other-tenant"))
            self.assertIsNotNone(db.get(ParentChunk, "other-index"))

    def test_verify_version_checks_ids_count_and_artifact_metadata(self):
        with self.session_factory() as db:
            db.add_all([parent_chunk("chunk-1"), parent_chunk("chunk-2")])
            db.commit()

        exact = self.store.verify_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="v2",
            expected_chunk_ids=["chunk-2", "chunk-1"],
        )

        self.assertTrue(exact.exact)
        self.assertEqual(2, exact.expected_count)
        self.assertEqual(2, exact.actual_count)
        self.assertEqual((), exact.metadata_mismatch_ids)

        with self.session_factory() as db:
            row = db.get(ParentChunk, "chunk-2")
            row.content_hash = ""
            db.commit()
        mismatch = self.store.verify_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="v2",
            expected_chunk_ids=["chunk-1", "missing"],
        )

        self.assertFalse(mismatch.exact)
        self.assertEqual(("missing",), mismatch.missing_ids)
        self.assertEqual(("chunk-2",), mismatch.unexpected_ids)
        self.assertEqual(("chunk-2",), mismatch.metadata_mismatch_ids)

    def test_version_cleanup_reads_only_ids_and_invalidates_both_levels(self):
        root, child = self._same_text_pair("retiring")
        self.store.upsert_documents([root, child])
        statements = []
        event.listen(
            self.engine,
            "before_cursor_execute",
            lambda _c, _u, stmt, *_: statements.append(stmt),
        )
        deleted = self.store.delete_by_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="v2",
        )
        self.assertEqual(2, deleted)
        self.assertFalse(self.cache.values)
        self.assertNotIn("parent_chunks.text", " ".join(statements))

    def test_cache_delete_failure_keeps_db_rows_for_idempotent_retry(self):
        rows = [parent_chunk("target-1"), parent_chunk("target-2")]
        with self.session_factory() as db:
            db.add_all(rows)
            db.commit()
        for row in rows:
            self.cache.values[f"parent_chunk:{row.chunk_id}"] = {
                "chunk_id": row.chunk_id
            }
        self.cache.fail_on_delete = "parent_chunk:target-2"

        with self.assertRaises(ConnectionError):
            self.store.delete_by_version(
                tenant_id="tenant-1",
                knowledge_base_id="kb-1",
                document_id="doc-1",
                document_version_id="version-1",
                index_version="v2",
            )

        with self.session_factory() as db:
            self.assertIsNotNone(db.get(ParentChunk, "target-1"))
            self.assertIsNotNone(db.get(ParentChunk, "target-2"))

        deleted = self.store.delete_by_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="v2",
        )

        self.assertEqual(2, deleted)
        with self.session_factory() as db:
            self.assertIsNone(db.get(ParentChunk, "target-1"))
            self.assertIsNone(db.get(ParentChunk, "target-2"))

    def test_version_scope_requires_non_empty_identity(self):
        with self.assertRaises(ValueError):
            self.store.count_by_version(
                tenant_id="",
                knowledge_base_id="kb-1",
                document_id="doc-1",
                document_version_id="version-1",
            )


if __name__ == "__main__":
    unittest.main()
