"""Small wire schema for course reviewers; persisted results remain compatible."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, BeforeValidator, Field, field_validator, model_validator

from paper_reviewer.domain.evidence import EvidenceKind, EvidenceRef
from paper_reviewer.domain.review import ReviewFinding, ScoreProposal, Severity


def _normalize_verification(value: object) -> object:
    if not isinstance(value, dict) or (
        value.get("needs_human_check") is not True
        and value.get("observation_kind") != "verification"
    ):
        return value
    finding = {
        **value,
        "needs_human_check": True,
        "observation_kind": "verification",
        "affects_score": False,
    }
    if not finding.setdefault("paper_evidence", []) and finding.get("severity") in (
        Severity.CRITICAL,
        Severity.MAJOR,
    ):
        finding["severity"] = Severity.SUGGESTION
    return finding


class CoursePaperEvidence(EvidenceRef):
    kind: Literal[EvidenceKind.PAPER] = EvidenceKind.PAPER
    block_id: str = Field(min_length=1)
    page: int = Field(ge=1)
    quote: str = Field(min_length=1)


class CourseDimensionOutput(BaseModel):
    score: float = Field(ge=0, le=100)
    explanation: str
    anchor_label: str
    upper_band_gap: str | None = None
    paper_evidence: list[CoursePaperEvidence] = Field(min_length=1)
    finding_ids: list[str]


class CourseReviewerOutput(BaseModel):
    reviewer_id: str
    summary: str
    findings: list[CourseFindingOutput]
    dimension_scores: dict[str, CourseDimensionOutput]
    pending_dimensions: dict[str, str] = Field(default_factory=dict)
    limitations: list[str] = Field(default_factory=list)


class CourseFindingOutput(ReviewFinding):
    paper_evidence: list[CoursePaperEvidence] = Field(  # type: ignore[assignment]
        description="Only explicit verification feedback may have an empty list."
    )
    issue_code: str = Field(min_length=1)
    primary_dimension_id: str
    affects_score: bool
    observation_kind: Literal["issue", "improvement", "strength", "verification"]

    @model_validator(mode="before")
    @classmethod
    def _normalize_verification(cls, value: object) -> object:
        return _normalize_verification(value)

    @model_validator(mode="after")
    def _require_course_evidence(self) -> Self:
        if not self.needs_human_check and not self.paper_evidence:
            raise ValueError("unmarked course findings require paper evidence")
        return self


class AnchoredCourseFindingOutput(CourseFindingOutput):
    paper_evidence: list[EvidenceRef] = Field(  # type: ignore[assignment]
        description="Only explicit verification feedback may have an empty list."
    )


class AnchoredCourseReviewerOutput(CourseReviewerOutput):
    findings: list[AnchoredCourseFindingOutput]  # type: ignore[assignment]

    # Validate score and evidence per dimension so one omission can be repaired
    # without repeating or discarding the other dimension in the same response.
    dimension_scores: dict[str, ScoreProposal]  # type: ignore[assignment]


def _read_numeric_ordinals(value: object) -> object:
    if isinstance(value, list):
        return [str(entry) if type(entry) is int else entry for entry in value]
    return value


type EvidenceSlots = Annotated[list[str] | None, BeforeValidator(_read_numeric_ordinals)]


class TargetedCourseScoreProposal(ScoreProposal):
    evidence_slots: EvidenceSlots = None


class EvidenceOnlyTargetedCourseScoreProposal(TargetedCourseScoreProposal):
    reassessment_reason: str | None = None


class TargetedCourseReviewerOutput(AnchoredCourseReviewerOutput):
    dimension_scores: dict[str, TargetedCourseScoreProposal]  # type: ignore[assignment]


class EvidenceOnlyTargetedCourseReviewerOutput(TargetedCourseReviewerOutput):
    dimension_scores: dict[str, EvidenceOnlyTargetedCourseScoreProposal]  # type: ignore[assignment]


class AnchoredRatingScoreProposal(BaseModel):
    score: float
    explanation: str
    anchor_label: str | None = None
    paper_evidence: list[EvidenceRef] = Field(default_factory=list)
    evidence_slots: EvidenceSlots = None


class EvidenceOnlyAnchoredRatingScoreProposal(AnchoredRatingScoreProposal):
    reassessment_reason: str | None = None


class AnchoredRatingReviewerOutput(CourseReviewerOutput):
    findings: list[ReviewFinding] = Field(default_factory=list)  # type: ignore[assignment]
    dimension_scores: dict[str, AnchoredRatingScoreProposal]  # type: ignore[assignment]

    @field_validator("findings", mode="before")
    @classmethod
    def _prepare_feedback(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        findings = [_normalize_verification(item) for item in value]
        return [
            finding
            for finding in findings
            if not isinstance(finding, dict)
            or finding.get("needs_human_check")
            or finding.get("paper_evidence")
        ]


class EvidenceOnlyAnchoredRatingReviewerOutput(AnchoredRatingReviewerOutput):
    dimension_scores: dict[str, EvidenceOnlyAnchoredRatingScoreProposal]  # type: ignore[assignment]


CourseReviewerOutput.model_rebuild()
AnchoredCourseReviewerOutput.model_rebuild()
TargetedCourseReviewerOutput.model_rebuild()
EvidenceOnlyTargetedCourseReviewerOutput.model_rebuild()
