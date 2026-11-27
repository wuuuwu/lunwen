"""Run five labelled papers through the current course scoring policy."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from course_benchmark import ROOT, RUBRIC, load_structured_inputs, run, write_json

from paper_reviewer.application.course_benchmark import evaluation_metrics, load_manifest
from paper_reviewer.config import load_rubric
from paper_reviewer.domain.rubric import RubricProfile

DEFAULT_DATASET = (
    ROOT.parent / "lunwen" / "output" / "课程评分系统优化" / "离线评测集_v5"
)
PREVIOUS_RUN = "开发集正式_v6c_清理批阅残留"
# Low score, PDF with possible missing media, either side of 85, high score.
SAMPLE_IDS = (89, 96, 62, 1, 91)
BASELINE = 85


def build_summary(output: Path, rubric: RubricProfile) -> dict[str, Any]:
    rows = [
        json.loads((output / f"development-{sample_id:03}-1.json").read_text(encoding="utf-8"))
        for sample_id in SAMPLE_IDS
    ]
    valid = [row for row in rows if row["suggested_score"] is not None]
    baseline_rows = [
        {"id": row["id"], "teacher_score": row["teacher_score"], "suggested_score": BASELINE}
        for row in valid
    ]
    system_metrics = evaluation_metrics(rows)
    baseline_metrics = evaluation_metrics(baseline_rows)
    within_five = sum(abs(row["suggested_score"] - row["teacher_score"]) <= 5 for row in valid)
    version = json.loads((output / "evaluation-version.json").read_text(encoding="utf-8"))
    structured = "structured_input_sha256" in version
    cases = []
    for row in rows:
        scored = {
            key: proposal["score"]
            for review in row.get("reviews", [])
            for key, proposal in review.get("dimension_scores", {}).items()
        }
        suggested = row["suggested_score"]
        cases.append(
            {
                "id": row["id"],
                "teacher_score": row["teacher_score"],
                "total_score": row.get("total_score"),
                "suggested_score": suggested,
                "difference": None if suggested is None else suggested - row["teacher_score"],
                "dimensions": {d.title: scored.get(d.dimension_id) for d in rubric.dimensions},
                "status": row["review_status"],
                "review_reasons": row.get("review_reasons", []),
                "error_type": row.get("error_type"),
                "details": f"development-{row['id']:03}-1.json",
                **(
                    {
                        "structure_artifact": row.get("structure_artifact"),
                        "structure_mode": row.get("structure_mode"),
                        "extraction_issues": row.get("extraction_issues", {}),
                        "scoring_validation": row.get("scoring_validation", {}),
                        "bibliography_status": row.get("document_checks", {}).get(
                            "bibliography_status"
                        ),
                        "bibliography_count": row.get("document_checks", {}).get(
                            "bibliography_count"
                        ),
                        "body_citation_numbers": row.get("document_checks", {}).get(
                            "body_citation_numbers"
                        ),
                    }
                    if structured else {}
                ),
            }
        )
    summary = {
        "structured_inputs": structured,
        "model": version["provider"]["model"],
        "rubric": f"{rubric.rubric_id}@{rubric.version}",
        "cohort": "development",
        "sample_count": len(rows),
        "scored": len(valid),
        "within_five": within_five,
        "mae": system_metrics.get("mae"),
        "signed_bias": system_metrics.get("signed_bias"),
        "matched_baseline": {
            "fixed_score": BASELINE,
            "sample_count": len(valid),
            "mae": baseline_metrics.get("mae"),
            "within_five": sum(abs(BASELINE - row["teacher_score"]) <= 5 for row in valid),
        },
        "cases": cases,
    }
    write_json(output / "summary.json", summary)
    return summary


def render_summary(summary: dict[str, Any]) -> str:
    def display(value: float | None) -> str:
        return "—" if value is None else f"{value:.2f}".rstrip("0").rstrip(".")

    baseline = summary["matched_baseline"]
    lines = [
        "# 人工智能导论 · 五篇评分策略回归",
        "",
        (
            "本次从五篇开发样本原稿生成匿名结构视图。PDF 使用原稿页码，Word 使用段号。"
            if summary["structured_inputs"]
            else "本次使用既有开发集匿名文本。结果用于检查评分策略，原文位置采用文本行号。"
        ),
        "",
        f"- 评分配置 {summary['rubric']}",
        f"- 模型 {summary['model']}",
        f"- 自动出分 {summary['scored']}/{summary['sample_count']} 篇",
        f"- 自动出分且误差 ≤5 分 {summary['within_five']}/{summary['sample_count']} 篇",
        f"- 在同一批 {summary['scored']} 篇有效结果上，系统 MAE {display(summary['mae'])}，"
        f"固定猜 {baseline['fixed_score']} 分的 MAE {display(baseline['mae'])}",
        f"- 系统平均偏差 {display(summary['signed_bias'])} 分（系统减教师）",
        "",
        "| 编号 | 教师分 | 计算总分 | 建议分 | 差值 | 状态 |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for case in summary["cases"]:
        status = "已出分" if case["status"] == "ready" else "待复核"
        if case["error_type"]:
            status = f"运行失败（{case['error_type']}）"
        lines.append(
            f"| [{case['id']:03}]({case['details']}) | {case['teacher_score']} | "
            f"{display(case['total_score'])} | {display(case['suggested_score'])} | "
            f"{display(case['difference'])} | {status} |"
        )
    lines += ["", "## 六维分数", ""]
    titles = list(summary["cases"][0]["dimensions"])
    lines += ["| 编号 | " + " | ".join(titles) + " |", "| --- | " + " | ".join(["---:"] * 6) + " |"]
    for case in summary["cases"]:
        values = " | ".join(display(case["dimensions"][title]) for title in titles)
        lines.append(f"| {case['id']:03} | {values} |")
    if summary["structured_inputs"]:
        states = {
            "identified": "已识别",
            "confirmed_missing": "确认缺失",
            "uncertain": "读取不确定",
        }
        lines += [
            "",
            "## 原文结构",
            "",
            "| 编号 | 参考文献区状态 | 已确认条目 | 正文编号引注 | 标注结果 | 结构记录 |",
            "| --- | --- | ---: | --- | --- | --- |",
        ]
        for case in summary["cases"]:
            artifact = case["structure_artifact"]
            link = f"[查看]({artifact})" if artifact else "—"
            status = states.get(case["bibliography_status"], "—")
            count = case["bibliography_count"]
            numbers = case["body_citation_numbers"]
            cites = "—" if numbers is None else ("、".join(map(str, numbers)) or "无")
            mode = {
                "accepted": "模型标注通过",
                "fallback": "采用本地区段",
                "unreadable": "原件待核对",
                "extraction_failed": "提取结构校验失败",
            }.get(case["structure_mode"], "—")
            lines.append(
                f"| {case['id']:03} | {status} | {display(count)} | {cites} | {mode} | {link} |"
            )
        for key, title in (
            ("extraction_issues", "原文读取待核对"),
            ("scoring_validation", "评分校验待复核"),
        ):
            notes = [
                (case["id"], dimension, reason)
                for case in summary["cases"]
                for dimension, reasons in case[key].items()
                for reason in reasons
            ]
            if notes:
                lines += ["", f"## {title}", ""]
                lines.extend(f"- {sample_id:03} {dim} · {note}" for sample_id, dim, note in notes)
        return "\n".join(lines) + "\n"
    pending = [case for case in summary["cases"] if case["review_reasons"]]
    if pending:
        lines += ["", "## 待复核原因", ""]
        for case in pending:
            for reason in case["review_reasons"]:
                lines.append(f"- {case['id']:03} {reason}")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="用固定五篇匿名课程论文回归当前的 85 分锚点评分。")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET, help="匿名评测集目录")
    parser.add_argument(
        "--structured-inputs", action="store_true", help="由五篇原稿生成匿名结构并评分"
    )
    parser.add_argument("--originals-index", type=Path, help="评分核对数据 JSON，用于本地定位原稿")
    parser.add_argument("--output", type=Path, help="结果目录。续跑同一目录只补未完成篇目")
    parser.add_argument("--provider", help="已保存的连接标识。默认沿用上一次开发评测")
    parser.add_argument("--model", help="覆盖模型名")
    parser.add_argument(
        "--concurrency", type=int, choices=range(1, 5), default=1, help="并发论文数"
    )
    parser.add_argument("--dry-run", action="store_true", help="核对版本和五篇输入，无模型调用")
    args = parser.parse_args()

    rubric = load_rubric(RUBRIC)
    if not rubric.course_scoring or not rubric.course_scoring.uses_anchored_scoring:
        parser.error("当前内置配置未启用课程锚点评分。")
    try:
        corpus = load_manifest(args.dataset / "manifest.json")
    except (OSError, ValueError, KeyError) as error:
        parser.error(f"无法读取或验证匿名评测集 {args.dataset}（{type(error).__name__}）。")
    available = {r["id"]: r for r in corpus["records"] if r["split"] == "development"}
    if not set(SAMPLE_IDS) <= available.keys():
        parser.error("匿名评测集缺少固定的五篇开发样本。请使用离线评测集 v5。")
    print("评分版本", rubric.version, flush=True)
    print(
        "测试样本",
        "、".join(
            f"{sample_id:03}（教师分 {available[sample_id]['score']}）" for sample_id in SAMPLE_IDS
        ),
        flush=True,
    )
    structured_inputs = None
    if args.structured_inputs:
        default_index = (
            args.dataset.parent.parent / "教师评分尺度调查" / "评分核对数据.json"
        )
        try:
            structured_inputs = load_structured_inputs(
                args.originals_index or default_index, SAMPLE_IDS
            )
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.error(f"无法读取原件索引（{type(error).__name__}）。")
        for key, item in structured_inputs.items():
            state = item if isinstance(item, str) else (
                f"{len(item.blocks)} 个匿名原文块，等待 AI 提取结构"
            )
            print(f"原件 {key:03} · {state}", flush=True)
    elif args.originals_index:
        parser.error("--originals-index 需要与 --structured-inputs 一起使用。")
    if args.dry_run:
        return 0

    if args.provider is None:
        previous = args.dataset.parent / PREVIOUS_RUN / "evaluation-version.json"
        try:
            snapshot = json.loads(previous.read_text(encoding="utf-8"))["provider"]
            args.provider = snapshot["provider_ref"]
            args.model = args.model or snapshot["model"]
        except (OSError, ValueError, KeyError):
            parser.error("找不到上次的评分连接，请用 --provider 指定已保存的连接标识。")
    if args.output is None:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        args.output = args.dataset.parent / "五篇策略回归" / stamp
    if args.output.is_dir() and any(args.output.iterdir()):
        if not (args.output / "evaluation-version.json").is_file():
            parser.error("结果目录已有其他文件。请指定新目录。")

    args.split = "development"
    args.limit = None
    args.repetitions = 1
    args.stability = False
    args.rubric = RUBRIC
    try:
        asyncio.run(run(args, sample_ids=SAMPLE_IDS, structured_inputs=structured_inputs))
        summary = build_summary(args.output, rubric)
        report = args.output / "summary.md"
        report.write_text(render_summary(summary), encoding="utf-8")
    except Exception as error:
        # Provider response bodies and credential data must not enter the terminal.
        print(
            f"评测中断（{type(error).__name__}），结果目录 {args.output.resolve()}",
            file=sys.stderr,
        )
        return 1
    print(f"汇总报告 {report.resolve()}", flush=True)
    return int(any(case["error_type"] for case in summary["cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
