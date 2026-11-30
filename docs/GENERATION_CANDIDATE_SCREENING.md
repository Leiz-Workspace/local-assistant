# Generation candidate screening — chưa chọn model

**Mục đích:** Ghi lại metadata ứng viên sinh ảnh/video để chuẩn bị quyết định sau HAR-010; không thay Model Registry hoặc chứng nhận khả năng chạy.

**Ngày:** 2026-11-10. **Trạng thái:** SCREENING ONLY. Không tải weights, cài diffusion SDK, nạp hoặc chạy hai ứng viên dưới đây. Đây không phải shortlist đã duyệt, không đề xuất thay CORE/embedding/TTS/model hiện có.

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
