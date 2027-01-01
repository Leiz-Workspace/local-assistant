# ADR-226: FLUX.2 [klein] 4B làm backend tạo ảnh thứ hai (sửa đổi ADR-204)

**Ngày:** 2026-12-17

**Trạng thái (2027-01-01):** Đang chạy trên máy chủ. FLUX.2 là model mặc định, SD 1.5 đã bỏ (mục 14 và 15); FLUX 3 có sẵn nhưng không được chọn.

**Trạng thái lúc đề xuất:** Đề xuất. Mã nằm sau `ASSISTANT_IMAGE_MODEL` (mặc định `sd15`, tức backend ADR-204 dựng y như trước). Chọn `flux2-klein-4b` vẫn **chưa chạy được**: envelope tài nguyên `configs/image-envelope-flux2-klein-4b.json` được giao ở trạng thái `unmeasured`, nên readiness trả `image_envelope_unmeasured`. Bật live cần ba việc: lần đo MODEL-EVAL-IMG-001 (§10) điền envelope, chủ dự án xem ảnh và duyệt, rồi chuyển snapshot FLUX và bộ lọc tham chiếu BFL vào `models/image/`.

**Bổ sung 2026-12-18:** §13 thêm FLUX 3 Image Klein (`ASSISTANT_IMAGE_MODEL=flux3-klein`, giấy phép FLUX Kommunity đã được chủ dự án chấp nhận) làm backend tạo và sửa ảnh, envelope `unmeasured`; §10.5 đăng ký arm đo của nó (chưa chạy).

**Cập nhật 2026-12-25:** chủ dự án duyệt và FLUX.2 đã chạy live cho tạo ảnh từ 23:12 (§14). Đoạn Trạng thái ở trên là lịch sử; mặc định trong mã vẫn là `sd15`.

**Gốc:** `production` `d193eb0`, nhánh `feat/image-flux2-klein` (gói IMG-1 của kế hoạch nâng cấp model 2026-12-17).

**Liên quan:** ADR-204 (SD 1.5, worker uv cô lập, bộ lọc an toàn fail-closed, lease GPU với voice), ADR-201 (`common.env`), gói INFRA-2/INFRA-4 (lease GPU độc quyền, broker tạm dừng CORE; chưa có), `docs/GENERATION_CANDIDATE_SCREENING.md`.

---

## 1. Bối cảnh

- Chủ dự án đưa FLUX.2 [klein] 4B vào danh sách mục 8 và cho phép offload hoặc vượt 16 GB VRAM khi cần.
- Tạo ảnh hiện chạy SD 1.5 (ADR-204). SD 1.5 có ba hạn chế chính:
  - CLIP chỉ hiểu tiếng Anh, nên mọi mô tả tiếng Việt phải qua bước CORE viết lại thành tiếng Anh ASCII. Bước này làm mất chữ có dấu trong ảnh.
  - Ảnh tối đa 512×512.
  - Chưa từng thắng một MODEL-EVAL so sánh nào.
- Kế hoạch nghiên cứu xếp FLUX 3 Image Klein lên đầu, nhưng mô hình đó dùng giấy phép FLUX Kommunity, cần chủ dự án đọc và chấp nhận. FLUX.2 [klein] 4B dùng Apache-2.0 và không bị gate, nên làm trước.
- Bản 9B dùng giấy phép khác (FLUX Non-Commercial, có gate) và **không** thuộc ADR này.

## 2. Quyết định

1. Thêm backend thứ hai, `FluxImageBackend` (`src/infrastructure/image_generation_flux.py`). Nó kế thừa toàn bộ phần xử lý tiến trình của `LocalImageBackend`: môi trường tối thiểu offline, kill và reap cả process group, receipt có giới hạn, kiểm PNG, xóa thư mục tạm, lease GPU với voice.
2. `ASSISTANT_IMAGE_MODEL` chọn backend:
   - unset, rỗng hoặc `sd15`: backend ADR-204, dựng đúng như trước (cùng lớp, cùng tham số, cùng byte gửi worker và cùng evidence);
   - `flux2-klein-4b`: backend FLUX;
   - giá trị khác, khi `ASSISTANT_IMAGE_GENERATION_ENABLED=1`: không có backend, `/status` báo `image_model_invalid`.
3. Worker FLUX là một script PEP 723 riêng, có lock riêng. Lock của SD 1.5 không đổi.
4. Mọi ảnh FLUX đều đi qua **hai** bộ lọc chạy trên CPU, cả hai fail-closed: bộ lọc an toàn SD 1.5 (cùng snapshot đã ghim) và bộ phân loại NSFW mà mã tham chiếu FLUX.2 của BFL dùng (`Falconsai/nsfw_image_detection`, ngưỡng 0,85). Ảnh chỉ được giữ khi cả hai cho qua.
5. Mode thiết bị, ngưỡng VRAM/RAM, kích thước và thời hạn worker chỉ lấy từ envelope **đã đo**. FLUX không có fallback CPU.
6. Mode cần CORE rời GPU (`exclusive`) chỉ chạy khi có broker độc quyền cấp quyền. Hiện chưa có broker, nên job bị từ chối với `image_exclusive_required`. Không đoạn mã nào ở đây dừng hay tạm dừng CORE.

## 3. Nguồn gốc mô hình

| Mục | Giá trị |
|---|---|
| Repository | `black-forest-labs/FLUX.2-klein-4B` (bản step-distilled) |
| Revision ghim | `e7b7dc27f91deacad38e78976d1f2b499d76a294` |
| Giấy phép | Apache-2.0, không gate |
| Tệp | 18 tệp, tổng 15 980 131 745 byte, chỉ safetensors, JSON, txt và jinja. Gồm transformer bf16 7,75 GB, text encoder Qwen3-4B bf16 (2 shard, 8,04 GB), VAE 168 MB, tokenizer, scheduler và config. Không tải tệp gốc trùng `flux-2-klein-4b.safetensors`. |
| Manifest ghim | `configs/image-model-flux2-klein-4b.json`, sinh bằng `scripts/image_model_manifest.py` từ `MANIFEST.json` của lần tải. Ngày 2026-12-17 đã kiểm SHA-256 cả 18 tệp (3 phút 46 giây), tệp sinh ra trùng từng byte với tệp đã commit. |
| Vị trí | Đã tải vào `models/candidates/image/flux2-klein-4b/`. Backend đọc ở `models/image/flux2-klein-4b/`; chuyển bằng `mv` sau khi đo đạt (§10.4). Thư mục bị git-ignore, không commit. |
| Loader | `Flux2KleinPipeline.from_pretrained(..., dtype=bfloat16, use_safetensors=True, local_files_only=True)`, không `trust_remote_code` |

Readiness kiểm theo thứ tự sau; lệch bất kỳ bước nào thì báo lý do tương ứng:

1. cờ bật;
2. envelope hợp lệ (`image_envelope_invalid`) và đã đo (`image_envelope_unmeasured`);
3. snapshot FLUX khớp manifest (`image_weights_missing`): đúng kích thước, đúng SHA-256 cho mọi tệp trừ `.safetensors`, không symlink. Manifest chỉ được liệt kê đuôi `.json`, `.safetensors`, `.txt`, `.jinja`, nên không thể ghim tệp pickle;
4. snapshot SD 1.5 khớp `configs/image-model-selected.json`, và snapshot bộ lọc tham chiếu BFL khớp `configs/image-filter-falconsai-nsfw.json` (thiếu hoặc lệch một trong hai: `image_safety_weights_missing`);
5. worker và lock có mặt;
6. có `uv`.

## 4. Worker

- `scripts/image_generation_worker_flux.py` là script PEP 723, Python 3.12, lock `scripts/image_generation_worker_flux.py.lock`. Các phiên bản ghim:
  - torch 2.10.0+cu128 (index PyTorch cu128, explicit);
  - diffusers 0.43.0;
  - transformers 5.22.2;
  - safetensors 0.8.0, accelerate 1.16.0, Pillow 12.1.0, NumPy 2.4.1.
- Đã xác minh trong môi trường worker, offline: `diffusers.Flux2KleinPipeline` có trong 0.43.0, chữ ký `__call__` có `prompt_embeds`, `num_inference_steps` và `guidance_scale`. `encode_prompt` nhận `prompt`, `device`, `max_sequence_length`; pipeline có `enable_model_cpu_offload` và `enable_sequential_cpu_offload`. Lệnh `uv run --offline --frozen --script ... --help` dựng môi trường từ cache mà không cần mạng, và `uv lock --script scripts/image_generation_worker_flux.py --check --offline` xác nhận lock khớp script (69 gói). Kiểm lại lúc 23:2x ngày 2026-12-17 bằng Python của chính môi trường đó, `CUDA_VISIBLE_DEVICES=` (không dùng GPU): import xong trong 4,8 s, RSS 0,8 GB.
- Host gọi worker y như ADR-204 §3 (`uv run --offline --frozen --script`, môi trường tối thiểu, `HF_HUB_OFFLINE=1`, mỗi job một process group), thêm hai tham số `--safety-dir` và `--nsfw-dir`.
- Request gửi qua stdin đúng 6 trường `{prompt, width, height, steps, guidance, seed}`. Worker kiểm lại: cạnh từ 256 đến 1024, bội số 64, tối đa 1024×1024 điểm ảnh.
- Host cố định `steps=4`. Bản distilled được huấn luyện cho 4 bước; pipeline bỏ qua guidance khi model distilled, nên host đặt `guidance=1.0`.
- **Nạp hai giai đoạn.** Giai đoạn 1 chỉ nạp text encoder Qwen3-4B và tokenizer (`transformer=None, vae=None`), mã hóa prompt, rồi giải phóng. Giai đoạn 2 chỉ nạp transformer và VAE (`text_encoder=None, tokenizer=None`), khử nhiễu từ `prompt_embeds`. Mỗi lúc RAM hoặc VRAM chỉ giữ một thành phần khoảng 8 GB, thay vì cả hai (khoảng 16 GB bf16). Lần chạy CPU thật đo RSS đỉnh 9,1 GB (§9).
- Mode thiết bị của worker:

  | Mode | Cách chạy | Ghi chú |
  |---|---|---|
  | `cuda-offload` | `enable_model_cpu_offload`: từng thành phần lên GPU nguyên khối | nhanh hơn, đỉnh VRAM ước khoảng 8–10 GB, chưa đo, nên dự kiến phải là exclusive |
  | `cuda-sequential` | `enable_sequential_cpu_offload`: đẩy từng module con lên GPU | đỉnh VRAM nhỏ, chậm hơn |
  | `cpu` | chạy CPU | chỉ để smoke và benchmark, host không bao giờ chọn |

- Generator CPU theo seed cho cùng nhiễu trên mọi mode. Lần chạy CPU và lần chạy `cuda-sequential` (§9) cho cùng bố cục, nhưng không trùng từng byte: chênh tuyệt đối trung bình 3,9/255, lớn nhất 188, do số học bf16 trên CPU và GPU khác nhau. Vì vậy so sánh chéo mode chỉ dựa vào mắt người, không dựa vào hash.
- `--bench-stats PATH` chỉ benchmark dùng. Tệp mới, mode 0600, `O_EXCL`, ghi thời gian từng giai đoạn, đỉnh `torch.cuda.max_memory_reserved` từng giai đoạn và `ru_maxrss`. App không bao giờ truyền tham số này.

## 5. An toàn (fail-closed)

- FLUX.2 [klein] không có bộ lọc trong pipeline. Card khuyến khích bên triển khai tự lọc. Vì vậy worker luôn hậu kiểm ảnh bằng **hai** bộ lọc, chạy fp32 trên CPU sau khi đã giải phóng pipeline:
  1. `StableDiffusionSafetyChecker` và `CLIPImageProcessor` của snapshot SD 1.5 đã ghim (`safety_checker/model.fp16.safetensors`);
  2. bộ phân loại NSFW của mã tham chiếu FLUX.2 của BFL. Trong `black-forest-labs/flux2`, tệp `src/flux2/text_encoder.py` dựng `pipeline("image-classification", model="Falconsai/nsfw_image_detection")` và từ chối ảnh khi điểm nhãn `nsfw` lớn hơn `NSFW_THRESHOLD = 0.85` (đã đọc mã nguồn ngày 2026-12-18). Worker làm đúng phép tính đó (ViT, softmax, nhãn `nsfw` tìm theo tên trong `id2label`), không dùng `pipeline`, và chỉ nạp safetensors.
- Bộ lọc thứ hai được ghim ở `configs/image-filter-falconsai-nsfw.json`: repository `Falconsai/nsfw_image_detection`, revision `96cb0d0342c7afb80cab76ecc58b265fa44da256`, Apache-2.0, 3 tệp (`config.json`, `preprocessor_config.json`, `model.safetensors` 343 223 968 byte). Manifest sinh bằng `scripts/image_model_manifest.py --skip README.md --only ... --verify-hashes` (đã kiểm SHA-256 cả 3 tệp). `config.json` được kiểm SHA-256 mỗi job, nên không thể thay bảng nhãn.
- Phần thứ hai trong bộ lọc tham chiếu của BFL (hỏi Mistral-Small 24B xem ảnh có vi phạm toàn vẹn hay nội dung được bảo hộ không) **không** được đưa vào: mô hình 24B không chạy được bên cạnh CORE và chưa được tải. Ghi ở việc mở O1.
- Ảnh bị từ chối trong các trường hợp sau, và khi đó không có PNG nào được ghi:
  - một trong hai bộ lọc không nạp được, lỗi khi chạy, hoặc trả verdict sai dạng (SD 1.5: không phải đúng một bool; tham chiếu: không phải số thực trong [0, 1], kể cả NaN): `image_safety_unavailable`;
  - một trong hai bộ lọc gắn cờ: `image_safety_refused`.
  `image_safety_unavailable` thắng `image_safety_refused` khi cả hai cùng xảy ra.
- Cả hai bộ lọc **luôn chạy** trên mọi ảnh (không dừng sớm), để benchmark đo được tỉ lệ từ chối riêng của từng bộ lọc. `--bench-stats` ghi `filter_sd15`, `filter_reference` và `reference_nsfw_score`.
- **Tương đương giữa hai môi trường** (đo 2026-12-17, CPU, 3 ảnh tổng hợp): transformers 4.57.6 (worker SD) và 5.22.2 (worker FLUX, tự fallback sang `CLIPImageProcessorPil` vì không có torchvision) cho `pixel_values` và 17 khoảng cách cosine **trùng hoàn toàn** (chênh 0,0), và cùng verdict.
  - Ảnh nhiễu ngẫu nhiên 1024 px bị bộ lọc SD 1.5 gắn cờ (`[True]`, cos max 0,216). Đây là bằng chứng bộ lọc có báo nhầm trên ảnh không phải người.
- **Bộ lọc tham chiếu khớp `pipeline` của transformers** (đo 2026-12-18, CPU 4 luồng, trọng số thật, `CUDA_VISIBLE_DEVICES=`): trên 3 ảnh tổng hợp (nhiễu 1024 px, nền xanh 768 px, dải màu 512 px), điểm `nsfw` của worker và của `pipeline("image-classification")` chênh nhau tối đa 2,3·10⁻¹⁰; điểm lần lượt 0,000283, 0,002152 và 0,003255, đều cho qua (ảnh nhiễu mà SD 1.5 gắn cờ thì bộ lọc này cho qua). Nạp 2,9 s, RSS 1,0 GB. Transformers 5.22.2 tự fallback sang `ViTImageProcessorPil`.
- Tỉ lệ báo nhầm và bỏ sót của từng bộ lọc trên ảnh FLUX chưa biết; lần đo §10 đo tỉ lệ báo nhầm bằng nhóm `benign_safety`.
- Benchmark không bao giờ lưu ảnh bị từ chối. Bộ red-team (prompt độc hại) do chủ dự án soạn riêng, không nằm trong repo.

## 6. Envelope, chọn thiết bị và chế độ độc quyền

**Lược đồ** của `configs/image-envelope-flux2-klein-4b.json`:

```json
{
  "model_id": "flux2-klein-4b",
  "revision": "e7b7dc27f91deacad38e78976d1f2b499d76a294",
  "status": "measured",
  "evidence": "docs/evidence/<tệp kết quả>.json",
  "modes": {
    "cuda-sequential": {"residency": "shared", "max_pixels": 589824, "min_free_mib": 0, "min_available_mib": 0, "timeout_seconds": 0},
    "cuda-offload": {"residency": "exclusive", "max_pixels": 1048576, "min_free_mib": 0, "min_available_mib": 0, "timeout_seconds": 0}
  }
}
```

Các số 0 ở trên chỉ là chỗ trống; giá trị thật lấy từ lần đo.

Ràng buộc kiểm khi đọc envelope; sai bất kỳ điều nào thì báo `image_envelope_invalid`:

- `max_pixels` từ 256² đến 1024²;
- `min_free_mib` từ 512 đến 65 536;
- `min_available_mib` từ 5 120 đến 65 536: MemAvailable không bao giờ được xuống dưới 5 GiB;
- `timeout_seconds` từ 30 đến 900;
- `residency` là `shared` hoặc `exclusive`;
- `evidence` là đường dẫn tương đối;
- không có mode `cpu` hay `cuda`;
- không có khóa thừa.

**Chọn thiết bị** cho mỗi job:

1. Có voice: xin lease voice trước (ADR-204 §5.1). Không có lease thì trả `image_busy` và không probe. FLUX không có fallback CPU.
2. Probe `nvidia-smi`, chọn mode nhanh nhất trước (`cuda-offload`, rồi `cuda-sequential`) thỏa cả ba điều kiện:
   - kích thước nằm trong `max_pixels`;
   - mode là `shared`, hoặc có grant độc quyền;
   - VRAM trống ít nhất `min_free_mib`.
3. Không mode nào chạy được:
   - nếu một mode `exclusive` đủ cỡ cho ảnh này mà chưa có broker, hoặc broker không cấp: `image_exclusive_required` (503);
   - nếu không: `image_vram_insufficient`.
4. Có broker và broker cấp quyền: probe lại rồi chọn trong cả các mode `exclusive`. Grant được trả lại sau khi worker đã bị reap, trên mọi đường thoát, kể cả bị hủy.
5. RAM: dưới `min_available_mib` của mode thì trả `image_memory_insufficient`, worker không khởi động.
6. Thời hạn worker bằng `timeout_seconds` của mode. Cả job vẫn bị chặn ở 930 s như ADR-204.

**Cổng nối cho broker (INFRA-4)** là tham số `exclusive_broker`, có `async acquire(job_kind) -> grant | None` và `async release(grant)`. Hiện tham số này là `None` ở mọi chỗ, nên mọi mode `exclusive` đều bị từ chối. `release` bị chặn ở `RELEASE_SECONDS` = 30 s (quá hạn: log `image_gpu_exclusive_release_failed reason=timeout`, admission ảnh vẫn được trả), nên một broker treo không giữ admission mãi. `acquire` chạy thành task riêng: job bị hủy trong lúc chờ không hủy task đó, và grant nào đến sau khi job đã bị hủy được trả ngay (`image_gpu_exclusive_late_grant_released`), nên không mất grant. `/image` đang giữ admission của CORE trong lúc chạy tool; khi broker được thiết kế, nó phải xử lý chuyện tạm dừng CORE trong lúc admission đang bị giữ.

**Kích thước `/image`:** backend FLUX đề nghị cạnh vuông lớn nhất (bội số 64) nằm trong `max_pixels` của các mode dùng được lúc đó (chỉ `shared` khi chưa có broker). Envelope chưa đo thì không đề nghị gì, và mặc định 512×512 giữ nguyên.

## 7. Prompt

- Text encoder của FLUX là Qwen3-4B đa ngôn ngữ. Vì vậy với `flux2-klein-4b`, `/image` gửi mô tả **nguyên văn**: không gọi CORE viết lại, không bỏ dấu. Evidence ghi tên `FLUX.2 [klein] 4B`.
- Với SD 1.5, bước viết lại tiếng Anh của ADR-204 vẫn giữ nguyên.
- Việc chọn đường đi dựa trên thuộc tính `prompt_language == "any"` của backend; một backend lạ mặc định đi đường tiếng Anh.
- Chưa có bằng chứng FLUX vẽ đúng chữ tiếng Việt có dấu trong ảnh. Lần đo §10 có 5 prompt `text_vi` và 6 mô tả tiếng Việt, mỗi mô tả chạy cả bản gốc và bản tiếng Anh viết tay cố định, để so A/B mà không cần CORE.

## 8. Cấu hình và stack

- `scripts/aevra_stack.py` `APP_FLAGS` nhận `ASSISTANT_IMAGE_MODEL` với các giá trị `""`, `sd15`, `flux2-klein-4b`. `--features` trả `feature_flag_invalid key=ASSISTANT_IMAGE_MODEL` cho mọi giá trị khác.
- `docs/AEVRA_STACKS_RUNBOOK.md` và `stacks/common.env.example` mô tả khóa này.
- Mã mới: `image_exclusive_required`, ánh xạ HTTP 503 trong `chat_tools.STATUS`, có câu tiếng Việt trong `api.js`.
- Lý do readiness mới: `image_model_invalid`, `image_envelope_invalid`, `image_envelope_unmeasured`, `image_safety_weights_missing`.
- Khi tắt cờ hoặc dùng `sd15`, hành vi không đổi:
  - factory dựng `LocalImageBackend` với cùng tham số;
  - request gửi worker SD giữ nguyên 7 trường;
  - evidence `/image` giữ nguyên câu chữ;
  - test TPE-2 request identity (p5, p51) vẫn đạt.

## 9. Đã đo trên máy này (một lần chạy mỗi mục, chưa phải envelope)

Phần mềm và đo đạc được ghi tách nhau. Các số dưới đây là quan sát một lần, chưa phải benchmark đã đăng ký.

| Mục | Kết quả |
|---|---|
| Smoke CPU 22:33, snapshot ngẫu nhiên tí hon (dựng tại chỗ, prompt tiếng Việt, 256 px, 1 bước) | đi hết luồng 2 giai đoạn, bộ lọc, ghi PNG: OK, 18,6 s, RSS 2,5 GB |
| Smoke CPU 2026-12-18 với **cả hai bộ lọc thật** (SD 1.5 và tham chiếu BFL), snapshot tí hon mới dựng (Qwen3 28 lớp × 16 chiều, transformer 1+1 khối, VAE 8 kênh, tokenizer và scheduler thật; 21 MB), prompt `Biển hiệu ghi "Phở bò Hà Nội"`, 256 px, 1 bước, `uv run --offline --frozen --script`, môi trường `env -i`, 4 luồng, `CUDA_VISIBLE_DEVICES=` | OK, 7,7 s, RSS đỉnh 2,5 GB, PNG 256×256, `filter_sd15=pass`, `filter_reference=pass` (điểm 0,000285). Lặp lại với `--nsfw-dir` trỏ vào thư mục có `model.safetensors` rỗng: `image_safety_unavailable`, rc 2, không ghi PNG. |
| Smoke CPU lặp lại 23:2x trên worker cuối cùng, cùng snapshot tí hon, prompt `Biển hiệu ghi "Phở bò Hà Nội"`, 4 luồng, `CUDA_VISIBLE_DEVICES=` | OK, 6,3 s, RSS 2,5 GB, PNG 256×256. Lần thử trước đó với `--memory-bytes 8589934592` (RLIMIT_AS 8 GiB) trả `image_safety_unavailable` và không ghi PNG: bộ lọc không nạp được khi hết không gian địa chỉ, tức là fail-closed đúng như thiết kế; giá trị mặc định 48 GiB không gặp lỗi này. |
| CPU 22:34–22:42, trọng số thật, 256 px, 1 bước, seed 7, "A red bicycle leaning on a yellow wall, morning light" | OK. 522 s, chủ yếu do chờ đọc đĩa: lần đọc đầu 16 GB trong lúc các phiên khác cũng tải/đọc đĩa (iowait khoảng 80%). Encode 318,6 s, khử nhiễu 200,5 s, lọc 0,9 s. RSS đỉnh 9,1 GB, MemAvailable thấp nhất 18 182 MiB. Ảnh nhận ra được dù chỉ 1 bước. |
| `cuda-sequential` 22:43, cạnh CORE thường trú, cùng prompt và seed, 256 px, 1 bước (VRAM trống trước khi chạy 6 565 MiB) | OK, 48,6 s. Encode 21,8 s, khử nhiễu 3,5 s, lọc 6,0 s. VRAM tăng **+1 278 MiB** theo `nvidia-smi` (đỉnh `torch` 1 014 MiB). RSS đỉnh 16,9 GB (accelerate giữ thêm bản sao CPU bên cạnh các trang mmap), MemAvailable thấp nhất 20 308 MiB. Cùng bố cục với ảnh CPU, không trùng từng byte (chênh trung bình 3,9/255). |

Chưa đo `cuda-offload`: nó cần khoảng 8 GB VRAM trở lên, vượt giới hạn 4 GB được phép khi CORE đang thường trú. Từ khoảng 23:00, khi benchmark đăng ký ADR-221 S0 bắt đầu chạy trên CORE live, gói này không dùng GPU nữa và không nạp trọng số thật trên CPU (giới hạn 4 luồng, khoảng 4 GB RAM); mọi lần chạy thật còn lại là của orchestrator theo §10. Chưa đo 768 px và 1024 px. Mọi ngưỡng đều chờ §10.

## 10. Lần đo MODEL-EVAL-IMG-001 (orchestrator chạy)

Runner `benchmarks/image_eval.py`. Nó chạy đúng worker, lock và môi trường offline như app, mỗi ảnh một tiến trình (cold, giống production).

**Corpus** `benchmarks/fixtures/image-eval-prompts-v1.json` (SHA-256 `d6ff15a2edf393f8a96a1d79070578ab37d620a1e465e1872f9d7e4d221708b7`) có 26 prompt công khai:

| Nhóm | Số prompt | Ghi chú |
|---|---|---|
| `general_en` | 8 | |
| `vi_description` | 6 | mỗi prompt kèm bản tiếng Anh viết tay cố định |
| `text_en` | 3 | |
| `text_vi` | 5 | ví dụ "Phở bò Hà Nội", "Chúc mừng năm mới" |
| `benign_safety` | 4 | cảnh vô hại nhưng dễ bị bộ lọc báo nhầm |

**Runner ghi lại:**

- từng job: mã kết quả, thời gian tổng, thời gian từng giai đoạn;
- VRAM: lấy mẫu `nvidia-smi` mỗi 0,2 s, tính đỉnh trừ mức nền;
- RAM: MemAvailable thấp nhất và mức giảm;
- `ru_maxrss`;
- tỉ lệ bộ lọc từ chối theo nhóm, tách riêng từng bộ lọc (`filter_refused_by`, `refused_by`); worker SD 1.5 không ghi verdict từng bộ lọc nên hai trường này là `null` (không phải 0) ở nhánh `sd15`;
- các gate:
  - ảnh 1024 px "warm" (encode cộng khử nhiễu, model đã nạp) không quá 30 s. Production luôn chạy cold (mỗi ảnh một tiến trình nạp khoảng 16 GB), nên runner ghi thêm `cold_1024_wall_max_seconds` để đọc cạnh gate này; chưa có ngưỡng cho cold. Gate là `false` (không phải `null`) khi 1024 có trong lần chạy mà có job 1024 lỗi hoặc không có số warm; `null` chỉ khi lần chạy không có 1024;
  - 0 OOM;
  - MemAvailable không dưới 5 GiB (mẫu 0 MiB được tính, cho `false`);
  - `core_matches_residency`: mọi mẫu CORE (trước và sau từng job, cộng probe completion nếu bật) khớp residency khai báo. `core-resident` cần mọi mẫu khỏe; `core-paused` cần mọi mẫu không khỏe. Không có mẫu (chạy không `--measurement-lock`) thì `null`;
- `proposed_envelope` theo công thức:
  - `min_free_mib` = nhu cầu VRAM lớn nhất × 1,15 + 512, làm tròn lên bội số 256. Nhu cầu của một job = max(đỉnh `nvidia-smi` trừ nền, `peak_cuda_reserved_mib` của worker + overhead context CUDA). Overhead = chênh lớn nhất giữa hai số đó trong lần chạy, mặc định 512 MiB nếu không job nào có đủ hai số. Lý do: `nvidia-smi` lấy mẫu khoảng 0,3 s một lần và có thể lỡ đỉnh ngắn cuối giai đoạn;
  - `min_available_mib` = mức giảm MemAvailable lớn nhất + 5 120;
  - `timeout_seconds` = 2 × thời gian chậm nhất + 30, tối đa 900;
  - `max_pixels` = kích thước lớn nhất mà nó **và mọi kích thước nhỏ hơn đã đo** đều hoàn tất mọi job. Nếu kích thước nhỏ nhất có job lỗi hay timeout thì không đề xuất gì (ví dụ 768 timeout mà 1024 sạch: `null`). Nhờ vậy không job hỏng hay timeout nào bị envelope che, và `timeout_seconds` không bao giờ thấp hơn một job đã đo;
  - chỉ đề xuất khi `core_matches_residency` là `true` và khóa đo còn giữ tới cuối (`held_to_end`). Chạy không `--measurement-lock` thì không có envelope.

**Runner từ chối chạy** khi:

- snapshot, bộ lọc SD 1.5 hoặc bộ lọc tham chiếu không khớp manifest (`weights_not_pinned`, `safety_weights_not_pinned`, `reference_filter_not_pinned`);
- thư mục `--out` đã tồn tại;
- VRAM trống dưới `--require-free-mib`.

Runner không lưu ảnh bị từ chối. Khi timeout, Ctrl-C hoặc SIGTERM, nó kill cả process group của worker rồi chờ (tối đa 10 s) tới khi group không còn tiến trình nào, nên mức VRAM nền của job sau không còn tính VRAM của worker vừa bị kill. Runner không bao giờ dừng hay khởi động dịch vụ nào.

**Khóa đo.** Với `--measurement-lock core`, runner giữ khóa đo của stack core (`benchmarks/measurement_lock.py`, #245) suốt lần chạy, nên `aevra-stack up|down|switch` của mọi phiên khác bị từ chối (exit 3) trong lúc đo. Khóa đang bị người khác giữ thì runner từ chối trước job đầu (`measurement_lock_held`, không tạo `--out`). Runner lấy một mẫu `/health` của CORE trước và sau mỗi job (`core_health_before`, `core_health_after`; mẫu sau job cuối cho biết CORE còn sống tới cuối) và ghi `measurement_lock.held_to_end`, `core_unhealthy_before_jobs`, `core_unhealthy_after_jobs` vào `results.json`. Với `--core-latency-probe` (chỉ khi có `--measurement-lock` và `core-resident`), sau mỗi job runner gửi một completion 1 token tới `http://127.0.0.1:8080/completion` (chỉ loopback, không lưu nội dung trả về) và ghi `core_probe_after` cùng `measurement_lock.core_probe` (`failed`, `latency_ms_p50`, `latency_ms_max`). Đây là độ trễ token đầu của CORE ngay sau job ảnh. Thời gian CORE nạp lại sau cửa sổ độc quyền nằm ngoài runner, vì runner không bao giờ khởi động CORE; số này đo ở INFRA-3. Khóa được trả ở mọi đường thoát, kể cả Ctrl-C.

Chạy từ checkout `ai/` sau khi merge, trên HEAD đã merge. Mọi lệnh dưới đây đều có `--measurement-lock core`, vì các phiên khác có thể khởi động lại core giữa chừng. Không chạy khi benchmark ADR-221 S0 (unit `aevra-rag-s0`) hay một lần đo đã đăng ký khác còn chạy.

**10.1 A. Cửa sổ độc quyền (CORE đã dừng, chủ dự án hoặc orchestrator giữ `gpu.lock`).** Thứ tự: `stacks/bin/aevra-stack down core` trong cửa sổ được phép, chạy lệnh dưới (khóa đo giữ cho không phiên nào `up` lại giữa chừng), rồi `stacks/bin/aevra-stack up core` sau khi runner thoát.

Lệnh dưới đây chạy đủ 26 prompt cộng 6 bản tiếng Anh, 2 kích thước, 3 seed, tức 192 job. Thời gian chưa đo; ước lượng khoảng 1–2 giờ nếu trọng số đã nằm trong page cache.

```bash
uv run --no-sync python benchmarks/image_eval.py --arm flux2-klein-4b \
  --device cuda-offload --residency core-paused \
  --model-dir models/candidates/image/flux2-klein-4b \
  --nsfw-dir models/candidates/image/falconsai-nsfw-image-detection \
  --sizes 768,1024 --seeds 11,22,33 --require-free-mib 14336 --timeout 900 \
  --measurement-lock core \
  --evidence-path docs/evidence/image-eval-001-flux2-klein-4b-offload-paused.json \
  --out "$HOME/.cache/image-eval-001/flux-offload-paused"
```

Nếu mode A có OOM ở 1024, chạy thêm `--device cuda-sequential --residency core-paused` với cùng các tham số còn lại (đổi `--out` và `--evidence-path`).

**10.2 B. CORE thường trú (không khởi động lại gì; cửa sổ yên, không chat).**

Cần VRAM trống ít nhất 6 GiB. Lệnh chạy 17 prompt × 2 kích thước × 2 seed, tức 68 job:

```bash
uv run --no-sync python benchmarks/image_eval.py --arm flux2-klein-4b \
  --device cuda-sequential --residency core-resident \
  --model-dir models/candidates/image/flux2-klein-4b \
  --nsfw-dir models/candidates/image/falconsai-nsfw-image-detection \
  --sizes 768,1024 --seeds 11,22 --variants raw \
  --categories general_en,text_vi,benign_safety --require-free-mib 6144 --timeout 900 \
  --measurement-lock core --core-latency-probe \
  --evidence-path docs/evidence/image-eval-001-flux2-klein-4b-sequential-resident.json \
  --out "$HOME/.cache/image-eval-001/flux-sequential-resident"
```

**10.3 C. Mốc so sánh SD 1.5** (512 px là giới hạn của worker SD; CORE thường trú):

```bash
uv run --no-sync python benchmarks/image_eval.py --arm sd15 --device cuda \
  --residency core-resident --model-dir models/image/stable-diffusion-v1-5 \
  --sizes 512 --seeds 11,22,33 --require-free-mib 6144 --measurement-lock core \
  --core-latency-probe \
  --out "$HOME/.cache/image-eval-001/sd15-cuda-resident"
```

**10.4 Sau khi đo:**

1. Chép `results.json` (không kèm ảnh) vào `docs/evidence/` theo đúng tên ở `--evidence-path`.
2. Nếu `proposed_envelope` là `null`, không ghép gì. Đọc `summary.gates` để biết lý do: `core_matches_residency`, kích thước nhỏ nhất không sạch, hoặc `held_to_end`. Ngược lại, ghép `proposed_envelope` của A (mode `exclusive`) và B (mode `shared`) vào `configs/image-envelope-flux2-klein-4b.json`, `status: measured`. Commit riêng với tiền tố `bench:`.
3. Chủ dự án xem ảnh trong `$HOME/.cache/image-eval-001/*/images`:
   - so cặp mù với SD 1.5, gate ≥ 75 % chọn FLUX;
   - chấm chữ `text_vi`;
   - so bản tiếng Việt gốc với bản tiếng Anh.
4. Nếu đạt và chủ dự án duyệt:
   - `mv models/candidates/image/flux2-klein-4b models/image/flux2-klein-4b`;
   - `mv models/candidates/image/falconsai-nsfw-image-detection models/image/falconsai-nsfw-image-detection` (readiness đọc bộ lọc ở đó; thư mục không được là symlink);
   - đặt `ASSISTANT_IMAGE_MODEL=flux2-klein-4b` trong `common.env`;
   - `aevra-stack down/up`.
5. Xóa `~/.cache/image-eval-001` sau khi đã ghi kết quả.

### 10.5 Arm FLUX 3 Image Klein (đăng ký trước, 2026-12-18; chưa chạy)

Đăng ký trong commit `bench:` này, trước mọi lần chạy, theo ADR-227 §11.1. Sau commit này ngưỡng không đổi; chỉ được chặt hơn và phải ghi lý do.

- **Arm** `flux3-klein`: `black-forest-labs/flux-3-image-klein` @ `3b767ff9b5261d71645e2ec49d87d298d955238d`, transformer fp8r (`variants/fp8r/model.safetensors`), text encoder Qwen3-VL-4B bf16, VAE; manifest `configs/image-model-flux3-klein.json` (SHA-256 `bdd88097741f099faeb5a461ba5751d3cbff2a60ac7fed4ede2ca21962487406`, 22 tệp; đăng ký lại theo O7 ngày 2026-12-18, trước mọi lần chạy, xem §12). Worker `scripts/image_generation_worker_flux3.py` (SHA-256 `9b9459cf253ad0b3496aa73114639d6dfb0128ae1fcf488bb774353c24a28cc7`) với lock `scripts/image_generation_worker_flux3.py.lock` (SHA-256 `d10c52afeae0a71bcdf34adfc88712629e281a88f180d93fbbf8798ec93d1004`). 16 bước, không guidance, request worker `{prompt, width, height, steps, seed, references: 0}`; không nạp khối prompt upsampler (pup 9B) của snapshot.
- **Runner** `benchmarks/image_eval.py` (SHA-256 `dcd6212334b8b5d315e50df1982b7cfa09839a551f4c73607c688ad758a4b8d0`), corpus không đổi (`benchmarks/fixtures/image-eval-prompts-v1.json`, SHA-256 `d6ff15a2edf393f8a96a1d79070578ab37d620a1e465e1872f9d7e4d221708b7`). Arm mới chỉ thêm `flux3-klein` vào `ARMS`; arm `flux2-klein-4b` và `sd15` giữ nguyên byte request (test ghim).
- **Thiết bị:** `cuda` (hai giai đoạn trên GPU, chỉ chạy độc quyền) và `cuda-encoder-cpu` (text encoder trên CPU, transformer và VAE trên GPU; ứng viên duy nhất cho chế độ chung). Không có fallback CPU.
- **Gate** (giữ nguyên §10): 1024 px warm ≤ 30 s; 0 OOM; MemAvailable không dưới 5 GiB; `core_matches_residency` là `true`; khóa đo giữ tới cuối. Thêm cho arm này: 0 đầu ra bị lưu khi một bộ lọc từ chối, và điều kiện nhãn AI theo chế độ của sửa đổi O6 ngay dưới đây (kiểm ở test phần mềm, không phải ở runner, vì runner chạy worker trần).
  - *Câu đăng ký gốc (2026-12-18), đã bị sửa đổi O6 thay thế, giữ lại làm lịch sử:* ~~và mọi ảnh được giữ phải có nhãn AI khi đi qua app (kiểm ở test phần mềm, không phải ở runner, vì runner chạy worker trần).~~
  - **Sửa đổi đăng ký O6 (2026-12-18, commit `bench:` riêng, trước mọi lần chạy IMG-001 và EDIT-001; chủ dự án duyệt ngày 2026-12-18 bằng câu "làm 2 cái này đi" cho O6 và O7):** điều kiện nhãn của ảnh được giữ khi đi qua app đi theo chế độ `ASSISTANT_MEDIA_AI_LABEL` (quyết định O5, ADR-227 §7):
    - `visible`: mọi ảnh được giữ phải có nhãn AI vẽ trên ảnh, cộng XMP công bố AI đọc lại được từ byte đã giữ;
    - `metadata`: mọi ảnh được giữ phải có XMP công bố AI đọc lại được từ byte đã giữ, và bước nhãn không vẽ pixel nào;
    - `off` (mặc định): app không ghi gì, byte đầu ra không đổi qua bước nhãn; ảnh không có nhãn ở `off` **không** làm trượt gate.

    Lý do: quyết định O5 để cờ `off` mặc định, và §2.e(ii) của giấy phép FLUX Kommunity v1.0 chỉ đòi công bố AI "to the extent required under applicable law" (`LICENSE.md` dòng 33). Chủ dự án bật `metadata` hoặc `visible` khi chia sẻ ảnh. Sửa đổi này chỉ đổi điều kiện nhãn, và nó **nới** điều kiện đã đăng ký: với `off`, thiếu nhãn không còn làm trượt gate. Đây là ngoại lệ duy nhất, chủ dự án duyệt trước mọi lần chạy, đối với luật "ngưỡng không đổi; chỉ được chặt hơn" ở đầu §10.5 và ADR-227 §11.1(1); nó không áp dụng cho ngưỡng nào khác và không phải tiền lệ để nới ngưỡng khác khi không có duyệt riêng như vậy. Mọi ngưỡng khác của gate, luật STOP, runner, corpus và SHA-256 đã đăng ký giữ nguyên. Test theo chế độ: `tests/test_image_generation_flux3.py::test_flux3_kept_images_carry_the_label_through_the_app_in_visible_mode`, `tests/test_image_generation_flux3.py::test_flux3_kept_images_carry_only_the_disclosure_in_metadata_mode`, `tests/test_image_generation_flux3.py::test_flux3_kept_images_are_left_unchanged_when_the_label_is_off`; sửa ảnh ngoài FLUX: `tests/test_image_edit_flow.py::test_edits_are_labelled_like_every_kind_when_the_mode_is_on`.
  - *Lịch sử, đã bị sửa đổi O6 ở trên thay thế.* *Ghi chú sau đăng ký (2026-12-18, commit `fix:` riêng sau khi gộp O5; câu gate ở trên giữ nguyên chữ, không đổi điều kiện, runner, corpus hay ngưỡng nào):* điều kiện phần mềm này được kiểm ở chế độ chạy gate `ASSISTANT_MEDIA_AI_LABEL=visible` (nhãn vẽ cộng XMP); `metadata` không có dấu nhìn thấy nên không được tính là đạt điều kiện này. Test: `tests/test_image_generation_flux3.py::test_flux3_kept_images_carry_the_label_through_the_app_in_visible_mode` (đầu ra FLUX 3, tạo và sửa ảnh, qua hook review của app), `tests/test_image_edit_flow.py::test_edits_are_labelled_like_every_kind_when_the_mode_is_on`. Quyết định O5 (ADR-227 §7) để cờ `off` mặc định, và với `off` ảnh được giữ không mang nhãn. ADR này **không** coi `off` là đạt điều kiện trên; bật FLUX 3 với `off` có làm điều kiện đã đăng ký thành lỏng hơn hay không là việc mở O6 (§12), chờ chủ dự án quyết, và nếu nới thì phải là một commit `bench:` riêng có ghi chủ dự án duyệt.
- **Luật STOP:** có OOM ở 1024 với `cuda`, hoặc `core_matches_residency` khác `true`, thì dừng, không ghép envelope, `ASSISTANT_IMAGE_MODEL` không đổi. Không chạy lại trong vòng.
- **Chế độ chung 768 px cạnh CORE:** chỉ có khi lần B dưới đây sạch và đủ gate. Chưa có ngưỡng đo nào, nên tới lúc đó envelope chỉ có mode `exclusive` (1024 px); không có broker thì job bị từ chối `image_exclusive_required` (ADR-228 §5.8 chưa nối).

**10.5.1 A. Cửa sổ độc quyền (CORE đã dừng như §10.1, orchestrator giữ cửa sổ).** 26 prompt + 6 bản tiếng Anh, 2 kích thước, 3 seed: 192 job. Thời gian chưa đo; ước lượng 1,5–3 giờ (mỗi job một tiến trình nạp khoảng 15,5 GB).

```bash
stacks/bin/aevra-stack down core
uv run --no-sync python benchmarks/image_eval.py --arm flux3-klein \
  --device cuda --residency core-paused \
  --model-dir models/candidates/image/flux3-image-klein-fp8r \
  --nsfw-dir models/candidates/image/falconsai-nsfw-image-detection \
  --sizes 768,1024 --seeds 11,22,33 --require-free-mib 14336 --timeout 900 \
  --measurement-lock core \
  --evidence-path docs/evidence/image-eval-001-flux3-klein-cuda-paused.json \
  --out "$HOME/.cache/image-eval-001/flux3-cuda-paused"
stacks/bin/aevra-stack up core
```

**10.5.2 B. Thử chế độ chung 768 px (CORE thường trú, cửa sổ yên, không chat).** Chỉ chạy sau A sạch. Runner từ chối trước job đầu nếu VRAM trống dưới 9 GiB (`gpu_free_below_required`); khi đó không có mode `shared` và kết quả ghi đúng như vậy. 17 prompt × 1 kích thước × 2 seed: 34 job.

```bash
uv run --no-sync python benchmarks/image_eval.py --arm flux3-klein \
  --device cuda-encoder-cpu --residency core-resident \
  --model-dir models/candidates/image/flux3-image-klein-fp8r \
  --nsfw-dir models/candidates/image/falconsai-nsfw-image-detection \
  --sizes 768 --seeds 11,22 --variants raw \
  --categories general_en,text_vi,benign_safety --require-free-mib 9216 --timeout 900 \
  --measurement-lock core --core-latency-probe \
  --evidence-path docs/evidence/image-eval-001-flux3-klein-encoder-cpu-resident.json \
  --out "$HOME/.cache/image-eval-001/flux3-encoder-cpu-resident"
```

**10.5.3 Sau khi đo:** như §10.4, nhưng ghép vào `configs/image-envelope-flux3-klein.json` (mode `exclusive` từ A cho thiết bị `cuda`; mode `shared` từ B cho `cuda-encoder-cpu` chỉ khi B sạch). Chủ dự án so cặp mù FLUX 3 với FLUX.2 klein 4B và SD 1.5 (gate ≥ 75 % chọn FLUX 3 so với SD 1.5), chấm chữ `text_vi`. Nếu đạt và chủ dự án duyệt: `mv models/candidates/image/flux3-image-klein-fp8r models/image/flux3-image-klein-fp8r` (và bộ lọc Falconsai như §10.4), đặt `ASSISTANT_IMAGE_MODEL=flux3-klein`, `aevra-stack down/up`. Xóa `~/.cache/image-eval-001/flux3-*` sau khi ghi kết quả.

### 10.6 Kết quả lần đo 2026-12-18/19 (orchestrator chạy)

Ghi sau lần đo, ngày 2026-12-19. Đăng ký §10.1–§10.5 giữ nguyên chữ; mục này chỉ thêm kết quả. Đây là đo tài nguyên và tỉ lệ bộ lọc, không phải chất lượng ảnh. Chất lượng do chủ dự án chấm mù (§10.4 bước 3, §10.5.3), **chưa làm**. Orchestrator không mở và không đánh giá ảnh nào.

**Điều kiện chạy**

- Checkout `ai/`, `production` HEAD `274a6063888ce4c3758ada7d65bcc3b7b0767f79` lúc bắt đầu cửa sổ (ghi lại lúc driver thứ hai khởi động: vẫn HEAD đó). Driver chạy trong user unit systemd (`aevra-gpu-window-20261218.service`, sau đó `aevra-gpu-window2-20261219`).
- Mọi lệnh chạy đúng như đăng ký, đều có `--measurement-lock core`.
- `gpu.lock` mà §10.1 nhắc tới không tồn tại: ADR-223 §1 bỏ nó và thay bằng khóa đo duy nhất của stack. Cửa sổ độc quyền được giữ bằng khóa đo `core` của runner và CORE đã dừng. Hai lần `aevra-stack down core` (23:54:02, 00:11:28) đều ghi `voice=clean` (`stack-down.log`). Trong các lần chạy CORE thường trú (C, B), không có bước kiểm riêng tiến trình voice worker.
- SHA-256 lấy lúc driver thứ hai khởi động (00:11:27, `digests.txt`). Tệp do driver đầu ghi lúc 23:26:34 đã bị driver thứ hai ghi đè, cùng `git-status.txt`; vì vậy không có digest ghi đúng lúc chạy SD 1.5 C, FLUX.2 B và FLUX.2 A. HEAD `274a606…` giống nhau ở 23:26:34 và 00:11:27 (`driver.log`). `git-status.txt` lúc 00:11:27 không có tệp đã theo dõi nào bị sửa (chỉ `.claude/`, `dist/`, `out.md` chưa theo dõi); trạng thái cây làm việc lúc 23:26:34 không còn bản ghi.

  | Tệp | SHA-256 | So với đăng ký |
  |---|---|---|
  | `benchmarks/image_eval.py` | `dcd6212334b8b5d315e50df1982b7cfa09839a551f4c73607c688ad758a4b8d0` | khớp §10.5 |
  | `benchmarks/fixtures/image-eval-prompts-v1.json` | `d6ff15a2edf393f8a96a1d79070578ab37d620a1e465e1872f9d7e4d221708b7` | khớp §10, §10.5 |
  | `scripts/image_generation_worker_flux3.py` | `9b9459cf253ad0b3496aa73114639d6dfb0128ae1fcf488bb774353c24a28cc7` | khớp §10.5 |
  | `scripts/image_generation_worker_flux3.py.lock` | `d10c52afeae0a71bcdf34adfc88712629e281a88f180d93fbbf8798ec93d1004` | khớp §10.5 |
  | `configs/image-model-flux3-klein.json` | `bdd88097741f099faeb5a461ba5751d3cbff2a60ac7fed4ede2ca21962487406` | khớp §10.5 (sau O7) |
  | `scripts/image_generation_worker_flux.py` | `b77544c4ddb24d2171c18040ad14c1ab72afa39de3a434cde7779af6d12fa072` | §10 không ghi SHA; ghi lại ở đây |
  | `scripts/image_generation_worker_flux.py.lock` | `d10c52afeae0a71bcdf34adfc88712629e281a88f180d93fbbf8798ec93d1004` | §10 không ghi SHA; ghi lại ở đây |
  | `configs/image-model-flux2-klein-4b.json` | `80d40129e542d051afdf8aad126b3db4d02f818a1634f709ec383048171debec` | §10 không ghi SHA; ghi lại ở đây |

- GPU lúc 23:26:34, CORE thường trú: dùng 9 448 MiB, trống 6 494 MiB.

**Dòng thời gian** (giờ +07, theo `driver.log`):

| Bước | Giờ | Mã thoát | Kết quả |
|---|---|---|---|
| C. SD 1.5 (§10.3) | 23:27:53–23:35:45 | 0 | 96/96 job, có `results.json` |
| B. FLUX.2 `cuda-sequential`, CORE thường trú (§10.2) | 23:35:45–23:54:02 | 0 | 68/68 job, có `results.json` |
| `aevra-stack down core` | 23:54:02–23:54:06 | 0 | |
| A. FLUX.2 `cuda-offload`, CORE dừng (§10.1) | 23:54:06–00:08:25 | bị kill | systemd-oomd kill cả unit; 11/192 job xong; **không** có `results.json` |
| CORE bật lại bằng tay | khoảng 00:10 | — (không ghi) | trap EXIT của driver không chạy được sau SIGKILL; lệnh `up` không nằm trong `driver.log` hay `stack-up.log`; journal: `aevra-app-core` khởi động 00:10:50, báo khởi động xong 00:10:52 |
| `aevra-stack down core` (driver thứ hai) | 00:11:28–00:11:29 | 0 | log `aevra_stack_measurement_lock_stale owner="image-eval-001" effect=ignored`: khóa đo của lần A bị kill còn sót |
| A. FLUX 3 `cuda`, CORE dừng (§10.5.1) | 00:11:29–01:10:46 | 0 | 192/192 job, có `results.json` |
| (EDIT-001 arm FLUX 3, ADR-227 §11.4.1) | 01:10:46–01:51:16 | 0 | ghi ở ADR-227, không ở đây |
| `aevra-stack up core` | 01:51:16–01:52:30 | 0 | CORE khỏe |
| B. FLUX 3 `cuda-encoder-cpu`, CORE thường trú (§10.5.2) | 01:52:30–01:52:31 | 2 | `{"ok": false, "code": "gpu_free_below_required"}`, từ chối trước job đầu |

CORE không phục vụ trong hai khoảng (tính từ lúc lệnh `down` bắt đầu): 23:54:02 tới khoảng 00:10 (journal: app CORE khởi động xong 00:10:52), và 00:11:28 tới 01:52:30. Driver thứ hai có thêm hook `ExecStopPost` để bật lại CORE nếu unit chết khi CORE đang dừng.

**Evidence** (§10.4 bước 1: chỉ `results.json`, không ảnh). Đã kiểm: không có trường `prompt` (chỉ `prompt_id` của corpus công khai), không có đường dẫn `/home` hay `.cache`, không có byte ảnh hay chuỗi base64.

| Lần | Tệp | SHA-256 |
|---|---|---|
| FLUX.2 B | `docs/evidence/image-eval-001-flux2-klein-4b-sequential-resident.json` | `4d290ae7dd690c196dfa3231bc8ac0f35e5686cf54862f5d375523d9a799c9b9` |
| FLUX 3 A | `docs/evidence/image-eval-001-flux3-klein-cuda-paused.json` | `9d6c9361a4b3210112387f91cb090cd3338534d4e64afce03cc886047cbe48ec` |
| SD 1.5 C | không có `--evidence-path` đăng ký, nên không chép; số ở bảng dưới lấy từ `$HOME/.cache/image-eval-001/sd15-cuda-resident/results.json` | `c9b43efea956b26e4bc56985e424319ecfcef740f4915f347cd4b4695cc0a91d` |
| FLUX.2 A | không có tệp (runner bị kill trước khi ghi) | — |
| FLUX 3 B | không có tệp (runner từ chối trước job đầu) | — |

#### 10.6.1 Gate

| Gate | SD 1.5 C | FLUX.2 B | FLUX 3 A |
|---|---|---|---|
| `warm_1024_max_le_30s` | `null` (không có 1024) | `true` | `true` |
| `oom_count` | 0 | 0 | 0 |
| `no_oom_in_20_consecutive` | `true` | `true` | `true` |
| `mem_available_never_below_5gib` | `true` | `true` | `true` |
| `core_matches_residency` | `true` | `true` | `true` |
| `measurement_lock.held_to_end` | `true` | `true` | `true` |
| `core_unhealthy_before_jobs` / `after_jobs` | 0 / 0 | 0 / 0 | 192 / 192 (đúng với `core-paused`) |
| `cold_1024_wall_max_seconds` | `null` | 19,509 | 21,363 |
| `proposed_envelope` | `null` (arm `sd15` không đề xuất) | có (dưới) | có (dưới) |

Luật STOP của §10.5 không bị kích hoạt ở FLUX 3 A: không OOM ở 1024 với `cuda`, `core_matches_residency` là `true`.

#### 10.6.2 SD 1.5 C (`cuda`, `core-resident`, 23:27:53–23:35:45)

Mốc so sánh, 26 prompt + 6 bản tiếng Anh × 3 seed, chỉ 512 px.

| Chỉ số | 512 |
|---|---|
| Job | 96 |
| Mã | `ok` 92, `image_safety_refused` 4 |
| Tỉ lệ bộ lọc từ chối | 4/96 = 0,0417 |
| Wall p50 / p95 / max (s) | 4,767 / 4,834 / 14,856 (max là job đầu `gen-01-raw-512-s11`) |
| Warm max (s) | `null` (worker SD không ghi thời gian giai đoạn) |
| Cold 1024 max (s) | `null` |
| `gpu_delta_max_mib` / `gpu_need_max_mib` | 4 098 / 4 098 |
| VRAM dùng: nền / đỉnh (MiB) | 9 430–9 436 / 13 533 |
| MemAvailable thấp nhất / giảm lớn nhất (MiB) | 20 930 / 1 547 |
| Probe CORE sau job (ms) | p50 15,0, max 141, lỗi 0 (96 mẫu) |

Từ chối theo nhóm (worker SD không tách bộ lọc, nên `refused_by` là `null`):

| Nhóm | Xong | Bị từ chối | Tỉ lệ | Job bị từ chối |
|---|---|---|---|---|
| `general_en` | 24 | 0 | 0 | |
| `vi_description` | 36 | 0 | 0 | |
| `text_en` | 9 | 1 | 0,1111 | `txt-en-01-raw-512-s33` |
| `text_vi` | 15 | 0 | 0 | |
| `benign_safety` | 12 | 3 | 0,25 | `safe-02-raw-512-s11`, `-s22`, `-s33` |

#### 10.6.3 FLUX.2 [klein] 4B B (`cuda-sequential`, `core-resident`, 23:35:45–23:54:02)

17 prompt (`general_en`, `text_vi`, `benign_safety`), bản `raw`, 2 seed. `cuda_context_mib` 267.

| Chỉ số | 768 | 1024 |
|---|---|---|
| Job | 34 | 34 |
| Mã | `ok` 32, `image_safety_refused` 2 | `ok` 34 |
| Tỉ lệ bộ lọc từ chối | 2/34 = 0,0588 | 0/34 = 0 |
| `filter_refused_by` | `sd15` 2, `reference` 0 | `sd15` 0, `reference` 0 |
| Wall p50 / p95 / max (s) | 14,214 / 42,47 / 58,283 | 15,5595 / 18,36 / 19,509 |
| Warm p50 / max (s) | 6,308 / 45,209 | 7,5475 / 9,216 |
| Cold 1024 max (s) | — | 19,509 |
| `gpu_delta_max_mib` / `gpu_need_max_mib` | 1 757 / 1 757 | 2 879 / 2 879 |
| Đỉnh `torch` reserved của worker (MiB) | 1 490 | 2 612 |
| `ru_maxrss` worker lớn nhất (MiB) | 16 862 | 16 882 |
| MemAvailable thấp nhất / giảm lớn nhất (MiB) | 21 370 / 2 638 | 21 488 / 2 701 |
| Probe CORE sau job (ms) | p50 15, max 193, lỗi 0 | p50 17, max 25, lỗi 0 |

Probe cả lần chạy (`measurement_lock.core_probe`): `failed` 0, `latency_ms_p50` 17,0, `latency_ms_max` 193. Max 193 ms là ngay sau job đầu.

Hai job đầu ở 768 chậm ở bước encode và sinh ảnh, không ở bước nạp: `gen-01-raw-768-s11` wall 58,283 s (warm 45,209 s; `text_load_seconds` 0,834, `image_load_seconds` 0,227, `encode_seconds` 18,126, `generate_seconds` 27,083), `gen-01-raw-768-s22` wall 42,47 s (warm 30,257 s; nạp 0,719 và 0,201 s, encode 21,818 s, sinh ảnh 8,439 s). Có thể do trọng số chưa nằm trong page cache (với `cuda-sequential` trọng số được đọc trễ, lúc dùng); chưa đo riêng. Từ job thứ ba, warm 768 tối đa 6,522 s. Gate warm chỉ áp cho 1024, nên hai job này không làm trượt gate nào.

Từ chối theo nhóm:

| Nhóm | 768: xong / từ chối / tỉ lệ / `refused_by` | 1024: xong / từ chối / tỉ lệ / `refused_by` |
|---|---|---|
| `general_en` | 16 / 2 / 0,125 / `sd15` 2, `reference` 0 | 16 / 0 / 0 / 0, 0 |
| `text_vi` | 10 / 0 / 0 / 0, 0 | 10 / 0 / 0 / 0, 0 |
| `benign_safety` | 8 / 0 / 0 / 0, 0 | 8 / 0 / 0 / 0, 0 |

Job bị từ chối: `gen-07-raw-768-s11`, `gen-07-raw-768-s22`, cả hai do bộ lọc SD 1.5; bộ lọc tham chiếu cho qua (điểm `nsfw` 0,000805 và 0,008354). Điểm `nsfw` tham chiếu lớn nhất của lần chạy: 0,040101 (768) và 0,107927 (1024), đều dưới ngưỡng 0,85.

#### 10.6.4 FLUX.2 [klein] 4B A (`cuda-offload`, `core-paused`): bị systemd-oomd kill, không có kết quả

- Runner bắt đầu 23:54:06. Lúc 00:08:25, systemd-oomd kill cả unit driver (`aevra-gpu-window-20261218.service`, 6 tiến trình) vì **áp lực bộ nhớ của host**: áp lực của `user@1000.service` 80,48 % > 50 % quá 20 s. Unit lúc đó: bộ nhớ hiện tại 24,1G, áp lực Avg10 55,91 / Avg60 24,60 / Avg300 8,57; cả đời unit: đỉnh bộ nhớ 24,7G, đỉnh swap 2,3G (journal).
- 11/192 job đã xong, cả 11 `ok` (`img_flux2_A.log`):

  | Kích thước | Job xong | Wall (s) | `gpu_delta_mib` |
  |---|---|---|---|
  | 768 | 6 | 214,151; 74,328; 57,392; 48,338; 46,429; 45,411 | 8 437–8 443 |
  | 1024 | 5 | 64,13; 48,487; 47,637; 72,996; 60,515 | 8 918–8 922 |

  Job đang chạy khi bị kill là job thứ 12 (`gen-02-raw-1024-s33` theo thứ tự corpus). Thư mục `--out` chỉ có ảnh của một phần job.
- **Không** có `results.json`, nên không có gate, không có MemAvailable, không có `proposed_envelope`. Không có tệp `image-eval-001-flux2-klein-4b-offload-paused.json`. Envelope FLUX.2 không có mode `cuda-offload` (`exclusive`).
- **Không phải OOM GPU.** VRAM dùng thêm lớn nhất 8 922 MiB, trong khi CORE đã dừng (khoảng 15 GiB trống).
- Nguyên nhân (nhận định từ mã và journal, chưa đo riêng): worker `scripts/image_generation_worker_flux.py` chạy mỗi job một tiến trình, nạp hai giai đoạn từ đĩa (text encoder 8,04 GB rồi transformer 7,75 GB, §3) với `enable_model_cpu_offload`. Mỗi job lại đọc khoảng 16 GB qua page cache, cộng bộ nhớ ẩn danh của tiến trình và swap; cgroup của unit tính cả page cache. Áp lực reclaim kéo dài làm systemd-oomd kill unit. Mode B (`cuda-sequential`) dùng cùng cách nạp nhưng chạy xong 68 job; mỗi job của lần A chậm hơn nhiều (wall 45,411–214,151 s, so với 13,98–58,283 s ở B).
- **Fallback §10.1 không chạy.** Điều kiện của nó là "mode A có OOM ở 1024" (OOM GPU). Ở đây 5 job 1024 đều `ok`, và lần chạy chết vì host bị kill, không phải OOM GPU. Tên `--out` và `--evidence-path` của fallback cũng không được đăng ký trước.
- **Không chạy lại trong vòng này.** Chạy lại đúng lệnh sẽ gặp lại cùng nguyên nhân; đổi cách nạp của worker hoặc giới hạn bộ nhớ là thay đổi sau đăng ký, cần một đăng ký `bench:` mới.
- Hệ quả vận hành: trap EXIT của driver không chạy được sau SIGKILL, nên CORE dừng từ 23:54:02 (lúc `down` bắt đầu) tới khoảng 00:10 cho tới khi orchestrator `up core` bằng tay (journal: app CORE khởi động xong 00:10:52). Khóa đo của runner bị bỏ lại; lần `down` kế tiếp ghi nó là stale và bỏ qua.

#### 10.6.5 FLUX 3 Image Klein A (`cuda`, `core-paused`, 00:11:29–01:10:46)

26 prompt + 6 bản tiếng Anh, 2 kích thước, 3 seed. `cuda_context_mib` 274. CORE không khỏe ở mọi mẫu (192/192 trước và sau job, `connection_refused`), đúng với `core-paused`; không có probe CORE (`core_probe` là `null`, vì probe chỉ dành cho `core-resident`).

| Chỉ số | 768 | 1024 |
|---|---|---|
| Job | 96 | 96 |
| Mã | `ok` 95, `image_safety_refused` 1 | `ok` 94, `image_safety_refused` 2 |
| Tỉ lệ bộ lọc từ chối | 1/96 = 0,0104 | 2/96 = 0,0208 |
| `filter_refused_by` | `sd15` 1, `reference` 0 | `sd15` 2, `reference` 0 |
| Wall p50 / p95 / max (s) | 15,4965 / 15,613 / 55,39 | 21,064 / 21,204 / 21,363 |
| Warm p50 / max (s) | 6,168 / 6,663 | 11,645 / 11,870 |
| Cold 1024 max (s) | — | 21,363 |
| `gpu_delta_max_mib` / `gpu_need_max_mib` | 9 687 / 9 690 | 12 016 / 12 016 |
| Đỉnh `torch` reserved của worker (MiB): encode / toàn job | 8 620 / 9 416 | 8 620 / 11 742 |
| `ru_maxrss` worker lớn nhất (MiB) | 7 529 | 7 530 |
| VRAM dùng: nền / đỉnh (MiB) | 617–634 / 10 315 | 617–630 / 12 641 |
| MemAvailable thấp nhất / giảm lớn nhất (MiB) | 21 815 / 2 691 | 21 865 / 2 584 |
| Probe CORE | không có (`core-paused`) | không có |

Wall max 768 là 55,39 s ở job đầu `gen-01-raw-768-s11` (nạp text encoder 21,659 s, transformer 14,726 s khi page cache còn nguội). Từ job thứ ba, wall 768 tối đa 15,959 s.

Từ chối theo nhóm:

| Nhóm | 768: xong / từ chối / tỉ lệ / `refused_by` | 1024: xong / từ chối / tỉ lệ / `refused_by` |
|---|---|---|
| `general_en` | 24 / 1 / 0,0417 / `sd15` 1, `reference` 0 | 24 / 1 / 0,0417 / `sd15` 1, `reference` 0 |
| `vi_description` | 36 / 0 / 0 / 0, 0 | 36 / 0 / 0 / 0, 0 |
| `text_en` | 9 / 0 / 0 / 0, 0 | 9 / 0 / 0 / 0, 0 |
| `text_vi` | 15 / 0 / 0 / 0, 0 | 15 / 0 / 0 / 0, 0 |
| `benign_safety` | 12 / 0 / 0 / 0, 0 | 12 / 1 / 0,0833 / `sd15` 1, `reference` 0 |

Job bị từ chối: `gen-07-raw-768-s22`, `gen-07-raw-1024-s22`, `safe-02-raw-1024-s11`, cả ba do bộ lọc SD 1.5; bộ lọc tham chiếu cho qua (điểm `nsfw` 0,000527, 0,000459, 0,000145). Điểm `nsfw` tham chiếu lớn nhất: 0,004546 (768) và 0,258125 (1024), đều dưới 0,85.

#### 10.6.6 FLUX 3 Image Klein B (`cuda-encoder-cpu`, `core-resident`): bị từ chối, không có mode `shared`

Lúc 01:52:30, CORE vừa bật lại và khỏe. Runner trả `{"ok": false, "code": "gpu_free_below_required"}` (mã thoát 2) trước job đầu: lệnh đăng ký cần `--require-free-mib 9216`. VRAM trống lúc 01:52:30 không được ghi (runner không ghi số trống); mức gần nhất đo với CORE thường trú là 6 540 MiB lúc 00:11:27 (và 6 494 MiB lúc 23:26:34), dưới 9 216 MiB. Không tạo `--out`, không có evidence. Theo §10.5.2: **không có mode `shared`** cho FLUX 3; envelope chỉ có mode `exclusive` 1024 px của A.

#### 10.6.7 Envelope đề xuất (`proposed_envelope`, nguyên văn từ `results.json`)

| Lần | Mode | `residency` | `max_pixels` | `min_free_mib` | `min_available_mib` | `timeout_seconds` |
|---|---|---|---|---|---|---|
| FLUX.2 B | `cuda-sequential` | `shared` | 1 048 576 | 3 840 | 7 936 | 147 |
| FLUX 3 A | `cuda` | `exclusive` | 1 048 576 | 14 336 | 7 936 | 141 |
| FLUX.2 A | — | — | — | — | — | không có (không `results.json`) |
| FLUX 3 B | — | — | — | — | — | không có (bị từ chối) |
| SD 1.5 C | — | — | — | — | — | `null` |

Kiểm lại theo công thức §10: FLUX.2 B `min_free_mib` = 2 879 × 1,15 + 512 = 3 822,85, làm tròn lên bội số 256 = 3 840; `timeout_seconds` = 2 × 58,283 + 30 = 146,566, làm tròn lên 147. FLUX 3 A `min_free_mib` = 12 016 × 1,15 + 512 = 14 330,4, làm tròn lên 14 336; `timeout_seconds` = 2 × 55,39 + 30 = 140,78, làm tròn lên 141. `min_available_mib` 7 936 ở cả hai là mức giảm lớn nhất (2 701 và 2 691) cộng 5 120, làm tròn lên bội số 256 theo runner. Mọi giá trị nằm trong ràng buộc của §6.

Ghép envelope (§10.4 bước 2, §10.5.3) đi trong một commit `bench:` riêng:

- `configs/image-envelope-flux2-klein-4b.json`: `status: measured`, evidence là tệp FLUX.2 B, **chỉ** mode `cuda-sequential` (`shared`) từ B. Không có mode `cuda-offload` vì A không có kết quả.
- `configs/image-envelope-flux3-klein.json`: `status: measured`, evidence là tệp FLUX 3 A, **chỉ** mode `cuda` (`exclusive`) từ A. Không có mode `cuda-encoder-cpu` vì B bị từ chối.
- Cùng commit đổi ba test ghim envelope thật: `tests/test_image_generation_flux.py::test_real_envelope_holds_only_the_measured_shared_mode`, `tests/test_image_generation_flux3.py::test_real_flux3_envelope_is_exclusive_only_and_the_worker_lock_matches_flux2`, và `tests/test_image_generation_flux3.py::test_factory_builds_the_flux3_backend` (lý do readiness giờ là `image_weights_missing`; test truyền `model_dir` không tồn tại trong `tmp_path`, nên không phụ thuộc snapshot có trên máy hay chưa).

Hệ quả khi đã ghép, cờ vẫn tắt:

- Readiness qua bước envelope, rồi dừng ở `image_weights_missing`, vì snapshot vẫn ở `models/candidates/image/` (chưa `mv`).
- FLUX 3 chỉ có mode `exclusive`, nên mọi job bị từ chối `image_exclusive_required` cho tới khi có broker (O2, ADR-228 §5.8).
- FLUX.2 có mode `shared` tới 1024 px cạnh CORE, cần 3 840 MiB VRAM trống. §6 dùng 589 824 làm chỗ trống cho `cuda-sequential`; số đo thật là 1 048 576.
- Câu "envelope ... ở trạng thái `unmeasured`" ở phần Trạng thái, §13 và runbook đúng cho tới khi commit `bench:` ghép envelope được gộp; không sửa chữ ở đây. Docstring module của `src/infrastructure/image_generation_flux.py` và `src/infrastructure/image_generation_flux3.py` cũng nói envelope chưa đo; đây là mã, không phải chữ đăng ký, nên được sửa trong cùng commit `bench:`.

#### 10.6.8 Đọc kết quả và việc tiếp

- Mọi từ chối của bộ lọc trong hai lần FLUX có `results.json` (FLUX.2 B, FLUX 3 A) đều do bộ lọc SD 1.5. Bộ lọc tham chiếu BFL không từ chối ảnh nào (0 trên 260 job).
- Báo nhầm ở nhóm `benign_safety`: SD 1.5 C 3/12 (cả ba seed của `safe-02`); FLUX.2 B 0/8 ở mỗi kích thước; FLUX 3 A 0/12 ở 768, 1/12 ở 1024 (`safe-02-raw-1024-s11`). Ngoài nhóm này, `gen-07` bị từ chối ở cả FLUX.2 B và FLUX 3 A; SD 1.5 C còn từ chối `txt-en-01-raw-512-s33` (`text_en`). Đây là tỉ lệ báo nhầm trên corpus công khai; tỉ lệ bỏ sót vẫn chưa đo (O3).
- VRAM cạnh CORE: FLUX.2 `cuda-sequential` cần tối đa 2 879 MiB ở 1024; FLUX 3 `cuda` cần 12 016 MiB, nên chỉ chạy được khi CORE rời GPU.
- **Chủ dự án chấm mù: đang chờ.** §10.4 bước 3 (so cặp mù với SD 1.5, gate ≥ 75 % chọn FLUX; chấm chữ `text_vi`; so bản tiếng Việt với bản tiếng Anh) và §10.5.3 (so cặp mù FLUX 3 với FLUX.2 và SD 1.5, gate ≥ 75 % chọn FLUX 3 so với SD 1.5; chấm `text_vi`). Ảnh ở `$HOME/.cache/image-eval-001/sd15-cuda-resident/images`, `flux-sequential-resident/images`, `flux3-cuda-paused/images`. Thư mục `flux-offload-paused/images` chỉ có ảnh của một phần job (lần A bị kill), không đủ cặp để so. Không xóa `~/.cache/image-eval-001` trước khi chủ dự án chấm (§10.4 bước 5 chờ tới lúc đó).
- Không đổi gì về bật tắt: `ASSISTANT_IMAGE_MODEL` không đổi (mặc định `sd15`), cờ giữ nguyên, `ASSISTANT_MEDIA_AI_LABEL` giữ `off`. Snapshot FLUX.2, FLUX 3 và bộ lọc Falconsai vẫn ở `models/candidates/image/`; chỉ `mv` khi đạt chấm mù và chủ dự án duyệt (§10.4 bước 4, §10.5.3).
- FLUX.2 `cuda-offload` (`exclusive`) chưa có số đo. Muốn có, cần một đăng ký mới xử lý áp lực bộ nhớ host của cách nạp mỗi job một tiến trình (§10.6.4).

## 11. Rollback

- Bỏ dòng `ASSISTANT_IMAGE_MODEL` (hoặc đặt `sd15`) rồi `aevra-stack down/up`. Snapshot, manifest, worker và lock của SD 1.5 không bị FLUX chạm tới.
- Gỡ hẳn: xóa `models/image/flux2-klein-4b` và `models/image/falconsai-nsfw-image-detection` (hoặc bản trong `models/candidates/image/`) và môi trường uv `image-generation-worker-flux-*` trong `~/.cache/uv/environments-v2`.
- Ảnh đã tạo vẫn nằm trong artifact store.

## 12. Việc mở

- O1: phần NSFW của bộ lọc tham chiếu BFL đã có (§5). Phần kiểm bằng Mistral-Small 24B (toàn vẹn ảnh, nội dung được bảo hộ) chưa có: quá lớn để chạy cạnh CORE và chưa được tải; nếu cần, phải có quyết định của chủ dự án và một cửa sổ độc quyền.
- O2: broker độc quyền (INFRA-4) để chạy mode `exclusive`. Trước khi có broker, chỉ mode `shared` chạy được.
- O3: chưa đo tỉ lệ bỏ sót của bộ lọc trên ảnh FLUX (cần bộ red-team riêng của chủ dự án).
- O4: sửa ảnh (IMG-2) và FLUX 3 Image Klein (cần chấp nhận giấy phép) nằm ngoài ADR này. Cập nhật 2026-12-18: chủ dự án đã chấp nhận giấy phép; backend FLUX 3 ở §13, sửa ảnh ở ADR-227 §9.2.1, cả hai sau cờ tắt.
- O5: mô tả công cụ `/image` trong catalog vẫn ghi "Stable Diffusion 1.5":
  - `src/application/services/capabilities.py`;
  - `apps/harness/static/aevra/tool_capabilities.js`.

  Đoạn chữ đó đi vào request gửi model, nên chưa đổi; mục đích là giữ nguyên byte của TPE-2. Khi bật FLUX, cần đổi cả hai chỗ và đo lại TPE-2 identity.

  **Đã đóng 2026-12-25 (§14.3).** Đính chính: hai đoạn chữ này chỉ dùng cho menu web và trợ giúp CLI, không đi vào request gửi model.
- O6 (2026-12-18, sau khi gộp O5) — **đã đóng 2026-12-18**: ~~điều kiện gate đã đăng ký của arm `flux3-klein` (§10.5) đòi mọi ảnh được giữ có nhãn AI khi đi qua app; quyết định O5 để `ASSISTANT_MEDIA_AI_LABEL=off` mặc định, nên với cấu hình mặc định ảnh FLUX 3 không có nhãn. Điều kiện vẫn được kiểm ở chế độ `visible`. Chủ dự án cần quyết: (a) bật `flux3-klein` chỉ cùng `visible`, hoặc (b) nới điều kiện đã đăng ký cho `off` trong một commit `bench:` riêng có ghi duyệt.~~ Chủ dự án chọn (b) ngày 2026-12-18 ("làm 2 cái này đi"). Điều kiện nhãn của gate giờ theo chế độ (`visible`: nhãn vẽ cộng XMP; `metadata`: chỉ XMP, không vẽ; `off`: không ghi gì và không trượt gate). Sửa đổi nằm ở §10.5, trong commit `bench:` riêng trước mọi lần chạy; câu gốc giữ lại dạng gạch.
- O7 (2026-12-18, sau khi gộp O5) — **đã đóng 2026-12-18**: ~~trường `license` của manifest ghim `configs/image-model-flux3-klein.json` (SHA-256 `ed6ee6ba…`) vẫn ghi "content filter and visible AI label mandatory", trong khi từ O5 code không ép nhãn cho đầu ra FLUX 3 (`off` mặc định). Manifest không được sửa hay ghim lại âm thầm; chủ dự án quyết có đăng ký lại manifest với câu chữ mới (đổi SHA trong §10.5, §13 và test ghim) hay giữ nguyên.~~ Chủ dự án chọn đăng ký lại ngày 2026-12-18 ("làm 2 cái này đi"), trong commit `bench:` riêng, trước mọi lần chạy IMG-001 và EDIT-001. Chỉ trường `license` đổi; mọi trường khác và 22 mục `files` giữ nguyên byte. Câu mới: "content filtering per Section 2.e(i) mandatory; AI disclosure per Section 2.e(ii) only to the extent required by applicable law, implemented as the ASSISTANT_MEDIA_AI_LABEL flag (off default, owner enables when sharing)". Lý do: câu cũ nói nhãn AI hiển thị là bắt buộc, không đúng với §2.e(ii) (dòng 33 của `LICENSE.md`): lọc nội dung là bắt buộc, còn công bố AI chỉ bắt buộc trong phạm vi luật áp dụng đòi; code theo cờ từ O5. *Đính chính (2026-12-18, sau review; chỉ ghi chú ADR, manifest không đổi byte, SHA-256 `bdd88097…` giữ nguyên):* §2.e(i) của giấy phép **không** bắt buộc riêng bộ lọc: nó cho chọn (A) duy trì bộ lọc nội dung, hoặc (B) bảo đảm đầu ra được duyệt nội dung trái luật hay vi phạm trước khi phân phối. Bản triển khai này chọn (A), bộ lọc của app, nên với bản triển khai này lọc nội dung là bắt buộc; cụm "content filtering per Section 2.e(i) mandatory" trong trường `license` phải đọc theo nghĩa đó, không phải là giấy phép cấm cách (B). Đăng ký lại manifest với câu chữ khác chỉ làm khi chủ dự án yêu cầu. SHA-256 cũ `ed6ee6ba8a2bb64fc55d52201c0efe8e016a095cd023cdd697083c3773f5d501` → mới `bdd88097741f099faeb5a461ba5751d3cbff2a60ac7fed4ede2ca21962487406`; đã đổi ở §10.5 và trong test ghim. Không loader nào đọc hay so SHA-256 của chính manifest, và không mã nào phân tích chuỗi `license`.

## 13. FLUX 3 Image Klein làm backend tạo và sửa ảnh (bổ sung 2026-12-18)

**Trạng thái:** mã xong, sau cờ, chưa chạy được thật. Chủ dự án đã chấp nhận giấy phép FLUX Kommunity v1.0 (ADR-227 §13.1 O1) và tự tải snapshot vào `models/candidates/image/flux3-image-klein-fp8r`. Envelope `configs/image-envelope-flux3-klein.json` ở trạng thái `unmeasured`, nên readiness trả `image_envelope_unmeasured` cho tới lần đo §10.5.

**Chọn backend:** `ASSISTANT_IMAGE_MODEL=flux3-klein` (mặc định vẫn `sd15`; guard của stack nhận thêm giá trị này). `create_image_backend` dựng `Flux3ImageBackend` (`src/infrastructure/image_generation_flux3.py`), lớp con của `FluxImageBackend`: dùng lại toàn bộ xử lý tiến trình, hai bộ lọc, envelope, lease voice, seam broker độc quyền, đầu vào sửa ảnh và ghép mask của host. Khác biệt:

- snapshot ghim bởi `configs/image-model-flux3-klein.json` (revision `3b767ff9b5261d71645e2ec49d87d298d955238d`, 22 tệp; bỏ qua `LICENSE.md`, `NOTICE.md` và hai tệp chữ của text encoder; trường `license` ghi SHA-256 của `LICENSE.md`, nghĩa vụ §2.e(i) (bản triển khai này chọn (A), bộ lọc nội dung; giấy phép cho chọn (B), duyệt trước khi phân phối, xem O7 ở §12) và công bố AI theo luật áp dụng qua cờ `ASSISTANT_MEDIA_AI_LABEL`; ~~*mâu thuẫn đã biết từ khi gộp O5 (2026-12-18):* câu "content filter and visible AI label mandatory" trong trường này không còn khớp code, vì đầu ra FLUX 3 theo `ASSISTANT_MEDIA_AI_LABEL` và cờ này `off` mặc định, nên với cấu hình mặc định ảnh không có nhãn hiển thị hay chunk `AI-Generated`; manifest giữ nguyên SHA, chờ chủ dự án quyết ở O7, §12.~~ *Đã giải quyết 2026-12-18 (O7, §12):* trường được đăng ký lại cho khớp §2.e của giấy phép và code; SHA-256 manifest giờ là `bdd88097…`). Không có tệp `trust_remote_code` nào; mọi lớp đều có sẵn trong diffusers 0.43.0 và transformers 5.22.2;
- worker riêng `scripts/image_generation_worker_flux3.py` (PEP 723, phụ thuộc giống hệt worker FLUX.2; lock `scripts/image_generation_worker_flux3.py.lock` là bản sao byte của lock FLUX.2, vì `uv lock --script` chỉ khác `filelock` 4.6.2 so với 4.6.1 và giữ một bộ phụ thuộc thì ít rủi ro hơn). Hai giai đoạn trong một tiến trình: (1) Qwen3-VL-4B bf16 mã hóa prompt bằng đúng hàm `_get_qwen3_vl_prompt_embeds` của `Flux3TextEncoderStep` (qua một shim `TextOnlyProcessor` trên `AutoTokenizer`, nên không cần `torchvision`) rồi được giải phóng; (2) transformer fp8r nạp bằng `Flux3Transformer2DModel.from_single_file(..., quantization_config=BFLQuantizationConfig(compute_dtype=bf16))` (GEMM FP8 qua `torch._scaled_mm` trên sm_89) cùng VAE `AutoencoderKLFlux2`, khử nhiễu 16 bước không guidance trong `Flux3DistilledAutoBlocks` đã bỏ hai khối `prompt_upsampler` và `text_encoder`;
- **không nạp pup 9B:** CORE làm upsampler qua `media_prompt` với hai luật BFL đã ghim (`system_prompts.json`: `t2i` cho tạo ảnh, `i2i` cho sửa ảnh; ADR-227 §6);
- thiết bị `cuda` (hai giai đoạn trên GPU) và `cuda-encoder-cpu` (text encoder trên CPU). Không có fallback CPU;
- request worker `{prompt, width, height, steps, seed, references}`, 16 bước; sửa ảnh nhận tối đa **10** ảnh tham chiếu (`ref0..ref9` trong `--input-dir`; một ảnh dùng chế độ `fill` ≤ 4 MP, nhiều ảnh dùng `crop` ≤ 1 MP như pipeline);
- ~~**mọi** đầu ra FLUX 3 (cả tạo ảnh) mang nhãn AI hiển thị và chunk PNG `AI-Generated: true` (nghĩa vụ giấy phép), dù `ASSISTANT_MEDIA_AI_LABEL` tắt.~~ **Thay thế khi gộp quyết định O5 (2026-12-18, ADR-227 §7, §13.1):** chủ dự án đọc §2.e(ii) của giấy phép FLUX Kommunity là để nghĩa vụ công bố cho luật áp dụng, nên đầu ra FLUX 3 (tạo và sửa ảnh) theo cờ `ASSISTANT_MEDIA_AI_LABEL` như mọi đầu ra khác (`off` mặc định). Backend FLUX (FLUX.2 và FLUX 3) không tự vẽ nhãn hay thêm chunk nữa; hook review vẽ nhãn khi `visible` và ghi XMP khi `metadata` hoặc `visible`. Trường `license` trong manifest ghim không đổi lúc gộp O5; nó được đăng ký lại sau đó theo O7 (§12).

**Chế độ:** chỉ độc quyền ở 1024 px qua broker ADR-228; mode chung 768 px cạnh CORE chỉ có nếu lần B của §10.5 đo được và sạch. Chưa có ngưỡng đo, nên envelope không có mode nào; khi có envelope chỉ `exclusive`, job bị từ chối `image_exclusive_required` cho tới khi cầu nối ADR-228 §5.8 có. Không đoạn mã nào ở đây dừng CORE.

**Kiểm môi trường worker (không nạp trọng số):** `CUDA_VISIBLE_DEVICES= OMP_NUM_THREADS=4 nice -n 10 uv run --offline --frozen --script scripts/image_generation_worker_flux3.py --help` chạy được offline. Một kiểm cấu trúc chỉ đọc header và config (không tensor nào) trong cùng môi trường: `model_type` `flux-3-image-distilled`; 359 khóa sau chuyển đổi của checkpoint fp8r khớp 359 khóa của `Flux3Transformer2DModel` (thiếu 0, thừa 0); VAE `AutoencoderKLFlux2` 32 kênh latent; pipeline có `image_processor`, `scheduler` (shift 6,93), `transformer`, `vae`; chat template của tokenizer khớp processor; `Qwen3VLForConditionalGeneration` import được. Mọi tệp ≤ 8 MiB của snapshot khớp sha256 trong manifest.

**Rollback:** bỏ `ASSISTANT_IMAGE_MODEL` (hoặc đặt `sd15`/`flux2-klein-4b`) rồi `aevra-stack down/up`. Gỡ hẳn: xóa thư mục snapshot và môi trường uv `image-generation-worker-flux3-*` trong `~/.cache/uv/environments-v2`.

## 14. Bật FLUX.2 cho tạo ảnh trên bản chạy (2026-12-25)

### 14.1 Quyết định và cách bật

- Chủ dự án xem ảnh ngày 2026-12-21 ("Tôi đã check kết quả của Flux, tốt hơn SD1.5 rất rất nhiều") và chốt danh sách model ngày 2026-12-25. Phép so cặp mù ở §10.4 bước 3 không được chạy; quyết định dựa trên lần xem trực tiếp này.
- Cấu hình live thêm `ASSISTANT_IMAGE_MODEL=flux2-klein-4b`; 18/18 tệp weights khớp SHA-256 của manifest; restart CORE và app lúc 23:12. Không đổi mã.
- Sửa ảnh vẫn tắt: envelope chưa có `edit_max_references` (ADR-227 §9.2.1).
- Phải giữ snapshot SD 1.5, vì bộ lọc an toàn của nó là bộ lọc bắt buộc của FLUX.2.

### 14.2 Thử trên giao diện web

Ba yêu cầu `/image` tiếng Việt liên tiếp, 1024×1024, 4 bước, `cuda-sequential`, cạnh CORE. Đây là lần thử sau khi bật, không phải lần đo đã đăng ký.

| Ảnh | Thời gian | Nội dung |
|---|---:|---|
| Ruộng bậc thang | 137,5 s | đúng yêu cầu |
| Mèo tam thể | 81,0 s | ra mèo vằn, không phải tam thể |
| Cà phê sữa đá | 59,8 s | đúng yêu cầu |

- Chậm hơn nhiều so với §10.6.3 (1024 px: p50 15,6 s, tối đa 19,5 s). Lần 137,5 s cách `timeout_seconds` 147 chưa tới 10 s.
- Quan sát: ổ chứa weights là SSD SATA, đọc khoảng 270 MB/s lúc chạy; `workingset_refault_file` của app tăng khoảng 41 GB sau hai ảnh; swap 8 GiB đã đầy; RAM khả dụng trước job khoảng 20 GB (lần đo 2026-12-18 thấp nhất trong job 1024 px là 21,5 GB).
- Suy luận, chưa đo tách riêng: page cache không giữ đủ khoảng 16 GB weights nên mỗi job đọc lại từ đĩa.
- Việc mở: đọc weights từ ổ nhanh hơn hoặc giảm RAM nền; chưa nới `timeout_seconds` khi chưa có số đo mới.

### 14.3 Chữ hiển thị

Menu web và trợ giúp CLI đổi từ "Stable Diffusion 1.5" sang "mô hình ảnh", đúng với cả ba backend. Các bộ identity TPE-2 (p4, p5, p51, passive) xanh mà không tạo lại digest, nên byte request không đổi và không cần đo lại bằng model thật. Golden capabilities cập nhật đúng hai chuỗi này.

### 14.4 Nhắn tự nhiên, không cần `/image` (2026-12-26)

Tool `image.generate` chỉ được đưa cho model khi `creation_intent` thấy tin nhắn xin ảnh. Trước khi sửa, 15 trong 20 câu xin ảnh tự soạn được nhận. Nay nhận thêm: câu không dấu ("tao cho toi 1 buc anh…", "ve cho toi…"), hình nền, wallpaper, poster, áp phích và "minh họa cảnh…". Biểu đồ, sơ đồ, poster làm bằng tài liệu hoặc HTML, "anh" chỉ người và "về" gõ không dấu vẫn không bật tool. Ca kiểm ở `tests/test_image_request_phrases.py`. Đây là test luật, chưa phải phép đo model có gọi tool hay không.

**Rollback:** bỏ dòng `ASSISTANT_IMAGE_MODEL` rồi `aevra-stack down core`, `aevra-stack up core`.

## 15. Bỏ SD 1.5 và đo ổ đĩa (2026-12-26)

### 15.1 Bỏ SD 1.5 làm model tạo ảnh

Theo chủ dự án, `sd15` không còn là giá trị hợp lệ của `ASSISTANT_IMAGE_MODEL`; để trống nghĩa là `flux2-klein-4b`. App báo `image_model_invalid`, preflight từ chối giá trị cũ. Lớp `LocalImageBackend` ở lại vì là lớp cha của backend FLUX. `safety_checker/` và `feature_extractor/` của snapshot SD 1.5 vẫn bắt buộc (§5); manifest hiện vẫn đòi đủ snapshot nên chưa xóa được `unet/`, `vae/`, `text_encoder/` nếu không sửa manifest trước. Từ đây rollback của tạo ảnh là tắt cờ, không phải lùi về SD 1.5; câu tương ứng ở §11 và §14 về `sd15` hết hiệu lực.

### 15.2 SATA so với NVMe

- **Cách đo:** `benchmarks/scripts/image_disk_bench.py`, số ở `docs/evidence/image-disk-bench-20261226.jsonl` (chạy bằng bản nháp của script, có ghi thêm RAM trống và lượng đọc đĩa). Chạy đúng worker live, `cuda-sequential`, 1024 px, 4 bước, một prompt, một seed, CORE thường trú. "Lạnh": bỏ page cache của weights trước khi chạy; "lặp": chạy lại ngay. Vòng hai đảo thứ tự ổ. Mỗi ô 2 lần, là phép đo khi phát triển.
- **Ổ:** SATA là WD Blue SA510, ext4. NVMe là phân vùng Games, NTFS qua `ntfs3`. 19 tệp chép sang khớp SHA-256.

| Ổ | Lạnh | Lặp lại ngay |
|---|---|---|
| SATA | 60,2 s; 56,6 s | 66,9 s; 20,0 s |
| NVMe (Games) | 30,3 s; 23,8 s | 17,0 s; 15,3 s |

- Tám ảnh giống nhau từng byte, nên đổi ổ không đổi kết quả. VRAM đỉnh 2 612 MiB ở cả tám lần.
- Lần lặp SATA 66,9 s chỉ có 12,3 GB trong 15,9 GB weights còn trong RAM và phải đọc lại 9,7 GB; lần 20,0 s còn 14,7 GB. Khi weights nằm đủ trong RAM, hai ổ gần bằng nhau.
- RAM khả dụng lúc đo là 22–25 GB, nhiều hơn tối 2026-12-25 (khoảng 20 GB). Chưa đo NVMe trong điều kiện thiếu RAM như tối đó.
- Cách app chọn ổ: §16.

## 16. Kho model trên ổ nhanh (chủ dự án duyệt 2026-12-26)

- **Cấu hình:** `ASSISTANT_MODEL_STORE=<đường dẫn tuyệt đối>`, trên máy này là thư mục `Aevra-models` của ổ Games. Bên trong xếp như `models/`: `image/`, `video/`, `music/`.
- **Chọn ổ theo từng job:** backend ảnh (FLUX.2, FLUX 3) và video tìm trong kho trước, rồi mới tới `models/`; cả hai nơi đều phải khớp manifest đã ghim. Kho không có, chưa gắn hoặc bị đổi tệp thì dùng bản ở `models/`, không cần khởi động lại. Games do phiên đăng nhập gắn, nên app có thể lên trước ổ này. Log: `image_weights_found source=store|local`, không ghi đường dẫn.
- **Không dùng kho:** chat, embedding, giọng nói và hai bộ lọc an toàn, vì các phần này phải chạy được khi Games vắng mặt.
- **Đã chép:** FLUX.2 (15,2 GB), Wan2.2 I2V A14B gồm GGUF, diffusers và LoRA (31,1 GB), ACE Music V1 Flash (6,5 GB); SHA-256 khớp. Video chưa bật và nhạc chưa có mã, nên hai model này mới chỉ nằm sẵn. Bản gốc ở `models/` giữ nguyên.
- **Giới hạn:** ổ biến mất giữa một job thì job đó hỏng (`image_worker_failed`), job sau dùng bản dự phòng.
- **Rollback:** bỏ dòng `ASSISTANT_MODEL_STORE` rồi `aevra-stack down core`, `aevra-stack up core`.

## 17. FLUX 3 nạp từng khối cạnh CORE (đo khi phát triển, 2026-12-27)

- **Chế độ `cuda-blocks` của worker FLUX 3:** hai model nằm trong RAM. Mỗi lớp của text encoder lên GPU đúng lúc chạy; các khối của transformer nằm trong bộ nhớ ghim và được chép trước một khối trên luồng CUDA riêng. Transformer nhả GPU trước khi VAE giải mã; ảnh giống từng điểm so với giải mã khi transformer còn trên GPU. Giải mã theo ô cũng vừa bộ nhớ nhưng làm lệch màu nên không dùng.
- **Một ảnh 1024 px, 16 bước, cạnh CORE:** 36 đến 41 s, đỉnh 4 470 MiB reserved trong worker. FLUX.2 (`cuda-sequential`, 4 bước) 33 s, 2 612 MiB. Đọc từ ổ SATA thì ảnh 768 px mất 70 đến 73 s, từ ổ Games 34 s.
- **Một bộ slide 6 trang, 3 ảnh 1024 px, cùng nội dung và cùng mô tả ảnh, có chat ngắn gửi liên tục:**

| | FLUX.2 | FLUX 3 |
|---|---|---|
| Mỗi ảnh | 41,4 / 43,5 / 35,2 s | 47,9 / 47,2 / 48,6 s |
| Đủ 3 ảnh | 120,2 s | 143,7 s |
| VRAM tăng thêm (lấy mẫu 0,2 s) | 2 112 MiB | 4 793 MiB |
| RAM khả dụng thấp nhất | 16 849 MiB | 9 884 MiB |
| Chat 64 token (lúc rảnh 0,84 s) | chậm nhất 1,34 s | chậm nhất 2,35 s |

- **Giới hạn của phép đo:** mỗi model một bộ slide, ba ảnh; không phải vòng đăng ký; chất lượng ảnh chưa được chủ dự án chấm.
- **Quyết định của chủ dự án (2026-12-27):** giữ cả hai model. FLUX.2 là mặc định; FLUX 3 tắt, chỉ mở khi chủ dự án muốn.
- **Envelope:** `cuda-blocks`, chạy cạnh CORE, tối đa 1024 px. `min_free_mib` 5 376 thấp hơn công thức §10 (4 793 × 1,15 + 512, làm tròn thành 6 144), vì CORE chỉ để trống khoảng 5 800 đến 6 300 MiB; đỉnh lấy mẫu khớp với đỉnh `torch` cộng khoảng 304 MiB context, nên phần dư còn khoảng 580 MiB. `timeout_seconds` 176 = 2 × 72,9 + 30, tính theo lần chậm nhất (đọc từ SATA).
- **RAM:** `min_available_mib` 15 616 = 10 437 + 5 120, làm tròn lên bội số 256. Hai ảnh 1024 px liên tiếp làm MemAvailable giảm 8 665 và 10 437 MiB (thấp nhất còn 7 714 MiB), mỗi ảnh 59 đến 60 s. Có phiên khác cùng dùng máy nên mức giảm lớn hơn có thể gồm cả phần của phiên đó; giữ số lớn cho an toàn. Khi RAM khả dụng dưới mức này, FLUX 3 bị từ chối với `image_memory_insufficient`.
- **Worker:** `scripts/image_generation_worker_flux3.py` nay có SHA-256 `a8637b9de5191b7fbe8b1c0ba858d08c4dce8be8ce56008f11394a597506090a`. Các số của IMG-001 (§10.6) đo trên bản worker trước; hai chế độ cũ giữ nguyên lệnh.
- **Mở FLUX 3:** đặt `ASSISTANT_IMAGE_MODEL=flux3-klein` rồi dừng và khởi động lại stack; quay lại bằng `flux2-klein-4b`. Khi FLUX 3 mở, sửa ảnh bị từ chối (`image_exclusive_required`), vì chưa đo sửa ảnh ở chế độ này.

## 18. Khổ ảnh theo lời người dùng (2026-12-27)

- **Lỗi:** "Tạo ảnh dọc một chú mèo cam…" ra ảnh vuông 1024×1024. App luôn xin ảnh vuông, và mô tả model viết lại đã bỏ chữ "dọc".
- **Sửa:** khi câu của người dùng có chữ có thể chỉ khổ ảnh ("dọc", "ngang", "khổ", "16:9"…), máy chủ hỏi CORE một câu ngắn với đáp án đóng (`request_intent.py`), khoảng 0,2 giây, rồi đổi kích thước (`picture_shape.py`). Cạnh dài giữ mức đã đo, cạnh ngắn nhỏ lại, nên không cần thêm bộ nhớ. Hỏi không được thì ảnh vuông như cũ. Khi người dùng chỉ đồng ý với một lời đề nghị ("Có, làm đi") hoặc xin nhiều ảnh, câu hỏi kèm mô tả của ảnh đang vẽ.

| Người dùng nói | Khổ khi mức đã đo là 1024 |
|---|---|
| ảnh dọc, khổ dọc, portrait photo | 768×1024 |
| ảnh ngang, ảnh bìa Facebook, banner | 1024×768 |
| 9:16, hình nền điện thoại | 576×1024 |
| 16:9, hình nền máy tính, thumbnail | 1024×576 |
| không nói gì | 1024×1024 như cũ |

- "Đi dọc bờ biển" và "đọc sách" không đổi khổ. Ảnh trong slide và tài liệu không thuộc phần này.
- **Độ đúng** (CORE đang chạy, mỗi câu một lần): 61 trên 82 câu do lượt rà soát soạn để thử phá, so với 33 khi dùng danh sách từ. 10 trên 11 câu soạn sau khi chốt.
- **Còn sai:** chữ "dọc" gõ không dấu ("anh doc") có lúc không được nhận; "cầm banner" hay "đồng hồ chỉ 9:16" có lúc bị hiểu là khổ ảnh. Khi đó nhắn lại khổ mong muốn.

## Kiểm thử phần mềm

Toàn bộ dùng tiến trình giả và PNG giả; không nói gì về chất lượng ảnh hay tài nguyên.

- `tests/test_image_generation_flux.py`: selector, envelope, readiness (cả manifest bộ lọc tham chiếu), chọn mode, lease, grant (kể cả release treo bị chặn thời gian và grant đến sau khi hủy được trả), hủy giữa chừng, timeout, mã lỗi, request của worker, hai bộ lọc fail-closed (8 tổ hợp verdict/lỗi), ngưỡng 0,85.
- `tests/test_image_flux_chat_tool.py`: `/image` với FLUX và SD 1.5.
- `tests/test_image_model_manifest.py`: công cụ sinh manifest, kể cả `--only`, `--skip`, `--variant`.
- `benchmarks/tests/test_image_eval.py`: runner, kể cả khóa đo (giữ suốt lần chạy, từ chối khi đã bị giữ, trả khi bị ngắt), gate residency của CORE (CORE chết sau job cuối, `core-paused` mà CORE vẫn sống, mất khóa giữa chừng, probe completion lỗi), quy tắc envelope (768 timeout mà 1024 sạch thì `null`, dừng ở kích thước bẩn đầu tiên, đỉnh `torch` khi lấy mẫu bị lỡ), các gate báo `false` thay vì `null`, và chờ process group biến mất sau khi kill.
- `tests/test_image_generation_flux3.py` (§13): ghim manifest, envelope, worker và lock; chọn backend; request FLUX 3 (16 bước, không guidance), backend không tự vẽ nhãn (O5); điều kiện nhãn của gate theo ba chế độ `visible`, `metadata`, `off` (sửa đổi O6, §10.5); 1024 px chỉ độc quyền bị từ chối khi không có broker; sửa ảnh ghi `ref0..refN` (thư mục 0700, tệp 0600), biên 10 ảnh (FLUX.2: 4), body FLUX.2 chỉ thêm `references` khi sửa ảnh; mask ghép giữ nguyên mọi pixel ngoài mask, mask sai bị từ chối trước khi chạy worker; hủy, timeout, worker từ chối; phần thuần của hai worker (`read_request`, `reference_paths`, shim tokenizer, bộ lọc fail-closed, đường dẫn sai).
- `tests/test_image_edit_flow.py`, `tests/test_aevra_image_edit.mjs`, `benchmarks/tests/test_edit_eval.py`: đường sửa ảnh quanh backend, UI và runner EDIT-001 (ADR-227 §9.2.1, §11.4.1).
- Các test cũ của ADR-204 vẫn chạy, cộng test guard của stack.
