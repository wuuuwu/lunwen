from __future__ import annotations

import json

import pytest

from paper_reviewer.agents.reviewer import run_reviewer
from paper_reviewer.config import ReviewerProfile
from paper_reviewer.domain.course_assessment import CourseDocumentChecks, CourseScoringPolicy
from paper_reviewer.domain.document import DocumentBlock, DocumentFormat, DocumentInfo
from paper_reviewer.domain.rubric import RubricDimension, ScoreAnchor
from paper_reviewer.ports.model import ModelRequest, ModelResponse, ToolCall


def _dimension(key: str) -> RubricDimension:
    return RubricDimension(
        dimension_id=key,
        title=key,
        description="根据原文评价。",
        checks=["按具体表现评价。"],
        weight=20,
        maximum_score=100,
        anchors=[ScoreAnchor(minimum=85, maximum=89, label="良好", description="达到要求。")],
    )


@pytest.mark.asyncio
async def test_short_course_reading_context_contains_roles_and_unlabeled_body_once() -> None:
    texts = ["摘要文字", "第一节", "正文中未标候选的段落", "第三节", "参考文献条目", "附录"]
    blocks = [DocumentBlock.create(document_id="paper", page=1, text=text) for text in texts]
    first, heading, body, last, reference, appendix = [block.block_id for block in blocks]
    ordinals = dict(zip((block.block_id for block in blocks), ["3", "7", "8", "11", "19", "22"],
                        strict=True))
    checks = CourseDocumentChecks(
        source_ordinals=ordinals,
        section_blocks={
            "abstract": [first], "body": [heading, body, last], "references": [reference],
            "appendix": [appendix], "cover": ["hidden"],
        },
        dimension_reading_blocks={
            "writing_expression": [last, first, body, heading],
            "citation_format": [reference, heading, body, last, appendix],
        },
        dimension_candidate_blocks={
            "task_completion": [appendix],
            "writing_expression": [last, reference, "hidden", heading],
            "citation_format": [reference, heading],
        },
    )
    requests: list[ModelRequest] = []

    class Model:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            requests.append(request)
            return ModelResponse(content=json.dumps({
                "reviewer_id": "reviewer",
                "summary": "已评阅。",
                "findings": [],
                "dimension_scores": {
                    key: {"score": 87, "explanation": "按原文评阅。"}
                    for key in ("writing_expression", "citation_format")
                },
            }))

    result = await run_reviewer(
        run_id="run",
        model=Model(),
        reviewer=ReviewerProfile(reviewer_id="reviewer", title="评阅", description="课程论文"),
        dimensions=[_dimension("writing_expression"), _dimension("citation_format")],
        document=DocumentInfo(document_id="paper", source_path="anonymous.pdf", sha256="x",
                              page_count=1),
        blocks=blocks,
        evidence=[],
        scoring_enabled=True,
        max_repairs=0,
        require_dimension_scores=True,
        document_checks=checks,
    )

    [request] = requests
    prompt = request.messages[1].content or "{}"
    payload = json.loads(prompt)
    assert [row["source_ordinal"] for row in payload["complete_anonymous_paper"]] == list(
        ordinals.values()
    )
    assert prompt.count(texts[2]) == 1
    assert "paper_overview" not in payload
    assert "paper_reading_index" not in payload
    assert payload["paper_section_ranges"]["body"] == [{"start_source": "7", "end_source": "11"}]
    assert "cover" not in payload["paper_section_ranges"]
    assert "hidden" not in prompt
    assert payload["dimension_reading_context"] == {
        "writing_expression": {
            "reading_ranges": [{"start_source": "3", "end_source": "11"}],
            "candidate_source_ordinals": ["7", "11", "19"],
        },
        "citation_format": {
            "reading_ranges": [{"start_source": "7", "end_source": "22"}],
            "candidate_source_ordinals": ["7", "19"],
        },
    }
    assert "代表性" in (request.messages[0].content or "")
    assert set(result.dimension_scores) == {"writing_expression", "citation_format"}


@pytest.mark.asyncio
@pytest.mark.parametrize("source_format", [DocumentFormat.PDF, DocumentFormat.DOCX])
async def test_long_course_range_reader_returns_unlabeled_original_evidence(
    source_format: DocumentFormat,
) -> None:
    word = source_format is DocumentFormat.DOCX
    blocks = [
        DocumentBlock.create(
            document_id="paper",
            page=1 if word else 2 + index // 32,
            paragraph_number=25 + index if word else None,
            text=f"正文原句 {index} { '细节 ' * 110 }。",
        )
        for index in range(203)
    ]
    ordinals = {block.block_id: str(3 + index * 2) for index, block in enumerate(blocks)}
    checks = CourseDocumentChecks(
        source_ordinals=ordinals,
        section_blocks={"body": list(ordinals)},
        dimension_candidate_blocks={"structure_logic": [blocks[6].block_id]},
    )
    windows: list[dict[str, str]] = []

    class Model:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            tool_messages = [message for message in request.messages if message.role == "tool"]
            if not tool_messages:
                payload = json.loads(request.messages[1].content or "{}")
                assert "complete_anonymous_paper" not in payload
                assert payload["dimension_reading_context"] == {
                    "structure_logic": {
                        "reading_ranges": [{"start_source": "3", "end_source": "407"}],
                        "candidate_source_ordinals": ["15"],
                    },
                }
                index = payload["paper_reading_index"]
                assert index["read_tool"] == "read_blocks"
                assert index["available_source_count"] == 203
                windows.extend(index["windows"])
                assert len(windows) > 1 and windows[0]["start_source"] == "3"
                if word:
                    assert windows[-1]["last_paragraph_number"] == 227
                else:
                    assert windows[-1]["last_page"] == 8
                return ModelResponse(tool_calls=[ToolCall(
                    id="read-first", name="read_blocks",
                    arguments={"start_source": "3", "end_source": "407"},
                )])
            result = json.loads(tool_messages[-1].content or "{}")
            if len(tool_messages) == 1:
                assert result["next_source_ordinal"] == windows[1]["start_source"]
                assert result["blocks"][-1]["source_ordinal"] == windows[0]["end_source"]
                assert [item["source_ordinal"] for item in result["blocks"][:3]] == ["3", "5", "7"]
                return ModelResponse(tool_calls=[ToolCall(
                    id="read-last", name="read_blocks", arguments={
                        "start_source": windows[-1]["start_source"], "end_source": "407",
                    },
                )])
            assert result["next_source_ordinal"] is None
            last = result["blocks"][-1]
            assert last["block_id"] == blocks[-1].block_id
            assert last["text"] == blocks[-1].text
            return ModelResponse(content=json.dumps({
                "reviewer_id": "reviewer",
                "summary": "核对原文。",
                "findings": [],
                "dimension_scores": {
                    "structure_logic": {
                        "score": 87,
                        "anchor_label": "良好",
                        "explanation": "核对章节结尾。",
                        "evidence_slots": [last["source_ordinal"]],
                    },
                },
            }))

    result = await run_reviewer(
        run_id="run",
        model=Model(),
        reviewer=ReviewerProfile(
            reviewer_id="reviewer", title="评阅", description="课程论文",
            allowed_tools=["read_blocks"], max_tool_calls=2,
        ),
        dimensions=[_dimension("structure_logic")],
        document=DocumentInfo(document_id="paper", source_path="anonymous", sha256="x",
                              page_count=blocks[-1].page, source_format=source_format),
        blocks=blocks,
        evidence=[],
        scoring_enabled=True,
        max_repairs=0,
        require_dimension_scores=True,
        course_policy=CourseScoringPolicy(
            version="test", context="test", strict_evidence=True,
            dimension_scale="anchored-three-point",
        ),
        document_checks=checks,
        course_source_ordinals=True,
    )

    [reference] = result.dimension_scores["structure_logic"].paper_evidence
    assert reference.block_id == blocks[-1].block_id
    assert reference.page == blocks[-1].page
