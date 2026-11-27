from __future__ import annotations

import pytest

from paper_reviewer.application.course_extraction import (
    CourseExtraction,
    validate_course_extraction,
)
from paper_reviewer.application.course_extraction_input import CourseExtractionInput
from paper_reviewer.application.course_extraction_view import (
    build_extracted_review_view,
    course_dimension_reading_blocks,
    course_reading_section_blocks,
)
from paper_reviewer.domain.course_assessment import CourseDocumentChecks
from paper_reviewer.domain.document import DocumentBlock, DocumentInfo


@pytest.fixture
def source() -> CourseExtractionInput:
    document = DocumentInfo(
        document_id="course-reading",
        source_path="course-paper.docx",
        sha256="a" * 64,
        page_count=1,
        source_format="docx",
    )
    lines = [
        "课程论文封面",
        "教师评语：[已隐藏]",
        "应用课程知识分析治理问题",
        "摘要：本文比较两种方案。",
        "关键词：治理",
        "目录",
        "一、问题与方法",
        "[1] 甲某，治理案例，2025。",
        "本文用第一个案例说明方法。",
        "附录 A：案例评价指标。",
        "第二个案例存在一个例外。",
        "[2] 乙某，案例分析，2024。",
        "三、结论与局限",
        "附录 B：补充实验结果。",
        "待核对归属的学生段落。",
    ]
    return CourseExtractionInput(
        document=document,
        blocks=[
            DocumentBlock.create(
                document_id=document.document_id, page=1, text=line, paragraph_number=number
            )
            for number, line in enumerate(lines, start=1)
        ],
    )


def test_extraction_projects_reading_ranges_and_candidate_labels(
    source: CourseExtractionInput,
) -> None:
    candidates = {
        "task_completion": [3, 10],
        "course_knowledge_application": [7, 14],
        "argument_evidence": [9],
        "structure_logic": [6, 13],
        "writing_expression": [8, 11],
        "citation_format": [12, 14],
    }
    extraction = CourseExtraction.model_validate({
        "sections": {
            "cover": [1],
            "teacher_review": [2],
            "title": [3],
            "abstract": [4],
            "keywords": [5],
            "toc": [6],
            "body": [7, 9, 11, 13],
            "references": [8, 12],
            "appendix": [10, 14],
            "unclassified": [15],
        },
        "bibliography_status": "identified",
        "reference_heading_blocks": [],
        "reference_entries": [{"block_ids": [8], "number": 1}, {"block_ids": [12], "number": 2}],
        "body_issue": None,
        "bibliography_issue": None,
        "heading_groups": [],
        "dimension_candidates": candidates,
    })
    assert validate_course_extraction(extraction, len(source.blocks)) == []

    checks, blocks, _ = build_extracted_review_view(source, extraction)
    expected_ranges = {
        "task_completion": [3, 4, 7, 9, 10, 11, 13, 14],
        "course_knowledge_application": [4, 7, 9, 10, 11, 13, 14],
        "argument_evidence": [4, 7, 9, 10, 11, 13, 14],
        "structure_logic": [3, 4, 6, 7, 9, 10, 11, 13, 14],
        "writing_expression": [4, 7, 9, 11, 13],
        "citation_format": [4, 7, 8, 9, 10, 11, 12, 13, 14],
    }
    restored = CourseDocumentChecks.model_validate_json(checks.model_dump_json())
    assert restored.dimension_candidate_blocks == {
        dimension: [source.blocks[number - 1].block_id for number in numbers]
        for dimension, numbers in candidates.items()
    }
    assert restored.dimension_reading_blocks == {
        dimension: [source.blocks[number - 1].block_id for number in numbers]
        for dimension, numbers in expected_ranges.items()
    }
    assert course_dimension_reading_blocks(restored, blocks) == checks.dimension_reading_blocks
    assert [block.block_id for block in blocks] == [block.block_id for block in source.blocks[2:]]
    assert course_reading_section_blocks(restored, blocks)["unclassified"] == [
        source.blocks[-1].block_id
    ]

    old_extraction = CourseExtraction.model_validate(
        extraction.model_dump(exclude={"dimension_candidates"})
    )
    old_checks, _, _ = build_extracted_review_view(source, old_extraction)
    assert old_checks.dimension_candidate_blocks == {}
    assert old_checks.dimension_reading_blocks == checks.dimension_reading_blocks


def test_historical_checks_derive_reading_ranges(source: CourseExtractionInput) -> None:
    cover, teacher_review, title, abstract, _, toc, body, *_ = source.blocks
    checks = CourseDocumentChecks.model_validate({
        "section_blocks": {
            "cover": [cover.block_id],
            "teacher_review": [teacher_review.block_id],
            "title": [title.block_id],
            "abstract": [abstract.block_id],
            "toc": [toc.block_id],
            "body": [body.block_id, "unavailable"],
        },
    })
    assert not checks.dimension_reading_blocks
    assert not checks.dimension_candidate_blocks
    assert course_reading_section_blocks(checks, source.blocks) == {
        "title": [title.block_id],
        "abstract": [abstract.block_id],
        "toc": [toc.block_id],
        "body": [body.block_id],
    }
    assert course_dimension_reading_blocks(checks, source.blocks) == {
        "task_completion": [title.block_id, abstract.block_id, body.block_id],
        "course_knowledge_application": [abstract.block_id, body.block_id],
        "argument_evidence": [abstract.block_id, body.block_id],
        "structure_logic": [title.block_id, abstract.block_id, toc.block_id, body.block_id],
        "writing_expression": [abstract.block_id, body.block_id],
        "citation_format": [abstract.block_id, body.block_id],
    }


def test_reading_ranges_handle_missing_body(source: CourseExtractionInput) -> None:
    title, abstract, *_, unclassified = source.blocks[2:]
    blocks = [title, abstract, unclassified]
    checks = CourseDocumentChecks(section_blocks={
        "body": [],
        "title": [title.block_id],
        "abstract": [abstract.block_id],
        "unclassified": [unclassified.block_id],
    })
    ranges = course_dimension_reading_blocks(checks, blocks)
    assert ranges["task_completion"] == [title.block_id, abstract.block_id]
    assert ranges["writing_expression"] == [abstract.block_id]
    assert all(not ids for ids in course_dimension_reading_blocks(checks, []).values())

    uncategorized_checks = CourseDocumentChecks()
    assert course_reading_section_blocks(uncategorized_checks, blocks) == {
        "body": [block.block_id for block in blocks],
    }
    assert all(
        ids == [block.block_id for block in blocks]
        for ids in course_dimension_reading_blocks(uncategorized_checks, blocks).values()
    )
