"""Compact course report driven by the persisted, deterministic score summary."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from paper_reviewer.application.course_scoring import course_grade
from paper_reviewer.domain.course_assessment import CourseReferenceSource
from paper_reviewer.domain.review import MetaReview, ReviewFinding
from paper_reviewer.reporting.document import ReportDocument
from paper_reviewer.reporting.presentation import paper_evidence_location


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _numbers(values: list[int]) -> str:
    return "、".join(f"[{value}]" for value in values) or "无"


def _reference_source_location(source: CourseReferenceSource) -> str:
    location = (
        f"第 {source.paragraph_number} 段"
        if source.paragraph_number is not None
        else f"第 {source.page} 页"
    )
    if source.start_line is not None and source.end_line is not None:
        row_range = (
            str(source.start_line) if source.start_line == source.end_line
            else f"{source.start_line}–{source.end_line}"
        )
        location += f"，块内第 {row_range} 行"
    return f"{location}（原文块 {source.block_id}）"


def _number_ranges(numbers: Iterable[int]) -> str:
    ranges: list[tuple[int, int]] = []
    for number in dict.fromkeys(numbers):
        if ranges and ranges[-1][1] + 1 == number:
            ranges[-1] = (ranges[-1][0], number)
        else:
            ranges.append((number, number))
    return "、".join(str(start) if start == end else f"{start}–{end}" for start, end in ranges)


def _reading_scope(
    block_ids: list[str] | None,
    source_ordinals: Mapping[str, str],
    document: ReportDocument,
) -> str:
    if block_ids is None:
        return "未记录"
    if not block_ids:
        return "未识别到可供查阅的原文块"

    paragraphs = document.word_paragraphs
    if paragraphs is not None and all(block_id in paragraphs for block_id in block_ids):
        return f"第 {_number_ranges(paragraphs[block_id] for block_id in block_ids)} 段"

    ordinals = [source_ordinals.get(block_id, "") for block_id in block_ids]
    blocks = (
        f"原文块序号 {_number_ranges(map(int, ordinals))}"
        if all(ordinal.isdecimal() for ordinal in ordinals)
        else "原文块 " + "、".join(block_ids)
    )
    pages = document.pdf_pages if paragraphs is None else None
    if pages is not None and all(block_id in pages for block_id in block_ids):
        return f"第 {_number_ranges(pages[block_id] for block_id in block_ids)} 页（{blocks}）"
    return blocks


def render_course_report(document: ReportDocument) -> str:
    report = MetaReview.model_validate(document.report)
    summary = report.course_score_summary
    assert summary is not None
    rubric = document.rubric
    word_paragraphs = document.word_paragraphs
    metadata = document.submission_metadata
    anchored = bool(rubric.course_scoring and rubric.course_scoring.uses_anchored_scoring)
    grade_score = summary.suggested_score if anchored else report.total_score
    lines = ["# 课程论文 AI 辅助评测报告", "", "## 建议分与参考区间", ""]
    if summary.review_status == "pending_review":
        lines += ["**待复核：暂不出具建议分。**", ""]
        lines += [f"- {_cell(reason)}" for reason in summary.review_reasons]
    else:
        lines += [
            f"**建议分：{summary.suggested_score} 分；参考区间："
            f"{summary.reference_lower}–{summary.reference_upper} 分。**",
            "",
            f"等级：{course_grade(rubric, grade_score)}。"
            "区间为经验参考范围，不是统计置信区间。",
        ]
    if metadata:
        lines += [
            "",
            f"题目：{_cell(metadata.paper_title)}",
            "",
            f"姓名：{_cell(metadata.student_name)}；学号：{_cell(metadata.student_id)}。",
        ]
        if metadata.needs_review:
            lines += ["学生与论文信息为自动提取候选值，使用前需人工核对。"]
    lines += [
        "",
        "## 总体评价",
        "",
        report.overall_summary,
        "",
        "## 分项依据",
        "",
        "| 评价维度 | 分数 | 权重 | 锚点及主要依据 |",
        "| --- | ---: | ---: | --- |",
    ]
    scores = document.dimension_scores or {}
    for dimension in rubric.dimensions:
        proposal = report.dimension_assessments.get(dimension.dimension_id)
        score = proposal.score if proposal else scores.get(dimension.dimension_id)
        value = str(score).removesuffix(".0") if score is not None else "待复核"
        explanation = (
            f"{proposal.anchor_label or ''}：{proposal.explanation}" if proposal else "见原评阅记录"
        )
        if proposal and proposal.upper_band_gap:
            explanation += f" 与上一档的差距为{proposal.upper_band_gap}"
        lines += [f"| {dimension.title} | {value} | {dimension.weight:g}% | {_cell(explanation)} |"]
    if report.total_score is not None:
        total_text = str(report.total_score).removesuffix(".0")
        lines += ["", f"计算总分：{total_text}（按六维权重计算，建议分四舍五入）。"]
    elif report.dimension_assessments:
        lines += [
            "",
            "已列出校验通过的分项，待其余分项复核后计算总分。"
            if anchored else "以上分项为待复核草案，暂不形成计算总分。",
        ]
    if anchored:
        below_anchor = [
            (d, report.dimension_assessments[d.dimension_id])
            for d in rubric.dimensions
            if d.dimension_id in report.dimension_assessments
            and report.dimension_assessments[d.dimension_id].score < 85
        ]
        if below_anchor:
            dimension, proposal = max(
                below_anchor, key=lambda item: (85 - item[1].score) * item[0].weight
            )
            if proposal.paper_evidence:
                evidence = proposal.paper_evidence[0]
                location = paper_evidence_location(
                    evidence.block_id, evidence.page or "?", word_paragraphs
                )
                lines += [
                    "",
                    f"**主要短板为{dimension.title}。** "
                    f"{_cell(proposal.explanation)}（{location}）",
                ]
    unique: list[ReviewFinding] = []
    seen: set[tuple[bool, str]] = set()
    for finding in report.findings:
        requires_verification = (
            finding.needs_human_check or finding.observation_kind == "verification"
        )
        group = (
            requires_verification,
            finding.finding_id if requires_verification else (
                finding.duplicate_group or finding.finding_id
            ),
        )
        if group not in seen:
            unique.append(finding)
            seen.add(group)
    strengths = [f for f in unique if f.observation_kind == "strength" and not f.needs_human_check]
    if strengths:
        lines += ["", "主要优点：" + "；".join(_cell(f.claim) for f in strengths) + "。"]
    lines += ["", "## 合并后的修改建议", ""]
    issues = [
        f for f in unique
        if f.affects_score
        and not f.needs_human_check
        and f.observation_kind not in {"strength", "verification"}
    ]
    improvements = [
        f
        for f in unique
        if not f.affects_score
        and f.observation_kind not in {"strength", "verification"}
        and not f.needs_human_check
    ]
    if not issues:
        lines += ["未发现需要单列的评分问题。"]
    for finding in issues:
        lines += [
            f"- **{_cell(finding.claim)}**：{_cell(finding.recommendation)}"
            f"（主要归属：{_dimension(document, finding)}；{finding.finding_id}）"
        ]
    if improvements:
        lines += ["", "可选提升（不作为扣分依据）：", ""]
        lines += [f"- {_cell(f.claim)}：{_cell(f.recommendation)}" for f in improvements]
    lines += ["", "## 待核验事项", ""]
    checks = report.document_checks
    pending = list(report.human_checks)
    if checks:
        pending.extend(checks.warnings)
    pending.extend(
        f.claim
        for f in report.findings
        if f.needs_human_check or f.observation_kind == "verification"
    )
    lines += [f"- {_cell(item)}" for item in dict.fromkeys(pending)] or ["未新增待核验事项。"]
    lines += [
        "",
        "本结果仅供教师评阅参考，不是教师正式成绩。"
        "使用 AI、未作 AI 声明及引用瑕疵均不能直接推导学术违规。",
        "",
        "## 附录：确定性检查与证据",
        "",
    ]
    if checks:
        english_count = checks.english_number_count
        count = checks.body_word_count if checks.body_word_count is not None else "待复核"
        reference_count = (
            checks.bibliography_count
            if checks.bibliography_status != "uncertain"
            and not any("未识别独立参考文献" in w for w in checks.warnings)
            else "待复核"
        )
        lines += [
            "| 文档检查 | 结果 |",
            "| --- | --- |",
            f"| 文末条目数 | {reference_count} |",
            f"| 正文引用编号 | {_numbers(checks.body_citation_numbers)} |",
            f"| 已引但文末缺失 | {_numbers(checks.missing_reference_numbers)} |",
            f"| 文末有但正文未标注 | {_numbers(checks.uncited_reference_numbers)} |",
            f"| 正文字数 | {count} |",
            f"| 汉字数 | {checks.han_count if checks.han_count is not None else '待复核'} |",
            f"| 英文单词及数字串 | {english_count if english_count is not None else '待复核'} |",
            "",
            f"字数规则（{checks.version}）：{checks.word_count_rule}。",
            "",
        ]
        if checks.reference_entries:
            lines += [
                "文献条目的原文位置",
                "",
                "| 原编号 | 原文位置 |",
                "| --- | --- |",
            ]
            for entry in checks.reference_entries:
                number = f"[{entry.number}]" if entry.number is not None else "无编号"
                source_locations = "、".join(
                    _reference_source_location(source) for source in entry.sources
                )
                lines.append(f"| {number} | {_cell(source_locations)} |")
            lines.append("")
    if (
        checks is None
        and not report.dimension_assessments
        and summary.review_status == "pending_review"
    ):
        lines += ["原文结构待复核，评分证据尚未进入校验。"]
    elif document.audit.passed:
        lines += ["已完成：结构化输出、证据位置与引文匹配检查。"]
    else:
        lines += ["证据检查仍有遗留事项：", ""]
        lines += [f"- {_cell(error)}" for error in document.audit.errors]
    lines += [f"- {_cell(warning)}" for warning in document.audit.warnings]
    reading_scopes = checks.dimension_reading_blocks if checks else {}
    for dimension in rubric.dimensions:
        key = dimension.dimension_id
        proposal = report.dimension_assessments.get(key)
        if checks and reading_scopes:
            scope = _reading_scope(reading_scopes.get(key), checks.source_ordinals, document)
            lines += [
                "", f"**{dimension.title}**", "", f"供评审查阅的原文范围：{_cell(scope)}。", "",
            ]
        elif proposal is not None:
            lines += ["", f"**{dimension.title}：分项支持证据**", ""]
        else:
            continue
        if proposal is None:
            lines.append("分项评分待复核。")
            continue
        if reading_scopes:
            lines += ["分项支持证据", ""]
        lines += [
            f"- {paper_evidence_location(e.block_id, e.page or '?', word_paragraphs)}："
            f"{_cell(e.quote or '见原文位置')}"
            for e in proposal.paper_evidence
        ]
        if reading_scopes:
            lines.append("")
        lines += ["依据问题编号：" + ("、".join(proposal.finding_ids) or "无单列扣分问题") + "。"]
    for finding in unique:
        if not finding.paper_evidence:
            continue
        lines += ["", f"**{finding.finding_id}：{_cell(finding.claim)}**", ""]
        lines += [
            f"- {paper_evidence_location(e.block_id, e.page or '?', word_paragraphs)}："
            f"{_cell(e.quote or '见原文位置')}"
            for e in finding.paper_evidence
        ]
    lines += [
        "",
        "## 附录：运行信息",
        "",
        f"- 任务编号：{report.run_id}",
        f"- 评分配置：{rubric.title} / {rubric.version}",
        f"- 校准版本：{summary.calibration_version}",
        f"- 区间方法：{summary.interval_method}",
        *document.provider_lines,
        "",
    ]
    if rubric.experimental:
        lines += [f"实验状态：{rubric.validation_notice or '尚未完成独立盲测验收。'}", ""]
    return "\n".join(lines)


def _dimension(document: ReportDocument, finding: ReviewFinding) -> str:
    key = finding.primary_dimension_id or finding.dimension_id
    return next((d.title for d in document.rubric.dimensions if d.dimension_id == key), key)
