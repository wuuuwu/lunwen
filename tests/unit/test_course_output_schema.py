import pytest

from paper_reviewer.agents.loop_components import make_final_tool
from paper_reviewer.domain.course_output import (
    AnchoredCourseReviewerOutput,
    AnchoredRatingReviewerOutput,
    CourseReviewerOutput,
    EvidenceOnlyAnchoredRatingReviewerOutput,
    EvidenceOnlyTargetedCourseReviewerOutput,
    TargetedCourseReviewerOutput,
)


@pytest.mark.parametrize(
    ("output_type", "reason_visible"),
    [(AnchoredRatingReviewerOutput, False), (EvidenceOnlyAnchoredRatingReviewerOutput, True)],
)
def test_current_course_schema_uses_independent_rating_and_feedback_fields(
    output_type: type[AnchoredRatingReviewerOutput], reason_visible: bool
) -> None:
    schema = output_type.model_json_schema()
    definitions = schema["$defs"]
    properties = schema["properties"]
    finding_ref = properties["findings"]["items"]["$ref"]
    score_ref = properties["dimension_scores"]["additionalProperties"]["$ref"]
    finding = definitions[finding_ref.rsplit("/", 1)[-1]]
    score = definitions[score_ref.rsplit("/", 1)[-1]]

    assert "anyOf" not in finding
    assert {"issue_code", "primary_dimension_id", "affects_score"}.isdisjoint(finding["required"])
    assert {"finding_ids", "issue_impacts", "upper_band_gap", "band_position"}.isdisjoint(
        score["properties"]
    )
    assert ("reassessment_reason" in score["properties"]) is reason_visible


@pytest.mark.parametrize(
    "output_type",
    [
        CourseReviewerOutput,
        AnchoredCourseReviewerOutput,
        TargetedCourseReviewerOutput,
        EvidenceOnlyTargetedCourseReviewerOutput,
    ],
)
def test_course_final_tool_describes_one_complete_finding_object(
    output_type: type[CourseReviewerOutput],
) -> None:
    schema = make_final_tool(output_type).model_dump()["parameters"]
    finding_ref = schema["properties"]["findings"]["items"]["$ref"]
    finding = schema["$defs"][finding_ref.rsplit("/", 1)[-1]]

    assert finding["type"] == "object"
    assert "anyOf" not in finding
    assert set(finding["required"]) >= {
        "finding_id",
        "reviewer_id",
        "dimension_id",
        "severity",
        "confidence",
        "claim",
        "rationale",
        "recommendation",
        "paper_evidence",
        "issue_code",
        "primary_dimension_id",
        "affects_score",
        "observation_kind",
    }
    assert "needs_human_check" in finding["properties"]
    assert finding["properties"]["paper_evidence"].get("minItems", 0) == 0


@pytest.mark.parametrize(
    ("output_type", "reason_visible"),
    [(TargetedCourseReviewerOutput, False), (EvidenceOnlyTargetedCourseReviewerOutput, True)],
)
def test_targeted_course_schema_exposes_reason_only_for_evidence_reassessment(
    output_type: type[TargetedCourseReviewerOutput], reason_visible: bool
) -> None:
    schema = output_type.model_json_schema()
    proposal_ref = schema["properties"]["dimension_scores"]["additionalProperties"]["$ref"]
    proposal = schema["$defs"][proposal_ref.rsplit("/", 1)[-1]]

    assert ("reassessment_reason" in proposal["properties"]) is reason_visible
    assert "reassessment_reason" not in proposal["required"]


@pytest.mark.parametrize(
    "output_type", [TargetedCourseReviewerOutput, EvidenceOnlyTargetedCourseReviewerOutput]
)
def test_targeted_course_output_reads_legacy_reason_and_numeric_evidence_ordinals(
    output_type: type[TargetedCourseReviewerOutput],
) -> None:
    reason = "核对原文后重新判断。"
    result = output_type.model_validate(
        {
            "reviewer_id": "course",
            "summary": "评分补评",
            "findings": [],
            "dimension_scores": {
                "knowledge": {
                    "score": 85,
                    "explanation": "说明知识点。",
                    "evidence_slots": [1, "2"],
                    "reassessment_reason": reason,
                },
                "method": {"score": 85, "explanation": "说明方法。"},
            },
        }
    )

    assert result.dimension_scores["knowledge"].evidence_slots == ["1", "2"]
    dumped_scores = result.model_dump()["dimension_scores"]
    assert dumped_scores["knowledge"]["reassessment_reason"] == reason
    assert "reassessment_reason" not in dumped_scores["method"]
