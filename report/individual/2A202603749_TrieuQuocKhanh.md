# Báo cáo Day 24 · Track 3 · Triệu Quốc Khánh · 2A202603749

Fork: https://github.com/qockhah253/-K5-L3B-Track3-Day24-TrieuQuocKhanh-2A202603749-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit>

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm; lần chạy `dev` đã cho 370 `requests` = 370 `server_calls`, 0 retry. |
| `fault=0.05` | ≈ 19 (khoảng 10–30) | 0 | Mỗi lời gọi được thử tối đa 3 lần (`RetryPolicy.max_attempts=3`), nên số retry kỳ vọng mỗi lời gọi là p + p² = 0,0525; với 370 lời gọi thì ≈ 19 retry. Một lời gọi chỉ thất bại hẳn khi cả 3 lần đều lỗi, xác suất p³ = 1,25e-4, tức ≈ 0,05 lời gọi trên 370, nên dự đoán 0 failure. |
| `fault=0.2` | ≈ 89 (khoảng 70–110) | 0 (nhưng ≈ 3 case bị hạ cấp) | Retry kỳ vọng mỗi lời gọi là 0,2 + 0,04 = 0,24, với 370 lời gọi thì ≈ 89. Xác suất cạn retry là p³ = 0,008, nên ≈ 3 lời gọi trên 370 thất bại hẳn (`failures` ≈ 3). `solve_case` dùng `gateway.try_call`, nên lỗi này không lan ra CLI: agent tự hạ cấp case thành `insufficient_evidence`. Vì vậy cột `fallback_cases` của CLI dự đoán bằng 0, nhưng ≈ 3 case sẽ có kết luận sai. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: <điền>

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | <điền> |
| Lời khiếu nại sinh từ mẫu câu | <điền> |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | <điền> |
| Chấm bằng scorer so với đáp án có sẵn | <điền> |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

<điền>

## 6. Bonus (nếu làm)

<điền: bài nào, thư mục `advanced/...`, cách chạy, ảnh chụp hoặc GIF, test>
