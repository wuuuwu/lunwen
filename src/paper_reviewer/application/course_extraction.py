"""Ask the model to extract a document structure, then check its shape and source links."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Sequence
from importlib.resources import files
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from paper_reviewer.application.course_extraction_input import CourseExtractionInput
from paper_reviewer.ports.model import Message, ModelPort, ModelRequest, ModelResponse, ToolSpec

EXTRACT_TOOL = "submit_course_extraction"
SourceID = Annotated[int, Field(ge=1)]
BibliographyStatus = Literal["identified", "confirmed_missing", "uncertain"]
HeadingRole = Literal["title", "abstract", "keywords", "toc", "body", "references", "appendix"]


class _ExtractionSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CourseExtractionSections(_ExtractionSchema):
    cover: list[SourceID]
    teacher_review: list[SourceID]
    title: list[SourceID]
    abstract: list[SourceID]
    keywords: list[SourceID]
    toc: list[SourceID]
    body: list[SourceID]
    references: list[SourceID]
    appendix: list[SourceID]
    unclassified: list[SourceID]


class CourseReferenceLineRange(_ExtractionSchema):
    source_id: SourceID
    start_line: Annotated[int, Field(ge=1)]
    end_line: Annotated[int, Field(ge=1)]


class CourseReferenceEntry(_ExtractionSchema):
    block_ids: list[SourceID] = Field(min_length=1)
    number: Annotated[int, Field(ge=0)] | None
    line_ranges: list[CourseReferenceLineRange] = Field(default_factory=list)


class CourseExtractionHeading(_ExtractionSchema):
    role: HeadingRole
    block_ids: list[SourceID] = Field(min_length=2)


class CourseExtractionInlineSection(_ExtractionSchema):
    role: Literal["keywords"]
    source_id: SourceID
    exact_text: str = Field(min_length=1)


class CourseDimensionCandidates(_ExtractionSchema):
    task_completion: list[SourceID]
    course_knowledge_application: list[SourceID]
    argument_evidence: list[SourceID]
    structure_logic: list[SourceID]
    writing_expression: list[SourceID]
    citation_format: list[SourceID]


class CourseExtraction(_ExtractionSchema):
    sections: CourseExtractionSections
    bibliography_status: BibliographyStatus
    reference_heading_blocks: list[SourceID]
    reference_entries: list[CourseReferenceEntry]
    body_issue: str | None
    bibliography_issue: str | None
    heading_groups: list[CourseExtractionHeading]
    inline_sections: list[CourseExtractionInlineSection] = Field(default_factory=list)
    dimension_candidates: CourseDimensionCandidates | None = None


class _CourseExtractionSubmission(CourseExtraction):
    dimension_candidates: CourseDimensionCandidates


class CourseExtractionAttempt(BaseModel):
    attempt: int
    errors: list[str]


class CourseExtractionResult(BaseModel):
    source_sha256: str
    extraction: CourseExtraction | None
    attempts: list[CourseExtractionAttempt]


def validate_course_extraction(
    extraction: CourseExtraction,
    block_count: int,
    *,
    source_texts: Sequence[str] | None = None,
) -> list[str]:
    """Require a complete, ordered mapping of source IDs without choosing document roles."""
    sections = extraction.sections.model_dump()
    counts = Counter(block_id for ids in sections.values() for block_id in ids)
    expected = set(range(1, block_count + 1))
    errors: list[str] = []
    if missing := sorted(expected - counts.keys()):
        errors.append(f"sections 遗漏原文块 ID {missing}")
    if unknown := sorted(counts.keys() - expected):
        errors.append(f"sections 引用了不存在的原文块 ID {unknown}")
    if duplicate := sorted(key for key, count in counts.items() if count > 1):
        errors.append(f"sections 中原文块 ID 重复 {duplicate}")
    for role, ids in sections.items():
        if ids != sorted(ids):
            errors.append(f"sections.{role} 必须按原文 ID 顺序排列")

    if extraction.dimension_candidates is not None:
        excluded_roles = {"cover", "teacher_review", "unclassified"}
        student_ids = expected.intersection(
            block_id
            for role, ids in sections.items()
            if role not in excluded_roles
            for block_id in ids
        )
        for dimension, ids in extraction.dimension_candidates.model_dump().items():
            field = f"dimension_candidates.{dimension}"
            if ids != sorted(set(ids)):
                errors.append(f"{field} 必须按原文 ID 顺序排列且不重复")
            if invalid := sorted(set(ids) - student_ids):
                errors.append(f"{field} 必须引用学生论文区段中的有效原文块 ID，需核对 {invalid}")

    errors.extend(_reference_errors(extraction, block_count, source_texts))

    grouped: set[int] = set()
    for index, group in enumerate(extraction.heading_groups):
        ids = group.block_ids
        if (
            ids != list(range(ids[0], ids[0] + len(ids)))
            or set(ids) - set(sections[group.role])
            or grouped.intersection(ids)
        ):
            errors.append(f"heading_groups[{index}] 必须引用对应区段内相邻且未分组的 ID")
        grouped.update(ids)

    if extraction.inline_sections:
        if source_texts is None or len(source_texts) != block_count:
            errors.append("校验 inline_sections 时必须提供完整的原文块文本")
            return errors
        inline_sources: set[int] = set()
        for index, inline in enumerate(extraction.inline_sections):
            source_id = inline.source_id
            field = f"inline_sections[{index}]"
            if source_id not in expected or source_id not in extraction.sections.abstract:
                errors.append(f"{field}.source_id 必须引用 sections.abstract 中的有效 ID")
                continue
            if source_id in inline_sources:
                errors.append(f"{field}.source_id 已经提交过内嵌关键词")
            inline_sources.add(source_id)
            source_text = source_texts[source_id - 1]
            exact_text = inline.exact_text
            start = source_text.find(exact_text)
            if (
                not exact_text.strip()
                or start < 0
                or exact_text == source_text
                or source_text.find(exact_text, start + 1) >= 0
            ):
                errors.append(f"{field}.exact_text 必须是原文块中唯一的非空连续片段")
    return errors


def _reference_errors(
    extraction: CourseExtraction, block_count: int, source_texts: Sequence[str] | None
) -> list[str]:
    reference_blocks = set(extraction.sections.references)
    valid_reference_blocks = {
        source_id for source_id in reference_blocks if source_id <= block_count
    }
    heading_ids = extraction.reference_heading_blocks
    heading_blocks = set(heading_ids)
    errors: list[str] = []
    if heading_ids != sorted(heading_blocks) or heading_blocks - reference_blocks:
        errors.append("reference_heading_blocks 必须按原文顺序引用 references 内不重复的 ID")

    has_source_texts = source_texts is not None and len(source_texts) == block_count
    lines_by_id: dict[int, list[str]] = {}
    used_blocks: set[int] = set()
    partial_coverage: dict[int, set[int]] = {}
    last_end = (0, 0)
    for index, entry in enumerate(extraction.reference_entries):
        field = f"reference_entries[{index}]"
        ids = entry.block_ids
        if ids != sorted(set(ids)) or set(ids) - valid_reference_blocks:
            errors.append(f"{field}.block_ids 必须按原文顺序引用 references 内有效且未重复的 ID")
            continue
        ranges = {span.source_id: span for span in entry.line_ranges}
        if len(ranges) != len(entry.line_ranges) or set(ranges) - set(ids):
            errors.append(f"{field}.line_ranges 必须引用本条文献 block_ids 内不重复的 ID")
            continue
        if ranges and not has_source_texts:
            errors.append(f"校验 {field}.line_ranges 时必须提供完整的原文块文本")
            continue

        spans: list[tuple[int, int, int]] = []
        for source_id in ids:
            if source_id not in lines_by_id and source_texts is not None and has_source_texts:
                lines_by_id[source_id] = source_texts[source_id - 1].splitlines()
            lines = lines_by_id.get(source_id, [])
            if source_id not in ranges:
                spans.append((source_id, 1, max(1, len(lines))))
                continue
            span = ranges[source_id]
            first_nonempty = next((i for i, line in enumerate(lines, 1) if line.strip()), 0)
            includes_heading = (
                source_id in heading_blocks and span.start_line <= first_nonempty <= span.end_line
            )
            if (
                not span.start_line <= span.end_line <= len(lines)
                or not any(line.strip() for line in lines[span.start_line - 1:span.end_line])
                or includes_heading
            ):
                errors.append(
                    f"{field}.line_ranges 的原文块 {source_id} 行范围无效或包含文献标题"
                )
                continue
            spans.append((source_id, span.start_line, span.end_line))
        if len(spans) != len(ids):
            continue
        if spans[0][:2] <= last_end:
            errors.append(
                f"{field} 的原文范围与前一条重叠或顺序有误。"
                "同一块包含多条文献时须为各条填写独立的 line_ranges"
            )
            continue
        last_end = (spans[-1][0], spans[-1][2])
        used_blocks.update(ids)
        for source_id, start, end in spans:
            if source_id in ranges:
                partial_coverage.setdefault(source_id, set()).update(range(start, end + 1))

    if extraction.bibliography_status == "identified":
        if not extraction.reference_entries:
            errors.append("bibliography_status 为 identified 时必须有 reference_entries")
        if missing := sorted(reference_blocks - heading_blocks - used_blocks):
            errors.append(
                f"reference_entries 和 reference_heading_blocks 未覆盖文献区 ID {missing}"
            )
        for source_id, covered in partial_coverage.items():
            required = {i for i, line in enumerate(lines_by_id[source_id], 1) if line.strip()}
            if source_id in heading_blocks:
                required.remove(min(required))
            if missing_lines := sorted(required - covered):
                errors.append(f"reference_entries 未覆盖原文块 {source_id} 的第 {missing_lines} 行")
    elif extraction.bibliography_status == "confirmed_missing" and extraction.reference_entries:
        errors.append("bibliography_status 为 confirmed_missing 时 reference_entries 必须为空")
    elif extraction.bibliography_status == "uncertain" and not (
        extraction.bibliography_issue or ""
    ).strip():
        errors.append("bibliography_status 为 uncertain 时必须说明 bibliography_issue")
    return errors


def _parse_response(response: ModelResponse) -> tuple[CourseExtraction | None, list[str]]:
    if response.tool_calls:
        if len(response.tool_calls) != 1 or response.tool_calls[0].name != EXTRACT_TOOL:
            return None, [f"必须只提交一次 {EXTRACT_TOOL}"]
        payload: object = response.tool_calls[0].arguments
    else:
        try:
            payload = json.loads(response.content or "")
        except (ValueError, RecursionError):
            return None, [f"输出必须是一个完整的 JSON 对象，或调用 {EXTRACT_TOOL}"]
    try:
        return _CourseExtractionSubmission.model_validate(payload), []
    except ValidationError as exc:
        errors = []
        for error in exc.errors(include_context=False, include_input=False, include_url=False):
            # For an extra property the final path segment comes from the response itself.
            location = error["loc"][:-1] if error["type"] == "extra_forbidden" else error["loc"]
            path = ".".join(map(str, location)) or "顶层对象"
            if path == "dimension_candidates" and error["type"] in {"missing", "model_type"}:
                errors.append("dimension_candidates 必须是包含六个维度候选列表的对象")
            elif path.startswith("dimension_candidates.") and error["type"] == "missing":
                errors.append(f"{path} 缺少候选列表，没有合适候选时填空数组")
            else:
                errors.append(f"{path}: {error['msg']}")
        return None, list(dict.fromkeys(errors))


async def extract_course_document(
    model: ModelPort, source: CourseExtractionInput
) -> CourseExtractionResult:
    """Submit the original blocks and retry an invalid structural response once."""
    attempts: list[CourseExtractionAttempt] = []
    if not source.blocks:
        return CourseExtractionResult(
            source_sha256=source.source_sha256, extraction=None, attempts=attempts
        )

    prompt = files("paper_reviewer.agents.prompts").joinpath("course_extraction.txt").read_text(
        encoding="utf-8"
    )
    source_format = source.document.source_format.value
    source_payload = {
        "source_format": source_format,
        "page_count": source.document.page_count if source_format == "pdf" else None,
        "source_blocks": [
            {
                "id": index,
                "page": block.page if source_format == "pdf" else None,
                "bbox": block.bbox,
                "paragraph_number": block.paragraph_number,
                "line_count": len(block.text.splitlines()),
                "text": block.text,
            }
            for index, block in enumerate(source.blocks, start=1)
        ],
    }
    tool = ToolSpec(
        name=EXTRACT_TOOL,
        description="提交完整的原文区段、参考文献条目、读取问题及六维证据候选。",
        parameters=_CourseExtractionSubmission.model_json_schema(),
    )
    messages = [
        Message(role="system", content=prompt),
        Message(role="user", content=json.dumps(source_payload, ensure_ascii=False)),
    ]
    source_texts = tuple(block.text for block in source.blocks)
    extraction = None
    for attempt in range(1, 3):
        request = ModelRequest(
            messages=messages,
            tools=[tool],
            forced_tool_name=EXTRACT_TOOL,
            max_output_tokens=min(16_384, max(8_192, 2048 + 20 * len(source.blocks))),
            trace_id=f"{source.source_sha256[:24]}:course-extraction:{attempt}",
            idempotency_key=f"{source.source_sha256[:24]}:course-extraction:{attempt}",
        )
        try:
            async with asyncio.timeout(120):
                response = await model.complete(request)
        except Exception as exc:
            errors = [f"模型调用失败（{type(exc).__name__}）"]
        else:
            extraction, errors = _parse_response(response)
            if extraction is not None:
                errors = validate_course_extraction(
                    extraction, len(source.blocks), source_texts=source_texts
                )
        attempts.append(CourseExtractionAttempt(attempt=attempt, errors=errors))
        if not errors:
            break
        extraction = None
        guidance = (
            "每个原文块 ID 必须在 sections 中归类一次。"
            "独立关键词块归 sections.keywords；仅摘要和关键词共享同一原文块时，"
            "用该摘要块的 ID 和逐字原文片段填写 inline_sections。"
        )
        if any("reference_entries" in error for error in errors):
            guidance += (
                "同一块含多条真实文献时，用独立的 line_ranges 逐条引用，覆盖各条正文及续行。"
                "核对文献区块归属，模板占位符、著录说明及示范条目归 unclassified。"
            )
        if any("dimension_candidates" in error for error in errors):
            guidance += (
                "填写 dimension_candidates 的全部六个维度。"
                "每维只填写有效学生论文原文块 ID，按原文顺序排列且不重复。"
                "没有合适候选时填空数组。"
            )
        messages = [
            *messages[:2],
            Message(
                role="user",
                content=json.dumps(
                    {
                        "validation_errors": errors,
                        "instruction": (
                            "根据校验错误重新核对全部原文块，重新提交完整结构。" + guidance
                        ),
                    },
                    ensure_ascii=False,
                ),
            ),
        ]
    return CourseExtractionResult(
        source_sha256=source.source_sha256, extraction=extraction, attempts=attempts
    )
