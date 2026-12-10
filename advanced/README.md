# Bài nâng cao · Day 24 · Track 3

Cài thêm: `python -m pip install -e ".[dev,advanced]"`. Mọi lệnh chạy từ thư mục gốc fork.

```sh
pytest -q advanced/tests          # 19 test: 12 MCP Apps + 7 AG-UI
```

## Bài 1 · MCP Apps: `case-review` (`advanced/case_review/`)

| File | Vai trò |
|---|---|
| `server.py` | MCP server `case-review` (`MCPServer` + extension `Apps`). Tool `review_case` gắn `ui://case-review/review.html`; tool `flag_case` có `visibility=["app"]`; thêm `list_cases`, `list_flagged`. Chỉ đọc `outputs/` + `traces/`, chỉ ghi `review/flags.jsonl`. |
| `review.html` | View MCP App tự chứa (không CDN): `ui/initialize` → `ui/notifications/initialized` → nhận `tool-input` / `tool-result` → `tools/call flag_case` → `size-changed`. Chỉ nhận message có `event.source === window.parent`, render bằng `textContent`. |
| `host.py`, `host.html` | Host demo tối giản thay cho `examples/basic-host`: trang web đóng vai host (iframe `sandbox="allow-scripts"`, trả lời `ui/initialize`, chuyển tiếp `tools/call` chỉ cho tool có visibility `app`), còn Python đóng vai MCP client (`mcp.Client` in-process). |

Chạy:

```sh
python -m advanced.case_review.server                 # stdio, cho host MCP thật
python -m advanced.case_review.host --root .          # demo: http://127.0.0.1:8765/?case=L3A_MOCK_021
```

Những gì đã kiểm (test in-process bằng `from mcp import Client`, xem `tests/test_case_review.py`):

- `list_tools` có `review_case` với `_meta.ui.resourceUri`, và `flag_case` với `visibility=["app"]`;
- `read_resource(ui://case-review/review.html)` trả về MIME `text/html;profile=mcp-app`;
- `review_case` phát hiện ref không có `tool_result_consumed` tương ứng và ghi "không liên kết";
- `../secrets`, `..\secrets`, chữ thường, chuỗi rỗng đều bị từ chối bằng `CASE_ID_PATTERN`;
- `flag_case` idempotent: flag cùng `(case_id, reason_code)` hai lần chỉ tạo 1 dòng, và `outputs/` không bị sửa;
- `content` dạng text luôn có, cho host không hỗ trợ Apps.

Demo (`screenshots/mcp-apps-review-flag.jpg`): duyệt L3A_MOCK_007, L3A_MOCK_005, L3A_MOCK_021, rồi flag L3A_MOCK_021 với `WRONG_PRIMARY_ISSUE`. Khung bên phải là log JSON-RPC `postMessage` giữa host và view.

Câu hỏi thảo luận:

1. *Vì sao tách server duyệt khỏi Evidence Gateway?* Mỗi server một quyền. Gateway cấp `evidence_ref` và ghi audit; server duyệt chỉ đọc kết quả và ghi flag. Nếu gộp lại, UI có thể gọi tool lấy evidence, tạo ref mới và làm bẩn audit/provenance. Ngoài ra, người duyệt không cần (và không nên) có key của gateway.
2. *Khi nào cần người duyệt trước khi hoàn tiền?* Khi `confidence` < 0,8; khi số tiền hoàn lớn (ví dụ > 500 BRL, như case 047 hoàn 517,64 BRL); khi có `data_conflicts`; khi verifier trả `DOWNGRADED_*`; hoặc khi có ref không liên kết.
3. *Dữ liệu nào không được đi qua `postMessage`?* `.env` và mọi key (`MCP_API_KEY`, `ANTHROPIC_API_KEY`), prompt, chain-of-thought, nội dung `data` thô của evidence (thông tin khách hàng). Chỉ gửi những gì view cần hiển thị.

## Bài 2 · AG-UI: timeline điều tra + chat (`advanced/agui/`)

| File | Vai trò |
|---|---|
| `agent.py` | `ObservingGateway` (cùng interface `call`/`try_call` với `ResilientGateway`) biến mỗi lời gọi MCP thành `TOOL_CALL_START → ARGS → END → RESULT`; `RESULT` chỉ gồm `{ok, evidence_ref, domain, found, retries}`. `ObservingTrace` vẫn ghi trace, rồi đẩy `STEP_STARTED` / `STEP_FINISHED` (từ `task_assigned` / `handoff`) và `STATE_DELTA add /timeline/-`. `solve_case` chạy trong `asyncio.Task`, generator SSE đọc queue. Chat trả lời bằng luật, **chỉ từ output đã có** của cùng `threadId`. |
| `app.py` | Starlette: `POST /agent` nhận `RunAgentInput`, trả SSE (`EventEncoder`); `GET /` là UI. Trace demo ghi vào `traces/agui-trace.jsonl`, không trộn vào `traces/trace.jsonl`. |
| `index.html` | Hai khung: timeline và chat. Tự parse SSE từ `fetch` (`ReadableStream`) và tự áp JSON Patch (`add`/`replace`/`remove`), không dùng React hay CopilotKit. |

Chạy:

```sh
day24 mock-server --port 8011 --fault-rate 0.05   # terminal 1 (MCP_ENDPOINT trong .env)
python -m advanced.agui.app --root .               # terminal 2: http://127.0.0.1:8766/?case=L3A_MOCK_092
```

`solve_case` **không bị sửa**: chỉ có gateway và trace writer được bọc lại.

Test (`tests/test_agui.py`, dùng nguồn evidence giả in-process):

- thứ tự event: `RUN_STARTED` đầu tiên, đúng một `RUN_FINISHED`/`RUN_ERROR` ở cuối; `TEXT_MESSAGE_*` cùng `messageId`; mỗi `toolCallId` có đủ `START, ARGS, END, RESULT`; `STEP_*` khớp `stepName`;
- áp `STATE_SNAPSHOT` + mọi `STATE_DELTA` thì được `status="done"`, đúng `output.case_id`, và timeline có đủ 5 event bắt buộc;
- câu hỏi tiếp theo trong cùng `threadId` được trả lời từ output vừa có, không gọi MCP thêm; `threadId` khác thì không có dữ liệu;
- solver ném `NotImplementedError` thì stream kết thúc bằng `RUN_ERROR`; `case_id` sai (`../secrets`) cũng ra `RUN_ERROR`;
- client ngắt kết nối giữa chừng thì `solve_case` bị huỷ (`CancelledError`);
- 2 lỗi 503 đầu tiên được retry và `TOOL_CALL_RESULT` ghi `retries: 2`.

Demo (`screenshots/agui-timeline-chat.jpg`): mock server `--fault-rate 0.05`, case L3A_MOCK_092. Tool call `get_policy {"topic":"data_sources"}` bị retry ×1 (thẻ màu vàng) mà lần điều tra vẫn hoàn tất (`late_delivery_seller`, hoàn 15,80 BRL). Sau đó chat hỏi "Hoàn bao nhiêu?", "Ai chịu trách nhiệm?", "Có xung đột dữ liệu không?".

Câu hỏi thảo luận:

1. *Vì sao `TOOL_CALL_RESULT` chỉ mang tóm tắt?* Evidence `data` chứa dữ liệu khách hàng (customer_id, giá, ngày giao). Frontend chỉ cần biết agent đã nhận ref nào, thuộc miền nào. Gửi ít hơn thì giảm rò rỉ, giảm băng thông, và UI không bị biến thành kênh đọc dữ liệu vượt quyền.
2. *`STATE_SNAPSHOT` hay `STATE_DELTA`?* Delta dùng cho cập nhật nhỏ, liên tục (thêm một event vào timeline). Gửi lại snapshot khi bắt đầu run mới, khi client kết nối lại hoặc mất đồng bộ (patch lỗi), hoặc khi state thay đổi lớn đến mức patch dài hơn chính state.
3. *Người dùng đóng tab giữa chừng?* Starlette huỷ generator, `CancelledError` được bắt và `task.cancel()` dừng `solve_case`, nên không tốn thêm lời gọi MCP. Các ref đã cấp vẫn nằm trong audit; trace demo dừng lại mà không có `case_finalized`. Nếu muốn tiếp tục, có thể chạy nền và cho client nối lại theo `runId`, nhận lại `STATE_SNAPSHOT`.
