from __future__ import annotations

import pytest

from paper_reviewer.agents.reviewer import _bind_fixed_issues
from paper_reviewer.domain.review import ReviewerResult, ScoreProposal
from paper_reviewer.domain.rubric import RubricDimension

VALID_IMPACTS = {
    "1": "例证不足削弱结论的可信度。",
    "2": "主张与结论之间缺少逻辑桥梁。",
    "3": "未比较替代方案，难以支撑选择依据。",
}
FIXED_IDS = ["official-F1", "official-F2", "official-F3"]


@pytest.mark.parametrize(
    ("impacts", "diagnostic"),
    [
        ({**VALID_IMPACTS, "": ""}, None),
        ({**VALID_IMPACTS, "\u3000\t": " \n"}, None),
        ({"1": VALID_IMPACTS["1"], "2": VALID_IMPACTS["2"], "": ""}, "缺少序号：3"),
        ({**VALID_IMPACTS, "3": " \n", "": ""}, "未说明具体影响"),
        ({**VALID_IMPACTS, "4": "", "": ""}, "出现多余序号"),
        ({**VALID_IMPACTS, "4": "额外说明"}, "出现多余序号"),
        ({**VALID_IMPACTS, "": "额外说明"}, "出现多余序号"),
    ],
)
def test_fixed_issue_binding_discards_only_blank_placeholders(
    impacts: dict[str, str], diagnostic: str | None,
) -> None:
    result = ReviewerResult(
        reviewer_id="reviewer",
        summary="复评结论。",
        findings=[],
        dimension_scores={
            "argument": ScoreProposal(score=87, explanation="分项理由。", issue_impacts=impacts),
        },
    )

    dimension = RubricDimension(
        dimension_id="argument",
        title="论证",
        description="根据原文评阅。",
        weight=20,
        maximum_score=100,
        checks=["按分档评价。"],
    )

    _bind_fixed_issues(result, {"argument": FIXED_IDS}, {"argument": dimension})

    if diagnostic is None:
        assert result.pending_dimensions == {}
        assert result.rejected_dimension_scores == {}
        bound = result.dimension_scores["argument"]
        assert bound.finding_ids == FIXED_IDS
        assert bound.issue_impacts == dict(zip(FIXED_IDS, VALID_IMPACTS.values(), strict=True))
    else:
        assert result.dimension_scores == {}
        assert diagnostic in result.pending_dimensions["argument"]
        assert result.rejected_dimension_scores["argument"].issue_impacts == impacts
