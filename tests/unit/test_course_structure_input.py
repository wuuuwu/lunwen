from __future__ import annotations

from pathlib import Path

import pytest

from paper_reviewer.application.course_extraction_input import build_course_extraction_input
from paper_reviewer.application.course_structure import (
    build_structured_course_checks,
    prepare_course_structure,
)
from paper_reviewer.domain.document import BlockType, DocumentBlock, DocumentFormat, DocumentInfo
from paper_reviewer.ports.document_parser import ParsedDocument

_FULLWIDTH_ID = "".join(chr(ord(digit) + 65248) for digit in "2025210315140")


def _install_document(
    monkeypatch: pytest.MonkeyPatch,
    lines: list[str],
    *,
    pdf: bool = False,
) -> list[DocumentBlock]:
    blocks = [
        DocumentBlock.create(
            document_id="sample",
            page=1,
            text=line,
            bbox=(8.0, i * 10.0, 23.0, i * 10.0 + 8.0) if pdf else None,
            paragraph_number=None if pdf else i + 1,
        )
        for i, line in enumerate(lines)
    ]
    info = DocumentInfo(
        document_id="sample",
        source_path="student-name.docx",
        title="student-name",
        embedded_title="private metadata",
        sha256="frozen-digest",
        page_count=1,
        source_format=DocumentFormat.PDF if pdf else DocumentFormat.DOCX,
    )
    monkeypatch.setattr(
        "paper_reviewer.adapters.documents.paper_parser.PaperParser.parse",
        lambda self, path: ParsedDocument(info=info, blocks=blocks),
    )
    return blocks


def test_source_projection_recovers_front_bibliography_and_masks_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    originals = _install_document(
        monkeypatch,
        [
            "姓名：测试学生 学号：2025210315140 得分：68",
            "教师评语：",
            "教师批改，不应出现在任何模型输入。",
            "目 录",
            "摘 要 I",
            "一、引言 1",
            "参考文献 7",
            "[1] 甲某：《导论》出版社，2021。",
            "[2] 乙某：《进阶》出版社，2022。",
            "论文的实际标题",
            "摘要：本文讨论两个案例并说明比较方法。",
            "关键词：方法，案例",
            "一、引言",
            "任课教师是否参与课程讨论，或者记录中的“作者：匿名”，也是文章考虑的因素。[2]",
            f"学生提到测试学生与{_FULLWIDTH_ID}，但继续讨论案例。",
            "教师评语：",
            "末尾批阅继续写在下一个块。",
        ],
    )
    prepared = prepare_course_structure(
        Path("test.docx"),
        student_name="测试学生",
        teacher_comment="教师批改，不应出现在任何模型输入。",
    )
    facts, student = build_structured_course_checks(prepared, prepared.sections)
    by_id = {block.block_id: block for block in student}
    assert facts.bibliography_status == "identified"
    assert facts.bibliography_count == 2
    assert facts.body_citation_numbers == [2]
    assert facts.uncited_reference_numbers == [1]
    assert facts.section_blocks["references"] == [originals[7].block_id, originals[8].block_id]
    assert originals[6].block_id in facts.section_blocks["toc"]
    assert by_id[originals[7].block_id].text == "[1] 甲某：《导论》出版社，2021。"
    assert by_id[originals[7].block_id].paragraph_number == 8
    assert by_id[originals[13].block_id].text.startswith("任课教师是否参与课程讨论，或者记录中的")
    assert "[已隐藏身份信息]" in by_id[originals[14].block_id].text
    assert all(block.raw_text is None for block in student)
    assert not any(
        token in block.text
        for token in ("测试学生", "教师批改", "末尾批阅", _FULLWIDTH_ID, "得分")
        for block in student
    )
    assert prepared.document.source_path == "course-paper.docx"
    assert prepared.document.embedded_title is None


def test_spatially_adjacent_split_reference_heading_preserves_block_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    originals = _install_document(
        monkeypatch,
        [
            "测试文章题目",
            "摘要：本文对人工智能课的案例进行分析。",
            "关键词：案例",
            "一、正文",
            "案例的先后逻辑可从说明中看出[1]。",
            "参",
            "考",
            "文",
            "献",
            "[1] 甲某：《导论》出版社，2021。",
        ],
        pdf=True,
    )
    prepared = prepare_course_structure(Path("test.pdf"), student_name="")
    facts, student = build_structured_course_checks(prepared, prepared.sections)
    assert facts.bibliography_status == "identified"
    assert facts.bibliography_count == 1
    assert facts.body_citation_numbers == [1]
    assert facts.uncited_reference_numbers == []
    assert prepared.reference_heading_ids == {block.block_id for block in originals[5:9]}
    assert [block.text for block in student[5:9]] == list("参考文献")
    assert student[-1].bbox == originals[-1].bbox
    assert student[-1].page == originals[-1].page


def test_confirmed_missing_bibliography_is_distinct_from_reading_uncertainty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines = [
        "测试文章题目",
        "摘要：本文对人工智能课的案例进行分析。",
        "一、正文",
        "案例的先后逻辑可从说明中看出。",
    ]
    _install_document(monkeypatch, lines)
    prepared = prepare_course_structure(Path("test.doc"), student_name="")
    facts, _ = build_structured_course_checks(prepared, prepared.sections)
    assert facts.bibliography_status == "confirmed_missing"
    assert "citation_format" not in facts.extraction_issues

    _install_document(monkeypatch, [*lines, "页尾文本损坏�，需要复核。"])
    prepared = prepare_course_structure(Path("test.doc"), student_name="")
    facts, _ = build_structured_course_checks(prepared, prepared.sections)
    assert facts.bibliography_status == "uncertain"
    assert "citation_format" in facts.extraction_issues


def test_uncertain_student_boundary_excludes_unlabelled_teacher_material(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_document(
        monkeypatch,
        ["教师评语：", "这一部分没有可信边界。", "68", "终止提取"],
    )
    prepared = prepare_course_structure(Path("test.doc"), student_name="")
    assert prepared.blocks == []
    assert prepared.bibliography_status == "uncertain"
    assert len(prepared.extraction_issues) == 6


def test_extraction_masks_indexed_review_on_its_page_and_preserves_student_title() -> None:
    paper = DocumentInfo(
        document_id="synthetic", source_path="anonymous.pdf", sha256="synthetic", page_count=2,
    )
    pages = [
        (1, "教师评语：审阅起句"),
        (1, "后续批阅一行\n后续批阅二行"),
        (2, "实际论文题目"),
        (2, "摘要：实际论文摘要内容"),
        (2, "关键词：课程，论证"),
    ]
    blocks = [
        DocumentBlock.create(
            document_id=paper.document_id, page=page, text=line, bbox=(0, i, 10, i + 1),
        )
        for i, (page, line) in enumerate(pages)
    ]
    source = build_course_extraction_input(
        paper,
        blocks,
        teacher_comment="审阅起句 后续批阅一行 后续批阅二行 实际论文题目 摘要：实际论文摘要内容",
    )

    assert [block.block_id for block in source.blocks] == [block.block_id for block in blocks]
    assert [block.text for block in source.blocks] == [
        "教师评语：[已隐藏教师评语]",
        "[已隐藏教师评语]\n[已隐藏教师评语]",
        "实际论文题目",
        "摘要：实际论文摘要内容",
        "关键词：课程，论证",
    ]


def test_extraction_masks_word_review_continuations_with_title_boundaries() -> None:
    paper = DocumentInfo(
        document_id="synthetic",
        source_path="anonymous.docx",
        sha256="synthetic",
        page_count=1,
        source_format=DocumentFormat.DOCX,
    )
    lines = [
        "教师评语：批阅一\n批阅续行",
        "批阅二",
        "论文的实际题目",
        "正文中保留材料，论证支持结论。",
        "教师评语：末尾批阅三",
        "末尾批阅四",
    ]
    blocks = [
        DocumentBlock.create(
            document_id=paper.document_id,
            page=1,
            text=line,
            paragraph_number=i + 1,
            block_type=BlockType.TITLE if i == 2 else BlockType.PARAGRAPH,
        )
        for i, line in enumerate(lines)
    ]
    source = build_course_extraction_input(paper, blocks)

    assert [block.text for block in source.blocks] == [
        "教师评语：[已隐藏教师评语]\n[已隐藏教师评语]",
        "[已隐藏教师评语]",
        lines[2],
        lines[3],
        "教师评语：[已隐藏教师评语]",
        "[已隐藏教师评语]",
    ]


def test_indexed_text_without_teacher_marker_is_not_masked() -> None:
    paper = DocumentInfo(
        document_id="synthetic", source_path="anonymous.pdf", sha256="synthetic", page_count=1,
    )
    content = "这是作者的正文原句，恰好与外部评语索引误匹配。"
    block = DocumentBlock.create(document_id=paper.document_id, page=1, text=content)
    source = build_course_extraction_input(paper, [block], teacher_comment=content)

    assert [item.text for item in source.blocks] == [content]


@pytest.mark.parametrize("teacher_comment", ["", "此评语仅供教师留存。"])
def test_word_review_stops_before_plain_title_and_zero_width_abstract(
    teacher_comment: str,
) -> None:
    paper = DocumentInfo(
        document_id="synthetic",
        source_path="anonymous.doc",
        sha256="synthetic",
        page_count=1,
        source_format=DocumentFormat.DOC,
    )
    lines = [
        "教师评语：",
        "此评语仅供教师留存。",
        "课程知识在公共案例中的应用",
        "摘要\u200b",
        "本文概述课程方法、实际案例与分析结果。",
        "关键词\u200b",
        "课程方法；案例分析",
        "一、引言\u200b",
        "正文交代案例背景和所采用的分析方法。",
        "参考文献\u200b",
        "[1] 示例作者. 示例文献. 2025.",
    ]
    blocks = [
        DocumentBlock.create(document_id=paper.document_id, page=1, text=text, paragraph_number=i)
        for i, text in enumerate(lines, start=1)
    ]

    source = build_course_extraction_input(paper, blocks, teacher_comment=teacher_comment)

    assert [block.text for block in source.blocks] == [
        lines[0], "[已隐藏教师评语]", *lines[2:],
    ]
    assert [block.block_id for block in source.blocks] == [block.block_id for block in blocks]
    assert [block.paragraph_number for block in source.blocks] == list(range(1, len(lines) + 1))


def test_extraction_hides_inline_variants_split_fields_and_known_identifiers() -> None:
    paper = DocumentInfo(
        document_id="synthetic",
        source_path="test-student.docx",
        title="test-student",
        sha256="synthetic",
        page_count=1,
        source_format=DocumentFormat.DOCX,
    )
    lines = [
        "姓名：匿名甲\u00a0 学号 219876543 校园",
        "任教老师：\u202f教师代称",
        "专业：",
        "测试专业",
        "得分",
        "78",
        "正文中的身份代称和未标记的原文内容与年份 2025。",
        f"正文比较数值 78 与 {_FULLWIDTH_ID} 中可见的标识。",
        "参考文献\n[1] 一条文献 2025。\n[2] 第二条文献 2026。",
    ]
    blocks = [
        DocumentBlock.create(
            document_id=paper.document_id, page=1, text=line, paragraph_number=i + 1,
        )
        for i, line in enumerate(lines)
    ]
    source = build_course_extraction_input(
        paper, blocks, student_name="身份代称", student_id="2025210315140",
    )

    assert source.document.source_path == "course-paper.docx"
    assert source.document.title is None
    assert [block.paragraph_number for block in source.blocks] == list(range(1, len(lines) + 1))
    assert all(block.raw_text is None for block in source.blocks)
    text = "\n".join(block.text for block in source.blocks)
    assert all(
        token not in text
        for token in ("匿名甲", "219876543", "教师代称", "测试专业", "身份代称", _FULLWIDTH_ID)
    )
    assert source.blocks[5].text == "[已隐藏成绩]"
    assert "正文比较数值 78" in source.blocks[7].text
    assert source.blocks[-1].text == lines[-1]
