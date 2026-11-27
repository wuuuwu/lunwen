from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from docx import Document

from paper_reviewer.agents.reviewer_context import build_reviewer_read_context
from paper_reviewer.application.course_extraction import (
    EXTRACT_TOOL,
    CourseExtraction,
    extract_course_document,
)
from paper_reviewer.application.course_extraction_input import (
    CourseExtractionInput,
    load_course_extraction_input,
)
from paper_reviewer.application.course_extraction_view import build_extracted_review_view
from paper_reviewer.domain.course_assessment import CourseDocumentChecks
from paper_reviewer.domain.document import DocumentBlock, DocumentInfo
from paper_reviewer.ports.model import ModelRequest, ModelResponse, ToolCall


@pytest.fixture
def source() -> CourseExtractionInput:
    document = DocumentInfo(
        document_id="course-extraction",
        source_path="course-paper.docx",
        sha256="a" * 64,
        page_count=1,
        source_format="docx",
    )
    lines = [
        "课程论文考核 姓名：[已隐藏]",
        "教师评语：[已隐藏]",
        "人工智能伦理治理",
        "摘要：本文分析三个案例。",
        "关键词：",
        "人工智能；治理",
        "2. 知情悖论：早在 2008 年，这项研究已经讨论了隐私政策。",
        "参",
        "考文献",
        "（1）甲某，《智能系统》，2008。",
        "乙某，《伦理分析》，2020。",
    ]
    blocks = [
        DocumentBlock.create(
            document_id=document.document_id, page=1, paragraph_number=number, text=line
        )
        for number, line in enumerate(lines, 1)
    ]
    return CourseExtractionInput(document=document, blocks=blocks)


def _extraction() -> dict[str, Any]:
    return {
        "sections": {
            "cover": [1],
            "teacher_review": [2],
            "title": [3],
            "abstract": [4],
            "keywords": [5, 6],
            "toc": [],
            "body": [7],
            "references": [8, 9, 10, 11],
            "appendix": [],
            "unclassified": [],
        },
        "bibliography_status": "identified",
        "reference_heading_blocks": [8, 9],
        "reference_entries": [
            {"block_ids": [10], "number": 1},
            {"block_ids": [11], "number": None},
        ],
        "body_issue": None,
        "bibliography_issue": None,
        "heading_groups": [{"role": "references", "block_ids": [8, 9]}],
        "dimension_candidates": {
            "task_completion": [3, 7],
            "course_knowledge_application": [7],
            "argument_evidence": [],
            "structure_logic": [3, 4, 7],
            "writing_expression": [4, 7],
            "citation_format": [7, 10, 11],
        },
    }


_INLINE_KEYWORDS = "关键词：人工智能；治理"


@pytest.fixture
def mixed_abstract_source(source: CourseExtractionInput) -> CourseExtractionInput:
    block = DocumentBlock.create(
        document_id=source.document.document_id,
        page=1,
        paragraph_number=4,
        text="摘要：本文讨论人工智能在治理中的应用。" + _INLINE_KEYWORDS,
    )
    block = block.model_copy(update={"text": block.raw_text or block.text, "raw_text": None})
    return replace(source, blocks=[*source.blocks[:3], block, *source.blocks[6:]])


def _mixed_abstract_extraction() -> dict[str, Any]:
    payload = _extraction()
    payload["sections"].update(keywords=[], body=[5], references=[6, 7, 8, 9])
    payload["reference_heading_blocks"] = [6, 7]
    payload["reference_entries"] = [
        {"block_ids": [8], "number": 1},
        {"block_ids": [9], "number": None},
    ]
    payload["heading_groups"] = [{"role": "references", "block_ids": [6, 7]}]
    payload["inline_sections"] = [
        {"role": "keywords", "source_id": 4, "exact_text": _INLINE_KEYWORDS}
    ]
    payload["dimension_candidates"].update(
        task_completion=[3, 5],
        course_knowledge_application=[5],
        structure_logic=[3, 4, 5],
        writing_expression=[4, 5],
        citation_format=[5, 8, 9],
    )
    return payload


def _tool_response(payload: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        tool_calls=[ToolCall(id="extraction", name=EXTRACT_TOOL, arguments=payload)]
    )


class _Model:
    def __init__(self, *responses: ModelResponse) -> None:
        self.responses = iter(responses)
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return next(self.responses)


@pytest.mark.asyncio
async def test_model_classifies_all_source_blocks_without_local_sections(
    source: CourseExtractionInput,
) -> None:
    payload = _extraction()
    model = _Model(_tool_response(payload))

    result = await extract_course_document(model, source)

    assert result.source_sha256 == source.source_sha256
    assert result.extraction is not None
    assert result.extraction.model_dump(
        mode="json",
        exclude={"inline_sections": True, "reference_entries": {"__all__": {"line_ranges"}}},
    ) == payload
    assert result.extraction.inline_sections == []
    assert not result.attempts[0].errors
    [request] = model.requests
    assert request.forced_tool_name == EXTRACT_TOOL
    schema = request.tools[0].parameters
    assert "dimension_candidates" in schema["required"]
    candidate_schema = schema["$defs"]["CourseDimensionCandidates"]
    assert set(candidate_schema["required"]) == payload["dimension_candidates"].keys()
    assert result.extraction.dimension_candidates is not None
    assert result.extraction.dimension_candidates.model_dump() == payload["dimension_candidates"]
    sent = json.loads(request.messages[1].content or "")
    assert set(sent) == {"source_format", "page_count", "source_blocks"}
    assert [(block["id"], block["paragraph_number"]) for block in sent["source_blocks"]] == [
        (source_id, source_id) for source_id in range(1, len(source.blocks) + 1)
    ]
    assert "知情悖论" in sent["source_blocks"][6]["text"]
    assert result.extraction.sections.body == [7]
    assert result.extraction.bibliography_status == "identified"
    assert [entry.number for entry in result.extraction.reference_entries] == [1, None]
    assert all(not entry.line_ranges for entry in result.extraction.reference_entries)


@pytest.mark.asyncio
async def test_inline_keywords_keep_the_single_abstract_block(
    mixed_abstract_source: CourseExtractionInput,
) -> None:
    payload = _mixed_abstract_extraction()
    model = _Model(_tool_response(payload))

    result = await extract_course_document(model, mixed_abstract_source)

    assert result.extraction is not None
    assert result.extraction.model_dump(
        mode="json", exclude={"reference_entries": {"__all__": {"line_ranges"}}}
    ) == payload
    assert result.extraction.sections.abstract == [4]
    assert result.extraction.sections.keywords == []
    [inline] = result.extraction.inline_sections
    assert mixed_abstract_source.blocks[inline.source_id - 1].paragraph_number == 4
    assert inline.exact_text == _INLINE_KEYWORDS
    assert len(model.requests) == 1


@pytest.fixture
def shared_reference_source(source: CourseExtractionInput) -> CourseExtractionInput:
    block = DocumentBlock.create(
        document_id=source.document.document_id,
        page=1,
        paragraph_number=10,
        text="[1] 甲某，《智能系统》。\n续行信息。\n\n[2] 乙某，《伦理分析》。",
    )
    block = block.model_copy(update={"text": block.raw_text or block.text, "raw_text": None})
    return replace(source, blocks=[*source.blocks[:9], block])


def _shared_reference_extraction() -> dict[str, Any]:
    payload = _extraction()
    payload["sections"]["references"] = [8, 9, 10]
    payload["dimension_candidates"]["citation_format"] = [7, 10]
    payload["reference_entries"] = [
        {
            "block_ids": [10],
            "number": 1,
            "line_ranges": [{"source_id": 10, "start_line": 1, "end_line": 2}],
        },
        {
            "block_ids": [10],
            "number": 2,
            "line_ranges": [{"source_id": 10, "start_line": 4, "end_line": 4}],
        },
    ]
    return payload


@pytest.mark.asyncio
async def test_distinct_references_can_share_a_block_by_line(
    shared_reference_source: CourseExtractionInput,
) -> None:
    payload = _shared_reference_extraction()
    model = _Model(_tool_response(payload))
    result = await extract_course_document(model, shared_reference_source)

    assert result.extraction is not None
    assert result.extraction.sections.references == [8, 9, 10]
    assert [entry.model_dump() for entry in result.extraction.reference_entries] == (
        payload["reference_entries"]
    )
    assert not result.attempts[0].errors
    sent = json.loads(model.requests[0].messages[1].content or "")
    assert sent["source_blocks"][9]["line_count"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("invalid", "message"),
    [
        ("overlap", "重叠"),
        ("out_of_bounds", "行范围无效"),
        ("missing_line", "未覆盖原文块 10 的第 [2] 行"),
        ("whole_block", "须为各条填写独立的 line_ranges"),
        ("wrong_source", "必须引用本条文献 block_ids"),
        ("empty_line", "行范围无效"),
    ],
)
async def test_invalid_reference_line_ranges_are_retried(
    shared_reference_source: CourseExtractionInput, invalid: str, message: str,
) -> None:
    bad = _shared_reference_extraction()
    first, second = bad["reference_entries"]
    if invalid == "overlap":
        second["line_ranges"][0]["start_line"] = 2
    elif invalid == "out_of_bounds":
        second["line_ranges"][0]["end_line"] = 5
    elif invalid == "missing_line":
        first["line_ranges"][0]["end_line"] = 1
    elif invalid == "whole_block":
        second.pop("line_ranges")
    elif invalid == "wrong_source":
        second["line_ranges"][0]["source_id"] = 9
    elif invalid == "empty_line":
        second["line_ranges"][0].update(start_line=3, end_line=3)
    model = _Model(_tool_response(bad), _tool_response(_shared_reference_extraction()))

    result = await extract_course_document(model, shared_reference_source)

    assert result.extraction is not None
    rejected, accepted = result.attempts
    assert any(message in error for error in rejected.errors)
    assert not accepted.errors


def test_review_view_records_inline_keywords_at_the_original_paragraph(
    mixed_abstract_source: CourseExtractionInput,
) -> None:
    extraction = CourseExtraction.model_validate(_mixed_abstract_extraction())
    checks, blocks, _ = build_extracted_review_view(mixed_abstract_source, extraction)

    source_block = mixed_abstract_source.blocks[3]
    [inline] = checks.model_dump(mode="json")["inline_keywords"]
    assert inline["exact_text"] == _INLINE_KEYWORDS
    assert inline["paragraph_number"] == source_block.paragraph_number == 4
    assert checks.section_blocks["abstract"] == [source_block.block_id]
    [abstract] = [block for block in blocks if block.block_id == source_block.block_id]
    assert abstract.text == source_block.text


@pytest.mark.asyncio
async def test_review_context_keeps_extraction_ids_in_overview_and_read_tools(
    mixed_abstract_source: CourseExtractionInput,
) -> None:
    extraction = CourseExtraction.model_validate(_mixed_abstract_extraction())
    checks, blocks, _ = build_extracted_review_view(mixed_abstract_source, extraction)
    restored_checks = CourseDocumentChecks.model_validate_json(checks.model_dump_json())
    context = build_reviewer_read_context(
        blocks=blocks,
        evidence=[],
        include_source_ordinals=True,
        source_ordinals=restored_checks.source_ordinals,
    )

    assert list(context.source_ordinals.values()) == ["3", "4", "5", "6", "7", "8", "9"]
    assert context.source_ordinals.keys() == {block.block_id for block in blocks}
    body = mixed_abstract_source.blocks[4]
    [preview] = [row for row in context.paper_overview if row["block_id"] == body.block_id]
    assert (preview["source_ordinal"], preview["paragraph_number"]) == ("5", 7)

    for tool, arguments in (
        ("read_blocks", {"block_ids": [body.block_id, mixed_abstract_source.blocks[0].block_id]}),
        ("search_paper", {"query": body.text, "limit": 1}),
    ):
        [result] = await context.registry.execute(
            ToolCall(id=tool, name=tool, arguments=arguments), [tool]
        )
        assert result["block_id"] == body.block_id
        assert (result["source_ordinal"], result["paragraph_number"]) == ("5", 7)


def test_course_read_context_supports_older_checks_without_source_ordinals(
    source: CourseExtractionInput,
) -> None:
    snapshot = CourseDocumentChecks.model_validate(
        {"version": "course-document-checks-4-ai-extracted"}
    )
    body = source.blocks[6]

    context = build_reviewer_read_context(
        blocks=[body],
        evidence=[],
        include_source_ordinals=True,
        source_ordinals=snapshot.source_ordinals,
    )

    assert context.source_ordinals == {body.block_id: "1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid", ["missing_fragment", "ambiguous_fragment", "whole_block", "owner", "duplicate"]
)
async def test_invalid_inline_keywords_are_returned_without_relaxing_block_ownership(
    mixed_abstract_source: CourseExtractionInput, invalid: str
) -> None:
    wrong = _mixed_abstract_extraction()
    inline = wrong["inline_sections"][0]
    if invalid == "missing_fragment":
        inline["exact_text"] = "关键词：原文中不存在"
    elif invalid == "ambiguous_fragment":
        inline["exact_text"] = "人工智能"
    elif invalid == "whole_block":
        inline["exact_text"] = mixed_abstract_source.blocks[3].text
    elif invalid == "owner":
        inline["source_id"] = 3
        inline["exact_text"] = "伦理治理"
    elif invalid == "duplicate":
        wrong["sections"]["keywords"] = [4]
    model = _Model(_tool_response(wrong), _tool_response(_mixed_abstract_extraction()))

    result = await extract_course_document(model, mixed_abstract_source)

    assert result.extraction is not None
    [failed, accepted] = result.attempts
    assert failed.errors
    assert not accepted.errors
    retry = json.loads(model.requests[1].messages[-1].content or "")
    assert retry["validation_errors"] == failed.errors
    assert ("重复" if invalid == "duplicate" else "inline_sections") in " ".join(failed.errors)


def test_loads_an_older_extraction_without_dimension_candidates() -> None:
    payload = _extraction()
    payload.pop("dimension_candidates")

    extraction = CourseExtraction.model_validate_json(json.dumps(payload))

    assert extraction.dimension_candidates is None


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["omitted", "null", "missing_dimension"])
async def test_new_extraction_requires_all_dimension_candidate_lists(
    source: CourseExtractionInput, invalid: str,
) -> None:
    bad = _extraction()
    if invalid == "omitted":
        bad.pop("dimension_candidates")
    elif invalid == "null":
        bad["dimension_candidates"] = None
    else:
        bad["dimension_candidates"].pop("writing_expression")
    model = _Model(_tool_response(bad), _tool_response(_extraction()))

    result = await extract_course_document(model, source)

    assert result.extraction is not None
    rejected, accepted = result.attempts
    assert rejected.errors == [
        (
            "dimension_candidates.writing_expression 缺少候选列表，没有合适候选时填空数组"
            if invalid == "missing_dimension"
            else "dimension_candidates 必须是包含六个维度候选列表的对象"
        )
    ]
    assert not accepted.errors
    retry = json.loads(model.requests[1].messages[-1].content or "")
    assert "dimension_candidates" in retry["instruction"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ids", "message"),
    [
        ([1, 2, 6, 99], "需核对 [1, 2, 6, 99]"),
        ([4, 4], "按原文 ID 顺序排列且不重复"),
        ([7, 4], "按原文 ID 顺序排列且不重复"),
    ],
)
async def test_dimension_candidates_reject_invalid_ownership_duplicates_and_order(
    source: CourseExtractionInput, ids: list[int], message: str,
) -> None:
    bad = _extraction()
    bad["sections"].update(keywords=[5], unclassified=[6])
    bad["dimension_candidates"]["writing_expression"] = ids
    model = _Model(_tool_response(bad), _tool_response(_extraction()))

    result = await extract_course_document(model, source)

    assert result.extraction is not None
    rejected, accepted = result.attempts
    assert any(
        error.startswith("dimension_candidates.writing_expression") and message in error
        for error in rejected.errors
    )
    assert not accepted.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["malformed", "missing", "duplicate"])
async def test_invalid_structure_is_returned_to_model_once_then_validated(
    source: CourseExtractionInput, invalid: str
) -> None:
    wrong = _extraction()
    if invalid == "missing":
        wrong["sections"]["body"].clear()
    elif invalid == "duplicate":
        wrong["sections"]["unclassified"].append(7)
    first = ModelResponse(content="not JSON") if invalid == "malformed" else _tool_response(wrong)
    model = _Model(first, ModelResponse(content=json.dumps(_extraction(), ensure_ascii=False)))

    result = await extract_course_document(model, source)

    assert result.extraction is not None
    assert result.extraction.sections.body == [7]
    [failed, accepted] = result.attempts
    assert failed.attempt == 1 and failed.errors
    assert accepted.attempt == 2 and not accepted.errors
    assert len(model.requests) == 2
    retry = json.loads(model.requests[1].messages[-1].content or "")
    assert retry["validation_errors"] == failed.errors
    expected = {"malformed": "JSON", "missing": "遗漏", "duplicate": "重复"}
    assert expected[invalid] in " ".join(retry["validation_errors"])


@pytest.mark.asyncio
async def test_second_invalid_structure_is_rejected_without_fallback(
    source: CourseExtractionInput,
) -> None:
    wrong = _extraction()
    wrong["sections"]["body"].append(99)
    model = _Model(_tool_response(wrong), _tool_response(wrong))

    result = await extract_course_document(model, source)

    assert result.extraction is None
    assert len(result.attempts) == len(model.requests) == 2
    assert all(attempt.errors for attempt in result.attempts)
    assert "99" in " ".join(result.attempts[-1].errors)


def test_word_transport_preserves_blocks_and_hides_known_submission_data(tmp_path: Path) -> None:
    document = Document()
    lines = [
        "课程论文 姓名：测试学生 学号：2025210315140 得分：72",
        "教师评语：",
        "这是仅供教师留档的评语。",
        "论文题目",
        "2. 研究说明：正文保留年份 2008 与全角标点。",
        "参考文献",
        "（1）甲某，《智能系统》，2008。",
    ]
    for line in lines:
        document.add_paragraph(line)
    path = tmp_path / "测试学生的原稿.docx"
    document.save(path)

    extracted = load_course_extraction_input(
        path, student_name="测试学生", teacher_comment="这是仅供教师留档的评语。"
    )

    assert [block.paragraph_number for block in extracted.blocks] == list(range(1, len(lines) + 1))
    assert [block.text for block in extracted.blocks[3:]] == lines[3:]
    assert "教师评语" in extracted.blocks[1].text
    text = "\n".join(block.text for block in extracted.blocks)
    assert all(value not in text for value in ("测试学生", "2025210315140", "72", lines[2]))
    assert extracted.document.source_path != str(path)
