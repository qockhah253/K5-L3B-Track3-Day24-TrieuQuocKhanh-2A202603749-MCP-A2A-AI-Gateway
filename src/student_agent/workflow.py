"""Multi-agent workflow for the Day 24 complaint investigation (rule-based, evidence-first).

Agents (all run inside ``solve_case``; each one only touches its own MCP tools):

- coordinator   : reads the complaint, decides which specialists to call, assembles the output.
- order-agent   : get_order, get_order_items
- payment-agent : get_payments
- shipment-agent: get_shipment
- refund-agent  : get_refunds
- policy-agent  : get_policy(topic)
- verifier      : no tools; cross-checks the draft and downgrades it when an invariant fails.

The customer's message is only used to route work (which specialists to call). Every conclusion
is taken from evidence returned by the gateway, and every cited ``evidence_ref`` was received in
this case and is linked to a ``tool_result_consumed`` trace event.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

HIGH_CONFIDENCE = 0.9
LOW_CONFIDENCE = 0.3
MONEY_TOLERANCE = 0.01

# ---------------------------------------------------------------- intent (routing only)

INTENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("refund", re.compile(r"refund for canceled|haven't received my refund|where is (the|my) refund", re.I)),
    ("unavailable", re.compile(r"out of stock|unavailable", re.I)),
    ("canceled", re.compile(r"cancel", re.I)),
    ("payment", re.compile(r"charged twice|twice|double charge|more than one charge|charged more"
                           r"|does not match|amount taken|wrong with the payment", re.I)),
    ("delivery", re.compile(r"late|promised date|never received|not received|delivery", re.I)),
]


def detect_intent(message: str) -> str:
    for name, pattern in INTENT_PATTERNS:
        if pattern.search(message):
            return name
    return "unknown"


# ---------------------------------------------------------------- helpers


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "").replace("T", " "))


def _money(value: float) -> float:
    return round(value + 0.0, 2)


class EvidenceUnavailable(RuntimeError):
    """A required source stayed unreachable after the gateway's retries."""


@dataclass
class CaseContext:
    case: dict[str, Any]
    gateway: ResilientGateway
    trace: TraceWriter
    received: dict[str, str] = field(default_factory=dict)  # evidence_ref -> tool
    cited: list[str] = field(default_factory=list)

    @property
    def cid(self) -> str:
        return self.case["case_id"]

    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.cid, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code)

    def handoff(self, agent: str, code: str, refs: list[str] | None = None) -> None:
        self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code, evidence_refs=refs or None)

    async def fetch(self, agent: str, tool: str, **args: str) -> dict[str, Any]:
        """Call one MCP tool through the resilient gateway (idempotent, retried)."""
        outcome = await self.gateway.try_call(tool, case_id=self.cid, **args)
        if not outcome.ok or outcome.evidence is None:
            raise EvidenceUnavailable(f"{agent}:{tool}:{outcome.error_kind}")
        evidence = outcome.evidence
        self.received[evidence["evidence_ref"]] = tool
        return evidence

    def consume(self, agent: str, evidence: dict[str, Any]) -> str:
        """Record that ``agent`` uses this evidence for a conclusion; it will be cited."""
        ref = evidence["evidence_ref"]
        tool = self.received[ref]
        self.trace.emit(case_id=self.cid, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[ref])
        if ref not in self.cited:
            self.cited.append(ref)
        return ref


# ---------------------------------------------------------------- specialist agents


async def order_agent(ctx: CaseContext, order_id: str, *, with_items: bool) -> dict[str, Any]:
    ctx.assign("order-agent", "LOOKUP_ORDER")
    order = await ctx.fetch("order-agent", "get_order", order_id=order_id)
    result: dict[str, Any] = {"order": order, "items": None}
    if not order["data"].get("found", True):
        ctx.consume("order-agent", order)  # evidence of absence
        ctx.handoff("order-agent", "ORDER_NOT_FOUND", [order["evidence_ref"]])
        return result
    ctx.consume("order-agent", order)
    if with_items:
        result["items"] = await ctx.fetch("order-agent", "get_order_items", order_id=order_id)
    ctx.handoff("order-agent", f"ORDER_{str(order['data'].get('order_status')).upper()}",
                [order["evidence_ref"]])
    return result


async def payment_agent(ctx: CaseContext, order_id: str) -> dict[str, Any]:
    ctx.assign("payment-agent", "CHECK_PAYMENTS")
    payments = await ctx.fetch("payment-agent", "get_payments", order_id=order_id)
    ctx.consume("payment-agent", payments)
    captured = [p for p in payments["data"].get("payments", []) if p.get("status") == "captured"]
    ctx.handoff("payment-agent", f"CAPTURES_{len(captured)}", [payments["evidence_ref"]])
    return payments


async def refund_agent(ctx: CaseContext, order_id: str) -> dict[str, Any]:
    ctx.assign("refund-agent", "CHECK_REFUNDS")
    refunds = await ctx.fetch("refund-agent", "get_refunds", order_id=order_id)
    records = refunds["data"].get("refunds", [])
    if records:
        ctx.consume("refund-agent", refunds)
        status = records[-1].get("status", "unknown")
        ctx.handoff("refund-agent", f"REFUND_{str(status).upper()}", [refunds["evidence_ref"]])
    else:
        ctx.handoff("refund-agent", "NO_REFUND_RECORD")
    return refunds


async def shipment_agent(ctx: CaseContext, order_id: str) -> dict[str, Any]:
    ctx.assign("shipment-agent", "CHECK_SHIPMENT")
    shipment = await ctx.fetch("shipment-agent", "get_shipment", order_id=order_id)
    ctx.consume("shipment-agent", shipment)
    found = shipment["data"].get("found", True)
    ctx.handoff("shipment-agent", "SHIPMENT_FOUND" if found else "SHIPMENT_NOT_FOUND",
                [shipment["evidence_ref"]])
    return shipment


async def policy_agent(ctx: CaseContext, topic: str, decision: str) -> dict[str, Any]:
    ctx.assign("policy-agent", f"POLICY_{topic.upper()}")
    policy = await ctx.fetch("policy-agent", "get_policy", topic=topic)
    ref = ctx.consume("policy-agent", policy)
    ctx.trace.emit(case_id=ctx.cid, event_type="policy_decided", actor="policy-agent",
                   decision_code=decision, evidence_refs=[ref])
    ctx.handoff("policy-agent", decision, [ref])
    return policy


# ---------------------------------------------------------------- output skeleton


def new_output(case_id: str) -> dict[str, Any]:
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {"primary_issue": "insufficient_evidence",
                       "case_status": "needs_investigation", "confidence": LOW_CONFIDENCE},
        "affected_entities": {"order_ids": [], "item_ids": [], "seller_ids": [],
                              "payment_references": [], "shipment_ids": []},
        "root_cause_analysis": {"ranked_causes": [], "responsible_parties": []},
        "evidence_refs": [],
        "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 0.0,
                                 "refund_lines": []},
        "resolution_actions": [],
    }


def conclude(out: dict[str, Any], *, issue: str, status: str, confidence: float, cause: str,
             parties: list[tuple[str, str | None]], actions: list[str],
             lines: list[tuple[str, float, str | None]] = ()) -> None:
    out["assessment"] = {"primary_issue": issue, "case_status": status, "confidence": confidence}
    out["root_cause_analysis"] = {
        "ranked_causes": [{"cause_code": cause, "rank": 1}],
        "responsible_parties": [{"party_type": t, "party_id": i} for t, i in parties],
    }
    refund_lines = [{"reason_code": r, "amount_brl": _money(a), "entity_id": e} for r, a, e in lines]
    out["financial_resolution"]["refund_lines"] = refund_lines
    out["financial_resolution"]["recommended_refund_brl"] = _money(
        sum(line["amount_brl"] for line in refund_lines))
    out["resolution_actions"] = list(dict.fromkeys(actions))


def add_ids(out: dict[str, Any], key: str, *values: str | None) -> None:
    bucket = out["affected_entities"][key]
    for value in values:
        if value and value not in bucket:
            bucket.append(value)


def insufficient(out: dict[str, Any], reason: str) -> None:
    conclude(out, issue="insufficient_evidence", status="needs_investigation",
             confidence=LOW_CONFIDENCE, cause=reason, parties=[("unknown", None)],
             actions=["REQUEST_ORDER_DETAILS_FROM_CUSTOMER", "ESCALATE_TO_MANUAL_REVIEW"])


# ---------------------------------------------------------------- business rules per issue family


def _captures(payments: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in payments["data"].get("payments", []) if p.get("status") == "captured"]


def _items_total(items: dict[str, Any]) -> float:
    return _money(sum(i["price"] + i["freight_value"] for i in items["data"].get("items", [])))


async def resolve_canceled_or_unavailable(ctx: CaseContext, out: dict[str, Any], order_id: str,
                                          order: dict[str, Any], items: dict[str, Any] | None) -> None:
    status = order["data"].get("order_status")
    refunds = await refund_agent(ctx, order_id)
    records = refunds["data"].get("refunds", [])
    if records:
        await resolve_refund(ctx, out, order_id, refunds)
        return

    payments = await payment_agent(ctx, order_id)
    captures = _captures(payments)
    add_ids(out, "payment_references", *(p["payment_reference"] for p in captures))
    captured_total = _money(sum(p["payment_value"] for p in captures))
    if captured_total <= 0:
        conclude(out, issue="unsupported_claim", status="no_action", confidence=0.8,
                 cause="NO_CAPTURED_PAYMENT", parties=[],
                 actions=["INFORM_CUSTOMER_NO_CHARGE_FOUND"])
        return

    if status == "unavailable":
        if items is not None:
            ctx.consume("order-agent", items)  # items: [] is the evidence nothing shipped
            for item in items["data"].get("items", []):
                add_ids(out, "item_ids", item.get("item_id"))
                add_ids(out, "seller_ids", item.get("seller_id"))
        await policy_agent(ctx, "refund", "REFUND_FULL_CAPTURED_AMOUNT")
        sellers = out["affected_entities"]["seller_ids"]
        parties = [("seller", s) for s in sellers] or [("platform", None)]
        conclude(out, issue="unavailable_order_paid", status="action_required",
                 confidence=HIGH_CONFIDENCE, cause="ITEM_UNAVAILABLE_AFTER_PAYMENT",
                 parties=parties, actions=["REFUND_FULL_CAPTURED_AMOUNT", "NOTIFY_CUSTOMER"],
                 lines=[("UNAVAILABLE_ORDER_REFUND", captured_total, order_id)])
    else:
        await policy_agent(ctx, "refund", "REFUND_FULL_CAPTURED_AMOUNT")
        conclude(out, issue="canceled_order_paid", status="action_required",
                 confidence=HIGH_CONFIDENCE, cause="CANCELED_ORDER_NOT_REFUNDED",
                 parties=[("platform", None)],
                 actions=["REFUND_FULL_CAPTURED_AMOUNT", "NOTIFY_CUSTOMER"],
                 lines=[("CANCELED_ORDER_REFUND", captured_total, order_id)])


async def resolve_refund(ctx: CaseContext, out: dict[str, Any], order_id: str,
                         refunds: dict[str, Any]) -> None:
    record = refunds["data"]["refunds"][-1]
    add_ids(out, "payment_references", record.get("payment_reference"))
    status = record.get("status")
    if status == "failed":
        await policy_agent(ctx, "refund_sla", "REISSUE_FAILED_REFUND")
        conclude(out, issue="refund_failed", status="action_required",
                 confidence=HIGH_CONFIDENCE,
                 cause=f"REFUND_FAILED_{str(record.get('failure_reason') or 'PROVIDER').upper()}"[:80],
                 parties=[("payment_provider", None)],
                 actions=["REISSUE_REFUND", "NOTIFY_CUSTOMER"],
                 lines=[("REFUND_REISSUE", float(record["amount"]), record.get("refund_id"))])
        return

    if status == "pending":
        await policy_agent(ctx, "refund_sla", "REFUND_PENDING_WITHIN_SLA")
        received = _ts(ctx.case.get("received_at"))
        expected = _ts(record.get("expected_by"))
        within_sla = received is None or expected is None or received <= expected
        if within_sla:
            conclude(out, issue="refund_pending", status="no_action",
                     confidence=HIGH_CONFIDENCE, cause="REFUND_WITHIN_SLA",
                     parties=[("payment_provider", None)],
                     actions=["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"])
        else:
            conclude(out, issue="refund_pending", status="needs_investigation", confidence=0.6,
                     cause="REFUND_PAST_SLA", parties=[("payment_provider", None)],
                     actions=["ESCALATE_TO_PAYMENT_PROVIDER"])
        return

    conclude(out, issue="insufficient_evidence", status="needs_investigation",
             confidence=LOW_CONFIDENCE, cause="UNKNOWN_REFUND_STATUS",
             parties=[("unknown", None)], actions=["ESCALATE_TO_MANUAL_REVIEW"])


async def resolve_payment(ctx: CaseContext, out: dict[str, Any], order_id: str,
                          items: dict[str, Any]) -> None:
    payments = await payment_agent(ctx, order_id)
    captures = _captures(payments)
    add_ids(out, "payment_references", *(p["payment_reference"] for p in captures))
    total_due = _items_total(items)
    captured_total = _money(sum(p["payment_value"] for p in captures))

    # duplicate capture: same authorization_id and same amount
    seen: dict[tuple[str, float], dict[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    for p in sorted(captures, key=lambda x: x.get("payment_sequential", 0)):
        key = (p.get("authorization_id"), _money(p["payment_value"]))
        if key in seen:
            duplicates.append(p)
        else:
            seen[key] = p
    if duplicates:
        await policy_agent(ctx, "payments", "REFUND_DUPLICATE_CAPTURE")
        conclude(out, issue="duplicate_charge", status="action_required",
                 confidence=HIGH_CONFIDENCE, cause="DUPLICATE_CAPTURE_SAME_AUTHORIZATION",
                 parties=[("payment_provider", None)],
                 actions=["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"],
                 lines=[("DUPLICATE_CAPTURE", p["payment_value"], p["payment_reference"])
                        for p in duplicates])
        return

    ctx.consume("order-agent", items)  # amount due = items price + freight
    for item in items["data"].get("items", []):
        add_ids(out, "item_ids", item.get("item_id"))
    if captured_total > total_due + MONEY_TOLERANCE:
        await policy_agent(ctx, "payments", "REFUND_OVERCHARGE_DIFFERENCE")
        entity = captures[-1]["payment_reference"] if len(captures) == 1 else order_id
        conclude(out, issue="payment_mismatch", status="action_required",
                 confidence=HIGH_CONFIDENCE, cause="CAPTURED_ABOVE_ORDER_TOTAL",
                 parties=[("platform", None)],
                 actions=["REFUND_OVERCHARGE_DIFFERENCE", "NOTIFY_CUSTOMER"],
                 lines=[("OVERCHARGE", captured_total - total_due, entity)])
    elif len(captures) > 1 and abs(captured_total - total_due) <= MONEY_TOLERANCE:
        await policy_agent(ctx, "payments", "SPLIT_PAYMENT_VALID")
        conclude(out, issue="valid_split_payment", status="no_action",
                 confidence=HIGH_CONFIDENCE, cause="SPLIT_PAYMENT_MATCHES_ORDER_TOTAL",
                 parties=[], actions=["EXPLAIN_SPLIT_PAYMENT_TO_CUSTOMER"])
    elif abs(captured_total - total_due) <= MONEY_TOLERANCE:
        await policy_agent(ctx, "payments", "PAYMENT_MATCHES_ORDER_TOTAL")
        conclude(out, issue="unsupported_claim", status="no_action", confidence=0.85,
                 cause="PAYMENT_MATCHES_ORDER_TOTAL", parties=[],
                 actions=["INFORM_CUSTOMER_PAYMENT_CORRECT"])
    else:  # captured less than due: not covered by the payments policy
        conclude(out, issue="insufficient_evidence", status="needs_investigation",
                 confidence=LOW_CONFIDENCE, cause="CAPTURED_BELOW_ORDER_TOTAL",
                 parties=[("unknown", None)], actions=["ESCALATE_TO_MANUAL_REVIEW"])


async def resolve_delivery(ctx: CaseContext, out: dict[str, Any], order_id: str,
                           order: dict[str, Any], items: dict[str, Any]) -> None:
    shipment = await shipment_agent(ctx, order_id)
    ship = shipment["data"]
    if not ship.get("found", True):
        insufficient(out, "SHIPMENT_NOT_FOUND")
        return
    add_ids(out, "shipment_ids", ship.get("shipment_id"))

    order_delivered = order["data"].get("order_delivered_customer_date")
    ship_delivered = ship.get("delivered_at")
    delivered = ship_delivered
    if order_delivered and ship_delivered and order_delivered != ship_delivered:
        # two sources disagree: ask the data_sources policy which one wins
        policy = await policy_agent(ctx, "data_sources", "CARRIER_TRACKING_AUTHORITATIVE")
        rule = str(policy["data"].get("delivery_date", "")).lower()
        selected = "shipment" if "shipment" in rule or "carrier" in rule else "order"
        delivered = ship_delivered if selected == "shipment" else order_delivered
        out["data_conflicts"].append({
            "field": "delivered_at",
            "sources": ["order", "shipment"],
            "selected_source": selected,
            "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE" if selected == "shipment"
            else "ORDER_RECORD_AUTHORITATIVE",
        })
    elif not ship_delivered and order_delivered:
        delivered = order_delivered

    estimated = _ts(ship.get("estimated_delivery_date")
                    or order["data"].get("order_estimated_delivery_date"))
    delivered_ts = _ts(delivered)
    if delivered_ts is None or estimated is None:
        insufficient(out, "DELIVERY_NOT_CONFIRMED")
        return

    late_days = (delivered_ts.date() - estimated.date()).days
    if late_days <= 0:
        await policy_agent(ctx, "late_delivery", "DELIVERED_ON_TIME")
        conclude(out, issue="unsupported_claim", status="no_action", confidence=0.85,
                 cause="DELIVERED_ON_OR_BEFORE_ESTIMATE", parties=[],
                 actions=["SHARE_DELIVERY_PROOF_WITH_CUSTOMER"])
        return

    ctx.consume("order-agent", items)  # shipping_limit_date + freight_value
    item_rows = items["data"].get("items", [])
    for item in item_rows:
        add_ids(out, "item_ids", item.get("item_id"))
    limits = [_ts(i.get("shipping_limit_date")) for i in item_rows if i.get("shipping_limit_date")]
    latest_limit = max(limits) if limits else _ts(ship.get("shipping_limit_date"))
    handed = _ts(ship.get("handed_to_carrier_at")
                 or order["data"].get("order_delivered_carrier_date"))
    freight = _money(sum(i["freight_value"] for i in item_rows))
    if handed is None or latest_limit is None:
        insufficient(out, "HANDOVER_TIME_UNKNOWN")
        return

    if handed > latest_limit:
        await policy_agent(ctx, "late_delivery", "SELLER_LATE_HANDOVER")
        sellers = list(dict.fromkeys(i["seller_id"] for i in item_rows if i.get("seller_id")))
        add_ids(out, "seller_ids", *sellers)
        conclude(out, issue="late_delivery_seller", status="action_required",
                 confidence=HIGH_CONFIDENCE, cause="SELLER_HANDED_TO_CARRIER_LATE",
                 parties=[("seller", s) for s in sellers] or [("seller", None)],
                 actions=["REFUND_FREIGHT", "NOTIFY_SELLER", "NOTIFY_CUSTOMER"],
                 lines=[("LATE_DELIVERY_FREIGHT_REFUND", freight, order_id)])
    else:
        await policy_agent(ctx, "late_delivery", "LOGISTICS_DELAY")
        conclude(out, issue="late_delivery_logistics", status="action_required",
                 confidence=HIGH_CONFIDENCE, cause="CARRIER_DELIVERED_LATE",
                 parties=[("logistics_provider", ship.get("carrier_id"))],
                 actions=["REFUND_FREIGHT", "NOTIFY_CARRIER", "NOTIFY_CUSTOMER"],
                 lines=[("LATE_DELIVERY_FREIGHT_REFUND", freight, order_id)])


# ---------------------------------------------------------------- verifier


def verifier(ctx: CaseContext, out: dict[str, Any]) -> str:
    """Cross-check the draft; downgrade (never embellish) when an invariant fails."""
    problems: list[str] = []
    fin = out["financial_resolution"]
    total = _money(sum(line["amount_brl"] for line in fin["refund_lines"]))
    if abs(total - fin["recommended_refund_brl"]) > 0.005:
        problems.append("REFUND_SUM_MISMATCH")
    status = out["assessment"]["case_status"]
    if status == "no_action" and fin["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if status == "action_required" and not out["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if any(ref not in ctx.received for ref in out["evidence_refs"]):
        problems.append("UNKNOWN_EVIDENCE_REF")
    if not out["evidence_refs"]:
        problems.append("NO_EVIDENCE_CITED")
    order_ids = out["affected_entities"]["order_ids"]
    if any(o not in ctx.case.get("referenced_order_ids", []) for o in order_ids):
        problems.append("ORDER_OUT_OF_SCOPE")
    if out["assessment"]["primary_issue"] == "insufficient_evidence":
        if fin["recommended_refund_brl"] > 0 or out["assessment"]["confidence"] > 0.5:
            problems.append("INSUFFICIENT_WITH_REFUND_OR_HIGH_CONFIDENCE")
    sellers = set(out["affected_entities"]["seller_ids"])
    for party in out["root_cause_analysis"]["responsible_parties"]:
        if party["party_type"] == "seller" and party["party_id"] and party["party_id"] not in sellers:
            problems.append("SELLER_NOT_IN_ENTITIES")

    if problems:
        refs = [r for r in out["evidence_refs"] if r in ctx.received]
        insufficient(out, "VERIFIER_" + problems[0])
        out["evidence_refs"] = refs
        out["data_conflicts"] = out["data_conflicts"]
        decision = "DOWNGRADED_" + problems[0]
    else:
        decision = "PASS"
    ctx.trace.emit(case_id=ctx.cid, event_type="verification_completed", actor="verifier",
                   decision_code=decision[:80], evidence_refs=out["evidence_refs"][:20] or None,
                   attributes={"primary_issue": out["assessment"]["primary_issue"],
                               "checks_failed": len(problems)})
    return decision


# ---------------------------------------------------------------- coordinator


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    ctx = CaseContext(case, gateway, trace)
    out = new_output(ctx.cid)
    order_ids = case.get("referenced_order_ids") or []
    intent = detect_intent(case.get("customer_message", ""))

    if not order_ids:
        ctx.assign("verifier", "NO_ORDER_REFERENCED")
        insufficient(out, "NO_ORDER_REFERENCED")
        verifier(ctx, out)
        return out

    order_id = order_ids[0]
    try:
        needs_items = intent in {"payment", "delivery", "unavailable", "unknown"}
        found = await order_agent(ctx, order_id, with_items=needs_items)
        order, items = found["order"], found["items"]
        if not order["data"].get("found", True):
            insufficient(out, "ORDER_NOT_FOUND")
        else:
            add_ids(out, "order_ids", order_id)
            status = order["data"].get("order_status")
            if status in {"canceled", "unavailable"}:
                await resolve_canceled_or_unavailable(ctx, out, order_id, order, items)
            elif intent == "payment" or (intent == "unknown" and items is not None):
                await resolve_payment(ctx, out, order_id, items)
            elif intent == "delivery":
                await resolve_delivery(ctx, out, order_id, order, items)
            elif intent in {"refund", "canceled"}:
                refunds = await refund_agent(ctx, order_id)
                if refunds["data"].get("refunds"):
                    await resolve_refund(ctx, out, order_id, refunds)
                else:
                    conclude(out, issue="unsupported_claim", status="no_action", confidence=0.7,
                             cause=f"ORDER_STATUS_{str(status).upper()}"[:80], parties=[],
                             actions=["INFORM_CUSTOMER_ORDER_STATUS"])
            else:
                insufficient(out, "UNRECOGNISED_COMPLAINT")
    except EvidenceUnavailable as exc:
        # a source stayed down after retries: degrade, keep only evidence really received
        insufficient(out, "EVIDENCE_SOURCE_UNAVAILABLE")
        out["financial_resolution"]["refund_lines"] = []
        trace.emit(case_id=ctx.cid, event_type="handoff", actor="coordinator",
                   target="verifier", decision_code="SOURCE_UNAVAILABLE",
                   attributes={"detail": str(exc)[:200]})

    out["evidence_refs"] = list(ctx.cited)[:30]
    verifier(ctx, out)
    return out
