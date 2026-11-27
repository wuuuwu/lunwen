"""Reproducible offline course calibration. Run with --help for commands."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import yaml

from paper_reviewer.adapters.models.factory import create_model_adapter
from paper_reviewer.agents.reviewer import run_reviewer
from paper_reviewer.application.course_benchmark import (
    claim_blind_access,
    evaluation_metrics,
    interval_half_width,
    load_manifest,
    prepare_manifest,
    score_band,
    stability_sample,
)
from paper_reviewer.application.course_extraction import (
    CourseExtractionResult,
    extract_course_document,
    validate_course_extraction,
)
from paper_reviewer.application.course_extraction_input import (
    CourseExtractionInput,
    load_course_extraction_input,
)
from paper_reviewer.application.course_extraction_view import build_extracted_review_view
from paper_reviewer.application.course_scoring import (
    accept_targeted_course_repair,
    apply_course_repair,
    consolidate_course_reviews,
    course_dimensions_needing_fresh_evidence,
    course_extraction_review_reasons,
    course_score_rule_errors,
    score_summary,
    withhold_invalid_course_scores,
)
from paper_reviewer.application.course_structure import (
    PreparedCourseStructure,
    build_structured_course_checks,
)
from paper_reviewer.application.course_structure_model import (
    CourseStructureAnnotation,
    annotate_course_structure,
    validate_cached_course_structure,
)
from paper_reviewer.application.document_checks import build_course_document_checks
from paper_reviewer.application.review_planner import (
    ReviewAssignment,
    ReviewPlan,
    build_review_plan,
)
from paper_reviewer.application.service import ReviewApplicationService
from paper_reviewer.config import load_review_profile, load_rubric, stable_config_hash
from paper_reviewer.domain.course_assessment import CourseDocumentChecks
from paper_reviewer.domain.document import DocumentBlock, DocumentInfo
from paper_reviewer.domain.review import ReviewerResult, ScoreProposal
from paper_reviewer.domain.rubric import RubricProfile
from paper_reviewer.validation.audits import audit_reviews
from paper_reviewer.validation.scoring import aggregate_scores

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "configs/review_profiles/course_paper_reviewers_v1.yaml"
RUBRIC = ROOT / "configs/rubrics/ai_intro_course_v1.yaml"
StructuredCourseInput = CourseExtractionInput | PreparedCourseStructure | str
AI_STRUCTURE_ARTIFACT_FORMAT = "course-ai-extraction-3"


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def code_hash() -> str:
    digest = hashlib.sha256()
    for path in sorted((ROOT / "src/paper_reviewer").rglob("*.py")):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(path.read_bytes())
    for path in sorted((ROOT / "src/paper_reviewer/agents/prompts").glob("*.txt")):
        digest.update(path.read_bytes())
    digest.update(Path(__file__).read_bytes())
    return digest.hexdigest()


def paper_type(text: str) -> str:
    if any(word in text for word in ("亲身体验", "实践流程", "问卷", "工具体验", "实操")):
        return "实践体验或混合"
    if "Transformer" in text and "预训练" in text:
        return "技术综述或混合"
    if "伦理" in text or "批判" in text:
        return "思辨讨论或混合"
    return "应用分析或混合"


async def assess(
    model: Any,
    rubric: RubricProfile,
    row: dict[str, Any],
    text: str,
) -> dict[str, Any]:
    # This function receives only anonymous text; labels are appended by the
    # caller AFTER inference and are never included in prompts or document paths.
    digest = hashlib.sha256(text.encode()).hexdigest()
    blocks = [
        DocumentBlock.create(document_id=digest[:24], page=i + 1, text=line)
        for i, line in enumerate(text.splitlines())
        if line.strip()
    ]
    doc = DocumentInfo(
        document_id=digest[:24],
        source_path="anonymous.pdf",
        sha256=digest,
        title=blocks[0].text,
        visible_title=blocks[0].text,
        visible_title_block_ids=[blocks[0].block_id],
        page_count=len(text.splitlines()),
    )
    checks, blocks = build_course_document_checks(blocks, doc)
    checks.warnings.extend(row.get("warnings", []))
    checks.warnings.append(
        "本次为匿名文本离线评分：page 对应提取文本的行号。"
        "需要回看原件时写明章节、图表编号或文末位置，不得把文本行号称为原稿页码。"
    )
    return await assess_blocks(
        model, rubric, doc, blocks, checks, text=text,
        locations="page字段为离线文本行号，不代表原稿页码",
    )


def _score_candidate(proposal: ScoreProposal) -> dict[str, Any]:
    snapshot = proposal.model_dump(
        mode="json",
        include={
            "score", "model_score", "band_position", "anchor_label", "explanation",
            "finding_ids", "issue_impacts", "evidence_slots", "reassessment_reason",
        },
        exclude_none=True,
    )
    snapshot["evidence_block_ids"] = [ref.block_id for ref in proposal.paper_evidence]
    return snapshot


async def _targeted_score_repairs(
    rubric: RubricProfile,
    plan: ReviewPlan,
    results: list[ReviewerResult],
    checks: CourseDocumentChecks,
    errors: dict[str, list[str]],
    recheck: Callable[
        [ReviewAssignment, list[str], dict[str, object]], Awaitable[ReviewerResult]
    ],
) -> tuple[list[ReviewerResult], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Give each original reviewer one chance to complete only its blocked scores."""
    extraction = course_extraction_review_reasons(checks)
    trace: dict[str, dict[str, Any]] = {}
    failures: list[dict[str, Any]] = []
    jobs: list[tuple[ReviewAssignment, list[str], dict[str, object]]] = []
    for result, assignment in zip(results, plan.assignments, strict=True):
        requests: dict[str, dict[str, Any]] = {}
        dispatch_errors: dict[str, list[str]] = {}
        reviewer_id = assignment.reviewer.reviewer_id
        for key in sorted((set(assignment.dimension_ids) & errors.keys()) - extraction.keys()):
            candidate = (
                result.dimension_scores.get(key) or result.rejected_dimension_scores.get(key)
            )
            evidence_errors = result.score_evidence_errors.get(key, [])
            rule_errors = (
                course_score_rule_errors(rubric, results, reviewer_id, key, candidate)
                if candidate is not None else []
            )
            observation_error = any(
                detail.startswith("评分问题的原文或来源校验失败") for detail in evidence_errors
            )
            only_evidence = (
                candidate is not None
                and evidence_errors
                and not rule_errors
                and not observation_error
            )
            mode = "evidence_only" if only_evidence else "rescore"
            same_dimension_refs = [
                ref
                for finding in result.findings
                if finding.dimension_id == key and not finding.needs_human_check
                for ref in finding.paper_evidence
            ]
            candidate_refs = candidate.paper_evidence if candidate is not None else []
            preferred_blocks = list(dict.fromkeys(
                ref.block_id
                for ref in (*candidate_refs, *same_dimension_refs)
                if ref.block_id is not None
            ))
            requests[key] = {"mode": mode, "preferred_block_ids": preferred_blocks}
            if mode == "evidence_only" and candidate is not None:
                requests[key]["candidate"] = candidate.model_dump(mode="json")
            dispatch_errors[key] = list(dict.fromkeys([
                *errors[key], *evidence_errors, *rule_errors,
            ]))
            trace[key] = {
                "initial_candidate": _score_candidate(candidate) if candidate is not None else None,
                "initial_validation": dispatch_errors[key],
                "fixed_finding_ids": None,
                "mode": mode,
                "reviewer_id": reviewer_id,
                "accepted": False,
            }
        if requests:
            observations = [
                finding for finding in result.findings if finding.dimension_id in requests
            ]
            scoring_findings = [
                finding for finding in observations
                if finding.affects_score and finding.primary_dimension_id == finding.dimension_id
            ]
            jobs.append((
                assignment,
                list(requests),
                {
                    "errors": dispatch_errors,
                    "findings": [finding.model_dump(mode="json") for finding in scoring_findings],
                    "non_scoring_observations": [
                        {"dimension_id": finding.dimension_id, "claim": finding.claim}
                        for finding in observations if finding not in scoring_findings
                    ],
                    "rebuild_evidence": [
                        key for key, request in requests.items() if request["mode"] == "rescore"
                    ],
                    "targeted_score_repairs": requests,
                },
            ))

    # All agents see the same validated initial observations. Apply results in
    # assignment order so cross-dimension ownership checks remain deterministic.
    outcomes = await asyncio.gather(
        *(recheck(assignment, affected, context) for assignment, affected, context in jobs),
        return_exceptions=True,
    )
    for (assignment, affected, _), repaired in zip(jobs, outcomes, strict=True):
        if isinstance(repaired, BaseException):
            if not isinstance(repaired, Exception):
                raise repaired
            failures.append({
                "dimensions": affected,
                "error_type": type(repaired).__name__,
                "validation_detail": str(repaired)[:2000]
                if type(repaired).__name__ == "InvalidAgentOutput" else "",
            })
        for key in affected:
            record = trace[key]
            if isinstance(repaired, Exception):
                messages = [f"补评调用未完成（{type(repaired).__name__}）。"]
            else:
                proposal = repaired.dimension_scores.get(key)
                rejected = repaired.rejected_dimension_scores.get(key)
                submitted = proposal or rejected
                record["rechecked_candidate"] = (
                    _score_candidate(submitted) if submitted is not None else None
                )
                preserve = record["mode"] == "evidence_only" and not (
                    proposal and (proposal.reassessment_reason or "").strip()
                )
                if details := repaired.score_evidence_errors.get(key):
                    messages = list(dict.fromkeys(details))
                else:
                    results, messages = accept_targeted_course_repair(
                        rubric, results, repaired, checks, key, preserve_findings=preserve
                    )
            if not messages:
                record["accepted"] = True
                continue
            record["recheck_pending"] = " ".join(messages)
            owner = next(
                item for item in results if item.reviewer_id == assignment.reviewer.reviewer_id
            )
            removed = owner.dimension_scores.pop(key, None)
            if removed is not None:
                owner.rejected_dimension_scores.setdefault(key, removed)
            owner.pending_dimensions[key] = record["recheck_pending"]
    return results, trace, failures


async def assess_blocks(
    model: Any,
    rubric: RubricProfile,
    doc: DocumentInfo,
    blocks: list[DocumentBlock],
    checks: CourseDocumentChecks,
    *,
    text: str,
    locations: str,
    headings: list[dict[str, Any]] | None = None,
    initial_results: list[ReviewerResult] | None = None,
) -> dict[str, Any]:
    profile = load_review_profile(PROFILE)
    plan = build_review_plan(rubric, profile)
    dimensions = {d.dimension_id: d for d in rubric.dimensions}
    policy = rubric.course_scoring
    anchored = bool(policy and policy.uses_anchored_scoring)
    score_points = bool(policy and policy.uses_score_points)
    assigned_ids = [key for assignment in plan.assignments for key in assignment.dimension_ids]
    targeted = (
        anchored
        and len(assigned_ids) == len(dimensions)
        and (initial_results is None or not score_points)
    )

    extraction = course_extraction_review_reasons(checks)
    review_options: dict[str, Any] = {}
    if headings is not None:
        review_options["structure_headings"] = headings
    if targeted:
        review_options["course_source_ordinals"] = True

    async def recheck(
        assignment: ReviewAssignment, affected: list[str], context: dict[str, object]
    ) -> ReviewerResult:
        return await run_reviewer(
            run_id=doc.document_id,
            model=model,
            reviewer=assignment.reviewer,
            dimensions=[dimensions[key] for key in affected],
            document=doc,
            blocks=blocks,
            evidence=[],
            scoring_enabled=True,
            # This repairs malformed/truncated JSON within the same agent call.
            max_repairs=1 if targeted else 0,
            require_dimension_scores=True,
            course_policy=policy,
            document_checks=checks,
            score_repair_context=context,
            **review_options,
        )

    async def review(assignment: Any) -> ReviewerResult:
        missing = {
            key: "、".join(extraction[key])
            for key in assignment.dimension_ids if key in extraction
        }
        ready = [dimensions[key] for key in assignment.dimension_ids if key not in missing]
        if not ready:
            return ReviewerResult(
                reviewer_id=assignment.reviewer.reviewer_id,
                summary="分项原文待核对。",
                findings=[],
                pending_dimensions=missing,
            )
        result = await run_reviewer(
            run_id=doc.document_id,
            model=model,
            reviewer=assignment.reviewer,
            dimensions=ready,
            document=doc,
            blocks=blocks,
            evidence=[],
            scoring_enabled=True,
            max_repairs=2,
            require_dimension_scores=True,
            course_policy=policy,
            document_checks=checks,
            **review_options,
        )
        result.pending_dimensions.update(missing)
        return result

    if initial_results is None:
        results = list(await asyncio.gather(*(review(a) for a in plan.assignments)))
    else:
        previously_reviewed = {item.reviewer_id: item for item in initial_results}
        if (
            headings is None
            or len(previously_reviewed) != len(initial_results)
            or set(previously_reviewed) != {a.reviewer.reviewer_id for a in plan.assignments}
        ):
            raise ValueError("saved assessment does not match the structured reviewer plan")
        results = [previously_reviewed[a.reviewer.reviewer_id] for a in plan.assignments]
    first_candidates = {
        key: _score_candidate(value)
        for result in results
        for key, value in result.dimension_scores.items()
    }
    results, errors = consolidate_course_reviews(rubric, results, checks)
    repair_failures = []
    rechecked: set[str] = set()
    recheck_trace: dict[str, dict[str, Any]] = {}
    rejected_rechecks: dict[str, dict[str, Any]] = {}
    if targeted:
        results, recheck_trace, repair_failures = await _targeted_score_repairs(
            rubric, plan, results, checks, errors, recheck
        )
        for key, record in recheck_trace.items():
            if record["accepted"]:
                rechecked.add(key)
            elif candidate := record.get("rechecked_candidate") or record.get("initial_candidate"):
                rejected_rechecks[key] = candidate
    for result, assignment in ([] if targeted else zip(results, plan.assignments, strict=True)):
        candidates = assignment.dimension_ids if anchored else result.dimension_scores
        affected = sorted((set(candidates) & errors.keys()) - extraction.keys())
        if not affected:
            continue
        rebuilt = (
            course_dimensions_needing_fresh_evidence(result, affected)
            if score_points and initial_results is None
            else set()
        )
        repair_context: dict[str, object] = {
            "errors": {key: errors[key] for key in affected},
            "findings": [
                f.model_dump(mode="json")
                for r in results
                for f in r.findings
                if r is not result or f.dimension_id not in rebuilt
            ],
            "rebuild_evidence": sorted(rebuilt),
        }
        if headings is not None and score_points:
            fixed = {
                key: [
                    finding.finding_id
                    for finding in result.findings
                    if finding.affects_score
                    and finding.dimension_id == key
                    and finding.primary_dimension_id == key
                ]
                for key in affected if key not in rebuilt
            }
            repair_context["fixed_scoring_issues"] = fixed
            for key in affected:
                recheck_trace[key] = {
                    "initial_candidate": first_candidates.get(key),
                    "initial_validation": errors[key],
                    "fixed_finding_ids": fixed.get(key),
                }
        try:
            repaired = await recheck(assignment, affected, repair_context)
            for key in affected:
                if key not in recheck_trace:
                    continue
                record = recheck_trace[key]
                proposal = repaired.dimension_scores.get(key)
                rejected = repaired.rejected_dimension_scores.get(key)
                record["rechecked_candidate"] = (
                    _score_candidate(proposal or rejected) if proposal or rejected else None
                )
                if rejected is not None:
                    rejected_rechecks[key] = _score_candidate(rejected)
                if key in repaired.pending_dimensions:
                    record["recheck_pending"] = repaired.pending_dimensions[key]
            apply_course_repair(result, repaired, rebuilt)
            rechecked.update(repaired.dimension_scores)
        except Exception as error:
            repair_failures.append(
                {
                    "dimensions": affected,
                    "error_type": type(error).__name__,
                    "validation_detail": str(error)[:2000]
                    if type(error).__name__ == "InvalidAgentOutput"
                    else "",
                }
            )
    results, errors = consolidate_course_reviews(
        rubric, results, checks, rechecked_dimensions=rechecked
    )
    rejected = dict(rejected_rechecks)
    rejected.update({
        key: _score_candidate(proposal)
        for result in results
        for key, proposal in result.dimension_scores.items()
        if key in errors and key not in extraction
    })
    for key, trace in recheck_trace.items():
        trace["final_validation"] = errors.get(key, [])
    if anchored:
        withhold_invalid_course_scores(results, errors)
    audit = audit_reviews(results=results, rubric=rubric, blocks=blocks, evidence=[])
    reasons = [f"{k}: {';'.join(v)}" for k, v in errors.items()] + audit.errors
    total = aggregate_scores(rubric, results).total_score if not reasons else None
    summary = score_summary(rubric, total, reasons=reasons)
    return {
        "total_score": total,
        **summary.model_dump(mode="json"),
        "paper_type": paper_type(text),
        "location_convention": locations,
        "score_repair_failures": repair_failures,
        **(
            {
                "extraction_issues": extraction,
                "scoring_validation": {
                    key: value for key, value in errors.items() if key not in extraction
                },
                "rejected_score_proposals": rejected,
                "score_rechecks": recheck_trace,
            }
            if headings is not None or targeted else {}
        ),
        "evidence_audit": audit.model_dump(mode="json"),
        "document_checks": checks.model_dump(mode="json"),
        "reviews": [r.model_dump(mode="json") for r in results],
    }


def load_structured_inputs(
    source_index: Path, sample_ids: tuple[int, ...]
) -> dict[int, CourseExtractionInput | str]:
    rows = json.loads(source_index.read_text(encoding="utf-8"))
    originals: dict[int, CourseExtractionInput | str] = {}
    for row in rows:
        key = row["id"]
        if key not in sample_ids:
            continue
        if key in originals:
            raise ValueError("source index contains duplicate sample ID")
        try:
            originals[key] = load_course_extraction_input(
                Path(row["path"]),
                student_name=row.get("name", ""),
                teacher_comment=row.get("comment", ""),
            )
        except (OSError, ValueError) as error:
            originals[key] = f"无法读取原稿（{type(error).__name__}），请核对文件。"
    for sample_id in sample_ids:
        originals.setdefault(sample_id, "原件索引内没有对应文件。")
    return originals


def _load_extracted_structure(
    artifact_path: Path, source_sha256: str, source_blocks: list[dict[str, Any]]
) -> CourseExtractionResult | None:
    try:
        payload = json.loads(artifact_path.read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("format") != AI_STRUCTURE_ARTIFACT_FORMAT
            or payload.get("source_blocks") != source_blocks
        ):
            return None
        saved = CourseExtractionResult.model_validate(payload.get("result"))
    except (FileNotFoundError, ValueError):
        return None
    if (
        saved.source_sha256 == source_sha256
        and saved.extraction is not None
        and not validate_course_extraction(
            saved.extraction,
            len(source_blocks),
            source_texts=[block["text"] for block in source_blocks],
        )
    ):
        return saved
    return None


async def extract_structured_input(
    model: Any, source: CourseExtractionInput, artifact_path: Path
) -> CourseExtractionResult:
    source_blocks: list[dict[str, Any]] = [
        {
            "source_id": index,
            "block_id": block.block_id,
            "page": block.page,
            "bbox": list(block.bbox) if block.bbox is not None else None,
            "paragraph_number": block.paragraph_number,
            "text": block.text,
        }
        for index, block in enumerate(source.blocks, start=1)
    ]
    saved = await asyncio.to_thread(
        _load_extracted_structure, artifact_path, source.source_sha256, source_blocks
    )
    if saved is not None:
        return saved

    result = await extract_course_document(model, source)
    await asyncio.to_thread(write_json, artifact_path, {
        "format": AI_STRUCTURE_ARTIFACT_FORMAT,
        "source_sha256": source.source_sha256,
        "result": result.model_dump(mode="json"),
        "source_blocks": source_blocks,
    })
    return result


def load_saved_structure(
    artifact_path: Path, prepared: PreparedCourseStructure
) -> CourseStructureAnnotation | None:
    if not artifact_path.is_file():
        return None
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    annotation = CourseStructureAnnotation.model_validate(artifact["annotation"])
    if (
        artifact["source_sha256"] != prepared.source_sha256
        or not validate_cached_course_structure(prepared, annotation)
    ):
        raise ValueError("saved structure does not match original blocks")
    return annotation


async def assess_structured(
    model: Any,
    rubric: RubricProfile,
    prepared: StructuredCourseInput,
    artifact_path: Path,
) -> dict[str, Any]:
    if isinstance(prepared, str) or not prepared.blocks:
        reason = prepared if isinstance(prepared, str) else (
            "没有可供提取的原文块，请核对原件。"
        )
        write_json(artifact_path, {
            "mode": "unreadable",
            "source_sha256": None if isinstance(prepared, str) else prepared.source_sha256,
            "reason": reason,
        })
        return {
            "total_score": None,
            **score_summary(rubric, None, reasons=[reason]).model_dump(mode="json"),
            "extraction_issues": {"document": [reason]},
            "scoring_validation": {},
            "structure_mode": "unreadable",
            "structure_artifact": artifact_path.name,
        }

    if isinstance(prepared, CourseExtractionInput):
        extracted = await extract_structured_input(model, prepared, artifact_path)
        if extracted.extraction is None:
            reason = "AI 提取结果在重新提取后仍未通过结构校验，请查看结构记录。"
            return {
                "total_score": None,
                **score_summary(rubric, None, reasons=[reason]).model_dump(mode="json"),
                "extraction_issues": {"document": [reason]},
                "scoring_validation": {},
                "structure_mode": "extraction_failed",
                "structure_artifact": artifact_path.name,
            }
        checks, blocks, headings = build_extracted_review_view(prepared, extracted.extraction)
        mode = "accepted"
    else:
        annotation = await asyncio.to_thread(load_saved_structure, artifact_path, prepared)
        if annotation is None:
            annotation = await annotate_course_structure(model, prepared)
            write_json(artifact_path, {
                "source_sha256": prepared.source_sha256,
                "annotation": annotation.model_dump(mode="json"),
                "source_blocks": [
                    {
                        "block_id": block.block_id,
                        "page": block.page,
                        "bbox": block.bbox,
                        "paragraph_number": block.paragraph_number,
                    }
                    for block in prepared.blocks
                ],
            })
        checks, blocks = build_structured_course_checks(prepared, annotation.sections)
        headings = [group.model_dump(mode="json") for group in annotation.heading_groups]
        mode = annotation.mode

    result = await assess_blocks(
        model, rubric, prepared.document, blocks, checks,
        text="\n".join(block.text for block in blocks),
        locations="PDF 使用原稿页码，Word 使用原稿段号。",
        headings=headings,
    )
    return {
        **result, "structure_artifact": artifact_path.name, "structure_mode": mode
    }


async def run(
    args: argparse.Namespace,
    *,
    sample_ids: tuple[int, ...] = (),
    structured_inputs: dict[int, StructuredCourseInput] | None = None,
) -> None:
    corpus = load_manifest(args.dataset / "manifest.json")
    rows = [r for r in corpus["records"] if r["split"] == args.split]
    if sample_ids:
        if args.split != "development" or args.limit or args.stability:
            raise ValueError("explicit sample IDs require a plain development run")
        by_id = {row["id"]: row for row in rows}
        if len(set(sample_ids)) != len(sample_ids) or not set(sample_ids) <= by_id.keys():
            raise ValueError("sample IDs must be distinct development records")
        rows = [by_id[sample_id] for sample_id in sample_ids]
    if structured_inputs is not None and (
        not sample_ids or set(structured_inputs) != set(sample_ids)
    ):
        raise ValueError("structured mode requires all and only the selected development inputs")
    service = ReviewApplicationService()
    if args.provider is None:
        raise ValueError("--provider is required and frozen for every evaluation version")
    connection = service.providers.resolve(args.provider)
    selected_model = args.model or connection.default_model
    snapshot = service.providers.snapshot(args.provider, selected_model)
    rubric_path = args.rubric or RUBRIC
    rubric = load_rubric(rubric_path)
    profile = load_review_profile(PROFILE)
    version = {
        "rubric": rubric.model_dump(mode="json"),
        "profile": profile.model_dump(mode="json"),
        "provider": snapshot.model_dump(mode="json"),
        "config_hash": stable_config_hash(rubric, profile),
        "code_hash": code_hash(),
        "manifest_sha256": (args.dataset / "manifest.sha256").read_text().strip(),
    }
    if sample_ids:
        version["selected_ids"] = list(sample_ids)
    if structured_inputs is not None:
        version["structured_input_sha256"] = {
            str(key): None if isinstance(item, str) else item.source_sha256
            for key, item in structured_inputs.items()
        }
    run_dir = args.output
    version_path = run_dir / "evaluation-version.json"
    if version_path.exists():
        if json.loads(version_path.read_text(encoding="utf-8")) != version:
            raise ValueError("evaluation version changed; create a new output directory")
    else:
        write_json(version_path, version)
    if args.split == "blind":
        if rubric.course_scoring is None or rubric.course_scoring.development_sample_count < 30:
            raise ValueError("blind evaluation requires a frozen development-calibrated rubric")
        # Write BEFORE first model request, including an identical-input registry
        # shared with sibling dataset revisions. Copying inputs does not reset it.
        claim_blind_access(args.dataset, corpus, version)
    if args.stability:
        if args.split != "development" or args.repetitions != 3 or args.limit:
            raise ValueError("stability requires development, three repetitions and no limit")
        rows = stability_sample(corpus["records"])
        write_json(run_dir / "stability-sample.json", [r["id"] for r in rows])
    if args.limit:
        rows = rows[: args.limit]
    adapter = create_model_adapter(
        snapshot.provider_ref,
        snapshot.model,
        api_key=service.providers.get_api_key(snapshot.provider_ref),
        base_url=snapshot.base_url,
        protocol=snapshot.protocol,
        timeout=120,
    )
    semaphore = asyncio.Semaphore(args.concurrency)

    async def one(row: dict[str, Any], repetition: int) -> None:
        destination = run_dir / f"{args.split}-{row['id']:03}-{repetition}.json"
        if destination.exists():
            return
        async with semaphore:
            try:
                # No label is passed into either assessment function.
                if structured_inputs is None:
                    text = (args.dataset / row["input_path"]).read_text(encoding="utf-8")
                    result = await assess(adapter, rubric, {"warnings": row["warnings"]}, text)
                else:
                    result = await assess_structured(
                        adapter, rubric, structured_inputs[row["id"]],
                        run_dir / f"structure-{row['id']:03}-{repetition}.json",
                    )
            except Exception as error:
                result = {
                    "suggested_score": None,
                    "review_status": "pending_review",
                    "error_type": type(error).__name__,
                }
                if type(error).__name__ == "InvalidAgentOutput":
                    result["validation_detail"] = str(error)[:2000]
            write_json(
                destination,
                {
                    **result,
                    "id": row["id"],
                    "teacher_score": row["score"],
                    "band": row["band"],
                    "input_sha256": (
                        row["input_sha256"] if structured_inputs is None
                        else version["structured_input_sha256"][str(row["id"])]
                    ),
                    "repetition": repetition,
                },
            )
            print(
                f"{args.split} {row['id']:03} repeat={repetition} "
                f"status={result.get('review_status')}",
                flush=True,
            )
            if sample_ids and result.get("review_status") != "ready":
                if result.get("error_type"):
                    print(f"  运行失败（{result['error_type']}）", flush=True)
                for reason in result.get("review_reasons", []):
                    print(f"  {reason}", flush=True)

    try:
        await asyncio.gather(
            *(one(row, repetition) for row in rows for repetition in range(1, args.repetitions + 1))
        )
    finally:
        await adapter.close()
    summarize(run_dir, args.split, expected=len(rows), repetitions=args.repetitions)


def summarize(output: Path, split: str, *, expected: int, repetitions: int = 1) -> dict[str, Any]:
    rows = [json.loads(p.read_text(encoding="utf-8")) for p in output.glob(f"{split}-*-1.json")]
    metrics = evaluation_metrics(rows)
    metrics["expected"] = expected
    metrics["passed"] = bool(metrics["passed"] and len(rows) == expected)
    metrics["full_blind_score_targets_met"] = bool(
        split == "blind" and expected == 91 and metrics["passed"]
    )
    metrics["by_band"] = {
        band: evaluation_metrics([r for r in rows if r["band"] == band])
        for band in sorted({r["band"] for r in rows})
    }
    metrics["by_type"] = {
        kind: evaluation_metrics([r for r in rows if r.get("paper_type", "unknown") == kind])
        for kind in sorted({r.get("paper_type", "unknown") for r in rows})
    }
    metrics["outlier_attribution"] = [
        {
            "id": r["id"],
            "teacher_score": r["teacher_score"],
            "suggested_score": r["suggested_score"],
            "status": "需逐篇核对概念、课程完成度、解析完整性及尺度分歧；未自动归因",
        }
        for r in rows
        if r["id"] in metrics.get("over_10_ids", [])
    ]
    if repetitions > 1:
        stability = []
        for row in rows:
            repeats = [
                json.loads(
                    (output / f"{split}-{row['id']:03}-{i}.json").read_text(encoding="utf-8")
                )
                for i in range(1, repetitions + 1)
            ]
            scores = [r.get("suggested_score") for r in repeats]
            stability.append(
                {
                    "id": row["id"],
                    "scores": scores,
                    "bands": [score_band(s) if s is not None else None for s in scores],
                    "band_stable": None not in scores and len({score_band(s) for s in scores}) == 1,
                    "range": max(scores) - min(scores) if None not in scores else None,
                }
            )
        metrics["stability"] = stability
    write_json(output / f"{split}-metrics.json", metrics)
    print(
        json.dumps(
            {
                k: v
                for k, v in metrics.items()
                if k not in {"by_band", "by_type", "outlier_attribution", "stability"}
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return metrics


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--data", type=Path, required=True)
    prepare.add_argument("--texts", type=Path, required=True)
    prepare.add_argument("--dataset", type=Path, required=True)
    evaluate = commands.add_parser("run")
    evaluate.add_argument("--dataset", type=Path, required=True)
    evaluate.add_argument("--output", type=Path, required=True)
    evaluate.add_argument("--split", choices=["development", "blind", "exemplar"], required=True)
    evaluate.add_argument("--provider")
    evaluate.add_argument("--model")
    evaluate.add_argument("--rubric", type=Path)
    evaluate.add_argument("--concurrency", type=int, choices=range(1, 5), default=2)
    evaluate.add_argument("--limit", type=int)
    evaluate.add_argument("--repetitions", type=int, choices=[1, 3], default=1)
    evaluate.add_argument("--stability", action="store_true")
    freeze = commands.add_parser("freeze")
    freeze.add_argument("--development", type=Path, required=True)
    freeze.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "prepare":
        manifest = prepare_manifest(args.data, args.texts, args.dataset)
        print(manifest["counts"])
    elif args.command == "run":
        asyncio.run(run(args))
    else:
        if args.destination.exists():
            raise FileExistsError("calibration destination already exists")
        version = json.loads(
            (args.development / "evaluation-version.json").read_text(encoding="utf-8")
        )
        rows = [
            json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(args.development.glob("development-*-1.json"))
        ]
        if len(rows) != 40 or len({row["id"] for row in rows}) != 40:
            raise ValueError("freeze requires all 40 distinct development outcomes")
        valid_rows = [
            row
            for row in rows
            if row.get("suggested_score") is not None and row.get("review_status") == "ready"
        ]
        half_width = interval_half_width(valid_rows)
        rubric = RubricProfile.model_validate(version["rubric"])
        assert rubric.course_scoring is not None
        rubric.course_scoring.interval_half_width = half_width
        rubric.course_scoring.interval_method = "development_absolute_error_p80"
        rubric.course_scoring.development_sample_count = len(valid_rows)
        rubric.course_scoring.calibration_version = (
            "ai-intro-dev-"
            + hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:12]
        )
        rubric.validation_notice = (
            f"40篇开发集已处理，{len(valid_rows)}篇有效，{40 - len(valid_rows)}篇待复核；"
            "经验区间仅由有效开发结果校准，独立盲测验收尚未完成。"
        )
        args.destination.parent.mkdir(parents=True, exist_ok=True)
        args.destination.write_text(
            yaml.safe_dump(rubric.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        write_json(
            args.destination.with_suffix(".calibration.json"),
            {
                "development_version": version,
                "half_width": half_width,
                "valid_development_count": len(valid_rows),
                "pending_development_ids": [row["id"] for row in rows if row not in valid_rows],
                "development_result_hashes": {
                    p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in args.development.glob("development-*-1.json")
                },
            },
        )
        print("Frozen empirical half width", half_width)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Provider error bodies and credentials must never reach the terminal.
        print(f"Evaluation stopped: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
