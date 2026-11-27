from __future__ import annotations

import pytest
from pydantic import ValidationError

from paper_reviewer.agents.loop_components import FINAL_OUTPUT_TOOL_NAME
from paper_reviewer.agents.reviewer import _isolate_course_evidence_errors, run_reviewer
from paper_reviewer.config import ReviewerProfile
from paper_reviewer.domain.course_assessment import CourseScoringPolicy
from paper_reviewer.domain.course_output import AnchoredCourseFindingOutput, CourseFindingOutput
from paper_reviewer.domain.document import DocumentBlock, DocumentInfo
from paper_reviewer.domain.evidence import EvidenceItem, EvidenceRef
from paper_reviewer.domain.review import MetaReview, ReviewerResult, ReviewFinding, ScoreProposal
from paper_reviewer.domain.rubric import RubricDimension
from paper_reviewer.ports.model import ModelRequest, ModelResponse, ToolCall
from paper_reviewer.validation.audits import audit_meta_review, reviewer_reference_errors
from paper_reviewer.validation.evidence_references import EvidenceIndex

_DIMENSION = "citation_format"


def _assessment_inputs() -> tuple[DocumentBlock, EvidenceItem, RubricDimension]:
    block = DocumentBlock.create(document_id="example", page=2, text="参考文献已有完整著录。")
    external = EvidenceItem(
        evidence_id="known", run_id="fixture", kind="external", title="已找到的来源",
        content="测试用内容", source_name="本地测试", level="C",
    )
    dimension = RubricDimension(
        dimension_id=_DIMENSION, title="引用规范", description="原文与文献对应",
        weight=100, maximum_score=100, checks=["有可读原文"],
    )
    return block, external, dimension


def _paper(block_id: str, quote: str | None = None) -> EvidenceRef:
    return EvidenceRef(evidence_id=block_id, kind="paper", block_id=block_id, quote=quote)


def _external(evidence_id: str) -> EvidenceRef:
    return EvidenceRef(evidence_id=evidence_id, kind="external", title="外部来源")


def _result(finding: ReviewFinding, score_refs: list[EvidenceRef]) -> ReviewerResult:
    return ReviewerResult(
        reviewer_id="writing", summary="评审结论", findings=[finding],
        dimension_scores={_DIMENSION: ScoreProposal(
            score=85, explanation="按论文可读原文判档。", paper_evidence=score_refs,
        )},
    )


def _finding(paper_refs: list[EvidenceRef], **values: object) -> ReviewFinding:
    return ReviewFinding.model_validate({
        "finding_id": "observation", "reviewer_id": "writing", "dimension_id": _DIMENSION,
        "severity": "major", "confidence": 0.9, "claim": "某项来源关系需要核验。",
        "rationale": "请核对原件。", "recommendation": "核验来源。", "affects_score": True,
        "paper_evidence": paper_refs, **values,
    })


def _wire_observation() -> dict[str, object]:
    return {
        "finding_id": "needed", "reviewer_id": "writing", "dimension_id": _DIMENSION,
        "severity": "minor", "confidence": 0.8, "claim": "某项来源关系需要核验。",
        "recommendation": "请核对。", "rationale": "现有出处不足以确认。",
        "affects_score": True, "observation_kind": "issue", "issue_code": "citation_correspondence",
        "primary_dimension_id": _DIMENSION,
    }


@pytest.mark.parametrize("flag", ["needs_human_check", "observation_kind"])
def test_verification_with_invalid_reference_keeps_score_and_valid_sources(flag: str) -> None:
    block, external, dimension = _assessment_inputs()
    finding = _finding(
        [_paper("unknown"), _paper(block.block_id, "这不是原文"), _paper(block.block_id)],
        external_evidence=[_external("unknown"), _external(external.evidence_id)],
        **{flag: True if flag == "needs_human_check" else "verification"},
    )
    index = EvidenceIndex.build(blocks=[block], evidence=[external])

    result = _isolate_course_evidence_errors(
        _result(finding, [_paper(block.block_id)]),
        {_DIMENSION: dimension}, index, retain_rejections=True,
    )

    assert result.pending_dimensions == result.score_evidence_errors == {}
    assert result.dimension_scores[_DIMENSION].score == 85
    (check,) = result.findings
    assert check.needs_human_check and check.observation_kind == "verification"
    assert check.affects_score is False
    assert check.severity == "major"
    assert [(ref.page, ref.quote) for ref in check.paper_evidence] == [(2, block.text)]
    assert [ref.evidence_id for ref in check.external_evidence] == [external.evidence_id]
    assert not reviewer_reference_errors(
        result=result, block_ids=index.block_ids, block_by_id=index.block_by_id,
        evidence_ids=index.evidence_ids,
    )


@pytest.mark.parametrize("with_score_evidence", [True, False])
def test_unlocatable_verification_is_feedback_without_waiving_score_evidence(
    with_score_evidence: bool,
) -> None:
    block, _, dimension = _assessment_inputs()
    finding = _finding([_paper("unknown")], needs_human_check=True)
    result = _isolate_course_evidence_errors(
        _result(finding, [_paper(block.block_id)] if with_score_evidence else []),
        {_DIMENSION: dimension}, EvidenceIndex.build(blocks=[block], evidence=[]),
        retain_rejections=True,
    )

    (check,) = result.findings
    assert check.needs_human_check and check.affects_score is False
    assert check.paper_evidence == [] and check.severity == "suggestion"
    assert not reviewer_reference_errors(
        result=result, block_ids=[block.block_id], block_by_id={block.block_id: block},
        evidence_ids=[],
    )
    meta = MetaReview(run_id="fixture", overall_summary="保留待核验反馈", findings=[check])
    assert audit_meta_review(
        meta=meta, source_results=[result], blocks=[block], evidence=[], scoring_enabled=True,
    ).passed
    if with_score_evidence:
        assert result.dimension_scores[_DIMENSION].score == 85
        assert result.pending_dimensions == {}
    else:
        assert _DIMENSION not in result.dimension_scores
        assert result.pending_dimensions == {_DIMENSION: "分项评分缺少原文证据。"}


def test_invalid_evidence_for_scoring_issue_still_requires_dimension_review() -> None:
    block, _, dimension = _assessment_inputs()
    result = _isolate_course_evidence_errors(
        _result(_finding([_paper("unknown")]), [_paper(block.block_id)]),
        {_DIMENSION: dimension}, EvidenceIndex.build(blocks=[block], evidence=[]),
        retain_rejections=True,
    )

    assert _DIMENSION not in result.dimension_scores
    assert _DIMENSION in result.pending_dimensions
    assert result.findings == []


@pytest.mark.parametrize("finding_output", [CourseFindingOutput, AnchoredCourseFindingOutput])
@pytest.mark.parametrize("references", [{}, {"paper_evidence": []}], ids=["omitted", "empty"])
def test_course_wire_still_rejects_unmarked_evidenceless_observations(
    finding_output: type[CourseFindingOutput], references: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        finding_output.model_validate({**_wire_observation(), **references})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("anchored", "marker", "references"),
    [
        (True, "observation_kind", {"paper_evidence": []}),
        (False, "needs_human_check", {}),
        (False, "needs_human_check", {"paper_evidence": [
            _paper("unknown", "未找到的引文").model_copy(update={"page": 2}).model_dump(),
        ]}),
    ],
    ids=["empty", "omitted", "unlocatable"],
)
async def test_reviewer_wire_accepts_verification_without_citation_and_keeps_its_score(
    anchored: bool, marker: str, references: dict[str, object],
) -> None:
    block, _, dimension = _assessment_inputs()
    observation = {
        **_wire_observation(), **references, "severity": "critical",
        marker: True if marker == "needs_human_check" else "verification",
    }

    class Model:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            assert request.forced_tool_name == FINAL_OUTPUT_TOOL_NAME
            proposal: dict[str, object] = {
                "score": 85, "anchor_label": "良好", "explanation": "已有可读的独立证据。",
                "finding_ids": [],
            }
            if anchored:
                proposal["evidence_slots"] = ["1"]
            else:
                proposal["paper_evidence"] = [
                    _paper(block.block_id, block.text).model_copy(update={"page": 2}).model_dump(),
                ]
            return ModelResponse(tool_calls=[ToolCall(
                name=FINAL_OUTPUT_TOOL_NAME, id="final", arguments={
                    "reviewer_id": "writing", "summary": "按原文评审。",
                    "findings": [observation], "dimension_scores": {_DIMENSION: proposal},
                },
            )])

    result = await run_reviewer(
        run_id="fixture", model=Model(),
        reviewer=ReviewerProfile(reviewer_id="writing", title="写作规范", description="查阅原文。"),
        dimensions=[dimension], document=DocumentInfo(
            document_id=block.document_id, source_path="anonymous.docx", sha256="a" * 64,
            page_count=2,
        ),
        blocks=[block], evidence=[], scoring_enabled=True, max_repairs=0,
        require_dimension_scores=True, course_source_ordinals=anchored,
        course_policy=CourseScoringPolicy(
            version="test", context="验证核验状态", strict_evidence=True,
            dimension_scale="anchored-three-point" if anchored else "continuous",
        ),
    )

    assert result.pending_dimensions == {}
    assert result.dimension_scores[_DIMENSION].score == 85
    (check,) = result.findings
    assert check.observation_kind == "verification" and check.needs_human_check
    assert check.affects_score is False and check.severity == "suggestion"
    assert check.paper_evidence == []


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence_only", [False, True])
async def test_current_course_score_is_independent_of_optional_observations(
    evidence_only: bool,
) -> None:
    block, _, dimension = _assessment_inputs()
    policy = CourseScoringPolicy(
        version="test", context="独立评分", strict_evidence=True, dimension_scale="anchored"
    )
    score: dict[str, object] = {
        "score": 83.5,
        "anchor_label": "良好",
        "explanation": "原文中有著录，缺少对应引注。",
    }
    observation = {
        key: value
        for key, value in _wire_observation().items()
        if key not in {"issue_code", "primary_dimension_id"}
    }
    observations = [
        {**observation, "paper_evidence": [_paper(block.block_id).model_dump()]},
        {**observation, "needs_human_check": True, "severity": "major"},
        {
            **observation,
            "finding_id": "bad-source",
            "paper_evidence": [_paper("unknown").model_dump()],
        },
        {**observation, "finding_id": "no-source", "severity": "major"},
    ]
    repair_context: dict[str, object] | None = None
    if evidence_only:
        repair_context = {
            "errors": {_DIMENSION: ["缺少原文位置。"]},
            "targeted_score_repairs": {
                _DIMENSION: {
                    "mode": "evidence_only",
                    "candidate": score,
                    "preferred_block_ids": [block.block_id],
                }
            },
        }

    class Model:
        async def complete(self, request: ModelRequest) -> ModelResponse:
            assert request.forced_tool_name == FINAL_OUTPUT_TOOL_NAME
            assert "required_scoring_finding_ids" not in (request.messages[1].content or "")
            assert "fact_ownership_rules" not in (request.messages[1].content or "")
            proposal = {
                **score,
                "score": 89 if evidence_only else 83.5,
                "evidence_slots": [1],
                "finding_ids": "obsolete",
                "band_position": "high",
            }
            return ModelResponse(
                tool_calls=[
                    ToolCall(
                        name=FINAL_OUTPUT_TOOL_NAME,
                        id="final",
                        arguments={
                            "reviewer_id": "writing",
                            "summary": "按原文评审。",
                            "findings": observations,
                            "dimension_scores": {_DIMENSION: proposal},
                        },
                    )
                ]
            )

    result = await run_reviewer(
        run_id="fixture",
        model=Model(),
        reviewer=ReviewerProfile(reviewer_id="writing", title="写作规范", description="查阅原文。"),
        dimensions=[dimension],
        document=DocumentInfo(
            document_id=block.document_id,
            source_path="anonymous.docx",
            sha256="a" * 64,
            page_count=2,
        ),
        blocks=[block],
        evidence=[],
        scoring_enabled=True,
        max_repairs=0,
        require_dimension_scores=True,
        course_source_ordinals=True,
        course_policy=policy,
        score_repair_context=repair_context,
    )

    assert result.pending_dimensions == result.score_evidence_errors == {}
    rating = result.dimension_scores[_DIMENSION]
    assert rating.score == 83.5 and not rating.finding_ids
    assert [ref.quote for ref in rating.paper_evidence] == [block.text]
    issue, check = result.findings
    assert issue.finding_id != check.finding_id
    assert check.needs_human_check and check.affects_score is False
