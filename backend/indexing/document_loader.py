"""文档加载和分片服务"""

import hashlib
import re
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from backend.core.settings import get_settings

# 编译非打印 C0/C1 控制字符的正则（保留常规排版字：\t, \n, \r）
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# 编译零宽字符和不可见格式化控制字符（零宽空白、BOM 标记、左右强排标志等）
_INVISIBLE_CHAR_RE = re.compile(r"[\u200b-\u200d\ufeff\u200f\u202a-\u202e]")


def sanitize_text(text: str) -> str:
    """
    企业级标准文本净化器 (Text Sanitizer)。
    1. 规范化 (Normalization)：统一转换为标准 NFC 格式，合并分离变音符和音调，确保多端字符表示合一。
    2. 剔除/替换不合法及不可见字节：过滤 NUL (0x00) 空字节、零宽字符、BOM 标签和不可见强排标记。
    3. 清洗非打印字符及乱码：剔除 C0/C1 控制符号，剥离 Unicode PUA 私有使用区乱码符号。
    4. 编码收敛防爆：利用 utf-8 ignore 安全剥离任何不完整的、孤立的 UTF-16 代理项（Surrogates）。
    """
    if not text:
        return ""

    # 1. 规范化为 Unicode NFC 格式
    text = unicodedata.normalize("NFC", text)

    # 2. 清除不可见零宽字符、BOM 及格式控制符
    text = _INVISIBLE_CHAR_RE.sub("", text)

    # 3. 清洗非打印控制符及 PUA 乱码框区字符
    text = _CONTROL_CHAR_RE.sub("", text)
    text = re.sub(r"[\ue000-\uf8ff]", "", text)

    # 剥离孤立的 UTF-16 代理项。
    return text.encode("utf-8", "ignore").decode("utf-8")


def _normalize_metadata_text(value: object) -> str:
    if value is None:
        return ""
    return sanitize_text(str(value)).strip()


def _normalize_acl_tags(values: Sequence[str] | str | None) -> list[str]:
    candidates: Sequence[str]
    if values is None:
        candidates = ()
    elif isinstance(values, str):
        candidates = (values,)
    else:
        candidates = values

    normalized: list[str] = []
    seen: set[str] = set()
    for value in candidates:
        tag = _normalize_metadata_text(value)
        if not tag or tag in seen:
            continue
        seen.add(tag)
        normalized.append(tag)
    return normalized


@dataclass(frozen=True, slots=True)
class DocumentArtifactMetadata:
    """一次版本化入库所需的稳定文档身份与访问范围。"""

    tenant_id: str
    knowledge_base_id: str
    document_id: str
    document_version_id: str
    section_id: str = ""
    acl_tags: Sequence[str] = ()
    index_version: str = "v1"

    def __post_init__(self) -> None:
        for field_name in (
            "tenant_id",
            "knowledge_base_id",
            "document_id",
            "document_version_id",
            "section_id",
            "index_version",
        ):
            object.__setattr__(
                self,
                field_name,
                _normalize_metadata_text(getattr(self, field_name)),
            )
        for field_name in (
            "tenant_id",
            "knowledge_base_id",
            "document_id",
            "document_version_id",
            "index_version",
        ):
            if not getattr(self, field_name):
                raise ValueError(f"{field_name} must be a non-empty string")
        object.__setattr__(self, "acl_tags", tuple(_normalize_acl_tags(self.acl_tags)))


class DocumentLoader:
    """文档加载和分片服务"""

    def __init__(
        self,
        chunk_size: int = 800,
        chunk_overlap: int = 100,
        *,
        max_pages: int | None = None,
        max_page_characters: int | None = None,
    ):
        storage_settings = get_settings().storage
        self.max_pages = max_pages or storage_settings.max_document_pages
        self.max_page_characters = (
            max_page_characters or storage_settings.max_page_characters
        )
        # 大段保留上下文，中段供自动合并，叶子参与向量与全文检索。
        self._levels = (
            (max(2000, chunk_size * 3), max(400, chunk_overlap * 3)),
            (max(1000, chunk_size * 2), max(200, chunk_overlap * 2)),
            (max(600, chunk_size), max(100, chunk_overlap)),
        )

    @staticmethod
    def _build_chunk_id(
        filename: str,
        page_number: int,
        level: int,
        index: int,
        document_version_id: str = "",
    ) -> str:
        chunk_path = f"{filename}::p{page_number}::l{level}::{index}"
        if not document_version_id:
            raise ValueError("document_version_id must not be empty")
        return f"{document_version_id}::{chunk_path}"

    @staticmethod
    def _content_hash(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @staticmethod
    def _artifact_metadata_for_page(
        raw_metadata: dict,
        metadata: DocumentArtifactMetadata,
        page_number: int,
    ) -> dict:
        tenant_id = metadata.tenant_id
        knowledge_base_id = metadata.knowledge_base_id
        document_id = metadata.document_id
        document_version_id = metadata.document_version_id
        index_version = metadata.index_version
        acl_tags = list(metadata.acl_tags)
        explicit_section_id = metadata.section_id

        section_id = (
            explicit_section_id
            or _normalize_metadata_text(raw_metadata.get("section_id"))
            or _normalize_metadata_text(raw_metadata.get("section_title"))
            or f"page:{page_number}"
        )
        return {
            "tenant_id": tenant_id,
            "knowledge_base_id": knowledge_base_id,
            "document_id": document_id,
            "document_version_id": document_version_id,
            "section_id": section_id,
            "acl_tags": acl_tags,
            "index_version": index_version,
        }

    def _split_page_to_three_levels(
        self, text: str, base_doc: dict, start_index: int, *, heading: str = ""
    ) -> list[dict]:
        """按先父后子的顺序输出，ID 的序号逐页逐层计数，chunk_idx 在整份文件内连续。"""
        # 标题和正文分开切，避免长章节切出只含标题的检索结果。
        # 每层首块还原标题，确保正文步长至少有一个重叠区。超长标题按普通文本切分。
        prefix = f"{heading}\n" if heading else ""
        if not text.startswith(prefix) or any(
            len(prefix) + 2 * overlap > size for size, overlap in self._levels
        ):
            prefix = ""
        splitters = [
            RecursiveCharacterTextSplitter(
                chunk_size=size - len(prefix),
                chunk_overlap=overlap,
                separators=["\n\n", "。", "！", "？", "\n", "，", "、", " ", ""],
            )
            for size, overlap in self._levels
        ]
        chunks = []
        counters = [0] * len(splitters)

        def visit(source: str, depth: int, parent_id: str, root_id: str) -> None:
            level = depth + 1
            for part in splitters[depth].split_text(source):
                part = part.strip()
                if not part:
                    continue
                chunk_id = self._build_chunk_id(
                    base_doc["filename"],
                    base_doc["page_number"],
                    level,
                    counters[depth],
                    base_doc["document_version_id"],
                )
                chunk_text = prefix + part if counters[depth] == 0 else part
                counters[depth] += 1
                chunks.append(
                    {
                        **base_doc,
                        "text": chunk_text,
                        "chunk_id": chunk_id,
                        "parent_chunk_id": parent_id,
                        "root_chunk_id": root_id or chunk_id,
                        "chunk_level": level,
                        "chunk_idx": start_index + len(chunks),
                        "content_hash": self._content_hash(chunk_text),
                    }
                )
                if level < len(splitters):
                    visit(part, depth + 1, chunk_id, root_id or chunk_id)

        visit(text.removeprefix(prefix), 0, "", "")
        return chunks

    def load_document(
        self,
        file_path: str,
        filename: str,
        *,
        metadata: DocumentArtifactMetadata,
    ) -> list[dict]:
        documents: list[dict] = []
        for index, (kind, page) in enumerate(_read_pages(file_path, filename), start=1):
            if index > self.max_pages:
                raise ValueError(f"文档页数超过限制（最多 {self.max_pages} 页）")
            content = sanitize_text(page.page_content.strip())
            if len(content) > self.max_page_characters:
                raise ValueError(
                    f"单页字符数超过限制（最多 {self.max_page_characters} 字符）"
                )
            number = page.metadata.get("page", index)
            base_doc = {
                "filename": sanitize_text(filename),
                "file_path": sanitize_text(file_path),
                "file_type": kind,
                "page_number": number,
                **self._artifact_metadata_for_page(page.metadata, metadata, number),
            }
            documents.extend(
                self._split_page_to_three_levels(
                    content,
                    base_doc,
                    len(documents),
                    heading=sanitize_text(page.metadata.get("heading", "")),
                )
            )
        return documents


def _read_pages(file_path: str, filename: str) -> Iterator[tuple[str, Document]]:
    """按需加载解析库。PDF 按可见页码，Excel 按工作表，HTML 按章节定位。"""
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader

        with open(file_path, "rb") as source:
            for page in PdfReader(source).pages:
                yield "PDF", Document(page_content=page.extract_text() or "")
    elif suffix == ".docx":
        import docx2txt

        yield (
            "Word",
            Document(page_content=docx2txt.process(file_path), metadata={"page": 0}),
        )
    elif suffix == ".doc":
        from legacy_doc import extract_text

        yield (
            "Word",
            Document(
                page_content=extract_text(Path(file_path).read_bytes()).text,
                metadata={"page": 0},
            ),
        )
    elif suffix in {".xlsx", ".xls"}:
        from python_calamine import CalamineWorkbook

        with CalamineWorkbook.from_path(file_path) as book:
            for name in book.sheet_names:
                sheet = book.get_sheet_by_name(name)
                rows = (
                    "\t".join(_cell_text(cell) for cell in row).rstrip()
                    for row in sheet.iter_rows()
                )
                body = "\n".join(row for row in rows if row)
                yield (
                    "Excel",
                    Document(
                        page_content=f"{name}\n{body}" if body else "",
                        metadata={"section_title": name},
                    ),
                )
    elif suffix in {".html", ".htm"}:
        from backend.indexing.html_processor import load_html_for_document_loader

        for section in load_html_for_document_loader(file_path, filename):
            yield "HTML", section
    else:
        raise ValueError(f"不支持的文件类型: {filename}")


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)
