from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar

import pymupdf
import pytest
from docx import Document

from paper_reviewer.adapters.documents.paper_parser import PaperParser
from paper_reviewer.adapters.persistence.database import (
    create_engine,
    create_session_factory,
    initialize_database,
)
from paper_reviewer.adapters.persistence.repositories import (
    DocumentRepository,
    EvidenceRepository,
    ReviewRepository,
    RunRepository,
)
from paper_reviewer.agents.loop import FINAL_OUTPUT_TOOL_NAME
from paper_reviewer.application.artifacts import RunArtifactStore
from paper_reviewer.application.course_extraction import EXTRACT_TOOL
from paper_reviewer.application.models import ReportExportFormat
from paper_reviewer.application.orchestrator import ReviewOrchestrator, SanitizedReviewError
from paper_reviewer.application.pipeline import PipelineContext
from paper_reviewer.application.service import (
    ReviewApplicationService,
    _prepare_batch_metadata_recheck_item,
)
from paper_reviewer.cli import _orchestrator
from paper_reviewer.config import Settings, load_review_profile, load_rubric
from paper_reviewer.domain.batch import BatchItem, BatchItemStatus, BatchSourceSnapshot
from paper_reviewer.domain.document import DocumentBlock, DocumentInfo
from paper_reviewer.domain.run import RunStatus
from paper_reviewer.domain.submission import (
    SubmissionFieldEvidence,
    SubmissionMetadata,
    SubmissionMetadataSource,
)
from paper_reviewer.ports.document_parser import ParsedDocument
from paper_reviewer.ports.model import ModelRequest, ModelResponse, ToolCall

PROJECT_ROOT = Path(__file__).resolve().parents[2]
COURSE_RUBRIC = PROJECT_ROOT / "configs" / "rubrics" / "course_paper_v1.yaml"
AI_INTRO_RUBRIC = PROJECT_ROOT / "configs" / "rubrics" / "ai_intro_course_v1.yaml"
COURSE_PROFILE = PROJECT_ROOT / "configs" / "review_profiles" / "course_paper_reviewers_v1.yaml"
FULLWIDTH_STUDENT_ID = "\uff12\uff10\uff12\uff16\uff10\uff10\uff10\uff11"
BODY_QUOTE = "本文围绕课程要求分析公共治理案例"
TASK_FINDING_ID = "course-requirements-reviewer:missing-case-analysis"
TASK_FINDING_CLAIM = "正文提出公共治理案例，但未展开案例分析。"
TASK_FINDING_IMPACT = "正文只交代分析方向，未展示分析过程，任务展开程度有限。"
TASK_UPPER_BAND_GAP = "正文有明确主线，但还缺少对案例与课程概念的系统整合。"
TASK_SCORE_EXPLANATION = "论文完成了主题说明和选题界定，案例展开程度符合本档。"
CITATION_REPAIR_ERROR = "Fixture model request failed with SECRET_CITATION_REPAIR"
HUMAN_CHECK_CLAIM = "案例材料是否引用了课程讲义，需人工核验。"
MISPLACED_SCORE_FIELDS = '原文序号：["999"]。问题 1 的影响：选题与课程无关。'
FIXED_ISSUE_SCENARIOS = {
    "missing_finding_id", "wrong_finding_id", "missing_issue_impacts", "misplaced_score_fields",
}
CURRENT_ANCHOR_SCENARIOS = {"anchored_relaxed", "anchored_missing_evidence"}


class CourseFixtureParser:
    """A parser fixture with a removable identity cover and anonymous content."""

    def __init__(self, *, extra_body: bool = False) -> None:
        self.cover = DocumentBlock.create(
            document_id="course-document",
            page=1,
            text="姓名：张三 学号：20260001 专业：历史学 题目：课程论文中的公共治理分析",
        )
        self.body = DocumentBlock.create(
            document_id="course-document",
            page=2,
            text=(
                "本文围绕课程要求分析公共治理案例，说明核心概念与分析方法，"
                "并依据正文证据形成结论。"
                f"封面登记学号{FULLWIDTH_STUDENT_ID}不得影响匿名评分。"
            ),
        )
        self.additional_body = (
            DocumentBlock.create(
                document_id="course-document",
                page=2,
                bbox=(10, 40, 200, 65),
                text="案例分析之后，本文回顾问题及方法的适用范围，并总结主要结果。",
            )
            if extra_body else None
        )
        self.references = DocumentBlock.create(
            document_id="course-document",
            page=3,
            text="[1] 张安. 公共治理理论. 2025.\n[2] 周宁. 社区治理案例. 2024.",
        )
        self.late_cover = DocumentBlock.create(
            document_id="course-document",
            page=4,
            text="姓名：李四 学号：20269999 专业：经济学",
        )

    def parse(self, path: Path) -> ParsedDocument:
        blocks = [self.cover, self.body]
        if self.additional_body is not None:
            blocks.append(self.additional_body)
        blocks.extend((self.references, self.late_cover))
        return ParsedDocument(
            info=DocumentInfo(
                document_id="course-document",
                source_path=str(path),
                sha256="a" * 64,
                title="张三_20260001_历史学_课程论文中的公共治理分析",
                embedded_title="示例学院",
                visible_title="课程论文中的公共治理分析",
                visible_title_page=2,
                visible_title_block_ids=[self.body.block_id],
                page_count=4,
            ),
            blocks=blocks,
        )


class BlindCourseModel:
    """Respond with known source roles and controlled course-review scores."""

    reviewer_dimensions: ClassVar[dict[str, tuple[str, ...]]] = {
        "course-requirements-reviewer": (
            "task_completion",
            "course_knowledge_application",
        ),
        "argumentation-reviewer": ("argument_evidence", "structure_logic"),
        "writing-norms-reviewer": ("writing_expression", "citation_format"),
    }

    def __init__(self, cover_block_id: str, *, extraction_succeeds: bool = True) -> None:
        self.cover_block_id = cover_block_id
        self.extraction_succeeds = extraction_succeeds
        self.requests: list[ModelRequest] = []

    @staticmethod
    def extraction_arguments(request: ModelRequest) -> dict[str, object]:
        payload = json.loads(request.messages[1].content or "{}")
        ids = [block["id"] for block in payload["source_blocks"]]
        sections: dict[str, list[int]] = {
            key: []
            for key in (
                "cover", "teacher_review", "title", "abstract", "keywords", "toc", "body",
                "references", "appendix", "unclassified",
            )
        }
        entries = []
        if payload["source_format"] == "docx":
            assert ids == list(range(1, 10))
            sections.update(cover=[1], teacher_review=[2, 3, 4, 8, 9], title=[5], body=[6, 7])
        else:
            assert ids in ([1, 2, 3, 4], [1, 2, 3, 4, 5])
            reference_id = ids[-2]
            sections.update(cover=[1, ids[-1]], body=ids[1:-2], references=[reference_id])
            entries = [
                {
                    "number": number,
                    "block_ids": [reference_id],
                    "line_ranges": [
                        {"source_id": reference_id, "start_line": number, "end_line": number},
                    ],
                }
                for number in (1, 2)
            ]
        (first_body, *_) = sections["body"]
        return {
            "sections": sections,
            "dimension_candidates": {
                "task_completion": [first_body],
                "course_knowledge_application": [first_body],
                "argument_evidence": [first_body],
                "structure_logic": [first_body],
                "writing_expression": [first_body],
                "citation_format": [first_body, *sections["references"]],
            },
            "bibliography_status": "identified" if entries else "confirmed_missing",
            "reference_heading_blocks": [],
            "reference_entries": entries,
            "body_issue": None,
            "bibliography_issue": None,
            "heading_groups": [],
        }

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if request.forced_tool_name == EXTRACT_TOOL:
            arguments = self.extraction_arguments(request)
            if not self.extraction_succeeds:
                arguments["inline_sections"] = [
                    {"role": "keywords", "source_id": 2, "exact_text": "不在摘要中的关键词"}
                ]
            return ModelResponse(
                tool_calls=[ToolCall(id="extract-call", name=EXTRACT_TOOL, arguments=arguments)]
            )
        if request.trace_id.endswith(":submission-metadata"):

            def field(value: str) -> dict[str, object]:
                return {
                    "value": value,
                    "block_id": self.cover_block_id,
                    "page": 1,
                    "quote": f"{value}",
                    "confidence": 0.99,
                }

            return ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="metadata-call",
                        name="submit_submission_metadata",
                        arguments={
                            "student_name": field("张三"),
                            "student_id": field("20260001"),
                            "paper_title": field("课程论文中的公共治理分析"),
                        },
                    )
                ]
            )

        if request.trace_id.endswith(":meta"):
            run_id = request.trace_id.removesuffix(":meta")
            return ModelResponse(
                content=json.dumps(
                    {
                        "run_id": run_id,
                        "overall_summary": "课程论文整体完成了课程要求，论证和表达基本清楚。",
                        "selected_finding_ids": [],
                        "disagreements": [],
                        "human_checks": [],
                    },
                    ensure_ascii=False,
                )
            )

        reviewer_id = request.trace_id.rsplit(":", 1)[-1]
        dimensions = self.reviewer_dimensions[reviewer_id]
        return ModelResponse(
            content=json.dumps(
                {
                    "reviewer_id": reviewer_id,
                    "summary": "该部分课程论文内容有明确证据支持。",
                    "findings": [],
                    "dimension_scores": {
                        dimension_id: {
                            "score": 80,
                            "explanation": "正文证据表明达到课程论文要求。",
                        }
                        for dimension_id in dimensions
                    },
                    "limitations": [],
                },
                ensure_ascii=False,
            )
        )


def _request_text(request: ModelRequest) -> str:
    return request.model_dump_json()


class ConsistencyCourseModel(BlindCourseModel):
    def __init__(
        self,
        cover: DocumentBlock,
        body: DocumentBlock,
        *,
        repair_succeeds: bool,
        scenario: str = "invalid_score",
    ) -> None:
        super().__init__(cover.block_id)
        self.body = body
        self.repair_succeeds = repair_succeeds
        self.scenario = scenario
        self.consistency_payloads: list[dict[str, Any]] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if ":score_fields:" in request.trace_id:
            self.requests.append(request)
            value = (
                {"evidence_slots": ["2"], "issue_impacts": {"1": TASK_FINDING_IMPACT}}
                if self.scenario == "misplaced_score_fields" else {}
            )
            return ModelResponse(tool_calls=[
                ToolCall(id="score-fields-call", name=FINAL_OUTPUT_TOOL_NAME, arguments=value)
            ])
        response = await super().complete(request)
        if request.forced_tool_name == EXTRACT_TOOL or request.trace_id.endswith(
            (":submission-metadata", ":meta")
        ):
            return response
        assert response.content
        value = json.loads(response.content)
        payload = next(
            (
                json.loads(m.content)
                for m in request.messages
                if m.role == "user" and m.content and m.content.startswith('{"run_id"')
            ),
            {},
        )
        schema_tool = next(
            (tool for tool in request.tools if tool.name == FINAL_OUTPUT_TOOL_NAME), None
        )
        if payload["course_scoring_policy"]["dimension_scale"] == "anchored":
            schema = (
                schema_tool.parameters["title"]
                if schema_tool is not None
                else (request.messages[0].content or "")
            )
            assert "AnchoredRatingReviewerOutput" in schema
        elif schema_tool is not None:
            assert "TargetedCourseScoreProposal" in schema_tool.parameters["$defs"]
        else:
            assert "TargetedCourseScoreProposal" in (request.messages[0].content or "")
        source = next(
            source
            for source in payload["complete_anonymous_paper"]
            if source["text"].startswith(BODY_QUOTE)
        )
        source_ordinal = source["source_ordinal"]
        paper_reference = {
            "evidence_id": source["block_id"],
            "kind": "paper",
            "block_id": source["block_id"],
            "page": self.body.page,
            "quote": BODY_QUOTE,
        }
        repair = payload.get("score_consistency_repair")
        if repair:
            self.consistency_payloads.append(payload)
            if self.scenario == "citation_repair_failed":
                assert set(repair["errors"]) == {"citation_format"}
                raise RuntimeError(CITATION_REPAIR_ERROR)
            assert set(repair["errors"]) == {"task_completion"}
            if self.scenario in FIXED_ISSUE_SCENARIOS:
                advertised_schema = (
                    json.dumps(schema_tool.parameters)
                    if schema_tool is not None else (request.messages[0].content or "")
                )
                assert "reassessment_reason" not in advertised_schema
            value["dimension_scores"] = {
                key: value["dimension_scores"][key] for key in repair["errors"]
            }
            if self.scenario == "invalid_score":
                reviewer_id = value["reviewer_id"]
                value["findings"] = [{
                    "finding_id": f"{reviewer_id}:echo",
                    "reviewer_id": reviewer_id,
                    "dimension_id": "task_completion",
                    "primary_dimension_id": "task_completion",
                    "severity": "minor",
                    "confidence": 0.9,
                    "claim": "复评回显的旧条目",
                    "rationale": "复评应沿用既有问题清单",
                    "recommendation": "核对原文",
                    "issue_code": "structure",
                    "observation_kind": "issue",
                    "affects_score": True,
                    "paper_evidence": [paper_reference],
                }]
        for proposal in value["dimension_scores"].values():
            proposal.update(
                score=85,
                anchor_label="良好（85–89）",
                finding_ids=[],
                evidence_slots=[source_ordinal],
            )
        dimension_id = "task_completion"
        scores = value["dimension_scores"]
        if self.scenario == "citation_repair_failed" and "citation_format" in scores:
            scores["citation_format"]["evidence_slots"] = ["999"]
        if self.scenario == "human_check_feedback" and "citation_format" in scores:
            dimension = "citation_format"
            scores[dimension].update(
                score=82, anchor_label="良好（80–84）",
                finding_ids=["verified-citation", "human-check-citation"],
            )
            shared = {
                "reviewer_id": value["reviewer_id"],
                "dimension_id": dimension,
                "primary_dimension_id": dimension,
                "severity": "minor",
                "confidence": 0.9,
                "rationale": "核对正文和引用资料。",
                "recommendation": "补充具体出处。",
                "issue_code": "citation_correspondence",
                "observation_kind": "issue",
                "affects_score": True,
            }
            value["findings"] = [
                {
                    **shared, "finding_id": "verified-citation",
                    "claim": "正文案例缺少可对应的出处说明。",
                    "paper_evidence": [paper_reference],
                },
                {
                    **shared, "finding_id": "human-check-citation",
                    "claim": HUMAN_CHECK_CLAIM,
                    "needs_human_check": True,
                    "paper_evidence": [],
                },
            ]
        if dimension_id in scores and (not repair or not self.repair_succeeds):
            if self.scenario == "invalid_score":
                scores[dimension_id]["score"] = 86
            elif self.scenario == "invalid_evidence":
                scores[dimension_id]["evidence_slots"] = ["999"]
            elif self.scenario == "missing_evidence":
                scores[dimension_id].pop("evidence_slots")
            elif self.scenario == "missing_figure":
                del scores[dimension_id]
                value["pending_dimensions"] = {
                    dimension_id: "第 2 页图表是正文核心证据，请核对原页。"
                }
        if self.scenario in FIXED_ISSUE_SCENARIOS and dimension_id in scores:
            proposal = scores[dimension_id]
            proposal.update(score=82, anchor_label="良好（80–84）", band_position="middle")
            if repair:
                shortlist = payload["fixed_score_evidence_slots"][dimension_id]
                body_slot = next(
                    slot for slot, item in shortlist.items()
                    if item["excerpt"].startswith(BODY_QUOTE)
                )
                proposal["evidence_slots"] = [body_slot]
                if self.scenario == "misplaced_score_fields":
                    proposal.update(
                        explanation=TASK_SCORE_EXPLANATION,
                        evidence_slots=[],
                        paper_evidence=[],
                        issue_impacts={},
                        reassessment_reason=MISPLACED_SCORE_FIELDS,
                    )
                elif self.scenario != "missing_issue_impacts":
                    proposal["issue_impacts"] = {"1": TASK_FINDING_IMPACT}
            else:
                scores["course_knowledge_application"]["score"] = 87
                if self.scenario == "wrong_finding_id":
                    proposal["finding_ids"] = ["unrecognized-task-finding"]
                else:
                    proposal.pop("finding_ids")
                value["findings"] = [{
                    "finding_id": TASK_FINDING_ID,
                    "reviewer_id": value["reviewer_id"],
                    "dimension_id": dimension_id,
                    "primary_dimension_id": dimension_id,
                    "severity": "minor",
                    "confidence": 0.9,
                    "claim": TASK_FINDING_CLAIM,
                    "rationale": TASK_FINDING_IMPACT,
                    "recommendation": "用具体事实和课程概念展开案例分析。",
                    "issue_code": "task_depth",
                    "observation_kind": "issue",
                    "affects_score": True,
                    "paper_evidence": [paper_reference],
                }]
        if self.scenario == "missing_upper_band_gap" and dimension_id in scores:
            scores[dimension_id].update(score=89, band_position="high")
            if repair:
                scores[dimension_id]["upper_band_gap"] = TASK_UPPER_BAND_GAP
        if self.scenario == "wrong_page":
            for proposal in scores.values():
                proposal["paper_evidence"] = [
                    {**paper_reference, "page": self.body.page + 10}
                ]
        if self.scenario == "numeric_ordinal":
            for proposal in scores.values():
                proposal["evidence_slots"] = [int(source_ordinal)]
        if self.scenario == "exact_block_id":
            for proposal in scores.values():
                proposal["evidence_slots"] = [self.body.block_id]
        if self.scenario == "anchored_missing_evidence" and dimension_id in scores:
            scores[dimension_id].update(score=83, anchor_label="良好（80–84）")
            scores[dimension_id].pop("evidence_slots")
        if self.scenario == "anchored_relaxed":
            if dimension_id in scores:
                task = scores[dimension_id]
                task.update(
                    score=83,
                    anchor_label="良好（80–84）",
                    explanation=TASK_FINDING_IMPACT,
                )
                task.pop("finding_ids")
                scores["course_knowledge_application"].update(
                    score=84,
                    anchor_label="良好（80–84）",
                    finding_ids=[TASK_FINDING_ID, "unrecognized-course-finding"],
                    issue_impacts={TASK_FINDING_ID: TASK_FINDING_IMPACT},
                )
                value["findings"].append(
                    {
                        "finding_id": TASK_FINDING_ID,
                        "reviewer_id": value["reviewer_id"],
                        "dimension_id": dimension_id,
                        "primary_dimension_id": dimension_id,
                        "severity": "minor",
                        "confidence": 0.9,
                        "claim": TASK_FINDING_CLAIM,
                        "rationale": TASK_FINDING_IMPACT,
                        "recommendation": "用具体事实和课程概念展开案例分析。",
                        "observation_kind": "issue",
                        "affects_score": True,
                        "paper_evidence": [paper_reference],
                    }
                )
            if "citation_format" in scores:
                verification_id = "human-check-citation"
                scores["citation_format"].update(
                    finding_ids=[verification_id],
                    issue_impacts={verification_id: "参考资料的出处仍需确认。"},
                )
                value["findings"].append(
                    {
                        "finding_id": verification_id,
                        "reviewer_id": value["reviewer_id"],
                        "dimension_id": "citation_format",
                        "primary_dimension_id": "citation_format",
                        "severity": "minor",
                        "confidence": 0.9,
                        "claim": HUMAN_CHECK_CLAIM,
                        "rationale": "核对正文和引用资料。",
                        "recommendation": "核对课程讲义出处。",
                        "observation_kind": "verification",
                        "needs_human_check": True,
                        "affects_score": False,
                    }
                )
        if self.scenario == "mixed":
            reviewer_id = value["reviewer_id"]
            expected = {
                "task_completion": (87, "良好（85–89）", None),
                "course_knowledge_application": (90, "优秀（90–94）", None),
                "argument_evidence": (75, "有整理和基本理解", "argument_support"),
                "structure_logic": (85, "良好（85–89）", None),
                "writing_expression": (90, "优秀（90–94）", None),
                "citation_format": (70, "有整理和基本理解", "citation_metadata"),
            }
            for key, (score, label, issue) in expected.items():
                if key not in scores:
                    continue
                proposal = scores[key]
                proposal.update(score=score, anchor_label=label)
                if issue:
                    finding_id = f"{reviewer_id}:{issue}"
                    proposal["finding_ids"] = [finding_id]
                    value["findings"].append({
                        "finding_id": finding_id,
                        "reviewer_id": reviewer_id,
                        "dimension_id": key,
                        "primary_dimension_id": key,
                        "severity": "minor",
                        "confidence": 0.9,
                        "claim": (
                            "主要结论的论证关系不清"
                            if key == "argument_evidence"
                            else "关键文献的著录缺少作者和年份"
                        ),
                        "rationale": "影响读者核查主要观点",
                        "recommendation": "补充说明",
                        "issue_code": issue,
                        "observation_kind": "issue",
                        "affects_score": True,
                        "paper_evidence": [paper_reference],
                    })
        if request.forced_tool_name == FINAL_OUTPUT_TOOL_NAME:
            return ModelResponse(tool_calls=[
                ToolCall(id="score-call", name=FINAL_OUTPUT_TOOL_NAME, arguments=value)
            ])
        return ModelResponse(content=json.dumps(value, ensure_ascii=False))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "repair_succeeds", "expected_total"),
    [
        ("all_85", True, 85),
        ("mixed", True, 84.5),
        ("invalid_score", True, 85),
        ("invalid_score", False, None),
        ("invalid_evidence", True, 85),
        ("invalid_evidence", False, None),
        pytest.param("citation_repair_failed", False, None, id="081-citation-repair-failed"),
        ("missing_evidence", True, 85),
        ("wrong_page", True, 85),
        ("numeric_ordinal", True, 85),
        ("exact_block_id", True, 85),
        ("human_check_feedback", True, 84.85),
        ("missing_figure", False, None),
        pytest.param("missing_finding_id", True, 84.75, id="015-missing-finding-id"),
        pytest.param("wrong_finding_id", True, 84.75, id="072-wrong-finding-id"),
        pytest.param("misplaced_score_fields", True, 84.75, id="045-misplaced-score-fields"),
        pytest.param("missing_issue_impacts", False, None, id="missing-issue-impacts"),
        pytest.param("missing_upper_band_gap", True, 86, id="130-missing-upper-band-gap"),
        ("anchored_relaxed", True, 84.25),
        ("anchored_missing_evidence", False, None),
    ],
)
async def test_anchored_course_scores_and_repairs_only_affected_dimensions(
    tmp_path: Path,
    scenario: str,
    repair_succeeds: bool,
    expected_total: float | None,
) -> None:
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'review.db').as_posix()}",
        runs_dir=tmp_path / "runs",
    )
    engine = create_engine(settings.database_url)
    await initialize_database(engine)
    sessions = create_session_factory(engine)
    parser = CourseFixtureParser()
    model = ConsistencyCourseModel(
        parser.cover, parser.body, repair_succeeds=repair_succeeds, scenario=scenario
    )
    orchestrator = ReviewOrchestrator(
        settings=settings,
        model=model,
        parser=parser,
        run_repository=RunRepository(sessions),
        document_repository=DocumentRepository(sessions),
        evidence_repository=EvidenceRepository(sessions),
        review_repository=ReviewRepository(sessions),
    )
    paper = tmp_path / "anonymous.pdf"
    paper.write_bytes(b"fixture")
    rubric = load_rubric(AI_INTRO_RUBRIC)
    assert rubric.course_scoring is not None
    if scenario in CURRENT_ANCHOR_SCENARIOS:
        assert rubric.course_scoring.dimension_scale == "anchored"
    else:
        rubric.course_scoring = rubric.course_scoring.model_copy(
            update={"dimension_scale": "anchored-three-point"}
        )
    run = await orchestrator.create_and_execute(
        input_path=paper,
        rubric=rubric,
        profile=load_review_profile(COURSE_PROFILE),
        provider="fake",
        model_name="fixture",
        external_search=False,
    )
    first_pass = {
        "all_85", "mixed", "wrong_page", "numeric_ordinal", "exact_block_id",
        "human_check_feedback", "anchored_relaxed",
    }
    assert len(model.consistency_payloads) == (0 if scenario in first_pass else 1)
    score_fields_calls = [
        request for request in model.requests if ":score_fields:" in request.trace_id
    ]
    if scenario in {"misplaced_score_fields", "missing_issue_impacts"}:
        (request,) = score_fields_calls
        assert request.trace_id == (
            f"{run.run_id}:course-requirements-reviewer:score_fields:task_completion"
        )
        message = next(message for message in request.messages if message.role == "user")
        assert message.content is not None
        supplement = json.loads(message.content)
        locked = supplement["locked_proposal"]
        expected_fields = {"issue_impacts"}
        if scenario == "misplaced_score_fields":
            expected_fields.add("evidence_slots")
            assert locked["score"] == 82
            assert locked["anchor_label"] == "良好（80–84）"
            assert locked["band_position"] == "middle"
            assert locked["explanation"] == TASK_SCORE_EXPLANATION
            assert "reassessment_reason" not in locked
            assert "选题与课程无关" not in message.content
        else:
            assert locked["evidence_slots"] == ["2"]
        assert supplement["dimension_id"] == "task_completion"
        assert set(supplement["missing_fields"]) == expected_fields
        assert set(supplement["fixed_issue_slots"]) == {"1"}
        assert supplement["fixed_issue_slots"]["1"]["claim"] == TASK_FINDING_CLAIM
        assert supplement["fixed_evidence_slots"]["2"]["excerpt"].startswith(BODY_QUOTE)
        assert request.forced_tool_name == FINAL_OUTPUT_TOOL_NAME
        (tool,) = [tool for tool in request.tools if tool.name == FINAL_OUTPUT_TOOL_NAME]
        assert set(tool.parameters["properties"]) == expected_fields
        assert set(tool.parameters["required"]) == expected_fields
    else:
        assert score_fields_calls == []
    run_dir = settings.runs_dir / run.run_id
    meta = json.loads((run_dir / "meta-review.json").read_text(encoding="utf-8"))
    summary = meta["course_score_summary"]
    assert summary["suggested_score"] == (
        int(expected_total + 0.5) if expected_total is not None else None
    )
    assert meta["total_score"] == expected_total
    ready = expected_total is not None
    assert summary["review_status"] == ("ready" if ready else "pending_review")
    assert run.status == (
        RunStatus.REPORTED if ready else RunStatus.REPORTED_PENDING_HUMAN_REVIEW
    )
    assert len(meta["dimension_assessments"]) == (6 if ready else 5)
    repair_dimension = (
        "citation_format" if scenario == "citation_repair_failed" else "task_completion"
    )
    assert (repair_dimension in meta["dimension_assessments"]) == ready
    if scenario == "anchored_relaxed":
        assessments = meta["dimension_assessments"]
        task = assessments["task_completion"]
        assert task["score"] == 83
        assert task["anchor_label"] == "良好（80–84）"
        assert task["explanation"] == TASK_FINDING_IMPACT
        assert not task.get("finding_ids")
        knowledge = assessments["course_knowledge_application"]
        assert knowledge["score"] == 84
        assert not knowledge.get("upper_band_gap")
        assert not knowledge.get("finding_ids")
        assert not knowledge.get("issue_impacts")
        citation = assessments["citation_format"]
        assert not citation.get("finding_ids")
        assert not citation.get("issue_impacts")
        assert all(
            assessment["paper_evidence"][0]["block_id"] == parser.body.block_id
            for assessment in assessments.values()
        )
        assert not summary["review_reasons"]
        report = (run_dir / "report.md").read_text(encoding="utf-8")
        _, verification_notes = report.split("## 待核验事项", 1)
        assert HUMAN_CHECK_CLAIM in verification_notes
    if scenario == "anchored_missing_evidence":
        assert any("原文证据" in reason for reason in summary["review_reasons"])
    if scenario == "human_check_feedback":
        citation = meta["dimension_assessments"]["citation_format"]
        assert citation["finding_ids"] == ["verified-citation"]
        assert not summary["review_reasons"]
        report = (run_dir / "report.md").read_text(encoding="utf-8")
        scoring_notes, verification_notes = report.split("## 待核验事项", 1)
        assert HUMAN_CHECK_CLAIM not in scoring_notes
        assert HUMAN_CHECK_CLAIM in verification_notes
    if scenario == "citation_repair_failed":
        raw_reviews = json.loads((run_dir / "raw-course-reviews.json").read_text(encoding="utf-8"))
        original_assessments = {
            dimension_id: assessment
            for review in raw_reviews
            for dimension_id, assessment in review["dimension_scores"].items()
            if dimension_id != "citation_format"
        }
        assert meta["dimension_assessments"] == original_assessments

        trace = (run_dir / "trace.jsonl").read_text(encoding="utf-8")
        assert "Fixture model request failed" not in trace
        assert "SECRET_CITATION_REPAIR" not in trace
        events = [json.loads(line) for line in trace.splitlines()]
        repair_events = [
            event
            for event in events
            if event["event_type"].startswith("course_score_repair_")
        ]
        assert [event["event_type"] for event in repair_events] == [
            "course_score_repair_started",
            "course_score_repair_failed",
        ]
        started, failed = repair_events
        (model_started,) = [
            event
            for event in events[events.index(started) + 1 : events.index(failed)]
            if event["event_type"] == "model_call_started"
        ]
        for event in (started, model_started, failed):
            assert event["payload"]["reviewer_id"] == "writing-norms-reviewer"
            assert event["payload"]["dimensions"] == ["citation_format"]
        failure = failed["payload"]
        assert failure["stage"] == "model_call"
        assert failure["error_type"] == "RuntimeError"
    if scenario == "mixed":
        assert meta["dimension_assessments"]["argument_evidence"]["score"] == 75
        assert meta["verdict"] == "良好（85–89）"
        report = (settings.runs_dir / run.run_id / "report.md").read_text(encoding="utf-8")
        assert "主要短板为论证与证据" in report
    if scenario == "missing_figure":
        assert any("第 2 页图表" in reason for reason in summary["review_reasons"])
    if scenario == "invalid_score":
        assert all(not f["finding_id"].endswith(":echo") for f in meta["findings"])
    if scenario in FIXED_ISSUE_SCENARIOS:
        (payload,) = model.consistency_payloads
        (scoring_issue,) = payload["fixed_scoring_issue_slots"]["task_completion"].values()
        assert set(payload["fixed_scoring_issue_slots"]["task_completion"]) == {"1"}
        assert scoring_issue["claim"] == TASK_FINDING_CLAIM
        assert TASK_FINDING_ID not in json.dumps(payload, ensure_ascii=False)
        evidence_slots = payload["fixed_score_evidence_slots"]["task_completion"]
        source_ordinal = next(
            source["source_ordinal"] for source in payload["complete_anonymous_paper"]
            if source["text"].startswith(BODY_QUOTE)
        )
        assert evidence_slots[source_ordinal]["page"] == parser.body.page
        assert evidence_slots[source_ordinal]["excerpt"].startswith(BODY_QUOTE)

        raw_reviews = json.loads((run_dir / "raw-course-reviews.json").read_text(encoding="utf-8"))
        raw_review = next(
            review for review in raw_reviews if review["reviewer_id"] == payload["reviewer_id"]
        )
        sibling = "course_knowledge_application"
        assessments = meta["dimension_assessments"]
        assert assessments[sibling] == raw_review["dimension_scores"][sibling]
        (finding,) = meta["findings"]
        assert finding["finding_id"] == TASK_FINDING_ID
        assert finding["affects_score"] is True
        assert finding["paper_evidence"] == raw_review["findings"][0]["paper_evidence"]
        if ready:
            task = assessments["task_completion"]
            assert task["score"] == 82
            assert task["finding_ids"] == [TASK_FINDING_ID]
            assert task["issue_impacts"] == {TASK_FINDING_ID: TASK_FINDING_IMPACT}
            (reference,) = task["paper_evidence"]
            assert reference["block_id"] == parser.body.block_id
            assert reference["page"] == parser.body.page
            assert reference["quote"].startswith(BODY_QUOTE)
            if scenario == "misplaced_score_fields":
                assert task["anchor_label"] == "良好（80–84）"
                assert task["band_position"] == "middle"
                assert task["explanation"] == TASK_SCORE_EXPLANATION
                assert task["evidence_slots"] == [source_ordinal]
                for review in raw_reviews:
                    for dimension, original in review["dimension_scores"].items():
                        if dimension != "task_completion":
                            assert assessments[dimension] == original
        else:
            (reason,) = summary["review_reasons"]
            assert "缺少逐项影响说明" in reason
    if scenario == "missing_upper_band_gap":
        (payload,) = model.consistency_payloads
        assert "fixed_scoring_issue_slots" not in payload
        assert any("差距" in error for error in payload["score_consistency_repair"]["errors"][
            "task_completion"
        ])
        task = meta["dimension_assessments"]["task_completion"]
        assert task["score"] == 89
        assert task["upper_band_gap"] == TASK_UPPER_BAND_GAP
    if scenario in {"all_85", "wrong_page", "numeric_ordinal", "exact_block_id"}:
        references = [
            ref for dimension in meta["dimension_assessments"].values()
            for ref in dimension["paper_evidence"]
        ]
        assert {ref["page"] for ref in references} == {parser.body.page}
        assert {ref["block_id"] for ref in references} == {parser.body.block_id}
        assert all(ref["quote"].startswith("本文围绕课程要求") for ref in references)
    assert (run_dir / "score-summary.json").is_file()
    await engine.dispose()


@pytest.mark.asyncio
async def test_course_run_extracts_once_blinds_reviewers_and_writes_course_artifacts(
    tmp_path: Path,
) -> None:
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'review.db').as_posix()}",
        runs_dir=tmp_path / "runs",
        reviewer_concurrency=3,
        max_reference_checks=1,
    )
    engine = create_engine(settings.database_url)
    await initialize_database(engine)
    sessions = create_session_factory(engine)
    parser = CourseFixtureParser(extra_body=True)
    model = BlindCourseModel(parser.cover.block_id)
    orchestrator = ReviewOrchestrator(
        settings=settings,
        model=model,
        parser=parser,
        run_repository=RunRepository(sessions),
        document_repository=DocumentRepository(sessions),
        evidence_repository=EvidenceRepository(sessions),
        review_repository=ReviewRepository(sessions),
    )
    paper = tmp_path / "张三_20260001_历史学_课程论文中的公共治理分析.pdf"
    paper.write_bytes(b"fixture")
    rubric = load_rubric(COURSE_RUBRIC)
    profile = load_review_profile(COURSE_PROFILE)

    run = await orchestrator.create_and_execute(
        input_path=paper,
        rubric=rubric,
        profile=profile,
        provider="fake",
        model_name="fixture-model",
        # Course mode must not require or retain discipline context.
        discipline_name="不应进入课程评测",
        external_search=False,
    )

    assert run.status is RunStatus.REPORTED
    metadata_request, extraction_request, *review_requests = model.requests
    assert extraction_request.forced_tool_name == EXTRACT_TOOL
    assert [request.trace_id for request in (metadata_request, *review_requests)] == [
        f"{run.run_id}:submission-metadata",
        f"{run.run_id}:course-requirements-reviewer",
        f"{run.run_id}:argumentation-reviewer",
        f"{run.run_id}:writing-norms-reviewer",
        f"{run.run_id}:meta",
    ]

    metadata_path = settings.runs_dir / run.run_id / "submission-metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert metadata["student_name"] == "张三"
    assert metadata["student_id"] == "20260001"
    assert "major" not in metadata
    assert "历史学" not in _request_text(metadata_request)

    downstream_text = "\n".join(_request_text(request) for request in review_requests)
    downstream_message_text = "\n".join(
        message.content or ""
        for request in review_requests
        for message in request.messages
    )
    extraction_text = _request_text(extraction_request)
    for secret in (
        "张三",
        "20260001",
        FULLWIDTH_STUDENT_ID,
        "历史学",
        "李四",
        "20269999",
        "经济学",
        str(paper),
        paper.name,
        "姓名：",
        "学号：",
        "示例学院",
        '"visible_title": "课程论文中的公共治理分析"',
        '"visible_title_block_ids"',
    ):
        assert secret not in downstream_text
        if secret not in {"姓名：", "学号："}:
            assert secret not in extraction_text
    assert '"discipline_name": ""' in downstream_message_text
    assert '"source_path": "course-paper.pdf"' in downstream_message_text

    run_dir = settings.runs_dir / run.run_id
    checks = json.loads((run_dir / "document-checks.json").read_text(encoding="utf-8"))
    assert parser.additional_body is not None
    candidates = checks["dimension_candidate_blocks"]
    assert len(candidates) == 6
    assert all(parser.body.block_id in candidate_ids for candidate_ids in candidates.values())
    scopes = checks["dimension_reading_blocks"]
    assert scopes["writing_expression"] == [parser.body.block_id, parser.additional_body.block_id]
    assert scopes["citation_format"] == [
        parser.body.block_id, parser.additional_body.block_id, parser.references.block_id,
    ]
    assert checks["bibliography_count"] == 2
    assert [entry["number"] for entry in checks["reference_entries"]] == [1, 2]
    for line, entry in enumerate(checks["reference_entries"], start=1):
        (source,) = entry["sources"]
        assert source["block_id"] == parser.references.block_id
        assert source["page"] == 3
        assert source["start_line"] == source["end_line"] == line
    writing_request = next(
        request
        for request in review_requests
        if request.trace_id.endswith(":writing-norms-reviewer")
    )
    writing_message = next(
        message for message in writing_request.messages if message.role == "user"
    )
    assert writing_message.content is not None
    payload = json.loads(writing_message.content)
    assert payload["document_checks"]["reference_entries"] == checks["reference_entries"]
    assert set(payload["dimension_reading_context"]) == {"writing_expression", "citation_format"}
    assert payload["dimension_reading_context"]["writing_expression"] == {
        "reading_ranges": [{"start_source": "2", "end_source": "3"}],
        "candidate_source_ordinals": ["2"],
    }
    assert payload["dimension_reading_context"]["citation_format"] == {
        "reading_ranges": [{"start_source": "2", "end_source": "4"}],
        "candidate_source_ordinals": ["2", "4"],
    }
    assert [block["source_ordinal"] for block in payload["complete_anonymous_paper"]] == [
        "2", "3", "4",
    ]
    for prohibited in (
        "hard-rule-assessments.json",
        "human-rule-decisions.json",
        "panel-profile.json",
        "expert-opinions.json",
        "expert-panel-decision.json",
        "panel-decision.json",
        "diagnostic-score.json",
        "evaluation-report.json",
    ):
        assert not (run_dir / prohibited).exists(), prohibited
    assert (run_dir / "submission-metadata.json").is_file()
    assert (run_dir / "dimension-scores.json").is_file()
    assert (run_dir / "meta-review.json").is_file()
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "供评审查阅的原文范围：第 2 页（原文块序号 2–3）" in report
    assert (run_dir / "report.json").is_file()

    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("extraction_succeeds", [True, False])
async def test_course_resume_uses_checkpoints_without_repeating_any_model_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extraction_succeeds: bool,
) -> None:
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'review.db').as_posix()}",
        runs_dir=tmp_path / "runs",
        reviewer_concurrency=3,
    )
    engine = create_engine(settings.database_url)
    await initialize_database(engine)
    sessions = create_session_factory(engine)
    parser = CourseFixtureParser()
    model = BlindCourseModel(parser.cover.block_id, extraction_succeeds=extraction_succeeds)
    runs = RunRepository(sessions)
    orchestrator = ReviewOrchestrator(
        settings=settings,
        model=model,
        parser=parser,
        run_repository=runs,
        document_repository=DocumentRepository(sessions),
        evidence_repository=EvidenceRepository(sessions),
        review_repository=ReviewRepository(sessions),
    )
    paper = tmp_path / "paper.pdf"
    paper.write_bytes(b"fixture")
    rubric = load_rubric(COURSE_RUBRIC)
    profile = load_review_profile(COURSE_PROFILE)

    async def interrupt_evidence_stage(pipeline: PipelineContext) -> None:
        assert pipeline.document_checks is not None
        raise RuntimeError("fixture interruption after structure checkpoint")

    with monkeypatch.context() as patch:
        if extraction_succeeds:
            patch.setattr(orchestrator, "_execute_evidence_stage", interrupt_evidence_stage)
        try:
            run = await orchestrator.create_and_execute(
                input_path=paper,
                rubric=rubric,
                profile=profile,
                provider="fake",
                model_name="fixture-model",
                external_search=False,
            )
        except SanitizedReviewError as error:
            assert isinstance(error.original_error, RuntimeError)
            assert str(error.original_error) == "fixture interruption after structure checkpoint"
            (run,) = await runs.list(status=RunStatus.RETRYABLE_FAILURE)
        else:
            assert not extraction_succeeds

    if extraction_succeeds:
        assert len(model.requests) == 2
        interrupted_dir = settings.runs_dir / run.run_id
        assert (interrupted_dir / "course-extraction.json").is_file()
        checks_path = interrupted_dir / "document-checks.json"
        saved_checks = json.loads(checks_path.read_text(encoding="utf-8"))
        locators = saved_checks.pop("source_ordinals")
        assert locators[parser.body.block_id] == "2"
        checks_path.write_text(json.dumps(saved_checks, ensure_ascii=False), encoding="utf-8")
        run = await orchestrator.execute(run, rubric=rubric, profile=profile)
        assert json.loads(checks_path.read_text(encoding="utf-8"))["source_ordinals"] == locators

    run_dir = settings.runs_dir / run.run_id
    initial_calls = len(model.requests)
    if extraction_succeeds:
        expected_status = RunStatus.REPORTED
        assert initial_calls == 6
        assert sum(request.forced_tool_name == EXTRACT_TOOL for request in model.requests) == 1
    else:
        expected_status = RunStatus.REPORTED_PENDING_HUMAN_REVIEW
        metadata_request, first_extraction, second_extraction = model.requests
        assert metadata_request.trace_id.endswith(":submission-metadata")
        assert first_extraction.forced_tool_name == EXTRACT_TOOL
        assert second_extraction.forced_tool_name == EXTRACT_TOOL
        assert "inline_sections[0].source_id" in _request_text(second_extraction)
        failure = json.loads((run_dir / "course-extraction.json").read_text(encoding="utf-8"))
        assert failure["result"]["extraction"] is None
        assert len(failure["result"]["attempts"]) == 2
        summary = json.loads((run_dir / "score-summary.json").read_text(encoding="utf-8"))
        assert summary["review_status"] == "pending_review"
        assert summary["suggested_score"] is None
        assert any("结构" in reason for reason in summary["review_reasons"])
        meta = json.loads((run_dir / "meta-review.json").read_text(encoding="utf-8"))
        assert meta["total_score"] is None
        assert meta["dimension_assessments"] == {}
        report = (run_dir / "report.md").read_text(encoding="utf-8")
        assert "原文结构待复核，评分证据尚未进入校验。" in report

    assert run.status is expected_status
    resumed = await orchestrator.execute(run, rubric=rubric, profile=profile)

    assert resumed.status is expected_status
    assert len(model.requests) == initial_calls
    assert sum(request.trace_id.endswith(":submission-metadata") for request in model.requests) == 1
    assert (run_dir / "submission-metadata.json").is_file()
    await engine.dispose()


@pytest.mark.asyncio
async def test_word_paper_uses_paragraph_evidence_through_scoring_resume_and_export(
    tmp_path: Path,
) -> None:
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'review.db').as_posix()}",
        runs_dir=tmp_path / "runs",
    )
    paper = tmp_path / "sample.DOCX"
    word = Document()
    word.add_paragraph("姓名：张三 学号：20260001")
    word.add_paragraph("教师评语：教师专用文本甲")
    word.add_paragraph("教师专用文本乙", style="Heading 2")
    word.add_paragraph("得分：97")
    word.add_paragraph("课程论文中的公共治理分析", style="Title")
    word.add_paragraph("本研究记录课程实践。")
    word.add_paragraph("本文围绕课程要求分析公共治理案例，介绍课程概念及其应用。")
    word.add_paragraph("教师评语：教师专用文本丙")
    word.add_paragraph("教师专用文本丁")
    word.save(paper)
    parsed = PaperParser().parse(paper)
    body = parsed.blocks[6]

    engine = create_engine(settings.database_url)
    try:
        await initialize_database(engine)
        sessions = create_session_factory(engine)
        model = ConsistencyCourseModel(
            parsed.blocks[0], body, repair_succeeds=True, scenario="all_85"
        )
        orchestrator = _orchestrator(settings, model, sessions, [], None)
        rubric = load_rubric(AI_INTRO_RUBRIC)
        profile = load_review_profile(COURSE_PROFILE)
        run = await orchestrator.create_and_execute(
            input_path=paper,
            rubric=rubric,
            profile=profile,
            provider="fake",
            model_name="fixture",
            external_search=False,
        )
        assert run.status is RunStatus.REPORTED
        for request in model.requests:
            assert "教师专用文本" not in _request_text(request)
            assert "得分：97" not in _request_text(request)
        run_dir = settings.runs_dir / run.run_id
        artifacts = RunArtifactStore(run_dir)
        assert artifacts.word_paragraphs()[body.block_id] == 7
        assert "第 7 段：本文围绕课程要求分析公共治理案例" in (
            run_dir / "report.md"
        ).read_text(encoding="utf-8")

        service = ReviewApplicationService.__new__(ReviewApplicationService)
        service.settings = settings
        view = await service.load_report(run.run_id)
        assert view.word_paragraphs == artifacts.word_paragraphs()
        (run_dir / "report.md").unlink()
        exported = await service.export_report(
            run.run_id, ReportExportFormat.PDF, tmp_path / "报告.pdf"
        )
        assert exported.reconstructed_from_snapshot
        with pymupdf.open(exported.path) as pdf:
            text = "".join(page.get_text() for page in pdf)
        assert "第7段" in "".join(text.split())

        requests_before_resume = len(model.requests)
        await orchestrator.execute(run, rubric=rubric, profile=profile)
        assert len(model.requests) == requests_before_resume

        metadata = artifacts.load_model("submission-metadata.json", SubmissionMetadata)
        current = metadata.model_copy(
            update={
                "paper_title": "未识别题目",
                "field_evidence": {
                    **metadata.field_evidence,
                    "paper_title": SubmissionFieldEvidence(
                        source=SubmissionMetadataSource.PLACEHOLDER, confidence=0
                    ),
                },
            }
        )
        artifacts.write_model("submission-metadata.json", current)
        stat = paper.stat()
        item = BatchItem(
            item_id="word-item",
            source=BatchSourceSnapshot(
                filename=paper.name, path=paper, sha256=parsed.info.sha256,
                size_bytes=stat.st_size, modified_time_ns=stat.st_mtime_ns,
            ),
            status=BatchItemStatus.COMPLETED,
            run_id=run.run_id,
            metadata=current,
        )
        prepared = _prepare_batch_metadata_recheck_item(settings.runs_dir, item)
        title = next(s for s in prepared.preview.suggestions if s.field == "paper_title")
        assert title.suggested_value == "课程论文中的公共治理分析"
        assert prepared.preview.word_paragraphs[title.evidence.block_id] == 5
        assert len(model.requests) == requests_before_resume
    finally:
        await engine.dispose()
