"""AG-UI stream tests: event ordering, state replay, follow-up chat, RUN_ERROR."""

from __future__ import annotations

import itertools
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from advanced.agui.app import build_app

ROOT = Path(__file__).resolve().parents[2]
CASE_ID = "TEST_DUP_001"
ORDER = "a" * 32
CASE = {"case_id": CASE_ID, "channel": "chat", "received_at": "2018-01-10T00:00:00Z",
        "customer_id": "c" * 32, "referenced_order_ids": [ORDER],
        "customer_message": f"I see the same charge twice for order {ORDER}."}
REQUIRED = {"case_received", "task_assigned", "handoff", "verification_completed", "case_finalized"}


class FakeSource:
    """In-memory evidence source; fails the first ``fail_first`` calls with a 503."""

    def __init__(self, fail_first: int = 0) -> None:
        self.counter = itertools.count(1)
        self.fail_first = fail_first

    async def list_tools(self) -> list[str]:
        return ["get_order", "get_order_items", "get_payments", "get_policy"]

    async def call(self, tool_name: str, *, case_id: str, **args: str) -> dict[str, Any]:
        n = next(self.counter)
        if n <= self.fail_first:
            raise RuntimeError("MCP tool failed: 503 service unavailable, try again")
        data: dict[str, Any] = {
            "get_order": {"order_id": ORDER, "order_status": "delivered",
                          "order_delivered_customer_date": "2018-01-05 10:00:00",
                          "order_estimated_delivery_date": "2018-01-08 00:00:00"},
            "get_order_items": {"order_id": ORDER, "found": True, "items": [
                {"item_id": ORDER + "#1", "seller_id": "s" * 32, "price": 40.0,
                 "freight_value": 10.0, "shipping_limit_date": "2018-01-02 00:00:00"}]},
            "get_payments": {"order_id": ORDER, "found": True, "payments": [
                {"payment_reference": "pay_1", "authorization_id": "auth_1", "payment_sequential": 1,
                 "payment_value": 50.0, "status": "captured"},
                {"payment_reference": "pay_2", "authorization_id": "auth_1", "payment_sequential": 2,
                 "payment_value": 50.0, "status": "captured"}]},
            "get_policy": {"topic": args.get("topic"), "duplicate_capture": "refund the duplicate"},
        }[tool_name]
        domain = {"get_order": "order", "get_order_items": "item", "get_payments": "payment",
                  "get_policy": "policy"}[tool_name]
        return {"schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": f"ev_TEST_{tool_name}_{n:04d}_xxxxxxxxxxxx",
                "result_hash": "sha256:" + "0" * 64, "domain": domain, "data": data}


def make_client(tmp_path: Path, *, solver=None, fail_first: int = 0) -> TestClient:
    @asynccontextmanager
    async def factory():
        yield FakeSource(fail_first)

    kwargs = {"solver": solver} if solver else {}
    app = build_app(ROOT, source_factory=factory, case_loader=lambda cid: dict(CASE, case_id=cid),
                    **kwargs)
    app.state.agent.trace_path = tmp_path / "agui-trace.jsonl"
    return TestClient(app)


def run(client: TestClient, thread: str, *, case_id: str | None = None, question: str | None = None):
    messages = [{"id": "m1", "role": "user", "content": question or f"Điều tra {case_id}"}]
    body = {"threadId": thread, "runId": "run_1", "state": {}, "messages": messages, "tools": [],
            "context": [], "forwardedProps": {"case_id": case_id} if case_id else {}}
    with client.stream("POST", "/agent", json=body) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        raw = "".join(response.iter_text())
    return [json.loads(chunk[len("data: "):]) for chunk in raw.split("\n\n") if chunk.startswith("data: ")]


def apply_patch(doc: Any, ops: list[dict[str, Any]]) -> Any:
    for op in ops:
        parts = op["path"].split("/")[1:]
        parent = doc
        for p in parts[:-1]:
            parent = parent[p]
        key = parts[-1]
        if isinstance(parent, list):
            if op["op"] == "add":
                parent.append(op["value"]) if key == "-" else parent.insert(int(key), op["value"])
            elif op["op"] == "replace":
                parent[int(key)] = op["value"]
        else:
            parent[key] = op["value"]
    return doc


def assert_ordering(events: list[dict[str, Any]]) -> None:
    types = [e["type"] for e in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] in {"RUN_FINISHED", "RUN_ERROR"}
    assert types.count("RUN_FINISHED") + types.count("RUN_ERROR") == 1
    tool_calls: dict[str, list[str]] = {}
    open_text: dict[str, bool] = {}
    open_steps: list[str] = []
    for e in events:
        t = e["type"]
        if t.startswith("TOOL_CALL_"):
            seq = tool_calls.setdefault(e["toolCallId"], [])
            seq.append(t)
        elif t == "TEXT_MESSAGE_START":
            assert e["messageId"] not in open_text
            open_text[e["messageId"]] = True
        elif t == "TEXT_MESSAGE_CONTENT":
            assert open_text.get(e["messageId"]) is True
        elif t == "TEXT_MESSAGE_END":
            assert open_text.get(e["messageId"]) is True
            open_text[e["messageId"]] = False
        elif t == "STEP_STARTED":
            open_steps.append(e["stepName"])
        elif t == "STEP_FINISHED":
            assert e["stepName"] in open_steps
            open_steps.remove(e["stepName"])
    for seq in tool_calls.values():
        assert seq == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"]
    assert not any(open_text.values())
    assert open_steps == []


def test_investigation_stream_respects_ordering_rules(tmp_path: Path) -> None:
    events = run(make_client(tmp_path), "t1", case_id=CASE_ID)
    assert_ordering(events)
    assert events[-1]["type"] == "RUN_FINISHED"
    tool_names = [e["toolCallName"] for e in events if e["type"] == "TOOL_CALL_START"]
    assert tool_names[:2] == ["get_order", "get_order_items"]
    assert "get_payments" in tool_names and "get_policy" in tool_names
    # results are summaries only: no raw evidence data reaches the browser
    for e in events:
        if e["type"] == "TOOL_CALL_RESULT":
            assert set(json.loads(e["content"])) <= {"ok", "evidence_ref", "domain", "found", "retries",
                                                     "error_kind", "attempts"}
    assert {"STEP_STARTED", "STEP_FINISHED", "STATE_SNAPSHOT", "STATE_DELTA"} <= {e["type"] for e in events}
    assert (tmp_path / "agui-trace.jsonl").is_file()


def test_snapshot_plus_deltas_rebuild_final_state(tmp_path: Path) -> None:
    events = run(make_client(tmp_path), "t2", case_id=CASE_ID)
    state = None
    for e in events:
        if e["type"] == "STATE_SNAPSHOT":
            state = e["snapshot"]
        elif e["type"] == "STATE_DELTA":
            state = apply_patch(state, e["delta"])
    assert state["status"] == "done"
    assert state["output"]["case_id"] == CASE_ID
    assert state["output"]["assessment"]["primary_issue"] == "duplicate_charge"
    assert state["output"]["financial_resolution"]["recommended_refund_brl"] == 50.0
    assert REQUIRED <= {e["event_type"] for e in state["timeline"]}


def test_follow_up_question_answered_from_output(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    run(client, "t3", case_id=CASE_ID)
    events = run(client, "t3", question="Hoàn bao nhiêu tiền?")
    assert_ordering(events)
    text = "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert "50.00 BRL" in text and "pay_2" in text
    assert not any(e["type"].startswith("TOOL_CALL") for e in events)  # no new MCP calls
    who = run(client, "t3", question="Ai chịu trách nhiệm?")
    assert "payment_provider" in "".join(e["delta"] for e in who if e["type"] == "TEXT_MESSAGE_CONTENT")
    other = run(client, "other-thread", question="Hoàn bao nhiêu tiền?")
    assert "Chưa có kết quả" in "".join(e["delta"] for e in other if e["type"] == "TEXT_MESSAGE_CONTENT")


def test_solver_error_ends_with_run_error(tmp_path: Path) -> None:
    async def broken(case, gateway, trace):
        trace.emit(case_id=case["case_id"], event_type="task_assigned", actor="coordinator",
                   target="order-agent", decision_code="LOOKUP_ORDER")
        await gateway.call("get_order", case_id=case["case_id"], order_id=ORDER)
        raise NotImplementedError("Implement the L3A multi-agent workflow in solve_case()")

    events = run(make_client(tmp_path, solver=broken), "t4", case_id=CASE_ID)
    assert_ordering(events)
    assert events[-1]["type"] == "RUN_ERROR"
    assert "NotImplementedError" in events[-1]["message"]
    assert not any(e["type"] == "RUN_FINISHED" for e in events)


def test_transient_failures_are_retried_and_visible(tmp_path: Path, monkeypatch) -> None:
    from student_agent import resilience

    monkeypatch.setattr(resilience.RetryPolicy, "delay", lambda self, attempt, rng: 0.0)
    events = run(make_client(tmp_path, fail_first=2), "t5", case_id=CASE_ID)
    assert_ordering(events)
    assert events[-1]["type"] == "RUN_FINISHED"
    first_result = json.loads(next(e for e in events if e["type"] == "TOOL_CALL_RESULT")["content"])
    assert first_result["ok"] is True and first_result["retries"] == 2


def test_invalid_case_id_is_run_error(tmp_path: Path) -> None:
    events = run(make_client(tmp_path), "t6", case_id="../secrets")
    assert events[0]["type"] == "RUN_STARTED" and events[-1]["type"] == "RUN_ERROR"


def test_client_disconnect_cancels_investigation(tmp_path: Path) -> None:
    import asyncio

    from ag_ui.core import RunAgentInput

    started = asyncio.Event()
    cancelled: list[bool] = []

    async def slow(case, gateway, trace):
        trace.emit(case_id=case["case_id"], event_type="task_assigned", actor="coordinator",
                   target="order-agent", decision_code="LOOKUP_ORDER")
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return {}

    agent = make_client(tmp_path, solver=slow).app.state.agent
    run_input = RunAgentInput.model_validate({
        "threadId": "t7", "runId": "r7", "state": {}, "messages": [], "tools": [], "context": [],
        "forwardedProps": {"case_id": CASE_ID}})

    async def scenario() -> None:
        stream = agent.run(run_input)
        async for event in stream:
            if event.type == "STEP_STARTED":
                break  # the browser tab closes mid-run
        await stream.aclose()
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert cancelled == [True]
