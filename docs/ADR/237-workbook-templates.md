# ADR-237: Kho mẫu Excel

**Ngày:** 2026-12-28

**Trạng thái:** Chủ dự án yêu cầu làm đủ mẫu cho mọi nhóm việc dùng Excel ngày 2026-12-28; và duyệt merge cùng ngày. Đã bật 2026-12-28 20:56 (PR #386). Thử trên web: đủ tệp, còn lỗi dữ kiện lạc ô, sửa ở ADR-240.

**Liên quan:** ADR-232 (kho mẫu văn bản), ADR-233 (phối hợp công cụ, bảng dự toán §2.5), ADR-236 (phong cách slide, nhãn bản).

## 1. Vấn đề

Model tự nghĩ ra cột, công thức và bố cục cho mỗi tệp Excel. Kết quả mỗi lần một khác, thường thiếu cột cần thiết, và công thức hay sai. ADR-233 §2.5 đã để harness viết công thức cho bảng dự toán và báo giá; các loại bảng khác thì chưa.

## 2. Quyết định

- **Mẫu là dữ liệu.** Mỗi mẫu là một mục JSON trong `configs/sheet_templates/`: trang, cột, dòng in sẵn, ô thông số, công thức, dòng cộng, màu báo, biểu đồ, chỗ ký, căn cứ. App kiểm từng mục khi nạp.
- **Công thức viết bằng tên cột, harness đổi ra ô.** Ví dụ `{sl}*{gia}`, `{tien:sum}`, `{$lai_suat}`, `[110]` (dòng mã 110). Model không viết công thức nào.
- **Model chỉ chép dữ kiện của người dùng.** Schema câu trả lời sinh từ mẫu. Harness bỏ số, ngày, tên người dùng không nêu; ô đó để trống và câu trả lời nói rõ ô nào còn chờ điền. Chỉ vài cột (công việc, món ăn, mục tiêu…) cho model gợi ý.
- **Chọn mẫu bằng hai câu hỏi đóng cho CORE:**
  1. Mẫu nào hợp, hay là bảng chi phí/báo giá, hay không mẫu nào.
  2. Mẫu này còn thiếu gì người dùng đòi (cột, dòng dự phòng, thuế, chia theo tháng). Harness chỉ tính lời có thật trong yêu cầu.
- **Không hợp hoặc có lỗi thì về cách cũ.** Bảng chi phí/báo giá đi theo ADR-233 §2.5; còn lại model tự lập như trước. Mẫu làm mất từ hai số tiền của người dùng trở lên cũng về cách cũ.
- **Nhãn bản.** Mẫu mới là `ca_nhan`. Báo cáo tài chính, các bảng lương và kế hoạch giảng dạy dùng cho cả hai bản (12 mẫu), theo quyết định của chủ dự án.

## 3. Các mẫu (156, từ ADR-240 là 157)

| Nhóm | Số mẫu |
|---|---|
| Kế toán, sổ sách, báo cáo tài chính | 19 |
| Hộ kinh doanh | 5 |
| Thuế | 5 |
| Nhân sự, tiền lương | 15 |
| Bán hàng, khách hàng, quảng cáo | 12 |
| Kho, mua hàng, tài sản | 10 |
| Tài chính, vay, đầu tư, kế hoạch kinh doanh | 14 |
| Dự án, công việc | 9 |
| Sản xuất | 6 |
| Xây dựng | 6 |
| Trường học | 10 |
| Cá nhân, gia đình | 14 |
| Sự kiện, du lịch | 6 |
| Văn phòng, tổ dân phố, hội nhóm | 12 |
| Ngành nghề (phòng trọ, quán ăn, vận tải, nông nghiệp…) | 7 |
| Phân tích số liệu | 6 |

## 4. Cách giữ đúng dữ kiện

Các lỗi gặp khi đo và cách chặn chung cho mọi mẫu:

| Lỗi của model hoặc của phần đọc số | Cách chặn |
|---|---|
| "40 triệu/tháng", "65.000/kg" không được đọc là số tiền | sửa bộ đọc số tiền dùng chung |
| "5 năm" phải thành 60 tháng | số tháng suy từ số năm được coi là đã nêu |
| Lãi 1,5% một tháng bị ghi vào ô lãi một năm | harness đổi ra 18% một năm |
| "12 hộ dân" thành "Tháng 12 năm 2026" | tháng, quý, ngày phải được nói đúng là tháng, quý, ngày |
| Hạn "20/1" bị ghi cả vào ngày bắt đầu; ngày mua hoa thành ngày đóng quỹ | một dữ kiện chỉ vào một cột, một trang |
| Hàng nhập ghi "Gạo ST25", tồn kho ghi "Gạo" nên không cộng | tên ở trang phụ được viết lại theo trang chính |
| Tên cổ phiếu, nhóm chi tiêu bị bỏ trống | hai loại ô này không được để null trong schema |
| "500000000" cạnh đơn vị "Triệu đồng" | đơn vị đổi về đồng |
| Trạng thái không có "Chưa giao" nên thành "Đã giao" | thêm lựa chọn vào mẫu |
| "Làm 3 năm" thành 3 tháng trong bảng thưởng Tết | ô đếm tháng tự đổi từ năm, có mức tối đa |
| Model ghi ngày kiểu 2026-06-01 nên bị bỏ | nhận cả hai kiểu viết ngày |
| Người dùng nêu ngày cuối, mẫu chỉ hỏi số ngày | hỏi thêm ngày cuối, harness đếm ra số ngày |
| "Điện 85 số" (số đã dùng) không có chỗ, tiền phòng thiếu tiền điện | ô "Điện mới, hoặc số đã dùng"; thiếu chỉ số cũ thì tính từ 0 |

## 5. Đo với model thật (2026-12-28)

| Việc | Kết quả |
|---|---|
| Chọn mẫu, 104 câu tự soạn, có câu gõ không dấu | lần đầu 103 câu đúng; câu trượt (giá vốn ly trà sữa) đã sửa mô tả mẫu, chạy lại đúng 104 |
| Báo thiếu oan ở 104 câu đó | 2 câu, chỉ quay về cách cũ |
| 40 câu cũ của bảng dự toán, báo giá | câu dự toán, báo giá, hóa đơn đều về đúng đường cũ; mẫu thiếu phần người dùng đòi được phát hiện ở 6 câu |
| Thời gian thêm | chọn mẫu khoảng 0,4 giây, xem còn thiếu gì khoảng 1–2 giây; điền 2–18 giây |
| Mọi mẫu, trống và có dữ liệu mẫu | 312 tệp của 156 mẫu tính lại bằng LibreOffice, không ô nào báo lỗi |
| Kết quả tính tay để đối chiếu | trả góp đều, dư nợ giảm dần, thuế TNCN 5 bậc, hòa vốn, bê tông, lãi lỗ cổ phiếu: khớp |

Phần lớn câu đo cũng là câu dùng để sửa lỗi ở mục 4. Để bớt lệch, có thêm bốn lượt câu mới, chấm ở lần chạy đầu, trước khi sửa:

| Lượt câu mới | Vào mẫu | Về cách cũ | Tệp từ mẫu có lỗi dữ kiện ở lần đầu |
|---|---|---|---|
| 15 câu | 13 | 2 | 1 (thưởng Tết) |
| 5 câu | 4 | 1 | 2 (tiền điện phòng trọ, ngày đăng bài) |
| 3 câu | 3 | 0 | 1 (ngày của hợp đồng) |
| 5 câu | 5 | 0 | 2 (nội dung bảo dưỡng xe, số ngày của dự án) |

Tức 6 trong 25 tệp có lỗi ở lần đầu; các lỗi này đã sửa ở mục 4 và chạy lại đúng. Yêu cầu lạ khác vẫn có thể lộ lỗi mới.

## 6. Giới hạn

- Bảng theo Thông tư 99/2025/TT-BTC và sổ hộ kinh doanh theo Thông tư 152/2025/TT-BTC lập từ các trang kế toán trên web, **chưa đối chiếu với phụ lục gốc**. Câu trả lời của app nhắc người dùng đối chiếu.
- Mức thuế, bảo hiểm, giảm trừ là của năm 2026, đặt ở ô thông số để người dùng đổi; một số mức thay đổi từ 01/01/2027.
- Trả góp đều theo lãi năm; hợp đồng trả góp tính lãi phẳng thì khác.
- Gợi ý của model (thực đơn, lịch ôn, lịch trình) có thể không chuẩn.
- Yêu cầu bằng tiếng Anh và việc sửa tệp đã tạo vẫn đi theo cách cũ.

## 7. Quay lui

Bỏ hai dòng gọi `sheet_files.templated_sheet` trong `document_tools.planned_file`: mọi tệp Excel về cách cũ. Tệp đã tạo không bị ảnh hưởng.
