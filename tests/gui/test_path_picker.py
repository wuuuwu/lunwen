from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest

from paper_reviewer.gui.widgets import DropPathEdit, PathPicker


def _mime_for_urls(urls: list[QUrl]) -> QMimeData:
    mime = QMimeData()
    mime.setUrls(urls)
    return mime


def _drag_enter(edit: DropPathEdit, urls: list[QUrl]) -> bool:
    mime = _mime_for_urls(urls)
    event = QDragEnterEvent(
        QPoint(1, 1),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    edit.dragEnterEvent(event)
    accepted = event.isAccepted()
    del event, mime
    return accepted


def test_suffix_accepts_legacy_string_and_normalizes_sequences(qapp) -> None:
    legacy = DropPathEdit(suffix="PDF")
    assert legacy.suffix == ".pdf"
    assert legacy.suffixes == (".pdf",)

    multi = DropPathEdit(suffix=["PDF", " docx", ".TXT", "pdf"])
    assert multi.suffixes == (".pdf", ".docx", ".txt")
    assert multi.suffix == multi.suffixes


def test_drag_filter_accepts_one_local_file_and_rejects_other_payloads(
    qapp, tmp_path: Path
) -> None:
    edit = DropPathEdit(suffix=["pdf", "docx"])
    supported = tmp_path / "course.PDF"
    supported.write_text("paper", encoding="utf-8")
    unsupported = tmp_path / "course.csv"
    unsupported.write_text("paper", encoding="utf-8")
    directory = tmp_path / "directory.pdf"
    directory.mkdir()

    assert _drag_enter(edit, [QUrl.fromLocalFile(str(supported))])
    assert not _drag_enter(edit, [QUrl.fromLocalFile(str(unsupported))])
    assert not _drag_enter(edit, [QUrl.fromLocalFile(str(directory))])
    assert not _drag_enter(edit, [QUrl("https://example.com/course.pdf")])
    assert not _drag_enter(
        edit,
        [QUrl.fromLocalFile(str(supported)), QUrl.fromLocalFile(str(unsupported))],
    )

    picker = PathPicker(suffix=["pdf", "docx"], placeholder="课程资料")
    changes: list[str] = []
    picker.path_changed.connect(changes.append)
    mime = _mime_for_urls([QUrl.fromLocalFile(str(supported))])
    event = QDropEvent(
        QPointF(1, 1),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    picker.edit.dropEvent(event)
    del event, mime
    assert picker.path() == supported.resolve()
    assert changes == [str(supported.resolve())]


def test_clipboard_file_url_paste_sets_absolute_path_and_emits_change(qapp, tmp_path: Path) -> None:
    edit = DropPathEdit(suffix="txt")
    source = tmp_path / "notes.TXT"
    source.write_text("notes", encoding="utf-8")
    clipboard = qapp.clipboard()
    clipboard.setMimeData(_mime_for_urls([QUrl.fromLocalFile(str(source))]))
    edit.show()
    edit.setFocus()
    changes: list[str] = []
    edit.textChanged.connect(changes.append)

    QTest.keyClick(edit, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)

    assert edit.text() == str(source.resolve())
    assert changes == [str(source.resolve())]
    clipboard.clear()


def test_text_clipboard_paste_uses_native_line_edit_behavior(qapp) -> None:
    edit = DropPathEdit(suffix="txt")
    clipboard = qapp.clipboard()
    clipboard.setText("ordinary text")
    edit.show()
    edit.setFocus()

    QTest.keyClick(edit, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)

    assert edit.text() == "ordinary text"
    clipboard.clear()


def test_clipboard_multiple_local_files_are_rejected(qapp, tmp_path: Path) -> None:
    edit = DropPathEdit(suffix="txt")
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("first", encoding="utf-8")
    second.write_text("second", encoding="utf-8")
    clipboard = qapp.clipboard()
    clipboard.setMimeData(
        _mime_for_urls([QUrl.fromLocalFile(str(first)), QUrl.fromLocalFile(str(second))])
    )
    edit.show()
    edit.setFocus()

    QTest.keyClick(edit, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)

    assert edit.text() == ""
    clipboard.clear()
