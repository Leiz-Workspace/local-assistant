/**
 * Vietnamese text for finite codes that api.js ERRORS does not cover: failures of O2 agent steps
 * (file, grep, memory and knowledge tools) and of the Approvals and Runs / Jobs panel actions.
 * No DOM, unit-tested in Node.
 */

/**
 * Codes the agent's file, grep and memory tools return unchanged (harness_file_tools.py, tool_registry.py),
 * and the agent loop's own step refusals (agent_loop.py) that api.js ERRORS does not cover.
 */
export const AGENT_STEP_ERRORS = Object.freeze({
  file_reference_invalid: "Không xác định được tệp cần mở (tên hoặc mã tệp không hợp lệ).",
  file_range_invalid: "Đoạn cần đọc trong tệp không hợp lệ.",
  file_range_unit_invalid: "Tệp này không đọc được theo đơn vị đó (dòng, trang, slide hoặc trang tính).",
  file_read_failed: "Không đọc được tệp.",
  file_outline_failed: "Không xem được cấu trúc tệp.",
  file_search_not_wired: "Máy chủ chưa bật tìm kiếm trong tệp.",
  grep_pattern_invalid: "Mẫu chữ cần tìm trong tệp trống hoặc quá dài.",
  grep_limit_invalid: "Số kết quả tìm chữ yêu cầu không hợp lệ.",
  memory_unavailable: "Bộ nhớ của Aevra chưa sẵn sàng trên máy chủ.",
  memory_too_large: "Tệp bộ nhớ đã vượt giới hạn dung lượng.",
  memory_input_invalid: "Nội dung cần ghi nhớ trống hoặc không hợp lệ.",
  memory_entry_too_long: "Ghi nhớ dài quá 500 ký tự nên Aevra không lưu.",
  memory_secret_refused: "Nội dung trông giống mật khẩu, khóa, token hoặc số thẻ nên Aevra không lưu vào bộ nhớ.",
  fetch_url_untrusted: "Aevra chỉ mở trang bạn đã gõ hoặc trang có trong kết quả tìm kiếm; trang này không được mở.",
  // Google connector tool steps (ADR-213 §17; runtime.py ERROR_TEXT keeps the same text).
  google_not_found: "Không tìm thấy mục này trên Google (mã sai hoặc bạn không có quyền xem).",
  google_forbidden: "Google từ chối quyền truy cập mục này.",
  google_rate_limited: "Google đang giới hạn số lần gọi; hãy thử lại sau ít phút.",
  google_media_unsupported: "Loại tệp này không đọc được dưới dạng văn bản (chỉ Google Docs, Sheets, Slides và tệp văn bản).",
  google_body_limit: "Tệp hoặc nội dung trên Google quá lớn để đọc.",
  connector_arguments_invalid: "Tham số gửi tới Google không hợp lệ.",
  connector_not_allowed: "Thao tác Google này không được phép trong lượt này.",
  connector_unavailable: "Không gọi được Google lúc này; hãy thử lại sau.",
});

/**
 * knowledge.search passes retrieval and ingestion codes through; the explicit /kb tool maps the
 * same codes to its own (chat_tools.KB_CODES), so the agent step shows the /kb text for them.
 */
export const KB_ALIASES = Object.freeze({
  retrieval_busy: "kb_busy",
  retrieval_input_invalid: "kb_query_invalid",
  retrieval_not_ready: "kb_unavailable",
  retrieval_unavailable: "kb_unavailable",
  index_not_ready: "kb_unavailable",
  ingestion_encoder_busy: "kb_busy",
  ingestion_token_busy: "kb_busy",
  ingestion_token_limit: "kb_query_invalid",
  ingestion_limits_exceeded: "kb_query_invalid",
  ingestion_memory_unavailable: "kb_unavailable",
  ingestion_memory_preflight_failed: "kb_unavailable",
  ingestion_token_runtime_unavailable: "kb_unavailable",
  retrieval_encoder_unavailable: "kb_unavailable",
  retrieval_encoder_memory_unavailable: "kb_unavailable",
  retrieval_encoder_memory_preflight_failed: "kb_unavailable",
  retrieval_encoder_timeout: "kb_unavailable",
});

/** Codes the Approvals and Runs / Jobs panel actions receive (approvals.py, generation.py). */
export const PANEL_ERRORS = Object.freeze({
  approval_state_conflict: "Yêu cầu phê duyệt đã hết hạn hoặc đã được quyết định; danh sách đã được làm mới.",
  approval_review_changed: "Nội dung cần duyệt đã thay đổi; hãy bấm Xem để xem lại trước khi quyết định.",
  approval_scope_changed: "Phạm vi thao tác đã thay đổi sau khi duyệt; cần tạo lại yêu cầu.",
  approval_not_found: "Không còn yêu cầu phê duyệt này (đã hết hạn hoặc đã bị xoá).",
  approval_decision_invalid: "Quyết định phê duyệt không hợp lệ.",
  approval_unavailable: "Máy chủ chưa bật luồng phê duyệt.",
  approval_capacity: "Đang có quá nhiều yêu cầu phê duyệt chờ; hãy chờ vài phút cho các yêu cầu cũ hết hạn rồi thử lại.",
  approval_scope_invalid: "Phạm vi của yêu cầu phê duyệt không hợp lệ.",
  approval_artifact_invalid: "Nội dung cần duyệt trống hoặc không đọc được.",
  approval_workspace_not_found: "Không tìm thấy workspace của yêu cầu phê duyệt.",
  approval_review_mismatch: "Nội dung đang chờ duyệt không khớp với nội dung Aevra đề xuất nên không lưu.",
  generation_not_found: "Không còn generation này (có thể đã bị xoá ở tab khác).",
  generation_active: "Generation vẫn đang chạy; hãy hủy trước khi xoá.",
  generation_capacity: "Đã giữ tối đa số generation cho phép (4 mỗi người); hãy xoá bớt generation cũ rồi thử lại.",
  generation_jobs_closed: "Máy chủ đang tắt nên không nhận thêm generation.",
  clip_music_unavailable: "Phần làm nhạc trên máy chủ chưa sẵn sàng, nên chưa làm được video có nhạc nền.",
  clip_effects_unavailable: "Phần làm tiếng động trên máy chủ chưa sẵn sàng, nên chưa làm được video có tiếng động.",
  generation_input_missing: "Không tìm thấy tệp đầu vào trong kho của bạn (có thể đã bị xoá).",
  generation_input_unsupported: "Tệp đầu vào không đúng loại cho vai trò này (ảnh PNG, JPG, WEBP, video MP4 hoặc âm thanh WAV).",
  generation_input_too_large: "Tệp đầu vào vượt giới hạn dung lượng cho phép.",
  generation_output_invalid: "Kết quả tạo ra không hợp lệ nên không lưu.",
  generation_prepare_timeout: "Kiểm tra mô tả quá thời gian cho phép (model có thể đang bận) nên chưa tạo gì; hãy thử lại.",
  generation_prepare_invalid: "Bước kiểm tra mô tả trả về kết quả không hợp lệ nên chưa tạo gì; hãy thử lại.",
  generation_input_unavailable: "Tệp đầu vào không còn trong kho của bạn nên không tạo được; hãy tải lại tệp.",
  generation_input_changed: "Tệp đầu vào đã thay đổi trong lúc chờ nên không tạo; hãy chọn lại tệp.",
  generation_artifact_stored: "Kết quả này đã được lưu thành artifact; hãy mở nó từ danh sách tệp.",
  // Video generation (ADR-227 WP15): codes a video job row can end with.
  video_unavailable: "Máy chủ chưa bật tạo video (cần ASSISTANT_VIDEO_GENERATION_ENABLED=1, đủ trọng số Wan2.2 đã ghim, worker và sandbox FFmpeg).",
  video_busy: "GPU đang bận (đang tạo video hoặc ảnh khác, hoặc giọng nói đang dùng GPU); hãy thử lại sau.",
  video_request_invalid: "Yêu cầu video nằm ngoài khung đã đo (chỉ 832×480 hoặc 480×832, 16 khung/giây, mỗi cảnh quay tối đa 5 giây, tối đa 1 ảnh khung đầu).",
  video_shots_failed: "Chưa chia được mô tả thành các cảnh quay nên chưa có gì được tạo. Hãy thử lại, mô tả rõ hơn, hoặc chọn 5 giây.",
  video_picture_too_long: "Video bắt đầu từ ảnh chỉ dài tối đa 5 giây; hãy chọn độ dài ngắn hơn hoặc bỏ ảnh mở đầu.",
  video_exclusive_required: "Tạo video cần gần trọn GPU: CORE vẫn đang chiếm VRAM nên chưa chạy; cần một cửa sổ GPU độc quyền.",
  video_memory_insufficient: "Máy chủ không đủ RAM trống để tạo video lúc này.",
  video_disk_insufficient: "Ổ đĩa còn quá ít chỗ trống (dưới mức sàn 42 GiB cộng dung lượng khung hình) nên không tạo video.",
  video_workdir_unavailable: "Thư mục làm việc của job media không an toàn hoặc không tạo được (ASSISTANT_MEDIA_JOB_DIR) nên không tạo video.",
  video_vram_insufficient: "GPU hết bộ nhớ trong lúc tạo video nên đã dừng.",
  video_first_frame_unavailable: "Chưa có mô hình ảnh phù hợp để vẽ khung đầu cho video từ mô tả; hãy đính kèm một ảnh khung đầu.",
  video_first_frame_failed: "Không vẽ được khung đầu cho video từ mô tả này.",
  video_first_frame_invalid: "Ảnh khung đầu không đọc được hoặc quá lớn.",
  video_worker_paths_invalid: "Worker tạo video không dùng được thư mục mô hình hoặc tệp đầu ra.",
  video_worker_failed: "Worker tạo video gặp lỗi và đã dừng; không có gì được lưu.",
  video_timeout: "Tạo video quá thời gian cho phép nên đã dừng; không có gì được lưu.",
  video_output_invalid: "Worker tạo video trả về kết quả không hợp lệ nên không lưu.",
  video_mux_failed: "Không đóng gói được khung hình thành MP4 hợp lệ nên không lưu.",
  // Speech synthesis (ADR-227 WP16): codes a speech job row can end with.
  speech_unavailable: "Máy chủ chưa bật đọc thành tệp WAV (cần ASSISTANT_SPEECH_SYNTHESIS_ENABLED=1 và giọng nói đã được nối).",
  speech_busy: "Bộ đọc đang bận (đang đọc tệp khác hoặc giọng nói đang mở); hãy thử lại sau.",
  speech_request_invalid: "Yêu cầu đọc không hợp lệ (chỉ nhận lời cần đọc, không nhận tệp đầu vào).",
  speech_text_unsupported: "Lời cần đọc có ký tự điều khiển, câu quá dài hoặc từ mà giọng đọc chưa hỗ trợ.",
  speech_text_too_long: "Lời cần đọc quá dài; hãy chia thành nhiều đoạn ngắn hơn.",
  speech_too_long: "Giọng đọc dài hơn 30 giây nên không lưu; hãy rút ngắn lời cần đọc.",
  speech_memory_insufficient: "Máy chủ không đủ RAM trống (cần 14 GiB) để nạp bộ đọc lúc này.",
  speech_workdir_unavailable: "Thư mục làm việc của job media không an toàn hoặc không tạo được nên chưa đọc.",
  speech_worker_failed: "Bộ đọc gặp lỗi và đã dừng; không có gì được lưu.",
  speech_timeout: "Đọc quá thời gian cho phép nên đã dừng; không có gì được lưu.",
  speech_output_invalid: "Bộ đọc trả về âm thanh không hợp lệ nên không lưu.",
  // Lip sync (ADR-227 WP17): codes a lip-sync job row can end with.
  lipsync_unavailable: "Máy chủ chưa bật ghép khẩu hình (cần ASSISTANT_LIPSYNC_ENABLED=1, tệp LatentSync đã ghim, bản build audio.cpp đã ghim và sandbox FFmpeg).",
  lipsync_busy: "GPU hoặc bộ đọc đang bận (đang tạo video, ghép khẩu hình hay giọng nói đang mở); hãy thử lại sau.",
  lipsync_request_invalid: "Yêu cầu ghép khẩu hình cần đúng một khuôn mặt (ảnh hoặc video) và một giọng (tệp WAV hoặc lời cần đọc).",
  lipsync_consent_required: "Cần đánh dấu \"Tôi có quyền dùng khuôn mặt và giọng nói này\" trước khi ghép khẩu hình.",
  lipsync_audio_invalid: "Tệp giọng nói không đọc được hoặc quá ngắn (cần WAV dài ít nhất nửa giây).",
  lipsync_audio_too_long: "Giọng nói dài hơn 30 giây; hãy cắt ngắn rồi thử lại.",
  lipsync_voice_unavailable: "Máy chủ chưa bật bộ đọc nên không ghép được từ lời cần đọc; hãy đính kèm tệp WAV.",
  lipsync_voice_failed: "Không đọc được lời cần đọc thành giọng nói nên chưa ghép khẩu hình.",
  lipsync_face_invalid: "Ảnh hoặc video khuôn mặt không đọc được, quá nhỏ hoặc quá dài (video tối đa 60 giây, cạnh tối đa 1920).",
  lipsync_talk_unavailable: "Chưa bật tạo video nên chưa làm được clip đang nói từ ảnh; hãy dùng một video khuôn mặt.",
  lipsync_talk_failed: "Không tạo được clip đang nói từ ảnh khuôn mặt này.",
  lipsync_exclusive_required: "Ghép khẩu hình cần gần trọn GPU: CORE vẫn đang chiếm VRAM nên chưa chạy; cần một cửa sổ GPU độc quyền.",
  lipsync_gpu_unavailable: "Không thấy thiết bị GPU NVIDIA cho sandbox ghép khẩu hình.",
  lipsync_memory_insufficient: "Máy chủ không đủ RAM trống để ghép khẩu hình lúc này.",
  lipsync_disk_insufficient: "Ổ đĩa còn quá ít chỗ trống (dưới mức sàn 42 GiB cộng dung lượng khung hình) nên không ghép khẩu hình.",
  lipsync_workdir_unavailable: "Thư mục làm việc của job media không an toàn hoặc không tạo được nên không ghép khẩu hình.",
  lipsync_worker_failed: "Tiến trình audio.cpp gặp lỗi (có thể không thấy khuôn mặt rõ trong khung hình) và đã dừng; không có gì được lưu.",
  lipsync_timeout: "Ghép khẩu hình quá thời gian cho phép nên đã dừng; không có gì được lưu.",
  lipsync_output_invalid: "audio.cpp trả về khung hình không hợp lệ nên không lưu.",
  lipsync_mux_failed: "Không đóng gói được khung hình và giọng nói thành MP4 hợp lệ nên không lưu.",
});

/**
 * Plan lifecycle codes (P7 7.2): the `/plan` command's status and pause actions. The runner and
 * manager vocabulary (run_planner.py PlanError, phase5_planning.py Phase5Error) mapped to Vietnamese.
 */
export const PLAN_ERRORS = Object.freeze({
  plan_not_wired: "Máy chủ chưa nối PlanManager (kiểm tra ASSISTANT_PLANNING_ENABLED và workspace).",
  plan_disabled: "Lập kế hoạch bounded chưa bật trên máy chủ này.",
  not_found: "Không tìm thấy plan run này.",
  stale: "Checkpoint đã cũ so với run hiện tại; hãy tải lại trạng thái rồi thử lại.",
  expired: "Plan run đã quá hạn dùng; hãy bắt đầu run mới.",
  budget: "Plan run đã đạt giới hạn bước hoặc kích thước đầu ra.",
  busy: "Plan run khác đang chạy; hãy chờ hoặc tạm dừng nó rồi thử lại.",
  closed: "PlanManager đã đóng; hãy tải lại trang.",
  not_resumable: "Plan run này không tạm dừng được (chưa chạy hoặc đã xong).",
  explicit_action_required: "Hành động này cần chủ sở hữu xác nhận tường minh.",
  invalid_plan: "Tài liệu kế hoạch không hợp lệ.",
  uncertain_write: "Bước ghi không chắc chắn nên đã dừng để chờ duyệt.",
});

/**
 * SKILL.md skill codes (ADR-210 §5.6): the Skills panel, the slash menu, chat selection and the
 * agent's skill.load / skill.read_file steps. api.js spreads them into ERRORS.
 */
export const SKILL_ERRORS = Object.freeze({
  skill_not_found: "Không tìm thấy skill này (có thể đã bị xoá, đổi tên hoặc bị skill cùng tên ưu tiên hơn che).",
  skill_invalid_frontmatter: "SKILL.md thiếu hoặc sai phần đầu: cần dòng --- rồi name và description, đóng bằng ---.",
  skill_name_mismatch: "Trường name trong SKILL.md phải trùng tên thư mục của skill.",
  skill_too_large: "SKILL.md vượt 256 KiB nên Aevra không đọc.",
  skill_unsafe_permissions: "Tệp skill cho người khác quyền ghi nên Aevra không đọc; hãy chmod go-w.",
  skill_not_owner: "Tệp skill không thuộc tài khoản của bạn nên Aevra không đọc.",
  skill_symlink: "Skill là liên kết tượng trưng (symlink) nên Aevra không đọc.",
  skill_scan_limit: "Có quá nhiều skill trong thư mục; Aevra chỉ đọc phần đầu danh sách.",
  skill_exists: "Đã có skill cùng tên; hãy mở skill đó để sửa.",
  skill_conflict: "Skill đã thay đổi trên đĩa kể từ khi bạn mở; hãy tải lại rồi sửa tiếp.",
  skill_read_only: "Skill này chỉ đọc; chỉ skill của bạn (~/.config/aevra/skills) mới sửa được ở đây.",
  skill_legacy: "Cách chọn skill cũ (manifest JSON) không còn dùng trong chat; hãy chọn lại skill bằng /tên-skill.",
  skill_load_limit: "Lượt này đã nạp đủ số skill cho phép.",
  skill_file_not_found: "Không tìm thấy tệp này trong thư mục skill.",
  skill_file_too_large: "Tệp trong skill vượt 64 KiB nên không đọc.",
  skill_file_binary: "Tệp trong skill không phải văn bản UTF-8.",
  skill_path_invalid: "Đường dẫn tệp trong skill không hợp lệ.",
});

/**
 * Google connector codes (ADR-213 §16): the Kết nối panel's connect, status and disconnect actions.
 * The callback page (apps/harness/connector_routes.py CALLBACK_MESSAGES) shows the same texts.
 * api.js spreads them into ERRORS.
 */
export const CONNECTOR_ERRORS = Object.freeze({
  connector_not_enabled: "Máy chủ chưa bật connector Google (ASSISTANT_CONNECTOR_GOOGLE_ENABLED).",
  connector_disabled: "Connector Google chưa sẵn sàng trên máy chủ (cấu hình chưa hợp lệ, xem log product_connector_disabled).",
  connector_not_connected: "Chưa có kết nối Google.",
  connector_record_invalid: "Bản ghi kết nối trong Vault không hợp lệ.",
  google_state_invalid: "Phiên đăng nhập Google không hợp lệ hoặc đã hết hạn (mỗi lần bấm chỉ dùng được một lần, trong 10 phút). Hãy bấm “Kết nối Google” lại trong Aevra.",
  google_consent_denied: "Bạn chưa cấp quyền cho Aevra trên trang của Google nên chưa có gì được lưu.",
  google_reauth_required: "Mã đăng nhập Google đã hết hạn hoặc đã được dùng. Hãy bấm “Kết nối Google” lại.",
  google_token_failed: "Google không đổi được mã đăng nhập lấy token. Hãy thử lại sau.",
  google_token_response_invalid: "Google trả về dữ liệu token không hợp lệ nên Aevra không lưu gì.",
  google_no_refresh_token: "Google không cấp refresh token nên Aevra không giữ được kết nối. Hãy gỡ quyền của Aevra trong tài khoản Google rồi kết nối lại.",
  google_scope_widened: "Google cấp nhiều quyền hơn Aevra yêu cầu nên Aevra từ chối lưu.",
  google_redirect_not_registered: "Địa chỉ Aevra đang mở chưa được đăng ký làm redirect URI của OAuth client Google.",
  google_client_file_invalid: "File OAuth client Google trên máy chủ không hợp lệ.",
  google_revoke_failed: "Google chưa thu hồi được quyền (lỗi phía Google hoặc mạng); bản ghi vẫn được giữ, hãy thử lại sau.",
  google_authorization_url_invalid: "Máy chủ trả về địa chỉ đăng nhập không phải của Google nên Aevra không mở.",
  vault_unavailable: "Không lưu được vào Vault (Vault không phản hồi hoặc đang bị khóa). Hãy thử lại sau.",
  vault_config_invalid: "Cấu hình Vault của connector không hợp lệ (file AppRole, địa chỉ hoặc CA).",
  vault_root_token_refused: "Vault cấp token root cho AppRole nên Aevra từ chối dùng.",
  vault_cas_conflict: "Bản ghi kết nối vừa bị thay đổi ở nơi khác. Hãy kết nối lại.",
  // Approval cards of connector create tools (ADR-213 §18).
  connector_actions_not_enabled: "Máy chủ chưa bật thẻ duyệt thao tác Google (ASSISTANT_CONNECTOR_ACTIONS_ENABLED).",
  connector_action_not_found: "Không còn yêu cầu duyệt này trên máy chủ (đã hết hạn, máy chủ đã khởi động lại hoặc thuộc phiên khác).",
  connector_action_expired: "Thẻ duyệt đã hết hạn (15 phút) nên thao tác không được thực hiện.",
  connector_action_used: "Thẻ duyệt này đã được quyết định rồi; mỗi thẻ chỉ dùng được một lần.",
  connector_action_conversation_mismatch: "Thẻ duyệt không thuộc cuộc trò chuyện đang mở.",
  connector_action_unavailable: "Máy chủ chưa tạo được yêu cầu duyệt thao tác Google.",
  // W/X cards (ADR-213 §19; runtime.py ERROR_TEXT keeps the same text).
  connector_action_stale: "Mục trên Google đã thay đổi sau khi thẻ duyệt được tạo nên Aevra không ghi gì. Hãy yêu cầu lại để xem bản xem trước mới.",
  connector_action_uncertain: "Yêu cầu đã được gửi tới Google nhưng không xác nhận được kết quả, nên thao tác có thể đã được thực hiện. Hãy kiểm tra trên Google trước khi yêu cầu lại.",
});

/**
 * Codes whose api.js text fits a /tool card but not an agent step: ERRORS.tool_failed points to
 * "the tool card", which an agent step does not have. These win over `messageFor`.
 */
export const AGENT_STEP_OVERRIDES = Object.freeze({
  tool_failed: "Bước này không chạy xong và máy chủ không gửi lý do; hãy thử lại lượt này.",
});

const CODE = /^[a-z][a-z0-9_]{0,63}$/;

/** Vietnamese text of the finite reason of a refused code.run output (generated_output.REASONS, ADR-222 §10). */
export const OUTPUT_REASONS = Object.freeze({
  duplicate_part_name: "gói tệp có tên phần (part) bị trùng",
  active_content: "tệp có macro, đối tượng nhúng hoặc liên kết ngoài",
  invalid_package: "tệp không phải gói Office hợp lệ",
  formula_refused: "tệp có công thức không được phép",
  file_type_mismatch: "nội dung tệp không khớp với đuôi tệp",
  invalid_name: "tên tệp không hợp lệ",
  verification_failed: "tệp không qua được bước kiểm tra",
  // ADR-222 §12.9: a failed run keeps no file; an unreadable or unchanged copy is not kept.
  program_failed: "chương trình chạy lỗi nên tệp không được giữ",
  unreadable: "tệp không mở được",
  no_change: "tệp không khác gì tệp đầu vào",
});

/**
 * The host notices a turn may carry (`event: notice`); anything else is ignored. The message is
 * marked as host text by this code only, never by a prefix in the answer text (ADR-222 §12.3).
 */
export const HOST_NOTICES = Object.freeze(["file_claim_unverified", "file_turn_host_answer"]);

/**
 * The Vietnamese text of an agent step's failure code: AGENT_STEP_OVERRIDES, then api.js ERRORS
 * through `messageFor` (also for the /kb alias of a retrieval code), then AGENT_STEP_ERRORS;
 * "" when unknown.
 */
export function agentStepMessage(code, messageFor = () => "") {
  if (typeof code !== "string" || !CODE.test(code)) return "";
  if (Object.hasOwn(AGENT_STEP_OVERRIDES, code)) return AGENT_STEP_OVERRIDES[code];
  for (const candidate of [code, KB_ALIASES[code]]) {
    if (!candidate) continue;
    const text = messageFor(candidate);
    if (typeof text === "string" && text) return text;
  }
  return AGENT_STEP_ERRORS[code] || "";
}

/** A panel action's error line: PANEL_ERRORS first, else api.js describe(); the code stays visible. */
export function panelErrorText(error, describe) {
  const code = typeof error?.code === "string" && CODE.test(error.code) ? error.code : "";
  if (code && PANEL_ERRORS[code]) return `${PANEL_ERRORS[code]} (${code})`;
  return describe(error);
}

/**
 * The error line of a memory card or panel action (Lưu, Bỏ qua, Hoàn tác, Sửa, Xóa): codes.js texts
 * (AGENT_STEP_ERRORS, then PANEL_ERRORS), else api.js describe(), which holds the memory and AEVRA.md
 * codes (ADR-207); the code stays visible.
 */
export function memoryApprovalErrorText(error, describe) {
  const code = typeof error?.code === "string" && CODE.test(error.code) ? error.code : "";
  if (code && AGENT_STEP_ERRORS[code] && !PANEL_ERRORS[code]) return `${AGENT_STEP_ERRORS[code]} (${code})`;
  return panelErrorText(error, describe);
}
