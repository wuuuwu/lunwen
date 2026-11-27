"""Parser used at the paper-review entry points."""

from pathlib import Path

from paper_reviewer.adapters.documents.pymupdf_parser import (
    PyMuPDFParser,
    UnsupportedDocumentError,
)
from paper_reviewer.adapters.documents.word_parser import parse_word
from paper_reviewer.domain.document import WORD_SUFFIXES
from paper_reviewer.ports.document_parser import ParsedDocument


class PaperParser:
    def parse(self, path: Path) -> ParsedDocument:
        suffix = path.suffix.casefold()
        if suffix == ".pdf":
            return PyMuPDFParser().parse(path)
        if suffix in WORD_SUFFIXES:
            return parse_word(path)
        raise UnsupportedDocumentError("论文仅支持 PDF、DOC 和 DOCX 文件。")
