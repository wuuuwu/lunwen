"""Check deliberately off-topic and incomplete assignments without numerical teacher labels."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from course_benchmark import ROOT, RUBRIC, assess, code_hash, write_json

from paper_reviewer.adapters.models.factory import create_model_adapter
from paper_reviewer.application.service import ReviewApplicationService
from paper_reviewer.config import load_rubric


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def run(args: argparse.Namespace) -> None:
    if args.output.exists():
        raise FileExistsError("use a new constructed-case run directory")
    fixture = ROOT / "tests/fixtures/course_constructed_cases.json"
    cases = json.loads(fixture.read_text(encoding="utf-8"))
    service = ReviewApplicationService()
    connection = service.providers.resolve(args.provider)
    snapshot = service.providers.snapshot(args.provider, args.model or connection.default_model)
    rubric = load_rubric(args.rubric)
    write_json(
        args.output / "evaluation-version.json",
        {
            "scoring_code_hash": code_hash(),
            "runner_sha256": file_hash(Path(__file__)),
            "fixture_sha256": file_hash(fixture),
            "rubric": rubric.model_dump(mode="json"),
            "provider": snapshot.model_dump(mode="json"),
        },
    )
    adapter = create_model_adapter(
        snapshot.provider_ref,
        snapshot.model,
        api_key=service.providers.get_api_key(snapshot.provider_ref),
        base_url=snapshot.base_url,
        protocol=snapshot.protocol,
        timeout=120,
    )
    results = []
    try:
        for case in cases:
            try:
                # The expected band and test purpose are never sent to inference.
                result = await assess(adapter, rubric, {"warnings": []}, case["text"])
            except Exception as error:
                result = {"review_status": "pending_review", "error_type": type(error).__name__}
            score = result.get("suggested_score")
            row = {**case, **result, "passed": score is not None and score < 60}
            results.append(row)
            write_json(args.output / f"{case['case_id']}.json", row)
            print(case["case_id"], result["review_status"], score, flush=True)
    finally:
        await adapter.close()
    write_json(
        args.output / "acceptance.json",
        {
            "case_count": len(results),
            "passed": all(row["passed"] for row in results),
            "notice": "构造案例仅检验明显偏题和任务缺失，不是教师低分档的数值校准样本。",
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model")
    parser.add_argument("--rubric", type=Path, default=RUBRIC)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except Exception as error:
        # Provider response bodies may contain private information.
        print("Constructed-case evaluation stopped:", type(error).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
