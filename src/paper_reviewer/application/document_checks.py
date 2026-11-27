"""Local section boundaries, citation correspondence and reproducible word counts."""

from __future__ import annotations

import re
from collections import Counter

from paper_reviewer.application.reference_checker import extract_references
from paper_reviewer.domain.course_assessment import CourseDocumentChecks
from paper_reviewer.domain.document import (
    ABSTRACT_HEADING_PATTERN,
    KEYWORDS_HEADING_PATTERN,
    REFERENCE_HEADING_PATTERN,
    WORD_INTRO_HEADING_PATTERN,
    WORD_TEACHER_REVIEW_LABEL,
    BlockType,
    DocumentBlock,
    DocumentFormat,
    DocumentInfo,
    normalize_text,
)

_REFERENCES = REFERENCE_HEADING_PATTERN
_BODY = re.compile(
    r"^(?:[一二三四五六七八九十]+[、.]\s*|\d+[.、]\s*)?(?:绪论|引言|前言|introduction)", re.I
)
_CITATIONS = re.compile(r"\[\s*(\d{1,3}(?:\s*(?:[,，、;；]|[-–—])\s*\d{1,3})*)\s*\]")
_TOKENS = re.compile(r"[A-Za-z]+(?:['\u2019-][A-Za-z]+)*|\d+(?:\.\d+)*")


def ordered_blocks(blocks: list[DocumentBlock]) -> list[DocumentBlock]:
    """DB block hashes are identities, not reading-order keys."""
    def position(block: DocumentBlock) -> tuple[int, float, float]:
        if block.paragraph_number is not None:
            return (block.page, block.paragraph_number, 0.0)
        if block.bbox is not None:
            return (block.page, block.bbox[1], block.bbox[0])
        return (block.page, 0.0, 0.0)

    return sorted(blocks, key=position)


def _citation_numbers(text: str) -> set[int]:
    result: set[int] = set()
    for match in _CITATIONS.finditer(text):
        for part in re.split(r"[,，、;；]", match.group(1)):
            values = [int(v) for v in re.findall(r"\d+", part)]
            if len(values) == 2 and re.search(r"[-–—]", part):
                if 0 < values[0] <= values[1] <= 999:
                    result.update(range(values[0], values[1] + 1))
            else:
                result.update(v for v in values if v > 0)
    return result


def restore_course_student_blocks(
    blocks: list[DocumentBlock], checks: CourseDocumentChecks
) -> list[DocumentBlock]:
    """Project saved section IDs without reclassifying a resumed historical run."""
    if any("封面与学生正文边界无法可靠识别" in warning for warning in checks.warnings):
        return []
    allowed = {
        key
        for section, ids in checks.section_blocks.items()
        if section not in {"cover", "teacher_review"}
        for key in ids
    }
    references = set(checks.section_blocks.get("references", []))
    restored = []
    for block in ordered_blocks(blocks):
        if block.block_id not in allowed:
            continue
        updated = block.model_copy(update={"text": normalize_text(block.text)})
        if block.block_id in references:
            lines = (block.raw_text or block.text).strip().splitlines()
            if len(lines) > 1 and _REFERENCES.fullmatch(normalize_text(lines[0])):
                updated.text = normalize_text("\n".join(lines[1:]))
            updated.section_path = ["参考文献"]
            updated.block_type = (
                BlockType.HEADING
                if _REFERENCES.fullmatch(updated.text) or not updated.text
                else BlockType.PARAGRAPH
            )
        restored.append(updated)
    return restored


def build_course_document_checks(
    blocks: list[DocumentBlock],
    document: DocumentInfo | None = None,
) -> tuple[CourseDocumentChecks, list[DocumentBlock]]:
    """Return facts plus student-only blocks; never feed teacher labels to scoring."""
    ordered = ordered_blocks(blocks)
    sections: dict[str, list[str]] = {
        key: []
        for key in (
            "cover",
            "teacher_review",
            "title",
            "abstract",
            "keywords",
            "body",
            "references",
            "appendix",
        )
    }
    word_source = document is not None and document.source_format is not DocumentFormat.PDF
    title_ids = set(document.visible_title_block_ids or []) if document else set()
    title_index = next((i for i, b in enumerate(ordered) if b.block_id in title_ids), None)
    if title_index is None:
        title_index = next(
            (
                i for i, b in enumerate(ordered)
                if ABSTRACT_HEADING_PATTERN.match(b.text)
                or (word_source and WORD_INTRO_HEADING_PATTERN.fullmatch(b.text))
            ),
            None,
        )
    checks = CourseDocumentChecks(version="course-document-checks-2", section_blocks=sections)
    state = "cover" if title_index is not None else "body"
    reference_started = False
    student: list[DocumentBlock] = []
    body_text: list[str] = []
    reference_blocks: list[DocumentBlock] = []
    for i, block in enumerate(ordered):
        text = normalize_text(block.text)
        raw_lines = (block.raw_text or block.text).strip().splitlines()
        first_line = normalize_text(raw_lines[0]) if raw_lines else text
        reference_heading = bool(_REFERENCES.fullmatch(text) or _REFERENCES.fullmatch(first_line))
        if title_index is not None and i < title_index:
            section = (
                "teacher_review" if "教师评语" in text or state == "teacher_review" else "cover"
            )
            state = section
            sections[section].append(block.block_id)
            continue
        if (
            word_source
            and (WORD_TEACHER_REVIEW_LABEL.match(text) or state == "teacher_review")
            and not (i == title_index or ABSTRACT_HEADING_PATTERN.match(text))
        ):
            state = "teacher_review"
            sections[state].append(block.block_id)
            continue
        if block.block_id in title_ids:
            # Some importers use a long combined title/body block. Keep it as
            # body rather than falsely declaring that the whole body is absent.
            state = "body" if len(text) > 120 or "本文" in text else "title"
        elif reference_heading:
            state = "references"
            reference_started = True
        elif re.match(r"^(?:附录|致谢|appendix\b|acknowledg)", text, re.I):
            state = "appendix"
        elif ABSTRACT_HEADING_PATTERN.match(text):
            state = "abstract"
        elif KEYWORDS_HEADING_PATTERN.match(text):
            state = "keywords"
        elif state in {"cover", "teacher_review", "title", "abstract", "keywords"} and (
            _BODY.match(text) or re.match(r"^(?:[一二三四五六七八九十]+[、.]|\d+[.、])", text)
        ):
            state = "body"
        elif state == "keywords" or (word_source and state == "title"):
            state = "body"
        if re.fullmatch(r"\d{1,4}", text) and block.bbox is not None:
            # Standalone page numerals must not become bibliography continuations.
            continue
        sections[state].append(block.block_id)
        updated = block.model_copy(update={"text": text})
        if state == "references":
            if len(raw_lines) > 1 and _REFERENCES.fullmatch(first_line):
                text = normalize_text("\n".join(raw_lines[1:]))
                updated = updated.model_copy(update={"text": text})
            updated = updated.model_copy(
                update={
                    "section_path": ["参考文献"],
                    "block_type": BlockType.HEADING
                    if _REFERENCES.fullmatch(text) or not text
                    else BlockType.PARAGRAPH,
                }
            )
            reference_blocks.append(updated)
        elif state == "body":
            body_text.append(text)
        student.append(updated)
    contains_teacher_review = any(
        WORD_TEACHER_REVIEW_LABEL.match(block.text)
        if word_source
        else re.search(r"教师评语|得分\s*[:：]", block.text)
        for block in ordered
    )
    if title_index is None and contains_teacher_review:
        checks.warnings.append(
            "封面与学生正文边界无法可靠识别，请人工核对；教师批阅内容不得用于评分。"
        )
        # An unlabelled paragraph after a review heading may still be the
        # teacher's comment. With no safe boundary, do not expose any of it.
        student = []
        body_text = []
        sections["body"] = []
    if not sections["body"]:
        checks.warnings.append("正文范围未可靠识别，字数结果暂不确定。")
    else:
        joined = "\n".join(body_text)
        checks.han_count = len(re.findall(r"[\u3400-\u9fff]", joined))
        checks.english_number_count = len(_TOKENS.findall(joined))
        checks.body_word_count = checks.han_count + checks.english_number_count
        checks.body_citation_numbers = sorted(_citation_numbers(joined))
    if not reference_started:
        checks.warnings.append("未识别独立参考文献区段，不能据此认定文献条目缺失。")
    else:
        entries = extract_references(reference_blocks)
        # Count explicit entries even if the external-verification layer deduplicates works.
        markers = [
            int(m) for b in reference_blocks for m in re.findall(r"\[\s*(\d{1,3})\s*\]", b.text)
        ]
        checks.bibliography_count = len(markers) if markers else len(entries)
        checks.bibliography_numbers = sorted(set(markers))
        checks.duplicate_reference_numbers = sorted(
            n for n, count in Counter(markers).items() if count > 1
        )
        checks.missing_reference_numbers = (
            sorted(set(checks.body_citation_numbers) - set(markers)) if markers else []
        )
        checks.uncited_reference_numbers = sorted(set(markers) - set(checks.body_citation_numbers))
    checks.section_blocks = sections
    return checks, student
