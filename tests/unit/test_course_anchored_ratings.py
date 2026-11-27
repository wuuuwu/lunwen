from pathlib import Path

import pytest

from paper_reviewer.application.course_scoring import (
    accept_targeted_course_repair,
    consolidate_course_reviews,
)
from paper_reviewer.config import load_rubric
from paper_reviewer.domain.evidence import EvidenceRef
from paper_reviewer.domain.review import ReviewerResult, ReviewFinding, ScoreProposal
from paper_reviewer.domain.rubric import RubricProfile

_TASK = "task_completion"
_KNOWLEDGE = "course_knowledge_application"
_REVIEWER = "course-requirements-reviewer"
_EVIDENCE = EvidenceRef(
    evidence_id="paper-1", kind="paper", block_id="paper-1", page=1, quote="正文中的依据。"
)


@pytest.fixture
def rubric() -> RubricProfile:
    path = Path(__file__).resolve().parents[2] / "configs/rubrics/ai_intro_course_v1.yaml"
    return load_rubric(path)


def _result(rubric: RubricProfile) -> ReviewerResult:
    return ReviewerResult(
        reviewer_id=_REVIEWER,
        summary="按原文判分。",
        findings=[],
        dimension_scores={
            dim.dimension_id: ScoreProposal(
                score=85,
                anchor_label=next(anchor.label for anchor in dim.anchors if anchor.minimum == 85),
                explanation="引用了原文并说明该维度表现。",
                paper_evidence=[_EVIDENCE],
            )
            for dim in rubric.dimensions
        },
    )


def _finding(finding_id: str, **overrides: object) -> ReviewFinding:
    return ReviewFinding.model_validate(
        {
            "finding_id": finding_id,
            "reviewer_id": _REVIEWER,
            "dimension_id": _TASK,
            "severity": "minor",
            "confidence": 0.9,
            "claim": "观察记录。",
            "rationale": "按原文说明依据。",
            "recommendation": "修改建议。",
            "paper_evidence": [_EVIDENCE],
            **overrides,
        }
    )


def test_current_course_ratings_do_not_depend_on_feedback_metadata(rubric: RubricProfile) -> None:
    result = _result(rubric)
    task = result.dimension_scores[_TASK]
    task.score = 83.5
    task.anchor_label = "良好（80–84）"
    task.finding_ids = ["optional", "optional", "duplicate", "unknown", "pending", "elsewhere"]
    task.issue_impacts = dict.fromkeys(task.finding_ids, "影响说明")
    knowledge = result.dimension_scores[_KNOWLEDGE]
    knowledge.score = 84
    knowledge.anchor_label = "良好（80–84）"
    result.findings = [
        _finding("optional", issue_code="task_gap", affects_score=True),
        _finding("duplicate", issue_code="task_gap", affects_score=True),
        _finding("unclassified", affects_score=True),
        _finding("pending", needs_human_check=True, paper_evidence=[]),
        _finding("elsewhere", dimension_id=_KNOWLEDGE, affects_score=True),
    ]

    (checked,), errors = consolidate_course_reviews(rubric, [result])

    assert errors == {}
    assert checked.dimension_scores[_TASK].score == 83.5
    assert checked.dimension_scores[_TASK].finding_ids == ["optional"]
    assert checked.dimension_scores[_TASK].issue_impacts == {"optional": "影响说明"}
    assert checked.dimension_scores[_KNOWLEDGE].finding_ids == []
    assert checked.dimension_scores[_KNOWLEDGE].upper_band_gap is None
    assert checked.dimension_scores[_KNOWLEDGE].score == 84
    assert {finding.finding_id for finding in checked.findings} == {
        "optional",
        "duplicate",
        "unclassified",
        "pending",
        "elsewhere",
    }
    marked = next(f for f in checked.findings if f.finding_id == "pending")
    assert marked.needs_human_check and marked.affects_score is False


def test_current_course_still_requires_a_valid_rating_and_evidence(rubric: RubricProfile) -> None:
    result = _result(rubric)
    task = result.dimension_scores[_TASK]
    task.anchor_label = "优秀（90–94）"
    task.explanation = " "
    task.paper_evidence = []
    result.dimension_scores[_KNOWLEDGE].score = float("nan")
    result.dimension_scores.pop("structure_logic")

    _, errors = consolidate_course_reviews(rubric, [result])

    assert any("锚点与分数不一致" in error for error in errors[_TASK])
    assert "分项缺少评分理由。" in errors[_TASK]
    assert "分项评分缺少明确锚点或原文证据。" in errors[_TASK]
    assert errors[_KNOWLEDGE] == ["分数不在有效评分锚点内。"]
    assert errors["structure_logic"] == ["缺少该维度的评分和复核原因。"]


def test_current_course_repair_adds_unbound_feedback_and_keeps_existing_check(
    rubric: RubricProfile,
) -> None:
    result = _result(rubric)
    result.dimension_scores.pop(_TASK)
    result.pending_dimensions = {_TASK: "需要补充原文。"}
    result.findings = [_finding("initial-check", needs_human_check=True, paper_evidence=[])]
    repaired = _result(rubric)
    repaired.dimension_scores = {_TASK: repaired.dimension_scores[_TASK]}
    repaired.dimension_scores[_TASK].score = 83
    repaired.dimension_scores[_TASK].anchor_label = "良好（80–84）"
    repaired.findings = [
        _finding("initial-check", needs_human_check=True, paper_evidence=[]),
        _finding("new-check", observation_kind="verification", paper_evidence=[]),
        _finding("new-issue", affects_score=True),
    ]

    (checked,), errors = accept_targeted_course_repair(
        rubric, [result], repaired, None, _TASK, preserve_findings=True
    )

    assert errors == []
    assert checked.dimension_scores[_TASK].score == 83
    assert checked.dimension_scores[_TASK].finding_ids == []
    assert checked.pending_dimensions == {}
    assert [finding.finding_id for finding in checked.findings] == [
        "initial-check",
        "new-check",
        "new-issue",
    ]
    assert [finding.finding_id for finding in checked.findings if finding.needs_human_check] == [
        "initial-check",
        "new-check",
    ]
