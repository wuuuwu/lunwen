"""Decode course documents into anonymous, unclassified source blocks."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

from paper_reviewer.application.document_checks import ordered_blocks
from paper_reviewer.domain.document import (
    ABSTRACT_HEADING_PATTERN,
    KEYWORDS_HEADING_PATTERN,
    REFERENCE_HEADING_PATTERN,
    WORD_INTRO_HEADING_PATTERN,
    BlockType,
    DocumentBlock,
    DocumentInfo,
)

_SPACE = r"[^\S\r\n]"
_STUDENT_ID = r"(?:学生编号|学生学号|学号)"
_STUDENT_NAME = r"(?:学生姓名|姓名|学生作者)"
_INSTRUCTOR_NAME = r"(?:(?:任课|任教|授课|指导|批阅)(?:教师|老师)|教师姓名)"
_COURSE_FIELD = r"(?:班级|专业|院系|学院|科目|课程名称|课程)"
_GRADE = r"(?:总评成绩|最终成绩|成绩|得分|分数|评分)"
_TEACHER_COMMENT = r"(?:任课教师评语|教师(?:评语|评价|批阅|批注)|评语)"
_ADMIN_FIELD = (
    rf"(?:{_STUDENT_ID}|{_STUDENT_NAME}|{_INSTRUCTOR_NAME}|{_COURSE_FIELD}|{_GRADE}|"
    rf"{_TEACHER_COMMENT}|课程论文题目|论文题目|题目)"
)
_STUDENT_ID_VALUE = rf"[A-Za-z\uff21-\uff3a\uff41-\uff5a]?\d(?:{_SPACE}*\d){{5,20}}"
_VALUE_END = (
    rf"(?={_SPACE}*(?:{_ADMIN_FIELD}{_SPACE}*[:：]|{_STUDENT_ID}{_SPACE}*{_STUDENT_ID_VALUE})"
    r"|[\r\n;；|]|$)"
)
_GRADE_VALUE = r"\d{1,3}(?:[.\uff0e]\d{1,2})?"
_STUDENT_ID_FIELD = re.compile(
    rf"({_STUDENT_ID}{_SPACE}*[:：]?{_SPACE}*)"
    rf"{_STUDENT_ID_VALUE}(?!{_SPACE}*\d)"
)
_STUDENT_NAME_FIELD = re.compile(
    rf"((?<!\w){_STUDENT_NAME}{_SPACE}*[:：]{_SPACE}*)\S[^\r\n;；|:：]*?{_VALUE_END}"
)
_INSTRUCTOR_FIELD = re.compile(
    rf"((?<!\w){_INSTRUCTOR_NAME}{_SPACE}*[:：]{_SPACE}*)\S[^\r\n;；|:：]*?{_VALUE_END}"
)
_COVER_CONTEXT = re.compile(rf"{_STUDENT_NAME}{_SPACE}*[:：]|{_STUDENT_ID}{_SPACE}*[:：\d]")
_COVER_FIELD = re.compile(
    rf"((?<!\w)(?:{_COURSE_FIELD}|作者){_SPACE}*[:：]{_SPACE}*)\S[^\r\n;；|:：]*?{_VALUE_END}"
)
_GRADE_FIELD = re.compile(
    rf"((?<!\w){_GRADE}{_SPACE}*[:：]{_SPACE}*){_GRADE_VALUE}(?![\d.\uff0e%\uff05])"
)
_TEACHER_COMMENT_LINE = re.compile(
    rf"^({_SPACE}*{_TEACHER_COMMENT}{_SPACE}*(?:[:：]{_SPACE}*|(?=\r?$)))[^\r\n]*",
    re.MULTILINE,
)
_TEACHER_COMMENT_INLINE = re.compile(
    rf"((?<!\w){_TEACHER_COMMENT}{_SPACE}*[:：]{_SPACE}*)[^\r\n]+"
)
_ADMIN_BOUNDARY = re.compile(rf"^{_ADMIN_FIELD}{_SPACE}*(?:[:：]|$)")
_SPLIT_ID = re.compile(rf"{_STUDENT_ID}{_SPACE}*[:：]?")
_SPLIT_IDENTITY = re.compile(
    rf"(?:{_STUDENT_NAME}|{_INSTRUCTOR_NAME}|{_COURSE_FIELD}){_SPACE}*[:：]?"
)
_SPLIT_GRADE = re.compile(rf"{_GRADE}{_SPACE}*[:：]?")
_LINE_BREAK = re.compile(r"(\r\n|[\r\n])")
_IDENTITY_PLACEHOLDER = "[已隐藏身份信息]"
_GRADE_PLACEHOLDER = "[已隐藏成绩]"
_COMMENT_PLACEHOLDER = "[已隐藏教师评语]"


@dataclass(frozen=True, slots=True)
class CourseExtractionInput:
    document: DocumentInfo
    blocks: list[DocumentBlock]

    @property
    def source_sha256(self) -> str:
        return self.document.sha256


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _mask_lines(text: str, placeholder: str) -> str:
    return "".join(
        placeholder if part.strip() else part for part in _LINE_BREAK.split(text)
    )


def _heading_label(text: str) -> str:
    # Word conversion can leave a zero-width space after a standalone heading.
    return text.replace("\u200b", "").strip().partition("\n")[0].strip()


def _is_academic_heading(text: str) -> bool:
    label = _heading_label(text)
    return (
        bool(ABSTRACT_HEADING_PATTERN.match(label))
        or bool(KEYWORDS_HEADING_PATTERN.match(label))
        or bool(WORD_INTRO_HEADING_PATTERN.fullmatch(label))
        or bool(REFERENCE_HEADING_PATTERN.fullmatch(label))
    )


def _is_academic_boundary(block: DocumentBlock, text: str, title_ids: set[str]) -> bool:
    return (
        block.block_id in title_ids
        or block.block_type is BlockType.TITLE
        or _is_academic_heading(text)
    )


def _hide_teacher_reviews(
    blocks: list[DocumentBlock], texts: list[str], title_ids: set[str], teacher_comment: str,
) -> None:
    """Bound all comment masking by an explicit label and the original page."""
    target = _compact(teacher_comment)
    for index, (block, text) in enumerate(zip(blocks, texts, strict=True)):
        marker = _TEACHER_COMMENT_LINE.search(text)
        if marker is None or _is_academic_boundary(block, text, title_ids):
            continue
        inline_end = marker.end()
        for line in text[inline_end:].splitlines(keepends=True):
            stripped = line.strip()
            if _ADMIN_BOUNDARY.match(stripped) or _is_academic_heading(stripped):
                break
            inline_end += len(line)
        inline_comment = text[marker.end(1):inline_end]
        texts[index] = (
            text[:marker.end(1)] + _mask_lines(inline_comment, _COMMENT_PLACEHOLDER)
            + text[inline_end:]
        )
        if inline_end < len(text):
            continue
        end = index + 1
        while end < len(blocks) and blocks[end].page == block.page:
            next_text = texts[end].strip()
            if _ADMIN_BOUNDARY.match(next_text) or _is_academic_boundary(
                blocks[end], next_text, title_ids,
            ):
                break
            end += 1
        if end > index + 1 and end < len(blocks) and ABSTRACT_HEADING_PATTERN.match(
            _heading_label(texts[end])
        ):
            # Unstyled Word titles can precede the first explicit student heading.
            last = _compact(texts[end - 1])
            comment = _compact(inline_comment)
            before_last = comment + "".join(_compact(t) for t in texts[index + 1:end - 1])
            confirmed_comment = bool(last and target.startswith(before_last + last))
            if not confirmed_comment:
                end -= 1
        for continuation in range(index + 1, end):
            texts[continuation] = _mask_lines(texts[continuation], _COMMENT_PLACEHOLDER)


def _hide_split_fields(
    blocks: list[DocumentBlock], texts: list[str], title_ids: set[str],
) -> None:
    for index, (block, next_block) in enumerate(pairwise(blocks)):
        if block.page != next_block.page:
            continue
        label, value = texts[index].strip(), texts[index + 1].strip()
        if (
            not value
            or _ADMIN_BOUNDARY.match(value)
            or _is_academic_boundary(next_block, value, title_ids)
        ):
            continue
        placeholder = None
        if _SPLIT_ID.fullmatch(label) and re.fullmatch(_STUDENT_ID_VALUE, value):
            placeholder = _IDENTITY_PLACEHOLDER
        elif _SPLIT_IDENTITY.fullmatch(label) and len(value) <= 40:
            placeholder = _IDENTITY_PLACEHOLDER
        elif _SPLIT_GRADE.fullmatch(label) and re.fullmatch(_GRADE_VALUE, value):
            placeholder = _GRADE_PLACEHOLDER
        if placeholder is not None:
            texts[index + 1] = _mask_lines(texts[index + 1], placeholder)


def _known_identity_patterns(*values: str) -> list[re.Pattern[str]]:
    spellings = set()
    for value in values:
        raw = "".join(value.split())
        if raw:
            normalized = unicodedata.normalize("NFKC", raw)
            wide = "".join(
                chr(ord(char) + 65248) if "!" <= char <= "~" else char
                for char in normalized
            )
            spellings.update((raw, normalized, wide))
    return [
        re.compile(r"[ \t\u00a0\u202f\u3000]*".join(map(re.escape, spelling)))
        for spelling in sorted(spellings, key=lambda value: (-len(value), value))
    ]


def _hide_known_cover_field(text: str, field: str, value: str, placeholder: str) -> str:
    if not value:
        return text
    for pattern in _known_identity_patterns(value):
        text = re.sub(
            rf"((?<!\w){field}{_SPACE}*[:：]{_SPACE}*){pattern.pattern}(?![\w.\uff0e])",
            r"\1" + placeholder,
            text,
        )
    return text


def load_course_extraction_input(
    path: Path, *, student_name: str = "", teacher_comment: str = ""
) -> CourseExtractionInput:
    from paper_reviewer.adapters.documents.paper_parser import PaperParser

    parsed = PaperParser().parse(path)
    return build_course_extraction_input(
        parsed.info, parsed.blocks, student_name=student_name, teacher_comment=teacher_comment,
    )


def build_course_extraction_input(
    document: DocumentInfo,
    blocks: list[DocumentBlock],
    *,
    student_name: str = "",
    student_id: str = "",
    instructor_name: str = "",
    class_name: str = "",
    course_name: str = "",
    teacher_comment: str = "",
    teacher_grade: str | int | float | None = None,
) -> CourseExtractionInput:
    """Keep original locations and line breaks while masking submission data in place."""
    title_ids = set(document.visible_title_block_ids or [])
    document = document.model_copy(
        update={
            "source_path": f"course-paper.{document.source_format.value}",
            "title": None,
            "embedded_title": None,
            "visible_title": None,
            "visible_title_page": None,
            "visible_title_block_ids": None,
        }
    )
    blocks = ordered_blocks(blocks)
    texts = [block.raw_text if block.raw_text is not None else block.text for block in blocks]
    _hide_teacher_reviews(blocks, texts, title_ids, teacher_comment)
    _hide_split_fields(blocks, texts, title_ids)
    identity_patterns = _known_identity_patterns(student_name, student_id, instructor_name)
    masked_blocks = []
    for block, text in zip(blocks, texts, strict=True):
        if _COVER_CONTEXT.search(text):
            text = _COVER_FIELD.sub(r"\1" + _IDENTITY_PLACEHOLDER, text)
        text = _hide_known_cover_field(text, _COURSE_FIELD, class_name, _IDENTITY_PLACEHOLDER)
        text = _hide_known_cover_field(text, _COURSE_FIELD, course_name, _IDENTITY_PLACEHOLDER)
        if teacher_grade is not None:
            text = _hide_known_cover_field(text, _GRADE, str(teacher_grade), _GRADE_PLACEHOLDER)
        text = _STUDENT_NAME_FIELD.sub(r"\1" + _IDENTITY_PLACEHOLDER, text)
        text = _INSTRUCTOR_FIELD.sub(r"\1" + _IDENTITY_PLACEHOLDER, text)
        text = _STUDENT_ID_FIELD.sub(r"\1" + _IDENTITY_PLACEHOLDER, text)
        text = _GRADE_FIELD.sub(r"\1" + _GRADE_PLACEHOLDER, text)
        text = _TEACHER_COMMENT_INLINE.sub(r"\1" + _COMMENT_PLACEHOLDER, text)
        for pattern in identity_patterns:
            text = pattern.sub(_IDENTITY_PLACEHOLDER, text)
        masked_blocks.append(
            block.model_copy(update={"text": text, "raw_text": None, "section_path": []})
        )
    return CourseExtractionInput(document=document, blocks=masked_blocks)
