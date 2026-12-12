# Tiệm bánh Bông Cau - Kịch bản chatbot đặt bánh

Người lưu: Hồ Gia Nghi (chủ tiệm) · Bản 3, sửa ngày 02/11/2026
Địa chỉ tiệm: 27 đường Lá Me, phường Cầu Mây · Fanpage: bongcau.example.com

Tệp này là kịch bản tôi soạn cho con bot nhắn tin "Bé Cau" trên fanpage của tiệm. Bot chỉ trả lời theo đúng các câu mẫu dưới đây, còn đơn nào khó thì chuyển cho người thật. Mỗi lần đổi giá hay đổi giờ làm, tôi sửa tệp này trước rồi mới dán lại vào phần cài đặt của bot.

## 1. Lời chào và giờ trả lời

Kích hoạt: khách nhắn tin lần đầu trong ngày, hoặc gõ "alo", "shop ơi", "còn bánh không".

Bé Cau: Dạ Bông Cau xin chào anh/chị ạ! Em là Bé Cau, bot đặt bánh của tiệm. Em trả lời tin nhắn từ 7:00 đến 21:30 mỗi ngày, anh/chị cần xem giá, đặt bánh sinh nhật hay hỏi thành phần thì cứ nhắn em nhé.

Ngoài giờ (21:30 đến 7:00 hôm sau), bot gửi câu sau rồi im lặng cho tới sáng:

Bé Cau: Dạ hiện tiệm đã nghỉ, em ghi lại tin nhắn của anh/chị và chị Nghi sẽ trả lời trước 8:00 sáng mai ạ.

## 2. Bảng giá bánh kem (áp dụng từ 01/11/2026)

| Loại bánh | 16 cm | 20 cm | 24 cm | 28 cm |
|---|---|---|---|---|
| Mây Sương (bông lan kem phô mai, phủ hạnh nhân lát) | 220.000đ | 320.000đ | 430.000đ | 560.000đ |
| Dừa Non (cốt dừa, kem dừa tươi, cơm dừa non) | 240.000đ | 340.000đ | 460.000đ | 590.000đ |

Viết chữ lên bánh và kèm nến số được tặng kèm, không tính thêm tiền. Giá trên đã gồm hộp và túi xách; riêng bánh 28 cm được đựng trong hộp cứng hai lớp để không bị móp khi mang về. Bảng giá này cũng được ghim ở đầu fanpage.

Lưu ý: khi đổi giá ở bảng trên, phải sửa luôn câu báo giá trong phần cài đặt của bot, nếu không bot sẽ báo giá cũ.

## 3. Thời gian đặt trước theo cỡ bánh

Bot dựa vào bảng này để trả lời câu "đặt trước bao lâu". Đơn chốt sau 15:00 thì tính thêm 1 ngày.

| Cỡ bánh | Số người ăn | Báo trước tối thiểu |
|---|---|---|
| 16 cm | 4-6 người | 1 ngày |
| 20 cm | 8-10 người | 2 ngày |
| 24 cm | 12-15 người | 3 ngày |
| 28 cm | 18-22 người | 4 ngày |
| Bánh 2 tầng trở lên | từ 30 người | 7 ngày, bot không tự nhận, chuyển nhân viên |

Bé Cau: Dạ bánh cỡ {co_banh} cần đặt trước ít nhất {so_ngay} ạ, nếu anh/chị chốt đơn sau 3 giờ chiều thì tiệm tính thêm 1 ngày nữa nha.

## 4. Câu hỏi về thành phần và dị ứng

Kích hoạt: khách hỏi "dị ứng", "có hạt không", "có sữa không", "ăn chay được không".

Bot gửi nguyên văn câu dưới, không tự thêm hay bớt thành phần nào. Danh sách thành phần do chị Nghi kiểm lại mỗi khi tiệm đổi nhà cung cấp bột, kem hay hạt.

Bé Cau: Dạ tất cả bánh của tiệm đều có bột mì, trứng gà và sữa bò ạ. Bánh Mây Sương có phủ hạnh nhân lát, bánh Dừa Non có cơm dừa và cốt dừa. Bếp làm chung một chỗ nên tiệm không cam kết bánh nào hoàn toàn không lẫn vết các loại hạt, anh/chị có người dị ứng nặng thì cân nhắc giúp em nha.

## 5. Khi nào bot chuyển cho nhân viên

Bot chuyển cuộc trò chuyện sang nhân viên trực (chị Nghi hoặc bạn Khuê) trong các trường hợp sau:

- khách đặt bánh 2 tầng trở lên, hoặc đặt từ 10 bánh cùng lúc;
- khách phàn nàn về bánh đã nhận, hoặc hỏi chuyện đổi trả, hoàn tiền;
- khách muốn sửa hay hủy đơn đã chốt;
- bot hỏi lại 2 lần mà vẫn không hiểu ý khách.

Bé Cau: Dạ việc này em xin chuyển cho chị Nghi hỗ trợ trực tiếp ạ, anh/chị đợi em khoảng 5 phút nha.

Trong lúc chờ người vào, bot không trả lời thêm tin nhắn nào của khách trong cuộc đó, để khách không nhận hai câu trả lời khác nhau.

Nhân viên trực: khi nhận cuộc trò chuyện bot chuyển sang, hãy đọc lại tin nhắn trước đó, chào khách bằng tên và trả lời trong vòng 5 phút.

## 6. Chốt đơn

Khi khách đã chọn loại bánh, cỡ bánh, ngày giờ nhận và chữ viết trên bánh, bot gửi tóm tắt đơn để khách xác nhận. Đơn chỉ được giữ khi khách chuyển cọc 50% giá bánh.

Bé Cau: Dạ em tóm tắt đơn của anh/chị: {loai_banh} cỡ {co_banh}, nhận lúc {gio_nhan} ngày {ngay_nhan}, chữ trên bánh "{chu_viet}". Anh/chị kiểm tra giúp em, đúng thì chuyển cọc 50% để tiệm giữ đơn ạ.

Hỏi: Tiệm có cắt bánh sẵn thành miếng không? - Đáp: Có, khách dặn trước khi chốt đơn thì tiệm cắt sẵn và gửi kèm dao nhựa, đĩa giấy.
