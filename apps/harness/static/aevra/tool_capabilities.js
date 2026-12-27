/** Tool names, slash menu entries and agent step labels. Generated from src/application/services/capabilities.py by scripts/gen_tool_capabilities_js.py; do not edit. */

// Same names as chat_tools.TOOLS on the server, in menu order.
export const TOOL_NAMES = Object.freeze(["search", "fetch", "time", "calc", "read", "kb", "docx", "xlsx", "md", "csv", "pdf", "pptx", "convert", "edit-docx", "music", "image"]);

/** One entry per tool: usage shown in the menu, the text a pick inserts, and what the card calls it. */
export const TOOL_CATALOG = Object.freeze([
  { name: "search", effect: "R", icon: "search", usage: "/search <câu hỏi>", title: "Tìm trên web", description: "Tìm qua SearXNG, trả nguồn có trích dẫn [S1]" },
  { name: "fetch", effect: "R", icon: "globe", usage: "/fetch <url>", title: "Đọc trang web", description: "Tải một trang HTTPS công khai (chặn địa chỉ nội bộ)" },
  { name: "time", effect: "R", icon: "clock", usage: "/time [múi giờ]", title: "Ngày giờ máy chủ", description: "Ngày giờ của máy chủ, mặc định Asia/Ho_Chi_Minh" },
  { name: "calc", effect: "R", icon: "calc", usage: "/calc <biểu thức>", title: "Tính toán", description: "Bộ tính an toàn: số, phép toán, hàm math" },
  { name: "read", effect: "R", icon: "file", usage: "/read [tệp] [N | N-M]", title: "Đọc tệp", description: "Đọc tệp đã tải lên hoặc artifact theo trang, slide, trang tính" },
  { name: "kb", effect: "R", icon: "search", usage: "/kb <câu hỏi>", title: "Tra tài liệu đã index", description: "Tìm ngữ nghĩa trong tệp đã tải lên và index (RAG), trả đoạn trích [K1]" },
  { name: "docx", effect: "A", icon: "file", usage: "/docx <yêu cầu>", title: "Tạo tệp Word", description: "Tạo tài liệu Word (DOCX) mới" },
  { name: "xlsx", effect: "A", icon: "table", usage: "/xlsx <yêu cầu>", title: "Tạo bảng tính Excel", description: "Tạo bảng tính (XLSX) mới, công thức theo danh sách cho phép" },
  { name: "md", effect: "A", icon: "file", usage: "/md <yêu cầu>", title: "Tạo tệp Markdown", description: "Tạo tệp Markdown mới" },
  { name: "csv", effect: "A", icon: "table", usage: "/csv <yêu cầu>", title: "Tạo tệp CSV", description: "Tạo tệp CSV mới (UTF-8)" },
  { name: "pdf", effect: "A", icon: "file", usage: "/pdf <yêu cầu>", title: "Tạo tệp PDF", description: "Tạo tài liệu PDF mới" },
  { name: "pptx", effect: "A", icon: "file", usage: "/pptx <yêu cầu>", title: "Tạo bài trình chiếu", description: "Tạo PowerPoint (PPTX) mới" },
  { name: "convert", effect: "A", icon: "refresh", usage: "/convert <tệp> <pdf|docx|xlsx|csv>", title: "Chuyển định dạng", description: "Chuyển tệp bằng LibreOffice ra bản mới; tệp gốc giữ nguyên" },
  { name: "edit-docx", effect: "A", icon: "edit", usage: "/edit-docx [tệp] <yêu cầu>", title: "Sửa tệp Word", description: "Sửa chữ trong DOCX ra bản mới; bản gốc giữ nguyên" },
  { name: "music", effect: "A", icon: "music", usage: "/music <mô tả>", title: "Tạo nhạc", description: "Tạo một bài nhạc MP3 có lời hoặc không lời bằng mô hình nhạc trên máy chủ" },
  { name: "image", effect: "A", icon: "image", usage: "/image <mô tả>", title: "Tạo ảnh", description: "Tạo một ảnh PNG bằng mô hình ảnh chạy trên máy chủ" },
]);

/** Host tool name -> icon, short title and the running label shown while the step runs. */
export const AGENT_TOOLS = Object.freeze({
  "web.search": { icon: "search", title: "Tìm trên web", running: "Đang tìm trên web…" },
  "web.fetch": { icon: "globe", title: "Mở trang web", running: "Đang mở trang…" },
  "time.now": { icon: "clock", title: "Xem giờ máy chủ", running: "Đang xem giờ máy chủ…" },
  "calc": { icon: "calc", title: "Tính toán", running: "Đang tính toán…" },
  "knowledge.search": { icon: "search", title: "Tra tài liệu đã index", running: "Đang tra tài liệu đã index…" },
  "file.search": { icon: "search", title: "Tìm trong tệp", running: "Đang tìm trong tệp…" },
  "file.outline": { icon: "file", title: "Xem cấu trúc tệp", running: "Đang xem cấu trúc tệp…" },
  "file.read_range": { icon: "file", title: "Đọc tệp", running: "Đang đọc tệp…" },
  "file.grep": { icon: "search", title: "Tìm chữ trong tệp", running: "Đang tìm chữ trong tệp…" },
  "memory.remember": { icon: "memory", title: "Ghi nhớ", running: "Đang ghi nhớ…" },
  "skill.load": { icon: "skills", title: "Nạp skill", running: "Đang nạp skill…" },
  "skill.read_file": { icon: "skills", title: "Đọc tệp của skill", running: "Đang đọc tệp của skill…" },
  "doc.create_docx": { icon: "file", title: "Tạo tệp Word", running: "Đang tạo tệp Word…" },
  "sheet.create_xlsx": { icon: "table", title: "Tạo bảng tính Excel", running: "Đang tạo bảng tính Excel…" },
  "file.create_md": { icon: "file", title: "Tạo tệp Markdown", running: "Đang tạo tệp Markdown…" },
  "file.create_csv": { icon: "table", title: "Tạo tệp CSV", running: "Đang tạo tệp CSV…" },
  "image.generate": { icon: "image", title: "Vẽ ảnh", running: "Đang vẽ ảnh…" },
  "music.generate": { icon: "music", title: "Tạo bài nhạc", running: "Đang tạo bài nhạc…" },
  "doc.create_pdf": { icon: "file", title: "Tạo tệp PDF", running: "Đang tạo tệp PDF…" },
  "deck.create_pptx": { icon: "file", title: "Tạo bài trình chiếu", running: "Đang tạo bài trình chiếu PowerPoint…" },
  "file.edit_plan": { icon: "edit_plan", title: "Sửa tệp theo kế hoạch", running: "Đang đề xuất kế hoạch sửa tệp…" },
  "code.run": { icon: "code", title: "Chạy mã Python", running: "Đang chạy mã Python trong sandbox…" },
  "workspace.inventory": { icon: "file", title: "Liệt kê tệp workspace", running: "Đang liệt kê tệp trong workspace…" },
  "workspace.search": { icon: "search", title: "Tìm trong workspace", running: "Đang tìm trong workspace…" },
  "workspace.read": { icon: "file", title: "Đọc tệp workspace", running: "Đang đọc tệp trong workspace…" },
  "file.convert": { icon: "refresh", title: "Chuyển định dạng", running: "Đang chuyển định dạng…" },
  "doc.edit_docx": { icon: "edit", title: "Sửa tệp Word", running: "Đang sửa tệp Word…" },
});
