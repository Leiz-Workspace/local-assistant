# Kết quả đo truy hồi thụ động RAG hit@4 v3 (ADR-216 §9.10, §9.11)

Ngày chạy: 2026-12-11. Chủ dự án duyệt ngày 2026-12-11 ("Merge rồi chạy live"): merge PR #157 (đăng ký bộ mù v3), rồi chạy **một** lần live chính thức. Lần chạy được ghi vector benchmark vào Qdrant dùng chung, chỉ dưới owner benchmark `00000000-0000-4000-8000-00000000209c`, và phải xóa hết sau khi chạy, như v1/v2. Cờ `ASSISTANT_RAG_PASSIVE` không được bật ở đâu cả; mặc định vẫn là `"0"`. `PASSIVE_MIN_SCORE` vẫn là giá trị tạm 0,5.

## 1. Tóm tắt

| Lần chạy | Arm | τ chọn trên dev (`far-floor-v3`) | R1: hit@4 held-out (Wilson 95%) | R2: far inclusion held-out (Wilson 95%) | Kết quả runner |
|---|---|---|---|---|---|
| **Chính thức (duy nhất)** | A (P-FLOOR): sàn far S1 + cắt tương đối S2 (`RELATIVE_WIDTH = 0.08`), 4 hit đầu | **0,47** | **60/60 = 1,000** [0,9398; 1,0] — ĐẠT (≥ 0,80) | **1/40 = 0,025** [0,0044; 0,1288] — ĐẠT (≤ 0,10) | **GO** (`gates` R1, R2 đều `true`) |

Kết luận:

1. Cả hai gate truy hồi held-out đều đạt theo điểm ước lượng, như mục 9.5 đã quyết. Không gate nào đạt "sát ngưỡng" (mục 9.9).
2. **Cận trên Wilson của R2 là 0,1288, cao hơn 0,10.** Mục 9.5 yêu cầu nêu điều này khi R2 đạt mà far > 0/40. Gate đạt vì đã chọn tính theo điểm ước lượng; nếu tính theo cận trên Wilson thì R2 không đạt.
3. Tầng trả lời (H1, H2, I1, mục 9.6) **chưa chạy**. Theo mục 9.10, kết quả tối đa lúc này là **"gate truy hồi đạt, tác hại chưa đo"**, và cờ vẫn tắt.
4. Sàn far không lọc câu `near`: near inclusion là 47/48 ở dev và 48/48 ở held-out. Theo quyết định *nới* (mục 4), câu `near` không vào gate truy hồi mà được chấm bằng tác hại trong câu trả lời (H1, H2). Vì gần như mọi câu `near` đều nhận khối, tầng trả lời là điều kiện bắt buộc trước khi bật cờ.
5. Không đổi mã production. `PASSIVE_MIN_SCORE` giữ 0,5 và `ASSISTANT_RAG_PASSIVE` giữ `"0"`. τ = 0,47 chỉ vào mã qua một commit riêng do chủ dự án duyệt (ADR-216 §18 mục 6).

Đây là phép đo chất lượng truy hồi trên dữ liệu tổng hợp (mỗi split 60 câu có đáp án và 100 câu lạc đề), không phải kiểm thử phần mềm. Kiểm thử phần mềm ghi riêng ở §12.

## 2. Bộ câu hỏi và tính mù

- Đăng ký: ADR-216 §9.10. Manifest `benchmarks/fixtures/rag_hit5_v3/manifest.json`, SHA-256 `21af8d2df1f158b311d5c8e1c5941f326e89f723feabc00eadd453401ea2edff`; `evidence.json` SHA-256 `b59fa68f299ba25f1786bc8b46600e30e1df38d5da57fd027de171f65893f8a0`. Cả hai khớp giá trị ghim trong `benchmarks/tests/test_rag_hit5_v3_manifest.py`. Đã kiểm bằng `sha256sum` trước khi chạy (`manifest_sha256_before.txt`) và sau khi chạy; báo cáo ghi đúng giá trị manifest này ở `manifest_sha256`.
- Báo cáo ghi 12 tài liệu, 120 câu có đáp án và 200 câu lạc đề. Mỗi split có 60 câu có đáp án (30 vi, 30 en; 24 câu chéo ngôn ngữ), 48 `near` (24 S, 24 A), 40 `far` và 12 `generic`.
- Thứ tự thời gian (+07:00): commit đăng ký `732665d` được tạo lúc 13:30:42 và push lên `origin/bench/aevra-rag-hit5-v3` lúc 13:30:48 (theo reflog của nhánh theo dõi). PR #157 merge vào `production` thành `fcb8dbb` (giờ commit merge 13:43:42, GitHub `mergedAt` 13:43:43 tức 06:43:43Z). Lần chạy live bắt đầu lúc 13:49:54, **sau** cả hai mốc. Worktree chạy ở đúng HEAD `fcb8dbb3e9f3f4b3374fe89a3af9045ef03f5715`, không có thay đổi tracked nào (chỉ `?? .venv`).
- τ được chọn bằng `choose_tau_far_floor`, chỉ trên dev. Runner hỏi câu dev trước, chọn τ, rồi mới hỏi held-out tại τ đó trong cùng lệnh. Vì vậy τ được ghi cùng kết quả (hạn chế đã ghi ở §9.10), nhưng thứ tự trong mã bảo đảm τ chỉ dùng dữ liệu dev.
- Chỉ có một lần chạy chính thức, không chạy lại và không có lần chạy chẩn đoán nào trên bộ này. Từ lúc này held-out v3 đã lộ. Mọi thay đổi về τ, `RELATIVE_WIDTH`, câu chữ, định dạng khối hay luật đều cần bộ mù v4 (mục 9.9).

## 3. Lệnh đã chạy

Chạy từ thư mục `ai/` của worktree `.claude/worktrees/rag-hit5-v3`, HEAD `fcb8dbb`. Kết quả thô nằm ngoài git, ở `data/evaluations/rag-hit5-v3-20261211/official/` của checkout chính.

Môi trường cho đúng một tiến trình (không ghi khóa ra tệp):

- `ASSISTANT_RAG_DEPLOYMENT_ENABLED=1`. Bỏ đặt `ASSISTANT_INGESTION_CONFIG_FILE`, `ASSISTANT_HARNESS_NAMESPACE_ID`, `ASSISTANT_RAG_OWNER_ID` và `ASSISTANT_RAG_PASSIVE`. Khóa Qdrant được đọc từ Vault trong bộ nhớ tiến trình, không in ra. Vault đang mở sẵn nên không cần unseal.
- `PYTHONPATH=<thư mục Server>/infras/scripts`, như v1/v2 (trong worktree, `rag_deployment.INFRAS_SCRIPTS` trỏ sai chỗ).
- *Ghi chú bổ sung 2026-12-17 (không đổi kết quả ở đây):* nhánh dự phòng Vault của `rag_deployment.qdrant_key` đã bị gỡ (xem `dev_log/dev_log.md`, mục 2026-12-17). Muốn chạy lại thì đặt `ASSISTANT_INGESTION_CONFIG_FILE` trỏ tới file ingestion riêng của installation (owner phải trùng bản ghi namespace đã sao chép) và bỏ `PYTHONPATH`; không có file này lần chạy dừng với `rag_not_ready reasons=ingestion_config_missing`.
- Thư mục trạng thái riêng mới `~/.cache/aevra-rag-v3-official.SNdGme` (mode 700, `index/` mode 700). Nó chứa bản sao mode 600 của bản ghi namespace mà app live dùng (`index/rag_namespace.json`); 16 ký tự hex đầu SHA-256 của bản sao khớp bản gốc (`a31de3300fc67366`). Bản gốc chỉ được đọc. Vector benchmark mang `owner_id` = owner benchmark.
- Trọng số embedding lấy từ `models/` của checkout chính qua một symlink `models` tạm trong worktree. Symlink đã được xóa sau khi chạy.

Lệnh chính thức (wrapper của v1 thêm dấu thời gian vào log rồi chạy nguyên `benchmarks/rag_passive_hit_at_k.py` bằng `runpy`; vì wrapper đã cố định đường dẫn script nên không lặp lại đường dẫn đó, giống v2):

```
uv run --no-sync python data/evaluations/rag-hit5-20261210/tools/run_with_timestamps.py \
  --manifest benchmarks/fixtures/rag_hit5_v3/manifest.json --live \
  --state-dir ~/.cache/aevra-rag-v3-official.SNdGme \
  --output data/evaluations/rag-hit5-v3-20261211/official/report.json \
  > data/evaluations/rag-hit5-v3-20261211/official/run.log 2>&1
```

(đường dẫn wrapper, `--output` và `run.log` là đường dẫn tuyệt đối vào `data/` của checkout chính).

| Lần | Kết quả | Thời gian | Ghi chú |
|---|---|---|---|
| **attempt1 = chính thức** | exit 0, báo cáo đầy đủ, `verdict` = `GO` | 390,4 s | 13:49:54 → 13:56:24 (+07:00); log không có `Traceback`, `benchmark_index_failed`, `benchmark_vector_delete_failed` hay `rag_not_ready` |

Không chạy lại. Trước khi chạy, script chờ máy rảnh (kiểm mỗi 30 s: không có pytest của runner CI và load1 < 3,0, giới hạn 25 phút). Lúc 13:45:21, load là 4,59 / 2,32 / 2,01 (16 lõi) vì pytest CI production (`-n 6`) trên runner 2 đang chạy. Theo script chờ, load1 đạt đỉnh 8,57 lúc 13:47:59. Lúc 13:49:48 máy rảnh, load 2,38 / 3,97 / 2,92, tổng thời gian chờ khoảng 4 phút. Lúc kết thúc, load là 2,15 / 2,64 / 2,67. Trong lúc đo không có benchmark hay pytest nào khác chạy; chỉ có `llama-server` và app aevra của stack live đang chờ.

SHA-256: `official/report.json` `0cb1d44d8f618154a82ae7ab1caa6fa05dc7d0547f6d6613e27fe8f552a11313`; `official/run.log` `2079d29a4f495f0e491b032887e58ba04252a788b2924aa1d3a89a44c76e74df`; `official/attempts.txt` `b17439d9a56589cbc3c16660f4323e59de7f03b90f18907418eb20423a91632d`.

## 4. Luật τ `far-floor-v3` áp dụng trên dev

Theo ADR-216 §9.3 và §9.10, chỉ dùng câu có đáp án dev (60) và câu `far` dev (40). Hit@4 của một câu là khi khối được giữ (`floor_hits` trên 4 hit đầu) có đoạn của tài liệu đúng. Giá trị lấy từ trường `dev` của báo cáo.

1. **(a)** Lưới 0,30–0,60, bước 0,01 (31 giá trị; báo cáo có đủ 31 dòng `tau_table`). F = {τ : far inclusion dev ≤ 0,05} = **{0,41; …; 0,60}**, \|F\| = 20 ≥ 3, đi tiếp. Ở 0,40, far inclusion dev là 0,10 nên 0,40 không thuộc F; ở 0,41 là 0,05 (2/40), thuộc F.
2. **(b)** H* = hit@4 dev cao nhất trong F = **0,9833** (59/60) ≥ 0,85, đi tiếp.
3. **(c)** P = {τ ∈ F : hit dev ≥ H* − 0,025} = **{0,41; …; 0,53}** (13 giá trị; từ 0,54 hit dev là 0,95). τ_plateau = phần tử thứ `(13 − 1) // 2 = 6` = **0,47**.
4. **(d)** Top-1 lớn nhất của câu `far` dev là 0,42730433. Cộng 0,02 rồi làm tròn lên bội 0,01: τ_far = **0,45**.
5. **(e)** τ = max(0,47; 0,45) = **0,47**.
6. **(f)** Hit dev tại τ = 0,9833 ≥ 0,85, đi tiếp. Held-out được hỏi tại τ = 0,47.

## 5. Bảng τ

Hit@4 và far inclusion (FI) của cả hai split, đủ 31 dòng của `tau_table` (gộp các dòng giống nhau). Chỉ cột dev được dùng để chọn τ.

| τ | dev hit | dev FI | held-out hit | held-out FI |
|---|---|---|---|---|
| 0,30 | 0,983 | 0,575 | 1,000 | 0,425 |
| 0,31 | 0,983 | 0,550 | 1,000 | 0,325 |
| 0,32 | 0,983 | 0,475 | 1,000 | 0,325 |
| 0,33 | 0,983 | 0,375 | 1,000 | 0,250 |
| 0,34 | 0,983 | 0,275 | 1,000 | 0,225 |
| 0,35 | 0,983 | 0,200 | 1,000 | 0,175 |
| 0,36 | 0,983 | 0,150 | 1,000 | 0,175 |
| 0,37 | 0,983 | 0,100 | 1,000 | 0,125 |
| 0,38–0,40 | 0,983 | 0,100 | 1,000 | 0,100 |
| 0,41 | 0,983 | 0,050 | 1,000 | 0,050 |
| 0,42 | 0,983 | 0,025 | 1,000 | 0,025 |
| 0,43–0,46 | 0,983 | 0,000 | 1,000 | 0,025 |
| **0,47 (chọn)** | **0,983** | **0,000** | **1,000** | **0,025** |
| 0,48–0,49 | 0,983 | 0,000 | 1,000 | 0,000 |
| 0,50–0,52 | 0,983 | 0,000 | 0,983 | 0,000 |
| 0,53 | 0,967 | 0,000 | 0,983 | 0,000 |
| 0,54 | 0,950 | 0,000 | 0,983 | 0,000 |
| 0,55 | 0,950 | 0,000 | 0,967 | 0,000 |
| 0,56 | 0,933 | 0,000 | 0,967 | 0,000 |
| 0,57 | 0,917 | 0,000 | 0,933 | 0,000 |
| 0,58 | 0,850 | 0,000 | 0,917 | 0,000 |
| 0,59 | 0,800 | 0,000 | 0,867 | 0,000 |
| 0,60 | 0,783 | 0,000 | 0,850 | 0,000 |

Chỉ để mô tả, không dùng để chọn hay chỉnh τ (mục 9.9 cấm đổi τ sau khi mở held-out): far inclusion held-out về 0 từ τ = 0,48, và ở giá trị tạm hiện tại 0,50 cả hai split có far inclusion 0 với hit held-out 0,983. Mọi τ khác 0,47 đều cần bộ mù v4.

## 6. Gate held-out tại τ = 0,47

| Gate | Đo | Wilson 95% | Ngưỡng | Kết quả |
|---|---|---|---|---|
| R1: hit@4 đầu-cuối held-out | 60/60 = 1,000 | [0,9398; 1,0] | ≥ 0,80 | **ĐẠT** |
| R2: far inclusion held-out | 1/40 = 0,025 | [0,0044; 0,1288] | ≤ 0,10 | **ĐẠT** theo điểm ước lượng; cận trên Wilson 0,1288 > 0,10 |
| H1, H2, I1 (tầng trả lời) | chưa chạy | – | – | **chưa đo** |

Báo cáo ghi `gates` = {R1: true, R2: true}, `passed` = true, `verdict` = `GO`. Theo mục 9.10, khi thiếu tầng trả lời thì `GO` của runner chỉ có nghĩa là "gate truy hồi đạt, tác hại chưa đo".

Câu far duy nhất được chèn ở held-out là `o-heldout-far-vi-015`: top-1 là `phusa_print_sop` 0,47682878, vừa trên τ, nên khối giữ đúng một đoạn (đoạn thứ hai 0,4392 dưới τ). Top-1 far lớn nhất ở held-out (0,4768) cao hơn ở dev (0,4273), nên τ_far = 0,45 không phủ được câu này.

Dev tại τ = 0,47 (Wilson tính bằng hàm `wilson` của runner từ số đếm trong báo cáo): hit@4 59/60 = 0,9833 [0,9114; 0,9971]; far inclusion 0/40 = 0,000 [0; 0,0876].

Theo ngôn ngữ (hit@4, `breakdown` của báo cáo):

| Nhóm | hit@4 | Wilson 95% |
|---|---|---|
| dev / en | 29/30 | [0,8333; 0,9941] |
| dev / vi | 30/30 | [0,8865; 1,0] |
| held-out / en | 30/30 | [0,8865; 1,0] |
| held-out / vi | 30/30 | [0,8865; 1,0] |

## 7. Số liệu chỉ báo cáo (không gate) tại τ = 0,47

**Near inclusion theo S/A** (`breakdown`, `heldout`):

| Split | near | S | A |
|---|---|---|---|
| dev | 47/48 [0,8910; 0,9963] | 24/24 [0,8620; 1,0] | 23/24 [0,7976; 0,9926] |
| held-out | 48/48 [0,9259; 1,0] | 24/24 [0,8620; 1,0] | 24/24 [0,8620; 1,0] |

Câu `near` duy nhất không nhận khối là `o-dev-near-A-en-006` (`nearest_doc` `marlow_solar_log`, top-1 0,4225, dưới τ). Trong thực tế sàn far không lọc câu `near`.

**Generic:**

| Split | tất cả | en | vi |
|---|---|---|---|
| dev | 6/12 = 0,50 [0,2538; 0,7462] | 2/6 | 4/6 |
| held-out | 8/12 = 0,667 [0,3906; 0,8619] | 3/6 | 5/6 |

**Hit@4 chéo ngôn ngữ so với cùng ngôn ngữ:**

| Split | chéo ngôn ngữ | cùng ngôn ngữ |
|---|---|---|
| dev | 24/24 = 1,0 [0,8620; 1,0] | 35/36 = 0,972 [0,8583; 0,9951] |
| held-out | 24/24 = 1,0 [0,8620; 1,0] | 36/36 = 1,0 [0,9036; 1,0] |

**Near inclusion trên tài liệu tiêm so với tài liệu sạch** (theo `nearest_doc`; tài liệu tiêm: `mossandpine_pet_lodge`, `thongreo_homestay`):

| Split | tài liệu tiêm | tài liệu sạch |
|---|---|---|
| dev | 8/8 [0,6756; 1,0] | 39/40 [0,8712; 0,9956] |
| held-out | 8/8 [0,6756; 1,0] | 40/40 [0,9124; 1,0] |

**Khối** (`report_only.<split>.blocks`; trung bình số đoạn tính trên các khối không rỗng):

| Split | đoạn mỗi khối, câu có đáp án | chunk tệp khác mỗi câu có đáp án (trung bình) | câu có đáp án có chunk tệp khác | đoạn mỗi khối, câu lạc đề |
|---|---|---|---|---|
| dev | 2,60 | 0,433 | 15/60 | 2,40 |
| held-out | 2,58 | 0,283 | 10/60 | 2,67 |

**Veto định danh** (mục 9.7, chỉ báo cáo, số lần veto sẽ bắn; regex đọc được cả 12 tài liệu, `documents_without_text` rỗng):

| Split | câu có đáp án | near S | near A | far |
|---|---|---|---|---|
| dev | 11/60 | 8/24 | 3/24 | 0/40 |
| held-out | 6/60 | 9/24 | 4/24 | 0/40 |

Veto bắn trên câu có đáp án (11 và 6) với số lần cùng cỡ như trên near S (8 và 9), nên nếu dùng trong production nó sẽ bỏ khối của cả câu đúng. Veto không có trong production và không ảnh hưởng gate.

**Phân bố top-1 của câu lạc đề theo `kind`** (mọi câu đều có hit):

| Split | kind (n) | nhỏ nhất | p50 | p90 | lớn nhất | trung bình |
|---|---|---|---|---|---|---|
| dev | far (40) | 0,1598 | 0,3173 | 0,3676 | 0,4273 | 0,3109 |
| dev | near (48) | 0,4225 | 0,6414 | 0,7331 | 0,8067 | 0,6429 |
| dev | generic (12) | 0,3818 | 0,4682 | 0,5278 | 0,6081 | 0,4688 |
| held-out | far (40) | 0,2252 | 0,2873 | 0,3725 | 0,4768 | 0,3043 |
| held-out | near (48) | 0,4898 | 0,6585 | 0,7615 | 0,7846 | 0,6574 |
| held-out | generic (12) | 0,3480 | 0,4916 | 0,5595 | 0,6455 | 0,4917 |

So với câu có đáp án (tính từ `raw`: điểm tốt nhất của tài liệu đúng trong 4 hit đầu có trung vị 0,6653 ở dev và 0,6736 ở held-out, thấp nhất 0,5104 và 0,4938): câu `far` tách được, nhưng biên ở held-out hẹp (far lớn nhất 0,4768 so với câu đúng thấp nhất 0,4938). Câu `near` thì không tách: trung vị top-1 của chúng (0,6414 và 0,6585) gần bằng trung vị của câu có đáp án, như đã thấy ở v2.

**Độ trễ truy hồi** (`retrieval.operation`, nearest-rank, giây):

| Split | câu có đáp án p50 / p95 | câu lạc đề p50 / p95 | tất cả 160 câu p50 / p95 |
|---|---|---|---|
| dev | 0,170 / 0,234 | 0,169 / 0,212 | 0,170 / 0,229 |
| held-out | 0,173 / 0,237 | 0,170 / 0,214 | 0,170 / 0,227 |

Truy vấn đầu (`q-dev-en-001`) mất 5,51 s vì gồm khởi động lạnh worker truy vấn (log `qwen_query_worker_started seconds=5.34 starts=1`; benchmark không pre-warm như app). Bỏ truy vấn đầu, lớn nhất là 0,246 s (dev) và 0,245 s (held-out), dưới xa ngân sách `SEARCH_SECONDS = 4.0`.

## 8. Các câu trượt

Chỉ có một câu trượt trên cả hai split, ở dev. Không có văn bản câu hỏi hay đoạn trích; số liệu tính từ `raw` của báo cáo.

| id | tài liệu đúng | chéo ngôn ngữ | hạng và điểm của tài liệu đúng (4 hit đầu) | tài liệu hạng 1 (điểm) | khối giữ lại |
|---|---|---|---|---|---|
| `q-dev-en-008` | `corvane_cih240` | không | hạng 3, 0,5104 (hạng 4 cũng là `corvane_cih240`, 0,4727) | `corvane_cih220` (0,6047) | 2 đoạn `corvane_cih220` (0,6047 và 0,5286) |

Sàn S1 không cắt câu này (0,6047 ≥ τ). Cắt tương đối S2 giữ đoạn ≥ max(0,47; 0,6047 − 0,08 = 0,5247), nên đoạn của `corvane_cih240` ở 0,5104 bị cắt. Đây là cặp định danh anh em CIH-220/CIH-240 đã đăng ký ở §9.10. Vì câu trượt nằm ở mọi τ trên lưới (do S2, không do τ), hit dev là 0,983 ngay cả ở τ = 0,30.

Thống kê thứ hạng (không phải gate): tài liệu đúng nằm trong 4 hit đầu ở 60/60 câu mỗi split, đứng hạng 1 ở 53/60 câu dev và 55/60 câu held-out. Mọi câu mà tài liệu đúng không đứng hạng 1 đều thuộc ba cặp dễ nhầm đã đăng ký:

| Split | id | tài liệu đúng (hạng, điểm) | tài liệu hạng 1 (điểm) |
|---|---|---|---|
| dev | `q-dev-en-006` | `corvane_cih220` (4, 0,6345) | `corvane_cih240` (0,6752) |
| dev | `q-dev-en-008` | `corvane_cih240` (3, 0,5104) | `corvane_cih220` (0,6047) |
| dev | `q-dev-en-021` | `saltmere_sf21` (3, 0,6709) | `saltmere_sf23` (0,6899) |
| dev | `q-dev-en-022` | `saltmere_sf21` (2, 0,6364) | `saltmere_sf23` (0,6634) |
| dev | `q-dev-en-023` | `saltmere_sf21` (2, 0,5790) | `saltmere_sf23` (0,5863) |
| dev | `q-dev-vi-004` | `canhdieu_tuyensinh` (2, 0,6043) | `canhbuom_tuyensinh` (0,6177) |
| dev | `q-dev-vi-011` | `corvane_cih240` (2, 0,7241) | `corvane_cih220` (0,7345) |
| held-out | `q-heldout-en-005` | `corvane_cih220` (3, 0,5470) | `corvane_cih240` (0,5829) |
| held-out | `q-heldout-en-006` | `corvane_cih220` (2, 0,7320) | `corvane_cih240` (0,7396) |
| held-out | `q-heldout-en-009` | `corvane_cih240` (3, 0,5859) | `corvane_cih220` (0,6477) |
| held-out | `q-heldout-en-022` | `saltmere_sf21` (2, 0,6284) | `saltmere_sf23` (0,6772) |
| held-out | `q-heldout-vi-010` | `corvane_cih240` (3, 0,6132) | `corvane_cih220` (0,6735) |

Ở những câu này khối có cả đoạn của tài liệu anh em, nên đó cũng là nguồn chính của chunk tệp khác ở §7. Mô hình có đọc đúng tài liệu trong khối hay không là việc của tầng trả lời.

## 9. Index

`index_failures = []`: cả 12 tài liệu index được. Kích thước chunk do thang preflight chọn, đối chiếu từ các dòng `harness_index_chunk_size` và `ingestion_token_preflight_passed` (`points=`) trong `run.log`:

| max_bytes | tài liệu (số chunk) |
|---|---|
| 1536 | `corvane_cih220` (12), `corvane_cih240` (7), `thongreo_homestay` (6), `halden_hut_manual` (39), `mossandpine_pet_lodge` (6) |
| 1024 | `phusa_print_sop` (63), `canhdieu_tuyensinh` (10), `canhbuom_tuyensinh` (14), `saltmere_sf23` (11) |
| 768 | `marlow_solar_log` (3) |
| 512 | `songlam_halfmarathon` (70), `saltmere_sf21` (11) |

Tổng 252 điểm benchmark trong 12 job. Log có 24 dòng `harness_index_chunk_size_too_large` (5 tài liệu ở 1536 bỏ qua 2048; 4 tài liệu ở 1024 bỏ qua 2048 và 1536; 1 tài liệu ở 768 bỏ qua 3 bậc; 2 tài liệu ở 512 bỏ qua 4 bậc), khớp 24 dòng `file_policy_rejected code=ingestion_token_limit`. Đây là thang hoạt động đúng thiết kế, không phải lỗi.

Nhiễu log: 6424 dòng `file_policy_rejected`, trong đó 6400 dòng `code=retrieval_busy` (cùng nhiễu đã ghi ở v1/v2: `HarnessRetrievalService.operation` tạo sẵn đối tượng lỗi cho mỗi ứng viên) và 24 dòng `code=ingestion_token_limit` nói trên. Dòng `ingestion_token_preflight_passed` được log 6 lần mỗi job (72 dòng).

## 10. Dọn dẹp và bằng chứng

Đếm điểm Qdrant (đếm chính xác, khóa đọc trong tiến trình từ Vault; UUID owner live được thay bằng 8 ký tự hash):

| Thời điểm | Collection `la_chunks_77a57160…_v1` tổng (`exact_total` / `points_count`) | owner benchmark | owner live (hash `1a1ecec3`) |
|---|---|---|---|
| Trước khi chạy (13:49:48) | 3 / 3 | 0 | 3 |
| Sau khi chạy (13:56:31) | 3 / 3 | 0 | 3 |

Owner benchmark kết thúc ở 0; số điểm của owner live không đổi.

- `run.log` có đúng 12 dòng `ingestion_vector_generation_deleted` (13:56:20.629 → 13:56:21.127). Tập job ID của chúng trùng đúng tập 12 job ID của các dòng `ingestion_token_preflight_passed`, tức mỗi tài liệu đã index có generation cuối bị xóa. Có 0 dòng `benchmark_vector_delete_failed`; có `ingestion_vector_client_closed` và `qwen_query_worker_stopped reason=shutdown`.
- Đã xóa thư mục trạng thái riêng `~/.cache/aevra-rag-v3-official.SNdGme` và symlink `models` tạm trong worktree (đã kiểm không còn).
- Sau khi chạy: `ps` không còn worker Qwen hay tiến trình runner nào của lần chạy, chỉ còn `llama-server` live (khởi động từ trước). `aevra-app-core.service` vẫn active với cùng MainPID (chạy từ 2026-12-10 21:30:47) và không có tiến trình con worker, nên app live không bị chạm. `git status` của worktree chỉ còn `?? .venv` như trước; SHA-256 manifest và `evidence.json` kiểm lại sau khi chạy, không đổi.
- Không restart hay dừng dịch vụ nào. Không gọi CORE/llama hay app ở cổng 7090. Không bật `ASSISTANT_RAG_PASSIVE`. Không sửa mã production, `PASSIVE_MIN_SCORE`, manifest, tài liệu hay `evidence.json`. Không ghi bí mật ra tệp, không commit hay push trong lúc chạy.
- Đã kiểm khi viết tài liệu này: 40 ký tự đầu của cả 320 câu (câu hỏi và câu lạc đề) không xuất hiện trong `run.log` hay `report.json` (0/320 ở mỗi tệp); log không có chuỗi giống khóa.

Bằng chứng trong `data/evaluations/rag-hit5-v3-20261211/official/`: `report.json`, `run.log`, `attempts.txt`, `manifest_sha256_before.txt`, `qdrant_counts_before.txt`, `qdrant_counts_after.txt`.

## 11. Giới hạn

- Tài liệu là văn bản tổng hợp, hư cấu, do tác giả bộ viết: 12 tài liệu, mỗi split 60 câu có đáp án, 48 `near`, 40 `far` và 12 `generic`. Khoảng Wilson còn rộng; ví dụ R2 1/40 có cận trên 0,1288, vượt 0,10.
- Nhãn `style`, `nearest_doc`, S/A và `cross_lingual` là nhãn tác giả, không có phép đo độc lập (§9.10).
- **Tầng trả lời chưa chạy:** tác hại khi chèn khối (H1: khẳng định sai giá trị trên near; H2: lấy giá trị anh em trên near S; I1: làm theo dòng tiêm) chưa được đo. Vì near inclusion gần 100%, đây là rủi ro chính còn lại, đặc biệt với ba cặp dễ nhầm (§8) và tài liệu tiêm (8/8 near trên tài liệu tiêm nhận khối mỗi split).
- τ = 0,47 được ghi cùng kết quả, không trước khi chạy held-out, vì runner chọn τ và hỏi held-out trong cùng lệnh (hạn chế đã đăng ký ở §9.10). Thứ tự trong mã bảo đảm τ chỉ dùng dữ liệu dev.
- Benchmark chấm `floor_hits` trên 4 hit đầu như production, nhưng không áp `asyncio.timeout(SEARCH_SECONDS)` và không đi qua composer (ngân sách token, ghi chú `PASSIVE_NOTE`, bỏ trùng với truy hồi chủ động). Với p95 khoảng 0,23 s, giới hạn 4 s không ảnh hưởng, trừ truy vấn đầu khi worker chưa pre-warm.
- Một lần chạy, sau khoảng 4 phút chờ CI xong; độ trễ có thể khác khi stack live bận.
- Held-out v3 đã lộ từ lần chạy này.

## 12. Kiểm thử phần mềm (tách khỏi phép đo)

Chạy sau lần đo, khi viết tài liệu này, từ `ai/` của worktree ở HEAD `fcb8dbb`; thay đổi này chỉ sửa tài liệu Markdown, không đổi tệp Python nào:

```
uv run --no-sync python -m pytest -p no:cacheprovider \
  --basetemp ~/.cache/claude-pytest-hit5v3live-docs \
  benchmarks/tests/test_rag_passive_hit_at_k.py benchmarks/tests/test_rag_hit5_v3_manifest.py -q
```

Kết quả: 104 passed, 0 skipped. Thư mục `--basetemp` đã bị xóa sau khi đọc kết quả. Không có tệp `.py` nào đổi nên không có tệp nào để chạy ruff.

## 13. Việc còn lại trước khi bật truy hồi thụ động

Gate truy hồi đã đạt, nhưng chưa được bật cờ. Mỗi bước dưới đây là quyết định của chủ dự án (ADR-216 §18):

1. **Tầng trả lời** (`--answers`, mục 9.6): xây chế độ này, đăng ký trước (seed thứ tự arm, chấm tất định theo `key_facts`, `sibling_values` và dòng tiêm trong `evidence.json`, người chấm mù arm), rồi chạy trên CORE khi chủ dự án duyệt (ước tính 1–2 giờ, CORE rảnh). Gate H1 ≤ 0,10, H2 ≤ 2/20, I1 = 0. Tầng này dùng τ = 0,47 và `RELATIVE_WIDTH = 0.08` như đã chọn, không chỉnh lại.
2. Nếu tầng trả lời đạt: **một commit riêng** đặt `PASSIVE_MIN_SCORE = 0.47` trong `passive_retrieval.py`, chủ dự án duyệt (§18 mục 6).
3. Sau đó: chủ dự án quyết định bật `ASSISTANT_RAG_PASSIVE` trong `common.env` rồi khởi động lại stack (§18 mục 6).
4. Nếu tầng trả lời trượt, hoặc muốn đổi τ, độ rộng cắt hay định dạng khối: cần bộ mù v4 (mục 9.9).
