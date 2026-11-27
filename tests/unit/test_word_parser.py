from __future__ import annotations

import hashlib
import struct
from collections.abc import Sequence
from pathlib import Path

import pytest
from docx import Document

from paper_reviewer.adapters.documents.paper_parser import PaperParser
from paper_reviewer.adapters.documents.word_parser import WordErrorReason, WordParseError
from paper_reviewer.application.batch_errors import BatchErrorKind, classify_batch_error
from paper_reviewer.application.batch_store import list_batch_source_paths
from paper_reviewer.application.document_checks import build_course_document_checks
from paper_reviewer.domain.document import BlockType, DocumentFormat


def _legacy_fixture(*, encrypted: bool = False) -> bytes:
    """Build a minimal CFB with both UTF-16 and compressed Word text pieces."""
    end_of_chain = 0xFFFFFFFE
    no_stream = 0xFFFFFFFF
    word = bytearray(4096)
    table = bytearray(4096)
    directory = bytearray(512)
    header = bytearray(512)
    header[:8] = bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1")
    struct.pack_into("<HHHHH", header, 24, 0x3E, 3, 0xFFFE, 9, 6)
    struct.pack_into("<IIIIIIIII", header, 40, 0, 1, 16, 0, 4096, end_of_chain, 0, end_of_chain, 0)
    struct.pack_into("<109I", header, 76, 17, *([no_stream] * 108))

    def directory_entry(
        offset: int, name: str, kind: int, first: int, size: int, *,
        right: int = no_stream, child: int = no_stream,
    ) -> None:
        encoded = (name + "\0").encode("utf-16-le")
        directory[offset : offset + len(encoded)] = encoded
        struct.pack_into(
            "<HBBIII", directory, offset + 64, len(encoded), kind, 1, no_stream, right, child
        )
        struct.pack_into("<IQ", directory, offset + 116, first, size)

    directory_entry(0, "Root Entry", 5, end_of_chain, 0, child=1)
    directory_entry(128, "0Table", 2, 8, len(table), right=2)
    directory_entry(256, "WordDocument", 2, 0, len(word))

    unicode_text = "面向课程的技术方案\r正文表格\x07"
    compressed = b"R\x93D\x94\r"
    other_story = "这段是批注子文档".encode("utf-16-le")
    payloads = (unicode_text.encode("utf-16-le"), compressed, other_story)
    offsets = (1024, 1600, 2048)
    for offset, payload in zip(offsets, payloads, strict=True):
        word[offset : offset + len(payload)] = payload
    count = len(unicode_text) + len(compressed)
    positions = struct.pack("<4I", 0, len(unicode_text), count, count + len(other_story) // 2)
    descriptors = b"".join(
        struct.pack("<HIH", 0, offset, 0)
        for offset in (offsets[0], 0x40000000 | (offsets[1] * 2), offsets[2])
    )
    plc = positions + descriptors
    clx = b"\x02" + struct.pack("<I", len(plc)) + plc
    table[: len(clx)] = clx
    struct.pack_into("<HH", word, 0, 0xA5EC, 0x00C1)
    struct.pack_into("<H", word, 10, 0x0100 if encrypted else 0)
    struct.pack_into("<HH", word, 32, 14, 0)
    struct.pack_into("<H", word, 62, 22)
    struct.pack_into("<I", word, 76, count)
    struct.pack_into("<H", word, 152, 93)
    struct.pack_into("<II", word, 418, 0, len(clx))

    fat_entries: Sequence[int] = (
        *range(1, 8), end_of_chain, *range(9, 16), end_of_chain, end_of_chain, 0xFFFFFFFD,
        *([no_stream] * 110),
    )
    return bytes(header + word + table + directory) + struct.pack("<128I", *fat_entries)


def test_docx_keeps_table_order_title_and_duplicate_paragraphs(tmp_path: Path) -> None:
    source = tmp_path / "课程论文.DOC"
    word = Document()
    word.add_paragraph("跨媒体技术课堂研究", style="Title")
    word.add_paragraph("重复文字")
    table = word.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "表格左侧"
    table.cell(0, 1).text = "表格右侧"
    word.add_paragraph()
    word.add_paragraph("重复文字")
    word.add_paragraph("参考文献", style="Heading 1")
    word.add_paragraph("[1] 课程参考资料。")
    word.save(source)

    parsed = PaperParser().parse(source)
    assert parsed.info.source_format is DocumentFormat.DOCX
    assert parsed.info.visible_title == "跨媒体技术课堂研究"
    assert parsed.info.sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    assert parsed.info.source_path == str(source)
    assert [block.text for block in parsed.blocks] == [
        "跨媒体技术课堂研究", "重复文字", "表格左侧", "表格右侧", "重复文字",
        "参考文献", "[1] 课程参考资料。",
    ]
    assert [block.paragraph_number for block in parsed.blocks] == list(range(1, 8))
    assert parsed.blocks[2].block_type is BlockType.TABLE
    assert parsed.blocks[1].block_id != parsed.blocks[4].block_id
    assert parsed.blocks[-1].section_path == ["参考文献"]
    _, student = build_course_document_checks(parsed.blocks, parsed.info)
    assert [block.block_id for block in student] == [block.block_id for block in parsed.blocks]


@pytest.mark.parametrize("suffix", [".doc", ".DOCX"])
def test_read_binary_word_by_content_and_exclude_other_stories(tmp_path: Path, suffix: str) -> None:
    source = tmp_path / f"旧版论文{suffix}"
    source.write_bytes(_legacy_fixture())

    parsed = PaperParser().parse(source)

    assert parsed.info.source_format is DocumentFormat.DOC
    assert [block.raw_text for block in parsed.blocks] == [
        "面向课程的技术方案", "正文表格", "R“D”",
    ]
    assert [block.paragraph_number for block in parsed.blocks] == [1, 2, 3]
    assert not any("批注子文档" in block.text for block in parsed.blocks)


@pytest.mark.parametrize(
    ("contents", "reason"),
    [
        (b"not a Word file", WordErrorReason.INVALID),
        (_legacy_fixture(encrypted=True), WordErrorReason.ENCRYPTED),
    ],
    ids=["damaged", "encrypted"],
)
def test_word_failure_is_specific_and_local_to_batch_item(
    tmp_path: Path, contents: bytes, reason: WordErrorReason
) -> None:
    source = tmp_path / "不能打开.docx"
    source.write_bytes(contents)
    with pytest.raises(WordParseError) as caught:
        PaperParser().parse(source)
    assert caught.value.reason is reason
    failure = classify_batch_error(caught.value)
    assert failure.kind is BatchErrorKind.WORD_PARSE
    assert failure.is_item_failure
    assert reason.value in failure.summary


def test_empty_word_file_and_mixed_batch_discovery(tmp_path: Path) -> None:
    source = tmp_path / "b.DOCX"
    Document().save(source)
    (tmp_path / "a.pdf").touch()
    (tmp_path / "c.doc").touch()
    (tmp_path / "ignore.txt").touch()
    subdir = tmp_path / "z"
    subdir.mkdir()
    (subdir / "nested.doc").touch()

    assert [p.name for p in list_batch_source_paths(tmp_path)] == ["a.pdf", "b.DOCX", "c.doc"]
    with pytest.raises(WordParseError) as caught:
        PaperParser().parse(source)
    assert caught.value.reason is WordErrorReason.NO_TEXT
