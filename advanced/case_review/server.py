"""MCP server `case-review`: an MCP App for a human to review agent outputs before submission.

Read-only over ``outputs/`` and ``traces/``; the only write is ``review/flags.jsonl``.
It never calls the Evidence Gateway and never creates or edits an ``ev_...`` reference.

Run (stdio, for MCP hosts):   python -m advanced.case_review.server
Run (HTTP, for the demo host): python -m advanced.case_review.host
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

UI_URI = "ui://case-review/review.html"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
UNLINKED = "không liên kết"
HTML_PATH = Path(__file__).with_name("review.html")


class ReviewError(ValueError):
    """Bad input (invalid case_id / reason_code) or a case without output."""


class CaseStore:
    """Read-only view of a run's ``outputs/`` + ``traces/``; append-only ``review/flags.jsonl``."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.outputs = self.root / "outputs"
        self.trace_path = self.root / "traces" / "trace.jsonl"
        self.flags_path = self.root / "review" / "flags.jsonl"
        self._lock = threading.Lock()

    # -- validation -------------------------------------------------------------------------
    @staticmethod
    def check_case_id(case_id: str) -> str:
        if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
            raise ReviewError(f"invalid case_id: {case_id!r}")
        return case_id

    @staticmethod
    def check_reason_code(reason_code: str) -> str:
        if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
            raise ReviewError(f"invalid reason_code: {reason_code!r} (expected ^[A-Z][A-Z0-9_]{{2,79}}$)")
        return reason_code

    # -- reads ------------------------------------------------------------------------------
    def list_cases(self) -> list[str]:
        if not self.outputs.is_dir():
            return []
        return sorted(p.stem for p in self.outputs.glob("*.json") if CASE_ID_PATTERN.fullmatch(p.stem))

    def output(self, case_id: str) -> dict[str, Any]:
        self.check_case_id(case_id)
        path = (self.outputs / f"{case_id}.json").resolve()
        if path.parent != self.outputs.resolve() or not path.is_file():
            raise ReviewError(f"no output for case {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    def trace(self, case_id: str) -> list[dict[str, Any]]:
        self.check_case_id(case_id)
        if not self.trace_path.is_file():
            return []
        events = []
        with self.trace_path.open(encoding="utf-8") as handle:
            for line in handle:
                if f'"{case_id}"' not in line:
                    continue
                event = json.loads(line)
                if event.get("case_id") == case_id:
                    events.append(event)
        events.sort(key=lambda e: e.get("occurred_at", ""))
        return events

    def review(self, case_id: str) -> dict[str, Any]:
        out = self.output(case_id)
        events = self.trace(case_id)
        consumers: dict[str, list[str]] = {}
        for event in events:
            if event.get("event_type") != "tool_result_consumed":
                continue
            for ref in event.get("evidence_refs", []):
                label = f"{event.get('actor')} ({event.get('tool_name') or '?'})"
                consumers.setdefault(ref, [])
                if label not in consumers[ref]:
                    consumers[ref].append(label)
        evidence = [
            {"evidence_ref": ref, "consumed_by": consumers.get(ref, []),
             "linked": ref in consumers, "status": ", ".join(consumers[ref]) if ref in consumers else UNLINKED}
            for ref in out.get("evidence_refs", [])
        ]
        fin = out.get("financial_resolution", {})
        return {
            "case_id": case_id,
            "assessment": out.get("assessment", {}),
            "recommended_refund_brl": fin.get("recommended_refund_brl", 0),
            "refund_lines": fin.get("refund_lines", []),
            "responsible_parties": out.get("root_cause_analysis", {}).get("responsible_parties", []),
            "ranked_causes": out.get("root_cause_analysis", {}).get("ranked_causes", []),
            "data_conflicts": out.get("data_conflicts", []),
            "resolution_actions": out.get("resolution_actions", []),
            "timeline": [
                {"occurred_at": e.get("occurred_at"), "actor": e.get("actor"),
                 "event_type": e.get("event_type"), "target": e.get("target"),
                 "decision_code": e.get("decision_code"), "tool_name": e.get("tool_name")}
                for e in events
            ],
            "evidence": evidence,
            "unlinked_refs": [item["evidence_ref"] for item in evidence if not item["linked"]],
            "flags": [f["reason_code"] for f in self.flags() if f["case_id"] == case_id],
        }

    def flags(self) -> list[dict[str, Any]]:
        if not self.flags_path.is_file():
            return []
        with self.flags_path.open(encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    # -- the only write -----------------------------------------------------------------------
    def flag(self, case_id: str, reason_code: str) -> dict[str, Any]:
        self.check_case_id(case_id)
        self.check_reason_code(reason_code)
        self.output(case_id)  # only existing cases can be flagged
        with self._lock:
            for existing in self.flags():
                if existing["case_id"] == case_id and existing["reason_code"] == reason_code:
                    return {**existing, "created": False}
            record = {"case_id": case_id, "reason_code": reason_code,
                      "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z")}
            self.flags_path.parent.mkdir(parents=True, exist_ok=True)
            with self.flags_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            return {**record, "created": True}


def _summary(review: dict[str, Any]) -> str:
    a = review["assessment"]
    lines = [
        f"{review['case_id']}: {a.get('primary_issue')} / {a.get('case_status')} "
        f"(confidence {a.get('confidence')})",
        f"Refund: {review['recommended_refund_brl']} BRL in {len(review['refund_lines'])} line(s)",
        "Responsible: " + (", ".join(f"{p['party_type']}:{p.get('party_id') or '-'}"
                                     for p in review["responsible_parties"]) or "none"),
        f"Data conflicts: {len(review['data_conflicts'])}",
        f"Trace events: {len(review['timeline'])}",
        f"Evidence refs: {len(review['evidence'])} "
        f"({len(review['unlinked_refs'])} without tool_result_consumed)",
    ]
    return "\n".join(lines)


def build_server(root: Path | str | None = None) -> MCPServer:
    store = CaseStore(Path(root or os.environ.get("CASE_REVIEW_ROOT") or Path.cwd()))
    apps = Apps()
    apps.add_html_resource(UI_URI, HTML_PATH.read_text(encoding="utf-8"),
                           title="Case review", description="Review one investigated case")

    @apps.tool(resource_uri=UI_URI, visibility=["model", "app"],
               description="Show one case's conclusion, refund lines, trace timeline and which "
                           "agent consumed each evidence_ref, in a review UI.")
    def review_case(case_id: str) -> CallToolResult:
        try:
            review = store.review(case_id)
        except ReviewError as exc:
            return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)
        return CallToolResult(content=[TextContent(type="text", text=_summary(review))],
                              structured_content=review)

    @apps.tool(resource_uri=UI_URI, visibility=["app"],
               description="UI only: flag a case for re-review. Idempotent per (case_id, reason_code).")
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        try:
            record = store.flag(case_id, reason_code)
        except ReviewError as exc:
            return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)
        verb = "flagged" if record["created"] else "already flagged"
        return CallToolResult(content=[TextContent(type="text", text=f"{case_id} {verb} {reason_code}")],
                              structured_content=record)

    server = MCPServer("case-review", instructions="Read-only review of agent outputs and traces.",
                       extensions=[apps])

    @server.tool(description="List case_ids that have an output.")
    def list_cases() -> dict[str, Any]:
        cases = store.list_cases()
        return {"count": len(cases), "case_ids": cases}

    @server.tool(description="List flagged cases (review/flags.jsonl).")
    def list_flagged() -> dict[str, Any]:
        flags = store.flags()
        return {"count": len(flags), "flags": flags}

    server.store = store  # type: ignore[attr-defined]  # handy for the demo host and tests
    return server


if __name__ == "__main__":
    build_server().run()
