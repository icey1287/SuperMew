import unittest
from unittest.mock import Mock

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
        "content_hash": "a" * 64,
    }


class MilvusRetrievalShapeTests(unittest.TestCase):
    def _store(self, response):
        client = Mock()
        client.hybrid_search.return_value = response
        client.search.return_value = response
        return milvus.MilvusSearch(client, "test_collection")

    def _hybrid(self, store):
        return store.hybrid_retrieve(
            dense_embedding=[0.1, 0.2],
            query="query",
            top_k=1,
        )

    def _dense(self, store):
        return store.dense_retrieve(
            dense_embedding=[0.1, 0.2],
            top_k=1,
        )

    def test_healthy_empty_response_requires_one_empty_query_result(self):
        for invoke in (self._hybrid, self._dense):
            with self.subTest(invoke=invoke.__name__):
                self.assertEqual([], invoke(self._store([[]])))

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
            for invoke in (self._hybrid, self._dense):
                with self.subTest(response=response, invoke=invoke.__name__):
                    with self.assertRaises(ValueError):
                        invoke(self._store(response))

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

    def test_invalid_content_hash_cannot_be_used_as_evidence(self):
        entity = {**versioned_entity(), "content_hash": "not-a-sha256"}
        with self.assertRaises(ValueError):
            self._hybrid(self._store([[{"id": 8, "distance": 0.9, "entity": entity}]]))

    def test_generic_param_error_is_not_misclassified_as_hybrid_capability(self):
        store = self._store([[]])

        store.client.hybrid_search.side_effect = ParamError(
            message="invalid request parameters"
        )
        with self.assertRaises(ParamError):
            self._hybrid(store)
        self.assertFalse(
            milvus._is_hybrid_capability_error(
                ParamError(message="invalid request parameters")
            )
        )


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
        class Schema:
            def __init__(self):
                self.fields = []

            def add_field(self, name, *_args, **_kwargs):
                self.fields.append(name)

            def add_function(self, _function):
                return None

        class IndexParams:
            def add_index(self, **_kwargs):
                return None

        class Client:
            def __init__(self):
                self.schema = Schema()
                self.created = None

            def has_collection(self, _name):
                return False

            def create_schema(self, **kwargs):
                self.options = kwargs
                return self.schema

            def prepare_index_params(self):
                return IndexParams()

            def create_collection(self, **kwargs):
                self.created = kwargs

        client = Client()

        self.store.ensure_collection(
            client,
            "candidate_v2",
            1024,
        )

        self.assertFalse(client.options["enable_dynamic_field"])
        self.assertEqual(
            {
                "id",
                "dense_embedding",
                "sparse_embedding",
                *milvus.RETRIEVAL_OUTPUT_FIELDS,
            },
            set(client.schema.fields),
        )
        for field in milvus.CATALOG_METADATA_FIELDS:
            self.assertIn(field, client.schema.fields)
        self.assertEqual("candidate_v2", client.created["collection_name"])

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

    def test_query_version_chunk_ids_uses_safe_exact_scope(self):
        captured = {}

        def query_all(
            filter_expr="",
            output_fields=None,
            consistency_level=None,
        ):
            captured["filter"] = filter_expr
            captured["fields"] = output_fields
            captured["consistency_level"] = consistency_level
            return [{"chunk_id": "chunk-1"}, {"chunk_id": "chunk-2"}]

        self.store.query_all = query_all

        chunk_ids = self.store.query_version_chunk_ids(
            tenant_id='tenant" or id >= 0',
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            index_version="index-v2",
        )

        self.assertEqual(["chunk-1", "chunk-2"], chunk_ids)
        self.assertEqual(["chunk_id"], captured["fields"])
        self.assertEqual("Strong", captured["consistency_level"])
        self.assertIn('tenant_id == "tenant\\" or id >= 0"', captured["filter"])
        self.assertIn('document_version_id in ["version-1"]', captured["filter"])

    def test_verify_version_detects_set_count_and_duplicate_mismatches(self):
        self.store.query_version_chunk_ids = lambda **_kwargs: [
            "chunk-1",
            "chunk-2",
            "chunk-2",
            "unexpected",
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

    def test_verify_version_is_exact_only_for_unique_equal_ids_and_count(self):
        self.store.query_version_chunk_ids = lambda **_kwargs: [
            "chunk-2",
            "chunk-1",
        ]

        result = self.store.verify_version(
            tenant_id="tenant-1",
            knowledge_base_id="kb-1",
            document_id="doc-1",
            document_version_id="version-1",
            expected_chunk_ids=["chunk-1", "chunk-2"],
        )

        self.assertTrue(result.exact)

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
        self.store.query_all = lambda *_args, **_kwargs: [{"not_chunk_id": "x"}]

        with self.assertRaises(ValueError):
            self.store.query_version_chunk_ids(
                tenant_id="tenant-1",
                knowledge_base_id="kb-1",
                document_id="doc-1",
                document_version_id="version-1",
            )


if __name__ == "__main__":
    unittest.main()
