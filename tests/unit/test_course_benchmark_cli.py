from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from paper_reviewer.config import load_rubric
from paper_reviewer.domain.course_assessment import CourseDocumentChecks
from paper_reviewer.domain.document import DocumentBlock, DocumentInfo
from paper_reviewer.ports.model import ModelRequest, ModelResponse

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("valid_count", [29, 30])
def test_freeze_uses_at_least_thirty_valid_scores_and_retains_pending_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valid_count: int,
) -> None:
    spec = importlib.util.spec_from_file_location(
        "benchmark_test_cli", ROOT / "scripts/course_benchmark.py"
    )
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    development = tmp_path / "development"
    development.mkdir()
    rubric = load_rubric(ROOT / "configs/rubrics/ai_intro_course_v1.yaml")
    (development / "evaluation-version.json").write_text(
        json.dumps({"rubric": rubric.model_dump(mode="json")}),
        encoding="utf-8",
    )
    for index in range(40):
        row = {
            "id": index,
            "teacher_score": 85,
            "suggested_score": 80 if index < valid_count else None,
            "review_status": "ready" if index < valid_count else "pending_review",
        }
        (development / f"development-{index:03}-1.json").write_text(
            json.dumps(row), encoding="utf-8"
        )
    destination = tmp_path / "calibrated.yaml"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "course_benchmark.py",
            "freeze",
            "--development",
            str(development),
            "--destination",
            str(destination),
        ],
    )
    if valid_count < 30:
        with pytest.raises(ValueError, match="at least 30"):
            cli.main()
        assert not destination.exists()
    else:
        cli.main()
        calibrated = load_rubric(destination)
        assert calibrated.course_scoring
        assert calibrated.course_scoring.development_sample_count == 30
        assert calibrated.course_scoring.interval_half_width == 5
        evidence = json.loads(
            destination.with_suffix(".calibration.json").read_text(encoding="utf-8")
        )
        assert evidence["pending_development_ids"] == list(range(30, 40))
        assert len(evidence["development_result_hashes"]) == 40


def test_five_paper_runner_scores_only_selected_inputs_and_preserves_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import course_benchmark as benchmark
    import course_smoke_five as smoke

    dataset = tmp_path / "dataset"
    dataset.mkdir()
    sample_scores = (68, 78, 84, 85, 95)
    expected = dict(zip(smoke.SAMPLE_IDS, (75, None, 84, 86, 90), strict=True))
    records = []
    for sample_id, teacher_score in [
        *zip(smoke.SAMPLE_IDS, sample_scores, strict=True),
        (222, 77),
    ]:
        text = f"匿名正文 {sample_id}"
        filename = f"{sample_id:03}.txt"
        (dataset / filename).write_text(text, encoding="utf-8")
        records.append(
            {
                "id": sample_id,
                "input_path": filename,
                "input_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "split": "development",
                "band": "fixture",
                "warnings": [],
                "score": teacher_score,
            }
        )
    manifest = json.dumps({"records": records})
    (dataset / "manifest.json").write_text(manifest, encoding="utf-8")
    (dataset / "manifest.sha256").write_text(
        hashlib.sha256(manifest.encode()).hexdigest(), encoding="utf-8"
    )

    scored_ids = []

    async def assess(model, rubric, row, text):
        assert set(row) == {"warnings"}
        assert rubric.course_scoring.dimension_scale == "anchored"
        sample_id = int(text.rsplit(" ", 1)[1])
        scored_ids.append(sample_id)
        score = expected[sample_id]
        return {
            "suggested_score": score,
            "total_score": score,
            "review_status": "pending_review" if score is None else "ready",
            "review_reasons": ["图表需核对原页"] if score is None else [],
        }

    async def close():
        pass

    snapshot = SimpleNamespace(
        provider_ref="fixture",
        model="test-model",
        base_url="",
        protocol="",
        model_dump=lambda **kwargs: {"model": "test-model"},
    )
    providers = SimpleNamespace(
        resolve=lambda ref: SimpleNamespace(default_model="test-model"),
        snapshot=lambda ref, model: snapshot,
        get_api_key=lambda ref: "fixture-only",
    )
    monkeypatch.setattr(benchmark, "ReviewApplicationService", lambda: SimpleNamespace(
        providers=providers
    ))
    monkeypatch.setattr(benchmark, "create_model_adapter", lambda *args, **kw: SimpleNamespace(
        close=close
    ))
    monkeypatch.setattr(benchmark, "assess", assess)
    output = tmp_path / "results"
    monkeypatch.setattr(
        sys, "argv",
        ["course_smoke_five.py", "--dataset", str(dataset), "--output", str(output),
         "--provider", "fixture"],
    )
    assert smoke.main() == 0
    assert scored_ids == list(smoke.SAMPLE_IDS)
    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    assert summary["sample_count"] == 5
    assert summary["scored"] == 4
    assert summary["within_five"] == 3
    assert summary["mae"] == 3.25
    assert summary["matched_baseline"]["mae"] == 7
    assert summary["cases"][1]["suggested_score"] is None
    assert "图表需核对原页" in (output / "summary.md").read_text(encoding="utf-8")

    assert smoke.main() == 0
    assert scored_ids == list(smoke.SAMPLE_IDS)


@pytest.mark.asyncio
async def test_structured_assessment_reuses_provenance_checked_annotation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import course_benchmark as benchmark

    from paper_reviewer.application.course_structure import (
        COURSE_STRUCTURE_SECTIONS,
        PreparedCourseStructure,
    )
    from paper_reviewer.application.course_structure_model import CourseStructureAnnotation
    from paper_reviewer.domain.document import DocumentBlock, DocumentInfo

    body = DocumentBlock.create(
        document_id="fixture", page=1, paragraph_number=4, text="学生原文，说明课程问题。"
    )
    prepared = PreparedCourseStructure(
        document=DocumentInfo(
            document_id="fixture",
            source_path="course-paper.docx",
            sha256="a" * 64,
            page_count=1,
            source_format="docx",
        ),
        blocks=[body],
        sections={
            role: [body.block_id] if role == "body" else [] for role in COURSE_STRUCTURE_SECTIONS
        },
        source_sha256="a" * 64,
        warnings=[],
        extraction_issues={},
        bibliography_status="confirmed_missing",
    )
    rubric = load_rubric(ROOT / "configs/rubrics/ai_intro_course_v1.yaml")
    annotated = 0

    async def annotate(model, item):
        nonlocal annotated
        assert item is prepared
        annotated += 1
        return CourseStructureAnnotation(
            sections=prepared.sections,
            bibliography_status="confirmed_missing",
            mode="fallback",
        )

    async def score(model, configured_rubric, document, blocks, checks, **kwargs):
        assert configured_rubric is rubric
        assert document.source_path == "course-paper.docx"
        assert checks.bibliography_status == "confirmed_missing"
        assert [block.text for block in blocks] == [body.text]
        assert kwargs["headings"] == []
        assert "段号" in kwargs["locations"]
        return {"review_status": "ready"}

    monkeypatch.setattr(benchmark, "annotate_course_structure", annotate)
    monkeypatch.setattr(benchmark, "assess_blocks", score)
    artifact = tmp_path / "structure-089-1.json"
    first = await benchmark.assess_structured(None, rubric, prepared, artifact)
    second = await benchmark.assess_structured(None, rubric, prepared, artifact)
    assert first == second == {
        "review_status": "ready",
        "structure_artifact": artifact.name,
        "structure_mode": "fallback",
    }
    assert annotated == 1
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    assert payload["source_blocks"][0]["paragraph_number"] == 4
    assert payload["source_sha256"] == prepared.source_sha256

    payload["annotation"]["sections"]["body"] = []
    artifact.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="does not match original"):
        await benchmark.assess_structured(None, rubric, prepared, artifact)


@pytest.mark.asyncio
@pytest.mark.parametrize("covers_both", [True, False])
async def test_saved_reviews_recheck_only_blocked_dimension_and_keep_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, covers_both: bool
) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import course_benchmark as benchmark

    from paper_reviewer.application.review_planner import build_review_plan
    from paper_reviewer.domain.course_assessment import CourseDocumentChecks
    from paper_reviewer.domain.document import DocumentBlock, DocumentInfo
    from paper_reviewer.domain.evidence import EvidenceRef
    from paper_reviewer.domain.review import ReviewerResult, ReviewFinding, ScoreProposal

    rubric = load_rubric(benchmark.RUBRIC)
    assert rubric.course_scoring is not None
    rubric.course_scoring.dimension_scale = "anchored-three-point"
    profile = benchmark.load_review_profile(benchmark.PROFILE)
    plan = build_review_plan(rubric, profile)
    document = DocumentInfo(
        document_id="test", source_path="anonymous.docx", sha256="a" * 64,
        page_count=1, source_format="docx",
    )
    block = DocumentBlock.create(
        document_id="test", page=1, paragraph_number=2,
        text="原文分别讨论两项需要独立论证的主张。",
    )
    evidence = EvidenceRef(
        evidence_id=block.block_id, kind="paper", block_id=block.block_id,
        page=1, quote=block.text,
    )
    target = "argument_evidence"
    reviewer_id = "argumentation-reviewer"
    ids = [f"{reviewer_id}-F2", f"{reviewer_id}-F3"]
    saved = []
    for assignment in plan.assignments:
        owner = assignment.reviewer.reviewer_id
        findings = (
            [
                ReviewFinding(
                    finding_id=key, reviewer_id=owner, dimension_id=target,
                    primary_dimension_id=target, issue_code="argument_support",
                    severity="minor", confidence=0.9, claim=f"独立论证问题 {i}",
                    rationale="有原文依据", recommendation="补足推理",
                    affects_score=True, observation_kind="issue", paper_evidence=[evidence],
                )
                for i, key in enumerate(ids)
            ]
            if owner == reviewer_id else []
        )
        saved.append(ReviewerResult(
            reviewer_id=owner, summary="原评阅",
            dimension_scores={
                key: ScoreProposal(
                    score=85, explanation="依据原文达到锚点。",
                    anchor_label="良好（85–89）", paper_evidence=[evidence],
                )
                for key in assignment.dimension_ids if key != target
            },
            findings=findings,
            pending_dimensions={target: "原评分漏绑"} if owner == reviewer_id else {},
        ))
    checked = []

    async def recheck(**kwargs):
        checked.extend(d.dimension_id for d in kwargs["dimensions"])
        context = kwargs["score_repair_context"]
        assert context["rebuild_evidence"] == []
        assert context["fixed_scoring_issues"] == {target: ids}
        proposal = ScoreProposal(
            score=82, explanation="复评候选。", anchor_label="良好（80–84）",
            paper_evidence=[evidence],
            finding_ids=ids if covers_both else [],
            issue_impacts={
                key: "使相关结论缺少推理支撑"
                for key in (ids if covers_both else ["1"])
            },
        )
        return ReviewerResult(
            reviewer_id=reviewer_id, summary="复评", findings=[],
            dimension_scores={target: proposal} if covers_both else {},
            pending_dimensions={} if covers_both else {target: "缺少序号：2"},
            rejected_dimension_scores={} if covers_both else {target: proposal},
        )

    monkeypatch.setattr(benchmark, "run_reviewer", recheck)
    result = await benchmark.assess_blocks(
        None, rubric, document, [block], CourseDocumentChecks(
            bibliography_status="confirmed_missing",
        ), text=block.text, locations="Word段号", headings=[], initial_results=saved,
    )
    assert checked == [target]
    trace = result["score_rechecks"][target]
    assert trace["fixed_finding_ids"] == ids
    assert trace["rechecked_candidate"]["score"] == 82
    if covers_both:
        assert result["review_status"] == "ready"
        assert result["rejected_score_proposals"] == {}
        assert result["total_score"] == 84.4
    else:
        assert result["review_status"] == "pending_review"
        assert result["total_score"] is None
        assert result["rejected_score_proposals"][target]["issue_impacts"] == {
            "1": "使相关结论缺少推理支撑",
        }
        assert result["scoring_validation"][target] == ["缺少序号：2"]
    accepted = {
        key: score["score"]
        for review in result["reviews"]
        for key, score in review["dimension_scores"].items()
        if key != target
    }
    assert accepted == {dimension.dimension_id: 85 for dimension in rubric.dimensions
                        if dimension.dimension_id != target}


COURSE_OWNERS = {
    "course-requirements-reviewer": ("task_completion", "course_knowledge_application"),
    "argumentation-reviewer": ("argument_evidence", "structure_logic"),
    "writing-norms-reviewer": ("writing_expression", "citation_format"),
}
COURSE_DIMENSIONS = tuple(key for keys in COURSE_OWNERS.values() for key in keys)


def _course_candidate(score: int = 85, **fields: Any) -> dict[str, Any]:
    return {
        "score": score,
        "anchor_label": "良好（85–89）" if score >= 85 else "良好（80–84）",
        "explanation": "原文围绕清楚的主线展开，论述了课程案例的实际表现。",
        **fields,
    }


def _course_finding(
    reviewer: str, key: str, block: DocumentBlock, *, scoring: bool, **fields: Any,
) -> dict[str, Any]:
    return {
        "finding_id": f"obs-{key}",
        "reviewer_id": reviewer,
        "dimension_id": key,
        "primary_dimension_id": key,
        "issue_code": "observation",
        "severity": "minor" if scoring else "suggestion",
        "confidence": 0.9,
        "claim": f"针对该分项的原文观察 {key}",
        "rationale": "第二个原文块给出课程案例和分析。",
        "recommendation": "区分案例细节与评价。",
        "affects_score": scoring,
        "observation_kind": "issue" if scoring else "strength",
        "paper_evidence": [{
            "kind": "paper",
            "evidence_id": block.block_id,
            "block_id": block.block_id,
        }],
        **fields,
    }


class BenchmarkReviewModel:
    def __init__(
        self,
        initial: dict[str, dict[str, Any]],
        repaired: dict[str, dict[str, Any]],
        finding_block: DocumentBlock,
        pending: dict[str, str] | None = None,
        repaired_findings: list[dict[str, Any]] | None = None,
    ) -> None:
        self.initial = initial
        self.repaired = repaired
        self.finding_block = finding_block
        self.pending = pending or {}
        self.repaired_findings = repaired_findings or []
        self.requests: list[dict[str, Any]] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        payload = json.loads(request.messages[1].content or "{}")
        self.requests.append(payload)
        reviewer = payload["reviewer_id"]
        assigned = payload["exact_anchor_labels"].keys()
        assert set(assigned) <= set(COURSE_OWNERS[reviewer])
        is_repair = "score_consistency_repair" in payload
        proposals = self.repaired if is_repair else self.initial
        pending = {} if is_repair else {key: self.pending[key] for key in assigned & self.pending}
        scored = assigned - pending.keys()
        findings = (
            [f for f in self.repaired_findings if f["dimension_id"] in assigned]
            if is_repair
            else [
                _course_finding(
                    reviewer, key, self.finding_block, scoring=proposals[key]["score"] < 85,
                )
                for key in sorted(scored)
            ]
        )
        return ModelResponse(content=json.dumps({
            "reviewer_id": reviewer,
            "summary": "按分项观察原文。",
            "findings": findings,
            "dimension_scores": {key: proposals[key] for key in sorted(scored)},
            "pending_dimensions": pending,
        }))


@pytest.fixture
def benchmark_source(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import course_benchmark as benchmark

    rubric = load_rubric(benchmark.RUBRIC)
    assert rubric.course_scoring is not None
    rubric.course_scoring.dimension_scale = "anchored-three-point"
    document = DocumentInfo(
        document_id="paper-129-fixture", source_path="anonymous.docx",
        sha256="a" * 64, page_count=1, source_format="docx",
    )
    blocks = [
        DocumentBlock.create(
            document_id=document.document_id, page=1, paragraph_number=paragraph,
            text=source,
        )
        for paragraph, source in (
            (16, "引言明确提出本文将讨论教学问题。"),
            (77, "结论回应引言，并结合课程案例解释教学判断。"),
        )
    ]
    return benchmark, rubric, document, blocks


def _accepted_proposals(result: dict[str, Any]) -> dict[str, Any]:
    return {
        key: proposal
        for review in result["reviews"]
        for key, proposal in review["dimension_scores"].items()
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("repair_evidence", [False, True])
async def test_benchmark_accepts_default_anchored_scores_without_binding(
    benchmark_source, repair_evidence: bool,
):
    benchmark, _, document, blocks = benchmark_source
    rubric = load_rubric(benchmark.RUBRIC)
    initial = {key: _course_candidate(evidence_slots=["2"]) for key in COURSE_DIMENSIONS}
    initial["argument_evidence"] = _course_candidate(83, evidence_slots=["2"])
    initial["writing_expression"] = _course_candidate(84, evidence_slots=["2"])
    replacements = {}
    if repair_evidence:
        initial["argument_evidence"].pop("evidence_slots")
        replacements["argument_evidence"] = _course_candidate(evidence_slots=["2"])
    model = BenchmarkReviewModel(initial, replacements, blocks[1])

    result = await benchmark.assess_blocks(
        model, rubric, document, blocks, CourseDocumentChecks(
            bibliography_status="confirmed_missing",
        ), text="匿名课程论文", locations="Word 段号", headings=[],
    )

    assert len(model.requests) == (4 if repair_evidence else 3)
    assert result["review_status"] == "ready"
    assert result["total_score"] == 84.5
    assert result["suggested_score"] == 85
    if repair_evidence:
        repaired = result["score_rechecks"]["argument_evidence"]
        assert repaired["mode"] == "evidence_only"
        assert repaired["accepted"]
    else:
        assert result["score_rechecks"] == {}
    accepted = _accepted_proposals(result)
    assert accepted["argument_evidence"]["score"] == 83
    assert accepted["writing_expression"]["score"] == 84


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_task_judgment", [False, True])
async def test_benchmark_repairs_six_missing_references_by_original_owner(
    benchmark_source, replace_task_judgment: bool
):
    benchmark, rubric, document, blocks = benchmark_source
    task, knowledge = COURSE_OWNERS["course-requirements-reviewer"]
    initial = {key: _course_candidate() for key in COURSE_DIMENSIONS}
    initial[task] = _course_candidate(87)
    initial[knowledge] = _course_candidate(83, finding_ids=[f"obs-{knowledge}"])
    repaired = {key: _course_candidate(evidence_slots=[2]) for key in COURSE_DIMENSIONS}
    repaired[task]["explanation"] = "第二段仅概括了实践过程，仍达到任务要求。"
    if replace_task_judgment:
        repaired[task]["reassessment_reason"] = "核对第二段后确认原观察高估了论述深度。"
    repaired[knowledge] = _course_candidate(
        81, band_position="middle", evidence_slots=["2"], finding_ids=[f"obs-{knowledge}"]
    )
    model = BenchmarkReviewModel(initial, repaired, blocks[1])

    result = await benchmark.assess_blocks(
        model, rubric, document, blocks, CourseDocumentChecks(
            bibliography_status="confirmed_missing",
        ), text="匿名课程论文", locations="Word 段号", headings=[],
    )

    assert len(model.requests) == 6
    initial_requests = model.requests[:3]
    assert all("score_consistency_repair" not in prompt for prompt in initial_requests)
    assert [item["source_ordinal"] for item in initial_requests[0]["complete_anonymous_paper"]] == [
        "1", "2",
    ]
    repairs = {
        prompt["reviewer_id"]: prompt["score_consistency_repair"]["targeted_score_repairs"]
        for prompt in model.requests[3:]
    }
    assert {owner: set(items) for owner, items in repairs.items()} == {
        owner: set(keys) for owner, keys in COURSE_OWNERS.items()
    }
    assert {key: info["mode"] for items in repairs.values() for key, info in items.items()} == {
        key: "rescore" if key == knowledge else "evidence_only" for key in COURSE_DIMENSIONS
    }
    task_repair = repairs["course-requirements-reviewer"][task]
    assert task_repair["candidate"]["score"] == 87
    assert "2" in task_repair["preferred_evidence_slots"]
    course_repair_context = next(
        prompt["score_consistency_repair"] for prompt in model.requests[3:]
        if prompt["reviewer_id"] == "course-requirements-reviewer"
    )
    assert [item["finding_id"] for item in course_repair_context["findings"]] == [
        f"obs-{knowledge}"
    ]
    assert course_repair_context["non_scoring_observations"] == [
        {"dimension_id": task, "claim": f"针对该分项的原文观察 {task}"}
    ]
    assert result["score_rechecks"][task]["initial_candidate"]["score"] == 87
    assert result["score_rechecks"][knowledge]["initial_candidate"]["score"] == 83
    assert result["score_repair_failures"] == []
    assert result["review_status"] == "ready"
    assert result["total_score"] == (84.25 if replace_task_judgment else 84.75)
    assert result["suggested_score"] == (84 if replace_task_judgment else 85)
    accepted = _accepted_proposals(result)
    expected_task = repaired[task] if replace_task_judgment else initial[task]
    assert accepted[task]["score"] == expected_task["score"]
    assert accepted[task]["explanation"] == expected_task["explanation"]
    assert accepted[knowledge]["score"] == 82
    assert accepted[knowledge]["model_score"] == 81
    assert all(
        proposal["paper_evidence"][0]["block_id"] == blocks[1].block_id
        and proposal["paper_evidence"][0]["quote"] == blocks[1].text
        and proposal["paper_evidence"][0]["page"] == blocks[1].page
        for proposal in accepted.values()
    )


@pytest.mark.asyncio
async def test_benchmark_retains_valid_evidence_and_siblings_after_failed_repair(benchmark_source):
    benchmark, rubric, document, blocks = benchmark_source
    affected = "writing_expression"
    unreadable = "course_knowledge_application"
    known_ref = {
        "kind": "paper", "evidence_id": blocks[1].block_id, "block_id": blocks[1].block_id,
    }
    initial = {key: _course_candidate(evidence_slots=["2"]) for key in COURSE_DIMENSIONS}
    initial["structure_logic"] = _course_candidate(paper_evidence=[known_ref])
    initial[affected] = _course_candidate(
        87, evidence_slots=["1", "999"], paper_evidence=[known_ref],
    )
    missing_source = "第 4 页图表读取不清，请核对原稿。"
    second_response = {affected: _course_candidate(evidence_slots=[])}
    model = BenchmarkReviewModel(initial, second_response, blocks[1])

    result = await benchmark.assess_blocks(
        model, rubric, document, blocks, CourseDocumentChecks(
            bibliography_status="confirmed_missing",
            extraction_issues={unreadable: [missing_source]},
        ), text="匿名课程论文", locations="Word 段号", headings=[],
    )

    assert len(model.requests) == 4
    assert all(unreadable not in prompt["exact_anchor_labels"] for prompt in model.requests)
    repair_prompt = model.requests[-1]
    assert repair_prompt["reviewer_id"] == "writing-norms-reviewer"
    assert set(repair_prompt["exact_anchor_labels"]) == {affected}
    repair = repair_prompt["score_consistency_repair"]["targeted_score_repairs"][affected]
    assert set(repair["preferred_evidence_slots"]) == {"1", "2"}
    trace = result["score_rechecks"][affected]
    assert trace["initial_candidate"]["score"] == 87
    assert any("999" in message for message in trace["initial_validation"])
    assert result["extraction_issues"] == {unreadable: [missing_source]}
    assert result["review_status"] == "pending_review"
    assert result["total_score"] is None
    accepted = _accepted_proposals(result)
    assert set(accepted) == set(COURSE_DIMENSIONS) - {affected, unreadable}
    assert all(proposal["score"] == 85 for proposal in accepted.values())
    writing = next(
        review for review in result["reviews"] if review["reviewer_id"] == "writing-norms-reviewer"
    )
    finding = next(f for f in writing["findings"] if f["dimension_id"] == affected)
    assert finding["paper_evidence"][0]["block_id"] == blocks[1].block_id


@pytest.mark.asyncio
async def test_benchmark_rescores_model_deferral_without_extraction_failure(benchmark_source):
    benchmark, rubric, document, blocks = benchmark_source
    target = "argument_evidence"
    scores = {key: _course_candidate(evidence_slots=["2"]) for key in COURSE_DIMENSIONS}
    model = BenchmarkReviewModel(
        scores,
        {target: scores[target]},
        blocks[1],
        pending={target: "本次暂未给出评分。"},
    )

    result = await benchmark.assess_blocks(
        model, rubric, document, blocks, CourseDocumentChecks(
            bibliography_status="confirmed_missing",
        ), text="匿名课程论文", locations="Word 段号", headings=[],
    )

    assert len(model.requests) == 4
    repair = model.requests[-1]
    assert repair["reviewer_id"] == "argumentation-reviewer"
    assert set(repair["exact_anchor_labels"]) == {target}
    assert result["score_rechecks"][target]["mode"] == "rescore"
    assert result["score_rechecks"][target]["initial_candidate"] is None
    assert result["review_status"] == "ready"
    assert result["total_score"] == 85


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("echo_original", "add_unbound"), [(True, False), (False, True), (True, True)],
)
async def test_benchmark_rescore_keeps_verified_finding_bindings(
    benchmark_source, echo_original: bool, add_unbound: bool,
):
    benchmark, rubric, document, blocks = benchmark_source
    target = "structure_logic"
    owner = "argumentation-reviewer"
    original = _course_finding(owner, target, blocks[1], scoring=True)
    initial = {key: _course_candidate(evidence_slots=["2"]) for key in COURSE_DIMENSIONS}
    initial[target] = _course_candidate(
        83, finding_ids=[original["finding_id"]], evidence_slots=["2"],
    )
    additional = _course_finding(
        owner, target, blocks[0], scoring=True,
        finding_id="new-bound-structure-issue", claim="引言的任务顺序没有说明展开关系。",
    )
    repaired_findings = [additional]
    if echo_original:
        repaired_findings.append(_course_finding(
            owner, target, blocks[0], scoring=True, claim="重新表述了原先的问题。",
        ))
    if add_unbound:
        repaired_findings.append(_course_finding(
            owner, target, blocks[0], scoring=True,
            finding_id="extra-unbound-structure-issue", claim="附带提出的另一条结构意见。",
        ))
    expected_ids = [original["finding_id"], additional["finding_id"]]
    model = BenchmarkReviewModel(
        initial,
        {target: _course_candidate(82, evidence_slots=["1", "2"], finding_ids=expected_ids)},
        blocks[1],
        repaired_findings=repaired_findings,
    )

    result = await benchmark.assess_blocks(
        model, rubric, document, blocks, CourseDocumentChecks(
            bibliography_status="confirmed_missing",
        ), text="匿名课程论文", locations="Word 段号", headings=[],
    )

    assert len(model.requests) == 4
    assert result["score_rechecks"][target]["mode"] == "rescore"
    assert result["review_status"] == "ready"
    assert result["total_score"] == 84.55
    accepted = _accepted_proposals(result)
    assert accepted[target]["finding_ids"] == expected_ids
    findings = {
        f["finding_id"]: f for review in result["reviews"] for f in review["findings"]
        if f["dimension_id"] == target
    }
    assert set(findings) == set(expected_ids)
    preserved = findings[original["finding_id"]]
    assert preserved["claim"] == original["claim"]
    assert preserved["paper_evidence"][0]["block_id"] == blocks[1].block_id


@pytest.mark.asyncio
async def test_benchmark_repair_can_resubmit_truncated_json(benchmark_source):
    benchmark, rubric, document, blocks = benchmark_source
    target = "task_completion"
    initial = {key: _course_candidate(evidence_slots=["2"]) for key in COURSE_DIMENSIONS}
    initial[target].pop("evidence_slots")
    limits: list[int] = []

    class TruncatedRepair(BenchmarkReviewModel):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            payload = json.loads(request.messages[1].content or "{}")
            if "score_consistency_repair" in payload:
                if request.forced_tool_name is None:
                    return ModelResponse()
                limits.append(request.max_output_tokens)
                if len(limits) == 1:
                    return ModelResponse(
                        finish_reason="length", response_status="incomplete",
                        incomplete_reason="max_output_tokens",
                    )
            return await super().complete(request)

    model = TruncatedRepair(initial, {target: _course_candidate(evidence_slots=["2"])}, blocks[1])
    result = await benchmark.assess_blocks(
        model, rubric, document, blocks, CourseDocumentChecks(
            bibliography_status="confirmed_missing",
        ), text="匿名课程论文", locations="Word 段号", headings=[],
    )

    assert limits == [32_768, 65_536]
    assert set(result["score_rechecks"]) == {target}
    assert result["score_rechecks"][target]["accepted"]
    assert result["suggested_score"] == 85
