"""In-process tests for the case-review MCP App (``from mcp import Client``)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp import Client

from advanced.case_review.server import UI_URI, build_server

pytestmark = pytest.mark.anyio

REF_A = "ev_MOCK_" + "a" * 32
REF_B = "ev_MOCK_" + "b" * 32  # cited in output, never consumed in the trace


def _output(case_id: str, refs: list[str]) -> dict:
    return {
        "schema_version": "day24-l3a-output-v2", "case_id": case_id,
        "assessment": {"primary_issue": "duplicate_charge", "case_status": "action_required",
                       "confidence": 0.9},
        "affected_entities": {"order_ids": ["o1"], "item_ids": [], "seller_ids": [],
                              "payment_references": ["pay_1"], "shipment_ids": []},
        "root_cause_analysis": {"ranked_causes": [{"cause_code": "DUP", "rank": 1}],
                                "responsible_parties": [{"party_type": "payment_provider",
                                                         "party_id": None}]},
        "evidence_refs": refs, "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 10.0,
                                 "refund_lines": [{"reason_code": "DUP", "amount_brl": 10.0,
                                                   "entity_id": "pay_1"}]},
        "resolution_actions": ["REFUND_DUPLICATE_CAPTURE"],
    }


def _event(case_id: str, event_type: str, actor: str, at: str, **extra) -> dict:
    return {"schema_version": "day24-trace-event-v1", "event_id": "evt_" + "x" * 16,
            "case_id": case_id, "event_type": event_type, "occurred_at": at, "actor": actor, **extra}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()
    (tmp_path / "outputs" / "CASE_001.json").write_text(
        json.dumps(_output("CASE_001", [REF_A, REF_B])), encoding="utf-8")
    (tmp_path / "outputs" / "CASE_002.json").write_text(
        json.dumps(_output("CASE_002", [])), encoding="utf-8")
    (tmp_path / "secrets").write_text("TOP SECRET", encoding="utf-8")
    events = [
        _event("CASE_001", "case_received", "coordinator", "2026-12-10T10:00:00Z"),
        _event("CASE_001", "task_assigned", "coordinator", "2026-12-10T10:00:01Z",
               target="payment-agent", decision_code="CHECK_PAYMENTS"),
        _event("CASE_001", "tool_result_consumed", "payment-agent", "2026-12-10T10:00:02Z",
               tool_name="get_payments", evidence_refs=[REF_A]),
        _event("CASE_002", "case_received", "coordinator", "2026-12-10T10:00:03Z"),
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return tmp_path


async def test_tools_declare_ui_and_visibility(root: Path) -> None:
    async with Client(build_server(root)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert {"review_case", "flag_case", "list_cases", "list_flagged"} <= set(tools)
    assert tools["review_case"].meta["ui"]["resourceUri"] == UI_URI
    assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]
    assert tools["flag_case"].meta["ui"]["resourceUri"] == UI_URI


async def test_ui_resource_is_mcp_app_html(root: Path) -> None:
    async with Client(build_server(root)) as client:
        result = await client.read_resource(UI_URI)
    content = result.contents[0]
    assert content.mime_type == "text/html;profile=mcp-app"
    assert "ui/initialize" in content.text
    assert "event.source !== window.parent" in content.text
    assert "innerHTML" not in content.text
    assert "<script src" not in content.text  # self-contained, no CDN


async def test_review_case_links_evidence_and_detects_unlinked(root: Path) -> None:
    async with Client(build_server(root)) as client:
        result = await client.call_tool("review_case", {"case_id": "CASE_001"})
    assert not result.is_error
    data = result.structured_content
    assert data["assessment"]["primary_issue"] == "duplicate_charge"
    assert data["refund_lines"][0]["amount_brl"] == 10.0
    by_ref = {e["evidence_ref"]: e for e in data["evidence"]}
    assert by_ref[REF_A]["consumed_by"] == ["payment-agent (get_payments)"]
    assert by_ref[REF_B]["linked"] is False
    assert by_ref[REF_B]["status"] == "không liên kết"
    assert data["unlinked_refs"] == [REF_B]
    assert [e["event_type"] for e in data["timeline"]] == [
        "case_received", "task_assigned", "tool_result_consumed"]
    # text content for hosts without Apps support
    assert "1 without tool_result_consumed" in result.content[0].text


@pytest.mark.parametrize("bad", ["../secrets", "..\\secrets", "case_001", "A", "CASE/../x", ""])
async def test_path_traversal_and_bad_ids_rejected(root: Path, bad: str) -> None:
    async with Client(build_server(root)) as client:
        result = await client.call_tool("review_case", {"case_id": bad})
        flag = await client.call_tool("flag_case", {"case_id": bad, "reason_code": "WRONG_REFUND"})
    assert result.is_error and "invalid case_id" in result.content[0].text
    assert flag.is_error
    assert "TOP SECRET" not in result.content[0].text


async def test_flag_case_is_idempotent_and_does_not_touch_outputs(root: Path) -> None:
    before = (root / "outputs" / "CASE_001.json").read_bytes()
    async with Client(build_server(root)) as client:
        first = await client.call_tool("flag_case", {"case_id": "CASE_001",
                                                     "reason_code": "WRONG_REFUND_AMOUNT"})
        second = await client.call_tool("flag_case", {"case_id": "CASE_001",
                                                      "reason_code": "WRONG_REFUND_AMOUNT"})
        other = await client.call_tool("flag_case", {"case_id": "CASE_001",
                                                     "reason_code": "MISSING_EVIDENCE"})
        bad_reason = await client.call_tool("flag_case", {"case_id": "CASE_001",
                                                          "reason_code": "lower_case"})
        flagged = await client.call_tool("list_flagged", {})
        review = await client.call_tool("review_case", {"case_id": "CASE_001"})
    assert first.structured_content["created"] is True
    assert second.structured_content["created"] is False
    assert other.structured_content["created"] is True
    assert bad_reason.is_error
    lines = (root / "review" / "flags.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert flagged.structured_content["count"] == 2
    assert review.structured_content["flags"] == ["WRONG_REFUND_AMOUNT", "MISSING_EVIDENCE"]
    assert (root / "outputs" / "CASE_001.json").read_bytes() == before


async def test_list_cases(root: Path) -> None:
    async with Client(build_server(root)) as client:
        result = await client.call_tool("list_cases", {})
    assert result.structured_content == {"count": 2, "case_ids": ["CASE_001", "CASE_002"]}


async def test_unknown_case_is_an_error(root: Path) -> None:
    async with Client(build_server(root)) as client:
        result = await client.call_tool("review_case", {"case_id": "CASE_404"})
    assert result.is_error and "no output" in result.content[0].text
