from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from importlib.resources import files
from typing import Literal, cast

from jinja2 import Template
from pydantic import ValidationError

from paper_reviewer.agents.course_score_fields import complete_course_score_fields
from paper_reviewer.agents.loop import AgentBudget, EventSink, run_bounded_agent
from paper_reviewer.agents.reviewer_context import (
    build_reviewer_read_context,
    course_dimension_reading_context,
    course_reading_ranges,
)
from paper_reviewer.application.course_extraction_view import (
    AI_EXTRACTED_CHECKS_VERSION,
    course_dimension_reading_blocks,
    course_reading_section_blocks,
)
from paper_reviewer.application.course_scoring import (
    COURSE_ANCHORED_RATING_RULES,
    COURSE_FACT_V2_RULES,
    COURSE_REVIEW_RULES,
    COURSE_SCORE_POINT_RULES,
    COURSE_STRUCTURE_FACT_RULES,
)
from paper_reviewer.config import ReviewerProfile
from paper_reviewer.domain.course_assessment import (
    COURSE_SCORE_POINTS,
    CourseDocumentChecks,
    CourseScoringPolicy,
)
from paper_reviewer.domain.course_output import (
    AnchoredCourseReviewerOutput,
    AnchoredRatingReviewerOutput,
    CourseReviewerOutput,
    EvidenceOnlyAnchoredRatingReviewerOutput,
    EvidenceOnlyTargetedCourseReviewerOutput,
    TargetedCourseReviewerOutput,
)
from paper_reviewer.domain.document import DocumentBlock, DocumentInfo, normalize_text
from paper_reviewer.domain.evidence import EvidenceItem, EvidenceKind, EvidenceRef
from paper_reviewer.domain.review import (
    HardRuleStatus,
    ReviewerResult,
    ReviewFinding,
    ScoreProposal,
    Severity,
)
from paper_reviewer.domain.rubric import HardRule, RubricDimension
from paper_reviewer.ports.model import ModelPort
from paper_reviewer.tools.web_search import WebSearchTools, register_web_search_tools
from paper_reviewer.validation.audits import reviewer_reference_errors
from paper_reviewer.validation.evidence_references import EvidenceIndex, evidence_reference_errors

_COURSE_READING_GUIDANCE = (
    "按 dimension_reading_context 独立评阅每个已分配维度。先按原稿顺序核对本维度的"
    " reading_ranges，起止 source_ordinal 均包含，序号跳过时只读实际可见的原文。"
    "paper_section_ranges 提供区段角色和位置，结合原文确认内容和结构。"
    "candidate_source_ordinals 是可优先核对的线索，须结合连续原文和上下文判断其是否支持本项。"
    "需要时可读任何其他可见的匿名原文，同一原文可用于多个维度各自的判断。"
    "候选为空或未覆盖某处时，仍须按原文核对；范围和标签仅指向有待核对的原文。"
    "有 complete_anonymous_paper 时，直接在全文中阅读和对照。"
    "引证时使用 complete_anonymous_paper 或阅读工具给出的实际 block_id 和 source_ordinal，"
    "并遵守该次评审的证据字段。"
)

_COURSE_DIMENSION_READING_GUIDANCE = {
    "structure_logic": (
        "结构逻辑沿原稿顺序核对目录、实际标题层级、各节开头和结尾、章节关系及过渡。"
        "结合相邻区段判断论述如何展开或衔接。"
    ),
    "writing_expression": (
        "文字表达对照正文前部、中部、后部等多个位置的连续段落，结合上下文判断清晰度、"
        "术语一致性和表达质量。说明例子是局部现象、具有代表性，还是有跨段落依据的普遍现象。"
    ),
}

_COURSE_LONG_PAPER_GUIDANCE = (
    "长文先根据各 reading_ranges、区段和 paper_reading_index.windows 选取连续原稿范围，"
    "用 read_blocks 传 start_source 和 end_source 读取原文。可在同一轮请求多个有区别的范围。"
    "如果工具返回 next_source_ordinal，用它作为后续读取的起点。"
    "重要判断需要对应的上下文，位置索引或候选序号本身不能当作已核对的原文。"
)

_COURSE_ANCHORED_RECHECK = (
    "只重评本次分配的维度。逐项处理 score_consistency_repair.errors。"
    "按原文和评分锚点填写分数、精确档名、评分理由和原文依据。"
    "已有观察供核对和反馈。仅在关键原文仍无法读取且会影响判断时，"
    "在 pending_dimensions 记录原因和位置。"
)

_COURSE_ANCHORED_TARGETED_RECHECK = (
    "evidence_only 任务先核实 candidate 的原分数和理由。相符时保留原评分，"
    "只补原文序号，优先考虑 preferred_evidence_slots。原文若支持不同判断，可同时提交新的"
    "分数、档名、理由和原文序号，并在 reassessment_reason 说明改判原因。"
    "rescore 任务按当前原文评分和说明理由。"
)


async def run_reviewer(
    *,
    run_id: str,
    model: ModelPort,
    reviewer: ReviewerProfile,
    dimensions: list[RubricDimension],
    document: DocumentInfo,
    blocks: list[DocumentBlock],
    evidence: list[EvidenceItem],
    scoring_enabled: bool,
    max_repairs: int,
    repair_source: ReviewerResult | None = None,
    event_sink: EventSink | None = None,
    hard_rules: list[HardRule] | None = None,
    discipline_name: str | None = None,
    discipline_profile: str | None = None,
    web_search_tools: WebSearchTools | None = None,
    require_dimension_scores: bool = False,
    course_policy: CourseScoringPolicy | None = None,
    document_checks: CourseDocumentChecks | None = None,
    score_repair_context: dict[str, object] | None = None,
    structure_headings: list[dict[str, object]] | None = None,
    course_source_ordinals: bool = False,
) -> ReviewerResult:
    strict_course = bool(
        require_dimension_scores and course_policy and course_policy.strict_evidence
    )
    anchored = bool(strict_course and course_policy and course_policy.uses_anchored_scoring)
    score_points = bool(strict_course and course_policy and course_policy.uses_score_points)
    relaxed_anchored = anchored and not score_points
    course_source_ordinals = anchored and course_source_ordinals
    stable_source_ordinals = bool(
        course_source_ordinals and document_checks and document_checks.source_ordinals
    )
    dimension_by_id = {dimension.dimension_id: dimension for dimension in dimensions}
    reading_checks = document_checks
    reading_blocks: dict[str, list[str]] = {}
    if require_dimension_scores and dimensions:
        reading_checks = reading_checks or CourseDocumentChecks()
        course_ranges = course_dimension_reading_blocks(reading_checks, blocks)
        reading_blocks = {
            key: course_ranges[key] for key in dimension_by_id if key in course_ranges
        }
    repair_finding_dimensions: set[str] | None = None
    fixed_bindings: dict[str, list[str]] = {}
    fixed_issue_slots: dict[str, dict[str, dict[str, object]]] = {}
    fixed_evidence_slots: dict[str, dict[str, dict[str, object]]] = {}
    fixed_evidence: dict[str, dict[str, DocumentBlock]] = {}
    targeted_repairs: dict[str, dict[str, object]] = {}
    if score_points and score_repair_context is not None:
        repair_finding_dimensions = set(cast(list[str], score_repair_context.get(
            "rebuild_evidence", []
        )))
        fixed_bindings = cast(
            dict[str, list[str]], score_repair_context.get("fixed_scoring_issues", {})
        )
        if set(fixed_bindings) - (dimension_by_id.keys() - repair_finding_dimensions):
            raise ValueError("fixed scoring issues require assigned rating-only dimensions")
    if course_source_ordinals and score_repair_context is not None:
        targeted_repairs = cast(
            dict[str, dict[str, object]], score_repair_context.get("targeted_score_repairs", {})
        )
        if set(targeted_repairs) - (dimension_by_id.keys() - fixed_bindings.keys()):
            raise ValueError("targeted score repairs require assigned dimensions")
    evidence_only = any(task.get("mode") == "evidence_only" for task in targeted_repairs.values())
    wire_type = ReviewerResult
    if relaxed_anchored:
        wire_type = cast(
            type[ReviewerResult],
            EvidenceOnlyAnchoredRatingReviewerOutput
            if evidence_only
            else AnchoredRatingReviewerOutput,
        )
    elif course_source_ordinals:
        wire_type = cast(
            type[ReviewerResult],
            EvidenceOnlyTargetedCourseReviewerOutput
            if evidence_only
            else TargetedCourseReviewerOutput,
        )
    elif strict_course:
        wire_type = cast(
            type[ReviewerResult],
            AnchoredCourseReviewerOutput if score_points else CourseReviewerOutput,
        )
    read_context = build_reviewer_read_context(
        blocks=blocks,
        evidence=evidence,
        include_source_ordinals=course_source_ordinals or bool(reading_blocks),
        source_ordinals=document_checks.source_ordinals if document_checks else None,
    )
    registry = read_context.registry
    source_ordinals = read_context.source_ordinals
    if web_search_tools is not None:
        register_web_search_tools(registry, web_search_tools)
    allowed = [
        name
        for name in reviewer.allowed_tools
        if name != "web_search" or web_search_tools is not None
    ]
    system_prompt = _reviewer_template().render(
        reviewer=reviewer,
        dimensions_json=json.dumps(
            [dimension.model_dump(mode="json") for dimension in dimensions],
            ensure_ascii=False,
            indent=2,
        ),
        hard_rules_json=json.dumps(
            [rule.model_dump(mode="json") for rule in (hard_rules or [])],
            ensure_ascii=False,
            indent=2,
        ),
        output_schema=json.dumps(wire_type.model_json_schema(), ensure_ascii=False),
    )
    user_payload: dict[str, object] = {
        "run_id": run_id,
        "reviewer_id": reviewer.reviewer_id,
        "paper": document.model_dump(mode="json"),
        "paper_overview": read_context.paper_overview,
        "scoring_enabled": scoring_enabled,
        "discipline_name": discipline_name,
        "discipline_profile": discipline_profile,
        "instruction": (
            "Review the assigned dimensions and hard rules and return a "
            "ReviewerResult. Read the complete rubric context and use tools to "
            "inspect all paper evidence needed for each assessment."
        ),
    }
    if require_dimension_scores:
        system_prompt += "\n\n" + (
            COURSE_ANCHORED_RATING_RULES if relaxed_anchored else COURSE_REVIEW_RULES
        )
        if score_points:
            system_prompt += "\n\n" + COURSE_SCORE_POINT_RULES
        # Short course papers can be assessed in one complete context. Keep
        # stable block locations and provide tools for longer documents.
        inline_paper = len(blocks) <= 200 and sum(len(b.text) for b in blocks) <= 60_000
        if inline_paper:
            user_payload["complete_anonymous_paper"] = [
                {
                    "block_id": b.block_id,
                    "page": b.page,
                    "text": b.text,
                    **(
                        {
                            "section_path": b.section_path,
                            "paragraph_number": b.paragraph_number,
                        }
                        if structure_headings is not None or source_ordinals
                        else {}
                    ),
                    **({"source_ordinal": source_ordinals[b.block_id]} if source_ordinals else {}),
                }
                for b in blocks
            ]
        if reading_blocks:
            assert reading_checks is not None
            user_payload["dimension_reading_context"] = course_dimension_reading_context(
                reading_blocks=reading_blocks,
                candidate_blocks=reading_checks.dimension_candidate_blocks,
                source_ordinals=source_ordinals,
            )
            user_payload["paper_section_ranges"] = course_reading_ranges(
                course_reading_section_blocks(reading_checks, blocks), source_ordinals
            )
            system_prompt += "\n\n" + _COURSE_READING_GUIDANCE
            for dimension_id in reading_blocks:
                if guidance := _COURSE_DIMENSION_READING_GUIDANCE.get(dimension_id):
                    system_prompt += "\n" + guidance
            if inline_paper:
                del user_payload["paper_overview"]
            else:
                can_read_ranges = (
                    "read_blocks" in allowed
                    and reviewer.max_tool_calls > 0
                    and read_context.paper_reader.supports_source_ranges
                )
                user_payload["paper_reading_index"] = {
                    "available_source_count": len(source_ordinals),
                    "windows": read_context.paper_reader.source_windows(),
                    "read_tool": "read_blocks" if can_read_ranges else None,
                }
                if can_read_ranges:
                    system_prompt += "\n" + _COURSE_LONG_PAPER_GUIDANCE
        if course_source_ordinals:
            user_payload["evidence_instruction"] = (
                "每个给分的 dimension_scores 项必须填写非空 evidence_slots 字符串数组。"
                "选择支持本项理由的 source_ordinal，例如 [\"1\",\"4\"]，"
                "程序用序号生成该分数的引文和位置，分数项的 paper_evidence 留空。"
                "序号来自全文、预览或 search_paper / read_blocks 返回的原文块，"
                "跳号时照录实际的 source_ordinal。不能用页码、段号或问题编号充当序号。"
                "Word 的原稿段号另见 paragraph_number，PDF 的原稿页码另见 page。"
                "findings 的原文依据仍用实际 block_id，paper_evidence 的 kind 填 paper，"
                "evidence_id 填同一 block_id，省略 page 和 quote。"
                "只有关键原文真的不可读、会影响判分时，才在 pending_dimensions 说明位置和原因。"
            )
        elif anchored:
            user_payload["evidence_instruction"] = (
                "选择能支撑具体判断的原文块。paper_evidence 填 kind=paper、"
                "实际 block_id，并把 evidence_id 设为同一编号。省略 page 和 quote，"
                "程序从该原文块提取页或行位置及引文。"
                "证据不充分时标待复核，不得指定不相关的原文块。"
            )
        elif blocks:
            sample = blocks[min(1, len(blocks) - 1)]
            user_payload["paper_evidence_format_example"] = {
                "evidence_id": sample.block_id,
                "kind": "paper",
                "block_id": sample.block_id,
                "page": sample.page,
                "quote": sample.text[:60],
            }
            user_payload["evidence_instruction"] = (
                "每条评分原文证据按示例结构填写，对应你实际依据的块；不要照抄示例内容。"
                "quote 必须从该 block.text 连续逐字复制约20至60字，保留原有编号和标点；"
                "不得改写、添加省略号或把不同块的文字合并成同一条引文。"
                "已确认的观察需填写非空 paper_evidence。"
                "待核验的观察标记 needs_human_check=true，无法定位时 paper_evidence 留空。"
                "全篇缺失只能用现有相关原文说明检查范围，"
                "没有证据定位则保留待核验，不输出无证据的major/critical。"
            )
        user_payload["course_scoring_policy"] = (
            course_policy.model_dump(mode="json", exclude={"examples"} if anchored else None)
            if course_policy
            else None
        )
        if anchored:
            assert course_policy is not None
            policy_payload = cast(dict[str, object], user_payload["course_scoring_policy"])
            policy_payload["requirements"] = [
                requirement.model_dump(mode="json")
                for requirement in course_policy.requirements
                if requirement.source != "sample_observation"
            ]
        if (
            not relaxed_anchored
            and course_policy
            and course_policy.issue_ownership_version == "citation-facts-v2"
        ):
            user_payload["fact_ownership_rules"] = COURSE_FACT_V2_RULES
        check_fields_to_exclude = {
            "source_ordinals", "dimension_reading_blocks", "dimension_candidate_blocks"
        }
        if reading_blocks:
            check_fields_to_exclude.add("section_blocks")
        user_payload["document_checks"] = (
            document_checks.model_dump(mode="json", exclude=check_fields_to_exclude)
            if document_checks
            else None
        )
        if document_checks and (
            document_checks.bibliography_status is not None
            or document_checks.version == "course-document-checks-3"
        ):
            system_prompt += "\n\n" + COURSE_STRUCTURE_FACT_RULES
        if document_checks and document_checks.version == AI_EXTRACTED_CHECKS_VERSION:
            system_prompt += (
                "\n\nAI 分区和文献条目是定位线索。对影响得分的缺失、错误或文献完整性，"
                "须核对相应原文及上下文。读到真正的学生内容后才可用作完成度或质量依据。"
                "在 unclassified 中的资料用于辨认正文、误归区段和模板。"
                "模板的题目、摘要、关键词占位字段、格式说明及示范参考文献不能计入学生成果。"
                "若结构标注和原文冲突，依据能核实的原文判断；原文仍无法核实且会改变评分时，"
                "仅将受影响的分项列为待复核。\n"
                "reference_entries 中每条文献的 sources 定位到原文块。"
                "start_line 和 end_line 是块内从 1 开始的行号，两端均包含。"
                "若多个条目共用同一块，按各自的行范围核对。"
                "在引用规范评分理由中，说明涉及的文献编号（如有）和原文页、段或块内行。"
                "证据字段继续按约定填原文块定位。"
            )
        if structure_headings is not None:
            user_payload["source_heading_groups"] = structure_headings
            location_instruction = (
                "结构分组使用现有原文块。Word 以 paragraph_number 定位，"
                "PDF 以 page 定位。评分看原稿中的实际问题，读取异常只作待核对说明。"
                "bibliography_status 为 confirmed_missing 时可评价原稿缺少文献表，"
                "为 identified 时区分条目存在和正文未标注对应引文。"
            )
            if document_checks and document_checks.inline_keywords:
                location_instruction += (
                    " document_checks.inline_keywords 记录与摘要共块的关键词原文及其出处。"
                )
            user_payload["source_location_instruction"] = location_instruction
        user_payload["exact_anchor_labels"] = {
            d.dimension_id: [
                {
                    "minimum": a.minimum,
                    "maximum": a.maximum,
                    "anchor_label": a.label,
                    **(
                        {"score_points": COURSE_SCORE_POINTS[int(a.minimum)]}
                        if score_points
                        else {}
                    ),
                }
                for a in d.anchors
            ]
            for d in dimensions
        }
        user_payload["instruction"] = (
            str(user_payload["instruction"])
            + " For this course assessment, fill dimension_scores for every assigned "
            "dimension using its exact ID and score range."
        )
        if score_points:
            user_payload["instruction"] = (
                "只评已分配维度。每项返回分档及分点，或在 pending_dimensions 说明必须核查的原文。"
            )
        if relaxed_anchored and score_repair_context is not None:
            user_payload["score_consistency_repair"] = _course_targeted_repair_payload(
                score_repair_context, targeted_repairs, source_ordinals
            )
            user_payload["instruction"] = _COURSE_ANCHORED_RECHECK + (
                _COURSE_ANCHORED_TARGETED_RECHECK if targeted_repairs else ""
            )
        elif score_repair_context is not None:
            user_payload["score_consistency_repair"] = score_repair_context
            source_findings = cast(
                list[dict[str, object]], score_repair_context.get("findings", [])
            )
            user_payload["required_scoring_finding_ids"] = {
                dimension.dimension_id: [
                    finding["finding_id"]
                    for finding in source_findings
                    if finding.get("affects_score") is True
                    and (finding.get("primary_dimension_id") or finding.get("dimension_id"))
                    == dimension.dimension_id
                ]
                for dimension in dimensions
            }
            user_payload["instruction"] = (
                "只重新评分本次分配的维度。使用 score_consistency_repair 中已核查的问题编号，"
                "不要新增、改写问题事实，不得把 affects_score=false 的问题作为扣分依据。"
                "返回维度分数、精确锚点、原文证据和评分依据编号，findings 返回空列表。"
                "findings=[]只表示不重写问题正文，绝不表示dimension_scores.finding_ids=[]。"
                "每项finding_ids必须包含required_scoring_finding_ids中该维度的既有计分问题编号，"
                "逐字复制这些编号；已有计分问题不能因本次不重写正文而失去绑定。"
            )
            if score_points:
                user_payload["instruction"] = (
                    "只重评此处被分配的维度。复查原文、锚点和允许的分点。"
                    "仅为 rebuild_evidence 中的维度重新确认有原文支持的问题。"
                    "其余维度的 findings 留空，finding_ids 只引用本维度"
                    " required_scoring_finding_ids 中已确认的问题。"
                    "低分理由须说明实质影响，拓展建议和待核验事项只作反馈。"
                    "仍缺少会影响评分的原文时，"
                    "在 pending_dimensions 记录核对原因和位置，不给该项分数。"
                )
            if fixed_bindings:
                repair_payload = dict(score_repair_context)
                del repair_payload["fixed_scoring_issues"]
                repair_payload["findings"] = [
                    finding for finding in source_findings if _issue_owner(finding)
                    not in fixed_bindings
                ]
                user_payload["score_consistency_repair"] = repair_payload
                required_ids = cast(
                    dict[str, list[str]], user_payload["required_scoring_finding_ids"]
                )
                user_payload["required_scoring_finding_ids"] = {
                    dimension_id: identifiers for dimension_id, identifiers in required_ids.items()
                    if dimension_id not in fixed_bindings
                }
                fixed_issue_slots = _fixed_issue_slots(fixed_bindings, source_findings)
                user_payload["fixed_scoring_issue_slots"] = fixed_issue_slots
                fixed_evidence = _fixed_score_evidence(
                    fixed_bindings,
                    source_findings,
                    read_context.evidence_index,
                    source_ordinals=source_ordinals if stable_source_ordinals else None,
                )
                fixed_evidence_slots = {
                    dimension_id: {
                        slot: {
                            "page": block.page,
                            "paragraph_number": block.paragraph_number,
                            "excerpt": block.text[:600],
                        }
                        for slot, block in entries.items()
                    }
                    for dimension_id, entries in fixed_evidence.items()
                }
                user_payload["fixed_score_evidence_slots"] = fixed_evidence_slots
                user_payload["instruction"] = (
                    "只重评分配给你的维度，按原文和评分锚点重新判断分数。"
                    "对于 fixed_scoring_issue_slots 中的维度，finding_ids 必须留空，"
                    "程序随后绑定。issue_impacts 对每个序号逐项给出具体影响，"
                    "结构为序号到说明的映射。清单为空时填写空对象 {}，"
                    "并用原文说明该分项的表现。不得添加或遗漏序号。"
                    "原文依据优先从 fixed_score_evidence_slots 的本维度清单选择，"
                    "将所选原文序号按清单的键写入 evidence_slots 字符串数组，"
                    "paper_evidence 留空，程序会写入原文位置和引文。"
                    + (
                        "原文清单为空或不足时，可从全文或阅读工具选择其他"
                        "经过核实的 source_ordinal，仍按原文序号填写。"
                        if stable_source_ordinals else
                        "原文清单为空或不足时，省略 evidence_slots，改用经过核实的原文块。"
                    )
                    + "从 exact_anchor_labels 选择精确 anchor_label，并填写 band_position："
                    "low 为档起点，middle 为典型分点，high 为档内最高分点。"
                    "程序将档位和位置转换成分数，score 填对应的预估分值，"
                    "model_score 留空。"
                    "仅为 rebuild_evidence 中的维度重新确认有原文支持的问题，"
                    "其余维度的 findings 留空。未列入固定清单的维度按"
                    " required_scoring_finding_ids 使用已确认的问题编号。"
                    "仍缺少会影响评分的原文时，在 pending_dimensions 记录原因和位置。"
                )
            if targeted_repairs:
                user_payload["score_consistency_repair"] = _course_targeted_repair_payload(
                    cast(dict[str, object], user_payload["score_consistency_repair"]),
                    targeted_repairs,
                    source_ordinals,
                )
                user_payload["instruction"] = (
                    "只完成 targeted_score_repairs 分配的分项。每个给分项须填写 evidence_slots。"
                    "evidence_only：核对 candidate 中原分数、理由与原文是否相符。相符时回填"
                    "已有评分字段，只补充支持理由的原文序号，优先考虑 preferred_evidence_slots。"
                    "如果原文不足以支持该判断，可在同一次回复提交完整的新分档、分点、"
                    "解释、计分问题编号与原文序号。通过 reassessment_reason 说明调整原判断的原因，"
                    "必要时补充能支持新判断的原文观察。"
                    "rescore：若 errors 指出需要核对的原文位置，先用阅读工具核对该处。"
                    "使用本维度已核验的观察，提交符合原文和允许分点的新评分。"
                    "仅为 rebuild_evidence 中的维度补充支持新评分所需的观察，"
                    "已核验的观察通过 required_scoring_finding_ids 绑定。"
                    "不要重写已有观察。新增计分问题用新编号，并将它列入本项的 finding_ids。"
                    "non_scoring_observations 仅供反馈，不能用作降档依据。"
                    "给低于85的分数时，须绑定本维度已有的确认问题，或提交有原文依据的实质新问题"
                    "并把其新编号填入 finding_ids；没有此类依据时按原文能够支持的档位给分。"
                    "重判时选精确档位，band_position 填 low、middle 或 high，"
                    "score 填对应的允许分点。"
                    "评分理由用一至两句，返回当前任务所需的字段和原文依据。"
                    "只有关键原文真的不可读、会影响判分时，才在 pending_dimensions 说明位置和原因。"
                )
            if score_points:
                user_payload["instruction"] = str(user_payload["instruction"]) + (
                    "逐项处理 score_consistency_repair.errors 中本维度的校验提示。"
                    "实际分点是本档最高分且低于 100 时，必须填写 upper_band_gap，"
                    "根据原文具体说明本维度尚未达到上一档的原因。"
                    "若本维度提示缺少与上一档的差距，核对原文后保留该分点并补填 upper_band_gap，"
                    "或改选本档内有原文支持的其他合法分点，并在 explanation 说明依据。"
                    "100 分无需填写 upper_band_gap。"
                )
    if repair_source is not None:
        user_payload["repair_source"] = repair_source.model_dump(mode="json")
        user_payload["instruction"] = (
            "Repair only invalid evidence references in repair_source. Return every original "
            "finding_id with the same reviewer, dimension, and severity. Preserve all already "
            "valid evidence references; do not drop findings or add new findings."
        )
    user_prompt = json.dumps(user_payload, ensure_ascii=False)
    initial_index = read_context.evidence_index
    repair_baseline = (
        ReviewerResult.model_validate(repair_source.model_dump(mode="python"))
        if repair_source is not None
        else None
    )
    if repair_baseline is not None:
        duplicate_source_ids = _duplicate_finding_ids(repair_baseline)
        if duplicate_source_ids:
            raise ValueError(
                f"repair_source finding_id values must be unique: {duplicate_source_ids}"
            )

    hard_rule_ids = {rule.rule_id for rule in (hard_rules or [])}

    def validate_result(result: ReviewerResult) -> None:
        nonlocal repair_baseline
        if strict_course:
            result = ReviewerResult.model_validate(result.model_dump(mode="python"))
        if repair_finding_dimensions is not None:
            _filter_score_repair_findings(result, repair_finding_dimensions, targeted_repairs)
        current_index = EvidenceIndex.build(blocks=blocks, evidence=evidence)
        errors: list[str] = []
        if strict_course and not anchored:
            for finding in result.findings:
                _isolate_course_verification(finding, current_index)
        if strict_course and not anchored and score_repair_context is None:
            for key, proposal in result.dimension_scores.items():
                required_ids = {
                    f.finding_id
                    for f in result.findings
                    if f.affects_score and (f.primary_dimension_id or f.dimension_id) == key
                }
                if required_ids - set(proposal.finding_ids):
                    errors.append(
                        f"{key}: finding_ids must bind the scoring issues "
                        f"{sorted(required_ids)}; do not leave scoring grounds unlinked"
                    )
        if result.reviewer_id != reviewer.reviewer_id:
            errors.append("reviewer result identity does not match the assigned reviewer")
        if not scoring_enabled and result.dimension_scores:
            errors.append("reviewer returned dimension scores while scoring is disabled")
        if require_dimension_scores:
            returned_score_ids = set(result.dimension_scores)
            assigned_score_ids = set(dimension_by_id)
            if anchored:
                returned_ids = returned_score_ids | result.pending_dimensions.keys()
                unassigned = returned_ids - assigned_score_ids
                if unassigned:
                    errors.append(f"unassigned course dimensions: {sorted(unassigned)}")
                if any(f.reviewer_id != reviewer.reviewer_id for f in result.findings):
                    errors.append("course finding reviewer_id must match the assigned reviewer")
                if any(f.dimension_id not in assigned_score_ids for f in result.findings):
                    errors.append("course findings must belong to assigned dimensions")
            elif returned_score_ids != assigned_score_ids:
                errors.append(
                    "dimension_scores must cover every assigned course dimension; "
                    f"missing={sorted(assigned_score_ids - returned_score_ids)}, "
                    f"extra={sorted(returned_score_ids - assigned_score_ids)}"
                )
            for dimension_id, proposal in result.dimension_scores.items():
                dimension = dimension_by_id.get(dimension_id)
                if (
                    not anchored
                    and dimension is not None
                    and not (dimension.minimum_score <= proposal.score <= dimension.maximum_score)
                ):
                    errors.append(
                        f"{dimension_id}: course score {proposal.score} is outside "
                        f"{dimension.minimum_score}-{dimension.maximum_score}"
                    )
        duplicate_ids = _duplicate_finding_ids(result)
        if duplicate_ids and not relaxed_anchored:
            errors.append(f"finding_id values must be unique: {duplicate_ids}")
        identity_is_valid = all(
            finding.reviewer_id == reviewer.reviewer_id for finding in result.findings
        )
        errors.extend(
            _policy_assessment_errors(
                result=result,
                reviewer_id=reviewer.reviewer_id,
                dimensions=dimension_by_id,
                hard_rule_ids=hard_rule_ids,
                scoring_enabled=scoring_enabled,
                evidence_index=current_index,
            )
        )
        if repair_baseline is not None:
            errors.extend(
                _repair_constraint_errors(
                    baseline=repair_baseline,
                    candidate=result,
                    block_ids=set(current_index.block_ids),
                    evidence_ids=set(current_index.evidence_ids),
                )
            )
        reference_errors = reviewer_reference_errors(
            result=result,
            block_ids=current_index.block_ids,
            evidence_ids=current_index.evidence_ids,
            block_by_id=current_index.block_by_id,
        )
        if not anchored:
            errors.extend(reference_errors)
        if strict_course and not anchored and reference_errors:
            references = [e for f in result.findings for e in f.paper_evidence]
            references += [e for p in result.dimension_scores.values() for e in p.paper_evidence]
            for reference in references:
                actual = current_index.block_by_id.get(reference.block_id or "")
                if (
                    actual
                    and reference.quote
                    and (normalize_text(reference.quote) not in normalize_text(actual.text))
                ):
                    errors.append(
                        f"请修正引文：block_id={actual.block_id}, page={actual.page}, "
                        f"该块实际原文={actual.text[:200]!r}；quote必须逐字截取，不得拼接。"
                    )
        if errors:
            can_be_repair_baseline = (
                repair_baseline is None
                and result.reviewer_id == reviewer.reviewer_id
                and (scoring_enabled or not result.dimension_scores)
                and not duplicate_ids
                and identity_is_valid
                and not result.criterion_assessments
                and not result.hard_rule_assessments
                and bool(reference_errors)
            )
            if can_be_repair_baseline:
                repair_baseline = result.model_copy(deep=True)
            detail = "; ".join(errors)
            raise ValueError(f"reviewer output failed deterministic validation: {detail}")

    result = await run_bounded_agent(
        model=model,
        registry=registry,
        allowlist=allowed,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        output_type=wire_type,
        trace_id=f"{run_id}:{reviewer.reviewer_id}",
        budget=AgentBudget(
            max_model_turns=reviewer.max_model_turns,
            max_tool_calls=reviewer.max_tool_calls,
            max_repairs=max_repairs,
            max_output_tokens=32_768 if strict_course else 393_216,
            max_output_tokens_limit=65_536 if strict_course else 393_216,
        ),
        event_sink=event_sink,
        output_validator=validate_result,
        repair_guidance=(
            "Preserve all valid ReviewerResult fields. Every assigned criterion_assessment "
            "must appear exactly once, use the rubric's exact id and weight, and include every "
            "paper reference required by its evidence policy. Every critical or major finding "
            "must cite at least one exact paper block provided in the paper text or tool results. "
            "If no exact paper block supports that severity, lower it to minor or "
            "suggestion, or remove the unsupported finding; never invent a block_id, page, or "
            "quote."
            + (
                " Every assigned course dimension must also appear exactly once in "
                "dimension_scores with a score inside the rubric range."
                if require_dimension_scores
                else ""
            )
        ),
    )
    if strict_course:
        result = ReviewerResult.model_validate(result.model_dump(mode="python"))
        if not anchored:
            current_index = EvidenceIndex.build(blocks=blocks, evidence=evidence)
            for finding in result.findings:
                _isolate_course_verification(finding, current_index)
    if anchored:
        if relaxed_anchored:
            _identify_course_feedback(result.findings, reviewer.reviewer_id)
        if repair_finding_dimensions is not None:
            _filter_score_repair_findings(result, repair_finding_dimensions, targeted_repairs)
        if stable_source_ordinals and fixed_bindings:
            source_segments = cast(
                list[dict[str, object]],
                user_payload.get("complete_anonymous_paper", read_context.paper_overview),
            )
            reading_context = cast(
                dict[str, dict[str, object]], user_payload.get("dimension_reading_context", {})
            )
            for key, proposal in result.dimension_scores.items():
                if key not in fixed_bindings or key in result.pending_dimensions:
                    continue
                missing: list[Literal["evidence_slots", "issue_impacts"]] = []
                if not proposal.evidence_slots and not proposal.paper_evidence:
                    missing.append("evidence_slots")
                if fixed_bindings[key] and not proposal.issue_impacts:
                    missing.append("issue_impacts")
                if not missing or not proposal.explanation.strip() or not proposal.anchor_label:
                    continue
                completed = await complete_course_score_fields(
                    model=model,
                    registry=registry,
                    run_id=run_id,
                    reviewer_id=reviewer.reviewer_id,
                    dimension_id=key,
                    dimension_title=dimension_by_id[key].title,
                    proposal=proposal,
                    missing_fields=missing,
                    source_segments=source_segments,
                    fixed_issue_slots=fixed_issue_slots.get(key),
                    fixed_evidence_slots=fixed_evidence_slots.get(key),
                    reading_context=reading_context.get(key),
                    allowlist=() if "complete_anonymous_paper" in user_payload else allowed,
                    event_sink=event_sink,
                )
                if completed is not None:
                    if completed.evidence_slots is not None:
                        proposal.evidence_slots = completed.evidence_slots
                    if completed.issue_impacts is not None:
                        proposal.issue_impacts = completed.issue_impacts
        initial_fixed_candidates = {
            key: proposal.model_copy(deep=True)
            for key, proposal in result.dimension_scores.items()
            if key in fixed_bindings
        }
        if not stable_source_ordinals:
            _apply_fixed_score_evidence(result, fixed_evidence)
        index = EvidenceIndex.build(blocks=blocks, evidence=evidence)
        if course_source_ordinals:
            if score_points:
                for dimension_id, proposal in result.dimension_scores.items():
                    mode = targeted_repairs.get(dimension_id, {}).get("mode")
                    if mode == "rescore" or (
                        mode == "evidence_only" and (proposal.reassessment_reason or "").strip()
                    ):
                        _resolve_rechecked_score_point(proposal, dimension_by_id[dimension_id])
            prior_candidates = _preserve_evidence_only_scores(result, targeted_repairs)
            _apply_course_source_ordinals(
                result,
                {slot: index.block_by_id[block_id] for block_id, slot in source_ordinals.items()},
                {} if stable_source_ordinals else fixed_evidence,
            )
            isolated = _isolate_course_evidence_errors(
                result,
                dimension_by_id,
                index,
                retain_rejections=True,
                require_finding_evidence_for_score=score_points,
            )
            for dimension_id, candidate in prior_candidates.items():
                if accepted := isolated.dimension_scores.get(dimension_id):
                    accepted.paper_evidence = _merge_reference_lists(
                        _verified_score_references(candidate.paper_evidence, dimension_id, index),
                        accepted.paper_evidence,
                        key=lambda ref: ref.block_id or "",
                    )
        else:
            isolated = _isolate_course_evidence_errors(
                result, dimension_by_id, index, require_finding_evidence_for_score=score_points
            )
        _bind_fixed_issues(isolated, fixed_bindings, dimension_by_id)
        for key in initial_fixed_candidates.keys() - isolated.dimension_scores.keys():
            proposal = initial_fixed_candidates[key]
            proposal.model_score = None
            isolated.rejected_dimension_scores[key] = proposal
        return isolated
    if repair_baseline is not None:
        current_index = EvidenceIndex.build(blocks=blocks, evidence=evidence)
        return _merge_repaired_references(
            baseline=repair_baseline,
            candidate=result,
            block_ids=set(initial_index.block_ids),
            evidence_ids=set(current_index.evidence_ids),
            block_by_id=current_index.block_by_id,
        )
    return result


def _course_targeted_repair_payload(
    context: dict[str, object],
    tasks: dict[str, dict[str, object]],
    source_ordinals: dict[str, str],
) -> dict[str, object]:
    if not tasks:
        return context
    return {
        **context,
        "targeted_score_repairs": {
            dimension_id: {
                **{key: value for key, value in task.items() if key != "preferred_block_ids"},
                "preferred_evidence_slots": [
                    source_ordinals[block_id]
                    for block_id in cast(list[str], task.get("preferred_block_ids", []))
                    if block_id in source_ordinals
                ],
            }
            for dimension_id, task in tasks.items()
        },
    }


def _identify_course_feedback(findings: list[ReviewFinding], reviewer_id: str) -> None:
    prefix = f"{reviewer_id}:"
    identifiers: set[str] = set()
    for finding in findings:
        identifier = finding.finding_id
        if not identifier.startswith(prefix):
            identifier = prefix + identifier
        unique_id = identifier
        suffix = 2
        while unique_id in identifiers:
            unique_id = f"{identifier}:{suffix}"
            suffix += 1
        finding.finding_id = unique_id
        identifiers.add(unique_id)


def _issue_owner(finding: dict[str, object]) -> str:
    return str(finding.get("primary_dimension_id") or finding.get("dimension_id") or "")


def _fixed_issue_slots(
    fixed_bindings: dict[str, list[str]], findings: list[dict[str, object]]
) -> dict[str, dict[str, dict[str, object]]]:
    by_id = {finding["finding_id"]: finding for finding in findings}
    slots: dict[str, dict[str, dict[str, object]]] = {}
    for dimension_id, identifiers in fixed_bindings.items():
        entries = slots[dimension_id] = {}
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("fixed scoring issues contain duplicate IDs")
        for ordinal, identifier in enumerate(identifiers, start=1):
            finding = by_id.get(identifier)
            if (
                finding is None
                or finding.get("affects_score") is not True
                or _issue_owner(finding) != dimension_id
            ):
                raise ValueError("fixed scoring issue is unavailable for its dimension")
            entries[str(ordinal)] = {
                field: finding[field]
                for field in ("claim", "rationale", "severity", "paper_evidence")
                if field in finding
            }
    return slots


def _fixed_score_evidence(
    fixed_bindings: dict[str, list[str]],
    findings: list[dict[str, object]],
    index: EvidenceIndex,
    *,
    source_ordinals: dict[str, str] | None = None,
) -> dict[str, dict[str, DocumentBlock]]:
    candidates: dict[str, dict[str, DocumentBlock]] = {key: {} for key in fixed_bindings}
    for finding in findings:
        dimension_id = str(finding.get("dimension_id") or "")
        if dimension_id not in candidates:
            continue
        references = finding.get("paper_evidence")
        if not isinstance(references, list):
            continue
        for raw in references:
            try:
                reference = EvidenceRef.model_validate(raw)
            except ValidationError:
                continue
            block = index.block_by_id.get(reference.block_id or "")
            if block is None or not normalize_text(block.text) or evidence_reference_errors(
                owner=dimension_id, paper_evidence=[reference], external_evidence=[], index=index
            ):
                continue
            candidates[dimension_id][block.block_id] = block
    if source_ordinals is not None:
        return {
            dimension_id: {
                source_ordinals[block_id]: block
                for block_id, block in blocks.items()
                if block_id in source_ordinals
            }
            for dimension_id, blocks in candidates.items()
        }
    return {
        dimension_id: {str(slot): block for slot, block in enumerate(blocks.values(), start=1)}
        for dimension_id, blocks in candidates.items()
    }


def _apply_fixed_score_evidence(
    result: ReviewerResult, shortlists: dict[str, dict[str, DocumentBlock]]
) -> None:
    for dimension_id, shortlist in shortlists.items():
        proposal = result.dimension_scores.get(dimension_id)
        if proposal is None or proposal.evidence_slots is None:
            continue
        slots = proposal.evidence_slots
        if not slots or len(set(slots)) != len(slots) or set(slots) - shortlist.keys():
            result.pending_dimensions[dimension_id] = "固定计分复评引用了无效或重复的原文序号。"
            result.dimension_scores.pop(dimension_id)
            continue
        proposal.paper_evidence = [_score_reference(shortlist[slot]) for slot in slots]


def _score_reference(block: DocumentBlock) -> EvidenceRef:
    return EvidenceRef(
        kind=EvidenceKind.PAPER,
        evidence_id=block.block_id,
        block_id=block.block_id,
        page=block.page,
        quote=block.text,
    )


def _filter_score_repair_findings(
    result: ReviewerResult,
    rebuild_dimensions: set[str],
    targeted_repairs: dict[str, dict[str, object]],
) -> None:
    allowed_dimensions = rebuild_dimensions | {
        dimension_id
        for dimension_id, proposal in result.dimension_scores.items()
        if targeted_repairs.get(dimension_id, {}).get("mode") == "evidence_only"
        and (proposal.reassessment_reason or "").strip()
    }
    result.findings = [
        finding for finding in result.findings if finding.dimension_id in allowed_dimensions
    ]


def _preserve_evidence_only_scores(
    result: ReviewerResult, targeted_repairs: dict[str, dict[str, object]]
) -> dict[str, ScoreProposal]:
    prior_candidates = {}
    for dimension_id, task in targeted_repairs.items():
        proposal = result.dimension_scores.get(dimension_id)
        if (
            task["mode"] == "evidence_only"
            and proposal is not None
            and not (proposal.reassessment_reason or "").strip()
        ):
            candidate = ScoreProposal.model_validate(task["candidate"])
            prior_candidates[dimension_id] = candidate
            result.dimension_scores[dimension_id] = candidate.model_copy(
                update={
                    "paper_evidence": proposal.paper_evidence,
                    "evidence_slots": proposal.evidence_slots,
                },
                deep=True,
            )
    return prior_candidates


def _apply_course_source_ordinals(
    result: ReviewerResult,
    blocks_by_ordinal: dict[str, DocumentBlock],
    fixed_evidence: dict[str, dict[str, DocumentBlock]],
) -> None:
    ordinals_by_block_id = {block.block_id: slot for slot, block in blocks_by_ordinal.items()}
    for dimension_id, proposal in result.dimension_scores.items():
        slots = proposal.evidence_slots
        if slots is None or dimension_id in fixed_evidence:
            continue
        errors = []
        resolved_slots = [ordinals_by_block_id.get(slot, slot) for slot in slots]
        unique_slots = list(dict.fromkeys(resolved_slots))
        unknown_slots = [slot for slot in unique_slots if slot not in blocks_by_ordinal]
        if not slots:
            errors.append("分项未选择原文序号。")
        if unknown_slots:
            errors.append(f"分项包含无效的原文序号：{'、'.join(unknown_slots)}。")
        if len(unique_slots) != len(slots):
            errors.append("分项包含重复的原文序号。")
        if errors:
            result.score_evidence_errors[dimension_id] = errors
            result.pending_dimensions[dimension_id] = " ".join(errors)
        else:
            proposal.evidence_slots = unique_slots
        proposal.paper_evidence = [
            _score_reference(block)
            for slot in unique_slots
            if (block := blocks_by_ordinal.get(slot)) is not None
        ]


def _has_concrete_impact(impact: str) -> bool:
    text = normalize_text(impact).strip(" 。.!")
    return any(char.isalnum() for char in text) and text not in {
        "已考虑", "考虑了", "已计入", "已核对", "有影响", "无影响", "无", "是",
    }


def _apply_fixed_band_position(proposal: ScoreProposal, dimension: RubricDimension) -> bool:
    if proposal.band_position is None:
        return True
    anchors = [anchor for anchor in dimension.anchors if anchor.label == proposal.anchor_label]
    if len(anchors) != 1:
        return False
    anchor = anchors[0]
    if not anchor.minimum.is_integer():
        return False
    points = COURSE_SCORE_POINTS.get(int(anchor.minimum))
    if points is None:
        return False
    point_index = {"low": 0, "middle": 1, "high": 2}[proposal.band_position]
    point = points[point_index]
    if point > anchor.maximum:
        return False
    proposal.model_score, proposal.score = proposal.score, float(point)
    return True


def _resolve_rechecked_score_point(proposal: ScoreProposal, dimension: RubricDimension) -> None:
    if proposal.band_position is None:
        return
    for anchor in dimension.anchors:
        if (
            anchor.label == proposal.anchor_label
            and anchor.minimum <= proposal.score <= anchor.maximum
            and proposal.score not in COURSE_SCORE_POINTS.get(int(anchor.minimum), ())
        ):
            _apply_fixed_band_position(proposal, dimension)
            return


def _bind_fixed_issues(
    result: ReviewerResult,
    fixed_bindings: dict[str, list[str]],
    dimensions: dict[str, RubricDimension],
) -> None:
    for dimension_id, identifiers in fixed_bindings.items():
        proposal = result.dimension_scores.get(dimension_id)
        if proposal is None:
            continue
        proposal.model_score = None
        slots = {str(ordinal): identifier for ordinal, identifier in enumerate(identifiers, 1)}
        impacts = proposal.issue_impacts
        if impacts is None:
            reason = "固定计分清单复评缺少逐项影响说明。"
        else:
            impacts = {
                key: impact for key, impact in impacts.items() if key.strip() or impact.strip()
            }
            missing = slots.keys() - impacts.keys()
            unexpected = impacts.keys() - slots.keys()
            unexplained = {
                key for key, impact in impacts.items()
                if not _has_concrete_impact(impact)
            }
            if missing or unexpected or unexplained:
                reason = "固定计分清单复评未覆盖全部预定序号。"
                if missing:
                    reason += f"缺少序号：{'、'.join(sorted(missing))}。"
                if unexpected:
                    reason += f"出现多余序号（{len(unexpected)} 项）。"
                if unexplained:
                    reason += f"未说明具体影响（{len(unexplained)} 项）。"
            elif not _apply_fixed_band_position(proposal, dimensions[dimension_id]):
                reason = "复评档位无法对应唯一评分锚点或合法分点。"
            else:
                proposal.finding_ids = list(identifiers)
                proposal.issue_impacts = {
                    identifier: impacts[slot].strip() for slot, identifier in slots.items()
                }
                continue
        result.rejected_dimension_scores[dimension_id] = result.dimension_scores.pop(dimension_id)
        result.pending_dimensions[dimension_id] = reason


def _verified_score_references(
    references: list[EvidenceRef], dimension_id: str, index: EvidenceIndex
) -> list[EvidenceRef]:
    return [
        reference
        for reference in references
        if reference.page is not None
        and (reference.quote or "").strip()
        and not evidence_reference_errors(
            owner=dimension_id, paper_evidence=[reference], external_evidence=[], index=index
        )
    ]


def _isolate_course_verification(finding: ReviewFinding, index: EvidenceIndex) -> bool:
    if not finding.needs_human_check and finding.observation_kind != "verification":
        return False
    finding.needs_human_check = True
    finding.observation_kind = "verification"
    finding.affects_score = False
    finding.paper_evidence = [
        ref for ref in finding.paper_evidence
        if not evidence_reference_errors(
            owner=finding.finding_id, paper_evidence=[ref], external_evidence=[], index=index,
        )
    ]
    finding.external_evidence = [
        ref for ref in finding.external_evidence
        if not evidence_reference_errors(
            owner=finding.finding_id, paper_evidence=[], external_evidence=[ref], index=index,
        )
    ]
    if not finding.paper_evidence and finding.severity in {Severity.CRITICAL, Severity.MAJOR}:
        finding.severity = Severity.SUGGESTION
    return True


def _isolate_course_evidence_errors(
    result: ReviewerResult,
    dimensions: dict[str, RubricDimension],
    index: EvidenceIndex,
    *,
    retain_rejections: bool = False,
    require_finding_evidence_for_score: bool = True,
) -> ReviewerResult:
    reference_sets = [finding.paper_evidence for finding in result.findings]
    reference_sets.extend(proposal.paper_evidence for proposal in result.dimension_scores.values())
    for references in reference_sets:
        for reference in references:
            block = index.block_by_id.get(reference.block_id or "")
            if reference.kind is not EvidenceKind.PAPER or block is None:
                continue
            if reference.quote is None:
                reference.quote = block.text
                reference.page = block.page
            elif (quote := normalize_text(reference.quote)) and quote in normalize_text(block.text):
                reference.page = block.page

    valid_findings = []
    for finding in result.findings:
        if _isolate_course_verification(finding, index):
            valid_findings.append(finding)
            continue
        errors = evidence_reference_errors(
            owner=finding.finding_id,
            paper_evidence=finding.paper_evidence,
            external_evidence=finding.external_evidence,
            index=index,
        )
        if errors:
            if finding.affects_score and require_finding_evidence_for_score:
                result.pending_dimensions[finding.dimension_id] = (
                    f"评分问题的原文或来源校验失败（{finding.finding_id}）。"
                )
                if retain_rejections:
                    result.score_evidence_errors.setdefault(finding.dimension_id, []).extend(
                        [result.pending_dimensions[finding.dimension_id], *errors]
                    )
        else:
            valid_findings.append(finding)
    result.findings = valid_findings
    for dimension_id in dimensions:
        proposal = result.dimension_scores.get(dimension_id)
        if proposal:
            references = proposal.paper_evidence
            errors = evidence_reference_errors(
                owner=dimension_id,
                paper_evidence=references,
                external_evidence=[],
                index=index,
            )
            incomplete = any(
                ref.page is None or not (ref.quote or "").strip() for ref in references
            )
            if retain_rejections:
                details = [*result.score_evidence_errors.get(dimension_id, []), *errors]
                if not references and not details:
                    details.append("分项评分缺少原文证据。")
                if incomplete:
                    details.append("分项引用的原文位置或引文不完整。")
                if details:
                    result.score_evidence_errors[dimension_id] = details
                    result.pending_dimensions[dimension_id] = " ".join(details)
            elif not references or incomplete or errors:
                result.pending_dimensions[dimension_id] = "分项的原文位置或引文校验失败。"
        if proposal is None or dimension_id in result.pending_dimensions:
            result.dimension_scores.pop(dimension_id, None)
            reason = result.pending_dimensions.get(dimension_id, "").strip()
            if retain_rejections:
                if proposal is not None:
                    result.rejected_dimension_scores[dimension_id] = proposal.model_copy(
                        update={
                            "paper_evidence": _verified_score_references(
                                proposal.paper_evidence, dimension_id, index
                            ),
                        },
                        deep=True,
                    )
                elif not reason:
                    reason = "未提交该分项的评分或原稿核对理由。"
                    result.score_evidence_errors[dimension_id] = [reason]
            result.pending_dimensions[dimension_id] = reason or "未提交有效评分或复核理由。"
    return result


def _policy_assessment_errors(
    *,
    result: ReviewerResult,
    reviewer_id: str,
    dimensions: dict[str, RubricDimension],
    hard_rule_ids: set[str],
    scoring_enabled: bool,
    evidence_index: EvidenceIndex,
) -> list[str]:
    errors: list[str] = []
    assessments = result.criterion_assessments
    assessment_ids = [item.criterion_id for item in assessments]
    if len(assessment_ids) != len(set(assessment_ids)):
        errors.append("criterion assessment ids must be unique")
    unknown = sorted(set(assessment_ids) - set(dimensions))
    if unknown:
        errors.append(f"criterion assessments contain unassigned dimensions: {unknown}")
    # A policy-aware scored invocation must assess every assigned 0-4 criterion.
    policy_dimensions = {
        identifier
        for identifier, dimension in dimensions.items()
        if dimension.minimum_score == 0 and dimension.maximum_score == 4
    }
    if scoring_enabled and policy_dimensions and set(assessment_ids) != policy_dimensions:
        errors.append(
            "criterion assessments must cover every assigned 0-4 dimension; "
            f"missing={sorted(policy_dimensions - set(assessment_ids))}, "
            f"extra={sorted(set(assessment_ids) - policy_dimensions)}"
        )
    for assessment in assessments:
        dimension = dimensions.get(assessment.criterion_id)
        if assessment.reviewer_id != reviewer_id:
            errors.append(
                f"{assessment.criterion_id}: criterion reviewer_id does not match assignment"
            )
        if dimension is None:
            continue
        if abs(assessment.weight - dimension.weight) > 0.001:
            errors.append(
                f"{assessment.criterion_id}: assessment weight {assessment.weight} "
                f"does not match rubric weight {dimension.weight}"
            )
        errors.extend(
            _reference_list_errors(
                label=f"criterion {assessment.criterion_id}",
                paper_references=assessment.paper_evidence,
                external_references=assessment.external_evidence,
                evidence_index=evidence_index,
            )
        )
        policy = dimension.evidence_policy
        if policy.paper_evidence_required and not assessment.paper_evidence:
            errors.append(f"{assessment.criterion_id}: paper evidence is required")
        if policy.external_evidence_required and not assessment.external_evidence:
            errors.append(f"{assessment.criterion_id}: external evidence is required")
        if (
            len(assessment.paper_evidence) + len(assessment.external_evidence)
            < policy.minimum_references
        ):
            errors.append(f"{assessment.criterion_id}: evidence count is below the rubric minimum")

    rule_ids = [assessment.rule_id for assessment in result.hard_rule_assessments]
    if len(rule_ids) != len(set(rule_ids)):
        errors.append("hard rule assessment ids must be unique")
    unknown_rules = sorted(set(rule_ids) - hard_rule_ids)
    if unknown_rules:
        errors.append(f"hard rule assessments contain unknown rules: {unknown_rules}")
    if hard_rule_ids and set(rule_ids) != hard_rule_ids:
        errors.append(
            "hard rule assessments must cover every assigned rule; "
            f"missing={sorted(hard_rule_ids - set(rule_ids))}"
        )
    prohibited = {HardRuleStatus.CONFIRMED, HardRuleStatus.DISMISSED}
    for rule_assessment in result.hard_rule_assessments:
        if rule_assessment.reviewer_id != reviewer_id:
            errors.append(
                f"{rule_assessment.rule_id}: hard rule reviewer_id does not match assignment"
            )
        if rule_assessment.status in prohibited:
            errors.append(
                f"{rule_assessment.rule_id}: AI reviewer cannot set human-confirmed status "
                f"{rule_assessment.status.value}"
            )
        errors.extend(
            _reference_list_errors(
                label=f"hard rule {rule_assessment.rule_id}",
                paper_references=rule_assessment.paper_evidence,
                external_references=rule_assessment.external_evidence,
                evidence_index=evidence_index,
            )
        )
    return errors


def _reference_list_errors(
    *,
    label: str,
    paper_references: list[EvidenceRef],
    external_references: list[EvidenceRef],
    evidence_index: EvidenceIndex,
) -> list[str]:
    errors: list[str] = []
    for reference in paper_references:
        if reference.kind is not EvidenceKind.PAPER:
            errors.append(f"{label}: paper_evidence contains non-paper reference")
        elif reference.block_id not in evidence_index.block_pages:
            errors.append(f"{label}: unknown paper block {reference.block_id}")
        elif (
            reference.page is not None
            and reference.page != evidence_index.block_pages[reference.block_id]
        ):
            errors.append(
                f"{label}: paper evidence page {reference.page} does not match "
                f"block page {evidence_index.block_pages[reference.block_id]}"
            )
    for reference in external_references:
        if reference.kind is not EvidenceKind.EXTERNAL:
            errors.append(f"{label}: external_evidence contains non-external reference")
        elif reference.evidence_id not in evidence_index.evidence_ids:
            errors.append(f"{label}: unknown external evidence {reference.evidence_id}")
    return errors


def _repair_constraint_errors(
    *,
    baseline: ReviewerResult,
    candidate: ReviewerResult,
    block_ids: set[str],
    evidence_ids: set[str],
) -> list[str]:
    errors: list[str] = []
    baseline_by_id = {finding.finding_id: finding for finding in baseline.findings}
    candidate_by_id = {finding.finding_id: finding for finding in candidate.findings}
    baseline_ids = set(baseline_by_id)
    candidate_ids = set(candidate_by_id)
    if baseline_ids != candidate_ids:
        errors.append(
            "evidence repair must preserve the exact finding_id set; "
            f"missing={sorted(baseline_ids - candidate_ids)}, "
            f"added={sorted(candidate_ids - baseline_ids)}"
        )
    for finding_id in sorted(baseline_ids & candidate_ids):
        source = baseline_by_id[finding_id]
        repaired = candidate_by_id[finding_id]
        if repaired.reviewer_id != source.reviewer_id:
            errors.append(f"{finding_id}: evidence repair changed reviewer_id")
        if repaired.dimension_id != source.dimension_id:
            errors.append(f"{finding_id}: evidence repair changed dimension_id")
        if repaired.severity != source.severity:
            errors.append(f"{finding_id}: evidence repair changed severity")
        required_blocks = {
            reference.block_id
            for reference in source.paper_evidence
            if reference.kind is EvidenceKind.PAPER and reference.block_id in block_ids
        }
        candidate_blocks = {reference.block_id for reference in repaired.paper_evidence}
        missing_blocks = sorted(required_blocks - candidate_blocks)
        if missing_blocks:
            errors.append(
                f"{finding_id}: evidence repair removed valid paper blocks {missing_blocks}"
            )
        required_evidence = {
            reference.evidence_id
            for reference in source.external_evidence
            if reference.kind is EvidenceKind.EXTERNAL and reference.evidence_id in evidence_ids
        }
        candidate_evidence = {reference.evidence_id for reference in repaired.external_evidence}
        missing_evidence = sorted(required_evidence - candidate_evidence)
        if missing_evidence:
            errors.append(
                f"{finding_id}: evidence repair removed valid external evidence {missing_evidence}"
            )
    return errors


def _merge_repaired_references(
    *,
    baseline: ReviewerResult,
    candidate: ReviewerResult,
    block_ids: set[str],
    evidence_ids: set[str],
    block_by_id: dict[str, DocumentBlock],
) -> ReviewerResult:
    candidate_by_id = {finding.finding_id: finding for finding in candidate.findings}
    merged_findings: list[ReviewFinding] = []
    for source in baseline.findings:
        repaired = candidate_by_id[source.finding_id]
        paper_references = _merge_reference_lists(
            [
                ref
                for ref in source.paper_evidence
                if ref.kind is EvidenceKind.PAPER
                and ref.block_id in block_ids
                and _valid_source_quote(ref, block_by_id)
            ],
            repaired.paper_evidence,
            key=lambda ref: ref.block_id or "",
        )
        external_references = _merge_reference_lists(
            [
                ref
                for ref in source.external_evidence
                if ref.kind is EvidenceKind.EXTERNAL and ref.evidence_id in evidence_ids
            ],
            repaired.external_evidence,
            key=lambda ref: ref.evidence_id,
        )
        merged_findings.append(
            source.model_copy(
                update={
                    "paper_evidence": paper_references,
                    "external_evidence": external_references,
                },
                deep=True,
            )
        )
    merged_scores = {
        key: value.model_copy(deep=True) for key, value in baseline.dimension_scores.items()
    }
    for key, proposal in merged_scores.items():
        repaired_proposal = candidate.dimension_scores.get(key)
        if repaired_proposal is not None:
            proposal.paper_evidence = _merge_reference_lists(
                [ref for ref in proposal.paper_evidence if _valid_source_quote(ref, block_by_id)],
                repaired_proposal.paper_evidence,
                key=lambda ref: ref.block_id or "",
            )
    return baseline.model_copy(
        update={"findings": merged_findings, "dimension_scores": merged_scores}, deep=True
    )


def _valid_source_quote(reference: EvidenceRef, blocks: dict[str, DocumentBlock]) -> bool:
    block = blocks.get(reference.block_id or "")
    return (
        block is not None
        and (reference.page is None or reference.page == block.page)
        and (not reference.quote or normalize_text(reference.quote) in normalize_text(block.text))
    )


def _merge_reference_lists(
    first: list[EvidenceRef],
    second: list[EvidenceRef],
    *,
    key: Callable[[EvidenceRef], str],
) -> list[EvidenceRef]:
    merged: list[EvidenceRef] = []
    seen: set[str] = set()
    for reference in [*first, *second]:
        identifier = key(reference)
        if identifier not in seen:
            seen.add(identifier)
            merged.append(reference.model_copy(deep=True))
    return merged


def _duplicate_finding_ids(result: ReviewerResult) -> list[str]:
    counts = Counter(finding.finding_id for finding in result.findings)
    return sorted(finding_id for finding_id, count in counts.items() if count > 1)


def _reviewer_template() -> Template:
    path = files("paper_reviewer.agents.prompts").joinpath("reviewer.txt")
    return cast(Template, Template(path.read_text(encoding="utf-8")))
