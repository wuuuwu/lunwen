"""Optional, versioned course facts and advisory scoring contracts."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

COURSE_SCORE_POINTS = {
    0: (0, 30, 55),
    60: (60, 65, 68),
    70: (70, 75, 78),
    80: (80, 82, 84),
    85: (85, 87, 89),
    90: (90, 92, 94),
    95: (95, 98, 100),
}


class CourseRequirement(BaseModel):
    requirement_id: str
    description: str
    source: Literal["course_material", "teacher_adopted", "system_suggestion", "sample_observation"]
    confirmed: bool = False
    evidence: str = ""

    @model_validator(mode="after")
    def confirmed_requirement_needs_source(self) -> CourseRequirement:
        if self.confirmed and (
            not self.evidence.strip() or self.source not in {"course_material", "teacher_adopted"}
        ):
            raise ValueError("a confirmed course requirement needs an adopted source and evidence")
        return self


class CalibrationExample(BaseModel):
    example_id: str
    paper_type: str
    score_band: str
    description: str
    boundary_explanation: str


class CourseGradeBoundary(BaseModel):
    minimum: int = Field(ge=0, le=100)
    label: str


class CourseScoringPolicy(BaseModel):
    version: str
    context: str
    strict_evidence: bool = False
    dimension_scale: Literal["continuous", "anchored", "anchored-three-point"] = "continuous"

    issue_ownership_version: Literal["legacy", "citation-facts-v2"] = "legacy"
    requirements: list[CourseRequirement] = Field(default_factory=list)
    examples: list[CalibrationExample] = Field(default_factory=list)
    calibration_version: str = "uncalibrated"
    interval_half_width: int = Field(default=3, ge=3, le=100)
    interval_method: Literal["heuristic", "development_absolute_error_p80"] = "heuristic"
    development_sample_count: int = Field(default=0, ge=0)
    grade_boundaries: list[CourseGradeBoundary] = Field(default_factory=list)

    @property
    def uses_anchored_scoring(self) -> bool:
        return self.dimension_scale in {"anchored", "anchored-three-point"}

    @property
    def uses_score_points(self) -> bool:
        return self.dimension_scale == "anchored-three-point"

    @model_validator(mode="after")
    def calibrated_interval_needs_data(self) -> CourseScoringPolicy:
        if self.interval_method != "heuristic" and self.development_sample_count < 30:
            raise ValueError("empirical interval requires at least 30 development papers")
        ids = [item.requirement_id for item in self.requirements]
        if len(ids) != len(set(ids)):
            raise ValueError("course requirement ids must be unique")
        if self.grade_boundaries:
            starts = [boundary.minimum for boundary in self.grade_boundaries]
            if starts != sorted(set(starts)) or starts[0] != 0:
                raise ValueError("grade boundaries must start at zero and increase strictly")
        return self


class CourseInlineKeyword(BaseModel):
    block_id: str
    page: int
    paragraph_number: int | None
    exact_text: str


class CourseSourceLocation(BaseModel):
    block_id: str
    page: int = Field(ge=1)
    paragraph_number: int | None = Field(default=None, ge=1)
    bbox: tuple[float, float, float, float] | None = None


class CourseReferenceSource(CourseSourceLocation):
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def check_line_range(self) -> CourseReferenceSource:
        if (self.start_line is None) != (self.end_line is None) or (
            self.start_line is not None and self.end_line is not None
            and self.start_line > self.end_line
        ):
            raise ValueError("both source line bounds must be present and ordered, or both absent")
        return self


class CourseReferenceEntrySource(BaseModel):
    number: int | None = Field(ge=0)
    sources: list[CourseReferenceSource] = Field(min_length=1)


class CourseSourceHeading(BaseModel):
    role: Literal["title", "abstract", "keywords", "toc", "body", "references", "appendix"]
    text: str
    sources: list[CourseSourceLocation] = Field(min_length=2)


class CourseDocumentChecks(BaseModel):
    version: str = "course-document-checks-1"
    section_blocks: dict[str, list[str]] = Field(default_factory=dict)
    # Candidate evidence and initial reading ranges use stable block IDs.
    dimension_candidate_blocks: dict[str, list[str]] = Field(default_factory=dict)
    dimension_reading_blocks: dict[str, list[str]] = Field(default_factory=dict)
    # Extraction IDs for reviewed blocks, keyed by stable block ID.
    source_ordinals: dict[str, str] = Field(default_factory=dict)
    inline_keywords: list[CourseInlineKeyword] = Field(default_factory=list)
    heading_groups: list[CourseSourceHeading] = Field(default_factory=list)
    reference_entries: list[CourseReferenceEntrySource] = Field(default_factory=list)
    bibliography_status: Literal["identified", "confirmed_missing", "uncertain"] | None = None
    extraction_issues: dict[str, list[str]] = Field(default_factory=dict)
    bibliography_count: int = 0
    bibliography_numbers: list[int] = Field(default_factory=list)
    body_citation_numbers: list[int] = Field(default_factory=list)
    missing_reference_numbers: list[int] = Field(default_factory=list)
    uncited_reference_numbers: list[int] = Field(default_factory=list)
    duplicate_reference_numbers: list[int] = Field(default_factory=list)
    body_word_count: int | None = None
    han_count: int | None = None
    english_number_count: int | None = None
    word_count_rule: str = (
        "NFKC;汉字逐字;英文单词和数字串各计1;不计空白标点;正文不含题目摘要关键词文献附录"
    )
    warnings: list[str] = Field(default_factory=list)


class CourseScoreSummary(BaseModel):
    suggested_score: int | None = Field(default=None, ge=0, le=100)
    reference_lower: int | None = Field(default=None, ge=0, le=100)
    reference_upper: int | None = Field(default=None, ge=0, le=100)
    interval_method: str = "unavailable"
    calibration_version: str = "uncalibrated"
    review_status: Literal["ready", "pending_review"] = "ready"
    review_reasons: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_interval(self) -> CourseScoreSummary:
        if self.review_status == "pending_review" and self.suggested_score is not None:
            raise ValueError("pending review must not publish a suggested score")
        if (self.reference_lower is None) != (self.reference_upper is None):
            raise ValueError("both interval bounds must be present or absent")
        if self.suggested_score is None:
            if self.reference_lower is not None or self.reference_upper is not None:
                raise ValueError("a score interval requires a suggested score")
        elif self.reference_lower is not None and self.reference_upper is not None:
            if not self.reference_lower <= self.suggested_score <= self.reference_upper:
                raise ValueError("suggested score must be inside reference interval")
        return self
