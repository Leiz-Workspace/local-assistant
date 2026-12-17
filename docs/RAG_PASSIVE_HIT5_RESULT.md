# Kết quả đo truy hồi thụ động RAG hit@5 (ADR-209 §10.4, §13.6, §13.7)

Ngày chạy: 2026-12-10. Chủ sở hữu cho phép chạy live ngày 2026-12-10 (quyết định 3): được ghi vector benchmark vào Qdrant dùng chung dưới owner benchmark riêng và phải xóa sau khi chạy. Cờ `ASSISTANT_RAG_PASSIVE` không được bật ở đâu cả; mặc định vẫn là `"0"`.

## 1. Tóm tắt

| Lần chạy | Cấu hình | τ chọn trên dev | hit@5 heldout (Wilson 95%) | false inclusion heldout | Gate |
|---|---|---|---|---|---|
| **Chính thức** | đường production, chunk 2048 byte | **0,55** | **10/20 = 0,50** [0,299; 0,701] | 0/10 = 0% [0; 0,278] | **KHÔNG ĐẠT** (hit@5 < 0,8) |
| Chẩn đoán (không phải kết quả chính thức) | chunk 1536 byte, vá trong tiến trình | 0,45 | 20/20 = 1,00 [0,839; 1,0] | 0/10 = 0% [0; 0,278] | sẽ đạt, nhưng không phải cấu hình đang chạy |

Kết luận:

1. Phép đo chính thức **không đạt** gate hit@5 ≥ 0,8. Nguyên nhân chính không nằm ở τ mà ở **lỗi index**: 2 trong 5 tài liệu (`clinic` PDF tiếng Việt và `bikeshare` PDF tiếng Anh) không index được vì có chunk vượt giới hạn 512 token của Qwen (xem §4). 16 câu hỏi về hai tài liệu này (8 dev, 8 heldout) luôn trượt, nên trần hit@5 là 12/20 = 0,6 ở mỗi split.
2. Trên 3 tài liệu index được, tài liệu đúng luôn đứng hạng 1 ở cả 24 câu (12 dev, 12 heldout).
3. **Độ trễ** mỗi lần truy hồi (trung vị 5,68 s, p95 5,79 s) **vượt** ngân sách `SEARCH_SECONDS = 4.0` của truy hồi thụ động. Nếu bật cờ với mã hiện tại, gần như mọi lần tìm sẽ hết giờ và bị bỏ qua im lặng (`rag_passive_skipped`).
4. Vì vậy `PASSIVE_MIN_SCORE` trong `passive_retrieval.py` **giữ nguyên giá trị tạm 0,5**; không đổi mã. Cờ `ASSISTANT_RAG_PASSIVE` phải giữ `"0"`.

Đây là phép đo chất lượng truy hồi trên dữ liệu tổng hợp (n = 20 mỗi split), không phải kiểm thử phần mềm. Kiểm thử phần mềm được ghi riêng ở §8.

## 2. Manifest và tính mù

- Manifest: `benchmarks/fixtures/rag_hit5/manifest.json`, SHA-256 `7d081ec4d30932c528ae3b49e3eb6d3150d4f844ff1ec83d37af6bbb201a1c8c`. Giá trị này khớp với giá trị ghim ở ADR-209 §13.6 và `benchmarks/tests/test_rag_hit5_manifest.py` trước khi chạy (đã kiểm tra bằng `sha256sum` và test). Manifest và tài liệu không bị sửa.
- 5 tài liệu (3 vi, 2 en), 40 câu hỏi (20 dev, 20 heldout; mỗi split 10 vi, 10 en), 20 câu lạc đề (10 dev, 10 heldout).
- τ được chọn bằng `choose_tau` chỉ trên các dòng dev, theo luật đăng ký trước: hit rate dev cao nhất với false inclusion dev ≤ 10%; hòa thì lấy τ cao hơn. Ứng viên: `0,00; 0,05; …; 0,95` (20 giá trị).
- Lần chạy chẩn đoán được thực hiện **sau** khi đã xem kết quả heldout của lần chạy chính thức, nên heldout của nó không còn mù. Kích thước chunk 1536 được chọn trước khi có bất kỳ kết quả truy hồi nào, chỉ dựa trên việc đếm token của chunk tài liệu (§4); câu hỏi không tham gia vào lựa chọn này.

## 3. Lệnh đã chạy

Tất cả chạy từ thư mục `ai/` của worktree, trên commit `c5390e3` cộng thay đổi script ở §7. Kết quả thô nằm ngoài git ở `data/evaluations/rag-hit5-20261210/`.

Môi trường cho đúng một tiến trình (không ghi khóa ra tệp):

- `ASSISTANT_RAG_DEPLOYMENT_ENABLED=1`; bỏ đặt `ASSISTANT_INGESTION_CONFIG_FILE`, `ASSISTANT_HARNESS_NAMESPACE_ID`, `ASSISTANT_RAG_OWNER_ID`. Khóa Qdrant đọc từ Vault (`server/qdrant/admin`) qua nhánh dự phòng của `rag_deployment.qdrant_key`, chỉ trong bộ nhớ tiến trình.
- `PYTHONPATH=<thư mục Server>/infras/scripts`: trong worktree, `rag_deployment.INFRAS_SCRIPTS` (= `ROOT.parent / "infras/scripts"`) trỏ sai chỗ, nên lần chạy đầu dừng với `rag_not_ready reasons=vault_unavailable`. Đây là đặc điểm của bố cục worktree, không ảnh hưởng app live (chạy từ checkout chính).
- *Ghi chú bổ sung 2026-12-17 (không đổi kết quả ở đây):* nhánh dự phòng Vault của `rag_deployment.qdrant_key` đã bị gỡ (xem `dev_log/dev_log.md`, mục 2026-12-17). Muốn chạy lại thì đặt `ASSISTANT_INGESTION_CONFIG_FILE` trỏ tới file ingestion riêng của installation (owner phải trùng bản ghi namespace đã sao chép) và bỏ `PYTHONPATH`; không có file này lần chạy dừng với `rag_not_ready reasons=ingestion_config_missing`.
- Thư mục trạng thái riêng mới dưới `~/.cache` (mode 700), chứa bản sao (mode 600) của bản ghi namespace mà app live dùng (`index/rag_namespace.json`). Bản ghi phải là của installation owner vì metadata của collection Qdrant gắn với owner đó; vector benchmark vẫn mang `owner_id` = owner benchmark `00000000-0000-4000-8000-00000000209c`, còn `namespace_id` là của installation.
- Trọng số embedding lấy từ `models/embedding` của checkout chính qua một symlink `models` tạm trong worktree (đã xóa sau khi chạy).

Lệnh chính thức (wrapper chỉ thêm dấu thời gian vào log rồi chạy nguyên script bằng `runpy`):

```
uv run --no-sync python <tools>/run_with_timestamps.py \
  --manifest benchmarks/fixtures/rag_hit5/manifest.json --live \
  --state-dir <thư mục trạng thái riêng> \
  --output data/evaluations/rag-hit5-20261210/official/report.json
```

Lệnh chẩn đoán giống hệt, thay wrapper bằng `run_diag_chunk.py` với `DIAG_CHUNK_BYTES=1536`. Wrapper này vá `HarnessIndexService._text_view` trong tiến trình để `max_bytes` của view là 1536 thay vì 2048; mã trong repo không đổi. Bản sao các wrapper và script kiểm tra nằm ở `data/evaluations/rag-hit5-20261210/tools/`.

| Lần | Kết quả | Thời gian | Ghi chú |
|---|---|---|---|
| attempt1 | exit 1, `rag_not_ready reasons=vault_unavailable` | 0,4 s | thiếu đường dẫn `infras/scripts` trong worktree; không ghi gì vào Qdrant |
| attempt2 | exit 1, `index_failed` ở tài liệu đầu (`clinic`) | 11 s | script cũ dừng cả lần chạy khi một tài liệu lỗi; khối `finally` đã xóa generation (log `ingestion_vector_generation_deleted`) |
| **official** | exit 1 (gate không đạt), báo cáo đầy đủ | 6 phút 18 s | 10:05:15 → 10:11:33 (+07:00) |
| diagnostic-chunk1536 | exit 0 (gate đạt) | 6 phút 49 s | 10:12:11 → 10:19:00 (+07:00) |

SHA-256 báo cáo: `official/report.json` `8b3e41a71d5ec4e76aa5e48f1c98452a93e99e5165399c5cb718b0dd22279676`; `diagnostic-chunk1536/report.json` `b6ba3f77318ce4e8632622d491f666cdf9d505eaf85e8822ce101be2f73908df`.

## 4. Nguyên nhân lỗi index

Harness index cắt chunk theo byte (`max_bytes = 2048` trong `harness_index._text_view`), còn worker Qwen từ chối mọi đầu vào trên `comparison_max_tokens = 512` token (`qwen_embedding_evaluation.QwenCpu.tokens` → `ValueError("embedding_token_limit")`) mà không cắt bớt. Chỉ cần một chunk vượt 512 token là cả tài liệu thất bại (`ingestion_encoding_failed` → `index_failed`). Mã lỗi gốc bị nuốt vì stderr của worker bị bỏ; nguyên nhân được tìm bằng cách chạy lại `encode_request` ngoài worker.

Đếm token chunk của 5 tài liệu (chỉ tài liệu, không có câu hỏi):

| max_bytes | clinic (token lớn nhất / số chunk > 512) | bikeshare | release | budget | library |
|---|---|---|---|---|---|
| 2048 (production) | 534 / 1 | 528 / 2 | 477 / 0 | 488 / 0 | 485 / 0 |
| 1536 | 405 / 0 | 423 / 0 | 364 / 0 | 376 / 0 | 376 / 0 |
| 1024 | 296 / 0 | 278 / 0 | 255 / 0 | 258 / 0 | 275 / 0 |

Với 2048 byte, ngưỡng hòa vốn là 4 byte/token; tiếng Việt có dấu và PDF có bảng thường dưới mức đó. Vậy là app live hiện cũng không index được nhiều PDF và tài liệu tiếng Việt dày chữ. Đây là lỗi sản phẩm, không phải lỗi của benchmark. Nó nằm ngoài phạm vi nhiệm vụ này nên chưa sửa; hướng sửa đề xuất ở §12.

## 5. Kết quả chi tiết lần chạy chính thức (chunk 2048)

Bảng τ (hit@5 / false inclusion), dev và heldout:

| τ | dev hit | dev FI | heldout hit | heldout FI |
|---|---|---|---|---|
| 0,00–0,15 | 0,60 | 1,00 | 0,60 | 1,00 |
| 0,20 | 0,60 | 0,80 | 0,60 | 0,90 |
| 0,25 | 0,60 | 0,50 | 0,60 | 0,60 |
| 0,30 | 0,60 | 0,10 | 0,60 | 0,30 |
| 0,35 | 0,60 | 0,00 | 0,60 | 0,30 |
| 0,40 | 0,60 | 0,00 | 0,60 | 0,10 |
| 0,45 | 0,60 | 0,00 | 0,60 | 0,00 |
| 0,50 | 0,60 | 0,00 | 0,55 | 0,00 |
| **0,55 (chọn)** | **0,60** | **0,00** | **0,50** | **0,00** |
| 0,60 | 0,45 | 0,00 | 0,40 | 0,00 |
| 0,65 | 0,30 | 0,00 | 0,20 | 0,00 |
| 0,70 | 0,10 | 0,00 | 0,10 | 0,00 |
| 0,75–0,80 | 0,05 | 0,00 | 0,00 | 0,00 |
| 0,85–0,95 | 0,00 | 0,00 | 0,00 | 0,00 |

Từ 0,30 đến 0,55, dev hòa nhau ở 0,60 với FI dev ≤ 10%; luật "hòa thì lấy τ cao hơn" chọn 0,55, ngay mép của vùng bằng phẳng. Ở 0,55, heldout mất hai câu có điểm tài liệu đúng 0,491 (budget, vi) và 0,533 (library, en).

Theo ngôn ngữ, tại τ = 0,55:

| Nhóm | hit@5 | Wilson 95% | false inclusion |
|---|---|---|---|
| dev / vi | 6/10 | [0,313; 0,832] | 0/5 |
| dev / en | 6/10 | [0,313; 0,832] | 0/5 |
| heldout / vi | 5/10 | [0,237; 0,763] | 0/5 |
| heldout / en | 5/10 | [0,237; 0,763] | 0/5 |

Tổng: dev 12/20 = 0,60 [0,387; 0,781]; heldout 10/20 = 0,50 [0,299; 0,701]. False inclusion dev 0/10, heldout 0/10 [0; 0,278]. Riêng 3 tài liệu index được: heldout 10/12 [0,552; 0,953] tại τ = 0,55 và 12/12 tại τ ≤ 0,45.

Điểm cao nhất của câu lạc đề: dev 0,346, heldout 0,418.

## 6. Lần chạy chẩn đoán (chunk 1536, không phải kết quả chính thức)

Cả 5 tài liệu index được (`index_failures` rỗng). τ chọn trên dev = 0,45 (dev 20/20 ở mọi τ ≤ 0,45 và FI dev = 0 từ 0,40; hòa thì lấy 0,45).

| Nhóm tại τ = 0,45 | hit@5 | Wilson 95% | false inclusion |
|---|---|---|---|
| dev / vi | 10/10 | [0,722; 1,0] | 0/5 |
| dev / en | 10/10 | [0,722; 1,0] | 0/5 |
| heldout / vi | 10/10 | [0,722; 1,0] | 0/5 |
| heldout / en | 10/10 | [0,722; 1,0] | 0/5 |

Cả 40 câu có tài liệu đúng ở hạng 1. Biên rất mỏng: điểm thấp nhất của tài liệu đúng là 0,457, còn câu lạc đề cao nhất là 0,411. Tại τ = 0,40, FI heldout đã là 0,20 (không đạt), tại τ = 0,50 hit heldout vẫn là 1,0 nhưng hit dev là 0,85. Với n = 10 câu lạc đề mỗi split, một câu lạc đề vượt τ đã là 10%.

## 7. Thay đổi mã (benchmark, không đụng đường production)

`benchmarks/rag_passive_hit_at_k.py`:

- Một tài liệu index lỗi không còn làm dừng cả lần chạy. Lỗi được ghi vào `index_failures` (khóa tài liệu và mã lỗi, không có văn bản), câu hỏi về tài liệu đó tính là trượt, và generation của nó vẫn bị xóa trong `finally`. Nếu không tài liệu nào index được thì dừng với `no_document_indexed`.
- Báo cáo `--output` có thêm `breakdown` (theo split và ngôn ngữ, kèm Wilson 95%), `tau_table` (mọi ứng viên τ, cả hai split) và `raw` (id, split, ngôn ngữ, tài liệu mong đợi, `file_key` và điểm của từng hit, thời gian mỗi truy vấn). Không ghi văn bản câu hỏi hay đoạn trích. Trước đây docstring nói script ghi kết quả thô nhưng thực tế chỉ ghi tổng hợp.
- Hàm mới `wilson`, `breakdown`, `tau_table`, `raw_rows`. Luật chọn τ, gate và `score` không đổi.

Test hồi quy trong `benchmarks/tests/test_rag_passive_hit_at_k.py`: `test_wilson_interval_matches_known_values`, `test_breakdown_tau_table_and_raw_rows_carry_no_text`, `test_live_run_records_an_index_failure_and_still_deletes_its_vectors` (giả lập deployment, một tài liệu lỗi: lỗi được ghi, cả hai generation đều bị xóa, phạm vi tìm chỉ gồm tài liệu index được). Cả ba test thất bại trên script cũ và đạt trên script mới.

## 8. Kiểm thử phần mềm (tách khỏi phép đo)

```
PYTHONHASHSEED=0 uv run --no-sync python -m pytest -p no:cacheprovider --basetemp <tạm> \
  benchmarks/tests/test_rag_passive_hit_at_k.py benchmarks/tests/test_rag_hit5_manifest.py -q
```

Kết quả: 14 passed, 0 skipped. Ruff (`check --isolated --select E4,E7,E9,F` và `format --check`) sạch trên hai tệp Python đã đổi.

## 9. Dọn dẹp và bằng chứng

Đếm điểm Qdrant (đếm chính xác, khóa đọc trong tiến trình từ Vault; UUID owner khác được thay bằng 8 ký tự hash):

| Thời điểm | Collection `la_chunks_77a57160…_v1` tổng | owner benchmark | owner live (hash `1a1ecec3`) |
|---|---|---|---|
| Trước khi chạy | 3 | 0 | 3 |
| Sau lần chính thức | 3 | 0 | 3 |
| Sau lần chẩn đoán | 3 | 0 | 3 |

Chỉ có một collection trong Qdrant. Log lần chính thức và lần chẩn đoán mỗi lần có 5 dòng `ingestion_vector_generation_deleted` (mọi generation đã ghi đều bị xóa có kiểm tra đếm = 0) và không có dòng `benchmark_vector_delete_failed`. Thư mục trạng thái riêng (bản sao bản ghi namespace, artifact, journal), thư mục công cụ tạm và symlink `models` trong worktree đã bị xóa. Không tạo tệp chứa khóa nào.

Log có khoảng 900 dòng `file_policy_rejected code=retrieval_busy status=429` mỗi lần chạy. Chúng **không** phải lỗi thật: `StoragePolicyError` ghi log ngay trong constructor, và `HarnessRetrievalService.operation` tạo sẵn đối tượng lỗi `retrieval_busy` cho mỗi ứng viên dù không raise. Đây là nhiễu log trong đường production, nên dọn ở một thay đổi riêng.

## 10. Độ trễ

Thời gian mỗi lần gọi `retrieval.operation` (mã hóa truy vấn, tìm Qdrant, dựng lại chunk), 60 truy vấn mỗi lần chạy:

| Lần | trung vị | p95 | lớn nhất | nhỏ nhất |
|---|---|---|---|---|
| chính thức | 5,68 s | 5,79 s | 9,09 s (truy vấn đầu) | 5,58 s |
| chẩn đoán | 5,73 s | 6,19 s | 6,36 s | — |

Gần như toàn bộ thời gian là bước mã hóa truy vấn: `QwenEmbedding.encode` khởi một worker `uv run --script` mới và nạp Qwen 0.6B trên CPU cho **mỗi** truy vấn. Tìm Qdrant cộng dựng chunk chỉ mất khoảng 10 ms. Máy lúc đo có tải nền (stack Aevra live và các agent khác).

## 11. Giới hạn

- Tài liệu là văn bản tổng hợp do tác giả manifest viết (hư cấu), 5 tài liệu, n = 20 câu mỗi split và 10 câu lạc đề mỗi split. Khoảng Wilson rộng; một câu lạc đề vượt τ đã là 10%.
- Phạm vi tìm là cả 5 tài liệu (hoặc 3 tài liệu index được ở lần chính thức). Ở lần chính thức, false inclusion được đo trên một kho nhỏ hơn, nên có thể thấp hơn so với khi đủ 5 tài liệu.
- Benchmark đo với `top_k = 5` và không có giới hạn 4 s; truy hồi thụ động thật dùng `TOP_K = 4` dưới `asyncio.timeout(4)`.
- Lần chẩn đoán dùng cấu hình chunk khác production và heldout của nó không còn mù. Nó chỉ cho thấy tiềm năng sau khi sửa lỗi index, không thay cho một lần đo chính thức.

## 12. Việc cần làm trước khi bật truy hồi thụ động

1. Sửa lỗi index: chunk phải vừa 512 token, ví dụ cắt chunk theo token hoặc tách lại chunk quá dài ở worker, hoặc ít nhất giảm `max_bytes` và kiểm tra token trước khi mã hóa. Việc này đổi generation (chunk id), nên các tệp đã index sẽ được nhúng lại khi index lại. Cần test hồi quy với PDF tiếng Việt và PDF có bảng.
   - **Đã sửa (2026-12-10, ADR-209 §10.5):** index hạ cỡ chunk theo thang 2048 → 512 byte đến khi mọi đoạn qua bộ đếm token Qwen chính xác; tài liệu vừa 2048 byte giữ nguyên generation, chỉ tài liệu từng lỗi phải index lại.
2. Giảm độ trễ truy vấn xuống dưới 4 s (worker mã hóa thường trú hoặc nạp sẵn), hoặc đổi ngân sách `SEARCH_SECONDS` có đo đạc.
   - **Đã sửa (2026-12-10, ADR-209 §10.6):** câu hỏi được mã hóa bằng một worker Qwen thường trú (nạp model một lần, pre-warm khi ứng dụng khởi động, tự tắt sau 30 phút rảnh). Đo với model thật trên 80 câu hỏi vi/en: bước mã hóa ấm p50 89,9 ms, p95 98,0 ms (trước đây khoảng 5,7 s cho cả `retrieval.operation`); khởi động lạnh khoảng 2,4 s (9,2 s khi page cache còn lạnh); worker chiếm khoảng 1,35 GiB RAM khi ấm. Vector trùng từng bit với đường cũ. Chưa đo lại `retrieval.operation` đầy đủ trên Qdrant.
3. Hiệu chỉnh lại τ trên đường production đã sửa với một bộ câu hỏi mù mới, vì heldout của manifest này đã bị lộ sau hai lần chạy. Nên cân nhắc luật chọn τ ít sát mép hơn (ví dụ τ thấp nhất có FI dev = 0, hoặc điểm giữa vùng bằng phẳng) và đăng ký luật đó trước.
   - **Đã đo (2026-12-11, ADR-209 §13.8–§13.9, `docs/RAG_PASSIVE_HIT5_V2_RESULT.md`):** bộ mù v2 và luật `plateau-median-v2` chọn τ = 0,78 trên dev; hit@5 heldout 0/40, gate **không đạt**. Câu lạc đề cùng miền có điểm ngang hoặc cao hơn câu đúng; `PASSIVE_MIN_SCORE` vẫn giữ 0,5.
4. Sau đó chủ sở hữu mới quyết định bật `ASSISTANT_RAG_PASSIVE`.
