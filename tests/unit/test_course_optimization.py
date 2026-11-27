from __future__ import annotations

from pathlib import Path
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from paper_reviewer.agents.reviewer import _merge_repaired_references
from paper_reviewer.application.course_benchmark import (
    anonymous_text,
    claim_blind_access,
    evaluation_metrics,
    interval_half_width,
    stability_sample,
    student_identity,
    supplemental_notes,
)
from paper_reviewer.application.course_scoring import (
    accept_targeted_course_repair,
    apply_course_repair,
    consolidate_course_reviews,
    course_grade,
    fixed_course_scoring_issues,
    score_summary,
)
from paper_reviewer.application.document_checks import build_course_document_checks
from paper_reviewer.application.metadata_extractor import _filename_candidates
from paper_reviewer.application.reference_checker import extract_references
from paper_reviewer.config import load_rubric
from paper_reviewer.domain.course_assessment import CourseScoringPolicy
from paper_reviewer.domain.document import DocumentBlock, DocumentInfo, normalize_text
from paper_reviewer.domain.evidence import EvidenceRef
from paper_reviewer.domain.review import MetaReview, ReviewerResult, ReviewFinding, ScoreProposal
from paper_reviewer.reporting.exporter import render_pdf, validate_pdf
from paper_reviewer.reporting.presentation import ReportPresentationProfile
from paper_reviewer.reporting.renderer import render_markdown
from paper_reviewer.validation.audits import AuditReport
from paper_reviewer.validation.evidence_references import EvidenceIndex

ROOT = Path(__file__).resolve().parents[2]
RUBRIC = ROOT / "configs/rubrics/ai_intro_course_v1.yaml"


def block(text: str, page: int = 1) -> DocumentBlock:
    return DocumentBlock.create(document_id="fixture", page=page, text=text)


def reference(b: DocumentBlock) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=b.block_id, kind="paper", block_id=b.block_id, page=b.page, quote=b.text[:30]
    )


def finding(key: str, dimension: str, b: DocumentBlock, **kwargs: object) -> ReviewFinding:
    return ReviewFinding.model_validate(
        dict(
            finding_id=key,
            reviewer_id="reviewer",
            dimension_id=dimension,
            severity="minor",
            confidence=0.8,
            claim="文献对应需完善",
            rationale="正文缺少对应标注",
            recommendation="核对对应位置",
            issue_code="citation_correspondence",
            observation_kind="issue",
            affects_score=True,
            paper_evidence=[reference(b)],
            **kwargs,
        )
    )


def test_section_counts_continuations_and_teacher_labels() -> None:
    cover = block("教师评语：优秀 得分：95")
    title = block("人工智能技术应用与反思", 2)
    body = block("一、引言 本文理解ＡＩ技术[1–3]，并讨论其局限[4,5,6,7]。", 2)
    refs = [block("参考文献", 3)]
    refs += [
        block(
            f"[{i}] 作者. 文献题目{i}[J]. 2024. "
            + (f"[{i + 1}] 作者. 文献题目{i + 1}[J]." if i % 2 else ""),
            3,
        )
        for i in range(1, 15, 2)
    ]
    refs.insert(3, block("跨页续写的卷号与页码. 2025. 1-20.", 4))
    # Keep natural input order when page bboxes are absent.
    refs = [b.model_copy(update={"page": 3}) for b in refs]
    doc = DocumentInfo(
        document_id="fixture",
        source_path="anonymous.pdf",
        sha256="a" * 64,
        page_count=4,
        visible_title_block_ids=[title.block_id],
    )
    checks, student = build_course_document_checks([cover, title, body, *refs], doc)
    assert cover.block_id not in {b.block_id for b in student}
    assert checks.bibliography_count == 14
    assert checks.body_citation_numbers == list(range(1, 8))
    assert checks.missing_reference_numbers == []
    assert checks.uncited_reference_numbers == list(range(8, 15))
    assert len(extract_references(student)) == 14
    assert checks.body_word_count is not None
    assert body.block_id in checks.section_blocks["body"]
    assert cover.block_id in checks.section_blocks["teacher_review"]


def test_reference_heading_and_entries_can_share_a_block() -> None:
    checks, student = build_course_document_checks(
        [
            block("正文论证[1]。"),
            block("参考文献\n[1] 张三.题目[J].2024.\n[2] 李四.另一题目[J].2025.", 2),
        ]
    )
    assert checks.bibliography_count == 2
    assert checks.uncited_reference_numbers == [2]
    assert len(extract_references(student)) == 2


def test_uncertain_reference_section_is_not_a_missing_entry_fact() -> None:
    checks, _ = build_course_document_checks([block("正文含引用[7]，但区段未知。")])
    assert checks.missing_reference_numbers == []
    assert checks.warnings


def test_unsafe_teacher_boundary_exposes_no_unlabelled_review_paragraphs() -> None:
    checks, student = build_course_document_checks(
        [block("教师评语："), block("观点清楚，课程表现优秀。"), block("得分：95")]
    )
    assert not student
    assert checks.body_word_count is None
    assert not checks.section_blocks["body"]


def test_normalized_projection_preserves_original_text_and_location() -> None:
    original = "⼈⼯智能：ＡＩ与［１４］\n应用"  # noqa: RUF001 — regression fixture
    b = block(original, 9)
    assert b.raw_text == original
    assert b.text == normalize_text(original)
    assert "人工智能" in b.text and "[14]" in b.text and b.page == 9


def test_filename_timestamp_is_never_student_number() -> None:
    assert "student_id" not in _filename_candidates(Path("示例班256李测试_20251216153107.pdf"))
    assert "student_id" not in _filename_candidates(Path("作者_202512161531_论文.pdf"))
    assert (
        _filename_candidates(Path("作者_2025211201064_课程论文.pdf"))["student_id"].value
        == "2025211201064"
    )


def test_offline_group_identity_also_rejects_calendar_timestamp() -> None:
    assert student_identity("", "作者_202512161531.pdf", "某学生") == "某学生"
    assert student_identity("学号：2025211201064", "202512161531.pdf", "某学生") == "2025211201064"


def test_first_real_word_note_can_have_id_zero(tmp_path: Path) -> None:
    path = tmp_path / "notes.docx"
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "word/endnotes.xml",
            """
<w:endnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
<w:endnote w:id="16" w:type="separator"><w:p/></w:endnote>
<w:endnote w:id="0"><w:p><w:r><w:t>[1] First reference.</w:t></w:r></w:p></w:endnote>
<w:endnote w:id="1"><w:p><w:r><w:t>[2] Second reference.</w:t></w:r></w:p></w:endnote>
</w:endnotes>""",
        )
    notes, _ = supplemental_notes(path)
    assert notes == ["[1] First reference.", "[2] Second reference."]


def test_evidence_repair_never_restores_a_rejected_quote() -> None:
    b = block("人工智能的课程理解需要结合具体应用进行分析。")
    correct = reference(b)
    incorrect = correct.model_copy(update={"quote": "这是模型改写的错误引文"})
    source = ReviewerResult(
        reviewer_id="reviewer",
        summary="正文分析",
        findings=[finding("f", "argument_evidence", b)],
        dimension_scores={
            "argument_evidence": ScoreProposal(
                score=85, explanation="具备独立分析", paper_evidence=[incorrect], finding_ids=["f"]
            )
        },
    )

    source.findings[0].paper_evidence = [incorrect]
    repaired = source.model_copy(deep=True)
    repaired.findings[0].paper_evidence = [correct]
    repaired.dimension_scores["argument_evidence"].paper_evidence = [correct]
    merged = _merge_repaired_references(
        baseline=source,
        candidate=repaired,
        block_ids={b.block_id},
        evidence_ids=set(),
        block_by_id={b.block_id: b},
    )
    assert merged.findings[0].paper_evidence == [correct]
    assert merged.dimension_scores["argument_evidence"].paper_evidence == [correct]
    assert source.findings[0].paper_evidence == [incorrect]


def test_stability_sample_is_fixed_stratified_and_keeps_blind_closed() -> None:
    bands = ["60–69", "70–79", "80–84", "85–89", "90–94", "95–100"]
    records = [
        {"id": i * 10 + j, "band": band, "split": "development"}
        for i, band in enumerate(bands)
        for j in range(4)
    ] + [{"id": 999, "band": "60–69", "split": "blind"}]
    sample = stability_sample(records)
    assert len(sample) == 12 and all(r["split"] == "development" for r in sample)
    assert sample == stability_sample(list(reversed(records)))


@pytest.mark.parametrize(
    ("total", "integer", "lower", "upper"),
    [(82.5, 83, 80, 86), (98.8, 99, 96, 100), (0.2, 0, 0, 3)],
)
def test_suggested_score_uses_half_up_and_clipped_empirical_range(
    total: float,
    integer: int,
    lower: int,
    upper: int,
) -> None:
    summary = score_summary(load_rubric(RUBRIC), total)
    assert (summary.suggested_score, summary.reference_lower, summary.reference_upper) == (
        integer,
        lower,
        upper,
    )
    assert summary.interval_method == "heuristic"
    assert score_summary(load_rubric(RUBRIC), total, reasons=["锚点冲突"]).suggested_score is None


@pytest.mark.parametrize(
    ("score", "grade"),
    [
        (59.9, "核心任务严重缺失"),
        (69.5, "基本完成但不足明显"),
        (79.99, "有整理和基本理解"),
        (84.9, "良好（80–84）"),
        (89.9, "良好（85–89）"),
        (95, "突出（95–100）"),
    ],
)
def test_grade_uses_frozen_course_boundaries(score: float, grade: str) -> None:
    assert course_grade(load_rubric(RUBRIC), score) == grade


def test_one_fact_has_one_scoring_owner_and_is_idempotent() -> None:
    rubric = load_rubric(RUBRIC)
    assert rubric.course_scoring is not None
    rubric.course_scoring.dimension_scale = "anchored-three-point"
    b = block("正文[1]，文末[1]与[2]。")
    one = finding("one", "argument_evidence", b)
    two = finding("two", "citation_format", b)
    result = ReviewerResult(
        reviewer_id="reviewer",
        summary="",
        findings=[one, two],
        dimension_scores={
            "argument_evidence": ScoreProposal(
                score=85,
                explanation="正文有自己的判断，材料支撑主要观点。",
                anchor_label="良好（85–89）",
                paper_evidence=[reference(b)],
                finding_ids=["one"],
            ),
            "citation_format": ScoreProposal(
                score=80,
                explanation="引用对应不足，部分资料难以追溯。",
                anchor_label="良好（80–84）",
                paper_evidence=[reference(b)],
                finding_ids=["two"],
            ),
        },
    )
    normalized, errors = consolidate_course_reviews(rubric, [result])
    assert not normalized[0].findings[0].affects_score
    assert normalized[0].findings[1].affects_score
    assert any("重复问题" in message for message in errors["argument_evidence"])
    assert "citation_format" not in errors
    assert consolidate_course_reviews(rubric, normalized)[0] == normalized
    assert result.findings[0].affects_score  # original snapshot untouched


def test_ai_disclosure_and_suggestions_cannot_lower_a_score() -> None:
    rubric = load_rubric(RUBRIC)
    b = block("课程正文。")
    f = finding("f", "citation_format", b).model_copy(update={"issue_code": "ai_disclosure"})
    result = ReviewerResult(
        reviewer_id="reviewer",
        summary="",
        findings=[f],
        dimension_scores={
            "citation_format": ScoreProposal(
                score=85,
                explanation="",
                anchor_label="良好",
                paper_evidence=[reference(b)],
                finding_ids=["f"],
            ),
        },
    )
    normalized, errors = consolidate_course_reviews(rubric, [result])
    assert not normalized[0].findings[0].affects_score
    assert "citation_format" in errors


def test_anchor_conflict_is_a_review_reason_without_default_score() -> None:
    rubric = load_rubric(RUBRIC)
    result = ReviewerResult(
        reviewer_id="reviewer",
        summary="",
        findings=[],
        dimension_scores={
            "argument_evidence": ScoreProposal(
                score=52, explanation="等级：良好", anchor_label="良好"
            ),
        },
    )
    _, errors = consolidate_course_reviews(rubric, [result])
    assert "argument_evidence" in errors
    assert (
        score_summary(rubric, None, reasons=errors["argument_evidence"]).review_status
        == "pending_review"
    )


def test_course_repair_scopes_rebuilt_finding_ids_and_keeps_sibling_findings() -> None:
    b = block("正文包含论点和参考资料。")
    retained = finding("reviewer-F1", "structure_logic", b)
    rebuilt = finding("reviewer-F1", "citation_format", b)
    initial = ReviewerResult(reviewer_id="reviewer", summary="", findings=[retained])
    repair = ReviewerResult(
        reviewer_id="reviewer",
        summary="",
        findings=[rebuilt],
        dimension_scores={
            "citation_format": ScoreProposal(
                score=75, explanation="部分来源无法追溯。", finding_ids=["reviewer-F1"]
            )
        },
    )
    apply_course_repair(initial, repair, {"citation_format"})
    assert initial.findings[0].finding_id == "reviewer-F1"
    repaired_id = initial.findings[1].finding_id
    assert repaired_id != "reviewer-F1"
    assert initial.dimension_scores["citation_format"].finding_ids == [repaired_id]


def test_fixed_scoring_issues_require_complete_verified_owning_findings() -> None:
    body = block("作者提出应用案例，但只解释一种解释路径。")
    task, knowledge = "task_completion", "course_knowledge_application"
    blocker = finding("course-F4", task, body, primary_dimension_id=task)
    knowledge_finding = finding("course-F1", knowledge, body, primary_dimension_id=knowledge)
    unverified = finding("course-F2", knowledge, body, primary_dimension_id=knowledge)
    unverified.paper_evidence[0].quote = "无效引文"
    improvement = finding("course-F5", task, body, primary_dimension_id=task)
    improvement.affects_score = False
    cross_dimension = finding("course-F6", knowledge, body, primary_dimension_id=task)
    result = ReviewerResult(
        reviewer_id="reviewer",
        summary="",
        findings=[blocker, knowledge_finding, unverified, improvement, cross_dimension],
    )

    assert fixed_course_scoring_issues(
        result, {task, knowledge}, EvidenceIndex.build(blocks=[body], evidence=[])
    ) == {task: ["course-F4"]}


def test_accepting_one_rebuilt_dimension_scopes_replacement_and_keeps_valid_peer() -> None:
    rubric = load_rubric(RUBRIC)
    body = block("作者先给出具体实例，再比较两种模型。")
    argument, structure = "argument_evidence", "structure_logic"
    prior = finding("old-argument", argument, body)
    prior.issue_code = "argument_support"
    peer = finding("reviewer-F1", structure, body)
    peer.issue_code = "structure"
    peer_score = ScoreProposal(
        score=85,
        anchor_label="良好（85–89）",
        explanation="段落按问题和方案组织。",
        paper_evidence=[reference(body)],
        finding_ids=[peer.finding_id],
    )
    initial = ReviewerResult(
        reviewer_id="reviewer",
        summary="",
        findings=[prior, peer],
        dimension_scores={structure: peer_score},
        pending_dimensions={argument: "分项评分缺少原文证据。"},
    )
    consolidated, errors = consolidate_course_reviews(rubric, [initial])
    assert structure not in errors
    before = consolidated[0].model_copy(deep=True)
    new_finding = prior.model_copy(update={"finding_id": peer.finding_id})
    new_score = peer_score.model_copy(update={"finding_ids": [new_finding.finding_id]})
    repaired = ReviewerResult(
        reviewer_id="reviewer",
        summary="",
        findings=[new_finding],
        dimension_scores={
            argument: new_score,
            structure: peer_score.model_copy(update={"score": 90}),
        },
    )

    accepted, messages = accept_targeted_course_repair(
        rubric, consolidated, repaired, None, argument,
        preserve_findings=False, rebuild_findings=True,
    )

    assert not messages
    assert consolidated[0] == before
    owner = accepted[0]
    assert owner.dimension_scores[structure] == peer_score
    assert [f.finding_id for f in owner.findings] == [
        peer.finding_id, "reviewer:recheck:argument_evidence:reviewer-F1",
    ]
    assert owner.dimension_scores[argument].finding_ids == [owner.findings[1].finding_id]
    assert argument not in owner.pending_dimensions


def test_highest_point_requires_the_gap_to_the_next_band() -> None:
    rubric = load_rubric(RUBRIC)
    assert rubric.course_scoring is not None
    rubric.course_scoring.dimension_scale = "anchored-three-point"
    b = block("作者比较两个案例，并说明为什么其中一个更适用。")
    proposal = ScoreProposal(
        score=89,
        explanation="案例比较支撑个人判断。",
        anchor_label="良好（85–89）",
        paper_evidence=[reference(b)],
    )
    result = ReviewerResult(
        reviewer_id="reviewer",
        summary="",
        findings=[],
        dimension_scores={"argument_evidence": proposal},
    )
    _, errors = consolidate_course_reviews(rubric, [result])
    assert any("上一档" in message for message in errors["argument_evidence"])
    proposal.upper_band_gap = "对反例的回应仍局限于一段。"
    _, errors = consolidate_course_reviews(rubric, [result])
    assert "argument_evidence" not in errors


def test_unconfirmed_fact_cannot_support_a_low_dimension_score() -> None:
    rubric = load_rubric(RUBRIC)
    assert rubric.course_scoring is not None
    rubric.course_scoring.dimension_scale = "anchored-three-point"
    b = block("文献来源需要核验。")
    f = finding("f", "citation_format", b).model_copy(update={"needs_human_check": True})
    r = ReviewerResult(
        reviewer_id="reviewer",
        summary="",
        findings=[f],
        dimension_scores={
            "citation_format": ScoreProposal(
                score=65,
                explanation="来源尚未核验",
                anchor_label="基本完成但不足明显",
                paper_evidence=[reference(b)],
                finding_ids=["f"],
            ),
        },
    )
    normalized, errors = consolidate_course_reviews(rubric, [r])
    assert not normalized[0].findings[0].affects_score
    assert errors["citation_format"]
    normalized[0].dimension_scores["citation_format"].finding_ids = []
    _, errors = consolidate_course_reviews(rubric, normalized)
    assert any("低于良好档" in error for error in errors["citation_format"])
    assert score_summary(rubric, None, reasons=errors["citation_format"]).suggested_score is None


def test_interval_calibration_requires_data_and_uses_nearest_rank_p80() -> None:
    rows = [{"suggested_score": 80 + i % 10, "teacher_score": 80} for i in range(40)]
    assert interval_half_width(rows) == 7
    with pytest.raises(ValueError):
        interval_half_width(rows[:29])
    with pytest.raises(ValidationError):
        CourseScoringPolicy(
            version="x", context="", interval_method="development_absolute_error_p80"
        )
    assert not evaluation_metrics([{**rows[0], "id": 1, "suggested_score": None}])["passed"]


def test_offline_input_removes_teacher_label_and_rejects_unsafe_cover() -> None:
    body = "一、引言\n" + "这是学生对人工智能的独立分析。" * 30
    raw = "姓名：小明 得分：95\n教师评语：很好\n\n课程论文题目\n摘要：内容\n" + body
    text, _ = anonymous_text(raw, name="小明", comment="很好")
    assert "95" not in text and "很好" not in text and "姓名" not in text
    assert "课程论文题目" in text and body in text
    with pytest.raises(ValueError):
        anonymous_text("教师评语：无法确定正文边界", name="", comment="")


def test_copying_blind_inputs_does_not_make_them_unseen_again(tmp_path: Path) -> None:
    one, two = tmp_path / "dataset-v1", tmp_path / "dataset-v2"
    one.mkdir()
    two.mkdir()
    corpus = {"records": [{"id": 3, "split": "blind", "input_sha256": "abc"}]}
    claim_blind_access(one, corpus, {"model": "frozen-1"})
    claim_blind_access(two, corpus, {"model": "frozen-1"})
    with pytest.raises(ValueError, match="no longer unseen"):
        claim_blind_access(two, corpus, {"model": "revised-2"})


def test_new_report_uses_summary_and_normal_tables(tmp_path: Path) -> None:
    rubric = load_rubric(RUBRIC)
    meta = MetaReview(
        run_id="regression",
        overall_summary="主线清晰，有自己的比较与反思。",
        findings=[],
        total_score=86.5,
        course_score_summary=score_summary(rubric, 86.5),
    )
    markdown = render_markdown(
        rubric,
        meta,
        AuditReport(),
        presentation_profile=ReportPresentationProfile.COURSE_ZH_CN_V1,
        dimension_scores={d.dimension_id: 86.5 for d in rubric.dimensions},
    )
    assert "建议分：87" in markdown and "84–90" in markdown
    assert "证据审计：通过" not in markdown
    assert "| 评价维度 |" in markdown
    path = tmp_path / "report.pdf"
    render_pdf(markdown, path, title="课程评分回归")
    validate_pdf(path, markdown)
