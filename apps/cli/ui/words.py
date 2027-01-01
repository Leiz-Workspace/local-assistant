"""Vietnamese words of the terminal interface: failure codes, waiting states and numbers."""

from apps.cli.chat import CHAT_FAILURES
from src.application.services import capabilities

# The codes a chat turn, a tool or a local command most often ends with, as the web page says them.
REASONS = {
    "inference_unavailable": "Model chưa phản hồi. Xem model có đang chạy không bằng lệnh aevra stack status.",
    "incomplete_completion": "Câu trả lời bị dừng trước khi hoàn tất.",
    "stream_limit": "Câu trả lời vượt giới hạn kích thước stream.",
    "special_literals_stale": "Model đang chạy không khớp cấu hình đã duyệt nên Aevra từ chối inference.",
    "invalid_request": "Dữ liệu gửi lên không hợp lệ.",
    "invalid_context_request": "Chính sách lịch sử không áp dụng được cho hội thoại này.",
    "empty_answer": "Model trả về câu trả lời rỗng.",
    "context_overflow": "Tin nhắn hoặc hội thoại vượt giới hạn context của model. Hãy rút ngắn hoặc bắt đầu chat mới.",
    "complete_history_pairs_required": "Lịch sử gửi lên không đủ cặp hỏi/đáp. Hãy bắt đầu chat mới.",
    "skill_operation_denied": "Thao tác skill bị từ chối (hash, quyền hoặc review không hợp lệ).",
    "history_unavailable": "Lịch sử run tạm thời không khả dụng.",
    "harness_unavailable": "Harness chưa sẵn sàng.",
    "auth_unavailable": "Máy chủ không đọc được file principals (kiểm tra AEVRA_PRINCIPALS_FILE, quyền 0600 và uid của container).",
    "core_paused": "Model đang tạm dừng để nhường GPU cho một tác vụ tạo ảnh/video. Hãy thử lại sau khi tác vụ xong.",
    "attachment_too_large": "Phần chữ của tệp đính kèm vượt giới hạn một lượt (64 KB mỗi tệp, 192 KB tổng).",
    "message_too_large": "Tin nhắn quá lớn cho một lượt.",
    "attachment_upload_too_large": "Tệp vượt giới hạn tải lên (thường là 50 MB; ghi âm và video 1 GB).",
    "media_unavailable": "Máy chủ chưa bật phần nghe tệp ghi âm.",
    "file_password_needed": "Tệp có mật khẩu nên Aevra không mở được. Hãy bỏ mật khẩu rồi gửi lại.",
    "file_damaged": "Tệp bị hỏng hoặc không đúng định dạng nên Aevra không mở được. Hãy mở tệp trên máy, lưu lại rồi gửi lại.",
    "storage_full": "Máy chủ hết chỗ lưu chữ của tệp. Hãy xóa bớt tệp đã gửi rồi gửi lại; nếu vẫn báo như vậy, hãy báo người quản lý máy chủ.",
    "attachment_type_unsupported": "Aevra chưa đọc được loại tệp này. Đọc được PDF, ảnh, tệp Word, Excel, PowerPoint (cả bản cũ và OpenDocument), EPUB, email EML, ZIP, tệp văn bản/code, tệp ghi âm và video.",
    "attachment_empty": "Tệp rỗng.",
    "attachment_pictures_only": "Tệp chỉ có hình, không có chữ, và lúc này Aevra không đọc được các hình đó. Hãy xuất tệp sang PDF hoặc gửi riêng từng hình.",
    "attachment_text_limit": "Một trang của tệp có quá nhiều chữ để đính kèm (tối đa 64 KB chữ mỗi tệp). Hãy chép phần cần hỏi thành văn bản ngắn hơn.",
    "attachments_unavailable": "Máy chủ chưa bật trích tệp (thiếu sandbox hoặc đã tắt).",
    "vision_unavailable": "Model đang chạy không đọc được ảnh hoặc trang quét (profile chưa bật vision hoặc model không phản hồi).",
    "file_type_mismatch": "Đuôi tệp không khớp với nội dung tệp.",
    "invalid_file_content": "Nội dung tệp không hợp lệ hoặc không đúng định dạng.",
    "office_macro": "Tệp có macro nên Aevra không mở. Hãy lưu lại thành bản không có macro (.docx, .xlsx, .pptx) rồi gửi lại.",
    "document_too_large": "Tài liệu vượt một giới hạn kiểm tra an toàn.",
    "image_too_large": "Ảnh quá lớn để giải mã an toàn (tối đa 50 megapixel; ảnh trên 20 megapixel hoặc nặng hơn 25 MB được tự thu nhỏ). Hãy thu nhỏ hoặc cắt ảnh rồi gửi lại.",
    "extraction_timeout": "Trích chữ từ tệp quá thời gian cho phép.",
    "extraction_unavailable": "Không trích được chữ từ tệp.",
    "artifact_store_unavailable": "Kho artifact chưa bật trên máy chủ này.",
    "tool_timeout": "Công cụ chạy quá thời gian cho phép và đã bị dừng.",
    "tool_busy": "Công cụ đang bận hoặc vượt giới hạn lượt gọi. Hãy thử lại sau ít phút.",
    "tool_unavailable": "Công cụ này chưa bật trên máy chủ.",
    "tool_failed": "Công cụ không chạy xong; xem thẻ công cụ để biết lý do.",
    "tool_arguments_invalid": "Lệnh công cụ thiếu hoặc sai đối số.",
    "tool_evidence_full": "Lượt này có quá nhiều tệp đính kèm nên không còn chỗ cho kết quả công cụ.",
    "chat_tools_unavailable": "Máy chủ chưa bật công cụ trong chat.",
    "tool_internal_error": "Công cụ gặp lỗi nội bộ.",
    "tool_cancelled": "Đã dừng trước khi công cụ chạy xong.",
    "search_unavailable": "Máy chủ chưa bật tìm kiếm web (SearXNG).",
    "fetch_disabled": "Aevra đang không được ra mạng nên không mở được trang web. Chủ máy bật lại ở Cài đặt › Internet và tệp › Cho Aevra ra mạng.",
    "internet_off": "Aevra đang không được ra mạng nên không tìm được trên web. Chủ máy bật lại ở Cài đặt › Internet và tệp › Cho Aevra ra mạng.",
    "calc_invalid": "Biểu thức không hợp lệ.",
    "calc_unsupported": "Biểu thức dùng phép toán hoặc tên không được phép.",
    "calc_too_complex": "Biểu thức quá dài hoặc quá phức tạp.",
    "calc_overflow": "Kết quả quá lớn.",
    "calc_division_by_zero": "Chia cho 0.",
    "calc_math_error": "Phép toán không xác định (ví dụ căn của số âm).",
    "calc_ambiguous_number": "Số viết chưa rõ nghĩa: dấu chấm hoặc phẩy có thể là phân cách hàng nghìn hay phần thập phân, còn 8:30 có thể là giờ. Hãy viết 50000 (năm mươi nghìn), 50.5 (số thập phân) hoặc dùng / để chia.",
    "time_zone_unknown": "Không biết múi giờ này; dùng tên IANA như Asia/Tokyo, tên thành phố như Tokyo hoặc độ lệch như UTC+7.",
    "time_zone_ambiguous": "Tên này ứng với nhiều múi giờ đang lệch khác nhau; hãy dùng tên IANA như America/New_York.",
    "read_unavailable": "Máy chủ chưa bật /read (thiếu kho tệp hoặc sandbox).",
    "read_busy": "Sandbox đang xử lý tệp khác; hãy thử lại sau.",
    "read_file_not_found": "Không tìm thấy tệp; gõ /read để xem danh sách tệp đã lưu.",
    "read_type_unsupported": "/read chỉ đọc PDF, DOCX, XLSX, PPTX và tệp văn bản/code (TXT, MD, CSV, JSON, LOG…).",
    "read_range_invalid": "Khoảng trang không hợp lệ hoặc vượt quá số trang của tệp.",
    "read_empty": "Phần được chọn không có chữ.",
    "read_failed": "Không đọc được tệp.",
    "kb_unavailable": "Máy chủ chưa bật /kb (chỉ mục tài liệu RAG chưa sẵn sàng).",
    "kb_busy": "Chỉ mục tài liệu đang xử lý truy vấn khác; hãy thử /kb lại sau.",
    "kb_query_invalid": "Câu hỏi cho /kb trống hoặc quá dài.",
    "kb_failed": "Không tra được tài liệu đã index; hãy thử lại sau.",
    "web_search_query_invalid": "Câu tìm kiếm không hợp lệ.",
    "web_search_rate_limited": "Đã vượt hạn mức tìm kiếm; hãy thử lại sau.",
    "web_search_busy": "Tìm kiếm đang bận; hãy thử lại sau.",
    "web_search_unavailable": "Tìm kiếm web chưa sẵn sàng.",
    "web_search_timeout": "Tìm kiếm quá thời gian cho phép.",
    "web_fetch_url_invalid": "URL không hợp lệ.",
    "web_fetch_address_denied": "Địa chỉ bị chặn (mạng nội bộ, loopback, IP trực tiếp hoặc có thông tin đăng nhập).",
    "web_fetch_transport_failed": "Không kết nối được tới trang.",
    "web_fetch_http_status": "Trang trả về mã lỗi HTTP.",
    "web_fetch_body_limit": "Trang quá lớn để đọc.",
    "web_fetch_text_empty": "Trang không có nội dung chữ để đọc.",
    "web_fetch_media_unsupported": "Chỉ đọc được trang web, tệp văn bản hoặc PDF.",
    "web_fetch_timeout": "Tải trang quá thời gian cho phép.",
    "web_fetch_busy": "Đang tải trang khác; hãy thử lại sau.",
    "plan_invalid": "Mô hình viết kế hoạch tệp không hợp lệ; hãy thử diễn đạt yêu cầu khác.",
    "plan_truncated": "Kế hoạch tệp quá dài nên bị cắt; hãy chia yêu cầu nhỏ hơn.",
    "plan_too_large": "Kế hoạch tệp vượt giới hạn kích thước.",
    "plan_context_overflow": "Cuộc trò chuyện quá dài để viết kế hoạch tệp; hãy bắt đầu chat mới.",
    "plan_unavailable": "Không gọi được mô hình để viết kế hoạch tệp.",
    "plan_timeout": "Mô hình viết kế hoạch tệp quá thời gian cho phép.",
    "formula_refused": "Kế hoạch có công thức không được phép (chỉ cho phép hàm trong danh sách, không liên kết ngoài, HYPERLINK hay WEBSERVICE).",
    "output_rejected": "Tệp tạo ra không qua được bước kiểm tra an toàn.",
    "create_unavailable": "Máy chủ chưa bật công cụ tạo tệp (thiếu sandbox hoặc thư viện).",
    "create_failed": "Không tạo được tệp.",
    "create_timeout": "Tạo tệp quá thời gian cho phép.",
    "create_busy": "Đang tạo một tệp khác; hãy thử lại sau.",
    "convert_unavailable": "Máy chủ chưa bật chuyển đổi tệp (thiếu sandbox hoặc LibreOffice).",
    "convert_pair_unsupported": "Không hỗ trợ cặp định dạng này. Hỗ trợ: DOCX, XLSX, PPTX, MD, TXT, CSV sang PDF; MD, TXT sang DOCX; CSV sang XLSX; XLSX sang CSV.",
    "convert_file_not_found": "Không tìm thấy tệp cần chuyển.",
    "convert_failed": "LibreOffice không chuyển được tệp này.",
    "convert_timeout": "Chuyển đổi tệp quá 60 giây và đã dừng.",
    "image_unavailable": "Máy chủ chưa bật tạo ảnh (/image cần ASSISTANT_IMAGE_GENERATION_ENABLED=1, trọng số mô hình và môi trường worker).",
    "image_busy": "Máy chủ đang bận GPU (đang tạo ảnh khác hoặc giọng nói đang dùng GPU) và không đủ RAM để vẽ bằng CPU; hãy thử lại sau hoặc tắt giọng nói.",
    "image_safety_refused": "Bộ lọc an toàn của mô hình đã chặn ảnh này; hãy thử mô tả khác.",
    "image_timeout": "Tạo ảnh quá thời gian cho phép và đã bị dừng.",
    "music_disabled": "Máy chủ chưa bật tạo nhạc (cần ASSISTANT_MUSIC_GENERATION_ENABLED=1).",
    "music_unavailable": "Tạo nhạc chưa sẵn sàng trên máy chủ này.",
    "music_busy": "GPU đang bận (đang tạo nhạc hoặc ảnh khác, hoặc giọng nói đang dùng GPU); hãy thử lại sau.",
    "music_timeout": "Tạo nhạc quá thời gian cho phép và đã bị dừng.",
    "music_refused": "Yêu cầu này thuộc loại nội dung Aevra không làm thành nhạc; không có gì được tạo.",
    "agent_timeout": "Aevra làm quá thời gian cho phép của một lượt; hãy chia nhỏ yêu cầu rồi thử lại.",
    "agent_budget_exhausted": "Aevra đã dùng hết số bước cho phép mà chưa xong; hãy nói rõ hơn hoặc chia nhỏ yêu cầu.",
    "agent_repeat": "Aevra lặp lại cùng một thao tác nên đã dừng; hãy thử diễn đạt lại yêu cầu.",
    "repeated_action": "Aevra định lặp lại đúng thao tác đã làm nên máy chủ bỏ qua.",
    "agent_cancelled": "Lượt của Aevra đã bị hủy.",
    "agent_unknown_tool": "Model chọn một công cụ không có trong danh sách nên lượt đã dừng.",
    "agent_invalid_action": "Model trả về bước không hợp lệ nên lượt đã dừng; hãy thử lại.",
    "agent_answer_invalid": "Model trả về câu trả lời rỗng hoặc sai định dạng nên lượt đã dừng; hãy thử lại.",
    "agent_policy_denied": "Thao tác này không được phép trong lượt hiện tại.",
    "agent_unavailable": "Chế độ Aevra tự dùng công cụ chưa sẵn sàng trên máy chủ này.",
    "approval_denied": "Thao tác không được duyệt nên không chạy.",
    "approval_unavailable": "Máy chủ chưa tạo được yêu cầu duyệt nên thao tác cần duyệt (như lưu vào bộ nhớ) chưa chạy được.",
    "memory_unavailable": "Bộ nhớ của Aevra chưa sẵn sàng trên máy chủ.",
    "memory_secret_refused": "Nội dung trông giống mật khẩu, khóa, token hoặc số thẻ nên Aevra không lưu vào bộ nhớ.",
    "memory_entry_too_long": "Ghi nhớ dài quá 500 ký tự; hãy rút gọn.",
    "invalid_tool_args": "Model gửi tham số công cụ không hợp lệ.",
    "edit_unavailable": "Máy chủ chưa bật sửa tệp Word (thiếu sandbox hoặc kho tệp).",
    "edit_busy": "Sandbox đang xử lý tệp khác; hãy thử lại sau.",
    "edit_timeout": "Sửa tệp Word quá thời gian cho phép.",
    "edit_source_required": "Hãy đính kèm một tệp .docx hoặc ghi tên tệp: /edit-docx <tệp> <yêu cầu>.",
    "edit_source_ambiguous": "Lượt này có nhiều tệp .docx; hãy ghi tên tệp cần sửa sau /edit-docx.",
    "edit_file_not_found": "Không tìm thấy tệp Word cần sửa.",
    "edit_type_unsupported": "/edit-docx chỉ sửa được tệp .docx.",
    "edit_no_changes": "Kế hoạch sửa không thay đổi chữ nào.",
    "edit_failed": "Không sửa được tệp Word.",
    "file_reference_invalid": "Không xác định được tệp cần mở (tên hoặc mã tệp không hợp lệ).",
    "file_read_failed": "Không đọc được tệp.",
    "fetch_url_untrusted": "Aevra chỉ mở trang bạn đã gõ hoặc trang có trong kết quả tìm kiếm; trang này không được mở.",
    "google_not_found": "Không tìm thấy mục này trên Google (mã sai hoặc bạn không có quyền xem).",
    "google_forbidden": "Google từ chối quyền truy cập mục này.",
    "google_rate_limited": "Google đang giới hạn số lần gọi; hãy thử lại sau ít phút.",
    "connector_unavailable": "Không gọi được Google lúc này; hãy thử lại sau.",
    "workspace_not_found": "Không tìm thấy workspace này trong cấu hình máy chủ.",
    "skill_not_found": "Không tìm thấy skill này (có thể đã bị xoá, đổi tên hoặc bị skill cùng tên ưu tiên hơn che).",
    "artifact_not_found": "Không tìm thấy artifact.",
    "session_required": "Mã đăng nhập không còn dùng được. Hãy đăng nhập lại bằng lệnh aevra auth login.",
    "client_history_capacity": "Hội thoại đã đạt giới hạn của chính sách lịch sử. Gõ /clear để bắt đầu hội thoại mới.",
    "approval_required": "Lượt này dừng vì có thao tác cần bạn duyệt.",
    "private_token_file_required": "Chưa có mã đăng nhập trên máy này, hoặc tệp mã không an toàn.",
    "output_dir_missing": "Không có thư mục để lưu tệp.",
    "output_exists": "Đã có tệp trùng tên ở đó.",
    "artifact_integrity_failed": "Tệp tải về không khớp với tệp trên máy chủ nên đã bị bỏ.",
    "attachment_not_text": "Tệp này không phải tệp chữ đọc được.",
    "server_silent": "Máy chủ chưa trả lời.",
    "too_many_attachments": "Mỗi tin nhắn kèm tối đa 10 tệp.",
    "context_usage_superseded": "Một phiên khác vừa đo ngữ cảnh nên lần đo này bị bỏ. Hãy thử lại.",
}
# Why `aevra chat` did not start, for the codes of a wrong option.
START_REASONS = {
    "history_policy_required": "Các tùy chọn --history-window, --pin-turn, --recall, --compact-trigger, "
    "--working-state và --evicted-summary chỉ dùng được cùng với --history-policy.",
    "invalid_history_policy": "Các tùy chọn của --history-policy không hợp lệ hoặc không đi được với nhau. "
    "Ví dụ, --history-window không dùng được với --history-policy token-budget.",
}
CONNECTOR_TITLES = {
    "google.docs.create": "Tạo tài liệu Google Docs",
    "google.sheets.create": "Tạo bảng tính Google Sheets",
    "google.slides.create": "Tạo bản trình bày Google Slides",
    "google.gmail.create_draft": "Tạo thư nháp Gmail",
    "google.calendar.create_event": "Tạo sự kiện trên lịch Google",
    "google.docs.append_text": "Thêm chữ vào Google Docs",
    "google.docs.replace_text": "Thay chữ trong Google Docs",
    "google.sheets.update_range": "Ghi đè vùng Google Sheets",
    "google.slides.append_slide": "Thêm trang chiếu vào Google Slides",
    "google.calendar.update_event": "Sửa sự kiện trên lịch Google",
    "google.gmail.send_draft": "Gửi thư nháp Gmail",
    "google.gmail.send": "Gửi thư Gmail",
    "google.calendar.delete_event": "Xóa sự kiện trên lịch Google",
    "google.drive.trash": "Chuyển tệp Google Drive vào thùng rác",
    "google.drive.read_export": "Đọc tệp Google Drive",
    "google.drive.search": "Tìm trên Google Drive",
    "google.docs.read": "Đọc Google Docs",
    "google.sheets.read_range": "Đọc vùng Google Sheets",
    "google.slides.read": "Đọc Google Slides",
    "google.gmail.search": "Tìm thư Gmail",
    "google.gmail.read": "Đọc thư Gmail",
    "google.calendar.list": "Xem lịch Google",
    "google.calendar.freebusy": "Xem giờ bận, rảnh trên lịch Google",
}
NO_APPROVAL = (
    "Dòng lệnh không duyệt được thao tác này và chưa có gì được thực hiện. "
    "Hãy gửi lại yêu cầu trên trang web của Aevra rồi duyệt ở đó."
)
PRESETS = {
    "fast": "Trả lời ngay, không có bước suy nghĩ",
    "balanced": "Suy nghĩ ngắn trước câu trả lời cuối",
    "deep": "Suy nghĩ lâu trước câu trả lời cuối",
    "auto": "Mức mặc định, hiện trả lời như fast",
    "unlimited": "Như fast, nhưng câu trả lời được viết dài hết mức",
}


def start_reason(code):
    """Why the chat did not start; no turn has run yet, so nothing speaks of one."""
    known = START_REASONS.get(code) or REASONS.get(code) or CHAT_FAILURES.get(code)
    return known or f"Không mở được chat ({code}). Xem các tùy chọn: aevra chat --help"


def reason(code):
    """The sentence for a finite failure code; an unknown one shows itself."""
    text = REASONS.get(code) or CHAT_FAILURES.get(code)
    if text:
        return text
    if code == "http_401":
        return REASONS["session_required"]
    return f"Lượt này không chạy được ({code})."


def tool_title(name):
    """The title of a tool given by its registry id or its /command."""
    item = capabilities.BY_ID.get(name) or capabilities.BY_COMMAND.get(name)
    if item is not None:
        return item.ui.title or item.ui.command_title or name
    return CONNECTOR_TITLES.get(name) or f"Công cụ {name}"


def decimal(value, digits=1):
    """A number with a decimal comma."""
    return f"{value:.{digits}f}".replace(".", ",")


def seconds(value):
    """A duration: "3,2 s", "48 s" or "2 phút 5 s"."""
    if value < 10:
        return f"{decimal(value)} s"
    minutes, rest = divmod(round(value), 60)
    return f"{minutes} phút {rest} s" if minutes else f"{rest} s"


def tokens(value):
    """A token count: 950, 3,8K or 32K; "—" when nobody counted it."""
    if type(value) is not int:
        return "—"
    if value < 1000:
        return str(value)
    return (
        decimal(value / 1000) if value < 99950 else str(round(value / 1000))
    ).replace(",0", "") + "K"


def percent(part, whole):
    """A share with one decimal, or "—" without numbers."""
    if type(part) is not int or not whole:
        return "—"
    return decimal(100 * part / whole) + "%"


def waiting(payload):
    """What an ``event: status`` frame waits for, or "" when it ends a wait."""
    state = payload.get("state")
    if state == "queued":
        ahead = payload.get("ahead")
        return f"Đang chờ {ahead} lượt trước" if ahead else "Đang xử lý"
    if state == "waiting":
        return {
            "media": "Đang chờ máy làm xong ảnh hoặc nhạc của yêu cầu trước",
            "tool": "Đang chờ một công cụ chạy cho yêu cầu khác",
        }.get(payload.get("holder"), "Đang chờ model trả lời xong yêu cầu khác")
    if state == "reading_page":
        pages = payload.get("pages") or [payload.get("page")]
        unit = "hình" if payload.get("unit") == "picture" else "trang"
        numbers = ", ".join(str(page) for page in pages if type(page) is int)
        return f"Đang đọc {unit} {numbers}".rstrip()
    if state == "reading_parts":
        done, total = payload.get("done"), payload.get("total")
        name = payload.get("name") if isinstance(payload.get("name"), str) else "tệp"
        if type(done) is int and type(total) is int and total > 0:
            return f"Đang đọc {name}: phần {min(done + 1, total)}/{total}"
        return f"Đang mở {name}"
    return {
        "looking": "Đang xem lại ảnh",
        "checking": "Đang kiểm tra tệp đính kèm",
        "thinking": "Đang suy nghĩ",
    }.get(state, "")
