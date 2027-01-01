# ADR-247 — Slide có sơ đồ, biểu tượng, nền đổi theo trang và bìa có ảnh

- **Trạng thái:** đang chạy trong app từ 19:51 ngày 2026-12-29 (PR #389); phần sửa thêm từ 00:49 ngày 2026-12-30 (PR #395)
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
9. **Bài về một chu trình luôn có trang vòng tròn.** Thử trên app thật, slide vòng đời của bướm chia bốn giai đoạn thành hai trang hai cột và không có trang nào cho thấy cả vòng, dù lời dặn soạn slide đã yêu cầu. Nay sau khi có nội dung, app hỏi CORE một câu đóng: các giai đoạn là gì, thuộc loại nào (vòng đời, chu trình tự nhiên, công việc lặp lại, lịch sử, quy trình làm một lần, các phần, không có), có phải chủ đề của cả bài không. Đúng là chu trình thì trang đã liệt kê đủ các giai đoạn được vẽ thành vòng tròn; chưa có trang như vậy thì app thêm một trang ngay trước trang nói kỹ về từng giai đoạn.
   - Bước này chạy trước bước đặt ảnh, vì ảnh sẽ chiếm chỗ của sơ đồ.
   - Tên giai đoạn phải có sẵn trong bài; cần 3 đến 5 giai đoạn. Không trả lời được thì slide làm như trước.
   - Người dùng nói rõ số trang thì app không thêm trang, chỉ đánh dấu trang đã có (ADR-249: hoặc thay một trang ít cần nhất).
10. **Trang luyện tập và đáp án không vẽ thành dòng thời gian.** Trang có quá nửa là câu hỏi, trang ngay sau nó có cùng số ý, và trang tên "Đáp án" hoặc "Lời giải" đều dùng kiểu thường. Tiêu đề có chữ "quy trình" chỉ quyết định kiểu trang khi CORE chưa đọc các ý; trước đó trang "Khi nào dùng quy trình này" thành dòng thời gian.

## 3. Đo

Đo ngày 2026-12-29 trên máy này với CORE Qwen3.5-9B, 12 bộ slide thuộc 9 đề, đã xem ảnh của bảy bộ.

- Cả 12 bộ ra tệp, 76–148 giây, chưa tính vẽ ảnh. Trên giao diện thật, một bộ 7 trang có bốn ảnh vẽ mất 271 giây.
- 90 trang có biểu tượng; 19 trang được vẽ thành sơ đồ hoặc dòng các bước.
- Câu hỏi về loại trang, thử lại trên các trang đã lưu sau khi có hai ô phụ: 5/5 trang chu trình và trang bước đúng, trang nhận xét không còn thành vòng tròn. Ở lượt cuối vẫn có vài trang như "Khái niệm", "Lực lượng tham chiến" thành dòng thời gian hoặc nhánh dù các ý không nối tiếp nhau; nội dung không sai, chỉ là hình chưa hợp.
- 30 phong cách đều vẽ được mọi kiểu trang mà không tràn khỏi slide (có test). Phong cách "Thiếu nhi" không dùng nền nhạt, vì mảng trắng che cầu vồng sẽ lộ ra.
- **Trang vòng tròn (quyết định 9), đo cùng ngày sau khi PR #389 chạy:** bộ slide bướm làm trên app thật và hai bộ vòng tuần hoàn nước đã lưu đều nhận đúng; sáu bộ đã lưu khác (vịnh Hạ Long, Điện Biên Phủ, Hai Bà Trưng, Bạch Đằng, sốt xuất huyết, Sơn Đoòng) không bị nhận nhầm. Làm mới năm bộ: bướm, ếch, PDCA, bốn mùa đều có vòng tròn đủ giai đoạn; quy trình xin nghỉ phép thì không, đúng như mong đợi. Đã xem ảnh cả năm bộ. Cách hỏi đầu tiên ("sau giai đoạn cuối có quay lại đầu không") bỏ sót vòng tuần hoàn nước 2/2 lần nên đã thay.

## 4. Giới hạn

- Người dùng nói rõ số trang mà bài chưa có trang liệt kê đủ giai đoạn thì vẫn không có vòng tròn (đã sửa ở ADR-249).
- Chu trình có hơn 5 giai đoạn không vẽ thành vòng tròn vì chữ quá nhỏ.
- Biểu tượng do model 9B chọn theo nghĩa của từng ý, có lúc chỉ gần đúng.
- Kiểu "Cổ điển" không có các phần mới này.

## 5. Quay lui

Hoàn lại commit rồi khởi động lại app. Không có dữ liệu nào phải chuyển đổi.
