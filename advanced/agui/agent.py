"""AG-UI backend: stream a `solve_case` investigation (and follow-up chat) as AG-UI events.

`solve_case` is NOT modified. It runs with an ``ObservingGateway`` (same ``call``/``try_call``
interface as ``ResilientGateway``) and an ``ObservingTrace`` (same ``emit`` as ``TraceWriter``);
both push AG-UI events into a queue that the SSE generator drains.

What goes to the browser: tool name + arguments (ids only), a result *summary*
(``evidence_ref``, ``domain``, ``found``, retries), observable trace events and the final output.
Never the raw evidence ``data``, prompts, keys or chain-of-thought.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

from ag_ui.core import (
    BaseEvent,
    EventType,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)

from student_agent.cases import CASE_ID_PATTERN
from student_agent.contracts import Contracts
from student_agent.resilience import EvidenceSource, GatewayError, ResilientGateway, ToolOutcome
from student_agent.trace import TraceWriter

Solver = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]
SourceFactory = Callable[[], AbstractAsyncContextManager[EvidenceSource]]
CaseLoader = Callable[[str], dict[str, Any]]

CASE_IN_TEXT = re.compile(r"\b([A-Z0-9][A-Z0-9_-]{2,63}_\d{3})\b")
_DONE = object()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


# --------------------------------------------------------------------------- observers


class ObservingGateway:
    """Wraps a ResilientGateway; every logical MCP call becomes TOOL_CALL_START/ARGS/END/RESULT."""

    def __init__(self, inner: ResilientGateway, emit: Callable[[BaseEvent], None]) -> None:
        self._inner = inner
        self._emit = emit
        self.stats = inner.stats

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        call_id = _new_id("call")
        self._emit(ToolCallStartEvent(type=EventType.TOOL_CALL_START, tool_call_id=call_id,
                                      tool_call_name=tool_name))
        self._emit(ToolCallArgsEvent(type=EventType.TOOL_CALL_ARGS, tool_call_id=call_id,
                                     delta=json.dumps({"case_id": case_id, **arguments})))
        self._emit(ToolCallEndEvent(type=EventType.TOOL_CALL_END, tool_call_id=call_id))
        retries_before = self._inner.stats.retries
        summary: dict[str, Any]
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            summary = {"ok": False, "error_kind": str(exc.kind), "attempts": exc.attempts,
                       "retries": self._inner.stats.retries - retries_before}
            raise
        except BaseException as exc:
            summary = {"ok": False, "error_kind": type(exc).__name__,
                       "retries": self._inner.stats.retries - retries_before}
            raise
        else:
            data = evidence.get("data") or {}
            summary = {"ok": True, "evidence_ref": evidence.get("evidence_ref"),
                       "domain": evidence.get("domain"), "found": data.get("found", True),
                       "retries": self._inner.stats.retries - retries_before}
            return evidence
        finally:
            self._emit(ToolCallResultEvent(type=EventType.TOOL_CALL_RESULT, tool_call_id=call_id,
                                           message_id=_new_id("msg"), content=json.dumps(summary)))

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        from student_agent.resilience import idempotency_key

        key = idempotency_key(case_id, tool_name, arguments)
        try:
            evidence = await self.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            return ToolOutcome(False, None, exc.kind, str(exc), key)
        return ToolOutcome(True, evidence, None, None, key)

    def forget_case(self, case_id: str) -> None:
        self._inner.forget_case(case_id)


class ObservingTrace:
    """Writes the demo trace file as usual, then mirrors each event to STEP_* / STATE_DELTA."""

    def __init__(self, inner: TraceWriter, emit: Callable[[BaseEvent], None]) -> None:
        self._inner = inner
        self._emit = emit
        self.open_steps: list[str] = []

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        event_type, actor, target = event["event_type"], event["actor"], event.get("target")
        if event_type == "task_assigned" and target:
            self.open_steps.append(target)
            self._emit(StepStartedEvent(type=EventType.STEP_STARTED, step_name=target))
        self._emit(StateDeltaEvent(type=EventType.STATE_DELTA, delta=[{
            "op": "add", "path": "/timeline/-",
            "value": {k: event.get(k) for k in ("occurred_at", "event_type", "actor", "target",
                                                 "decision_code", "tool_name")}
            | {"evidence_refs": event.get("evidence_refs", [])},
        }]))
        if event_type == "handoff" and actor in self.open_steps:
            self.open_steps.remove(actor)
            self._emit(StepFinishedEvent(type=EventType.STEP_FINISHED, step_name=actor))
        return event

    def close_open_steps(self) -> None:
        while self.open_steps:
            self._emit(StepFinishedEvent(type=EventType.STEP_FINISHED,
                                         step_name=self.open_steps.pop()))


# --------------------------------------------------------------------------- chat (rules only)


def answer_from_output(question: str, output: dict[str, Any] | None) -> str:
    """Answer a follow-up strictly from the output already produced in this thread."""
    if not output:
        return ("Chưa có kết quả điều tra trong cuộc hội thoại này. Hãy chọn một case_id "
                "(ví dụ L3A_MOCK_013) để chạy điều tra trước.")
    q = question.lower()
    a = output["assessment"]
    fin = output["financial_resolution"]
    cid = output["case_id"]
    if any(w in q for w in ("hoàn", "refund", "bao nhiêu", "how much", "tiền", "amount")):
        lines = "; ".join(f"{l['reason_code']} {l['amount_brl']:.2f} BRL → {l['entity_id']}"
                          for l in fin["refund_lines"]) or "không có dòng hoàn tiền"
        return f"{cid}: đề xuất hoàn {fin['recommended_refund_brl']:.2f} BRL ({lines})."
    if any(w in q for w in ("trách nhiệm", "responsible", "ai ", "who", "lỗi của")):
        parties = ", ".join(f"{p['party_type']}" + (f" ({p['party_id']})" if p.get("party_id") else "")
                            for p in output["root_cause_analysis"]["responsible_parties"])
        return f"{cid}: bên chịu trách nhiệm là {parties or 'không có (không có lỗi cần xử lý)'}."
    if any(w in q for w in ("bằng chứng", "evidence", "ref", "chứng cứ")):
        refs = output["evidence_refs"]
        return f"{cid}: {len(refs)} evidence_ref được trích dẫn: " + ", ".join(refs) + "."
    if any(w in q for w in ("xung đột", "conflict")):
        conflicts = output["data_conflicts"]
        if not conflicts:
            return f"{cid}: không có xung đột nguồn dữ liệu."
        return f"{cid}: " + "; ".join(
            f"{c['field']} lệch giữa {' và '.join(c['sources'])}, chọn {c['selected_source']} "
            f"({c['resolution_code']})" for c in conflicts) + "."
    if any(w in q for w in ("hành động", "action", "làm gì", "next")):
        return f"{cid}: hành động đề xuất: {', '.join(output['resolution_actions']) or 'không có'}."
    return (f"{cid}: vấn đề chính {a['primary_issue']}, trạng thái {a['case_status']}, "
            f"confidence {a['confidence']}, hoàn {fin['recommended_refund_brl']:.2f} BRL. "
            "Có thể hỏi: hoàn bao nhiêu? ai chịu trách nhiệm? bằng chứng nào? có xung đột không?")


def summarize(output: dict[str, Any]) -> str:
    a = output["assessment"]
    fin = output["financial_resolution"]
    return (f"Đã điều tra xong {output['case_id']}: {a['primary_issue']} ({a['case_status']}, "
            f"confidence {a['confidence']}). Đề xuất hoàn {fin['recommended_refund_brl']:.2f} BRL; "
            f"{len(output['evidence_refs'])} evidence_ref được trích dẫn.")


def text_message(text: str) -> list[BaseEvent]:
    mid = _new_id("msg")
    events: list[BaseEvent] = [TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START,
                                                     message_id=mid, role="assistant")]
    for i in range(0, len(text), 60):  # stream in chunks like a real model would
        events.append(TextMessageContentEvent(type=EventType.TEXT_MESSAGE_CONTENT, message_id=mid,
                                              delta=text[i:i + 60]))
    events.append(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=mid))
    return events


# --------------------------------------------------------------------------- agent


class InvestigationAgent:
    def __init__(self, *, solver: Solver, source_factory: SourceFactory, case_loader: CaseLoader,
                 contracts: Contracts, trace_path: Path) -> None:
        self.solver = solver
        self.source_factory = source_factory
        self.case_loader = case_loader
        self.contracts = contracts
        self.trace_path = trace_path
        self.threads: dict[str, dict[str, Any]] = {}  # thread_id -> last output

    @staticmethod
    def _requested_case(run: RunAgentInput) -> str | None:
        props = run.forwarded_props or {}
        if isinstance(props, dict) and props.get("case_id"):
            return str(props["case_id"])
        for message in reversed(run.messages or []):
            if getattr(message, "role", None) == "user":
                match = CASE_IN_TEXT.search(str(getattr(message, "content", "") or ""))
                return match.group(1) if match else None
        return None

    @staticmethod
    def _last_user_text(run: RunAgentInput) -> str:
        for message in reversed(run.messages or []):
            if getattr(message, "role", None) == "user":
                return str(getattr(message, "content", "") or "")
        return ""

    async def run(self, run: RunAgentInput) -> AsyncIterator[BaseEvent]:
        yield RunStartedEvent(type=EventType.RUN_STARTED, thread_id=run.thread_id, run_id=run.run_id)
        case_id = self._requested_case(run)
        if case_id is None:  # follow-up chat in the same thread: answer from the stored output
            for event in text_message(answer_from_output(self._last_user_text(run),
                                                         self.threads.get(run.thread_id))):
                yield event
            yield RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=run.thread_id,
                                   run_id=run.run_id)
            return
        async for event in self._investigate(run, case_id):
            yield event

    async def _investigate(self, run: RunAgentInput, case_id: str) -> AsyncIterator[BaseEvent]:
        queue: asyncio.Queue[Any] = asyncio.Queue()
        emit = queue.put_nowait
        yield StateSnapshotEvent(type=EventType.STATE_SNAPSHOT, snapshot={
            "status": "running", "case_id": case_id, "timeline": [], "output": None, "error": None})
        trace = ObservingTrace(TraceWriter(self.trace_path, self.contracts), emit)

        async def work() -> dict[str, Any]:
            if not CASE_ID_PATTERN.fullmatch(case_id):
                raise ValueError(f"invalid case_id {case_id!r}")
            case = self.case_loader(case_id)
            async with self.source_factory() as source:
                gateway = ObservingGateway(ResilientGateway(source), emit)
                trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
                output = await self.solver(case, gateway, trace)
                self.contracts.validate_output(output, f"output {case_id}")
                trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator",
                           decision_code=output["assessment"]["primary_issue"])
                return output

        task = asyncio.create_task(work())
        task.add_done_callback(lambda _t: queue.put_nowait(_DONE))
        try:
            while True:
                item = await queue.get()
                if item is _DONE:
                    break
                yield item
            output = task.result()  # re-raises the solver's exception
        except (asyncio.CancelledError, GeneratorExit):  # client went away: stop the investigation
            task.cancel()
            raise
        except BaseException as exc:  # noqa: BLE001 - every failure becomes RUN_ERROR
            while not queue.empty():
                item = queue.get_nowait()
                if item is not _DONE:
                    yield item
            trace.close_open_steps()
            while not queue.empty():
                item = queue.get_nowait()
                if item is not _DONE:
                    yield item
            message = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            yield RunErrorEvent(type=EventType.RUN_ERROR, message=message[:500],
                                code=type(exc).__name__)
            return
        trace.close_open_steps()
        while not queue.empty():
            item = queue.get_nowait()
            if item is not _DONE:
                yield item
        self.threads[run.thread_id] = output
        yield StateDeltaEvent(type=EventType.STATE_DELTA, delta=[
            {"op": "replace", "path": "/output", "value": output},
            {"op": "replace", "path": "/status", "value": "done"},
        ])
        for event in text_message(summarize(output)):
            yield event
        yield RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=run.thread_id, run_id=run.run_id)
