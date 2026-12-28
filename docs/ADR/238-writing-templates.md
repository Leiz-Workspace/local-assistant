# ADR-238: Mẫu Word cho bài viết

**Ngày:** 2026-12-28

**Trạng thái:** Chủ dự án yêu cầu ngày 2026-12-28. Đã đo với model thật (§4). Đã bật 2026-12-28 20:56 (PR #386). Thử trên web: truyện ngắn chưa đạt, đổi cách viết ở ADR-240 §2.

**Liên quan:** ADR-232 (văn bản, đơn từ), ADR-236 (nhãn bản), ADR-237 (Excel), ADR-239 (PostgreSQL).

## 1. Vấn đề

Kho mẫu Word của ADR-232 chỉ có văn bản và đơn từ. Bài văn, giáo án, truyện, thơ được model tự lập kế hoạch như một báo cáo: có gạch đầu dòng, đề mục thừa, thơ sai số tiếng, truyện dài bị dồn vào một lượt nên chỉ được vài trang.

## 2. Quyết định

- **Mẫu là dữ liệu** trong `configs/writing_templates/`: khung phần, lời dặn khi viết, độ dài, kiểu trang, nhãn bản. App kiểm khi nạp.
- **Chọn mẫu bằng một câu hỏi đóng cho CORE.** Câu trả lời là mã một mẫu hoặc "khác". Câu hỏi cũng tách việc viết mới với việc chép lại chữ người dùng đã có; trường hợp sau đi theo cách cũ. Mẫu đơn từ của ADR-232 vẫn được xét trước, trừ khi yêu cầu nhắc tới bài viết (ví dụ "giáo án bài Đơn xin nghỉ học").
- **Ba cách viết:**
  - một lượt cho bài văn, giáo án, đề kiểm tra, bài phát biểu, kịch bản;
  - thơ: số tiếng mỗi câu bị ép ngay trong schema, harness kiểm vần và thanh rồi nêu đúng chỗ sai cho model sửa, tối đa 4 lần viết. Lục bát và song thất lục bát viết theo từng cặp câu: CORE viết nhiều câu đầu và câu sau, harness ghép các cặp đúng luật, CORE chọn cặp hay nhất;
  - truyện ngắn: nêu nhân vật và diễn biến trước, rồi mỗi việc trong diễn biến là một cảnh có ô riêng, thêm một ô cho đoạn kết;
  - truyện dài, tiểu thuyết, tiểu luận: lập đề cương trước, rồi viết từng chương; mỗi chương nhận đề cương và đoạn cuối chương trước. Tối đa 12 chương hoặc 700 giây một tệp.
- **Độ dài theo yêu cầu** (số chữ, trang, chương, khổ, câu), theo lớp của học sinh, hoặc theo mặc định của mẫu.
- **Mỗi ô có giới hạn.** Để một danh sách dài thì CORE kể đi kể lại một cảnh tới khi bị cắt. Chia ô theo cảnh, mục, chương và giới hạn độ dài một đoạn thì hết. Đoạn kể lại việc cũ bằng từ khác bị bỏ. Bộ lấy mẫu chống lặp (DRY) của llama.cpp đã thử và bỏ: truyện vẫn đi vòng, chỉ đổi từ, và chữ tiếng Việt bị sai.
- **Không trích nguyên văn khi phân tích tác phẩm.** CORE bịa câu thơ, câu văn. Bài nghị luận không được dùng ngoặc kép, trừ khi người dùng đưa sẵn đoạn trích.
- **Tính trước, chọn đáp án sau.** Câu trắc nghiệm phải có cách tính trước khi ghi chữ cái; phần này không in ra.
- **Không bịa dữ kiện.** Tên trường, tên giáo viên, tên tác giả chỉ được in khi người dùng nêu; chỗ còn lại để dấu chấm.
- **Harness nói thật về kết quả.** Câu trả lời ghi số chữ đếm từ tệp, số chương viết được, câu thơ còn sai luật, và phần bị rút ngắn so với yêu cầu.
- **Hỏng thì về cách cũ.** Model không trả lời được đúng khung thì tệp được lập như trước.
- **Trình bày:** Times New Roman, đề mục là Heading của Word, mục lục thật có số trang và liên kết.

## 3. Các mẫu (57, từ 2026-12-29 là 59)

| Nhóm | Số mẫu | Bản |
|---|---|---|
| Bài văn | 11 | cá nhân |
| Giáo án (THCS/THPT, tiểu học, mầm non, hoạt động trải nghiệm) | 4 | cả hai |
| Học tập (đề kiểm tra, phiếu bài tập, đề cương, tiểu luận, luận văn, đề cương luận văn…) | 8 | tùy mẫu |
| Truyện và văn xuôi | 14 | cá nhân |
| Thơ, câu đối | 12 | cá nhân |
| Lời nói, kịch bản, thư | 10 | tùy mẫu |

Khung giáo án trung học theo Phụ lục IV Công văn 5512/BGDĐT-GDTrH; tiểu học theo Phụ lục 3 Công văn 2345/BGDĐT-GDTH. Khung tiểu học được dựng từ trang hướng dẫn thuật lại, chưa đối chiếu với phụ lục gốc.

Hai mẫu luận văn có thêm trang riêng ở đầu và cuối (lời cam đoan, tóm tắt, tài liệu tham khảo), khai báo bằng `front` và `back`. Phần kết quả nghiên cứu và tài liệu tham khảo để trống cho người viết: model không được tự đặt số liệu khảo sát hay tên tài liệu.

## 4. Đo với model thật

- **Chọn mẫu:** 46/48 câu, khoảng 0,4 giây một câu. Hai câu lệch: "thơ tặng vợ" ra thơ tự do thay vì lục bát; "chương trình họp phụ huynh" ra kịch bản MC.
- **Thời gian viết:** bài văn, giáo án, thơ thường từ 2 đến 25 giây; truyện ngắn và lục bát từ 20 đến 110 giây; tiểu thuyết 3 đến 4 chương từ 84 đến 142 giây; tiểu luận từ 95 đến 129 giây.
- **Đề kiểm tra** sau khi bắt tính trước: Vật lý lớp 8 đúng 6/6 câu trắc nghiệm, Toán lớp 6 đúng 9/10.
- **Thơ:** năm chữ, bảy chữ, tám chữ, haiku và bát cú không còn lỗi luật trong các lượt thử; lục bát còn từ 1 đến 3 chỗ, câu trả lời nêu rõ chỗ sai.
- Mỗi loại chỉ thử vài lượt, nên các số này là mẫu nhỏ.

## 5. Giới hạn

- Truyện và thơ là bản nháp: đúng khung và luật, nhưng câu chữ còn sáo, có đoạn lặp ý, đôi khi lẫn một từ tiếng Anh. Đây là sức của model 9B.
- Kiến thức do model nhớ có thể sai (năm sáng tác, chi tiết tác phẩm, lịch sử, đáp án). Bài nghị luận, đề kiểm tra và giáo án có lời nhắc đối chiếu.
- Cảnh báo truyện thiếu đoạn kết dựa trên việc đoạn cuối có bị bỏ vì trùng hay không, không đánh giá được cái kết có hợp lý hay không.

## Bổ sung 2026-12-29: khóa luận, tiểu luận viết từng mục

Thêm nhóm `hoc_tap_nghien_cuu` (kho bài viết có 59 mẫu). Khóa luận thử lần đầu chỉ ra 2 trong 5 chương vì một chương vượt giới hạn độ dài của câu trả lời. Giới hạn số đoạn thì đủ 5 chương, nhưng model viết hết các mục vào mục đầu rồi chép lại ở mục sau.

- **Mỗi mục là một câu trả lời riêng.** Mục bị cắt được viết lại ngắn hơn, không làm dừng cả bài. Đoạn đã có ở mục trước bị bỏ.
- **Mục cần kết quả nghiên cứu mà người dùng chưa đưa** được đánh dấu ngay trong đề cương. Model chỉ viết mục đó sẽ trình bày gì, cần số liệu nào, đọc kết quả ra sao. Bản trước từng ghi "tương quan có ý nghĩa thống kê" khi chưa có khảo sát nào.
- Câu trả lời kể tên các mục còn chờ số liệu.
