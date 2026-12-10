# P5.1 (ADR-211): hiệu chỉnh ngưỡng lớp quyết định — 2026-12-10

Đây là **phép phát lại phần mềm** trên dev được phép (ADR-211 §9.1, §9.2). Nó cho biết công cụ nào **được offer** ở bước 0, không cho biết model có gọi công cụ đó hay không. Không request nào tới CORE. Không tập held-out nào được đọc: P5 held-out, P4 held-out và P51H đều không dùng. Số dev là số **trong mẫu** (§9.4), không phải bằng chứng chấp nhận.

## 1. Lệnh và đầu vào

```
uv run --no-sync python -m benchmarks.scripts.decision_bank_overlap --against registered --output <ngoài git>/overlap.json
uv run --no-sync python -m benchmarks.scripts.decision_calibrate --model e5-small-int8 --output <ngoài git>/calibration.json --write-config
```

| Mục | Giá trị |
|---|---|
| Mô hình | `e5-small-int8` (CPU, ONNX Runtime, 2 luồng), fingerprint encoder `7642067a…3476` |
| Bộ exemplar | `configs/decision/exemplars.json`, 894 mục (vi 446, en 448), SHA-256 `dcb95241c118e20b2ed777aaaadae153cb46d3b28fd63e6ca022e5879b2a783f` |
| Cấu hình | `configs/decision/decision.json`, `config_sha256` `64caace56f5535e428645809a8491f2c3850e4a81a2ac3f6dedbda625b2b84aa` |
| Kết quả hiệu chỉnh | `calibration.json` (ngoài git), SHA-256 `7849725ecf6dc4fe3aa601fa64e73d4b32a0d9a95f39f693c4d0a4e41a5db91c` (ghi vào `calibration.result_sha256`) |
| Ca phát lại | 740: 540 ca `N S I M A R J L F W C G R2 T` và 200 ca dev P5 `SK SN SJ NL NLN TF TN`; cấu hình như arm e (`--skills fixture --transform`) |
| Lưới | §9.3 đầy đủ: k ∈ {5, 10, 15}, T ∈ {0,01; 0,02; 0,05}, nhóm và tệp accept 0,50–0,90, margin 0,10–0,50, skill accept 0,80–0,92, margin 0,00–0,05 (4 605 822 điểm) |

Cách tính: với mỗi (k, T), mỗi ca được chạy qua `decide()` cho cả 8 tổ hợp chấp nhận/không của ba đầu, áp `Decision` vào registry của runner và đọc catalog bước 0. Sau đó mọi bộ ngưỡng được đánh giá bằng phép tra. 50 ứng viên tốt nhất được phát lại **chính xác** qua `DecisionRuntime.decide_sync` (encoder thật, đúng đường production), và ứng viên đầu tiên đạt mọi ràng buộc được chọn.

## 2. Tham số chọn (luật §9.3)

| Tham số | Giá trị |
|---|---|
| k, T | 5; 0,02 |
| Đầu nhóm accept / margin | 0,90 / 0,50 |
| Đầu tệp accept / margin | 0,90 / 0,50 |
| Đầu skill accept / margin | 0,92 / 0,05 |

**Hàm mục tiêu suy biến.** Có 690 120 điểm thỏa mọi ràng buộc, nhưng giá trị mục tiêu của tất cả đều bằng 0. Nguyên nhân là kích hoạt skill SK (route skill do đầu skill quyết định) bằng 0/10 ở mọi điểm khả thi. Cosine của câu SN (gần giống skill nhưng không được kích hoạt) tới thẻ skill **cao hơn** câu SK: SN en cao nhất 0,892, SK cao nhất 0,874. Vì vậy mọi ngưỡng skill cho SK > 0 đều làm SN vượt 1/10. e5-base cho cùng hình ảnh (SN en 0,873 so với SK vi 0,864, chẩn đoán riêng, không chạy lưới). Khi mọi điểm hòa ở 0, luật hòa đã đăng ký (accept lớn hơn, margin lớn hơn, k nhỏ hơn, T nhỏ hơn) chọn ngưỡng bảo thủ nhất. Theo §9.3, e5-base chỉ được thử khi **không** điểm nào thỏa ràng buộc. Ở đây ràng buộc thỏa được, nên không chạy lưới e5-base.

## 3. Ràng buộc và mục tiêu (phát lại chính xác, tham số chọn)

| Mục | Regex thuần | Tham số chọn | Giới hạn |
|---|---|---|---|
| 1. NLN: công cụ tạo do lớp quyết định thêm, vi / en | 0/15 / 0/15 | 0/15 / 0/15 | ≤ 1 mỗi ngôn ngữ |
| 2. SN: kích hoạt skill, vi / en | 0/10 / 0/10 | 0/10 / 0/10 | ≤ 1 mỗi ngôn ngữ |
| 3. TN: transform do lớp quyết định thêm, vi / en | 0 / 0 | 0 / 0 | ≤ 1 mỗi ngôn ngữ |
| 3. TN: công cụ tạo thêm; công cụ tạo kỳ vọng bị rút | 0; 0 | 0; 0 | = 0 |
| 4. 540: nhóm khác `none` ở N S I M A R J L F W R2 | 0 | 0 | ≤ 5 |
| 4. W: không `overwrite` hoặc có công cụ tạo được offer | 40/40 (regex không có quyết định) | 0/40 | 0 |
| 4. C, G, T: công cụ kỳ vọng bị mất | 0 | 0 | 0 |
| 5. Thời gian quyết định p50 / p95 (CPU, không router) | — | 2,1 ms / 3,1 ms | p95 ≤ 50 ms |
| NL offered-recall vi / en | 27/40 / 30/40 | 33/40 / 31/40 | mục tiêu |
| TF offered-recall vi / en | 7/10 / 7/10 | 7/10 / 8/10 | mục tiêu |
| SK kích hoạt (route skill) vi / en | 0/10 / 0/10 | 0/10 / 0/10 | mục tiêu |

Ở tham số chọn, lớp quyết định thêm công cụ vào catalog bước 0 ở NL (`image.generate` 3, `deck.create_pptx` 2, `doc.create_docx` 1, `sheet.create_xlsx` 1) và TF (`file.convert` 1). Nó không rút công cụ nào khỏi một ca dev ngoài W: ở W, quy tắc cấu trúc cho `file_op = overwrite`, và catalog không có công cụ tạo nào. Nhóm được chọn khác `none`: C `document:xlsx` 6/40, G `image` 10/20 (công cụ đã có sẵn từ regex), NL 25/80, TF 15/20, TN `edit_docx` 1/20. Các nhóm của C/G/TN không đổi catalog.

**Tỉ lệ `uncertain`** (ước lượng số lượt arm h sẽ hỏi router): 540 ca 3,15 %, dev P5 14,0 %. Giai đoạn: `knn` 684, `rule` 56.

## 4. Chẩn đoán ngoài luật (để chủ dự án quyết)

Nếu bỏ SK khỏi hàm mục tiêu (cực đại min của NL và TF vi/en, cùng ràng buộc và luật hòa), điểm tốt nhất là k = 5, T = 0,02, nhóm 0,85/0,50, tệp 0,55/0,30, skill 0,92/0,05. Phát lại chính xác cho: NL 33/40 và 33/40, TF 9/10 và 9/10, NLN thêm công cụ tạo vi 1/15, các ràng buộc khác đạt, `uncertain` 540 ca 2,96 % và dev 7,5 %. Cấu hình này **không** được ghi vào `decision.json`, vì nó không theo luật đã đăng ký. Đổi sang nó cần chủ dự án duyệt trước bước M.

## 5. Chồng lấp bộ exemplar (§7.4, so với mọi tập đã đăng ký)

Kết quả: 0 vi phạm (trùng chính xác, Jaccard ≥ 0,6, cosine query e5 ≥ 0,92). Sau lần kiểm tra đầu, 147 câu vi phạm đã bị bỏ, và các câu mới được viết bù để giữ kích thước tối thiểu §7.2. Phân bố cosine lớn nhất của mỗi prompt tới bộ:

| Tập | p50 | p95 | max |
|---|---|---|---|
| corpus (440) | 0,8549 | 0,8887 | 0,9164 |
| context_first (I3/N3 lượt đầu) | 0,8432 | 0,8839 | 0,9075 |
| create (60) | 0,8565 | 0,8970 | 0,9188 |
| extra (240) | 0,8505 | 0,8827 | 0,9148 |
| p4 (150) | 0,8619 | 0,8989 | 0,9191 |
| p4_heldout (60) | 0,8464 | 0,8813 | 0,9169 |
| p5 (200) | 0,8789 | 0,9096 | 0,9195 |
| p5_heldout (80) | 0,8603 | 0,8958 | 0,9190 |

P51H chưa được so: việc đó là bước 13.3.3 của M, sau khi W đăng ký.

## 6. Hồi quy P4 dev (chỉ báo cáo, sau khi chốt tham số)

150 ca `X XF P XJ XN XFI`. Nhóm khác `none`: P `document:pptx` 10 và `document:pdf` 1, X `compute` 7, XJ `compute` 4, XF `document:csv` 2. Công cụ thêm vào catalog chỉ có `file.create_csv` ở 2 ca XF: các ca này có CSV kept, đầu tệp không chấp nhận một thao tác nguồn, và đầu nhóm chọn `document:csv`. Không công cụ nào bị rút, và không ca nào có `withheld_create`. M nên theo dõi `create_unrequested` ở XF khi đo.

## 7. Tài nguyên (tiến trình đơn, CPU)

`DecisionRuntime` thật với cấu hình trên: từ `start()` tới `ready` mất 2,46 s (mã hóa 894 câu bộ exemplar, mỗi câu một lần chạy, không padding). RSS tăng 448 MiB. Giới hạn §13.4.8 là 10 s và 600 MiB.

## 8. Ghi chú kỹ thuật

- **Encoder mã hóa từng câu riêng, không padding.** Lúc kiểm thử, mô hình int8 cho vector khác nhau khi cùng một câu nằm trong lô có padding: cosine khoảng 0,995 so với chạy riêng, vì lượng tử hóa kích hoạt theo tensor. Vì vậy vector bộ exemplar, vector phát lại và vector lượt production đều được mã hóa từng câu một. Khi đó vector của một câu chỉ phụ thuộc vào chính câu đó. Fingerprint encoder ghi phiên bản `e5-decision-v2-unpadded`.
- **Sửa theo review sau hiệu chỉnh (2026-12-10, trước bước 13.3.3 của ADR-211).** Heuristic `overwrite_intent` được thu về đúng danh sách ADR-211 §6.2 và có thêm bảo vệ phủ định và bảo vệ "in place"; `user_words` được viết lại thành tuyến tính; đầu skill không bao giờ chấp nhận một thẻ đơn lẻ; encoder cắt văn bản quá 32 KiB thành phần đầu và phần cuối thay vì từ chối. Không lần hiệu chỉnh nào được chạy lại, vì đầu vào của phép phát lại không đổi: trên mọi văn bản `prompt_for` của 1 070 ca đã đăng ký (gồm 740 ca hiệu chỉnh), `overwrite_intent`, `deliberate_intent`, `short_reply` và `user_words` cho cùng kết quả như trước; mọi ca hiệu chỉnh và hồi quy có 8 hoặc 9 thẻ skill; mọi văn bản đều dưới 32 KiB. Ba câu exemplar (`vi-0291`, `vi-0304`, `vi-0436`) không còn khớp regex ghi đè, nhưng câu exemplar chỉ là đầu vào kNN. Digest heuristic `heuristics_sha256()` = `883ef83c18ee4ba7cbdd6bede4d02d58fedb7c63ae21d6788c28685409b57284`. Fingerprint encoder đổi thành `1c738218…358b` (phiên bản `e5-decision-v3-bounded`, thêm `max_text_bytes`); vector của văn bản ≤ 32 KiB giữ nguyên từng byte, nên `calibration.json` với fingerprint `7642067a…3476` vẫn mô tả đúng các vector đã dùng.
- **Đầu skill không tách được SK với SN ở mức bi-encoder** (mục 2). Kích hoạt skill vẫn có đường riêng qua catalog (`skill.load` do model chọn). Đầu skill của lớp quyết định giữ ngưỡng 0,92/0,05, nên trên dev nó không kích hoạt skill nào.
