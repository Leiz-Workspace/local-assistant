# ADR-228: Job GPU độc quyền — lease ba loại, trạng thái `core_paused`, `llama-pause` / `llama-resume`

**Ngày:** 2026-12-18

**Trạng thái (2027-01-01):** Đang chạy trên máy chủ: việc quay clip dừng CORE rồi chạy lại CORE qua cơ chế này. Công tắc riêng đã bỏ, cơ chế bật theo video hoặc nhạc (ADR-248).

**Trạng thái lúc đề xuất:** Đề xuất (bản nháp, đủ nội dung). Hai commit trên cùng nhánh: commit 1 làm gói WP7 (INFRA-2) và WP8 (INFRA-3), commit 2 làm WP9 (INFRA-4: broker, dead-man, thẻ duyệt, banner UI) của ADR-227. Mọi thứ nằm sau cờ `ASSISTANT_GPU_EXCLUSIVE_JOBS` (tắt mặc định). Khi cờ tắt, hành vi và byte gửi tới model giữ nguyên như production. Chưa chạy `llama-pause` / `llama-resume` hay broker trên host thật; các lần đo ở §7 cần chủ dự án mở cửa sổ. Trình tự job media trong `GenerationJobs` (WP10) và các worker thật (WP15, WP17) là PR sau.

**Gốc:** `production` `1d729ec`, nhánh `feat/gpu-exclusive-jobs` (commit `922c7fc` cho INFRA-2/3, commit sau cho INFRA-4).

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
5. **Broker (INFRA-4):** app không bao giờ chạy guard hay worker. App chỉ ghi `request.json` (`{id, job_kind, stack, eta_seconds, requested_at}`, không bao giờ là lệnh) vào thư mục riêng `$XDG_RUNTIME_DIR/aevra-gpu`, giống mẫu thư mục yêu cầu của ADR-205. Unit `aevra-gpu.path` / `aevra-gpu.service` trên host lấy khóa, đặt hẹn giờ dead-man, chạy `llama-pause`, chạy worker mà chủ dự án đã khai báo cho loại job đó, **luôn** chạy `llama-resume`, và ghi `state.json` để app đọc.
6. **Không job nào tạm dừng CORE mà chủ dự án chưa duyệt:** mỗi job qua một thẻ duyệt của `src/application/services/approvals.py` (loại mới `gpu_exclusive`), ghi rõ loại job và thời gian chat dừng. Trong lúc CORE dừng, web UI hiện banner, khóa ô soạn tin và nút giọng nói (§5).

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
- `exclusive_lease(job_id, eta_seconds=…)` là async context manager: lease được trả trên **mọi** đường thoát, kể cả hủy (cancel) và lỗi. Broker (§5.2) dùng `acquire_exclusive` / `release_lease` trực tiếp trong `try/finally` (vì phải giữ thêm slot CORE của harness theo cùng thứ tự) và chỉ trả lease sau khi host báo trạng thái cuối hoặc hết thời gian chờ; trả lease chỉ kết thúc phần dừng phía app, còn bản ghi của host vẫn giữ chat ở `core_paused` cho tới khi `llama-resume` xóa nó.
- `CorePaused` là lớp con của `AdmissionBusy`, nên handler cũ vẫn trả mã busy thay vì 500. Thuộc tính: `code = "core_paused"`, `status = 503`, `retry_after` (giây nguyên hoặc `None`), `source` (`app` hoặc `host`).
- `retry_after` = số giây còn lại tới hạn ETA của lease (làm tròn lên, tối đa 2700); hết hạn hay không biết thì 30.
- Hủy một lời gọi `inference()` không được borrow vẫn cách ly admission như cũ; sau đó lease độc quyền bị từ chối `gpu_admission_quarantined`.
- `snapshot()` chỉ trả số đếm và trạng thái (`mode`, `source`, `retry_after`, `residency`, `short`, `exclusive`, `calls`, `quarantined`), không có `job_id`, dùng cho log và test; banner đọc `GET /gpu/state` (§5.2).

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
- UI: `api.js` có câu tiếng Việt cho `core_paused`. Banner và khóa composer: §5.5.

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

### 4.2 `llama-resume <stack> [--job <id>] [--worker-pid P] [--timeout 1..900] [--lock-wait 0..1200]`

`--lock-wait S` (chỉ có ở `llama-resume`, mặc định 0) cho phép chờ flock của guard tối đa S giây, thăm dò mỗi 0,5 s, thay vì từ chối `stack_lock_busy` ngay. Dead-man của broker (§5.3) dùng `--lock-wait 960`, nên nó không bị "dùng hết" khi bắn đúng lúc lệnh resume của chính handler đang giữ flock. Mọi lệnh khác vẫn lấy flock không chờ; giá trị ngoài khoảng là `lock_wait_invalid`.

1. Kiểm tham số (`pause_job_invalid`, `resume_seconds_invalid`, `worker_pid_invalid`). Không bao giờ bị khóa đo chặn (§4.4).
2. Không có bản ghi: không có `--job` thì từ chối `core_not_paused`; có `--job` thì **no-op**, exit 0. Bản ghi của job khác khi có `--job`: no-op, exit 0, bản ghi giữ nguyên (`aevra_stack_llama_resume_skipped … reason=pause_job_mismatch`). Đồng hồ dead-man trễ của job cũ không bao giờ chạm vào cửa sổ của job mới. Bản ghi hỏng: `gpu_state_invalid`; của stack khác: `gpu_state_stack_mismatch`.
3. **Bản ghi cũ:** nếu llama đang chạy và `healthy` (pause hay resume chết sau khi llama đã lên lại, hoặc ai đó tự khởi động) thì xóa bản ghi, log `aevra_stack_gpu_state_stale_cleared`, exit 0. llama chạy mà chưa healthy: `llama_already_running`, giữ bản ghi.
4. Thăm dò mỗi 2 s, tới `--timeout` (mặc định 180 s), tới khi mọi gate đạt: worker của job (`--worker-pid`, ghim bằng thời điểm khởi động trong `/proc` để pid bị dùng lại không bị nhầm) đã thoát (`worker_running`); không có llama native (`native_core_running`); cổng 8080 trống (`port_busy`); có image (`image_missing`); VRAM trống ≥ 14 336 MiB (`gpu_release_unverified`); VRAM tiến trình lạ ≤ 1024 MiB (`foreign_gpu_over_budget`, ví dụ lustra); MemAvailable ≥ 14 GiB (`memory_insufficient`, `memory_probe_failed`). Hết hạn mà còn gate trượt: từ chối với mọi mã (exit 3), giữ `state`, ghi mã đầu tiên vào `code`. CORE thà dừng tiếp còn hơn tranh GPU.
5. Ghi `state = resuming`, rồi `docker compose up --detach --wait --wait-timeout 600 --no-recreate --no-deps --pull never --no-build aevra-llama`. `--no-recreate` khởi động lại **đúng container** mà `up` đã tạo, nên bộ cờ B4 giữ nguyên (test `test_llama_pause_and_resume_keep_the_b4_container`).
6. Lên lỗi hoặc không healthy: dừng llama lại, bản ghi `failed` với `llama_start_failed` / `llama_unhealthy` / `interrupted`, exit 4 hay 130.
7. Chạy lại `voice_decision` (phần nghe cần ≥ 5632 MiB trống từ 2026-12-28, trước là 6144; ADR-201 §5). Thiếu thì chỉ cảnh báo `aevra_stack_voice_headroom … state=low`, vì app tự đo lại mỗi lần chuẩn bị giọng nói. Rồi xóa bản ghi; app phục vụ chat lại từ request kế tiếp.

### 4.3 Các lệnh khác khi CORE đang dừng

- `up` và `switch` (cả hai stack) từ chối `core_paused stack=… state=…` khi bản ghi tồn tại: phải `llama-resume` hoặc `down` trước.
- `down <stack>` xóa bản ghi của stack đó (hoặc bản ghi hỏng) sau khi stack đã dừng (`aevra_stack_gpu_state_cleared … reason=down`).
- `up`, `down` và `switch` từ chối `gpu_job_active` khi handler của broker (§5.3) đang chạy một job: `$XDG_RUNTIME_DIR/aevra-gpu/processing.json` tồn tại **và** có tiến trình giữ `handler.lock` (guard thử `flock` chia sẻ không chờ rồi nhả ngay). Nếu không, `down` sẽ xóa bản ghi pause (dấu hiệu duy nhất trên toàn host rằng một job độc quyền đang giữ GPU) và `up` có thể nạp llama cạnh worker. `processing.json` sót lại mà không ai giữ khóa (handler đã chết) không chặn gì; tệp khóa không mở được thì coi như đang giữ. Muốn dừng gấp: hủy job trên web UI, hoặc `systemctl --user stop aevra-gpu.service` (handler dừng worker rồi vẫn resume CORE), sau đó mới `down`. `llama-pause` / `llama-resume` không bị kiểm này vì chính handler gọi chúng.
- `status`, `preflight`, `config` bỏ qua bản ghi.
- Khởi động lại máy xóa bản ghi (`$XDG_RUNTIME_DIR` là tmpfs).
- `MeasurementLock.acquire()` của `benchmarks/gpu_measurement_lock.py` từ chối `core_paused` khi bản ghi tồn tại (đọc được hay không): không lần đo nào bắt đầu khi CORE đang dừng. Đây là lớp con của khóa #245, vì `benchmarks/measurement_lock.py` là tệp đăng ký của ADR-222 §11 r2 và phải giữ nguyên byte. Bản ghi được kiểm trước khi lấy khóa và kiểm lại sau khi khóa đã có (thấy bản ghi thì trả khóa rồi từ chối): guard ghi bản ghi dưới cùng flock và từ chối pause khi có khóa sống, nên một pause hoặc bị lần kiểm sau thấy, hoặc bị từ chối. Mọi runner đo trực tiếp dùng lớp này (test quét `benchmarks/`); chỉ runner r2 đã đóng giữ khóa #245.

### 4.4 Khóa đo (theo ADR-227 §8)

- `llama-pause` bị khóa đo chặn như `down` (`measurement_lock_held`, `…_foreign`, `…_invalid`; `--override-measurement-lock` chỉ của chủ dự án).
- **Ngoại lệ 1 — người giữ khóa được tạm dừng:** runner đo một job độc quyền truyền `--measurement-token <token>` (trường `token` mà `MeasurementLock.acquire()` ghi). Pause chỉ chạy khi **mọi** khóa sống trên cả hai stack đều là khóa đó (trạng thái `live`, token trùng, so bằng `hmac.compare_digest`). Token lệch, khóa `foreign` / `invalid`, khóa của mình đã `stale`, hoặc có thêm khóa sống của lần đo khác (ví dụ ADR-221 S0) đều từ chối; token không khớp khóa sống nào thêm `measurement_token_unmatched`; token sai dạng (`[0-9a-f]{32}`) là `measurement_token_invalid`. Token không bao giờ được ghi log. Job thường của app không có token, nên không bao giờ tạm dừng CORE khi có lần đo đăng ký. Token chỉ chống nhầm lẫn giữa tiến trình cùng uid, không phải ranh giới bảo mật.
- **Ngoại lệ 2 — chạy lại không bao giờ bị chặn:** `llama-resume` chỉ ghi `aevra_stack_measurement_lock_resume_allowed` cho mỗi khóa và chạy tiếp, vì đưa CORE trở lại không làm hỏng lần đo hơn việc để CORE dừng. Lệnh này không có `--override-measurement-lock`.
- `up`, `down`, `switch` giữ nguyên luật #245.

### 4.5 Bản ghi

Một JSON object, chỉ nhãn: `version`, `stack`, `state`, `job`, `code`, `started_at`, `expected_end`, `paused_at` (thêm `resumed_at` khi resume). Không có prompt, đường dẫn đầu vào hay giá trị từ `common.env`. Tên tệp, giới hạn byte, tập trạng thái, tập stack, mẫu job id và 2700 s được ghim giữa guard, `gpu_pause_state.py`, `gpu_admission.py` và `gpu_measurement_lock.py` bằng test.

## 5. Broker job GPU độc quyền (INFRA-4)

### 5.1 Luồng tổng thể

```
web UI ── POST /gpu/jobs ──► thẻ duyệt (approvals.py, gpu_exclusive, 300 s)
       ── GET  /gpu/jobs/{id}/review ──► văn bản thẻ + digest + nonce
       ── POST /gpu/jobs/{id}/decision ──► duyệt: consume ngay, job vào hàng (FIFO, 1 chạy + 3 chờ)
app:   chờ slot CORE (≤ 120 s) → kiểm khóa đo (chỉ đọc) → lease exclusive → tạo thư mục job → request.json (có eta)
host:  aevra-gpu.path → aevra-gpu.service → aevra-gpu-broker handle-request
       khóa handler → kiểm trước → dead-man → llama-pause → worker → dừng nhóm tiến trình → llama-resume
       state.json: pausing → running → resuming → done | failed | cancelled
app:   đọc state.json mỗi giây; lease: pausing → paused → resuming; trả lease và slot trên mọi đường thoát
```

### 5.2 Phía app

Mã: `apps/harness/gpu_broker.py` (tệp yêu cầu, hủy, trạng thái, thư mục job), `apps/harness/gpu_jobs.py` (`ExclusiveGpuJobs`), `apps/harness/gpu_routes.py` (route), `apps/harness/main.py` (chỉ dựng khi cờ bật), `apps/harness/routes.py` (khối `/status` `gpu`, từ chối đổi stack), `apps/harness/tailnet.py`.

- **Đề xuất:** `POST /api/v1/harness/gpu/jobs {job_kind, eta_seconds}`. `job_kind ∈ {image, image_edit, video, lipsync}`, `eta_seconds` là số nguyên 1..2700. Job ở trạng thái `awaiting_approval` và có một yêu cầu duyệt loại `gpu_exclusive`. Văn bản thẻ (tiếng Việt, đúng byte được băm vào phạm vi duyệt) ghi loại job, mã job và số phút chat dừng = `ceil((eta + 180) / 60)`; 180 s là ước lượng thời gian CORE khởi động lại cho tới khi §8 có số đo. Nhiều nhất 4 job mở (1 chạy, 3 chờ, tính cả thẻ chờ duyệt), giữ tối đa 16 dòng. Gọi trong tiến trình (WP10) có thể truyền thêm `prepare(job_dir)` và `collect(job_dir)`; route HTTP không bao giờ đặt hai hàm này.
- **Duyệt:** `GET …/review` trả văn bản, `scope_digest`, `review_nonce` một lần, thời hạn. `POST …/decision {decision, scope_digest, review_nonce}` gọi `ApprovalStore.decide`; duyệt thì `consume` ngay với đúng byte văn bản, rồi job vào hàng `queued`. Từ chối thì `rejected`; hết hạn thì `expired`; digest hay nonce lệch thì `approval_review_changed` và thẻ vẫn chờ. Kho duyệt là một `ApprovalStore` riêng của dịch vụ này trên cùng catalog workspace, nên thẻ không lẫn vào panel Approvals chung (ở đó duyệt sẽ không chạy được job). Không có catalog workspace thì mọi đề xuất bị từ chối `approval_unavailable`.
- **Chạy (FIFO, `asyncio.Lock`):**
  1. chờ slot CORE của harness tối đa 120 s (`gpu_job_admission_timeout`), để không cắt đôi một lượt chat; bản ghi pause của host đang có thì `core_paused`;
  2. **kiểm khóa đo trước khi đụng tới chat** (chỉ đọc, cùng luật với guard, dùng `benchmarks/measurement_lock.read_lock` của #245, không tạo khóa mới): khóa của bất kỳ stack nào ở `<AEVRA_STATE_DIR>/<stack dir>/measurement.lock` là `live` thì `measurement_lock_held`, `foreign` thì `measurement_lock_foreign`, không đọc được thì `measurement_lock_invalid`; khóa `stale` không chặn. Gốc trạng thái suy ra từ `ASSISTANT_HARNESS_STATE_DIR` mà guard đặt (`<gốc>/<stack dir>/harness`); suy không ra thì `measurement_lock_unverified`. Lý do: lease ở bước 3 làm chat trả `core_paused` ngay, lâu trước khi `llama-pause` trên host kiểm khóa đo (handler khởi động, dead-man, các probe; tới 60 s nếu path unit không chạy), nên lần đo đăng ký đang dùng app sẽ mất case dù host từ chối đúng. Một khóa được tạo đúng trong khe giữa lần kiểm này và `llama-pause` vẫn bị host từ chối;
  3. `acquire_exclusive(job_id, eta)`: từ chối với mã của §3.1 (voice resident, lời gọi đang chạy, lease ảnh, …). Từ đây chat chặn nhanh `core_paused`;
  4. broker chưa cài (`gpu_broker_unavailable`), không tạo được `~/.local/state/aevra/gpu-jobs/<id>` 0700 (`gpu_job_dir_failed`), đã có yêu cầu khác (`gpu_broker_busy`), ghi lỗi (`gpu_request_failed`). `request.json` mang `eta_seconds` đã in trên thẻ duyệt, và host dùng nó làm giới hạn thời gian của worker (§5.3), nên số phút trên thẻ là giới hạn thật chứ không chỉ là lời hứa;
  5. đọc `state.json` mỗi giây: `running` → lease `paused`; `resuming` → lease `resuming`; `done` → `succeeded`; `cancelled` → `cancelled`; `failed` → `failed` với mã của host;
  6. không ai nhận `request.json` trong 60 s thì rút lại (`gpu_broker_not_running`); đã nhận nhưng handler biến mất không để lại trạng thái thì `gpu_broker_lost`;
  7. quá `300 + eta + 900` s thì ghi `cancel.json`, chờ thêm 120 s, rồi `gpu_job_timeout` (lưới an toàn cuối; host đã tự dừng worker ở `eta`);
  8. lease và slot được trả trên **mọi** đường thoát. Thư mục job chỉ bị xóa (sau `collect`) khi host đã xong với job: thấy trạng thái cuối, yêu cầu được rút trước khi handler nhận, hoặc handler biến mất. App đóng giữa job hay host không bao giờ trả lời thì thư mục **được giữ lại** (worker có thể còn ghi `worker.log` và đầu ra trong 10 s ân hạn TERM hoặc lâu hơn); job kế tiếp quét các thư mục tên UUID còn sót khi host rảnh (không có `request.json`, không có `processing.json`).
- **Hủy:** thẻ chờ duyệt hay job đang chờ hàng thì kết thúc ngay, không ghi gì cho host. Job đang chạy thì ghi `cancel.json {id}`; app vẫn đợi trạng thái cuối của host, vì CORE chỉ chạy lại sau khi worker dừng. App dừng (`close()`): rút yêu cầu chưa được nhận, không thì ghi `cancel.json`; host vẫn tự dừng worker và chạy lại CORE.
- **Trạng thái cho banner:** `GET /gpu/state` (đọc được qua tailnet) trả `{enabled: false}` khi cờ tắt, còn khi cờ bật: `mode ∈ {shared, pausing, paused, resuming, failed}` (lease trong app trước, rồi bản ghi của guard; bản ghi `failed` là `failed`), `retry_after`, `expected_end`, loại job đang chạy, `broker`, `approvals` và tối đa 8 job của chủ sở hữu. `/status` có thêm khối `gpu` chỉ khi cờ bật.
- **Đổi stack:** khi cờ bật, `POST /stack/switch` từ chối `gpu_job_active` (409) lúc có job chờ hay chạy, và `core_paused` (409) khi bản ghi của guard còn.
- **Tailnet:** mọi `/api/v1/harness/gpu/jobs*` chỉ dùng từ máy chủ (như đổi stack), vì một job tạm dừng CORE trên host.
- Log chỉ có mã job, loại, trạng thái, mã lỗi; không có văn bản thẻ, đầu vào hay đường dẫn.

### 5.3 Phía host: `stacks/bin/aevra-gpu-broker`

Mã: `scripts/aevra_gpu_broker.py` (chỉ thư viện chuẩn, chạy bằng venv repo với `python -I`, giống guard), `stacks/bin/aevra-gpu-broker`, `stacks/systemd/aevra-gpu-dir.service.in`, `aevra-gpu.path.in`, `aevra-gpu.service.in`.

`handle-request` (ExecStart của `aevra-gpu.service`):

1. Mở `$XDG_RUNTIME_DIR/aevra-gpu` (thư mục thật của uid này, 0700), lấy `flock` không chờ trên `handler.lock`, đổi tên `request.json` → `processing.json`.
2. Kiểm nghiêm: tệp thường, ≤ 512 byte, JSON không trùng khóa và không NaN, đúng năm khóa, `id` là UUID4 dạng chuẩn, `job_kind` và `stack` trong danh sách, `eta_seconds` là số nguyên 1..2700 (không bool, không float), `requested_at` UTC. Sai thì `request_invalid`; lệch hơn 120 s thì `request_expired`.
3. **Kiểm trước khi đổi gì:** guard chạy được (`config_invalid`); danh sách worker riêng của chủ dự án `~/.config/aevra/gpu-workers.json` (tệp thường của uid này, không bit group/other, ≤ 16 KiB, `{"version": 1, "workers": {kind: {argv, max_seconds, mem_floor_mib}}}`; `argv[0]` tuyệt đối; `{job_dir}` chỉ được đứng nguyên một tham số; `max_seconds` 1..2700; sai là `config_invalid`); có worker cho loại này (`job_kind_unavailable`); tệp worker có và chạy được (`worker_unavailable`); `~/.local/state/aevra/gpu-jobs` và `<id>` là thư mục thật 0700 của uid này, không phải symlink (`job_dir_invalid`); `cancel.json` đã nêu job này thì `cancelled` mà không đụng gì.
4. Thời gian của worker là `T = min(eta_seconds, max_seconds)`: chủ dự án duyệt `eta` trên thẻ, còn `max_seconds` trong danh sách worker là trần của máy. Ghi `pausing` (với `expected_end`), rồi đặt **dead-man**: `systemd-run --user --collect --unit=aevra-gpu-deadman-<id> --on-active=<T + 300 + 40 + 120>s … aevra-stack llama-resume <stack> --job <id> --timeout 180 --lock-wait 960`. Không đặt được thì `deadman_unavailable`, CORE không bị dừng.
5. `aevra-stack llama-pause <stack> --job <id> --seconds <min(2700, T + 300)>`. Guard từ chối (exit 3) thì gỡ dead-man, ghi `failed` với mã đầu tiên guard log (ví dụ `measurement_lock_held`, `app_gpu_resident`, `switch_in_progress`), không gì đổi. Exit 4/130 thì không chạy worker nhưng vẫn resume.
6. Ghi `running`; chạy worker trong **nhóm tiến trình riêng** (`start_new_session`), `cwd` là thư mục job, stdin rỗng, stdout/stderr vào `worker.log` 0600 trong thư mục job, môi trường tối thiểu (`HOME`, `PATH=/usr/local/bin:/usr/bin:/bin`, `LANG=C.UTF-8`, `CUDA_VISIBLE_DEVICES=0`, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `PYTHONNOUSERSITE=1`). Mỗi giây kiểm: tín hiệu dừng (`interrupted`), `cancel.json` (`cancelled`), quá `T` (`gpu_job_timeout`), MemAvailable dưới `mem_floor_mib` (mặc định 2048) hoặc không đọc được (`gpu_job_memory_floor`).
7. Luôn dừng cả nhóm: SIGTERM, chờ 10 s, SIGKILL, thu worker, chờ nhóm biến mất tới 30 s (con của worker vẫn trong nhóm dù worker đã thoát). Nhóm còn sót thì log `worker_group_unverified`; `llama-resume` vẫn từ chối khi VRAM chưa trống, nên hai model không bao giờ dùng chung card.
8. **Luôn** ghi `resuming` rồi `aevra-stack llama-resume <stack> --job <id> --timeout 180` khi pause đã được thử. Thành công thì gỡ dead-man và ghi `done`, `cancelled` hoặc `failed` (`worker_failed`, `worker_start_failed`, `gpu_job_timeout`, `gpu_job_memory_floor`, `interrupted`, mã pause, `broker_error`). Resume lỗi thì `failed / core_resume_failed`, dead-man **giữ nguyên** và thử lại thêm một lần: resume của handler bắt đầu muộn nhất ở khoảng `T + 370` s sau khi đặt dead-man, còn dead-man bắn ở `T + 460` s. Nếu nó bắn khi resume của handler còn giữ flock (`compose up --wait` tới 600 s), `--lock-wait 960` làm nó chờ resume đó kết thúc (lệnh resume của handler bị giết ở 900 s) rồi mới chạy, thay vì thoát `stack_lock_busy` và mất lượt. Resume của handler thành công thì dead-man đang chờ thấy bản ghi đã mất và là no-op. Bản ghi của guard giữ chat ở `core_paused` tới lúc đó.
9. Xóa `processing.json` và `cancel.json`. Exit 0 (done, cancelled), 3 (từ chối trước khi đổi gì), 4 (lỗi sau khi đã đổi), 130 (bị ngắt).

`finish-request` (ExecStopPost): nếu `processing.json` còn (handler bị giết), và trạng thái cuối của job chưa phải done/failed/cancelled, chạy `llama-resume --job`, ghi `failed / interrupted` (hoặc `core_resume_failed`), dọn tệp. Chạy tay (không có `SERVICE_RESULT`) chỉ khi `systemctl --user is-active aevra-gpu.service` là `inactive` hoặc `failed`.

Unit: `aevra-gpu.service` là oneshot, `KillMode=mixed` (dừng service chỉ gửi SIGTERM cho handler; handler dừng nhóm worker rồi vẫn resume), `TimeoutStartSec=4200` (≥ 2700 + 300 + 40 + 900), `TimeoutStopSec=1200`, `UMask=0077`, `NoNewPrivileges=yes`. `aevra-gpu-dir.service` tạo thư mục 0700 lúc đăng nhập; `aevra-gpu.path` theo dõi `PathExists=%t/aevra-gpu/request.json`. `aevra-gpu-broker install-units [--unit-dir DIR]` ghi ba unit (0644) với đường dẫn checkout này và in lệnh `systemctl --user daemon-reload && systemctl --user enable --now aevra-gpu.path` cho chủ dự án tự chạy.

### 5.4 Bốn lớp bảo đảm CORE quay lại

1. Đường thường: bước 8 của handler (trong `finally`, cả khi lỗi Python bất ngờ: `broker_error`).
2. Service bị dừng hay quá `TimeoutStartSec`: handler nhận SIGTERM (`KillMode=mixed`), dừng worker, resume.
3. Handler bị SIGKILL (OOM, hết `TimeoutStopSec`): `finish-request` resume.
4. Cả service lẫn ExecStopPost hỏng, hoặc resume của handler lỗi: dead-man của systemd chạy `llama-resume --job … --lock-wait 960` ở hạn, chờ flock nếu một resume khác đang chạy. Một dead-man trễ của job cũ là no-op với job mới (§4.2).

Thứ tự khóa và lý do không giữ flock của guard suốt job: `llama-pause` và `llama-resume` tự lấy flock của guard; giữ flock đó suốt job sẽ khóa chết chính hai lệnh này. Giữa pause và resume, bản ghi của guard chặn mọi thao tác chen ngang: `up` / `switch` từ chối `core_paused`, `gpu_measurement_lock.MeasurementLock.acquire()` từ chối `core_paused`, app chặn nhanh chat. Khóa đo (#245) được kiểm hai lần: app đọc nó trước khi lấy lease (§5.2 bước 2), nên chat không bao giờ bị trả `core_paused` vì một job sẽ bị từ chối, và `llama-pause` kiểm lại dưới flock của guard: job của app không có token nên không bao giờ dừng CORE khi có lần đo đăng ký. Khi handler đang chạy job, `up`/`down`/`switch` từ chối `gpu_job_active` (§4.3). `handler.lock` chỉ để hai handler (ví dụ một bản chạy tay) không chạy cùng lúc.

### 5.5 Web UI

`apps/harness/static/aevra/gpu_jobs.js` (không DOM, test bằng Node) và phần nối trong `app.js`, `app.css`, `api.js`:

- Chỉ khi `/status.gpu.exclusive_jobs` là `true` trang mới đọc `GET /gpu/state` (5 s khi rảnh, 2 s khi có job hay CORE dừng). Lần đọc lỗi giữ trạng thái cũ, nên CORE đang dừng không bao giờ mở khóa ô soạn tin vì một lần mạng chập chờn.
- Banner dưới thanh trên cùng: "GPU đang dùng cho tạo video. Chat và giọng nói tạm dừng, dự kiến quay lại lúc HH:MM." (`pausing`, `resuming` có câu riêng); `failed` hiện banner đỏ hướng dẫn chạy `stacks/bin/aevra-stack llama-resume core` hoặc down/up stack trên máy chủ. Không có nút "khởi động lại stack" vì `switch` bị guard từ chối khi bản ghi còn.
- Nút giọng nói bị khóa. Ô soạn tin thì không (từ 2026-12-30): tin gửi khi CORE đang dừng ở lại trong ô, kèm lý do và giờ quay lại nếu biết, rồi tự gửi đúng một lần khi CORE chạy lại. Mỗi hội thoại có tối đa một tin chờ; hội thoại không mở cũng được gửi.
  - "Hủy chờ" hoặc sửa tin nhắn thì tin trở lại là bản nháp. Xóa hội thoại thì bỏ tin và có thông báo. Tin chỉ nằm trong bộ nhớ của trang, nên đóng trang khi còn tin chờ thì được hỏi lại trước (app desktop hỏi bằng hộp thoại của trang); đã đóng hay đăng xuất thì không gửi nữa.
  - Tin gửi khi tệp đính kèm còn đang đọc (tệp văn bản cũng vậy) thì chờ hết các tệp. Tệp không đọc được thì không gửi, tin vẫn nằm trong ô. Ảnh hay trang quét gặp lúc model bận hoặc CORE đang dừng (`inference_busy`, `core_paused`) thì trang tự gửi đọc lại, không bỏ tệp.
  - Tin đang được đọc xem có phải yêu cầu tạo clip mà bạn mở hội thoại khác, hoặc mất phiên, thì tiếp tục chờ rồi tự gửi.
  - Trang chỉ biết CORE dừng ở lần đọc `/gpu/state` gần nhất. Nếu máy chủ từ chối bằng `core_paused` trước khi lượt có gì, câu trả lời chờ ngay trong hội thoại và tự chạy khi CORE chạy lại; "Dừng" hủy việc chờ. Máy chủ vẫn từ chối dù trạng thái báo CORE đang chạy thì thử tối đa 5 lần nữa rồi báo lỗi.
  - Một lượt (gửi, tạo lại, sửa câu hỏi, clip) hoặc đã lưu trọn trên thiết bị và được chạy, hoặc không để lại gì: hàng tin nhắn và hội thoại ghi trong một transaction (`store.js` `saveTurn`); lỗi thì chữ và tệp trở lại ô soạn hoặc ô sửa, kèm một thông báo nêu tên hội thoại. Hội thoại mới chưa lưu được tin đầu thì bị bỏ, chữ về ô của "Chat mới". Không đọc được danh sách hội thoại thì không dừng lượt nào.
  - Câu trả lời xong mà không lưu được thì thử thêm một lần, vẫn lỗi thì trang nhắc sao chép.
  - Tạo lại, sửa câu hỏi và `/video` vẫn bị từ chối bằng thông báo khi CORE đang dừng.
- Thẻ job: `awaiting_approval` có "Xem và duyệt" (mở hộp thoại với đúng văn bản thẻ của máy chủ và số giây còn lại, rồi gửi digest và nonce đã xem) và "Bỏ"; job chờ hay chạy có "Hủy tác vụ"; job xong hiện kết quả hoặc mã lỗi bằng tiếng Việt (`GPU_ERRORS`, test bảo đảm mọi mã của app, route và host đều có câu).
- `api.js`: câu tiếng Việt cho `gpu_job_active`.

### 5.6 Sửa ADR-205

Thêm một loại thư mục yêu cầu thứ hai, cùng luật với `aevra-switch`: thư mục 0700 của uid, `request.json` ghi bằng hard link không thay thế, quá 120 s là hết hạn, handler đổi tên sang `processing.json` trước khi làm, ExecStopPost dọn khi handler bị giết. Khác ADR-205: unit nằm trong repo này (`stacks/systemd/*.in`) thay vì repo `aevra-shell`, vì handler phải gọi guard của đúng checkout; về sau có thể chuyển sang `aevra-shell handle-request gpu` mà không đổi giao ước tệp.

### 5.7 Khi cờ tắt

- `app.state.gpu_jobs` là `None`; không dựng `ExclusiveGpuJobs`, không import `gpu_jobs.py` (và không import `gpu_admission` khi voice tắt, test `test_flag_off_keeps_route_set_and_imports_no_voice_module`).
- `GET /gpu/state` trả `{"enabled": false}`; mọi route job trả 503 `gpu_exclusive_disabled`; `/status` không có khóa `gpu`; trang không đọc `/gpu/state`, không có banner hay khóa.
- `approvals.py` chỉ thêm một loại (`gpu_exclusive`) vào danh sách; các loại cũ và thời hạn không đổi.
- Không catalog, prompt hay template nào đổi: bộ TPE-2 request-identity và golden chạy lại không đổi (§9).

### 5.8 Còn thiếu (không thuộc PR này)

- Gọi `ExclusiveGpuJobs.propose` từ `GenerationJobs` (WP10) với `prepare` / `collect` cho đầu vào và đầu ra thật; hiện chỉ có route HTTP đề xuất job trống.
- Worker thật trong `~/.config/aevra/gpu-workers.json` (WP15 video, WP17 lip sync, ảnh 1024 px). Chạy worker dưới `bwrap` cần bind `/dev/nvidia*`; để cho bước làm cứng riêng có smoke test CUDA (ADR-227 rủi ro 6). `argv` có thể tự bắt đầu bằng `bwrap`.
- Tiến độ chi tiết (bước x/y) do worker ghi vào thư mục job; WP10 đọc.

## 6. Rủi ro và giới hạn

1. **Khe giữa kiểm và ghi bản ghi.** Voice có thể được Prepare trong khoảng giữa lúc `llama-pause` kiểm `app_gpu_resident` và lúc ghi bản ghi `pausing`. Khi đó ASR giữ VRAM, gate VRAM sau stop trượt và pause thành `failed / gpu_release_unverified`, llama dừng tới khi voice nhả GPU (tự nhả sau 120 s rảnh) và `llama-resume` đạt gate. Không bao giờ tranh GPU, nhưng CORE dừng lâu hơn. Ở INFRA-4, broker chỉ xin pause sau khi app đã giữ lease độc quyền (lease này chặn voice), nên khe này đóng lại.
2. **Nhận diện voice qua VRAM trong cgroup của unit app.** TTS chạy CPU nên không thấy được, và cũng không cần thấy.
3. **Đọc `/proc/<pid>/environ` của unit app** để biết app đã nạp cờ. Chỉ giải mã đúng khóa `ASSISTANT_GPU_EXCLUSIVE_JOBS`; không giá trị nào khác ra khỏi hàm hay vào log.
4. **App đọc bản ghi mỗi lần vào admission** (một `open` + `fstat` + `read` ≤ 4 KiB trên tmpfs). Chỉ khi cờ bật.
5. **Bản ghi `failed` giữ chat ở `core_paused`** cho tới khi có `llama-resume` hoặc `down`. Đây là chủ ý (fail closed); dead-man của broker gọi resume thêm một lần ở hạn của nó (chờ flock nếu cần, §5.3 bước 8), sau đó cần chủ dự án. Dead-man là một lần thử: hai lần resume cùng lỗi thì chủ dự án phải chạy `llama-resume` bằng tay.
6. Thời gian từ pause tới CORE khỏe chưa đo; lần đọc trọng số lạnh có thể mất nhiều phút (ADR-227 rủi ro 1).
7. **Khe voice ở INFRA-3 được đóng khi đi qua broker:** app giữ lease độc quyền (chặn voice Prepare) trước khi ghi `request.json`. Chạy `llama-pause` bằng tay vẫn còn khe đó.
8. **Ước lượng 180 s** thời gian CORE khởi động lại trong văn bản thẻ chưa đo; đổi theo §8.
9. **Tiến trình thoát khỏi nhóm** (`setsid` trong worker) không bị SIGKILL nhóm bắt. `KillMode=mixed` giết mọi tiến trình còn lại trong cgroup của service khi service kết thúc, và `llama-resume` không chạy khi VRAM chưa trống, nên CORE không tranh GPU; nhưng CORE có thể dừng lâu hơn.
10. **Thời gian CORE dừng thật** là pause (thường ≤ 90 s, trần 300 s) + `T = min(eta, max_seconds)` + dừng nhóm worker (≤ 70 s) + resume (gate ≤ 180 s, `compose up --wait` ≤ 600 s). Thẻ duyệt in `ceil((eta + 180) / 60)` phút: phần `eta` được host ép đúng, phần khởi động lại (180 s) vẫn là ước lượng tới khi §8 có số đo. `max_seconds` nhỏ hơn `eta` chỉ làm job ngắn hơn thẻ, không bao giờ dài hơn. App hủy job ở `300 + eta + 900` s chỉ là lưới an toàn cuối.
11. **Thư mục job trên đĩa** (`~/.local/state/aevra/gpu-jobs`), không trên tmpfs `$XDG_RUNTIME_DIR` (nhỏ). App xóa thư mục sau mỗi job mà host đã xong; thư mục của job bị bỏ giữa chừng được giữ tới lần quét kế tiếp (§5.2 bước 8) và chỉ chứa đầu vào/đầu ra của job đó. Lần quét giả định chỉ một app (một stack) chạy job tại một thời điểm, đúng với luật `other_stack_present`.
12. **Khe nhỏ của kiểm khóa đo trong app:** khóa đo được tạo đúng giữa lần app kiểm và lúc `llama-pause` kiểm vẫn làm chat trả `core_paused` trong vài giây trước khi host từ chối. Runner nên lấy khóa trước khi bắt đầu đo (như S0 đang làm), nên khe này không rơi vào giữa lần đo.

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

### 7.1 Broker đầu-cuối (cần chủ dự án, chưa chạy)

Cùng điều kiện như trên. Không cần bật cờ duyệt chung vì broker có kho duyệt riêng, nhưng app phải có catalog workspace. Cài unit và một worker thử không dùng GPU (chỉ đo pause/resume qua broker):

```bash
cd /home/korosaki-ryukai/Workspace/Server/ai
stacks/bin/aevra-gpu-broker install-units
systemctl --user daemon-reload && systemctl --user enable --now aevra-gpu.path   # chủ dự án gõ
install -d -m 0700 ~/.config/aevra
printf '%s\n' '{"version": 1, "workers": {"image": {"argv": ["/usr/bin/sleep", "20"], "max_seconds": 120, "mem_floor_mib": 2048}}}' > ~/.config/aevra/gpu-workers.json
chmod 0600 ~/.config/aevra/gpu-workers.json
```

Rồi trên web UI của máy chủ (không qua tailnet): gọi `POST /api/v1/harness/gpu/jobs {"job_kind": "image", "eta_seconds": 120}` (ví dụ từ DevTools), duyệt thẻ trên banner, quan sát: banner "GPU đang dùng…", chat trả `core_paused` ngay, `journalctl --user -u aevra-gpu.service` có `aevra_gpu_broker_state … state=pausing|running|resuming|done`, banner tắt khi CORE khỏe. Thử thêm: hủy giữa job; `systemctl --user stop aevra-gpu.service` giữa job (phải thấy `interrupted` và CORE chạy lại); `systemctl --user list-timers 'aevra-gpu-deadman-*'` trống sau mỗi job thành công. Ghi thời gian từ lúc duyệt tới `running` và từ `resuming` tới `done` vào §8.

Gỡ: `systemctl --user disable --now aevra-gpu.path`, xóa ba unit trong `~/.config/systemd/user/`, `systemctl --user daemon-reload`, xóa `~/.config/aevra/gpu-workers.json`.

## 8. Kết quả đo

Đo ngày 2026-12-27 bằng đúng vòng lặp ở §7, 10 lần ấm và 10 lần lạnh, 20/20 lần CORE khỏe lại.

| | Trung vị | p90 | Lớn nhất |
|---|---|---|---|
| Dừng CORE, page cache ấm | 0,8 s | 0,8 s | 2,2 s |
| Dừng CORE, page cache lạnh | 0,7 s | 1,3 s | 1,3 s |
| Bật lại CORE, page cache ấm | 6,3 s | 6,3 s | 11,5 s |
| Bật lại CORE, page cache lạnh | 26,2 s | 26,7 s | 31,6 s |

Khác với điều kiện ở §7:

- Lần lạnh bỏ tệp model khỏi page cache bằng `dd iflag=nocache`, không dùng `sudo` để xóa toàn bộ page cache. Các tệp khác vẫn có thể còn trong cache.
- Runner CI không tạm dừng, nhưng không có job CI nào do nhánh này đẩy lên. Vài bộ test nhỏ chạy CPU cùng lúc, nên số đo có thể cao hơn máy rảnh.
- Chưa kiểm bằng tay câu "CORE đang tạm dừng…" trên UI trong các lần này; phần đó thuộc §7.1.

## 9. Kiểm phần mềm

Chỉ kiểm phần mềm bằng host giả, không đo model, không chạm GPU, CORE, app hay thư mục runtime thật. Lệnh và số đếm chính xác ghi ở dev_log ngày 2026-12-18.

- `tests/test_gpu_exclusive_admission.py`: ma trận lease, ETA biên (1, 2700, 0, 2701, bool, float), chuyển mode, token cũ/lạ, hủy giữa lease, lỗi trong khối, cách ly khi hủy lời gọi không borrow, `guard_gpu` chặn nhanh không cách ly, đọc bản ghi host (thiếu, của stack khác, hỏng, symlink, thư mục, quá lớn, khóa trùng, `failed`, hạn đã qua, hạn không có múi giờ, hạn quá xa), slot harness (chặn ở lối vào, cửa sổ bắt đầu khi đang chờ, gate ném lỗi, hủy người chờ), ánh xạ 503 + `Retry-After` (harness, voice harness, `apps/api/voice`), stream, cờ tắt giữ lựa chọn ADR-204, ghép app thật với cờ bật (chat chặn nhanh rồi phục hồi; voice Prepare 503), job ảnh với lease ngắn.
- `tests/test_aevra_stack_pause.py`: ma trận từ chối của pause (17 trường hợp, không đổi gì), báo mọi lý do một lần, biên tham số, VRAM không được trả, stop lỗi, bị ngắt, flock bận, resume thành công với `--no-recreate`, chờ worker thoát, worker không thoát, từng gate của resume hết hạn (8 trường hợp), tiến trình lạ rời đi kịp, bản ghi không khớp, symlink, start lỗi, resume bị ngắt, phục hồi sau pause hỏng, bản ghi cũ cạnh llama khỏe (4 trạng thái), llama đang khởi động, voice headroom thấp, khóa đo (resume chạy tiếp; token của chính runner; 8 trường hợp token bị từ chối), `--job` lệch hoặc không còn bản ghi là no-op, `up`/`switch` từ chối và `down` xóa bản ghi, `gpu_measurement_lock.MeasurementLock` từ chối `core_paused` (cả khi pause chen vào lúc đang lấy khóa, và bản ghi không đọc được), runner đo không dùng khóa #245 trần, ghim hằng số giữa các module.
- `tests/test_stack_compose.py`: `restart: "no"`, `stop_grace_period` bằng thời hạn stop của pause, `start_period` ≤ thời hạn chờ của `up --wait`, resume dùng `--no-recreate --no-deps`.
- `tests/test_gpu_jobs_app.py` (INFRA-4, phía app): tệp yêu cầu (đúng năm khóa, ≤ 512 byte, 0600, không thay yêu cầu đang chờ, yêu cầu cũ bị thay), rút yêu cầu chỉ của job này, `cancel.json`, đọc `state.json` (11 dạng sai, khóa trùng, quá lớn, symlink), thư mục job 0700 và xóa không theo symlink; dịch vụ: luồng đầy đủ với host giả (lease `pausing → paused → resuming`, chat chặn nhanh suốt job, `prepare`/`collect`, log không có văn bản thẻ), từ chối, digest/nonce lệch, thẻ hết hạn, chủ khác không thấy gì, biên `eta` (0, 1, 2700, 2701, float, bool), sức chứa, không catalog, hủy thẻ / job chờ / job đang chạy, mã lỗi của host, broker chưa cài, không ai nhận yêu cầu, handler mất, host treo (hủy rồi hết giờ), host trả lời trễ, ba lý do lease bị từ chối, chờ slot quá hạn, hai job FIFO, app đóng giữa job và trước khi host nhận, banner; route với cờ tắt và bật, `/status`, đổi stack bị chặn, tailnet.
- Sửa sau review (2026-12-18): `tests/test_gpu_jobs_app.py` thêm `eta_seconds` trong yêu cầu (biên 1, 2700; 0, 2701, float, bool, chuỗi bị từ chối) và job thật mang đúng `eta` đã duyệt; khóa đo `live` (stack này và stack kia), `foreign`, `invalid`, gốc không suy ra được: job `failed` với mã của guard, lease không bao giờ được xin, chat không bao giờ thấy `core_paused`, không ghi gì cho host; khóa `stale` không chặn; suy gốc trạng thái (7 dạng); thư mục job giữ lại khi app đóng giữa job và khi host không trả lời, xóa khi rút yêu cầu, quét khi host rảnh (giữ job hiện tại và tên không phải UUID). `tests/test_gpu_broker_host.py` thêm `eta` sai (6 dạng), `eta` 20/60/2700 với `max_seconds` 60 giới hạn worker, `--seconds` của pause và hạn dead-man, `expected_end` theo `eta`, dead-man có `--lock-wait 960` và resume lỗi không gỡ dead-man. `tests/test_aevra_stack_pause.py` thêm dead-man chờ flock của resume handler rồi khởi động llama từ bản ghi `failed`, dead-man sau resume thành công là no-op, `--lock-wait` có giới hạn và giữ bản ghi, không có `--lock-wait` thì từ chối ngay, biên `--lock-wait`, chỉ `llama-resume` có cờ này, `up`/`down`/`switch` từ chối `gpu_job_active` (4 trường hợp, bản ghi giữ nguyên), `processing.json` sót không chặn `down`, pause/resume của chính handler vẫn chạy, khóa handler không mở được coi như đang giữ.
- `tests/test_gpu_broker_host.py` (INFRA-4, phía host): luồng đầy đủ (thứ tự lệnh dead-man → pause → worker → resume → gỡ dead-man, môi trường worker tối thiểu, không lộ biến môi trường khác), không có yêu cầu, 8 yêu cầu sai và 5 dạng byte hỏng, symlink, hết hạn, 13 lý do từ chối trước khi đổi gì, hủy trước khi chạy, dead-man không đặt được, pause bị từ chối / lỗi / bị ngắt, worker lỗi / không chạy được / quá giờ / để lại tiến trình con / thiếu RAM / bị hủy / bị tín hiệu, resume lỗi giữ dead-man, lỗi Python bất ngờ vẫn resume, handler thứ hai, thư mục không riêng, `finish-request` (5 trường hợp), `install-units`, giới hạn thời gian của unit, hằng số khớp giữa app, host, guard và lease; hai test chạy thật script bằng `python -I` với guard giả và một worker shell (đầu-cuối; worker treo có tiến trình con bị giết cả nhóm).
- `tests/test_aevra_gpu_jobs.mjs` (Node): banner theo từng `mode`, trạng thái lỗi/không bật, thẻ job và nút, bỏ job sai dạng, hộp thoại duyệt, đúng digest và nonce được gửi, mọi mã có câu tiếng Việt, nối trong `app.js`.
- Bộ test cũ của guard, voice, ảnh, slot harness, stream, duyệt, tailnet, đổi stack, TPE-2 và golden chạy lại không đổi.

## 10. Rollback

- Bỏ dòng `ASSISTANT_GPU_EXCLUSIVE_JOBS` (hoặc đặt `0`) trong `common.env`, chạy `llama-resume <stack>` nếu còn bản ghi, rồi `down` / `up`.
- Broker: `systemctl --user disable --now aevra-gpu.path`, xóa `aevra-gpu-dir.service`, `aevra-gpu.path`, `aevra-gpu.service` trong `~/.config/systemd/user/`, `systemctl --user daemon-reload`. Không có unit thì app báo `gpu_broker_unavailable` và không dừng gì.
- Revert PR: guard mất hai lệnh mới, broker và route GPU biến mất; app trở về ADR-204.
