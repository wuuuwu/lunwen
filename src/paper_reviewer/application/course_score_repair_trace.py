"""Record safe diagnostics for one course score repair call."""

from __future__ import annotations

import re

from paper_reviewer.agents.loop_components import (
    AgentBudgetExceeded,
    AgentOutputReasonCode,
    EventSink,
    InvalidAgentOutput,
)

_PHASES = {"tool_collection", "final", "repair"}
_FINISH_REASONS = {"stop", "tool_calls", "function_call", "length", "content_filter"}
_RESPONSE_STATUSES = {"completed", "incomplete", "failed", "cancelled", "queued", "in_progress"}
_INCOMPLETE_REASONS = {"max_output_tokens", "content_filter"}
_READ_TOOLS = {"search_paper", "read_blocks", "search_evidence", "read_evidence", "web_search"}
_MODEL_METRICS = (
    "requested_max_output_tokens", "input_tokens", "output_tokens", "reasoning_tokens",
    "tool_call_count", "repair",
)


class CourseScoreRepairTrace:
    def __init__(self, reviewer_id: str, dimensions: list[str], emit: EventSink) -> None:
        self._scope = {"reviewer_id": reviewer_id, "dimensions": dimensions}
        self._emit = emit
        self._stage = "request_setup"
        self._phase: str | None = None
        self._turn: int | str | None = None
        self._operation = "score_repair"

    def started(self) -> None:
        self._record("course_score_repair_started", {"stage": self._stage})

    def agent_event(self, event: str, payload: dict[str, object]) -> None:
        details: dict[str, object] = {"scope": "course_score_repair"}
        if event in {"model_call_started", "model_call_completed", "output_repair_requested"}:
            self._stage = "model_call" if event == "model_call_started" else "output_validation"
            trace_id = payload.get("trace_id")
            self._operation = (
                "field_completion"
                if isinstance(trace_id, str) and ":score_fields:" in trace_id
                else "score_repair"
            )
            phase = _known(payload.get("phase"), _PHASES)
            turn = payload.get("turn")
            if phase is not None:
                self._phase = phase
                details["phase"] = phase
            if type(turn) is int or (
                isinstance(turn, str) and re.fullmatch(r"submit|repair:\d{1,3}", turn)
            ):
                assert isinstance(turn, (int, str))
                self._turn = turn
                details["turn"] = turn
            if finish_reason := _known(payload.get("finish_reason"), _FINISH_REASONS):
                details["finish_reason"] = finish_reason
            for field in _MODEL_METRICS:
                if type(value := payload.get(field)) is int:
                    details[field] = value
        elif event in {"tool_call_started", "tool_call_completed", "tool_call_failed"}:
            self._stage = "tool_execution"
            details["tool"] = _known(payload.get("tool"), _READ_TOOLS) or "other_tool"
            if event == "tool_call_failed":
                details["error_type"] = "invalid_tool_call"
        else:
            return
        details["operation"] = self._operation
        self._record(event, details)

    def failed(self, error: Exception) -> None:
        stage = self._stage
        if isinstance(error, InvalidAgentOutput):
            stage = "output_validation"
        elif isinstance(error, AgentBudgetExceeded):
            stage = "agent_budget"
        details: dict[str, object] = {
            "stage": stage,
            "error_type": type(error).__name__,
            "operation": self._operation,
        }
        if self._phase is not None:
            details["phase"] = self._phase
        if self._turn is not None:
            details["turn"] = self._turn
        if isinstance(error, InvalidAgentOutput) and isinstance(
            error.reason_code, AgentOutputReasonCode
        ):
            details["reason_code"] = error.reason_code.value
        status_code = getattr(error, "status_code", None)
        if type(status_code) is int and 100 <= status_code <= 599:
            details["http_status"] = status_code
        if status := _known(getattr(error, "response_status", None), _RESPONSE_STATUSES):
            details["response_status"] = status
        if reason := _known(getattr(error, "incomplete_reason", None), _INCOMPLETE_REASONS):
            details["incomplete_reason"] = reason
        self._record("course_score_repair_failed", details)

    def completed(self, *, submitted: list[str], accepted: list[str] | None = None) -> None:
        details: dict[str, object] = {"submitted_dimensions": submitted}
        if accepted is not None:
            details["accepted_dimensions"] = accepted
        self._record("course_score_repair_completed", details)

    def _record(self, event: str, details: dict[str, object]) -> None:
        self._emit(event, {**self._scope, **details})


def _known(value: object, allowed: set[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None
