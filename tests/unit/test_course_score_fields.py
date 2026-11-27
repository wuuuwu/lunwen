from __future__ import annotations

import json
from collections.abc import Collection

import pytest

from paper_reviewer.agents.course_score_fields import (
    CourseScoreField,
    CourseScoreFields,
    complete_course_score_fields,
)
from paper_reviewer.agents.loop import FINAL_OUTPUT_TOOL_NAME
from paper_reviewer.domain.document import DocumentBlock
from paper_reviewer.domain.review import ScoreProposal
from paper_reviewer.ports.model import ModelRequest, ModelResponse, ToolCall
from paper_reviewer.tools.paper_reader import PaperReaderTools, register_paper_tools
from paper_reviewer.tools.registry import ToolRegistry


class _ScriptedModel:
    def __init__(self, *responses: ModelResponse) -> None:
        self.requests: list[ModelRequest] = []
        self._responses = iter(responses)

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return next(self._responses)


def _submission(arguments: dict[str, object]) -> ModelResponse:
    return ModelResponse(
        tool_calls=[ToolCall(id="final", name=FINAL_OUTPUT_TOOL_NAME, arguments=arguments)]
    )


async def test_inline_supplement_locks_score_and_exposes_only_requested_fields() -> None:
    model = _ScriptedModel(_submission({"evidence_slots": ["13"]}))
    proposal = ScoreProposal(
        score=87,
        explanation="正文解释了基本过程。",
        anchor_label="良好",
        band_position="middle",
        upper_band_gap="缺少实测对照。",
        finding_ids=["private-id"],
    )

    fields = await complete_course_score_fields(
        model=model,
        registry=ToolRegistry(),
        run_id="run",
        reviewer_id="course",
        dimension_id="depth",
        dimension_title="内容深度",
        proposal=proposal,
        missing_fields={"evidence_slots"},
        source_segments=[
            {
                "source_ordinal": "13",
                "text": "匿名正文",
                "file_name": "private-name",
            }
        ],
        fixed_issue_slots={
            "1": {
                "claim": "对照缺失。",
                "source_ordinals": ["13"],
                "finding_id": "private-id",
            }
        },
    )

    assert fields == CourseScoreFields(evidence_slots=["13"])
    assert proposal.evidence_slots is None
    [request] = model.requests
    assert request.forced_tool_name == FINAL_OUTPUT_TOOL_NAME
    assert request.idempotency_key == "run:course:score_fields:depth:turn:submit"
    [tool] = request.tools
    assert tool.parameters["additionalProperties"] is False
    assert tool.parameters["required"] == ["evidence_slots"]
    properties = tool.parameters["properties"]
    assert isinstance(properties, dict)
    assert properties.keys() == {"evidence_slots"}
    prompt = request.messages[1].content or ""
    payload = json.loads(prompt)
    assert payload["locked_proposal"] == {
        "score": 87,
        "explanation": "正文解释了基本过程。",
        "anchor_label": "良好",
        "band_position": "middle",
        "upper_band_gap": "缺少实测对照。",
    }
    assert payload["source_segments"] == [{"source_ordinal": "13", "text": "匿名正文"}]
    assert payload["fixed_issue_slots"] == {"1": {"claim": "对照缺失。", "source_ordinals": ["13"]}}
    assert "private-" not in prompt


@pytest.mark.parametrize(
    ("missing", "arguments"),
    [
        (["evidence_slots"], {"evidence_slots": None}),
        (["evidence_slots"], {"evidence_slots": []}),
        (["evidence_slots"], {"evidence_slots": ["13", "13"]}),
        (["evidence_slots"], {"evidence_slots": ["31"]}),
        (["evidence_slots"], {"evidence_slots": [13]}),
        (["evidence_slots"], {"evidence_slots": ["13"], "score": 95}),
        (["evidence_slots"], {"evidence_slots": ["13"], "issue_impacts": {}}),
        (["issue_impacts"], {}),
        (["issue_impacts"], {"issue_impacts": None}),
        (["issue_impacts"], {"issue_impacts": {}}),
        (["issue_impacts"], {"issue_impacts": {"1": "  "}}),
        (["issue_impacts"], {"issue_impacts": {"1": "影响", "2": "虚构问题"}}),
        (["evidence_slots", "issue_impacts"], {"evidence_slots": ["13"]}),
    ],
)
async def test_unsupported_supplement_does_not_retry(
    missing: Collection[CourseScoreField], arguments: dict[str, object]
) -> None:
    model = _ScriptedModel(_submission(arguments))
    fields = await complete_course_score_fields(
        model=model,
        registry=ToolRegistry(),
        run_id="run",
        reviewer_id="course",
        dimension_id="depth",
        proposal=ScoreProposal(score=87, explanation="原评分理由"),
        missing_fields=missing,
        fixed_issue_slots={"1": {"claim": "已确认的观察。"}},
        fixed_evidence_slots={"13": {"excerpt": "已核对的原文。"}},
        reading_context={"candidate_source_ordinals": ["31"]},
    )
    assert fields is None
    assert len(model.requests) == 1


@pytest.mark.parametrize(
    "content",
    [
        '{"issue_impacts": {}}',
        '说明：{"issue_impacts": {}}',
    ],
)
async def test_text_only_adapter_requires_a_complete_json_object(content: str) -> None:
    model = _ScriptedModel(ModelResponse(content=content, plain_text_only=True))
    result = await complete_course_score_fields(
        model=model,
        registry=ToolRegistry(),
        run_id="run",
        reviewer_id="course",
        dimension_id="depth",
        proposal=ScoreProposal(score=87, explanation="原评分理由"),
        missing_fields={"issue_impacts"},
        fixed_issue_slots={},
    )
    if content.startswith("{"):
        assert result == CourseScoreFields(issue_impacts={})
    else:
        assert result is None


async def test_long_paper_supplement_reads_continuation_and_uses_observed_ordinals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("paper_reviewer.tools.paper_reader._MAX_RANGE_BLOCKS", 1)
    blocks = [
        DocumentBlock.create(document_id="paper", page=1, text="首先介绍主题。"),
        DocumentBlock.create(document_id="paper", page=2, text="正文解释了过程，但未说明误差。"),
    ]
    paper_reader = PaperReaderTools(
        blocks, source_ordinals={blocks[0].block_id: "13", blocks[1].block_id: "31"}
    )
    registry = ToolRegistry()
    register_paper_tools(registry, paper_reader)
    model = _ScriptedModel(
        ModelResponse(
            tool_calls=[
                ToolCall(
                    id="read-1",
                    name="read_blocks",
                    arguments={"start_source": "13", "end_source": "31"},
                )
            ]
        ),
        ModelResponse(
            tool_calls=[
                ToolCall(
                    id="read-2",
                    name="read_blocks",
                    arguments={"start_source": "31", "end_source": "31"},
                )
            ]
        ),
        ModelResponse(content="已核对原文。"),
        _submission(
            {
                "evidence_slots": ["31"],
                "issue_impacts": {"1": "未说明误差，无法衡量过程的可靠性。"},
            }
        ),
    )
    fields = await complete_course_score_fields(
        model=model,
        registry=registry,
        run_id="run",
        reviewer_id="course",
        dimension_id="depth",
        proposal=ScoreProposal(score=87, explanation="误差未说明。"),
        missing_fields={"evidence_slots", "issue_impacts"},
        reading_context={
            "reading_ranges": [{"start_source": "13", "end_source": "31"}],
            "candidate_source_ordinals": ["31"],
        },
        fixed_issue_slots={"1": {"claim": "正文未说明误差。", "source_ordinals": ["31"]}},
        allowlist=["read_blocks", "search_web"],
    )

    assert fields is not None
    assert fields.evidence_slots == ["31"]
    assert fields.issue_impacts == {"1": "未说明误差，无法衡量过程的可靠性。"}
    assert [list(tool.name for tool in req.tools) for req in model.requests] == [
        ["read_blocks"],
        ["read_blocks"],
        ["read_blocks"],
        [FINAL_OUTPUT_TOOL_NAME],
    ]
    first_read, second_read = [
        json.loads(message.content or "{}")
        for message in model.requests[-1].messages
        if message.role == "tool"
    ]
    assert first_read["next_source_ordinal"] == "31"
    assert second_read["blocks"][0]["text"] == blocks[1].text
    assert all(message.content != "已核对原文。" for message in model.requests[-1].messages)


async def test_provider_failure_uses_single_attempt_and_keeps_proposal_pending() -> None:
    traces: list[tuple[str, dict[str, object]]] = []

    class Model:
        attempts = 0

        async def complete(self, request: ModelRequest) -> ModelResponse:
            pytest.fail("The adapter retry path should not be used.")

        async def complete_once(self, request: ModelRequest) -> ModelResponse:
            self.attempts += 1
            raise RuntimeError("private manuscript should not be written to traces")

    model = Model()
    result = await complete_course_score_fields(
        model=model,
        registry=ToolRegistry(),
        run_id="run",
        reviewer_id="course",
        dimension_id="depth",
        proposal=ScoreProposal(score=87, explanation="原评分理由"),
        missing_fields={"issue_impacts"},
        fixed_issue_slots={},
        event_sink=lambda name, payload: traces.append((name, payload)),
    )

    assert result is None
    assert model.attempts == 1
    assert "private manuscript" not in str(traces)
