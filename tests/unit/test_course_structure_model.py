from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace
from typing import cast

import pytest

from paper_reviewer.application.course_structure import PreparedCourseStructure
from paper_reviewer.application.course_structure_model import (
    ANNOTATE_TOOL,
    SECTIONS,
    CourseStructureProposal,
    annotate_course_structure,
    validate_cached_course_structure,
    validate_course_structure,
)
from paper_reviewer.domain.document import DocumentBlock
from paper_reviewer.ports.model import ModelRequest, ModelResponse, ToolCall


def _block(text: str, left: int, *, page: int = 4) -> DocumentBlock:
    return DocumentBlock.create(
        document_id="course-test", page=page, text=text, bbox=(left, 20, left + 8, 30)
    )


def _prepared(
    blocks: list[DocumentBlock],
    sections: dict[str, list[str]],
    bibliography_status: str = "identified",
    *,
    reference_heading_ids: set[str] | None = None,
) -> PreparedCourseStructure:
    return cast(
        PreparedCourseStructure,
        SimpleNamespace(
            document=SimpleNamespace(
                source_path="private/student-original.pdf", title="教师原分 78"
            ),
            blocks=blocks,
            sections={role: sections.get(role, []) for role in SECTIONS},
            bibliography_status=bibliography_status,
            reference_heading_ids=reference_heading_ids or set(),
            source_sha256="a" * 64,
        ),
    )


class _Model:
    def __init__(self, payload: dict[str, object] | None) -> None:
        self.payload = payload
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if self.payload is None:
            raise TimeoutError("opaque provider detail must not appear")
        return ModelResponse(
            tool_calls=[ToolCall(id="one", name=ANNOTATE_TOOL, arguments=self.payload)]
        )


@pytest.mark.asyncio
async def test_one_model_call_accepts_reconstructed_heading_and_preserves_source() -> None:
    fragments = [_block(char, i * 8) for i, char in enumerate("参考文献")]
    entry = _block("[1] 原件中已有条目。", 40)
    fragments[0].raw_text = "private origin"
    original_hashes = [b.content_hash for b in fragments]
    ids = [b.block_id for b in fragments]
    prepared = _prepared(
        [*fragments, entry],
        {"references": [entry.block_id], "unclassified": ids},
    )
    proposal = deepcopy(prepared.sections)
    proposal["references"] = [*ids, entry.block_id]
    proposal["unclassified"] = []
    model = _Model({"sections": proposal, "heading_groups": [ids]})

    result = await annotate_course_structure(model, prepared)

    assert result.mode == "accepted"
    assert result.sections == proposal
    assert [group.text for group in result.heading_groups] == ["参考文献"]
    assert [source.block_id for source in result.heading_groups[0].sources] == ids
    assert {source.page for source in result.heading_groups[0].sources} == {4}
    assert [b.text for b in fragments] == list("参考文献")
    assert [b.content_hash for b in fragments] == original_hashes
    assert len(model.requests) == 1
    assert model.requests[0].forced_tool_name == ANNOTATE_TOOL
    sent = model.requests[0].messages[-1].content
    assert sent
    assert "private" not in sent
    assert "教师原分" not in sent
    assert json.loads(sent)["blocks"][0]["block_id"] == fragments[0].block_id
    assert validate_cached_course_structure(prepared, result)
    result.heading_groups[0].text = "改写的文献"
    assert not validate_cached_course_structure(prepared, result)


@pytest.mark.parametrize("change", ["unknown", "duplicate", "swapped", "missing", "moved"])
def test_invalid_coverage_or_order_falls_back_to_verified_roles(change: str) -> None:
    blocks = [_block("保留句子甲。", 1), _block("保留句子乙。", 28)]
    ids = [block.block_id for block in blocks]
    prepared = _prepared(blocks, {"body": ids})
    sections = deepcopy(prepared.sections)
    if change == "unknown":
        sections["body"][1] = "0" * 24
    elif change == "duplicate":
        sections["body"].append(ids[0])
    elif change == "swapped":
        sections["body"].reverse()
    elif change == "missing":
        sections["body"].pop()
    else:
        sections["body"].pop()
        sections["title"] = [ids[1]]
    proposal = CourseStructureProposal.model_validate({"sections": sections})

    result = validate_course_structure(prepared, proposal)

    assert result.mode == "fallback"
    assert result.sections == prepared.sections
    assert result.proposal is proposal
    assert result.rejected_block_ids
    assert validate_cached_course_structure(prepared, result)


@pytest.mark.parametrize("failure", ["cross_page", "distant", "uncertain", "wrong_text"])
def test_group_rejects_unverified_heading_or_reference_section(failure: str) -> None:
    first = _block("参考", 0)
    second = _block(
        "资料来源的段落" if failure == "wrong_text" else "文献",
        100 if failure == "distant" else 10,
        page=5 if failure == "cross_page" else 4,
    )
    ids = [first.block_id, second.block_id]
    prepared = _prepared(
        [first, second],
        {"unclassified": ids},
        "uncertain" if failure == "uncertain" else "identified",
    )
    sections = deepcopy(prepared.sections)
    sections["references"] = ids
    sections["unclassified"] = []
    proposal = CourseStructureProposal.model_validate(
        {"sections": sections, "heading_groups": [ids]}
    )

    result = validate_course_structure(prepared, proposal)

    assert result.mode == "fallback"
    assert not result.heading_groups
    assert result.sections == prepared.sections
    assert result.bibliography_status == prepared.bibliography_status


@pytest.mark.asyncio
async def test_unsupported_fields_are_not_saved_or_retried() -> None:
    block = _block("原文。", 10)
    prepared = _prepared([block], {"body": [block.block_id]})
    model = _Model({"sections": prepared.sections, "rewrite": "模型改写"})

    result = await annotate_course_structure(model, prepared)

    assert result.mode == "fallback"
    assert result.proposal is None
    assert result.sections == prepared.sections
    assert "模型改写" not in result.model_dump_json()
    assert len(model.requests) == 1


@pytest.mark.asyncio
async def test_timeout_is_safe_and_an_unsafe_empty_input_is_never_sent() -> None:
    block = _block("原文。", 10)
    model = _Model(None)
    result = await annotate_course_structure(model, _prepared([block], {"body": [block.block_id]}))

    assert result.mode == "fallback"
    assert "opaque provider detail" not in result.model_dump_json()
    assert len(model.requests) == 1

    await annotate_course_structure(model, _prepared([], {}))
    assert len(model.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["timeout", "omitted", "echoed"])
async def test_locally_verified_heading_groups_survive_model_fallback_or_omission(
    response: str,
) -> None:
    headings = [
        _block(text, index * 8)
        for index, text in enumerate(["参", "考", "文", "献", "参考书目", "引", "用", "文", "献"])
    ]
    ids = [heading.block_id for heading in headings]
    prepared = _prepared(headings, {"references": ids}, reference_heading_ids=set(ids))
    payload = {
        "sections": prepared.sections,
        "heading_groups": [ids[:4]] if response == "echoed" else [],
    }
    model = _Model(None if response == "timeout" else payload)

    result = await annotate_course_structure(model, prepared)

    assert result.mode == ("fallback" if response == "timeout" else "accepted")
    assert [group.text for group in result.heading_groups] == ["参考文献", "引用文献"]
    assert [[part.block_id for part in group.sources] for group in result.heading_groups] == [
        ids[:4],
        ids[5:],
    ]
    assert validate_cached_course_structure(prepared, result)
    result.heading_groups.clear()
    assert not validate_cached_course_structure(prepared, result)
