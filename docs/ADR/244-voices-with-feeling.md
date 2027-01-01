# ADR-244: Giọng có nhấn nhá trong clip hội thoại

**Ngày:** 2026-12-29

**Trạng thái:** Chủ dự án duyệt nối ngày 2026-12-29. Đã bật trên máy chủ ngày 2026-12-29 (PR #390). Công tắc riêng đã bỏ (ADR-248): giọng này đi theo `ASSISTANT_VIDEO_GENERATION_ENABLED` và cần đủ tệp model. Chủ dự án nghe hai bản cùng lời thoại rồi chọn bản mới.

**Liên quan:** ADR-235 (clip có lời thoại), ADR-245 (khẩu hình), ADR-226 §16 (kho model).

## 1. Vấn đề

Chủ dự án nghe clip hội thoại ngày 2026-12-29 và nhận xét lời nói không nhấn nhá, dễ nhận ra là máy đọc. Model đọc hiện có (VieNeu-TTS) không nhận chỉ dẫn về cách nói.

## 2. Quyết định

- **Model:** VoxCPM2, bản GGUF q8 của audio.cpp (2,96 GB, Apache-2.0), ghim trong `configs/voice-model-voxcpm2.json`. Chạy bằng audio.cpp đã ghim, chỉ dùng CPU. Mỗi lần chạy kiểm chương trình bằng SHA-256 và tệp GGUF bằng kích thước; SHA-256 của GGUF ghi trong cấu hình.
- **Hai bước.** Model đọc cũ đọc mọi câu bằng giọng có sẵn. VoxCPM2 nghe bản đọc ấy làm mẫu giọng rồi nói lại từng câu theo ghi chú cách nói.
- **Ghi chú cách nói do CORE viết** cùng lúc với kịch bản: cảm xúc, cao độ, nhịp, mỗi câu một khác. Khi không có giọng này, CORE không bị hỏi ghi chú này và lời gọi soạn kịch bản giữ như trước.
- **Mẫu giọng chỉ là giọng tổng hợp của Aevra:** một câu cố định và các câu của chính nhân vật, tối đa 12 giây. Mã không có đường nào đưa tệp ghi âm của người dùng vào, nên không bắt chước giọng người thật.
- **Hỏng thì dùng bản đọc cũ.** Câu nào dài hoặc ngắn bất thường (ngoài 0,55 đến 1,9 lần bản đọc cũ) giữ bản cũ. Thiếu tệp, thiếu RAM, quá giờ thì cả clip giữ bản cũ.
- **Chỉ dùng cho clip hội thoại.** Đọc văn bản và trò chuyện bằng giọng nói không đổi.
- **Cách ly:** không mạng, không GPU, chỉ đọc được model và câu thoại, chỉ ghi được thư mục của lần chạy, thư mục ấy luôn được xóa.

## 3. Kết quả thử khi phát triển

Cùng các câu tiếng Việt, đọc bằng CPU:

| | Giọng đang dùng | VoxCPM2 theo mẫu giọng Aevra |
|---|---|---|
| Khoảng cao độ trong câu | 11,0 nửa cung | 12,4 nửa cung |
| Lỗi chữ khi cho máy nghe lại | 6,2% | 2,1% |
| Thời gian mỗi câu | nhanh hơn | khoảng 8,6 giây |

Chạy trọn bằng mã của Aevra, cạnh CORE (2026-12-29): CORE viết bốn câu thoại với bốn ghi chú khác nhau, model cũ đọc mất 8 giây, VoxCPM2 nói lại mất 37 giây, cả bốn câu đều nhận được. RAM dùng thêm cao nhất khoảng 3,8 GiB.

Khi không có mẫu giọng, VoxCPM2 đổi giọng giữa các câu, nên luôn phải kèm mẫu.

## 4. Giới hạn

- Thêm khoảng 9 giây cho mỗi câu thoại, trước thẻ duyệt, khi chat vẫn chạy.
- Câu nói lại có thể dài hơn bản đọc thường. Nếu vì thế clip vượt độ dài cho phép thì dùng lại bản đọc thường (ADR-245 §2).
- Ghi chú cách nói bị hỏng hoặc quá dài không làm hỏng kịch bản: máy chủ dùng ghi chú mặc định.
- Cần 8 GiB RAM trống; không đủ thì dùng bản đọc cũ.
- Bộ câu thử nhỏ. Độ tự nhiên là đánh giá bằng tai của chủ dự án.

## 5. Gỡ bỏ

Không còn công tắc riêng (ADR-248); quay lui bằng cách hoàn lại commit rồi khởi động lại stack. Không có dữ liệu nào phải chuyển đổi.
