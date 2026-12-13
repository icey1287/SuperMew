from __future__ import annotations

import hashlib

from backend.indexing.document_loader import (
    DocumentArtifactMetadata,
    DocumentLoader,
)


def _write_html(tmp_path, body: str, *, name: str = "guide.html"):
    path = tmp_path / name
    path.write_text(f"<html><main>{body}</main></html>", encoding="utf-8")
    return path


def _loader() -> DocumentLoader:
    return DocumentLoader(
        chunk_size=600,
        chunk_overlap=100,
        max_pages=20,
        max_page_characters=20_000,
    )


def _metadata(version_id: str, *, section_id: str = "") -> DocumentArtifactMetadata:
    return DocumentArtifactMetadata(
        tenant_id=" tenant-a ",
        knowledge_base_id="kb-a",
        document_id="doc-a",
        document_version_id=version_id,
        section_id=section_id,
        acl_tags=(" reader ", "reader", "\u200b研发", "", "研发"),
        index_version="index-v3",
    )


def test_versioned_chunk_ids_are_stable_and_do_not_collide(tmp_path):
    path = _write_html(tmp_path, "<h1>Guide</h1><p>Stable content.</p>")
    loader = _loader()

    first = loader.load_document(str(path), path.name, metadata=_metadata("version-a"))
    repeated = loader.load_document(
        str(path), path.name, metadata=_metadata("version-a")
    )
    replacement = loader.load_document(
        str(path), path.name, metadata=_metadata("version-b")
    )

    first_ids = [document["chunk_id"] for document in first]
    repeated_ids = [document["chunk_id"] for document in repeated]
    replacement_ids = [document["chunk_id"] for document in replacement]
    assert first_ids == repeated_ids
    assert not set(first_ids).intersection(replacement_ids)
    assert first_ids == [
        "version-a::guide.html::p1::l1::0",
        "version-a::guide.html::p1::l2::0",
        "version-a::guide.html::p1::l3::0",
    ]


def test_every_chunk_carries_normalized_artifact_metadata_and_content_hash(tmp_path):
    path = _write_html(tmp_path, "<h1>Guide</h1><p>Stable content.</p>")

    documents = _loader().load_document(
        str(path),
        path.name,
        metadata=_metadata("version-a", section_id=" section-explicit "),
    )

    assert {document["chunk_level"] for document in documents} == {1, 2, 3}
    for document in documents:
        assert document["tenant_id"] == "tenant-a"
        assert document["knowledge_base_id"] == "kb-a"
        assert document["document_id"] == "doc-a"
        assert document["document_version_id"] == "version-a"
        assert document["section_id"] == "section-explicit"
        assert document["acl_tags"] == ["reader", "研发"]
        assert document["index_version"] == "index-v3"
        assert (
            document["content_hash"]
            == hashlib.sha256(document["text"].encode("utf-8")).hexdigest()
        )


def test_html_heading_is_context_for_sections_not_a_separate_hit(tmp_path):
    for body in ("节能模式下最长续航 135 分钟。", "节能模式下最长续航 135 分钟。" * 12):
        path = _write_html(
            tmp_path,
            f"<h1>星野系列</h1><h2>P2</h2><p>{body}</p><h2>Mini</h2><p>节能续航 180 分钟。</p>",
        )
        chunks = _loader().load_document(str(path), path.name, metadata=_metadata("v1"))
        leaves = [doc for doc in chunks if doc["chunk_level"] == 3]
        assert [doc["section_id"] for doc in leaves] == ["P2", "Mini"]
        for doc in leaves:
            assert doc["text"].count(doc["section_id"]) == 1
            assert "星野系列" in doc["text"]
            assert "分钟" in doc["text"]


def test_long_html_keeps_heading_with_the_first_passage_at_every_level(tmp_path):
    path = _write_html(
        tmp_path,
        "<h1>蓝松图书馆</h1><h2>北馆借阅规则</h2>"
        "<p>青叶阅览室周六开放时间为09:30至17:20。</p>"
        + "<p>借阅须知。请在阅读结束后将书籍归还到服务台。</p>"
        * 130,
    )
    chunks = _loader().load_document(str(path), path.name, metadata=_metadata("v1"))
    for level in (1, 2, 3):
        first = next(chunk for chunk in chunks if chunk["chunk_level"] == level)
        assert "蓝松图书馆" in first["text"]
        assert "北馆借阅规则" in first["text"]
        assert "09:30至17:20" in first["text"]


def test_unbroken_html_paragraph_does_not_leave_an_empty_heading(tmp_path):
    path = _write_html(
        tmp_path,
        "<h1>Library</h1><h2>Opening hours</h2><p>"
        + "Open from 09:30 to 17:20 on Saturday. " * 100
        + "</p>",
    )
    chunks = _loader().load_document(str(path), path.name, metadata=_metadata("v1"))
    leaves = [chunk["text"] for chunk in chunks if chunk["chunk_level"] == 3]
    assert "Opening hours" in leaves[0]
    assert "09:30" in leaves[0]
    assert sum("Opening hours" in text for text in leaves) == 1
    assert max(map(len, leaves)) <= 600
    for chunk in chunks:
        assert (
            chunk["content_hash"] == hashlib.sha256(chunk["text"].encode()).hexdigest()
        )


def test_short_html_does_not_lose_text_outside_paragraph_tags(tmp_path):
    path = _write_html(tmp_path, "<h1>库存</h1><div>0</div>")
    chunks = _loader().load_document(str(path), path.name, metadata=_metadata("v1"))
    assert "0" in chunks[-1]["text"]


def test_html_introduction_with_body_still_retrievable(tmp_path):
    path = _write_html(
        tmp_path,
        "<h1>星野系列</h1><p>全系保修一年。</p><h2>供电</h2><p>使用配套适配器。</p>",
    )
    chunks = _loader().load_document(str(path), path.name, metadata=_metadata("v1"))
    leaves = [doc for doc in chunks if doc["chunk_level"] == 3]
    assert [doc["section_id"] for doc in leaves] == ["星野系列", "供电"]
    assert "全系保修一年。" in leaves[0]["text"]


def test_section_id_prefers_source_section_then_stable_page_fallback(tmp_path):
    intro = "First section detail. " * 20
    details = "Second section detail. " * 20
    sectioned_path = _write_html(
        tmp_path,
        f"<h2>Intro</h2><p>{intro}</p><h2>Details</h2><p>{details}</p>",
        name="sectioned.html",
    )
    plain_path = _write_html(tmp_path, "<p>Without a heading.</p>", name="plain.html")
    loader = _loader()

    sectioned = loader.load_document(
        str(sectioned_path),
        sectioned_path.name,
        metadata=_metadata("version-a"),
    )
    plain = loader.load_document(
        str(plain_path),
        plain_path.name,
        metadata=_metadata("version-a"),
    )

    section_ids_by_page = {
        document["page_number"]: document["section_id"] for document in sectioned
    }
    assert section_ids_by_page == {1: "Intro", 2: "Details"}
    assert {document["section_id"] for document in plain} == {"page:1"}


def test_pdf_source_numbering_matches_the_visible_page(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import patch

    path = tmp_path / "manual.pdf"
    path.touch()
    pages = [
        SimpleNamespace(extract_text=lambda: "front"),
        SimpleNamespace(extract_text=lambda: "back"),
    ]
    with patch("pypdf.PdfReader", return_value=SimpleNamespace(pages=pages)):
        docs = _loader().load_document(str(path), path.name, metadata=_metadata("v1"))
    assert [
        (doc["page_number"], doc["text"]) for doc in docs if doc["chunk_level"] == 3
    ] == [(1, "front"), (2, "back")]


def test_spreadsheets_retain_sheet_boundaries_and_cell_values(tmp_path):
    from openpyxl import Workbook
    import pytest

    path = tmp_path / "stock.xlsx"
    book = Workbook()
    book.active.title = "在库"
    book.active.append(["名称", "库存", "地点"])
    book.active.append(["网关", 0, "南区"])
    book.create_sheet("空白")
    book.create_sheet("待运").append(["服务器", 2, "北区"])
    book.save(path)
    docs = _loader().load_document(str(path), path.name, metadata=_metadata("v1"))
    leaves = [doc for doc in docs if doc["chunk_level"] == 3]
    assert [(d["page_number"], d["section_id"]) for d in leaves] == [
        (1, "在库"),
        (3, "待运"),
    ]
    assert "网关\t0\t南区" in leaves[0]["text"]
    assert "服务器" not in leaves[0]["text"]
    assert "待运" in leaves[1]["text"]
    with pytest.raises(ValueError, match="页数超过限制"):
        DocumentLoader(max_pages=1).load_document(
            str(path), path.name, metadata=_metadata("v1")
        )


def test_docx_preserves_chinese_body_and_three_chunk_levels(tmp_path):
    from zipfile import ZipFile

    path = tmp_path / "rules.docx"
    with ZipFile(path, "w") as package:
        package.writestr(
            "word/document.xml",
            """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
        <w:body><w:p><w:r><w:t>保留原始的段落</w:t></w:r></w:p></w:body></w:document>""",
        )
    docs = _loader().load_document(str(path), path.name, metadata=_metadata("v1"))
    assert [d["chunk_level"] for d in docs] == [1, 2, 3]
    assert all(d["text"] == "保留原始的段落" and d["file_type"] == "Word" for d in docs)


def test_long_pages_keep_parent_links_level_numbers_and_document_order(tmp_path):
    body = "".join(f"第{i}段介绍计算机网络的常见结构。" for i in range(420))
    path = _write_html(tmp_path, f"<h2>甲</h2><p>{body}</p><h2>乙</h2><p>{body}</p>")
    docs = _loader().load_document(str(path), path.name, metadata=_metadata("v1"))
    assert [d["chunk_idx"] for d in docs] == list(range(len(docs)))
    seen = {}
    counters = {}
    for doc in docs:
        level = doc["chunk_level"]
        scope = doc["page_number"], level
        number = counters.get(scope, 0)
        assert doc["chunk_id"] == f"v1::guide.html::p{scope[0]}::l{level}::{number}"
        counters[scope] = number + 1
        if level == 1:
            assert doc["parent_chunk_id"] == ""
            assert doc["root_chunk_id"] == doc["chunk_id"]
        else:
            parent = seen[doc["parent_chunk_id"]]
            assert parent["chunk_level"] == level - 1
            assert parent["root_chunk_id"] == doc["root_chunk_id"]
            assert doc["text"] in parent["text"]
        seen[doc["chunk_id"]] = doc
    assert all(counters[page, level] > 1 for page in (1, 2) for level in (1, 2, 3))
