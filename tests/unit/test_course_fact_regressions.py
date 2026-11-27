"""Regressions discovered by the first frozen course-scale evaluation."""

from pathlib import Path

import pymupdf
import pytest

from paper_reviewer.application.course_benchmark import anonymous_text, supplemental_notes
from paper_reviewer.application.course_scoring import consolidate_course_reviews
from paper_reviewer.application.document_checks import (
    build_course_document_checks,
    restore_course_student_blocks,
)
from paper_reviewer.config import load_rubric
from paper_reviewer.domain.document import DocumentBlock
from paper_reviewer.domain.evidence import EvidenceRef
from paper_reviewer.domain.review import ReviewerResult, ReviewFinding

RUBRIC = Path(__file__).resolve().parents[2] / "configs/rubrics/ai_intro_course_v1.yaml"


def block(text: str, page: int) -> DocumentBlock:
    return DocumentBlock.create(document_id="fact-regression", page=page, text=text)


@pytest.mark.parametrize(
    "heading",
    ["参考文献(按正文首次出现顺序编排)", "参考文献（续）", "References (in order of appearance)"],
)
def test_qualified_reference_heading_does_not_extend_body(heading: str) -> None:
    body = block("一、引言 人工智能[1]。", 1)
    checks, _ = build_course_document_checks(
        [body, block(heading, 2), block("[1] 作者.文献[J].2025.", 3)]
    )
    assert checks.bibliography_count == 1
    assert checks.body_citation_numbers == [1]
    assert checks.missing_reference_numbers == []
    assert checks.section_blocks["body"] == [body.block_id]
    assert checks.body_word_count == 8  # 七个汉字和引用数字串


def test_reference_mention_inside_body_is_not_a_heading() -> None:
    checks, _ = build_course_document_checks(
        [block("参考文献(按正文首次出现顺序编排)只是写作建议，不是正文结束。", 1)]
    )
    assert not checks.section_blocks["references"]
    assert checks.body_word_count


def test_space_separated_abstract_and_keywords_exclude_cover_and_abstract() -> None:
    cover = block("教师评语：很好 得分：95", 1)
    abstract = block("摘要 生成式人工智能的应用与反思。", 2)
    keywords = block("关键词 人工智能；反思", 3)
    body = block("一、引言 本文分析应用。", 4)
    checks, student = build_course_document_checks([cover, abstract, keywords, body])
    assert checks.section_blocks["abstract"] == [abstract.block_id]
    assert checks.section_blocks["keywords"] == [keywords.block_id]
    assert checks.section_blocks["body"] == [body.block_id]
    assert cover.block_id not in {item.block_id for item in student}
    raw = "姓名：作者 得分：95\n教师评语：很好\n\n课程论文题目\n摘要 内容\n" + "课程分析。" * 60
    text, warnings = anonymous_text(raw, name="作者", comment="很好")
    assert text.startswith("课程论文题目\n摘要 内容")
    assert "95" not in text and "很好" not in text
    assert not warnings


@pytest.mark.parametrize("score", ["90", "87"])
def test_detached_teacher_score_after_comment_never_becomes_a_title(score: str) -> None:
    raw = (
        "教师评语：结构完整，\n语言通顺。\n"
        + score
        + "\n人工智能的伦理张力\n——课程问题讨论\n摘要：本文讨论主题。\n"
        + "一、引言\n课程中的个人分析与比较。" * 30
    )
    text, _ = anonymous_text(raw, name="", comment="结构完整，语言通顺。")
    assert text.startswith("人工智能的伦理张力\n——课程问题讨论\n摘要")
    assert score not in text
    assert "语言通顺" not in text


def test_correcting_blind_input_does_not_reopen_the_same_cohort(tmp_path: Path) -> None:
    from paper_reviewer.application.course_benchmark import claim_blind_access

    first, corrected = tmp_path / "original", tmp_path / "corrected"
    first.mkdir()
    corrected.mkdir()
    corpus = {
        "records": [
            {"id": 132, "identity_hash": "same-student", "split": "blind", "input_sha256": "leaked"}
        ]
    }
    claim_blind_access(first, corpus, {"version": "frozen"})
    corpus["records"][0]["input_sha256"] = "cleaned"
    with pytest.raises(ValueError, match="no longer unseen"):
        claim_blind_access(corrected, corpus, {"version": "revised"})


def observation(key: str, dimension: str, code: str, claim: str) -> ReviewFinding:
    b = block("本文案例的效能提高95%，但未列明来源。", 1)
    return ReviewFinding(
        finding_id=key,
        reviewer_id="reviewer",
        dimension_id=dimension,
        severity="minor",
        confidence=0.8,
        claim=claim,
        rationale=claim,
        recommendation="核对原文",
        issue_code=code,
        observation_kind="issue",
        affects_score=True,
        paper_evidence=[
            EvidenceRef(
                evidence_id=b.block_id, kind="paper", block_id=b.block_id, page=1, quote=b.text
            )
        ],
    )


def test_missing_source_aliases_have_one_owner_and_preserve_independent_analysis() -> None:
    rubric = load_rubric(RUBRIC)
    findings = [
        observation(
            "knowledge",
            "course_knowledge_application",
            "argument_support",
            "关键量化数据缺少可追溯来源，影响知识运用。",
        ),
        observation(
            "numbers",
            "citation_format",
            "citation_specific_numbers",
            "关键量化数字未给出可识别的出处。",
        ),
        observation(
            "metadata", "citation_format", "citation_metadata", "正文具体数据缺少出处标注。"
        ),
        observation(
            "reasoning", "argument_evidence", "argument_support", "各路径缺少比较与取舍判断。"
        ),
        observation(
            "concept", "course_knowledge_application", "concept_error", "混淆监督学习与无监督学习。"
        ),
    ]
    result = ReviewerResult(reviewer_id="reviewer", summary="", findings=findings)
    normalized, _ = consolidate_course_reviews(rubric, [result])
    grouped = normalized[0].findings
    assert {f.primary_dimension_id for f in grouped[:3]} == {"citation_format"}
    assert sum(bool(f.affects_score) for f in grouped[:3]) == 1
    assert len({f.duplicate_group for f in grouped[:3]}) == 1
    assert grouped[3].affects_score and grouped[4].affects_score
    assert consolidate_course_reviews(rubric, normalized)[0] == normalized
    # Old frozen configurations retain their recorded issue ownership semantics.
    assert rubric.course_scoring is not None
    rubric.course_scoring.issue_ownership_version = "legacy"
    legacy, _ = consolidate_course_reviews(rubric, [result])
    assert legacy[0].findings[0].primary_dimension_id == "course_knowledge_application"
    assert legacy[0].findings[0].affects_score


def test_uncited_length_alias_cannot_bypass_requirement_validation() -> None:
    result = ReviewerResult(
        reviewer_id="reviewer",
        summary="",
        findings=[observation("length", "task_completion", "length_compliance", "篇幅不达标。")],
    )
    normalized, _ = consolidate_course_reviews(load_rubric(RUBRIC), [result])
    assert not normalized[0].findings[0].affects_score
    assert normalized[0].findings[0].needs_human_check


def test_offline_pdf_media_inventory_detects_image_and_vector_drawing(tmp_path: Path) -> None:
    source = tmp_path / "with-figures.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        bitmap = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 8, 8), False)
        bitmap.clear_with(240)
        page.insert_image(pymupdf.Rect(10, 10, 50, 50), pixmap=bitmap)
        page.draw_rect(pymupdf.Rect(60, 60, 110, 110))
        pdf.save(source)
    notes, count = supplemental_notes(source)
    assert notes == []
    assert count >= 1


def test_saved_sections_are_restored_without_reclassifying_the_old_run() -> None:
    from paper_reviewer.domain.course_assessment import CourseDocumentChecks

    cover = block("教师评语：优秀 得分：95", 1)
    body = block("一、正文 学生自己的分析。", 2)
    # The historical version did not recognize this heading. Its frozen
    # classification must remain authoritative for that already-started run.
    qualified = block("参考文献(按首次出现顺序)", 3)
    checks = CourseDocumentChecks(
        version="course-document-checks-1",
        section_blocks={
            "teacher_review": [cover.block_id],
            "body": [body.block_id, qualified.block_id],
        },
    )
    restored = restore_course_student_blocks([cover, body, qualified], checks)
    assert [b.block_id for b in restored] == [body.block_id, qualified.block_id]
    assert all("参考文献" not in b.section_path for b in restored)
    assert checks.version == "course-document-checks-1"
