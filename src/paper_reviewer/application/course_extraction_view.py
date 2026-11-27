"""Project validated AI extraction into the course review's source-backed view."""

from __future__ import annotations

from collections.abc import Iterator, Sequence

from paper_reviewer.application.course_extraction import CourseExtraction
from paper_reviewer.application.course_extraction_input import CourseExtractionInput
from paper_reviewer.application.course_structure import (
    COURSE_STRUCTURE_SECTIONS,
    PreparedCourseStructure,
    build_structured_course_checks,
)
from paper_reviewer.domain.course_assessment import (
    CourseDocumentChecks,
    CourseInlineKeyword,
    CourseReferenceEntrySource,
    CourseReferenceSource,
    CourseSourceHeading,
    CourseSourceLocation,
)
from paper_reviewer.domain.document import DocumentBlock

AI_EXTRACTED_CHECKS_VERSION = "course-document-checks-4-ai-extracted"

_DIMENSION_READING_SECTIONS = {
    "task_completion": ("title", "abstract", "body", "appendix"),
    "course_knowledge_application": ("abstract", "body", "appendix"),
    "argument_evidence": ("abstract", "body", "appendix"),
    "structure_logic": ("title", "abstract", "toc", "body", "appendix"),
    "writing_expression": ("abstract", "body"),
    "citation_format": ("abstract", "body", "references", "appendix"),
}


def course_reading_section_blocks(
    checks: CourseDocumentChecks, blocks: Sequence[DocumentBlock]
) -> dict[str, list[str]]:
    """Return section memberships for the supplied student blocks in reading order."""
    ordered_ids = list(dict.fromkeys(block.block_id for block in blocks))
    if not checks.section_blocks:
        return {"body": ordered_ids}
    sections = {}
    for role, ids in checks.section_blocks.items():
        if role not in {"cover", "teacher_review"}:
            included = set(ids)
            sections[role] = [block_id for block_id in ordered_ids if block_id in included]
    return sections


def course_dimension_reading_blocks(
    checks: CourseDocumentChecks, blocks: Sequence[DocumentBlock]
) -> dict[str, list[str]]:
    """Load the initial reading ranges, deriving them from saved sections for older runs."""
    ordered_ids = list(dict.fromkeys(block.block_id for block in blocks))
    sections = course_reading_section_blocks(checks, blocks)
    ranges: dict[str, list[str]] = {}
    for dimension, roles in _DIMENSION_READING_SECTIONS.items():
        saved = checks.dimension_reading_blocks.get(dimension)
        if saved is not None:
            included = set(saved)
        else:
            included = {block_id for role in roles for block_id in sections.get(role, [])}
        ranges[dimension] = [block_id for block_id in ordered_ids if block_id in included]
    return ranges


def build_extracted_review_view(
    source: CourseExtractionInput, extraction: CourseExtraction
) -> tuple[CourseDocumentChecks, list[DocumentBlock], list[dict[str, object]]]:
    by_number = dict(enumerate(source.blocks, start=1))
    sections = {
        role: [by_number[number].block_id for number in getattr(extraction.sections, role)]
        for role in COURSE_STRUCTURE_SECTIONS
    }
    included = {block_id for ids in sections.values() for block_id in ids}
    issues: dict[str, list[str]] = {}
    if extraction.body_issue:
        issues["task_completion"] = [extraction.body_issue]
        issues["structure_logic"] = [extraction.body_issue]
    if extraction.bibliography_issue:
        issues["citation_format"] = [extraction.bibliography_issue]
    prepared = PreparedCourseStructure(
        document=source.document,
        blocks=[block for block in source.blocks if block.block_id in included],
        sections=sections,
        source_sha256=source.source_sha256,
        warnings=list(dict.fromkeys(reason for reasons in issues.values() for reason in reasons)),
        extraction_issues=issues,
        bibliography_status=extraction.bibliography_status,
    )
    checks, blocks = build_structured_course_checks(
        prepared,
        sections,
        extracted_reference_numbers=[entry.number for entry in extraction.reference_entries],
    )
    checks.version = AI_EXTRACTED_CHECKS_VERSION
    checks.source_ordinals = {
        block.block_id: str(number)
        for number, block in by_number.items()
        if block.block_id in included
    }
    checks.dimension_reading_blocks = course_dimension_reading_blocks(checks, blocks)
    if extraction.dimension_candidates is not None:
        for dimension, ids in extraction.dimension_candidates.model_dump().items():
            candidate_ids = set(ids)
            checks.dimension_candidate_blocks[dimension] = [
                block.block_id
                for number, block in by_number.items()
                if number in candidate_ids and block.block_id in included
            ]
    for excerpt in extraction.inline_sections:
        block = by_number[excerpt.source_id]
        checks.inline_keywords.append(CourseInlineKeyword(
            block_id=block.block_id,
            page=block.page,
            paragraph_number=block.paragraph_number,
            exact_text=excerpt.exact_text,
        ))
    for heading in extraction.heading_groups:
        fragments = [by_number[number] for number in heading.block_ids]
        checks.heading_groups.append(CourseSourceHeading(
            role=heading.role,
            text="".join(block.text for block in fragments),
            sources=[
                CourseSourceLocation(
                    block_id=block.block_id,
                    page=block.page,
                    paragraph_number=block.paragraph_number,
                    bbox=block.bbox,
                )
                for block in fragments
            ],
        ))
    for entry in extraction.reference_entries:
        spans = {span.source_id: span for span in entry.line_ranges}
        locations = []
        for number in entry.block_ids:
            block = by_number[number]
            span = spans.get(number)
            locations.append(CourseReferenceSource(
                block_id=block.block_id,
                page=block.page,
                paragraph_number=block.paragraph_number,
                bbox=block.bbox,
                start_line=span.start_line if span is not None else None,
                end_line=span.end_line if span is not None else None,
            ))
        checks.reference_entries.append(CourseReferenceEntrySource(
            number=entry.number,
            sources=locations,
        ))
    return checks, blocks, [heading.model_dump() for heading in checks.heading_groups]


def iter_extracted_references(
    checks: CourseDocumentChecks, blocks: list[DocumentBlock]
) -> Iterator[tuple[CourseReferenceEntrySource, str]]:
    """Read each extracted entry from the same blocks used for source-line validation."""
    by_id = {block.block_id: block for block in blocks}
    for entry in checks.reference_entries:
        parts = []
        for location in entry.sources:
            text = by_id[location.block_id].text
            if location.start_line is not None:
                text = "\n".join(text.splitlines()[location.start_line - 1:location.end_line])
            parts.append(text)
        yield entry, "\n".join(parts)
