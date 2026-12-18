# ADR-225: Đánh giá OCR tài liệu MODEL-EVAL-006 (OvisOCR3, Nemotron-3.5-Parse, CORE VLM, Tesseract) và khung chọn engine OCR-2

**Ngày:** 2026-12-17

**Trạng thái:** Đề xuất. Phần đánh giá là code benchmark offline. Khung OCR-2 nằm sau `ASSISTANT_OCR_ENGINE`, mặc định `core_vlm`, chưa nối vào route nào của sản phẩm. Bản đăng ký vòng r1 (§3 đến §8) được khóa lần đầu trong commit đầu của nhánh `bench/ocr-eval-ovisocr3`. Sau review ngày 2026-12-17 (bộ chấm có thể báo đạt khi thiếu bằng chứng), bản đăng ký được **làm lại** trong commit thứ hai, ~~vẫn trước mọi lần chạy đo thật~~: các điểm đổi ghi ở §8.1. **Đính chính 2026-12-18:** câu gạch là sai; một lần chạy 5 arm đã được làm trên bản đăng ký đầu (`2cd1f49`) lúc 23:03–23:22 +0700 ngày 2026-12-17, trước commit đăng ký lại, và không có `report.json` hay ghi chép chấm nào (§8.2). Chỉ bản đăng ký mới có hiệu lực, và lần chạy chính thức là lần chạy mới r1b ở §8.2. Kết quả ghi ở §9.

**Gốc:** `production` `d193eb0`.

**Liên quan:** ADR-029, ADR-087 (OCR native và đánh giá chất lượng CORE; yêu cầu bằng chứng MODEL-EVAL-006 trước khi thay engine), ADR-085/086 (ảnh trong chat), ADR-089 (golden ảnh, bảng), ADR-204 (worker GPU theo job), `docs/NEMOTRON_PARSE_OCR_BENCH_2026-12-08.md`. Gói kế hoạch: OCR-1 (đánh giá này), OCR-2 (đổi engine, cần chủ dự án duyệt), INFRA-2 (lease GPU ngắn).

---

## 1. Bối cảnh

- Đường OCR hiện tại:
  - Ảnh và trang PDF quét trong chat luôn đi qua CORE vision (Qwen3.5-9B Q6_K + mmproj-bf16), tối đa `MAX_VLM_PAGES = 4` trang mỗi tệp, hạn 45 s mỗi trang, đầu ra JSON `{text, tables, uncertain_regions}` có schema chặt (`apps/api/services/vision_ocr.py`).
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

~~Chưa chạy.~~ Chưa có lần chạy chính thức (r1b, §8.2). Lần chạy ngày 2026-12-17 trên bản đăng ký đầu (§8.2) không có `report.json` hay ghi chép chấm nào, và không phải kết quả của MODEL-EVAL-006.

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
- Rollback: bỏ cờ hoặc đặt `core_vlm`. Văn bản đã ingest không đổi. Xóa `models/candidates/ocr/ovisocr3*` nếu cần bỏ hẳn.

## 11. Rủi ro và giới hạn

- Corpus r1 là tổng hợp (font sạch, nhiễu mô phỏng) và chỉ có N = 23 trang. Nó không thay được tài liệu thật, chữ viết tay hay PDF nhiều trang. Vì thế đạt r1 không đủ để đổi engine.
- GGUF của OvisOCR3 là bản chuyển đổi của cộng đồng: đã ghim revision, kiểm SHA-256, và đo so với BF16 (G7).
- Tiền xử lý của llama.cpp có thể khác vLLM. Bản tham chiếu BF16 dùng Transformers chứ không phải vLLM 0.22.1 chính thức. Transformers 5.14.1 không có kernel `flash-linear-attention`, nên latency của A6 không có ý nghĩa và không được dùng cho gate.
- Latency của CORE trong r1 đo khi CORE rảnh. Khi CORE đang phục vụ chat, OCR qua CORE phải xếp hàng, nên lợi thế của một worker riêng là lớn hơn con số đo được.
- Mọi OCR bằng VLM đều có thể bịa trên trang trắng hoặc trang hỏng, và không có confidence hiệu chỉnh. Nhãn cần review được giữ.
