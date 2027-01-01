# ADR-261: Model tự đặt tên hội thoại, nhánh nằm dưới hội thoại gốc

- Trạng thái: chạy trên app chính từ 2027-01-02 03:44 (PR #419); đã đo trên core và unrestricted
- Ngày: 2027-01-02
- Liên quan: ADR-203, ADR-255, ADR-258, ADR-260; `docs/AEVRA_WEB_UI_SPEC.md`

## 1. Vì sao

Tên hội thoại là 60 ký tự đầu của câu hỏi đầu tiên. Câu mở đầu bằng lời chào thành hội thoại tên "chào bạn", và tên dài bị cắt giữa từ. Nhánh tách ra tên "Nhánh của …" và nằm lẫn trong danh sách, không thấy nó thuộc hội thoại nào.

## 2. Đặt tên

1. **Lúc nào:** ngay sau câu trả lời đầu tiên. Trước đó, và khi không đặt được, hội thoại vẫn mang mấy chữ đầu như cũ; câu trả lời sau sẽ thử lại. Hội thoại mới chỉ có lời chào, cảm ơn, gọi thử hoặc hỏi "bạn là ai" thì chưa có gì để đặt tên, nên cũng chờ câu sau. Không có thông báo lỗi.
2. **Ai đặt:** model đang chạy, **cả core lẫn unrestricted**. Đây là một lượt gọi chỉ trả về chữ, không cần quyền công cụ, nên không có điều kiện nào theo profile.
3. **Model đọc gì:** cặp hỏi đáp đầu tiên và cặp mới nhất, mỗi tin chỉ lấy hai đầu, cùng tên tệp. Với nhánh: chỉ những gì nói từ lúc tách, kèm tên hội thoại gốc để không lặp lại.
4. **Model trả lời ba ô, theo thứ tự:** loại tin nhắn, yêu cầu viết lại một dòng cho đủ dấu, rồi mới tới tên. Viết lại trước giúp câu gõ không dấu ra tên có dấu.
5. **Kiểm tra tên:** một dòng, dưới 70 ký tự, không có số lạ. Tên không đạt thì lấy dòng yêu cầu đã viết lại, nếu dòng đó đạt. Chữ Hán, Nga… chỉ được dùng khi người dùng đã viết hoặc đã hỏi về thứ tiếng đó.
6. **Người luôn đi trước:** đặt tên là việc nền (ADR-258). Tin nhắn mới của bất kỳ ai sẽ ngắt nó, rồi nó tự làm lại. Trang chờ tối đa 60 giây. CORE đang nhường GPU hoặc đang có phép đo thì không hỏi.
7. **Tên bạn tự đặt không bao giờ bị thay.** Trang nhận ra tên tạm bằng cách so với câu hỏi đầu, không lưu thêm dấu nào. Nhờ vậy hội thoại cũ cũng được đặt tên khi bạn chat tiếp trong đó. Việc ghi tên kiểm tra lại tên cũ trong cùng một giao dịch.
8. **Riêng tư:** `POST /api/v1/harness/titles` không lưu gì. Log chỉ có mã và số đếm. Khóa API không gọi được route này.

## 3. Nhánh

Mỗi nhánh đã lưu `forkedFrom` từ trước, nên nhánh cũ cũng được xếp đúng.

- Nhánh nằm thụt vào dưới hội thoại gốc; nhánh của nhánh cũng vậy. Mũi tên sau tên dùng để thu gọn hoặc mở ra, và trình duyệt nhớ lựa chọn đó.
- Cả nhóm đứng ở vị trí của hội thoại mới nhất trong nhóm. Mở một nhánh đang bị thu gọn thì nhóm tự mở ra.
- Nhánh được ghim, hoặc có hội thoại gốc đã xóa, đứng riêng. Khi tìm kiếm, danh sách phẳng như cũ.
- Xuất rồi nhập lại tệp JSON vẫn giữ quan hệ này.

## 4. Đo

60 hội thoại ngắn, gọi model thật qua đúng mã của app, ngày 2027-01-02, mỗi lúc một câu. Hai model dùng chung một bộ câu và một câu lệnh, mỗi model chạy một lượt:

| Loại | core | unrestricted |
|---|---|---|
| Chỉ chào, cảm ơn, gọi thử, hỏi "bạn là ai": để chưa đặt tên | 10/10 | 10/10 |
| Có nội dung: tên đúng, đủ dấu, đúng thứ tiếng | 45/50 | 45/50 |
| Trong 60 câu trên, 12 câu chỉ dùng sau khi đã chốt câu lệnh (1 câu chỉ chào) | 10/12 | 11/12 |
| Thời gian đặt một tên: thường / lâu nhất | 0,7 / 1,1 giây | 0,9 / 3,7 giây |

Tên chưa đạt:

- **Câu gõ không dấu:** core 2 tên ("Thu tục", "vỡ nước" thay cho "vô nước"), unrestricted 3 tên ("Gia thuê nhà", "vo nước", "Thu tục").
- **Câu tiếng Anh ra tên tiếng Việt:** core 3 trên 5 câu, unrestricted 2 trên 5. Ở cả hai model, một trong số đó là nhánh của hội thoại tên tiếng Việt.

Người viết chấm bằng mắt. Câu trả lời trong bộ đo là câu soạn sẵn, không phải của model. Câu lệnh được chỉnh trên unrestricted. Lượt đo unrestricted chạy khi phiên khác cũng dùng model, nên không so được thời gian giữa hai model.

## 5. Giới hạn

- Câu hỏi tiếng Anh hay ra tên tiếng Việt, nhất là trên core.
- Hội thoại chỉ có clip (`/video`) giữ mấy chữ đầu cho tới câu trả lời bằng chữ đầu tiên.
- Trang của dự án vẫn liệt kê phẳng.
- CLI không lưu hội thoại nên không có tên.

## 6. Quay lui

Gỡ bản mã là đủ. Tên đã đặt vẫn là tên bình thường; `forkedFrom` có từ trước và bản cũ bỏ qua nó.
