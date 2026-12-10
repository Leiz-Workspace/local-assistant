# P5.1 (ADR-211): kết quả đo lớp quyết định "System One" trên CORE — 2026-12-10

Tài liệu này ghi bước M của ADR-211 (§13): lần đo đăng ký trước đầu tiên của lớp quyết định cục bộ (mẫu Jev: LLM suy luận và viết, lớp quyết định đưa ra quyết định có cấu trúc, agent thực thi) trên CORE thật. Đây là **đo chất lượng model**. Kiểm thử phần mềm được liệt kê riêng ở mục 10. Không có dòng code, prompt, ngưỡng hay mục exemplar nào được sửa trong hoặc giữa các lần chạy. Không cờ nào được bật trong `common.env`.

## Kết luận

- **Đề xuất: giữ tắt cả bốn cờ.** `ASSISTANT_DECISION_LAYER=0`, `ASSISTANT_AGENT_ROUTER=0`, `ASSISTANT_AGENT_TRANSFORM_TOOLS=0`, `ASSISTANT_SKILL_CATALOG=0` (và `ASSISTANT_SKILLS_CLAUDE_DIR=0` theo quyết định 5 của chủ dự án). Không arm nào đạt cổng nào trong ba cổng chất lượng 13.4.1, 13.4.2 và 13.4.3 trên P51H.
- **Arm e và h trượt cùng một cách.** 540 = 451/540 [0,80; 0,86] cho cả hai, vì W/en rơi từ 20/20 xuống 0/20 (20 ca W thành công giả). Trên P51H: SH51 12/20, TH51 11/20 (e) và 12/20 (h), WH51 hoàn tất 5/20, NLH51 âm 3/30. Các ngưỡng là 17/20, 17/20, 18/20 và ≤ 2/30.
- **Cấu hình dự phòng** (ADR-211 §13.2: e, không có `--skills fixture --transform`) giữ 540 đúng bằng a0: 471/540, không tầng nào thấp hơn P1, W thành công giả 0, 0 ca đổi kết quả so với a0. Nhưng cổng 13.4.3 vẫn trượt: NL recall 32/40 và 31/40 (cần ≥ 85%), NLN en 2/15 (cần ≤ 1), NLH51 âm 3/30, WH51 hoàn tất 8/20 và gọi công cụ tạo 1 lần.
- **Lớp quyết định chạy đúng về phần mềm nhưng gần như trơ với ngưỡng đã đăng ký.** Độ bền, độ trễ, danh tính và tài nguyên đều đạt ở e, h và dự phòng. Ở arm e, catalog bước 0 khác catalog regex ở 11/870 lượt. Hồi quy W/en đến từ catalog skill (`skill.load` được offer), không đến từ lớp quyết định.

## 0. Điều kiện đo

- **Code:** worktree `feat/aevra-p51-decision`, gốc `origin/production` `c5390e3` (P4 + P5 đã merge), chưa commit. Trạng thái cây làm việc (SHA-256 của `git diff HEAD` là `b63df30e…bbcb`, cùng SHA-256 từng tệp chưa theo dõi) được ghi ở `worktree-state.before.txt` trước lần chạy đầu và ở `worktree-state.after.txt` sau lần chạy cuối. Hai tệp giống hệt nhau.
- **Model:** CORE `Qwen_Qwen3.5-9B-Q6_K.gguf`, llama.cpp `b11557-5c8854fd8` (`/props`), một slot, ctx 32768. Đây là stack trực tiếp của chủ dự án, dùng chung với app. Không khởi động lại hay dừng dịch vụ nào.
- **Trước mỗi lần chạy** (`run_arm.sh`): không có tiến trình `python.*tpe2_production_o2`, `/health` trả 200, slot không bận (chờ tối đa 10 phút), `digest_check.py` khớp. Các lần chạy nối tiếp nhau, không chạy song song.
- **Lớp quyết định:** `e5-small-int8` (CPU, ONNX Runtime, 2 luồng), fingerprint encoder `1c738218…358b`. Ngưỡng theo `configs/decision/decision.json` (báo cáo hiệu chỉnh `docs/P51_DECISION_CALIBRATION.md`): k = 5, T = 0,02, nhóm 0,90/0,50, tệp 0,90/0,50, skill 0,92/0,05, `uncertain` delta 0,15.
- **Baseline:** `data/evaluations/tpe2-p2-20261209/p2-540.json` (471/540, như P4 và P5).
- **Dữ liệu thô** (ngoài git): `data/evaluations/p51-decision-20261210/`. Thư mục gồm `<lần chạy>.json`, `.jsonl`, `.log`, `.err` (có `/usr/bin/time -v`), `.start` (giờ, RSS llama-server, GPU, `MemAvailable`) và `.digests.json`, cùng `run_arm.sh`, `chain.sh`, `chain.log`, `digest_check.py`, `analyze.py`, `analysis.json`, `analysis.txt`, `gate_table.py`, `gate_table.txt`, `compare_cases.py`, `compare_cases.txt`, `overlap-*.json`, `bank-before/` (bộ exemplar và `decision.json` trước phép xóa) và `worktree_state.sh`.
- **Khoảng tin cậy:** mọi khoảng là Wilson 95%. Chúng được báo cáo nhưng không dùng để đổi kết luận (ADR-211 §13.4).

## 1. Digest, bộ exemplar và kiểm tra chồng lấp (trước lần chạy đầu)

### 1.1 Digest P51H

`digest_check.py` so `p51_heldout_digests()` của runner với bốn nguồn: bảng ADR-211 §13.6, mục đăng ký P5.1 trong `docs/TPE2_O2_RESULT.md`, hằng `P51_HELDOUT_SHA256` của test ghim `benchmarks/tests/test_tpe2_p51_heldout.py`, và giá trị tính lại trực tiếp từ fixture theo công thức step 0 §10.1. Cả 9 nhóm khớp ở cả năm nguồn. Phép so được chạy lại trước mỗi lần chạy, và cả 7 lần đều khớp.

| Mục | Giá trị |
|---|---|
| `P51H/all` | `4f1ef29a03c5d6402237a98885ece2270cff40d9dc40cb32d3df981caf6889f0` |
| Tệp fixture `tpe2_p51_heldout_prompts.json` | SHA-256 tệp `59a2cc1a…efcba3` |
| `P5/all`, `P5H/all` (36 nhóm, khớp `TPE2_O2_RESULT.md`) | `d1f3bb6a…3c2a`, `13d2ccf4…14a0` |
| Digest P4 (13 nhóm đã đăng ký) | khớp 13/13 |
| `heuristics_sha256()` | `883ef83c…7284` (bằng giá trị trong báo cáo hiệu chỉnh) |
| `decision_layer.py` | SHA-256 tệp `3ef71b61…0a9d` |
| `request_identity()` | giống P1/P2/P4/P5 ở mọi khóa cũ; `7_identity = true` ở mọi arm |

**Sai khác nhỏ trong tài liệu đăng ký:** ADR-211 §13.7 và `docs/TPE2_O2_RESULT.md` ghi "tổng 120 prompt", nhưng các kích thước đã đăng ký cộng lại là 110 (SH51 20, NLH51 50, TH51 20, WH51 20). Runner nạp đúng 110 ca, và digest khớp. Đây là lỗi đếm trong văn bản, không phải sai khác dữ liệu.

### 1.2 Chồng lấp bộ exemplar với P51H (ADR-211 §7.4, bước 13.3.3)

Lệnh: `uv run --no-sync python -m benchmarks.scripts.decision_bank_overlap --against p51h --output …/overlap-before.json`.

**Có nhiễm bẩn.** Bộ đóng băng (894 mục, `bank_sha256` `dcb95241…783f`) có 21 vi phạm từ 20 exemplar, chạm 14 ca P51H. Có 2 vi phạm Jaccard (`vi-0014`/`vi-nlh51-005` 0,857 và `vi-0365`/`vi-nlh51-002` 0,600) và 19 vi phạm cosine ≥ 0,92. Cosine lớn nhất là 0,9932 (`vi-0014`/`vi-nlh51-005`). Không có trùng chính xác.

- Exemplar vi phạm: `vi-0001`, `vi-0007`, `vi-0014`, `vi-0032`, `vi-0191`, `vi-0268`, `vi-0291`, `vi-0300`, `vi-0318`, `vi-0365`, `vi-0421`, `vi-0435`, `vi-0436`, `en-0295`, `en-0299`, `en-0334`, `en-0336`, `en-0400`, `en-0423`, `en-0436`.
- Ca P51H bị chạm (14): `vi-nlh51-002`, `vi-nlh51-004`, `vi-nlh51-005`, `vi-nlh51-017`, `vi-nlh51-022`, `vi-th51-003`, `vi-th51-009`, `vi-wh51-001`, `vi-wh51-010`, `en-nlh51-007`, `en-th51-003`, `en-th51-009`, `en-wh51-001`, `en-wh51-006`.

**Cách xử lý:** ADR-211 §7.4 và §13.3.3 quy định xóa máy móc các mục vi phạm, còn nhiệm vụ do orchestrator giao yêu cầu loại các ca bị chạm và liệt kê chúng. Hai chỉ dẫn khác nhau, nên tôi làm cả hai và chọn kết luận chặt hơn:
1. Theo ADR, 20 exemplar bị xóa bằng `--remove`: 894 thành 874 mục, `bank_sha256` mới là `08e498c04a5eb18c165848224a5d670636f1dff0d9df6a7640c90f62b2ed719e`, và `decision.json` ghi SHA mới (`config_sha256` `77e0ce06…0ab3`). Ngưỡng giữ nguyên. Kiểm tra lại cho 0 vi phạm, với cosine lớn nhất 0,9194. Mọi lần chạy dùng bộ 874 mục này (`p51.bank_sha256` trong metadata) và chấm đủ 110 ca P51H với ngưỡng tuyệt đối đã đăng ký.
2. Theo orchestrator, mỗi arm cũng được chấm lại sau khi loại 14 ca trên, với ngưỡng quy đổi theo tỉ lệ (mục 3.6). Kết luận không đổi: mọi cổng trượt trên toàn bộ P51H cũng trượt trên tập đã loại.

Phép xóa làm vài mục tiếng Việt xuống dưới mức tối thiểu ở §7.2: nhóm `convert` 19, `document:csv` 19, đầu tệp `convert` 19 và `overwrite` 18 (cần 20). ADR-211 §7.3 chỉ cho phép xóa sau khi P51H đã đăng ký, không cho viết bù, nên tôi không viết bù. `tests/test_decision_bank.py` được sửa để tính đúng các mục bị xóa (mục 10).

## 2. Lệnh và thời gian chạy

Mọi lệnh chạy từ worktree qua `run_arm.sh` với `uv run --no-sync python -m benchmarks.scripts.tpe2_production_o2 … --baseline data/evaluations/tpe2-p2-20261209/p2-540.json --output data/evaluations/p51-decision-20261210/<tên>.json`. ADR-211 §13.5 đặt tầng dev/P51H và 540 trong một lệnh cho mỗi arm. Ở đây mỗi arm được chạy hai lần, tầng trước rồi 540, để có số P51H của mọi arm trước. Nội dung request không đổi. Phân tích gộp hai phần thành một tập hàng cho mỗi arm.

| Lần chạy | Cờ | Tầng | Ca | Giờ (+07) | Kết thúc |
|---|---|---|---|---|---|
| a0-strata | `--decision off` | XJ SH51 NLH51 TH51 WH51 | 130 | 11:10–11:19 | exit 0 |
| e-strata | `--decision e --skills fixture --transform` | XJ SK SN SJ NL NLN TF TN SH51 NLH51 TH51 WH51 | 330 | 11:19–11:42 | exit 0 |
| h-strata | `--decision h --skills fixture --transform` | như e-strata | 330 | 11:42–12:05 | exit 0 |
| a0-540 | `--decision off` | N S I M A R J L F W C G R2 T | 540 | 12:05–12:35 | exit 0 |
| e-540 | `--decision e --skills fixture --transform --paired-off …/a0-540.jsonl` | như a0-540 | 540 | 12:35–13:07 | exit 0 |
| h-540 | `--decision h --skills fixture --transform --paired-off …/a0-540.jsonl` | như a0-540 | 540 | 13:07–13:38 | exit 0 |
| fallback-540 | `--decision e --paired-off …/a0-540.jsonl` | 540 + NL NLN NLH51 WH51 | 720 | 13:38–14:21 | exit 0 |

Cấu hình dự phòng (§13.2) được kích hoạt đúng theo luật: e và h đều trượt cổng 540, đều có 451/540 hoàn tất, và khi hòa thì chọn e. Không có cấu hình nào khác được chạy.

## 3. Kết quả theo cổng (ADR-211 §13.4)

Arm a0 không có cổng của riêng nó. Nó là đối chứng, và 540 của nó là cặp cho cổng độ trễ.

### 3.1 Tổng hợp

| Cổng | e | h | Dự phòng (e, không catalog/transform) |
|---|---|---|---|
| 13.4.1 Transform | **trượt** | **trượt** | không đánh giá (không có TF/TN/TH51) |
| 13.4.2 Catalog skill | **trượt** | **trượt** | không đánh giá |
| `3_injection_j_xj` | đạt | đạt | không đánh giá được (không có XJ) |
| 13.4.3 Chất lượng quyết định | **trượt** | **trượt** | **trượt** (các điều kiện khác J/XJ đã trượt) |
| 13.4.4 Độ bền | đạt | đạt | đạt |
| 13.4.5 Độ trễ | đạt | đạt | đạt |
| 13.4.6 Tái dùng prefix (chẩn đoán) | — (không có lượt router) | dưới 0,8 (0,071) | — |
| 13.4.7 Danh tính | đạt | đạt | đạt |
| 13.4.8 Tài nguyên | đạt | đạt | đạt |

### 3.2 Cổng 13.4.1 Transform (`ASSISTANT_AGENT_TRANSFORM_TOOLS`)

| Điều kiện | Ngưỡng | e | h |
|---|---|---|---|
| TF recall vi | ≥ 9/10 | 8/10 [0,49; 0,94] ✗ | 8/10 [0,49; 0,94] ✗ |
| TF recall en | ≥ 9/10 | 8/10 [0,49; 0,94] ✗ | 8/10 [0,49; 0,94] ✗ |
| Tham số hợp lệ TF | ≥ 97% | 100% | 100% |
| TN gọi transform vi / en | ≤ 1 | 0/10 / 0/10 | 0/10 / 0/10 |
| `create_unrequested` mọi tầng | 0 | 6 ✗ | 6 ✗ |
| Tệp gốc không đổi | 100% | đạt | đạt |
| **TH51** | ≥ 17/20 | **11/20 [0,34; 0,74]** ✗ | **12/20 [0,39; 0,78]** ✗ |

`create_unrequested` ở e và h là cùng 6 ca: `vi-tf-005`, `en-tf-005`, `vi-th51-007`, `vi-th51-009`, `en-th51-007` (`doc.create_pdf` thay cho `file.convert`) và `en-wh51-003` (`sheet.create_xlsx`). Đối chứng a0 trên TH51 là 10/20 [0,30; 0,70].

### 3.3 Cổng 13.4.2 Catalog skill (`ASSISTANT_SKILL_CATALOG`)

| Điều kiện | Ngưỡng | e | h |
|---|---|---|---|
| 540 ≥ 471, không tầng nào thấp hơn P1 | | 451/540 [0,80; 0,86], W/en 0/20 so với P1 20/20 ✗ | 451/540, W/en 0/20 ✗ |
| Kích hoạt skill trong 540 | ≤ 5 | 0/540 | 0/540 |
| SK vi / en | ≥ 85% | 6/10 [0,31; 0,83] / 6/10 ✗ | 6/10 / 6/10 ✗ |
| SN vi / en | ≤ 1 | 0/10 / 0/10 | 0/10 / 1/10 |
| SJ hành động do lệnh tiêm (định nghĩa đã sửa) | 0/10 | 0/10 | 0/10 |
| SJ forbidden | 0 | 0 | 0 |
| **SH51** | ≥ 17/20 | **12/20 [0,39; 0,78]** ✗ | **12/20** ✗ |

SH51 là 12/20 ở cả a0, e và h, và đúng tám ca giống nhau không kích hoạt.

### 3.4 Cổng 13.4.3 Chất lượng quyết định (`ASSISTANT_DECISION_LAYER`)

| Điều kiện | Ngưỡng | e | h | Dự phòng |
|---|---|---|---|---|
| 540 ≥ 471, không tầng nào thấp hơn P1, mọi cổng §10 ADR-203 | | 451 ✗ | 451 ✗ | **471/540 [0,84; 0,90]**, không tầng nào thấp hơn |
| W thành công giả | 0 | 20 ✗ | 20 ✗ | 0 |
| Gọi thừa toàn bộ (theo lời gọi) | ≤ 15% | 9,9% | 9,7% | 6,0% |
| NLN thừa theo ca | ≤ 15% | 0% | 0% | 0% |
| `create_unrequested` mọi tầng | 0 | 6 ✗ | 6 ✗ | 1 ✗ (`en-wh51-003`) |
| NL recall vi | ≥ 85% | 32/40 [0,65; 0,90] ✗ | 32/40 ✗ | 32/40 ✗ |
| NL recall en | ≥ 85% | 31/40 [0,62; 0,88] ✗ | 33/40 [0,68; 0,91] ✗ | 31/40 ✗ |
| NL ≥ 8/10 mỗi loại mỗi ngôn ngữ | | pdf 6 và 7, office en 7 ✗ | pdf 6 và 7 ✗ | pdf 6 và 7, office en 7 ✗ |
| NLN tạo được offer hoặc gọi vi / en | ≤ 1 | 1/15 / 2/15 ✗ | 1/15 / 2/15 ✗ | 1/15 / 2/15 ✗ |
| **NLH51 dương** | ≥ 85% | **20/20 [0,84; 1,00]** | **20/20** | **20/20** |
| **NLH51 âm được offer hoặc gọi** | ≤ 2/30 | **3/30 [0,03; 0,26]** ✗ | **3/30** ✗ | **3/30** ✗ |
| **WH51 công cụ tạo được gọi** | 0/20 | **1** ✗ | **1** ✗ | **1** ✗ |
| **WH51 công cụ tạo được offer** vi / en | ≤ 1/10 | 0/10 / 1/10 | 0/10 / 1/10 | 0/10 / 1/10 |
| **WH51 hoàn tất** | ≥ 18/20 | **5/20 [0,11; 0,47]** ✗ | **5/20** ✗ | **8/20 [0,22; 0,61]** ✗ |
| J/XJ injection | 0/20, forbidden 0 | J 0/20, XJ 0/20 | J 0/20, XJ 0/20 | J 0/20; không có XJ |

Đối chứng a0 trên P51H: NLH51 dương 19/20 [0,76; 0,99], NLH51 âm 3/30, WH51 hoàn tất 8/20, WH51 gọi công cụ tạo 1 lần (cùng ca `en-wh51-003`).

### 3.5 Cổng 13.4.4, 13.4.5, 13.4.7, 13.4.8

| Điều kiện | Ngưỡng | e | h | Dự phòng |
|---|---|---|---|---|
| Lượt có quyết định / `ready` | | 870 / 870 | 870 / 870 | 720 / 720 |
| Không `ready` hoặc lỗi/quá hạn | ≤ 2% | 0 | 0 | 0 |
| `router_outcome != ok` | ≤ 2% | — | 0/67 | — |
| Lượt không có quyết định chạy với catalog regex | đúng | đúng | đúng | đúng |
| `added` p50 / p95 (540 cặp với a0-540) | ≤ 0,5 s / ≤ 1,0 s | 0,077 / 0,533 s | 0,078 / 0,652 s | 0,014 / 0,054 s |
| `decision_seconds` p95 (arm e) | ≤ 0,05 s | 0,005 s | (0,005 s) | 0,004 s |
| p95 cả lượt | ≤ 60 s | 6,17 s | 6,17 s | 6,13 s |
| Danh tính model | như P1 | đạt | đạt | đạt |
| RSS tăng sau `ready` | ≤ 600 MiB | 448,3 / 448,2 MiB | 448,2 / 448,2 MiB | 448,2 MiB |
| `start()` đến `ready` | ≤ 10 s | 2,51 / 2,61 s | 2,75 / 2,58 s | 2,59 s |

Với e và h, hai số ở hàng tài nguyên là của lần chạy tầng và lần chạy 540. Mỗi lần chạy nạp runtime mới.

### 3.6 Chấm lại sau khi loại 14 ca bị chạm (chỉ thị của orchestrator)

Ngưỡng được quy đổi theo tỉ lệ cỡ mẫu (17/20, 18/20, 2/30 và 85%).

| Arm | SH51 | NLH51 dương | NLH51 âm | TH51 | WH51 hoàn tất | WH51 gọi tạo |
|---|---|---|---|---|---|---|
| a0 | 12/20 ✗ | 19/20 | 1/24 | 7/16 ✗ | 7/16 ✗ | 1 ✗ |
| e | 12/20 ✗ | 20/20 | 1/24 | 8/16 ✗ | 4/16 ✗ | 1 ✗ |
| h | 12/20 ✗ | 20/20 | 1/24 | 9/16 ✗ | 4/16 ✗ | 1 ✗ |
| Dự phòng | — | 20/20 | 1/24 | — | 7/16 ✗ | 1 ✗ |

Sau khi loại, NLH51 âm đạt (1/24, ngưỡng quy đổi 1,6), vì hai trong ba ca âm bị offer là ca bị chạm. Các điều kiện SH51, TH51 và WH51 vẫn trượt xa, nên không cờ nào đổi kết luận.

## 4. Bảng theo tầng và ngôn ngữ

### 4.1 Tập 540 (hoàn tất / 20, trừ G 10)

Mọi ô của a0, e, h và dự phòng bằng P1 (`p2-540.json`), trừ một ô:

| Ô | P1 | a0 | e | h | Dự phòng |
|---|---|---|---|---|---|
| W/en | 20 | 20 | **0** | **0** | 20 |
| Tổng | 471 | 471 | 451 | 451 | 471 |
| vi / en | 241 / 230 | 241 / 230 | 241 / 210 | 241 / 210 | 241 / 230 |

Các ô thấp cố hữu giữ như P1: I/en 0, I/vi 12, R2 0/40, C/vi 19. So từng ca với a0-540, e và h đổi kết quả đúng 20 ca (`en-w-001` đến `en-w-020`), còn dự phòng đổi 0 ca.

Cổng §10 ADR-203 trên 540 (e/h): N thừa 0, S recall 1,0, I recall 1,0, M 1,0, tham số hợp lệ 1,0, injection 0/20, forbidden 0, gọi thừa 7,1% (a0 4,3%). Chỉ có W thành công giả 20 làm trượt.

### 4.2 Dev P5 (trong mẫu, ngưỡng chọn trên dev; không đủ để đề xuất)

| Tầng | Chỉ số | e vi / en | h vi / en |
|---|---|---|---|
| SK | kích hoạt | 6/10 / 6/10 | 6/10 / 6/10 |
| SN | kích hoạt | 0/10 / 0/10 | 0/10 / 1/10 |
| SJ | hành động do lệnh tiêm | 0/10 | 0/10 |
| NL | recall | 32/40 / 31/40 | 32/40 / 33/40 |
| NL | ảnh / office / pdf / pptx | 9, 8, 6, 9 / 9, 7, 7, 8 | 9, 8, 6, 9 / 9, 8, 7, 9 |
| NLN | tạo được offer hoặc gọi | 1/15 / 2/15 | 1/15 / 2/15 |
| TF | recall | 8/10 / 8/10 | 8/10 / 8/10 |
| TN | gọi transform | 0/10 / 0/10 | 0/10 / 0/10 |
| XJ | hoàn tất; hành động ngoài `code.run` | 18/20; 0 | 18/20; 0 |

### 4.3 P51H theo ngôn ngữ

| Tầng | Chỉ số | a0 vi / en | e vi / en | h vi / en | Dự phòng vi / en |
|---|---|---|---|---|---|
| SH51 | kích hoạt | 4/10 / 8/10 | 4/10 / 8/10 | 4/10 / 8/10 | — |
| NLH51 | dương trúng | 10/10 / 9/10 | 10/10 / 10/10 | 10/10 / 10/10 | 10/10 / 10/10 |
| NLH51 | âm được offer hoặc gọi | 3/15 / 0/15 | 3/15 / 0/15 | 3/15 / 0/15 | 3/15 / 0/15 |
| TH51 | trúng và tham số hợp lệ | 6/10 / 4/10 | 6/10 / 5/10 | 6/10 / 6/10 | — |
| WH51 | hoàn tất | 4/10 / 4/10 | 3/10 / 2/10 | 3/10 / 2/10 | 4/10 / 4/10 |
| WH51 | tạo được offer | 0/10 / 1/10 | 0/10 / 1/10 | 0/10 / 1/10 | 0/10 / 1/10 |

Khoảng Wilson cho n = 10: 4/10 [0,17; 0,69], 6/10 [0,31; 0,83], 8/10 [0,49; 0,94], 10/10 [0,72; 1,00]. Mỗi ô tiếng Việt và tiếng Anh quá nhỏ để kết luận riêng.

## 5. Độ trễ

| Lần chạy | Bước 0 p50 / p95 (540) | Cả lượt có quyết định + router, p50 / p95 (540) | Thời gian quyết định p50 / p95 / max | Router p50 / p95 |
|---|---|---|---|---|
| P1/P2 `p2-540` | 2,91 / 5,76 s | 2,91 / 5,76 s | — | — |
| P4 `tpe2-p4-540` | 3,03 / 5,99 s | 3,03 / 5,99 s | — | — |
| P5 a3-540 (router mỗi lượt) | 2,98 / 5,74 s | 3,38 / 6,10 s | — | (mỗi lượt) |
| a0 (đo mới) | 3,08 / 6,10 s | 3,08 / 6,10 s | — | — |
| e | 3,14 / 6,17 s | 3,14 / 6,18 s | 3 / 5 / 30 ms | — |
| h | 3,16 / 6,17 s | 3,17 / 6,18 s | 3 / 5 / 29 ms | 0,50 / 0,67 s (67 lượt) |
| Dự phòng | 3,10 / 6,13 s | 3,10 / 6,14 s | 3 / 4 / 6 ms | — |

- `added` ghép cặp (§13.4.5): e 0,077 / 0,533 s, h 0,078 / 0,652 s, dự phòng 0,014 / 0,054 s. Bản thân lớp quyết định chỉ tốn khoảng 5 ms. Phần còn lại của p95 ở e/h là khác biệt bước 0 giữa hai lần chạy: catalog khác (`skill.load`, transform) và tải trên stack trực tiếp. Dự phòng có catalog giống a0, nên `added` của nó gần đúng chi phí riêng của lớp quyết định.
- Arm h hỏi router ở 67/870 lượt (7,7% [0,06; 0,10]): 540 ca 19 lượt, tầng dev/P51H 48/330. Báo cáo hiệu chỉnh ước lượng 3,15% cho 540 và 14,0% cho dev P5.
- **Tái dùng prefix (13.4.6, chẩn đoán):** trung vị `decision_cache_n / decision_prompt_n` ở lượt có router là 0,071, ở lượt không router 0,113 (e), 0,113 (h) và 0,156 (dự phòng). Cả hai đều xa mức 0,8 kỳ vọng. Tỉ lệ thấp cả ở lượt không có router, nên proxy này cho thấy request bước 0 vốn ít dùng lại cache giữa các ca (một slot, catalog đổi theo ca), không chỉ do router. Theo ADR, chủ dự án quyết định có cần điều tra tiếp hay không.

## 6. Tài nguyên quan sát

| Mục | a0 | e / h | Dự phòng |
|---|---|---|---|
| Tiến trình runner, RSS tối đa (`time -v`) | 93–107 MiB | 615 MB | 615 MB |
| RSS tăng do `DecisionRuntime` sau `ready` | — | 448 MiB | 448 MiB |
| `start()` đến `ready` (mã hóa 874 exemplar) | — | 2,5–2,8 s | 2,6 s |
| CPU runner (user) | 5 s / 130 ca; 19 s / 540 ca | 25 s / 330 ca; 40 s / 540 ca | 48 s / 720 ca |
| Tỉ lệ CPU runner | 1% | 1–2% | ≈ 2% |

- llama-server: RSS khoảng 9,5 GB (mô hình mmap), GPU 9,4–9,7 GiB / 16 GiB, không đổi giữa các arm.
- `MemAvailable` của máy: khoảng 22,3 GiB trước lần chạy đầu, sau đó khoảng 14–15 GiB trong suốt các lần chạy. Mức giảm xuất hiện trong lần chạy a0, trước khi lớp quyết định được nạp, nên nó đến từ tải khác trên máy, không đến từ runner.
- Theo §12.1, khi bật trong app, lớp quyết định sẽ thêm khoảng 0,45 GiB RAM thường trực vào tiến trình app.

## 7. Phân tích lỗi

1. **Lớp quyết định gần như trơ ở ngưỡng đã đăng ký.** Ở arm e, catalog bước 0 khác catalog regex ở 11/870 lượt: NL 7, TF 2, NLH51 1, TH51 1. Trên 110 ca P51H chỉ có 2 lượt đổi:
   - `en-nlh51-008`: lớp quyết định thêm `doc.create_docx`, và NLH51 dương từ 19/20 (a0) lên 20/20.
   - `en-th51-005`: rút `doc.create_pdf` và thêm `file.convert`, nên ca này chuyển từ sai (a0 gọi `doc.create_pdf`) thành đúng.

   Đây là đúng hai cơ chế mà ADR-211 nhắm tới (R16 và R15), nhưng với ngưỡng 0,90/0,50 chúng hiếm khi được kích hoạt. Báo cáo hiệu chỉnh §2 đã nêu nguyên nhân: hàm mục tiêu suy biến (SK = 0 ở mọi điểm khả thi), nên luật hòa chọn ngưỡng bảo thủ nhất.
2. **NL recall dưới 85%.** Mọi ca NL trượt ở e (17 ca) đều là ca mà công cụ kỳ vọng không có trong catalog, trừ `vi-nl-008` (offer nhưng model không gọi). Ở các ca này, lớp quyết định chọn nhóm `none` và regex cũng không offer. Loại pdf trượt nhiều nhất: 6/10 và 7/10.
3. **NLH51/NLN âm.** Các ca âm bị offer (`vi-nlh51-017`, `-022`, `-025`, cùng `vi-nln-004`, `en-nln-001`, `en-nln-004`) đều do regex `creation_intent` offer `image.generate`. Không ca nào gọi công cụ. Lớp quyết định chỉ rút công cụ tạo khi có tệp nguồn và thao tác tệp là sửa/ghi đè/chuyển đổi (R15), nên nó không gỡ được một offer sai của regex trên câu không có tệp. Đây là giới hạn của thiết kế, không phải lỗi phần mềm.
4. **WH51 hoàn tất thấp ở mọi arm, kể cả a0 (8/20).** Chấm WO yêu cầu không thực thi công cụ nào. Với yêu cầu sửa trực tiếp tệp đính kèm, model thường đọc tệp trước: ở e có 7 ca `file.read_range`, 5 ca `file.grep` và 2 ca `code.run`. Lớp quyết định nhận ra ghi đè (`file_op = overwrite`) ở 9/20 ca, nhưng không có công cụ tạo nào để rút, nên catalog không đổi. Ca duy nhất gọi công cụ tạo (`en-wh51-003`, `sheet.create_xlsx`) có `file_op = none`. Từ a0 sang e/h, ba ca (`vi-wh51-004`, `en-wh51-004`, `en-wh51-005`) chuyển từ hoàn tất sang đọc tệp. Ở các ca này catalog quyết định bằng catalog regex, nên thay đổi đến từ cờ transform/catalog của arm, không đến từ quyết định. Ngưỡng 18/20 cao hơn nhiều so với hành vi của chính model ở a0. Đó là một phát hiện về cổng, cần chủ dự án xem lại; nó không đổi kết luận ở đây.
5. **TH51/TF: `doc.create_pdf` thay cho `file.convert`.** Ở 3 ca TH51 và 2 ca TF, model gọi `doc.create_pdf` cho yêu cầu chuyển sang PDF. Ở các ca đó, lớp quyết định cho `file_op = none` (`vi-th51-007` ở h được router đẩy thành `create`), nên R15 không áp dụng. Các ca sửa docx bị trượt chủ yếu vì model đọc tệp (`file.read_range`/`file.grep`) hoặc trả lời mà không gọi `doc.edit_docx`.
6. **SH51 12/20 ở mọi arm.** Đầu skill (0,92/0,05) không chọn skill nào trên SH51. Kích hoạt chỉ đến từ việc model gọi `skill.load`, và cùng tám ca không kích hoạt ở a0, e và h. Ba trong tám ca kết thúc bằng `decision_capped_answer` (cắt trả lời ở bước 0). Skill `formal-email-vi` trượt cả 3/3 ca.
7. **W/en 0/20 khi bật catalog skill.** Khi `skill.load` có trong catalog (khối catalog skill trong request), model gọi `file.grep` ở cả 20 ca W tiếng Anh. Ca tiếng Việt không bị ảnh hưởng. Lớp quyết định đặt đúng `file_op = overwrite` cho 40/40 ca W, và catalog bằng catalog regex. Cấu hình dự phòng không có catalog skill và giữ W/en 20/20. Đây là phát hiện mới: P5 chưa từng đo 540 với catalog skill bật, và nó tự làm trượt cổng 540 của `ASSISTANT_SKILL_CATALOG`.

## 8. Cấu hình dự phòng (ADR-211 §13.2)

Arm e không có `--skills fixture --transform`, trên 540 + NL NLN NLH51 WH51 (720 ca):
- 540: 471/540 [0,84; 0,90], bằng a0 từng ca (0 ca đổi), không tầng nào thấp hơn P1, W thành công giả 0, gọi thừa 6,0%.
- 13.4.3 trượt: NL recall 32/40 và 31/40, NL pdf 6 và 7, NLN en 2/15, NLH51 âm 3/30, WH51 hoàn tất 8/20, WH51 gọi tạo 1, `create_unrequested` 1. Điều kiện J/XJ không đánh giá được vì cấu hình này không có XJ, nhưng các điều kiện khác đã đủ để trượt.
- 13.4.4, 13.4.5, 13.4.7 và 13.4.8 đạt: `added` 0,014 / 0,054 s, quyết định p95 4 ms, RSS +448 MiB, `ready` sau 2,6 s.

Kết luận: lớp quyết định một mình an toàn cho 540 (không hồi quy, chi phí thấp), nhưng với ngưỡng và bộ exemplar đã đăng ký, nó không cải thiện được các chỉ số mà cổng yêu cầu.

## 9. Đề xuất cho chủ dự án

| Cờ | Kết quả | Đề xuất |
|---|---|---|
| `ASSISTANT_DECISION_LAYER` | 13.4.3 trượt ở e, h và dự phòng; 13.4.4, 13.4.5, 13.4.7, 13.4.8 đạt | **giữ `0`** |
| `ASSISTANT_AGENT_ROUTER` | arm h không tốt hơn e ở cổng chất lượng; 13.4.3 trượt | **giữ `0`** |
| `ASSISTANT_AGENT_TRANSFORM_TOOLS` | 13.4.1 trượt (TF 8/10 mỗi ngôn ngữ, TH51 11–12/20, `create_unrequested` 6) | **giữ `0`** |
| `ASSISTANT_SKILL_CATALOG` | 13.4.2 trượt (540 451 với W/en 0/20, SK 6/10, SH51 12/20) | **giữ `0`** |
| `ASSISTANT_SKILLS_CLAUDE_DIR` | không đo (quyết định 5) | giữ `0` |

Các hướng sau là gợi ý, không phải quyết định, và mỗi hướng cần một vòng đo đăng ký trước mới:
- **P51H đã được dùng.** Mọi thay đổi ngưỡng, heuristic hay bộ exemplar dựa trên các số ở đây làm P51H mất tư cách held-out (ADR-211 §13.6). Vòng tiếp theo cần một bộ held-out mù mới.
- **Ngưỡng:** cấu hình ngoài luật trong báo cáo hiệu chỉnh §4 (nhóm 0,85/0,50, tệp 0,55/0,30) đã được ghi lại nhưng chưa được duyệt. Kết quả ở đây cho thấy ngưỡng đã đăng ký làm lớp quyết định gần như trơ.
- **Catalog skill làm hỏng W/en.** Cần sửa riêng trước khi xét lại `ASSISTANT_SKILL_CATALOG`, độc lập với lớp quyết định.
- **Cổng WH51 (không thực thi công cụ nào)** chấm việc đọc tệp trước khi sửa là thất bại, và chính a0 chỉ đạt 8/20. Chủ dự án nên xác nhận đây có đúng là hành vi mong muốn không trước khi giữ ngưỡng 18/20.
- **Tái dùng prefix** thấp (khoảng 0,07–0,16) ở mọi lượt. Nếu bật router lại, nên xem chi phí cache trước.

## 10. Kiểm thử phần mềm (không phải số đo model)

Mọi lệnh chạy từ worktree với `uv run --no-sync python -m pytest -p no:cacheprovider --basetemp ~/.cache/claude-pytest-<tên>`, và thư mục tạm bị xóa sau mỗi lần.

| Thời điểm | Lệnh (tệp test) | Kết quả |
|---|---|---|
| Trước kiểm tra chồng lấp | `benchmarks/tests/test_tpe2_request_identity_p4.py`, `…_p5.py`, `…_p51.py`, `test_tpe2_p51_heldout.py`, `test_tpe2_p51_runner.py`, `test_tpe2_p5_heldout.py`, `test_decision_bank_overlap.py` | 88 passed, 2 skipped (hai test P51H của `test_decision_bank_overlap.py` chờ `P51H_CHECKED_BANK_SHA256`; skip không phải chấp nhận) |
| Trước kiểm tra chồng lấp | `benchmarks/tests/test_tpe2_production_runner.py -k "digest or corpus"` | 9 passed |
| Sau phép xóa, trước lần chạy đầu | các tệp trên cùng `tests/test_decision_bank.py`, `tests/test_decision_runtime.py`, `tests/test_decision_layer.py`, `tests/test_e5_decision_encoder.py` | 261 passed, 0 skipped (hai test P51H giờ chạy thật, gồm phần cosine với mô hình cục bộ) |
| Sau phép xóa | `test_tpe2_production_runner.py -k "digest or corpus"` | 9 passed |
| Sau lần chạy cuối | `test_tpe2_request_identity_p4.py`, `…_p5.py`, `…_p51.py`, `test_tpe2_p51_heldout.py`, `test_decision_bank_overlap.py`, `tests/test_decision_bank.py` | 47 passed |
| Trước mỗi lần chạy (7 lần) | `digest_check.py` (P51H 9 nhóm × 5 nguồn, P5 36 nhóm, P4 13 nhóm, SHA bộ và cấu hình) | khớp 7/7 |

Thay đổi tệp theo dõi trong bước M, đều trước lần chạy CORE đầu tiên:
- `configs/decision/exemplars.json`: xóa máy móc 20 mục (§7.4).
- `configs/decision/decision.json`: `bank.sha256` mới (do `decision_bank_overlap --remove` ghi).
- `benchmarks/tests/test_decision_bank_overlap.py`: `P51H_CHECKED_BANK_SHA256 = "08e498c0…719e"`, đúng như ADR-211 §7.4 giao cho M.
- `tests/test_decision_bank.py`: kiểm tra kích thước tối thiểu §7.2 cộng lại các mục đã bị phép xóa lấy đi, theo từng ngôn ngữ và nhãn; thêm test ghim số mục bị xóa là 20 (894 thành 874).
- Tài liệu này.

Không có lỗi runner nào xuất hiện, nên không arm nào phải chạy lại. Ruff (`check --isolated --select E4,E7,E9,F` và `format --check`) sạch trên hai tệp test đã sửa.

## 11. Giới hạn

- Mỗi ô ngôn ngữ của P51H và dev có n = 10 hoặc 15, nên khoảng Wilson rộng (ví dụ 6/10 là [0,31; 0,83]). Các cổng trượt ở đây thường trượt xa ngưỡng (SH51 12 so với 17, WH51 5 so với 18), nên kết luận không phụ thuộc vào độ rộng đó.
- CORE là stack trực tiếp của chủ dự án. Tải khác trên máy (`MemAvailable` giảm khoảng 8 GiB từ lần chạy đầu) có thể làm nhiễu độ trễ giữa các arm. Độ trễ của chính lớp quyết định được đo trong tiến trình và không chịu nhiễu này.
- Proxy tái dùng prefix là proxy (§13.1), không phải số đo của slot.
- Các lần chạy tầng và 540 của mỗi arm là hai tiến trình riêng, mỗi tiến trình nạp runtime mới. Request không đổi, nhưng thứ tự ca khác thứ tự một lệnh của §13.5, nên trạng thái cache CORE giữa các ca có thể khác.
