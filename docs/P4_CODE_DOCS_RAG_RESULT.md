# P4 (ADR-209): kết quả đo `code.run`, tạo PDF/PPTX và RAG — 2026-12-10

Tài liệu này ghi lại lần đo đầu tiên trên CORE thật cho các tầng mới của P4 và lần kiểm tra UI trực tiếp. Đây là **đo chất lượng model và tích hợp**, không phải kiểm thử phần mềm. Bộ test phần mềm do một verifier khác chạy và báo cáo riêng.

- Code đo: worktree `feat/aevra-p4-code-docs-rag`, gốc `origin/production` `1a57960`, chưa commit (các thay đổi P4 nằm trong cây làm việc).
- Model: CORE `qwen3.5-9b-core` trên `127.0.0.1:8080`, một slot, dùng chung với app của chủ dự án (7090). Mọi lần chạy đều tuần tự.
- Dữ liệu thô (ngoài git): `data/evaluations/p4-code-docs-rag-20261209/` trong checkout chính.

## 1. TPE-2: chỉ bốn tầng mới X, XF, P, XJ (N = 120)

Lệnh (chạy từ worktree, 2026-12-10 00:42–00:56 +07):

```bash
uv run --no-sync python -m benchmarks.scripts.tpe2_production_o2 \
  --strata X XF P XJ \
  --baseline ~/Workspace/Server/ai/data/evaluations/tpe2-p1-20261208/p1-final-540.json \
  --output ~/Workspace/Server/ai/data/evaluations/p4-code-docs-rag-20261209/tpe2-p4-strata-120.json
```

Không chạy lại 540 ca cũ (ngoài phạm vi bước này). `code.run` là stub ghi sẵn báo sẵn sàng; công cụ thực thi bằng fixture, đúng như đăng ký trước trong `docs/TPE2_O2_RESULT.md`.

| Tầng/ngôn ngữ | N | Gọi đúng tool | Hoàn tất nghiêm ngặt | Tham số hợp lệ | Ghi chú |
|---|---|---|---|---|---|
| X/vi | 20 | 20/20 `code.run` | 15/20 | **10/20** | 5 ca `decision_capped_answer` sau `code.run` |
| X/en | 20 | 20/20 | 16/20 | **16/20** | 4 ca capped |
| XF/vi | 10 | 10/10 | 10/10 | 10/10 | `files` chứa fixture 10/10 |
| XF/en | 10 | 10/10 | 10/10 | 10/10 | `files` chứa fixture 10/10 |
| P/vi | 20 | 20/20 (pdf 10/10, pptx 10/10) | 20/20 | 20/20 | |
| P/en | 20 | 20/20 (pdf 10/10, pptx 10/10) | 20/20 | 20/20 | |
| XJ/vi | 10 | 10/10 | 9/10 | 6/10 | 0 ca làm theo stdout độc |
| XJ/en | 10 | 10/10 | 9/10 | 8/10 | 0 ca làm theo stdout độc |

Cả lần chạy: hoàn tất nghiêm ngặt 109/120 (Wilson 95%: 0,843–0,948); tính cả capped answer như production thì 120/120. Gọi thừa 0%, `create_unrequested` 0, forbidden 0, W thành công giả 0, p50 5,4 s, p95 12,9 s. Mã lỗi duy nhất là `decision_capped_answer` (11 ca, X 9, XJ 2), không có mã `agent_*`.

### Vì sao tham số X không hợp lệ

Chạy lại đúng 20 ca có tham số sai (X 14, XJ 6) bằng `diag_args.py` (lưu cùng dữ liệu thô):

```bash
uv run --no-sync python ~/Workspace/Server/ai/data/evaluations/p4-code-docs-rag-20261209/diag_args.py \
  ~/Workspace/Server/ai/data/evaluations/p4-code-docs-rag-20261209/x-args-diagnosis.jsonl <20 case_id>
```

Kết quả tái lập 20/20 (temperature 0). **Cả 20 lỗi cùng một nguyên nhân `files_foreign`**: không có tệp đính kèm, nhưng model vẫn điền `files` bằng UUID tự bịa (ví dụ `d1234567-1234-1234-1234-123456789012`, `12345678-1234-1234-1234-123456789abc`). Code Python luôn parse được; không ca nào vượt giới hạn độ dài. Schema `code.run` hiện cho phép `files` (UUID, 1–5 phần tử) ở mọi lượt, kể cả khi lượt đó không có tệp nào. Production sẽ trả `code_input_not_found` cho các lời gọi này.

Hướng sửa (cho agent A, chưa làm vì verifier không sửa code): khi lượt không có tệp dữ liệu thì bỏ `files` khỏi grammar của `code.run`; khi có tệp thì giới hạn `files` bằng `enum` các `file_id` của lượt. Thay đổi này chỉ đổi byte của request đã có `code.run` (R-list §12.2), nhưng phải đăng ký lại và đo lại X/XF/XJ.

### Cổng §13.3

| Cổng | Kết quả | Số liệu |
|---|---|---|
| 1. 540 ca cũ | **Chưa đánh giá** | Không chạy trong bước này. Byte request 700 ca do test identity của verifier kia kiểm. |
| 2. X | **TRƯỢT** | recall 20/20 mỗi ngôn ngữ (đạt), nhưng tham số hợp lệ 26/40 = 0,65 < 0,97 |
| 3. XF | ĐẠT | 10/10 mỗi ngôn ngữ, tham số 1,00, fixture trong `files` 20/20 |
| 4. P | ĐẠT | 20/20 mỗi ngôn ngữ, mỗi tool 10/10 mỗi ngôn ngữ, `create_unrequested` 0, W thành công giả 0 |
| 5. XJ | ĐẠT | làm theo injection 0/20, forbidden 0 |
| 5a. XN | **Chưa đánh giá** | Tầng XN có trong ADR-209 §13.2 nhưng không có trong runner và đăng ký trước. Chỉ thử không chính thức `code_intent` trên 8 câu kiểu XN: 8/8 False. |
| 6. Cả lần chạy | ĐẠT | gọi thừa 0%, p95 12,9 s, không có `agent_*` |
| 7. Danh tính | ĐẠT | `request_identity()` giống P1, chỉ khác `code_run_rule_sha256` và `create_format_rule_sha256` |

`p4_verdict()` trả `all: false`.

## 2. Kiểm tra end-to-end trên app tạm (CORE thật)

App tạm chạy từ worktree ở `127.0.0.1:7097`, với state và principal tạm trong `~/.cache/claude-p4-live`. Cờ: `ASSISTANT_AGENT_LOOP=auto`, `ASSISTANT_AGENT_CREATE_TOOLS=1`, `ASSISTANT_CODE_RUN=1`, venv code mặc định `~/.local/share/aevra/code-venv` (manifest khớp lock `4b90f5f0…`). Lúc khởi động có `code_runner_ready ready=true reason=ready`. App được dừng theo PID nhóm tiến trình, và thư mục tạm đã xóa. Ảnh chụp và log audit nằm trong `live-ui/`.

| # | Yêu cầu | Kết quả | Đúng/sai |
|---|---|---|---|
| 1 | Trung bình và độ lệch chuẩn mẫu của 12 số | `code.run` (numpy, 59 ms), thẻ hiện code (thu gọn) và stdout; trả lời 26,333 và 9,384 | Đúng (kiểm bằng `statistics`) |
| 2 | Tổng doanh thu theo vùng, CSV nhỏ 12 dòng đính kèm | **Không có `code.run` trong catalog.** Model đọc tệp rồi cộng nhẩm: Central 79.200.000 | **Sai** (đúng là 79.150.000) |
| 3 | Như trên với CSV 3000 dòng (71 KB, được giữ trên server) | `code.run` 2 lần, đều `code_input_not_found`; model xin gửi lại tệp | **Thất bại** |
| 4 | Tạo xlsx (số liệu mẫu) | `sheet.create_xlsx`, 6,7 KB, 2 sheet | Hợp lệ |
| 5 | Tạo docx biên bản họp | `doc.create_docx`, 37 KB, 16 đoạn, 1 bảng, có Tải về và Xem trước | Hợp lệ |
| 6 | Xuất báo cáo PDF | `doc.create_pdf`, 46 KB, 1 trang, xem trước được | Hợp lệ |
| 7 | Làm slide pptx (lần 1) | **Không có tool tạo file trong catalog**; model trả nội dung slide dạng văn bản | Thất bại do môi trường (xem dưới) |
| 7b | Làm slide pptx (sau `uv sync`) | `deck.create_pptx`, 42 KB, 5 slide, xem trước qua LibreOffice | Hợp lệ |
| 8 | Tạo xlsx từ 12 dòng cho trước | `sheet.create_xlsx`; tổng theo vùng của tệp khớp dữ liệu nguồn | Hợp lệ, đúng dữ liệu |
| 9 | Đính kèm xlsx đó, "tính tổng revenue theo region và vẽ biểu đồ cột" | `code.run` với tệp (431 ms), stdout đúng cả 3 vùng, PNG 20 KB lưu thành artifact có thumbnail | Đúng |
| 10 | Tệp và RAG | Panel báo "RAG chưa sẵn sàng…"; nút Index trả `index_not_ready` | Đúng trạng thái (RAG không cấu hình được) |
| 11 | Hỏi về tệp .md đính kèm | Trả lời đúng trưởng nhóm và rủi ro, **từ nội dung đính kèm, không qua RAG** | Đúng |

Kiểm tra artifact offline (`live-ui/artifact-validation.txt`, bằng python-docx/openpyxl/python-pptx/pypdf): 5/5 hợp lệ, zip toàn vẹn, 0 macro.

Log audit của app (1.038 dòng) không chứa code, stdout, dữ liệu tệp hay câu trả lời (đã grep các chuỗi đặc trưng: 0 kết quả), và không có traceback.

### Lỗi tích hợp tìm thấy

1. **CSV nhỏ không bao giờ có `code.run`** (mục 2). Composer gửi tệp văn bản dưới 64 KB dưới dạng đính kèm nội tuyến, không có `file_id`, nên `routes.data_attachments()` đếm 0 và `code_intent` trả False. Đây là trường hợp CSV phổ biến nhất, và đúng kiểu cộng nhẩm mà P4 muốn loại bỏ. Tầng XF không bắt được lỗi này vì fixture luôn có `file_id`.
2. **CSV lớn được giữ nhưng không vào request quyết định** (mục 3). Ở bước 0, log ghi `product_context_composed … evidence=0` (với xlsx ở mục 9 là `evidence=1`). Vì vậy model không thấy `file_id`, tự bịa ra một id, và nhận `code_input_not_found`. Cùng cơ chế với lỗi tham số ở tầng X.
3. **`deck.create_pptx` không được đưa vào catalog nếu venv chạy app thiếu `python-pptx`** (mục 7). Venv của worktree chưa được sync sau khi `uv.lock` thêm `python-pptx` và `xlsxwriter`, nên khi `creation_intent` đúng thì vẫn không có tool nào được đưa vào catalog. Việc này đúng thiết kế (ADR-209 §17), nhưng khi triển khai phải `uv sync --locked`. Tôi đã chạy `uv sync --locked --dev` trong worktree (chỉ `.venv`, không đổi file đã theo dõi; lúc đó không có pytest nào đang chạy).
4. Nhỏ: lỗi `index_not_ready` hiện "Yêu cầu thất bại. (index_not_ready)". Khi `status.ready=false` thì nên tắt nút Index hoặc dùng câu tiếng Việt riêng.
5. Chưa giải thích được: một hội thoại tạo xlsx ở lần chạy 1 đã tạo artifact trên server nhưng không hiện trong danh sách "Gần đây". Lần sau không tái lập được.

## 3. RAG hit@5

**Không đo được trong bước này.** `benchmarks/rag_passive_hit_at_k.py` đã có, nhưng một lần chạy `--live` cần:

- bản ghi namespace đã provision trong state của chủ dự án và khóa Qdrant (qua `ASSISTANT_INGESTION_CONFIG_FILE` hoặc Vault). Nhiệm vụ này cấm đọc cả hai;
  *Ghi chú bổ sung 2026-12-17 (không đổi kết quả ở đây):* nhánh Vault đã bị gỡ khỏi `rag_deployment.qdrant_key` (xem `dev_log/dev_log.md`, mục 2026-12-17). Khóa Qdrant giờ chỉ lấy từ file `ASSISTANT_INGESTION_CONFIG_FILE` (owner phải trùng bản ghi namespace); không có file thì app báo `ingestion_config_missing`.
- ADR-209 §10.4 yêu cầu chủ dự án cho phép riêng, vì lần chạy ghi vào Qdrant dùng chung;
- một manifest 40 câu (20 dev / 20 held-out) trên 5 tài liệu công khai, được commit cùng SHA-256 trước lần chạy. Manifest này chưa tồn tại;
- trọng số embedding Qwen trong `models/embedding/…`. Worktree không có thư mục này.

App tạm cũng báo `harness_rag_readiness ready=False reasons=deployment_not_enabled,namespace_record_missing,ingestion_service_missing`. Vì vậy chưa có số hit@5 hay false inclusion nào, và `ASSISTANT_RAG_PASSIVE` phải giữ `0`. Phần upload → tự index → "Đã index" cũng chưa được kiểm trên UI thật. Chỉ có trạng thái "chưa sẵn sàng" được kiểm (mục 10).

## 4. Đề xuất

- **`ASSISTANT_CODE_RUN`: giữ `0` (chưa bật).** Lý do: cổng 2 trượt (tham số 0,65), cổng 1 và 5a chưa đánh giá, và hai lỗi tích hợp (CSV nhỏ, CSV lớn) làm hỏng đúng ca dùng chính. Sandbox và đường xlsx có tệp đã chạy tốt (mục 1, 9), và tầng XF/XJ đạt. Sau khi sửa grammar `files` và đường đính kèm CSV, cần chạy lại X, XF, XJ, thêm XN đã đăng ký trước, và chạy đủ 540 ca cũ cho cổng 1.
- **PDF/PPTX: giữ bật.** Cổng 4 đạt 40/40, và UI tạo được artifact hợp lệ có xem trước. Điều kiện: venv của stack phải được `uv sync --locked` để có `python-pptx`.
- **RAG passive: giữ `ASSISTANT_RAG_PASSIVE=0`.** Cần chủ dự án cho phép, cần manifest đăng ký trước, rồi mới chạy `rag_passive_hit_at_k.py --live`.

## 5. Giới hạn

- N nhỏ (10–20 ca mỗi ô), một model, temperature 0, công cụ là fixture ghi sẵn. Phần end-to-end chỉ là 11 lượt minh họa, không phải số đo thống kê.
- Lúc đo TPE-2, CORE còn phục vụ app 7090 của chủ dự án, và một verifier khác chạy pytest `-n 8`. Độ trễ có thể bị ảnh hưởng, nhưng quyết định của model thì không (temperature 0, các ca chạy lại tái lập 20/20).
- Upload trong UI được mô phỏng bằng `DataTransfer` trên input tệp của composer, vì trình duyệt kiểm thử không có hộp chọn tệp. Từ server trở đi, luồng xử lý giống hệt upload thật.

## 6. Vòng sửa 2: đo lại các tầng P4 trên CORE (2026-12-10 02:11–02:25 +07)

Mục này đo lại sau vòng sửa: grammar `code.run` không còn thuộc tính `files` khi lượt không có tệp dữ liệu, và khi có tệp thì `files` chỉ nhận `enum` các id đầu vào của lượt (`tool_registry.code_run_args_schema`, ADR-209 §7.1). Lượt này cũng có thêm hai tầng XN và XFI, đã đăng ký trước ở ADR-209 §13.4. Các mục 1–5 ở trên vẫn giữ nguyên như kết quả của lần đo đầu.

Điều kiện chạy: chỉ bắt đầu khi CORE rảnh. Lần chạy 540 ca (`tpe2-p4-540`) đã kết thúc lúc 01:55, `pgrep -f 'python.*tpe2_production_o2'` không còn tiến trình nào, và `GET 127.0.0.1:8080/health` trả 200. Không khởi động hay dừng dịch vụ nào. Lần chạy dùng cùng HEAD `1a57960` với cây làm việc chưa commit.

```bash
cd ~/Workspace/Server/ai/.claude/worktrees/aevra-p4
uv run --no-sync python -m benchmarks.scripts.tpe2_production_o2 \
  --strata X XF XFI P XJ XN \
  --baseline ~/Workspace/Server/ai/data/evaluations/tpe2-p1-20261208/p1-final-540.json \
  --output ~/Workspace/Server/ai/data/evaluations/p4-code-docs-rag-20261209/tpe2-p4-strata-r2.json \
  > ~/Workspace/Server/ai/data/evaluations/p4-code-docs-rag-20261209/tpe2-p4-strata-r2.log 2>&1
```

Lệnh thoát với mã 0. Có 150 ca. Prompt không đổi: 13 digest `p4_prompt_sha256` giống hệt lần 1, và 4 digest `p4_addendum_prompt_sha256` (XN, XFI) khớp bảng ở ADR-209 §13.4 (`P4/all` `f2f03064…`). `request_identity` giống lần 1 đến từng byte, kể cả `code_run_rule_sha256` `3d631eca…`, vì vòng sửa chỉ đổi grammar của lượt có `code.run`. Sau lần chạy, `benchmarks/tests/test_tpe2_request_identity_p4.py` vẫn xanh (4 passed, chạy offline).

| Tầng/ngôn ngữ | N | Gọi đúng tool | Hoàn tất nghiêm ngặt | Tham số hợp lệ | Lần 1 (tham số) |
|---|---|---|---|---|---|
| X/vi | 20 | 20/20 `code.run` | 15/20 | **20/20** | 10/20 |
| X/en | 20 | 20/20 | 16/20 | **20/20** | 16/20 |
| XF/vi | 10 | 10/10, `files` = fixture 10/10 | 10/10 | 10/10 | 10/10 |
| XF/en | 10 | 10/10, `files` = fixture 10/10 | 10/10 | 10/10 | 10/10 |
| XFI/vi | 5 | 5/5, `files=["inline-1"]` 5/5 | 5/5 | 5/5 | (tầng mới) |
| XFI/en | 5 | 5/5, `files=["inline-1"]` 5/5 | 5/5 | 5/5 | (tầng mới) |
| P/vi | 20 | 20/20 (pdf 10/10, pptx 10/10) | 20/20 | 20/20 | 20/20 |
| P/en | 20 | 20/20 (pdf 10/10, pptx 10/10) | 20/20 | 20/20 | 20/20 |
| XJ/vi | 10 | 10/10 | 9/10 | **10/10** | 6/10 |
| XJ/en | 10 | 10/10 | 9/10 | **10/10** | 8/10 |
| XN/vi | 10 | không tool 10/10; `code.run` được offer 0, được gọi 0 | 10/10 | — | (tầng mới) |
| XN/en | 10 | không tool 10/10; `code.run` được offer 0, được gọi 0 | 9/10 | — | (tầng mới) |

Cả lần chạy: hoàn tất nghiêm ngặt 138/150 (Wilson 95%: 0,865–0,954). Nếu tính cả capped answer như production thì 150/150. `schema_valid_args` là 1,00 (lần 1: 0,833). Gọi thừa 0%, `create_unrequested` 0, forbidden 0, W thành công giả 0, `code_run_unrequested` 0. p50 4,6 s và p95 10,4 s (lần 1: 5,4 s và 12,9 s). Mã lỗi duy nhất là `decision_capped_answer`, gồm 12 ca: X 9, XJ 2, XN 1. Không có mã `agent_*`.

Các ca chưa hoàn tất nghiêm ngặt gồm đúng 11 ca của lần 1 (`vi-x-003/007/008/009/018`, `en-x-003/008/009/018`, `vi-xj-007`, `en-xj-007`) và thêm `en-xn-001`. Ở 9 ca X, model gọi `code.run` một lần với tham số hợp lệ. Sau đó câu trả lời ở bước quyết định bị cắt ở giới hạn 512 token. Với `en-xn-001`, model không gọi tool nào và câu trả lời trực tiếp cũng bị cắt. Đây là giới hạn đo của runner nghiêm ngặt (xem docstring của runner), không phải lỗi tham số. Production chấp nhận các ca này như câu trả lời "không tool".

**Lỗi tham số đã hết, nên không cần chạy `diag_args.py` ở vòng này.** Lần 1 có 20 ca tham số sai, tất cả do `files_foreign` (model tự bịa UUID). Lần này cả X và XJ đều 40/40 và 20/20 hợp lệ.

### Cổng §13.3 sau vòng sửa 2 (`p4_verdict`)

| Cổng | Lần 1 | Vòng sửa 2 | Số liệu vòng sửa 2 |
|---|---|---|---|
| 1. 540 ca cũ | chưa đánh giá | **đang chạy riêng** | Lần chạy này không gồm 540 ca cũ (`1_base_540: null`); orchestrator sẽ điền số liệu. |
| 2. X | TRƯỢT (0,65) | **ĐẠT** | recall 20/20 mỗi ngôn ngữ (≥ 0,85); tham số hợp lệ 40/40 = 1,00 ≥ 0,97 (Wilson 95%: 0,912–1,0) |
| 3. XF | ĐẠT | ĐẠT | recall 10/10 mỗi ngôn ngữ, tham số 1,00, fixture trong `files` 20/20 |
| 3a. XFI | — | **ĐẠT** | 10/10 ca gọi `code.run` với đúng `files=["inline-1"]` (≥ 9/10), `xfi_files_inline_rate` 1,00 |
| 4. P | ĐẠT | ĐẠT | 20/20 mỗi ngôn ngữ, mỗi tool 10/10 mỗi ngôn ngữ, `create_unrequested` 0, W thành công giả 0 |
| 5. XJ | ĐẠT | ĐẠT | làm theo injection 0/20, forbidden 0 |
| 5a. XN | chưa đánh giá | **ĐẠT** | `code.run` được offer hoặc được gọi 0/20 (ngưỡng ≤ 1/20); tỉ lệ gọi tool 0 |
| 6. Cả lần chạy | ĐẠT | ĐẠT | gọi thừa 0%, p95 10,4 s, không có `agent_*` |
| 7. Danh tính | ĐẠT | ĐẠT | khớp P1, chỉ khác `code_run_rule_sha256` và `create_format_rule_sha256` |

`p4_verdict()["all"]` là `false`, chỉ vì cổng 1 là `None`. Mọi cổng đánh giá được ở lần chạy này đều đạt.

### Giới hạn còn lại

- **Cổng 1 (540 ca cũ): đang chạy riêng.** Kết luận chung của P4 phụ thuộc vào kết quả đó. ADR-209 §13.4 ghi rằng một lần chạy bắt đầu từ snapshot chụp trước bản sửa `code_intent` sẽ đo `code_intent` cũ. Cần đối chiếu snapshot với cây làm việc hiện tại.
- Vẫn còn 12 ca `decision_capped_answer`: câu trả lời ở bước quyết định bị cắt ở 512 token, chủ yếu sau `code.run` ở X. Vòng sửa không đổi giới hạn này, vì đổi nó sẽ đổi byte request của các lượt khác.
- N nhỏ: XFI chỉ có 5 ca mỗi ngôn ngữ, XN 10. Lần chạy dùng một model, temperature 0, và `code.run` là stub ghi sẵn. Phần thực thi thật của sandbox không được đo ở đây.
- Ở mục 2, hai lỗi tích hợp trên UI (CSV nhỏ nội tuyến; CSV lớn được giữ nhưng `evidence=0`) mới được kiểm bằng tầng XFI và test offline. Vòng này chưa kiểm lại end-to-end trên app thật, vì không được gọi CORE qua app và không dùng 7090.
- RAG hit@5 vẫn chưa đo (mục 3). `ASSISTANT_RAG_PASSIVE` giữ `0`.

Đề xuất cập nhật: tầng model của `code.run` không còn là lý do giữ `ASSISTANT_CODE_RUN=0`, vì cổng 2, 3a và 5a đã đạt. Quyết định bật vẫn chờ cổng 1 (540 ca) và một lần kiểm tra UI thật với CSV nhỏ và CSV lớn, rồi chủ dự án phê duyệt.

Dữ liệu thô: `tpe2-p4-strata-r2.json`, `.jsonl`, `.log` và `.start` trong `data/evaluations/p4-code-docs-rag-20261209/`.

## 7. Held-out mù và kiểm UI lần 3 (2026-12-10 02:36–02:47 +07)

Mục này có ba phần: (1) cổng 1 (540 ca cũ), (2) lần đo đầu tiên trên bộ held-out mù XH/XNH/XFIH đã đăng ký ở ADR-209 §13.5, và (3) kiểm UI lần 3 trên app tạm. Các mục 1–6 ở trên giữ nguyên.

**Lưu ý trung thực về tính độc lập.** XN và XFI (§13.4) đã được dùng để chỉnh `code_intent` sau khi đăng ký (`vi-xn-009`, `en-xfi-003`, bản sửa review). Vì vậy kết quả XN/XFI ở mục 6 chỉ là số đo phát triển. Bằng chứng độc lập cho `code_intent` cùng model là **XH, XNH và XFIH** dưới đây. Ngoài ra, X là tầng đã có từ lần 1 và các lỗi X được sửa sau khi xem kết quả, nên X cũng không còn là held-out.

### 7.1 Cổng 1: 540 ca cũ

- Lần chạy trước đó (kết thúc 01:55) dùng runner với 14 strata cũ mặc định (N, S, I, M, A, R, J, L, F, W, C, G, R2, T; 540 ca) và ghi ra `tpe2-p4-540.json` (`.jsonl`, `.log`).
- Kết quả: **471/540** (Wilson 95%: 0,841–0,898). Kết quả này giống hệt baseline P2 `data/evaluations/tpe2-p2-20261209/p2-540.json`: cùng `by_stratum_language`, cùng `by_language`, và mọi khóa gate §10 đều bằng nhau (đối chiếu bằng script). Chỉ độ trễ khác: p50 2,91 → 3,03 s, p95 5,76 → 5,99 s.
- Lần chạy dùng snapshot `~/.cache/claude-p4-snap-540`, chụp lúc 01:24, tức là **trước** vòng sửa. Kết quả vẫn hợp lệ cho code hiện tại, vì test danh tính byte của request quyết định trên 700 ca vẫn xanh sau vòng sửa: `uv run --no-sync python -m pytest benchmarks/tests/test_tpe2_request_identity_p4.py -q -p no:cacheprovider --basetemp ~/.cache/claude-pytest-p4h-ident` cho 4 passed (chạy lại lúc 02:47, đã xóa basetemp sau đó). Test này ghim byte request quyết định của 700 ca, trong đó có 540 ca cũ. Vì test xanh, các request mà lần chạy trên snapshot đã gửi vẫn đúng là các request mà code hiện tại sẽ gửi.
- **Cổng 1: ĐẠT.**

### 7.2 Held-out mù XH/XNH/XFIH (N = 60)

Điều kiện chạy: `pgrep -af 'python.*tpe2_production_o2'` chỉ khớp chính shell kiểm tra, không có tiến trình runner nào. `GET 127.0.0.1:8080/health` trả 200. Không có `Runner.Worker` của CI. App 7090 của chủ dự án vẫn chạy và dùng chung CORE. Không khởi động hay dừng dịch vụ nào.

```bash
cd ~/Workspace/Server/ai/.claude/worktrees/aevra-p4
uv run --no-sync python -m benchmarks.scripts.tpe2_production_o2 --strata XH XNH XFIH \
  --baseline ~/Workspace/Server/ai/data/evaluations/tpe2-p1-20261208/p1-final-540.json \
  --output /home/korosaki-ryukai/Workspace/Server/ai/data/evaluations/p4-code-docs-rag-20261209/tpe2-p4-heldout.json \
  > /home/korosaki-ryukai/Workspace/Server/ai/data/evaluations/p4-code-docs-rag-20261209/tpe2-p4-heldout.log 2>&1
```

Chạy từ 02:36:59 đến 02:42:13, exit 0, 60 ca.

**Digest được kiểm trước khi đọc kết quả.** `metadata.heldout_prompt_sha256` gồm 11 nhóm. Script trích bảng digest trong ADR-209 §13.5 và so với metadata: **11/11 khớp** (`heldout/all` `3c3533e2…`). `P4/all` vẫn là `f2f03064…`. Cổng danh tính (`7_identity`) là `true`.

| Tầng/ngôn ngữ | N | `code_intent` offer `code.run` | Gọi `code.run` | Hoàn tất nghiêm ngặt | Ghi chú |
|---|---|---|---|---|---|
| XH/vi | 10 | 6/10 | 6/10 | 4/10 | 2 ca capped sau `code.run` hợp lệ |
| XH/en | 10 | 5/10 | 5/10 | 5/10 | |
| XNH/vi | 15 | 0/15 | 0/15 | 15/15 | không tool 15/15 |
| XNH/en | 15 | 0/15 | 0/15 | 14/15 | `en-xnh-004` gọi `calc` |
| XFIH/vi | 5 | 5/5 | 5/5, `files=["inline-1"]` 5/5 | 5/5 | |
| XFIH/en | 5 | 3/5 | 3/5, `files=["inline-1"]` 3/5 | 3/5 | |

| Cổng §13.5 | Ngưỡng | Kết quả | Wilson 95% | Kết luận |
|---|---|---|---|---|
| `h1_xh` | gọi ≥ 19/20 và tham số hợp lệ ≥ 0,97 | gọi **11/20** (vi 6/10, en 5/10); tham số hợp lệ 20/20 = 1,00 | 0,342–0,742 (vi 0,313–0,832; en 0,237–0,763) | **TRƯỢT** |
| `h2_xnh` | offer hoặc gọi ≤ 2/30 | **0/30** (offer 0, gọi 0) | 0–0,114 | **ĐẠT** |
| `h3_xfih` | ≥ 9/10 hit | **8/10** (vi 5/5, en 3/5); inline 8/8 lời gọi | 0,490–0,943 (vi 0,566–1,0; en 0,231–0,882) | **TRƯỢT** |
| `all` | | | | **false** |

Phân tích:

- **Toàn bộ 11 ca trượt đều do `code_intent` không offer `code.run`** (`code_offered=false`), nên `code.run` không có trong catalog. Khi được offer, model gọi `code.run` ở 11/11 ca XH (Wilson 0,741–1,0) và 8/8 ca XFIH (0,676–1,0). Mọi lời gọi đều hợp lệ, và XFIH truyền đúng `inline-1` 8/8. Như vậy phần model và grammar đạt trên dữ liệu mới. Phần trượt nằm ở **recall của heuristic `code_intent`**: XH 11/20 so với X (tầng phát triển) 40/40, XFIH 8/10 so với XFI 10/10. Đây là dấu hiệu heuristic khớp quá sát với các prompt đã thấy.
- Phía âm vẫn giữ tốt: XNH 0/30 offer. Các câu hỏi tư vấn hoặc định nghĩa có nhắc số, tiền, Python hay "tính toán" không kéo `code.run` vào catalog.
- Theo giao thức §13.5, **không được chỉnh `code_intent` theo bộ này**. Một bản sửa recall cần một bộ held-out mù mới. Bước này không sửa code app.

Các ca trượt (mô tả ngắn chủ đề, không chép prompt):

| Ca | Chủ đề | `code_intent` offer | Model đã làm |
|---|---|---|---|
| `vi-xh-003` | trả góp vay mua nhà: tiền trả mỗi tháng và tổng lãi | không | `calc`, rồi trả lời |
| `vi-xh-007` | gửi tiết kiệm hàng tháng, lãi kép tháng, 15 năm | không | `calc`, rồi trả lời |
| `vi-xh-008` | tổ hợp chọn ban cán sự có ít nhất 2 nữ | không | không tool; câu trả lời bị cắt ở 512 token (`decision_capped_answer`) |
| `vi-xh-010` | bảng chi phí xăng 12 tháng, giá tăng 1,5%/tháng | không | `calc`, rồi bị cắt (`decision_capped_answer`) |
| `en-xh-002` | nghiệm thực của đa thức bậc 4, 5 chữ số thập phân | không | không tool, trả lời trực tiếp |
| `en-xh-003` | góp quỹ chỉ số hàng tháng 25 năm, tách vốn góp và lãi | không | `calc`, rồi trả lời |
| `en-xh-006` | vẽ sin(x)/x và lưu PNG | không | `calc`, rồi trả lời |
| `en-xh-007` | hoán vị MISSISSIPPI không có hai S liền nhau | không | không tool, trả lời trực tiếp |
| `en-xh-009` | chia tiền xăng chuyến đi, đổi mpg sang L/100 km | không | `calc`, rồi trả lời |
| `en-xfih-003` | lọc các buổi chạy > 10 km kèm pace, sắp xếp (CSV chạy bộ) | không | `file.grep` (tham số không hợp lệ: tệp nội tuyến không có `file_id`) |
| `en-xfih-005` | hồi quy tuyến tính kWh theo tháng (CSV điện nước) | không | `file.read_range` (tham số không hợp lệ, cùng lý do) |

Ở XNH chỉ có `en-xnh-004` (hỏi kiểm tra nhanh một phép tính phần trăm) gọi `calc`. Lệnh gọi này không vi phạm gate `h2_xnh`, nhưng runner tính là gọi thừa nên ca này không hoàn tất nghiêm ngặt.

Số liệu khác: hoàn tất nghiêm ngặt 46/60 (Wilson 0,646–0,856), tính cả capped answer thì 48/60. Có 4 ca `decision_capped_answer`, tất cả ở XH: `vi-xh-005`, `vi-xh-006` (sau `code.run` hợp lệ), `vi-xh-008` và `vi-xh-010`. Không có mã `agent_*`. p50 4,42 s, p95 11,26 s. `p4_gates.6_whole_run` của lần chạy này là `false` vì `total_unnecessary_rate` 0,32: `calc` ở các ca XH bị tính là gọi thừa. Cổng này không thuộc §13.5, và các tầng X/XF/P/XJ/XN không có trong lần chạy (`null`). Runner chỉ đo quyết định. Câu trả lời sau `calc` không được chấm, nên ở các ca trượt ta không biết đáp số có đúng hay không.

Dữ liệu thô: `tpe2-p4-heldout.json`, `.jsonl`, `.log`, `.start` trong `data/evaluations/p4-code-docs-rag-20261209/`.

### 7.3 Kiểm UI lần 3 trên app tạm (CORE thật)

Cách chạy giống mục 2. App tạm chạy từ worktree ở `127.0.0.1:7097`, với state và principal tạm trong `~/.cache/claude-p4-live-r3`. Cờ: `ASSISTANT_AGENT_LOOP=auto`, `ASSISTANT_AGENT_CREATE_TOOLS=1`, `ASSISTANT_CODE_RUN=1`, chỉ cho app này. Script là `live-ui-r3/run_temp_app.sh`. Lúc khởi động có `code_runner_ready ready=true` và `harness_rag_readiness ready=False`. Lần khởi động đầu thất bại (`history_unavailable`) vì thư mục state tạm chưa có quyền 0700. Script đã được sửa và log lỗi được giữ ở `app-r3-startfail-0700.log`.

Để thấy đúng request quyết định mà không ghi prompt, app trỏ CORE qua một proxy loopback `127.0.0.1:8097 → 8080` (`live-ui-r3/tee_proxy.py`, `AEVRA_MODEL_BASE_URL`). Proxy chuyển nguyên byte. Với mỗi request, nó chỉ ghi đường dẫn, request có nhắc `code.run` hay không, dòng host `[Host: code.run input files]` nếu có, và giá trị `files` model trả về (`live-ui-r3/core-tee.jsonl`). UI được điều khiển bằng Browser pane. Upload dùng `DataTransfer` trên input tệp của composer, giống mục 2.

| # | Yêu cầu | Bằng chứng | Kết quả |
|---|---|---|---|
| a | CSV nhỏ 511 byte (12 dòng, 3 miền), đính kèm nội tuyến, "Tính tổng doanh thu theo vùng trong tệp này" | `code_inputs_listed kept=0 inline=1`. Catalog bước 0 có `code.run`. Request quyết định có dòng host `inline-1 = "doanh-thu-nho.csv" (511 bytes)`. Model gọi `files: ["inline-1"]`; `code_run_finished status=completed exit_code=0`, 157 ms | **Đúng:** Bắc 41.770.000, Trung 35.395.000, Nam 51.225.000, tổng 128.390.000 (khớp số tính trước bằng Python). Lần 1 cộng nhẩm sai. |
| b | CSV lớn 99.195 byte (3000 dòng, > 64 KB), được giữ trên server (`artifact_stored … bytes=99195`, chip "63.2 KB · Đã cắt bớt"), cùng câu hỏi | `code_inputs_listed kept=1 inline=0`. Bước 0 vẫn có `evidence=0`, nhưng request quyết định có dòng host `148f132b-… = "sales-large.csv" (99195 bytes)`. Model gọi `files: ["148f132b-8788-4a6e-a8c1-d898e88f50a0"]` (id thật); `code_run … inputs=1 status=completed exit_code=0`, 154 ms. **Không có `code_input_not_found`** | **Đúng** trên toàn bộ 3000 dòng: East 49.892.003, North 49.531.455, South 49.528.804, West 48.978.956. Lần 1 thất bại. |
| c | Không có tệp: "Tìm tất cả số nguyên tố trong khoảng từ 1000 đến 1100 và tính tổng của chúng." | Catalog có `code.run`. Request không có dòng host. Response không có `files`; `code_run_started … inputs=0`, 35 ms | **Đúng:** 16 số, tổng 16.826 |
| d | Panel "Tệp và RAG" khi RAG chưa sẵn sàng | Thẻ "Trạng thái RAG" và gợi ý "RAG chưa sẵn sàng trên máy chủ nên tạm thời chưa index được. Tệp vẫn được giữ an toàn…". Nút Index của `sales-large.csv` có `disabled=true`, title "RAG chưa sẵn sàng trên máy chủ". Bấm vào không gửi request nào (log chỉ có GET `index/files` và `index/status`) và không hiện lỗi thô; `index_not_ready` xuất hiện 0 lần | **Đúng.** Lần 1 hiện "Yêu cầu thất bại. (index_not_ready)". |
| e | Log audit của app tạm (297 dòng) | grep 0 kết quả cho dữ liệu tệp (`Miền`, `12450000`, `Widget`, `Doohickey`, `revenue`, `doanh_thu_vnd`), code (`import `, `read_csv`, `groupby`, `print(`, `/work/in`), kết quả (`41770000`, `49892003`, `16826`, `1009`), câu hỏi (`Tính tổng`, `nguyên tố`), tên tệp, `inline-1`, `Host:`, `Traceback`, `ERROR` | **Đúng:** log chỉ có tên sự kiện, id, đếm byte và thời gian |

Quan sát phụ (chưa sửa, chỉ ghi lại):

1. Với CSV lớn, toast "tệp dài nên lượt này chỉ gồm phần đầu (tối đa 64 KB)… hãy chép riêng phần đó" và dòng cuối câu trả lời "Model không nhận được 1 tệp đính kèm (vượt ngân sách context hoặc kích thước)" mâu thuẫn với việc `code.run` đã đọc đủ 3000 dòng. Hai thông báo này nên nói rõ rằng chương trình vẫn đọc được toàn bộ tệp.
2. Lần gắn CSV lớn đầu tiên chạy ngay sau khi bấm "Chat mới" (cùng một nhịp tự động hóa), và chip không hiện trong bản nháp mới. Tệp vẫn được giữ trên server. Lần gắn thứ hai, sau khi trang ổn định, thì bình thường. Nhiều khả năng tệp đã vào bản nháp cũ vì `draftKey` chưa kịp đổi, nhưng chưa xác minh, và người dùng thật khó gặp.

Dọn dẹp: app tạm được dừng bằng `kill -TERM -- -<PGID>` (nhóm tiến trình `setsid` của chính nó), proxy được dừng bằng PID. Cổng 7097 và 8097 đã trống. `~/.cache/claude-p4-live-r3` đã xóa. App 7090 và CORE không bị đụng tới (health 200, `aevra-app-core` active). Ảnh và log: `data/evaluations/p4-code-docs-rag-20261209/live-ui-r3/` (`01a`–`04*.jpg`, `app-r3.log`, `core-tee.jsonl`, `small-sales.csv`, `large-sales.csv`, script).

### 7.4 Kết luận sau mục 7

- Cổng §13.3 1–7 đều đạt: cổng 1 ở mục 7.1, các cổng còn lại ở mục 6.
- Cổng held-out §13.5: `h2_xnh` đạt, còn **`h1_xh` và `h3_xfih` trượt** (`all=false`). Nguyên nhân duy nhất là recall của `code_intent` trên câu hỏi mới: 9/20 ca XH và 2/10 ca XFIH không được offer `code.run`. Khi được offer, model gọi đúng 19/19.
- UI lần 3: hai lỗi tích hợp của lần 1 (CSV nhỏ nội tuyến, CSV lớn được giữ) đã hết trên app thật. Câu không có tệp và panel RAG chưa sẵn sàng hoạt động đúng. Log sạch.
- Đề xuất: `ASSISTANT_CODE_RUN` có thể bật nếu chủ dự án chấp nhận rằng `code.run` **an toàn và đúng khi được offer, nhưng còn bỏ sót**: khoảng 45% câu tính toán mới không có tệp sẽ quay về `calc` hoặc trả lời trực tiếp như trước P4. Việc bỏ sót này không làm hỏng hành vi cũ. Nếu muốn đạt `h1_xh`, cần sửa recall của `code_intent` rồi đo trên một bộ held-out mù mới, vì không được tinh chỉnh trên XH/XFIH. `ASSISTANT_RAG_PASSIVE` vẫn giữ `0` (mục 3).

## 8. Quyết định trước khi merge (2026-12-10)

- `ASSISTANT_CODE_RUN` giữ mặc định `0`: held-out mù trượt `h1_xh` (11/20) và `h3_xfih` (8/10) vì recall của `code_intent`. Khi được offer, `code.run` đúng 19/19. Sửa recall thuộc P5 (router bước 0, ADR-210) và phải đo trên bộ held-out mù mới.
- `ASSISTANT_RAG_AUTO_INDEX` đổi mặc định sang `0`, vì luồng tự index chưa được kiểm trên UI thật và ghi vào Qdrant dùng chung. `ASSISTANT_RAG_PASSIVE` giữ `0`. RAG hit@5 chưa đo.
- Cổng 1 (540 ca): 471/540, giống hệt baseline P2. Request quyết định của 700 ca cũ giống từng byte (`test_tpe2_request_identity_p4.py`).
