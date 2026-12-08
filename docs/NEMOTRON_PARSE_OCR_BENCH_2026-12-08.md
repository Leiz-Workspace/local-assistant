# Benchmark OCR tiếng Việt: nvidia/Nemotron-3.5-Parse (2026-12-08)

**Phạm vi:** chỉ đo để đánh giá, không thay đổi sản phẩm, không sửa code repo. Owner đã duyệt việc tải trọng số để benchmark (license OpenMDW-1.1). Việc đưa model vào sản phẩm vẫn cần ADR và owner duyệt riêng.

## 1. Thiết lập

| Mục | Giá trị |
|---|---|
| Model | `nvidia/Nemotron-3.5-Parse`, release 3.5.0 (2026-10-17), 630.8M tham số (`unique_parameters` = 630,800,496) |
| Revision đã pin | `b2df0e5fcedd292f502e92255d5d3db5b8070685` |
| SHA-256 `model.safetensors` | `81dd7609c589f3694ce75520c25af5010953231358de6aec4d03e8c6aac787e9` (khớp `reference/model/runtime_compatibility.json`) |
| Dung lượng tải | `model.safetensors` 2,523,266,640 byte (trọng số lưu FP32), tổng 2.4 GiB gồm helper. Lưu ý: lớn hơn con số "khoảng 1.3 GB" trong yêu cầu, vì file gốc ở FP32 và chỉ được ép sang BF16 khi load. Không tải `dflash2/` (drafter cho vLLM) và thư mục `reference/parsebench`. |
| Lệnh tải | `uv tool run --from huggingface_hub hf download nvidia/Nemotron-3.5-Parse <files> --revision <sha> --local-dir ~/.cache/aevra-nemotron-bench/model` |
| Runtime | venv riêng `~/.cache/aevra-nemotron-bench/venv` (uv, Python 3.12): `torch==2.11.0+cu130`, `torchvision==0.26.0`, `transformers==5.14.1`, `timm==1.0.22`, `einops==0.8.1`, `accelerate==1.12.0`, `numpy==2.2.6`, `safetensors==0.8.0`, `beautifulsoup4==4.13.3`. Đúng ràng buộc trong `pyproject.toml` của repo model (`transformers>=5.14.1,<5.20`, `torch>=2.11.0,<2.14`). |
| Biến môi trường khi chạy | `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `HF_MODULES_CACHE` và `TMPDIR` trỏ vào `~/.cache/aevra-nemotron-bench`, `local_files_only=True` |
| Cách gọi | Transformers theo model card: `AutoModel/AutoProcessor.from_pretrained(..., trust_remote_code=True)`, BF16 trên GPU, FP32 trên CPU, greedy, `repetition_penalty=1.1`, `max_new_tokens=4096`, `add_special_tokens=False` |
| Prompt | `full` = `</s><s><predict_bbox><predict_classes><output_markdown><predict_text_in_pic>` (mặc định của model card); `plain` = `</s><s><no_bbox><no_classes><output_plain><predict_text_in_pic>` (chế độ chỉ lấy text của model card) |
| Phần cứng | RTX 4070 Ti SUPER 16 GB dùng chung với CORE llama (`qwen3.5-9b-core`, khoảng 8.8 đến 9.0 GB), voice tắt. Trước khi load GPU còn trống 5846 MiB (ngưỡng tối thiểu 3500 MiB), nên chạy GPU. |

Không restart hay dừng service/container nào. Tiến trình benchmark đã thoát sau khi chạy xong; `nvidia-smi` xác nhận không còn tiến trình benchmark nào giữ GPU.

## 2. Review code `trust_remote_code`

Trước khi chạy, đã đọc toàn bộ các file Python được `transformers` thực thi qua `auto_map`:

- `hf_nemotron_parse_config.py` (133 dòng): chỉ định nghĩa `PretrainedConfig`. Comment ghi rõ là không import repo encoder thứ hai.
- `hf_nemotron_parse_modeling.py` (275 dòng): RADIO ViT (timm `Block`) + neck + mBART decoder GQA + `generate`. Chỉ import `torch`, `timm`, `transformers`, không có I/O.
- `hf_prefix_geometry.py` (149 dòng): nội suy positional embedding, thuần tính toán tensor.
- `hf_nemotron_parse_processor.py` (501 dòng): resize/pad/patchify ảnh và tokenizer. Chỉ ghi file trong `save_pretrained` (benchmark không gọi tới) và in cảnh báo bằng `print`. `from_pretrained` chỉ gọi lại `AutoImageProcessor/AutoTokenizer` với cùng đường dẫn.
- `hf_logits_processor.py` (352 dòng): chỉ import `torch`, `collections`, `transformers`, `typing`. Không được load tự động.
- `run_transformers_inference.py`: script ví dụ, đọc để đối chiếu cách gọi, không chạy.

Postprocessing (`postprocessing.py`, `latex2html.py`, `nemotron_parse/postprocessing.py`, `tables.py`, `engine/*`, `engine/convert/*`): dùng `re`, `bs4`, `html`, `csv`, `json`, không có network hay subprocess. Đã grep toàn bộ 30 file `.py` (6370 dòng) theo các mẫu `subprocess|socket|urllib|requests|httpx|eval|exec|pickle|ctypes|os.system|open(|write`. Các điểm có I/O đều nằm ngoài đường chạy của benchmark: `nemotron_parse/inference.py` có client `httpx` tới `base_url` do người gọi truyền vào (dùng cho server vLLM) và ghi output vào thư mục do CLI chỉ định; `nemotron_parse/batch.py` dùng `multiprocessing`/`concurrent`; `engine/geometry.py` ghi crop/manifest JSONL tới đường dẫn được truyền vào. Không thấy mã ẩn, mã hóa base64 để thực thi, hay truy cập mạng ngầm.

Kết luận: không có dấu hiệu đáng ngờ, nên tiếp tục chạy. Thư mục `vllm_tied_patch/`, `reference/` (script ParseBench) và `tests/` không được tải và không được review.

## 3. Bộ test

9 ảnh, ground truth được biết chính xác:

| id | Mô tả |
|---|---|
| `01_para_dejavu` | Tiêu đề + 2 đoạn văn hành chính, DejaVu Sans 28px |
| `02_para_noto_serif` | Văn kể chuyện, nhiều dấu khó (ngoằn ngoèo, thuở, khuỷu), Noto Serif 27px |
| `03_numbered_articles` | "Điều 1/2/3" đánh số, DejaVu Serif 26px |
| `04_invoice` | Bố cục hóa đơn GTGT, 4 dòng hàng đánh số, số tiền có dấu chấm, Noto Sans 25px |
| `05_table_salary` | Bảng kẻ ô 4x6 (tên người có dấu), DejaVu Sans 26px |
| `06_small_font` | Chữ nhỏ 13px, khổ 900px |
| `07_scan_noisy` | Giả lập scan: xoay 1.8°, nhiễu Gauss sigma 18, blur 0.9, JPEG q55 |
| `08_scan_table` | Bảng phiếu nhập kho, xoay -1.2°, nhiễu, JPEG q60 |
| `09_fixture_table_vie` | `tests/fixtures/ocr/table-vie.png` có sẵn trong repo (bảng chỉ kẻ ngang, oracle 6/6 ô) |

Ảnh 01 đến 08 được tạo bằng Pillow (script `~/.cache/aevra-nemotron-bench/scripts/gen_data.py`, seed 7). Trong `tests/fixtures` không có ảnh tài liệu tiếng Việt thật nào khác có ground truth đầy đủ. `d63/table.png` chỉ có oracle cho từng câu hỏi nên không dùng.

## 4. Chỉ số

- **CER**: khoảng cách Levenshtein / số ký tự ground truth, sau khi chuẩn hóa NFC, casefold, gộp khoảng trắng và bỏ markup (token điều khiển/tọa độ của Nemotron, `\begin{tabular}`, `&`, `|`, `#`, `**`). CER corpus là tổng số edit chia cho tổng số ký tự.
- **CER bỏ dấu**: tính như trên sau khi bỏ mọi dấu (NFD, bỏ combining mark, `đ` thành `d`). Nếu CER bỏ dấu thấp hơn nhiều so với CER thì lỗi chủ yếu nằm ở dấu.
- **Độ chính xác dấu (từ)**: lấy các từ có dấu trong ground truth, căn hàng theo dạng bỏ dấu, rồi đếm số từ khớp chính xác cả dấu. Từ không căn hàng được tính là sai. Tổng cộng 575 từ có dấu.
- **Ô bảng**: (a) `cells_found` = tỷ lệ ô ground truth xuất hiện như chuỗi con trong output (thô, áp dụng chung cho mọi hệ thống); (b) `grid` = khớp đúng vị trí hàng/cột khi output có cấu trúc bảng (LaTeX `tabular` hoặc dòng `|`). Tổng 3 bảng, 74 ô.
- **Latency**: thời gian wall cho mỗi trang. Riêng Nemotron chỉ tính `generate` (tiền xử lý không đáng kể); CORE VLM tính toàn bộ HTTP round-trip.

## 5. Kết quả

### Tổng hợp (9 trang)

| Hệ thống | CER corpus | CER bỏ dấu | Dấu đúng (từ) | Ô bảng tìm thấy | Grid đúng | Latency median / max | Bộ nhớ |
|---|---:|---:|---:|---:|---:|---:|---|
| Tesseract 5.5.0 `-l eng` (`--psm 3`) | 0.2603 | 0.1160 | 1/575 (0.2%) | 16.7% | không có | 0.17 s / 0.41 s | CPU |
| Tesseract 5.5.0 `-l vie+eng` (`--psm 3`, chạy bổ sung sau khi owner cài `tesseract-ocr-vie`) | 0.0583 | n/a | 540/575 (93.9%) | n/a | không có | 0.23 s / 0.30 s | CPU |
| CORE VLM `qwen3.5-9b-core` (live llama, `enable_thinking=false`, 9 call) | 0.0021 | 0.0018 | 571/575 (99.3%) | 100% | 3/3 bảng, 100% | 1.86 s / 5.01 s | không tốn thêm (đã nằm sẵn trên GPU) |
| Nemotron 3.5 Parse, prompt `full`, GPU BF16 | **0.0018** | **0.0003** | 570/575 (99.1%) | 100% | 3/3 bảng, 100% | **0.70 s / 1.50 s** | VRAM tiến trình đỉnh 1796 MiB (torch allocated 1450 MiB, reserved 1534 MiB); RSS đỉnh 4.3 GiB |
| Nemotron 3.5 Parse, prompt `plain`, GPU BF16 | 0.0103 | 0.0088 | 564/575 (98.1%) | 66.7% | 1/3 bảng | 0.67 s / 1.40 s | như trên (cùng tiến trình) |
| Nemotron 3.5 Parse, `full`, CPU FP32, 8 thread (2 trang) | giống GPU | | | | | 17.6 s (01), 14.0 s (05) | RSS đỉnh 3.3 GiB |

Khi chạy Nemotron, tổng VRAM GPU đạt đỉnh 11947 / 16376 MiB (cộng cả CORE llama và các tiến trình desktop). Thời gian load model là 12.1 s trên GPU (lần load đầu, gồm cả đọc file) và 0.9 s trên CPU (page cache đã nóng).

### Theo trang (CER)

| id | Tesseract eng | CORE VLM | Nemotron full | Nemotron plain |
|---|---:|---:|---:|---:|
| 01_para_dejavu | 0.237 | 0.000 | 0.005 | 0.005 |
| 02_para_noto_serif | 0.202 | 0.005 | 0.000 | 0.000 |
| 03_numbered_articles | 0.245 | 0.002 | 0.007 | 0.007 |
| 04_invoice | 0.175 | 0.000 | 0.000 | 0.000 |
| 05_table_salary | 0.398 | 0.000 | 0.000 | 0.000 |
| 06_small_font | 0.246 | 0.004 | 0.000 | 0.000 |
| 07_scan_noisy | 0.227 | 0.005 | 0.002 | 0.002 |
| 08_scan_table | 0.778 | 0.000 | 0.000 | 0.000 |
| 09_fixture_table_vie | 0.393 | 0.000 | 0.000 | **1.000 (output rỗng)** |

### Lỗi quan sát được

- **Nemotron `full`**: tổng cộng 6 lỗi từ. Lỗi lặp lại có hệ thống là `điều` thành `điểu` (4 lần, trên cả DejaVu Sans lẫn DejaVu Serif). Ngoài ra có `quý I` thành `quý l` và `lương` thành `lượng` (trên ảnh scan nhiễu). Không bịa nội dung và không bỏ dòng nào.
- **Nemotron `plain`**: trên fixture `table-vie.png` (bảng chỉ kẻ ngang), model trả về chuỗi rỗng ngay lập tức (1 token `</s>`), trong khi prompt `full` đọc đúng 6/6 ô. Vì vậy prompt `plain` không an toàn để dùng làm mặc định; nên dùng `full` rồi postprocess.
- **CORE VLM**: 4 lỗi từ: `Gióng` thành `Gió` (2 lần), `Hằng` thành `hàng`, và bỏ sót `ý` trong "tự ý". Cũng không bịa nội dung.
- **Tesseract eng**: mất gần như toàn bộ dấu (ví dụ `Thông báo về việc` thành `Thong bao vé viac`), làm vỡ cấu trúc bảng, đọc sai nặng trên bảng scan. Không dùng được cho tiếng Việt.
- Bộ helper `nemotron_parse.postprocess_document` chạy offline bình thường: chuyển LaTeX `tabular` sang HTML `<table>`, gán class (`Section-header`, `Text`, `List-item`, `Table`) và bbox.

### Tham chiếu từ model card (không phải đo trên máy này)

Theo MOSCAR (chữ tổng hợp, 50 trang) do NVIDIA công bố, `vie_Latn` có CER 0.44% với Parse 3.5, so với 3.77% của Parse 2.0.

## 6. Giới hạn

- Dữ liệu hoàn toàn tổng hợp (Pillow, font sạch, nền trắng), N = 9 trang, 575 từ có dấu, 3 bảng. Chưa có tài liệu scan thật, ảnh chụp điện thoại, chữ viết tay, bảng gộp ô, nhiều cột hay PDF nhiều trang. Kết quả chỉ là software smoke/benchmark nhỏ, không phải đo chất lượng tổng quát.
- Mức độ nhiễu và xoay ở các ảnh scan còn nhẹ. Cả Nemotron lẫn VLM đều gần bão hòa trên bộ này, nên chênh lệch CER giữa hai bên (0.18% so với 0.21%) không có ý nghĩa thống kê.
- Mỗi cấu hình chỉ chạy 1 lần, chưa đo phương sai. Lần chạy GPU đầu tiên có warm-up (1.40 s cho trang đầu).
- Latency của CORE VLM được đo khi CORE đang rảnh. Khi CORE đang phục vụ chat, OCR sẽ phải xếp hàng chung.
- Tesseract `vie` chưa được đo vì máy không có traineddata.
- `cells_found` là chỉ số thô (tìm chuỗi con). `grid` chỉ áp dụng được khi output có cấu trúc bảng.
- Chưa thử vLLM/DFlash2, double/triple pass, hay batch. Mới chỉ dùng Transformers single-pass.

## 7. Khuyến nghị

**Nên xem xét Nemotron 3.5 Parse như một OCR worker chạy theo yêu cầu (on-demand), nhưng chưa nên thay thế đường CORE VLM hiện tại và chưa nên áp dụng ngay.**

Lý do nên xem xét:
- Chất lượng tiếng Việt trên bộ tổng hợp ngang hoặc nhỉnh hơn CORE VLM: CER 0.18% so với 0.21%, CER bỏ dấu 0.03% so với 0.18%, dấu đúng 99.1% so với 99.3%, bảng 100% ở cả hai.
- Nhanh hơn khoảng 2.7 lần theo median (0.70 s so với 1.86 s mỗi trang), và không chiếm slot của CORE chat.
- Trả về layout có cấu trúc (bbox, class, bảng HTML/CSV/JSON), điều mà luồng VLM hiện tại không cung cấp. Phù hợp cho ingest tài liệu và RAG.
- Footprint nhỏ: khoảng 1.8 GB VRAM. Vừa với GPU đang chạy CORE (tổng đỉnh khoảng 11.9 GB) khi voice tắt, nhưng cần kiểm tra lại ngân sách VRAM khi bật voice.
- CPU fallback dùng được cho batch không gấp (khoảng 14 đến 18 s mỗi trang, RSS khoảng 3.3 GiB).

Điều kiện và rủi ro:
- Dùng prompt `full` kèm postprocess chính thức. Không dùng `plain` vì đã gặp output rỗng trên bảng kẻ ngang.
- Lỗi dấu có hệ thống (`điều` thành `điểu`) cho thấy vẫn cần cờ "cần review" như chính sách VLM hiện tại. Model không trả về confidence.
- Model dùng `trust_remote_code`, nên mỗi lần nâng revision phải pin SHA và review lại code.
- Trước khi quyết định, cần một benchmark trên tài liệu tiếng Việt thật (scan/ảnh chụp, có ground truth, N lớn hơn), đo thêm VRAM khi chạy đồng thời với voice, và lập kế hoạch tài nguyên, migration và rollback.

**Việc áp dụng model mới vẫn cần ADR trong `docs/ADR/` và owner duyệt rõ ràng.** Báo cáo này không thay đổi sản phẩm, cấu hình hay service nào.

## 8. Artifact (ngoài repo)

- Model, venv, script, dữ liệu, output thô: `~/.cache/aevra-nemotron-bench/` (model 2.4 GiB, venv 4.8 GiB). Có thể xóa khi không cần nữa.
- Script: `scripts/gen_data.py`, `scripts/run_nemotron.py`, `scripts/run_baselines.py`, `scripts/score.py`. Kết quả: `out/nemotron_gpu.json`, `out/nemotron_cpu.json`, `out/tesseract.json`, `out/vlm.json`, `out/scores.json`.

## Bổ sung: Tesseract `vie+eng` (chạy sau, cùng ngày)

Owner đã cài `tesseract-ocr-vie` trong lúc benchmark đang chạy. Tôi chạy lại riêng Tesseract `-l vie+eng` trên cùng 9 trang, dùng cùng script chấm điểm (`out/tesseract_vie.json`):
- **Đoạn văn thuần** (`01`, `02`, `03`, `04`, `06`, `07`): CER từ 0 đến 0.005, gần như hoàn hảo, kể cả ảnh scan nhiễu.
- **Bảng:** kém. `05_table_salary` có CER 0.263, `08_scan_table` có CER 0.741, `09_fixture_table_vie` có CER 0.179.
- **Toàn bộ 9 trang:** CER 0.0583, dấu đúng 540/575. Latency median 0.23 s, chỉ dùng CPU.

Kết luận tạm: với văn bản thuần, `vie+eng` (mặc định mới của mục 1.6) đã đủ tốt. Nemotron Parse hoặc CORE VLM chỉ thật sự cần cho bảng và layout phức tạp.
