from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QApplication, QFileDialog

from paper_reviewer.application.app_state import GuiPreferences
from paper_reviewer.application.models import RubricValidationResult
from paper_reviewer.domain.rubric import RubricProfile
from paper_reviewer.gui.icons import FluentIconService
from paper_reviewer.gui.models import ProviderDisplay
from paper_reviewer.gui.pages.new_review import NewReviewPage
from paper_reviewer.gui.pages.new_review_validation import (
    evaluate_start_state,
    model_choices,
    validate_discipline_profile,
)
from paper_reviewer.gui.resource_paths import bundled_config
from paper_reviewer.gui.theme import FluentThemeManager


class MutableCredentials:
    def __init__(self) -> None:
        self.available = False

    def has(self, _provider: str) -> bool:
        return self.available


class StubReviewService:
    def __init__(self) -> None:
        self.credentials = MutableCredentials()
        self.valid = True
        self.rubric = RubricProfile.model_validate(
            {
                "rubric_id": "undergraduate",
                "version": "1",
                "title": "本科论文评阅",
                "applicable_levels": ["undergraduate"],
                "scoring_enabled": False,
            }
        )

    def validate_rubric(self, _path: Path, *, profile_path: Path) -> RubricValidationResult:
        del profile_path
        return RubricValidationResult(
            valid=self.valid,
            rubric=self.rubric if self.valid else None,
            errors=[] if self.valid else ["Rubric 已被外部修改为无效内容"],
            profile_compatible=self.valid,
        )


class ProviderReviewService(StubReviewService):
    def __init__(self) -> None:
        super().__init__()
        self._keys = {"openai_responses", "custom:" + "a" * 32}

    def list_provider_connections(self, *, include_archived: bool = False) -> list[object]:
        del include_archived
        return [
            SimpleNamespace(
                provider_ref="openai_responses",
                display_name="OpenAI · Responses API",
                protocol="responses",
                base_url="https://api.openai.com/v1",
                default_model="gpt-5-mini",
            ),
            SimpleNamespace(
                provider_ref="custom:" + "a" * 32,
                display_name="校内模型",
                protocol="chat_completions",
                base_url="http://localhost:8000/v1",
                default_model="校内-论文模型",
            ),
        ]

    def provider_has_key(self, provider_ref: str) -> bool:
        return provider_ref in self._keys


def test_new_review_validation_helpers_keep_form_policy_deterministic(tmp_path: Path) -> None:
    profile = tmp_path / "profile.yaml"
    profile.write_text("schema_version: 2\n", encoding="utf-8")

    assert validate_discipline_profile(None) is None
    assert validate_discipline_profile(profile) is None
    assert validate_discipline_profile(tmp_path / "missing.yaml") is not None

    state = evaluate_start_state(
        discipline_name="计算机科学与技术",
        paper=tmp_path / "paper.pdf",
        rubric_valid=True,
        discipline_profile_valid=True,
        model_name="gpt-5-mini",
        provider_ref="openai",
        provider_key_available=True,
        cloud_authorized=True,
        non_classified=True,
        busy=False,
    )
    assert state.configuration_ready is False
    assert state.valid is False

    paper = tmp_path / "paper.pdf"
    paper.write_bytes(b"%PDF-1.4\n")
    state = evaluate_start_state(
        discipline_name="计算机科学与技术",
        paper=paper,
        rubric_valid=True,
        discipline_profile_valid=True,
        model_name="gpt-5-mini",
        provider_ref="openai",
        provider_key_available=True,
        cloud_authorized=True,
        non_classified=True,
        busy=False,
    )
    assert state.configuration_ready is True
    assert state.valid is True


def test_model_choices_prioritize_recent_and_provider_defaults() -> None:
    provider = ProviderDisplay(
        "custom:abc", "校内模型", "chat_completions", default_model="campus-model"
    )
    choices, current = model_choices(
        provider,
        recent_models=["recent-model", "campus-model", "recent-model"],
        default_provider="openai",
        default_model="gpt-5-mini",
        provider_ref="custom:abc",
    )
    assert choices == ["recent-model", "campus-model"]
    assert current == "campus-model"

def test_development_defaults_use_top_level_canonical_configs() -> None:
    project_root = Path(__file__).resolve().parents[2]

    assert bundled_config("unscored_draft.yaml").samefile(
        project_root / "configs/rubrics/unscored_draft.yaml"
    )
    assert bundled_config("three_reviewer.yaml").samefile(
        project_root / "configs/review_profiles/three_reviewer.yaml"
    )


def test_credentials_refresh_start_state_and_start_revalidates_rubric(
    qapp: QApplication,
    qtbot: object,
    tmp_path: Path,
) -> None:
    service = StubReviewService()
    page = NewReviewPage(
        service,  # type: ignore[arg-type]
        GuiPreferences(),
        FluentIconService(FluentThemeManager(qapp)),
    )
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    paper = tmp_path / "paper.pdf"
    paper.write_bytes(b"%PDF-1.4\n")
    page.discipline_name.setText("计算机科学与技术")
    page.cloud_processing_authorized.setChecked(True)
    page.non_classified_confirmation.setChecked(True)
    page.paper_picker.set_path(paper)

    assert not page.start_button.isEnabled()
    service.credentials.available = True
    page.refresh_credentials()
    assert page.start_button.isEnabled()

    started: list[object] = []
    page.start_requested.connect(started.append)
    service.valid = False
    page._start()

    assert started == []
    assert not page.start_button.isEnabled()
    assert "外部修改" in page.message.message_label.text()


def test_integrity_report_is_reserved_without_file_dialog(
    qapp: QApplication,
    qtbot: object,
) -> None:
    page = NewReviewPage(
        StubReviewService(),  # type: ignore[arg-type]
        GuiPreferences(),
        FluentIconService(FluentThemeManager(qapp)),
    )
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    assert "后续版本" in page.integrity_report_button.accessibleName()
    assert "后续版本" in page.integrity_report_button.toolTip()
    assert not hasattr(page, "integrity_report_path")

    page.integrity_report_button.click()

    assert "功能已预留" in page.message.message_label.text()


def test_review_request_contains_policy_context_and_no_report_path(
    qapp: QApplication,
    qtbot: object,
    tmp_path: Path,
) -> None:
    service = StubReviewService()
    service.credentials.available = True
    page = NewReviewPage(
        service,  # type: ignore[arg-type]
        GuiPreferences(),
        FluentIconService(FluentThemeManager(qapp)),
    )
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    paper = tmp_path / "paper.pdf"
    paper.write_bytes(b"%PDF-1.4\n")
    page.discipline_name.setText("计算机科学与技术")
    page.paper_picker.set_path(paper)
    page.cloud_processing_authorized.setChecked(True)
    page.non_classified_confirmation.setChecked(True)

    requests: list[object] = []
    page.start_requested.connect(requests.append)
    page._start()

    assert len(requests) == 1
    request = requests[0]
    assert request.discipline_name == "计算机科学与技术"
    assert request.discipline_profile is None
    assert request.cloud_processing_authorized is True
    assert request.contains_classified_material is False
    assert not hasattr(request, "integrity_report")


def test_provider_selector_is_protocol_aware_and_uses_provider_specific_models(
    qapp: QApplication,
    qtbot: object,
) -> None:
    service = ProviderReviewService()
    page = NewReviewPage(
        service,  # type: ignore[arg-type]
        GuiPreferences(default_provider="openai_responses"),
        FluentIconService(FluentThemeManager(qapp)),
    )
    qtbot.addWidget(page)  # type: ignore[attr-defined]

    refs = [page.provider.itemData(index) for index in range(page.provider.count())]
    assert refs[:3] == ["openai", "openai_responses", "deepseek"]
    assert "custom:" + "a" * 32 in refs
    assert page.provider.currentData() == "openai_responses"
    assert page.model.currentText() == "gpt-5-mini"
    assert "Responses API" in page.provider.currentText()

    custom_index = page.provider.findData("custom:" + "a" * 32)
    page.provider.setCurrentIndex(custom_index)
    assert page.model.currentText() == "校内-论文模型"
    assert "localhost" in page.provider.toolTip() or "localhost" in page.provider_info.toolTip()
    assert "aaaaaaaa" not in page.provider_info.text()


@pytest.mark.parametrize("suffix", [".DOC", ".DOCX"])
def test_new_review_selects_and_accepts_word_drop(
    qapp: QApplication, qtbot: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    service = StubReviewService()
    service.credentials.available = True
    page = NewReviewPage(
        service,  # type: ignore[arg-type]
        GuiPreferences(),
        FluentIconService(FluentThemeManager(qapp)),
    )
    qtbot.addWidget(page)  # type: ignore[attr-defined]
    page.discipline_name.setText("计算机科学与技术")
    page.cloud_processing_authorized.setChecked(True)
    page.non_classified_confirmation.setChecked(True)
    paper = tmp_path / f"中文论文{suffix}"
    paper.touch()

    def file_dialog(*args: object) -> tuple[str, str]:
        assert "*.doc *.docx" in str(args[3])
        return str(paper), ""

    monkeypatch.setattr(QFileDialog, "getOpenFileName", file_dialog)
    page.paper_picker.button.click()
    assert page.paper_picker.path() == paper
    assert page.start_button.isEnabled()
    page.paper_picker.edit.clear()

    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(paper))])
    action = Qt.DropAction.CopyAction
    button = Qt.MouseButton.LeftButton
    modifier = Qt.KeyboardModifier.NoModifier
    drag = QDragEnterEvent(QPoint(), action, mime, button, modifier)
    drop = QDropEvent(QPointF(), action, mime, button, modifier)
    page.paper_picker.edit.dragEnterEvent(drag)
    page.paper_picker.edit.dropEvent(drop)
    assert drag.isAccepted() and drop.isAccepted()
    assert page.paper_picker.path() == paper
    assert page.start_button.isEnabled()
