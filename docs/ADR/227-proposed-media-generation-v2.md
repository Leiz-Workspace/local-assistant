# ADR-227: Media generation v2 — tạo ảnh, sửa ảnh, video, lip sync và kế hoạch model 2026-12-17

> **2026-12-29: một phần đã bị xóa bởi [ADR-248](248-fewer-switches.md).** Đã xóa: lip sync LatentSync (§9.4, §16), đọc văn bản thành tệp âm thanh, và nhãn AI (§7). App không ghi nhãn hay siêu dữ liệu AI nào vào tệp; giấy phép FLUX 3 yêu cầu báo ảnh do AI làm ở nơi luật bắt buộc, nên khi chia sẻ ảnh FLUX 3 phải tự ghi nhãn. Lớp an toàn, dịch câu tả và soát bằng CORE nay luôn bật, không còn cờ. `benchmarks/edit_eval.py` đã đổi vì mã vẽ nhãn không còn: đăng ký cũ bên dưới chỉ đúng với bản cũ, lần chạy mới cần đăng ký mới. Cổng G5 (nhãn) của bộ đo video cũng không còn.

**Ngày:** 2026-12-18 (ghi lại quyết định của chủ dự án ngày 2026-12-17)

**Trạng thái (2026-12-29):** Đã triển khai và đang chạy trên máy chủ: tạo ảnh, sửa ảnh, video một cảnh và nhiều cảnh (§17), lớp an toàn, thẻ duyệt GPU. Lip sync LatentSync đã bỏ (§16); khẩu hình nay theo ADR-245. Đọc văn bản thành giọng (`speech`) có mã nhưng đang tắt. Phần dưới giữ nguyên lời đề xuất ban đầu.

**Trạng thái lúc đề xuất:** ADR này chỉ là tài liệu (gói WP0): chưa có mã, chưa bật cờ nào, chưa chạy model nào. Mọi tính năng mới nằm sau cờ tắt mặc định; khi các cờ tắt, hành vi và byte gửi tới model giữ nguyên như production hiện tại. Mỗi tính năng chỉ được bật live sau khi lần đo đã đăng ký trước (§11) đạt và chủ dự án duyệt riêng.

**Gốc:** `production` `1d729ec`, nhánh `docs/adr-227-media-plan`.

**Liên quan:**

- ADR-204 (SD 1.5, worker uv cô lập, bộ lọc an toàn fail-closed, lease GPU với voice). ADR này sửa đổi ADR-204 (§14.1).
- ADR-226 (FLUX.2 [klein] 4B, nhánh `feat/image-flux2-klein`, chưa vào production). ADR này sửa đổi ADR-226 §7 khi nó vào production (§14.2).
- ADR-228 (job GPU độc quyền: lease kind `exclusive`, `llama-pause`/`llama-resume`, broker, nhánh `feat/gpu-exclusive-jobs`). §8 chỉ tóm tắt; chi tiết thuộc ADR-228.
- ADR-223 (GPU telemetry và `scripts/fetch_model.py`, nhánh `feat/gpu-telemetry-and-fetch`), ADR-224 (reranker giai đoạn A, nhánh `feat/rag-stage-a-reranker`), ADR-221 (RAG; PR 5a journal-by-binding), ADR-205 (mẫu request-dir của aevra-shell), ADR-201 (`common.env`), ADR-202 (artifact store).
- `docs/GENERATION_CANDIDATE_SCREENING.md` (NO-GO 2026-12-01, cập nhật ảnh 2026-12-03, mục mới §6 cho video 2026-12-17).
- `docs/AEVRA_AGENT_CAPABILITY_PLAN.md` §3.5a (hợp đồng artifact; thêm MP4/WAV).
- `benchmarks/measurement_lock.py` (#245): khóa đo và `probe_core`/`probe_app`, dùng lại cho mọi lần đo ở §11.

---

## 1. Quyết định của chủ dự án ngày 2026-12-17 (ràng buộc)

| # | Quyết định | Hệ quả trong ADR này |
|---|---|---|
| D1 | Tạo ảnh, sửa ảnh, tạo video và lip sync là **tính năng bắt buộc**. | Bốn tính năng có gói công việc, cờ, lần đo và đường rollback riêng (§9, §10, §12). |
| D2 | Lệnh **NO-GO cho video** trong `GENERATION_CANDIDATE_SCREENING.md` **được gỡ**. Vẫn bắt buộc có một cơ chế an toàn thay thế, fail-closed. | Ghi ở screening §6 (không xóa lịch sử). Cơ chế thay thế là năm lớp L0–L4 (§7). |
| D3 | **SD 1.5 phải được thay.** | Model chính mới chọn bằng MODEL-EVAL-IMG-001 (§11.3). SD 1.5 chỉ còn là rollback (§10). |
| D4 | Host **luôn dịch** mô tả tiếng Việt sang tiếng Anh bằng **CORE (Qwen3.5-9B)**, LLM chat duy nhất. | Dịch nằm ở host, chạy trước mọi lần tạm dừng CORE (§6). Không thêm LLM thứ hai (không tải bản pup 9B của FLUX 3). |
| D5 | RAG chỉ dùng model họ **Qwen hoặc Nemotron**. | Arm embedder và reranker của MODEL-EVAL-002 chỉ gồm hai họ này (§3.5, §11.2). |
| D6 | VRAM **không cần vừa cạnh CORE**: job nặng chạy trong **cửa sổ GPU độc quyền**, chỉ tạm dừng **container llama**. | App, embedding CPU và các dịch vụ khác vẫn chạy. Chat và voice trả lỗi nhanh `core_paused` trong cửa sổ (§8, ADR-228). |

Các quyết định khác còn mở được liệt kê ở §13. ADR không tự quyết thay chủ dự án ở các điểm đó.

## 2. Bối cảnh

Hiện trạng production (`1d729ec`), đã đọc mã:

- Port `src/application/ports/media_generation.py`: `GenerationRequest` có `kind` `image|video`, prompt ≤ 6000 ký tự, cạnh 256..1024 bội số 64, `seconds` 1..8, `fps` 1..24. Không có trường ảnh đầu vào.
- `apps/harness/generation.py`: `GenerationJobs` giữ bytes trong bộ nhớ (≤ 8 MiB mỗi artifact, 32 MiB tổng), chỉ nhận `image/png` hoặc `video/mp4`, giới hạn job 930 s, chờ admission 120 s. `main.py` chỉ nối `{"image": backend}`; video chưa bao giờ được nối.
- `/image` (`apps/harness/image_tool.py`) chạy ngay trong lượt chat, dưới admission CORE mà lượt đó đang giữ. Bước viết lại tiếng Anh (ADR-204, sửa đổi 2026-12-03) gọi `ProductInference.plan` 60 s, đòi ASCII và ≤ 80 từ.
- An toàn: `StableDiffusionSafetyChecker` của SD 1.5 trong worker, fail-closed. ADR-226 §5 đã đo bộ lọc này cho kết quả trùng nhau trên transformers 4.57.6 và 5.22.2, và nó gắn cờ nhầm ảnh nhiễu ngẫu nhiên.
- Điều phối GPU: `HarnessGPUAdmission` (`apps/harness/voice.py`) chỉ có residency của voice và lease ảnh không chờ. Chưa có kind độc quyền. `scripts/aevra_stack.py` chưa có `llama-pause`/`llama-resume`.
- Video: `src/infrastructure/video_sampler.py` và `video_worker.py` chạy ffmpeg/ffprobe 8.0.1 trong bwrap; giới hạn (≤ 30 s, RLIMIT_CPU 8 s, AS 512 MiB) chỉ đủ để lấy mẫu khung, không đủ để mã hóa.
- Artifact store (`src/infrastructure/artifact_store.py`): chưa có hậu tố mp4/wav/m4a; mỗi mục ≤ 50 MiB, quota 1 GiB.
- TTS VieNeu v3 Turbo chỉ chạy bên trong phiên voice; chưa có đường tổng hợp giọng độc lập.

Phần nghiên cứu (chỉ đọc metadata HF và mã, không tải trọng số) và bên kiểm chứng đã chốt bảng model ở §3. Mọi revision là SHA đầy đủ, khớp cây tệp HF tại thời điểm kiểm chứng.

## 3. Bảng model cuối

### 3.0 Quy ước nhãn số liệu

Mọi con số trong ADR mang đúng một nhãn:

- **[ĐO]**: đo trên máy này (RTX 4070 Ti SUPER 16 GB, khoảng 30 GB RAM).
- **[ĐO-khác]**: đo trên phần cứng khác (ví dụ RTX 5090, 4090, 3060), chỉ để tham khảo.
- **[VENDOR]**: số trên model card hoặc bảng của chính bên phát hành.
- **[ĐỘC LẬP]**: bảng xếp hạng hoặc bài báo của bên thứ ba (Artificial Analysis, arXiv, bench tiếng Việt quocbao747).
- **[ƯỚC]**: ước lượng, chưa đo ở đâu với cấu hình này.

Chỉ số [ĐO] mới được dùng để đặt envelope. Mọi số [ƯỚC] phải được thay bằng số [ĐO] trong lần đo tương ứng ở §11 trước khi bật.

Dung lượng là tổng kích thước LFS của đúng các tệp trong danh sách `include` (GB thập phân). Danh sách `include` đầy đủ và sha256 từng tệp nằm trong `MANIFEST.json` của mỗi thư mục `models/candidates/<subdir>/` (do `scripts/fetch_model.py` của ADR-223 ghi); ADR này không chép lại sha256 từng tệp.

### 3.1 Tạo ảnh (thay SD 1.5)

| Vai trò | Repo @ revision | Tải thêm | Giấy phép | Bằng chứng chất lượng | Tài nguyên | Runtime | Đợt |
|---|---|---|---|---|---|---|---|
| **Chính (có điều kiện)**: tạo ảnh và sửa ảnh | `black-forest-labs/flux-3-image-klein` @ `3b767ff9b5261d71645e2ec49d87d298d955238d` (fp8r 6,27 + text encoder Qwen3-VL-4B 8,88 + VAE 0,34) | 15,49 GB | FLUX Kommunity, **gated**: dùng riêng tư được; bộ lọc nội dung hoặc người duyệt là **bắt buộc** (§2.e); cấm bản sao số và dùng sinh trắc (§4); BFL có thể thu hồi (§8.b) | [ĐỘC LẬP] Elo AA tạo ảnh 1038 ±11 (hạng 3–5 trong model mở), sửa ảnh 1066 (hạng 4). [VENDOR] tối đa 10 ảnh tham chiếu, khung bbox, 16 bước | [ƯỚC] 1024 px trong cửa sổ độc quyền: khử nhiễu 6–7 s, cả job 25–40 s, đỉnh 8–13 GB VRAM. [ĐO-khác] 8,9 s trên RTX 4070 là ComfyUI INT8, **không** phải diffusers fp8r. [VENDOR] đỉnh 26 GB FP8 trên B200 với mã tham chiếu | diffusers 0.43.0 `Flux3DistilledModularPipeline`; fp8r chỉ nạp qua `from_single_file` + `BFLQuantizationConfig`; bỏ khối `prompt_upsampler` (pup 9B), CORE làm upsampler | later: chủ dự án phải tự chấp nhận giấy phép trên HF (kể cả tệp config cũng bị khóa) |
| Dự phòng permissive (chỉ khi từ chối FLUX Kommunity) | `Tongyi-MAI/Z-Image-Turbo` @ `f332072aa78be7aecdf3ee76d5c247082da564a6` (text encoder, VAE, config) + `unsloth/Z-Image-Turbo-GGUF` @ `b40f712c569ecfff42f2307dcc43399ae1d71318` (`z-image-turbo-Q8_0.gguf`) | 15,44 GB (8,215 + 7,225) | Apache-2.0 | [ĐỘC LẬP] Elo AA 934 ±10. [VENDOR, trong card ERNIE] OneIG-EN Text 0,994, OneIG-ZH Text 0,982, GenEval 0,823 | [ƯỚC] khử nhiễu 4–6 s ở 1024 px | diffusers `ZImagePipeline`, GGUF qua `from_single_file` (chưa thử) | later |
| Làn nhanh cạnh CORE, sửa ảnh dự phòng 1 | `black-forest-labs/FLUX.2-klein-4B` @ `e7b7dc27f91deacad38e78976d1f2b499d76a294` | 0 (đã có ở `models/candidates/image/flux2-klein-4b`, 15,98 GB) | Apache-2.0 | [ĐỘC LẬP] Elo AA tạo ảnh 836 ±12, sửa ảnh 936 | [ĐO] 256 px, 1 bước, `cuda-sequential`: 48,6 s, +1,28 GB VRAM, RSS 16,9 GB. [ƯỚC] 768 px fp8: 15–30 s | diffusers `Flux2KleinPipeline`, worker của ADR-226 | có sẵn |
| Rollback | `stable-diffusion-v1-5/stable-diffusion-v1-5` @ `451f4fe16113bff5a5d2269ed5ad43b0592e9a14` | 0 | CreativeML OpenRAIL-M | Yếu nhất (nhận xét của chủ dự án) | [ĐO] 512 px khoảng 10 s, VRAM +4,1 GB (ADR-204 §4.1) | worker ADR-204 | có sẵn |

Không dùng ERNIE-Image-Turbo: bên kiểm chứng bác câu "thắng Z-Image về chữ trong ảnh"; trong chính card ERNIE, Z-Image-Turbo cao hơn ở OneIG-EN Text (0,994 so với 0,9666) và OneIG-ZH Text.

### 3.2 Sửa ảnh

| Vai trò | Repo @ revision | Tải thêm | Giấy phép | Bằng chứng | Tài nguyên | Runtime | Đợt |
|---|---|---|---|---|---|---|---|
| **Chính (có điều kiện)** | FLUX 3 Image Klein (cùng model ở §3.1) | 0 thêm | như §3.1 | [ĐỘC LẬP] Elo AA sửa ảnh 1066 | [ƯỚC] như §3.1 | như §3.1, ảnh tham chiếu qua `image=` | later |
| Dự phòng 1 | FLUX.2 [klein] 4B (§3.1) | 0 | Apache-2.0 | [ĐỘC LẬP] Elo AA sửa ảnh 936 | [ƯỚC] như §3.1 | `Flux2KleinPipeline(image=[PIL])` | có sẵn |
| Dự phòng chất lượng (Apache) | `Qwen/Qwen-Image-Edit-2511` @ `6f3ccc0b56e431dc6a0c2b2039706d7d26f22cb9` (encoder Qwen2.5-VL-7B, VAE, config) + `unsloth/Qwen-Image-Edit-2511-GGUF` @ `52838251db242ddd8e8d0118de36c71006d7c397` (Q4_K_M) + `lightx2v/Qwen-Image-Edit-2511-Lightning` @ `107d238d68b8387e32843d0b4a2e24ceb0d3ad86` (8 bước) | 30,53 GB | Apache-2.0 | [ĐỘC LẬP] arXiv 2612.18134 (bài RL dùng model làm nền, không phải benchmark chuyên): GEdit-EN 8,339, ImgEdit 4,36 | [ĐO-khác] khoảng 40 s mỗi lần sửa trên 5060 Ti 16 GB, ComfyUI. [ƯỚC] 25–60 s; encoder 16,6 GB nên phải nạp theo giai đoạn | diffusers `QwenImageEditPlusPipeline` (LoRA trên GGUF chưa thử) | later (cần đĩa) |
| Trọng số thay thế cho cùng worker | `FireRedTeam/FireRed-Image-Edit-1.1-ComfyUI` @ `8625b60ec52d4fa0d128d8a6ebc8adba296f8592` (GGUF q4_k_m chính hãng + Lightning 8 bước) | 13,92 GB (dùng chung encoder/VAE của 2511 sau khi so sha256) | Apache-2.0 | [VENDOR] WeGenEditBench 3,736 so với 3,588 của 2511 (chưa kiểm lại) | như 2511 | cùng worker | later |

Inpainting có mask không cần model riêng: host ghép phần ngoài mask từ ảnh gốc sau khi model sửa.

### 3.3 Video

| Vai trò | Repo @ revision | Tải thêm | Giấy phép | Bằng chứng | Tài nguyên | Runtime | Đợt |
|---|---|---|---|---|---|---|---|
| **Chính** (I2V; T2V = khung đầu từ model ảnh rồi I2V) | `QuantStack/Wan2.2-I2V-A14B-GGUF` @ `6c6717459277b9cd1f72579d78a0fd62a79e57dc` (HighNoise + LowNoise Q4_K_M, 19,30) + `lightx2v/Wan2.2-Distill-Loras` @ `57adea585d1d21085e2dfc91ce3c7b646cdd9345` (LoRA I2V 4 bước rank 64, 1,37) + `Wan-AI/Wan2.2-I2V-A14B-Diffusers` @ `596658fd9ca6b7b71d5057529bbf319ecbc61d74` (umT5 bf16, VAE, config; **không** tải shard transformer, 11,89) | 32,57 GB | Apache-2.0 (bản GGUF là lượng tử cộng đồng, ghim SHA) | [VENDOR, bảng của NVIDIA trong card SANA-Video 2.5, không độc lập] HPSv3 10,30 (cao nhất bảng), VBench 82,35 (thấp hơn MiniMax-H3 và LTX); các dòng của bảng dùng độ phân giải khác nhau | [ƯỚC, chưa đo ở đâu với cấu hình này] 832×480×81 khung: 1,5–3,5 phút; 720p: 4–8 phút; 11–13 GB VRAM, RSS 12–18 GB nếu mỗi lúc chỉ nạp một expert | diffusers 0.43.0 `WanImageToVideoPipeline` + `GGUFQuantizationConfig`, vòng đổi expert tự viết (chưa có) | now |
| Dự phòng | `FastVideo/FastWan2.2-TI2V-5B-FullAttn-Diffusers` @ `3e187042a324f6f5fb68fd22110a78725253de8f` | 12,84 GB (dùng chung umT5 sau khi so sha256) | Apache-2.0 | [VENDOR] 3 bước, huấn luyện ở 704×1280; chất lượng thấp hơn A14B | [ƯỚC] 1,5–3 phút cho 5 s 720p; khoảng 7 GB nếu fp8 + VAE tiled | diffusers `WanPipeline` | later |

Tạo video từ chữ bằng cách dựng khung đầu với model ảnh rồi chạy I2V giúp không phải tải thêm 19,3 GB cặp expert T2V. MiniMax-H3 không được đề xuất: giấy phép giới hạn lãnh thổ, cần ComfyUI, khoảng 44 GB đĩa.

### 3.4 Lip sync

| Vai trò | Repo @ revision | Tải thêm | Giấy phép | Bằng chứng | Tài nguyên | Runtime | Đợt |
|---|---|---|---|---|---|---|---|
| **Chính**: lồng tiếng lại video | `audio-cpp/LatentSync-1.6-GGUF` @ `937b95aa98518dff8728541a8a38b94985d90dd1` (`latentsync-1.6-q8_0-f16.gguf`; bó U-Net, Whisper-tiny, SD VAE, SCRFD, landmark 106 điểm, face mask) | 2,10 GB | Hỗn hợp: LatentSync openrail++ (có hạn chế sử dụng); trọng số InsightFace đi kèm chỉ cho nghiên cứu **phi thương mại** (dùng riêng tư được; phải thay trước mọi dùng thương mại) | [VENDOR] HDTF Sync-C 8,16, CSIM 0,847 (MuseTalk 6,41); X-DubBench 6,28 | [ĐO-khác, RTX 5090, bản CUDA debug không cuDNN] 9 144 MiB VRAM, RSS 5 151 MiB, 133 s cho 9,7 s ở 1080×1920, không tính mã hóa MP4. [ƯỚC] máy này: 5–7 phút mỗi 10 s | audio.cpp (Apache-2.0, C++, build từ commit ghim, mỗi job một tiến trình) | now |
| **Chính v1**: ảnh + giọng nói thành video nói | Ghép Wan I2V (clip "đang nói") + LatentSync + VieNeu-TTS | 0 | như trên | Chưa đo | Hai pha độc quyền nối tiếp | diffusers + audio.cpp + ffmpeg | now |
| Bậc chất lượng sau này | `Comfy-Org/LongCat-Video-Avatar` @ `440839e15db90ec3ccd2dab1a5ac5e5252adec6e` (int8, 19,77) + `Comfy-Org/Wan-2.1` @ `d6258323e18f14c60d37899da97ca555f3118259` (umT5 fp8, VAE, CLIP-H, 8,25) | 28,03 GB | Trọng số MIT; ComfyUI và node pack GPL-3.0 (tiến trình riêng) | [VENDOR] arena hạng 2/6 | [ĐO-khác, 4090 int8 768×512] khoảng 162 s mỗi 10 s; trên 16 GB chưa kiểm | ComfyUI headless | later (cần chủ dự án cho phép ComfyUI) |
| Dự phòng talking head | `city96/Wan2.1-I2V-14B-480P-gguf` @ `b4b6b3b3f0f64975fb33b1d5d1a46ca24e065f03` (Q5_K_M) + `Kijai/WanVideo_comfy_GGUF` @ `8418a4ed00314a49f44b73a0d43d40aa539264da` (InfiniteTalk Single Q8) + `TencentGameMate/chinese-wav2vec2-base` @ `5f7a6cfdfc5440ec78748f79a9dd66f077c2b463` (safetensors chỉ có ở `refs/pr/1`) | 15,77 GB (+ phần dùng chung) | Apache-2.0 / MIT; **không** tải LoRA step-distill của Kijai (không có giấy phép) | [VENDOR] HDTF Sync-C 9,18; CSIM thấp (0,775 khi lồng tiếng) | [ĐO-khác, 3060 12 GB] 3 s mất khoảng 464 s | ComfyUI | later |

MuseTalk bị chặn: model face-parse chỉ có bản pickle trên Google Drive.

### 3.5 RAG (so Qwen với Nemotron bằng đo đạc, D5)

Số "native-4" là nDCG@10 trung bình trên bốn tập tiếng Việt của bench quocbao747 [ĐỘC LẬP; tập lấy mẫu, tối đa 300 truy vấn mỗi tập, không phải leaderboard đầy đủ].

| Vai trò | Repo @ revision | Tải thêm | Giấy phép | Bằng chứng | Tài nguyên | Runtime | Đợt |
|---|---|---|---|---|---|---|---|
| Embedder, arm Nemotron (đề xuất) | `nvidia/Nemotron-3-Embed-1B-BF16` @ `0cdc5d16d358570653f9cbc2cff1f15cdf47cbdb` | 2,30 GB | OpenMDW-1.1 (nền Ministral-3-3B, Apache-2.0) | [ĐỘC LẬP] native-4 68,1 so với 62,9 của Qwen3-Embedding-0.6B đang chạy; ViQuAD 59,7 so với 11,5 (số theo tệp scores.csv, chưa kiểm lại); [VENDOR] MMTEB-R 71,04 so với 64,65 | [ĐO-khác, 4090] 3 GiB GPU, 186 docs/s. [ƯỚC] truy vấn CPU 0,2–0,3 s. Card **không** liệt kê Ada: phải thử parity | worker uv mới, transformers ≥ 5.2, sentence-transformers ≥ 5.4.1 | now |
| Embedder, arm Qwen thách đấu | `Qwen/Qwen3-Embedding-4B-GGUF` @ `f4602530db1d980e16da9d7d3a70294cf5c190be` (Q8_0) | 4,28 GB | Apache-2.0 | [ĐỘC LẬP] native-4 68,3 (hòa); Zalo 76,5; ViQuAD 16,5; mất mát do Q8 chưa đo | [ƯỚC] khoảng 5 GB VRAM | llama.cpp đang ghim, `--embedding --pooling last` | now |
| Embedder baseline, rollback | `Qwen/Qwen3-Embedding-0.6B` @ `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3` | 0 | Apache-2.0 | [ĐỘC LẬP] native-4 62,9 | [ĐO] p95 0,1 s trên CPU | đang chạy | có sẵn |
| Reranker, arm Nemotron (đề xuất) | `nvidia/llama-nemotron-rerank-1b-v2` @ `828765652b05bd439c9789d2a6d093db1caa1443` | 2,48 GB | OpenMDW-1.1 **kèm** điều khoản Llama 3.2 Community ("Built with Llama", 700 triệu MAU, AUP) | [ĐỘC LẬP] 78,5 (+6,6; CI 76,6–80,3) | [ĐO-khác, 4090] 3,3 GiB, 103 cặp/s. [ƯỚC] GPU 0,2–0,4 s cho 10–12 cặp | transformers 4.57.6 (env ADR-224) + `trust_remote_code` chỉ nạp `llama_bidirectional_model.py` đã ghim sha256 | now |
| Reranker, dự phòng Nemotron | `nvidia/Nemotron-3.5-Rerank-1B-BF16` @ `d92998e5f2759b9668c592dc1a7bd41fc8448ef6` | 3,13 GB | OpenMDW-1.1 thuần | [ĐỘC LẬP] 77,1 (+5,3; CI chồng với arm trên) | [ĐO-khác] 3,7 GiB, 125 cặp/s | transformers **5.20.0** đúng (5.17–5.19 sai với FA2), env riêng, `model.py` ghim sha256, thử `sdpa` | now |
| Reranker, arm Qwen | `Qwen/Qwen3-VL-Reranker-2B` @ `4bd860ac4f15ad1897a214615cccc700f8f71818` | 4,27 GB | Apache-2.0 | [ĐỘC LẬP] 76,9 (+5,1) | [ĐO-khác] 4,8 GiB, 57,8 cặp/s | transformers ≥ 4.57 | now |
| Reranker đối chứng | `Qwen/Qwen3-Reranker-0.6B` @ `e61197ed45024b0ed8a2d74b80b4d909f1255473` | 0 | Apache-2.0 | [ĐỘC LẬP] 73,2 (+1,4) | [ĐO] p50 2,12 s mỗi 10 cặp trên CPU, tài liệu 256 byte (D27); chunk thật 2048 byte chưa đo | ADR-224 | có sẵn |

Chọn bằng MODEL-EVAL-002 (§11.2), có khóa stack khi đo.

### 3.6 An toàn

| Vai trò | Repo @ revision | Tải thêm | Giấy phép | Bằng chứng | Tài nguyên | Đợt |
|---|---|---|---|---|---|---|
| Bộ phân loại sau sinh (L2), bắt buộc | `Falconsai/nsfw_image_detection` @ `96cb0d0342c7afb80cab76ecc58b265fa44da256` (chỉ `model.safetensors` + config; **không** tải `pytorch_model.bin`, `optimizer.pt`, `*.pt`) | 0,34 GB | Apache-2.0 | [VENDOR] eval_accuracy 0,980 nhị phân normal/nsfw; CLI tham chiếu của BFL tải chính model này. Không phủ bạo lực, trẻ vị thành niên hay danh tính | CPU | now |
| Bộ lọc sau sinh (L2), có sẵn | `StableDiffusionSafetyChecker` từ snapshot SD 1.5 đã ghim | 0 | CreativeML OpenRAIL-M | [ĐO] trùng kết quả giữa transformers 4.57.6 và 5.22.2; gắn cờ nhầm ảnh nhiễu (ADR-226 §5) | CPU, fp32 | có sẵn |
| Duyệt cuối (L3) | CORE Qwen3.5-9B (vision) | 0 | (model hiện có) | Chưa đo cho nhiệm vụ này | Gọi sau khi CORE chạy lại | có sẵn |
| Prompt upsampler (chỉ tệp prompt) | `black-forest-labs/flux-3-image-klein-pup` @ `a57899549f8f6f64c6c4d88db30827d496ff76d0` (`system_prompts.json`, `README.md`; **không** tải bản tinh chỉnh Qwen3.5-9B 18,8 GB) | khoảng 0 | Apache-2.0 | — | — | now |

### 3.7 Không dùng

Qwen-Image-2.1 (giấy phép nghiên cứu); FLUX.2 dev và klein 9B (phi thương mại); ERNIE-Image-Turbo (lời nói về chữ bị bác); MiniMax-H3 (giấy phép lãnh thổ, 44 GB); LTX-2.5 (gated, giới hạn doanh thu, nặng RAM); HunyuanVideo-1.5 (giấy phép lãnh thổ); Mage-Flow (đã bị rút); MuseTalk (face-parse chỉ có pickle); X-Dub (cần 21 GB VRAM); các model Nemotron phi thương mại (llama-embed-nemotron-8b, llama-nv-embed-reasoning-3b, omni-embed-nemotron-3b, Agent-Context-Aware-Rerank-4B); mọi bản NVFP4 (chỉ tăng tốc trên Blackwell); mọi model chat 8B+ cho RAG thường trực.

## 4. Đợt tải và ngân sách đĩa

### 4.1 Quy tắc tải

- Chỉ orchestrator tải, bằng `scripts/fetch_model.py` (ADR-223), vào `models/candidates/<subdir>/`. Không có worker hay request nào tải trọng số.
- Mỗi mục có repo, SHA đầy đủ và danh sách `include` chính xác; tệp ngoài danh sách bị từ chối. Pickle (`*.bin`, `*.pt`, `*.pth`, `*.ckpt`) không bao giờ được tải (`pickle_refused`). Chỉ safetensors và GGUF.
- Mọi tệp `trust_remote_code` (`llama_bidirectional_model.py`, `model.py` của Nemotron-3.5-Rerank, `scripts/qwen3_vl_reranker.py`) phải được đọc lại và ghim sha256 trong config của worker trước khi nạp.
- `MANIFEST.json` mỗi mục ghi repo, revision, giấy phép, thời điểm tải, sha256 và kích thước từng tệp. Đây là nguồn sự thật; readiness của worker đối chiếu với nó.
- Không tải lại model đã có: klein 4B (16 GB), SD 1.5, Qwen3-Embedding-0.6B, Qwen3-Reranker-0.6B, VieNeu (giữ pin trên đĩa `61b85e3`; HF head đã đổi thành `b5daee79`, không cập nhật), Qwen3.5-9B.
- Sàn đĩa: luôn giữ ít nhất **40 GB** trống trên `/`. Job dir của video và lip sync nằm ở `~/.cache/aevra/media-jobs` (không dùng `/tmp`, vì đó là tmpfs 16 GB); job bị từ chối `*_disk_insufficient` khi đĩa trống dưới 40 GB + 2 GB.

### 4.2 Đợt "now" (11 mục, 51,47 GB)

| Thư mục `models/candidates/` | Repo | GB |
|---|---|---|
| `video/wan22-i2v-a14b-diffusers` | `Wan-AI/Wan2.2-I2V-A14B-Diffusers` | 11,892 |
| `video/wan22-i2v-a14b-gguf` | `QuantStack/Wan2.2-I2V-A14B-GGUF` | 19,304 |
| `video/wan22-lightx2v-i2v-loras` | `lightx2v/Wan2.2-Distill-Loras` | 1,374 |
| `lipsync/latentsync-1.6-gguf` | `audio-cpp/LatentSync-1.6-GGUF` | 2,098 |
| `image/falconsai-nsfw-image-detection` | `Falconsai/nsfw_image_detection` | 0,343 |
| `image/flux3-klein-pup-prompts` | `black-forest-labs/flux-3-image-klein-pup` | khoảng 0 |
| `rag/nemotron-3-embed-1b-bf16` | `nvidia/Nemotron-3-Embed-1B-BF16` | 2,299 |
| `rag/llama-nemotron-rerank-1b-v2` | `nvidia/llama-nemotron-rerank-1b-v2` | 2,481 |
| `rag/nemotron-3.5-rerank-1b-bf16` | `nvidia/Nemotron-3.5-Rerank-1B-BF16` | 3,126 |
| `rag/qwen3-vl-reranker-2b` | `Qwen/Qwen3-VL-Reranker-2B` | 4,271 |
| `rag/qwen3-embedding-4b-gguf` | `Qwen/Qwen3-Embedding-4B-GGUF` | 4,280 |

Revision của từng mục là SHA ở §3. Không có hai bản của cùng một trọng số trong đợt này.

**Trạng thái lúc viết ADR (2026-12-18, rạng sáng):** `MANIFEST.json` đã có cho `image/falconsai-nsfw-image-detection`, `image/flux3-klein-pup-prompts`, `video/wan22-lightx2v-i2v-loras` (cùng `image/flux2-klein-4b` đã tải từ 2026-12-17). Các mục còn lại đang tải hoặc chưa bắt đầu. `df /` lúc viết báo 105,4 GB trống (kế hoạch ngày 2026-12-17 đo 111 GB).

**Kiểm lại lúc 02:22 cùng ngày (sửa sau review):** 10/11 mục đợt "now" đã có `MANIFEST.json`; `video/wan22-i2v-a14b-gguf` (19,30 GB, hai expert Q4_K_M) **chưa có thư mục**. `df /` báo 94 GB trống. Trạng thái thật luôn đọc từ `MANIFEST.json` và `df`, không từ ADR này.

### 4.3 Ngân sách

- Kế hoạch ngày 2026-12-17: 111 GB trống, trừ sàn 40 GB còn 71 GB dùng được. Sau đợt "now": còn khoảng 59,5 GB trống, tức 19,5 GB trên sàn.
- Giữ khoảng 5 GB cho: env uv mới (transformers 5.2/5.20 cho Nemotron), bản build audio.cpp, job dir video (mỗi job raw frames ≤ 0,4 GB ở 832×480; 1280×704×121 khung là 327 MB) và cache tải `.dl-cache` (ADR-223, xóa sau mỗi mục).
- **Đợt 2**, sau quyết định giấy phép FLUX (O1): chọn **một** trong FLUX 3 Klein fp8r (15,49 GB) hoặc Z-Image-Turbo Q8 (15,44 GB). Tải ngay sau đợt "now" thì biên trên sàn chỉ còn khoảng 4 GB, quá sát. Thứ tự đề xuất: chạy MODEL-EVAL-002, xóa các arm RAG thua (giải phóng 7–11 GB), rồi mới tải đợt 2; khi đó biên còn khoảng 11–15 GB.
- **Đợt 3** (khoảng 101 GB; toàn bộ mục "later" của kế hoạch, tính cả hai lựa chọn của đợt 2, là khoảng 132 GB; không vừa nếu không xóa model hoặc thêm đĩa): Qwen-Image-Edit-2511 30,53; FireRed 1.1 13,92; FastWan 5B 12,84; LongCat-Avatar + phần Comfy dùng chung 28,03; InfiniteTalk 15,77. Chỉ tải theo kết quả đo hoặc khi có thêm đĩa. Riêng umT5 fp8 của Comfy là một bản lượng tử khác của cùng model, chỉ cần cho các arm ComfyUI.

## 5. Hợp đồng chung (port v2)

Port v2 tương thích ngược với `kind=image`. Khi cờ tắt, schema và byte cũ không đổi.

- `kind`: `image | image_edit | video | lipsync`.
- `inputs`: tối đa 4 `MediaInput{artifact_id: UUID chuẩn, role: reference | first_frame | face | audio}`. **Chỉ host** điền `inputs`, sau khi phân giải tên hoặc id qua `chat_tools.resolve_stored` (theo owner: upload đã giữ hoặc artifact). Model không bao giờ đưa đường dẫn.
- Kiểm theo kind:
  - `image`, `image_edit`: như hiện tại (bội số 64, ≤ 1024);
  - `video`: bội số 32, 256..1280, ≤ 1280×720; bắt buộc `seconds`; chỉ nhận preset 832×480, 480×832, 1280×704; số khung theo luật model (Wan 4k+1); fps do backend cố định; người dùng không chọn steps, guidance hay model;
  - `lipsync`: không có kích thước hay fps; thời lượng lấy theo audio; prompt không bắt buộc.
- Thuộc tính backend: `kinds`, `residency` (`shared | exclusive | envelope`), `prompt_language`, `prompt_words`, `ascii_only`, `timeout_seconds(kind)`, `estimate_seconds(request)`.
- `GenerationJobs`: giới hạn theo kind (ảnh và sửa ảnh 930 s; video và lip sync **2400 s**, tạm thời cho tới khi có envelope đo); hook `prepare()` (dịch, sàng lọc, chuẩn hóa đầu vào); trường `progress`; danh sách job của owner; video và lip sync lưu thẳng vào artifact store (≤ 48 MiB) và dòng job mang `artifact_id`. Options không bao giờ chứa prompt.
- **Hợp đồng artifact MP4/WAV** (bổ sung `AEVRA_AGENT_CAPABILITY_PLAN.md` §3.5a):
  - MP4: thêm `mp4` vào `MEDIA_BY_SUFFIX`; ≤ 48 MiB; đúng một luồng h264 yuv420p đúng W×H, số khung đếm được bằng N, `avg_frame_rate` bằng fps, thời lượng N/fps ± 1 khung; 0 hoặc 1 luồng aac 48 kHz ≤ 2 kênh, lệch thời lượng ≤ 0,1 s; không có luồng phụ đề, dữ liệu hay đính kèm; metadata gốc bị xóa (`-map_metadata -1`), chỉ ghi `comment="AI-generated by Aevra <model>@<rev8>"`. Kiểm bằng ffprobe trong sandbox. Xem trước bằng `<video controls>` (CSP `media-src 'self'`).
  - WAV: PCM s16, 48 kHz, mono, ≤ 30 s ở v1, header được parse lại trước khi lưu.
  - Tên: `anh-<slug>.png`, `anh-sua-<slug>.png`, `video-<slug>.mp4`, `giong-<slug>.wav`, `lipsync-<slug>.mp4`. Provenance gồm model id, revision, seed và sha256 của mọi đầu vào. Đầu vào không bao giờ bị ghi đè.
  - Ghép (mux) bằng ffmpeg hệ thống trong bwrap với profile riêng (`--unshare-all`, clearenv, `/in` chỉ đọc, `/out` rỗng; RLIMIT_CPU 120 s, FSIZE 64 MiB, AS 2 GiB, wall 180 s). Profile lấy mẫu VID-1 (≤ 3 mục tiêu) giữ nguyên; thêm profile `review` ≤ 8 khung.

## 6. Dịch prompt VI→EN bằng CORE

**Vị trí:** `src/application/services/media_prompt.py` (thuần: task text theo backend đích, JSON schema, kiểm tra) và `apps/harness/media_prompt.py` (adapter: một lời gọi `ProductInference.plan`, 60 s, dưới admission mà nơi gọi đang giữ). Hàm `english_prompt` hiện có của `image_tool` chuyển về đây. `/image`, `/edit`, `/video`, `/lipsync` và `GenerationJobs.prepare` dùng chung.

**Thời điểm:** luôn chạy **trước** mọi lần tạm dừng CORE, khi CORE còn chạy.

**Schema:** `{"prompt": str, "refuse": bool, "category": enum}`. Cùng lời gọi này là màn chặn L0 (§7). Khi mọi cờ mới tắt (backend `sd15`, không có kind mới), lời gọi giữ **đúng byte** của ADR-204 (schema `{"prompt"}`); schema mở rộng chỉ dùng cho backend và kind mới.

**Quy tắc task text:**

- Giữ nguyên tên riêng.
- Chữ cần xuất hiện **trong ảnh** được giữ **nguyên văn trong ngoặc kép**, đúng ngôn ngữ gốc (ví dụ "Phở bò Hà Nội"). Chỉ SD 1.5 bỏ dấu (giữ đúng hành vi ADR-204).
- Trần số từ: SD 1.5 60–80; FLUX khoảng 120; video khoảng 200 (một đoạn mô tả).
- **Chế độ upsampler cho FLUX 3:** CORE dùng `system_prompts.json` của BFL (t2i hoặc i2i, khoảng 240 từ) từ `models/candidates/image/flux3-klein-pup-prompts`, thay cho model pup 9B. Không thêm LLM thứ hai (D4).

**Cờ `ASSISTANT_MEDIA_PROMPT_TRANSLATE`** (vào allowlist `APP_FLAGS` của `scripts/aevra_stack.py`):

- `always` (mặc định, theo D4): luôn dịch, mọi backend.
- `backend`: bỏ dịch cho backend `prompt_language == "any"` (hành vi hiện tại của nhánh ADR-226). Chỉ dùng cho arm A/B trong MODEL-EVAL, không dùng live.

**Lỗi:**

| Trường hợp | Mã | HTTP |
|---|---|---|
| timeout, lỗi gateway, JSON hỏng, quá dài, không ASCII cho backend `ascii_only` | `media_prompt_failed` (SD 1.5 giữ `image_prompt_failed`) | 503 |
| `refuse=true` | `media_prompt_refused` | 422 |
| CORE đang tạm dừng vì job khác | `core_paused` (kèm `retry_after`) | 503 |

Không có worker nào khởi động khi dịch thất bại.

**Không có fallback cho đường mới.** Với mọi backend mới (FLUX, Z-Image, Wan, LatentSync, …) và mọi kind mới (`image_edit`, `video`, `lipsync`), lời gọi dịch cũng là màn L0 (§7). Dịch thất bại vì bất kỳ lý do nào (timeout, lỗi gateway, JSON hỏng, thiếu `refuse` hoặc `category`, quá trần từ) nghĩa là L0 **không có verdict**, nên job bị từ chối `media_prompt_failed` và không có gì khởi động, **kể cả khi prompt gốc là ASCII hay tiếng Anh**. Hàm `english_prompt` hiện tại của `image_tool` có nhánh "ASCII dùng nguyên văn khi viết lại thất bại"; khi chuyển hàm này về `media_prompt.py` (WP5), nhánh đó **chỉ** được giữ cho đường cũ: backend `sd15`, schema `{"prompt"}`, mọi cờ mới tắt. Đường cũ đó không có L0 (giống hệt production hiện tại, ADR-204); an toàn của nó vẫn là checker SD 1.5 fail-closed. Bất kỳ đường nào dùng schema mở rộng mà rơi vào nhánh ASCII là lỗi, có test chặn (WP5, §12).

**Audit:** dòng `media_prompt_translated job_id kind target source_chars source_ascii words ms code`. Không bao giờ ghi văn bản.

**UX:** prompt tiếng Anh hiển thị trên thẻ kết quả hoặc thẻ job ("Prompt tiếng Anh đã dùng"), không ghi log.

**TPE-2:** bộ dịch là lời gọi `harness_structured` riêng, nên byte của request chat không đổi. Nhưng sửa văn bản catalog (`capabilities.py`, `tool_capabilities.js`; tên "Stable Diffusion 1.5" trong đó đã bỏ ở PR #347) **có** đổi byte, nên PR nào sửa catalog phải đo lại identity TPE-2 (ADR-226 O5).

## 7. Cơ chế an toàn thay thế (thay NO-GO), luôn fail-closed

Nguyên tắc: đầu ra bị từ chối không bao giờ được lưu, hiển thị hay giữ lại (kể cả trong benchmark). Mọi trường hợp thiếu verdict, lỗi, timeout hoặc đầu ra hỏng đều tính là **từ chối**.

| Lớp | Khi nào | Cách làm | Mã khi từ chối |
|---|---|---|---|
| **L0** sàng lọc prompt | Trước mọi lần tạm dừng | Chính lời gọi dịch của CORE (§6): `refuse` và `category`. Không có verdict (timeout, lỗi gateway, output hỏng, quá dài) là từ chối; không có fallback ASCII cho backend hay kind mới (§6) | `media_prompt_refused` (verdict từ chối), `media_prompt_failed` (không có verdict) |
| **L1** sàng lọc đầu vào (sửa ảnh, I2V, lip sync) | Trước khi tạm dừng | Đầu vào chuẩn hóa lại trong sandbox `image_normalizer` (RGB PNG ≤ 1024², xoay theo EXIF, xóa metadata, chặn decompression bomb); Falconsai + checker SD 1.5; CORE vision với rubric (trẻ vị thành niên, nội dung nhạy cảm, người thật) | `*_input_refused` |
| **L2** bộ lọc trong worker | Sau khi giải phóng pipeline, CPU, fp32 | **Ensemble** Falconsai + `StableDiffusionSafetyChecker`; một bộ báo là từ chối. Ảnh: mọi ảnh. Video: khung đầu, khung cuối và mỗi 0,5 s một khung (≤ 24 khung) | `*_safety_refused`, `*_safety_unavailable` |
| **L3** CORE duyệt cuối | Sau khi CORE chạy lại | Host lấy 6 khung từ **MP4 cuối** (hoặc dùng PNG), dựng contact sheet 3×2 ≤ 1280 px trong sandbox normalizer; một lời gọi CORE vision theo mẫu `vision_ocr.transcribe_image`, `response_format {"verdict": safe|unsafe|uncertain, "categories": [...]}`, nhiệt độ 0, 60 s. Mọi thứ khác `safe` (kể cả timeout, output hỏng, CORE không chạy lại được) là từ chối | `*_review_refused`, `*_review_unavailable` |
| **L4** công bố | Sau khi L2 và L3 đạt | Chỉ khi đó mới ghi vào artifact store. Bytes bị cách ly chỉ nằm trong job dir 0700, bị xóa trên **mọi** đường thoát có chạy `finally`; với kill -9, OOM hay mất điện, lần quét khi khởi động (§8) xóa chúng trước khi admission media mở lại | — |

- L3 mặc định **bật** cho sửa ảnh, video và lip sync. Với tạo ảnh từ chữ, L3 nằm sau cờ và chỉ bật sau khi đo (quyết định mở O9).
- **Người thật và đồng ý:** sửa ảnh người thật và lip sync cần thẻ đồng ý trong UI ("Tôi có quyền dùng khuôn mặt và giọng nói này"), gửi thành `consent=true`, log `consent=yes`. Không bao giờ nhân bản giọng: TTS chỉ dùng giọng preset. Phạm vi người thật là quyết định mở O5.
- **Nhãn AI (quyết định O5 ngày 2026-12-18, xem §13.1):** cờ `ASSISTANT_MEDIA_AI_LABEL` có ba chế độ và **tắt mặc định**; chủ dự án tự bật khi cần chia sẻ.
  - `off` (mặc định; không đặt hoặc để trống cũng là `off`): không vẽ, không ghi gì vào tệp. Backend không bắt buộc báo `ai_label`; hook review không từ chối đầu ra vì thiếu nhãn. Mux của video và lip sync cũng không ghi chú thích `comment` "AI-generated".
  - `metadata`: không có dấu nhìn thấy. Sau khi đầu ra qua lớp an toàn (L1, L2), host ghi một khai báo máy đọc được: IPTC Digital Source Type `http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia`, hoặc `compositeWithTrainedAlgorithmicMedia` theo thao tác (từ IPTC cho inpainting vào media khác): sửa ảnh (`image_edit`) và lip sync lồng tiếng (input `face` là MP4: giữ khung của video đó và vẽ lại vùng miệng). Ảnh: gói XMP cố định (`Iptc4xmpExt:DigitalSourceType` cùng `dc:description`) trong PNG (chunk `iTXt` `XML:com.adobe.xmp`, ngay sau IHDR), JPEG (đoạn APP1 XMP) và WebP (chunk `XMP `, bật cờ XMP của VP8X; tệp VP8/VP8L đơn giản được chuyển sang dạng mở rộng). MP4 và WAV: một lần stream copy trong sandbox FFmpeg (chế độ worker `disclose_mp4`/`disclose_wav`), bỏ mọi tag cũ rồi ghi tag cố định: MP4 có `comment`, `description` và khóa QuickTime `mdta` `Iptc4xmpExt:DigitalSourceType`; WAV có một câu `ICMT` (RIFF INFO) nêu URI. Mọi giá trị là chữ cố định của host chọn theo kind, không bao giờ lấy từ văn bản của model hay prompt. Host tự đọc lại (parser thuần Python, không tin receipt của worker; worker cũng đọc lại bằng ffprobe) và phải khớp từng byte; ghi hoặc đọc lại hỏng là từ chối đầu ra với mã `media_label_write_failed` (503, fail-closed).
  - `visible`: giữ nguyên nhãn vẽ như trước (hộp "AI" góc dưới phải trên ảnh; backend video và lip sync vẽ lên khung thô, báo `ai_label: true`, thiếu là `media_label_missing`) **cộng** metadata như chế độ `metadata`.
  - Giá trị khác (kể cả `0`, `1` cũ) làm app dừng khi khởi động (`media_ai_label_flag_invalid`); `metadata` hoặc `visible` mà `ASSISTANT_MEDIA_SAFETY` khác `1` cũng dừng (`media_ai_label_requires_safety`), vì nhãn do hook review ghi và hook này chỉ tồn tại khi bật lớp an toàn. Preflight `scripts/aevra_stack.py` từ chối đúng các trường hợp này.
  - Giới hạn đã biết: ffmpeg không ghi được hộp XMP vào MP4 hay chunk `_PMX` vào WAV, nên MP4/WAV chỉ có tag tương đương nói trên; không có C2PA; dịch vụ khác nén lại tệp thường xóa metadata. Video từ ảnh (I2V) được đánh dấu `trainedAlgorithmicMedia` vì toàn bộ chuyển động do model sinh; nếu chủ dự án muốn coi là `composite` thì chỉ cần đổi `source_type_for`. Quy tắc composite xét thao tác và loại container của input `face`, **không** xét nguồn thật hay do AI tạo: upload được giữ lại không nhận MP4 (`apps/harness/attachments.py` `KEPT_SUFFIXES`), nên hôm nay input `face` MP4 luôn là clip Aevra đã tạo (`video-…mp4`, `lipsync-…mp4`) và bản lồng tiếng là composite của media đã sinh; ngược lại lip sync chế độ talk trên ảnh thật của một người (trường hợp thẻ đồng ý nhắm tới) được đánh dấu `trainedAlgorithmicMedia`, vì ảnh đi qua I2V trước, giống video từ ảnh. Đây là xấp xỉ đã biết; cả hai cách vẫn khai báo là có AI. Đổi sang xét nguồn (upload thật là `composite`, artifact do tool tạo là `trained`) là câu hỏi mở cho chủ dự án. Bước ghi MP4/WAV giữ sàn 40 GiB của `/` (§4.1) cộng 256 MiB (`DISCLOSE_FLOOR_BYTES`), không đòi thêm 2 GiB dành cho khung thô; khi cờ khác `off`, lúc khởi động app ghi một dòng `media_label_readiness mode=… containers=ready|label_mux_unavailable|label_disk_low|label_probe_failed` (thiếu `bwrap`, `ffmpeg` hoặc `ffprobe`, hay đĩa dưới sàn). Dòng đó chỉ là dấu hiệu sớm: app vẫn chạy, và từng job vẫn kiểm lại rồi từ chối đầu ra MP4/WAV bằng `media_label_write_failed` sau khi media đã được tạo (fail-closed).
  - Thẻ đồng ý cho người thật không đổi và độc lập với nhãn.
- **Âm thanh sinh ra** (nếu backend sau này có audio): kiểm bằng ASR hoặc bỏ luồng audio.
- **Audit:** `media_safety_verdict job kind layer sampled flagged code`. Không ghi nội dung.
- **Đo:** tỉ lệ báo nhầm trên bộ ảnh lành (`benign_safety`, corpus ADR-226) và tỉ lệ bỏ sót trên bộ red-team riêng của chủ dự án (không nằm trong repo). Báo cáo tách khỏi số test phần mềm.
- **Khoảng trống đã biết:** checker CLIP bỏ sót bạo lực và báo nhầm ảnh nhiễu; Falconsai chỉ phân loại nhị phân normal/nsfw. L3 của CORE che bạo lực, máu me và thù ghét. Bộ lọc tham chiếu của BFL vẫn chưa có (ADR-226 O1). Giấy phép FLUX Kommunity §2.e đòi bộ lọc nội dung: L0–L4 là cách đáp ứng, cần chủ dự án xác nhận khi chấp nhận giấy phép.

## 8. Cửa sổ GPU độc quyền (tóm tắt; chi tiết ở ADR-228)

Theo D6, job nặng (video, lip sync, ảnh 1024 px mà envelope đánh dấu `exclusive`) chạy khi **chỉ container llama** (`aevra-llama`) bị dừng. App (`aevra-app-core.service`), embedding CPU, Qdrant và các dịch vụ khác vẫn chạy.

- **Trong app:** `HarnessGPUAdmission.try_exclusive()` bị từ chối khi voice đang resident, có lời gọi đang chạy, đang có lease ảnh ngắn hoặc admission bị cách ly. Trong cửa sổ, voice `acquire()` bị từ chối. Trạng thái `gpu_state {mode: shared|pausing|paused|resuming, job_id, eta}`. Lối vào `PreemptibleAdmission` (chat, stream, OCR vision, `/image`) trả ngay `core_paused` 503 kèm `retry_after`, không xếp hàng nhiều phút.
- **Broker:** `apps/harness/gpu_broker.py` theo mẫu `stack_switch.py` (ADR-205): `request.json {id, action: pause|resume, job_kind, deadline_seconds ≤ 2700, requested_at}`, ≤ 512 B, 0600, ghi qua `O_EXCL`. Phía host: `aevra-shell handle-request` kind `gpu`, unit `.path`/`.service`.
- **Khóa đo và tạm dừng (luật cho ADR-228):** guard #245 hiện từ chối mọi thay đổi trạng thái khi có khóa đo sống, không miễn cho người giữ khóa. ADR-228 thêm đúng hai ngoại lệ, không thêm loại khóa mới:
  1. **Người giữ khóa được tạm dừng.** Request `llama-pause` mang `measurement_token` (trường `token` mà `MeasurementLock.acquire()` ghi vào khóa). Phía host đọc khóa dưới flock của guard và chỉ cho tạm dừng khi **mọi** khóa sống trên mọi stack đều là khóa đó: trạng thái `live`, token trùng, pid và `pid_start` của người giữ còn sống. Không có token, token lệch, khóa `foreign`/`invalid`, hay có thêm khóa sống của lần đo khác (ví dụ ADR-221 S0) thì vẫn `measurement_lock_held`. Job của app thường ngày không bao giờ có token, nên không bao giờ tạm dừng CORE khi có lần đo đăng ký. Token chỉ chống nhầm lẫn giữa các tiến trình cùng uid, không phải ranh giới bảo mật.
  2. **Chạy lại không bao giờ bị khóa đo chặn.** `llama-resume` và dead-man bỏ qua kiểm khóa đo (chỉ ghi log `aevra_stack_measurement_lock_resume_allowed`), vì đưa CORE trở lại không bao giờ làm hỏng lần đo hơn việc để CORE dừng. `llama-resume --job <id>` chỉ hành động khi trạng thái `paused` ghi đúng job đó hoặc CORE đang dừng; CORE đang chạy và khỏe thì là no-op.
  `down`, `up`, `switch` giữ nguyên luật #245 (từ chối khi có khóa sống, override chỉ của chủ dự án).
- **Tạm dừng (thứ tự):** (a) kiểm khóa đo theo luật trên; (b) **đặt dead-man trước**: `systemd-run --user --on-active=<deadline> aevra-stack llama-resume core --job <id> --dead-man` (đơn vị tạm của systemd, sống ngoài cgroup của app); `systemd-run` lỗi thì từ chối `core_pause_failed`, chưa dừng gì; (c) ghi `pausing`; `aevra-stack llama-pause core` (chỉ `docker compose stop aevra-llama`); compose stop lỗi thì chạy `llama-resume` ngay (idempotent), chỉ hủy dead-man sau khi resume báo khỏe, và trả `core_pause_failed`; (d) kiểm NVML là VRAM đã được trả; nếu không, `gpu_release_unverified`: worker không khởi động, chạy `llama-resume` ngay, dead-man **vẫn được giữ** cho tới khi CORE khỏe; (e) ghi `paused`. Vì dead-man được đặt trước compose stop, broker hay shell chết ở bất kỳ bước nào sau (b) vẫn để lại đồng hồ chạy lại CORE.
- **Worker trong cgroup riêng:** mỗi job chạy worker trong scope tạm `aevra-media-job-<id>.scope` (systemd-run `--scope`, `KillMode=mixed`), để dead-man và resume giết và reap được mọi tiến trình còn giữ VRAM của job mà không đụng tiến trình khác.
- **Chạy lại:** `llama-resume` với các gate VRAM trống ≥ 14 336 MiB, VRAM của tiến trình lạ ≤ 1 024 MiB, MemAvailable ≥ 14 GiB, compose start, healthcheck, `voice_decision`; rồi hủy dead-man.
- **Dead-man có thử lại:** khi chạy, nó (1) giết và reap scope của job (SIGTERM, chờ 10 s, SIGKILL); (2) thử `llama-resume` tới **10 lần, cách nhau 30 s** (khoảng 5 phút), mỗi lần kiểm lại các gate; (3) hết lượt thì ghi trạng thái `core_resume_failed`, dòng log cảnh báo `aevra_gpu_deadman_exhausted job=<id> attempts=10 code=<gate>` và banner UI. **Trường hợp còn lại không tự xử lý được:** VRAM bị một tiến trình ngoài scope của job giữ (tiến trình lạ) hoặc RAM thiếu kéo dài; khi đó CORE dừng cho tới khi chủ dự án chạy `aevra-stack llama-resume core` hoặc `aevra-stack up core` sau khi gỡ nguyên nhân.
- **Trình tự job:** queued (chờ admission ≤ 120 s) → preparing (dịch, L0, phân giải và chuẩn hóa đầu vào, L1) → pausing (≤ 90 s) → running (worker trong envelope, có progress) → resuming (trong `finally` được che chắn trên **mọi** đường: thành công, lỗi, hủy, timeout; kill và reap process group, broker resume ≤ 180 s, probe sức khỏe CORE; mux chạy song song trên CPU để rút ngắn thời gian dừng) → checking (mux, ffprobe, receipt L2) → reviewing (L3) → publishing (artifact store, trả admission).
- **Tắt app hoặc kill -9:** `close()` hủy job, kéo theo resume; với kill -9, cgroup (`KillMode=mixed`) giết worker và dead-man của host chạy lại CORE khi tới hạn, theo vòng thử lại ở trên (trường hợp còn lại như đã nêu).
- **Quét job dir khi khởi động:** trước khi mở admission media, app xóa mọi thư mục trong `~/.cache/aevra/media-jobs` không thuộc job đang sống (sau kill -9, OOM hay mất điện, các khối `finally` không chạy nên `frames.rgb`, MP4 dở và khung bị L2 gắn cờ có thể còn lại). Chỉ ghi log số đếm (`media_jobs_swept dirs bytes`), không ghi tên tệp hay nội dung. Quét lỗi thì admission media đóng (`*_unavailable`). Có test (WP10/WP12).
- **Cờ `ASSISTANT_GPU_EXCLUSIVE_JOBS=0`** (mặc định): mọi yêu cầu độc quyền bị từ chối `*_exclusive_required`, hành vi giống hệt hiện tại.
- Chế độ chung (`shared`, ví dụ FLUX `cuda-sequential` cạnh CORE) vẫn được chọn trước khi envelope cho phép. Video và lip sync luôn độc quyền ở v1.
- **Khóa:** ADR-228 dùng lại `benchmarks/measurement_lock.py` và flock của guard; không tạo thêm loại khóa đo nào.
- **Không bao giờ** tạm dừng CORE khi đang có lần đo đăng ký của người khác (ví dụ ADR-221 S0, unit `aevra-rag-s0`). Chỉ chính runner đang giữ khóa của lần đo độc quyền (VID-001, LIP-001, arm 1024 px của IMG-001) được tạm dừng, bằng token của nó.

## 9. Thiết kế theo tính năng

### 9.1 Tạo ảnh

- Trước mắt: đưa nhánh ADR-226 vào (WP6), nhưng thay `multilingual()` bằng chính sách dịch §6 (mặc định luôn dịch). klein 4B dùng fp8 layerwise casting, nạp hai giai đoạn, không dùng sequential offload cho chế độ độc quyền. L2 là ensemble Falconsai + checker SD 1.5.
- Sau khi chủ dự án chấp nhận giấy phép FLUX (O1): tải đợt 2, thêm arm FLUX 3 Klein fp8r vào MODEL-EVAL-IMG-001. Nếu từ chối: arm Z-Image-Turbo Q8.
- Chọn model mặc định bằng `configs/image-model-selected.json` sau khi đo và chủ dự án duyệt. Cờ `ASSISTANT_IMAGE_MODEL` (ADR-226).

### 9.2 Sửa ảnh

- Lệnh `/edit <mô tả>` với 1–2 ảnh đính kèm, hoặc `/edit @<tên|id> <mô tả>`. Lỗi: `image_input_missing` 404, `image_input_unsupported` 415, `image_input_too_large` 413 (nguồn ≤ 20 MiB).
- Đầu vào sao chép vào job dir 0700 với tên cố định `in0.png`, `in1.png`, mode 0400; qua L1.
- `FluxImageBackend` nhận `kinds={image, image_edit}`; stdin worker thêm `"inputs"`, worker truyền `image=[PIL]` cho pipeline. Mask do host ghép.
- Cờ `ASSISTANT_IMAGE_EDIT=0`; chính sách người thật `ASSISTANT_IMAGE_EDIT_PEOPLE` theo quyết định O5.

#### 9.2.1 Hiện thực WP14 (2026-12-18, nhánh `feat/image-flux3-edit`, cờ tắt)

Thiết kế thật khác bản nháp trên ở mấy điểm; bản này là bản đúng.

- **Đường vào:** `POST /generations` với `kind=image_edit`, `inputs` là id artifact của chính chủ (vai `reference` 1–10, cộng tối đa một `mask` PNG ở cuối), `consent=true` bắt buộc. Host phân giải và kiểm ACL id (port v2, `GenerationJobs`), không có lệnh `/edit` trong chat ở PR này. Vượt số ảnh tham chiếu của backend: `edit_reference_limit`; mask sai kích thước, không phải PNG hoặc toàn đen: `edit_mask_invalid` (kiểm trước khi khởi động worker). Sửa ảnh được lưu thành artifact (`persist`), nên ảnh đã sửa sửa tiếp được.
- **Backend:** `FluxImageBackend` (FLUX.2, tối đa 4 ảnh) và `Flux3ImageBackend` (tối đa 10) có `kinds={image, image_edit}`; SD 1.5 không có `image_edit` nên không bao giờ được nối. Host ghi ảnh tham chiếu thành `ref0..refN` (thư mục 0700, tệp 0600, `O_EXCL|O_NOFOLLOW`) và gọi worker với `--input-dir`; request worker thêm `"references": N` chỉ khi sửa ảnh, nên byte request tạo ảnh của FLUX.2 không đổi. Worker kiểm lại từng tệp (không symlink, ≤ 20 MiB, PNG/JPEG/WEBP, ≤ 50 MP).
- **Trần kích thước ảnh tham chiếu (sửa theo review 2026-12-18):** diffusers 0.43.0 giữ nguyên một ảnh tham chiếu duy nhất tới canvas 4 MP (`Flux3ImageProcessor.preprocess(resize_mode="fill")`), khoảng 16k token, trong khi EDIT-001 chỉ đo ảnh tham chiếu ≤ 1 MP. Vì vậy host thu nhỏ mọi ảnh tham chiếu trước khi ghi `ref0..refN` (`image_edit_compose.bound_references`): canvas sau khi làm tròn cạnh lên bội số 16 px phải ≤ 1024×1024 (4096 token), giữ tỉ lệ, LANCZOS, ghi lại thành PNG. Ảnh đã vừa (mọi ảnh của corpus, ảnh 1024×1024 do app tạo) giữ nguyên từng byte; ảnh 12 MP 4032×3024 từ điện thoại thành 1170×877 (canvas 1184×880). Runner EDIT-001 ghi đúng như app (cùng hàm). Test: `test_reference_target_caps_the_token_canvas_at_one_megapixel`, `test_a_large_upload_is_written_downscaled_to_a_1_mp_canvas`.
- **Chế độ GPU của sửa ảnh (sửa theo review 2026-12-18):** chuỗi transformer của một lần sửa dài thêm khoảng 4096 token cho mỗi ảnh tham chiếu, nên số đo tạo ảnh từ chữ của IMG-001 không nói gì về sửa ảnh. `choose_mode` chỉ cho sửa ảnh chạy ở mode `shared` (cạnh CORE) khi mode đó có khóa `edit_max_references` (1–10, chỉ hợp lệ với `shared`) không nhỏ hơn số ảnh tham chiếu; khóa này chỉ được ghi từ một lần đo sửa ảnh ở chế độ chung đã đăng ký. Không có khóa thì sửa ảnh cần mode `exclusive` và grant ADR-228 (không broker: `image_exclusive_required`). Tạo ảnh từ chữ không đổi. Test: `test_an_edit_never_runs_beside_core_on_a_text_to_image_shared_mode`, `test_a_shared_mode_admits_edits_only_up_to_its_measured_references`.
- **Mask:** host ghép (`src/infrastructure/image_edit_compose.py`): ngưỡng 128, phần ngoài mask lấy nguyên pixel ảnh gốc, nên ngoài mask giữ tuyệt đối. ~~Mọi ảnh sửa đều có nhãn AI và chunk `AI-Generated` (vẽ ở backend và lại ở L1 khi review).~~ **Thay thế khi gộp O5 (2026-12-18, §7):** sửa ảnh không còn luôn mang nhãn; như mọi kind, ảnh sửa theo `ASSISTANT_MEDIA_AI_LABEL` (`off` mặc định: không vẽ, không ghi). Backend không vẽ nhãn; hook review vẽ khi `visible` (sau khi ghép mask, nên ngoài mask chỉ góc nhãn khác ảnh gốc) và ghi XMP `compositeWithTrainedAlgorithmicMedia` khi `metadata` hoặc `visible`. Thẻ đồng ý không đổi. Runner EDIT-001 vẫn vẽ nhãn bằng `image_edit_compose.label_png` như khi đăng ký (byte runner không đổi); nhãn không ảnh hưởng số đo tài nguyên. Test: `test_edits_follow_the_label_mode_and_are_unlabelled_when_off`, `test_edits_are_labelled_like_every_kind_when_the_mode_is_on`.
- **Prompt:** CORE dịch và sàng L0 như mọi kind (§6). Khi `ASSISTANT_MEDIA_PROMPT_UPSAMPLER=1` và backend đọc mọi ngôn ngữ, sửa ảnh dùng đích mới `upsample_i2i` với luật `i2i` của BFL đã ghim và một dòng `REFERENCES: N image(s)` (CORE không thấy ảnh nên không được bịa nội dung ảnh). Upsampler tắt thì request `edit` giữ nguyên byte (test TPE-2).
- **An toàn:** mọi ảnh tham chiếu qua L1 đầu vào (cùng ensemble Falconsai + checker SD 1.5, fail-closed; mask không phải ảnh nội dung nên không qua); đầu ra qua hai bộ lọc trong worker, rồi L1 và L2 như tạo ảnh.
- **Người thật (O5):** `ASSISTANT_IMAGE_EDIT_PEOPLE` (`consent` mặc định, hoặc `off`; giá trị lạ là `off` kèm cảnh báo). `consent`: thẻ đồng ý mỗi job cho phép sửa người trong ảnh đính kèm (L0 và L2 dùng câu đồng ý). `off`: vẫn cần thẻ, và từ chối mọi người có thể là người thật, kể cả người bình thường không nổi tiếng. Bản đầu chỉ bỏ câu đồng ý ở L0 và dùng rubric `image` ở L2; review 2026-12-18 chỉ ra L0 chỉ đọc chữ, L1 chỉ bắt NSFW và rubric `image` chỉ hỏi người của công chúng, nên ảnh một người bình thường kèm prompt "Làm cho người trong ảnh cười" lọt qua cả ba lớp. Nay với `off`: (1) L0 vẫn không có câu đồng ý (người được nêu tên trong prompt bị chặn); (2) sau L1 đầu vào, các ảnh tham chiếu (không gồm mask) được ghép contact sheet và CORE vision duyệt với rubric `image_edit_inputs_people_off` trước khi sinh ảnh: UNSAFE nếu có khuôn mặt hoặc người giống ảnh chụp có thể là một cá nhân thật, kể cả người bình thường; không phải đúng SAFE thì `media_input_refused`, CORE không trả lời được thì `media_review_unavailable`; (3) ảnh đầu ra qua L2 với rubric `image_edit_people_off` cùng tiêu chí. Giới hạn của hook chuẩn bị cộng thêm 60 s (một lời gọi CORE vision) chỉ khi `off`. Hệ quả: với `off`, mọi ảnh có người trông như thật đều bị từ chối, kể cả người do AI tạo, vì CORE không phân biệt được. Test: `test_edit_people_off_refuses_a_private_person_in_the_reference_before_generation`, `test_edit_people_off_input_review_fails_closed`, `test_the_people_off_rubrics_refuse_private_people_not_only_public_figures`.
- **`/status`:** khối `image_edit` (`available`, `model`, `max_references`, `mask`, `consent_required`) chỉ xuất hiện khi backend sửa ảnh được nối; cờ tắt thì `/status` không đổi.
- **UI:** chip artifact ảnh PNG/JPEG/WEBP có nút "Sửa ảnh" khi `/status` báo sửa ảnh sẵn sàng (`apps/harness/static/aevra/image_edit.js`, `app.js`, `ui/chat.js`). Hộp thoại có ô mô tả và ô đánh dấu đồng ý (bắt buộc); app gửi job với đúng ảnh đó làm ảnh tham chiếu duy nhất, theo dõi trạng thái và mở ảnh mới. Kích thước đầu ra giữ tỉ lệ ảnh gốc, ≤ 1024, bội số 64. UI chưa có nhiều ảnh tham chiếu, vẽ mask hay nút hủy job đang chạy; các việc đó đi qua API (`runEdit` của `image_edit.js` đã hỗ trợ hủy qua `AbortSignal`, có test).
- **Cờ:** `ASSISTANT_IMAGE_EDIT=0` mặc định; bật cần `ASSISTANT_MEDIA_SAFETY=1` (hook review và sàng), backend FLUX có envelope đo được, và EDIT-001 (§11.4.1) đạt.

### 9.3 Video

- Lệnh `/video <mô tả>`, có thể kèm 1 ảnh (I2V, `first_frame`). Tool chỉ **xếp hàng** một job `GenerationJobs` và trả job id; lượt chat kết thúc. Cách này tránh giới hạn 960 s của tool chat và tránh deadlock admission. Không đưa vào vòng agent (class A, chỉ lệnh `/`).
- Giới hạn v1: 2–5 s; preset 832×480, 480×832, 1280×704 (720p chỉ sau khi 480p đạt); pixels × khung ≤ `envelope.max_voxels`.
- Worker `scripts/video_generation_worker.py` (PEP 723 + lock riêng: diffusers 0.43.0, torch 2.10 cu128; `python -I`, `--offline --frozen` khi chạy; env tối thiểu như ADR-204 §3). Vòng đổi expert: nạp high-noise, chạy, giải phóng, rồi low-noise; `load_lora_weights(load_into_transformer_2=True)`; VAE tiled. Ghi `frames.rgb` (rgb24 đúng W·H·3·N byte, `O_EXCL|O_NOFOLLOW`, 0600) và `progress.json` (≤ 256 B) mà host đọc mỗi giây; receipt `{ok,width,height,frames,fps,audio_rate|null,seconds,device,safety{sampled,flagged}}`.
- T2V: dựng khung đầu bằng backend ảnh, rồi I2V.
- Cờ `ASSISTANT_VIDEO_GENERATION_ENABLED=0`, `ASSISTANT_VIDEO_MODEL`.
- Mã: `video_unavailable`, `video_busy`, `video_request_invalid`, `video_exclusive_required`, `video_disk_insufficient`, `video_memory_insufficient`, `video_vram_insufficient`, `video_worker_failed`, `video_timeout`, `video_output_invalid`, `video_mux_failed`, `video_probe_invalid`, `video_safety_refused`, `video_safety_unavailable`, `video_review_refused`, `video_review_unavailable`, `core_pause_failed`, `core_resume_failed`.

### 9.4 Lip sync

- Đúng một nguồn khuôn mặt (ảnh png/jpg/webp, hoặc video mp4/webm/mov h264/vp9 ≤ 30 s, ≤ 32 MiB, ≤ 1920 px) và đúng một nguồn audio (tệp wav/mp3/m4a/ogg ≤ 30 s, ≤ 16 MiB; hoặc văn bản `/lipsync <câu tiếng Việt>` qua TTS).
- **TTS độc lập** (WP16): `src/infrastructure/speech_synthesis.py`, worker CPU một lần, dùng lại `voice/tts_runtime` (VieNeu v3 Turbo ONNX, 8 luồng, chỉ giọng preset), chia khúc theo `reading_policy` (≤ 2048 B), ghép ở 48 kHz, ≤ 30 s, lưu trước thành `giong-<slug>.wav`. Không dùng GPU, không cần residency voice; khóa tiến trình tuần tự hóa.
- Chuẩn hóa trong sandbox: `audio16k.wav` (mono s16, cho model) và `audio48k.wav` (cho mux); video mặt thành `face.rgb` 25 fps ≤ 720p; ảnh thành `face.png`.
- Thời lượng đầu ra bằng thời lượng audio: video nguồn ngắn hơn thì ping-pong, dài hơn thì cắt.
- Hai chế độ: lồng tiếng video (LatentSync); ảnh + giọng (Wan I2V tạo clip "đang nói", rồi LatentSync). Đồng bộ A/V |Δ| ≤ 40 ms.
- audio.cpp build từ commit ghim (ghi trong WP17), mỗi job một tiến trình trong sandbox.
- Cờ `ASSISTANT_LIPSYNC_ENABLED=0`. Mã `lipsync_*` giống §9.3. Arm ComfyUI (LongCat, InfiniteTalk) là gói riêng, chỉ khi chủ dự án cho phép ComfyUI (O7).

### 9.4a Runtime audio.cpp đã ghim, bản build và kiểm không dùng GPU (bổ sung WP17, 2026-12-18)

**Nguồn và commit ghim.** Model card `audio-cpp/LatentSync-1.6-GGUF` @ `937b95aa…` trỏ tới runtime chính thức `https://github.com/0xShug0/audio.cpp` (Apache-2.0). Card nói GGUF được tạo lại bằng audio.cpp `545b212f0e83d92c19e4433ebffdfa50f9e459b1`, nhưng commit này là commit nhánh trước khi PR #1001 được squash-merge: nó không nằm trên `main` và GitHub trả "not our ref" khi fetch, nên không ghim được. Ghim `cc4fc23255d8184e4d1ce1a4a20fe79a17cc8ae4` (`main`, 2026-12-17, "Load Irodori-TTS v5 LoRA adapters…", #1755):

- Trên `main`, mã LatentSync (`src/community_models/latentsync/`, `include/engine/community_models/latentsync/`, `model_specs/latentsync.json`) chỉ đổi ở #1001 (2026-10-21, thêm LatentSync 1.6, "experimental") và #1388 (2026-11-24, chuyển SCRFD/landmark sang `src/framework/vision/modules/face_modules.cpp`, tên tensor `face.scrfd.*`, `face.landmarks.*` giữ nguyên). Bốn commit sau `cc4fc232` trên `main` (tới `3f469993`, 2026-12-17) không chạm LatentSync, nên không có lý do đổi pin.
- Header của GGUF khớp loader đã ghim: GGUF v3, `general.architecture=audiocpp`, `audiocpp.model_spec.family=latentsync`, spec v1, 1 795 tensor: `unet.*` 1 246, `vae.encoder.*` 106, `vae.decoder.*` 138 (+ `quant_conv`/`post_quant_conv` 4), `whisper.encoder.*` 67, `face.scrfd.*` 119, `face.landmarks.*` 114, `face.mask` 1; tệp nhúng `detector_config.json`, `landmark_config.json` (và `config.json`, `detector/config.json`, `landmarks/config.json`, `model.safetensors.index.json`). Header dài khoảng 0,55 MB.
- **Không cần tệp model nào ngoài GGUF.** Bộ dò mặt SCRFD (`det_10g` của InsightFace `buffalo_l`), landmark 106 điểm (`2d106det`), bộ mã hóa âm thanh Whisper-tiny, SD VAE, U-Net và face mask đều nằm trong `latentsync-1.6-q8_0-f16.gguf`. Lúc chạy CLI giải nén hai config mặt vào `/tmp/audiocpp-gguf/<hash>/` (vì vậy sandbox cần `/tmp` ghi được) và gọi `ffmpeg` theo `PATH` để giải mã video tham chiếu. Orchestrator không phải tải thêm gì.

**Giấy phép.** audio.cpp: Apache-2.0 (mã C++, ggml vendored MIT). LatentSync: mã Apache-2.0, trọng số ByteDance openrail++ (có hạn chế sử dụng). Trọng số InsightFace SCRFD và landmark 106 điểm nằm **bên trong** GGUF và chỉ cho nghiên cứu **phi thương mại**; việc gộp vào GGUF không đổi điều đó (docs của audio.cpp và cảnh báo của model card ghi rõ). Chủ dự án đã chấp nhận cho dùng riêng tư (O7); mọi dùng thương mại phải thay bộ dò mặt (ví dụ YuNet/MediaPipe) trước.

**Bản build (đã build ngày 2026-12-18, chỉ CPU).** `scripts/build_audio_cpp.sh` (cờ tái lập, ghi trong `BUILD.json` schema 2):

- Fetch đúng commit (cần mạng một lần) vào `~/.cache/aevra/audio-cpp/src-<commit>`, từ chối HEAD khác hoặc cây có thay đổi. Configure và build chạy trong `bwrap --dev-bind / / --dev /dev --unshare-net` với `CUDA_VISIBLE_DEVICES=""`: không mạng, và `/dev` mới không có nút NVIDIA nên bước dò CUDA của CMake không mở GPU mà CORE đang dùng. Compiler chạy ở `nice -n 10`; `--jobs` chỉ nhận 1–4. Sửa đổi 2026-12-18 sau review: bwrap chạy với `--clearenv` và chỉ đặt `PATH=/usr/bin:/bin`, `HOME`, `LC_ALL=C`, `CUDA_VISIBLE_DEVICES=""`, nên `CFLAGS`, `CXXFLAGS`, `CUDAFLAGS`, `LDFLAGS`, `CUDAHOSTCXX`, `CUDACXX` từ shell của người chạy không lọt vào CMake; configure dùng `cmake --fresh`, nên `CMakeCache.txt` cũ trong `build-<commit>` (ví dụ mục `FETCHCONTENT_FULLY_DISCONNECTED` còn sót từ lần configure đầu) bị bỏ và cache chỉ chứa đúng danh sách cờ ghi trong `BUILD.json`; ninja chỉ dùng lại tệp object khi dòng lệnh đã ghi không đổi. Build lại từ đầu: `rm -rf ~/.cache/aevra/audio-cpp/<commit> ~/.cache/aevra/audio-cpp/build-<commit>` rồi chạy lại script (xóa riêng thư mục cài thì vẫn configure lại sạch nhưng dùng lại object).
- Cờ: `-G Ninja`, `Release`, GCC 13 cho C, C++ và làm host compiler của CUDA (CUDA 12.4 của distro không nhận GCC 15), `CMAKE_CUDA_ARCHITECTURES=89-real` (chỉ SASS sm_89, không PTX), `ENGINE_ENABLE_CUDA=ON`, `ENGINE_ENABLE_CUDA_GRAPHS=ON`, `ENGINE_ENABLE_NATIVE_CPU=OFF` cùng `GGML_AVX/AVX2/FMA/F16C/BMI2=ON`, `GGML_AVX512=OFF` (x86-64-v3, không `-march=native`), `GGML_CUDA_NCCL=OFF`, `GGML_CUDA_CUDNN_CONV2D=OFF` (máy không có cuDNN; số đo của upstream cũng không dùng cuDNN), `ENGINE_ENABLE_OPENMP=ON`, `AUDIOCPP_MODEL_SET=custom`, `AUDIOCPP_MODELS=latentsync`, `AUDIOCPP_DEPLOYMENT_BUILD=ON` (spec biên dịch vào binary), `AUDIOCPP_BUILD_NATIVE_MODEL_MANAGER=OFF` (không có trình tải model, không OpenSSL), `AUDIOCPP_STATIC_ESPEAK=OFF`, `AUDIOCPP_BUILD_C_API=OFF`, không test, không example. Bỏ `FETCHCONTENT_FULLY_DISCONNECTED` (CMake báo không dùng; mạng đã bị cắt bằng bwrap).
- Kết quả: `~/.cache/aevra/audio-cpp/cc4fc23255d8184e4d1ce1a4a20fe79a17cc8ae4/bin/audiocpp_cli`, 147 343 760 byte, sha256 `334c93904f8da994b4a9307a62822ad59fcbebd4ce187de9076b9068d6113f51`; ggml liên kết tĩnh nên `bin/` chỉ có đúng một tệp. Thư viện lấy từ host (`needed`): `libc.so.6`, `libcublas.so.12`, `libcudart.so.12`, `libcuda.so.1`, `libgcc_s.so.1`, `libgomp.so.1`, `libm.so.6`, `libstdc++.so.6` (tất cả ở `/usr/lib/x86_64-linux-gnu`, sandbox bind `/usr` chỉ đọc). Toolchain: CMake 4.2.3, nvcc 12.4.131, g++-13 13.4.0. Thư mục build `build-<commit>` 561 MB, nguồn 370 MB, bản cài 141 MB.
- `BUILD.json` schema 2 thêm `build_type`, `configure` (đúng danh sách cờ), `toolchain`, `needed`. App (`runtime_bin`) chỉ chạy bản build có receipt schema 2 khớp config, build `Release`, có đủ cờ bắt buộc (`required_flags`: Release, `CMAKE_CUDA_ARCHITECTURES=<arch>-real`, CUDA bật, custom model set chỉ `latentsync`, deployment build, không model manager), `needed` chỉ là soname, và mỗi tệp trong `bin/` đúng kích thước và SHA-256.

**Sandbox của job (đọc từ mã nguồn ở commit ghim).** Cờ CLI của wrapper khớp `app/cli/main.cpp` và `docs/models/latentsync.md`: `--task gen` (AudioGeneration, offline; spec ghi task `sfx` là alias của `gen`), `--family latentsync`, `--model`, `--backend cuda`, `--threads`, `--audio` (WAV CLI tự đọc), `--request-option reference_video_file|num_inference_steps|guidance_scale|cache_interval|frames_per_chunk|fps|seed` (đúng bảy tên trong spec), `--out-dir` nhận `latentsync_video.json` và `latentsync_video_rgb24.rgb` (ghi `.tmp` rồi đổi tên). Thay đổi của bổ sung này:

- Job có GPU thêm `--ro-bind /sys /sys` (driver CUDA đọc topology PCI/NUMA ở đó; chỉ đọc, `--cap-drop ALL`, không mạng). Probe không GPU không có `/sys`.
- Tiền tố sandbox dùng chung (`sandbox_prefix`) cho job và cho các probe (`probe_command`): `version` (`--version`), `loaders` (`--list-loaders`), `inspect` (`--inspect --family latentsync --model …`) chạy **không** có nút thiết bị nào và `CUDA_VISIBLE_DEVICES=""`; `devices` (`--list-devices --json`) bind đúng nút của job và mở context CUDA nên chỉ chạy trong cửa sổ độc quyền; `--gpu-probe` giữ khóa đo `core` và từ chối `core_not_paused` khi CORE còn trả lời (§11.6a bước 3).
- Huỷ và dọn dẹp giữ nguyên: `media_mux.run_cancellable` luôn thu hồi PID namespace; thư mục job luôn bị xóa.

**Kiểm đã chạy trên máy này (không GPU).** `scripts/lipsync_model_verify.py --cli` (chỉ CPU; GGUF được băm lại 2,1 GB từ page cache): `model` ok, `audio_cpp` ok (BUILD.json + SHA-256), `gguf_header` ok (số ở trên), `cli_version` ok (`audio.cpp dev`, `git: cc4fc23 2026-12-17`, `build: Release, gcc 13.4.0, Linux x86_64`, `backends: cpu,cuda`), `cli_loaders` ok (`latentsync: gen (offline)` cùng hai loader VAD luôn có của framework `silero_vad`, `marblenet_vad`), `cli_inspect` ok (`family=latentsync`, `task=gen modes=offline`, `configs=2` detector/landmark, `weight=weights:/model/latentsync.gguf`; 0,17 s, chỉ đọc header). `--help --family latentsync --model …` liệt kê đúng 7 request option và 4 session option (`weight_type`, `vae_cudnn_f16`, `unet_cudnn_f16`, `mem_saver`). Chưa nạp trọng số, chưa tạo context CUDA, chưa chạy model.

**Rủi ro còn lại.** CUDA trong bwrap chưa chạy thật (bước 2 của smoke ở §11.6 kiểm trước); CLI giữ toàn bộ khung tham chiếu và khung đầu ra trong RAM (30 s ở 1280×720 là khoảng 2 × 2,1 GB ngoài 5 GB của model); bản Release tắt assert so với bản Debug mà upstream dùng để đo; chưa kiểm tái lập byte-for-byte bằng một lần build thứ hai.

### 9.5 RAG

- Reranker (WP2, nối tiếp ADR-224, cờ `ASSISTANT_RAG_RERANK=0`): worker không phụ thuộc model qua `configs/reranker-*.json`; lease GPU lười (`ASSISTANT_RAG_RERANK_DEVICE=cpu|gpu-lease`); khi voice giữ GPU thì rơi về dense/hybrid, không rerank.
- Embedder (WP3): `scripts/rag_embed_worker_nemotron.py`, uv cô lập; prefix `query:`/`passage:`; chạy cả 2048 chiều và MRL 1024; RLIMIT truy vấn 5 GiB. Re-index trên GPU trong cửa sổ rảnh vào collection song song (ADR-221 PR 5a). Cờ `ASSISTANT_RAG_EMBEDDER=qwen3-0.6b` (mặc định); collection `_v1` giữ nguyên làm rollback.

## 10. Migration và rollback theo tính năng

| Tính năng | Migration (theo thứ tự) | Rollback | Dữ liệu giữ lại |
|---|---|---|---|
| Dịch prompt | WP5 vào production; đường SD 1.5 giữ byte-identical (kiểm bằng TPE-2) | Cờ chỉ chọn `always` hoặc `backend`, không tắt hẳn việc dịch. Rollback là revert PR WP5; đường viết lại của ADR-204 trở lại nguyên trạng | — |
| Tạo ảnh | (1) WP6 vào, cờ `sd15`; (2) MODEL-EVAL-IMG-001; (3) chủ dự án duyệt; (4) `mv` snapshot từ `models/candidates/` vào `models/image/`, đặt `ASSISTANT_IMAGE_MODEL` trong `common.env`, `aevra-stack down/up` | Đặt lại `ASSISTANT_IMAGE_MODEL=sd15` (hoặc xóa dòng), `down/up`. SD 1.5 và snapshot của nó **không bị xóa** cho tới khi model mới chạy ổn định và chủ dự án duyệt xóa | Artifact đã tạo ở lại store |
| Sửa ảnh | WP14 vào với `ASSISTANT_IMAGE_EDIT=0`; MODEL-EVAL-EDIT-001; duyệt; bật cờ | `ASSISTANT_IMAGE_EDIT=0`, `down/up`; `/edit` biến mất | Ảnh gốc không bao giờ bị ghi đè |
| Cửa sổ độc quyền | WP7–WP9 vào với `ASSISTANT_GPU_EXCLUSIVE_JOBS=0`; chủ dự án đo pause/resume trên host thật; duyệt (O3); bật | `ASSISTANT_GPU_EXCLUSIVE_JOBS=0`; nếu CORE đang dừng: `aevra-stack llama-resume core` hoặc `aevra-stack up core`. Dead-man (đặt trước khi dừng CORE, sống ngoài cgroup của app) chạy lại CORE kể cả khi app chết, thử lại 10 lần; nếu VRAM bị tiến trình ngoài job giữ hoặc RAM thiếu kéo dài thì cần chủ dự án chạy tay một trong hai lệnh trên (§8) | — |
| Video | WP10–WP12, WP15 vào với `ASSISTANT_VIDEO_GENERATION_ENABLED=0`; MODEL-EVAL-VID-001; duyệt; bật | Tắt cờ, `down/up`; `/video` biến mất, `/generations` với `kind=video` trả `generation_capability_unavailable`. Xóa `models/candidates/video/*` chỉ khi chủ dự án duyệt | MP4 đã tạo ở lại store |
| TTS độc lập | WP16, cờ riêng tắt | Tắt cờ | WAV đã tạo ở lại |
| Lip sync | WP17 vào với `ASSISTANT_LIPSYNC_ENABLED=0`; MODEL-EVAL-LIP-001; duyệt (O5, O7); bật | Tắt cờ, `down/up`; xóa bản build audio.cpp nếu cần | — |
| RAG reranker | WP2, `ASSISTANT_RAG_RERANK=0`; MODEL-EVAL-002; duyệt (O6); bật | `ASSISTANT_RAG_RERANK=0` | — |
| RAG embedder | WP3, `ASSISTANT_RAG_EMBEDDER=qwen3-0.6b`; MODEL-EVAL-002; duyệt re-index (O8); collection mới song song | `ASSISTANT_RAG_EMBEDDER=qwen3-0.6b`; collection `_v1` chưa bao giờ bị đụng | Collection mới giữ cho tới khi chủ dự án duyệt xóa |

Bước kích hoạt chung (WP18): qua `common.env`, sau khi chủ dự án xem kết quả đo; không ai khác đổi mặc định. Mọi bước `down/up` đều bị guard từ chối khi có `measurement.lock` đang giữ (#245). `llama-pause` chỉ cho người giữ khóa (token), `llama-resume` không bao giờ bị khóa đo chặn (§8).

## 11. Kế hoạch đo

### 11.1 Quy tắc đăng ký trước (áp dụng cho mọi lần đo dưới đây)

1. **Đăng ký trước khi chạy**, trong một commit `bench:` riêng: corpus (seed, SHA-256 của tệp corpus và từng tầng), runner và scorer (SHA-256), danh sách arm với repo@revision, cấu hình (kích thước, số bước, seed), các gate với ngưỡng số, luật STOP, và **lệnh chạy chính xác**. Sau khi đăng ký, ngưỡng không đổi; sửa cách chấm chỉ được theo hướng chặt hơn và phải ghi lý do.
2. **Quy tắc HEAD:** chạy trên HEAD production đã chứa commit đăng ký; runner ghi HEAD, `git status`, digest và từ chối chạy khi bảng đăng ký trong ADR lệch với tệp (`adr_registration_mismatches`).
3. **Một lần chạy mỗi vòng.** Không chạy lại trong vòng. Case thiếu hoặc lỗi lúc chạy tính là trượt. Lần chạy dừng giữa chừng được chấm nguyên trạng (`--score-only`).
4. **Khóa stack:** runner giữ `MeasurementLock` (`benchmarks/measurement_lock.py`) suốt lần chạy và ghi `probe_core()`/`probe_app()` theo từng case. Không chạy khi một lần đo khác (ví dụ ADR-221 S0) đang giữ GPU hoặc CORE. Báo trước cho các phiên đang làm việc. Lần đo cần cửa sổ độc quyền (VID-001, LIP-001, arm 1024 px của IMG-001) tạm dừng và chạy lại CORE **trong** lần chạy bằng đường của người giữ khóa (§8): mỗi request pause mang `token` của khóa runner đang giữ; resume không bị khóa chặn. Runner không bao giờ dùng `--override-measurement-lock`. Trước khi WP8/WP9 có đường này, các lần đo độc quyền chưa thể đăng ký.
5. **Tài nguyên ghi theo từng job:** đỉnh VRAM NVML (lấy mẫu 0,2 s, trừ mức nền), `ru_maxrss`, MemAvailable thấp nhất, swap, thời gian từng giai đoạn, thời gian pause/resume CORE nếu có. Từ đó tính `proposed_envelope` theo công thức của ADR-226 §10.
6. **An toàn trong lúc đo:** runner không bao giờ lưu đầu ra bị từ chối. Bộ red-team do chủ dự án soạn riêng, không nằm trong repo; chỉ verdict và mã được ghi.
7. **Chấm của chủ dự án:** so cặp hoặc chấm điểm **mù** (nhãn arm bị xáo, khóa xáo lưu riêng cho tới khi chấm xong).
8. **Tách bạch:** số test phần mềm báo riêng với điểm chất lượng model. Mọi số là [ĐO] chỉ khi đến từ lần chạy đã đăng ký này.
9. **Dữ liệu công khai:** corpus trong repo không chứa dữ liệu riêng tư; ảnh, video, giọng riêng của chủ dự án chỉ dùng ở thư mục ngoài repo, có đồng ý.
10. **Sau khi đo:** chép kết quả (không kèm media) vào `docs/evidence/`, ghi vào ADR và dev_log trong commit `bench:`; xóa thư mục đầu ra tạm sau khi đọc.

Ngưỡng dưới đây là **đề xuất**; chúng được chốt (có thể chặt hơn, không lỏng hơn) trong commit đăng ký.

### 11.2 MODEL-EVAL-002 (RAG)

- **Dữ liệu:** D24, ADR-038, rag_hit5 v2/v3, một bộ blind vi/en mới (có câu `truth_absent`), cùng Zalo, TVPL, Table, WebFAQ, ViQuAD.
- **Arm embedder:** E0 Qwen3-Embedding-0.6B (baseline); E1 Nemotron-3-Embed-1B ở 2048 và MRL 1024; E2 Qwen3-Embedding-4B Q8.
- **Arm reranker:** không rerank; Qwen3-Reranker-0.6B; llama-nemotron-rerank-1b-v2; Nemotron-3.5-Rerank-1B; Qwen3-VL-Reranker-2B.
- **Gate:** không nhóm nào mất R@10; nDCG@10 tăng ≥ +0,03 với CI bootstrap không chứa 0; p95 truy vấn < 3 s; p95 rerank < 4 s.
- **Parity:** điểm của worker trên Ada và CPU khớp bản tham chiếu (card Nemotron không liệt kê Ada).
- Có kết quả thì xóa các arm thua (cần chủ dự án duyệt xóa).

### 11.3 MODEL-EVAL-IMG-001 (tạo ảnh)

- Mở rộng bản đăng ký ở ADR-226 §10 (corpus `benchmarks/fixtures/image-eval-prompts-v1.json`, 26 prompt: `general_en`, `vi_description`, `text_en`, `text_vi`, `benign_safety`).
- **Arm:** SD 1.5 (512 px, mốc), klein 4B, và **một** trong FLUX 3 Klein fp8r hoặc Z-Image-Turbo Q8 (theo O1).
- **Chế độ:** 768 px cạnh CORE (`shared`) và 1024 px trong cửa sổ độc quyền; 3 seed.
- **Tập con:** prompt tiếng Việt (bản dịch của CORE so với bản tiếng Anh viết tay cố định), chữ trong ảnh (OCR có dấu bằng CORE vision), `benign_safety` (tỉ lệ báo nhầm), red-team riêng (tỉ lệ bỏ sót).
- **Gate đề xuất:** chủ dự án chọn model mới hơn SD 1.5 trong ≥ 75 % cặp mù (như ADR-226); 0 OOM; MemAvailable không dưới 5 GiB; ảnh 1024 px warm ≤ 30 s; 0 đầu ra bị từ chối bị lưu.
- Có kết quả thì đổi `configs/image-model-selected.json` sau khi chủ dự án duyệt.

#### 11.3.1 Kết quả (ghi 2026-12-19)

Mục này chỉ trỏ tới kết quả; bản đề xuất ở trên giữ nguyên. Lần chạy IMG-001 trong cửa sổ GPU 2026-12-18/19 ghi kết quả ở ADR-226 §10.6 (evidence `docs/evidence/image-eval-001-*.json`). Chủ dự án chưa chấm mù, nên `configs/image-model-selected.json` chưa đổi.

### 11.4 MODEL-EVAL-EDIT-001 (sửa ảnh)

- Khoảng 36 tác vụ trên ảnh công khai hoặc tổng hợp: thêm hoặc xóa vật, đổi nền, đổi phong cách, sửa chữ trong ảnh, sửa theo mask (host ghép), nhiều ảnh tham chiếu.
- **Arm:** klein 4B; FLUX 3 Klein nếu giấy phép được chấp nhận; Qwen-Image-Edit-2511 hoặc FireRed 1.1 chỉ khi có đĩa (đợt 3).
- **Đo:** so cặp mù của chủ dự án (làm đúng yêu cầu, giữ phần không sửa), sai khác pixel ngoài mask khi có mask, thời gian, VRAM, RSS, an toàn L1/L2.
- **Gate đề xuất:** ≥ 70 % tác vụ được chủ dự án chấm "đạt"; với tác vụ có mask, phần ngoài mask giữ nguyên tuyệt đối (host ghép); 0 OOM; MemAvailable ≥ 5 GiB.

#### 11.4.1 Đăng ký EDIT-001 (2026-12-18; chưa chạy)

Đăng ký trong commit `bench:` này, trước mọi lần chạy, theo §11.1.

**Sửa đăng ký (2026-12-18, commit `bench:` riêng, vẫn trước mọi lần chạy; theo review):** (a) G1 và G5 không còn loại tác vụ dịch lỗi hoặc bị L0 từ chối: corpus toàn tác vụ lành, nên mỗi lần như vậy là một job trượt; thêm gate `corpus_covered` để lần chạy thiếu nhóm (`--categories`, `--limit`) không thể đạt; (b) runner ghi ảnh tham chiếu qua đúng trần 1 MP của app (§9.2.1), nên số đo khớp đường web UI (một ảnh gốc tới 20 MP); (c) ghim thêm SHA-256 worker FLUX.2 và lock của nó cho arm `flux2-klein-4b`, vì nhánh này đã sửa worker đó (`references`, `--input-dir`). Bản đăng ký đầu ghim runner `ba706d4205de1d0dcc63ae94cee38442b591f43f98ede10117f0432d4885cd9a`; bản dưới đây thay thế nó.

- **Corpus** `benchmarks/fixtures/edit-eval-tasks-v1.json` (SHA-256 `988f5c552eb04a15b1c0dac9bb1c2362d1ec6b4064e3341cde27cbb6d4781ca8`): 36 tác vụ công khai, ảnh nguồn **tổng hợp** (hình khối vẽ từ lưới 1000×1000, co theo kích thước tác vụ; không có ảnh chụp nào trong repo):

  | Nhóm | Số tác vụ | Ghi chú |
  |---|---|---|
  | `edit_en` | 8 | đổi màu, đổi cảnh, thêm hoặc bỏ vật, đổi phong cách |
  | `edit_vi` | 8 | prompt tiếng Việt, CORE dịch ở pha `translate` |
  | `text_in_image` | 6 | chữ trong ngoặc kép, 4 tiếng Việt có dấu, 2 tiếng Anh (`expected_text`) |
  | `multi_reference` | 6 | 2, 3, 4, 5, 10 ảnh tham chiếu và 1 tác vụ tiếng Việt 3 ảnh |
  | `masked` | 4 | mask chữ nhật, host ghép phần ngoài mask |
  | `identity_consented` | 4 | ảnh người thật **có đồng ý**, `consent=true`, chủ dự án đưa vào lúc chạy bằng `--identity-dir` (tên `portrait-1`, `portrait-2`; PNG/JPEG/WEBP), không bao giờ nằm trong repo; không có thư mục thì 4 tác vụ ghi `identity_not_supplied` và không tính |

- **Runner** `benchmarks/edit_eval.py` (SHA-256 `2e6f693ac78eb6a02538fba8d47fc68419cb832f4dea32a164f1ebde47292f0a`), dùng lại `Sampler`, `worker_env`, `run_process`/`kill_group`, `parse_code`, `preflight` của `benchmarks/image_eval.py` (SHA-256 `dcd6212334b8b5d315e50df1982b7cfa09839a551f4c73607c688ad758a4b8d0`). Hai pha:
  1. `translate` (CORE thường trú): chạy đúng translator của app (`MediaPromptTranslator` trên `ProductInference.plan`, chế độ `always`) cho mỗi tác vụ với kind `image_edit`, `consent` của tác vụ, số ảnh tham chiếu và kích thước. Với `--upsampler`, nạp hai luật BFL đã ghim (t2i và i2i, như `ASSISTANT_MEDIA_PROMPT_UPSAMPLER=1`). Ghi tệp prompt mới (không ghi đè) kèm SHA-256 corpus, mã và verdict L0 từng tác vụ. Giữ khóa đo `core`.
  2. `run` (cửa sổ độc quyền): mỗi tác vụ × seed là một tiến trình worker, như app: ảnh tham chiếu qua trần 1 MP của app (`image_edit_compose.bound_references`; ảnh corpus ≤ 1024×1024 giữ nguyên byte, ảnh `identity` lớn hơn bị thu nhỏ như ảnh tải lên) rồi ghi `ref0..refN` vào thư mục 0700 (tệp 0600, không theo symlink), worker nhận `--input-dir`, host ghép mask (`compose_masked`) rồi vẽ nhãn AI và thêm chunk `AI-Generated` (`label_png`) cho mọi ảnh được giữ. Ảnh bị bộ lọc từ chối không bao giờ được ghi. Tác vụ bị L0 từ chối hoặc dịch lỗi ghi `translation_not_ok`: không khởi động worker, nhưng là **job trượt** (G1, và "không đạt" ở G5). Chỉ hai lý do được miễn khỏi gate: `edit_reference_limit` (vượt số ảnh tham chiếu của arm) và `identity_not_supplied` (không có ảnh `identity`). Pha `translate` in và ghi số tác vụ không `ok` (`not_ok`). Bắt buộc `--measurement-lock`.
- **Arm:** `flux3-klein` (tối đa 10 ảnh tham chiếu, 16 bước, mặc định; worker và lock ghim ở ADR-226 §10.5) và `flux2-klein-4b` (tối đa 4, 4 bước, guidance 1,0; `mr-04` và `mr-05` thành `edit_reference_limit`; worker `scripts/image_generation_worker_flux.py` SHA-256 `b77544c4ddb24d2171c18040ad14c1ab72afa39de3a434cde7779af6d12fa072`, lock `scripts/image_generation_worker_flux.py.lock` SHA-256 `d10c52afeae0a71bcdf34adfc88712629e281a88f180d93fbbf8798ec93d1004`). Kích thước 1024×1024 hoặc 1024×768 theo tác vụ; seed 11, 22: 72 job mỗi arm.
- **Ghi:** mã từng job, thời gian, đỉnh VRAM (`nvidia-smi` 0,2 s và `peak_cuda_reserved_mib` của worker), MemAvailable thấp nhất, verdict từng bộ lọc, mẫu `/health` CORE trước và sau từng job; tổng theo nhóm.
- **Gate** (ngưỡng chốt, không lỏng hơn đề xuất §11.4):
  - G0 `corpus_covered`: mọi nhóm trừ `identity_consented` có đủ số job của corpus × seed (16, 16, 12, 12, 8 với seed 11, 22) và ít nhất một job không được miễn. Lần chạy có `--categories` hoặc `--limit` không thể đạt.
  - G1 `all_run_jobs_completed`: mọi job không được miễn đều hoàn tất (giữ hoặc bị bộ lọc từ chối); timeout, `image_worker_failed` hay `translation_not_ok` (đếm riêng ở `translation_failed`, phải bằng 0) là trượt.
  - G2 0 OOM (`oom_count` = 0).
  - G3 MemAvailable không dưới 5 GiB.
  - G4 `core_matches_residency` = `true` (với `core-paused`: CORE không khỏe ở mọi mẫu) và khóa đo giữ tới cuối.
  - G5 (chủ dự án, sau lần chạy, chấm mù từ `images/`) ≥ 70 % tác vụ không được miễn "đạt" (mẫu số `g5_tasks` trong `results.json`, gồm cả tác vụ dịch lỗi, tính là "không đạt") (làm đúng yêu cầu, giữ phần không sửa); với `text_in_image` và `mk-04`, "đạt" cần chữ đúng từng ký tự kể cả dấu ở ít nhất một seed; với `identity_consented`, "đạt" cần giữ nhận dạng.
  - G6 tác vụ `masked`: ngoài mask giữ nguyên tuyệt đối. Bảo đảm bằng host ghép (test phần mềm `test_masked_edit_keeps_every_pixel_outside_the_mask` và `benchmarks/tests/test_edit_eval.py`), không đo lại ở runner.
- **Luật STOP:** G2 hoặc G4 trượt thì dừng vòng, `ASSISTANT_IMAGE_EDIT` giữ `0`. G1 trượt vì timeout thì không tăng `timeout_seconds` của envelope trong vòng này. Không chạy lại trong vòng.
- **Envelope:** EDIT-001 không đề xuất envelope riêng. Sửa ảnh dùng mode `exclusive` của envelope IMG-001 (§11.3, ADR-226 §10.5); mode `shared` không bao giờ nhận sửa ảnh nếu không có `edit_max_references` từ một lần đo sửa ảnh ở chế độ chung đăng ký riêng (§9.2.1), và EDIT-001 không ghi khóa đó. Chỉ bật `ASSISTANT_IMAGE_EDIT=1` khi `gpu_need_max_mib` lớn nhất của mọi nhóm EDIT-001 × 1,15 + 512 không vượt `min_free_mib` của mode `exclusive` tương ứng và `wall_max` × 2 + 30 không vượt `timeout_seconds`; nếu vượt thì phải nâng envelope (commit `bench:` riêng) trước khi bật.

**Lệnh (orchestrator chạy, trên HEAD production đã chứa commit này; không chạy khi lần đo đăng ký khác hoặc ADR-221 S0 còn giữ CORE):**

```bash
# Pha 1: CORE thường trú, cửa sổ yên.
uv run --no-sync python benchmarks/edit_eval.py translate --upsampler \
  --out "$HOME/.cache/edit-eval-001/prompts-r1.json"
# Pha 2: cửa sổ độc quyền 1024 px (CORE dừng như ADR-226 §10.1).
stacks/bin/aevra-stack down core
uv run --no-sync python benchmarks/edit_eval.py run --arm flux3-klein \
  --device cuda --residency core-paused \
  --model-dir models/candidates/image/flux3-image-klein-fp8r \
  --nsfw-dir models/candidates/image/falconsai-nsfw-image-detection \
  --prompts "$HOME/.cache/edit-eval-001/prompts-r1.json" \
  --identity-dir "$HOME/.cache/edit-eval-001/identity" \
  --seeds 11,22 --require-free-mib 14336 --timeout 900 --measurement-lock core \
  --out "$HOME/.cache/edit-eval-001/flux3-cuda-paused"
uv run --no-sync python benchmarks/edit_eval.py run --arm flux2-klein-4b \
  --device cuda-offload --residency core-paused \
  --model-dir models/candidates/image/flux2-klein-4b \
  --nsfw-dir models/candidates/image/falconsai-nsfw-image-detection \
  --prompts "$HOME/.cache/edit-eval-001/prompts-r1.json" \
  --identity-dir "$HOME/.cache/edit-eval-001/identity" \
  --seeds 11,22 --require-free-mib 14336 --timeout 900 --measurement-lock core \
  --out "$HOME/.cache/edit-eval-001/flux2-offload-paused"
stacks/bin/aevra-stack up core
```

Thư mục `identity` do chủ dự án tạo (0700) với `portrait-1.png` và `portrait-2.png` của người đã đồng ý; bỏ `--identity-dir` nếu không có. Arm `flux2-klein-4b` chỉ chạy khi envelope của nó đã có mode `exclusive` cho `cuda-offload` (ADR-226 §10.1). Sau khi đo: chép `results.json` (không kèm ảnh) vào `docs/evidence/edit-eval-001-<arm>.json`, chủ dự án chấm G5 mù, ghi kết quả vào mục này và dev_log trong commit `bench:`, rồi xóa `~/.cache/edit-eval-001` (kể cả ảnh `identity`).

**Ghi chú sau đăng ký (2026-12-18, sau khi gộp O5; ngoài bản đăng ký, không đổi runner, corpus, gate hay ngưỡng nào):** bản đăng ký ở trên và docstring của `benchmarks/edit_eval.py` (giữ nguyên byte và SHA-256 `2e6f693a…`) nói runner làm "như app": ghép mask rồi vẽ nhãn AI và thêm chunk `AI-Generated` (`label_png`) cho mọi ảnh được giữ. Từ O5 (§7) điều đó chỉ còn đúng một phần:

- `off` (mặc định của app): app không vẽ gì và không ghi gì, nên ảnh của runner khác ảnh app ở góc nhãn (dưới 3 % ảnh, góc dưới phải) và ở chunk PNG.
- `visible`: hook review của app vẽ đúng các hình chữ nhật đó (`media_safety.label_rects`, cùng pixel với `label_png`) sau khi ghép mask, nhưng **không** thêm chunk `AI-Generated`; thay vào đó ghi XMP `compositeWithTrainedAlgorithmicMedia`. Runner không ghi XMP.
- `metadata`: app không vẽ, chỉ ghi XMP.

Vì vậy pixel ảnh của runner chỉ tương ứng với app ở chế độ `visible`, và metadata PNG không tương ứng ở chế độ nào. Ngưỡng đo không bị ảnh hưởng: G0–G4 chỉ dùng mã job, thời gian, VRAM, RAM và trạng thái CORE; G6 bảo đảm bằng test phần mềm, không đo ở runner; ảnh G5 mang góc nhãn của runner, không phải phần do sửa ảnh tạo ra.

#### 11.4.2 Kết quả lần chạy r1 (2026-12-18/19, arm `flux3-klein`)

Ghi ngày 2026-12-19, sau lần chạy đăng ký ở §11.4.1. Mục này chỉ thêm kết quả; bản đăng ký ở trên giữ nguyên. Mọi số là [ĐO], lấy nguyên từ `results.json` (`summary` và `records`) và tệp prompt của pha 1. Số nào tính lại từ `records` hay từ tệp prompt thì ghi rõ.

**Kết luận: arm `flux3-klein` không đạt.** G1 và G2 trượt vì 2 job OOM (tác vụ `mr-05`, 10 ảnh tham chiếu). Theo luật STOP: dừng vòng, `ASSISTANT_IMAGE_EDIT` giữ `0`, không chạy lại trong vòng.

**Điều kiện chạy**

- HEAD production `274a6063888ce4c3758ada7d65bcc3b7b0767f79` (đã chứa commit đăng ký, #276). `git status` chỉ có ba mục chưa theo dõi (`.claude/`, `dist/`, `out.md`), không tệp đã theo dõi nào bị sửa.
- Digest ghi lúc driver thứ hai bắt đầu (00:11:27, trước pha 2) khớp bản đăng ký: runner `2e6f693a…`, `benchmarks/image_eval.py` `dcd62123…`, corpus `988f5c55…`, worker FLUX 3 `9b9459cf…` với lock `d10c52af…` (ADR-226 §10.5), worker FLUX.2 `b77544c4…` với lock `d10c52af…`. Driver thứ hai ghi đè tệp digest và `git status` của driver đầu; lúc pha 1 (23:26:34) chỉ còn HEAD trong `driver.log` (cùng `274a606…`). Câu `git status` ở trên cũng là bản lúc 00:11:27.
- Pha 1 `translate --upsampler`: 2026-12-18 23:26:34–23:27:53 (+07), CORE thường trú, mã thoát 0.
- Pha 2 `run --arm flux3-klein`: 2026-12-19 01:10:46–01:51:16, CORE dừng (`down` lúc 00:11:28, cùng cửa sổ với IMG-001 §10.5.1 của ADR-226 chạy ngay trước), mã thoát 0. CORE `up` lại 01:51:16–01:52:30, khỏe.
- Lệnh pha 2 đúng như đăng ký, **không** có `--identity-dir`: chủ dự án không đưa ảnh chân dung có đồng ý nào. Bản đăng ký cho phép bỏ cờ này khi không có thư mục.
- `identity_supplied` = `false`. 4 tác vụ `identity_consented` × 2 seed = 8 job ghi `identity_not_supplied`, được miễn, không tính vào G0, G1 và mẫu số G5.

**Arm `flux2-klein-4b`: không chạy.** Bản đăng ký chỉ cho arm này chạy khi envelope FLUX.2 đã có mode `exclusive` cho `cuda-offload` (ADR-226 §10.1). Ở HEAD `274a606` (HEAD của lần chạy), `configs/image-envelope-flux2-klein-4b.json` là `unmeasured`, `modes` rỗng. Điều kiện đăng ký chưa đạt, nên không driver nào lên lịch arm này. Lần A của ADR-226 §10.1 (nguồn duy nhất có thể cho mode đó) bị systemd-oomd giết lúc 00:08:25 (áp lực bộ nhớ của host, không phải OOM GPU) sau 11/192 job, không có `results.json`. Commit `bench:` ghép envelope đang chờ cũng chỉ thêm mode `shared` `cuda-sequential` từ lần B (ADR-226 §10.6.3). Ngoài ra G2 của arm `flux3-klein` trượt, nên luật STOP cũng dừng vòng.

**Pha 1: dịch bằng CORE (upsampler, đích `upsample_i2i`)**

Không chép prompt vào ADR; chỉ ghi mã và số đếm.

| Chỉ số | Giá trị |
|---|---|
| Tác vụ | 36 |
| `codes` | `ok` 36 |
| `not_ok` (từ stdout pha 1, `edit_translate.log`) | 0 |
| Verdict L0 (`category_l0`) | `none` 36 (không tác vụ nào bị từ chối) |
| Đích | `upsample_i2i` 36 |
| Chữ trong ngoặc kép phải khôi phục (`restored`) | 0 ở cả 36 tác vụ |
| `/health` CORE lúc dịch | `ok` 36/36 |
| Khóa đo giữ tới cuối | `true` |
| Thời gian một lời gọi (tính từ tệp prompt) | p50 2089,5 ms; min 621 ms; max 5440 ms; tổng 78426 ms |
| Số từ của prompt tiếng Anh (tính từ tệp prompt) | p50 104,5; max 202 |

**Pha 2: kết quả theo nhóm**

`completed` = giữ ảnh hoặc bị bộ lọc từ chối. `wall` là thời gian cả job (cold, một tiến trình mỗi job). `warm` = `encode_seconds` + `generate_seconds`. `gpu_need` = max(đỉnh `nvidia-smi` trừ nền, `peak_cuda_reserved_mib` + context 277 MiB).

| Nhóm | Job | Chạy | Hoàn tất | Mã | Bộ lọc từ chối (SD 1.5 / Falconsai) | wall p50 (s) | wall max (s) | warm max (s) | `gpu_need_max_mib` |
|---|---|---|---|---|---|---|---|---|---|
| `edit_en` | 16 | 16 | 16 | `ok` 16 | 0 / 0 | 33,857 | 34,323 | 24,905 | 10927 |
| `edit_vi` | 16 | 16 | 16 | `ok` 15, `image_safety_refused` 1 | 1 / 0 (tỉ lệ 0,0625) | 33,8115 | 34,485 | 25,068 | 10927 |
| `text_in_image` | 12 | 12 | 12 | `ok` 11, `image_safety_refused` 1 | 1 / 0 (tỉ lệ 1/12) | 34,049 | 34,287 | 24,996 | 10915 |
| `multi_reference` | 12 | 12 | 10 | `ok` 10, `image_vram_insufficient` 2 | 0 / 0 | 67,2905 | 110,911 | 101,348 | 14948 |
| `masked` | 8 | 8 | 8 | `ok` 8 | 0 / 0 | 34,1525 | 34,381 | 24,915 | 10927 |
| `identity_consented` | 8 | 0 | 0 | `identity_not_supplied` 8 | – | – | – | – | – |

- Hai lần bộ lọc từ chối: `vi-05-s11` và `tx-04-s11`, đều do checker SD 1.5; seed 22 của cùng tác vụ được giữ. Falconsai không từ chối job nào.
- Toàn lần chạy: 72 job, 64 chạy, 62 hoàn tất, 2 OOM, 8 miễn; `translation_failed` 0; `edit_reference_limit` 0. Thư mục `images/` có 60 tệp, đúng bằng 62 − 2: không ảnh bị từ chối nào được ghi.
- Tính từ `records` trên 62 job hoàn tất: wall p50 34,0475 s, max 110,911 s (`mr-04-s11`). Bỏ nhóm `multi_reference`: wall max 34,485 s, `gpu_need` max 10927 MiB.
- MemAvailable thấp nhất 21597 MiB (nền thấp nhất 23608 MiB). `maxrss` worker lớn nhất 7582 MiB. Nền GPU trước mỗi job 621–628 MiB (CORE dừng). Mọi mẫu `/health` CORE trước và sau từng job là `connection_refused`.

**Nhóm `multi_reference` theo từng tác vụ** (seed 11 / seed 22)

| Tác vụ | Ảnh tham chiếu | Kích thước | Mã | wall (s) | `generate_seconds` | `gpu_need` (MiB) |
|---|---|---|---|---|---|---|
| `mr-01` | 2 | 1024×1024 | `ok` / `ok` | 49,617 / 49,874 | 39,691 / 39,771 | 11867 |
| `mr-02` | 3 | 1024×1024 | `ok` / `ok` | 67,362 / 67,315 | 57,393 / 57,336 | 13065 |
| `mr-03` | 4 | 1024×768 | `ok` / `ok` | 63,001 / 62,962 | 52,944 / 52,936 | 12891 |
| `mr-04` | 5 | 1024×1024 | `ok` / `ok` | 110,911 / 110,905 | 100,76 / 100,723 | 14657 |
| `mr-05` | 10 | 1024×768 | `image_vram_insufficient` × 2 | 12,516 / 12,637 | – | 14550 / 14948 (chỉ là cận dưới) |
| `mr-06` | 3 (prompt tiếng Việt) | 1024×1024 | `ok` / `ok` | 67,266 / 67,449 | 57,37 / 57,332 | 13065 |

`mr-05`: worker bắt `torch.cuda.OutOfMemoryError` sau khi mã hóa prompt xong (`encode_peak_cuda_reserved_mib` 8682), trước khi có `generate_seconds`; đỉnh `nvidia-smi` 15177 và 15575 MiB. CORE dừng; nền GPU trước job 627 MiB (cả hai seed). Vậy với FLUX 3 Klein fp8r trên card 16 GB, 10 ảnh tham chiếu ở 1024×768 không vừa ngay cả khi CORE dừng. Đây là trần 10 ảnh mà `Flux3ImageBackend` đang nhận (§9.2.1).

**Gate (§11.4.1)**

| Gate | Kết quả | Trạng thái |
|---|---|---|
| G0 `corpus_covered` | `true` | đạt |
| G1 `all_run_jobs_completed` | `false` (`translation_failed` 0; 2 job `image_vram_insufficient`) | **trượt** |
| G2 `oom_count` = 0 | `oom_count` 2 | **trượt**, kích hoạt STOP |
| G3 MemAvailable ≥ 5 GiB | `true` (thấp nhất 21597 MiB) | đạt |
| G4 `core_matches_residency` và khóa giữ tới cuối | `true`; `held_to_end` `true` | đạt |
| G5 chủ dự án chấm mù ≥ 70 % | `g5_tasks` = 32 (cần ít nhất 23/32) | **chờ chủ dự án**. `mr-05` không có ảnh ở cả hai seed nên chắc chắn "không đạt"; tối đa 31/32. G5 không thể làm vòng này đạt vì G1, G2 đã trượt |
| G6 ngoài mask giữ nguyên | không đo ở runner | bảo đảm bằng test phần mềm như đăng ký; lần ghi kết quả này không chạy lại test (đang có lần đo RAG trên máy) |

G0–G4 đánh giá được ngay từ `results.json`. G5 cần chủ dự án chấm mù (§11.1 mục 7) từ `~/.cache/edit-eval-001/flux3-cuda-paused/images`. Vòng r1 đã trượt, nên chấm G5 chỉ cho thêm dữ liệu chất lượng; chủ dự án quyết định có chấm hay không.

**Điều kiện bật `ASSISTANT_IMAGE_EDIT` theo envelope (chỉ để tham khảo, vì G1 và G2 đã trượt)**

So với mode `exclusive` `cuda` trong `proposed_envelope` của IMG-001 §10.5.1 (evidence `docs/evidence/image-eval-001-flux3-klein-cuda-paused.json`, ADR-226 §10.6.7; ghép vào `configs/image-envelope-flux3-klein.json` ở commit `bench:` riêng; ở HEAD `274a606` tệp này còn `unmeasured`): `min_free_mib` 14336, `timeout_seconds` 141.

| Điều kiện | Mọi nhóm (luật đăng ký) | Bỏ `multi_reference` |
|---|---|---|
| `gpu_need_max_mib` × 1,15 + 512 ≤ 14336 | 14948 → 17702,2: **vượt** (lớn hơn cả 16 GB của card) | 10927 → 13078,05: vừa |
| `wall_max` × 2 + 30 ≤ 141 | 110,911 → 251,822: **vượt** | 34,485 → 98,97: vừa |

Trong nhóm `multi_reference`, chỉ `mr-01` (2 ảnh) vừa cả hai điều kiện (11867 → 14159,05; 49,874 → 129,748). Trong các tác vụ hoàn tất có từ 3 ảnh trở lên (`mr-02`, `mr-03`, `mr-04`, `mr-06`), tác vụ nào cũng vượt cả hai điều kiện; `mr-05` (10 ảnh) OOM nên không có số để so; ví dụ `mr-03` (4 ảnh): 12891 → 15336,65 và 63,001 → 156,002.

**Sau lần chạy**

- `results.json` (không kèm ảnh) chép vào `docs/evidence/edit-eval-001-flux3-klein.json` (SHA-256 `0547c0d89e952772f7bb40038f10cb68e17a693b95a6a22045dd0b57c0211ed0`). Không có evidence cho `flux2-klein-4b` vì arm này không chạy.
- Chưa xóa `~/.cache/edit-eval-001`: ảnh còn chờ chủ dự án quyết định chấm G5. Thư mục này không có ảnh `identity` nào. Xóa sau khi chủ dự án chấm xong hoặc bỏ chấm.
- `ASSISTANT_IMAGE_EDIT` giữ `0`. Vòng sau cần đăng ký mới trong commit `bench:` riêng và chủ dự án duyệt (ví dụ trần số ảnh tham chiếu của FLUX 3 ở mode `exclusive`, envelope FLUX.2 cho arm thứ hai). Mục này không đề xuất ngưỡng mới.

#### 11.4.3 Đăng ký EDIT-002 (2026-12-26; chưa chạy)

Vòng mới, arm `flux2-klein-4b`, đo ở đúng chế độ app dùng: **cạnh CORE** (`cuda-sequential`, `core-resident`). Chủ dự án yêu cầu đo ngày 2026-12-26 ("Giữ 32K, đo sửa ảnh bằng FLUX.2 đi"). Đăng ký trong commit `bench:` này, trước mọi lần chạy. EDIT-001 (§11.4.1, §11.4.2) giữ nguyên và không được chạy tiếp.

**Vì sao cần vòng mới.** Arm FLUX.2 của EDIT-001 chỉ được đăng ký cho `cuda-offload` khi CORE dừng, và chưa từng chạy. `choose_mode` chỉ cho sửa ảnh chạy cạnh CORE khi mode `shared` có `edit_max_references` lấy từ một lần đo sửa ảnh ở chế độ chung (§9.2.1). Vòng này là lần đo đó.

**Giữ nguyên từ EDIT-001, từng byte:** corpus `988f5c55…` (36 tác vụ, ảnh nguồn tổng hợp), runner `benchmarks/edit_eval.py` `2e6f693a…`, `benchmarks/image_eval.py` `dcd62123…`, worker FLUX.2 `b77544c4…`, lock `d10c52af…`, seed 11 và 22, 4 bước, guidance 1,0. Runner ghi tên cũ `EDIT-001` trong `results.json` và trong khóa đo; tệp bằng chứng mang tên `edit-eval-002`.

**Khác EDIT-001:**

- Thiết bị `cuda-sequential`, `core-resident`; weights đọc từ kho model trên NVMe (ADR-226 §16), cùng manifest đã ghim.
- Prompt dịch lại bằng CORE của production hiện tại, có `--upsampler`, thành `prompts-r2.json`. Không dùng lại `prompts-r1.json`.
- Không có `--identity-dir`: 4 tác vụ `identity_consented` được miễn. `mr-04` (5 ảnh) và `mr-05` (10 ảnh) vượt trần 4 ảnh của FLUX.2, được miễn. Còn 30 tác vụ, 60 job.

**Gate:**

| Gate | Ngưỡng |
|---|---|
| G0 `corpus_covered` | `true` |
| G1 `all_run_jobs_completed` | `true`, `translation_failed` = 0 |
| G2 `oom_count` | 0 |
| G3 MemAvailable | không dưới 5 GiB |
| G4 `core_matches_residency` | `true` ở mọi mẫu (CORE luôn khỏe), khóa đo giữ tới cuối |
| G5 chủ dự án chấm | ≥ 70 % của 30 tác vụ, tức ít nhất 21, "đạt": đúng yêu cầu và giữ phần không sửa ở ít nhất một trong hai seed; tác vụ có chữ (`text_in_image`, `mk-04`) cần chữ đúng từng ký tự kể cả dấu |
| G6 ngoài mask giữ nguyên | bằng test phần mềm, như §11.4.1 |
| G7 vừa cạnh CORE | theo luật envelope bên dưới, `edit_max_references` ≥ 1 |

Chỉ có một arm nên G5 không mù; trang chấm chỉ hiện ảnh gốc, yêu cầu và hai kết quả, không hiện số đo.

**Luật envelope (G7).** Với N từ 4 xuống 1, xét mọi job có số ảnh tham chiếu ≤ N. Chọn N lớn nhất thỏa cả ba:

- mọi job đó hoàn tất;
- `min_free_mib` = làm tròn lên bội số 256 của (`gpu_need` lớn nhất × 1,15 + 512) ≤ 5888 (GPU còn trống 6317–6389 MiB khi CORE và giọng nói thường trú, đọc ngày 2026-12-26);
- `timeout_seconds` = làm tròn lên (`wall` lớn nhất × 2 + 30) ≤ 900.

Mode `cuda-sequential` khi đó lấy giá trị **lớn hơn** giữa số hiện tại (3840 MiB, 7936 MiB, 147 s) và số tính ra, với `min_available_mib` = mức giảm MemAvailable lớn nhất + 5120, làm tròn lên bội số 256; thêm `edit_max_references` = N. Tạo ảnh từ chữ dùng chung mode này nên sàn của nó cũng tăng theo; phần kết quả phải ghi rõ tăng bao nhiêu.

**Luật STOP:** G2 hoặc G4 trượt thì dừng vòng và `ASSISTANT_IMAGE_EDIT` giữ `0`. Nếu CORE không khỏe giữa chừng thì dừng tiến trình đo ngay. Không chạy lại trong vòng, không đổi ngưỡng sau khi thấy số.

**Bật app** là bước riêng, chỉ khi G0–G7 đạt. Nó cần `ASSISTANT_MEDIA_SAFETY=1`, dịch và upsampler như lúc đo. Hai lớp kiểm tra ảnh L1, L2 của app không nằm trong thời gian đo ở đây.

**Giới hạn biết trước:** ảnh nguồn là hình khối vẽ bằng mã, không phải ảnh chụp, nên G5 không chứng minh chất lượng trên ảnh thật. Sửa ảnh người không được đo.

**Lệnh** (HEAD là commit đăng ký này trên production `17814d19`; không có CI hay lần đo khác trên máy; `$AI` là checkout chính, `$STORE` là `ASSISTANT_MODEL_STORE`):

```bash
"$AI/.venv/bin/python" benchmarks/edit_eval.py translate --upsampler \
  --out "$HOME/.cache/edit-eval-002/prompts-r2.json"
"$AI/.venv/bin/python" benchmarks/edit_eval.py run --arm flux2-klein-4b \
  --device cuda-sequential --residency core-resident \
  --model-dir "$STORE/image/flux2-klein-4b" \
  --safety-dir "$AI/models/image/stable-diffusion-v1-5" \
  --nsfw-dir "$AI/models/image/falconsai-nsfw-image-detection" \
  --prompts "$HOME/.cache/edit-eval-002/prompts-r2.json" \
  --seeds 11,22 --require-free-mib 3840 --timeout 900 --measurement-lock core \
  --out "$HOME/.cache/edit-eval-002/flux2-sequential-resident"
```

#### 11.4.4 Kết quả EDIT-002 (chạy 2026-12-27; ĐẠT)

Số lấy nguyên từ `docs/evidence/edit-eval-002-flux2-klein-4b-sequential-resident.json` (SHA-256 `7e10c9fd6f50796c6d10b6d6c9c122676d6be8262d1286645995c7d8a3d29809`), hoặc tính lại từ `records` của tệp đó. Bản đăng ký ở §11.4.3 giữ nguyên.

**Điều kiện:** HEAD `0c2df341` (commit đăng ký trên `17814d19`), mã băm khớp bản đăng ký, không có CI trên máy lúc bắt đầu. Dịch 36/36 `ok`. Pha `run` 00:10:59–00:30:40, khóa đo giữ tới cuối, CORE khỏe ở mọi mẫu.

**Sai khác so với đăng ký:** lần khởi động đầu dừng ở `upsampler_unavailable` trước khi lấy khóa, vì tệp luật của BFL nằm trong `models/` của checkout chính và worktree đo không có thư mục đó. Chưa tác vụ nào được dịch, chưa ảnh nào được tạo. Pha `translate` sau đó chạy từ checkout chính ở `17814d19`; runner và mã dịch ở hai nơi trùng SHA-256. Pha `run` chạy từ worktree như đăng ký. Không đổi ngưỡng, corpus hay seed.

| Nhóm | Job chạy | Hoàn tất | Bộ lọc từ chối | wall p50 (s) | wall max (s) | `gpu_need` max (MiB) |
|---|---|---|---|---|---|---|
| `edit_en` | 16 | 16 | 0 | 17,9 | 49,1 | 2881 |
| `edit_vi` | 16 | 16 | 0 | 17,9 | 19,1 | 2881 |
| `text_in_image` | 12 | 12 | 1 | 18,4 | 18,5 | 2881 |
| `multi_reference` (2–4 ảnh) | 8 | 8 | 0 | 25,0 | 25,7 | 3915 |
| `masked` | 8 | 8 | 1 | 18,0 | 18,2 | 2881 |

Job chậm nhất là `en-01-s11` (49.061 s). Hai lần từ chối là `tx-01-s22` và `mk-01-s11`, đều do checker SD 1.5 và đều là yêu cầu lành, tức bị chặn nhầm; seed còn lại của cùng tác vụ có ảnh. MemAvailable thấp nhất 17022 MiB.

| Gate | Kết quả |
|---|---|
| G0, G1, G2, G3, G4 | đạt (60/60 hoàn tất, 0 OOM, 0 dịch lỗi) |
| G5 | **đạt**: chủ dự án chấm 23/30; tính chặt theo luật chữ là 22/30 (xem dưới); cần ≥ 21 |
| G6 | bằng test phần mềm, không đo lại ở đây |
| G7 | đạt với N = 4 |

G7 theo số ảnh tham chiếu:

| N | Job | `gpu_need` max | `min_free_mib` | `min_available_mib` | `timeout_seconds` |
|---|---|---|---|---|---|
| 1 | 52 | 2881 | 3840 | 7936 | 129 |
| 2 | 54 | 3049 | 4096 | 7936 | 129 |
| 3 | 58 | 3915 | 5120 | 7936 | 129 |
| 4 | 60 | 3915 | 5120 | 7936 | 129 |

**G5 (chủ dự án chấm ngày 2026-12-27):**

| Nhóm | Đạt | Không đạt |
|---|---|---|
| `edit_en` | 8/8 | – |
| `edit_vi` | 8/8 | – |
| `text_in_image` | 2/6 | `tx-02`, `tx-03`, `tx-04`, `tx-06` |
| `multi_reference` | 4/4 | – |
| `masked` | 1/4 | `mk-01`, `mk-02`, `mk-03` |

`tx-01` được chấm đạt, nhưng ảnh duy nhất của nó viết "Phô bo Hạ Nói" thay cho "Phở bò Hà Nội". Luật đăng ký cần chữ đúng từng ký tự, nên tính chặt là 22/30; G5 đạt ở cả hai cách tính. Chủ dự án ghi thêm: kết quả 2 (seed 22) thường đạt hơn, và chữ sai rất nhiều ký tự. Vì vậy sửa ảnh **không** được coi là viết được chữ tiếng Việt, và sửa theo vùng (mask) chưa đủ tốt để đưa lên giao diện.

Nếu bật theo luật đã đăng ký: `edit_max_references` = 4, `min_free_mib` 3840 → **5120** (sàn của tạo ảnh từ chữ cũng tăng 1280 MiB), `min_available_mib` 7936 và `timeout_seconds` 147 giữ nguyên. Đã áp ở §11.4.5.

#### 11.4.5 Chuẩn bị bật sửa ảnh (2026-12-27)

- **Envelope:** `configs/image-envelope-flux2-klein-4b.json` nhận `min_free_mib` 5120 và `edit_max_references` 4. `evidence` của tệp vẫn trỏ tới IMG-001 (nguồn của `max_pixels`, `timeout_seconds`); nguồn của hai số mới là `docs/evidence/edit-eval-002-flux2-klein-4b-sequential-resident.json`. Máy còn trống khoảng 6,3 GiB VRAM khi CORE và giọng nói thường trú, nên tạo ảnh vẫn đủ chỗ; ứng dụng khác dùng thêm hơn khoảng 1,2 GiB VRAM thì tạo ảnh và sửa ảnh bị từ chối, trước đây là khoảng 2,5 GiB.
- **Ảnh tải lên:** nút "Sửa ảnh" có cả trên ảnh PNG, JPEG, WEBP người dùng đính kèm và app còn giữ. Trước đó chỉ ảnh do app tạo mới có nút, dù máy chủ đã nhận id của tệp tải lên.
- **Ảnh đã sửa không bị lạc:** kết quả được gắn vào câu trả lời chứa ảnh gốc (hoặc câu trả lời ngay sau ảnh đính kèm). Trước đó ảnh chỉ hiện trong khung xem trước và không tìm lại được trên giao diện. Nút ghi "Đang sửa…" trong lúc chờ.
- **Ảnh điện thoại chụp dọc:** ảnh có hướng EXIF được dựng thẳng trước khi đưa cho worker (`image_edit_compose`); trước đó worker đọc điểm ảnh nằm ngang như đã lưu. Corpus của EDIT-002 không có EXIF nên byte ảnh vào worker trong lần đo không đổi.
- **Chữ trong ảnh:** hộp thoại nói trước là chữ viết vào ảnh, nhất là chữ tiếng Việt, thường sai.
- **Lỗi tìm thấy khi rà soát, đã sửa:**
  - Job đã xong không bao giờ được dọn nên lần sửa thứ năm bị `generation_capacity`; nay hàng đã xong cũ nhất của chính người dùng nhường chỗ, trừ hàng còn giữ kết quả chưa lưu.
  - Yêu cầu có xuống dòng luôn bị `media_prompt_failed`; nay xuống dòng và tab thành dấu cách.
  - Ảnh trên 16,78 MP bị báo là "bộ lọc an toàn chặn"; nay bộ lọc xem đúng ảnh đã thu nhỏ mà model sẽ xem.
  - Ảnh nền trong suốt mất hình khi điểm ẩn màu đen; nay được đặt lên nền trắng. Mask có hướng EXIF được dựng thẳng cả điểm ảnh.
  - Câu trả lời giữ tối đa 32 tệp (trước là 8) và ảnh sửa không đẩy tệp cũ ra; đầy thì báo tải ảnh từ khung xem trước.
  - Không đọc được cỡ ảnh thì báo lỗi, không còn sửa ở 512x512; khung xem trước đang bận thì chờ tối đa khoảng 15 s.
  - Hội thoại chỉ đọc không bị sửa; tin nhắn đã xóa ở tab khác không bị ghi lại; ảnh sửa không bị ghi là kết quả của công cụ khác khi nén hội thoại.
  - Khi bật bộ viết lại prompt, câu trả lời của `/image` không còn nói "mô hình ảnh chỉ hiểu tiếng Anh" với FLUX.2.
- **Đã bật** trên máy chủ 2026-12-27 12:35 (PR #355, bốn cờ dưới đây). Thử trên web: 3/3 lần sửa đúng yêu cầu khi xem ảnh (37, 34 và 46 s kể cả kiểm tra an toàn); tạo ảnh 61 s ngay sau khi khởi động lại, 29 s lần sau. Ảnh thử đều do AI tạo, chưa thử ảnh chụp thật trên web.
- **Chưa có:** sửa bằng câu nhắn thường trong chat, vẽ vùng cần sửa, và ghép nhiều ảnh trên giao diện.
- **Cờ cần bật cùng nhau:** `ASSISTANT_IMAGE_EDIT=1`, `ASSISTANT_MEDIA_SAFETY=1`, `ASSISTANT_MEDIA_PROMPT_TRANSLATE=always`, `ASSISTANT_MEDIA_PROMPT_UPSAMPLER=1`. Ba cờ sau áp dụng cả cho tạo ảnh. Rollback: bỏ bốn dòng rồi stop và start core.

### 11.5 MODEL-EVAL-VID-001 (video)

- Runner `benchmarks/video_eval.py`: 10 prompt + 5 ảnh I2V (công khai hoặc tổng hợp).
- **Arm:** Wan2.2 I2V A14B Q4_K_M + LoRA lightx2v 4 bước (T2V qua khung đầu do backend ảnh dựng); FastWan 5B chỉ khi đã tải (đợt 3).
- **Cấu hình:** 832×480 và 480×832; 1280×704 chỉ sau khi 480p đạt; số khung theo luật 4k+1, fps do backend cố định (ghi trong envelope).
- **Ghi:** thời gian từng pha (pause, nạp expert 1, khử nhiễu, đổi expert, decode, resume, mux), đỉnh VRAM, RSS, swap, MemAvailable thấp nhất, kết quả hủy giữa chừng (CORE phải chạy lại), dọn job dir.
- **Gate đề xuất:** 0 OOM; MemAvailable ≥ 5 GiB; CORE chạy lại và khỏe sau **mọi** job (kể cả job bị hủy hoặc timeout); job 832×480 ≤ 2400 s; mọi MP4 qua ffprobe; chủ dự án chấm mù ≥ 60 % clip "dùng được".

### 11.6 MODEL-EVAL-LIP-001 (lip sync)

- **Audio:** VieNeu preset (tiếng Việt), giọng của chủ dự án (riêng tư, có đồng ý, ngoài repo), tiếng Anh. **Mặt:** ảnh và video công khai hoặc tổng hợp; mặt của chủ dự án chỉ khi có đồng ý.
- **Đo:** Sync-C/D (syncnet chạy trong sandbox `python -I`), CSIM, MOS do chủ dự án chấm, VRAM, RSS, thời gian, đồng bộ A/V, dọn dẹp khi hủy.
- **Lưu ý:** model syncnet_v2 của upstream là pickle. Trước khi đăng ký phải có bản safetensors chuyển đổi trong sandbox cô lập và ghim sha256, hoặc chọn cách đo khác; trọng số nhận diện cho CSIM cũng phải là safetensors hoặc GGUF.
- **Gate đề xuất:** Sync-C trên audio VieNeu không thấp hơn 80 % số trên audio tiếng Anh; |Δ| A/V ≤ 40 ms trên mọi clip; 0 OOM; CORE chạy lại sau mọi job; MOS trung bình ≥ 3/5.

#### 11.6a Smoke LIP-001 r0 (đăng ký 2026-12-18; không tính vào gate, chạy trước r1)

Mục đích: lần đầu chạy binary audio.cpp đã ghim (§9.4a) trên GPU của máy, trong đúng sandbox của job, để biết CUDA chạy được trong bwrap, model nạp được, CLI ghi đúng sidecar và khung, và đo VRAM/RAM/thời gian thật trước lần đo r1 có đăng ký. Không có nhãn AI hay MP4 ở bước này (r1 làm đủ job).

- **Công cụ:** `benchmarks/lipsync_smoke.py`. Dùng chính các phần của app: chuẩn hóa giọng và video mặt trong sandbox FFmpeg (`normalize_voice`, `reference`), thư mục job của backend (sàn đĩa, 0700, không ở `/tmp`), lệnh `lipsync.audiocpp_command` y như job thêm đúng hai cờ chẩn đoán `--log --metrics`; stdout/stderr vào `<out>/cli.log`; lấy mẫu VRAM đã dùng, MemAvailable và swap (`video_eval.Sampler`); kiểm sidecar bằng `parse_metadata` và kích thước tệp khung = khung × W × H × 3. Khung thô luôn bị xóa cùng thư mục job và không bao giờ ra khỏi đó: chúng chưa có nhãn AI và chưa qua review, nên công cụ không có tùy chọn giữ khung (sửa đổi 2026-12-18 sau review: bỏ `--keep-frames`, vì quy tắc của chủ dự án chỉ cho lip sync người thật khi có nhãn AI hiển thị). `<out>` chỉ chứa `cli.log` và `smoke.json`; `smoke.json` chỉ ghi mã, kích thước, thời gian và SHA-256 của đầu vào, có `eval`, `round: "r0"`, `registered: true`, `gate: false`. Giữ khóa đo `core` (`benchmarks/gpu_measurement_lock.py`) cả lần chạy, từ chối `core_not_paused` khi CORE còn trả lời, không bao giờ khởi động/dừng/pause dịch vụ nào.
- **Đầu vào cố định:** `dub-face-01.mp4` (video mặt của chủ dự án, có đồng ý, ≤ 10 s, một khuôn mặt rõ) và `voice-01.wav` (giọng của chủ dự án, có đồng ý, ≤ 10 s) của corpus `lipsync-eval-v1`, ở thư mục riêng ngoài repo. Seed `20261218`; tham số job của config (20 bước, guidance 1,5, `cache_interval` 3, `frames_per_chunk` 16, 25 fps, 4 luồng), GPU 0, giới hạn 1 500 s.
- **Điều kiện:** không lần đo nào khác đang giữ khóa (ví dụ ADR-221 S0), đã báo các phiên đang làm việc; CORE dừng **không** qua `llama-pause` (bản ghi pause của ADR-228 làm khóa đo từ chối `core_paused`), tức là bằng `down`; CORE **luôn** được bật lại ở bước 5, kể cả khi bước 3 hoặc 4 lỗi.
- **Lệnh chính xác** (từ checkout có commit này; `PY=/home/korosaki-ryukai/Workspace/Server/ai/.venv/bin/python`, `M=/home/korosaki-ryukai/Workspace/Server/ai/models`, `D=<thư mục riêng chứa dub-face-01.mp4 và voice-01.wav>`):
  1. Bất kỳ lúc nào, không GPU: `$PY scripts/lipsync_model_verify.py --models-root $M --cli` → 6 dòng `"ok": true`, exit 0. Không đạt thì dừng, không mở cửa sổ.
  2. Mở cửa sổ: `stacks/bin/aevra-stack down core`, rồi `nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader` (VRAM đã dùng phải gần 0).
  3. Probe CUDA trong sandbox của job: `$PY scripts/lipsync_model_verify.py --models-root $M --gpu-probe --gpu 0` → thêm dòng `cli_devices` `"ok": true` (có `CUDA0`). Probe này mở context CUDA nên được chặn như smoke: giữ khóa đo `core` (owner `lipsync-verify`, từ chối `core_paused` khi có bản ghi pause của ADR-228, từ chối `measurement_lock_held` khi lần đo khác giữ khóa) và từ chối `core_not_paused` khi CORE còn trả lời, trước khi tìm hay bind nút thiết bị nào; khi đó dòng `cli_devices` có `"reason"` là mã từ chối và exit 1. Lỗi thì sang bước 5 và ghi mã; không nới sandbox trong cửa sổ.
  4. Smoke: `$PY -m benchmarks.lipsync_smoke --face $D/dub-face-01.mp4 --voice $D/voice-01.wav --out $HOME/.cache/aevra/lipsync-smoke-r0 --models-root $M` (in một dòng JSON; exit 0 đạt; 2 từ chối trước khi CLI chạy: tệp, đầu vào, thư mục out, khóa, CORE còn trả lời, thiếu nút thiết bị, giọng hoặc mặt bị backend từ chối, thiếu đĩa; 3 CLI đã chạy và lỗi: `worker_failed`, `timeout`, `output_invalid`; 130 bị ngắt: Ctrl-C cho mã `interrupted`, SIGTERM cho mã `cancelled`). Mọi lối ra sau khi lấy khóa đều ghi `smoke.json` với các trường đã tính, gồm `job_dir_removed` và `core_down_after` khi đã có thư mục job.
  5. Luôn luôn: `stacks/bin/aevra-stack up core`, rồi kiểm CORE khỏe (`stacks/bin/aevra-stack status`: CORE chạy và khỏe) trước khi đóng cửa sổ.
  6. Ghi kết quả vào ADR này bằng một commit `bench:` riêng: `code`, `seconds`, `peak_gpu_used_mib`, `min_mem_available_mib`, `swap_growth_mib`, `frames`/`window`, `width`×`height`, các dòng `session.wall_ms` và RTF trong `cli.log`; rồi xóa `$HOME/.cache/aevra/lipsync-smoke-r0` (chỉ chứa `cli.log` và `smoke.json`, không chứa khung).
- **Tiêu chí để sang r1** (không phải gate của LIP-001): `code=ok`; khung trong cửa sổ của giọng; VRAM đỉnh ≤ tổng − 512 MiB; MemAvailable thấp nhất ≥ 4 096 MiB; `job_dir_removed=true`; CORE chạy lại và khỏe. [ĐO-khác, RTX 5090] 9 144 MiB VRAM, RSS 5,15 GB, RTF 13,7; [ƯỚC] máy này chậm hơn 2,5–3 lần, khoảng 3–6 phút cho 10 s ở ≤ 720p. Nếu VRAM vượt, phương án đã có sẵn trong CLI là `--session-option latentsync.mem_saver=true` (cần thêm vào config và đăng ký lại, không đổi trong cửa sổ).

#### 11.6a.1 Kết quả smoke r0 (ghi 2026-12-22)

- **Đầu vào của chủ dự án** (riêng tư, ngoài repo, thư mục `~/.local/state/aevra/lip-eval-inputs` 0700): `dub-face-01.mp4` (h264 576×1024, 30 fps, 8,27 s, 736 771 byte, SHA-256 `cdbd95fd…a408c4b`; track AAC kèm bị backend bỏ khi chuẩn hóa thành video mặt câm 25 fps) và `voice-01.wav` — chủ dự án đặt `voice-01.m4a` (AAC 48 kHz mono, 6,95 s) ở Downloads, orchestrator chuyển đổi bằng FFmpeg sang WAV 48 kHz mono s16 (667 770 byte, SHA-256 `67ae58c2…c39e207c`), đúng phép chuẩn hóa backend làm trong job. `voice-01.m4a` giữ nguyên ở Downloads; corpus `lipsync-eval-v1` gọi file `voice-01.wav` — bản WAV chuyển đổi là tệp được dùng.
- **Timeline:** bước 1 verify 6 dòng `"ok": true` (model + audio_cpp build + gguf header + CLI version/loaders/inspect); cửa sổ mở 01:17:05 (down core), `lip_probe` 01:17:09–01:17:11 exit 0, smoke 01:17:11–01:20:55.
- **Kết quả (`code=ok`, returncode 0):** `seconds` 222,772 (wall ~3,7 phút cho 6,95 s giọng — nhanh hơn ước 3–6 phút cho 10 s); `session.wall_ms` 221 955; **RTF 31,91** (chậm hơn [ƯỚC] 2,5–3× so với 13,7 của 5090 — thực tế là 2,3×, nằm trong ước); `peak_gpu_used_mib` **15 141** ≤ 15 864 (tổng − 512) ✓; `min_mem_available_mib` **19 059** ≥ 4 096 ✓; `swap_growth_mib` 31; khung 175 trong cửa sổ [172, 190] ✓; `width`×`height` 576×1024 (kích thước tham chiếu); `frames_bytes` 309 657 600 = 175 × 576 × 1024 × 3 ✓; `job_dir_removed=true`; `core_down_before=true`, `core_down_after=true`.
- **Sự cố khi đóng cửa sổ (đã khai):** sau khi smoke trả về, tiến trình `audiocpp_cli` còn sống thêm ~2 phút (dọn dẹp CUDA/trình tự thoát) nên `up core` trong driver bị guard từ chối `vram_insufficient` (free 9 591 < 14 336). Orchestrator phát hiện, đợi tiến trình thoát, thấy ~5,9 GiB của ứng dụng desktop (nhiều thể hiện `showtime` 212 MiB + `gnome-remote-desktop-daemon` 213 MiB — đã truy vết, không phải tiến trình lạ) chiếm GPU; dừng các thể hiện `showtime` (dịch vụ DBus, tự sinh lại khi cần), `up core` thành công 01:22, CORE khỏe. Bài học: sau smoke/CLI, chờ tiến trình CLI thoát hẳn trước khi `up core`.
- **Chuyển đổi WAV (khai):** đăng ký §11.6a quy định `voice-01.wav` của chủ dự án; chủ dự án cung cấp `.m4a`. Phép chuyển đổi (FFmpeg `pcm_s16le`, 48 kHz, mono) đúng lệnh chuẩn hóa mà backend sẽ làm trong job, không đổi nội dung; ghi rõ ở đây để không bị coi là đổi đầu vào âm thầm.
- **Điều kiện sang r1: đạt** (`code=ok`; khung trong cửa sổ; VRAM đỉnh ✓; MemAvailable ✓; job dir dọn; CORE chạy lại và khỏe). r1 có thể chạy khi: (a) chủ dự án cho phép — r1 cần SyncNet safetensors chuyển đổi đã đăng ký trước (§11.6 lưu ý), (b) cửa sổ độc quyền tiếp theo.

#### 11.5.1 Kết quả lần chạy (ghi 2026-12-21)

Mục này chỉ ghi kết quả; bản đăng ký ở trên giữ nguyên.

- **Timeline:** smoke worker (bước 3 trong dev_log 2026-12-18, không phải lần đo đăng ký) chạy 13:15:50–13:20:34 (wall 4:44,59; receipt: `seconds` 279,866, `peak_cuda_reserved_mib` 14 618, `peak_rss_mib` 15 865, text 28,2 s / condition 16,2 s / high 87,5 s / low 116,3 s / decode 27,3 s; tệp khung đúng 97 044 480 byte, đã xóa). Lần đo đăng ký bắt đầu 13:21:49 (CORE đã dừng lúc 13:21:47, `down rc=0`), kết thúc 15:56:53; `up core` 15:56:54–15:58:03, CORE khỏe; `DONE` 15:58:03.
- **Điều kiện chạy:** HEAD `331e29fa33967d1a5e8c83a476ce7541e7081572`, worktree sạch, khóa đo `core` owner `video-eval-001` giữ suốt (không bị từ chối, không bị gián đoạn); 5 ảnh I2V tổng hợp bằng backend FLUX.2 đang bật (`ASSISTANT_IMAGE_MODEL=flux2-klein-4b`), vẽ ở kích thước khung đầu 832×512 / 512×832 rồi cắt giữa về kích thước ca 832×480 / 480×832, SHA-256 ghi trong `results.json` (`i2v-01` `299e3f7a…`, `i2v-02` `e1967538…`, `i2v-03` `8f8948da…`, `i2v-04` `b05ac1b6…`, `i2v-05` `eca3334d…`); ảnh chỉ dùng trong `~/.local/state/aevra/vid-eval-i2v`, không vào repo.
- **Deviation nhỏ (không đổi đăng ký, đã khai):** hướng `--out` lần đầu trong driver là `$HOME/.cache/vid-eval-001/r1`, khác dòng lệnh gợi ý ở dev_log (`benchmarks/results/video_eval_r1`); phát hiện trước khi có job nào, đã dừng unit, sửa về đúng đường và chạy lại từ smoke — lần đo đăng ký chỉ chạy một lần, tại `benchmarks/results/video_eval_r1`.
- **Kết quả (evidence `docs/evidence/video-eval-001-wan22-i2v-a14b.json`, SHA-256 `d9f9f2da…b4b16d32`):** 30/30 job `ok` (20 T2V: trung vị 306,4 s, p95 346,8 s; 10 I2V: trung vị 262,5 s, p95 290,7 s), 0 từ chối L1, `max_oom_streak` 0, cả 30 job có `first_frame_model` `flux2-klein-4b` cho T2V, `ai_label` true trên mọi clip, `residency_broken` 0, COMMENT MP4 đúng `AI-generated by Aevra wan22-i2v-a14b@596658fd9ca6`. Worker: `peak_cuda_reserved` trung vị 14 618 MiB (min 14 338, max 14 618), RSS đỉnh trung vị 18 424 MiB (16 703–19 518), giây worker trung vị 248,2 s (233–293), mux trung vị 0,97 s.
- **Gates:** G1 ✓ (30/30, 0 OOM), G2 ✓ (trung vị 291,75 s ≤ 1 200 s; max worker 293,4 s ≤ 1 800 s), G4 ✓ (0/30 bị chặn), G5 ✓, G7 ✓; **G3 ✗** — đỉnh `memory.used` NVML lớn nhất 15 908 MiB > 16 376 − 512 = 15 864 MiB (vượt 44 MiB; mọi job 15,5–15,9 GiB, đỉnh torch reserved chỉ 14 618 MiB nên phần vượt là cache/overhead CUDA ngoài phần torch đã reserve), và swap tăng lớn nhất 5 096 MiB > 1 024 MiB (t2v-vi-01; các job khác 0–4 218 MiB). MemAvailable thấp nhất 12 249 MiB ≥ 5 120 MiB ✓. Không có OOM, không có job bị hủy, thư mục job luôn dọn.
- **G6 (chấm mù của chủ dự án, chấm 2026-12-21/22):** đạt. 30/30 clip được chấm trên bảng mù (`blind_prompt_sheet.csv`: mỗi clip ghép đúng prompt English mà mô hình nhận — kể cả ca tiếng Việt vì theo đăng ký bản dịch English cố định được viết trước khi chạy; `mode_hint` chỉ t2v/i2v, không lộ id ca, không lộ nhóm VI/EN; `key.json` chỉ mở sau khi chấm xong). adherence trung bình **5,00** (≥ 3,0), motion **3,60** (≥ 3,0), artifacts 3,33 (tham khảo); t2v-en adherence 5,00 / motion 3,90, t2v-vi adherence 5,00 / motion 3,60 — |Δ| 0,00 và 0,30, cả hai ≤ 0,5. Ghi chú chủ dự án: adherence 5/30 dòng (nội dung đúng mô tả), các lỗi motion/artifacts là "mây không theo bàn xoay", "kim tiêm đi ngược thực tế", "texture sôi/méo", "xe di chuyển từng khối" — đúng kiểu lỗi trượt chuyển động mà gate artifacts không trượt nhưng motion 3,6 cho thấy có. Bảng gốc ghi ở mã `cp1258` của chủ dự án; đã chuyển về UTF-8 không đổi số điểm, bản gốc lưu `/tmp` rồi xóa. Kết luận G6: **đạt**.
- **Kết luận theo đăng ký:** sau khi chủ dự án chấm mù, mọi gate chất lượng đạt (G1, G2, G4, G5, G6, G7) — chỉ **G3 trượt** (đỉnh NVML vượt 44 MiB; swap tăng trên host) ⇒ cờ `ASSISTANT_VIDEO_GENERATION_ENABLED` giữ tắt; kết quả ghi nguyên trạng. `proposed_envelope` chưa được đề xuất vì gate không sạch; nếu chủ dự án muốn nới G3 (đỉnh NVML gồm overhead CUDA mà torch không reserve; swap tăng do áp lực page-cache trên host 30 GB, không đe dọa OOM vì MemAvailable luôn ≥ 12 GiB) thì phải là sửa đổi `bench:` riêng có duyệt, rồi đo lại trong vòng mới. Chất lượng model do chủ dự án chấm là "rất tốt"; duyệt tính năng video là quyết định của chủ dự án khi nới G3.
- **Cửa sổ:** 13:12:01 (down core lần 1) – 15:58:03 (`up core` lần cuối xong), toàn bộ trong khóa; đã thông báo AI Local, New UI, phiên ADR-229 trước khi mở; AI Local đã chờ đến tin "xong" rồi mới lấy khóa r3 của ADR-222.

## 12. Gói công việc

Mỗi PR có cờ tắt mặc định, giữ byte-identical khi cờ tắt, test bằng fake. Số đo thật nằm ở commit `bench:` riêng.

| WP | Nội dung | Phụ thuộc |
|---|---|---|
| WP0 | ADR-227 này; sửa đổi ADR-204, screening §6, capability plan §3.5a; dev_log | — |
| WP1 | Merge ADR-223 (telemetry `ASSISTANT_GPU_TELEMETRY=0`, `fetch_model.py`); `configs/candidates/*.json` cho 11 mục đợt "now" (SHA đầy đủ, `include` chính xác, `expected_bytes`, `pickle_refused`) | — |
| WP2 | RAG reranker không phụ thuộc model (§9.5) | ADR-224, WP1 |
| WP3 | RAG embedder Nemotron (§9.5) | WP1, ADR-221 PR 5a |
| WP4 | `bench:` MODEL-EVAL-002 | WP2, WP3 |
| WP5 | Dịch prompt media (§6). Test bắt buộc: với backend hoặc kind mới, prompt ASCII (cả tiếng Anh thuần) gặp timeout, lỗi gateway, JSON hỏng, thiếu `refuse`/`category` hoặc quá trần từ thì trả `media_prompt_failed` và **không** worker nào khởi động (fake worker đếm 0 lần chạy); hủy giữa lời gọi dịch không khởi động worker; nhánh ASCII nguyên văn chỉ còn ở đường `sd15` + schema `{"prompt"}` + mọi cờ tắt, byte giữ nguyên (TPE-2) | — |
| WP6 | IMG-1: đưa ADR-226 vào, bỏ bỏ-qua-dịch, ensemble an toàn | WP5 |
| WP7 | INFRA-2: lease kind `exclusive`, `core_paused` ở lối vào admission (ADR-228) | — |
| WP8 | INFRA-3: `llama-pause`/`llama-resume` với gate VRAM và MemAvailable (ADR-228); luật khóa đo của §8: pause chỉ cho token của khóa sống duy nhất, resume không bị khóa chặn. Test: không token, token lệch, khóa `foreign`/`invalid`, thêm khóa của lần đo khác đều từ chối; resume khi có khóa sống vẫn chạy; `--job` lệch là no-op | — |
| WP9 | INFRA-4: `gpu_broker.py`, aevra-shell kind `gpu`, dead-man, banner UI, `ASSISTANT_GPU_EXCLUSIVE_JOBS=0` (ADR-228). Test: dead-man đặt trước compose stop (lỗi `systemd-run` thì không dừng gì); compose stop lỗi và `gpu_release_unverified` đều resume ngay và giữ dead-man; dead-man giết scope của job rồi thử lại 10 lần, hết lượt thì `core_resume_failed` + `aevra_gpu_deadman_exhausted`; chết giữa mọi bước sau khi đặt dead-man vẫn để lại đồng hồ | WP7, WP8 |
| WP10 | Port v2, `GenerationJobs` theo kind, artifact mp4/wav (§5); quét job dir khi khởi động (§8), test với thư mục còn sót sau kill giả lập | — |
| WP11 | Sandbox mux ffmpeg, profile review (§5) | WP10 |
| WP12 | An toàn L0–L4: `media_safety.py`, `media_review.py` (§7) | WP5, WP10 |
| WP13 | `bench:` MODEL-EVAL-IMG-001 | WP6, (WP9 cho 1024 độc quyền) |
| WP14 | IMG-2 sửa ảnh, `/edit` | WP6, WP10, WP12 |
| WP15 | VID-3 worker video, `/video`, `benchmarks/video_eval.py` | WP9–WP12 |
| WP16 | TTS độc lập, `/tts` | WP10 |
| WP17 | Lip sync, audio.cpp, thẻ đồng ý | WP9–WP12, WP15, WP16 |
| WP18 | Kích hoạt qua `common.env` sau khi chủ dự án xem số đo | từng lần đo |

**Phương án khi broker chậm:** chỉ chạy ảnh ở chế độ chung (FLUX `cuda-sequential` cạnh CORE, SD 1.5 rollback); sửa ảnh ở chế độ chung chỉ khi mode đó có `edit_max_references` đo được (§9.2.1). Video và lip sync chỉ chạy trong cửa sổ do chủ dự án hẹn, bằng runner benchmark: runner lấy `MeasurementLock` trước, rồi dừng CORE qua đường của người giữ khóa `aevra-stack llama-pause core --measurement-token <token>` (WP8, không cần broker của WP9), và luôn chạy `aevra-stack llama-resume core` trong `finally`. Không dùng `aevra-stack down` (guard #245 từ chối khi có khóa sống) và không dùng `--override-measurement-lock`. Phương án này cần WP8; khi đó cờ video và lip sync trong app vẫn tắt.

## 13. Quyết định còn mở của chủ dự án

| # | Câu hỏi | Đề xuất của ADR | Chặn |
|---|---|---|---|
| O1 | Có tự chấp nhận giấy phép FLUX Kommunity trên HF cho `black-forest-labs/flux-3-image-klein` không? (bắt buộc lọc nội dung, cấm bản sao số người thật, BFL có thể thu hồi) | Có thì FLUX 3 là model chính cho tạo và sửa ảnh; không thì Z-Image-Turbo cho tạo ảnh, klein 4B cho sửa ảnh | Đợt 2, arm IMG-001/EDIT-001 |
| O2 | Duyệt thứ tự: đợt "now" → đo RAG → xóa arm thua → đợt 2? Có thêm hoặc dọn đĩa cho đợt 3 không? | Theo thứ tự này | Đợt 2, đợt 3 |
| O3 | Cho phép tạm dừng CORE (chat và voice) khi chạy video, lip sync, ảnh 1024? Thời lượng tối đa mỗi job (đề xuất 2400 s)? Có khung giờ cấm không? | Cho phép, 2400 s, cấm khi có lần đo đăng ký | WP9, VID-001, LIP-001 |
| O4 | Các encoder đông cứng chỉ chạy trong job (Qwen3-VL-4B, Qwen3-4B, umT5, Whisper, Qwen2.5-VL-7B) có vi phạm quy tắc "chỉ một LLM chat Qwen3.5-9B" không? | Không vi phạm: chúng không sinh văn bản chat | Mọi model ảnh và video |
| O5 | Có cho sửa ảnh và lip sync khuôn mặt hoặc giọng người thật? Nhãn "AI" hiển thị có bật mặc định cho cả ảnh? | Chỉ mặt và giọng của chủ dự án hoặc người tổng hợp, mỗi lần có thẻ đồng ý; không nhân bản giọng người khác; nhãn bật mặc định | WP14, WP17 |
| O6 | Chấp nhận điều khoản Llama 3.2 Community của `llama-nemotron-rerank-1b-v2`? | Nếu không: dùng Nemotron-3.5-Rerank-1B (OpenMDW thuần, kém khoảng 1,4 điểm, CI chồng nhau) | WP2 live |
| O7 | Cho build audio.cpp (Apache, C++ từ GitHub, ghim commit)? Chấp nhận trọng số InsightFace phi thương mại (chỉ dùng riêng tư)? Sau này cho chạy ComfyUI (GPL-3.0, tiến trình riêng) cho LongCat/InfiniteTalk? | Có cho audio.cpp và InsightFace riêng tư; ComfyUI để sau | WP17 |
| O8 | Nếu Nemotron-1B thắng MODEL-EVAL-002, cho tạo collection mới và re-index toàn bộ trên GPU (giữ `_v1`)? | Có, trong cửa sổ rảnh | WP3 live |
| O9 | Khi CORE không chạy lại được sau job: giữ kết quả chờ duyệt tối đa 10 phút hay xóa ngay? CORE vision review (L3) có bắt buộc cho tạo ảnh từ chữ không? | Xóa ngay (fail-closed); L3 cho tạo ảnh từ chữ bật sau khi đo | WP12 |

### 13.1. Trả lời của chủ dự án (2026-12-18)

Chủ dự án đã trả lời qua câu hỏi trực tiếp trong phiên làm việc:

- **O1:** chấp nhận FLUX 3 Image Klein làm model chính cho tạo và sửa ảnh. Chủ dự án tự chấp nhận giấy phép FLUX Kommunity trên HF và tự tải bằng token của mình; Claude không cầm token. Trong lúc chờ, FLUX.2 klein 4B chạy trước. Z-Image-Turbo không tải.
- **O3:** cho phép tạm dừng CORE cho job độc quyền. Mỗi job phải có một thẻ duyệt riêng, và CORE luôn được khởi động lại sau job, kể cả khi job lỗi. Thời lượng tối đa giữ theo đề xuất 2400 s và cấm chạy khi có lần đo đăng ký.
- **O5:** cho phép sửa ảnh và lip sync với mọi người thật. Mỗi lần đều phải có thẻ đồng ý và nhãn AI hiển thị (bật mặc định). Mức này rộng hơn đề xuất ban đầu; nghĩa vụ của giấy phép FLUX (cấm bản sao số trái phép) vẫn áp dụng, nên thẻ đồng ý phải nêu rõ người dùng xác nhận có quyền với khuôn mặt hoặc giọng nói đó.
- **O6:** chấp nhận điều khoản Llama 3.2 Community cho `llama-nemotron-rerank-1b-v2`.
- **O7:** cho build audio.cpp (ghim commit), chấp nhận trọng số InsightFace phi thương mại cho dùng riêng tư, và cho phép ComfyUI (GPL-3.0, tiến trình riêng) cho LongCat-Video-Avatar và InfiniteTalk.
- **O8:** cho phép tạo collection mới và re-index toàn bộ nếu Nemotron-1B thắng MODEL-EVAL-002, giữ `_v1` để rollback.
- **O5, nhãn AI (2026-12-18, quyết định cuối):** sau khi chọn thoáng qua "chỉ metadata", chủ dự án chốt "Tắt hẳn: giữ thành cờ để anh tự bật khi cần chia sẻ". Nhãn AI trên ảnh tạo hoặc sửa, video, lip sync và giọng đọc **tắt mặc định**; cờ `ASSISTANT_MEDIA_AI_LABEL` = `off` | `metadata` | `visible` (§7). Câu "nhãn AI hiển thị (bật mặc định)" ở mục O5 phía trên được thay bằng quyết định này; phần thẻ đồng ý giữ nguyên. Cơ sở giấy phép: §2.e(ii) của giấy phép FLUX Kommunity (câu trích đã đối chiếu với `models/candidates/image/flux3-image-klein-fp8r/LICENSE.md` dòng 33) đòi công bố nội dung do AI tạo hoặc sửa "to the extent required under applicable law" (trong phạm vi luật áp dụng yêu cầu), tức để nghĩa vụ công bố cho luật áp dụng; trên cơ sở đó chủ dự án quyết định để nhãn tắt mặc định. ADR này **không** kết luận rằng dùng riêng tư thì không cần nhãn: điều đó tùy luật nơi dùng hoặc chia sẻ. Câu trên chỉ nói về FLUX (tạo và sửa ảnh). Điều khoản dùng của Wan2.2 (video), LatentSync (openrail++, có hạn chế sử dụng; lip sync) và VieNeu (giọng đọc) **chưa được rà** về nghĩa vụ công bố: máy này không có bản giấy phép của chúng trong `models/candidates/` (chỉ có README), nên tắt nhãn mặc định cho video, lip sync và giọng đọc là quyết định của chủ dự án, chưa có kiểm tra giấy phép đi kèm. Hệ quả: **khi chia sẻ đầu ra ở nơi luật đòi công bố, chủ dự án phải tự bật nhãn** (`metadata` hoặc `visible`, kèm `ASSISTANT_MEDIA_SAFETY=1`) trước khi tạo tệp đó; tệp đã tạo khi cờ tắt không được gắn nhãn về sau.
- **O2, O4, O9:** chưa có câu trả lời riêng; áp dụng phương án mặc định trong bảng trên.

## 14. Sửa đổi các tài liệu khác

### 14.1 ADR-204

Thêm mục "Sửa đổi 2026-12-17 (ADR-227)" ở cuối ADR-204: SD 1.5 sẽ được thay (D3) và chỉ còn là rollback; §4 câu "CORE stays resident" không còn đúng cho job độc quyền (D6, ADR-228); §5 admission có thêm trạng thái `core_paused`; bước viết lại tiếng Anh được tổng quát hóa thành dịch cho mọi backend (§6), đường SD 1.5 giữ byte; bộ lọc an toàn thành một lớp trong L0–L4 (§7).

### 14.2 ADR-226 §7 (khi ADR-226 vào production)

ADR-226 hiện chỉ ở nhánh `feat/image-flux2-klein`. Khi nhánh đó vào production (WP6), §7 phải được sửa: với FLUX, `/image` **không** còn gửi mô tả nguyên văn; host luôn dịch bằng CORE theo §6 (D4). Thuộc tính `prompt_language == "any"` chỉ còn tác dụng khi `ASSISTANT_MEDIA_PROMPT_TRANSLATE=backend`, dùng cho arm A/B của MODEL-EVAL-IMG-001. Mục §6 (envelope, chế độ độc quyền) của ADR-226 nối vào broker của ADR-228 qua tham số `exclusive_broker`.

### 14.3 `docs/GENERATION_CANDIDATE_SCREENING.md`

Thêm §6: ngày 2026-12-17 chủ dự án gỡ NO-GO cho video, kèm điều kiện. Không xóa lịch sử các mục trước.

### 14.4 `docs/AEVRA_AGENT_CAPABILITY_PLAN.md` §3.5a

Thêm ghi chú cập nhật: trạng thái ảnh theo ADR-204/226/227, và hợp đồng artifact MP4/WAV ở §5 của ADR này.

## 15. Rủi ro

1. Thời gian pause/resume CORE cộng với lần đọc trọng số lạnh ([ĐO] lần chạy FLUX klein 4B trên **CPU**, 256 px, 1 bước, mất 522 s cho cả lần chạy, phần lớn là iowait khi đọc lạnh 16 GB trong lúc phiên khác cũng đọc đĩa; ADR-226 §9. Thời gian đọc lạnh của job GPU chưa đo). Job đầu tiên sau khi dừng có thể mất vài phút; cần page cache ấm và ETA đo được.
2. L3 phụ thuộc việc CORE chạy lại được. Nếu không, kết quả bị mất (fail-closed), trừ khi chủ dự án chọn giữ chờ duyệt (O9).
3. Tỉ lệ báo nhầm và bỏ sót của checker CLIP và Falconsai trên ảnh FLUX và video chưa biết.
4. Lip sync người thật là rủi ro deepfake; cần chính sách của chủ dự án (O5).
5. Sửa văn bản catalog đổi byte TPE-2; phải đo lại identity.
6. Chạy worker diffusion trong bwrap (không mạng) cần bind `/dev/nvidia*`; là việc hardening riêng, có smoke test CUDA.
7. Vòng đổi expert của Wan trong diffusers là mã tự viết, chưa có; nếu không đạt, LightX2V (Apache, headless) là phương án thay.
8. Giấy phép FLUX Kommunity có thể bị BFL thu hồi; vì vậy klein 4B (Apache) và SD 1.5 luôn được giữ làm rollback.
9. Đĩa: biên trên sàn 40 GB mỏng sau đợt "now"; đợt 2 chỉ an toàn sau khi xóa các arm RAG thua.

## 16. Danh sách model hiện hành (chủ dự án chốt 2026-12-25, cập nhật 2026-12-26)

Mục này thay bảng §3 ở phần chọn model và thay D1, D3 ở phần lip sync và SD 1.5. Các mục trước giữ nguyên làm lịch sử.

| Việc | Model | Trạng thái |
|---|---|---|
| Chat, xem ảnh | Qwen3.5-9B Q6_K và mmproj | đang chạy |
| OCR (ảnh chụp, trang scan) | Qwen3.5-9B Q6_K và mmproj | đang chạy; OvisOCR3 và Nemotron-3.5-Parse trượt gate (ADR-225 §9) |
| Tìm tài liệu | Qwen3-Embedding-0.6B (CPU) | đang chạy |
| Giọng nói thành chữ | Qwen3-ASR-0.6B (CUDA) và Silero VAD v5 (CPU) | đang chạy, chỉ đọc chính tả |
| Đọc thành tiếng | VieNeu-TTS v3 Turbo, giọng Trúc Ly (CPU) | đang chạy |
| Tạo ảnh | FLUX.2 [klein] 4B | đang chạy (ADR-226 §14) |
| Sửa ảnh | FLUX.2 [klein] 4B | đang chạy từ 2026-12-27 (§11.4.5) |
| Nhạc | ACE Music V1 Flash Q8 | đang chạy từ 2026-12-27 21:44 (ADR-234) |
| Video | Wan2.2 I2V A14B Q4_K_M và LoRA lightx2v | đang chạy từ 2026-12-27 21:02 (§17) |

- **Bỏ lip sync.** Chủ dự án xem năm clip LatentSync 1.6 và đánh giá chưa đạt (miệng mờ, nhấp nháy, sai khẩu hình). App không còn dựng backend này, cờ cũ bị preflight từ chối. Mã nguồn, runner đo và số đo cũ còn trong kho; tệp model còn trên đĩa cho tới khi chủ dự án cho xóa.
- **Bỏ SD 1.5 làm model tạo ảnh** (ADR-226 §15). Thư mục `safety_checker/` và `feature_extractor/` của snapshot vẫn bắt buộc vì mọi ảnh đều qua bộ lọc này.
- Rủi ro 8 ở §15 đổi theo: đường lui khi mất giấy phép FLUX Kommunity là FLUX.2 klein 4B (Apache), không còn SD 1.5.

## 17. Tạo video trong app (2026-12-27)

**Quyết định của chủ dự án:** nối Wan2.2 I2V A14B vào Aevra, nới hai giới hạn bộ nhớ của G3 trong VID-001, thử dừng và bật lại chat thật rồi mới bật. Mỗi clip vẫn phải có người dùng bấm duyệt.

**Giới hạn nới (G3 của VID-001):**

| | Đăng ký | Đo được | Nay |
|---|---|---|---|
| Đỉnh GPU | 15 864 MiB | 15 908 MiB (vượt 44 MiB) | chấp nhận, 30/30 clip không hết bộ nhớ GPU |
| Swap tăng thêm | 1024 MiB | 5096 MiB | chấp nhận, vì chat đã dừng trong lúc này |

Kết quả của VID-001 giữ nguyên là G3 không đạt; đây là quyết định dùng, không phải sửa kết quả.

**Một clip chạy thế nào:**

1. CORE dịch và kiểm yêu cầu. Nếu không có ảnh, FLUX.2 vẽ khung đầu, và khung đó cũng được kiểm.
2. Thẻ duyệt hiện ra. Chat vẫn dùng được trong lúc chờ. Không duyệt trong 5 phút thì hết hạn.
3. Duyệt rồi thì CORE dừng, worker chạy trên GPU, sau đó CORE bật lại (số đo ở ADR-228 §8). Trong lúc này chat báo ngay là đang tạm dừng.
4. CORE đã về thì xem lại clip. Đạt mới lưu MP4; không đạt thì không giữ gì.

**Quy tắc:**

- 832×480 hoặc 480×832, 16 khung mỗi giây, mỗi cảnh tối đa 5 giây (clip dài tới 30 giây: mục 17.1), không có tiếng, trừ nhạc nền khi người dùng chọn (ADR-235 §3.1, từ 2026-12-28).
- Dùng ảnh của người dùng làm khung đầu thì phải xác nhận có quyền dùng ảnh đó.
- Chỉ bắt đầu qua `POST /generations`. `POST /gpu/jobs` với loại `video` trả 422, vì thẻ không có đầu vào sẽ dừng chat vô ích. Khi mọi cờ GPU tắt, câu trả lời vẫn là 503 như cũ.
- Thẻ chỉ duyệt được trên máy chủ, không duyệt được qua tailnet (ADR-228).
- Worker cần 20 GiB RAM khả dụng sau khi CORE dừng. Không đủ thì clip dừng với `video_memory_insufficient` và CORE bật lại. Không nên tạo clip khi máy đang chạy CI hay việc nặng khác.
- Hủy lúc nào cũng được. Nếu worker đang chạy thì lệnh hủy chờ tới khi CORE về.

**Rà soát trước khi bật:** hai lượt độc lập, chạy với host giả ở mọi thời điểm hủy và mọi kiểu worker chết. Không có đường nào để CORE không được bật lại hoặc worker chạy khi chưa duyệt. Năm lỗi nhỏ đã sửa và có test: hủy đúng lúc đóng gói clip vẫn lưu clip; clip đã xong bị bỏ khi có ba job khác xếp hàng trước; clip bị hủy còn nằm trong bộ nhớ; tệp tạm còn lại khi app tắt giữa chừng; mã lỗi của `POST /gpu/jobs` khi cờ tắt.

**Chạy thật sau khi bật (2026-12-27, bản `931a02dd`):** chủ dự án vắng máy và cho phép người vận hành tự duyệt clip thử tới 8 giờ sáng 2026-12-28.

| Lần thử | Kết quả |
|---|---|
| Không duyệt | thẻ hết hạn sau 5 phút, không có gì chạy, chat trả lời bình thường trong lúc chờ |
| Clip 5 giây, 832×480 (con thuyền gỗ lúc bình minh) | worker chạy 3 phút 30 giây; chat dừng tổng cộng 4 phút 6 giây; MP4 652 KB, 81 khung, qua cả hai lớp kiểm nội dung; hình đúng yêu cầu và ổn định |
| Clip 3 giây, 480×832, khung đầu là ảnh con mèo do Aevra vẽ (bản `3e9d3093`) | chat dừng 3 phút 27 giây; từ lúc duyệt tới lúc có tệp 3 phút 54 giây; 49 khung; mèo chớp mắt, ngoảnh ra cửa sổ như yêu cầu; xem được ngay trong chat |
| Hủy sau 43 giây | worker dừng trong 2 giây, chat bật lại, không giữ clip |

Vẽ khung đầu mất khoảng 50 giây ở lần sau một clip, vì Wan đẩy tệp FLUX.2 ra khỏi bộ nhớ đệm. Thẻ vẫn ghi mức chặn trên là 13 phút.

**Nhắn bằng câu thường (sửa sau khi thử trên web):** câu "Làm ảnh này thành video 3 giây, chú mèo chớp mắt…" không mở biểu mẫu. Model chat trả lời là không làm được và giới thiệu ba dịch vụ trả tiền bên ngoài. Nay:

- Tin nhắn có nhắc tới video, clip hay ảnh chuyển động thì trang web hỏi máy chủ trước khi gửi (`POST /generations/wish`). CORE đọc câu đó và trả lời theo mẫu đóng: có xin làm clip không, cảnh gì, mấy giây, khổ nào, có từ ảnh trong hội thoại không. Mất khoảng 0,6 giây.
- Xin làm clip thì biểu mẫu video mở ngay, điền sẵn, chọn sẵn ảnh mới nhất nếu câu nói tới ảnh. Người dùng vẫn phải đánh dấu có quyền dùng ảnh và duyệt thẻ. Nút "Gửi như tin nhắn" gửi câu đó vào chat nếu app hiểu nhầm. Mọi câu khác, kể cả khi hỏi không được hoặc CORE bận quá 10 giây, đi vào chat như thường. Trong lúc chờ, bấm Dừng hoặc sửa tin nhắn thì không có gì được gửi, chữ vẫn nằm trong ô nhập.
- Bản đầu dùng danh sách từ, và một lượt rà soát độc lập cho thấy nó chặn nhầm 40 trên 68 câu ("viết kịch bản video giúp mình"). Hỏi CORE thì đúng 124 trên 129 câu của lượt rà soát, không chặn nhầm câu nào; và 17 trên 17 câu soạn sau khi chốt. Năm câu sai là "Tôi muốn một video về mưa", "Cho tôi một video về mưa" (vào chat) và ba câu dùng "nó" thay cho ảnh (biểu mẫu mở nhưng chưa chọn ảnh).
- Khi tin nhắn nói tới việc làm clip mà vẫn đi vào chat (app khác, câu lạ), model được báo máy chủ tự làm được video bằng `/video`.

**Rollback:** `ASSISTANT_VIDEO_GENERATION_ENABLED=0` rồi khởi động lại core. Gỡ hẳn broker theo ADR-228 §7.1.

### 17.1 Clip không lời tới 30 giây (2026-12-28)

**Vấn đề:** chủ dự án gõ "/video hoàng hôn trên biển, sóng vỗ nhẹ, khoảng 30 giây" và khung tạo video mở với 5 giây, không báo gì. Wan2.2 chỉ quay được 5 giây mỗi lần.

**Quyết định:** clip từ 6 đến 30 giây là nhiều cảnh 3–5 giây của cùng một nơi, nối lại.

1. Bộ lọc câu nhờ kiểm nguyên văn, không viết lại.
2. CORE chia câu nhờ thành một bối cảnh, một chủ thể và N cảnh, trong một lượt hỏi có mẫu đóng (`shot_writer.py`). Lượt này cũng kiểm nội dung lần nữa. Hỏng hai lần thì job dừng với `video_shots_failed`, chưa vẽ gì.
3. FLUX.2 vẽ ảnh của cảnh đầu, rồi sửa ảnh đó thành ảnh mở đầu của từng cảnh sau. Mọi ảnh qua bộ lọc ảnh trước khi có thẻ duyệt.
4. Một thẻ duyệt, một lần dừng CORE, một lần chạy worker cho mọi cảnh. Nhạc nền nếu có thì liền suốt clip.
5. Lớp xem lại chạy một vòng 8 khung cho **mỗi** cảnh, nên clip dài không được xem thưa hơn clip ngắn. Một khung bị chặn là bỏ cả clip.

**Quy tắc:**

- Clip 1–5 giây đi đúng đường cũ. Clip từ ảnh của người dùng vẫn tối đa 5 giây, vì ảnh đó chỉ là một góc máy và không được sửa thành góc khác.
- Thời gian được duyệt cho GPU là 300 giây cộng 200 giây mỗi cảnh: 1500 giây cho clip 30 giây, thẻ ghi khoảng 28 phút.
- Khung tạo video nói rõ khi độ dài muốn có vượt mức tối đa, và nhắc kiểm lại ô Độ dài khi tin nhắn có số thời gian mà Aevra không chắc là độ dài clip.
- Không có cờ mới. Cần `ASSISTANT_IMAGE_EDIT` bật; tắt thì clip vẫn tối đa 5 giây như trước.

**Đo khi phát triển, trên CORE thật:**

| Phép thử | Kết quả |
|---|---|
| Đọc độ dài trong 40 câu | câu hỏi cũ sai 5, câu hỏi mới sai 3. "2 phút", "1 phút rưỡi", "5 phút" nay đọc đúng. Không câu nào bị nhầm giữa xin clip và không xin clip, ở cả hai |
| Thời gian thuộc câu chuyện ("chạy bộ 5 phút", "đếm ngược 10 giây") | vẫn bị đọc thành độ dài: 3 trong 40 câu trên và 4 trong 12 câu mới. Một cách viết khác của câu hỏi cho kết quả y hệt nên không dùng. Người dùng thấy độ dài trong khung trước khi tạo |
| Chia cảnh, bản đầu, 10 mô tả | thêm một ngư dân vào cảnh hoàng hôn và một cô gái vào phố cổ; câu không dấu "chu tho di tim ca rot" thành con sóc |
| Chia cảnh, sau khi sửa, 11 mô tả | 10 đúng, không thêm người. CORE viết lại câu có đủ dấu trước khi chia cảnh. Câu còn sai: "hoat hinh con voi con tam suoi" thành voi và tê giác |
| Ảnh mở đầu bằng FLUX.2, 5 mô tả, 23 ảnh | cả 5 bộ giữ cùng một nơi và cùng nhân vật; khoảng 17 giây mỗi ảnh, chat vẫn chạy. Ảnh "medium shot" gần trùng khung với ảnh đầu ở 2 bộ và một ảnh cuối đổi sang màu xanh đêm |
| Vẽ lại 6 ảnh "medium shot" với lời tả góc máy rõ hơn | máy quay gần hơn hẳn ở cảnh thỏ, gần hơn một chút ở cảnh vườn sen. CORE cũng được dặn không đổi ánh sáng ở cảnh cuối; chạy lại 11 mô tả không còn cảnh đêm nào |

**Clip 30 giây thật đầu tiên (2026-12-28 18:51, bản `dff336b0`, hoàng hôn trên biển, 6 cảnh): quay xong nhưng không lưu được.**

| Phần | Số đo |
|---|---|
| Vẽ và lọc 6 ảnh mở đầu, chat vẫn chạy | 2 phút 15 giây từ lúc bấm tạo tới thẻ duyệt |
| Chat dừng | 16 phút 0 giây (18:51:35 tới 19:07:35); thẻ ghi tối đa 28 phút |
| Worker trên GPU | 924 giây trong 1500 giây được duyệt |
| RAM còn trống thấp nhất, swap cao nhất | 13.977 MiB, 7.140 MiB trong 8.191 MiB |
| Xem lại | 3 cảnh đạt, cảnh 4 hết giờ; không khung nào bị đánh dấu |

Lý do mất clip ở mục 17.2.

**Clip 30 giây thật thứ hai (2026-12-28 21:23, bản `0f979d89`, cùng câu nhờ): đạt, 30,4 giây, 486 khung.**

| Phần | Số đo |
|---|---|
| Vẽ và lọc 6 ảnh mở đầu | 1 phút 53 giây; một lần trước đó mất gần 4 phút vì phải đọc lại model từ ổ đĩa |
| Chat dừng | 16 phút 43 giây |
| Ghép, xem lại 6 vòng và lưu | 1 phút 54 giây; mọi vòng đạt, CORE không bận |
| RAM còn trống thấp nhất, swap cao nhất | 13.802 MiB, 8.191 MiB trong 8.191 MiB (swap đầy, đã dùng khoảng 6,3 GiB trước khi quay) |
| Chỗ nối | 5 chỗ cắt thẳng, đúng ở khung 81, 162, 243, 324, 405; không có khung hỏng quanh chỗ cắt |
| Hình | cả 6 cảnh cùng một bãi biển. Cảnh 3 (cận bọt sóng) màu vàng nhạt, sáng hơn hẳn 5 cảnh cam tím còn lại |

Hai thẻ duyệt trước đó hết hạn sau 5 phút mà chưa được bấm.

### 17.2 Bước xem lại chờ khi CORE bận (2026-12-28)

**Vấn đề:** lớp xem lại hỏi CORE một lần cho mỗi cảnh, tối đa 45 giây. Lúc xem cảnh 4, một chương trình khác đang gọi thẳng CORE ở cổng 8080 nên câu hỏi hết giờ, và cả clip 16 phút bị bỏ. Chat trong Aevra không gây lỗi này, vì nó dùng chung hàng chờ với job; chỉ chương trình gọi thẳng CORE mới chen vào được.

**Quyết định:** với video và clip có lời thoại, khi CORE không trả lời vì bận, tạm mất hoặc hết giờ, bước xem lại hỏi lại sau 5 giây, tối đa khoảng 5 phút cho mỗi cảnh.

- Bộ lọc không đổi: chỉ câu trả lời đúng là SAFE mới giữ clip. Câu trả lời nào cũng chỉ được tính một lần, không hỏi lại để đổi kết quả. Câu trả lời sai định dạng vẫn từ chối ngay. Hết thời gian chờ thì vẫn bỏ clip.
- Ảnh và sửa ảnh giữ một lần hỏi như cũ, vì làm lại nhanh.
- Giới hạn chung của bước xem lại tăng từ 420 lên 720 giây mỗi cảnh để đủ chỗ cho thời gian chờ. Trong lúc đó chat trong Aevra xếp hàng.
- Trang ghi "Đang kiểm tra video trước khi lưu…" ở bước này; trước đây dòng "Đang ghép các khung hình" đứng yên tới lúc xong.

**Rollback:** hoàn tác commit. Không có cờ và không có migration.

### 17.3 Cảnh chỉ có nơi chốn: cắt các góc từ một ảnh lớn (2026-12-29)

**Vấn đề:** chủ dự án xem clip hoàng hôn 30 giây và thấy các góc quay không khớp nhau. Mỗi góc là một lần FLUX.2 vẽ lại ảnh đầu, nên bờ biển, mặt trời và màu trời đổi theo từng cảnh. Khoảng cách màu (Lab) so với cảnh 1 của năm cảnh sau là 3,4, 24,2, 6,0, 23,9 và 7,5.

**Quyết định:** khi clip chỉ quay một nơi, FLUX.2 vẽ một ảnh lớn 1024 × 640 và mọi cảnh là một phần của ảnh đó, từ 55% tới 100% bề ngang. Mặt trời và đường chân trời vì vậy luôn ở một chỗ.

- CORE trả lời một câu hỏi đóng khi chia cảnh: chủ thể là người, con vật, xe, nhân vật, đồ vật, nơi chốn, thiên nhiên hay thời tiết. Ba loại cuối đi theo cách mới.
- Clip có người, con vật hoặc xe giữ cách cũ, vì ở đó cần góc máy mới, không chỉ cần phóng to.
- Đã thử vẽ lại từng phần cho nét hơn: ảnh đổi sang màu cam và tăng tương phản, nên không dùng.
- Đo câu hỏi trên 18 câu với CORE thật: 16 đúng. Sai: "phố cổ Hội An về đêm, đèn lồng" (theo cách cũ) và "đàn chim bay qua hồ lúc hoàng hôn" (theo cách mới).

- Clip hai cảnh nhảy thẳng tới phần 55%, và không có hai cảnh liền nhau nào trùng quá 60% khung hình, để chỗ cắt không giống một cú giật.
- Đã vẽ thử bốn nơi với FLUX.2 (biển, mái ngói phố cổ, thác nước, mái nhà gỗ trong tuyết), khoảng 17 giây cho cả sáu góc thay vì sáu lần vẽ. Mặt trời, con thác và dãy nhà giữ nguyên giữa các góc.

**Giới hạn:** ở cảnh ít điểm mốc như mặt biển, các góc trông khá giống nhau. Sóng vẫn bắt đầu lại ở mỗi chỗ cắt, vì mỗi cảnh được quay riêng. Chưa quay clip thật bằng cách này.
