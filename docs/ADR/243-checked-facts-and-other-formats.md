# ADR-243: Tra web khi soạn tệp, soát xưng hô, tải nhiều định dạng, PivotTable

**Ngày:** 2026-12-29

**Trạng thái:** Đã làm trên nhánh `feat/checked-facts`, chưa bật.

**Liên quan:** ADR-203 (tạo tệp), ADR-233 (phối hợp công cụ), ADR-237 (mẫu Excel), ADR-238 (bài viết, truyện), ADR-242 (khung slide)

## 1. Vấn đề

Chủ dự án hỏi bốn việc sau khi có kho mẫu:

1. Truyện sai xưng hô: anh 17 tuổi gọi em gái 9 tuổi là "chị Na".
2. Bài viết sai kiến thức dù app có sẵn công cụ tra web: Hoàng Hoa Thám thành người của phong trào Cần Vương, Lão Hạc "từng giàu có".
3. Tệp chỉ tải được một định dạng; bảng tổng hợp chỉ là công thức, không phải PivotTable.
4. Mức Balanced, Deep trên giao diện có làm tệp đúng hơn Fast không.

## 2. Quyết định

1. **Tệp vẫn soạn ở mức Fast, dù giao diện chọn mức nào.** Đã nối thử cả ba mức vào bước soạn tệp rồi đo (mục 3): suy luận lâu hơn không làm tệp đáng tin hơn mà chậm hơn nhiều lần. Mã nối thử không vào bản này. Trang cài đặt nói rõ điều đó.
2. **Tra trước khi viết.** Một câu hỏi đóng cho CORE: tệp này có nêu sự thật mà người dùng chưa cho không, thuộc bài Wikipedia tiếng Việt nào, cần tìm thêm gì. Có thì app mở nhiều nhất hai bài và tìm nhiều nhất hai lượt, đưa cho bước viết. Đơn, hợp đồng, biên bản, truyện, thơ không tra. Áp dụng cho bài viết và slide.
3. **Đối chiếu sau khi viết.** CORE đọc lại bài cùng các trang đã mở và chỉ ra câu sai. App chỉ nhận một chỗ sửa khi đủ bốn điều: câu sai có nguyên văn trong bài; lời làm bằng chứng có nguyên văn trong trang; số mới lấy từ bằng chứng; câu sửa giữ ít nhất 60% số chữ. Câu sửa rỗng bị từ chối: khi đo, app từng xóa mất diện tích và số đảo đúng của vịnh Hạ Long.
4. **Câu trả lời nêu nguồn** kèm liên kết, số chỗ đã sửa, và phần chưa đối chiếu được.
5. **Riêng tư:** câu tìm không được chứa số điện thoại, email, liên kết; CORE được dặn không đưa tên riêng, địa chỉ, số tiền của người dùng vào câu tìm.
6. **Xưng hô được định ở dàn ý, không sửa sau.** Dàn ý có giới tính, tuổi, tên người kể. App lập sẵn mọi cặp nhân vật, CORE chỉ chọn cho mỗi người một từ trong các từ hợp giới tính và khoảng cách tuổi, nên hai chiều luôn khớp. Quan hệ mẹ chồng, bố mẹ, ông bà do chính CORE nêu thì app định từ. Các cặp được nhắc lại ở cuối câu lệnh của từng cảnh. App còn giữ đúng danh xưng người dùng viết ("ông Bảy"), đòi đủ người được nêu tên, tách hai người bị gộp làm một, và không cho đàn ông mang danh xưng "cô". Bước soát từng câu thoại sau khi viết đã làm thử rồi bỏ: CORE đoán sai người nói, trong khoảng 24 chỗ sửa ở năm truyện chỉ chừng 4 chỗ đúng hơn, hơn 10 chỗ làm hỏng câu đúng.
7. **Tải về định dạng khác:** Excel ra CSV (nhiều trang thì một tệp ZIP) và PDF; Word, slide ra PDF; các cặp khác theo danh sách có sẵn. Tệp đổi lúc bấm tải, trong khung cách ly có sẵn, không lưu thêm.
8. **PivotTable gốc của Excel** trong mẫu "Bảng tổng hợp hai chiều". App tự cộng và ghi sẵn số vào ô, nên bản xem trước và bản in vẫn có số; Excel dựng lại bảng khi mở, người dùng kéo thả được. Không dùng VBA.
9. **Một người trả nhiều khoản:** ô "Đã trả trước" nhận nhiều số, app cộng.
10. **Nhiều khoản gửi tiết kiệm:** thêm mẫu có lãi suất, kỳ hạn riêng cho từng khoản. Thêm mẫu lương theo ngày công, vì khi chưa có mẫu, CORE tự lập bảng và trừ tiền ứng hai lần. Kho Excel còn 167 mẫu.
11. **Số 0 cho kỳ chưa biết** không vào biểu đồ slide. Tổng tính được từ số người dùng cho không bị gọi là "tự đặt".

12. **Số lượng không lấy từ số tiền.** "30 nghìn một ly" không còn thành 30 ly; "bán 120 triệu" không còn thành 120.000.000 sản phẩm. Khi hai khoản tiền trở lên không có ô, app thử mẫu thứ hai.
13. **Số điện thoại trên slide chỉ lấy từ lời người dùng**, nếu không thì để "……". Khi cho lấy từ trang web, slide của một khu phố có số máy của bệnh viện ở tỉnh khác.

## 3. Đo

Đo ngày 2026-12-29 trên máy này, CORE Qwen3.5-9B, từ bản sao cố định của mã, không giới hạn thời gian ở lượt so mức. Mỗi yêu cầu chạy một lần, người đọc chấm, nên đây là so sánh nhỏ, không phải tỷ lệ lỗi. "Bản cũ" là bản đang chạy (PR #387).

| Yêu cầu | Bản cũ Fast | Bản cũ Balanced | Bản cũ Deep | Bản này |
| --- | --- | --- | --- | --- |
| Bài viết (3) | 14–34 giây, sai kiến thức | 20–42 giây, sai kiến thức | 80–117 giây, sai nặng nhất | 29–60 giây, phần lớn đúng |
| Slide (4) | 23–39 giây | 34–46 giây | 105–138 giây | 37–64 giây |
| Biểu mẫu Word (4) | 7–34 giây | 20–55 giây, bỏ sót tiền cọc, tự đặt thời hạn | 99–148 giây, điều khoản sơ sài | 7–34 giây |
| Excel (5) | 9–22 giây, 2 bảng đúng, 2 sai hoặc thiếu, 1 không có mẫu hợp | 20–94 giây, 1 bảng đúng, 4 sai hoặc trống | 59–135 giây, 2 bảng đúng, 2 sai hoặc thiếu, 1 không có mẫu hợp | 9–28 giây, cả 5 bảng đúng số |
| Truyện | 55–61 giây | 112–126 giây, ngắn, lặp | mới thử một truyện: quá 400 giây, không ra tệp, chưa rõ nguyên nhân | 46–78 giây |

- **Vì sao nghĩ lâu hơn không giúp** (đo thêm trên ba câu Excel, đổi riêng từng yếu tố):
  - Balanced có 1.024 token để nghĩ; 18/20 lượt chạm trần và bị cắt, phần lớn dùng để chép lại đề.
  - Model làm thay phép tính của app. Câu công nợ "mua 15 triệu, trả 9 triệu": Fast chép 15 và 9, đúng 4/4; Balanced tự trừ còn 6 rồi công thức trừ thêm lần nữa, đúng 1/4.
  - Độ ngẫu nhiên không giải thích được: Fast ở nhiệt độ 0,6 vẫn đúng câu công nợ 3/3, Balanced ở nhiệt độ 0 vẫn sai.
  - Có chỗ Balanced hơn: cộng đúng hai khoản của một người 4/4 (Fast 1/4), nhưng lại bỏ mất số người chia, nên cả hai mức đều chia sai. Bản này để app cộng.
  - Phép đo này không nói gì về câu trả lời trong chat.
- Bản này đo thêm: 9/9 bảng Excel đúng số (thêm lương công nhật, dự toán liên hoan, trả góp, bảng tổng hợp hai chiều).
- Bảy truyện trên bản cuối: cả bảy có cặp xưng hô đúng từ dàn ý. Lời thoại sạch ở ba truyện; bốn truyện còn vài câu lẫn, nhiều nhất là truyện mẹ chồng – nàng dâu và truyện bà – cháu.
- Bài viết và slide vẫn có lỗi tùy lượt: "Hạ Long cách Hà Nội về phía tây" được sửa ở hai lượt và lọt ở lượt cuối.
- Câu hỏi "có cần tra web không": 20/20 yêu cầu thử (18/20 trước khi hỏi chủ đề trước).


## 4. Giới hạn

- App chỉ đúng tới mức của trang đã đọc. Bảng nhiều cột trên web khi thành chữ dễ bị model ghép nhầm hàng: bảng so sánh lực lượng ở slide Điện Biên Phủ sai như vậy.
- Bước đối chiếu là phán đoán của model 9B, vẫn bỏ sót lỗi. Cần người đọc lại bài trước khi nộp.
- Truyện vẫn là bản nháp: còn lặp ý, lặp đồ vật giữa các cảnh; vài câu vẫn lẫn "con" với "cháu", "chị" với "em", và người không có trong dàn ý thì không được giữ xưng hô.
- Khi không tra được web, bài viết từ trí nhớ như trước.
- PivotTable đã mở bằng LibreOffice, nhận đúng là bảng tổng hợp gốc và cộng đúng; chưa mở bằng Microsoft Excel.

## 5. Quay lui

Tắt tra web chung (`ASSISTANT_WEB_SEARCH_ENABLED=0`) thì bước tra và đối chiếu tự tắt. Các phần còn lại: hoàn lại commit rồi khởi động lại app.
