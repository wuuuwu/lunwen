"""Local, deterministic Markdown-to-PDF report export."""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from importlib import resources
from pathlib import Path
from typing import Any

import pymupdf
from PySide6.QtCore import QByteArray, QMarginsF, QUrl
from PySide6.QtGui import (
    QFont,
    QFontDatabase,
    QGuiApplication,
    QPageLayout,
    QPageSize,
    QPdfWriter,
    QTextCursor,
    QTextDocument,
    QTextFormat,
)
from PySide6.QtWidgets import QApplication

from paper_reviewer.reporting.renderer import DISCLAIMER_LINES

_FONT_CANDIDATES = (
    "PingFang SC",
    "Hiragino Sans GB",
    "Songti SC",
    "Heiti SC",
    "Noto Sans CJK SC",
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "SimSun",
)
_WINDOWS_FONT_FILES = ("msyh.ttc", "simsun.ttc")
_V2_REPORT_MARKERS = ("## 九项诊断评分", "## 独立专家面板", "## 确定性决策路径")
_A4_WIDTH_POINTS = 595.28
_A4_HEIGHT_POINTS = 841.89
_OWNED_APPLICATION: QApplication | None = None


class ReportPdfExportError(ValueError):
    """Raised when a report cannot be rendered or verified safely."""


class _ResourceBlockingDocument(QTextDocument):
    """A text document that never resolves Markdown image resources."""

    def loadResource(self, resource_type: int, name: QUrl | str) -> Any:
        del resource_type, name
        return QByteArray()


def render_pdf(
    markdown: str,
    destination: Path,
    *,
    title: str,
    author: str = "Paper Reviewer",
) -> None:
    """Render Markdown as a white A4 PDF without resolving external resources."""

    _application = _ensure_gui_application()
    font_family = _preferred_chinese_font()
    stylesheet = (
        resources.files("paper_reviewer.reporting.resources")
        .joinpath("report_print.css")
        .read_text(encoding="utf-8")
    )

    document = _ResourceBlockingDocument()
    document.setDefaultFont(QFont(font_family, 10))
    document.setDefaultStyleSheet(stylesheet)
    features = (
        QTextDocument.MarkdownFeature.MarkdownDialectGitHub
        | QTextDocument.MarkdownFeature.MarkdownNoHTML
    )
    printable_markdown = re.sub(r"[\u2010-\u2015]", "-", markdown)
    document.setMarkdown(printable_markdown, features)
    _start_disclaimer_section_on_new_page(document)

    writer = QPdfWriter(str(destination))
    writer.setResolution(96)
    writer.setPageLayout(
        QPageLayout(
            QPageSize(QPageSize.PageSizeId.A4),
            QPageLayout.Orientation.Portrait,
            QMarginsF(0.0, 0.0, 0.0, 0.0),
            QPageLayout.Unit.Millimeter,
        )
    )
    writer.setTitle(title)
    writer.setCreator("Paper Reviewer report exporter")
    writer.setAuthor(author)

    # An unpaginated QTextDocument uses Qt's native print layout: roughly 2 cm
    # content margins, automatic page breaks, and a current-page footer.
    document.print_(writer)


def _start_disclaimer_section_on_new_page(document: QTextDocument) -> None:
    """Keep the short mandatory disclaimer list away from page boundaries."""

    block = document.begin()
    while block.isValid():
        if block.text().strip() in {"重要说明", "附录：确定性检查与证据"}:
            block_format = block.blockFormat()
            block_format.setPageBreakPolicy(QTextFormat.PageBreakFlag.PageBreak_AlwaysBefore)
            QTextCursor(block).setBlockFormat(block_format)
            return
        block = block.next()


def validate_pdf(path: Path, markdown: str) -> None:
    """Reopen a generated PDF and validate its structure and searchable text."""

    if path.read_bytes()[:5] != b"%PDF-":
        raise ReportPdfExportError("生成文件不是有效的 PDF。")
    try:
        with pymupdf.open(path) as document:  # type: ignore[no-untyped-call]
            if document.page_count < 1:
                raise ReportPdfExportError("生成的 PDF 不包含页面。")
            for page in document:
                width, height = float(page.rect.width), float(page.rect.height)
                if abs(width - _A4_WIDTH_POINTS) > 3 or abs(height - _A4_HEIGHT_POINTS) > 3:
                    raise ReportPdfExportError("生成的 PDF 不是 A4 纵向页面。")
            # Native Qt printing inserts a page counter in the lower-right
            # margin. It must not interrupt a quotation continued on the next
            # page. Keep content numbers, including all score-table cells.
            content_blocks = []
            for index, page in enumerate(document, 1):
                blocks = [block for block in page.get_text("blocks") if block[6] == 0]
                footer_candidates = [
                    number
                    for number, block in enumerate(blocks)
                    if (
                        block[4].strip() == str(index)
                        and block[0] >= page.rect.width * 0.8
                        and block[1] >= page.rect.height * 0.92
                        and block[2] - block[0] < 30
                        and block[3] - block[1] < 20
                    )
                ]
                footer = max(footer_candidates, key=lambda number: blocks[number][1], default=None)
                for number, block in enumerate(blocks):
                    if number != footer:
                        content_blocks.append(block[4])
            extracted = "\n".join(content_blocks)
    except ReportPdfExportError:
        raise
    except Exception as error:
        raise ReportPdfExportError("无法重新打开生成的 PDF。") from error

    # CoreText-backed fonts may expose visually equivalent CJK compatibility
    # characters (for example, ⾃ instead of 自) in the PDF text layer.
    normalized_text = _normalize_pdf_text(extracted)
    if not normalized_text:
        raise ReportPdfExportError("生成的 PDF 不包含可抽取文本。")
    expected_disclaimers = (
        list(DISCLAIMER_LINES)
        if any(marker in markdown for marker in _V2_REPORT_MARKERS)
        else [line for line in DISCLAIMER_LINES if line in markdown]
    )
    missing = [
        line for line in expected_disclaimers if _normalize_pdf_text(line) not in normalized_text
    ]
    if missing:
        raise ReportPdfExportError(f"生成的 PDF 缺少关键免责声明：{missing[0]}")
    # Check content carried by the same Markdown summary, including table cells
    # and the important quoted evidence. Whitespace and compatible CJK glyphs
    # are normalized identically to the document projection.
    required = re.findall(r"^# (.+)$", markdown, re.M)
    required += re.findall(r"\*\*(建议分：[^*]+)\*\*", markdown)
    required += re.findall(r"^题目：(.+)$", markdown, re.M)
    for line in markdown.splitlines():
        if line.startswith("|") and not re.fullmatch(r"[| :\\-]+", line):
            required.extend(
                cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", line.strip("|"))
            )
    required += re.findall(r"^- 第 [^：]+ (?:页|段)：(.+)$", markdown, re.M)
    for value in required:
        value = re.sub(r"[*`]", "", value)
        if (
            value
            and _normalize_pdf_text(re.sub(r"[\u2010-\u2015]", "-", value)) not in normalized_text
        ):
            raise ReportPdfExportError(f"生成的 PDF 缺少关键文本或表格内容：{value[:60]}")


def _normalize_pdf_text(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))


def _ensure_gui_application() -> QGuiApplication:
    global _OWNED_APPLICATION

    instance = QGuiApplication.instance()
    if isinstance(instance, QGuiApplication):
        return instance
    # macOS GUI sessions normally have no DISPLAY variable; forcing the
    # offscreen plugin there would make the packaged app invisible.
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    # Keep the internally created application alive for the process lifetime.
    # Destroying and recreating Qt's application singleton in one process can
    # crash later GUI tests and embedding hosts.
    _OWNED_APPLICATION = QApplication([])
    return _OWNED_APPLICATION


def _preferred_chinese_font() -> str:
    available = set(QFontDatabase.families())
    for family in _FONT_CANDIDATES:
        if family in available:
            return family
    # Qt's offscreen Windows platform plugin does not enumerate the system
    # font collection.  Register the same operating-system fonts explicitly
    # so packaged/self-test and headless verification still exercise the real
    # Chinese typeface without bundling a separate font file.
    if sys.platform == "win32":
        fonts_dir = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts"
        for filename in _WINDOWS_FONT_FILES:
            font_path = fonts_dir / filename
            if not font_path.is_file():
                continue
            font_id = QFontDatabase.addApplicationFont(str(font_path))
            if font_id < 0:
                continue
            registered = set(QFontDatabase.applicationFontFamilies(font_id))
            for family in _FONT_CANDIDATES:
                if family in registered:
                    return family
    raise ReportPdfExportError(
        "未找到可用中文字体（macOS 可使用苹方/冬青黑体/宋体，Windows 可使用微软雅黑/宋体），"
        "已取消 PDF 导出以避免生成乱码。"
    )
