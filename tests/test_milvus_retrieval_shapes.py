import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock, patch

from pymilvus.exceptions import ParamError
from pymilvus.grpc_gen import schema_pb2

from backend.indexing import milvus_client as milvus


def versioned_entity():
    return {
        "text": "versioned evidence",
        "filename": "guide.md",
        "file_type": "markdown",
        "page_number": 1,
        "chunk_id": "version-1::guide.md::p1::l3::0",
        "parent_chunk_id": "parent",
        "root_chunk_id": "root",
        "chunk_level": 3,
        "chunk_idx": 0,
        "tenant_id": "tenant-1",
        "knowledge_base_id": "kb-1",
        "document_id": "doc-1",
        "document_version_id": "version-1",
        "section_id": "section-1",
        "acl_tags": ["team:legal"],
        "index_version": "index-v2",
    }


class MilvusRetrievalShapeTests(unittest.TestCase):
    def _store(self, response):
        client = Mock()
        client.hybrid_search.return_value = response
        store = milvus.MilvusStore().with_collection("test_collection")
        store.client = Mock(return_value=client)
        return store

    def _hybrid(self, store):
        return store.hybrid_retrieve(
            dense_embedding=[0.1, 0.2],
            query="query",
            top_k=1,
        )

    def test_parallel_collections_share_one_client_until_shutdown(self):
        store = milvus.MilvusStore()
        start = Barrier(4)
        overlap = Barrier(4)

        def query(name):
            start.wait(timeout=3)
            return self._hybrid(store.with_collection(name))

        def search(**_):
            overlap.wait(timeout=3)
            return [[]]

        with patch.object(milvus, "MilvusClient") as connect:
            client = connect.return_value
            client.hybrid_search.side_effect = search
            names = ["first", "second", "third", "fourth"]
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual([[], [], [], []], list(pool.map(query, names)))
            connect.assert_called_once()
            self.assertCountEqual(
                names,
                [
                    call.kwargs["collection_name"]
                    for call in client.hybrid_search.call_args_list
                ],
            )
            client.close.assert_not_called()
            store.close()
            store.close()
            client.close.assert_called_once()

    def test_failed_connection_is_not_cached_and_new_lifespan_reopens(self):
        store = milvus.MilvusStore()
        first, second = Mock(), Mock()
        first.hybrid_search.return_value = second.hybrid_search.return_value = [[]]
        with patch.object(
            milvus, "MilvusClient", side_effect=[TimeoutError, first, second]
        ):
            with self.assertRaises(TimeoutError):
                self._hybrid(store)
            self.assertEqual([], self._hybrid(store))
            store.close()
            self.assertEqual([], self._hybrid(store))
            store.close()
        first.close.assert_called_once()
        second.close.assert_called_once()

    def test_connect_and_search_share_the_query_deadline(self):
        store = milvus.MilvusStore()
        client = Mock()
        clock = Mock(return_value=10.0)

        def connect(**kwargs):
            self.assertLessEqual(kwargs["timeout"], 1.0)
            clock.return_value = 11.1
            return client

        with (
            patch.object(milvus, "MilvusClient", side_effect=connect),
            patch.object(milvus, "monotonic", clock),
            self.assertRaises(TimeoutError),
        ):
            store.hybrid_retrieve([0.1], "query", timeout=1.0)
        client.hybrid_search.assert_not_called()
        store.close()

    def test_healthy_empty_response_requires_one_empty_query_result(self):
        self.assertEqual([], self._hybrid(self._store([[]])))

    def test_malformed_outer_and_hit_shapes_raise_instead_of_becoming_empty(self):
        malformed = [
            {},
            [],
            [{}],
            [[{}]],
            [[{"id": 1, "distance": 0.2, "entity": "not-a-record"}]],
            [
                [
                    {
                        "id": 1,
                        "distance": float("nan"),
                        "entity": {"text": "x", "chunk_id": "c1"},
                    }
                ]
            ],
        ]
        for response in malformed:
            with self.subTest(response=response), self.assertRaises(ValueError):
                self._hybrid(self._store(response))

    def test_versioned_hit_preserves_only_requested_fields(self):
        entity = versioned_entity()
        hit = {"id": 8, "distance": 0.9, "entity": {**entity, "private": "hidden"}}
        self.assertEqual(
            [{**entity, "id": 8, "score": 0.9}],
            self._hybrid(self._store([[hit]])),
        )

    def test_milvus_array_keeps_acl_tags_as_serializable_strings(self):
        entity = versioned_entity()
        entity["acl_tags"] = schema_pb2.StringArray(data=["team:legal", "public"]).data
        hit = {"id": 8, "distance": 0.9, "entity": entity}
        result = self._hybrid(self._store([[hit]]))[0]
        self.assertIsInstance(result["acl_tags"], list)
        self.assertEqual(["team:legal", "public"], result["acl_tags"])

    def test_incomplete_identity_never_gets_synthetic_defaults(self):
        for field in (*milvus.CATALOG_METADATA_FIELDS, "filename", "chunk_id"):
            for value in (None, "", " "):
                entity = versioned_entity()
                if value is None:
                    del entity[field]
                else:
                    entity[field] = value
                hit = {"id": 8, "distance": 0.9, "entity": entity}
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaises(ValueError),
                ):
                    self._hybrid(self._store([[hit]]))

    def test_catalog_projection_requires_only_document_scope_and_access(self):
        self.assertCountEqual(
            [
                "tenant_id",
                "knowledge_base_id",
                "document_id",
                "document_version_id",
                "section_id",
                "acl_tags",
                "index_version",
            ],
            milvus.CATALOG_METADATA_FIELDS,
        )
        self.assertCountEqual(versioned_entity(), milvus.RETRIEVAL_OUTPUT_FIELDS)

    def test_invalid_hybrid_parameters_propagate(self):
        store = self._store([[]])
        store.client().hybrid_search.side_effect = ParamError(
            message="invalid request parameters"
        )
        with self.assertRaises(ParamError):
            self._hybrid(store)


class MilvusVersionPrimitiveTests(unittest.TestCase):
    def setUp(self):
        self.store = milvus.MilvusStore(
            milvus.MilvusSettings(
                host="localhost",
                port="19530",
                collection_name="base_catalog_v1",
                uri="http://localhost:19530",
                timeout=1.0,
            )
        )

    def test_with_collection_preserves_settings_without_mutating_base_store(self):
        candidate = self.store.with_collection("candidate_v2")

        self.assertEqual("base_catalog_v1", self.store.collection_name)
        self.assertEqual("candidate_v2", candidate.collection_name)
        self.assertEqual(self.store._settings.uri, candidate._settings.uri)

    def test_versioned_collection_schema_declares_catalog_metadata_fields(self):
        client = Mock(
            create_schema=milvus.MilvusClient.create_schema,
            prepare_index_params=milvus.MilvusClient.prepare_index_params,
        )
        client.has_collection.return_value = False
        self.store.ensure_collection(client, "candidate_v2", 384)

        created = client.create_collection.call_args.kwargs
        self.assertEqual("candidate_v2", created["collection_name"])
        schema = created["schema"]
        fields = {field.name: field for field in schema.fields}
        self.assertFalse(schema.enable_dynamic_field)
        self.assertEqual(
            {
                "id",
                "dense_embedding",
                "sparse_embedding",
                *milvus.RETRIEVAL_OUTPUT_FIELDS,
            },
            fields.keys(),
        )
        self.assertEqual(384, fields["dense_embedding"].params["dim"])
        params = fields["text"].params
        self.assertTrue(params["enable_analyzer"])
        self.assertEqual({"type": "chinese"}, json.loads(params["analyzer_params"]))
        self.assertFalse(params.get("enable_match"))
        (function,) = schema.functions
        self.assertEqual(milvus.FunctionType.BM25, function.type)
        self.assertEqual(["text"], function.input_field_names)
        self.assertEqual(["sparse_embedding"], function.output_field_names)
        indexes = {idx.field_name: idx.to_dict() for idx in created["index_params"]}
        self.assertEqual("BM25", indexes["sparse_embedding"]["metric_type"])
        self.assertNotIn("drop_ratio_build", indexes["sparse_embedding"])

    def test_existing_versioned_collection_must_have_explicit_schema(self):
        class Client:
            def has_collection(self, _name):
                return True

            def describe_collection(self, _name):
                return {"fields": [{"name": "id"}, {"name": "chunk_id"}]}

        with self.assertRaisesRegex(RuntimeError, "missing fields"):
            self.store.ensure_collection(
                Client(),
                "candidate_v2",
                1024,
            )

    def test_small_version_uses_one_strong_query_in_exact_scope(self):
        client = Mock()
        client.query.return_value = [{"chunk_id": "chunk-1"}, {"chunk_id": "chunk-2"}]
        self.store.client = Mock(return_value=client)

        result = self.store.verify_version(
            expected_chunk_ids=["chunk-1", "chunk-2"],
            tenant_id='tenant" or id >= 0',
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="index-v2",
        )

        self.assertTrue(result.exact)
        client.query.assert_called_once()
        client.query_iterator.assert_not_called()
        captured = client.query.call_args.kwargs
        self.assertEqual(["chunk_id"], captured["output_fields"])
        self.assertEqual("Strong", captured["consistency_level"])
        self.assertIn('tenant_id == "tenant\\" or id >= 0"', captured["filter"])
        self.assertIn('document_version_id in ["version-1"]', captured["filter"])

    @patch.object(milvus, "QUERY_MAX_LIMIT", 2)
    def test_full_query_window_restarts_from_one_iterator_snapshot(self):
        client = Mock()
        self.store.client = Mock(return_value=client)
        client.query.side_effect = [[{"chunk_id": "previous"}] * 2]
        iterator = client.query_iterator.return_value
        iterator.next.side_effect = [
            [{"chunk_id": "a"}, {"chunk_id": "b"}],
            [{"chunk_id": "a"}],
            [],
        ]
        result = self.store.verify_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="index-v2",
            expected_chunk_ids=["a"],
        )
        self.assertEqual(3, result.actual_count)
        self.assertEqual(("a",), result.duplicate_ids)
        self.assertEqual(("b",), result.unexpected_ids)
        args = client.query_iterator.call_args.kwargs
        for field in (
            "filter",
            "collection_name",
            "output_fields",
            "consistency_level",
        ):
            self.assertEqual(client.query.call_args.kwargs[field], args[field])
        iterator.close.assert_called_once()

    @patch.object(milvus, "QUERY_MAX_LIMIT", 1)
    def test_version_iterator_is_closed_on_partial_read_error(self):
        client = Mock()
        self.store.client = Mock(return_value=client)
        iterator = client.query_iterator.return_value
        iterator.next.side_effect = [[{"chunk_id": "a"}], TimeoutError("page 2")]

        with self.assertRaisesRegex(TimeoutError, "page 2"):
            self.store.verify_version(
                expected_chunk_ids=["a"],
                tenant_id="tenant-1",
                knowledge_base_id="kb-1",
                document_id="doc-1",
                document_version_id="version-1",
            )
        client.query.assert_not_called()
        iterator.close.assert_called_once()

    def test_verify_version_detects_set_count_and_duplicate_mismatches(self):
        self.store.client = Mock()
        self.store.client().query.return_value = [
            {"chunk_id": name}
            for name in ("chunk-1", "chunk-2", "chunk-2", "unexpected")
        ]

        result = self.store.verify_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="index-v2",
            expected_chunk_ids=["chunk-1", "chunk-2", "missing"],
        )

        self.assertFalse(result.exact)
        self.assertEqual(("missing",), result.missing_ids)
        self.assertEqual(("unexpected",), result.unexpected_ids)
        self.assertEqual(("chunk-2",), result.duplicate_ids)
        self.assertEqual(3, result.expected_count)
        self.assertEqual(4, result.actual_count)

    def test_invalid_manifest_is_rejected_before_querying_milvus(self):
        self.store.client = Mock(side_effect=AssertionError)
        for ids in (["x", "x"], ["blank", " "], ["x", None]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.store.verify_version(
                    tenant_id="tenant-1",
                    knowledge_base_id="kb-1",
                    document_id="doc-1",
                    document_version_id="version-1",
                    expected_chunk_ids=iter(ids),
                )

    def test_verify_version_is_exact_only_for_unique_equal_ids_and_count(self):
        self.store.client = Mock()
        self.store.client().query.return_value = [
            {"chunk_id": "chunk-2"},
            {"chunk_id": "chunk-1"},
        ]

        result = self.store.verify_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            expected_chunk_ids=["chunk-1", "chunk-2"],
        )

        self.assertTrue(result.exact)

    def test_mutations_respect_the_storage_timeout(self):
        client = Mock()
        self.store.client = Mock(return_value=client)
        self.store.insert([{"chunk_id": "chunk-1"}])
        self.store.delete("document_id == 'doc-1'")
        self.assertEqual(client.insert.call_args.kwargs["timeout"], 1.0)
        self.assertEqual(client.delete.call_args.kwargs["timeout"], 1.0)

    def test_delete_by_version_returns_count_and_keeps_scope_isolated(self):
        captured = {}

        def delete(expression):
            captured["filter"] = expression
            return {"delete_count": 3}

        self.store.delete = delete
        deleted = self.store.delete_by_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="index-v2",
        )

        self.assertEqual(3, deleted)
        self.assertIn('tenant_id == "tenant-1"', captured["filter"])
        self.assertIn('knowledge_base_id == "kb-1"', captured["filter"])
        self.assertIn('document_id == "doc-1"', captured["filter"])
        self.assertIn('document_version_id in ["version-1"]', captured["filter"])
        self.assertIn('index_version == "index-v2"', captured["filter"])

    def test_version_query_rejects_malformed_rows(self):
        self.store.client = Mock()
        self.store.client().query.return_value = [{"not_chunk_id": "x"}]

        with self.assertRaises(ValueError):
            self.store.verify_version(
                expected_chunk_ids=["a"],
                tenant_id="tenant-1",
                knowledge_base_id="kb-1",
                document_id="doc-1",
                document_version_id="version-1",
            )


if __name__ == "__main__":
    unittest.main()
