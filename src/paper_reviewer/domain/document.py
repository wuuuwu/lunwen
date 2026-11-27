from __future__ import annotations

import hashlib
import re
import unicodedata
from enum import StrEnum

from pydantic import BaseModel, Field

# All parser/checker layers use the same bounded, whole-heading pattern.
# Parentheses may explain ordering or continuation; prose after them is not a heading.
PAPER_SUFFIXES = frozenset({".pdf", ".doc", ".docx"})
WORD_SUFFIXES = PAPER_SUFFIXES - {".pdf"}
WORD_FRONT_PARAGRAPH_LIMIT = 40

REFERENCE_HEADING_PATTERN = re.compile(
    r"^(?:(?:\d+(?:\.\d+)*)\s*)?"
    r"(?:参考文献|参考书目|参考资料|引用文献|references?|bibliography|works\s+cited)"
    r"(?:\s*[（(][^()（）\n]{1,80}[）)])?\s*[:：.]?$",
    re.I,
)

ABSTRACT_HEADING_PATTERN = re.compile(r"^(?:摘\s*要|abstract)(?:\s*[:：]|\s+|$)", re.I)
WORD_INTRO_HEADING_PATTERN = re.compile(
    r"^(?:(?:[一二三四五六七八九十]+|\d+(?:\.\d+)*)[.、 ]+)?"
    r"(?:绪论|引言|前言|introduction)\s*[:：.]?$",
    re.I,
)
WORD_TEACHER_REVIEW_LABEL = re.compile(
    r"^(?:教师评语|(?:评语|得分|评分|成绩)(?:\s*[:：]|\s*$))"
)
KEYWORDS_HEADING_PATTERN = re.compile(r"^(?:关\s*键\s*[词字]|keywords?)(?:\s*[:：]|\s+|$)", re.I)


class BlockType(StrEnum):
    TITLE = "title"
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    EQUATION = "equation"
    TABLE = "table"
    FIGURE = "figure"
    REFERENCE = "reference"


class DocumentFormat(StrEnum):
    PDF = "pdf"
    DOCX = "docx"
    DOC = "doc"


class DocumentInfo(BaseModel):
    document_id: str
    source_path: str
    sha256: str
    title: str | None = None
    embedded_title: str | None = None
    visible_title: str | None = None
    visible_title_page: int | None = Field(default=None, ge=1)
    visible_title_block_ids: list[str] | None = None
    page_count: int = Field(ge=1)
    source_format: DocumentFormat = DocumentFormat.PDF


class DocumentBlock(BaseModel):
    block_id: str
    document_id: str
    page: int = Field(ge=1)
    section_path: list[str] = Field(default_factory=list)
    block_type: BlockType = BlockType.PARAGRAPH
    text: str
    bbox: tuple[float, float, float, float] | None = None
    content_hash: str
    # The parser retains the source spelling for the local source-text map.
    # Database/checkpoint readers of older runs need not provide it.
    raw_text: str | None = None
    paragraph_number: int | None = Field(default=None, ge=1)

    @classmethod
    def create(
        cls,
        *,
        document_id: str,
        page: int,
        text: str,
        bbox: tuple[float, float, float, float] | None = None,
        section_path: list[str] | None = None,
        block_type: BlockType = BlockType.PARAGRAPH,
        paragraph_number: int | None = None,
    ) -> DocumentBlock:
        normalized = normalize_text(text)
        content_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        location = ",".join(f"{value:.2f}" for value in bbox) if bbox else ""
        if paragraph_number is not None:
            location = f"paragraph:{paragraph_number}"
        seed = f"{document_id}|{page}|{location}|{content_hash}"
        block_id = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
        return cls(
            block_id=block_id,
            document_id=document_id,
            page=page,
            section_path=section_path or [],
            block_type=block_type,
            text=normalized,
            bbox=bbox,
            content_hash=content_hash,
            raw_text=text,
            paragraph_number=paragraph_number,
        )


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip()


def normalize_display_text(text: str) -> str:
    """Repair compatibility glyphs while retaining Chinese title punctuation."""
    preserved = "，。：；！？（）《》“”‘’"  # noqa: RUF001 — preserve Chinese punctuation
    projected = "".join(
        char if char in preserved else unicodedata.normalize("NFKC", char) for char in text
    )
    return re.sub(r"\s+", " ", projected).strip()
