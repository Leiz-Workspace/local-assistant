# ADR-223: Đo GPU chỉ đọc trên /status và công cụ tải model ghim phiên bản (INFRA-1, DL-1)

> **2026-12-29: phần đo GPU trên `/status` đã bị xóa bởi [ADR-248](248-fewer-switches.md).** Công cụ `scripts/fetch_model.py` vẫn giữ.

**Ngày:** 2026-12-17

**Trạng thái (2027-01-01):** Phần đo GPU trên `/status` đã xóa cùng công tắc (ADR-248 mục 5). Công cụ `scripts/fetch_model.py` vẫn được giữ.

**Trạng thái lúc đề xuất:** Đề xuất. Telemetry GPU nằm sau cờ `ASSISTANT_GPU_TELEMETRY` (tắt mặc định). `scripts/fetch_model.py` là công cụ cho người vận hành, app không dùng. Mỗi lần tải thật vẫn cần chủ dự án duyệt riêng từng mục (D1-D8 của kế hoạch model 2026-12-17).

**Gốc:** `production` `d193eb0`, nhánh `feat/gpu-telemetry-and-fetch`.

**Liên quan:** ADR-176 (ngân sách GPU của tiến trình lạ), ADR-201 §5 (thứ tự bật llama/voice, ngưỡng VRAM), ADR-204 (lease GPU ngắn cho ảnh), ADR-222 §8.8 (khóa đo, nhánh `feat/stack-measurement-lock`).

---

## 1. Bối cảnh

Kế hoạch nâng cấp model ngày 2026-12-17 (reranker, embedding, OCR, ASR 1.7B, ảnh FLUX, LLM thử thách) cần hai thứ nền:

1. **Biết GPU đang ra sao mà không đụng vào nó.** CORE (llama-server, Qwen3.5-9B) giữ khoảng 9,4 GB trên card 16 GB. Các phiên khác chạy benchmark, voice hay worker ảnh dùng phần còn lại. Hiện chỉ có `nvidia-smi` thủ công. Lần đo r1 của ADR-222 mất 17 case vì một phiên khác dừng CORE giữa chừng.
2. **Tải trọng số an toàn và lặp lại được.** Script tải tạm trong scratchpad (`dl/fetch.py`) chạy được, nhưng không nằm trong repo, không có test, không có allowlist dạng tệp, không chặn tmpfs.

Ban đầu gói INFRA-1 định thêm `gpu.lock` trong `scripts/aevra_stack.py`. **Không làm phần đó**: một phiên khác đang làm khóa đo duy nhất cho toàn máy (nhánh `feat/stack-measurement-lock`, tệp `<AEVRA_STATE_DIR>/<thư mục stack>/measurement.lock`). Hai khóa cho cùng một việc sẽ mâu thuẫn. ADR này chỉ **đọc** khóa đó.

## 2. Quyết định

### 2.1 Khối `gpu` trên `/api/v1/harness/status` (cờ `ASSISTANT_GPU_TELEMETRY`)

- Cờ đọc qua `apps/harness/assistant_flags.py` như các cờ ADR-210/211/222: chỉ đúng `"1"` là bật; rỗng, `"0"` hoặc không đặt là tắt; giá trị khác làm app dừng lúc khởi động (`gpu_telemetry_flag_invalid`). `scripts/aevra_stack.py` `P5_FLAGS` có thêm khóa này nên preflight từ chối cùng giá trị.
- **Cờ tắt:** route không import `apps/harness/gpu_telemetry.py`, `/status` giữ nguyên từng byte (có test so byte khi không đặt, `"0"` và `""`).
- **Cờ bật:** `/status` có thêm một khóa `gpu`:
  - `total_mib`, `used_mib`, `free_mib` từ NVML.
  - `stack_llama_mib`: llama-server cùng user giữ cổng loopback của profile (dùng lại `is_stack_llama` của voice).
  - `aevra_mib`: tiến trình con của chính app (worker voice, worker ảnh), xác định bằng chuỗi pid cha trong `/proc`.
  - `foreign_mib`, `foreign_processes`: mọi tiến trình compute còn lại (ngân sách ADR-176). `unknown_size_processes` đếm dòng NVML không có kích thước. `unattributed_mib` = used trừ phần đã gán (driver, đồ họa).
  - `lease`: trạng thái lease trong app khi voice đã compose (`voice_resident`, `voice_calls`, `image`, `quarantined`); `null` khi không có voice.
  - `measurement_lock`: đọc `measurement.lock` của cả hai stack theo đúng định dạng của nhánh khóa đo. `state` là `free`, `held`, `stale` hoặc `unknown`. Mỗi khóa ghi `stack`, `state` (`held`/`stale`/`foreign`/`invalid`), `owner` (chỉ khi khớp `[A-Za-z0-9._:@+-]{1,64}`, nếu không thì `unknown`), `pid`, `started_at`, `expected_end`, `overdue`. **Không bao giờ** đưa `purpose` hay `token` ra ngoài. `held` là `true` khi guard sẽ từ chối up/down/switch (khóa sống, khóa của pid namespace khác, khóa hỏng).
  - `available` và `reason` (`nvml_not_configured`, `nvml_unavailable`, `nvml_error`, `timeout`).
- **Nguồn NVML:** `ASSISTANT_GPU_TELEMETRY_NVML` (đường dẫn tuyệt đối tới `pynvml.py`), nếu không đặt thì `pynvml.py` trong `cuda_venv` của voice manifest (đúng tệp voice đang nạp). Khi voice không được compose (ví dụ `aevra-stack` tắt voice vì `vram_low`, tức free VRAM dưới 6144 MiB), telemetry đọc `cuda_venv` thẳng từ tệp `ASSISTANT_VOICE_MANIFEST` mà stack vẫn đặt: chỉ đọc, không lấy `flock`, không verify; tệp phải là tệp thường của user, không symlink, mode không cho nhóm/người khác (`0o077` = 0), tối đa 16 MiB, `cuda_venv` phải là đường dẫn tuyệt đối không có NUL; nếu không thì `nvml_not_configured`. Muốn chắc chắn, đặt luôn `ASSISTANT_GPU_TELEMETRY_NVML=<cuda_venv>/lib/python3.12/site-packages/pynvml.py` trong `common.env` (sửa sau review lần 2). Tệp phải là tệp thường, không phải symlink, của user hoặc root, không cho người khác ghi (nhóm ghi chỉ chấp nhận khi là nhóm chính của user), tối đa 4 MiB. Không ghi bytecode.
- **Không treo `/status`:** NVML được đọc trong một luồng duy nhất, hạn 2 giây, cache 2 giây. Hết hạn thì trả `reason=timeout` và lượt sau đợi chính tác vụ đó, không mở luồng thứ hai. Request bị hủy cũng không hủy tác vụ đọc. Nhiều `/status` đồng thời cùng đợi một tác vụ: mỗi request giữ tham chiếu riêng tới tác vụ, chỉ request còn thấy tác vụ đó trong bộ nhớ đệm mới ghi mẫu, nên không request nào lỗi 500 (sửa sau review). Mẫu mang thời điểm NVML được đọc (đồng hồ lấy ngay sau lần đọc, trong luồng), không phải lúc có request nhận nó: tác vụ xong mà không ai đợi (mọi request trước đó đã timeout hoặc bị hủy) được ghi lại với thời điểm đọc đó, và nếu đã quá TTL thì bị bỏ, lấy mẫu mới. Tác vụ bị hủy (chỉ khi event loop đóng) được ghi là `nvml_error` trong một TTL (sửa sau review lần 2).
- **Log:** chỉ `harness_gpu_telemetry_sampled` / `harness_gpu_telemetry_unavailable reason=<mã>`, ghi khi trạng thái đổi.
- Không có lệnh nào thay đổi GPU, lấy khóa hay chạy tiến trình. Đo tại máy: lần đọc đầu 0,227 s (nạp pynvml), các lần sau trong TTL lấy từ cache.

### 2.2 `scripts/fetch_model.py` và `configs/candidates/*.json` (DL-1)

- **Allowlist:** chỉ tải được mục có `configs/candidates/<tên>.json`. Tên phải khớp `[a-z0-9][a-z0-9._-]{0,63}`. Manifest được kiểm chặt: đủ khóa, không khóa lạ, `target` phải là `candidates/<subsystem>/<tên>`, đường dẫn tương đối không có `..`.
- **Revision:** 10 manifest, cả 10 có SHA commit đầy đủ lấy từ `MANIFEST.json` đã tải dưới `models/candidates`, kèm `files` (tên, byte, sha256) và `expected_bytes`. Hai mục LLM (`gemma-4-12b-it-gguf` `fc034cfff751157913579611efad8462ac1be606`, `qwen3.6-35b-a3b-gguf` `a483e9e6cbd595906af30beda3187c2663a1118c`) được ghim sau review, khi `MANIFEST.json` của chúng đã có. Định dạng vẫn chấp nhận SHA ngắn 12 ký tự kèm `revision_note` cho mục mới chưa tải: với SHA ngắn, công cụ từ chối (`revision_not_pinned`) trừ khi có `--allow-short-revision`; khi đó SHA của nhánh mặc định phải bắt đầu bằng SHA ngắn (`revision_moved` nếu không) và SHA đầy đủ được ghi vào `MANIFEST.json`.
- **Pickle:** từ chối `.bin`, `.pt`, `.pth`, `.pkl`, `.pickle`, `.ckpt`, cả trong manifest lẫn khi wildcard chọn trúng, trừ khi manifest có `convert_once=true` và nêu đúng tệp đó trong `convert_once_files` (trường hợp `sparse_linear.pt` của bge-m3, D6b).
- **Đĩa:** cần trống ít nhất 40 GB cộng 2 lần kích thước mục (`disk_floor`).
- **Cache:** `HF_HOME`, `HF_HUB_CACHE`, `HF_XET_CACHE`, `TMPDIR` đều nằm dưới `<models>/.dl-cache`. Từ chối khi đường dẫn nằm dưới `/tmp`, `/dev/shm` hoặc `/run` (`cache_on_tmpfs`). Cache được xóa sau mỗi mục, kể cả khi lỗi hoặc bị ngắt. Vì cache và `<target>.partial` dùng chung, `fetch` giữ `flock` không chặn trên `<models>/.dl-cache/fetch.lock` suốt lần chạy; lần chạy thứ hai bị từ chối (`fetch_busy`), không xóa cache của lần đang chạy. Khóa là symlink hay không mở được thì `fetch_lock_unavailable`. `check` và `verify` không lấy khóa. Khóa này chỉ bảo vệ giữa các lần chạy `fetch_model.py`; script tạm `dl/fetch.py` trong scratchpad không lấy nó, nên không chạy hai thứ cùng lúc trên một thư mục models.
- **Kiểm tra:** tải vào `<target>.partial`; mỗi tệp phải đúng byte, đúng sha256 LFS của hub và đúng pin trong manifest. Đủ hết mới ghi `MANIFEST.json` rồi đổi tên thư mục. Trước khi đổi tên, `.partial` (đã xóa `.cache`) không được chứa tệp nào ngoài các tệp vừa kiểm (`staging_unexpected_file`, hoặc `pickle_refused` với đuôi pickle); thư mục được giữ nguyên để người vận hành dọn rồi chạy lại. Thư mục đích đã có `MANIFEST.json` thì chỉ bỏ qua khi bản ghi cùng `repository` và có SHA đầy đủ bắt đầu bằng `revision` của manifest; nếu khác thì từ chối (`target_revision_mismatch`, hoặc `target_manifest_invalid` khi không đọc được) và không ghi đè; đã có mà thiếu `MANIFEST.json` thì từ chối (`target_exists_incomplete`), không ghi đè. Bị ngắt giữa chừng thì `.partial` được giữ để chạy lại tiếp.
- **Token:** công cụ không đọc, không in, không truyền token. `HF_TOKEN_PATH` được giữ ở vị trí cũ (theo `HF_HOME` gốc) để repo gated dùng môi trường của chủ dự án. Lỗi từ hub chỉ log tên lớp lỗi, vì thông điệp có thể chứa URL.
- Lệnh: `check` (kiểm manifest, không mạng), `fetch <tên>...`, `verify <tên>...` (băm lại offline so với `MANIFEST.json` và pin; mọi mục trong thư mục đích, kể cả symlink và tệp trong `.cache`, phải là tệp có trong `MANIFEST.json` hoặc chính `MANIFEST.json`, nếu không thì `unexpected_file`; tệp đuôi pickle ngoài `convert_once_files` luôn bị từ chối `pickle_refused`, kể cả khi `MANIFEST.json` liệt kê nó).

## 3. Hệ quả

- Không đổi hành vi khi cờ tắt. Không đổi byte request tới model (TPE-2 identity xanh).
- Phụ thuộc định dạng khóa của nhánh `feat/stack-measurement-lock`. Nhánh đó chưa merge; test ghim `STACK_DIRS` bằng `STACKS` của guard. Nếu định dạng khóa đổi, cần sửa `read_lock` theo.
- Không có khóa GPU mới. Việc giữ GPU độc quyền (INFRA-2..4) để lại cho ADR sau, dựa trên khóa đo duy nhất.

## 4. Rollback

- Bật telemetry (khi chủ dự án cho phép): thêm `ASSISTANT_GPU_TELEMETRY=1` và `ASSISTANT_GPU_TELEMETRY_NVML=<cuda_venv>/lib/python3.12/site-packages/pynvml.py` vào `common.env`, rồi `aevra-stack down/up`.
- Telemetry: đặt `ASSISTANT_GPU_TELEMETRY=0` (hoặc bỏ) trong `common.env` rồi `aevra-stack down/up` khi chủ dự án cho phép; hoặc revert PR.
- Fetch: xóa script và `configs/candidates/`. Thư mục model đã tải xóa riêng được, không có trạng thái nào khác.

## 5. Kiểm chứng

Xem `dev_log/dev_log.md` ngày 2026-12-17 (ADR-223). Chưa bật cờ trên stack live; chưa chạy lần tải thật nào bằng công cụ mới. `verify` cho cả 10 mục đã tải: 10/10 khớp byte, sha256 và pin.
