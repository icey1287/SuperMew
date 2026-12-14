"""
HTML 知识库处理：编码检测、去脚本/样式、语义线性化，并按章节拆成多「页」供三层分块复用。

设计要点：
- 优先解析 <main>/<article>，否则 <body>，避免全站导航噪声。
- 将 h1–h4 与段落、列表项按文档顺序线性化，标题转为 Markdown 风格前缀。
- 若存在多个二级标题区块，按区块拆成多个 page_number，改善 chunk_id 分散与可解释性。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
from bs4.element import Comment
from langchain_core.documents import Document


def _read_html_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8")
    head = raw[:8192].decode("utf-8", errors="ignore")
    m = re.search(r'charset\s*=\s*["\']?([^"\'>\s]+)', head, re.I)
    if m:
        enc = m.group(1).strip().lower()
        if enc == "utf8":
            enc = "utf-8"
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            pass
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _strip_noise(soup: BeautifulSoup) -> None:
    for tag in soup(["script", "style", "noscript", "template", "iframe", "svg"]):
        tag.decompose()
    for c in soup.find_all(string=lambda t: isinstance(t, Comment)):
        c.extract()


def _pick_root(soup: BeautifulSoup) -> Any:
    return soup.find("main") or soup.find("article") or soup.body or soup


def _br_to_newlines(root: Any) -> None:
    for br in root.find_all("br"):
        br.replace_with("\n")


def _linearize_blocks(root: Any) -> str:
    _br_to_newlines(root)

    block_tags = [
        "h1",
        "h2",
        "h3",
        "h4",
        "p",
        "li",
        "blockquote",
        "pre",
        "td",
        "th",
        "dd",
        "dt",
        "figcaption",
    ]
    parts: list[str] = []
    for el in root.find_all(block_tags, limit=8000):
        if el.find_parent(["script", "style", "noscript"]):
            continue
        text = el.get_text(" ", strip=True)
        if not text:
            continue
        name = el.name
        if name == "h1":
            parts.append(f"\n# {text}\n")
        elif name == "h2":
            parts.append(f"\n## {text}\n")
        elif name == "h3":
            parts.append(f"\n### {text}\n")
        elif name == "h4":
            parts.append(f"\n#### {text}\n")
        else:
            parts.append(text)

    structured = "\n".join(parts).strip()
    plain = root.get_text("\n", strip=True)

    if not plain:
        return structured
    if not structured:
        return plain

    # 短文也可以有完整的章节。只有结构化提取确实漏掉正文时才退回纯文本。
    if len(structured) < 0.22 * len(plain):
        return plain
    if len(structured) < 120 and any(
        line not in structured for line in plain.splitlines()
    ):
        return plain

    return structured


def _doc_title(soup: BeautifulSoup) -> str:
    t = soup.find("title")
    if t and t.string:
        return t.string.strip()
    return ""


def _split_into_sections(linear: str, page_title: str) -> list[dict[str, Any]]:
    text = linear.strip()
    if not text:
        return []

    pieces = re.split(r"(?m)^(?=## .+$)", text)
    pieces = [p.strip() for p in pieces if p.strip()]
    # 只有一级标题的前言无法单独回答问题，把它作为各节的上下文。
    # 带正文的前言仍然独立保留，避免在每个片段里重复整段文字。
    heading = ""
    if len(pieces) > 1 and pieces[0].startswith("# ") and "\n" not in pieces[0]:
        heading = pieces.pop(0)[2:].strip()

    sections: list[dict[str, Any]] = []
    for i, block in enumerate(pieces, start=1):
        first, _, body = block.partition("\n")
        title = page_title
        prefix = ""
        if first.startswith(("# ", "## ")):
            title = first.partition(" ")[2].strip()
            prefix = f"{heading}\n{title}" if heading and heading != title else title
            block = f"{prefix}\n{body.strip()}".strip()
        sections.append({"page": i, "title": title, "text": block, "heading": prefix})
    return sections


def parse_html_file_to_sections(file_path: str | Path) -> list[dict[str, Any]]:
    path = Path(file_path)
    html = _read_html_text(path)
    soup = BeautifulSoup(html, "html.parser")
    _strip_noise(soup)
    root = _pick_root(soup)
    page_title = _doc_title(soup)
    linear = _linearize_blocks(root)
    if page_title and linear and not linear.lstrip().startswith("#"):
        linear = f"# {page_title}\n\n{linear}"
    return _split_into_sections(linear, page_title)


def load_html_for_document_loader(file_path: str, filename: str) -> list[Document]:
    """供 DocumentLoader 使用：返回 LangChain Document 列表，metadata.page 为章节序号。"""
    sections = parse_html_file_to_sections(file_path)
    docs: list[Document] = []
    for sec in sections:
        docs.append(
            Document(
                page_content=sec["text"],
                metadata={
                    "page": sec["page"],
                    "source": filename,
                    "section_title": sec["title"],
                    "heading": sec["heading"],
                },
            )
        )
    return docs
