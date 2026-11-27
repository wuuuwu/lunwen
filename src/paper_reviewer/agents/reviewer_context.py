from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from itertools import groupby

from paper_reviewer.domain.document import DocumentBlock
from paper_reviewer.domain.evidence import EvidenceItem
from paper_reviewer.tools.evidence_reader import EvidenceReaderTools, register_evidence_tools
from paper_reviewer.tools.paper_reader import PaperReaderTools, register_paper_tools
from paper_reviewer.tools.registry import ToolRegistry
from paper_reviewer.validation.evidence_references import EvidenceIndex


@dataclass(frozen=True, slots=True)
class ReviewerReadContext:
    """Shared paper/evidence read context for reviewer-style agents."""

    registry: ToolRegistry
    evidence_index: EvidenceIndex
    paper_reader: PaperReaderTools
    paper_overview: list[dict[str, object]]
    source_ordinals: dict[str, str]


def build_reviewer_read_context(
    *,
    blocks: list[DocumentBlock],
    evidence: list[EvidenceItem],
    include_source_ordinals: bool = False,
    source_ordinals: Mapping[str, str] | None = None,
) -> ReviewerReadContext:
    ordinals: dict[str, str] = {}
    if include_source_ordinals:
        if source_ordinals:
            ordinals = {block.block_id: source_ordinals[block.block_id] for block in blocks}
        else:
            ordinals = {block.block_id: str(i) for i, block in enumerate(blocks, start=1)}
    registry = ToolRegistry()
    paper_reader = PaperReaderTools(blocks, source_ordinals=ordinals)
    register_paper_tools(registry, paper_reader)
    register_evidence_tools(registry, EvidenceReaderTools(evidence))
    return ReviewerReadContext(
        registry=registry,
        evidence_index=EvidenceIndex.build(blocks=blocks, evidence=evidence),
        paper_reader=paper_reader,
        source_ordinals=ordinals,
        paper_overview=[
            {
                "block_id": block.block_id,
                "page": block.page,
                "type": block.block_type.value,
                "text": block.text[:1200],
                **(
                    {
                        "source_ordinal": ordinals[block.block_id],
                        "paragraph_number": block.paragraph_number,
                    }
                    if include_source_ordinals
                    else {}
                ),
            }
            for block in blocks[:12]
        ],
    )


def course_reading_ranges(
    memberships: Mapping[str, Collection[str]], source_ordinals: Mapping[str, str]
) -> dict[str, list[dict[str, str]]]:
    """Compress source-ordered memberships into inclusive visible-source ranges."""
    ranges: dict[str, list[dict[str, str]]] = {}
    for name, block_ids in memberships.items():
        members = set(block_ids)
        ranges[name] = []
        for included, group in groupby(source_ordinals, key=members.__contains__):
            if included:
                ordinals = [source_ordinals[block_id] for block_id in group]
                ranges[name].append({"start_source": ordinals[0], "end_source": ordinals[-1]})
    return ranges


def course_dimension_reading_context(
    *,
    reading_blocks: Mapping[str, Collection[str]],
    candidate_blocks: Mapping[str, Collection[str]],
    source_ordinals: Mapping[str, str],
) -> dict[str, dict[str, object]]:
    context = {}
    for dimension_id, ranges in course_reading_ranges(reading_blocks, source_ordinals).items():
        candidates = set(candidate_blocks.get(dimension_id, ()))
        context[dimension_id] = {
            "reading_ranges": ranges,
            "candidate_source_ordinals": [
                ordinal for block_id, ordinal in source_ordinals.items() if block_id in candidates
            ],
        }
    return context


def finding_evidence_blocks(
    *,
    finding_block_ids: Collection[str | None],
    index: EvidenceIndex,
) -> list[dict[str, object]]:
    return [
        {
            "block_id": block.block_id,
            "page": block.page,
            "section_path": block.section_path,
            "text": block.text,
        }
        for block_id in sorted(item for item in finding_block_ids if item is not None)
        if (block := index.block_by_id.get(block_id)) is not None
    ]
