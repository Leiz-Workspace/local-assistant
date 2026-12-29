# Generation candidate screening — chưa chọn model

> **2026-12-29:** lip sync LatentSync đã bị xóa cùng cờ của nó theo [ADR-248](ADR/248-fewer-switches.md). Nội dung dưới đây giữ nguyên làm lịch sử.

**Mục đích:** Ghi lại metadata ứng viên sinh ảnh/video để chuẩn bị quyết định sau HAR-010; không thay Model Registry hoặc chứng nhận khả năng chạy.

**Ngày:** 2026-11-10. **Trạng thái:** SCREENING ONLY. Không tải weights, cài diffusion SDK, nạp hoặc chạy hai ứng viên dưới đây. Đây không phải shortlist đã duyệt, không đề xuất thay CORE/embedding/TTS/model hiện có.

**Cập nhật sau đó (không thay nội dung lịch sử bên dưới):** §5 (2026-12-03, SD 1.5 được duyệt cho ảnh) và §6 (2026-12-17, chủ dự án gỡ NO-GO cho video; kế hoạch ở ADR-227).

## 1. Phần đã biết

| Hướng | Nguồn / revision đã đọc | Metadata và giới hạn |
|---|---|---|
| Image baseline nhỏ: SD v1.5 | [Artifact repository/model card](https://huggingface.co/stable-diffusion-v1-5/stable-diffusion-v1-5), revision `451f4fe16113bff5a5d2269ed5ad43b0592e9a14` | API metadata báo ungated. Bốn FP16 safetensors của UNet/VAE/text encoder/safety checker tổng **2,740,623,950 byte**; chưa cộng tokenizer/config/SDK/cache. Model card ghi nền tảng 512×512, license CreativeML OpenRAIL-M. Repo tự nêu là mirror, không liên kết với Runway; provenance cần được đánh giá trước chọn. Không khẳng định đây là model tốt nhất hiện tại hoặc đã đạt chất lượng. |
| Video feasibility: Wan2.1 T2V 1.3B | [Upstream source](https://github.com/Wan-Video/Wan2.1), [artifact repository](https://huggingface.co/Wan-AI/Wan2.1-T2V-1.3B), revision `37ec512624d61f7aa208f7ea8140a131f93afc9a` | API metadata báo ungated. Ba weight files chính tổng **17,545,600,722 byte**, chưa cộng đầy đủ tokenizer/SDK/cache. Upstream công bố tham chiếu khoảng **8.19 GB VRAM**; đó không phải số đo trên máy này hoặc khi CORE cùng resident. |

Các size là tổng trường LFS size của nhóm file đã chỉ rõ trong metadata public, không là complete download manifest hoặc RAM/VRAM estimate. Không chuyển thông số upstream thành benchmark của dự án. Không dùng `.pth` hay remote repository code trước khi có loader/trust assessment và SDK lock cụ thể.

## 2. Tài nguyên tại thời điểm screening

GPU hiện là RTX 4070 Ti SUPER, 16,376 MiB theo `nvidia-smi`. Sau khi nạp CORE đã duyệt trong đợt smoke, một snapshot báo **8,934 MiB used / 7,007 MiB free**. Đây chỉ là snapshot, không là peak, reservation hay guarantee cho job khác. Số 8.19 GB upstream của Wan đã lớn hơn free snapshot trước khi thêm headroom; co-residency chưa được chứng minh. Không unload CORE hoặc đổi context/precision để ép chạy.

## 3. Trước khi được tải/chạy bất kỳ ứng viên nào

1. Chốt candidate/provenance/license và phạm vi chất lượng cần dùng; ghi vào proposal, chưa tự thêm thành approved selection trong Model Registry.
2. Freeze đầy đủ artifact manifest/revisions/hashes/bytes và isolated uv SDK lock; tính tổng disk gồm dependencies/cache, không chỉ weights.
3. Soạn preflight RAM/VRAM/CORE residency, worker/process/time/disk/output caps, cancellation/OOM/cleanup và rollback cụ thể. Không gọi CUDA allocator limit là hard global VRAM cap.
4. Freeze corpus/seed/resolution/steps/oracle: image fidelity/prompt adherence/latency; video temporal consistency/duration/fps/latency. Đo cold/warm, peak RAM/VRAM và tác động CORE; giữ failures.
5. Xin owner duyệt **phạm vi preparation/evaluation cụ thể** trước download/run; adoption/default/product activation cần quyết định sau benchmark. Không fallback provider hay thay model đã thống nhất.

Tiếp tục HAR-011 trước nếu chọn nhánh image; HAR-013 chỉ là feasibility khi chưa có resource envelope. [Backlog](progress/HARNESS_PRODUCT_BACKLOG.md) và [runbook](HARNESS_CLI_DESKTOP_RUNBOOK.md) phân biệt contract đã viết với generation còn unavailable.

## 3. No-go evidence — snapshot 2026-12-01

**Kết luận:** Không có image-generation backend local nào được duyệt và sẵn sàng để nối vào `GenerationBackend`. Không kích hoạt, không tải thêm, không khởi động container và không thay đổi model/config trong lần khảo sát này. Vì vậy `image_generation_capability()` phải tiếp tục báo `enabled=false`, còn `GenerationJobs` phải tiếp tục được tạo với `backends={}`.

### 3.1. Port và đường chạy hiện có

- Port hợp đồng `GenerationBackend.generate(GenerationRequest)` đã có ở `src/application/ports/media_generation.py:43-48`; nó chỉ là Protocol, không có implementation trong repository.
- `apps/harness/generation.py:17-20` nhận backend qua dependency injection. `apps/harness/main.py:143` khởi tạo `GenerationJobs(product.admission)` mà không truyền backend; do đó các route `/generations` fail-closed với `generation_capability_unavailable`.
- Các test `tests/test_product_generation.py` chỉ dùng fake backend/bytes tổng hợp để kiểm tra job manager; đó không phải bằng chứng model hoặc backend sinh ảnh thật.
- Các artifact `benchmarks/fixtures/multimodal/image_a.png` và `image_b.png` là fixture đầu vào cho vision, không phải đầu ra của generator. Các evidence `d61`/`d63` là native image-chat/golden records, không chứng minh text-to-image.

### 3.2. Model, dependency và cache

- `models/` hiện chỉ có Qwen3.5-9B GGUF (CORE/unrestricted), embedding ONNX/safetensors và tokenizer; không có SD/SDXL/Flux/ControlNet/VAE hoặc image-generation manifest.
- `pyproject.toml` có Pillow và NumPy; dependency/runtime hiện tại không có `torch`, `diffusers`, `transformers`, `safetensors`, ComfyUI hoặc một loader diffusion tương đương. `.venv` kiểm tra được chỉ có `numpy`, `onnxruntime` và `pillow` trong nhóm liên quan.
- `$HOME/.cache/huggingface` chỉ có marker `version_diffusers_cache.txt` trong kết quả khảo sát; không có weights image-generation. Không coi dung lượng cache tổng hoặc marker này là model đã sẵn sàng.
- `docs/GENERATION_CANDIDATE_SCREENING.md` mục 1 chỉ ghi metadata public của SD 1.5 và Wan2.1; chính tài liệu xác nhận chưa tải weights, chưa cài SDK, chưa nạp/chạy và chưa chọn candidate. SD 1.5 còn có câu hỏi provenance/license; Wan2.1 có ước lượng upstream 8.19 GB VRAM nhưng chưa có đo local/co-residency.

### 3.3. Container, GPU và cấu hình

- Local image list không có image có tên diffusion/Stable Diffusion/Flux/ComfyUI. Có `ghcr.io/leiz-workspace/lynxx-iopaint-server:cuda` (`sha256:ec727bc454c09156214739ef523a14a2b4165b6b64d7a568aacf151b4273b1e8`), nhưng metadata cho thấy đây là IOPaint/inpainting server (`IOPAINT_MODEL=anime-lama`, port 8080), không phải text-to-image backend, không được tích hợp vào Aevra và chưa được đánh giá/duyệt cho mục tiêu này. Không chạy image để suy luận thêm.
- Aevra image chỉ là `local-assistant/aevra-stack:local`; runtime GPU hiện có là `local-assistant/llama-cuda:5c8854fd8`, phục vụ llama.cpp. Không có compose/service/route nào khai báo image generation.
- Snapshot read-only của GPU tại thời điểm khảo sát: RTX 4070 Ti SUPER, 16,376 MiB tổng, 9,460 MiB dùng, 6,482 MiB trống. Đây không phải headroom bảo đảm: CORE/voice co-residency, peak allocator, context, driver và worker isolation chưa được đo. Tài liệu trước đó ghi snapshot sau CORE khoảng 7,007 MiB free và upstream Wan2.1 T2V 1.3B khoảng 8.19 GB VRAM, nên không thể coi video/image candidate đã fit.

**No-go reasons (độc lập):** (1) không có implementation được inject; (2) không có model weights/loader lock; (3) không có provenance/license và policy/content-safety approval cho candidate; (4) không có resource envelope/peak VRAM và rollback evidence; (5) không có sandboxed artifact validation, cancellation/OOM cleanup, latency hoặc quality benchmark. Một trong các lý do này cũng đủ để không bật; hiện tại có cả năm.

## 4. Reversible future acceptance protocol — preparation không đồng nghĩa activation

Chỉ thực hiện sau khi chủ sở hữu duyệt **đúng candidate, revision, phạm vi preparation/evaluation và ngân sách tài nguyên**. Mỗi bước phải tạo receipt có hash, lệnh, số liệu và trạng thái; thất bại thì xóa candidate workspace/cache tạm, không đụng CORE/embedding/voice và giữ `backends={}`.

1. **Candidate/provenance/license:** chọn một image model cụ thể và upstream chính thức; pin revision và mọi file manifest bằng SHA-256, license/attribution, acceptable-use/content policy, safety checker/NSFW policy và nguồn code loader. Không chấp nhận `trust_remote_code` hoặc model mirror chưa được review; ghi quyết định reject/accept riêng, không sửa Model Registry thành `selected` ở bước này.
2. **Isolated runtime:** tạo environment/container riêng, pinned digest và lock dependency (loader, CUDA/PyTorch, tokenizer, safety components). Không thêm dependency vào runtime Aevra trước khi acceptance pass. Chạy offline sau khi artifacts đã được kiểm tra; không download trong service request.
3. **Resource preflight:** đo cold-start và warm-run ở resolution/steps đã đăng ký; ghi peak VRAM (NVML), RAM, disk, wall time và tác động tới CORE/voice. Chạy candidate ở GPU riêng/worker admission riêng nếu có; nếu không đủ headroom thì dừng, không unload CORE, không hạ precision/context để ép pass. Từ chối nếu OOM, leak, hoặc vi phạm cap.
4. **Sandbox and policy boundary:** adapter chỉ nhận `GenerationRequest` đã validate; model không chọn provider/path/executable. Chạy với filesystem workspace riêng, không mạng, uid không đặc quyền, giới hạn CPU/RAM/VRAM/time/disk/output bytes, cancellation và cleanup. Prompt/user text là dữ liệu không tin cậy; áp dụng prompt/content safety, abuse logging tối thiểu và chặn output không đạt policy trước khi lưu artifact.
5. **Artifact contract:** chỉ trả PNG (image) với MIME/bytes/resolution đúng contract, provenance gồm model id + revision + seed + options; kiểm tra decode bằng Pillow, pixel bounds, decompression-bomb/resource limits, SHA-256 và artifact quota. Không ghi đè input; output chỉ vào owner-scoped artifact store. Không đưa bytes/model errors vào log.
6. **Quality and reliability gate:** corpus cố định, prompts tiếng Việt/Anh, seeds, resolution và oracle được đăng ký trước; đo prompt adherence, safety false-negative/false-positive, reproducibility, cold/warm latency, cancellation, retry policy (mặc định không retry model), OOM, corrupt output và concurrent admission. Báo cáo software-test counts tách khỏi model-quality scores; giữ cả failure artifacts/receipts đã khử nhạy cảm.
7. **Approval and staged activation:** review độc lập candidate/license/safety/resource/quality. Chỉ khi tất cả gate đạt mới tạo adapter explicit và inject qua cấu hình opt-in; mặc định vẫn off, feature status nói rõ model/revision và reason. Canary một owner/worker, giới hạn concurrency, theo dõi peak/error/cleanup, rồi mới xin duyệt mở rộng; không tự đổi default.
8. **Rollback:** tắt feature flag và ngừng nhận job mới; cancel/join workers; xóa/expire artifact và container theo retention; khôi phục `GenerationJobs(..., backends={})`; bỏ injection/config lock của candidate nhưng giữ receipt/benchmark. Xác minh `/generations` lại trả `generation_capability_unavailable`, CORE/voice health không đổi, rồi mới dọn weights/cache theo manifest.

**Acceptance outcome hiện tại:** `NO-GO / DEFERRED`. Không có candidate nào đủ điều kiện để đề xuất activation; IOPaint được ghi nhận là artifact/container liên quan nhưng không được xem là text-to-image backend an toàn/sẵn sàng.

## 5. Cập nhật 2026-12-03 — SD 1.5 được chủ sở hữu duyệt cho dùng cá nhân cục bộ

**Quyết định:** Ngày 2026-12-03 chủ sở hữu duyệt **Stable Diffusion 1.5** (revision `451f4fe16113bff5a5d2269ed5ad43b0592e9a14`, license CreativeML OpenRAIL-M, giữ safety checker) để tạo ảnh cục bộ cho mục đích cá nhân. Kết luận NO-GO ở mục 3 thay bằng **GO có điều kiện cho image**; video vẫn NO-GO.

- Thiết kế và ranh giới: `docs/ADR/204-local-image-generation.md`. Adapter `LocalImageBackend` (`src/infrastructure/image_generation.py`) chạy `scripts/image_generation_worker.py` trong môi trường uv riêng có lock, offline, mỗi job một process group; app không import torch/diffusers.
- Trọng số ở `models/image/stable-diffusion-v1-5/` (fp16 safetensors cho unet, vae, text_encoder, safety_checker cùng config/tokenizer), không commit.
- Mặc định vẫn tắt: chỉ bật khi `ASSISTANT_IMAGE_GENERATION_ENABLED=1` và readiness đạt (trọng số khớp manifest ghim, worker + lock, uv). Readiness (lúc khởi động và trước mỗi job) đối chiếu snapshot với `configs/image-model-selected.json`: mọi tệp đúng kích thước byte đã ghim, không symlink; `model_index.json`, config và tokenizer còn phải khớp SHA-256; bốn tệp `.safetensors` lớn chỉ kiểm kích thước. Lệch bất kỳ → `image_weights_missing`. Khi đó `GenerationJobs` nhận `backends={"image": backend}` và chat có `/image`.
- Ngược với các lý do NO-GO ở mục 3: (1) đã có implementation được inject có điều kiện; (2) có trọng số đã ghim revision và lock dependency của worker; (3) đã có quyết định provenance/license, safety checker bật; (4) resource envelope đã đo lần đầu ngày 2026-12-03 (mục 5.1); (5) đã có kiểm tra artifact, hủy, timeout và dọn dẹp ở mức software test với fake.

**Trạng thái:** **ACCEPTED cho dùng cá nhân cục bộ** (ảnh 512×512, SD 1.5 ở revision đã ghim). Cờ vẫn mặc định tắt; chủ sở hữu tự bật. Video vẫn NO-GO.

### 5.1. Số đo thực tế — 2026-12-03, RTX 4070 Ti SUPER, 512×512

| Thiết bị | Số bước | Thời gian | Bộ nhớ |
|---|---|---|---|
| `cuda` | 25 | khoảng 10 s mỗi job, kể cả nạp pipeline | VRAM +4.1 GB |
| `cuda-offload` | 25 | 5.6 s | VRAM +2.8 GB |
| `cpu` | 15 | 45 s | RSS 7.3 GB; `RLIMIT_AS` 12 GiB làm job thất bại |

- Chất lượng ảnh mẫu tốt, bám sát mô tả (prompt-faithful). Đây là quan sát từng lần chạy trên máy này khi CORE đang resident, chưa phải benchmark với corpus cố định; chưa đo tỷ lệ false-positive/false-negative của safety checker.
- Ngưỡng VRAM trống suy từ số đo cộng biên: `cuda` khi GPU còn ít nhất **4 608 MiB** (`CUDA_MIN_FREE_MIB`), `cuda-offload` khi còn ít nhất **3 072 MiB** (`OFFLOAD_MIN_FREE_MIB`), còn lại chạy `cpu`.
- Sàn RAM trống (`MemAvailable`) trước khi khởi chạy worker: **5 120 MiB** cho `cuda`/`cuda-offload`, **9 216 MiB** cho `cpu`. Thiếu hoặc không đọc được → `image_memory_insufficient`, không khởi chạy worker.
- `RLIMIT_AS` của worker CPU là **48 GiB**: chỉ là chặn chạy mất kiểm soát. Bản torch build CUDA giữ trước rất nhiều không gian địa chỉ ảo nên giới hạn 12 GiB làm job CPU thất bại dù RSS thực chỉ 7.3 GB; bảo vệ thật là sàn `MemAvailable` ở trên.
- Kích thước: schema `GenerationRequest` giữ nguyên, nhưng adapter và worker chỉ nhận `width × height ≤ 512 × 512` pixel cho tới khi đo các cỡ lớn hơn; lớn hơn → `image_request_invalid`.
- Giới hạn thời gian: worker 180 s (`cuda`), 300 s (`cuda-offload`), 900 s (`cpu`); toàn job **930 s** (`TOTAL_SECONDS` = 900 s + 2 × 10 s probe GPU + 10 s readiness/kiểm PNG), dùng cho `GenerationJobs` và `/image`.
- Safety checker bắt buộc, fail-closed: pipeline nạp không có safety checker, hoặc lần chạy không có kết quả `nsfw_content_detected` hợp lệ → `image_safety_unavailable`; ảnh bị gắn cờ → `image_safety_refused`. Không trả ảnh trong cả hai trường hợp.
- Mã lỗi đầy đủ: `image_unavailable`, `image_busy`, `image_request_invalid`, `image_worker_paths_invalid`, `image_safety_refused`, `image_safety_unavailable`, `image_vram_insufficient`, `image_memory_insufficient`, `image_worker_failed`, `image_timeout`, `image_output_invalid`.
- Kho artifact: ảnh và các công cụ tạo tệp chỉ được xóa bớt artifact do công cụ tạo trước đó (LRU); không bao giờ xóa tệp người dùng đã tải lên. Không đủ chỗ → `artifact_quota_exceeded`.

**Giới hạn còn lại:** đường tạo ảnh chỉ dùng chung admission của CORE, không phối hợp với `GPUAdmission` của voice. Probe VRAM (`nvidia-smi`) và kiểm `MemAvailable` chỉ đúng tại thời điểm kiểm tra: một job voice bắt đầu sau probe có thể làm worker hết VRAM (`image_vram_insufficient`) thay vì bị từ chối trước. Kết quả software test (fake process, fake PNG) không phải bằng chứng chất lượng hay tài nguyên; số đo ở mục 5.1 là quan sát riêng.

## 6. Cập nhật 2026-12-17 — chủ dự án gỡ NO-GO cho video

**Quyết định:** Ngày 2026-12-17 chủ dự án quyết định tạo ảnh, sửa ảnh, **tạo video** và **lip sync** là tính năng bắt buộc, và **gỡ lệnh NO-GO cho video** ở §3, §4 và §5 của tài liệu này. Điều kiện đi kèm: vẫn phải có một cơ chế an toàn thay thế, **fail-closed**. Kế hoạch đầy đủ ở `docs/ADR/227-proposed-media-generation-v2.md` (ADR-227); job GPU độc quyền ở ADR-228.

Các mục §1–§5 giữ nguyên làm lịch sử. Những điểm sau thay cách đọc chúng:

- **Ứng viên video:** Wan2.1 T2V 1.3B ở §1 không phải ứng viên được chọn. Ứng viên chính là Wan2.2 I2V A14B (GGUF Q4_K_M của `QuantStack/Wan2.2-I2V-A14B-GGUF` @ `6c6717459277b9cd1f72579d78a0fd62a79e57dc`, LoRA 4 bước `lightx2v/Wan2.2-Distill-Loras` @ `57adea585d1d21085e2dfc91ce3c7b646cdd9345`, umT5 và VAE của `Wan-AI/Wan2.2-I2V-A14B-Diffusers` @ `596658fd9ca6b7b71d5057529bbf319ecbc61d74`; Apache-2.0). Tạo video từ chữ dựng khung đầu bằng model ảnh rồi chạy I2V. Lip sync dùng LatentSync 1.6 (`audio-cpp/LatentSync-1.6-GGUF` @ `937b95aa98518dff8728541a8a38b94985d90dd1`). Bảng đầy đủ ở ADR-227 §3.
- **VRAM cạnh CORE (§2, §3.3, nguyên tắc "không unload CORE"):** chủ dự án quyết định VRAM **không cần vừa cạnh CORE**. Job nặng chạy trong cửa sổ GPU độc quyền, khi **chỉ container llama** bị tạm dừng; app vẫn chạy, chat và voice trả lỗi nhanh `core_paused`. Dead-man của host được đặt **trước** khi dừng CORE và thử chạy lại CORE 10 lần; nếu VRAM bị tiến trình ngoài job giữ hoặc RAM thiếu kéo dài, CORE dừng cho tới khi chủ dự án chạy tay `aevra-stack llama-resume core` hoặc `aevra-stack up core` (ADR-227 §8). Không tạm dừng CORE khi đang có lần đo đã đăng ký.
- **Cơ chế an toàn thay thế** (ADR-227 §7), mọi lớp fail-closed, đầu ra bị từ chối không bao giờ được lưu:
  - L0: CORE dịch prompt và chặn prompt xấu trong cùng một lời gọi, trước khi tạm dừng; dịch thất bại (timeout, lỗi gateway, JSON hỏng, quá dài) là không có verdict, nên job bị từ chối `media_prompt_failed` kể cả khi prompt là ASCII hay tiếng Anh. Nhánh "ASCII dùng nguyên văn" chỉ còn ở đường SD 1.5 cũ (schema `{"prompt"}`, mọi cờ mới tắt) và không áp dụng cho video, lip sync, sửa ảnh hay backend ảnh mới;
  - L1: kiểm đầu vào (ảnh, khung đầu, khuôn mặt) trước khi tạm dừng;
  - L2: trong worker, ensemble `Falconsai/nsfw_image_detection` + checker SD 1.5 trên mọi ảnh và trên khung lấy mẫu của video;
  - L3: CORE vision duyệt contact sheet từ MP4 cuối, sau khi CORE chạy lại;
  - L4: chỉ công bố khi L2 và L3 đạt.
  - Người thật cần thẻ đồng ý; không nhân bản giọng; nhãn "AI" bật mặc định cho video và lip sync.
- **Lý do NO-GO ở §3 sẽ được xử lý thế nào (kế hoạch, lúc viết 2026-12-18 chưa có mã nào):**
  - (1) **kế hoạch:** worker video và lip sync cô lập sau cờ tắt mặc định (`ASSISTANT_VIDEO_GENERATION_ENABLED=0`, `ASSISTANT_LIPSYNC_ENABLED=0`); gói WP15 và WP17 của ADR-227, **chưa có**.
  - (2) **sẽ** ghim SHA đầy đủ, chỉ safetensors/GGUF, mỗi thư mục có `MANIFEST.json` với sha256 từng tệp (do `scripts/fetch_model.py` của ADR-223 ghi khi tải xong), mỗi worker có lock uv riêng (**chưa có**). Lúc viết bản đầu chỉ LoRA lightx2v có `MANIFEST.json`; lúc sửa sau review (02:22) bản Diffusers của Wan và LatentSync đã có, còn `video/wan22-i2v-a14b-gguf` chưa tải.
  - (3) giấy phép **đã kiểm** trên metadata HF (Apache-2.0 cho Wan; LatentSync openrail++ kèm trọng số InsightFace phi thương mại, chỉ dùng riêng tư); an toàn là thiết kế L0–L4 ở trên, **chưa có mã** (WP5, WP12).
  - (4) envelope tài nguyên **chưa đo**: mọi số thời gian và VRAM hiện là ước lượng, phải đo bằng MODEL-EVAL-VID-001 và MODEL-EVAL-LIP-001 (ADR-227 §11) trước khi bật.
  - (5) **kế hoạch:** mux và kiểm MP4 bằng ffmpeg/ffprobe trong sandbox (WP11), hủy, timeout và dọn dẹp có test phần mềm với fake (WP10–WP12, WP15); **chưa có test nào**.
- **Acceptance protocol ở §4** vẫn áp dụng, bổ sung bằng quy tắc đăng ký trước ở ADR-227 §11.1 (một lần chạy mỗi vòng, khóa đo `benchmarks/measurement_lock.py`, chấm mù của chủ dự án).

**Trạng thái:** video và lip sync chuyển từ `NO-GO / DEFERRED` sang **GO có điều kiện**: được chuẩn bị, tải trọng số đợt "now" và phát triển sau cờ tắt mặc định. **Chưa bật**: bật live cần lần đo đã đăng ký đạt và chủ dự án duyệt riêng cho từng tính năng.
