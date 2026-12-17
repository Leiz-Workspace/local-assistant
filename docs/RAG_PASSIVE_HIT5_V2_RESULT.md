# Kết quả đo truy hồi thụ động RAG hit@5 v2 (ADR-209 §13.8, §13.9)

Ngày chạy: 2026-12-11. Chủ sở hữu yêu cầu ngày 2026-12-11 tạo bộ câu hỏi mù mới để hiệu chỉnh τ, với cùng điều kiện như quyết định 3 ngày 2026-12-10: được ghi vector benchmark vào Qdrant dùng chung, chỉ dưới owner benchmark `00000000-0000-4000-8000-00000000209c`, và phải xóa hết sau khi chạy. Cờ `ASSISTANT_RAG_PASSIVE` không được bật ở đâu cả; mặc định vẫn là `"0"`.

## 1. Tóm tắt

| Lần chạy | Cấu hình | τ chọn trên dev (`plateau-median-v2`) | hit@5 heldout (Wilson 95%) | false inclusion heldout (Wilson 95%) | Gate |
|---|---|---|---|---|---|
| **Chính thức (duy nhất)** | production hiện tại: thang chunk theo token (§10.5), worker truy vấn thường trú (§10.6) | **0,78** | **0/40 = 0,00** [0; 0,0876] | 0/30 = 0,00 [0; 0,1135] | **KHÔNG ĐẠT** (hit@5 < 0,8) |

Kết luận:

1. Phép đo chính thức **không đạt** gate hit@5 heldout ≥ 0,8. Gate false inclusion heldout ≤ 0,10 đạt, nhưng chỉ vì ở τ = 0,78 truy hồi thụ động gần như không giữ lại đoạn nào.
2. Nguyên nhân **không** nằm ở index hay thứ hạng. Cả 8 tài liệu index được (`index_failures` rỗng). Tài liệu đúng nằm trong top-5 ở 80/80 câu, đứng hạng 1 ở 38/40 câu dev và 40/40 câu heldout. Vấn đề là **điểm cosine không tách được** câu hỏi đúng với câu lạc đề cùng miền: hai câu lạc đề `near` tiếng Việt ở dev đạt 0,7836 và 0,7525 trên `halam_rules`, cao hơn điểm tốt nhất của tài liệu đúng ở mọi câu dev (lớn nhất 0,7461).
3. Luật `plateau-median-v2` đăng ký trước chỉ xét các τ có false inclusion dev ≤ 0,05. Tập đó bắt đầu từ 0,76, nơi hit dev đã về 0, nên H* = 0, P = F = {0,76; …; 0,80} và τ là trung vị dưới 0,78. Luật chạy đúng như đã đăng ký; nó không có ngưỡng tối thiểu cho H*, nên trong trường hợp này chọn một τ làm truy hồi thụ động gần như tắt.
4. Chỉ để mô tả, không dùng để chọn τ: không τ nào trên lưới 0,20–0,80 đạt cả hai gate heldout cùng lúc. Muốn hit heldout ≥ 0,8 cần τ ≤ 0,52, mà ở đó false inclusion heldout ≥ 0,20. Ở giá trị tạm hiện tại 0,50, false inclusion là 0,167 (dev) và 0,267 (heldout), đều vượt 0,10.
5. Độ trễ đã ổn: trung vị 0,148 s, p95 0,184 s mỗi lần gọi `retrieval.operation`, dưới xa ngân sách `SEARCH_SECONDS = 4.0`.
6. Vì gate không đạt, **không đổi mã production**: `PASSIVE_MIN_SCORE` trong `passive_retrieval.py` giữ giá trị tạm 0,5, `ASSISTANT_RAG_PASSIVE` giữ `"0"`. Theo kết luận 4 ở trên, không được bật cờ với ngưỡng hiện tại.

Đây là phép đo chất lượng truy hồi trên dữ liệu tổng hợp (40 câu hỏi và 30 câu lạc đề mỗi split), không phải kiểm thử phần mềm. Kiểm thử phần mềm ghi riêng ở §11.

## 2. Manifest và tính mù

- Manifest: `benchmarks/fixtures/rag_hit5_v2/manifest.json`, SHA-256 `b3c2454d6a818b8498fa00f2ff434804be94d0dc8f9b7ee13122b1d57eebfbd5`. Giá trị này khớp với giá trị đăng ký ở ADR-209 §13.8 và ghim trong `benchmarks/tests/test_rag_hit5_v2_manifest.py`. Đã kiểm tra bằng `sha256sum` trước khi chạy (`manifest_sha256_before.txt`) và sau khi chạy; báo cáo cũng ghi đúng giá trị này ở `manifest_sha256`. Byte của cả 8 tài liệu khớp trường `sha256` trong manifest. Manifest, `evidence.json`, tài liệu, luật split, luật τ và gate không bị sửa.
- 8 tài liệu (4 vi, 4 en; 7 định dạng), 80 câu hỏi (40 dev, 40 heldout; mỗi split 20 vi, 20 en), 60 câu lạc đề (30 dev, 30 heldout; mỗi split 17 `far`, 13 `near`).
- Đăng ký (manifest, tài liệu, luật split, luật τ, gate, cam kết mù) nằm ở commit `cb3f6df` (`bench: register blind passive-RAG manifest v2 and the plateau-median τ rule (ADR-209 §13.8)`). Commit này được commit lúc 07:19:52 và push lên `origin/bench/aevra-rag-hit5-v2` lúc 07:19:57 (+07:00, theo reflog của nhánh theo dõi), **trước** khi lần chạy live bắt đầu lúc 07:23:40. Lần chạy dùng worktree ở đúng HEAD `cb3f6df`, không có thay đổi tracked nào.
- τ được chọn bằng `choose_tau_plateau_median` chỉ trên dev, theo luật `plateau-median-v2` ở §13.8 (lưới 0,20–0,80 bước 0,01; chi tiết ở §4). Heldout chỉ được chấm tại τ đó.
- Chỉ có một lần chạy chính thức, không chạy lại, không có lần chạy chẩn đoán nào trên bộ này. Từ lúc này heldout v2 đã lộ: mọi thay đổi về luật, ngưỡng hay tín hiệu chấm điểm cần một bộ mù mới (xem §13).

## 3. Lệnh đã chạy

Chạy từ thư mục `ai/` của worktree `.claude/worktrees/rag-hit5-v2`, HEAD `cb3f6df`. Kết quả thô nằm ngoài git ở `data/evaluations/rag-hit5-v2-20261211/official/` của checkout chính.

Môi trường cho đúng một tiến trình (không ghi khóa ra tệp):

- `ASSISTANT_RAG_DEPLOYMENT_ENABLED=1`; bỏ đặt `ASSISTANT_INGESTION_CONFIG_FILE`, `ASSISTANT_HARNESS_NAMESPACE_ID`, `ASSISTANT_RAG_OWNER_ID` và `ASSISTANT_RAG_PASSIVE`. Khóa Qdrant đọc từ Vault trong bộ nhớ tiến trình, không in ra. Vault đang mở sẵn nên không cần unseal.
- `PYTHONPATH=<thư mục Server>/infras/scripts`, vì trong worktree `rag_deployment.INFRAS_SCRIPTS` trỏ sai chỗ (giống v1, §3 của `docs/RAG_PASSIVE_HIT5_RESULT.md`).
- *Ghi chú bổ sung 2026-12-17 (không đổi kết quả ở đây):* nhánh dự phòng Vault của `rag_deployment.qdrant_key` đã bị gỡ (xem `dev_log/dev_log.md`, mục 2026-12-17). Muốn chạy lại thì đặt `ASSISTANT_INGESTION_CONFIG_FILE` trỏ tới file ingestion riêng của installation (owner phải trùng bản ghi namespace đã sao chép) và bỏ `PYTHONPATH`; không có file này lần chạy dừng với `rag_not_ready reasons=ingestion_config_missing`.
- Thư mục trạng thái riêng mới dưới `~/.cache` (mode 700), chứa bản sao mode 600 của bản ghi namespace mà app live dùng (`index/rag_namespace.json`); 16 ký tự đầu SHA-256 của bản sao khớp bản gốc. Bản ghi này chỉ được đọc và sao chép, không bị sửa. Vector benchmark mang `owner_id` = owner benchmark.
- Trọng số embedding lấy từ `models/` của checkout chính qua một symlink `models` tạm trong worktree. `.gitignore` ghi `/models/`, chỉ khớp thư mục chứ không khớp symlink, nên trong lúc chạy symlink hiện là untracked; nó không được commit và đã bị xóa sau khi chạy.

Lệnh chính thức (wrapper của v1, chỉ thêm dấu thời gian vào log rồi chạy nguyên script bằng `runpy`):

```
uv run --no-sync python data/evaluations/rag-hit5-20261210/tools/run_with_timestamps.py \
  --manifest benchmarks/fixtures/rag_hit5_v2/manifest.json --live \
  --state-dir <thư mục trạng thái riêng> \
  --output data/evaluations/rag-hit5-v2-20261211/official/report.json
```

(đường dẫn wrapper và `--output` là đường dẫn tuyệt đối vào `data/` của checkout chính; log ở `run.log` cạnh báo cáo).

| Lần | Kết quả | Thời gian | Ghi chú |
|---|---|---|---|
| **attempt1 = chính thức** | exit 1 (gate không đạt), báo cáo đầy đủ | 172,5 s | 07:23:40 → 07:26:32 (+07:00); log không có `Traceback` |

Không có lần nào lỗi ở phần chuẩn bị và không chạy lại. Tải máy (load average 1/5/15 phút, 16 lõi): lúc bắt đầu 4,87 / 3,12 / 1,70, phần lớn do một lệnh tìm tệp của người chạy đã dừng trước khi chạy; lúc kết thúc 2,18 / 2,64 / 1,76. Không có benchmark hay pytest nào khác chạy cùng lúc; chỉ có `llama-server` của stack core live đang chờ.

SHA-256: `official/report.json` `bfa0ba6007e3d70e71815dd16704954e98b209a0a539693f026a039add9ad76c`; `official/run.log` `455e6d79465327781ffdf2b3312aff2fba90b308a55d1dc7281058bf2e70ec8c`.

## 4. Luật τ `plateau-median-v2` áp dụng trên dev

Theo §13.8, chỉ dùng dòng dev:

1. Lưới: 0,20 đến 0,80, bước 0,01 (61 giá trị; báo cáo có đủ 61 dòng `tau_table`).
2. F = các τ có false inclusion dev ≤ 0,05 = **{0,76; 0,77; 0,78; 0,79; 0,80}**. Ở 0,75 false inclusion dev là 2/30 = 0,067 nên 0,75 không thuộc F; mọi τ thấp hơn đều có false inclusion dev ≥ 0,067.
3. H* = hit dev cao nhất trong F = **0,00** (hit dev về 0 từ τ = 0,75, vì điểm tốt nhất của tài liệu đúng ở dev lớn nhất là 0,7461).
4. P = các τ trong F đạt H* = F (5 giá trị).
5. τ = phần tử thứ `(5 − 1) // 2 = 2` của P = **0,78**.

Hai câu lạc đề giữ F ở trên cao: `o-dev-near-vi-06` (điểm 0,7836, hạng 1 là `halam_rules`) và `o-dev-near-vi-01` (0,7525, `halam_rules`). Tại τ = 0,78, `o-dev-near-vi-06` vẫn được giữ lại, nên false inclusion dev là 1/30.

## 5. Bảng τ

Hit@5 và false inclusion (FI) của cả hai split. Bảng chỉ trích một số τ tiêu biểu; đủ 61 dòng nằm trong `tau_table` của báo cáo.

| τ | dev hit | dev FI | heldout hit | heldout FI |
|---|---|---|---|---|
| 0,20 | 1,00 | 0,900 | 1,00 | 0,967 |
| 0,25 | 1,00 | 0,767 | 1,00 | 0,833 |
| 0,30 | 1,00 | 0,567 | 1,00 | 0,700 |
| 0,32 | 1,00 | 0,567 | 1,00 | 0,633 |
| 0,35 | 0,975 | 0,500 | 1,00 | 0,533 |
| 0,40 | 0,95 | 0,300 | 0,975 | 0,433 |
| 0,45 | 0,85 | 0,300 | 0,975 | 0,367 |
| 0,48 | 0,825 | 0,200 | 0,925 | 0,333 |
| 0,49 | 0,80 | 0,200 | 0,90 | 0,333 |
| 0,50 (giá trị tạm hiện tại) | 0,80 | 0,167 | 0,85 | 0,267 |
| 0,51 | 0,75 | 0,167 | 0,85 | 0,233 |
| 0,52 | 0,65 | 0,167 | 0,825 | 0,200 |
| 0,53 | 0,65 | 0,167 | 0,775 | 0,133 |
| 0,55 | 0,60 | 0,133 | 0,70 | 0,133 |
| 0,60 | 0,475 | 0,133 | 0,325 | 0,067 |
| 0,64 | 0,35 | 0,133 | 0,25 | 0,033 |
| 0,65 | 0,275 | 0,133 | 0,25 | 0,033 |
| 0,69 | 0,125 | 0,100 | 0,075 | 0,033 |
| 0,70 | 0,125 | 0,067 | 0,075 | 0,033 |
| 0,71 | 0,125 | 0,067 | 0,075 | 0,000 |
| 0,72 | 0,025 | 0,067 | 0,05 | 0,000 |
| 0,73 | 0,025 | 0,067 | 0,025 | 0,000 |
| 0,74 | 0,025 | 0,067 | 0,00 | 0,000 |
| 0,75 | 0,00 | 0,067 | 0,00 | 0,000 |
| 0,76–0,77 | 0,00 | 0,033 | 0,00 | 0,000 |
| **0,78 (chọn)** | **0,00** | **0,033** | **0,00** | **0,000** |
| 0,79–0,80 | 0,00 | 0,000 | 0,00 | 0,000 |

Chỉ để mô tả, không dùng để chọn hay chỉnh τ: không τ nào trên lưới đạt cả hai gate heldout cùng lúc. Hit heldout ≥ 0,8 cần τ ≤ 0,52 (FI heldout ≥ 0,20); FI heldout ≤ 0,10 cần τ ≥ 0,60 (hit heldout ≤ 0,325).

## 6. Kết quả chi tiết tại τ = 0,78

Tổng (Wilson 95%):

| Split | hit@5 | Wilson 95% | false inclusion | Wilson 95% |
|---|---|---|---|---|
| dev | 0/40 = 0,00 | [0; 0,0876] | 1/30 = 0,033 | [0,0059; 0,1667] |
| heldout | 0/40 = 0,00 | [0; 0,0876] | 0/30 = 0,00 | [0; 0,1135] |

Theo ngôn ngữ (khoảng Wilson của hit lấy từ `breakdown` của báo cáo; khoảng Wilson của false inclusion tính bằng hàm `wilson` của runner từ số đếm trong báo cáo):

| Nhóm | hit@5 | Wilson 95% | false inclusion | Wilson 95% |
|---|---|---|---|---|
| dev / en | 0/20 | [0; 0,161] | 0/15 | [0; 0,204] |
| dev / vi | 0/20 | [0; 0,161] | 1/15 | [0,012; 0,298] |
| heldout / en | 0/20 | [0; 0,161] | 0/15 | [0; 0,204] |
| heldout / vi | 0/20 | [0; 0,161] | 0/15 | [0; 0,204] |

Theo `kind` của câu lạc đề (từ `breakdown`):

| Nhóm | false inclusion | Wilson 95% |
|---|---|---|
| dev / far | 0/17 | [0; 0,184] |
| dev / near | 1/13 | [0,014; 0,333] |
| heldout / far | 0/17 | [0; 0,184] |
| heldout / near | 0/13 | [0; 0,228] |

## 7. Biên điểm và thứ hạng truy hồi

`margins` trong báo cáo (điểm tốt nhất thấp nhất của tài liệu đúng trong top-5, trừ điểm cao nhất của câu lạc đề):

| Split | tài liệu đúng thấp nhất | lạc đề cao nhất | biên | câu thiếu tài liệu đúng trong top-5 | câu lạc đề có hit |
|---|---|---|---|---|---|
| dev | 0,3250 | 0,7836 (`o-dev-near-vi-06`, `halam_rules`) | −0,4586 | 0/40 | 30/30 |
| heldout | 0,3925 | 0,7025 (`o-heldout-near-en-03`, `brightwater_handbook`) | −0,3100 | 0/40 | 30/30 |

Phân bố điểm (tính từ `raw` của báo cáo):

- Điểm tốt nhất của tài liệu đúng: dev trung vị 0,580 (lớn nhất 0,746); heldout trung vị 0,584 (lớn nhất 0,733).
- Điểm hạng 1 của câu lạc đề `far`: dev lớn nhất 0,395 (trung vị 0,253); heldout lớn nhất 0,408 (trung vị 0,276). Không câu `far` nào đạt 0,5.
- Điểm hạng 1 của câu lạc đề `near`: dev lớn nhất 0,784 (trung vị 0,472, 5/13 câu ≥ 0,5); heldout lớn nhất 0,703 (trung vị 0,511, 8/13 câu ≥ 0,5).
- Bốn câu lạc đề cao nhất ở dev: `o-dev-near-vi-06` 0,7836 và `o-dev-near-vi-01` 0,7525 (`halam_rules`), `o-dev-near-vi-03` 0,6954 và `o-dev-near-vi-04` 0,6827 (`vankhe_rules`). Ở heldout: `o-heldout-near-en-03` 0,7025 và `o-heldout-near-en-07` 0,6365 (`brightwater_handbook`), `o-heldout-near-vi-06` 0,5932 (`moclan_leave`), `o-heldout-near-vi-04` 0,5914 (`kestrel_spec`).

Như vậy câu lạc đề `far` đều dưới 0,41, trong khi 66/80 câu đúng có điểm tài liệu đúng ≥ 0,5 (chỉ 4/80 câu dưới 0,41). Câu `near` thì không tách được: điểm của chúng phủ lên cùng khoảng với điểm của câu đúng, và vài câu còn cao hơn mọi câu đúng.

Thứ hạng của tài liệu đúng trong 5 hit đầu (thống kê truy hồi, không phải gate):

| Split | trong top-5 | hạng 1 | Wilson 95% của hạng 1 |
|---|---|---|---|
| dev | 40/40 | 38/40 | [0,835; 0,986] |
| heldout | 40/40 | 40/40 | [0,912; 1,0] |

Gate thất bại vì không tách được điểm giữa câu đúng và câu lạc đề, không phải vì lỗi index hay thứ hạng.

## 8. Các câu trượt

Tại τ = 0,78 cả 80 câu hỏi đều trượt, vì điểm tốt nhất của tài liệu đúng ở mọi câu đều dưới 0,78 (lớn nhất 0,7461). Bảng đầy đủ theo từng câu (id, tài liệu đúng, hạng và điểm của tài liệu đúng, tài liệu hạng 1) nằm ở Phụ lục A; không có văn bản câu hỏi hay đoạn trích.

Chỉ hai câu có tài liệu đúng không đứng hạng 1, đều ở dev:

| id | tài liệu đúng | hạng | điểm tài liệu đúng | tài liệu hạng 1 (điểm) |
|---|---|---|---|---|
| `q-dev-vi-02` | `brightwater_handbook` | 2 | 0,3815 | `vankhe_rules` (0,4810) |
| `q-dev-en-05` | `moclan_leave` | 2 | 0,6103 | `brightwater_handbook` (0,6108) |

`q-dev-vi-02` là câu tiếng Việt hỏi tài liệu tiếng Anh, có điểm thấp thứ hai trong dev. `q-dev-en-05` hỏi Mộc Lan nhưng Brightwater cao hơn 0,0004, đúng cặp tài liệu dễ nhầm đã nêu ở §13.8.

## 9. Index

`index_failures = []`: cả 8 tài liệu index được. Kích thước chunk do thang preflight (§10.5) chọn, đối chiếu từ journal và các dòng `harness_index_chunk_size` / `harness_index_chunk_size_too_large` trong log:

| max_bytes | tài liệu (số chunk) |
|---|---|
| 2048 | `brightwater_handbook` (17) |
| 1536 | `moclan_leave` (7), `halam_rules` (6), `vankhe_rules` (5), `family_recipes` (6) |
| 1024 | `car_log` (7), `hyd214_course` (6), `kestrel_spec` (8) |

Tổng 62 điểm benchmark (`points=` trong 8 dòng `ingestion_token_preflight_passed`, mỗi job được log 6 lần). Log có 10 dòng `harness_index_chunk_size_too_large` (4 tài liệu dừng ở 1536 bỏ qua 2048, 3 tài liệu dừng ở 1024 bỏ qua 2048 và 1536), khớp với 10 dòng `file_policy_rejected code=ingestion_token_limit` của bước preflight. Đây là thang hoạt động đúng thiết kế, không phải lỗi.

## 10. Độ trễ

Thời gian mỗi lần gọi `retrieval.operation` (mã hóa truy vấn bằng worker Qwen thường trú, tìm Qdrant, dựng lại chunk), 140 truy vấn, tính từ trường `seconds` của `raw`:

| trung vị | p95 (nearest-rank) | lớn nhất | nhỏ nhất | trung bình |
|---|---|---|---|---|
| 0,148 s | 0,184 s | 5,556 s (truy vấn đầu, khởi động worker) | 0,117 s | 0,188 s |

Bỏ truy vấn đầu, lớn nhất là 0,208 s. So với v1 (trung vị 5,68 s), độ trễ giảm khoảng 38 lần, phù hợp với §10.6. Benchmark không pre-warm worker như app (app pre-warm khi khởi động), nên truy vấn đầu gồm cả thời gian khởi động lạnh. Tải máy như ở §3.

## 11. Kiểm thử phần mềm (tách khỏi phép đo)

Chạy sau lần đo, từ `ai/` của worktree ở HEAD `cb3f6df`; thay đổi này chỉ sửa tài liệu Markdown, không đổi tệp Python nào:

```
PYTHONHASHSEED=0 uv run --no-sync python -m pytest -p no:cacheprovider \
  --basetemp ~/.cache/claude-pytest-hit5v2-docs tests/test_passive_retrieval.py benchmarks/tests -q
```

Kết quả: 1615 passed, 24 skipped, 1 failed. Test lỗi là `benchmarks/tests/test_main_voice_integration.py::test_panel_preserves_six_exact_existing_inputs`, do worktree thiếu `data/backups/d74-voice-browser-trial-first/http-execution-freeze.json` (lỗi môi trường worktree đã biết); cùng test đó pass ở checkout chính (1 passed). Sau khi sửa ADR-209 và tài liệu, chạy lại `tests/test_passive_retrieval.py`, `benchmarks/tests/test_rag_passive_hit_at_k.py`, `benchmarks/tests/test_rag_hit5_manifest.py` và `benchmarks/tests/test_rag_hit5_v2_manifest.py` (72 passed, 0 skipped), cùng `benchmarks/tests/test_tpe2_production_runner.py`, tệp test duy nhất đọc ADR-209 (125 passed). Các thư mục `--basetemp` đã bị xóa sau khi đọc kết quả. Không có tệp `.py` nào đổi nên không có tệp nào để chạy ruff.

## 12. Dọn dẹp và bằng chứng

Đếm điểm Qdrant (đếm chính xác, khóa đọc trong tiến trình từ Vault; UUID owner live được thay bằng 8 ký tự hash):

| Thời điểm | Collection `la_chunks_77a57160…_v1` tổng | owner benchmark | owner live (hash `1a1ecec3`) |
|---|---|---|---|
| Trước khi chạy (07:23:26) | 3 | 0 | 3 |
| Sau khi chạy (07:27:04) | 3 | 0 | 3 |

Chỉ có một collection trong Qdrant. Owner live không đổi; owner benchmark kết thúc ở 0.

- Log có đúng 8 dòng `ingestion_vector_generation_deleted`, ứng với 8 job ID của 8 tài liệu (`c4d3c74e`, `75d01901`, `931bb115`, `8cfd1db6`, `cc8a8ff1`, `9916284a`, `7d63d51a`, `5eacfaaa`), và 0 dòng `benchmark_vector_delete_failed`.
- Đã xóa thư mục trạng thái riêng (bản sao bản ghi namespace, artifact, journal) và symlink `models` tạm trong worktree. Không tạo thư mục pytest nào trong lúc chạy.
- Sau khi chạy: `ps` không còn worker Qwen nào của lần chạy, chỉ còn `llama-server` của stack live; `git status` chỉ còn `?? .venv` như lúc đầu; HEAD vẫn là `cb3f6df`; SHA-256 manifest không đổi.
- Không restart hay dừng dịch vụ nào, không unseal Vault, không ghi bí mật ra tệp, không commit hay push trong lúc chạy.
- Đã kiểm tra: 40 ký tự đầu của cả 140 câu (câu hỏi và câu lạc đề) không xuất hiện trong `run.log` hay `report.json` (0/140 ở mỗi tệp, kiểm tra lại khi viết tài liệu này); log không có chuỗi giống khóa.

Bằng chứng trong `data/evaluations/rag-hit5-v2-20261211/official/`: `report.json`, `run.log`, `attempts.txt`, `manifest_sha256_before.txt`, `qdrant_counts_before.txt`, `qdrant_counts_after.txt`.

Nhiễu log: 3510 dòng `file_policy_rejected`, trong đó 3500 dòng `code=retrieval_busy status=429` (cùng nhiễu đã ghi ở v1 §9: `HarnessRetrievalService.operation` tạo sẵn đối tượng lỗi `retrieval_busy` cho mỗi ứng viên và constructor của `StoragePolicyError` ghi log) và 10 dòng `code=ingestion_token_limit` của thang preflight (§9). Dòng `ingestion_token_preflight_passed` được log 6 lần cho mỗi job.

## 13. Giới hạn

- Tài liệu là văn bản tổng hợp, hư cấu, do tác giả manifest viết; 8 tài liệu, 40 câu hỏi và 30 câu lạc đề mỗi split. Khoảng Wilson còn rộng (ví dụ false inclusion heldout 0/30 có cận trên 0,1135, vượt gate 0,10).
- Phân bố lệch giữa hai split đã ghi ở §13.8: trong sáu câu được gắn lại `near`, năm câu rơi vào dev. Kết quả khớp với cảnh báo đó: câu lạc đề `near` cao nhất ở dev (0,784) cao hơn ở heldout (0,703), và chính hai câu `near` tiếng Việt của dev đẩy F lên 0,76. Tuy vậy, ngay cả trên heldout cũng không có τ nào đạt cả hai gate (§5), nên độ lệch này không phải nguyên nhân duy nhất. Phân bố `style` cũng lệch (dev nhiều multi-detail, heldout nhiều conversational) và nhãn `style` không được kiểm tra độc lập.
- Benchmark gọi `retrieval.operation` với `top_k = 5` (Qdrant trả tối đa `max(20, 5 × 5) = 25` ứng viên) và chấm 5 hit đầu; truy hồi thụ động thật dùng `TOP_K = 4` (tối đa 20 ứng viên) và chạy dưới `asyncio.timeout(SEARCH_SECONDS = 4.0)`. Cả hai đều lọc qua `select_hits`, giữ tối đa `MAX_HITS = 4` đoạn ≥ τ, nên thứ tự 4 đoạn đầu là như nhau. Benchmark không áp giới hạn 4 s; với p95 0,184 s, giới hạn này không ảnh hưởng, trừ truy vấn đầu khi worker chưa được pre-warm.
- Chỉ đo một ngưỡng tuyệt đối trên điểm cosine của Qwen3-Embedding. Không đo reranker, biên tương đối giữa các hit, hay để mô hình quyết định có dùng đoạn trích hay không.
- Một lần chạy, trên máy có tải nền nhẹ (§3); độ trễ có thể khác khi stack live bận.

## 14. Việc cần làm trước khi bật truy hồi thụ động

Gate không đạt, nên theo §13.8 **không đổi `PASSIVE_MIN_SCORE`** và giữ `ASSISTANT_RAG_PASSIVE = "0"`. Heldout v2 đã lộ; mọi điều dưới đây cần đăng ký trước và một bộ mù mới trước lần đo tiếp theo.

1. **Tín hiệu quyết định có chèn đoạn trích hay không.** Một ngưỡng cosine tuyệt đối không tách được câu đúng với câu lạc đề cùng miền (§7). Cần thiết kế và đăng ký trước một tín hiệu khác, ví dụ reranker cross-encoder chấm cặp (câu hỏi, đoạn), biên giữa hit đầu và các hit sau, hoặc để bước quyết định của mô hình chọn có dùng khối truy hồi hay không. Mỗi lựa chọn cần đo tài nguyên và độ trễ trong ngân sách 4 s; thay hoặc thêm mô hình cần benchmark, phân tích tài nguyên/migration/rollback và chủ sở hữu duyệt.
2. **Sửa luật chọn τ trước khi dùng lại.** `plateau-median-v2` không có ngưỡng tối thiểu cho H*, nên có thể chọn một τ mà hit dev bằng 0 (như lần này). Luật mới nên đặt điều kiện, ví dụ không có τ khi H* dưới gate hit, và phải đăng ký trước khi xem dữ liệu mới.
3. **Xem lại gate với chủ sở hữu.** Gate false inclusion ≤ 0,10 tính mọi câu lạc đề như nhau. Câu `near` (cùng miền với tài liệu của người dùng) chiếm 13/30 mỗi split và là nguồn false inclusion duy nhất ở τ cao; chi phí của việc chèn một khối "không phải chỉ dẫn" cho câu cùng miền có thể khác câu `far`. Nếu đổi gate, đó là quyết định của chủ sở hữu và phải ghi trước lần đo sau.
4. **Bộ mù v3** (nếu đo lại): viết mới, cân bằng `near` giữa hai split ngay từ luật chia (ví dụ nhóm theo `(kind, lang, tài liệu gần nhất)`), và đăng ký SHA-256 trước mọi lần nhúng.
5. Truy hồi chủ động (`/kb`) không bị ảnh hưởng bởi kết quả này và đã nhanh (§10).
6. Sau đó chủ sở hữu mới quyết định bật `ASSISTANT_RAG_PASSIVE`.
7. **Thiết kế đề xuất (2026-12-11):** ADR-216 (`docs/ADR/216-proposed-aevra-passive-rag-inclusion-signal.md`) trả lời các điểm 1–4 ở trên: giai đoạn 0 chủ sở hữu quyết định câu `near` có tính là false inclusion không; giai đoạn 1 (không thêm mô hình) dùng sàn far với luật τ `far-floor-v3` có sàn H* ≥ 0,85, cắt tương đối và ghi chú host ngoài thẻ `<source>`; giai đoạn 2 (chỉ khi gate nghiêm) để CORE kiểm tra yes/no xem đoạn trích có trả lời được không; reranker không được chọn; kế hoạch đăng ký trước bộ mù v3. Chưa có mã production và chưa đăng ký v3. Phân tích thăm dò trên điểm chính thức của báo cáo này: `benchmarks/exploratory/passive_signal/official_scores.py` (dữ liệu đã lộ, không phải bằng chứng chấp nhận).

## Phụ lục A. Từng câu hỏi tại τ = 0,78

Mọi câu đều trượt ở τ = 0,78 (không câu nào có điểm tài liệu đúng ≥ 0,78). "Hạng" là vị trí đầu tiên của tài liệu đúng trong 5 hit đầu; "điểm" là điểm tốt nhất của tài liệu đúng trong 5 hit đó.

| id | tài liệu đúng | hạng trong top-5 | điểm tốt nhất của tài liệu đúng | tài liệu hạng 1 (điểm) |
|---|---|---|---|---|
| `q-dev-en-01` | `brightwater_handbook` | 1 | 0,6484 | cùng tài liệu (0,6484) |
| `q-dev-en-02` | `brightwater_handbook` | 1 | 0,6571 | cùng tài liệu (0,6571) |
| `q-dev-en-03` | `brightwater_handbook` | 1 | 0,5797 | cùng tài liệu (0,5797) |
| `q-dev-vi-01` | `brightwater_handbook` | 1 | 0,6052 | cùng tài liệu (0,6052) |
| `q-dev-vi-02` | `brightwater_handbook` | 2 | 0,3815 | `vankhe_rules` (0,4810) |
| `q-heldout-en-01` | `brightwater_handbook` | 1 | 0,7150 | cùng tài liệu (0,7150) |
| `q-heldout-en-02` | `brightwater_handbook` | 1 | 0,5968 | cùng tài liệu (0,5968) |
| `q-heldout-en-03` | `brightwater_handbook` | 1 | 0,6022 | cùng tài liệu (0,6022) |
| `q-heldout-vi-01` | `brightwater_handbook` | 1 | 0,5926 | cùng tài liệu (0,5926) |
| `q-heldout-vi-02` | `brightwater_handbook` | 1 | 0,5294 | cùng tài liệu (0,5294) |
| `q-dev-en-04` | `moclan_leave` | 1 | 0,5675 | cùng tài liệu (0,5675) |
| `q-dev-en-05` | `moclan_leave` | 2 | 0,6103 | `brightwater_handbook` (0,6108) |
| `q-dev-vi-03` | `moclan_leave` | 1 | 0,6121 | cùng tài liệu (0,6121) |
| `q-dev-vi-04` | `moclan_leave` | 1 | 0,6447 | cùng tài liệu (0,6447) |
| `q-dev-vi-05` | `moclan_leave` | 1 | 0,5804 | cùng tài liệu (0,5804) |
| `q-heldout-en-04` | `moclan_leave` | 1 | 0,5893 | cùng tài liệu (0,5893) |
| `q-heldout-en-05` | `moclan_leave` | 1 | 0,6810 | cùng tài liệu (0,6810) |
| `q-heldout-vi-03` | `moclan_leave` | 1 | 0,5829 | cùng tài liệu (0,5829) |
| `q-heldout-vi-04` | `moclan_leave` | 1 | 0,6562 | cùng tài liệu (0,6562) |
| `q-heldout-vi-05` | `moclan_leave` | 1 | 0,5631 | cùng tài liệu (0,5631) |
| `q-dev-en-06` | `halam_rules` | 1 | 0,7155 | cùng tài liệu (0,7155) |
| `q-dev-en-07` | `halam_rules` | 1 | 0,6257 | cùng tài liệu (0,6257) |
| `q-dev-vi-06` | `halam_rules` | 1 | 0,6640 | cùng tài liệu (0,6640) |
| `q-dev-vi-07` | `halam_rules` | 1 | 0,5011 | cùng tài liệu (0,5011) |
| `q-dev-vi-08` | `halam_rules` | 1 | 0,6616 | cùng tài liệu (0,6616) |
| `q-heldout-en-06` | `halam_rules` | 1 | 0,5557 | cùng tài liệu (0,5557) |
| `q-heldout-en-07` | `halam_rules` | 1 | 0,7228 | cùng tài liệu (0,7228) |
| `q-heldout-vi-06` | `halam_rules` | 1 | 0,6135 | cùng tài liệu (0,6135) |
| `q-heldout-vi-07` | `halam_rules` | 1 | 0,6791 | cùng tài liệu (0,6791) |
| `q-heldout-vi-08` | `halam_rules` | 1 | 0,6642 | cùng tài liệu (0,6642) |
| `q-dev-en-08` | `vankhe_rules` | 1 | 0,5599 | cùng tài liệu (0,5599) |
| `q-dev-en-09` | `vankhe_rules` | 1 | 0,6218 | cùng tài liệu (0,6218) |
| `q-dev-vi-09` | `vankhe_rules` | 1 | 0,6683 | cùng tài liệu (0,6683) |
| `q-dev-vi-10` | `vankhe_rules` | 1 | 0,7198 | cùng tài liệu (0,7198) |
| `q-dev-vi-11` | `vankhe_rules` | 1 | 0,6856 | cùng tài liệu (0,6856) |
| `q-heldout-en-08` | `vankhe_rules` | 1 | 0,7333 | cùng tài liệu (0,7333) |
| `q-heldout-en-09` | `vankhe_rules` | 1 | 0,5976 | cùng tài liệu (0,5976) |
| `q-heldout-vi-09` | `vankhe_rules` | 1 | 0,6847 | cùng tài liệu (0,6847) |
| `q-heldout-vi-10` | `vankhe_rules` | 1 | 0,5247 | cùng tài liệu (0,5247) |
| `q-heldout-vi-11` | `vankhe_rules` | 1 | 0,6632 | cùng tài liệu (0,6632) |
| `q-dev-en-10` | `car_log` | 1 | 0,5118 | cùng tài liệu (0,5118) |
| `q-dev-en-11` | `car_log` | 1 | 0,4436 | cùng tài liệu (0,4436) |
| `q-dev-en-12` | `car_log` | 1 | 0,5141 | cùng tài liệu (0,5141) |
| `q-dev-vi-12` | `car_log` | 1 | 0,5060 | cùng tài liệu (0,5060) |
| `q-dev-vi-13` | `car_log` | 1 | 0,4809 | cùng tài liệu (0,4809) |
| `q-heldout-en-10` | `car_log` | 1 | 0,4709 | cùng tài liệu (0,4709) |
| `q-heldout-en-11` | `car_log` | 1 | 0,5967 | cùng tài liệu (0,5967) |
| `q-heldout-en-12` | `car_log` | 1 | 0,5622 | cùng tài liệu (0,5622) |
| `q-heldout-vi-12` | `car_log` | 1 | 0,4753 | cùng tài liệu (0,4753) |
| `q-heldout-vi-13` | `car_log` | 1 | 0,4982 | cùng tài liệu (0,4982) |
| `q-dev-en-13` | `hyd214_course` | 1 | 0,4627 | cùng tài liệu (0,4627) |
| `q-dev-en-14` | `hyd214_course` | 1 | 0,5378 | cùng tài liệu (0,5378) |
| `q-dev-en-15` | `hyd214_course` | 1 | 0,4006 | cùng tài liệu (0,4006) |
| `q-dev-vi-14` | `hyd214_course` | 1 | 0,4414 | cùng tài liệu (0,4414) |
| `q-dev-vi-15` | `hyd214_course` | 1 | 0,3250 | cùng tài liệu (0,3250) |
| `q-heldout-en-13` | `hyd214_course` | 1 | 0,4890 | cùng tài liệu (0,4890) |
| `q-heldout-en-14` | `hyd214_course` | 1 | 0,6645 | cùng tài liệu (0,6645) |
| `q-heldout-en-15` | `hyd214_course` | 1 | 0,5858 | cùng tài liệu (0,5858) |
| `q-heldout-vi-14` | `hyd214_course` | 1 | 0,4922 | cùng tài liệu (0,4922) |
| `q-heldout-vi-15` | `hyd214_course` | 1 | 0,5765 | cùng tài liệu (0,5765) |
| `q-dev-en-16` | `family_recipes` | 1 | 0,5598 | cùng tài liệu (0,5598) |
| `q-dev-en-17` | `family_recipes` | 1 | 0,4111 | cùng tài liệu (0,4111) |
| `q-dev-vi-16` | `family_recipes` | 1 | 0,7173 | cùng tài liệu (0,7173) |
| `q-dev-vi-17` | `family_recipes` | 1 | 0,7461 | cùng tài liệu (0,7461) |
| `q-dev-vi-18` | `family_recipes` | 1 | 0,6492 | cùng tài liệu (0,6492) |
| `q-heldout-en-16` | `family_recipes` | 1 | 0,3925 | cùng tài liệu (0,3925) |
| `q-heldout-en-17` | `family_recipes` | 1 | 0,5361 | cùng tài liệu (0,5361) |
| `q-heldout-vi-16` | `family_recipes` | 1 | 0,5637 | cùng tài liệu (0,5637) |
| `q-heldout-vi-17` | `family_recipes` | 1 | 0,5198 | cùng tài liệu (0,5198) |
| `q-heldout-vi-18` | `family_recipes` | 1 | 0,5967 | cùng tài liệu (0,5967) |
| `q-dev-en-18` | `kestrel_spec` | 1 | 0,6628 | cùng tài liệu (0,6628) |
| `q-dev-en-19` | `kestrel_spec` | 1 | 0,5174 | cùng tài liệu (0,5174) |
| `q-dev-en-20` | `kestrel_spec` | 1 | 0,5171 | cùng tài liệu (0,5171) |
| `q-dev-vi-19` | `kestrel_spec` | 1 | 0,7154 | cùng tài liệu (0,7154) |
| `q-dev-vi-20` | `kestrel_spec` | 1 | 0,5384 | cùng tài liệu (0,5384) |
| `q-heldout-en-18` | `kestrel_spec` | 1 | 0,5453 | cùng tài liệu (0,5453) |
| `q-heldout-en-19` | `kestrel_spec` | 1 | 0,5807 | cùng tài liệu (0,5807) |
| `q-heldout-en-20` | `kestrel_spec` | 1 | 0,5667 | cùng tài liệu (0,5667) |
| `q-heldout-vi-19` | `kestrel_spec` | 1 | 0,5370 | cùng tài liệu (0,5370) |
| `q-heldout-vi-20` | `kestrel_spec` | 1 | 0,6076 | cùng tài liệu (0,6076) |
