from __future__ import annotations

import json
from typing import Any

import pytest

from paper_reviewer.agents.reviewer import run_reviewer
from paper_reviewer.application.course_scoring import course_score_rule_errors
from paper_reviewer.config import ReviewerProfile
from paper_reviewer.domain.course_assessment import CourseScoringPolicy
from paper_reviewer.domain.document import DocumentBlock, DocumentInfo
from paper_reviewer.domain.review import ReviewerResult
from paper_reviewer.domain.rubric import RubricDimension, RubricProfile, ScoreAnchor
from paper_reviewer.ports.model import ModelRequest, ModelResponse, ToolCall

GAP_ERROR = "选择本档最高分点时须说明与上一档的差距。"
SCORE_POINT_POLICY = CourseScoringPolicy(
    version="test",
    context="test",
    strict_evidence=True,
    dimension_scale="anchored-three-point",
)


class RecordingModel:
    def __init__(self, candidates: dict[str, object]) -> None:
        self.candidates = candidates
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(content=json.dumps({
            "reviewer_id": "reviewer",
            "summary": "复评结论。",
            "findings": [],
            "dimension_scores": self.candidates,
        }))


def _dimension(key: str) -> RubricDimension:
    return RubricDimension(
        dimension_id=key,
        title=key,
        description="根据原文评阅。",
        checks=["按分档评价。"],
        weight=20,
        maximum_score=100,
        anchors=[
            ScoreAnchor(label="良好", minimum=85, maximum=89, description="内容达到要求。"),
            ScoreAnchor(label="最高档", minimum=95, maximum=100, description="充分达到要求。"),
        ],
    )


async def _rate(
    impacts: dict[str, str] | None,
    *,
    legacy: bool = False,
    targeted: bool = False,
    repair_errors: dict[str, list[str]] | None = None,
    writing_candidate: dict[str, object] | None = None,
) -> tuple[ReviewerResult, dict[str, Any]]:
    block = DocumentBlock.create(document_id="doc", page=1, text="论证提出主张和案例。")
    evidence = {"kind": "paper", "block_id": block.block_id, "evidence_id": block.block_id}
    score = {"score": 87, "anchor_label": "良好", "explanation": "分项理由。", "paper_evidence": [
        evidence,
    ]}
    model = RecordingModel({
        "writing": {
            **score,
            "finding_ids": ["guessed"],
            "issue_impacts": {},
            **(writing_candidate or {}),
        },
        "argument": {
            **score,
            "score": 82,
            "finding_ids": ["guess-another-id"],
            "issue_impacts": impacts,
        },
    })
    source_findings = [
        {
            "finding_id": identifier,
            "dimension_id": "argument",
            "affects_score": True,
            "claim": claim,
            "paper_evidence": [evidence],
        }
        for identifier, claim in (
            ("official-F2", "例子没有落实结论。"),
            ("official-F3", "推论有跳跃。"),
        )
    ]
    source_findings.append({
        "finding_id": "writing-note",
        "dimension_id": "writing",
        "affects_score": False,
        "claim": "用作写作锚点的正面观察。",
        "paper_evidence": [
            evidence,
            evidence,
            {**evidence, "block_id": "invalid"},
            {**evidence, "quote": "与原文不符的旧引文。"},
        ],
    })
    context: dict[str, object] = {"findings": source_findings}
    if repair_errors is not None:
        context["errors"] = repair_errors
    if targeted:
        context["targeted_score_repairs"] = {
            "writing": {"mode": "rescore"},
            "argument": {"mode": "rescore"},
        }
    elif not legacy:
        context["fixed_scoring_issues"] = {
            "writing": [], "argument": ["official-F2", "official-F3"]
        }
    result = await run_reviewer(
        run_id="run",
        model=model,
        reviewer=ReviewerProfile(
            reviewer_id="reviewer",
            title="评阅",
            description="评阅作业",
            allowed_tools=[],
            max_model_turns=1,
            max_tool_calls=0,
        ),
        dimensions=[_dimension("writing"), _dimension("argument")],
        document=DocumentInfo(
            document_id="doc",
            source_path="paper.pdf",
            sha256="a" * 64,
            page_count=1,
        ),
        blocks=[block],
        evidence=[],
        scoring_enabled=True,
        max_repairs=0,
        require_dimension_scores=True,
        course_policy=SCORE_POINT_POLICY,
        score_repair_context=context,
        course_source_ordinals=targeted,
    )
    assert len(model.requests) == 1
    return result, json.loads(model.requests[0].messages[1].content or "{}")


@pytest.mark.asyncio
async def test_fixed_binding_uses_verified_ids_and_retains_evidence() -> None:
    impacts = {"1": "例证不足削弱结论的可信度。", "2": "主张与结论之间缺少逻辑桥梁。"}
    result, prompt = await _rate(impacts)

    assert result.pending_dimensions == {}
    assert result.rejected_dimension_scores == {}
    assert result.dimension_scores["writing"].finding_ids == []
    assert result.dimension_scores["writing"].issue_impacts == {}
    argument = result.dimension_scores["argument"]
    assert argument.finding_ids == ["official-F2", "official-F3"]
    assert argument.issue_impacts == {
        "official-F2": impacts["1"], "official-F3": impacts["2"]
    }
    assert argument.paper_evidence[0].quote == "论证提出主张和案例。"
    assert prompt["fixed_scoring_issue_slots"]["writing"] == {}
    assert prompt["fixed_scoring_issue_slots"]["argument"]["1"]["claim"] == "例子没有落实结论。"
    assert prompt["fixed_scoring_issue_slots"]["argument"]["2"]["paper_evidence"]
    assert "official-F2" not in json.dumps(prompt)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("impacts", "diagnostic"),
    [
        ({"1": "例证不足削弱结论的可信度。"}, "缺少序号：2"),
        (
            {
                "1": "例证不足削弱结论的可信度。",
                "2": "主张与结论之间缺少逻辑桥梁。",
                "3": "额外说明",
            },
            "出现多余序号",
        ),
        ({"1": "例证不足削弱结论的可信度。", "2": "已考虑。"}, "未说明具体影响"),
        (None, "缺少逐项影响说明"),
    ],
)
async def test_fixed_binding_withholds_only_the_incomplete_dimension(
    impacts: dict[str, str] | None, diagnostic: str
) -> None:
    result, _ = await _rate(impacts)

    assert result.dimension_scores.keys() == {"writing"}
    assert diagnostic in result.pending_dimensions["argument"]
    rejected = result.rejected_dimension_scores["argument"]
    assert rejected.score == 82
    assert rejected.finding_ids == ["guess-another-id"]
    assert rejected.issue_impacts == impacts


@pytest.mark.asyncio
@pytest.mark.parametrize(("position", "expected"), [("middle", 87), (None, 88)])
async def test_fixed_binding_uses_explicit_band_position_only(
    position: str | None, expected: int
) -> None:
    result, prompt = await _rate(
        {"1": "例证不足削弱结论的可信度。", "2": "主张与结论之间缺少逻辑桥梁。"},
        writing_candidate={"score": 88, "band_position": position, "model_score": 100},
    )

    writing = result.dimension_scores["writing"]
    assert writing.score == expected
    assert writing.model_score == (88 if position else None)
    assert "upper_band_gap" in prompt["instruction"]


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["ordinary", "fixed", "targeted"])
@pytest.mark.parametrize(
    ("position", "expected_score", "gap", "expected_errors"),
    [
        ("high", 89, None, [GAP_ERROR]),
        ("high", 89, "只用了一个案例，缺少与其他案例的比较。", []),
        ("middle", 87, None, []),
        ("high", 100, None, []),
    ],
)
async def test_repair_passes_the_dimension_error_and_validates_the_actual_score_point(
    branch: str,
    position: str,
    expected_score: int,
    gap: str | None,
    expected_errors: list[str],
) -> None:
    model_score = 99 if expected_score == 100 else 88
    result, prompt = await _rate(
        {"1": "例证不足削弱结论的可信度。", "2": "主张与结论之间缺少逻辑桥梁。"},
        legacy=branch == "ordinary",
        targeted=branch == "targeted",
        repair_errors={"writing": [GAP_ERROR]},
        writing_candidate={
            "score": expected_score if branch == "ordinary" else model_score,
            "anchor_label": "最高档" if expected_score == 100 else "良好",
            "band_position": position,
            "upper_band_gap": gap,
            "finding_ids": [],
            **({"evidence_slots": ["1"], "paper_evidence": []}
               if branch == "targeted" else {}),
        },
    )
    instruction = prompt["instruction"]
    assert prompt["score_consistency_repair"]["errors"] == {"writing": [GAP_ERROR]}
    assert "score_consistency_repair.errors 中本维度" in instruction
    assert "补填 upper_band_gap" in instruction
    assert "改选本档内有原文支持的其他合法分点，并在 explanation 说明依据" in instruction
    assert "100 分无需填写 upper_band_gap" in instruction

    writing = result.dimension_scores["writing"]
    assert writing.score == expected_score
    assert writing.upper_band_gap == gap
    assert writing.model_score == (None if branch == "ordinary" else model_score)
    rubric = RubricProfile(
        rubric_id="fixture",
        version="1",
        title="课程评分",
        dimensions=[_dimension("writing")],
        course_scoring=SCORE_POINT_POLICY,
    )
    assert course_score_rule_errors(rubric, [result], "reviewer", "writing", writing) == (
        expected_errors
    )


@pytest.mark.asyncio
async def test_fixed_position_with_unknown_anchor_keeps_candidate_pending() -> None:
    result, _ = await _rate(
        {"1": "例证不足削弱结论的可信度。", "2": "主张与结论之间缺少逻辑桥梁。"},
        writing_candidate={"score": 88, "band_position": "middle", "anchor_label": "未知档位"},
    )

    assert set(result.dimension_scores) == {"argument"}
    assert "无法对应唯一评分锚点" in result.pending_dimensions["writing"]
    assert result.rejected_dimension_scores["writing"].score == 88


@pytest.mark.asyncio
async def test_fixed_score_evidence_slots_project_original_block() -> None:
    result, prompt = await _rate(
        {"1": "例证不足削弱结论的可信度。", "2": "主张与结论之间缺少逻辑桥梁。"},
        writing_candidate={"evidence_slots": ["1"], "paper_evidence": []},
    )

    assert result.pending_dimensions == {}
    slots = prompt["fixed_score_evidence_slots"]["writing"]
    assert set(slots) == {"1"}
    assert slots["1"]["excerpt"] == "论证提出主张和案例。"
    writing = result.dimension_scores["writing"]
    assert writing.finding_ids == []
    assert writing.paper_evidence[0].quote == "论证提出主张和案例。"
    assert writing.paper_evidence[0].page == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("slots", [[], ["2"], ["1", "1"]])
async def test_invalid_fixed_score_evidence_slots_retain_only_pending_candidate(
    slots: list[str],
) -> None:
    result, _ = await _rate(
        {"1": "例证不足削弱结论的可信度。", "2": "主张与结论之间缺少逻辑桥梁。"},
        writing_candidate={"score": 88, "evidence_slots": slots, "model_score": 100},
    )

    assert set(result.dimension_scores) == {"argument"}
    assert "无效或重复的原文序号" in result.pending_dimensions["writing"]
    rejected = result.rejected_dimension_scores["writing"]
    assert rejected.score == 88
    assert rejected.evidence_slots == slots
    assert rejected.model_score is None


@pytest.mark.asyncio
async def test_invalid_fixed_raw_evidence_without_slots_stays_pending() -> None:
    result, _ = await _rate(
        {"1": "例证不足削弱结论的可信度。", "2": "主张与结论之间缺少逻辑桥梁。"},
        writing_candidate={"score": 88, "paper_evidence": [
            {"kind": "paper", "block_id": "invalid", "evidence_id": "invalid"},
        ]},
    )

    assert set(result.dimension_scores) == {"argument"}
    assert "原文位置或引文校验失败" in result.pending_dimensions["writing"]
    rejected = result.rejected_dimension_scores["writing"]
    assert rejected.score == 88
    assert rejected.paper_evidence[0].block_id == "invalid"


@pytest.mark.asyncio
async def test_old_repair_leaves_binding_behavior_unchanged() -> None:
    result, prompt = await _rate(None, legacy=True)

    assert result.pending_dimensions == {}
    assert result.dimension_scores["writing"].finding_ids == ["guessed"]
    assert result.dimension_scores["argument"].finding_ids == ["guess-another-id"]
    assert prompt["required_scoring_finding_ids"]["argument"] == ["official-F2", "official-F3"]
    assert "fixed_scoring_issue_slots" not in prompt


@pytest.mark.asyncio
async def test_course_source_ordinal_stays_stable_when_reading_long_word_paper() -> None:
    marker = "COURSEORDINAL201"
    blocks = [
        DocumentBlock.create(
            document_id="long-doc", page=1, paragraph_number=index + 8,
            text=marker if index == 201 else f"普通原文段落 {index}。",
        )
        for index in range(1, 202)
    ]
    last = blocks[-1]
    observed = {}

    class Model:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            tool_messages = [message for message in request.messages if message.role == "tool"]
            if not tool_messages:
                observed["prompt"] = json.loads(request.messages[1].content or "{}")
                return ModelResponse(tool_calls=[ToolCall(
                    id="search-ordinal", name="search_paper", arguments={"query": marker},
                )])
            item = json.loads(tool_messages[-1].content or "[]")[0]
            if len(tool_messages) == 1:
                observed["search"] = item
                return ModelResponse(tool_calls=[ToolCall(
                    id="read-ordinal", name="read_blocks",
                    arguments={"block_ids": [item["block_id"]]},
                )])
            observed["read"] = item
            return ModelResponse(content=json.dumps({
                "reviewer_id": "reviewer",
                "summary": "已核对原文。",
                "findings": [],
                "dimension_scores": {
                    "writing": {
                        "score": 87,
                        "anchor_label": "良好",
                        "explanation": "选用原文支持写作判断。",
                        "evidence_slots": [item["source_ordinal"]],
                    },
                },
            }))

    result = await run_reviewer(
        run_id="long-course",
        model=Model(),
        reviewer=ReviewerProfile(
            reviewer_id="reviewer", title="评阅", description="评阅课程作业。",
            allowed_tools=["search_paper", "read_blocks"], max_model_turns=3, max_tool_calls=2,
        ),
        dimensions=[_dimension("writing")],
        document=DocumentInfo(
            document_id="long-doc", source_path="anonymous.docx", sha256="a" * 64,
            page_count=1, source_format="docx",
        ),
        blocks=blocks,
        evidence=[],
        scoring_enabled=True,
        max_repairs=0,
        require_dimension_scores=True,
        course_policy=CourseScoringPolicy(
            version="test", context="test", strict_evidence=True,
            dimension_scale="anchored-three-point",
        ),
        course_source_ordinals=True,
    )
    assert "complete_anonymous_paper" not in observed["prompt"]
    assert observed["prompt"]["paper_overview"][0]["source_ordinal"] == "1"
    for key in ("search", "read"):
        assert observed[key]["block_id"] == last.block_id
        assert observed[key]["source_ordinal"] == "201"
        assert observed[key]["paragraph_number"] == 209
    assert result.pending_dimensions == {}
    evidence = result.dimension_scores["writing"].paper_evidence[0]
    assert evidence.block_id == last.block_id
    assert evidence.page == last.page
    assert evidence.quote == marker
