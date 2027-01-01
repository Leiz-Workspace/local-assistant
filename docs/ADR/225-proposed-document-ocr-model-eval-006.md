# ADR-225: Đánh giá OCR tài liệu MODEL-EVAL-006 (OvisOCR3, Nemotron-3.5-Parse, CORE VLM, Tesseract) và khung chọn engine OCR-2

**Ngày:** 2026-12-17

**Trạng thái:** Đề xuất. Phần đánh giá là code benchmark offline. Khung OCR-2 nằm sau `ASSISTANT_OCR_ENGINE`, mặc định `core_vlm`, chưa nối vào route nào của sản phẩm. Bản đăng ký vòng r1 (§3 đến §8) được khóa lần đầu trong commit đầu của nhánh `bench/ocr-eval-ovisocr3`. Sau review ngày 2026-12-17 (bộ chấm có thể báo đạt khi thiếu bằng chứng), bản đăng ký được **làm lại** trong commit thứ hai, ~~vẫn trước mọi lần chạy đo thật~~: các điểm đổi ghi ở §8.1. **Đính chính 2026-12-18:** câu gạch là sai; một lần chạy 5 arm đã được làm trên bản đăng ký đầu (`2cd1f49`) lúc 23:03–23:22 +0700 ngày 2026-12-17, trước commit đăng ký lại, và không có `report.json` hay ghi chép chấm nào (§8.2). Chỉ bản đăng ký mới có hiệu lực, và lần chạy chính thức là lần chạy mới r1b ở §8.2. Kết quả ghi ở §9. **Cập nhật 2026-12-19:** r1b đã chạy ở commit `a6deacb`; cả ba ứng viên `fail`, giữ A2 (CORE VLM), không đổi model OCR (§9).

**Gốc:** `production` `d193eb0`.

**Liên quan:** ADR-029, ADR-087 (OCR native và đánh giá chất lượng CORE; yêu cầu bằng chứng MODEL-EVAL-006 trước khi thay engine), ADR-085/086 (ảnh trong chat), ADR-089 (golden ảnh, bảng), ADR-204 (worker GPU theo job), `docs/NEMOTRON_PARSE_OCR_BENCH_2026-12-08.md`. Gói kế hoạch: OCR-1 (đánh giá này), OCR-2 (đổi engine, cần chủ dự án duyệt), INFRA-2 (lease GPU ngắn).

---

## 1. Bối cảnh

- Đường OCR hiện tại:
  - Ảnh và trang PDF quét trong chat luôn đi qua CORE vision (Qwen3.5-9B Q6_K + mmproj-bf16), tối đa `MAX_VLM_PAGES = 4` trang mỗi tệp, hạn 45 s mỗi trang (100 s từ 2026-12-27, §14), đầu ra JSON `{text, tables, uncertain_regions}` có schema chặt (`apps/api/services/vision_ocr.py`).
  - Chế độ `auto`/`ocr` dùng Tesseract `vie+eng` (mặc định từ 2026-12-08).
  - Chưa có model OCR riêng nào trong sản phẩm.
- Bench 2026-12-08 (9 trang tổng hợp, 575 từ có dấu, 3 bảng): Nemotron `full` CER 0.0018, dấu đúng 570/575; CORE 0.0021, 571/575; Tesseract `vie+eng` 0.0583, 540/575. Bộ này đã bão hòa nên không tách được hai bên dẫn đầu.
- Ứng viên mới, theo nghiên cứu ngày 2026-12-17 (đã kiểm chéo):
  - `ATH-MaaS/OvisOCR3`: 0.85B, kiến trúc Qwen3.5, Apache-2.0. MDPBench tiếng Việt 90.54 (bảng 17 của báo cáo PaddleOCR-VL-1.8, tức đối thủ báo cáo), cao nhất trong nhóm model mở. Cùng họ `qwen35` + `qwen3vl_merger` với CORE nên chạy được trên llama.cpp đã pin.
  - Cùng nguồn đó cho thấy OvisOCR3 chỉ đạt TEDS 87.08 trên bảng khó, thấp hơn vài model khác. Vì vậy gate bảng là rủi ro thật.
  - Các con số VI trích từ bài MDPBench trong nghiên cứu ban đầu bị lệch một cột (thực ra là điểm tiếng Bồ Đào Nha). Giá trị đúng: Qwen3.5-9B 74.0, olmOCR2 84.0, dots.mocr 79.9. Thứ tự khuyến nghị không đổi.
- Mọi con số trên đều do bên ngoài công bố. ADR-087 yêu cầu bằng chứng đo tại máy này trước khi thay engine.

## 2. Quyết định

1. Chạy MODEL-EVAL-006 theo vòng. **Vòng r1** (ADR này) là vòng sàng lọc trên corpus tổng hợp, sinh tất định, không có tài liệu của chủ dự án. Vòng này đo cả chất lượng lượng tử hóa GGUF so với BF16.
2. Đạt r1 chỉ có nghĩa là ứng viên **được vào vòng r2**: tài liệu tiếng Việt thật (≥ 100 trang có đồng ý, giữ riêng tư) cộng phần `vi` công khai của MDPBench. Vòng r2 cần chủ dự án đồng ý về corpus riêng (quyết định 11 của kế hoạch) và được đăng ký riêng.
3. Đổi engine (OCR-2) chỉ sau khi r2 đạt và chủ dự án duyệt. ADR này chỉ thêm khung chọn engine sau cờ (§10), mặc định giữ nguyên hành vi.
4. Trượt r1 thì ứng viên dừng ở vòng này. Không chỉnh prompt hay tham số rồi chạy lại trong cùng vòng.

## 3. Corpus vòng r1

- Mã: `benchmarks/ocr_eval/corpus.py`, `ROUND = "r1"`, `SEED = 22501`, `LEGACY_SEED = 7`.
- Lệnh tạo: `python benchmarks/scripts/ocr_eval_r1.py corpus <thư mục rỗng>`.
- **SHA-256 ground truth** (id, phần, loại, chữ và bảng; không phụ thuộc byte ảnh): `e8eb26d292efff469d1aa3b36e1accc375759183bb3de5d165bfc95c3b180777`. Test `test_truth_digest_is_registered` ghim giá trị này.
- `cases.json` ghi SHA-256 từng ảnh, phiên bản numpy/Pillow và SHA-256 các font. Runner kiểm lại mọi ảnh trước mỗi arm và từ chối chấm đầu ra của corpus khác.
- Tổng 23 trang. Mọi trang ≤ 2048 px mỗi cạnh và ≤ 4 MP, đúng giới hạn raster của sản phẩm.

| Phần | id | Loại | Nội dung |
|---|---|---|---|
| L | 01 đến 09 | đoạn văn, điều khoản, hóa đơn, bảng, chữ nhỏ, scan nhiễu, bảng scan, fixture `table-vie.png` | 9 trang của bench 2026-12-08, sinh lại **trùng byte** (đã so SHA-256 với dữ liệu cũ) |
| X | 10 | `table_merged` | bảng điểm có ô gộp hàng (`Tổ 1`, `Tổ 2`) và gộp cột (`Điểm học kỳ`, `Trung bình`) |
| X | 11 | `table_merged_scan` | bảng tài chính hai tầng tiêu đề (`Quý 3`/`Quý 4` gộp 2 cột, ô trống, hàng ghi chú gộp 5 cột), scan nhiễu |
| X | 12, 13 | `multi_column`, `multi_column_scan` | tiêu đề ngang trang và hai cột; ground truth đọc hết cột trái rồi mới sang cột phải |
| X | 14, 15 | `phone_photo`, `phone_photo_table` | ảnh chụp kiểu điện thoại: trang trên nền bàn, phối cảnh, sáng không đều, bóng, mờ, nhiễu, JPEG |
| X | 16, 17, 18 | `diacritics`, `diacritics_scan` | chữ dày dấu (Quỳnh, nghịch ngợm, ụ, ổi Lỗ…), chữ in hoa có dấu (ĐIỀU KHOẢN, CỘNG HÒA…), chữ nhỏ 14 px bị scan |
| X | 19 | `skew` | xoay 4.5° |
| X | 20 | `faded` | bản photocopy nhạt, mực xám |
| X | 21, 22, 23 | `blank` | trang trắng tinh, trang trắng scan (nhiễu, nếp gấp, bóng lỗ đục), trang trắng chụp điện thoại |

Tổng 20 trang có chữ và 3 trang trắng; 6 trang có bảng (2 bảng gộp ô).

## 4. Chỉ số

Mã: `benchmarks/ocr_eval/metrics.py`, đọc bảng bằng `src/application/services/ocr_markup.py`. Không gọi model, không dùng gói ngoài.

### 4.1 Chữ

- Chuẩn hóa và bỏ markup giữ nguyên luật 2026-12-08: NFC, casefold, gộp khoảng trắng, bỏ token điều khiển/tọa độ của Nemotron, LaTeX `tabular`, `|`, `#`, `**`. Thêm: Markdown/HTML của OvisOCR3 được làm phẳng, mỗi hàng bảng thành một dòng, thẻ `<img>` bị bỏ.
- Đầu ra JSON sản phẩm của CORE: chấm trường `text`. Các hàng của `tables` chỉ được nối thêm khi `text` chứa chưa tới một nửa số ô, để một trang không bị chấm hai lần. `uncertain_regions` không được chấm.
- **CER** (edit ký tự / số ký tự ground truth), **CER bỏ dấu**, **WER** (edit từ / số từ) đều tính ở mức corpus: tổng edit chia tổng độ dài, trên các trang có chữ.
- **Dấu đúng (từ)**: luật 2026-12-08, căn hàng theo dạng bỏ dấu, từ không căn được tính là sai.
- **Word F1 không theo thứ tự**: tách lỗi thứ tự đọc (trang nhiều cột) khỏi lỗi nhận dạng. Chỉ để báo cáo, không phải gate.
- Kiểm hồi quy: chấm lại đầu ra thô của bench 2026-12-08 (4 hệ, 36 cặp hệ/trang) bằng mã mới cho CER, số từ đúng dấu, `grid` và `cells_found` trùng khớp hoàn toàn với `scores.json` cũ.

### 4.2 Bảng

- **TEDS** và **TEDS-struct** (Zhang-Shasha trên cây `table/tr/td`, nhãn `td` mang rowspan/colspan, đổi tên ô có giá trị bằng edit chuẩn hóa của nội dung; struct bỏ qua nội dung). Lấy bảng dự đoán khớp nhất với ground truth; không có bảng thì được 0.
- Đọc bảng từ HTML (có span), LaTeX `tabular` (`\multirow`, `\multicolumn`), JSON `tables` của CORE (không có span) hoặc dòng `|`.
- **TEDS dạng sản phẩm** (`teds_product`, `teds_struct_product`) là số dùng cho gate G2. Sản phẩm lưu bảng trong `VisionResult.tables`, là lưới không có span, nên mọi arm được chấm ở đúng dạng đó trước khi so với ground truth (ground truth vẫn có span):
  - CORE (`core_json`): bảng giữ nguyên, vì đó đã là dạng sản phẩm.
  - OvisOCR3 (`markdown_html`): đi qua đúng hàm `ocr_engine.markup_to_vision` của OCR-2. Bảng dạng `|` trong Markdown không thành bảng ở sản phẩm, nên ở đây cũng không được tính.
  - Định dạng khác (Nemotron, Tesseract): cùng luật đó, tức trải span lên lưới, vị trí bị span chiếm để chuỗi rỗng, bỏ hàng rỗng.
  - Lý do: CORE không biểu diễn được ô gộp. Trên hai bảng gộp ô, một câu trả lời CORE hoàn hảo chỉ đạt 0.698 và 0.757, còn HTML có span hoàn hảo đạt 1.0. Nhưng HTML đó sau `markup_to_vision` cũng chỉ còn 0.698 và 0.757. Nếu chấm TEDS có span thì G2 cộng cho ứng viên một lợi thế mà sản phẩm không giao được (khoảng +0.09 TEDS trung bình trên 6 trang bảng). Test `test_g2_scores_every_arm_in_the_span_free_product_shape` ghim điều này.
- TEDS có span (`teds`, `teds_struct`) vẫn được báo cáo nhưng không phải gate. Nó cho biết model đọc ô gộp tốt đến đâu, hữu ích nếu sau này hợp đồng `VisionResult` có span.
- Báo cáo thêm `grid` (luật 2026-12-08, sau khi trải span lên lưới) và `cells_found`.

### 4.3 Rỗng và bịa

- Trang có chữ: **rỗng** khi đầu ra không còn chữ cái hay chữ số nào. **Bịa** khi có ít nhất `INVENTED_SPAN_WORDS = 5` từ liền nhau mà dạng bỏ dấu không xuất hiện trong ground truth, hoặc khi đầu ra dài hơn `RUNAWAY_RATIO = 1.5` lần ground truth (vòng lặp lặp lại).
- Trang trắng: có bất kỳ chữ cái hay chữ số nào là **bịa**.
- Lỗi lúc chạy (HTTP, timeout, OOM) hoặc trang thiếu được chấm như đầu ra rỗng.
- `errors` đếm lỗi lúc chạy ở **mọi** lần lặp đã đăng ký (3 × 23 = 69 request), không chỉ lần 0. `missing_rows` đếm các cặp (trang, lần lặp) không có trong tệp đầu ra. `errors_rep0` chỉ để báo cáo.

### 4.4 Độ trễ và tài nguyên

- Latency là thời gian wall của một request (HTTP round-trip cho CORE và llama-server; `generate` cho Transformers; tiến trình `tesseract` cho Tesseract).
- Mỗi arm chạy 3 lần lặp. Chất lượng chấm trên lần 0. Latency p50/p95 (nearest-rank) và max lấy trên mọi lần lặp thành công. Báo cáo số trang cho đầu ra giống nhau ở cả 3 lần.
- p95 chỉ được dùng cho gate khi đủ mẫu: `latency_n` phải bằng 69 ở cả ứng viên lẫn A2. Một request lỗi bị loại khỏi danh sách latency nên sẽ làm p95 đẹp hơn thực tế. Vì vậy thiếu mẫu thì G4 chưa kết luận, còn chính lỗi đó làm G3 trượt.
- Server mới khởi động được gửi một request khởi động trên một trang cố định không thuộc corpus. Request này không được chấm và ghi riêng là `warmup_s`. Thời gian nạp (`load_s`, từ `docker run` đến khi alias trả lời) cũng ghi riêng.
- VRAM đỉnh của tiến trình arm (nvidia-smi, 0.2 s một lần, theo PID host của container hoặc của tiến trình worker), VRAM đỉnh toàn GPU và RSS đỉnh (worker Transformers).
- Đo VRAM không được mặc định là đạt. Đỉnh của arm chỉ được ghi khi ít nhất một mẫu thật sự thấy PID của arm (`vram_matched_samples > 0`). Nếu nvidia-smi lỗi, `docker top` không trả PID, hoặc không PID nào khớp, thì đỉnh là `null` chứ không phải 0, và G5 chưa kết luận.

## 5. Các arm

Mọi arm nhận cùng một PNG RGB cho mỗi trang (giải mã tệp trang rồi mã hóa lại PNG), đúng dạng raster mà sản phẩm gửi.

| Arm | Engine | Cấu hình |
|---|---|---|
| A1 `tesseract_vie_eng` | Tesseract 5 | `-l vie+eng --psm 3`, CPU |
| A2 `core_vlm_product` (**tham chiếu**) | CORE live `qwen3.5-9b-core` | đúng body mà `transcribe_image` gửi: prompt hệ thống và schema JSON chặt của sản phẩm, `max_tokens 1024`, `temperature 0`, `seed 7`, thinking tắt. Test so body này với request thật của `transcribe_image`. Mỗi request chờ CORE rảnh (`/slots`, tối đa 120 s). |
| A3 `core_vlm_legacy` | CORE live | prompt chép văn bản của 2026-12-08, `max_tokens 2048`. Chỉ để nối tiếp với bench cũ, không phải tham chiếu gate. |
| A4 `ovisocr3_q8` (**ứng viên chính**) | llama.cpp pin `local-assistant/llama-cuda:5c8854fd8` | `prithivMLmods/ATH-MaaS-OvisOCR3-GGUF` @`c29551652e828085ca1e892092f1319dbee22d2f`: `OvisOCR3.Q8_0.gguf` (sha256 `99e111bc…13590a5`) + `OvisOCR3.mmproj-bf16.gguf` (`b75172bc…d281ec`) |
| A5 `ovisocr3_q6` | như A4 | `OvisOCR3.Q6_K.gguf` (`ab439223…faca8baf`) + cùng mmproj |
| A6 `ovisocr3_bf16` (tham chiếu lượng tử hóa) | Transformers 5.14.1, torch 2.11.0, BF16 GPU | `ATH-MaaS/OvisOCR3` @`5836ee09721235682afe7229595b688e7ba750bb`, greedy, `max_new_tokens 4096` |
| A7 `nemotron_full` | Transformers 5.14.1, BF16 GPU | `nvidia/Nemotron-3.5-Parse` @`b2df0e5fcedd292f502e92255d5d3db5b8070685` (sha256 `81dd7609…aac787e9`), chỉ prompt `full`, `repetition_penalty 1.1`, `max_new_tokens 4096` |

Chi tiết các arm OvisOCR3:

- Prompt là tệp chính thức `prompts/document_markdown.txt` của repo gốc (sha256 `dbf31d5899a86047ce0cd4d0d12cdc5616df1bea5d9a600b823098442c32997c`): Markdown, bảng HTML, hình thành thẻ `<img>`. Request gửi ảnh trước rồi tới prompt, `temperature 0`, `top_k 1`, `seed 7`, `max_tokens 4096`, thinking tắt (template mặc định chèn khối think rỗng).
- Kiến trúc: GGUF khai báo `general.architecture = qwen35`, mmproj `clip.projector_type = qwen3vl_merger`, đúng cặp mà bản pin đang chạy cho CORE. Không cần image hay bản build mới.
- llama-server thứ hai chạy theo yêu cầu, do runner khởi động và gỡ:

  ```
  docker run --rm -d --name aevra-ocr-eval-<arm> --gpus all --network host --read-only \
    --tmpfs /tmp:size=64m,mode=1777 --cap-drop ALL --security-opt no-new-privileges:true \
    --user 1000:1000 --pids-limit 256 -v <ovisocr3-gguf>:/models:ro \
    --entrypoint /opt/llama.cpp/build/bin/llama-server local-assistant/llama-cuda:5c8854fd8 \
    --model /models/<gguf> --mmproj /models/OvisOCR3.mmproj-bf16.gguf --alias ovisocr3-q8|q6 \
    --host 127.0.0.1 --port 18091 --n-gpu-layers 99 --ctx-size 8192 --parallel 1 --temp 0 \
    --image-min-tokens 64 --image-max-tokens 4096 --reasoning off --threads 2 --threads-batch 2 \
    --threads-http 2 --offline --no-webui
  ```

  Server chỉ nghe trên loopback, model mount chỉ đọc, `--offline`. Container bị `docker rm -f` ở mọi đường thoát (xong, lỗi, Ctrl-C). Runner từ chối chạy nếu đã có container cùng tên hay cổng đang bận. Trước khi khởi động, runner kiểm kích thước và SHA-256 của GGUF theo `MANIFEST.json`.
- Tiền xử lý ảnh: model gốc dùng `min_pixels 65536` (64 token) và `max_pixels 16777216`. `--image-min-tokens 64` và `--image-max-tokens 4096` (4.19 MP, trên giới hạn 4 MP của raster sản phẩm) giữ llama.cpp không thu nhỏ trang nào. Đối chiếu: `usage.prompt_tokens` ở lần 0 của A4/A5 phải bằng số `input_ids` của A6 (worker ghi vào `usage.prompt_tokens`) cho từng trang. Bộ chấm làm phép so này (`score.preprocessing_mismatch`). Trang nào lệch, hoặc thiếu số token ở một trong hai bên, thì được liệt kê trong `reasons` kèm cặp giá trị, và G7 chưa kết luận.
- Mạng của container: container dùng `--network host`, giống compose của CORE. llama-server chỉ bind `127.0.0.1`. Như vậy tiến trình trong container dùng chung namespace mạng của máy: nó có thể ra ngoài và có thể chạm tới mọi dịch vụ đang nghe trên loopback (Postgres, Vault, Qdrant), trong khi nó đọc một GGUF do cộng đồng chuyển đổi. Rủi ro còn lại được chặn bằng các lớp sau, và được chấp nhận cho r1:
  - GGUF và mmproj bị kiểm kích thước và SHA-256 theo `MANIFEST.json` (repo và revision đã ghim) trước khi khởi động;
  - `--offline`, rootfs chỉ đọc, model mount chỉ đọc, `--cap-drop ALL`, `no-new-privileges`, user 1000 không phải root, `--pids-limit 256`;
  - các dịch vụ loopback đều cần thông tin xác thực, và container không mount secret nào.
  
  Worker phục vụ thật của OCR-2 phải dùng mạng bridge riêng không NAT ra ngoài (`com.docker.network.bridge.enable_ip_masquerade=false`, `-p 127.0.0.1:<port>:<port>`). Việc này không làm trong r1 vì đường mạng đó chưa được thử trên máy này, và r1 không được dùng GPU hay container ngoài cửa sổ của orchestrator.
- Nếu chính lệnh `docker run` bị lỗi, quá hạn 120 s hoặc bị Ctrl-C, runner vẫn `docker rm -f` theo tên. Tên đó đã được kiểm là chưa tồn tại ngay trước đó, nên container bị xóa chỉ có thể là container của lần chạy này.
- Hai arm Transformers chạy trong venv đã pin của bench 2026-12-08 (`~/.cache/aevra-nemotron-bench/venv`, phiên bản ghi ở đầu `hf_worker.py` theo PEP 723), offline, không nạp mã repo app. VRAM bị chặn bằng `set_per_process_memory_fraction` ở 4096 MiB.
- Nemotron chạy với `trust_remote_code`. Vì vậy `hf_worker.NEMOTRON_FILES` ghim SHA-256 của mọi tệp mà loader đọc hoặc thực thi: trọng số, config, tokenizer, `chat_template.jinja` và 7 tệp `.py` cấp gốc. Trước khi lấy SHA-256, từng tệp trên đĩa đã được so với git blob id mà hub ghi cho revision `b2df0e5` (`.cache/huggingface/download/*.metadata`), và cả 15 tệp đều khớp. Đây là đúng revision mà mã đã được review ngày 2026-12-08. Worker từ chối nạp nếu có tệp lệch, thiếu, hoặc có tệp `.py` cấp gốc chưa được review (ngoài `run_transformers_inference.py`, là script ví dụ không bị nạp).

## 6. Quy tắc tài nguyên

- Không dừng, restart hay đổi cấu hình stack live (aevra-stack, container `aevra-llama`, `aevra-app-core`), CI runner, Qdrant, Postgres hay Vault.
- Arm GPU chỉ được khởi động cạnh CORE khi `nvidia-smi` báo còn trống **≥ 6144 MiB** ngay lúc đó. Ngân sách riêng của mỗi arm là **≤ 4096 MiB**. Không đạt thì runner thoát mã 3 và để arm đó cho cửa sổ độc quyền của orchestrator, với đúng lệnh ở §8.
- Arm CORE dùng CORE đang chạy, không tốn thêm VRAM. Mỗi request chờ CORE rảnh. Nếu có phiên khác đang đo trên CORE thì phải nhắn trước (bài học r1 của ADR-222).
- Điều kiện đo của r1 là C1: CORE thường trú và rảnh, voice tắt. Hai điều kiện C2 (chat chạy đồng thời) và C3 (voice thường trú) cần cửa sổ bảo trì, thuộc r2 hoặc cửa sổ orchestrator. Chúng không phải gate của r1.

## 7. Gate (ứng viên so với A2)

Áp cho `ovisocr3_q8`, `ovisocr3_q6`, `nemotron_full`. Giá trị thiếu thì gate đó **chưa kết luận**, không tính là đạt.

| Gate | Điều kiện đạt |
|---|---|
| G1 dấu | dấu đúng (corpus) ≥ của A2 − 0.5 điểm phần trăm |
| G2 bảng | TEDS **dạng sản phẩm** trung bình ≥ của A2 **và** TEDS-struct dạng sản phẩm trung bình ≥ của A2 (trên 6 trang bảng, §4.2) |
| G3 rỗng/bịa | 0 lỗi lúc chạy ở cả 3 lần lặp, 0 trang thiếu, 0 trang có chữ bị rỗng, 0 trang bịa (kể cả 3 trang trắng) |
| G4 latency | p95 < p95 của A2, với đủ 69 mẫu thành công ở cả hai arm |
| G5 VRAM | VRAM đỉnh **đã quan sát được** của tiến trình arm ≤ 2560 MiB |
| G6 CER | CER corpus ≤ CER của A2 + 0.5 điểm phần trăm |
| G7 lượng tử hóa (chỉ A4, A5) | dấu đúng ≥ của A6 − 0.5 điểm phần trăm **và** CER ≤ của A6 + 0.5 điểm phần trăm |

- Kết luận cho mỗi ứng viên: `pass_r1` khi mọi gate đạt; `fail` khi có gate trượt; `not_concluded` khi có gate thiếu dữ liệu. Lý do thiếu được ghi trong `reasons` của báo cáo.
- Tham chiếu phải đầy đủ thì mới đặt được ngưỡng. A2 có lỗi lúc chạy hoặc thiếu dòng (bất kỳ lần lặp nào) thì G1, G2, G4, G6 chưa kết luận, vì một tham chiếu hỏng sẽ hạ ngưỡng cho ứng viên. Tương tự, A6 có lỗi hoặc thiếu dòng (ví dụ OOM dưới giới hạn 4096 MiB) thì G7 chưa kết luận.
- G7 còn cần phép đối chiếu tiền xử lý ở §5 khớp ở mọi trang.
- Ứng viên thiếu dòng ở lần lặp 1 hoặc 2 mà không có lỗi nào khác thì G3 chưa kết luận. Thiếu trang ở lần 0 vẫn làm G3 trượt.
- Ứng viên OCR-2 phải là đúng bản sẽ phục vụ (GGUF qua llama.cpp). A6 chỉ là thước đo lượng tử hóa, không phải ứng viên.
- Nếu A4 trượt G7 mà A5 đạt (hoặc ngược lại), chỉ bản đạt được vào r2.
- Nemotron là ứng viên thay thế. Nó cần một worker venv riêng (`trust_remote_code`, đã review ngày 2026-12-08), nên chi phí tích hợp cao hơn.

## 8. Lệnh chạy và digest đăng ký

Chạy từ worktree, `PYTHONPATH=.:tests`, Python của app `.venv`:

```
OUT=$HOME/.cache/ocr-eval-r1
python benchmarks/scripts/ocr_eval_r1.py corpus $OUT/corpus
python benchmarks/scripts/ocr_eval_r1.py run --arm tesseract_vie_eng --corpus $OUT/corpus --out $OUT/tesseract_vie_eng.json
python benchmarks/scripts/ocr_eval_r1.py run --arm core_vlm_product  --corpus $OUT/corpus --out $OUT/core_vlm_product.json
python benchmarks/scripts/ocr_eval_r1.py run --arm core_vlm_legacy   --corpus $OUT/corpus --out $OUT/core_vlm_legacy.json
python benchmarks/scripts/ocr_eval_r1.py run --arm ovisocr3_q8       --corpus $OUT/corpus --out $OUT/ovisocr3_q8.json
python benchmarks/scripts/ocr_eval_r1.py run --arm ovisocr3_q6       --corpus $OUT/corpus --out $OUT/ovisocr3_q6.json
python benchmarks/scripts/ocr_eval_r1.py hf  --arm ovisocr3_bf16     --corpus $OUT/corpus --out $OUT/ovisocr3_bf16.json
python benchmarks/scripts/ocr_eval_r1.py hf  --arm nemotron_full     --corpus $OUT/corpus --out $OUT/nemotron_full.json
python benchmarks/scripts/ocr_eval_r1.py score --corpus $OUT/corpus --out $OUT/report.json $OUT/*_*.json
```

- Các arm GPU chạy lần lượt, không song song. Mã thoát 3 nghĩa là bước kiểm GPU đã từ chối; khi đó chạy lại đúng lệnh đó trong cửa sổ độc quyền.
- Runner không bao giờ ghi đè tệp đầu ra.

SHA-256 các tệp đăng ký (commit đăng ký; test `test_registered_file_digests_match_the_adr` so bảng này với tệp thật, nên mọi sửa đổi sau đăng ký phải là một bản đăng ký mới):

| Tệp | SHA-256 |
|---|---|
| `benchmarks/ocr_eval/corpus.py` | `4d59f2ed4f5f0c2f9b9f3d3c5d0a1fe9e8b6286acc5720d9cc9429014f6ff699` |
| `benchmarks/ocr_eval/metrics.py` | `0c742c6043f4a33979ed02b4a892a2e72a9d3f0746242b63712903bd86153261` |
| `benchmarks/ocr_eval/arms.py` | `bc2c4f5fbb20b25a1a002bf15d0222e218af23ea39d90938812e682e1624f85e` |
| `benchmarks/ocr_eval/score.py` | `ed2d79c5bdd3d87a91f380fe98f02bb323e537dcc0b1d38c7644b6e967131655` |
| `benchmarks/ocr_eval/gpu.py` | `d5e5bdc06c5521f24629da0d83c33a8db06dded56e096426609900a4cdeccd26` |
| `benchmarks/ocr_eval/llama_server.py` | `afa4fc41af91488667aa8a8dad3ec1b1ea3e9181ce601d0ee460a3e426222168` |
| `benchmarks/ocr_eval/hf_worker.py` | `fdfe711e036550743fdd258f6d67e61e9b0326df18fee6fc5c7847f5dce16e17` |
| `benchmarks/scripts/ocr_eval_r1.py` | `7da4a44ebb1c411e4a80659f3377bc83ddea5a3df2c5557fcae2afadfead7c3b` |
| `src/application/services/ocr_markup.py` | `be435b79a62e9df1f18f6650c866a166b2559cba171ed656d6f9a2583ed9ea51` |
| `src/application/services/ocr_engine.py` | `81d2a2d7a20d13137bcd1a9c6244496df8660711f416b635a4910dab340bdc69` |

### 8.1 Đăng ký lại sau review (2026-12-17, ~~trước mọi lần chạy thật~~; đính chính 2026-12-18 ở §8.2)

Review đã dựng đầu vào giả có chủ đích và cho thấy bản đăng ký đầu có thể báo gate đạt khi thiếu bằng chứng hoặc khi bằng chứng tệ hơn. ~~Chưa có lần chạy thật nào, nên bộ chấm được sửa và đăng ký lại.~~ **Đính chính 2026-12-18:** câu gạch là sai. Lúc viết đăng ký lại (commit tác giả 23:40 +0700 ngày 2026-12-17) đã có một lần chạy 5 arm trên bản đăng ký đầu (§8.2). Trong `$HOME/.cache/ocr-eval-r1` không có `report.json`, và không có ghi chép nào về việc chấm lần chạy đó. Cũng không có ghi chép nào cho biết đầu ra thô hay log của nó có được xem trước khi viết bản đăng ký lại hay không, nên văn bản này không khẳng định bản đăng ký lại độc lập với lần chạy đó. Các điểm sửa ở dưới được mô tả và kiểm bằng đầu vào giả của review. Dù sao đó là một lần chạy thật và phải được công bố (sửa câu theo review 2026-12-18: bản đính chính đầu khẳng định quá mức những gì có ghi chép). Bộ chấm được sửa và đăng ký lại. Bảng trên là digest mới. Digest của bản đầu (commit `2cd1f49`) chỉ còn giá trị lịch sử:

- `benchmarks/ocr_eval/corpus.py`: `4d59f2ed4f5f0c2f9b9f3d3c5d0a1fe9e8b6286acc5720d9cc9429014f6ff699`
- `benchmarks/ocr_eval/metrics.py`: `8251d37e0a5d943c6fc300bc83a187888ebb2fe356dbde282129e862c23ad7db`
- `benchmarks/ocr_eval/arms.py`: `bc2c4f5fbb20b25a1a002bf15d0222e218af23ea39d90938812e682e1624f85e`
- `benchmarks/ocr_eval/score.py`: `45509b451f53daff00a3220e8c84b69a4e69bca02c92f8343a6b942828e883d2`
- `benchmarks/ocr_eval/gpu.py`: `858ac5e1a4f781e464b52d6fbac3eff9f2453ec524ffcd69e629bdfe71ed9db3`
- `benchmarks/ocr_eval/llama_server.py`: `25f8e18111eb2972bc1475c458d9dd1808013bbab1c561cd4534e3b7283a0ba7`
- `benchmarks/ocr_eval/hf_worker.py`: `964201391b4d3e1bffd93ad930243af071683d1f9d281a2e5b9bb8de4d499082`
- `benchmarks/scripts/ocr_eval_r1.py`: `7da4a44ebb1c411e4a80659f3377bc83ddea5a3df2c5557fcae2afadfead7c3b`
- `src/application/services/ocr_markup.py`: `be435b79a62e9df1f18f6650c866a166b2559cba171ed656d6f9a2583ed9ea51`

Những điểm thay đổi:

1. `score.py`: `errors` và `missing_rows` được đếm trên cả 3 lần lặp. G4 cần đủ 69 mẫu latency. Trước đây lỗi ở lần 1 và 2 bị bỏ qua, nên một ứng viên timeout ở 2/3 lần vẫn qua G3 với p95 chỉ tính trên các request thành công.
2. `score.py`: tham chiếu A2 hoặc A6 có lỗi hay thiếu dòng thì các gate so với nó chưa kết luận. Trước đây tham chiếu hỏng làm hạ ngưỡng: A6 OOM thì G7 đạt hiển nhiên.
3. `gpu.py`, `hf_worker.py`: VRAM không quan sát được là `null`, không phải 0, và G5 chưa kết luận. Trước đây đỉnh 0 làm G5 đạt.
4. `score.py`: phép đối chiếu `prompt_tokens` của §5 đã được cài vào bộ chấm. Trước đây nó chỉ có trong văn bản.
5. `metrics.py`: G2 chấm theo dạng sản phẩm (§4.2), nên `ocr_engine.py` vào danh sách tệp đăng ký.
6. `hf_worker.py`: ghim SHA-256 mọi tệp Nemotron mà loader đọc hoặc chạy (§5).
7. `llama_server.py`: `docker rm -f` cả khi chính `docker run` bị lỗi hay bị ngắt. Mạng host được công bố ở §5.

Corpus, chỉ số chữ, các arm, ngưỡng số và lệnh chạy không đổi. Digest ground truth giữ nguyên `e8eb26d2…`.

### 8.2 Đính chính: lần chạy trên bản đăng ký đầu, và lần chạy chính thức r1b (sửa trước khi chạy, 2026-12-18)

**Duyệt:** chủ dự án trả lời ngày 2026-12-18 khoảng 23:30 +0700, chọn "Chạy lại, ghi rõ". Đây là sửa trước lần chạy chính thức, làm trong commit `bench:` riêng, trước khi chạy.

**Điều đã xảy ra (công bố đầy đủ).** Ngày 2026-12-17, khoảng 23:03–23:22 +0700, ngay sau commit đăng ký đầu `2cd1f49` (23:03:18 +0700) và trước commit đăng ký lại (tác giả 23:40:09 +0700), một lần chạy thật đã được làm trên bản đăng ký đầu:

| Arm | Dòng | Lỗi | Ghi chú |
|---|---|---|---|
| `tesseract_vie_eng` | 69 | 0 | bắt đầu 23:03:24 +0700 |
| `ovisocr3_q8` | 69 | 0 | |
| `ovisocr3_q6` | 69 | 0 | |
| `ovisocr3_bf16` | 69 | 0 | |
| `nemotron_full` | 69 | 0 | tệp ghi xong 23:14:33 +0700 |
| `core_vlm_product` (A2) | – | – | có thử lúc khoảng 23:22 +0700 rồi bị ngắt: chỉ còn log rỗng, không có tệp kết quả |

- `meta.head` của cả 5 tệp là `2cd1f49f8719be32587f628dce0b193f1bf97d2f`, cùng digest corpus `e8eb26d2…`. `core_vlm_legacy` (A3) không được chạy.
- Không có `report.json` trong `$HOME/.cache/ocr-eval-r1`, và không có ghi chép nào về việc chấm hay tính gate cho lần chạy đó. Điều này chỉ cho thấy lệnh `score --out report.json` chưa hoàn tất trong thư mục đó; nó không chứng minh đầu ra chưa từng được chấm ở nơi khác hay được xem bằng tay. Không có ghi chép nào cho biết đầu ra thô hay log có được xem trước khi viết bản đăng ký lại (tác giả 23:40:09 +0700, khoảng 26 phút sau khi tệp `nemotron_full` ghi xong lúc 23:14:33 +0700) hay không. (Sửa theo review 2026-12-18: bản đầu của gạch đầu dòng này viết "không bao giờ được chấm", là khẳng định không có ghi chép đỡ.) Khi viết đính chính này, chỉ `meta` (head, giờ bắt đầu, digest corpus), số dòng, số lỗi và số lần lặp được đọc; không đọc chữ, bảng, latency hay VRAM của các dòng.
- Thư mục `$HOME/.cache/ocr-eval-r1` được giữ **nguyên vẹn** làm lịch sử. Không xóa, không sửa, không chấm, không trộn với lần chạy mới.
- Lần chạy đó không hợp lệ theo bản đăng ký hiện tại vì hai lý do: (1) nó được làm trước bản đăng ký lại; (2) ba tệp ảnh hưởng tới số đo đã đổi sau đó (`gpu.py`: VRAM không quan sát được là `null`; `llama_server.py`: `docker rm -f` ở mọi đường thoát; `hf_worker.py`: ghim SHA-256 tệp Nemotron, VRAM `null`), nên đầu ra của nó không phải đầu ra của mã đã đăng ký.
- Câu "trước mọi lần chạy thật" ở phần trạng thái, ở tiêu đề và thân §8.1, và ở dev_log ngày 2026-12-17 là sai. Câu gốc được giữ ở dạng gạch, kèm đính chính có ngày.

**Lần chạy chính thức r1b.** Một lần chạy mới duy nhất, theo đúng bản đăng ký §8/§8.1 hiện tại, vào thư mục mới `OUT=$HOME/.cache/ocr-eval-r1b`:

- Arm, prompt, corpus (dựng lại tất định vào `$OUT/corpus`, digest ground truth phải vẫn là `e8eb26d2…`), chỉ số, bộ chấm, gate, ngưỡng và bảng SHA-256 ở §8 **không đổi**. Mọi lệnh đăng ký giữ nguyên từng chữ, chỉ khác dòng `OUT=`.
- Điều kiện CORE/VRAM giữ như §6: C1, tức CORE thường trú và rảnh, voice tắt. Arm GPU chỉ khởi động khi `nvidia-smi` báo trống **≥ 6144 MiB** cạnh CORE; ngân sách mỗi arm ≤ 4096 MiB. Mã thoát 3 (bước kiểm GPU từ chối) được ghi **nguyên như vậy** vào §9; arm đó chỉ được chạy lại đúng lệnh ấy trong cửa sổ độc quyền của orchestrator, cùng `$OUT`, và việc chạy lại cũng được ghi.
- Chỉ chấm `$OUT/*_*.json` của thư mục mới. `score` chỉ kiểm digest corpus (`corpus_truth_sha256`), không kiểm `meta.head`; mà đầu ra cũ có cùng digest corpus. Vì vậy bộ chấm **không tự phát hiện** nếu trộn tệp cũ, và việc tách thư mục là điều kiện bắt buộc: không sao chép, không liên kết, không truyền bất kỳ tệp nào của `$HOME/.cache/ocr-eval-r1` vào lệnh `score`.
- **Commit chạy cố định (sửa theo review 2026-12-18).** Trước lệnh `corpus`, chọn một commit C và ghi hash đầy đủ của C vào §9. Chạy trước khi nhánh `bench/ocr-rag-prerun-amendments` được merge thì C là đỉnh nhánh đó; chạy sau khi merge thì C là commit squash-merge của nhánh trên `production`. C phải thỏa: (a) `docs/ADR/225-proposed-document-ocr-model-eval-006.md` tại C có §8.2 này, kể cả gạch đầu dòng này; (b) mười tệp của bảng SHA-256 ở §8 tại C khớp đúng bảng (`test_registered_file_digests_match_the_adr` qua tại C). Tạo một worktree tách riêng ở C (`git worktree add --detach <thư mục> C`). Trong worktree đó không checkout gì khác, và cây phải sạch (`git status --porcelain` rỗng) trước mỗi lệnh, cho tới khi `score` xong; runner ghi `git rev-parse HEAD` mà không ghi cây có sạch hay không. Mọi arm, và mọi lần chạy lại sau mã thoát 3, đều chạy từ worktree này, dù lần chạy lại diễn ra vào ngày khác.
- Trước lệnh `score`, kiểm rằng `meta.head` của mọi tệp `$OUT/*_*.json` bằng đúng C. Phép kiểm theo nội dung tại C (điều kiện a và b), không theo quan hệ tổ tiên: `production` squash-merge, nên commit của nhánh không nằm trong lịch sử của `production`. Có tệp mang head khác C thì không chấm: lần chạy được ghi ở §9 là **không đạt điều kiện đăng ký**, kèm mọi head, và lần chạy mới cần một sửa đăng ký riêng. Bản đầu của mục này đòi "head chứa commit đính chính này"; điều đó không kiểm được sau squash-merge và mâu thuẫn với việc chạy lại arm vào ngày khác từ một checkout đã đi tiếp, nên được thay bằng gạch đầu dòng trên.
- `$OUT` không được tồn tại trước lệnh `corpus`. Runner không ghi đè tệp đầu ra nào.

Chạy như §8 nhưng từ worktree cố định ở C (ở trên): `PYTHONPATH=.:tests`, Python của app `.venv`, các arm GPU lần lượt.

```
OUT=$HOME/.cache/ocr-eval-r1b
python benchmarks/scripts/ocr_eval_r1.py corpus $OUT/corpus
python benchmarks/scripts/ocr_eval_r1.py run --arm tesseract_vie_eng --corpus $OUT/corpus --out $OUT/tesseract_vie_eng.json
python benchmarks/scripts/ocr_eval_r1.py run --arm core_vlm_product  --corpus $OUT/corpus --out $OUT/core_vlm_product.json
python benchmarks/scripts/ocr_eval_r1.py run --arm core_vlm_legacy   --corpus $OUT/corpus --out $OUT/core_vlm_legacy.json
python benchmarks/scripts/ocr_eval_r1.py run --arm ovisocr3_q8       --corpus $OUT/corpus --out $OUT/ovisocr3_q8.json
python benchmarks/scripts/ocr_eval_r1.py run --arm ovisocr3_q6       --corpus $OUT/corpus --out $OUT/ovisocr3_q6.json
python benchmarks/scripts/ocr_eval_r1.py hf  --arm ovisocr3_bf16     --corpus $OUT/corpus --out $OUT/ovisocr3_bf16.json
python benchmarks/scripts/ocr_eval_r1.py hf  --arm nemotron_full     --corpus $OUT/corpus --out $OUT/nemotron_full.json
python benchmarks/scripts/ocr_eval_r1.py score --corpus $OUT/corpus --out $OUT/report.json $OUT/*_*.json
```

Không tệp đăng ký nào đổi trong lần sửa này: bảng SHA-256 ở §8 và `test_registered_file_digests_match_the_adr` giữ nguyên.

## 9. Kết quả

~~Chưa chạy.~~ ~~Chưa có lần chạy chính thức (r1b, §8.2).~~ **Cập nhật 2026-12-19:** lần chạy chính thức r1b đã chạy ngày 2026-12-19, ghi ở §9.1–§9.7. Lần chạy ngày 2026-12-17 trên bản đăng ký đầu (§8.2) không có `report.json` hay ghi chép chấm nào, và không phải kết quả của MODEL-EVAL-006.

### 9.1 Commit chạy, worktree và thư mục (r1b, 2026-12-19, giờ +0700)

- **C = `a6deacb47351e14fa689081d868b11cca3846f9a`**: commit squash-merge của PR #278 (nhánh `bench/ocr-rag-prerun-amendments`) trên `production`, 2026-12-19 01:58:47 +0700. Lần chạy làm sau merge, nên C là commit squash-merge, đúng §8.2.
- C thỏa §8.2:
  - (a) `docs/ADR/225-proposed-document-ocr-model-eval-006.md` tại C có §8.2, kể cả gạch đầu dòng "Commit chạy cố định" (`git show C:<tệp>`).
  - (b) Mười tệp của bảng SHA-256 ở §8 tại C khớp đúng bảng. Đối chiếu bằng SHA-256 trực tiếp trước lần chạy, và đối chiếu lại khi viết mục này: cả 10 khớp. Test `test_registered_file_digests_match_the_adr` không được chạy lại trong cửa sổ đo; nó đã qua trên nhánh trước merge (dev_log 2026-12-18).
- Worktree cố định `ai-ocr-r1b`, tách ở C (`--detach`), không checkout gì khác. Driver kiểm HEAD = C (`git rev-parse HEAD`) và cây sạch (`git status --porcelain` rỗng) trước mỗi lệnh của lần chạy đầu và trước bốn lần chạy lại. Trước lệnh `score` cuối, `excl.sh` chỉ kiểm cây sạch và `meta.head` của 7 tệp, không kiểm `git rev-parse HEAD`; reflog của worktree chỉ có một mục (`a6deacb`, 2026-12-19 01:59:36 +0700), nên HEAD không đổi. Không có dòng `ABORT` nào trong `~/.cache/ocr-r1b-driver/driver.log`. Khi viết mục này, worktree vẫn ở C và sạch.
- Lệnh chạy là đúng các lệnh ở §8.2, từng chữ, `PYTHONPATH=.:tests`, Python của app `.venv`, `OUT=$HOME/.cache/ocr-eval-r1b`. `$OUT` chưa tồn tại trước lệnh `corpus` (driver kiểm và sẽ dừng nếu có).
- Corpus: 23 trang, `truth_sha256 = e8eb26d292efff469d1aa3b36e1accc375759183bb3de5d165bfc95c3b180777`, đúng digest đăng ký.
- `meta.head` của cả 7 tệp `$OUT/*_*.json` đều là C. Đã kiểm trước lệnh `score`.
- Thư mục cũ `$HOME/.cache/ocr-eval-r1` **không bị đụng**: mọi tệp vẫn mang mtime ngày 2026-12-17 (muộn nhất 23:22:19), vẫn không có `report.json`. Không tệp nào của nó được sao chép, liên kết hay truyền vào `score`. Lệnh `score` chỉ nhận `$OUT/*_*.json` của thư mục r1b (7 tệp).

### 9.2 Diễn biến lần chạy

Log: `~/.cache/ocr-r1b-driver/driver.log` và log từng arm cùng thư mục.

**Điều kiện C1 (§6).** Trước mỗi arm của lần chạy đầu (02:03–02:09), driver ghi VRAM, số tiến trình voice và số slot llama đang bận: CORE thường trú và rảnh (`slots_busy=0`), không có tiến trình voice nào (`voice_procs=0`). Stack đang chạy ở cấu hình bật được voice (`aevra_stack_up voice=on`) nhưng không có worker voice thường trú. Cấu hình stack không được đổi, vì §6 cấm. Vậy "voice tắt" ở đây nghĩa là không có tiến trình voice nào lúc đo, không phải voice bị tắt trong cấu hình.

| Bước | Giờ | Mã thoát | GPU trước bước (dùng / trống) |
|---|---|---|---|
| `corpus` | 02:03:49–02:03:50 | 0 | 9399 / 6542 MiB |
| `tesseract_vie_eng` | 02:03:50–02:04:09 | 0 | 9399 / 6542 MiB |
| `core_vlm_product` (A2) | 02:04:10–02:06:54 | 0 | 9399 / 6542 MiB |
| `core_vlm_legacy` (A3) | 02:06:55–02:09:15 | 0 | 9926 / 6015 MiB |
| `ovisocr3_q8` | 02:09:15–02:09:17 | **3** | 9926 / 6015 MiB |
| `ovisocr3_q6` | 02:09:17–02:09:19 | **3** | 9926 / 6015 MiB |
| `ovisocr3_bf16` | 02:09:19 | **3** | 9926 / 6015 MiB |
| `nemotron_full` | 02:09:19 | **3** | 9926 / 6015 MiB |

- Sau hai arm CORE, VRAM đã dùng tăng từ 9399 lên 9926 MiB, nên chỉ còn 6015 MiB trống.
- **Mã thoát 3, ghi nguyên như vậy (§8.2).** Cả bốn arm GPU bị bước kiểm GPU từ chối với cùng một dòng: `GPU preflight refused: gpu_free_below_gate free_mib=6015 gate_mib=6144`. Không arm nào ghi tệp đầu ra.

**Lỗi của driver: chấm sớm (công bố).**

- Driver của orchestrator chỉ kiểm rằng mọi `meta.head` bằng C, không kiểm đủ 7 tệp. Vì vậy, lúc 02:09:19–02:09:20, nó chạy lệnh `score` đã đăng ký trên 3 arm đã xong (`core_vlm_legacy`, `core_vlm_product`, `tesseract_vie_eng`), tạo `$OUT/report.json` (bảng ở `score.log`). Đăng ký muốn chỉ chấm một lần, sau khi mọi arm xong.
- Orchestrator đã thấy hai dòng của bảng chấm sớm này (`core_vlm_product` và `tesseract_vie_eng`) ở cuối log, tức thấy số của A2 trước khi các ứng viên chạy.
- Ảnh hưởng: không có gì để chỉnh theo các số đó. Lệnh chạy lại, arm, bộ chấm và ngưỡng đều đã đăng ký và ghim SHA-256, và bốn lần chạy lại dùng đúng các lệnh đó. Ba tệp arm được chấm sớm không bị sửa sau đó.
- Runner không ghi đè đầu ra, nên báo cáo sớm được đổi tên thành `$OUT/report-partial.json` (`mv -n`, 02:16:01) trước lệnh `score` cuối. Tên mới không khớp mẫu `*_*.json`, nên không lọt vào lệnh `score` cuối. Tệp được giữ làm bằng chứng. Nó chỉ có `summaries` của 3 arm, `gates` rỗng, và **không phải** kết quả của r1b.

**Chạy lại trong cửa sổ độc quyền của orchestrator (§8.2).**

- 02:10:27 bắt đầu. 02:10:29 `aevra-stack down core`, mã 0.
- Một wrapper giữ khóa đo core (`benchmarks/gpu_measurement_lock.MeasurementLock`, owner `ocr-eval-r1b`, purpose "MODEL-EVAL-006 r1b GPU arms rerun after exit 3, CORE stopped (ADR-225 §8.2)") trong suốt bốn lệnh. Khóa được nhả lúc 02:16:00.
- Đúng bốn lệnh đã đăng ký, cùng `$OUT`, từ worktree ở C. Trước mỗi lệnh, driver kiểm lại HEAD và cây sạch, rồi chỉ ghi VRAM dùng / trống (không ghi `voice_procs` hay `slots_busy`). Trước khi chạy, driver cũng kiểm rằng bốn tệp đầu ra chưa tồn tại.

| Arm | Giờ | Mã thoát | GPU trước bước (dùng / trống) |
|---|---|---|---|
| `ovisocr3_q8` | 02:10:30–02:11:12 | 0 | 627 / 15314 MiB |
| `ovisocr3_q6` | 02:11:12–02:11:52 | 0 | 623 / 15318 MiB |
| `ovisocr3_bf16` | 02:11:52–02:14:13 | 0 | 623 / 15319 MiB |
| `nemotron_full` | 02:14:14–02:16:00 | 0 | 620 / 15321 MiB |

- **CORE dừng từ 02:10:27 (app core dừng; `down core` trả mã 0 lúc 02:10:29) tới 02:17:07.** Lệnh `aevra-stack up core` lúc 02:16:00 **lỗi**, mã 3: `aevra_stack_refused command=up code=uv_missing`, vì PATH của unit systemd chạy wrapper không có `~/.local/bin`. CORE được hook `ExecStopPost` của unit khôi phục: `up core` từ 02:16:01, app core khởi động lúc 02:17:04, unit kết thúc lúc 02:17:07.
- Lệnh `score` cuối chạy lúc 02:16:01, mã 0, trên 7 tệp, mọi `meta.head` = C. Kết quả ở `$OUT/report.json`, bảng ở `~/.cache/ocr-r1b-driver/score-final.log`.

### 9.3 Chỉ số (lần 0 cho chất lượng; 3 lần lặp cho latency)

Số làm tròn theo bảng mà bộ chấm in ra (`score-final.log`). Số đầy đủ dùng cho gate ở §9.4.

| Arm | CER | CER bỏ dấu | WER | Dấu đúng | TEDS SP | TEDS-struct SP | TEDS span | TEDS-struct span | Rỗng | Bịa | Lỗi | p50 s | p95 s | VRAM MiB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A1 `tesseract_vie_eng` | 0.1134 | 0.1062 | 0.1431 | 1067/1185 | 0.000 | 0.000 | 0.000 | 0.000 | 0 | 1 | 0 | 0.22 | 0.36 | n/a |
| A2 `core_vlm_product` | 0.0022 | 0.0015 | 0.0068 | 1175/1185 | 0.926 | 0.926 | 0.926 | 0.926 | 0 | 0 | 0 | 2.07 | 4.26 | n/a |
| A3 `core_vlm_legacy` | 0.0342 | 0.0321 | 0.0441 | 1156/1185 | 0.891 | 0.901 | 0.907 | 0.907 | 0 | 4 | 0 | 1.87 | 3.10 | n/a |
| A4 `ovisocr3_q8` | 0.0046 | 0.0016 | 0.0190 | 1157/1185 | 0.893 | 0.893 | 0.989 | 0.989 | 0 | 1 | 0 | 0.38 | 0.85 | 1696 |
| A5 `ovisocr3_q6` | 0.0049 | 0.0013 | 0.0204 | 1155/1185 | 0.893 | 0.893 | 0.989 | 0.989 | 0 | 2 | 0 | 0.36 | 0.77 | 1524 |
| A6 `ovisocr3_bf16` | 0.0044 | 0.0013 | 0.0190 | 1157/1185 | 0.893 | 0.893 | 0.989 | 0.989 | 0 | 2 | 0 | 1.60 | 4.03 | 2714 |
| A7 `nemotron_full` | 0.0077 | 0.0060 | 0.0115 | 1174/1185 | 0.860 | 0.865 | 0.978 | 0.983 | 0 | 2 | 0 | 0.67 | 1.47 | 2348 |

SP = dạng sản phẩm (§4.2, số của G2). Mọi arm: 69/69 dòng, 0 dòng thiếu, 0 lỗi ở cả 3 lần lặp, 0 trang bị cắt theo bộ chấm (`truncated = 0`), `latency_n = 69`, 23/23 trang cho đầu ra giống nhau ở cả 3 lần. Riêng A7, worker Nemotron luôn ghi `finish_reason = "stop"` (`benchmarks/ocr_eval/hf_worker.py`), nên `truncated` không quan sát được cho arm này; trang `21_blank_white` sinh đúng 4096 token mới (= `max_new_tokens`) ở cả 3 lần lặp, tức chạm giới hạn. Kết luận không đổi vì G3 đã trượt ở trang này. Ba arm OvisOCR3 có `finish_reason` thật (A6 tính từ token kết thúc trong `hf_worker.py`; A4, A5 lấy từ server, `arms.py`): cả 69 dòng mỗi arm là `stop`, nhiều nhất 314 token mới.

Trang bịa (lần 0):

| Arm | Trang bịa |
|---|---|
| A1 | `11_merged_table_scan` (13 từ liền không có trong ground truth) |
| A2 | không có |
| A3 | `10_merged_table`, `21_blank_white`, `22_blank_scan`, `23_blank_phone` |
| A4 | `21_blank_white` |
| A5 | `21_blank_white`, `23_blank_phone` |
| A6 | `21_blank_white`, `23_blank_phone` |
| A7 | `21_blank_white`, `23_blank_phone` |

Số phụ (chỉ báo cáo, không phải gate):

| Arm | Word F1 | `grid` | `cells_found` | latency max s | VRAM đỉnh toàn GPU MiB | mẫu VRAM khớp PID | `load_s` | `warmup_s` |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| A1 | 0.8700 | 0.0000 | 0.4043 | 0.373 | – | – | – | – |
| A2 | 0.9946 | 0.8413 | 1.0 | 5.301 | – | – | – | – |
| A3 | 0.9910 | 0.9333 | 1.0 | 4.866 | – | – | – | – |
| A4 | 0.9830 | 1.0 | 1.0 | 0.986 | 2326 | 142/142 | 2.041 | 0.151 |
| A5 | 0.9821 | 1.0 | 1.0 | 0.892 | 2159 | 133/133 | 1.978 | 0.146 |
| A6 | 0.9830 | 1.0 | 1.0 | 4.362 | 3340 | 554/580 | 6.871 | 0.934 |
| A7 | 0.9906 | 0.9421 | 1.0 | 14.416 | 2974 | 418/445 | 6.939 | 11.017 |

- A7 mất 14.4 s cho trang `21_blank_white` ở cả 3 lần lặp (14.416124 / 14.399641 / 14.398639 s), mỗi lần sinh đủ 4096 token mới, đúng giới hạn `max_new_tokens`. Trang này là `latency_max_s` của nó. Ba mẫu này không làm đổi p95 (chỉ số 95% của 69 mẫu nằm dưới ba mẫu lớn nhất; p95 = 1.470754 s là mẫu lớn thứ tư).
- Nối tiếp bench 2026-12-08 (`legacy9`, 9 trang, 575 từ có dấu): A2 CER 0.002126, 571/575; A7 0.001823, 570/575; A1 0.058323, 540/575; A4 0.003038, 567/575; A5 0.003645, 565/575; A6 0.003038, 567/575. Ba số đầu trùng với bench cũ ở mức làm tròn của §1.

### 9.4 Gate (§7)

Ngưỡng tính từ A2 và A6 của §9.3. `reasons` của báo cáo rỗng ở cả ba ứng viên, tức không gate nào chưa kết luận vì thiếu dữ liệu. Phép đối chiếu tiền xử lý của §5 khớp: `prompt_tokens` lần 0 của A4 và A5 bằng của A6 ở 23/23 trang.

| Gate | Ngưỡng | A4 `ovisocr3_q8` | A5 `ovisocr3_q6` | A7 `nemotron_full` |
|---|---|---|---|---|
| G1 dấu | ≥ 0.991561 − 0.005 = 0.986561 | 0.976371: **trượt** | 0.974684: **trượt** | 0.990717: đạt |
| G2 bảng (TEDS SP; TEDS-struct SP) | ≥ 0.926331; ≥ 0.926331 | 0.893199; 0.893199: **trượt** | 0.893199; 0.893199: **trượt** | 0.860135; 0.864639: **trượt** |
| G3 rỗng/bịa | 0 lỗi, 0 thiếu, 0 rỗng, 0 bịa | bịa 1 trang trắng: **trượt** | bịa 2 trang trắng: **trượt** | bịa 2 trang trắng: **trượt** |
| G4 latency p95 | < 4.260757 s, n = 69 cả hai bên | 0.850358 s: đạt (*) | 0.768682 s: đạt (*) | 1.470754 s: đạt (*) |
| G5 VRAM tiến trình | ≤ 2560 MiB, đã quan sát | 1696: đạt | 1524: đạt | 2348: đạt |
| G6 CER | ≤ 0.002212 + 0.005 = 0.007212 | 0.004571: đạt | 0.004866: đạt | 0.007667: **trượt** |
| G7 lượng tử hóa | dấu ≥ 0.976371 − 0.005 = 0.971371; CER ≤ 0.004423 + 0.005 = 0.009423 | 0.976371; 0.004571: đạt | 0.974684; 0.004866: đạt | – |
| **Kết luận** | | **`fail`** | **`fail`** | **`fail`** |

(*) Xem §9.5.

- A4 và A5 đạt G7: bản GGUF giữ được chất lượng của BF16. Nhưng chính OvisOCR3 (cả BF16) kém A2 về dấu (1157 so với 1175 từ đúng dấu trên 1185), về bảng dạng sản phẩm, và bịa trên trang trắng.
- A7 đạt G1 nhưng trượt G2, G3 và G6.
- Trên TEDS có span (không phải gate), OvisOCR3 đạt 0.989 và Nemotron 0.978, cao hơn A2 (0.926). Lợi thế này mất khi bảng về dạng lưới không span của `VisionResult` (§4.2).
- A6 có VRAM đỉnh 2714 MiB, trên 2560 MiB nhưng trong ngân sách 4096 MiB. A6 không phải ứng viên, nên G5 không áp cho nó.

### 9.5 Giới hạn điều kiện đo của G4 và G5

- p95 của ba ứng viên được đo trong cửa sổ độc quyền, khi CORE đã dừng và GPU gần trống (khoảng 15314–15321 MiB trống, `driver.log`). p95 của A2 được đo khi CORE thường trú và rảnh (C1). Hai bên **không cùng điều kiện**.
- Cả bốn arm GPU (A4–A7, gồm tham chiếu A6 của G7) đều chạy khi CORE dừng, không theo C1; chỉ tesseract, A2, A3 chạy ở C1.
- Vì vậy "đạt" ở G4 là kết quả của bộ chấm trên số đo này, không phải bằng chứng rằng ứng viên nhanh hơn A2 khi chạy cạnh CORE. Kết luận không đổi, vì cả ba ứng viên đã trượt ở các gate khác.
- G5 đo VRAM theo PID của arm, nên số đỉnh không phụ thuộc CORE. Nhưng lần chạy không chứng minh arm vừa được cạnh CORE: ngay trước lần thử cạnh CORE chỉ còn 6015 MiB trống, dưới ngưỡng 6144 MiB của §6.

### 9.6 Kết luận

- Không ứng viên nào đạt `pass_r1`. Không có vòng r2 cho OvisOCR3 (Q8, Q6) hay Nemotron-3.5-Parse từ lần chạy này.
- **Giữ A2**: OCR ảnh và trang quét tiếp tục đi qua CORE VLM (`core_vlm_product`, đường `transcribe_image`). **Không đổi model OCR.**
- `ASSISTANT_OCR_ENGINE` giữ mặc định `core_vlm`. Khung OCR-2 (§10) vẫn chưa nối vào route nào, cờ không bật.
- Đây là kết quả trên corpus tổng hợp 23 trang (§11). Nó đủ để giữ engine hiện tại, không đủ để khẳng định chất lượng trên tài liệu thật.

### 9.7 Tệp bằng chứng (máy chủ, không commit)

- `~/.cache/ocr-eval-r1b/`: `corpus/`, 7 tệp arm, `report.json` (chấm cuối, 7 arm), `report-partial.json` (chấm sớm do lỗi driver, 3 arm, không dùng).
- `~/.cache/ocr-r1b-driver/`: `driver.log`, `driver.sh`, `excl.sh`, `excl-arms.sh`, `hold_lock.py`, log từng arm (`*.log`, `excl-*.log`), `score.log` (chấm sớm), `score-final.log`, `stack.log`.
- Journal `systemd --user`: unit `aevra-ocr-excl-rag-20261219.service` bắt đầu 02:10:27, tiến trình chính thoát 02:16:01, unit kết thúc 02:17:07; trong đó `aevra-app-core.service` dừng 02:10:27 và khởi động lại 02:17:04 (trong pha `ExecStopPost`).
- Với hai arm Transformers, `meta.started` trong tệp kết quả là giờ kết thúc (02:14:13, 02:16:00), không phải giờ bắt đầu; giờ ở §9.2 lấy từ `driver.log`.

## 10. Khung OCR-2: chọn engine sau cờ (chưa bật)

- `src/application/services/ocr_engine.py`:
  - `ASSISTANT_OCR_ENGINE` nhận `core_vlm` (mặc định) hoặc `ovisocr3`. Giá trị lạ, kể cả `nemotron`, quay về `core_vlm` và ghi log `ocr_engine_unknown`.
  - `ASSISTANT_OCR_OVISOCR3_URL` chỉ nhận `http` trên loopback, có cổng, không path, không query (mặc định `http://127.0.0.1:18091`).
  - `markup_to_vision` chuyển Markdown/HTML sang dạng `VisionResult`. Bảng chỉ nằm trong `tables` (vị trí bị span chiếm để chuỗi rỗng), nên trang không lặp lại bảng. Hình được ghi `figure_not_transcribed`.
- `apps/api/services/document_ocr.py`, hàm `transcribe_page(...)`:
  - Với `core_vlm`, nó `await transcribe_image(...)` với đúng tham số nhận được. Test so method, URL, header và body từng request với đường gọi trực tiếp.
  - Với `ovisocr3`:
    - Cần lease GPU ngắn (INFRA-2, truyền vào qua `lease`). Không có lease, lease bị từ chối, server không trả lời, sai alias, URL không hợp lệ hoặc quá hạn 45 s thì quay về CORE vision và ghi log `ocr_engine_fallback`.
    - Kết quả sai dạng (`finish_reason` khác `stop`, vượt 64 KiB, vượt giới hạn của `validate_vision`) thì báo lỗi đóng, không quay về.
    - Khi bị hủy, lease được trả và không quay về CORE.
    - Log chỉ có engine, số bảng và latency, không có chữ của trang. Kết quả vẫn là dữ liệu không tin cậy, cần review.
- Chưa module sản phẩm nào import `document_ocr`; có test ghim điều này. Việc nối vào `apps/harness/attachments.py` và `/files/{id}/ocr?mode=vlm`, alias `ocr` trong `configs/models.yaml`, và việc nâng `MAX_VLM_PAGES` thuộc OCR-2, cần r2 đạt và chủ dự án duyệt.
  - Cập nhật 2026-12-31: chủ dự án đã duyệt đọc nhiều trang hơn với bộ đọc hiện tại (CORE), không qua khung này. `MAX_VLM_PAGES` vẫn là 4 cho bước tải lên; các trang sau được đọc ở nền, xem [ADR-254](254-scans-read-in-full-in-the-background.md).
- Rollback: bỏ cờ hoặc đặt `core_vlm`. Văn bản đã ingest không đổi. Xóa `models/candidates/ocr/ovisocr3*` nếu cần bỏ hẳn.

## 11. Rủi ro và giới hạn

- Corpus r1 là tổng hợp (font sạch, nhiễu mô phỏng) và chỉ có N = 23 trang. Nó không thay được tài liệu thật, chữ viết tay hay PDF nhiều trang. Vì thế đạt r1 không đủ để đổi engine.
- GGUF của OvisOCR3 là bản chuyển đổi của cộng đồng: đã ghim revision, kiểm SHA-256, và đo so với BF16 (G7).
- Tiền xử lý của llama.cpp có thể khác vLLM. Bản tham chiếu BF16 dùng Transformers chứ không phải vLLM 0.22.1 chính thức. Transformers 5.14.1 không có kernel `flash-linear-attention`, nên latency của A6 không có ý nghĩa và không được dùng cho gate.
- Latency của CORE trong r1 đo khi CORE rảnh. Khi CORE đang phục vụ chat, OCR qua CORE phải xếp hàng, nên lợi thế của một worker riêng là lớn hơn con số đo được.
- Mọi OCR bằng VLM đều có thể bịa trên trang trắng hoặc trang hỏng, và không có confidence hiệu chỉnh. Nhãn cần review được giữ.

## 12. Vòng r1c: PaddleOCR-VL-1.8 (đăng ký 2026-12-27, trước khi chạy)

Chủ dự án yêu cầu ngày 2026-12-27: "Tải và đo thử PaddleOCR-VL". Vòng này đo một ứng viên mới trên cùng bộ 23 trang và cùng gate với r1. Các model đã trượt không được chạy lại.

### 12.1 Ứng viên và arm

- Hai model chính thức của PaddlePaddle, đều Apache-2.0, để ở kho model trên ổ NVMe (`ocr/`), có `MANIFEST.json`:
  - `PaddlePaddle/PaddleOCR-VL-1.8-GGUF` @`160d75aebaf1c56c6bd3b8b195e14d2a2b9b52a2`, BF16: model 935 768 736 byte (sha256 `01583c92…1414ac`), mmproj 881 770 560 byte (`7562bdda…6ab567`).
  - `PaddlePaddle/PP-DocLayoutV4` @`d77d29861881a39d6ca2585a586c34d8e0caffb1`: 135 557 882 byte (`7d05848c…bcc8b`). Card của 1.8 mô tả pipeline đầy đủ là hai model này đi cùng nhau.
- Phần mềm: `paddleocr` 3.8.0, `paddlex` 3.8.0, `paddlepaddle` 3.3.1 (CPU), venv riêng ngoài repo.

| Arm | Vai trò | Cấu hình |
|---|---|---|
| `core_vlm_product` | tham chiếu | như A2 (§5), chạy lại trên CORE đang chạy |
| `paddleocr_vl_18` | **ứng viên** | pipeline `v1.8`: PP-DocLayoutV4 trên CPU, model đọc trên llama.cpp đã pin (GPU). `use_layout_deform=True` như phép đo của hãng; `markdown_ignore_labels=[]` để giữ đầu trang và chân trang; phần còn lại mặc định |
| `paddleocr_vl_18_bare` | chẩn đoán, không có gate | model đọc nhận cả trang với prompt `OCR:`, không phân vùng |

- `--image-min-tokens 144`, `--image-max-tokens 1280`: đúng `min_pixels` 112896 và `max_pixels` 1003520 của model gốc chia 28 x 28. `--ctx-size 16384 --parallel 1` như card.

### 12.2 Gate và điều kiện

- Gate G1 đến G6 của §7, ngưỡng tính từ tham chiếu chạy lại trong vòng này. G7 không áp dụng: GGUF là bản BF16 của chính hãng.
- Ba lần lặp. Mọi arm GPU chạy khi CORE thường trú và rảnh, nên khác r1b, latency của hai bên cùng điều kiện. Latency của ứng viên gồm cả bước phân vùng trên CPU.
- Bước kiểm GPU cần 4608 MiB trống (§6 dùng 6144 MiB cho mọi arm). Lý do: lần thử trên hai trang ngoài corpus đo đỉnh 2256 và 2356 MiB, và 4608 MiB vẫn chừa hơn 2 GiB.
- Đạt vòng này chỉ có nghĩa là được vào r2 (tài liệu thật, chữ viết tay, ảnh chụp). Corpus này không có chữ viết tay hay ảnh chụp thật.
- Đã biết trước khi chạy: số r1b của tham chiếu (§9.3), và kết quả hai trang thử tự tạo ngoài corpus (một trang chữ có bảng, một trang trắng). Chưa trang nào của corpus được chạy qua PaddleOCR-VL.

### 12.3 Lệnh và digest

```bash
OUT=$HOME/.cache/ocr-eval-r1c
python benchmarks/scripts/ocr_eval_r1.py corpus $OUT/corpus
python benchmarks/scripts/ocr_eval_r1.py run --arm core_vlm_product --corpus $OUT/corpus --out $OUT/core_vlm_product.json
python -m benchmarks.scripts.ocr_eval_r1c paddle --arm paddleocr_vl_18 --corpus $OUT/corpus --out $OUT/paddleocr_vl_18.json
python -m benchmarks.scripts.ocr_eval_r1c paddle --arm paddleocr_vl_18_bare --corpus $OUT/corpus --out $OUT/paddleocr_vl_18_bare.json
python -m benchmarks.scripts.ocr_eval_r1c score --corpus $OUT/corpus --out $OUT/report.json $OUT/core_vlm_product.json $OUT/paddleocr_vl_18.json $OUT/paddleocr_vl_18_bare.json
```

SHA-256 của hai tệp mới:

- `benchmarks/ocr_eval/paddle_worker.py`: `0f012020670b3804ca14016464aaca3f453307b1833b1e93bd88f9e57c390afa`
- `benchmarks/scripts/ocr_eval_r1c.py`: `ea16080261ee05806b6cd6162600ddfcdcd964ee324a3c54ff9fbecd2abea31f`

Sau hai lần chạy, `ocr_eval_r1c.py` đổi đúng một dòng: thư mục model đọc từ `ASSISTANT_MODEL_STORE` thay cho đường dẫn cố định của máy (kho công khai). Digest lúc chạy r1c và r2 là `8c72878623f9c295ab9da56175fd58c818e7d893e51c53fab0a8d34db775aff9`; cách đo không đổi.

Các tệp chung (`corpus.py`, `metrics.py`, `score.py`, `arms.py`, `gpu.py`, `llama_server.py`, `ocr_eval_r1.py`) giữ nguyên digest ở §8.

### 12.4 Kết quả

Chạy ngày 2026-12-27, 01:52:30–01:58:57, commit `16a4c030`, cây sạch, không có CI, CORE thường trú; 69/69 dòng mỗi arm, 0 lỗi.

| Arm | CER | Dấu đúng | TEDS SP | TEDS span | Bịa | p50 s | p95 s | VRAM MiB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `core_vlm_product` | 0.0022 | 1175/1185 | 0.926 | 0.926 | 0 | 2.02 | 4.15 | thường trú |
| `paddleocr_vl_18` | 0.0460 | 1143/1185 | 0.893 | 0.950 | 0 | 2.46 | 2.86 | 2366 |
| `paddleocr_vl_18_bare` | 0.0040 | 1168/1185 | 0.000 | 0.000 | 0 | 0.46 | 0.66 | 2366 |

- **Kết luận: `fail`.** Trượt G1 (dấu), G2 (bảng dạng sản phẩm) và G6 (CER). Đạt G3 (không bịa, kể cả 3 trang trắng), G4 và G5.
- Phần lớn lỗi chữ nằm ở một trang: `12_two_column` bị nhận là bảng nên hai cột bị đọc xen kẽ (CER 0.578, 303 lỗi). Trang `13_two_column_scan` cũng bị nhận là bảng nhưng chữ vẫn đúng thứ tự.
- Arm chẩn đoán đọc cả trang không qua phân vùng: chữ gần bằng CORE và nhanh hơn khoảng 4 lần, nhưng không trả bảng.

## 13. Vòng r2: ảnh chụp thật và chữ viết tay (đăng ký 2026-12-27, trước khi chạy)

Theo §2 và §12.2, ứng viên trượt thì dừng. Chủ dự án yêu cầu ngày 2026-12-27, trước khi có kết quả r1c: "Đo thêm chữ viết tay và ảnh chụp thật". Vòng này đo theo yêu cầu đó, và không đổi kết luận của r1c.

### 13.1 Dữ liệu

| Phần | Nguồn | Nội dung |
|---|---|---|
| `photo` | `Delores-Lin/MDPBench` @`b17f061400103313fd92094395b82e0bf9fcf386`, Apache-2.0 | 56 ảnh chụp thật của 28 tài liệu tiếng Việt: giấy cong, nhăn, thiếu sáng, đèn flash, chụp màn hình, có ảnh nằm ngang. 12 trong 40 tài liệu có công thức bị loại; mỗi tài liệu lấy 2 trong 3 ảnh theo `SEED` 22502 |
| `hand` | `HenryBui/vietnamese_handwriting_line_ocr` @`e9ae860f5a32b3534ef79883ef36883089c70126`, tệp test | 201 dòng của UIT-HWDB-line test |

- Mọi ảnh được dựng thẳng theo EXIF, chuyển RGB, thu về tối đa 2000 px mỗi cạnh, đúng cách `ocr_worker` xử lý ảnh tải lên.
- `hand` là nét bút trên máy tính bảng, từng dòng một, không phải trang giấy chụp; bài báo gốc nói tập test có 6 người viết. Dữ liệu gốc (HANDS-VNOnDB) chỉ cho nghiên cứu phi thương mại, nên chỉ dùng để đo, không đưa vào repo hay sản phẩm.
- Digest nội dung (`truth_sha256`): `photo` `0a46dbd684d777140ce575f6be1b128ca9a625a8fec821be05a441e7e621f77a`, `hand` `4b486444eb332f73cc0bd8c28cf2b2ba4dfbafa27699bc70787b3ed881a3a85a`.

### 13.2 Arm, chỉ số và luật

- Arm: `core_vlm_product` (tham chiếu), `paddleocr_vl_18`, `paddleocr_vl_18_bare`, cấu hình như §12.1. Thêm `core_vlm_legacy` ở phần `photo` để biết giới hạn 1024 token của sản phẩm ảnh hưởng bao nhiêu. Mỗi trang chạy một lần.
- `photo`: chỉ số chính là word F1 trung bình (không theo thứ tự đọc). `hand`: CER trên toàn bộ 201 dòng.
- **Tốt hơn tham chiếu** khi đủ ba điều: (1) `photo` word F1 cao hơn ít nhất 0.02, hoặc `hand` CER thấp hơn ít nhất 0.03; (2) khoảng tin cậy 95 % của hiệu số (bootstrap theo cặp, 2000 lần, `photo` lấy mẫu theo tài liệu) không chứa 0; (3) số trang bịa không nhiều hơn tham chiếu. Có lỗi lúc chạy ở một trong hai bên thì chưa kết luận.
- Báo cáo thêm: CER, dấu đúng, TEDS dạng sản phẩm, trang bịa, trang bị cắt, latency, VRAM.
- Kết quả chỉ để chủ dự án quyết định; không tự động đổi engine.
- Đã biết trước khi chạy: kết quả r1c ở §12.4. Chưa ảnh nào của hai phần này được chạy qua model.

### 13.3 Lệnh và digest

```bash
OUT=$HOME/.cache/ocr-eval-r2
python benchmarks/scripts/ocr_eval_r1.py run --arm core_vlm_product --reps 1 --corpus $OUT/PART --out $OUT/PART-core.json
python benchmarks/scripts/ocr_eval_r1.py run --arm core_vlm_legacy --reps 1 --corpus $OUT/photo --out $OUT/photo-legacy.json
python -m benchmarks.scripts.ocr_eval_r1c paddle --arm paddleocr_vl_18 --reps 1 --corpus $OUT/PART --out $OUT/PART-pipeline.json
python -m benchmarks.scripts.ocr_eval_r1c paddle --arm paddleocr_vl_18_bare --reps 1 --corpus $OUT/PART --out $OUT/PART-bare.json
python -m benchmarks.scripts.ocr_eval_r2 score PART --corpus $OUT/PART --out $OUT/PART-report.json $OUT/PART-*.json
```

`PART` là `photo` rồi `hand`; các lệnh chạy lần lượt.

- `benchmarks/ocr_eval/real_pages.py`: `eaa6a526571589089b95e0449e36632b7e7f0a947bdc85ccff982db357ae3abd`
- `benchmarks/ocr_eval/real_score.py`: `b72a2e5e7047786193c29abae4ecd1e6d984cc33734d3c855718f275cf8e9e40`
- `benchmarks/scripts/ocr_eval_r2.py`: `6c86cf67482ed8874c9dc51a3fa74407638a44a56b2de39725bca4e115b86ba3`

### 13.4 Kết quả

Chạy ngày 2026-12-27, 02:03:53–02:45:32, commit `2c6604a6`, cây sạch, không có CI, CORE thường trú; 0 lỗi lúc chạy.

**`photo`: 56 ảnh chụp thật, 20 ảnh có bảng**

| Arm | word F1 | CER | Dấu đúng | TEDS SP | Trang bịa | Trang bị cắt | p50 s | p95 s | VRAM MiB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `core_vlm_product` | 0.881 | 0.276 | 9935/12354 | 0.304 | 17 | 17 | 10.88 | 15.97 | thường trú |
| `core_vlm_legacy` | 0.931 | 0.243 | 10444/12354 | 0.461 | 13 | 0 | 8.96 | 19.39 | thường trú |
| `paddleocr_vl_18` | 0.937 | 0.225 | 10939/12354 | 0.691 | 7 | 0 | 3.82 | 5.44 | 2366 |
| `paddleocr_vl_18_bare` | 0.783 | 0.647 | 9100/12354 | 0.000 | 18 | 5 | 1.80 | 8.25 | 2362 |

**`hand`: 201 dòng viết tay**

| Arm | CER | WER | Dấu đúng | Dòng đúng hoàn toàn | Dòng bịa | p50 s |
|---|---:|---:|---:|---:|---:|---:|
| `core_vlm_product` | 0.099 | 0.231 | 1990/2502 | 51 | 11 | 0.88 |
| `paddleocr_vl_18` | 0.175 | 0.440 | 1439/2502 | 8 | 27 | 2.31 |
| `paddleocr_vl_18_bare` | 1.996 | 1.954 | 1443/2502 | 5 | 22 | 0.15 |

Theo luật §13.2, so với `core_vlm_product`:

- `photo`, `paddleocr_vl_18`: **tốt hơn** (+0.056, khoảng tin cậy 0.017 đến 0.099, ít trang bịa hơn).
- `photo`, `core_vlm_legacy`: cũng **tốt hơn** (+0.051, 0.010 đến 0.095).
- `photo`, `paddleocr_vl_18_bare`: không tốt hơn (−0.098).
- `hand`, `paddleocr_vl_18`: không tốt hơn, kém rõ (CER +0.076, 0.064 đến 0.089). Bản `bare` lặp vô hạn ở 2 dòng; bỏ 2 dòng nhiều lỗi nhất của nó thì CER vẫn là 0.168.

Phân tích thêm sau khi thấy kết quả (không đăng ký trước, chỉ để tham khảo):

- Hơn kém ở `photo` đến từ giới hạn 1024 token: 17/56 trang của `core_vlm_product` bị cắt. Trên 39 trang không bị cắt, F1 là 0.926 so với 0.925 của `paddleocr_vl_18`. Câu trả lời bị cắt được chấm như chữ thô, kể cả ký hiệu JSON, nên F1 và số trang bịa của nhóm này không chính xác.
- `paddleocr_vl_18` so với `core_vlm_legacy`: F1 không khác rõ (+0.006, −0.013 đến 0.028); TEDS cao hơn (+0.230, 0.080 đến 0.406).
- 16 ảnh chụp nằm ngang hoặc ngược: F1 0.845 / 0.872 / 0.911 / 0.732 theo thứ tự arm trong bảng, dù bước tự xoay trang của PaddleOCR đang tắt.

**Phát hiện về sản phẩm (đọc code, chưa tái hiện trên app):** `transcribe_image` báo `vision_incomplete_result` khi `finish_reason` khác `stop`, và `read_with_vision` dùng `VLM_MAX_TOKENS = 1024`. Vì vậy ảnh chụp nhiều chữ như 17 trang trên bị từ chối cả tệp thay vì trả một phần. Với PDF scan, một trang bị cắt làm hỏng cả tệp.

Giới hạn của vòng đo: `photo` chỉ có 28 tài liệu; phép đếm trang bịa tính cả chữ có thật trong ảnh mà bản mẫu không ghi; `hand` là từng dòng nét bút máy tính bảng, không phải trang giấy chụp. Chưa có phép đo nào trên giấy viết tay chụp bằng điện thoại.

**Đề xuất, chờ chủ dự án:** giữ Qwen3.5-9B làm engine đọc mặc định; sửa giới hạn 1024 token trước. PaddleOCR-VL-1.8 là lựa chọn thêm cho ảnh chụp có bảng, không dùng cho chữ viết tay.

## 14. Sửa giới hạn đọc trang (2026-12-27)

Chủ dự án duyệt ngày 2026-12-27: "Sửa giới hạn". Engine mặc định không đổi (Qwen3.5-9B).

- `PAGE_MAX_TOKENS = 4096` (trước: 1024) và `VISION_TIMEOUT_SECONDS = 100` (trước: 45) trong `vision_ocr.py`, dùng cho cả tệp đính kèm và OCR tệp đã lưu. `transcribe_image` vẫn mặc định 1024 để arm `core_vlm_product` của r1 và r2 giữ nguyên request.
- PDF quét: trang bị cắt (`vision_incomplete_result`) hoặc có bảng vượt 20 cột / 100 dòng (`vision_invalid_result`) được ghi vào `omitted_pages` kèm lý do; các trang khác vẫn được giữ. Không đọc được trang nào thì trả `vision_incomplete_result`. Lỗi của model (không trả lời, sai alias) vẫn từ chối cả tệp.
- Ảnh gửi lẻ quá dày vẫn bị từ chối, với thông báo gợi ý cắt thành từng phần.
- Tối đa 4 x 100 s cho phần model của một tệp; CLI chờ 960 s. Cloudflare Quick Tunnel ngắt sau khoảng 100 s nên PDF quét nhiều trang dày có thể bị ngắt; hướng dẫn: gửi từng trang.

**Đọc lại 17 ảnh từng bị cắt** qua `transcribe_image` trên CORE đang chạy (một lượt, có CI chạy cùng lúc; đây là kiểm tra sau sửa, không phải vòng đăng ký):

| Cấu hình | Đọc trọn | word F1 | Dấu đúng | TEDS (12 ảnh có bảng) | p50 / tối đa s |
|---|---:|---:|---:|---:|---:|
| 1024 token | 0/17 | 0.778 | 4176/5817 | 0.000 | 15.9 / 16.0 |
| 4096 token | 17/17 | 0.949 | 4823/5817 | 0.739 | 20.0 / 41.8 |
| `paddleocr_vl_18` | 17/17 | 0.964 | 5122/5817 | 0.693 | 5.0 / 12.8 |

Ghép với 39 ảnh không bị cắt của r2, cả 56 ảnh: F1 0.933 (PaddleOCR-VL 0.937), dấu đúng 85.7 % (88.5 %), TEDS 0.747 (0.691). Vì vậy lợi thế về bảng của PaddleOCR-VL ở §13.4 không còn sau khi sửa; cả ba hiệu số đều có khoảng tin cậy 95 % chứa 0 (F1 −0.015 đến 0.026, dấu −0.018 đến 0.080, TEDS −0.179 đến 0.063); phần hơn rõ còn lại là tốc độ. **Đề xuất cập nhật:** chưa cần thêm PaddleOCR-VL-1.8 vào sản phẩm.
