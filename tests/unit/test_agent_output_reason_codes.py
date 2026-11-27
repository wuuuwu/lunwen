from __future__ import annotations

from collections.abc import Callable

import pytest
from pydantic import BaseModel

from paper_reviewer.agents.loop import (
    FINAL_OUTPUT_TOOL_NAME,
    AgentBudget,
    InvalidAgentOutput,
    run_bounded_agent,
)
from paper_reviewer.agents.loop_components import AgentOutputReasonCode
from paper_reviewer.ports.model import ModelRequest, ModelResponse, ToolCall, Usage
from paper_reviewer.tools.registry import ToolRegistry


class Output(BaseModel):
    value: str


class FakeModel:
    def __init__(self, *responses: ModelResponse) -> None:
        self.responses = iter(responses)
        self.requested_limits: list[int] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requested_limits.append(request.max_output_tokens)
        return next(self.responses)


async def run_model(
    model: FakeModel,
    *,
    max_repairs: int = 0,
    max_output_tokens_limit: int = 4096,
    output_validator: Callable[[Output], None] | None = None,
) -> Output:
    return await run_bounded_agent(
        model=model,
        registry=ToolRegistry(),
        allowlist=[],
        system_prompt="system",
        user_prompt="user",
        output_type=Output,
        trace_id="trace",
        budget=AgentBudget(
            max_repairs=max_repairs, max_output_tokens_limit=max_output_tokens_limit
        ),
        output_validator=output_validator,
    )


@pytest.mark.parametrize(
    ("response", "reason", "message"),
    [
        (ModelResponse(), AgentOutputReasonCode.EMPTY_RESPONSE, "neither content nor tool calls"),
        (
            ModelResponse(content="private paper text"),
            AgentOutputReasonCode.MISSING_JSON,
            "does not contain a JSON object",
        ),
        (
            ModelResponse(content='{"value": private}'),
            AgentOutputReasonCode.INVALID_JSON,
            "Expecting value",
        ),
        (
            ModelResponse(
                tool_calls=[
                    ToolCall(id="final", name=FINAL_OUTPUT_TOOL_NAME, arguments={"value": 1})
                ]
            ),
            AgentOutputReasonCode.SCHEMA_VALIDATION,
            "Input should be a valid string",
        ),
        (
            ModelResponse(
                tool_calls=[
                    ToolCall(id="first", name=FINAL_OUTPUT_TOOL_NAME, arguments={}),
                    ToolCall(id="second", name=FINAL_OUTPUT_TOOL_NAME, arguments={}),
                ]
            ),
            AgentOutputReasonCode.MULTIPLE_FINAL_RESULTS,
            "submitted more than one final result",
        ),
        (
            ModelResponse(
                tool_calls=[ToolCall(id="other", name="private-tool-name", arguments={})]
            ),
            AgentOutputReasonCode.UNEXPECTED_FINAL_TOOL,
            "called unexpected final-phase tools",
        ),
        (
            ModelResponse(usage=Usage(output_tokens=4096)),
            AgentOutputReasonCode.OUTPUT_TRUNCATED,
            "exhausted the maximum output token limit",
        ),
    ],
)
async def test_agent_reports_structured_output_failure_reason(
    response: ModelResponse, reason: AgentOutputReasonCode, message: str
) -> None:
    with pytest.raises(InvalidAgentOutput, match=message) as caught:
        await run_model(FakeModel(response))

    assert caught.value.reason_code is reason


async def test_failed_repair_reports_result_validation_reason() -> None:
    def reject(output: Output) -> None:
        raise ValueError(f"invalid source ID {output.value}")

    model = FakeModel(ModelResponse(), ModelResponse(content='{"value":"private-value"}'))
    with pytest.raises(InvalidAgentOutput, match="invalid source ID private-value") as caught:
        await run_model(model, max_repairs=1, output_validator=reject)

    assert caught.value.reason_code is AgentOutputReasonCode.RESULT_VALIDATION
    assert model.requested_limits == [4096, 4096]


async def test_truncation_reason_survives_subsequent_failed_repair() -> None:
    model = FakeModel(
        ModelResponse(content='{"value":', finish_reason="length"),
        ModelResponse(content='{"value": 1}'),
    )
    with pytest.raises(InvalidAgentOutput, match="subsequent repair failed") as caught:
        await run_model(model, max_repairs=1, max_output_tokens_limit=8192)

    assert caught.value.reason_code is AgentOutputReasonCode.OUTPUT_TRUNCATED
    assert model.requested_limits == [4096, 8192]


def test_legacy_invalid_agent_output_accepts_a_message() -> None:
    error = InvalidAgentOutput("legacy message")

    assert str(error) == "legacy message"
    assert error.reason_code is None
