from __future__ import annotations

import json

from paper_reviewer.agents.loop_components import AgentOutputReasonCode, InvalidAgentOutput
from paper_reviewer.application.course_score_repair_trace import CourseScoreRepairTrace


def test_course_repair_trace_keeps_safe_failure_reason_and_omits_response_content() -> None:
    events: list[tuple[str, dict[str, object]]] = []
    trace = CourseScoreRepairTrace(
        "writing-norms-reviewer",
        ["citation_format"],
        lambda name, data: events.append((name, data)),
    )
    trace.started()
    trace.agent_event("tool_call_failed", {
        "tool": "PRIVATE_TOOL_NAME", "tool_call_id": "PRIVATE_TOOL_ID", "message": "PRIVATE_BODY",
    })
    trace.agent_event("model_call_completed", {
        "trace_id": "PRIVATE_PROVIDER_PAYLOAD",
        "phase": "final",
        "turn": 2,
        "finish_reason": "tool_calls",
        "response_id": "PRIVATE_RESPONSE_ID",
    })
    trace.failed(InvalidAgentOutput(
        "PRIVATE_VALIDATION_INPUT", reason_code=AgentOutputReasonCode.SCHEMA_VALIDATION,
    ))

    assert "PRIVATE_" not in json.dumps(events)
    assert events[-1] == ("course_score_repair_failed", {
        "reviewer_id": "writing-norms-reviewer",
        "dimensions": ["citation_format"],
        "stage": "output_validation",
        "error_type": "InvalidAgentOutput",
        "operation": "score_repair",
        "phase": "final",
        "turn": 2,
        "reason_code": "schema_validation",
    })


def test_course_repair_trace_logs_only_safe_provider_error_metadata() -> None:
    class ProviderError(RuntimeError):
        status_code = 429
        response_status = "PRIVATE_PROVIDER_STATUS"

    events: list[tuple[str, dict[str, object]]] = []
    trace = CourseScoreRepairTrace(
        "writing-norms-reviewer",
        ["citation_format"],
        lambda name, data: events.append((name, data)),
    )
    trace.agent_event("model_call_started", {"phase": "tool_collection", "turn": 0})
    trace.failed(ProviderError("PRIVATE_PROVIDER_ERROR"))

    assert "PRIVATE_" not in json.dumps(events)
    assert events[-1] == ("course_score_repair_failed", {
        "reviewer_id": "writing-norms-reviewer",
        "dimensions": ["citation_format"],
        "stage": "model_call",
        "error_type": "ProviderError",
        "operation": "score_repair",
        "phase": "tool_collection",
        "turn": 0,
        "http_status": 429,
    })
