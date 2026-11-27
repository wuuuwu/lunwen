from pathlib import Path

import pymupdf
import pytest

from paper_reviewer.reporting.exporter import ReportPdfExportError, validate_pdf


@pytest.mark.parametrize("include_continuation", [True, False])
def test_page_counter_does_not_hide_or_invent_a_continued_quote(
    tmp_path: Path, include_continuation: bool
) -> None:
    path = tmp_path / "paginated.pdf"
    quote = "[14] Vaswani A. Attention is all you need[C]//Advances in neural"
    markdown = "# Evidence report\n\n- 第 9 页：" + quote
    with pymupdf.open() as document:
        first = document.new_page()
        first.insert_text((72, 50), "Evidence report")
        first.insert_text((72, 100), quote.removesuffix(" neural"))
        first.insert_text((526.5, 795), "1", fontsize=10)
        second = document.new_page()
        if include_continuation:
            second.insert_text((72, 72), "neural")
        second.insert_text((526.5, 795), "2", fontsize=10)
        document.save(path)
    if include_continuation:
        validate_pdf(path, markdown)
    else:
        with pytest.raises(ReportPdfExportError, match="缺少关键文本"):
            validate_pdf(path, markdown)


def test_body_number_near_footer_is_retained(tmp_path: Path) -> None:
    path = tmp_path / "body-number.pdf"
    with pymupdf.open() as document:
        first = document.new_page()
        first.insert_text((72, 50), "Evidence report")
        first.insert_text((526.5, 795), "1", fontsize=10)
        second = document.new_page()
        second.insert_text((72, 750), "Count:")
        second.insert_text((510, 786), "2", fontsize=10)
        second.insert_text((526.5, 795), "2", fontsize=10)
        document.save(path)
    validate_pdf(path, "# Evidence report\n\n- 第 1 页：Count:2")
