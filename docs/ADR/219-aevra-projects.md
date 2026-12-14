# ADR-219: Projects của Aevra — hội thoại, hướng dẫn và tệp theo dự án (đã hiện thực)

**Ngày:** 2026-12-15

**Trạng thái:** Đã hiện thực (P6 hoàn tất). Mã đã merge vào `production` qua PR #179 (`340b2cc`), #180 (`ef97ee9`), #181 (`97961cf`). ADR này ghi lại thiết kế đã triển khai và biên giới của nó; không có cờ hay dịch vụ nào phải bật.

**Số hiệu:** lộ trình (`docs/progress/AEVRA_OWNER_TEST_ROADMAP_2026-12-08.md`, dòng 177–187) từng giữ số 211 cho projects, nhưng 211 đã bị P5.1 (lớp quyết định, ADR-211-proposed-aevra-decision-layer) lấy. Tài liệu này lấy số trống kế tiếp, 219. ADR-212 (O3), 213 (connector), 214 (OCR) vẫn giữ cho P7–P9 như lộ trình phân.

**Gốc:** `production` `97961cf`.

**Liên quan:** ADR-207 (AEVRA.md toàn cục và theo workspace — P6.3 tái dùng nguyên tắc "toàn cục do server thêm, client không lặp"), ADR-208 (ngân sách ngữ cảnh — tổng ghép instructions nằm trong `MAX_BYTES` đã đo), ADR-209 §10.3 (RAG scope — P6.4 mở rộng cùng đường kiểm), ADR-201 (hai stack chung một origin, một IndexedDB).

---

## 1. Mục tiêu và biên giới

Projects là cách gom hội thoại theo việc đang làm và cho mọi hội thoại trong dự án hai thứ chung: **hướng dẫn** và **tệp**. Phạm vi cố ý hẹp:

- **Chỉ client.** Dự án là dữ liệu của trình duyệt (IndexedDB), không có bảng, route hay cờ nào mới ở server. Server chỉ nhận hai trường yêu cầu mới mà nó kiểm như kiểm cũ.
- **Không phải khái niệm ủy quyền.** Project không mang owner, không truy cập dữ liệu nào mà hội thoại không có sẵn. Mọi kiểm quyền vẫn là owner của tệp/hội thoại như trước (ADR-121, ADR-209).
- **Memory và skill theo project để sau** (ghi chú dưới bảng P6 của lộ trình). Schema hiện tại để chỗ mở rộng: project row là tập trường đóng, thêm trường = thêm một dòng validator.

## 2. Mô hình dữ liệu (P6.1 — PR #179)

- IndexedDB `aevra` VERSION 2 → **3**: store mới `projects` (keyPath `id`). `upgrade()` tạo store khi thiếu nên upgrade nửa chừng tự sửa như compact của v2. Trang nhị phân v2 mở DB v3 nhận `VersionError` → `onerror` → fallback memory — không mất dữ liệu, hành vi đã có từ ADR-208.
- Project row, tập trường đóng:
  - `id` (UUID), `name` (≤ 120 ký tự), `createdAt`;
  - `instructions` (≤ 8 KiB, cùng biên `MAX_INSTRUCTIONS_BYTES` của AEVRA.md; text rỗng không lưu) — thêm ở P6.3;
  - `fileIds` (mảng UUID lowercase, unique, ≤ 32 = `MAX_PROJECT_FILES`) — thêm ở P6.4.
- `conversation.projectId` tùy chọn. Import **chỉ giữ** projectId khi nó trỏ tới project có trong cùng file — không bao giờ tạo tham chiếu treo.
- Export format `aevra-conversations` **v2** kèm mảng `projects`. Import nhận cả v1 (không projects) lẫn v2. Import vẫn all-or-nothing: một transaction phủ cả store `projects`; danh sách project dị dạng bị từ chối **trước** khi ghi.

## 3. Giao diện (P6.2 — PR #179)

- Sidebar có nhóm "Dự án" trên danh sách hội thoại: nút "Dự án mới", mỗi hàng mở trang, menu đổi tên / xóa.
- Xóa dự án hỏi đích danh: chuyển các hội thoại thành viên **ra ngoài** (mặc định) hoặc **xóa luôn** (`dialogChoice` mới trong `ui/dom.js`).
- Trang `#/project/<id>`: danh sách hội thoại của dự án, nút "Chat mới trong dự án" (stamps `projectId` ngay khi tạo hội thoại — không cần tin nhắn đầu tiên), mục hướng dẫn, mục tệp.
- Menu hội thoại (topbar + sidebar) có "Chuyển vào dự án…": chọn dự án khác để chuyển vào, chọn dự án đang chứa để đưa ra ngoài. `updateConversation` giờ xóa field khi patch `undefined` (rời dự án thay vì lưu `undefined`).

## 4. Hướng dẫn theo dự án (P6.3 — PR #180)

Thứ tự ghép giữ nguyên bất biến của ADR-207: **khối toàn cục (AEVRA.md) do server tự thêm sau policy — client không bao giờ lặp nó.** Client ghép:

```
system = composeSystemPrompt({
  conversationPrompt:  hội thoại (sau effectiveSystemPrompt, loại default cũ đã migrate),
  projectInstructions: instructions của project (cutInstructionsBytes, biên ký tự),
})
```

- `limits.js:composeSystemPrompt`: mỗi khối trim và cắt **đúng biên ký tự** (không đứt giữa ký tự multibyte); mỗi khối ≤ 8 KiB, tổng ≤ 16 KiB (`MAX_COMPOSED_INSTRUCTIONS_BYTES`).
- Mọi call site dựng system message đi qua bản ghép: `generate`, `regenerate`, edit lại lượt, `exceedsTurn` (composer), `contextController.system`. Tổng nằm trong `MAX_BYTES` đã đo của ADR-208 — envelope tính trên chuỗi đã ghép.

## 5. Tệp theo dự án (P6.4 — PR #181)

- `ChatInput.project_file_ids: list[UUID]`, ≤ 32, song song với `rag_file_ids` (≤ 16).
- `routes.py:rag_scope` gộp hai danh sách: dedup, kiểm owner qua `artifact_store.owned` (drop có audit theo count), lọc theo trạng thái index **active** (`index_service.active_ids`). Mọi đường tiêu thụ — passive retrieval và tool `file.search` — nhận scope rộng hơn **không đổi interface**.
- Trang project: gán tệp từ danh sách tệp đã giữ (theo tên, qua `/index/files`), bỏ tệp, đếm ≤ 32. Lượt chat trong hội thoại thuộc project gửi `project_file_ids` chỉ khi khác rỗng.

## 6. Rủi ro đã cân nhắc

1. **Rollback trang cũ:** trang v2 trên DB v3 → fallback memory (đã có từ ADR-208), dữ liệu trên đĩa nguyên vẹn. Đã pin test.
2. **Tham chiếu treo projectId** sau import/xóa project: import chỉ giữ projectId có trong file; xóa dự án luôn quyết định số phận hội thoại thành viên trong cùng dialog; `updateConversation(undefined)` xóa field. Không có đường nào để hội thoại trỏ tới project không tồn tại.
3. **Loãng ngữ cảnh bởi instructions dự án:** biên kép (8 KiB/khối, 16 KiB/tổng) và cắt biên ký tự; tổng vẫn nằm trong phép đo `MAX_BYTES` trước khi gửi.
4. **Tệp dự án làm rộng scope RAG ngoài ý muốn:** server kiểm owner + active cho từng id, drop có audit (`rag_scope_dropped`, `rag_scope_not_active`) — cùng chuẩn ADR-209; client chỉ gửi ids của project mà hội thoại thuộc vào.
5. **Import file v2 vào bản Aevra cũ:** bản cũ (chỉ hiểu v1) sẽ từ chối — đúng thiết kế; cần ghi chú khi phát hành.

## 7. Đã kiểm

- 533 test node (`tests/test_aevra_*.mjs`, `tests/test_sweep_webui.mjs`): upgrade v1→v3, round-trip v2, v1 vẫn import, projectId treo bị bỏ, atomicity qua fixture IndexedDB, cắt biên ký tự (`ệ`), biên byte tổng hợp, fileIds chuẩn hóa/biên 32, chatBody gửi `project_file_ids` chỉ khi khác rỗng, hàng project + menu trong sweep.
- 179 test python liên quan (`test_rag_scope_routes.py` + 4 suite RAG): gộp scope, drop foreign/queued, trùng id gộp một, lỗi biên 33 id, `file.search` mặc định theo scope.
- Ruff (E4,E7,E9,F + format) sạch trên `routes.py`. Smoke runtime sidebar + store CRUD qua memory fallback.

## 8. Việc để sau (không thuộc P6)

- Memory và skill theo project (ghi chú lộ trình: schema memory v2 nên có `scope_id` từ đầu — chưa thuộc P6).
- Ghim dự án ở sidebar (lộ trình 6.2 liệt kê "ghim" — hiện chỉ ghim được hội thoại; đã ghi hạn chế trong PR #179).
- Chuyển nhiều hội thoại một lượt; đếm hội thoại ở sidebar row.
