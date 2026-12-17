# ADR-228: Job GPU độc quyền — lease ba loại, trạng thái `core_paused`, `llama-pause` / `llama-resume`

**Ngày:** 2026-12-18

**Trạng thái:** Đề xuất (bản nháp). PR này làm gói WP7 (INFRA-2) và WP8 (INFRA-3) của ADR-227. Mọi thứ nằm sau cờ `ASSISTANT_GPU_EXCLUSIVE_JOBS` (tắt mặc định). Khi cờ tắt, hành vi và byte gửi tới model giữ nguyên như production. Chưa chạy `llama-pause` / `llama-resume` trên host thật; lần đo thời gian ở §7 cần chủ dự án mở cửa sổ. Broker, dead-man và banner UI (WP9, INFRA-4) là PR sau.

**Gốc:** `production` `1d729ec`, nhánh `feat/gpu-exclusive-jobs`.

**Liên quan:**

- ADR-227 §8 (kế hoạch media v2, quyết định D6 của chủ dự án ngày 2026-12-17: VRAM không cần vừa cạnh CORE, job nặng chạy trong cửa sổ GPU độc quyền, chỉ tạm dừng container llama). ADR này là phần chi tiết mà ADR-227 §8 trỏ tới.
- ADR-204 §4–5 (lease GPU ngắn giữa ảnh SD 1.5 và voice). ADR này tổng quát hóa lease đó.
- ADR-201 S7 và runbook stack (guard `scripts/aevra_stack.py`, `stacks/bin/aevra-stack`).
- ADR-205 (yêu cầu đổi stack qua thư mục `aevra-switch`): `llama-pause` từ chối khi có yêu cầu đổi stack đang chờ.
- ADR-222 §8.8 và PR #245 (khóa đo `benchmarks/measurement_lock.py`). ADR này dùng lại khóa đó, không tạo loại khóa mới.

---

## 1. Bối cảnh

Theo ADR-227, tạo video, lip sync và ảnh 1024 px là tính năng bắt buộc, nhưng không vừa VRAM 16 GB cạnh CORE (Qwen3.5-9B Q6_K giữ khoảng 9 GB). Chủ dự án chọn D6: khi chạy job nặng thì tạm dừng **riêng container `aevra-llama`**. App (`aevra-app-<stack>.service`), embedding CPU, Qdrant và các dịch vụ khác vẫn chạy.

Trước PR này:

- Trong app chỉ có `GPUAdmission` (voice resident) và `HarnessGPUAdmission` với một lease ảnh không chờ (ADR-204). Không có loại lease độc quyền, không có trạng thái "CORE đang dừng".
- Đường chat không đi qua `guard_gpu`: comment trong `apps/harness/voice.py` ghi rõ coordinator voice không bao giờ được bind cho chat. Nếu llama bị dừng, mọi lượt chat sẽ xếp hàng ở `PreemptibleAdmission` rồi lỗi `inference_unavailable` sau vài phút. Vì vậy chặn nhanh phải đặt ở **lối vào admission của harness**, không chỉ ở `guard_gpu`.
- Guard chỉ có `up`, `down`, `switch`, `status`, `preflight`, `config`. Không có lệnh nào dừng riêng llama mà giữ app chạy.

## 2. Quyết định tóm tắt

1. **Trong app (INFRA-2):** lease GPU có ba loại `residency` (voice), `short` (ảnh hoặc OCR cạnh CORE), `exclusive` (job cần cả GPU). Khi đang có lease `exclusive`, hoặc khi guard báo CORE đang dừng, mọi lối vào suy luận trả ngay **503 `core_paused`** kèm `Retry-After`, không xếp hàng.
2. **Trên host (INFRA-3):** guard có thêm `llama-pause <stack> --job <id>` và `llama-resume <stack>`. Pause chỉ `docker compose stop aevra-llama`, ghi bản ghi trạng thái `$XDG_RUNTIME_DIR/aevra-gpu-state.json`. Resume chờ worker thoát, kiểm VRAM trống, VRAM của tiến trình lạ và MemAvailable trong một thời hạn, rồi khởi động lại đúng container cũ và chờ healthcheck.
3. **Cờ** `ASSISTANT_GPU_EXCLUSIVE_JOBS`: chỉ bật khi giá trị đúng là `1`. Tắt thì lease độc quyền luôn bị từ chối (`gpu_exclusive_disabled`), app không đọc bản ghi của host, và `llama-pause` từ chối (`exclusive_jobs_disabled`).
4. **Khóa đo:** dùng lại `measurement.lock` của #245 và flock của guard. Thêm đúng hai ngoại lệ như ADR-227 §8 (§4.4).

## 3. Trong app (INFRA-2)

### 3.1 Ba loại lease

Mã: `src/application/services/gpu_admission.py` (`GPUAdmission`, `Lease`, `CorePaused`), `apps/harness/voice.py` (`HarnessGPUAdmission`).

| Đang giữ ↓ / Xin → | voice `acquire()` (residency) | `try_lease("short")` / `try_image_lease()` | `acquire_exclusive(job_id, eta_seconds)` |
|---|---|---|---|
| Không có gì | được | được | được nếu cờ bật |
| Voice resident | `gpu_busy` (như cũ) | `None` (job ảnh chạy CPU) | `gpu_exclusive_voice_resident` |
| Đang có lời gọi suy luận | `gpu_busy` (như cũ) | `None` | `gpu_exclusive_inference_in_flight` |
| Lease ngắn | `gpu_busy` (voice_gpu_busy, như ADR-204) | `None` | `gpu_exclusive_short_lease_held` |
| Lease độc quyền | **`core_paused`** | `None` | `gpu_exclusive_held` |
| Guard báo CORE dừng | **`core_paused`** | `None` | `gpu_exclusive_host_paused` |
| Admission bị cách ly | `gpu_busy` (như cũ) | `None` | `gpu_admission_quarantined` |
| Cờ tắt | như cũ | như cũ | `gpu_exclusive_disabled` |

Thêm:

- `job_id` phải khớp `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`; `eta_seconds` là số nguyên 1..2700 (cửa sổ dài nhất của một job, ADR-227 §8). Sai thì `gpu_exclusive_request_invalid`.
- Lease độc quyền bắt đầu ở `mode = pausing`, chỉ đi tiếp `pausing → paused → resuming` (cho phép `pausing → resuming` khi tạm dừng hỏng sớm). Chuyển khác thì `gpu_mode_transition_invalid`; token lạ thì `gpu_exclusive_not_held`.
- `release_lease(lease)` chỉ trả đúng token đang giữ (so bằng định danh đối tượng). Token cũ hay lạ không đổi gì và ghi `gpu_lease_release_mismatch`.
- `exclusive_lease(job_id, eta_seconds=…)` là async context manager: lease được trả trên **mọi** đường thoát, kể cả hủy (cancel) và lỗi. Việc chạy lại CORE (broker, INFRA-4) phải nằm trong khối đó, trong `finally` được che chắn; trả lease chỉ kết thúc phần dừng phía app, còn bản ghi của host vẫn giữ chat ở `core_paused` cho tới khi `llama-resume` xóa nó.
- `CorePaused` là lớp con của `AdmissionBusy`, nên handler cũ vẫn trả mã busy thay vì 500. Thuộc tính: `code = "core_paused"`, `status = 503`, `retry_after` (giây nguyên hoặc `None`), `source` (`app` hoặc `host`).
- `retry_after` = số giây còn lại tới hạn ETA của lease (làm tròn lên, tối đa 2700); hết hạn hay không biết thì 30.
- Hủy một lời gọi `inference()` không được borrow vẫn cách ly admission như cũ; sau đó lease độc quyền bị từ chối `gpu_admission_quarantined`.
- `snapshot()` chỉ trả số đếm và trạng thái (`mode`, `source`, `retry_after`, `residency`, `short`, `exclusive`, `calls`, `quarantined`), không có `job_id`, dùng cho `/status` ở PR sau.

Lease ngắn: `src/infrastructure/image_generation.py` gọi `try_image_lease()` / `release_image_lease()` khi coordinator có hai tên ADR-204 (`HarnessGPUAdmission`, nên dòng audit giữ nguyên), và `try_lease("short")` / `release_lease()` với coordinator chung. Ngưỡng VRAM của lease ngắn theo envelope đo được (ADR-204: SD 1.5 cần ≥ 4608 MiB) vẫn do backend quyết; PR này không đổi ngưỡng.

### 3.2 `core_paused` chặn nhanh ở đâu

- **Admission CORE của harness** (`apps/harness/service.py` `PreemptibleAdmission`): thuộc tính mới `pause_gate`. Khi cờ bật, `apps/harness/main.py` gán `pause_gate = gpu_admission.core_paused`. `acquire()` kiểm **trước** khi xếp hàng (log `product_admission_core_paused stage=entry`) và **sau** khi được slot (nếu cửa sổ bắt đầu trong lúc chờ thì trả slot rồi ném, `stage=queued`). `background()` (memory, index) từ chối `AdmissionBusy("core_paused")` và nhường như khi slot bận. `pause_gate = None` (cờ tắt) không đổi gì.
- Lối vào được che: `/chat`, `/chat/stream` và `/v1/chat/completions` của UI, OCR vision của tệp đính kèm, `/context/compact`, `GenerationJobs` (job ảnh lỗi `core_paused`), voice Prepare.
- **`guard_gpu` / `GPUAdmission.inference()` / `borrow()`**: khi coordinator đã được bind và đang dừng, ném `CorePaused` trước lời gọi, không đếm lời gọi nên không cách ly.

### 3.3 Đọc trạng thái của host

`src/infrastructure/gpu_pause_state.py` (`HostPauseState`): mỗi lần hỏi mở `$XDG_RUNTIME_DIR/aevra-gpu-state.json` với `O_NOFOLLOW`, kiểm tệp thường, cùng uid, ≤ 4096 byte, JSON object không trùng khóa, `state ∈ {pausing, paused, resuming, failed}`, `stack ∈ {core, unrestricted}`.

- Không có tệp: CORE đang phục vụ.
- Bản ghi của stack khác: không dừng app này.
- `failed`: dừng, `retry_after = None`.
- Tệp không tin được (hỏng, symlink, thư mục, quá lớn, khóa trùng): coi như **đang dừng** (fail closed), `retry_after = 30`. Một bản ghi hỏng không bao giờ đưa chat tới CORE đã dừng.
- Chỉ ghi log khi trạng thái quan sát được đổi (`gpu_host_state_changed from=… to=…`), không ghi `job`.
- `XDG_RUNTIME_DIR` rỗng hoặc tương đối: không có probe (`gpu_host_state_unavailable`), chỉ còn lease trong app.

### 3.4 HTTP, stream, voice

- JSON: `HarnessError` mới `CorePausedError` → 503, `{"detail": {"code": "core_paused", "retry_after": N}}` và header `Retry-After: N` (chỉ khi biết N).
- Stream SSE: khung lỗi `core_paused` (`STREAM_MESSAGES`, `browser.py`, `context_routes.py`).
- Voice harness: `VoiceRoute` đổi `CorePaused` thành `CorePausedError` (503) thay vì `voice_gpu_busy`.
- `apps/api/voice.py`: thêm handler `CorePaused` → 503 `core_paused` (phòng thủ; admission ở đó không cấu hình cờ này).
- UI: `api.js` có câu tiếng Việt cho `core_paused`. Banner và khóa composer thuộc INFRA-4.

### 3.5 Khi cờ tắt

- `gpu_admission_for()` trả đúng lựa chọn ADR-204: admission của voice khi có voice, không thì `None`; không gọi `configure_exclusive()`.
- `pause_gate` là `None`; `core_paused()` luôn `None`; không đọc tệp nào.
- Backend ảnh gọi đúng hai hàm ADR-204, cùng dòng log.
- Không có catalog, prompt hay template nào đổi, nên byte gửi CORE không đổi (bộ test TPE-2 và golden chạy lại ở §9).

## 4. Trên host (INFRA-3)

### 4.1 `llama-pause <stack> --job <id> [--seconds 1..2700] [--measurement-token T]`

Chạy dưới flock của guard (`$XDG_RUNTIME_DIR/aevra-stack.lock`, cùng flock mà `MeasurementLock` lấy).

1. Kiểm khóa đo (§4.4).
2. Thu **mọi** lý do từ chối trước khi đổi gì (exit 3, log từng mã): `pause_job_invalid`, `pause_seconds_invalid`, `exclusive_jobs_disabled` (`common.env` không có `=1`), `app_flag_not_loaded` / `app_environment_unreadable` (tiến trình chính của unit app không chạy với cờ, nên sẽ không chặn nhanh; chỉ đọc đúng một khóa trong `/proc/<pid>/environ`, không giá trị nào khác ra khỏi hàm), `core_already_paused`, `gpu_state_invalid`, `switch_in_progress` (`aevra-switch/processing.json`, hoặc `request.json` trẻ hơn 120 s), `core_not_running` (llama không `running` + `healthy`), `other_stack_present`, `app_unit_not_active`, `systemd_user_unavailable`, `app_gpu_resident` (cgroup của unit app đang giữ VRAM: ASR của voice hay lease ảnh ngắn), `foreign_gpu_over_budget` (> 1024 MiB), `gpu_attribution_unavailable`, `gpu_probe_failed`.
3. Ghi bản ghi `state = pausing` (0600, ghi tạm rồi `os.replace`), gồm `version`, `stack`, `job`, `code`, `started_at`, `expected_end` (= bây giờ + `--seconds`, mặc định 2700), `paused_at`. Từ lúc này app trả `core_paused`.
4. `docker compose stop --timeout 30 aevra-llama`. Unit app không bị đụng.
5. Chờ tối đa 60 s, mỗi 2 s, tới khi llama dừng, VRAM trống ≥ 14 336 MiB (`VRAM_BEFORE_LLAMA_MIB`) và VRAM của tiến trình lạ ≤ 1024 MiB; rồi ghi `state = paused`.

Stop lỗi, VRAM không được trả kịp, hoặc bị ngắt (Ctrl-C, SIGTERM): bản ghi thành `state = failed` với `code` (`llama_stop_failed`, `gpu_release_unverified`, `interrupted`), exit 4 hay 130. Ghi bản ghi `failed` chạy trong `signals_deferred()`. llama **vẫn dừng**: hai model không bao giờ dùng chung card. Phục hồi bằng `llama-resume`.

### 4.2 `llama-resume <stack> [--job <id>] [--worker-pid P] [--timeout 1..900]`

1. Kiểm tham số (`pause_job_invalid`, `resume_seconds_invalid`, `worker_pid_invalid`). Không bao giờ bị khóa đo chặn (§4.4).
2. Không có bản ghi: không có `--job` thì từ chối `core_not_paused`; có `--job` thì **no-op**, exit 0. Bản ghi của job khác khi có `--job`: no-op, exit 0, bản ghi giữ nguyên (`aevra_stack_llama_resume_skipped … reason=pause_job_mismatch`). Đồng hồ dead-man trễ của job cũ không bao giờ chạm vào cửa sổ của job mới. Bản ghi hỏng: `gpu_state_invalid`; của stack khác: `gpu_state_stack_mismatch`.
3. **Bản ghi cũ:** nếu llama đang chạy và `healthy` (pause hay resume chết sau khi llama đã lên lại, hoặc ai đó tự khởi động) thì xóa bản ghi, log `aevra_stack_gpu_state_stale_cleared`, exit 0. llama chạy mà chưa healthy: `llama_already_running`, giữ bản ghi.
4. Thăm dò mỗi 2 s, tới `--timeout` (mặc định 180 s), tới khi mọi gate đạt: worker của job (`--worker-pid`, ghim bằng thời điểm khởi động trong `/proc` để pid bị dùng lại không bị nhầm) đã thoát (`worker_running`); không có llama native (`native_core_running`); cổng 8080 trống (`port_busy`); có image (`image_missing`); VRAM trống ≥ 14 336 MiB (`gpu_release_unverified`); VRAM tiến trình lạ ≤ 1024 MiB (`foreign_gpu_over_budget`, ví dụ lustra); MemAvailable ≥ 14 GiB (`memory_insufficient`, `memory_probe_failed`). Hết hạn mà còn gate trượt: từ chối với mọi mã (exit 3), giữ `state`, ghi mã đầu tiên vào `code`. CORE thà dừng tiếp còn hơn tranh GPU.
5. Ghi `state = resuming`, rồi `docker compose up --detach --wait --wait-timeout 600 --no-recreate --no-deps --pull never --no-build aevra-llama`. `--no-recreate` khởi động lại **đúng container** mà `up` đã tạo, nên bộ cờ B4 giữ nguyên (test `test_llama_pause_and_resume_keep_the_b4_container`).
6. Lên lỗi hoặc không healthy: dừng llama lại, bản ghi `failed` với `llama_start_failed` / `llama_unhealthy` / `interrupted`, exit 4 hay 130.
7. Chạy lại `voice_decision` (ASR cần ≥ 6144 MiB trống). Thiếu thì chỉ cảnh báo `aevra_stack_voice_headroom … state=low`, vì cấu hình voice của app chỉ đổi ở `up` sau. Rồi xóa bản ghi; app phục vụ chat lại từ request kế tiếp.

### 4.3 Các lệnh khác khi CORE đang dừng

- `up` và `switch` (cả hai stack) từ chối `core_paused stack=… state=…` khi bản ghi tồn tại: phải `llama-resume` hoặc `down` trước.
- `down <stack>` xóa bản ghi của stack đó (hoặc bản ghi hỏng) sau khi stack đã dừng (`aevra_stack_gpu_state_cleared … reason=down`).
- `status`, `preflight`, `config` bỏ qua bản ghi.
- Khởi động lại máy xóa bản ghi (`$XDG_RUNTIME_DIR` là tmpfs).
- `MeasurementLock.acquire()` từ chối `core_paused` khi bản ghi tồn tại (đọc được hay không): không lần đo nào bắt đầu khi CORE đang dừng.

### 4.4 Khóa đo (theo ADR-227 §8)

- `llama-pause` bị khóa đo chặn như `down` (`measurement_lock_held`, `…_foreign`, `…_invalid`; `--override-measurement-lock` chỉ của chủ dự án).
- **Ngoại lệ 1 — người giữ khóa được tạm dừng:** runner đo một job độc quyền truyền `--measurement-token <token>` (trường `token` mà `MeasurementLock.acquire()` ghi). Pause chỉ chạy khi **mọi** khóa sống trên cả hai stack đều là khóa đó (trạng thái `live`, token trùng, so bằng `hmac.compare_digest`). Token lệch, khóa `foreign` / `invalid`, khóa của mình đã `stale`, hoặc có thêm khóa sống của lần đo khác (ví dụ ADR-221 S0) đều từ chối; token không khớp khóa sống nào thêm `measurement_token_unmatched`; token sai dạng (`[0-9a-f]{32}`) là `measurement_token_invalid`. Token không bao giờ được ghi log. Job thường của app không có token, nên không bao giờ tạm dừng CORE khi có lần đo đăng ký. Token chỉ chống nhầm lẫn giữa tiến trình cùng uid, không phải ranh giới bảo mật.
- **Ngoại lệ 2 — chạy lại không bao giờ bị chặn:** `llama-resume` chỉ ghi `aevra_stack_measurement_lock_resume_allowed` cho mỗi khóa và chạy tiếp, vì đưa CORE trở lại không làm hỏng lần đo hơn việc để CORE dừng. Lệnh này không có `--override-measurement-lock`.
- `up`, `down`, `switch` giữ nguyên luật #245.

### 4.5 Bản ghi

Một JSON object, chỉ nhãn: `version`, `stack`, `state`, `job`, `code`, `started_at`, `expected_end`, `paused_at` (thêm `resumed_at` khi resume). Không có prompt, đường dẫn đầu vào hay giá trị từ `common.env`. Tên tệp, giới hạn byte, tập trạng thái, tập stack, mẫu job id và 2700 s được ghim giữa guard, `gpu_pause_state.py`, `gpu_admission.py` và `measurement_lock.py` bằng test.

## 5. Không thuộc PR này

- Broker `apps/harness/gpu_broker.py`, kind `gpu` của `aevra-shell handle-request`, unit `.path` / `.service`, dead-man `systemd-run --on-active`, scope `aevra-media-job-<id>.scope`, banner UI, `/status` `gpu.mode` (WP9, INFRA-4). Hiện chưa có gì trong app gọi `llama-pause`; cờ bật một mình chỉ làm app đọc bản ghi và cho phép người vận hành tự pause.
- Trình tự job độc quyền trong `GenerationJobs` (WP10).
- Đo thời gian pause/resume trên host thật (§7).

## 6. Rủi ro và giới hạn

1. **Khe giữa kiểm và ghi bản ghi.** Voice có thể được Prepare trong khoảng giữa lúc `llama-pause` kiểm `app_gpu_resident` và lúc ghi bản ghi `pausing`. Khi đó ASR giữ VRAM, gate VRAM sau stop trượt và pause thành `failed / gpu_release_unverified`, llama dừng tới khi voice nhả GPU (tự nhả sau 120 s rảnh) và `llama-resume` đạt gate. Không bao giờ tranh GPU, nhưng CORE dừng lâu hơn. Ở INFRA-4, broker chỉ xin pause sau khi app đã giữ lease độc quyền (lease này chặn voice), nên khe này đóng lại.
2. **Nhận diện voice qua VRAM trong cgroup của unit app.** TTS chạy CPU nên không thấy được, và cũng không cần thấy.
3. **Đọc `/proc/<pid>/environ` của unit app** để biết app đã nạp cờ. Chỉ giải mã đúng khóa `ASSISTANT_GPU_EXCLUSIVE_JOBS`; không giá trị nào khác ra khỏi hàm hay vào log.
4. **App đọc bản ghi mỗi lần vào admission** (một `open` + `fstat` + `read` ≤ 4 KiB trên tmpfs). Chỉ khi cờ bật.
5. **Bản ghi `failed` giữ chat ở `core_paused` vô hạn** cho tới khi có `llama-resume` hoặc `down`. Đây là chủ ý (fail closed); dead-man của INFRA-4 sẽ tự gọi resume.
6. Thời gian từ pause tới CORE khỏe chưa đo; lần đọc trọng số lạnh có thể mất nhiều phút (ADR-227 rủi ro 1).

## 7. Đo trên host thật (cần chủ dự án, chưa chạy)

Mục tiêu: thời gian `llama-pause` (tới `paused`) và `llama-resume` (tới healthy), 10 lần với page cache ấm và 10 lần lạnh. Điều kiện: chủ dự án duyệt cửa sổ; không có lần đo đăng ký nào đang chạy (ADR-221 S0 đã xong); runner CI self-hosted tạm dừng; `ASSISTANT_GPU_EXCLUSIVE_JOBS=1` trong `common.env`, rồi `stacks/bin/aevra-stack down core` và `up core` để app nạp cờ. Chạy từ checkout production sau khi PR này vào:

```bash
cd /home/korosaki-ryukai/Workspace/Server/ai
out=~/.cache/aevra-adr228-timing.tsv
for kind in warm cold; do
  for i in $(seq 1 10); do
    if [ "$kind" = cold ]; then sync; echo 1 | sudo tee /proc/sys/vm/drop_caches >/dev/null; fi  # chủ dự án gõ sudo
    t0=$(date +%s.%N)
    stacks/bin/aevra-stack llama-pause core --job "adr228-$kind-$i" --seconds 600 || break
    t1=$(date +%s.%N)
    stacks/bin/aevra-stack llama-resume core --job "adr228-$kind-$i" --timeout 180 || break
    t2=$(date +%s.%N)
    curl -fsS -o /dev/null http://127.0.0.1:8080/health || break
    printf '%s\t%s\t%.1f\t%.1f\n' "$kind" "$i" "$(echo "$t1-$t0" | bc)" "$(echo "$t2-$t1" | bc)" >> "$out"
  done
done
```

Ghi kết quả (trung vị, p90, lớn nhất cho mỗi loại) vào §8 của ADR này và dev_log. Trong một lần pause, kiểm thêm bằng tay trên UI: chat trả "CORE đang tạm dừng…" ngay, không chờ. Lỗi bất kỳ thì dừng vòng lặp, chạy `stacks/bin/aevra-stack llama-resume core` (không `--job`) rồi `status`.

## 8. Kết quả đo

Chưa có.

## 9. Kiểm phần mềm

Chỉ kiểm phần mềm bằng host giả, không đo model, không chạm GPU, CORE, app hay thư mục runtime thật. Lệnh và số đếm chính xác ghi ở dev_log ngày 2026-12-18.

- `tests/test_gpu_exclusive_admission.py`: ma trận lease, ETA biên (1, 2700, 0, 2701, bool, float), chuyển mode, token cũ/lạ, hủy giữa lease, lỗi trong khối, cách ly khi hủy lời gọi không borrow, `guard_gpu` chặn nhanh không cách ly, đọc bản ghi host (thiếu, của stack khác, hỏng, symlink, thư mục, quá lớn, khóa trùng, `failed`, hạn đã qua, hạn không có múi giờ, hạn quá xa), slot harness (chặn ở lối vào, cửa sổ bắt đầu khi đang chờ, gate ném lỗi, hủy người chờ), ánh xạ 503 + `Retry-After` (harness, voice harness, `apps/api/voice`), stream, cờ tắt giữ lựa chọn ADR-204, ghép app thật với cờ bật (chat chặn nhanh rồi phục hồi; voice Prepare 503), job ảnh với lease ngắn.
- `tests/test_aevra_stack_pause.py`: ma trận từ chối của pause (17 trường hợp, không đổi gì), báo mọi lý do một lần, biên tham số, VRAM không được trả, stop lỗi, bị ngắt, flock bận, resume thành công với `--no-recreate`, chờ worker thoát, worker không thoát, từng gate của resume hết hạn (8 trường hợp), tiến trình lạ rời đi kịp, bản ghi không khớp, symlink, start lỗi, resume bị ngắt, phục hồi sau pause hỏng, bản ghi cũ cạnh llama khỏe (4 trạng thái), llama đang khởi động, voice headroom thấp, khóa đo (resume chạy tiếp; token của chính runner; 8 trường hợp token bị từ chối), `--job` lệch hoặc không còn bản ghi là no-op, `up`/`switch` từ chối và `down` xóa bản ghi, `MeasurementLock` từ chối `core_paused`, ghim hằng số giữa các module.
- `tests/test_stack_compose.py`: `restart: "no"`, `stop_grace_period` bằng thời hạn stop của pause, `start_period` ≤ thời hạn chờ của `up --wait`, resume dùng `--no-recreate --no-deps`.
- Bộ test cũ của guard, voice, ảnh, slot harness, stream, TPE-2 và golden chạy lại không đổi.

## 10. Rollback

- Bỏ dòng `ASSISTANT_GPU_EXCLUSIVE_JOBS` (hoặc đặt `0`) trong `common.env`, chạy `llama-resume <stack>` nếu còn bản ghi, rồi `down` / `up`.
- Revert PR: guard mất hai lệnh mới; app trở về ADR-204.
