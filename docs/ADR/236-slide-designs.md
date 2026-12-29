# ADR-236: Nhiều phong cách cho slide

**Ngày:** 2026-12-28

**Trạng thái:** Chủ dự án xem ảnh, giữ cả 12 phong cách đầu, yêu cầu tìm thêm và duyệt merge ngày 2026-12-28. Kho có 30 phong cách.

**Liên quan:** ADR-203 §40/§41 (bố cục và font slide), ADR-232 (kho mẫu văn bản), ADR-233 (phối hợp công cụ).

**Bổ sung sau:** ADR-247 (sơ đồ, biểu tượng, nền đổi theo trang, bìa có ảnh)

## 1. Vấn đề

Mọi bộ slide trông như nhau: một bộ màu, năm kiểu trang, đa số là gạch đầu dòng. Chủ dự án thấy "quá đơn điệu" và muốn thêm mẫu. Các mẫu mới không được dùng ở bản hành chính khi sau này Aevra tách thành hai bản.

## 2. Quyết định

- **Tự vẽ, không chép tệp mẫu của nơi khác.** Xem mục 3 về các nguồn đã tìm.
- **Phong cách là dữ liệu.** Mỗi phong cách là một mục JSON trong `configs/deck_designs/`: bộ màu, nền, hình vẽ, chỗ đặt chữ, kiểu thẻ. Thêm phong cách không cần sửa mã. App kiểm từng mục khi nạp.
- **Nhãn bản.** Mỗi phong cách ghi `editions`. Cả 30 phong cách mới là `ca_nhan`. Kiểu cũ ("cổ điển") nằm trong mã, dùng cho cả hai bản.
- **Model không vẽ và không biết phong cách.** Model viết nội dung như trước. Harness chọn kiểu trang theo nội dung: thẻ, ô, hàng, các bước, số lớn, trích dẫn, trang chia đôi, ảnh trái/phải.
- **Chọn phong cách bằng một câu hỏi đóng cho CORE.** CORE trả ba phong cách hợp nhất, người dùng có yêu cầu kiểu dáng không, và màu người dùng nêu. Có yêu cầu thì lấy cái đầu; không thì luân phiên hai cái đầu để đỡ lặp. Màu được nêu thì đổi cả bộ màu, giữ nguyên hình vẽ. Model phải trích đúng lời người dùng nói về màu; harness bỏ qua màu nếu lời trích không có trong yêu cầu, vì model từng tự đặt màu cam cho slide về phở.
- **Lỗi thì về kiểu cũ.** CORE không trả lời trong 20 giây thì slide vẫn được tạo theo kiểu cổ điển.
- **Ảnh do app vẽ** phủ kín một bên slide và có thể bị cắt mép. Ảnh của người dùng không bao giờ bị cắt.

## 3. Nguồn mẫu đã tìm (2026-12-28)

| Nguồn | Giấy phép | Dùng được không |
|---|---|---|
| Slidesgo | điều khoản riêng | Không: cấm đưa vào sản phẩm khác, cấm dùng với AI |
| Canva | điều khoản riêng | Không: hướng dẫn của Canva không cho bán lại nội dung để dùng trong ứng dụng khác; chưa đọc được toàn văn giấy phép |
| SlidesCarnival | CC BY 4.0, kèm điều khoản riêng | Không: cấm phát lại tệp mẫu nguyên trạng |
| SlidesMania | điều khoản riêng | Không: cấm phân phối, kể cả bản đã sửa |
| Mẫu của Microsoft | theo Microsoft 365 | Không: chỉ có nguồn gián tiếp, đều nói không được phát lại |
| `dohliam/libreoffice-impress-templates` | từng bộ khác nhau; 65 mẫu là CC0 | Có. Đa số khổ 4:3, làm từ 2012–2015. Vẽ lại sáu ý tưởng: beehive, sakura, piano, focus, transversal, three-notes (`ca_nhan_cc0.json`) |
| `hugohe3/ppt-master` | MIT | Có, nhưng chủ yếu là khung bố cục trung tính và bộ nhận diện của các hãng (không lấy, vì là nhãn hiệu). Để dành khi cần thêm kiểu trang |

Không tệp nào được tải về hay đưa vào kho mã.

## 4. Đo

| Việc | Kết quả |
|---|---|
| Câu hỏi chọn phong cách, model thật, 48 câu tự soạn | 47 câu có phong cách hợp chủ đề hoặc đúng kiểu được yêu cầu ở vị trí đầu hay trong hai lựa chọn luân phiên. Câu trượt là câu gõ không dấu "nhu mot to bao cu den trang", ra "Tạp chí" thay vì "Báo giấy" |
| Màu, cùng 48 câu | không đổi màu ở câu không nêu màu, trừ "có hoa anh đào" thành hồng (vô hại); "xanh nuoc bien" thành xanh ngọc thay vì xanh dương |
| Nhận nhầm là người dùng có yêu cầu kiểu dáng | 9 câu; hậu quả chỉ là không luân phiên |
| Thời gian | thường khoảng 1 giây, lâu nhất 6,3 giây khi CORE bận |
| 7 bộ slide model từng viết | dựng được cả 7, đã xem ảnh |
| 30 phong cách × 11 bộ màu | chữ và nền đạt tương phản tối thiểu 4,5 (test) |

Chưa thử cả luồng trên web.

## 5. Lỗi cũ tìm được

Slide bìa có phụ đề hai dòng bị bước kiểm cuối từ chối, làm hỏng cả tệp. Đã sửa cho cả kiểu cũ.

## 6. Quay lại

Xóa `configs/deck_designs/*.json` thì mọi bộ slide về kiểu cổ điển.
