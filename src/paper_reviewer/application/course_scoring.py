"""Course-only evidence ownership, anchor checks and advisory score projection."""

from __future__ import annotations

import math
import re
from collections.abc import Collection
from decimal import ROUND_HALF_UP, Decimal

from paper_reviewer.domain.course_assessment import (
    COURSE_SCORE_POINTS,
    CourseDocumentChecks,
    CourseScoreSummary,
)
from paper_reviewer.domain.document import normalize_text
from paper_reviewer.domain.evidence import EvidenceKind
from paper_reviewer.domain.review import ReviewerResult, ReviewFinding, ScoreProposal, Severity
from paper_reviewer.domain.rubric import RubricDimension, RubricProfile
from paper_reviewer.validation.evidence_references import EvidenceIndex, evidence_reference_errors

COURSE_REVIEW_RULES = """
这是普通课程作业评阅。按作业类型评价：技术综述重准确理解、比较与归纳；应用分析重场景与观点联系；
思辨讨论重理由、回应与反思；实践体验重过程、结果和局限。允许混合类型，不要求同时满足所有类型。
自己的分析联系、比较和反思即可体现个人判断，不要求新算法。缺少实验、问卷、Q/K/V推导不是通用扣分理由。
先判断完成度和所属评分档次，再给该档内的分数。每项分数填写其 anchors 中的精确 anchor_label、
至少一条 paper_evidence、支持扣分的 finding_ids；没有扣分问题时 finding_ids 可为空。
每个问题填写稳定的 issue_code（如 citation_correspondence、citation_metadata、ai_disclosure、
concept_error、argument_support、structure、expression），primary_dimension_id、affects_score。
observation_kind 区分 issue（评分问题）、improvement（拓展）、strength（优点）、
verification（待核验）。
需要人工核验的单条观察填写 needs_human_check=true 和 affects_score=false，保留在反馈，
尚无可定位的原文时该观察的 paper_evidence 用空数组。不要将它写入 finding_ids 或 issue_impacts。
其余已确认的原文足以判档时照常给分。
每名评阅者最多3个主要问题；合并同一原因的表现。summary约150字，每项explanation约100字。
优点写入summary或至多一条strength观察，不必对每个方面重复列问题。
纯提升建议、正面观察、不确定的解析结论和未确认要求的缺失必须 affects_score=false。
局部未展开、还可以补更多文献或更详细机制，不自动等于影响课程完成度的缺陷；
只有指出它如何影响中心观点、基本概念理解或现有论证时才参与评分。不要按可提出多少建议反推扣分。
实践体验中的作者自述可以作为过程与反思的材料，不统一要求实验记录、截图、问卷或外部量化验证。
90分以上也允许局部规范问题与可提升空间，优秀不表示达到发表标准或已经穷尽主题。
引用对应及著录问题主要归入引用格式，不因维度不同重复计罚。没有AI说明、使用AI或引用瑕疵不等于学术不端。
document_checks 是本地统一事实；不要另行臆测文献数、字数或缺失编号。区段未可靠识别时只能提示复核。
只按有来源并已确认的要求评价缺失；不得把系统建议或历史样本观察说成教师强制要求。
文字等级必须与实际锚点一致，不要在 explanation 之外自行编造总等级或总分。
""".strip()

COURSE_ANCHORED_RATING_RULES = """
这是普通课程作业评阅。技术综述看理解与比较，应用分析看场景与观点的联系，思辨讨论看理由与反思，
实践体验看过程、结果和局限。允许混合类型。比较和反思可以体现个人判断，无需发表级创新、
新算法、实验、问卷、算法推导或外部量化验证。
每项先找可核对的原文，根据该维度的档位描述和表现的实际影响，在 0 至 100 分内给分。
填写分数所在档位的精确 anchor_label、具体的 explanation 和原文依据。
以各维度 85 分描述为参照。低于 85 时说明原文体现的不足及其影响，达到 90 及以上时说明优势如何
贯穿主要内容。局部可改进之处只按实际影响评价。
反馈可记录问题、优点和拓展建议。需要人工核验的观察填写 needs_human_check=true，
没有可定位的原文可将该观察的 paper_evidence 留空。评分理由依据已核对的原文。
document_checks 提供统一的参考文献和字数检查。只按有来源并已确认的课程要求评价。
若关键图表、尾注或原文无法读取，且可能改变本维度判断，先核对可用原文。
仍无法判分时在 pending_dimensions 写明维度、位置和具体原因，其他维度照常评分。
""".strip()


COURSE_SCORE_POINT_RULES = """
先逐项定位证据，说明观察到的表现和它对本维度的实际影响，再判档、选分。以各维度85分锚点为参照。
每档只允许 exact_anchor_labels 中的三个 score_points，分别代表刚达到、典型达到、接近上一档。
0表示确认完全缺失，30表示只有零散表现，55表示接近基本表现。100需要充分证据覆盖主要要求。
选一档最高分但未到100时，upper_band_gap 必须说明离上一档还差什么。
低于85时，explanation 说明欠缺和实际影响，并绑定已确认且归本维度的问题。
90及以上说明优势如何贯穿主要内容。
若关键图表、尾注或文字在当前材料中无法读取，且可能改变本维度结果，先查可用原文。
仍无法判断时在 pending_dimensions 中以维度ID给出具体原因和可定位的页码或章节，并省略该分项分数。
其他维度仍正常评分。不能针对未确认的证据猜分。
""".strip()

COURSE_FACT_V2_RULES = """
问题归属补充：数据、数字或案例“未标注出处/缺少来源/无法对应文献”属于
citation_correspondence，主要归citation_format。即使它影响读者核查，也不得在知识、任务、论证维度
再次作为同一扣分事实。若另有概念错误或推理断裂，须另列问题并给出该独立后果的原文证据。
每项分数低于该维度良好档下限时，必须绑定至少一个已确认、影响评分且归本维度的问题编号；
仅有待核验事项、提升建议或其他维度的问题不能支持降档。不要为了满足校验新增未经证实的问题。
纯文本输入未包含原稿图片或图表时，不能把“模型没有看到”解释为学生没有提供。
""".strip()

COURSE_STRUCTURE_FACT_RULES = """
document_checks.bibliography_status 为 identified 时文献区已确认，confirmed_missing 时原稿中
确认缺少文献区；区分文献条目与正文引注，从各自的原文证据判断问题。
uncertain 表示读取不确定；extraction_issues 记录相应维度的读取问题。
从原稿确认的格式缺陷按其对应维度评判；单纯共用证据块不意味着描述的是同一个问题。
""".strip()

_CITATION_ALIASES = {
    "citation_specific_numbers",
    "citation_source",
    "citation_missing_source",
    "source_missing",
    "missing_source",
    "reference_correspondence",
    "citation_mapping",
}
_LENGTH_ALIASES = {
    "length",
    "length_check",
    "length_compliance",
    "length_requirement",
    "length_verification",
    "length_expansion",
    "course_length",
}
_SOURCE_ABSENCE = re.compile(
    r"(?:缺少|缺乏|未给出|未提供|未标明|未标注|未说明|未注明|无)"
    r"[^。；;]{0,18}(?:来源|出处|引用标注|文献对应)"
    r"|未与[^。；;]{0,12}文献对应"
)


def _canonical_issue_code(finding: ReviewFinding) -> str:
    code = finding.issue_code or ""
    # Quotes and recommendations must not change the category of the asserted
    # problem. A concept error or missing comparison remains its own issue.
    if code in _LENGTH_ALIASES:
        return "word_count"
    if code in _CITATION_ALIASES:
        return "citation_correspondence"
    if re.search(
        r"缺[少乏](?:对)?(?:不同|各|多种)?来源(?:之间|的)?(?:比较|对比|分析)", finding.claim
    ):
        return code
    if code in {"argument_support", "evidence_support", "citation_metadata"} and (
        _SOURCE_ABSENCE.search(finding.claim)
    ):
        return "citation_correspondence"
    return code


def course_grade(rubric: RubricProfile, total: float | None) -> str | None:
    if total is None or not math.isfinite(total):
        return None
    if rubric.course_scoring and rubric.course_scoring.grade_boundaries:
        return next(
            item.label
            for item in reversed(rubric.course_scoring.grade_boundaries)
            if total >= item.minimum
        )
    if rubric.dimensions:
        for anchor in reversed(rubric.dimensions[0].anchors):
            if total >= anchor.minimum:
                return anchor.label
    return (
        "优秀"
        if total >= 90
        else "良好"
        if total >= 75
        else "达到基本要求"
        if total >= 60
        else "完成不足"
        if total >= 40
        else "核心任务明显缺失"
    )


def score_summary(
    rubric: RubricProfile,
    total: float | None,
    *,
    reasons: list[str] | None = None,
) -> CourseScoreSummary:
    policy = rubric.course_scoring
    if reasons or total is None or not math.isfinite(total):
        return CourseScoreSummary(
            review_status="pending_review",
            review_reasons=reasons or ["分数尚未完整生成。"],
            calibration_version=policy.calibration_version if policy else "uncalibrated",
        )
    value = int(Decimal(str(total)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    width = policy.interval_half_width if policy else 3
    return CourseScoreSummary(
        suggested_score=value,
        reference_lower=max(0, value - width),
        reference_upper=min(100, value + width),
        interval_method=policy.interval_method if policy else "heuristic",
        calibration_version=policy.calibration_version if policy else "uncalibrated",
    )


def course_dimensions_needing_fresh_evidence(
    result: ReviewerResult, affected: list[str]
) -> set[str]:
    supported = {
        finding.primary_dimension_id for finding in result.findings if finding.affects_score
    }
    return {
        dimension_id
        for dimension_id in affected
        if dimension_id in result.pending_dimensions
        or (
            dimension_id not in supported
            and dimension_id in result.dimension_scores
            and result.dimension_scores[dimension_id].score < 85
        )
    }


def fixed_course_scoring_issues(
    result: ReviewerResult, dimension_ids: set[str], index: EvidenceIndex
) -> dict[str, list[str]]:
    """Select complete sets of verified, dimension-owned scoring observations."""
    issues: dict[str, list[ReviewFinding]] = {}
    for finding in result.findings:
        if (
            finding.dimension_id in dimension_ids
            and finding.primary_dimension_id == finding.dimension_id
            and finding.reviewer_id == result.reviewer_id
            and finding.affects_score
        ):
            issues.setdefault(finding.dimension_id, []).append(finding)
    return {
        dimension_id: [finding.finding_id for finding in findings]
        for dimension_id, findings in issues.items()
        if all(
            not finding.needs_human_check
            and finding.paper_evidence
            and all(normalize_text(ref.quote or "") for ref in finding.paper_evidence)
            and not evidence_reference_errors(
                owner=finding.finding_id,
                paper_evidence=finding.paper_evidence,
                external_evidence=finding.external_evidence,
                index=index,
            )
            for finding in findings
        )
    }


def apply_course_repair(
    result: ReviewerResult,
    repaired: ReviewerResult,
    rebuilt_dimensions: set[str],
) -> None:
    if rebuilt_dimensions:
        retained = [f for f in result.findings if f.dimension_id not in rebuilt_dimensions]
        replacement_ids = {}
        for finding in repaired.findings:
            original_id = finding.finding_id
            finding.finding_id = (
                f"{result.reviewer_id}:recheck:{finding.dimension_id}:{original_id}"
            )
            finding.duplicate_group = None
            replacement_ids[original_id] = finding.finding_id
        for dimension_id in rebuilt_dimensions & repaired.dimension_scores.keys():
            proposal = repaired.dimension_scores[dimension_id]
            proposal.finding_ids = [replacement_ids.get(key, key) for key in proposal.finding_ids]
        result.findings = [*retained, *repaired.findings]
    for dimension_id in repaired.dimension_scores.keys() | repaired.pending_dimensions.keys():
        result.dimension_scores.pop(dimension_id, None)
        result.pending_dimensions.pop(dimension_id, None)
    result.dimension_scores.update(repaired.dimension_scores)
    result.pending_dimensions.update(repaired.pending_dimensions)


def withhold_invalid_course_scores(
    results: list[ReviewerResult], errors: dict[str, list[str]]
) -> None:
    for result in results:
        for dimension_id in result.dimension_scores.keys() & errors.keys():
            result.dimension_scores.pop(dimension_id)
            result.pending_dimensions[dimension_id] = "、".join(errors[dimension_id])


def _is_structured_document(checks: CourseDocumentChecks) -> bool:
    return checks.bibliography_status is not None or checks.version == "course-document-checks-3"


def course_extraction_review_reasons(
    checks: CourseDocumentChecks | None,
) -> dict[str, list[str]]:
    if checks is None or not _is_structured_document(checks):
        return {}
    issues = {
        dimension: list(reasons)
        for dimension, reasons in checks.extraction_issues.items()
        if reasons
    }
    if checks.bibliography_status in {None, "uncertain"}:
        issues.setdefault("citation_format", ["参考文献区段读取不确定，请核对原稿。"])
    return issues


def _structured_issue_groups(findings: list[ReviewFinding]) -> Collection[list[ReviewFinding]]:
    """Group only equivalent facts and leave unrelated interpretations independent."""
    groups: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], list[ReviewFinding]] = {}
    for finding in findings:
        code = finding.issue_code
        if (
            not code
            or finding.needs_human_check
            or finding.severity is Severity.SUGGESTION
            or finding.observation_kind not in {None, "issue"}
        ):
            continue
        evidence = tuple(
            sorted(
                {
                    (entry.block_id, quote)
                    for entry in finding.paper_evidence
                    if entry.block_id and entry.quote and (quote := normalize_text(entry.quote))
                }
            )
        )
        if not evidence:
            continue
        claim = normalize_text(finding.claim).casefold().rstrip(" 。.!?")
        if code == "citation_correspondence":
            # This code already identifies the canonical citation fact. Match its
            # exact evidence to distinguish distinct omissions in the same paper.
            claim = ""
        elif not claim:
            continue
        key = (code, finding.requirement_id or "", claim, evidence)
        groups.setdefault(key, []).append(finding)
    return groups.values()


def consolidate_course_reviews(
    rubric: RubricProfile,
    results: list[ReviewerResult],
    checks: CourseDocumentChecks | None = None,
    *,
    rechecked_dimensions: Collection[str] = (),
) -> tuple[list[ReviewerResult], dict[str, list[str]]]:
    """Keep source IDs stable; duplicate facts have only one scoring owner."""
    copied = [result.model_copy(deep=True) for result in results]
    findings = [f for result in copied for f in result.findings]
    dimensions = {d.dimension_id: d for d in rubric.dimensions}
    strict = bool(rubric.course_scoring and rubric.course_scoring.strict_evidence)
    fact_v2 = bool(
        rubric.course_scoring
        and rubric.course_scoring.issue_ownership_version == "citation-facts-v2"
    )
    anchored = bool(rubric.course_scoring and rubric.course_scoring.uses_anchored_scoring)
    score_points = bool(rubric.course_scoring and rubric.course_scoring.uses_score_points)
    structured = checks is not None and _is_structured_document(checks)
    bibliography_uncertain = checks is not None and (
        checks.bibliography_status in {None, "uncertain"}
        if structured
        else any("未识别独立参考文献" in warning for warning in checks.warnings)
    )
    requirements = (
        {r.requirement_id: r for r in rubric.course_scoring.requirements}
        if rubric.course_scoring
        else {}
    )
    groups: dict[tuple[str, tuple[str, ...]], list[ReviewFinding]] = {}
    for finding in findings:
        code = _canonical_issue_code(finding) if fact_v2 else finding.issue_code or ""
        if fact_v2 and code:
            finding.issue_code = code
        primary = finding.primary_dimension_id or finding.dimension_id
        if (
            code in {"citation_correspondence", "citation_metadata"}
            and "citation_format" in dimensions
        ):
            primary = "citation_format"
        finding.primary_dimension_id = primary
        if finding.affects_score is None:
            finding.affects_score = finding.severity is not Severity.SUGGESTION
        requirement = requirements.get(finding.requirement_id or "")
        if finding.requirement_id and (
            requirement is None
            or not requirement.confirmed
            or requirement.source not in {"course_material", "teacher_adopted"}
        ):
            finding.affects_score = False
            finding.needs_human_check = True
        if code in {"word_count", "requirement_missing", "format_requirement"} and not (
            requirement and requirement.confirmed
        ):
            finding.affects_score = False
            finding.needs_human_check = True
        if code == "ai_disclosure" and not (
            requirement
            and requirement.confirmed
            and requirement.source in {"course_material", "teacher_adopted"}
        ):
            finding.affects_score = False
            finding.needs_human_check = True
        if finding.severity is Severity.SUGGESTION:
            finding.affects_score = False
        if finding.observation_kind in {"improvement", "strength", "verification"}:
            finding.affects_score = False
        if finding.needs_human_check or finding.observation_kind == "verification":
            finding.needs_human_check = True
            finding.affects_score = False
        if checks and (
            (code == "citation_correspondence" and bibliography_uncertain)
            or (code == "word_count" and checks.body_word_count is None)
        ):
            finding.affects_score = False
            finding.needs_human_check = True
        if code and not structured:
            # Whole-document checks describe one issue even when reviewers quote
            # different positions. Other observations require common evidence.
            source = (
                ()
                if code in {"citation_correspondence", "citation_metadata", "ai_disclosure"}
                else tuple(sorted(e.block_id or "" for e in finding.paper_evidence))
            )
            groups.setdefault((code, source), []).append(finding)
        if finding.dimension_id != primary:
            finding.affects_score = False
            finding.related_dimension_ids = sorted(
                set([*finding.related_dimension_ids, finding.dimension_id])
            )
    # Reviewers may quote overlapping subsets of the same evidence. Merge
    # connected overlaps of the same issue code rather than exact lists only.
    merged_groups: list[tuple[str, set[str], list[ReviewFinding]]] = []
    for (code, source), members in groups.items():
        sources = set(source)
        matching = [
            group
            for group in merged_groups
            if group[0] == code and (not sources or bool(group[1] & sources))
        ]
        for group in matching:
            sources.update(group[1])
            members = [*group[2], *members]
            merged_groups.remove(group)
        merged_groups.append((code, sources, members))
    issue_groups = (
        _structured_issue_groups(findings)
        if structured
        else [members for _, _, members in merged_groups]
    )
    for members in issue_groups:
        if len(members) < 2:
            continue
        representative = next(
            (f for f in members if f.dimension_id == f.primary_dimension_id and f.affects_score),
            members[0],
        )
        for finding in members:
            finding.duplicate_group = representative.finding_id
            if finding is not representative:
                finding.affects_score = False
                finding.related_dimension_ids = sorted(
                    set(
                        [
                            *finding.related_dimension_ids,
                            representative.primary_dimension_id or representative.dimension_id,
                        ]
                    )
                )

    errors = {
        dimension: reasons
        for dimension, reasons in course_extraction_review_reasons(checks).items()
        if dimension in dimensions
    }
    by_id = {f.finding_id: f for f in findings}
    if anchored:
        covered: set[str] = set()
        for result in copied:
            covered.update(result.dimension_scores)
            covered.update(result.pending_dimensions)
            for dimension_id, reason in result.pending_dimensions.items():
                if structured:
                    reasons = errors.setdefault(dimension_id, [])
                    if reason not in reasons:
                        reasons.append(reason)
                else:
                    errors[dimension_id] = [reason]
        for dimension_id in dimensions.keys() - covered:
            errors.setdefault(dimension_id, ["缺少该维度的评分和复核原因。"])
    for result in copied:
        for dimension_id, proposal in result.dimension_scores.items():
            dimension = dimensions.get(dimension_id)
            if dimension is None:
                continue
            messages = _proposal_validation_messages(
                proposal,
                dimension,
                result.findings,
                by_id,
                strict=strict,
                anchored=anchored,
                score_points=score_points,
                rechecked=dimension_id in rechecked_dimensions,
            )
            if messages:
                all_messages = [*errors.get(dimension_id, []), *messages]
                errors[dimension_id] = list(dict.fromkeys(all_messages))
    return copied, errors


def _proposal_validation_messages(
    proposal: ScoreProposal,
    dimension: RubricDimension,
    observations: list[ReviewFinding],
    by_id: dict[str, ReviewFinding],
    *,
    strict: bool,
    anchored: bool,
    score_points: bool,
    rechecked: bool = False,
    require_paper_evidence: bool = True,
) -> list[str]:
    messages: list[str] = []
    dimension_id = dimension.dimension_id
    independent_of_score = anchored and not score_points
    anchor = next(
        (
            a
            for a in reversed(dimension.anchors)
            if a.minimum <= proposal.score <= dimension.maximum_score
        ),
        None,
    )
    if not math.isfinite(proposal.score) or anchor is None:
        messages.append("分数不在有效评分锚点内。")
    elif proposal.anchor_label is not None and proposal.anchor_label != anchor.label:
        messages.append(f"所选锚点与分数不一致，应为“{anchor.label}”。")
    if score_points and anchor is not None:
        points = COURSE_SCORE_POINTS[int(anchor.minimum)]
        if proposal.score not in points:
            messages.append(f"本档只允许以下分点：{', '.join(map(str, points))}。")
        if (
            proposal.score == points[-1]
            and proposal.score < 100
            and not (proposal.upper_band_gap or "").strip()
        ):
            messages.append("选择本档最高分点时须说明与上一档的差距。")
    if anchored and not proposal.explanation.strip():
        messages.append("分项缺少评分理由。")
    if strict and (
        not proposal.anchor_label
        or (
            require_paper_evidence
            and (
                not proposal.paper_evidence
                or any(
                    not (e.quote or "").strip()
                    or (
                        independent_of_score
                        and (e.kind is not EvidenceKind.PAPER or not e.block_id)
                    )
                    for e in proposal.paper_evidence
                )
            )
        )
    ):
        messages.append("分项评分缺少明确锚点或原文证据。")
    if independent_of_score:
        _strip_optional_finding_links(proposal, dimension_id, by_id)
        return messages

    good_threshold = (
        dimension.anchors[-2].minimum if len(dimension.anchors) >= 2 else dimension.minimum_score
    )
    if score_points:
        good_threshold = 85
    proposal.finding_ids = [
        key for key in proposal.finding_ids if key not in by_id or not by_id[key].needs_human_check
    ]
    if score_points and rechecked:
        # Verified issue ownership is authoritative after re-evaluation.
        # Keep unknown IDs actionable and never fill in a missing scoring ground.
        proposal.finding_ids = [
            key
            for key in proposal.finding_ids
            if key not in by_id
            or (by_id[key].affects_score and by_id[key].primary_dimension_id == dimension_id)
        ]
    if strict and proposal.score < good_threshold and not proposal.finding_ids:
        messages.append(
            "低于良好档的分项须绑定已确认的实质评分问题，不能仅凭待核验或拓展建议降档。"
        )
    if any(
        key in by_id and by_id[key].needs_human_check and impact.strip()
        for key, impact in (proposal.issue_impacts or {}).items()
    ):
        messages.append("评分影响说明使用了待核验事项，请依据已确认的原文重新判档。")
    if strict and any(
        f.dimension_id == dimension_id and not f.needs_human_check and not f.issue_code
        for f in observations
    ):
        messages.append("问题缺少可归并的问题类别。")
    if strict and any(
        f.primary_dimension_id == dimension_id
        and f.affects_score
        and f.finding_id not in proposal.finding_ids
        for f in observations
    ):
        messages.append("评分问题未绑定到本维度的评分依据编号。")
    for finding_id in proposal.finding_ids:
        linked = by_id.get(finding_id)
        if linked is None:
            messages.append("评分引用了不存在的问题编号。")
        elif not linked.affects_score or linked.primary_dimension_id != dimension_id:
            messages.append("评分依据包含拓展建议、未确认要求或由其他维度负责的重复问题。")
    if (
        strict
        and not score_points
        and re.search(r"(?:等级|评定为|档次为)\s*[:：]?", proposal.explanation)
    ):
        # Exact structured labels are authoritative. Avoid fragile free
        # prose rewriting; request a bounded correction on a contradiction.
        if anchor and any(
            re.search(r"(?:等级|评定为|档次为)\s*[:：]?\s*" + label, proposal.explanation)
            and label != anchor.label
            for label in ("良好", "优秀", "达到基本要求", "完成不足")
        ):
            messages.append("评语中的等级与数值锚点不一致。")
    return messages


def _strip_optional_finding_links(
    proposal: ScoreProposal,
    dimension_id: str,
    by_id: dict[str, ReviewFinding],
) -> None:
    proposal.finding_ids = [
        key
        for key in dict.fromkeys(proposal.finding_ids)
        if (finding := by_id.get(key)) is not None
        and finding.affects_score
        and not finding.needs_human_check
        and finding.primary_dimension_id == dimension_id
    ]
    if proposal.issue_impacts is not None:
        proposal.issue_impacts = {
            key: proposal.issue_impacts[key]
            for key in proposal.finding_ids
            if key in proposal.issue_impacts
        } or None


def course_score_rule_errors(
    rubric: RubricProfile,
    results: list[ReviewerResult],
    reviewer_id: str,
    dimension_id: str,
    proposal: ScoreProposal,
) -> list[str]:
    """Check a blocked score against already-consolidated findings without its references."""
    owner = next((result for result in results if result.reviewer_id == reviewer_id), None)
    dimension = next((d for d in rubric.dimensions if d.dimension_id == dimension_id), None)
    if owner is None or dimension is None:
        return ["待补评的分项或原评阅者无效。"]
    return _proposal_validation_messages(
        proposal.model_copy(),
        dimension,
        owner.findings,
        {f.finding_id: f for result in results for f in result.findings},
        strict=bool(rubric.course_scoring and rubric.course_scoring.strict_evidence),
        anchored=bool(rubric.course_scoring and rubric.course_scoring.uses_anchored_scoring),
        score_points=bool(rubric.course_scoring and rubric.course_scoring.uses_score_points),
        require_paper_evidence=False,
    )


def _add_targeted_repair_findings(
    results: list[ReviewerResult],
    owner: ReviewerResult,
    repaired: ReviewerResult,
    dimension_id: str,
    proposal: ScoreProposal,
    *,
    independent_of_score: bool,
) -> None:
    findings_by_id = {f.finding_id: f for result in results for f in result.findings}
    replacements: dict[str, str] = {}
    for finding in repaired.findings:
        if finding.dimension_id != dimension_id or finding.reviewer_id != owner.reviewer_id:
            continue
        verification = finding.needs_human_check or finding.observation_kind == "verification"
        if not finding.paper_evidence and not (independent_of_score and verification):
            continue
        if any(not e.block_id or not (e.quote or "").strip() for e in finding.paper_evidence):
            continue
        key = finding.finding_id
        known = findings_by_id.get(key)
        if known and known.dimension_id == dimension_id and known.reviewer_id == owner.reviewer_id:
            # Repeating a known ID refers to the already-verified observation.
            # Renaming it would redirect the score away from its original ground.
            continue
        if not independent_of_score and finding.affects_score and key not in proposal.finding_ids:
            continue
        if known is not None:
            prefix = f"{owner.reviewer_id}:recheck:{dimension_id}:{key}"
            key = prefix
            suffix = 1
            while key in findings_by_id:
                key = f"{prefix}:{suffix}"
                suffix += 1
            replacements[finding.finding_id] = key
        added = finding.model_copy(deep=True, update={"finding_id": key, "duplicate_group": None})
        owner.findings.append(added)
        findings_by_id[key] = added
    proposal.finding_ids = [replacements.get(key, key) for key in proposal.finding_ids]
    if independent_of_score and replacements and proposal.issue_impacts is not None:
        proposal.issue_impacts = {
            replacements.get(key, key): impact for key, impact in proposal.issue_impacts.items()
        }


def _same_course_rating(
    before: ScoreProposal, after: ScoreProposal | None, *, independent_of_score: bool
) -> bool:
    if after is None or not independent_of_score:
        return before == after
    optional_links = {"finding_ids", "issue_impacts"}
    return before.model_dump(exclude=optional_links) == after.model_dump(exclude=optional_links)


def accept_targeted_course_repair(
    rubric: RubricProfile,
    results: list[ReviewerResult],
    repaired: ReviewerResult,
    checks: CourseDocumentChecks | None,
    dimension_id: str,
    *,
    preserve_findings: bool,
    rebuild_findings: bool = False,
) -> tuple[list[ReviewerResult], list[str]]:
    """Commit one repaired dimension only if its trial leaves valid peers intact."""
    pending = repaired.pending_dimensions.get(dimension_id)
    proposal = repaired.dimension_scores.get(dimension_id)
    if pending or proposal is None:
        return results, [pending or "补评未提交可用的分项评分。"]
    owner_index = next(
        (i for i, result in enumerate(results) if result.reviewer_id == repaired.reviewer_id), None
    )
    if owner_index is None:
        return results, ["补评结果与原评阅者不匹配。"]

    policy = rubric.course_scoring
    independent_of_score = bool(
        policy and policy.uses_anchored_scoring and not policy.uses_score_points
    )
    _, initial_errors = consolidate_course_reviews(rubric, results, checks)
    trial = [result.model_copy(deep=True) for result in results]
    owner = trial[owner_index]
    candidate = proposal.model_copy(deep=True)
    if rebuild_findings:
        scoped = repaired.model_copy(deep=True)
        scoped.findings = [f for f in scoped.findings if f.dimension_id == dimension_id]
        scoped.dimension_scores = {dimension_id: candidate}
        scoped.pending_dimensions = {}
        apply_course_repair(owner, scoped, {dimension_id})
    elif not preserve_findings or independent_of_score:
        _add_targeted_repair_findings(
            trial,
            owner,
            repaired,
            dimension_id,
            candidate,
            independent_of_score=independent_of_score,
        )
    owner.dimension_scores[dimension_id] = candidate
    owner.pending_dimensions.pop(dimension_id, None)
    checked, errors = consolidate_course_reviews(
        rubric, trial, checks, rechecked_dimensions=(dimension_id,)
    )
    if dimension_id in errors:
        return results, errors[dimension_id]
    for index, (previous, checked_result) in enumerate(zip(results, checked, strict=True)):
        if any(
            key not in initial_errors
            and (
                key in errors
                or not _same_course_rating(
                    score,
                    checked_result.dimension_scores.get(key),
                    independent_of_score=independent_of_score,
                )
            )
            for key, score in previous.dimension_scores.items()
            if (index, key) != (owner_index, dimension_id)
        ):
            return results, ["补评将影响其他已通过校验的分项评分。"]

    # Commit only this dimension. Reconciliation may annotate related observations
    # in the trial, but it must not rewrite unrelated results.
    accepted = results[owner_index].model_copy(deep=True)
    approved = checked[owner_index]
    accepted.dimension_scores[dimension_id] = approved.dimension_scores[dimension_id]
    accepted.pending_dimensions.pop(dimension_id, None)
    if not preserve_findings or rebuild_findings or independent_of_score:
        approved_findings = {
            f.finding_id: f for f in approved.findings if f.dimension_id == dimension_id
        }
        accepted.findings = [
            approved_findings.pop(f.finding_id, f) if f.dimension_id == dimension_id else f
            for f in accepted.findings
            if not (rebuild_findings and f.dimension_id == dimension_id)
        ]
        accepted.findings.extend(approved_findings.values())
    updated = list(results)
    updated[owner_index] = accepted
    return updated, []
