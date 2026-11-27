"""Local text extraction for WordprocessingML and Word 97–2003 documents."""

from __future__ import annotations

import hashlib
import io
import re
import struct
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from itertools import pairwise
from pathlib import Path
from typing import Any

import olefile  # type: ignore[import-untyped]
from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from paper_reviewer.adapters.documents.office_archive import preflight_office_archive
from paper_reviewer.domain.document import (
    ABSTRACT_HEADING_PATTERN,
    KEYWORDS_HEADING_PATTERN,
    REFERENCE_HEADING_PATTERN,
    WORD_FRONT_PARAGRAPH_LIMIT,
    WORD_INTRO_HEADING_PATTERN,
    WORD_TEACHER_REVIEW_LABEL,
    BlockType,
    DocumentBlock,
    DocumentFormat,
    DocumentInfo,
    normalize_display_text,
    normalize_text,
)
from paper_reviewer.ports.document_parser import ParsedDocument

_OLE_MAGIC = bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1")
_MAX_WORD_BYTES = 100 * 1024 * 1024
_UNMAPPED_ANSI_BYTES = {
    **{0xDC00 + value: value for value in (0x81, 0x8D, 0x8F, 0x90, 0x9D)},
    0x20AC: 0x80,
    0x017D: 0x8E,
    0x017E: 0x9E,
}
_TITLE_LABEL = re.compile(r"^(?:(?:课程|结课)?论文)?(?:题目|标题|题名)\s*[:：]?\s*")
_COVER_LABEL = re.compile(
    r"^(?:学生姓名|姓名|作者|学号|学院|年级|班级|专业|课程名称|任课教师|指导教师|"
    r"教师评语|评语|得分|评分|成绩|考核要求|考核方式|考核方法)\s*[:：]?",
)
_GENERIC_TITLE = re.compile(r"(?:课程|结课|期末|毕业)?(?:论文|报告|作业)(?:封面)?$")
_SECTION_HEADING = re.compile(
    r"^(?:附录|致谢|appendix\b|acknowledg|绪论|引言|前言|introduction\b|"
    r"[一二三四五六七八九十]+[、.]|\d+(?:\.\d+)*[.、 ]+\D)",
    re.I,
)

_BODY_CONTAINERS = {
    qn(f"w:{tag}"): tag for tag in (
        "tbl", "tr", "tc", "sdt", "sdtContent", "customXml", "ins", "moveTo",
    )
}
_P = qn("w:p")


class WordErrorReason(StrEnum):
    UNREADABLE = "无法读取 Word 文件，请检查文件是否存在或可访问。"
    INVALID = "Word 文件已损坏或内容不是受支持的 Word 格式。"
    ENCRYPTED = "Word 文件受密码保护，请解除密码保护后重试。"
    NO_TEXT = "Word 文件没有可读取的正文文字。"
    UNSUPPORTED = "Word 文件包含受限制的内容或使用了不受支持的旧版格式。"
    TOO_LARGE = "Word 文件超过 100 MiB。"


class WordParseError(ValueError):
    def __init__(self, reason: WordErrorReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, slots=True)
class _WordParagraph:
    text: str
    style: str = ""
    in_table: bool = False


def parse_word(path: Path) -> ParsedDocument:
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_WORD_BYTES + 1)
    except OSError as error:
        raise WordParseError(WordErrorReason.UNREADABLE) from error
    if len(raw) > _MAX_WORD_BYTES:
        raise WordParseError(WordErrorReason.TOO_LARGE)
    if raw.startswith(_OLE_MAGIC):
        source_format = DocumentFormat.DOC
        paragraphs = [_WordParagraph(text) for text in _read_binary_word(raw)]
    elif zipfile.is_zipfile(io.BytesIO(raw)):
        source_format = DocumentFormat.DOCX
        paragraphs = _read_docx(raw)
    else:
        raise WordParseError(WordErrorReason.INVALID)
    paragraphs = [paragraph for paragraph in paragraphs if normalize_text(paragraph.text)]
    if not paragraphs:
        raise WordParseError(WordErrorReason.NO_TEXT)

    file_hash = hashlib.sha256(raw).hexdigest()
    document_id = file_hash[:24]
    title_index = _title_index(paragraphs)
    headings: list[str] = []
    blocks: list[DocumentBlock] = []
    for index, paragraph in enumerate(paragraphs):
        text = normalize_text(paragraph.text)
        if index == title_index:
            kind = BlockType.TITLE
            headings.clear()
        elif _is_heading(paragraph, text):
            kind = BlockType.HEADING
            headings = [text]
        elif paragraph.in_table:
            kind = BlockType.TABLE
        else:
            kind = BlockType.PARAGRAPH
        blocks.append(
            DocumentBlock.create(
                document_id=document_id,
                page=1,  # Internal evidence schema; Word locations use paragraph_number.
                text=paragraph.text,
                section_path=headings.copy(),
                block_type=kind,
                paragraph_number=index + 1,
            )
        )

    title_block = blocks[title_index] if title_index is not None else None
    title = _title_text(title_block.raw_text or title_block.text) if title_block else None
    return ParsedDocument(
        info=DocumentInfo(
            document_id=document_id,
            source_path=str(path.resolve()),
            sha256=file_hash,
            title=title,
            visible_title=title,
            visible_title_page=1 if title else None,
            visible_title_block_ids=[title_block.block_id] if title_block else None,
            page_count=1,
            source_format=source_format,
        ),
        blocks=blocks,
    )


def _read_docx(raw: bytes) -> list[_WordParagraph]:
    try:
        preflight_office_archive(raw, required_entry="word/document.xml")
        document = Document(io.BytesIO(raw))
        return list(_docx_paragraphs(document.element.body, document))
    except ValueError as error:
        message = str(error)
        if "加密" in message:
            raise WordParseError(WordErrorReason.ENCRYPTED) from error
        if any(reason in message for reason in ("宏", "上限", "过多", "安全限制")):
            raise WordParseError(WordErrorReason.UNSUPPORTED) from error
        raise WordParseError(WordErrorReason.INVALID) from error
    except Exception as error:
        # ZIP, OPC relationships, and XML parsing expose different error classes.
        # Only a fixed parser message can be returned to users or batch logs.
        raise WordParseError(WordErrorReason.INVALID) from error


def _docx_paragraphs(
    parent: Any, document: Any, *, in_table: bool = False
) -> Iterator[_WordParagraph]:
    for child in parent:
        if child.tag == _P:
            paragraph = Paragraph(child, document)
            style = paragraph.style
            yield _WordParagraph(paragraph.text, style.style_id if style else "", in_table)
        elif (kind := _BODY_CONTAINERS.get(child.tag)) is not None:
            yield from _docx_paragraphs(child, document, in_table=in_table or kind == "tbl")


def _title_text(text: str) -> str:
    return _TITLE_LABEL.sub("", normalize_display_text(text)).strip()


def _title_index(paragraphs: list[_WordParagraph]) -> int | None:
    front = paragraphs[:WORD_FRONT_PARAGRAPH_LIMIT]
    abstract = next(
        (i for i, p in enumerate(front) if ABSTRACT_HEADING_PATTERN.match(normalize_text(p.text))),
        None,
    )
    first_section = next(
        (
            i for i, paragraph in enumerate(front)
            if WORD_INTRO_HEADING_PATTERN.fullmatch(normalize_text(paragraph.text))
        ),
        len(front),
    )
    limit = min(abstract if abstract is not None else len(front), first_section)
    review = max(
        (
            i for i, p in enumerate(front[:limit])
            if WORD_TEACHER_REVIEW_LABEL.match(normalize_text(p.text))
        ),
        default=-1,
    )
    candidates = [
        (i, p) for i, p in enumerate(front[:limit])
        if 4 <= len(_title_text(p.text)) <= 100
        and not _GENERIC_TITLE.fullmatch(_title_text(p.text))
        and not _COVER_LABEL.match(p.text.strip())
        and not _SECTION_HEADING.match(p.text.strip())
        and not re.search(r"[。\uFF01\uFF1F!?\uFF1B;\n]", p.text)
    ]
    for index, paragraph in candidates:
        if index > review and paragraph.style.casefold() in {"title", "heading1", "标题", "标题1"}:
            return index
    if review >= 0:
        # A repeated cover title is also an explicit boundary after teacher review.
        cover_titles = {
            normalize_text(_title_text(p.text))
            for i, p in candidates
            if i < review and _TITLE_LABEL.match(p.text.strip())
        }
        return next(
            (
                i for i, p in candidates if i > review
                and (
                    _TITLE_LABEL.match(p.text.strip())
                    or normalize_text(_title_text(p.text)) in cover_titles
                )
            ),
            next((i for i, p in candidates if p.style.casefold() == "title"), None),
        )
    explicit = next((i for i, p in candidates if _TITLE_LABEL.match(p.text.strip())), None)
    if explicit is not None:
        return explicit
    if abstract is not None:
        return next((i for i, p in reversed(candidates) if not p.in_table), None)
    return next((i for i, p in candidates if i < 3 and not p.in_table), None)


def _is_heading(paragraph: _WordParagraph, text: str) -> bool:
    return bool(
        REFERENCE_HEADING_PATTERN.fullmatch(text)
        or ABSTRACT_HEADING_PATTERN.match(text)
        or KEYWORDS_HEADING_PATTERN.match(text)
        or paragraph.style.casefold().startswith(("heading", "标题"))
        or _SECTION_HEADING.match(text)
    )


def _read_binary_word(raw: bytes) -> list[str]:
    try:
        with olefile.OleFileIO(io.BytesIO(raw)) as office:
            if office.exists("EncryptedPackage") or office.exists("EncryptionInfo"):
                raise WordParseError(WordErrorReason.ENCRYPTED)
            if not office.exists("WordDocument"):
                raise WordParseError(WordErrorReason.INVALID)
            with office.openstream("WordDocument") as stream:
                word = stream.read()
            if _u16(word, 0) != 0xA5EC:
                raise WordParseError(WordErrorReason.UNSUPPORTED)
            flags = _u16(word, 10)
            if flags & 0x8100:
                raise WordParseError(WordErrorReason.ENCRYPTED)
            table_name = "1Table" if flags & 0x0200 else "0Table"
            with office.openstream(table_name) as stream:
                table = stream.read()
        return _legacy_paragraphs(_piece_text(word, table))
    except (OSError, ValueError, struct.error, IndexError) as error:
        if isinstance(error, WordParseError):
            raise
        raise WordParseError(WordErrorReason.INVALID) from error


def _u16(data: bytes, offset: int) -> int:
    return int(struct.unpack_from("<H", data, offset)[0])


def _u32(data: bytes, offset: int) -> int:
    return int(struct.unpack_from("<I", data, offset)[0])


def _piece_text(word: bytes, table: bytes) -> str:
    long_words = 34 + 2 * _u16(word, 32)
    offset_pairs = long_words + 2 + 4 * _u16(word, long_words)
    if _u16(word, long_words) < 4 or _u16(word, offset_pairs) <= 33:
        raise WordParseError(WordErrorReason.UNSUPPORTED)
    main_length = _u32(word, long_words + 2 + 3 * 4)
    if main_length == 0:
        return ""
    if main_length > _MAX_WORD_BYTES // 2:
        raise WordParseError(WordErrorReason.TOO_LARGE)
    clx_offset, clx_size = struct.unpack_from("<II", word, offset_pairs + 2 + 33 * 8)
    if not clx_size or clx_offset + clx_size > len(table):
        raise WordParseError(WordErrorReason.INVALID)
    clx = table[clx_offset : clx_offset + clx_size]
    index = 0
    while clx[index] == 1:
        index += 3 + _u16(clx, index + 1)
    size = _u32(clx, index + 1)
    if clx[index] != 2 or index + 5 + size != len(clx) or size < 16 or (size - 4) % 12:
        raise WordParseError(WordErrorReason.INVALID)
    plc = clx[index + 5 :]
    count = (size - 4) // 12
    positions = struct.unpack_from(f"<{count + 1}I", plc)
    if positions[0] != 0 or positions[-1] < main_length or any(
        left >= right for left, right in pairwise(positions)
    ):
        raise WordParseError(WordErrorReason.INVALID)

    decoded = bytearray()
    for piece, start in enumerate(positions[:-1]):
        if start >= main_length:
            break
        length = min(main_length, positions[piece + 1]) - start
        fc = _u32(plc, 4 * (count + 1) + 8 * piece + 2)
        compressed = bool(fc & 0x40000000)
        offset = fc & 0x3FFFFFFF
        if compressed:
            offset //= 2
        end = offset + length * (1 if compressed else 2)
        if end > len(word):
            raise WordParseError(WordErrorReason.INVALID)
        payload = word[offset:end]
        if compressed:
            # The FcCompressed table maps selected bytes to Unicode; all
            # others retain their byte value (including undefined CP1252 bytes).
            text = payload.decode("cp1252", errors="surrogateescape")
            decoded.extend(text.translate(_UNMAPPED_ANSI_BYTES).encode("utf-16-le"))
        else:
            decoded.extend(payload)
    return decoded.decode("utf-16-le", errors="replace")


def _legacy_paragraphs(text: str) -> list[str]:
    visible: list[str] = []
    fields: list[bool] = []
    hidden = 0
    for char in text:
        if char == "\x13":
            fields.append(False)
            hidden += 1
        elif char == "\x14" and fields and not fields[-1]:
            fields[-1] = True
            hidden -= 1
        elif char == "\x15" and fields:
            hidden -= not fields.pop()
        elif not hidden:
            if char in "\r\x07\x0c":
                visible.append("\n")
            elif char in "\t\x0b":
                visible.append(" ")
            elif ord(char) >= 32:
                visible.append(char)
    return "".join(visible).split("\n")
