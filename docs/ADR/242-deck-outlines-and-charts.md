# ADR-242: Khung nội dung và biểu đồ cho slide

**Ngày:** 2026-12-29

**Trạng thái:** Đang chạy trong app từ 2026-12-29 (PR #387, `b1df0bf9`). Chủ dự án yêu cầu làm hết các phần còn thiếu của kho mẫu (slide, Excel, Word) rồi mới gộp PR.

**Liên quan:** ADR-203 (tạo tệp), ADR-233 (phối hợp công cụ), ADR-236 (phong cách slide), ADR-239 (kho mẫu trong PostgreSQL), ADR-240 (dữ kiện không khớp mẫu).

## 1. Vấn đề

ADR-236 cho slide 30 kiểu dáng, nhưng nội dung vẫn do model tự nghĩ: bộ slide nào cũng gần cùng một dàn ý, không có biểu đồ thật, và khi người dùng chưa cho số liệu thì model tự đặt số, tên người và lời khách hàng.

## 2. Quyết định

1. **44 khung nội dung** trong `configs/deck_outlines/` (công việc, học tập, đời sống). Mỗi khung là danh sách slide: tên, kiểu trang, slide đó nói gì. Tự soạn, không chép của nơi khác. Mọi khung có nhãn `ca_nhan`.
2. **CORE chọn khung bằng một câu hỏi đóng.** Người dùng tự nêu các phần hoặc số slide thì theo người dùng, khung chỉ là gợi ý. Không khung nào hợp thì về cách cũ.
3. **Biểu đồ thật.** Kiểu trang `chart` vẽ cột, đường hoặc tròn của PowerPoint từ số người dùng cho. Harness lấy số từ lời người dùng, không để model chép lại. Không có số thì slide đó thành bảng trống để điền.
4. **Không bịa dữ kiện.** Slide cần dữ kiện của người dùng được đánh dấu `own` trong khung. Câu hỏi đóng thứ hai bắt model chép nguyên lời người dùng cho từng slide đó; harness đối chiếu với lời người dùng. Slide không có lời nào thì các dữ kiện của nó thành "……", giữ nhãn, và câu trả lời nói rõ slide nào còn trống.
5. **Nhận xét không phải dữ kiện.** Slide suy ra được từ số đã cho ("Điều làm tốt và chưa tốt", "Nguyên nhân") do model viết; nguyên nhân phải ghi "có thể do".
6. **Khớp slide với khung theo tên**, không theo số thứ tự model ghi, vì số đó lệch khi model thêm hay gộp slide.
7. **Bảng và danh sách trống ngắn:** nhiều nhất ba dòng để điền.
8. **Ý lặp giữa các slide** được trả lại cho model sửa một lần.
9. **Tổng, phần còn lại và tỷ lệ cộng** tính được từ số đã cho không bị gọi là "tự đặt".
10. **Đúng số slide người dùng xin:** số đó nằm trong schema, model không thể trả thừa hay thiếu.
11. **Slide gộp** ("Kết luận và cảm ơn") vẫn bị để trống phần kết luận khi người dùng chưa cho kết quả.
12. **Kiểu cổ điển chỉ dùng khi CORE xếp nó đầu tiên.** Trước đây app lấy ngẫu nhiên một trong hai kiểu đầu, nên báo cáo của cửa hàng có lúc ra slide trắng trơn.
13. **Màu biểu đồ:** bỏ các màu gần giống nhau hoặc gần màu nền của phong cách; hai phần của hình tròn không trùng màu.
14. **Câu hỏi có đáp án A, B, C, D** hiện thành danh sách thường, không đánh số thêm.
15. **Dòng để trống không phải ý lặp**, và không bị đánh số thêm. Trước đây ba dòng trống làm cả bộ slide khảo sát bị lập lại.
16. **Lưu song song** trong PostgreSQL (loại `deck`), dùng bảng của ADR-239, không cần migration mới.

## 3. Đo

Đo với CORE thật ngày 2026-12-29, trên mã của nhánh.

| Phép đo | Kết quả |
|---|---|
| Chọn khung, ba bộ câu (có câu trùng nhau giữa các bộ) | 44/46, 26/28, 32/35. Các câu lệch đều chọn khung gần nghĩa: "giới thiệu công ty ở ngày hội việc làm" ra khung giới thiệu công ty thay vì khung tuyển nhân viên |
| Chọn khung | khoảng 1,1 giây mỗi câu |
| 8 bộ slide đầy đủ | 10,8 đến 112,8 giây. Đã xem ảnh từng trang: font, biểu đồ, bố cục đúng |
| Bộ khảo sát sau khi sửa lỗi lập lại (quyết định 15) | 34,4 giây, trước là 112 giây |
| Bộ bảo vệ khóa luận, xin 10 slide | 47,5 giây, đúng 10 slide, phần kết quả để trống |

Bảng xếp hạng phong cách: 12 câu, 5 câu có kiểu cổ điển ở hạng hai; đó là lý do của quyết định 12.

## 4. Giới hạn

- Biểu đồ không có "Edit data" trong PowerPoint: app bỏ sổ Excel nhúng để tệp không mang tệp con. Muốn sửa số thì nhờ app sửa tệp hoặc vẽ lại.
- Kiến thức trong slide bài giảng, đố vui do model 9B viết, có thể sai. Đã gặp: câu đố về mèo, chuột và bò có đáp án gượng ép. Cần người đọc lại.
- Bộ slide thiếu nhiều thông tin (bảo vệ khóa luận) sẽ có nhiều chỗ "……". Đó là chủ ý.
- Mỗi bộ slide thêm hai câu hỏi ngắn cho CORE.

## 5. Quay lui

Xóa `configs/deck_outlines/*.json` thì slide về cách lập dàn ý cũ. Hoặc hoàn lại commit và khởi động lại app.
