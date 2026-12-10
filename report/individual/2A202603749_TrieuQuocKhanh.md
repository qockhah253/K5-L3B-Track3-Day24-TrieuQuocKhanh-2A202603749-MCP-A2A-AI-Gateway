# Báo cáo Day 24 · Track 3 · Triệu Quốc Khánh · 2A202603749

Fork: https://github.com/qockhah253/K5-L3B-Track3-Day24-TrieuQuocKhanh-2A202603749-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `80149e6` (2026-12-10 09:07:33 UTC). Lần chạy thí nghiệm đầu tiên `fault=0` diễn ra lúc 09:07:40 UTC, tức là sau commit.

| Điều kiện    | Dự đoán `retries`    | Dự đoán `fallback_cases`     | Vì sao                                                                                                                                                                                                                                                                                                                                                                             |
| ------------ | -------------------- | ---------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `fault=0`    | 0                    | 0                            | Không có lỗi tiêm; lần chạy `dev` đã cho 370 `requests` = 370 `server_calls`, 0 retry.                                                                                                                                                                                                                                                                                             |
| `fault=0.05` | ≈ 19 (khoảng 10–30)  | 0                            | Mỗi lời gọi được thử tối đa 3 lần (`RetryPolicy.max_attempts=3`), nên số retry kỳ vọng mỗi lời gọi là p + p² = 0,0525; với 370 lời gọi thì ≈ 19 retry. Một lời gọi chỉ thất bại hẳn khi cả 3 lần đều lỗi, xác suất p³ = 1,25e-4, tức ≈ 0,05 lời gọi trên 370, nên dự đoán 0 failure.                                                                                               |
| `fault=0.2`  | ≈ 89 (khoảng 70–110) | 0 (nhưng ≈ 3 case bị hạ cấp) | Retry kỳ vọng mỗi lời gọi là 0,2 + 0,04 = 0,24, với 370 lời gọi thì ≈ 89. Xác suất cạn retry là p³ = 0,008, nên ≈ 3 lời gọi trên 370 thất bại hẳn (`failures` ≈ 3). `solve_case` dùng `gateway.try_call`, nên lỗi này không lan ra CLI: agent tự hạ cấp case thành `insufficient_evidence`. Vì vậy cột `fallback_cases` của CLI dự đoán bằng 0, nhưng ≈ 3 case sẽ có kết luận sai. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

Đối chiếu với `results/runs.csv`:

- `fault=0`: dự đoán đúng (0 retry, 0 fallback; 370 `requests` = 370 `server_calls`).
- `fault=0.05`: đo được 21 retry, dự đoán là ≈ 19. Kết quả nằm trong khoảng dự đoán và 0 failure như kỳ vọng. Chênh 2 retry là do lỗi được tiêm ngẫu nhiên.
- `fault=0.2`: đo được 81 retry, dự đoán ≈ 89. Có 3 `failures` transient, đúng như dự đoán p³ × 370 ≈ 3. `fallback_cases` = 0, cũng đúng dự đoán, vì `try_call` giữ lỗi trong agent.
- Chỗ dự đoán chưa tính tới: `requests` giảm từ 370 xuống 366 ở `fault=0.2`. Nguyên nhân là khi một lời gọi cạn retry, case dừng sớm và các agent phía sau không được giao việc. Ví dụ ở L3A_MOCK_026, `get_order` lỗi nên không có lời gọi payment hay policy nào. Số retry thực tế thấp hơn dự đoán một phần cũng vì lý do này: có ít lời gọi hơn để lỗi.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note`                              | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
| ----------------------------------- | -------------- | ---------- | -------------- | --------- | ---------- | ---------------- |
| `fault=0`                           | 81a73c1d195b   | 370        | 370            | 0         | 0          | 0                |
| `fault=0.05`                        | 81a73c1d195b   | 370        | 391            | 21        | 0          | 0                |
| `fault=0.2`                         | 81a73c1d195b   | 366        | 447            | 81        | 3          | 0                |
| `final` (fault 0, chạy lại để chấm) | 81a73c1d195b   | 370        | 370            | 0         | 0          | 0                |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Ở `fault=0.05`, retry che được 100% lỗi: 21 lần 503 đều được retry thành công, 0 failure, 0 case bị hạ cấp. Ở `fault=0.2`, 81 retry che được phần lớn lỗi, nhưng 3 lời gọi (≈ 0,8% của 366 `requests`, khớp p³ = 0,008) lỗi cả 3 lần thử. Như vậy fallback bắt đầu xuất hiện trong khoảng giữa `fault=0.05` và `fault=0.2`, với `max_attempts=3`.
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? `requests` đếm lời gọi logic của agent, còn `server_calls` đếm mọi lần thử thật sự tới server. Mỗi lần retry thêm 1 `server_call` nhưng không thêm `request`, nên `server_calls` = `requests` + `retries`. Cụ thể: `fault=0.05` có 391 = 370 + 21 (lớn hơn 5,7%), `fault=0.2` có 447 = 366 + 81 (lớn hơn 22,1%). `cache_hits` = 0 vì mỗi tool chỉ được gọi một lần cho mỗi case, và cache được xoá giữa các case (`forget_case`).
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? CLI không ghi case fallback nào (`fallback_cases`=0), nhưng 3 case bị agent tự hạ cấp thành `insufficient_evidence` / `needs_investigation` (confidence 0,3, refund 0) với cause `EVIDENCE_SOURCE_UNAVAILABLE`: L3A_MOCK_008 (`get_policy` lỗi, đáng lẽ là `payment_mismatch` hoàn 19,06 BRL), L3A_MOCK_015 (`get_shipment` lỗi, đáng lẽ là `late_delivery_seller` hoàn 15,10 BRL) và L3A_MOCK_026 (`get_order` lỗi, đáng lẽ là `valid_split_payment`). Cả 3 case vẫn chỉ trích dẫn những ref đã thực sự nhận được, không đoán dữ liệu. Tuy vậy kết luận nghiệp vụ của chúng là sai, nên lần chạy `final` được chạy lại với server không lỗi (0 case hạ cấp).

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Tổng kết: hệ naive crash ở 8/11 kịch bản, hệ resilient crash ở 0/11 (8 OK, 4 FALLBACK an toàn; tính `llm_all_down` là FALLBACK).

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó:

- `server_503_twice`: naive crash ngay ở lời gọi thứ nhất (1 call, `RuntimeError ... 503`). Resilient phân loại lỗi là `TRANSIENT` nhờ `classify()` khớp marker `"503"` / `"unavailable"` trong `TRANSIENT_MARKERS`. Sau đó `_call_with_retry` thử lại 2 lần với exponential backoff + jitter (`RetryPolicy.delay`) và thành công ở lần thứ 3 (4 call, 2 retry).
- `duplicate_calls`: naive gửi 5 lời gọi giống nhau tới server, tức 5 lần audit và 5 `evidence_ref` khác nhau. Resilient chỉ gửi 2 lời gọi, 3 lời gọi còn lại được gộp (`dedup` = 3). Lý do là `idempotency_key(case_id, tool, args)` cho cùng một khoá: lời gọi đang chạy dùng chung một future qua `_inflight` (`inflight_joins`), còn lời gọi sau khi đã có kết quả lấy từ `_results` (`cache_hits`). Nhờ vậy cùng một câu hỏi luôn nhận về cùng một evidence.

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

**L3A_MOCK_007.** Khách viết: _"I paid for order 17730abf... and never heard back. What happened?"_

- Coordinator nhận dạng intent là `unknown`, rồi giao `LOOKUP_ORDER` cho order-agent.
- order-agent gọi `get_order(order_id=17730abf...)` và nhận `data.found=false`, ref `ev_MOCK_hLT9ZDuOGcvvtvm2R5mvTBq_xiZxbVwX`. Agent ghi `tool_result_consumed` và handoff `ORDER_NOT_FOUND`.
- Coordinator dừng ở đây, không giao payment hay shipment, vì không có đơn để kiểm. Kết luận: `insufficient_evidence`, `needs_investigation`, confidence 0,3, refund 0 BRL, hành động `REQUEST_ORDER_DETAILS_FROM_CUSTOMER` và `ESCALATE_TO_MANUAL_REVIEW`.
- Verifier: PASS (không có refund, confidence ≤ 0,5, ref thuộc case).
- Vì sao không phải `unsupported_claim`: `unsupported_claim` cần **có** evidence nói ngược lời khách (ví dụ đơn giao đúng hạn). Ở đây hệ thống không có evidence gì về đơn hàng: `found=false` là bằng chứng của sự vắng mặt. Nó không chứng minh khách nói sai, có thể khách gõ nhầm mã đơn. Vì vậy hệ thống chỉ trích đúng 1 ref đó và hạ confidence.

### 3.2 Một case có `data_conflicts`

**L3A_MOCK_021.** Khách viết: _"Order be8e8221... arrived 22 days late. I want compensation."_

- order-agent gọi `get_order` (ref `ev_MOCK__eeKElIFg8EQTCEaDTkMrgg1UVmW2Zwe`): `order_delivered_customer_date` = 2018-01-08 17:35:24, ngày hẹn 2017-12-18.
- shipment-agent gọi `get_shipment` (ref `ev_MOCK_tz-7x2eDcyNZu3Ss11eUCIN_qKJCjjUb`): `delivered_at` = 2018-01-09 19:35:24, tức hai nguồn lệch nhau 1 ngày.
- Coordinator thấy xung đột nên giao policy-agent gọi `get_policy(topic="data_sources")` (ref `ev_MOCK_wgSvPKkBr_gTY33XSfHZgi9HhUpTlgLH`): _"Carrier tracking (shipment) is authoritative over the order record."_ Hệ thống chọn `shipment` và ghi `data_conflicts`: field `delivered_at`, sources `[order, shipment]`, `selected_source=shipment`, `CARRIER_TRACKING_AUTHORITATIVE`.
- Trễ tính theo ngày lịch: 2018-01-09 − 2017-12-18 = 22 ngày, khớp lời khách. Nếu dùng nguồn order thì chỉ trễ 21 ngày.
- Xác định bên chịu trách nhiệm: `get_order_items` (ref `ev_MOCK_qJhFEqkXZHrX-O75wGyfxSUR5FYCRmIB`) cho `shipping_limit_date` = 2017-12-04 03:31:44, còn `handed_to_carrier_at` = 2017-11-29 18:59:01, tức seller bàn giao đúng hạn. Lỗi thuộc hãng vận chuyển `carrier_loggi`, nên kết luận `late_delivery_logistics`.
- Áp policy `late_delivery` (ref `ev_MOCK_b-rtmhKD_cZfNFZzWJjA0-EWOzqxu8VM`): hoàn toàn bộ `freight_value` = 14,10 BRL, `entity_id` = order_id. Confidence 0,9, verifier PASS.
- Ở case này, hai nguồn cho cùng một kết luận (trễ 21 hay 22 ngày đều là trễ). Tuy vậy, xung đột vẫn phải được ghi lại, vì ở những case khác (ví dụ một nguồn đúng hạn, một nguồn trễ) nguồn được chọn sẽ quyết định kết luận.

### 3.3 Một case bạn làm sai hoặc không chắc

**L3A_MOCK_005 (không chắc về bên chịu trách nhiệm).** Khách viết: _"item out of stock and I was charged anyway."_

- `get_order` cho `order_status=unavailable`. `get_order_items` trả `items: []`, nên không có `seller_id`. `get_refunds` trả `refunds: []` (không trích dẫn vì không hỗ trợ kết luận). `get_payments` có 1 capture 245,66 BRL (`pay_295ddeba14b33f22`). Policy `refund`: _"Refund the full amount captured for the order"_, `refund_line_entity=order_id`.
- Kết luận `unavailable_order_paid`, hoàn 245,66 BRL cho order_id, confidence 0,9. Phần này tôi khá chắc vì nó được suy thẳng từ policy.
- Chỗ không chắc là `responsible_parties`. Theo nghiệp vụ, hết hàng thường là lỗi **seller**. Nhưng evidence không có seller nào (items rỗng), và GUIDE yêu cầu không gọi `get_seller` với id đoán. Vì vậy tôi ghi `platform` với `party_id=null`, thay vì `seller` không có id. Nếu scorer kỳ vọng `seller` (với `party_id=null`) thì phần này sẽ mất điểm ở 9 case `unavailable_order_paid`. Hai câu hỏi tương tự cũng chưa có policy nào chốt: bên chịu trách nhiệm cho `canceled_order_paid` (tôi chọn `platform`) và cho `payment_mismatch` (tôi chọn `platform`).
- Cách sửa: hỏi coach hoặc xem phản hồi của scorer trên public partition, rồi đổi một dòng trong `resolve_canceled_or_unavailable`. Code đã tách sẵn: nếu evidence có `seller_id` thì dùng `seller`, nếu không thì dùng bên mặc định.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng                                               | Hệ quả cho kết luận                                                                                                                                                                                                                                                                                                                                                                                              |
| ----------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm   | Mỗi case chỉ có đúng một vấn đề, và các tình huống tiêm thêm (refund, trừ trùng, xung đột ngày giao) rất "sạch": trùng thì cùng `authorization_id` và cùng số tiền, xung đột thì chỉ ở field `delivered_at`. Luật cứng của tôi đạt phân bố 9–10 case mỗi loại trên bộ mô phỏng này, nhưng không chứng minh được gì cho dữ liệu thật, nơi một đơn có thể vừa trễ vừa bị thu thừa, hoặc capture trùng lệch vài xu. |
| Lời khiếu nại sinh từ mẫu câu                               | Bộ nhận diện intent bằng regex chỉ cần khoảng 12 mẫu câu tiếng Anh là phủ được 100/100 case. Với tin nhắn thật (nhiều ngôn ngữ, mơ hồ, nhắc nhiều đơn) thì tỷ lệ route đúng sẽ thấp hơn nhiều. Khi đó cần LLM qua `llm_gateway` kèm rule fallback, và luôn kiểm lại bằng evidence.                                                                                                                               |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi trong mô phỏng là 503 độc lập, ngẫu nhiên đều, độ trễ gần 0, nên số đo khớp gần đúng công thức p + p² và p³ (21 và 81 retry, 3 failure). Lỗi thật thường đi theo cụm (outage vài phút, timeout dài), nên với `max_attempts=3` và backoff tối đa 8 giây, số case bị hạ cấp thực tế sẽ cao hơn ≈ 0,8% đo được ở `fault=0.2`.                                                                                   |
| Chấm bằng scorer so với đáp án có sẵn                       | Điểm đo mức khớp với đáp án do khoá học định nghĩa (ví dụ bên chịu trách nhiệm cho đơn huỷ). Một lựa chọn hợp lý về nghiệp vụ nhưng khác quy ước (như `platform` hay `seller` ở case 3.3) vẫn bị tính sai. Điểm cao trên scorer chưa có nghĩa là nhân viên chăm sóc khách hàng sẽ đồng ý với kết luận.                                                                                                           |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- **AI:** Claude Code hỗ trợ và đọc đề và giải thích chi tiết, viết khung `solve_case` (`workflow.py`), hướng dẫn viết `ARCHITECTURE.md`, hướng dẫn soạn báo cáo từ số đo thật trong `results/runs.csv`, `outputs/` và `traces/`. Tôi đã đọc lại và có thể giải thích từng luật trong `workflow.py`.
- **Tài liệu:** README, docs/GUIDE.md, docs/mock-server.md, docs/resilience.md, `contracts/schemas/l3a-output-v2.schema.json`, `contracts/scoring/scoring-policy-v2.json`, nội dung 5 policy lấy qua `get_policy`.
- **Người trao đổi:** không có.

## 6. Bonus (nếu làm)

Làm cả hai bài, code ở `advanced/`, hướng dẫn chạy ở [advanced/README.md](../../advanced/README.md). Lệnh `pytest -q advanced/tests` chạy 19 test, tất cả đều pass.

**Bài 1 · MCP Apps (`advanced/case_review/`).** Server `case-review` có:

- `review_case`, gắn UI `ui://case-review/review.html`;
- `flag_case`, chỉ cho UI gọi (`visibility=["app"]`), idempotent, ghi vào `review/flags.jsonl`;
- `list_cases` và `list_flagged`.

Server chỉ đọc `outputs/` và `traces/`. `case_id` được kiểm bằng `CASE_ID_PATTERN` để chặn path traversal. 12 test chạy in-process bằng `mcp.Client`. Demo dùng một host tối giản tự viết (`host.py`) thay cho basic-host: duyệt L3A_MOCK_007, 005 và 021, rồi flag 021.

![MCP Apps](../../advanced/screenshots/mcp-apps-review-flag.jpg)

**Bài 2 · AG-UI (`advanced/agui/`).** `solve_case` được giữ nguyên, chỉ bọc gateway và trace writer bằng `ObservingGateway` và `ObservingTrace`. Server stream SSE gồm:

- `TOOL_CALL_*` cho mỗi lời gọi MCP;
- `STEP_*` cho mỗi lần giao việc và handoff;
- `STATE_DELTA` cho timeline và output.

Chat trả lời chỉ từ output đã có trong cùng `threadId`. 7 test kiểm thứ tự event, kết quả khi áp lần lượt snapshot và các delta, câu hỏi tiếp theo, `RUN_ERROR`, retry và trường hợp client ngắt kết nối. Demo chạy với `--fault-rate 0.05` trên case L3A_MOCK_092: `get_policy` bị retry 1 lần mà lần điều tra vẫn hoàn tất (hoàn 15,80 BRL).

![AG-UI](../../advanced/screenshots/agui-timeline-chat.jpg)
