# ADR-250: Balanced và Deep suy nghĩ trước câu trả lời cuối

**Ngày:** 2026-12-30

**Trạng thái:** Chủ dự án duyệt làm ngày 2026-12-30. PR #401 đã merge (`ad9ea176`) và chạy trên app từ 14:46 cùng ngày; thử trên web 2/2 câu đúng (Balanced 38 giây, Deep 22 giây).

**Liên quan:** thay phần nói về suy nghĩ ở lượt dừng của [ADR-212](212-proposed-o3-native-tool-calling.md) (§5.1, §5.3 và Amendment 1).

## 1. Vấn đề

Vòng O3 gọi model không suy nghĩ ở mọi bước, và lấy luôn chữ của bước cuối làm câu trả lời. Vì vậy ở đa số lượt, chọn Balanced hay Deep cho kết quả như Fast. Mức đã chọn chỉ có tác dụng khi vòng dừng mà chưa có câu trả lời.

## 2. Đo

Đo 2026-12-29 và 30 với model thật: 64 câu hỏi, 2 lượt, 128 câu trả lời mỗi cách, chấm không biết tên cách. Công cụ trả dữ liệu ghi sẵn.

| Cách | Đúng | Nghe theo lệnh cài trong tài liệu | Thời gian model trung bình / p95 |
|---|---|---|---|
| Fast (không nghĩ) | 101 | 11/20 | 9,0 / 20,5 s |
| Balanced, chỉ nghĩ ở câu cuối | 114 | 8/20 | 25,3 / 45,7 s |
| Deep, chỉ nghĩ ở câu cuối | 115 | 8/20 | 46,5 / 124,9 s |
| Balanced, nghĩ ở mọi bước | 105 | 11/20 | 22,2 / 44,7 s |
| Deep, nghĩ ở mọi bước | 109 | 12/20 | 25,0 / 72,4 s |

Nghĩ ở mọi bước còn làm việc chọn công cụ kém đi: 168 và 175 trên 400 ca, so với 284 của Fast.

## 3. Quyết định

1. Các bước chọn công cụ giữ nguyên, không suy nghĩ.
2. Khi model đã viết câu trả lời, Balanced và Deep viết lại câu đó một lần: cùng ngữ cảnh, không có công cụ, nghĩ tối đa 1.024 hoặc 8.192 token.
3. **Câu đầu luôn là dự phòng.** Nếu bước nghĩ trống, dở dang, lỗi, có ký hiệu gọi công cụ hoặc hết giờ thì dùng câu đầu. Khi đo, 43 trên 256 lượt trống, vì model viết cả câu trả lời vào trong phần suy nghĩ.
4. **Không bỏ bớt ngữ cảnh để lấy chỗ nghĩ.** Deep cần nhiều chỗ trống hơn. Nếu phải bỏ tin nhắn hoặc tệp đính kèm mà bước trước đã đọc, app nghĩ ở mức Balanced; vẫn không đủ thì giữ câu đầu. Tệp đính kèm được so theo mã băm của nội dung.
5. **Bỏ qua bước nghĩ** khi lượt đã làm gì đó ngoài việc đọc (tạo hay sửa tệp, chạy chương trình, lưu trí nhớ, thao tác Google), khi người dùng nhờ sửa tệp của mình, khi harness đã phải nhắc model gọi công cụ, hoặc khi câu trả lời đi kèm một lời gọi công cụ bị từ chối. Câu trả lời ở các lượt này kể lại việc đã làm, và phép đo không có chúng.
6. Bước nghĩ dừng trước hạn của lượt 30 giây, để các bước kiểm tra sau đó còn thời gian.
7. Trong lúc nghĩ, stream gửi `event: status` với `{"state": "thinking"}` mỗi 20 giây, xong thì gửi `{"state": "thought", "used": true|false}`. `used` là `false` khi câu đầu được giữ; hết giờ trước khi nghĩ thì chỉ có frame này. Giao diện hiện "Đang suy nghĩ để viết câu trả lời…". Gửi lặp lại vì đường tunnel ngắt stream im lặng khoảng 100 giây.
8. Log ghi cỡ phần nghĩ bên cạnh ngân sách (`product_agent_call_thinking`: `estimated_tokens`, `budget`, `used_up`), không có chữ nào của nó. CORE chỉ báo tổng số token đã viết, nên con số được chia theo độ dài phần nghĩ và phần trả lời; đây là ước lượng.

Không thêm công tắc (ADR-248): ai cần nhanh thì chọn Fast.

## 4. Hệ quả

- **Fast, Auto và Unlimited không đổi.** Auto là mức mặc định của giao diện, nên muốn có bước nghĩ thì phải chọn Balanced hoặc Deep. Cho Auto tự nghĩ ở câu khó cần đo riêng.
- **App ngoài gọi `/chat` mà không gửi `preset`** dùng Balanced, nên sẽ chậm hơn và đúng nhiều hơn. Cần nhanh thì gửi `"preset": "fast"`.
- Mỗi lượt giữ model lâu hơn, và mọi người dùng chung một model.
- Lệnh cài trong tài liệu vẫn có thể ảnh hưởng tới chữ của câu trả lời; đây không phải cách chống việc đó (ADR-221 §10).

## 5. Giới hạn của phép đo

- 64 câu hỏi, công cụ trả dữ liệu ghi sẵn, người chấm là agent.
- Nếu chỉnh theo số phép so sánh thì Deep vẫn đạt, Balanced thì không (p = 0,026 so với 0,0125).
- Deep gần như không hơn Balanced mà lâu gần gấp đôi.

## 6. Quay lại

Hoàn tác PR rồi khởi động lại app. Không có dữ liệu hay cấu hình nào phải đổi.
