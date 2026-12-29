# ADR-247 — Slide có sơ đồ, biểu tượng, nền đổi theo trang và bìa có ảnh

- **Trạng thái:** chủ dự án đã duyệt merge và khởi động lại 2026-12-29
- **Ngày:** 2026-12-29
- **Liên quan:** ADR-236 (phong cách slide), ADR-240 và ADR-242 (khung slide), ADR-233 (ảnh minh họa), ADR-243

## 1. Vấn đề

Chủ dự án xem một bộ slide thật (phong cách "Học đường", khung "bài giảng") và thấy vẫn đơn điệu dù app có 30 phong cách và 44 khung. Nguyên nhân là phần trình bày, không phải thiếu mẫu:

- Mỗi phong cách chỉ có một nền cho mọi trang bên trong.
- Thẻ, ô, bước chỉ có chữ và số thứ tự, không có hình.
- Không có sơ đồ cho nội dung tuần hoàn hoặc phân nhánh.
- Bìa không có ảnh. Hai trang liền nhau có thể cùng một kiểu.

## 2. Quyết định

1. **133 biểu tượng** lấy từ bộ Lucide (giấy phép ISC, cho dùng và sửa, giữ thông báo bản quyền trong `configs/deck_icons.json`). `scripts/build_deck_icons.py` đổi chúng thành nét vẽ của PowerPoint, nên biểu tượng đổi màu theo phong cách và sửa được trong PowerPoint. Tệp mỗi biểu tượng kèm nghĩa tiếng Việt.
2. **Một câu hỏi đóng cho CORE sau khi có nội dung:** mỗi trang thuộc loại nào (chu trình, các bước, các nhánh, hay thường) và mỗi ý hợp hai biểu tượng nào. CORE chỉ chọn trong danh sách; app lấy biểu tượng thứ hai khi cái đầu đã dùng cho ý khác. Không trả lời được thì slide vẽ như trước, không mất tệp.
   - Hai ô phụ chặn chọn nhầm: sau ý cuối có thật sự quay lại ý đầu không, và đổi thứ tự các ý thì trang còn đúng không. Vòng tròn cần cả hai; dòng các bước cần ô thứ hai. Trước khi có hai ô này, lịch sử địa chất vịnh Hạ Long bị vẽ thành vòng lặp, mục tiêu bài học thành dòng thời gian, và bốn nhận xét về nước thành bốn "giai đoạn" của vòng tuần hoàn.
   - Trang toàn câu hỏi không bao giờ thành dòng thời gian.
3. **Hai kiểu trang mới:** vòng tròn có mũi tên cho nội dung lặp lại, sơ đồ nhánh cho các phần của một tổng thể. Sơ đồ nhận nhiều nhất 5 ý, mỗi ý tới 95 ký tự; hơn thế chữ quá nhỏ nên dùng kiểu khác. Mốc thời gian lặp lại ở nhiều ý thì không thành dòng thời gian.
4. **Nền đổi theo trang:** thường, nhạt, hoặc đậm. Trang đậm dành cho chu trình, con số lớn, trích dẫn và trang cuối; không có hai trang đậm liền nhau. Nền đậm và bìa có ảnh nằm trong layout, nên trang người dùng thêm sau cũng theo được. Phong cách nền tối không có trang đậm hơn.
5. **Bìa có ảnh:** ảnh vẽ chiếm một nửa bìa, bên trái hay bên phải tùy phong cách. Mỗi bộ slide có tối đa bốn ảnh (trước là ba), bìa luôn được một ảnh. Kiểu "Cổ điển" không có chỗ cho ảnh bìa nên giữ như cũ.
6. **Hai trang liền nhau không cùng kiểu** khi có kiểu khác hợp với nội dung.
7. **Số ý trên một trang:** nhiều nhất 6 ý, slide hai cột nhiều nhất 5 ý mỗi cột. Trước đó là 8 và 8, nên một bài cho lớp 5 có bốn trang, mỗi trang 16 ý chữ nhỏ. Người dùng đưa văn bản dài hoặc xin nhiều ý hơn thì giữ giới hạn cũ.
8. **Tiến trình vẽ chạy trong khung cách ly** nên tệp `configs/deck_icons.json` được gắn vào đó ở chế độ chỉ đọc. Thiếu bước này thì mọi slide có biểu tượng đều không tạo được; có test chạy trong khung cách ly thật.

## 3. Đo

Đo ngày 2026-12-29 trên máy này với CORE Qwen3.5-9B, 12 bộ slide thuộc 9 đề, đã xem ảnh của bảy bộ.

- Cả 12 bộ ra tệp, 76–148 giây, chưa tính vẽ ảnh. Trên giao diện thật, một bộ 7 trang có bốn ảnh vẽ mất 271 giây.
- 90 trang có biểu tượng; 19 trang được vẽ thành sơ đồ hoặc dòng các bước.
- Câu hỏi về loại trang, thử lại trên các trang đã lưu sau khi có hai ô phụ: 5/5 trang chu trình và trang bước đúng, trang nhận xét không còn thành vòng tròn. Ở lượt cuối vẫn có vài trang như "Khái niệm", "Lực lượng tham chiến" thành dòng thời gian hoặc nhánh dù các ý không nối tiếp nhau; nội dung không sai, chỉ là hình chưa hợp.
- 30 phong cách đều vẽ được mọi kiểu trang mà không tràn khỏi slide (có test). Phong cách "Thiếu nhi" không dùng nền nhạt, vì mảng trắng che cầu vồng sẽ lộ ra.

## 4. Giới hạn

- Biểu tượng do model 9B chọn theo nghĩa của từng ý, có lúc chỉ gần đúng.
- Kiểu "Cổ điển" không có các phần mới này.

## 5. Quay lui

Hoàn lại commit rồi khởi động lại app. Không có dữ liệu nào phải chuyển đổi.
