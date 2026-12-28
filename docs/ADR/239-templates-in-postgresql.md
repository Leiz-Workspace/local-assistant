# ADR-239: Lưu kho mẫu song song trong PostgreSQL

**Ngày:** 2026-12-28

**Trạng thái:** Chủ dự án duyệt lưu song song JSON và PostgreSQL ngày 2026-12-28. Đã thử trên PostgreSQL 17.10 tạm; đã áp dụng lên cơ sở dữ liệu của app ngày 2026-12-28 (lược đồ 0007).

**Liên quan:** ADR-021 (quy trình nâng lược đồ), ADR-232 (văn bản), ADR-236 (slide), ADR-237 (Excel), ADR-238 (bài viết).

## 1. Vấn đề

Kho mẫu chỉ nằm trong tệp JSON của bản phát hành. Muốn thêm một mẫu riêng thì phải sửa mã và phát hành lại. Chủ dự án muốn giữ cách hiện tại và có thêm bản trong cơ sở dữ liệu.

## 2. Quyết định

- **PostgreSQL, không phải MinIO.** Mẫu là dữ liệu nhỏ có cấu trúc (mẫu lớn nhất 24 KB, cả kho dưới 1 MB), cần lọc theo loại và nhãn bản. MinIO hợp với tệp lớn.
- **JSON là bản gốc.** Khi khởi động, app chép mẫu mới hoặc đã đổi sang bảng `assistant.office_templates` (`origin = 'bundled'`), và xóa bản chép của mẫu mà bản phát hành này không còn.
- **Mẫu tự thêm nằm trong PostgreSQL** (`origin = 'user'`). Trùng mã với mẫu có sẵn thì mẫu tự thêm được dùng. App đọc lại nhiều nhất một lần mỗi phút, không cần khởi động lại.
- **Mỗi mẫu tự thêm qua đúng bộ kiểm của tệp JSON.** Mẫu hỏng bị bỏ và ghi log, không làm hỏng các mẫu khác.
- **Không có cơ sở dữ liệu thì app vẫn chạy.** Mất kết nối, hoặc chưa có bảng, thì dùng riêng JSON.
- **App không tự nâng lược đồ.** Vai trò của app chỉ được đọc, thêm, xóa dòng và sửa bốn cột nội dung.

## 3. Thêm mẫu riêng

```bash
python scripts/office_templates.py list
python scripts/office_templates.py add sheet mau-cua-toi.json
python scripts/office_templates.py remove sheet mau-cua-toi
python scripts/office_templates.py export thu-muc/
```

Loại mẫu: `word` (văn bản, đơn từ), `writing` (bài viết), `sheet` (Excel), `deck` (slide). Lệnh đọc `DATABASE_URL` từ môi trường.

## 4. Nhãn bản

Cả bốn kho dùng chung nhãn `ca_nhan` và `hanh_chinh`. Biến `ASSISTANT_EDITION` chọn bản đang chạy, mặc định `ca_nhan`. Aevra chưa tách làm hai, nên hiện mọi mẫu đều dùng được. Mẫu văn bản cũ dùng cho cả hai bản.

## 5. Nâng cấp và quay lui

Bản lược đồ 0007 chỉ thêm một bảng. Các chỗ kiểm bản lược đồ (tệp, nạp tài liệu, bộ nhớ, bộ gác khởi động, diễn tập khôi phục) nhận cả 0006 và 0007.

1. Đưa mã mới lên trước, trong khi cơ sở dữ liệu còn ở 0006. App chạy với riêng JSON.
2. Sao lưu, xem câu SQL, nâng lên 0007 bằng vai trò migrator (ADR-021), rồi khởi động lại app.
3. Mã trước bản này từ chối 0007. Muốn quay lại mã cũ thì hạ về 0006 trước: xuất rồi gỡ mẫu tự thêm, vì lệnh hạ dừng lại khi còn mẫu tự thêm.

## 6. Kiểm tra

Thử trên PostgreSQL 17.10 tạm với đúng tên hai vai trò: nâng 0001 đến 0007; chép 345 mẫu (102 văn bản, 57 bài viết, 156 Excel, 30 slide); thêm, đọc, gỡ mẫu tự thêm bằng quyền của app; hạ về 0006 bị chặn khi còn mẫu tự thêm và chạy được sau khi gỡ. `tests/test_template_store.py` có một ca cần PostgreSQL tạm, bị bỏ qua khi không đặt `TEMPLATE_STORE_TEST_URL`.
