# Architecture Record · Day 24 · Track 3

Thiết kế của `src/student_agent/workflow.py` (hàm `solve_case`). Hệ thống chỉ dùng luật, không dùng LLM. Mọi kết luận đều lấy từ evidence trả về qua MCP.

## 1. System overview

```text
inputs/<case_id>.json
      │  (CLI ghi case_received)
      ▼
 Coordinator ── detect_intent(customer_message) chỉ để ĐỊNH TUYẾN
      │
      ├─ task_assigned LOOKUP_ORDER ──► order-agent ── get_order [, get_order_items]
      │                                     │ found=false ──► insufficient_evidence (dừng)
      │                                     ▼ handoff ORDER_<STATUS>
      ├─ order_status ∈ {canceled, unavailable}
      │        ├─► refund-agent  (get_refunds) ── có bản ghi ─► nhánh refund_pending / refund_failed
      │        └─► payment-agent (get_payments) ─► policy-agent get_policy(refund)
      ├─ intent = payment ─► payment-agent ─► policy-agent get_policy(payments)
      ├─ intent = delivery ─► shipment-agent (get_shipment)
      │        ├─ order.delivered ≠ shipment.delivered ─► policy-agent get_policy(data_sources)
      │        └─► policy-agent get_policy(late_delivery)
      ▼
 Verifier (không gọi tool) ── PASS hoặc hạ cấp thành insufficient_evidence
      │  verification_completed
      ▼
 output dict (schema l3a-output-v2)  ──► CLI ghi outputs/, case_finalized
        │                                         │
        └──── ResilientGateway (idempotency, retry) ── MCP Evidence Gateway ── audit.jsonl
```

Lời khách chỉ dùng để quyết định **gọi agent nào**. Loại vấn đề (`primary_issue`), số tiền và bên chịu trách nhiệm đều tính từ evidence. Ví dụ: khách nói "charged twice" nhưng hai lần capture có `authorization_id` khác nhau và tổng bằng tiền hàng + phí ship, thì kết luận là `valid_split_payment`, không phải `duplicate_charge`.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Tool được gọi | Output/handoff |
| --- | --- | --- | --- | --- |
| Coordinator | `case` (case_id, referenced_order_ids, customer_message, received_at) | Nhận dạng intent, giao việc, gọi hàm luật nghiệp vụ, ghép output | Không gọi tool | `task_assigned` (target, decision_code); output nháp cho verifier |
| Order/item (`order-agent`) | `order_id` | Kiểm đơn có tồn tại không, trạng thái đơn; cung cấp item (giá, freight, `shipping_limit_date`, seller) | `get_order`, `get_order_items` | `handoff` `ORDER_NOT_FOUND` / `ORDER_<STATUS>` |
| Payment (`payment-agent`) | `order_id` | Liệt kê các capture: số tiền, `authorization_id`, `payment_reference` | `get_payments` | `handoff` `CAPTURES_<n>` |
| Shipment (`shipment-agent`) | `order_id` | Ngày bàn giao, ngày giao theo hãng vận chuyển, carrier | `get_shipment` | `handoff` `SHIPMENT_FOUND` / `SHIPMENT_NOT_FOUND` |
| Refund (`refund-agent`) | `order_id` | Trạng thái hoàn tiền, `expected_by`, `failure_reason` | `get_refunds` | `handoff` `REFUND_<STATUS>` / `NO_REFUND_RECORD` |
| Policy (`policy-agent`) | `topic` + quyết định dự kiến | Lấy luật nghiệp vụ áp dụng cho kết luận | `get_policy(topic)` | `policy_decided` + `handoff` (vd. `REFUND_DUPLICATE_CAPTURE`) |
| Verifier | Output nháp + tập ref đã nhận trong case | Kiểm invariant (mục 6) | Không gọi tool | `verification_completed` `PASS` hoặc `DOWNGRADED_<lý do>` |

Không agent nào được gọi tool của miền khác. Ví dụ shipment-agent không gọi `get_payments`. `get_seller`, `get_product`, `get_customer` không được dùng, vì `seller_id` đã có sẵn trong `get_order_items` và không có luật nào cần tới chúng. Bớt tool không cần thiết cũng tránh trích dẫn evidence ngoài miền.

## 3. Giao tiếp giữa các agent

- **Envelope:** mọi agent dùng chung một `CaseContext` gồm `case`, `gateway`, `trace`, `received` (map `evidence_ref → tool` của mọi evidence đã nhận) và `cited` (danh sách ref sẽ trích dẫn). Agent trả về cho coordinator nguyên evidence envelope (`evidence_ref`, `data`); coordinator chỉ đọc `data`.
- **Correlation:** mọi lời gọi gateway và mọi trace event đều mang `case_id` của case hiện tại. `order_id` chỉ lấy từ `referenced_order_ids[0]`, không bao giờ trích từ lời khách. `CaseContext` được tạo mới cho mỗi case, và CLI gọi `gateway.forget_case` sau mỗi case.
- **Điều kiện handoff:** order-agent luôn chạy đầu tiên. Nếu `found=false` thì coordinator dừng luôn, không giao agent khác. Nếu đơn `canceled`/`unavailable` thì giao refund-agent trước: có bản ghi refund thì đi nhánh refund, không có thì giao payment-agent. Đơn `delivered` thì đi theo intent (payment hoặc delivery). Policy-agent chỉ được giao **sau khi** đã có đủ dữ liệu để biết cần topic nào.
- **Tránh vòng lặp:** luồng là DAG cố định, không có agent nào giao việc ngược lại; mỗi tool được gọi tối đa một lần cho mỗi (case, args). Thời gian chờ được giới hạn bởi `RetryPolicy.call_timeout=60s` × 3 lần thử.
- **Trace:** chỉ ghi decision code quan sát được (`LOOKUP_ORDER`, `CAPTURES_2`, `SELLER_LATE_HANDOVER`...), không ghi prompt hay suy luận.

## 4. Evidence lifecycle

1. `CaseContext.fetch(agent, tool, **args)` gọi `gateway.try_call`. `EvidenceGateway` đã validate envelope theo `mcp-evidence-response-v1` (`contracts.validate_evidence`); response sai contract sẽ ra `ErrorKind.INVALID_RESPONSE`.
2. Ref mới nhận được lưu vào `ctx.received[ref] = tool`.
3. Chỉ khi agent **dùng** evidence để kết luận thì mới gọi `ctx.consume(agent, evidence)`. Hàm này emit `tool_result_consumed` (tool_name + ref) và thêm ref vào `ctx.cited`. Evidence nhận về mà không hỗ trợ kết luận thì **không** được trích dẫn, ví dụ `get_refunds` trả `refunds: []` cho case `canceled_order_paid`, hay `get_order_items` cho case `duplicate_charge`.
4. Evidence vắng mặt (`found=false`) vẫn được consume và trích dẫn khi kết luận `insufficient_evidence`.
5. `output.evidence_refs = ctx.cited`. Vì thế mỗi ref trong output đều có một `tool_result_consumed` tương ứng trong trace, và đều nằm trong audit của đúng key + case. Ref không bao giờ được tạo, sửa hay dùng lại giữa các case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần thử, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | `try_call` trả `ok=False`; `fetch` raise `EvidenceUnavailable`; coordinator hạ case về `insufficient_evidence` / `needs_investigation`, confidence 0,3, refund 0, chỉ giữ ref đã consume | `handoff` coordinator→verifier `SOURCE_UNAVAILABLE` (attributes.detail = `agent:tool:kind`), rồi `verification_completed` |
| Not found | Không: cache âm theo idempotency key | Entity không tồn tại trả `found=false` (không phải lỗi) → `insufficient_evidence` có trích dẫn; lỗi `not_found` thật thì đi nhánh như trên | `handoff` `ORDER_NOT_FOUND` / `SHIPMENT_NOT_FOUND` |
| Response sai evidence contract | Không | Như lỗi transient: không dùng dữ liệu đó, hạ cấp case | `SOURCE_UNAVAILABLE` |
| LLM lỗi / timeout / JSON hỏng | Không áp dụng: workflow không dùng LLM (intent bằng regex) | Rule-based là đường chính | — |
| Source conflict | Không | `order.order_delivered_customer_date` ≠ `shipment.delivered_at` → policy-agent gọi `get_policy("data_sources")` → chọn nguồn theo luật ("carrier tracking authoritative") → ghi `data_conflicts` {field `delivered_at`, sources `[order, shipment]`, `selected_source`, `resolution_code`} và kết luận theo nguồn đã chọn | `policy_decided` `CARRIER_TRACKING_AUTHORITATIVE` |
| Invalid specialist result | Không | Verifier phát hiện vi phạm invariant (mục 6) → hạ cấp toàn bộ kết luận thành `insufficient_evidence`, refund 0, giữ các ref hợp lệ; dữ liệu thiếu (không có ngày giao, không có `handed_to_carrier_at`, captured < tiền hàng) → `insufficient_evidence` thay vì đoán | `verification_completed` `DOWNGRADED_<CHECK>` |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`). Retry có giới hạn và idempotent. Evidence thiếu không bao giờ bị thay bằng dữ liệu phỏng đoán.

## 6. Verification invariants

Verifier (`verifier()` trong `workflow.py`) kiểm trước khi chốt:

1. **Money totals:** tổng `refund_lines[].amount_brl` bằng `recommended_refund_brl` (sai số 0,005). Mọi số tiền được làm tròn 2 chữ số.
2. **Status/refund/action:** `no_action` thì refund phải bằng 0; `action_required` thì phải có ít nhất 1 `resolution_action`.
3. **Evidence ownership:** mọi ref trong output phải nằm trong `ctx.received`, tức là ref nhận từ gateway trong chính case này. Output không được thiếu ref.
4. **Entity scope:** `affected_entities.order_ids` ⊆ `referenced_order_ids` của case.
5. **Confidence bounds:** `insufficient_evidence` thì confidence ≤ 0,5 và không có tiền hoàn. Confidence 0,9 cho kết luận suy thẳng từ policy; 0,85 cho `unsupported_claim` (evidence ngược lời khách); 0,3 cho `insufficient_evidence`.
6. **Responsibility consistency:** `party_type=seller` có `party_id` thì `party_id` phải nằm trong `affected_entities.seller_ids`.
7. Schema được CLI kiểm lại bằng `contracts.validate_output` khi ghi output.

Nếu có check không qua, verifier **hạ cấp** kết luận (không "sửa cho đẹp") và ghi `DOWNGRADED_<check>`. Ở lần chạy `final`, cả 100 case đều PASS.

### Luật nghiệp vụ (tóm tắt, lấy từ `get_policy`)

| Điều kiện từ evidence | `primary_issue` | Hoàn tiền | Bên chịu trách nhiệm |
| --- | --- | --- | --- |
| `get_order.found=false` | `insufficient_evidence` | 0 | unknown |
| Đơn canceled/unavailable, refund `failed` | `refund_failed` | `amount` của refund (entity `refund_id`) | payment_provider |
| Đơn canceled/unavailable, refund `pending`, `received_at ≤ expected_by` | `refund_pending` (no_action) | 0 | payment_provider |
| Đơn canceled, có capture, không có refund | `canceled_order_paid` | tổng capture (entity `order_id`) | platform |
| Đơn unavailable, có capture, không có refund | `unavailable_order_paid` | tổng capture (entity `order_id`) | seller nếu có item, không thì platform |
| 2 capture cùng `authorization_id` + cùng số tiền | `duplicate_charge` | capture trùng (entity `payment_reference` của lần sau) | payment_provider |
| Tổng capture > Σ(price + freight) | `payment_mismatch` | chênh lệch | platform |
| Nhiều capture, tổng = Σ(price + freight) | `valid_split_payment` (no_action) | 0 | — |
| Ngày giao (theo ngày lịch) > ngày hẹn, `handed_to_carrier_at` > max `shipping_limit_date` (so cả giờ) | `late_delivery_seller` | Σ freight (entity `order_id`) | seller (`seller_id`) |
| Trễ nhưng bàn giao đúng hạn | `late_delivery_logistics` | Σ freight | logistics_provider (`carrier_id`) |
| Khách nói trễ/không nhận được hoặc bị thu sai, nhưng evidence nói ngược lại | `unsupported_claim` (no_action) | 0 | — |

## 7. Reproducibility

- Python 3.11.9 (Windows 11), `pip install -e ".[dev]"` theo `pyproject.toml`; không cài extra `llm`, `LLM_PROVIDER` để trống, nên không có model hay randomness phía agent.
- Dữ liệu: `day26-cases-v2.zip` (SHA-256 được script kiểm) + Olist Kaggle; `day24 build-world` báo `matches the course data`.
- Case chạy tuần tự (CLI xử lý từng case), không có concurrency trong `solve_case`. Không có random seed: kết quả là tất định với server không lỗi; chỉ thứ tự lỗi tiêm và jitter backoff là ngẫu nhiên.
- Server: `day24 mock-server --port 8011` (cổng 8001 trên máy bị chiếm); `.env` đặt `MCP_ENDPOINT=http://127.0.0.1:8011/mcp`. Không commit `.env` hay API key.
- Lệnh: `day24 run --note "final"` → `day24 validate` → `day24 package` → `day24 verify --mssv 2A202603749`. 100 case với server không lỗi chạy trong vài giây, mất 370 lời gọi MCP.
