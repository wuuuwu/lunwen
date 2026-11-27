from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from paper_reviewer.application.artifacts import RunArtifactStore
from paper_reviewer.application.orchestrator import ReviewOrchestrator
from paper_reviewer.application.pipeline import PipelineContext
from paper_reviewer.application.review_planner import ReviewPlan
from paper_reviewer.config import Settings, load_rubric
from paper_reviewer.domain.course_assessment import CourseDocumentChecks
from paper_reviewer.domain.document import DocumentBlock
from paper_reviewer.domain.evidence import EvidenceRef
from paper_reviewer.domain.review import MetaReview, ReviewerResult, ReviewFinding, ScoreProposal
from paper_reviewer.domain.run import RunRecord, RunStatus
from paper_reviewer.domain.submission import (
    SUBMISSION_METADATA_FIELDS,
    SubmissionFieldEvidence,
    SubmissionMetadata,
    SubmissionMetadataSource,
)
from paper_reviewer.reporting.presentation import ReportPresentationProfile
from paper_reviewer.reporting.renderer import render_markdown, write_report_bundle
from paper_reviewer.validation.audits import AuditReport

PROJECT_ROOT = Path(__file__).resolve().parents[2]
COURSE_RUBRIC = PROJECT_ROOT / "configs" / "rubrics" / "course_paper_v1.yaml"
SIX_DIMENSION_RUBRIC = PROJECT_ROOT / "configs" / "rubrics" / "ai_intro_course_v1.yaml"


def _metadata(
    *,
    field_confidences: dict[str, float] | None = None,
    human_reviewed: bool = False,
) -> SubmissionMetadata:
    return SubmissionMetadata(
        student_name="张三",
        student_id="20260001",
        paper_title="公共治理课程案例分析",
        field_evidence={
            field: SubmissionFieldEvidence(
                source=SubmissionMetadataSource.COVER_LABEL,
                confidence=(field_confidences or {}).get(field, 0.95),
            )
            for field in SUBMISSION_METADATA_FIELDS
        },
        human_reviewed=human_reviewed,
    )


@pytest.mark.parametrize(
    ("score", "grade"),
    [
        (0, "核心任务明显缺失"),
        (39, "核心任务明显缺失"),
        (40, "完成不足"),
        (59, "完成不足"),
        (60, "达到基本要求"),
        (74, "达到基本要求"),
        (75, "良好"),
        (89, "良好"),
        (90, "优秀"),
        (100, "优秀"),
    ],
)
def test_course_markdown_uses_configured_five_level_anchors(
    score: int,
    grade: str,
) -> None:
    rubric = load_rubric(COURSE_RUBRIC)
    report = {
        "run_id": "run-course",
        "overall_summary": "课程论文完成情况摘要。",
        "findings": [],
        "disagreements": [],
        "human_checks": [],
        "total_score": score,
    }
    dimension_scores = {
        dimension.dimension_id: float(score) for dimension in rubric.dimensions
    }

    markdown = render_markdown(
        rubric,
        report,
        AuditReport(),
        provider_ref="openai",
        model="test-model",
        presentation_profile=ReportPresentationProfile.COURSE_ZH_CN_V1,
        submission_metadata=_metadata(),
        dimension_scores=dimension_scores,
    )

    assert f"五级等级：**{grade}**" in markdown
    assert "课程论文 AI 辅助评测报告" in markdown
    assert "姓名：张三" in markdown
    assert "学号：20260001" in markdown
    assert "专业" not in markdown
    assert "论文题目：公共治理课程案例分析" in markdown
    for dimension in rubric.dimensions:
        assert dimension.title in markdown
        assert dimension.dimension_id not in markdown
    for prohibited in (
        "浙江省教育厅",
        "否决项",
        "独立专家面板",
        "抽检风险",
        "risk_triggered",
        "hard_rule",
    ):
        assert prohibited not in markdown
    assert "本结果仅供教师评阅参考，不是教师正式成绩" in markdown


def test_course_markdown_marks_unconfirmed_values_as_candidates() -> None:
    rubric = load_rubric(COURSE_RUBRIC)
    metadata = _metadata(
        field_confidences={"student_name": 0.4, "paper_title": 0.6}
    )

    markdown = render_markdown(
        rubric,
        {
            "run_id": "run-pending",
            "overall_summary": "摘要",
            "findings": [],
            "total_score": 75,
        },
        AuditReport(),
        presentation_profile=ReportPresentationProfile.COURSE_ZH_CN_V1,
        submission_metadata=metadata,
        dimension_scores={item.dimension_id: 75 for item in rubric.dimensions},
    )

    assert "姓名（候选，待核对）：张三" in markdown
    assert "论文题目（候选，待核对）：公共治理课程案例分析" in markdown
    assert "人工核对未完成" in markdown
    assert "待核对字段：姓名、题目" in markdown
    assert "尚未经人工确认" in markdown


def test_course_markdown_marks_human_review_without_candidate_warning() -> None:
    rubric = load_rubric(COURSE_RUBRIC)
    metadata = _metadata(
        field_confidences={"student_name": 0.4, "paper_title": 0.6},
        human_reviewed=True,
    )

    markdown = render_markdown(
        rubric,
        {"run_id": "run-reviewed", "overall_summary": "摘要", "findings": []},
        AuditReport(),
        presentation_profile=ReportPresentationProfile.COURSE_ZH_CN_V1,
        submission_metadata=metadata,
    )

    assert "元数据核对：已由人工核对" in markdown
    assert "候选，待核对" not in markdown
    assert "尚未经人工确认" not in markdown


def test_course_report_shows_separate_reference_locations_for_a_shared_block() -> None:
    markdown = render_markdown(
        load_rubric(COURSE_RUBRIC),
        {
            "run_id": "run-references",
            "overall_summary": "摘要",
            "findings": [],
            "course_score_summary": {"review_status": "pending_review"},
            "document_checks": {
                "bibliography_count": 2,
                "reference_entries": [
                    {
                        "number": number,
                        "sources": [
                            {
                                "block_id": "shared-source",
                                "page": 2,
                                "paragraph_number": 12,
                                "start_line": number,
                                "end_line": number,
                            },
                        ],
                    }
                    for number in (1, 2)
                ],
            },
        },
        AuditReport(),
        presentation_profile=ReportPresentationProfile.COURSE_ZH_CN_V1,
    )

    assert "| [1] | 第 12 段，块内第 1 行（原文块 shared-source） |" in markdown
    assert "| [2] | 第 12 段，块内第 2 行（原文块 shared-source） |" in markdown
    assert "供评审查阅的原文范围" not in markdown


@pytest.mark.parametrize(
    ("source_format", "expected_scope", "evidence_location"),
    [
        ("pdf", "第 2、5 页（原文块序号 2–3、7）", "第 5 页"),
        ("docx", "第 8–9、14 段", "第 14 段"),
        ("missing", "原文块序号 2–3、7", "第 5 页"),
    ],
)
def test_course_bundle_shows_reading_ranges_alongside_evidence_and_reasons(
    tmp_path: Path, source_format: str, expected_scope: str, evidence_location: str
) -> None:
    rubric = load_rubric(SIX_DIMENSION_RUBRIC)
    run = RunRecord(
        run_id="run-reading-ranges",
        input_path=f"paper.{source_format}",
        input_hash="paper",
        config_hash="test",
        rubric_id=rubric.rubric_id,
        provider="test",
        model="test",
    )
    artifacts = RunArtifactStore(tmp_path)
    if source_format != "missing":
        artifacts.write_json(
            "document.json",
            {
                "document_id": "paper",
                "source_path": run.input_path,
                "sha256": run.input_hash,
                "page_count": 5,
                "source_format": source_format,
            },
        )
        artifacts.write_json(
            "source-text-map.json",
            [
                {
                    "block_id": block_id,
                    "raw_text": "原文",
                    "page": page,
                    **({"paragraph_number": paragraph} if source_format == "docx" else {}),
                }
                for block_id, page, paragraph in [("z", 2, 8), ("a", 2, 9), ("m", 5, 14)]
            ],
        )

    paths = write_report_bundle(
        run_dir=tmp_path,
        run=run,
        rubric=rubric,
        report={
            "run_id": run.run_id,
            "overall_summary": "摘要",
            "findings": [],
            "course_score_summary": {"review_status": "pending_review"},
            "document_checks": {
                "source_ordinals": {"z": "2", "a": "3", "m": "7"},
                "dimension_reading_blocks": {
                    dimension.dimension_id: ["z", "a", "m"]
                    if dimension.dimension_id != "citation_format"
                    else []
                    for dimension in rubric.dimensions
                },
                "dimension_candidate_blocks": {"argument_evidence": ["m"]},
            },
            "dimension_assessments": {
                "argument_evidence": {
                    "score": 87,
                    "anchor_label": "锚点评语",
                    "explanation": "案例引文支撑了主要论点。",
                    "paper_evidence": [
                        {
                            "kind": "paper",
                            "evidence_id": "ev-1",
                            "block_id": "m",
                            "page": 5,
                            "quote": "数据来自两个试点。",
                        },
                    ],
                },
            },
        },
        audit=AuditReport(),
        evidence=[],
    )

    markdown = paths[0].read_text(encoding="utf-8")
    assert "待复核：暂不出具建议分" in markdown
    assert "| 论证与证据 | 87 | 20% | 锚点评语：案例引文支撑了主要论点。 |" in markdown
    assert (
        f"**论证与证据**\n\n供评审查阅的原文范围：{expected_scope}。\n\n"
        f"分项支持证据\n\n- {evidence_location}：数据来自两个试点。"
    ) in markdown
    assert markdown.count("供评审查阅的原文范围：") == len(rubric.dimensions) == 6
    assert "**引用格式规范**\n\n供评审查阅的原文范围：未识别到可供查阅的原文块。" in markdown
    assert "分项评分待复核。" in markdown


@pytest.mark.asyncio
async def test_course_report_keeps_unselected_human_checks_and_publishes_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rubric = load_rubric(SIX_DIMENSION_RUBRIC)
    run = RunRecord(
        run_id="course-verification", status=RunStatus.META_REVIEWING,
        input_path="course.pdf", input_hash="hash", config_hash="config",
        rubric_id=rubric.rubric_id, provider="test", model="test",
    )
    block = DocumentBlock.create(document_id="course", page=3, text="正文列出两处引注。")
    evidence = EvidenceRef(
        evidence_id=block.block_id, kind="paper", block_id=block.block_id, page=block.page,
        quote=block.text,
    )
    confirmed = ReviewFinding(
        finding_id="confirmed-source", reviewer_id="writing", dimension_id="citation_format",
        severity="minor", confidence=0.9, claim="第一处引注缺少发表年份。",
        rationale="正文可核对。",
        recommendation="补充发表年份。", paper_evidence=[evidence], issue_code="citation_metadata",
        affects_score=True, observation_kind="issue",
    )
    grouped_check = confirmed.model_copy(update={
        "finding_id": "pending-grouped-source", "claim": "第二处引注的数据来源待人工核验。",
        "needs_human_check": True, "affects_score": False,
        "duplicate_group": confirmed.finding_id,
    })
    separate_check = confirmed.model_copy(update={
        "finding_id": "pending-separate-source", "claim": "图表中注明的出处待人工核验。",
        "observation_kind": "verification", "affects_score": False,
    })
    scores = {
        dimension.dimension_id: ScoreProposal(
            score=85, anchor_label="良好（85–89）", explanation="原文支持该档。",
            paper_evidence=[evidence],
        )
        for dimension in rubric.dimensions
    }
    scores["citation_format"] = ScoreProposal(
        score=82, anchor_label="良好（80–84）", explanation=confirmed.claim,
        paper_evidence=[evidence], finding_ids=[confirmed.finding_id],
    )
    results = [ReviewerResult(
        reviewer_id="writing", summary="摘要", findings=[confirmed, grouped_check, separate_check],
        dimension_scores=scores,
    )]
    pipeline = PipelineContext(
        run=run, run_dir=tmp_path / run.run_id, rubric=rubric, plan=ReviewPlan(assignments=[]),
        dual_advisory=False, panel_profile=None, course_assessment=True, discipline_name="",
        discipline_profile=None, results=results, blocks=[block], audit=AuditReport(),
        document_checks=CourseDocumentChecks(bibliography_status="identified"),
    )
    orchestrator = ReviewOrchestrator(
        settings=Settings(runs_dir=tmp_path), model=Mock(), parser=Mock(),
        run_repository=Mock(save=AsyncMock()), document_repository=Mock(),
        evidence_repository=Mock(), review_repository=Mock(save_result=AsyncMock()),
    )
    monkeypatch.setattr(
        "paper_reviewer.application.orchestrator.run_meta_reviewer",
        AsyncMock(return_value=MetaReview(
            run_id=run.run_id, overall_summary="摘要", findings=[],
            human_checks=[separate_check.claim],
        )),
    )

    await orchestrator._execute_meta_stage(pipeline)
    await orchestrator._execute_report_stage(pipeline)

    assert run.status == RunStatus.REPORTED
    meta = RunArtifactStore(pipeline.run_dir).load_model("meta-review.json", MetaReview)
    assert meta.total_score == 84.85
    assert meta.course_score_summary is not None
    assert meta.course_score_summary.review_status == "ready"
    assert meta.human_checks == [separate_check.claim, grouped_check.claim]
    assert [finding.finding_id for finding in meta.findings] == [
        confirmed.finding_id, grouped_check.finding_id, separate_check.finding_id,
    ]
    markdown = (pipeline.run_dir / "report.md").read_text(encoding="utf-8")
    findings, verification = markdown.split("## 待核验事项", maxsplit=1)
    assert confirmed.claim in findings
    assert grouped_check.claim not in findings and separate_check.claim not in findings
    assert f"- {grouped_check.claim}" in verification
    assert verification.count(f"- {separate_check.claim}") == 1
    assert f"**{grouped_check.finding_id}：{grouped_check.claim}**\n\n- 第 3 页" in markdown
    assert f"**{separate_check.finding_id}：{separate_check.claim}**\n\n- 第 3 页" in markdown


def test_course_report_separates_legacy_verification_labels_from_scoring_findings() -> None:
    rubric = load_rubric(SIX_DIMENSION_RUBRIC)
    confirmed = ReviewFinding(
        finding_id="confirmed", reviewer_id="writing", dimension_id="citation_format",
        claim="一处引注缺少年份。", severity="minor", confidence=0.9,
        rationale="查阅正文。", recommendation="核对出处。", affects_score=True,
        duplicate_group="confirmed",
    )
    pending = confirmed.model_copy(update={
        "finding_id": "pending", "claim": "数据来源待核对。", "needs_human_check": True,
    })
    second_pending = confirmed.model_copy(update={
        "finding_id": "verification", "claim": "图表出处待核对。",
        "observation_kind": "verification",
    })
    markdown = render_markdown(
        rubric,
        {
            "run_id": "legacy-mixed-labels", "overall_summary": "摘要", "total_score": 85,
            "course_score_summary": {"review_status": "ready", "suggested_score": 85},
            "findings": [pending, second_pending, confirmed],
        },
        AuditReport(),
        presentation_profile=ReportPresentationProfile.COURSE_ZH_CN_V1,
    )

    findings, verification = markdown.split("## 待核验事项", maxsplit=1)
    assert confirmed.claim in findings
    assert pending.claim not in findings and second_pending.claim not in findings
    assert f"- {pending.claim}" in verification and f"- {second_pending.claim}" in verification
