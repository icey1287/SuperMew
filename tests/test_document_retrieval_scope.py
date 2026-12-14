from __future__ import annotations

import pytest

from backend.documents.retrieval import DocumentRetrievalScope


class FakeCatalog:
    def __init__(self, versions):
        self.versions = versions
        self.calls = []

    def published_versions(self, **kwargs):
        self.calls.append(kwargs)
        return self.versions


def test_snapshot_keeps_original_filter_after_publish():
    catalog = FakeCatalog([("manuals", "version-v1")])
    scope = DocumentRetrievalScope(catalog)
    before = scope.resolve(tenant_id="default")
    catalog.versions = [("manuals", "version-v2")]
    after = scope.resolve(tenant_id="default")
    assert "version-v1" in before.targets[0].filter_expr
    assert "version-v2" not in before.targets[0].filter_expr
    assert "version-v2" in after.targets[0].filter_expr
    assert "version-v1" not in after.targets[0].filter_expr


def test_targets_are_grouped_by_collection_and_exact_version_identity():
    catalog = FakeCatalog(
        [
            ("embeddings_collection_catalog_v1", "version-1"),
            ("embeddings_collection_catalog_v1", "version-2"),
            ("archive_catalog_v1", "version-3"),
        ]
    )

    snapshot = DocumentRetrievalScope(catalog).resolve(
        tenant_id="tenant-a",
        leaf_chunk_level=3,
    )

    assert [target.collection_name for target in snapshot.targets] == [
        "archive_catalog_v1",
        "embeddings_collection_catalog_v1",
    ]
    archive, current = snapshot.targets
    assert "version-3" in archive.filter_expr
    assert "version-1" not in archive.filter_expr
    assert "version-1" in current.filter_expr and "version-2" in current.filter_expr
    assert "version-3" not in current.filter_expr
    assert 'tenant_id == "tenant-a"' in current.filter_expr
    assert "chunk_level == 3" in current.filter_expr
    assert catalog.calls == [{"tenant_id": "tenant-a", "knowledge_base_id": None}]


def test_catalog_failure_is_not_converted_to_empty_scope():
    class BrokenCatalog(FakeCatalog):
        def published_versions(self, **_kwargs):
            raise RuntimeError("postgres unavailable")

    with pytest.raises(RuntimeError, match="postgres unavailable"):
        DocumentRetrievalScope(BrokenCatalog([])).resolve(tenant_id="default")


def test_invalid_collection_name_fails_closed():
    catalog = FakeCatalog([("bad-name", "version-1")])

    with pytest.raises(ValueError, match="invalid Milvus collection"):
        DocumentRetrievalScope(catalog).resolve(tenant_id="default")


def test_scope_requires_an_explicit_nonempty_tenant():
    scope = DocumentRetrievalScope(FakeCatalog([]))

    with pytest.raises(TypeError, match="tenant_id"):
        scope.resolve()
    with pytest.raises(ValueError, match="tenant_id"):
        scope.resolve(tenant_id=" ")
