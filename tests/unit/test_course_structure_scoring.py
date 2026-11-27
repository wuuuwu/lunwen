from pathlib import Path
from typing import Literal

import pytest

from paper_reviewer.application.course_scoring import (
    consolidate_course_reviews,
    course_extraction_review_reasons,
    score_summary,
    withhold_invalid_course_scores,
)
from paper_reviewer.config import load_rubric
from paper_reviewer.domain.course_assessment import CourseDocumentChecks
from paper_reviewer.domain.evidence import EvidenceRef
from paper_reviewer.domain.review import ReviewerResult, ReviewFinding, ScoreProposal

RUBRIC = Path(__file__).resolve().parents[2] / "configs/rubrics/ai_intro_course_v1.yaml"


def _ref(block_id: str) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=block_id, kind="paper", block_id=block_id, page=2, quote=block_id
    )


def _finding(
    finding_id: str, dimension: str, code: str, claim: str, *sources: str
) -> ReviewFinding:
    return ReviewFinding(
        finding_id=finding_id,
        reviewer_id="reviewer",
        dimension_id=dimension,
        severity="minor",
        confidence=0.8,
        claim=claim,
        rationale="原稿中有明确证据。",
        recommendation="回看原稿。",
        paper_evidence=[_ref(source) for source in sources],
        issue_code=code,
        observation_kind="issue",
        affects_score=True,
    )


def _review(findings: list[ReviewFinding], scores: dict[str, list[str]]) -> ReviewerResult:
    proposal = {
        dim.dimension_id: ScoreProposal(
            score=82 if dim.dimension_id in scores else 85,
            explanation="依据原稿判断。",
            anchor_label="良好（80–84）" if dim.dimension_id in scores else "良好（85–89）",
            paper_evidence=[_ref("原稿证据")],
            finding_ids=scores.get(dim.dimension_id, []),
        )
        for dim in load_rubric(RUBRIC).dimensions
    }
    return ReviewerResult(
        reviewer_id="reviewer", summary="", findings=findings, dimension_scores=proposal
    )


def test_structured_reviews_keep_distinct_claims_when_evidence_overlaps() -> None:
    rubric = load_rubric(RUBRIC)
    task = _finding("task", "task_completion", "structure", "核心议题只作罗列。", "开篇", "第二节")
    structure = _finding(
        "order", "structure_logic", "structure", "开篇问题与第二节缺少衔接。", "开篇"
    )
    bridge = _finding(
        "praise", "structure_logic", "structure", "其余论述层次清楚。", "开篇", "第二节"
    ).model_copy(update={"observation_kind": "strength"})

    source = _review(
        [task, bridge, structure], {"task_completion": ["task"], "structure_logic": ["order"]}
    )
    checks = CourseDocumentChecks(bibliography_status="identified")
    normalized, errors = consolidate_course_reviews(rubric, [source], checks)
    task, praise, structure = normalized[0].findings
    assert task.affects_score and structure.affects_score
    assert not praise.affects_score
    assert all(f.duplicate_group is None for f in normalized[0].findings)
    assert errors == {}


def test_structured_reviews_merge_same_claim_with_same_evidence_across_dimensions() -> None:
    rubric = load_rubric(RUBRIC)
    owner = _finding("owner", "structure_logic", "structure", "开篇缺少衔接。", "开篇")
    copy = _finding("copy", "task_completion", "structure", " 开篇缺少衔接。 ", "开篇")
    source = _review([owner, copy], {"structure_logic": ["owner"]})
    checks = CourseDocumentChecks(bibliography_status="identified")
    normalized, errors = consolidate_course_reviews(rubric, [source], checks)
    owner, copy = normalized[0].findings
    assert owner.affects_score and not copy.affects_score
    assert owner.duplicate_group == copy.duplicate_group == "owner"
    assert errors == {}
    assert consolidate_course_reviews(rubric, normalized, checks)[0] == normalized


def test_structured_reviews_deduplicate_canonical_citation_on_exact_evidence() -> None:
    rubric = load_rubric(RUBRIC)
    citation = _finding(
        "citation",
        "citation_format",
        "citation_specific_numbers",
        "招聘需求增长72%的数据缺少可识别出处。",
        "就业案例",
    )
    alias = _finding(
        "alias", "argument_evidence", "argument_support", "就业数字未注明来源。", "就业案例"
    )
    source = _review([alias, citation], {"citation_format": ["citation"]})
    checks = CourseDocumentChecks(bibliography_status="confirmed_missing")
    normalized, errors = consolidate_course_reviews(rubric, [source], checks)
    alias, owner = normalized[0].findings
    assert alias.primary_dimension_id == owner.primary_dimension_id == "citation_format"
    assert alias.duplicate_group == owner.duplicate_group == "citation"
    assert owner.affects_score and not alias.affects_score
    assert errors == {}


@pytest.mark.parametrize("status", ["identified", "confirmed_missing"])
def test_confirmed_original_citation_facts_can_support_score(
    status: Literal["identified", "confirmed_missing"],
) -> None:
    rubric = load_rubric(RUBRIC)
    issue = _finding(
        "citation",
        "citation_format",
        "citation_correspondence",
        "正文引用了就业统计但来源缺失。",
        "就业案例",
    )
    source = _review([issue], {"citation_format": ["citation"]})
    checks = CourseDocumentChecks(
        bibliography_status=status,
        bibliography_count=5 if status == "identified" else 0,
        warnings=["未识别独立参考文献区段"],
    )

    normalized, errors = consolidate_course_reviews(rubric, [source], checks)
    assert normalized[0].findings[0].affects_score
    assert not normalized[0].findings[0].needs_human_check
    assert errors == {}


@pytest.mark.parametrize(
    "mark", [{"needs_human_check": True}, {"observation_kind": "verification"}]
)
def test_human_check_marker_keeps_feedback_and_does_not_block_supported_score(
    mark: dict[str, object],
) -> None:
    rubric = load_rubric(RUBRIC)
    confirmed = _finding(
        "verified", "citation_format", "citation_metadata", "部分文献缺年份。", "文末"
    )
    pending = _finding(
        "unconfirmed", "citation_format", "citation_correspondence", "统计来源关系请核验。", "正文"
    ).model_copy(update={**mark, "issue_code": None})
    source = _review([confirmed, pending], {"citation_format": ["verified", "unconfirmed"]})

    normalized, errors = consolidate_course_reviews(
        rubric, [source], CourseDocumentChecks(bibliography_status="identified")
    )

    assert errors == {}
    assert normalized[0].dimension_scores["citation_format"].score == 82
    assert normalized[0].dimension_scores["citation_format"].finding_ids == ["verified"]
    feedback = normalized[0].findings[1]
    assert feedback.needs_human_check and not feedback.affects_score
    assert source.dimension_scores["citation_format"].finding_ids == ["verified", "unconfirmed"]


def test_unconfirmed_observation_cannot_be_the_only_ground_for_a_deduction() -> None:
    rubric = load_rubric(RUBRIC)
    assert rubric.course_scoring is not None
    rubric.course_scoring.dimension_scale = "anchored-three-point"
    pending = _finding(
        "unconfirmed", "citation_format", "citation_metadata", "统计来源关系请核验。", "正文"
    ).model_copy(update={"needs_human_check": True})
    source = _review([pending], {"citation_format": ["unconfirmed"]})

    normalized, errors = consolidate_course_reviews(
        rubric, [source], CourseDocumentChecks(bibliography_status="identified")
    )

    assert not normalized[0].dimension_scores["citation_format"].finding_ids
    assert set(errors) == {"citation_format"}
    assert len(errors["citation_format"]) == 1
    assert "须绑定已确认的实质评分问题" in errors["citation_format"][0]


def test_explicit_deduction_impact_from_human_check_requests_only_that_score_again() -> None:
    rubric = load_rubric(RUBRIC)
    assert rubric.course_scoring is not None
    rubric.course_scoring.dimension_scale = "anchored-three-point"
    confirmed = _finding(
        "verified", "citation_format", "citation_metadata", "部分文献缺年份。", "文末"
    )
    pending = _finding(
        "unconfirmed", "citation_format", "citation_correspondence", "统计来源关系请核验。", "正文"
    ).model_copy(update={"needs_human_check": True})
    source = _review([confirmed, pending], {"citation_format": ["verified", "unconfirmed"]})
    source.dimension_scores["citation_format"].issue_impacts = {"unconfirmed": "据此降档。"}

    normalized, errors = consolidate_course_reviews(
        rubric, [source], CourseDocumentChecks(bibliography_status="identified")
    )

    assert normalized[0].dimension_scores["citation_format"].finding_ids == ["verified"]
    assert errors == {
        "citation_format": ["评分影响说明使用了待核验事项，请依据已确认的原文重新判档。"]
    }


def test_uncertain_extraction_withholds_only_affected_dimension() -> None:
    rubric = load_rubric(RUBRIC)
    issue = _finding(
        "citation",
        "citation_format",
        "citation_correspondence",
        "正文统计数字没有可核实来源。",
        "就业案例",
    )
    source = _review([issue], {"citation_format": ["citation"]})
    reason = "第4页页尾提取不完整，请核对文献原稿。"
    checks = CourseDocumentChecks(
        bibliography_status="uncertain", extraction_issues={"citation_format": [reason]}
    )
    assert course_extraction_review_reasons(checks) == {"citation_format": [reason]}
    normalized, errors = consolidate_course_reviews(rubric, [source], checks)
    issue = normalized[0].findings[0]
    assert issue.needs_human_check and not issue.affects_score
    assert set(errors) == {"citation_format"}
    assert reason in errors["citation_format"]
    withhold_invalid_course_scores(normalized, errors)
    assert normalized[0].dimension_scores.keys() == source.dimension_scores.keys() - {
        "citation_format"
    }
    summary = score_summary(rubric, None, reasons=errors["citation_format"])
    assert summary.review_status == "pending_review"
    assert summary.suggested_score is None


def test_extraction_reason_holds_unscored_dimension_without_generic_duplicate_reason() -> None:
    rubric = load_rubric(RUBRIC)
    source = _review([], {})
    source.dimension_scores.pop("citation_format")
    checks = CourseDocumentChecks(bibliography_status="uncertain")

    _, errors = consolidate_course_reviews(rubric, [source], checks)
    assert errors == {"citation_format": ["参考文献区段读取不确定，请核对原稿。"]}


def test_unreadable_structure_does_not_disable_confirmed_citation() -> None:
    rubric = load_rubric(RUBRIC)
    issue = _finding(
        "citation",
        "citation_format",
        "citation_correspondence",
        "正文统计数字没有可核实来源。",
        "就业案例",
    )
    source = _review([issue], {"citation_format": ["citation"]})
    reason = "原件结尾的文字块未完整读取，请核对结构。"
    checks = CourseDocumentChecks(
        bibliography_status="identified", extraction_issues={"structure_logic": [reason]}
    )

    normalized, errors = consolidate_course_reviews(rubric, [source], checks)
    assert normalized[0].findings[0].affects_score
    assert errors == {"structure_logic": [reason]}
