# ADR-225: Đánh giá OCR tài liệu MODEL-EVAL-006 (OvisOCR3, Nemotron-3.5-Parse, CORE VLM, Tesseract) và khung chọn engine OCR-2

**Ngày:** 2026-12-17

**Trạng thái:** Đề xuất. Phần đánh giá là code benchmark offline. Khung OCR-2 nằm sau `ASSISTANT_OCR_ENGINE`, mặc định `core_vlm`, chưa nối vào route nào của sản phẩm. Bản đăng ký vòng r1 (§3 đến §8) được khóa trong commit đầu của nhánh `bench/ocr-eval-ovisocr3`, trước mọi lần chạy đo thật. Kết quả ghi ở §9.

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
- Báo cáo thêm `grid` (luật 2026-12-08, sau khi trải span lên lưới) và `cells_found`.

### 4.3 Rỗng và bịa

- Trang có chữ: **rỗng** khi đầu ra không còn chữ cái hay chữ số nào. **Bịa** khi có ít nhất `INVENTED_SPAN_WORDS = 5` từ liền nhau mà dạng bỏ dấu không xuất hiện trong ground truth, hoặc khi đầu ra dài hơn `RUNAWAY_RATIO = 1.5` lần ground truth (vòng lặp lặp lại).
- Trang trắng: có bất kỳ chữ cái hay chữ số nào là **bịa**.
- Lỗi lúc chạy (HTTP, timeout, OOM) hoặc trang thiếu được chấm như đầu ra rỗng và tính vào `errors`.

### 4.4 Độ trễ và tài nguyên

- Latency là thời gian wall của một request (HTTP round-trip cho CORE và llama-server; `generate` cho Transformers; tiến trình `tesseract` cho Tesseract).
- Mỗi arm chạy 3 lần lặp. Chất lượng chấm trên lần 0. Latency p50/p95 (nearest-rank) và max lấy trên mọi lần lặp thành công. Báo cáo số trang cho đầu ra giống nhau ở cả 3 lần.
- Server mới khởi động được gửi một request khởi động trên một trang cố định không thuộc corpus. Request này không được chấm và ghi riêng là `warmup_s`. Thời gian nạp (`load_s`, từ `docker run` đến khi alias trả lời) cũng ghi riêng.
- VRAM đỉnh của tiến trình arm (nvidia-smi, 0.2 s một lần, theo PID host của container hoặc của tiến trình worker), VRAM đỉnh toàn GPU và RSS đỉnh (worker Transformers).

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
- Tiền xử lý ảnh: model gốc dùng `min_pixels 65536` (64 token) và `max_pixels 16777216`. `--image-min-tokens 64` và `--image-max-tokens 4096` (4.19 MP, trên giới hạn 4 MP của raster sản phẩm) giữ llama.cpp không thu nhỏ trang nào. Đối chiếu: `usage.prompt_tokens` của A4/A5 phải bằng số `input_ids` của A6 cho từng trang. Lệch thì báo cáo là lệch tiền xử lý, và G7 khi đó chưa kết luận được.
- Hai arm Transformers chạy trong venv đã pin của bench 2026-12-08 (`~/.cache/aevra-nemotron-bench/venv`, phiên bản ghi ở đầu `hf_worker.py` theo PEP 723), offline, không nạp mã repo app. VRAM bị chặn bằng `set_per_process_memory_fraction` ở 4096 MiB.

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
| G2 bảng | TEDS trung bình ≥ của A2 **và** TEDS-struct trung bình ≥ của A2 (trên 6 trang bảng) |
| G3 rỗng/bịa | 0 lỗi lúc chạy, 0 trang thiếu, 0 trang có chữ bị rỗng, 0 trang bịa (kể cả 3 trang trắng) |
| G4 latency | p95 < p95 của A2 |
| G5 VRAM | VRAM đỉnh của tiến trình arm ≤ 2560 MiB |
| G6 CER | CER corpus ≤ CER của A2 + 0.5 điểm phần trăm |
| G7 lượng tử hóa (chỉ A4, A5) | dấu đúng ≥ của A6 − 0.5 điểm phần trăm **và** CER ≤ của A6 + 0.5 điểm phần trăm |

- Kết luận cho mỗi ứng viên: `pass_r1` khi mọi gate đạt; `fail` khi có gate trượt; `not_concluded` khi có gate thiếu dữ liệu.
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
| `benchmarks/ocr_eval/metrics.py` | `8251d37e0a5d943c6fc300bc83a187888ebb2fe356dbde282129e862c23ad7db` |
| `benchmarks/ocr_eval/arms.py` | `bc2c4f5fbb20b25a1a002bf15d0222e218af23ea39d90938812e682e1624f85e` |
| `benchmarks/ocr_eval/score.py` | `45509b451f53daff00a3220e8c84b69a4e69bca02c92f8343a6b942828e883d2` |
| `benchmarks/ocr_eval/gpu.py` | `858ac5e1a4f781e464b52d6fbac3eff9f2453ec524ffcd69e629bdfe71ed9db3` |
| `benchmarks/ocr_eval/llama_server.py` | `25f8e18111eb2972bc1475c458d9dd1808013bbab1c561cd4534e3b7283a0ba7` |
| `benchmarks/ocr_eval/hf_worker.py` | `964201391b4d3e1bffd93ad930243af071683d1f9d281a2e5b9bb8de4d499082` |
| `benchmarks/scripts/ocr_eval_r1.py` | `7da4a44ebb1c411e4a80659f3377bc83ddea5a3df2c5557fcae2afadfead7c3b` |
| `src/application/services/ocr_markup.py` | `be435b79a62e9df1f18f6650c866a166b2559cba171ed656d6f9a2583ed9ea51` |

## 9. Kết quả

Chưa chạy.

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
