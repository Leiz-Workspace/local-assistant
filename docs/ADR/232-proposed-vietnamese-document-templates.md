# ADR-232: Kho mẫu văn bản Việt Nam cho đường tạo Word

**Ngày:** 2026-12-25

**Trạng thái:** Chủ dự án duyệt merge và bật ngày 2026-12-25. Mã nằm sau cờ `ASSISTANT_DOC_TEMPLATES`, mặc định trong mã là tắt.

**Liên quan:** ADR-202 D9 (kế hoạch JSON có kiểu, worker sandbox), ADR-230 (harness kiểm tra việc model làm).

## 1. Vấn đề

Khi người dùng nhờ soạn đơn, công văn, nghị quyết, model 9B tự quyết cả bố cục lẫn câu chữ. Quốc hiệu, số ký hiệu, nơi nhận, khối ký vì vậy khác nhau ở mỗi lần chạy, và model tự thêm tên, số căn cước, căn cứ pháp lý không có thật.

## 2. Quyết định

Chia vai như ADR-230:

- **Kho mẫu** (`configs/document_templates/*.json`, 102 mẫu) giữ bố cục, câu chữ cố định, căn cứ pháp lý kèm ngày kiểm tra, và danh sách ô cần điền.
- **Model** chỉ trả về JSON gồm giá trị của từng ô.
- **Harness** chọn mẫu theo tên văn bản trong lời người dùng, kiểm từng giá trị, đánh số điều khoản và dựng trang trong sandbox có sẵn.

Không đưa kho mẫu vào RAG. Chọn mẫu bằng tên cho kết quả giống nhau ở mọi lần chạy, còn đoạn trích từ RAG chỉ là gợi ý để model chép lại và không giữ được bố cục. Thêm một văn bản là thêm một mục JSON, không cần sửa mã.

## 3. Quy tắc

| Việc | Cách harness làm |
|---|---|
| Ô chưa có thông tin | Để dòng chấm và báo người dùng |
| Giá trị không có trong lời người dùng | Xóa và báo tên ô |
| Số tiền | Harness tự ghi bằng số và bằng chữ |
| Bảng giá của hợp đồng mua bán | Harness tự nhân số lượng với đơn giá và tự cộng tổng |
| Ngày, số hiệu của luật do model tự viết trong căn cứ | Thay bằng dòng chấm |
| Con số model tự viết trong phần soạn | Giữ, nhưng liệt kê để người dùng kiểm tra |
| Chi tiết người dùng nêu mà tệp không có | Liệt kê để người dùng kiểm tra |
| Lãi vay trên 20%/năm, phạt vi phạm trên 8% | Cảnh báo kèm điều luật |
| Cấp phó ký | Tự thêm "KT." và chức vụ cấp trưởng |
| Mẫu quá hạn `valid_until` | Cảnh báo quy định có thể đã đổi |

Câu nhờ tổng hợp, so sánh, hướng dẫn về văn bản ("danh sách hợp đồng", "hướng dẫn viết đơn") không dùng mẫu và đi theo đường tạo Word cũ. "Báo cáo", "kế hoạch" thường ngày cũng vậy, trừ khi câu có dấu hiệu văn bản cơ quan.

## 4. Nguồn

Danh mục đầy đủ có đường dẫn: `docs/DOCUMENT_TEMPLATES.md`. Mọi căn cứ được kiểm tra ngày 2026-12-25.

- **Hành chính:** Nghị định 30/2020/NĐ-CP, Phụ lục I và III.
- **Quy phạm pháp luật:** Nghị định 78/2025/NĐ-CP, phụ lục thay bởi Nghị định 187/2025/NĐ-CP.
- **Đảng:** Quy định 399-QĐ/TW và Hướng dẫn 05-HD/VPTW. Đây là quy định thể thức; không có mẫu nội dung chính thức.
- **Mẫu thông dụng** (35): câu chữ do dự án tự viết theo nội dung luật yêu cầu, không chép từ trang nào.

## 5. Giới hạn

- **Biểu mẫu bắt buộc (16):** 15 mẫu đã so nhãn mục, thứ tự và câu cam đoan với bản gốc do cơ quan nhà nước đăng (§8). `bien-dong-dat-dai` không có bản gốc chung vì mỗi tỉnh có mẫu riêng từ 31/01/2026. Tệp luôn kèm lời nhắc kiểm tra trước khi nộp.
- Bản dựng không in lại phần chú thích cuối biểu mẫu và 12 ô vuông của số định danh trong CT01.
- Nội dung điều khoản do model soạn. Đây là bản nháp, không thay tư vấn pháp lý.
- Harness kiểm được số, tên và ngày, không kiểm được một câu có đúng luật hay không.
- Agent chỉ được đưa công cụ tạo Word khi lời người dùng nhắc tới Word/docx, như trước đây.
- Chưa có mẫu của Đoàn, Công đoàn, bản sao y và phụ lục.

## 6. Hạn rà soát

| Ngày | Phần cần xem lại |
|---|---|
| 01/01/2027 | Giao dịch phải công chứng |
| 01/3/2027 | 10 mẫu quy phạm pháp luật (Luật 32/2026/QH16), hộ tịch, lao động |
| 01/7/2027 | Đất đai, nhà ở |

## 7. Bật và quay lui

- **Bật:** `ASSISTANT_DOC_TEMPLATES=1` trong `common.env`, rồi stop/start CORE.
- **Quay lui:** đặt `0`, rồi stop/start CORE. Không có migration, không đổi dữ liệu. Khi cờ tắt, schema và yêu cầu gửi model giữ nguyên như trước (có test).

## 8. So với bản gốc (2026-12-25)

Chi tiết từng mẫu và nguồn: `docs/DOCUMENT_TEMPLATE_REVIEW.md`. Bộ dựng trang có thêm các khả năng sau để giữ đúng hình thức gốc:

| Khả năng | Cú pháp trong JSON | Mẫu dùng |
|---|---|---|
| Ngày tháng dưới Quốc hiệu, hoặc "Làm tại: …" trên khối ký | `options.date_line`: `head`, `head_right`, `made_at` | khiếu nại, 23-DS; hộ tịch, TK05 |
| Bảng cố định nhiều cột | các dòng `row: A \| B \| C` liền nhau, dòng đầu là tiêu đề | kết hôn, cải chính hộ tịch |
| Bốn khối ký, tên ký nằm chung một hàng | `sign` tối đa bốn khối, thêm `below` | CT01 |
| Nhiều ô chung một dòng, chữ in hoa, ngày đọc bằng chữ | `{ô:short}`, `{ô:caps}`, `{ô:words}` | hộ tịch, TK05, khai sinh |
| Tên ký ghép từ nhiều ô | `name`: `"ho ten"` | TK05 |
| Ô đánh dấu; ô chỉ được tích khi lời người dùng có từ khớp `stated` | `{ô:boxes}`, `stated` | hộ kinh doanh |
| Ô chỉ giữ khi lời người dùng có cách nói tương ứng (nơi thường trú, nơi ở) | `stated` ở ô hoặc cột bảng | hộ kinh doanh |
| Ô không được lặp lại giá trị của ô khác (tên hộ và tên chủ) | `differs` | hộ kinh doanh |
| Ô để trống theo lựa chọn ở ô khác (hộ một cá nhân không khai thành viên) | `unless` | hộ kinh doanh |
| Cột đánh dấu X, cột để ký tay (không hỏi model) | cột bảng có `mark`, `blank` | hộ kinh doanh |

Harness cũng nhận ngày model viết năm trước (`1994/04/03`), và giữ lại số giấy tờ theo đúng lời người dùng khi model viết thêm chữ quanh số đó. Số tiền model viết bằng chữ được khớp lại với con số người dùng nêu. Ngày ký văn bản chỉ được giữ khi người dùng viết đúng ngày đó hoặc nói "hôm nay", "ngày mai"; các con số rời trong câu không đủ.
