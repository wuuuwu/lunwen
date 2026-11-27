"""Verified source projection for the five-paper structure trial."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Literal

from paper_reviewer.application.document_checks import _TOKENS, _citation_numbers, ordered_blocks
from paper_reviewer.application.reference_checker import extract_references
from paper_reviewer.domain.course_assessment import CourseDocumentChecks
from paper_reviewer.domain.document import (
    ABSTRACT_HEADING_PATTERN,
    KEYWORDS_HEADING_PATTERN,
    REFERENCE_HEADING_PATTERN,
    WORD_INTRO_HEADING_PATTERN,
    BlockType,
    DocumentBlock,
    DocumentFormat,
    DocumentInfo,
    normalize_text,
)

COURSE_STRUCTURE_SECTIONS = (
    "title",
    "abstract",
    "keywords",
    "body",
    "toc",
    "references",
    "appendix",
    "unclassified",
)
BibliographyStatus = Literal["identified", "confirmed_missing", "uncertain"]

_SECTION_NAMES = {
    "title": "题目",
    "abstract": "摘要",
    "keywords": "关键词",
    "toc": "目录",
    "references": "参考文献",
    "appendix": "附录及其他后置内容",
}
_COURSE_DIMENSIONS = (
    "task_completion",
    "course_knowledge_application",
    "argument_evidence",
    "structure_logic",
    "writing_expression",
    "citation_format",
)
_TEACHER_LABEL = re.compile(
    r"^\s*(?:教师(?:评语|评价|批阅)|任课教师评语|评语|得分|评分|成绩)\s*(?:[:：]|$)"
)
_COVER_LABEL = re.compile(
    r"^(?:论文考核形式样本|任课教师|考核方法|课程试题|学生姓名|姓名|作者|学号|班级)"
    r"\s*[:：]"
)
_STUDENT_ID_LABEL = re.compile(r"(?:学生)?(?:学号|编号)\s*[:：]\s*([0-9\s]{8,22})")
_TOC_HEADING = re.compile(r"^(?:目\s*录|contents|table of contents)\s*[:：]?$", re.I)
_TOC_PAGE = re.compile(r"^(?:\d{1,3}|[IVXLCDM]{1,8})$", re.I)
_TOC_REFERENCE = re.compile(r"^(?:参考文献|参考书目|references)\s*\d{1,3}$", re.I)
_TOC_ITEMS = re.compile(
    r"^(?:(?:[一二三四五六七八九十]+|\d+)[、.]|[（(][一二三四五六七八九十\d]+[）)]|"
    r"摘\s*要|参考文献|参考书目|Abstract)"
)
_NUMBERED_REFERENCE = re.compile(r"^(?:\[\s*(\d{1,3})\s*\]|(\d{1,3})[.、]\s+)(?=\s*\S)")
_BIBLIOGRAPHIC_MARKER = re.compile(
    r"(?<!\d)(?:18|19|20|21)\d{2}(?!\d)|\[[A-Z]{1,3}(?:/[A-Z]{1,3})?\]|"
    r"https?://|doi\s*[:：]|出版社",
    re.I,
)
_NUMBERED_SECTION = re.compile(r"^(?:[一二三四五六七八九十]+[、.]|\d+(?:\.\d+)*[、.])\s*\S")
_APPENDIX = re.compile(r"^(?:附录|致谢|appendix\b|acknowledg)", re.I)


@dataclass(frozen=True, slots=True)
class PreparedCourseStructure:
    document: DocumentInfo
    blocks: list[DocumentBlock]
    sections: dict[str, list[str]]
    source_sha256: str
    warnings: list[str]
    extraction_issues: dict[str, list[str]]
    bibliography_status: BibliographyStatus
    reference_heading_ids: set[str] = field(default_factory=set)


def _source_text(block: DocumentBlock) -> str:
    return block.raw_text if block.raw_text is not None else block.text


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", normalize_text(text))


def _teacher_comment_indexes(labels: list[str], teacher_comment: str) -> set[int]:
    # Match across block boundaries, since a single teacher review can wrap.
    comment = _compact(teacher_comment)
    if len(comment) < 8:
        return set()
    block_text = [_compact(label) for label in labels]
    joined = "".join(block_text)
    begin = joined.find(comment)
    if begin < 0:
        return set()
    finish = begin + len(comment)
    offset = 0
    indexes = set()
    for index, value in enumerate(block_text):
        if value and offset < finish and offset + len(value) > begin:
            indexes.add(index)
        offset += len(value)
    return indexes


def _teacher_marker(block: DocumentBlock) -> bool:
    return any(_TEACHER_LABEL.match(line) for line in _source_text(block).splitlines())


def _real_abstract(text: str) -> bool:
    match = ABSTRACT_HEADING_PATTERN.match(text)
    return bool(match and not _TOC_PAGE.fullmatch(text[match.end() :].strip()))


def _title_like(text: str) -> bool:
    return bool(
        3 <= len(text) <= 120
        and not re.search(r"[。；;]$", text)
        and not _COVER_LABEL.match(text)
        and not _TEACHER_LABEL.match(text)
        and not _TOC_PAGE.fullmatch(text)
        and not _TOC_HEADING.fullmatch(text)
        and not _NUMBERED_REFERENCE.match(text)
    )


def _student_boundary(
    blocks: list[DocumentBlock], labels: list[str], info: DocumentInfo, teacher: set[int]
) -> tuple[int, int | None] | None:
    teacher_markers = {index for index, block in enumerate(blocks) if _teacher_marker(block)}
    abstract = next((i for i, text in enumerate(labels) if _real_abstract(text)), None)
    if abstract is not None and abstract not in teacher and abstract not in teacher_markers:
        preceding = abstract - 1
        has_toc = any(_TOC_HEADING.fullmatch(s) for s in labels[:abstract])
        # A bare abstract heading inside a TOC is not an authorization to pass
        # the adjacent front matter to a model. It needs real following prose.
        if has_toc and re.fullmatch(r"(?:摘\s*要|abstract)\s*[:：]?", labels[abstract], re.I):
            following = labels[abstract + 1 : abstract + 2]
            if not following or len(following[0]) < 40 or _TOC_ITEMS.match(following[0]):
                return None
        preceding_teacher_marker = any(i < abstract for i in teacher_markers)
        if (
            preceding >= 0
            and preceding not in teacher | teacher_markers
            and (not preceding_teacher_marker or teacher or has_toc)
            and _title_like(labels[preceding])
        ):
            return preceding, preceding
        return abstract, None

    title_ids = set(info.visible_title_block_ids or ())
    index = next((i for i, block in enumerate(blocks) if block.block_id in title_ids), None)
    if index is None or index in teacher | teacher_markers or not _title_like(labels[index]):
        return None
    if any(marker < index for marker in teacher_markers) and not any(i < index for i in teacher):
        # A title heuristic cannot resolve the end of a written review.
        return None
    if any(_COVER_LABEL.match(label) for label in labels[index : index + 2]):
        return None
    if not any(
        WORD_INTRO_HEADING_PATTERN.fullmatch(label) for label in labels[index + 1 : index + 5]
    ):
        return None
    return index, index


def _reference_number(text: str) -> int | None:
    match = _NUMBERED_REFERENCE.match(text)
    return int(match.group(1) or match.group(2)) if match else None


def _looks_like_reference(text: str) -> bool:
    return len(text) >= 12 and bool(_BIBLIOGRAPHIC_MARKER.search(text))


def _front_references(labels: list[str], toc: int | None, stop: int) -> set[int]:
    if toc is None:
        return set()
    for heading in range(toc + 1, stop):
        if not _TOC_REFERENCE.fullmatch(labels[heading]):
            continue
        found = []
        for index in range(heading + 1, stop):
            text = labels[index]
            if _reference_number(text) != len(found) + 1 or not _looks_like_reference(text):
                break
            found.append(index)
        if len(found) >= 2:
            return set(found)
    return set()


def _aligned_heading(blocks: list[DocumentBlock]) -> bool:
    if all(b.paragraph_number is not None for b in blocks):
        first = blocks[0].paragraph_number
        return first is not None and [b.paragraph_number for b in blocks] == list(
            range(first, first + len(blocks))
        )
    if len({block.page for block in blocks}) != 1 or any(b.bbox is None for b in blocks):
        return False
    boxes = [b.bbox for b in blocks if b.bbox is not None]
    for left, right in pairwise(boxes):
        pitch = max(left[2] - left[0], left[3] - left[1], right[3] - right[1], 1)
        horizontal = (
            abs(left[1] - right[1]) <= pitch / 2 and left[0] <= right[0] <= left[2] + 2 * pitch
        )
        vertical = (
            abs(left[0] - right[0]) <= pitch / 2 and left[1] <= right[1] <= left[3] + 2 * pitch
        )
        if not (horizontal or vertical):
            return False
    return True


def _reference_heading(text: str) -> bool:
    return bool(
        REFERENCE_HEADING_PATTERN.fullmatch(text)
        or _compact(text).rstrip(":：.") in {"参考文献", "参考书目", "引用文献"}
    )


def _reference_headings(
    blocks: list[DocumentBlock], labels: list[str], start: int, stop: int
) -> dict[int, int]:
    headings: dict[int, int] = {}
    index = start
    while index < stop:
        raw = _source_text(blocks[index]).lstrip().splitlines()
        if _reference_heading(labels[index]) or (
            raw and _reference_heading(normalize_text(raw[0]))
        ):
            headings[index] = index + 1
        else:
            # A split heading is accepted only in source order, with native
            # positions and a matching neighbouring bibliography entry.
            for end in range(index + 2, min(index + 4, stop - 1) + 1):
                if (
                    "".join(labels[index:end]) in {"参考文献", "参考书目", "引用文献"}
                    and _reference_number(labels[end]) is not None
                    and _looks_like_reference(labels[end])
                    and _aligned_heading(blocks[index:end])
                ):
                    headings[index] = end
                    break
        index = headings.get(index, index + 1)
    return headings


def _source_looks_incomplete(
    blocks: list[DocumentBlock], labels: list[str], info: DocumentInfo
) -> bool:
    if not labels or any("\ufffd" in label for label in labels):
        return True
    if len(labels) >= 20 and sum(len(label) == 1 for label in labels) * 2 > len(labels):
        return True
    if info.source_format is DocumentFormat.PDF:
        by_page: Counter[int] = Counter()
        for block, label in zip(blocks, labels, strict=True):
            by_page[block.page] += len(label)
        # A clear multi-page cover can be short, but a barely readable page
        # after the cover may hide part of the evidence.
        if len(by_page) != info.page_count or any(
            by_page[page] < 20 for page in range(2, info.page_count + 1)
        ):
            return True
    return False


def _student_blocks(
    ordered: list[DocumentBlock],
    labels: list[str],
    roles: dict[int, str],
    student_name: str,
    student_ids: set[str],
) -> tuple[list[DocumentBlock], dict[str, list[str]]]:
    sections = {role: [] for role in COURSE_STRUCTURE_SECTIONS}
    blocks = []
    names = [name for name in {student_name.strip(), normalize_text(student_name)} if name]
    identity_patterns = [re.compile(r"\s*".join(map(re.escape, name))) for name in names]
    identity_patterns.extend(
        re.compile(
            r"(?<!\d)"
            + r"\s*".join(f"[{digit}{chr(ord(digit) + 65248)}]" for digit in student_id)
            + r"(?!\d)"
        )
        for student_id in student_ids
    )
    for index, block in enumerate(ordered):
        role = roles.get(index)
        if role is None or not labels[index] or _COVER_LABEL.match(labels[index]):
            continue
        text = _source_text(block)
        for pattern in identity_patterns:
            text = pattern.sub("[已隐藏身份信息]", text)
        updated = block.model_copy(
            update={
                "text": text,
                "raw_text": None,
                "section_path": [_SECTION_NAMES[role]] if role in _SECTION_NAMES else [],
            }
        )
        blocks.append(updated)
        sections[role].append(updated.block_id)
    return blocks, sections


def prepare_course_structure(
    path: Path, *, student_name: str, teacher_comment: str = ""
) -> PreparedCourseStructure:
    from paper_reviewer.adapters.documents.paper_parser import PaperParser

    parsed = PaperParser().parse(path)
    document = parsed.info.model_copy(
        update={
            "source_path": f"course-paper.{parsed.info.source_format.value}",
            "title": "课程论文",
            "embedded_title": None,
            "visible_title": None,
            "visible_title_page": None,
            "visible_title_block_ids": None,
        }
    )
    ordered = ordered_blocks(parsed.blocks)
    labels = [normalize_text(_source_text(block)) for block in ordered]
    teacher = _teacher_comment_indexes(labels, teacher_comment)
    boundary = _student_boundary(ordered, labels, parsed.info, teacher)
    if boundary is None:
        reason = "封面与学生正文边界无法可靠识别，请核对原稿开头。"
        return PreparedCourseStructure(
            document,
            [],
            {role: [] for role in COURSE_STRUCTURE_SECTIONS},
            document.sha256,
            [reason],
            {dimension: [reason] for dimension in _COURSE_DIMENSIONS},
            "uncertain",
        )
    start, title = boundary
    stop = next(
        (i for i in range(start, len(ordered)) if i in teacher or _teacher_marker(ordered[i])),
        len(ordered),
    )
    toc = next((i for i in range(start) if _TOC_HEADING.fullmatch(labels[i])), None)
    front_refs = _front_references(labels, toc, start)
    roles: dict[int, str] = {}
    if toc is not None:
        roles.update(
            (i, "toc")
            for i in range(toc, start)
            if i not in teacher
            and not _teacher_marker(ordered[i])
            and (i == toc or _TOC_ITEMS.match(labels[i]))
        )
    roles.update((i, "references") for i in front_refs if i not in teacher)
    headings = _reference_headings(ordered, labels, start, stop)
    heading_indexes = {i for first, end in headings.items() for i in range(first, end)}
    role = "unclassified"
    for index in range(start, stop):
        text = labels[index]
        block = ordered[index]
        if _TOC_PAGE.fullmatch(text) and (block.bbox is not None or text.isdigit()):
            continue
        if index == title:
            role = "title"
        elif index in heading_indexes:
            role = "references"
        elif _APPENDIX.match(text):
            role = "appendix"
        elif _real_abstract(text) and role in {"title", "unclassified", "abstract"}:
            role = "abstract"
        elif KEYWORDS_HEADING_PATTERN.match(text) and role in {"title", "abstract", "unclassified"}:
            role = "keywords"
        elif role in {"title", "keywords"} or (
            role in {"unclassified", "abstract"}
            and (WORD_INTRO_HEADING_PATTERN.fullmatch(text) or _NUMBERED_SECTION.match(text))
        ):
            role = "body"
        roles[index] = role

    student_ids = {
        value
        for label in labels[:start]
        for match in _STUDENT_ID_LABEL.finditer(label)
        if 8 <= len(value := re.sub(r"\s+", "", match.group(1))) <= 16
    }
    blocks, sections = _student_blocks(ordered, labels, roles, student_name, student_ids)
    warnings: list[str] = []
    issues: dict[str, list[str]] = {}
    incomplete = _source_looks_incomplete(ordered, labels, parsed.info)
    inline_review_cut = stop < len(ordered) and bool(
        (first := _source_text(ordered[stop]).lstrip().splitlines())
        and not _TEACHER_LABEL.match(first[0])
    )
    readable = bool(sections["body"]) and not incomplete and not inline_review_cut
    if not readable:
        reason = "原文部分区段读取不确定，请核对正文末尾及可能遗漏的原页。"
        warnings.append(reason)
        issues.update((key, [reason]) for key in ("task_completion", "structure_logic"))
    has_references = bool(sections["references"])
    # An unlabeled reference-like block after the article may be a missed
    # bibliography. Its presence cannot support a finding of no references.
    unknown_references = any(
        index not in heading_indexes
        and roles.get(index) == "body"
        and _reference_number(labels[index]) is not None
        and _looks_like_reference(labels[index])
        for index in range(start, stop)
    )
    if not readable or unknown_references:
        bibliography_status: BibliographyStatus = "uncertain"
        reason = "参考文献区段读取不确定，请核对原稿文献相关页或段落。"
        warnings.append(reason)
        issues["citation_format"] = [reason]
    else:
        bibliography_status = "identified" if has_references else "confirmed_missing"
    return PreparedCourseStructure(
        document,
        blocks,
        sections,
        document.sha256,
        warnings,
        issues,
        bibliography_status,
        {ordered[index].block_id for index in heading_indexes},
    )


def build_structured_course_checks(
    prepared: PreparedCourseStructure,
    sections: dict[str, list[str]],
    *,
    extracted_reference_numbers: list[int | None] | None = None,
) -> tuple[CourseDocumentChecks, list[DocumentBlock]]:
    roles = {block_id: role for role, ids in sections.items() for block_id in ids}
    facts = CourseDocumentChecks(
        version="course-document-checks-3-structured",
        section_blocks=sections,
        bibliography_status=prepared.bibliography_status,
        extraction_issues=prepared.extraction_issues,
        warnings=prepared.warnings,
    )
    student = []
    body = []
    references = []
    counts: Counter[int] = Counter()
    for block in prepared.blocks:
        role = roles[block.block_id]
        updated = block.model_copy(
            update={
                "section_path": [_SECTION_NAMES[role]] if role in _SECTION_NAMES else [],
            }
        )
        student.append(updated)
        if role == "body":
            body.append(normalize_text(block.text))
        elif role == "references" and extracted_reference_numbers is None:
            text = block.text
            if block.block_id in prepared.reference_heading_ids:
                lines = text.strip().splitlines()
                if len(lines) < 2 or not _reference_heading(normalize_text(lines[0])):
                    continue
                text = "\n".join(lines[1:])
            normalized = normalize_text(text)
            if not normalized:
                continue
            counts.update(
                number
                for line in text.splitlines()
                if (number := _reference_number(normalize_text(line))) is not None
            )
            references.append(
                updated.model_copy(
                    update={
                        "text": normalized,
                        "block_type": BlockType.PARAGRAPH,
                    }
                )
            )
    if body:
        joined = "\n".join(body)
        facts.han_count = len(re.findall(r"[\u3400-\u9fff]", joined))
        facts.english_number_count = len(_TOKENS.findall(joined))
        facts.body_word_count = facts.han_count + facts.english_number_count
        facts.body_citation_numbers = sorted(_citation_numbers(joined))
    if facts.bibliography_status == "identified":
        if extracted_reference_numbers is None:
            facts.bibliography_count = (
                sum(counts.values()) if counts else len(extract_references(references))
            )
        else:
            facts.bibliography_count = len(extracted_reference_numbers)
            counts.update(number for number in extracted_reference_numbers if number is not None)
        facts.bibliography_numbers = sorted(counts)
        facts.duplicate_reference_numbers = sorted(n for n, count in counts.items() if count > 1)
        cited = set(facts.body_citation_numbers)
        if counts:
            facts.missing_reference_numbers = sorted(cited - counts.keys())
        facts.uncited_reference_numbers = sorted(counts.keys() - cited)
    return facts, student
