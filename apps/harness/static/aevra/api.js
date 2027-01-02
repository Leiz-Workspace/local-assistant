/** Same-origin API client: session recovery, error codes and the chat stream reader. */
import { CONNECTOR_ERRORS, SKILL_ERRORS } from "./codes.js";
import { documentKind } from "./limits.js";
import { sendInParts } from "./uploads.js";

export const API = "/api/v1/harness";

export const ERRORS = {
  inference_unavailable: "Model chưa phản hồi. Kiểm tra model của stack đang chạy và web kết nối được tới nó.",
  profile_not_active: "Profile model này không chạy trong stack hiện tại.",
  tools_not_authorized_for_profile: "Profile đang chạy không có quyền công cụ.",
  switch_unavailable: "Máy này chưa cài bộ chuyển stack (aevra-shell), nên chỉ đổi được bằng aevra stack switch trên máy.",
  profile_already_active: "Profile này đang chạy rồi.",
  stack_busy: "Đang có lượt chat chạy; hãy chờ xong hoặc dừng nó rồi chuyển stack.",
  switch_pending: "Đang có một yêu cầu chuyển stack chờ hoặc đang chạy.",
  switch_request_failed: "Không ghi được yêu cầu chuyển stack cho aevra-shell.",
  invalid_switch_request: "Yêu cầu chuyển stack không hợp lệ.",
  gpu_job_active: "Đang có tác vụ GPU độc quyền chờ hoặc chạy; hãy chờ xong hoặc hủy nó rồi chuyển stack.",
  incomplete_completion: "Câu trả lời bị dừng trước khi hoàn tất.",
  stream_limit: "Câu trả lời vượt giới hạn kích thước stream.",
  special_literals_stale: "Model đang chạy không khớp cấu hình đã duyệt nên Aevra từ chối inference.",
  network_unavailable: "Không kết nối được tới Aevra web.",
  session_required: "Phiên local đã hết hạn.",
  request_limit: "Hội thoại quá dài. Hãy bắt đầu chat mới.",
  invalid_request: "Dữ liệu gửi lên không hợp lệ.",
  invalid_context_request: "Chính sách lịch sử không áp dụng được cho hội thoại này.",
  empty_answer: "Model trả về câu trả lời rỗng.",
  context_overflow: "Tin nhắn hoặc hội thoại vượt giới hạn context của model. Hãy rút ngắn hoặc bắt đầu chat mới.",
  complete_history_pairs_required: "Lịch sử gửi lên không đủ cặp hỏi/đáp. Hãy bắt đầu chat mới.",
  context_archive_capacity: "Bộ nhớ archive đã đầy (16 archive). Xóa bớt archive trong Context hoặc đổi chính sách lịch sử.",
  context_archive_entry_too_large: "Phần hội thoại bị rút gọn quá lớn để lưu archive (128 KB). Hãy bắt đầu chat mới hoặc dùng Sliding window.",
  run_capacity: "Đã đạt giới hạn run: mỗi người giữ tối đa 8 run (tính cả run đã xong), toàn máy chủ tối đa 64. Xóa bớt run cũ bằng lệnh aevra runs remove <mã run> hoặc thử lại sau.",
  run_active: "Run đang chạy; hãy hủy trước khi xóa.",
  run_not_active: "Run đã kết thúc.",
  run_not_found: "Không tìm thấy run.",
  workspace_unavailable: "Máy chủ này chưa cấu hình workspace.",
  review_required: "Bản review đã hết hạn; hãy review lại.",
  skill_operation_denied: "Thao tác skill bị từ chối (hash, quyền hoặc review không hợp lệ).",
  skill_not_installed: "Skill không còn được cài.",
  context_artifact_not_found: "Archive đã hết hạn hoặc không tồn tại.",
  generation_capability_unavailable: "Máy chủ chưa bật backend tạo ảnh/video.",
  artifact_not_ready: "Artifact chưa sẵn sàng.",
  history_unavailable: "Lịch sử run tạm thời không khả dụng.",
  harness_unavailable: "Harness chưa sẵn sàng.",
  ui_csrf_required: "Yêu cầu bị chặn vì không đến từ giao diện Aevra.",
  local_session_required: "Chỉ chấp nhận truy cập trực tiếp từ máy local.",
  tailnet_identity_denied: "Tài khoản Tailscale này không nằm trong danh sách được phép.",
  tailnet_proxy_required: "Chỉ chấp nhận truy cập qua tailscale serve của máy chủ.",
  tailnet_origin_denied: "Địa chỉ truy cập không nằm trong danh sách origin được phép.",
  tailnet_funnel_denied: "Không chấp nhận truy cập qua Tailscale Funnel.",
  tailnet_path_loopback_only: "Chức năng này chỉ dùng được trên chính máy chủ.",
  invalid_workspace_id: "Workspace ID phải là UUID hợp lệ.",
  invalid_run_id: "Run ID phải là UUID hợp lệ.",
  auto_session_disabled: "Máy chủ đang tắt tự tạo phiên.",
  auth_unavailable: "Máy chủ không đọc được file principals (kiểm tra AEVRA_PRINCIPALS_FILE, quyền 0600 và uid của container).",
  single_local_principal_required: "Tự tạo phiên chỉ hỗ trợ file principals có đúng một principal.",
  inference_busy: "Model đang bận trả lời yêu cầu khác. Hãy thử lại sau ít phút.",
  core_paused: "Model đang tạm dừng để nhường GPU cho một tác vụ tạo ảnh/video. Hãy thử lại sau khi tác vụ xong.",
  stream_timeout: "Câu trả lời quá thời gian cho phép và đã bị dừng.",
  attachment_too_large: "Phần chữ của tệp đính kèm vượt giới hạn một lượt (64 KB mỗi tệp, 192 KB tổng).",
  earlier_files_too_large: "Các tệp của tin nhắn trước vượt 32 KB cho một lượt. Hãy tải lại trang rồi gửi lại.",
  earlier_files_invalid: "Máy chủ không đọc được các tệp của tin nhắn trước. Hãy tải lại trang rồi gửi lại.",
  earlier_turns_invalid: "Máy chủ không đọc được các lượt hỏi cũ gửi kèm. Hãy tải lại trang rồi gửi lại.",
  invalid_upstream_event: "Model trả về dữ liệu không hợp lệ.",
  message_too_large: "Tin nhắn quá lớn cho một lượt.",
  strict_context_would_trim: "Chiến lược context Strict không cho cắt lịch sử; hãy đổi chiến lược hoặc bắt đầu chat mới.",
  attachment_upload_too_large: "Tệp vượt giới hạn tải lên (thường là 50 MB; ghi âm và video 1 GB).",
  media_too_long: "Tệp dài hơn mức Aevra nghe được (ghi âm 2 giờ, video 30 phút). Hãy cắt thành nhiều phần.",
  media_unreadable: "Không đọc được tệp ghi âm hoặc video này. Hãy mở thử trên máy, hoặc lưu lại dạng MP3 hoặc MP4 rồi gửi.",
  media_empty: "Tệp không có âm thanh và cũng không có hình.",
  media_unavailable: "Máy chủ chưa bật phần nghe tệp ghi âm.",
  media_keep_off: "Aevra cần giữ tệp để chép lời. Hãy bật giữ tệp trong Cài đặt.",
  media_queue_full: "Đang có nhiều tệp ghi âm chờ xử lý. Hãy chờ xong bớt rồi gửi tiếp.",
  media_disk_full: "Máy chủ gần hết chỗ trống nên chưa nhận được tệp này.",
  pdf_too_large: "PDF vẫn lớn hơn 50 MB sau khi đã thu nhỏ ảnh. Hãy tách PDF thành nhiều phần.",
  upload_not_found: "Lượt tải lên đã bị ngắt. Hãy gửi lại tệp.",
  upload_offset_invalid: "Lượt tải lên đã bị ngắt. Hãy gửi lại tệp.",
  upload_request_invalid: "Yêu cầu tải tệp lên không hợp lệ. Hãy tải lại trang rồi gửi lại tệp.",
  upload_file_changed: "Tệp trên máy đã bị đổi hoặc không đọc được nữa. Hãy chọn lại tệp.",
  file_password_needed: "Tệp có mật khẩu nên Aevra không mở được. Hãy bỏ mật khẩu rồi gửi lại.",
  file_damaged: "Tệp bị hỏng hoặc không đúng định dạng nên Aevra không mở được. Hãy mở tệp trên máy, lưu lại rồi gửi lại.",
  attachment_spool_full: "Máy chủ không còn đủ chỗ trống trên đĩa để nhận tệp. Hãy giải phóng dung lượng rồi thử lại.",
  storage_full: "Máy chủ hết chỗ lưu chữ của tệp. Hãy xóa bớt tệp đã gửi rồi gửi lại; nếu vẫn báo như vậy, hãy báo người quản lý máy chủ.",
  page_store_unavailable: "Máy chủ chưa lưu được chữ của tệp này. Hãy thử lại sau.",
  attachment_type_unsupported: "Aevra chưa đọc được loại tệp này. Đọc được PDF, ảnh, tệp Word, Excel, PowerPoint (cả bản cũ và OpenDocument), EPUB, email EML, ZIP, tệp văn bản/code, tệp ghi âm và video.",
  attachment_empty: "Tệp rỗng.",
  attachment_pictures_only: "Tệp chỉ có hình, không có chữ, và lúc này Aevra không đọc được các hình đó. Hãy xuất tệp sang PDF hoặc gửi riêng từng hình.",
  attachment_text_limit: "Một trang của tệp có quá nhiều chữ để đính kèm (tối đa 64 KB chữ mỗi tệp). Hãy chép phần cần hỏi thành văn bản ngắn hơn.",
  attachment_busy: "Máy đang nhận nhiều tệp cùng lúc. Hãy thử lại sau ít phút.",
  attachments_unavailable: "Máy chủ chưa bật trích tệp (thiếu sandbox hoặc đã tắt).",
  vision_unavailable: "Model đang chạy không đọc được ảnh hoặc trang quét (profile chưa bật vision hoặc model không phản hồi).",
  vision_model_mismatch: "Model đang chạy không khớp profile nên Aevra không gửi ảnh cho nó.",
  vision_incomplete_result: "Ảnh hoặc trang quét có quá nhiều chữ để đọc trong một lần. Hãy chụp hoặc cắt thành từng phần nhỏ hơn rồi gửi lại.",
  vision_invalid_result: "Kết quả đọc ảnh không dùng được. Nếu ảnh có bảng rất rộng hoặc rất dài, hãy cắt thành từng phần rồi gửi lại.",
  invalid_filename: "Tên tệp không hợp lệ.",
  file_type_mismatch: "Đuôi tệp không khớp với nội dung tệp.",
  invalid_file_content: "Nội dung tệp không hợp lệ hoặc không đúng định dạng.",
  office_macro: "Tệp có macro nên Aevra không mở. Hãy lưu lại thành bản không có macro (.docx, .xlsx, .pptx) rồi gửi lại.",
  office_embedded_object: "Tệp có đối tượng nhúng (tệp khác hoặc điều khiển đặt bên trong) nên Aevra không mở. Hãy bỏ đối tượng đó hoặc xuất tệp sang PDF rồi gửi lại.",
  office_external_link: "Tệp lấy một phần nội dung (tệp, mẫu hoặc hình) từ bên ngoài nên Aevra không mở. Liên kết để bấm vào thì không sao. Hãy chép phần đó vào trong tệp hoặc xuất tệp sang PDF rồi gửi lại.",
  text_encoding_unsupported: "Tệp văn bản không ở mã UTF-8 (ví dụ CSV ANSI hoặc Unicode Text từ Excel). Hãy lưu lại dưới dạng 'CSV UTF-8' rồi tải lên lại.",
  archive_limits_exceeded: "Tệp nén bên trong (DOCX, XLSX, PPTX) vượt giới hạn kiểm tra (số mục hoặc kích thước khi giải nén).",
  document_too_large: "Tài liệu vượt một giới hạn kiểm tra an toàn.",
  image_too_large: "Ảnh quá lớn để giải mã an toàn (tối đa 50 megapixel; ảnh trên 20 megapixel hoặc nặng hơn 25 MB được tự thu nhỏ). Hãy thu nhỏ hoặc cắt ảnh rồi gửi lại.",
  image_format_unsupported: "Định dạng ảnh này chưa đọc được (đọc được PNG, JPG, WEBP, GIF, BMP, TIFF, AVIF, HEIC/HEIF). Hãy xuất ảnh sang PNG hoặc JPG rồi gửi lại.",
  invalid_content_length: "Dữ liệu tải lên không hợp lệ.",
  verification_limits_exceeded: "Tệp vượt giới hạn bộ nhớ khi kiểm tra trong sandbox. Hãy tách tệp hoặc gửi bản nhỏ hơn.",
  verification_timeout: "Kiểm tra tệp quá thời gian cho phép.",
  verification_unavailable: "Không kiểm tra được tệp trong sandbox.",
  extraction_timeout: "Trích chữ từ tệp quá thời gian cho phép.",
  extraction_unavailable: "Không trích được chữ từ tệp.",
  artifact_store_unavailable: "Kho artifact chưa bật trên máy chủ này.",
  tool_timeout: "Công cụ chạy quá thời gian cho phép và đã bị dừng.",
  tool_busy: "Công cụ đang bận hoặc vượt giới hạn lượt gọi. Hãy thử lại sau ít phút.",
  tool_unavailable: "Công cụ này chưa bật trên máy chủ.",
  tool_failed: "Công cụ không chạy xong; xem thẻ công cụ để biết lý do.",
  tool_arguments_invalid: "Lệnh công cụ thiếu hoặc sai đối số.",
  tool_evidence_full: "Lượt này có quá nhiều tệp đính kèm nên không còn chỗ cho kết quả công cụ.",
  chat_tools_unavailable: "Máy chủ chưa bật công cụ trong chat.",
  tool_internal_error: "Công cụ gặp lỗi nội bộ.",
  tool_cancelled: "Đã dừng trước khi công cụ chạy xong.",
  search_unavailable: "Máy chủ chưa bật tìm kiếm web (SearXNG).",
  fetch_disabled: "Aevra đang không được ra mạng nên không mở được trang web. Chủ máy bật lại ở Cài đặt › Internet và tệp › Cho Aevra ra mạng.",
  internet_off: "Aevra đang không được ra mạng nên không tìm được trên web. Chủ máy bật lại ở Cài đặt › Internet và tệp › Cho Aevra ra mạng.",
  settings_owner_only: "Chỉ chủ máy đổi được mục này, trên trang Aevra mở ngay tại máy chủ.",
  settings_unavailable: "Máy chủ không lưu được cài đặt; chưa có gì thay đổi.",
  calc_invalid: "Biểu thức không hợp lệ.",
  calc_unsupported: "Biểu thức dùng phép toán hoặc tên không được phép.",
  calc_too_complex: "Biểu thức quá dài hoặc quá phức tạp.",
  calc_overflow: "Kết quả quá lớn.",
  calc_division_by_zero: "Chia cho 0.",
  calc_math_error: "Phép toán không xác định (ví dụ căn của số âm).",
  calc_ambiguous_number: "Số viết chưa rõ nghĩa: dấu chấm hoặc phẩy có thể là phân cách hàng nghìn hay phần thập phân, còn 8:30 có thể là giờ. Hãy viết 50000 (năm mươi nghìn), 50.5 (số thập phân) hoặc dùng / để chia.",
  time_zone_unknown: "Không biết múi giờ này; dùng tên IANA như Asia/Tokyo, tên thành phố như Tokyo hoặc độ lệch như UTC+7.",
  time_zone_ambiguous: "Tên này ứng với nhiều múi giờ đang lệch khác nhau; hãy dùng tên IANA như America/New_York.",
  read_unavailable: "Máy chủ chưa bật /read (thiếu kho tệp hoặc sandbox).",
  read_busy: "Sandbox đang xử lý tệp khác; hãy thử lại sau.",
  read_file_not_found: "Không tìm thấy tệp; gõ /read để xem danh sách tệp đã lưu.",
  read_type_unsupported: "/read chỉ đọc PDF, DOCX, XLSX, PPTX và tệp văn bản/code (TXT, MD, CSV, JSON, LOG…).",
  read_range_invalid: "Khoảng trang không hợp lệ hoặc vượt quá số trang của tệp.",
  read_empty: "Phần được chọn không có chữ.",
  read_failed: "Không đọc được tệp.",
  kb_unavailable: "Máy chủ chưa bật /kb (chỉ mục tài liệu RAG chưa sẵn sàng).",
  kb_busy: "Chỉ mục tài liệu đang xử lý truy vấn khác; hãy thử /kb lại sau.",
  kb_query_invalid: "Câu hỏi cho /kb trống hoặc quá dài.",
  kb_failed: "Không tra được tài liệu đã index; hãy thử lại sau.",
  create_cleanup_uncertain: "Không xác nhận được sandbox đã dừng hẳn; hãy thử lại sau.",
  web_search_query_invalid: "Câu tìm kiếm không hợp lệ.",
  web_search_selector_forbidden: "Câu tìm kiếm dùng cú pháp chọn máy tìm kiếm không được phép.",
  web_search_owner_invalid: "Không xác định được người dùng cho tìm kiếm.",
  web_search_rate_limited: "Đã vượt hạn mức tìm kiếm; hãy thử lại sau.",
  web_search_busy: "Tìm kiếm đang bận; hãy thử lại sau.",
  web_search_unavailable: "Tìm kiếm web chưa sẵn sàng.",
  web_search_provider_unavailable: "SearXNG không phản hồi.",
  web_search_model_unavailable: "Tìm kiếm web cần model nhưng model không phản hồi.",
  web_search_pipeline_invalid: "Tìm kiếm trả về dữ liệu không hợp lệ.",
  web_search_timeout: "Tìm kiếm quá thời gian cho phép.",
  web_search_response_limit: "Kết quả tìm kiếm vượt giới hạn kích thước.",
  web_search_request_limit: "Yêu cầu tìm kiếm vượt giới hạn kích thước.",
  web_search_json_invalid: "Yêu cầu tìm kiếm không phải JSON hợp lệ.",
  web_search_request_invalid: "Yêu cầu tìm kiếm thiếu hoặc sai trường dữ liệu.",
  web_search_media_type: "Yêu cầu tìm kiếm phải gửi dạng JSON.",
  web_fetch_url_invalid: "URL không hợp lệ.",
  web_fetch_address_denied: "Địa chỉ bị chặn (mạng nội bộ, loopback, IP trực tiếp hoặc có thông tin đăng nhập).",
  web_fetch_dns_invalid: "Không phân giải được tên miền hoặc tên miền trỏ vào mạng nội bộ.",
  web_fetch_peer_invalid: "Máy chủ đích không hợp lệ.",
  web_fetch_tls_failed: "Không thiết lập được HTTPS an toàn tới trang này.",
  web_fetch_transport_failed: "Không kết nối được tới trang.",
  web_fetch_http_invalid: "Trang trả về phản hồi HTTP không hợp lệ.",
  web_fetch_http_status: "Trang trả về mã lỗi HTTP.",
  web_fetch_header_limit: "Phản hồi của trang có phần đầu quá lớn.",
  web_fetch_body_limit: "Trang quá lớn để đọc.",
  web_fetch_text_limit: "Trang có quá nhiều chữ để đọc.",
  web_fetch_text_empty: "Trang không có nội dung chữ để đọc.",
  web_fetch_encoding_unsupported: "Trang dùng bảng mã không hỗ trợ.",
  web_fetch_media_unsupported: "Chỉ đọc được trang web, tệp văn bản hoặc PDF.",
  web_fetch_html_invalid: "Không phân tích được HTML của trang.",
  web_fetch_pdf_invalid: "Không mở được tệp PDF này (tệp hỏng hoặc có mật khẩu).",
  web_fetch_pdf_no_text: "Tệp PDF này chỉ có ảnh, không có chữ. Hãy tải về rồi đính kèm vào chat để đọc ảnh.",
  web_fetch_redirect_invalid: "Trang chuyển hướng tới địa chỉ không hợp lệ.",
  web_fetch_redirect_limit: "Trang chuyển hướng quá nhiều lần.",
  web_fetch_response_invalid: "Trang trả về phản hồi không hợp lệ.",
  web_fetch_canonical_invalid: "Địa chỉ trang không hợp lệ.",
  web_fetch_timeout: "Tải trang quá thời gian cho phép.",
  web_fetch_busy: "Đang tải trang khác; hãy thử lại sau.",
  web_fetch_closed: "Bộ tải trang đã đóng.",
  web_fetch_internal: "Bộ tải trang gặp lỗi nội bộ.",
  plan_invalid: "Mô hình viết kế hoạch tệp không hợp lệ; hãy thử diễn đạt yêu cầu khác.",
  plan_truncated: "Kế hoạch tệp quá dài nên bị cắt; hãy chia yêu cầu nhỏ hơn.",
  plan_too_large: "Kế hoạch tệp vượt giới hạn kích thước.",
  plan_context_overflow: "Cuộc trò chuyện quá dài để viết kế hoạch tệp; hãy bắt đầu chat mới.",
  plan_unavailable: "Không gọi được mô hình để viết kế hoạch tệp.",
  plan_timeout: "Mô hình viết kế hoạch tệp quá thời gian cho phép.",
  plan_image_invalid: "Kế hoạch tệp dùng ảnh không hợp lệ.",
  formula_refused: "Kế hoạch có công thức không được phép (chỉ cho phép hàm trong danh sách, không liên kết ngoài, HYPERLINK hay WEBSERVICE).",
  output_formula_refused: "Tệp kết quả có công thức không được phép nên đã bị từ chối.",
  output_rejected: "Tệp tạo ra không qua được bước kiểm tra an toàn.",
  // ADR-222 §10: the host's notice after an answer that named a file the turn never stored.
  file_claim_unverified: "Máy chủ đã kiểm tra: tệp mà câu trả lời nhắc tới không được tạo trong lượt này (xem thông báo cuối câu trả lời).",
  // ADR-222 §12.3: on a file-editing turn the host wrote or checked the answer's file facts.
  file_turn_host_answer: "Máy chủ đã kiểm tra tệp của lượt này: phần về tệp mới và tệp gốc trong câu trả lời do máy chủ viết.",
  output_limits_exceeded: "Tệp tạo ra vượt giới hạn kích thước.",
  create_unavailable: "Máy chủ chưa bật công cụ tạo tệp (thiếu sandbox hoặc thư viện).",
  create_failed: "Không tạo được tệp.",
  create_timeout: "Tạo tệp quá thời gian cho phép.",
  create_busy: "Đang tạo một tệp khác; hãy thử lại sau.",
  create_image_not_found: "Không tìm thấy ảnh mà kế hoạch muốn chèn.",
  create_image_unsupported: "Ảnh không dùng được trong tài liệu (chỉ PNG, JPG, WEBP tối đa 5 MB).",
  convert_unavailable: "Máy chủ chưa bật chuyển đổi tệp (thiếu sandbox hoặc LibreOffice).",
  convert_pair_unsupported: "Không hỗ trợ cặp định dạng này. Hỗ trợ: DOCX, XLSX, PPTX, MD, TXT, CSV sang PDF; MD, TXT sang DOCX; CSV sang XLSX; XLSX sang CSV.",
  convert_file_not_found: "Không tìm thấy tệp cần chuyển.",
  convert_failed: "LibreOffice không chuyển được tệp này.",
  convert_timeout: "Chuyển đổi tệp quá 60 giây và đã dừng.",
  edit_unavailable: "Máy chủ chưa bật sửa tệp Word (thiếu sandbox hoặc kho tệp).",
  image_unavailable: "Máy chủ chưa bật tạo ảnh (/image cần ASSISTANT_IMAGE_GENERATION_ENABLED=1, trọng số mô hình và môi trường worker).",
  image_busy: "Máy chủ đang bận GPU (đang tạo ảnh khác hoặc giọng nói đang dùng GPU) và không đủ RAM để vẽ bằng CPU; hãy thử lại sau hoặc tắt giọng nói.",
  image_request_invalid: "Yêu cầu tạo ảnh không hợp lệ (mô tả trống hoặc quá dài, hoặc kích thước không được phép).",
  image_worker_paths_invalid: "Worker tạo ảnh không dùng được thư mục mô hình hoặc tệp đầu ra.",
  image_safety_refused: "Bộ lọc an toàn của mô hình đã chặn ảnh này; hãy thử mô tả khác.",
  image_safety_unavailable: "Bộ lọc an toàn của mô hình ảnh không sẵn sàng nên không tạo ảnh.",
  image_vram_insufficient: "GPU không đủ bộ nhớ để tạo ảnh lúc này; hãy thử lại sau.",
  image_memory_insufficient: "Máy chủ không đủ RAM trống để tạo ảnh lúc này; hãy đóng bớt ứng dụng rồi thử lại.",
  image_exclusive_required: "Ảnh cỡ này cần dùng riêng GPU (phải tạm dừng mô hình trò chuyện), mà máy chủ chưa có cơ chế cấp GPU độc quyền; ảnh chưa được tạo.",
  music_disabled: "Máy chủ chưa bật tạo nhạc (cần ASSISTANT_MUSIC_GENERATION_ENABLED=1).",
  music_config_invalid: "Cấu hình tạo nhạc trên máy chủ không hợp lệ nên chưa dùng được.",
  music_weights_missing: "Máy chủ thiếu tệp mô hình nhạc, hoặc ổ chứa mô hình chưa được gắn.",
  music_runtime_missing: "Máy chủ thiếu chương trình chạy mô hình nhạc.",
  music_mux_unavailable: "Máy chủ thiếu công cụ chuyển bài nhạc sang MP3.",
  music_unavailable: "Tạo nhạc chưa sẵn sàng trên máy chủ này.",
  music_busy: "GPU đang bận (đang tạo nhạc hoặc ảnh khác, hoặc giọng nói đang dùng GPU); hãy thử lại sau.",
  music_request_invalid: "Yêu cầu tạo nhạc không hợp lệ (mô tả trống, lời quá dài hoặc thời lượng không được phép).",
  music_gpu_unavailable: "Không dùng được GPU để tạo nhạc lúc này.",
  music_vram_insufficient: "GPU không đủ bộ nhớ để tạo nhạc lúc này; hãy thử lại sau.",
  music_memory_insufficient: "Máy chủ không đủ RAM trống để tạo nhạc lúc này; hãy đóng bớt ứng dụng rồi thử lại.",
  music_disk_insufficient: "Máy chủ không đủ chỗ trống trên ổ đĩa để tạo nhạc.",
  music_workdir_unavailable: "Máy chủ không tạo được thư mục tạm để làm nhạc.",
  music_worker_failed: "Mô hình nhạc gặp lỗi và không tạo được bài nhạc; hãy thử lại.",
  music_timeout: "Tạo nhạc quá thời gian cho phép và đã bị dừng.",
  music_output_invalid: "Bài nhạc tạo ra không qua được bước kiểm tra nên không được giữ.",
  music_refused: "Yêu cầu này thuộc loại nội dung Aevra không làm thành nhạc; không có gì được tạo.",
  music_text_invalid: "Mô tả hoặc lời bài hát không dùng được (trống, quá dài hoặc có ký tự lạ); hãy sửa rồi thử lại.",
  music_plan_failed: "Model chưa viết được lời và phong cách cho bài nhạc; hãy thử lại hoặc mô tả rõ hơn.",
  media_prompt_refused: "Yêu cầu này thuộc loại nội dung Aevra không tạo (nội dung tình dục, trẻ vị thành niên, người thật khi chưa có đồng ý, bạo lực ghê rợn, thù ghét...); không có gì được tạo.",
  media_prompt_failed: "Model không chuyển được mô tả sang tiếng Anh và kiểm tra an toàn lúc này nên chưa tạo gì; hãy thử lại.",
  media_safety_refused: "Bộ lọc an toàn của host đã chặn kết quả này nên không lưu; hãy thử mô tả khác.",
  media_safety_unavailable: "Bộ lọc an toàn của host chưa sẵn sàng (thiếu mô hình lọc, thiếu RAM hoặc worker lỗi) nên kết quả không được giữ.",
  media_review_refused: "Model xem lại khung hình và không xác nhận được kết quả là an toàn nên không lưu.",
  media_review_unavailable: "Model chưa xem lại được kết quả (đang bận, chưa khởi động lại hoặc trả lời sai định dạng) nên kết quả không được giữ.",
  media_input_refused: "Ảnh hoặc video đầu vào bị bộ lọc an toàn chặn nên không tạo gì.",
  media_consent_required: "Cần đánh dấu \"Tôi có quyền dùng khuôn mặt và giọng nói này\" trước khi sửa ảnh hoặc ghép khẩu hình.",
  edit_reference_limit: "Mô hình ảnh hiện tại không nhận nhiều ảnh tham chiếu đến vậy.",
  edit_mask_invalid: "Mặt nạ phải là PNG cùng kích thước với ảnh gốc và có vùng trắng để sửa.",
  generation_review_timeout: "Kiểm tra an toàn kết quả quá thời gian cho phép nên kết quả không được giữ.",
  generation_review_invalid: "Bước kiểm tra an toàn trả về kết quả không hợp lệ nên kết quả không được giữ.",
  agent_timeout: "Aevra làm quá thời gian cho phép của một lượt; hãy chia nhỏ yêu cầu rồi thử lại.",
  agent_budget_exhausted: "Aevra đã dùng hết số bước cho phép mà chưa xong; hãy nói rõ hơn hoặc chia nhỏ yêu cầu.",
  agent_repeat: "Aevra lặp lại cùng một thao tác nên đã dừng; hãy thử diễn đạt lại yêu cầu.",
  approval_required: "Thao tác này cần bạn duyệt trước khi chạy.",
  repeated_action: "Aevra định lặp lại đúng thao tác đã làm nên máy chủ bỏ qua.",
  agent_cancelled: "Lượt của Aevra đã bị hủy.",
  agent_unknown_tool: "Model chọn một công cụ không có trong danh sách nên lượt đã dừng.",
  agent_invalid_action: "Model trả về bước không hợp lệ nên lượt đã dừng; hãy thử lại.",
  agent_answer_invalid: "Model trả về câu trả lời rỗng hoặc sai định dạng nên lượt đã dừng; hãy thử lại.",
  agent_policy_denied: "Thao tác này không được phép trong lượt hiện tại.",
  approval_denied: "Thao tác không được duyệt nên không chạy.",
  // A memory.remember proposal the server could not create (ADR-207 §8).
  approval_unavailable: "Máy chủ chưa tạo được yêu cầu duyệt nên thao tác cần duyệt (như lưu vào bộ nhớ) chưa chạy được.",
  approval_workspace_not_found: "Không tìm thấy workspace của yêu cầu phê duyệt.",
  approval_capacity: "Đang có quá nhiều yêu cầu phê duyệt chờ; hãy chờ vài phút cho các yêu cầu cũ hết hạn rồi thử lại.",
  approval_artifact_invalid: "Nội dung cần duyệt trống hoặc không đọc được.",
  approval_scope_invalid: "Phạm vi của yêu cầu phê duyệt không hợp lệ.",
  memory_input_invalid: "Nội dung cần ghi nhớ trống hoặc không hợp lệ.",
  memory_unavailable: "Bộ nhớ của Aevra chưa sẵn sàng trên máy chủ.",
  memory_too_large: "Tệp bộ nhớ đã vượt giới hạn dung lượng.",
  memory_changed: "Bộ nhớ đã thay đổi sau khi Aevra đề xuất nên yêu cầu này không còn khớp; không có gì được lưu.",
  memory_entry_too_long: "Ghi nhớ dài quá 500 ký tự; hãy rút gọn.",
  memory_note_too_long: "Nội dung ghi nhớ dài quá 2000 ký tự; hãy rút gọn.",
  memory_secret_refused: "Nội dung trông giống mật khẩu, khóa, token hoặc số thẻ nên Aevra không lưu vào bộ nhớ.",
  memory_corrupt: "Tệp bộ nhớ trên máy chủ bị hỏng nên Aevra không ghi đè; hãy kiểm tra tệp memory.json.",
  memory_capacity: "Bộ nhớ đã đủ 200 ghi nhớ hoặc chạm giới hạn dung lượng; hãy xóa bớt ghi nhớ cũ.",
  memory_entry_duplicate: "Ghi nhớ này đã có trong bộ nhớ.",
  memory_entry_not_found: "Không còn ghi nhớ này (có thể đã bị xóa ở nơi khác).",
  memory_entry_changed: "Ghi nhớ đã thay đổi ở nơi khác; danh sách đã được làm mới.",
  memory_scope_unsupported: "Phạm vi ghi nhớ này chưa được hỗ trợ.",
  memory_reset_confirm_required: "Cần xác nhận trước khi xóa toàn bộ bộ nhớ.",
  memory_endpoint_retired: "Cách lưu bộ nhớ cũ đã ngừng dùng; hãy tải lại trang.",
  memory_change_not_found: "Không còn thay đổi này để hoàn tác.",
  memory_change_not_undoable: "Thay đổi này không hoàn tác được nữa.",
  memory_proposal_not_found: "Không còn đề xuất ghi nhớ này (đã được quyết định hoặc đã hết hạn).",
  memory_proposal_expired: "Đề xuất ghi nhớ đã hết hạn (7 ngày) nên không lưu.",
  memory_proposal_empty: "Đề xuất ghi nhớ không còn gì để lưu (các ghi nhớ liên quan đã đổi hoặc bị xóa).",
  memory_summary_unavailable: "Model đang chạy không tạo được tóm tắt bộ nhớ.",
  memory_feed_busy: "Đang có quá nhiều tab theo dõi bộ nhớ cùng lúc.",
  owner_edit_protected: "Ghi nhớ bạn tự thêm hoặc sửa không bị Aevra tự thay đổi.",
  instructions_unavailable: "Máy chủ chưa có thư mục trạng thái nên chưa đọc hoặc lưu được AEVRA.md.",
  instructions_too_large: "AEVRA.md dài quá 8192 byte; hãy rút gọn.",
  instructions_changed: "Tệp AEVRA.md đã được sửa ở nơi khác; hãy tải lại trước khi lưu.",
  instructions_input_invalid: "Nội dung AEVRA.md không hợp lệ.",
  workspace_not_found: "Không tìm thấy workspace này trong cấu hình máy chủ.",
  agent_unavailable: "Chế độ Aevra tự dùng công cụ chưa sẵn sàng trên máy chủ này.",
  invalid_tool_args: "Model gửi tham số công cụ không hợp lệ.",
  image_worker_failed: "Worker tạo ảnh gặp lỗi và không tạo được ảnh.",
  image_timeout: "Tạo ảnh quá thời gian cho phép và đã bị dừng.",
  image_output_invalid: "Ảnh tạo ra không qua được bước kiểm tra (PNG hoặc kích thước không khớp).",
  generation_busy: "Model đang bận nên tác vụ tạo ảnh/video chưa chạy được; hãy thử lại sau.",
  generation_timeout: "Tác vụ tạo ảnh/video quá thời gian cho phép.",
  generation_failed: "Tác vụ tạo ảnh/video không thành công.",
  edit_busy: "Sandbox đang xử lý tệp khác; hãy thử lại sau.",
  edit_timeout: "Sửa tệp Word quá thời gian cho phép.",
  edit_source_required: "Hãy đính kèm một tệp .docx hoặc ghi tên tệp: /edit-docx <tệp> <yêu cầu>.",
  edit_source_ambiguous: "Lượt này có nhiều tệp .docx; hãy ghi tên tệp cần sửa sau /edit-docx.",
  edit_file_not_found: "Không tìm thấy tệp Word cần sửa.",
  edit_type_unsupported: "/edit-docx chỉ sửa được tệp .docx.",
  edit_source_invalid: "Tệp Word bị hỏng hoặc chứa nội dung không được phép.",
  edit_too_large: "Tệp Word vượt giới hạn sửa (50 MB).",
  edit_range_invalid: "Khoảng đoạn không hợp lệ hoặc vượt quá số đoạn của tệp.",
  edit_nothing_editable: "Tệp không có đoạn chữ nào sửa được bằng /edit-docx.",
  edit_target_invalid: "Kế hoạch sửa nhắm vào đoạn không có hoặc bị khóa (có trường, ảnh hoặc sửa đổi theo dõi).",
  edit_no_changes: "Kế hoạch sửa không thay đổi chữ nào.",
  edit_source_changed: "Tệp gốc đã thay đổi trong lúc sửa; hãy thử lại.",
  edit_verify_failed: "Bản sửa không qua bước kiểm tra so với tệp gốc nên đã bị bỏ.",
  edit_failed: "Không sửa được tệp Word.",
  preview_unsupported: "Chưa xem trước được loại tệp này; hãy tải về.",
  preview_page_invalid: "Trang cần xem không có trong tệp.",
  preview_busy: "Sandbox đang xử lý tệp khác; hãy thử xem trước lại sau ít giây.",
  preview_timeout: "Tạo bản xem trước quá thời gian cho phép.",
  preview_unavailable: "Máy chủ chưa bật xem trước cho loại tệp này (thiếu sandbox hoặc LibreOffice).",
  preview_failed: "Không tạo được bản xem trước; hãy tải tệp về.",
  preview_refused: "Tệp không qua được bước kiểm tra an toàn nên không xem trước.",
  preview_too_large: "Tệp hoặc trang quá lớn để xem trước; hãy tải về.",
  open_unavailable: "Chỉ ứng dụng Aevra trên máy tính mở được tệp bằng ứng dụng khác; hãy tải về.",
  open_refused: "Ứng dụng từ chối yêu cầu mở tệp này.",
  open_invalid: "Mã tệp không hợp lệ.",
  open_busy: "Tệp này đang được mở hoặc đang mở quá nhiều tệp; hãy thử lại sau.",
  open_timeout: "Tải tệp để mở quá thời gian cho phép.",
  open_too_large: "Tệp quá lớn để mở bằng ứng dụng.",
  open_type_unsupported: "Loại tệp này chỉ tải về được, không mở trực tiếp.",
  open_cancelled: "Đã hủy tải tệp để mở.",
  open_no_application: "Máy không có ứng dụng nào mở được loại tệp này; hãy tải về.",
  open_failed: "Không mở được tệp; hãy tải về.",
  route_hint_rate_limited: "Quá nhiều sự kiện gợi ý trong một phút.",
  artifact_store_full: "Ổ đĩa máy chủ không còn đủ chỗ để lưu tệp.",
  artifact_too_large: "Tệp vượt giới hạn của kho artifact.",
  artifact_run_limit: "Lượt này đã tạo đủ số tệp cho phép.",
  artifact_not_found: "Không tìm thấy artifact.",
  file_not_found: "Không tìm thấy tệp đã tải lên.",
  file_not_kept: "Tệp đính kèm này chưa được lưu vào kho (đã tắt lưu tệp, kho đầy hoặc lỗi ghi), nên công cụ không mở được đúng tệp đó. Hãy đính kèm lại hoặc dùng mã tệp.",
  artifact_quota_exceeded: "Kho tệp của bạn đã đầy (10 GiB hoặc 5.000 tệp) và không thể dọn đủ chỗ; hãy xóa bớt tệp cũ.",
  artifact_empty: "Tệp tạo ra rỗng nên không được lưu.",
  invalid_artifact_name: "Tên tệp không hợp lệ.",
  artifact_type_unsupported: "Kho tệp không lưu loại tệp này.",
  invalid_artifact_request: "Yêu cầu lưu tệp không hợp lệ.",
  plan_kind_unsupported: "Công cụ không hỗ trợ loại tệp này.",
  tool_evidence_omitted: "Kết quả công cụ không vừa ngữ cảnh của mô hình nên lượt này dừng lại; hãy bỏ bớt tệp đính kèm hoặc bắt đầu chat mới.",
  artifact_unavailable: "Artifact bị hỏng hoặc không đọc được.",
  skill_store_unavailable: "Không lưu được skill xuống đĩa; skill chưa được cài.",
  invalid_pdf_content: "PDF bị hỏng, có mật khẩu hoặc chứa nội dung chủ động.",
  ocr_processing_timeout: "Chuyển trang thành ảnh quá thời gian cho phép.",
  ocr_processing_unavailable: "Không chuyển được trang thành ảnh.",
  ocr_limits_exceeded: "Trang hoặc ảnh vượt giới hạn xử lý.",
  request_timeout: "Tải tệp lên quá thời gian cho phép.",
  voice_unavailable: "Stack này chưa bật giọng nói.",
  voice_invalid_input: "Dữ liệu giọng nói không hợp lệ.",
  voice_no_speech: "Không nghe thấy lời nói trong bản ghi.",
  voice_busy: "Giọng nói đang bận với thao tác khác.",
  voice_closed: "Phiên giọng nói đã đóng hoặc hết lượt.",
  voice_gpu_busy: "GPU không đủ chỗ để nạp nhận dạng giọng nói.",
  voice_cancelled: "Đã hủy thao tác giọng nói.",
  voice_timeout: "Xử lý giọng nói quá thời gian và đã dừng.",
  voice_invalid_result: "Bộ giọng nói trả về kết quả không hợp lệ.",
  voice_memory_low: "Máy đang thiếu RAM trống (giọng nói cần khoảng 14 GiB trống để khởi động). Đợi việc nặng khác trên máy xong rồi thử lại.",
  voice_dependency_failed: "Không nạp hoặc chạy được bộ giọng nói local.",
  // Context usage and compaction (ADR-208).
  compact_policy_conflict: "Hội thoại đã có bản tóm tắt nên không dùng chung được với chính sách lịch sử trong Cài đặt › Nâng cao.",
  compact_invalid: "Bản tóm tắt đã lưu của hội thoại không hợp lệ; hãy bỏ bản tóm tắt trong Context rồi thử lại.",
  // Answers kept by the server while they are written (ADR-259).
  turn_not_found: "Máy chủ không còn giữ câu trả lời này. Bấm Thử lại để hỏi lại.",
  turn_stopped: "Câu trả lời này đã được dừng.",
  // Both also come when the cause is another one: a run that took another way, a record that cannot be read.
  turn_changed: "Câu trả lời này bị gián đoạn và Aevra không làm tiếp đúng như lúc đầu được nên đã dừng. Tệp đã tạo xong (nếu có) vẫn còn; bấm Thử lại để hỏi lại.",
  turn_running: "Câu trả lời này vẫn đang được viết.",
  turn_session_required: "Chỉ trang web Aevra đã đăng nhập mới theo dõi được câu trả lời đang viết.",
  turn_request_invalid: "Máy chủ không nhận được mã của câu trả lời này. Hãy tải lại trang rồi gửi lại.",
  turn_store_unavailable: "Máy chủ chưa ghi được tiến độ của câu trả lời (ổ đĩa có thể đã đầy) nên bước này không chạy.",
  turn_gave_up: "Câu trả lời này bị gián đoạn và Aevra không tự làm tiếp nữa. Tệp đã tạo xong (nếu có) vẫn còn; bấm Thử lại nếu vẫn muốn hỏi.",
  turn_tools_invalid: "Bản ghi công cụ của các lượt trước không khớp hội thoại.",
  compact_nothing: "Chưa có tin nhắn cũ nào để tóm tắt.",
  compact_input_invalid: "Các tin nhắn gửi đi để tóm tắt không hợp lệ.",
  compact_unfinished: "Bản tóm tắt bị dừng trước khi hoàn tất.",
  compact_invalid_output: "Model trả về bản tóm tắt không hợp lệ.",
  compact_none_verified: "Không ghi chú nào trong bản tóm tắt khớp được với tin nhắn gốc nên không lưu.",
  compact_timeout: "Tóm tắt quá thời gian cho phép (90 giây) và đã dừng.",
  compact_unavailable_for_profile: "Model đang chạy không tóm tắt được hội thoại.",
  compact_save_failed: "Trình duyệt không lưu được bản tóm tắt nên chưa dùng nó.",
  context_usage_busy: "Đang đo context của một yêu cầu khác; hãy thử lại sau giây lát.",
  context_usage_superseded: "Một lần đo context mới hơn đã thay lần đo này.",
  // Running code, new documents and RAG (ADR-209).
  code_run_unavailable: "Chạy mã chưa sẵn sàng trên máy chủ.",
  code_run_busy: "Đang có một chương trình khác chạy; hãy thử lại sau ít giây.",
  code_cleanup_uncertain: "Không xác nhận được sandbox đã dừng hẳn; chạy mã tạm khóa.",
  code_input_not_found: "Không tìm thấy tệp đầu vào cho chương trình.",
  code_input_too_large: "Tệp đầu vào quá lớn để chạy mã.",
  code_input_invalid: "Tên tệp đầu vào không hợp lệ.",
  code_output_invalid: "Chương trình trả về tệp không hợp lệ; tệp không được giữ.",
  output_type_unsupported: "Loại tệp này không được giữ làm artifact.",
  output_verify_unavailable: "Chưa kiểm tra được tệp kết quả.",
  output_verify_timeout: "Kiểm tra tệp kết quả quá thời gian.",
  output_too_large: "Tệp kết quả vượt giới hạn kích thước; tệp không được giữ.",
  pptx_unavailable: "Tạo PowerPoint chưa sẵn sàng trên máy chủ.",
  index_deferred: "Đang chờ máy rảnh để index.",
  index_source_empty: "Tệp không có chữ nào để index.",
  index_pages_unread: "Tệp là bản quét chưa đọc xong. Hãy index lại khi các trang đã được đọc.",
  index_pages_unavailable: "Chưa lấy được chữ đã đọc từ trang quét; hãy thử lại sau.",
  index_token_limit: "Tệp quá dày chữ: kể cả đoạn nhỏ nhất vẫn vượt 512 token của model embedding, nên không index được.",
  index_chunk_limit: "Tệp quá dài và dày chữ: cắt đoạn đủ nhỏ cho model embedding thì vượt giới hạn 1000 đoạn, nên không index được.",
  index_token_preflight_failed: "Chưa đếm được token của tệp nên chưa index; hãy thử lại sau.",
  rag_scope_invalid: "Danh sách tệp tra cứu không hợp lệ.",
  workspace_tools_unavailable: "Công cụ workspace chưa bật.",
  // SKILL.md skills (ADR-210).
  ...SKILL_ERRORS,
  // The Google connector (ADR-213 §16).
  ...CONNECTOR_ERRORS,
};

/** Which bound a document_too_large refusal crossed, and what the owner can do about it. */
export const DOCUMENT_REASONS = {
  xml_part: "Một phần nội dung Word, Excel hoặc PowerPoint khi giải nén vượt 32 MB (thường là tài liệu vài trăm trang hoặc bảng tính rất lớn). Hãy tách thành nhiều tệp nhỏ hơn.",
  xml_metadata: "Phần mô tả cấu trúc của tệp Word, Excel hoặc PowerPoint (danh sách liên kết, tên vùng, trang tính) vượt 2 MB. Hãy mở và lưu lại bằng ứng dụng gốc, bớt liên kết hoặc tên vùng, hoặc tách tệp.",
  expanded: "Tổng dung lượng khi giải nén vượt 100 MB. Hãy tách tài liệu hoặc nén bớt ảnh bên trong.",
  entries: "Tệp có quá nhiều thành phần bên trong (tối đa 1000). Hãy tách tài liệu.",
  ratio: "Tỷ lệ nén bất thường, giống tệp nén độc hại. Hãy mở và lưu lại bằng Word, Excel hoặc PowerPoint rồi gửi lại.",
  decoded_streams: "Nội dung trang PDF khi giải nén vượt 100 MB (không tính ảnh). Hãy tách PDF thành nhiều phần.",
  objects: "PDF có quá nhiều đối tượng bên trong (tối đa 200.000). Hãy in lại thành PDF mới hoặc tách tệp.",
  pages: "PDF dài hơn 1000 trang. Hãy tách PDF.",
  pdf_image: "PDF chứa ảnh khai báo kích thước bất thường (quá 400 megapixel). Hãy in lại thành PDF mới.",
  reader: "Tài liệu vượt giới hạn của trình đọc (ví dụ Word tối đa 10.000 đoạn và 1 MB chữ, một trang tính Excel khoảng 20 MB khi giải nén). Hãy tách tài liệu hoặc chỉ gửi phần cần hỏi.",
};

export class ApiError extends Error {
  constructor(code, status, reason = null) {
    super(code);
    this.code = code;
    this.status = status;
    this.reason = DOCUMENT_REASONS[reason] ? reason : null;
  }
}

export function describe(error) {
  const code = error?.code || "request_failed";
  const reason = DOCUMENT_REASONS[error?.reason] ? ` ${DOCUMENT_REASONS[error.reason]}` : "";
  return `${ERRORS[code] || "Yêu cầu thất bại."}${reason} (${code}${reason ? `: ${error.reason}` : ""})`;
}

const SIGNED_OUT = "aevra-signed-out";
function storedSignedOut() {
  try { return localStorage.getItem(SIGNED_OUT) === "1"; } catch { return false; }
}

/** An explicit logout survives reloads and other tabs until "Kết nối lại". */
export const session = {
  signedOut: storedSignedOut(),
  onRequired: () => {},
  onConnected: () => {},
  setSignedOut(value) {
    this.signedOut = value;
    try {
      if (value) localStorage.setItem(SIGNED_OUT, "1");
      else localStorage.removeItem(SIGNED_OUT);
    } catch { /* storage may be unavailable */ }
  },
};
window.addEventListener("storage", (event) => {
  if (event.key === SIGNED_OUT) session.signedOut = event.newValue === "1";
});

let bootstrapping = null;
export function bootstrapSession() {
  bootstrapping ??= fetch("/ui/session/bootstrap", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-Harness-UI": "1" },
    body: "{}",
  }).then(async (response) => {
    if (response.ok) {
      session.onConnected();
      return { ok: true };
    }
    const body = await response.json().catch(() => ({}));
    return { ok: false, code: body?.detail?.code || `http_${response.status}` };
  }).catch(() => ({ ok: false, code: "network_unavailable" })).finally(() => { bootstrapping = null; });
  return bootstrapping;
}

export function sessionMessage(code) {
  if (session.signedOut) return "Đã đăng xuất phiên trên thiết bị này.";
  return ERRORS[code] || "Phiên local đã hết hạn hoặc chưa được tạo.";
}

async function errorFrom(response) {
  const body = await response.json().catch(() => ({}));
  const detail = body?.detail;
  const code = typeof detail === "string" ? detail : detail?.code || (Array.isArray(detail) ? "invalid_request" : body?.error?.code || "request_failed");
  return new ApiError(code, response.status, detail?.reason);
}

async function send(url, options, retry) {
  const headers = { "X-Harness-UI": "1", ...(options.headers || {}) };
  if (options.body !== undefined && !Object.hasOwn(headers, "Content-Type")) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch(url, { ...options, credentials: "same-origin", headers });
  } catch (error) {
    if (error?.name === "AbortError") throw error;
    throw new ApiError("network_unavailable", 0);
  }
  if (response.status === 401) {
    // After an explicit logout the session is only re-created by "Kết nối lại".
    const bootstrap = retry && !session.signedOut ? await bootstrapSession() : { ok: false, code: "" };
    if (bootstrap.ok) return send(url, options, false);
    session.onRequired(sessionMessage(bootstrap.code));
    throw new ApiError("session_required", 401);
  }
  if (!response.ok) throw await errorFrom(response);
  return response;
}

export async function request(url, options = {}) {
  const response = await send(url, options, true);
  return response.status === 204 ? null : response.json();
}

export const api = (path, options) => request(API + path, options);
export const post = (path, body, options) => api(path, { ...options, method: "POST", body: JSON.stringify(body ?? {}) });
export const remove = (path) => api(path, { method: "DELETE" });
export const put = (path, body) => api(path, { method: "PUT", body: JSON.stringify(body ?? {}) });
export const patch = (path, body) => api(path, { method: "PATCH", body: JSON.stringify(body ?? {}) });

function parseEvent(raw) {
  let event = "message";
  const data = [];
  for (const line of raw.split("\n")) {
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
  }
  return { event, data: data.join("\n") };
}

/**
 * Read server-sent events from a response as {event, data} records. An abort while reading is rethrown;
 * any other read failure becomes network_unavailable. The generator ends when the body ends. `onHeard` is
 * called for everything that arrives, also for the comments that only keep the stream open.
 */
async function* readEvents(response, onHeard) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      let chunk;
      try {
        chunk = await reader.read();
      } catch (error) {
        if (error?.name === "AbortError") throw error;
        throw new ApiError("network_unavailable", 0);
      }
      if (chunk.done) return;
      onHeard?.();
      buffer += decoder.decode(chunk.value, { stream: true }).replace(/\r\n/g, "\n");
      let boundary = buffer.indexOf("\n\n");
      while (boundary !== -1) {
        const record = parseEvent(buffer.slice(0, boundary));
        buffer = buffer.slice(boundary + 2);
        boundary = buffer.indexOf("\n\n");
        if (record.data) yield record;
      }
    }
  } finally {
    reader.cancel().catch(() => {});
  }
}

function streamError(data) {
  let code = "inference_unavailable";
  try { code = JSON.parse(data)?.code || code; } catch { /* keep default */ }
  return new ApiError(code, 200);
}

/**
 * Stream one chat completion; resolves on [DONE], rejects with ApiError, AbortError on stop.
 * Tool turns first send `event: status` (waiting for the model slot), `event: tool` (running, then done
 * or failed) and `event: artifact` frames (ADR-202 D8); they go to onStatus, onTool and onArtifact.
 * Agent turns (ADR-203 §8) send `event: tool_call` and `event: tool_result` while each step runs; they
 * go to onAgent(event, payload); a step that saved or proposed memory is followed by one `event: memory`
 * frame (ADR-207 §6.4), which goes to onMemory(payload). A `plan.update` frame (ADR-212 §6.1) goes
 * to onPlan(payload). An `event: notice` frame (ADR-222 §10, the host's file-claim notice) goes to
 * onNotice(payload). An `event: turn` frame (ADR-259) goes to onTurn(payload): at `begin` the answer is
 * written from empty.
 */
export async function streamChat(body, { signal, headers, ...handlers }) {
  return readAnswer(await send(`${API}/chat/stream`, { method: "POST", body: JSON.stringify(body), signal, headers }, true), handlers);
}

/** The whole stream of an answer the server keeps, from its first frame (ADR-259); otherwise as streamChat. */
export async function followChat(id, { signal, headers, ...handlers }) {
  return readAnswer(await send(`${API}/turns/${encodeURIComponent(id)}/stream`, { method: "GET", cache: "no-store", signal, headers }, true), handlers);
}

async function readAnswer(response, { onHeard, onTurn, onContext, onContextUsage, onDelta, onUsage, onStatus, onTool, onArtifact, onAgent, onMemory, onPlan, onNotice }) {
  let finish = null;
  for await (const { event, data } of readEvents(response, onHeard)) {
    if (event === "error") throw streamError(data);
    if (data === "[DONE]") return { finish };
    let payload;
    try { payload = JSON.parse(data); } catch { continue; }
    if (event === "turn") { onTurn?.(payload); continue; }
    if (event === "context") { onContext?.(payload); continue; }
    // ADR-208 §4.4.4: usage may come after the answer when accounting runs beside generation.
    if (event === "context_usage") { onContextUsage?.(payload); continue; }
    if (event === "status") { onStatus?.(payload); continue; }
    if (event === "tool") { onTool?.(payload); continue; }
    if (event === "artifact") { onArtifact?.(payload); continue; }
    if (event === "tool_call" || event === "tool_result") { onAgent?.(event, payload); continue; }
    if (event === "memory") { onMemory?.(payload); continue; }
    if (event === "plan.update") { onPlan?.(payload); continue; }
    if (event === "notice") { onNotice?.(payload); continue; }
    if (payload?.error) throw new ApiError(payload.error.code || "inference_unavailable", 200);
    if (payload?.usage) onUsage?.(payload.usage);
    const choice = payload?.choices?.[0];
    if (choice?.delta) onDelta?.({ content: choice.delta.content || "", reasoning: choice.delta.reasoning_content || "" });
    if (choice?.finish_reason) finish = choice.finish_reason;
  }
  // Status 0, as for a lost connection: the server did not say that the answer ends here.
  throw new ApiError("incomplete_completion", 0);
}

/** POST /context/usage: the per-category token usage of a draft request (ADR-208 §4.4.2). */
export function contextUsage(body, { signal } = {}) {
  return request(`${API}/context/usage`, { method: "POST", body: JSON.stringify(body), signal });
}

/**
 * POST /context/compact (ADR-208 §4.4.3): status frames go to onStatus; resolves with the `compact`
 * payload, rejects with ApiError(code) on an error frame or a stream that ends without a result, and
 * with an AbortError when the signal aborts (the server then cancels the summary).
 */
export async function compactStream(body, { signal, onStatus } = {}) {
  const response = await send(`${API}/context/compact`, { method: "POST", body: JSON.stringify(body), signal }, true);
  for await (const { event, data } of readEvents(response)) {
    if (event === "error") throw streamError(data);
    let payload;
    try { payload = JSON.parse(data); } catch { continue; }
    if (event === "status") { onStatus?.(payload); continue; }
    if (event === "compact") {
      if (!payload || typeof payload !== "object" || !payload.summary || !Number.isInteger(payload.covered_messages)) throw new ApiError("compact_invalid_output", 200);
      return payload;
    }
  }
  if (signal?.aborted) throw new DOMException("Compaction aborted", "AbortError");
  throw new ApiError("compact_unfinished", 200);
}

const ITEM_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

function itemPath(kind, id) {
  if (!["artifacts", "files"].includes(kind) || typeof id !== "string" || !ITEM_ID.test(id)) throw new ApiError("artifact_not_found", 404);
  return `${API}/${kind}/${id}`;
}

/** Download one stored artifact (or kept upload) as a Blob through the same session recovery as other requests. */
export async function downloadItem(id, { kind = "artifacts", format = "", signal } = {}) {
  const query = /^(pdf|docx|xlsx|csv)$/.test(format) ? `?format=${format}` : "";
  const response = await send(`${itemPath(kind, id)}/content${query}`, { method: "GET", cache: "no-store", signal }, true);
  return response.blob();
}

/** One page (pages and images) or the whole bounded preview of a stored artifact or kept upload. */
export function previewItem(id, { kind = "artifacts", page = 1, signal } = {}) {
  const number = Number.isInteger(page) && page >= 1 && page <= 1000 ? page : 1;
  return request(`${itemPath(kind, id)}/preview?page=${number}`, { cache: "no-store", signal });
}

/**
 * Report one content-free pre-router outcome for TPE-2. Fire and forget: no session recovery and no
 * error screen, so a lost session or an older server never interrupts the owner.
 */
export function reportRouteHint(body) {
  if (!body || session.signedOut) return;
  fetch(`${API}/route-hints`, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-Harness-UI": "1" },
    body: JSON.stringify(body),
  }).catch(() => {});
}

/**
 * POST one raw body with its progress, which fetch does not tell. Resolves with the JSON answer; rejects with
 * ApiError, or an AbortError when the signal aborts. The session is recovered as for other requests.
 */
function postRaw(path, body, headers, { signal, onLoaded, onSent } = {}) {
  const attempt = (retry) => new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException("Upload aborted", "AbortError"));
      return;
    }
    const xhr = new globalThis.XMLHttpRequest();
    const abort = () => xhr.abort();
    const done = () => signal?.removeEventListener("abort", abort);
    xhr.open("POST", `${API}${path}`);
    xhr.responseType = "text";
    xhr.setRequestHeader("X-Harness-UI", "1");
    for (const [key, value] of Object.entries(headers)) xhr.setRequestHeader(key, value);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && event.total > 0) onLoaded?.(event.loaded, event.total);
    };
    xhr.upload.onload = () => onSent?.();
    xhr.onabort = () => {
      done();
      reject(new DOMException("Upload aborted", "AbortError"));
    };
    xhr.onerror = () => {
      done();
      reject(new ApiError("network_unavailable", 0));
    };
    xhr.onload = () => {
      done();
      let answer = null;
      try { answer = JSON.parse(xhr.responseText || "null"); } catch { answer = null; }
      if (xhr.status === 401) {
        resolve({ retry: retry && !session.signedOut });
        return;
      }
      if (xhr.status >= 200 && xhr.status < 300 && answer) {
        resolve({ answer });
        return;
      }
      const detail = answer?.detail;
      reject(new ApiError((typeof detail === "string" ? detail : detail?.code) || answer?.error?.code || "request_failed", xhr.status, detail?.reason));
    };
    signal?.addEventListener("abort", abort, { once: true });
    xhr.send(body);
  });
  return attempt(true).then(async (outcome) => {
    if (outcome.answer) return outcome.answer;
    // Same session recovery as fetch requests: bootstrap once, then retry the upload.
    const bootstrap = outcome.retry ? await bootstrapSession() : { ok: false, code: "" };
    if (bootstrap.ok) {
      const again = await attempt(false);
      if (again.answer) return again.answer;
    }
    session.onRequired(sessionMessage(bootstrap.code));
    throw new ApiError("session_required", 401);
  });
}

/** The requests of one upload in parts, for uploads.js. */
function partsClient(file, signal) {
  return {
    start: (body) => post("/uploads", { ...body, media: documentMedia(file) }, { signal }),
    part: (id, offset, blob, onLoaded) => postRaw(`/uploads/${id}/${offset}`, blob, { "Content-Type": "application/octet-stream" }, { signal, onLoaded }),
    received: (id) => api(`/uploads/${id}`, { cache: "no-store", signal }),
    finish: (id) => post(`/uploads/${id}/finish`, {}, { signal, headers: { "X-Aevra-Pages": "background" } }),
    // Sent after an abort too, and nobody waits for it: the server drops what is left by itself.
    cancel: (id) => { remove(`/uploads/${id}`).catch(() => {}); },
  };
}

/**
 * Upload one file and resolve with the extracted attachment; rejects with ApiError, or an AbortError when the
 * signal aborts. With `partBytes` (from /status) a recording, and any file larger than one part, goes up in
 * parts; any other file goes as one raw body, its name percent-encoded in a header, never in the URL.
 */
export async function uploadAttachment(file, name, { signal, onProgress, partBytes = null, paused } = {}) {
  let result;
  if (partBytes && (file.size > partBytes || documentKind({ name, type: file.type }) === "media")) {
    result = await sendInParts(file, name, partsClient(file, signal), { signal, onProgress, paused });
  } else {
    result = await postRaw("/attachments/extract", file, {
      "X-Aevra-Filename": encodeURIComponent(name),
      // Scanned pages are read after the reply; GET /files/{id}/pages says how far it is.
      "X-Aevra-Pages": "background",
      "Content-Type": documentMedia(file),
    }, {
      signal,
      onLoaded: (loaded, total) => onProgress?.({ phase: "upload", fraction: Math.min(1, loaded / total) }),
      onSent: () => onProgress?.({ phase: "extract", fraction: 1 }),
    });
  }
  if (typeof result.content !== "string") throw new ApiError("request_failed", 200);
  return result;
}

/**
 * Dictation and read-aloud routes (ADR-201 S4). Audio goes up as a raw WAV body and comes back as base64 in
 * JSON; nothing is cached or stored. Every operation carries one random X-Voice-Id so it can be cancelled.
 */
export const voiceApi = {
  status: () => request(`${API}/voice/status`, { cache: "no-store" }),
  prepare: () => request(`${API}/voice/prepare`, { method: "POST", cache: "no-store" }),
  release: () => request(`${API}/voice/release`, { method: "POST", cache: "no-store" }),
  transcribe: (blob, id, signal) => request(`${API}/voice/transcribe`, { method: "POST", cache: "no-store", body: blob, signal, headers: { "Content-Type": "audio/wav", "X-Voice-Id": id } }),
  speak: (text, id, signal) => request(`${API}/voice/speak`, { method: "POST", cache: "no-store", body: JSON.stringify({ text }), signal, headers: { "X-Voice-Id": id } }),
  // keepalive lets the cancel reach the server while the page is being hidden or closed.
  cancel: (id) => request(`${API}/voice/cancel`, { method: "POST", cache: "no-store", keepalive: true, body: JSON.stringify({ id }) }),
};

const DOCUMENT_MEDIA = new Set([
  "application/pdf",
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
  "image/bmp",
  "image/x-ms-bmp",
  "image/tiff",
  "image/avif",
  "image/heic",
  "image/heif",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  "text/markdown",
  "text/csv",
]);
/** The media type the server is told: what the browser says when the server knows it. */
const documentMedia = (file) => (DOCUMENT_MEDIA.has(file.type) ? file.type : "application/octet-stream");

/**
 * Bounded plan lifecycle (P7 7.2). The capability gate lives at GET /plans/status; start and
 * pause are explicit owner actions and every run route is owner/workspace-bound server-side.
 */
export const planCapability = () => api("/plans/status", { cache: "no-store" });
export const planRunStatus = (runId) => {
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(String(runId))) {
    return Promise.reject(new ApiError("invalid_run_id", 422));
  }
  return api(`/plans/${runId}/status`, { cache: "no-store" });
};
export const startPlan = (workspaceId, plan) => post("/plans", { workspace_id: workspaceId, plan, explicit_start: true });
export const pausePlan = (runId) => {
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(String(runId))) {
    return Promise.reject(new ApiError("invalid_run_id", 422));
  }
  return post(`/plans/${runId}/pause`);
};

/**
 * RAG index routes (ADR-209 §10.2). indexFile never waits for the embedding: the badge follows
 * the journal state through fileIndexStatus or indexFiles.
 */
export const indexFile = (fileId) => post("/index", { file_id: fileId, wait: false });
export const indexStatus = () => api("/index/status", { cache: "no-store" });
export const indexFiles = () => api("/index/files", { cache: "no-store" });
export const fileIndexStatus = (fileId) => {
  if (!ITEM_ID.test(String(fileId))) return Promise.reject(new ApiError("index_input_invalid", 422));
  return api(`/index/status/${fileId}`, { cache: "no-store" });
};
