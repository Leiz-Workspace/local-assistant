# ADR-240: Dữ kiện không khớp mẫu, và câu trả lời do app viết từ tệp

- **Trạng thái:** đang chạy trong app từ 2026-12-29 (PR #387, `b1df0bf9`)
- **Ngày:** 2026-12-28
- **Liên quan:** ADR-237 (mẫu Excel), ADR-238 (bài viết), ADR-203 §34–§42 (câu trả lời về tệp)

## 1. Vấn đề

Thử 7 câu trên web với bản `0f979d89`: cả 7 đều ra tệp, nhưng

| Câu | Lỗi |
|---|---|
| Phòng trọ, "nước 100 nghìn mỗi phòng" | thành giá một m³, tiền nước bằng 0; tên phòng để trống |
| Vay 800 triệu "bắt đầu từ 01/01/2027" | bỏ mất ngày, không báo |
| Chi tiêu gia đình, "thu nhập 25 triệu" | vào dòng "Lương chồng"; cột chênh lệch âm khi chưa nhập thực tế |
| Kết quả kinh doanh "cho công ty nhỏ" | "công ty nhỏ" thành tên đơn vị |
| Truyện ngắn | 587 chữ, cảnh sau chép cảnh trước, không có kết |
| Câu trả lời trong chat | kể cột ngày không có trong tệp; nói phần giáo án đã viết là còn trống |

**Gốc chung:** CORE chỉ có các ô của mẫu để ghi, nên dữ kiện lạc bị nhét vào ô gần giống hoặc bỏ. Harness chỉ kiểm số tiền có nằm *đâu đó* trong bảng. Câu trả lời thì do model kể lại, không đọc từ tệp.

## 2. Quyết định

1. **Ô `left`.** Câu trả lời điền mẫu mở đầu bằng danh sách dữ kiện không có ô nào dành cho nó, chép nguyên lời người dùng. Harness bỏ mục không có trong lời người dùng. Các mục này được ghi thành một dòng dưới bảng (trừ biểu theo mẫu luật định) và được nêu trong câu trả lời.
2. **Đơn vị của giá.** Ô giá khai báo đơn vị (`per`). Người dùng nêu giá cho đơn vị khác thì harness chuyển sang ô có đơn vị đó, không có thì đưa vào `left`.
3. **Ngày bị bỏ** được hỏi lại một lần như số tiền bị bỏ (`lost_days`); vẫn thiếu thì câu trả lời nói rõ.
4. **Ô còn thiếu ở mẫu:** tiền nước khoán theo phòng, theo người và số người; ngày bắt đầu và ngày trả ở ba mẫu vay, gửi; dòng thu nhập không gắn với chồng hay vợ; chênh lệch chỉ hiện khi đã nhập thực tế; phòng chưa có tên thì đánh số.
5. **So bảng với lời người dùng.** Sau khi điền, CORE nhận bảng đã điền và lời người dùng, liệt kê từng dữ kiện: đúng chỗ, sai chỗ hay không có. Harness giữ lại kết quả nào kiểm được (chữ có trong lời người dùng, số hoặc tên thật sự không có trong bảng); nghi "sai chỗ" được hỏi lại riêng một câu. Còn thiếu hoặc sai chỗ thì điền lại một lần, sau đó nêu trong câu trả lời. Yêu cầu dài hơn 1.500 ký tự không qua bước này.
6. **Harness tự kiểm những gì không cần model:** tên riêng không có ở đâu trong bảng; dòng có số mà không có tên; nhãn ô bị chép làm giá trị; số tiền dưới 1.000 mà người dùng không gọi là tiền; "giao 05/01" nằm ở cột "Ngày đặt"; "giá 310 nghìn" nằm ở cột tổng hoặc trong ghi chú.
7. **Đổi mẫu khi mẫu không hợp.** Bảng chứa ít dữ kiện hơn phần bỏ lại, hoặc số liệu chỉ nằm trong ghi chú, thì chọn lại một lần không có mẫu đó; vẫn không hợp thì về cách cũ (model tự lập bảng).
8. **Truyện một lượt viết từng cảnh**, mỗi cảnh một lần hỏi. Dàn ý có trước: người kể, tên và cách gọi cố định của từng nhân vật, cách xưng hô của từng cặp, việc của từng cảnh. Mỗi cảnh chỉ thấy dàn ý và 90 chữ cuối của phần đã viết, nên không còn gì để chép. Harness bỏ câu lặp nguyên văn, lời nói lặp vòng và chữ của dàn ý.
9. **Câu trả lời về tệp từ mẫu do app viết** (`file_answers`), đọc từ chính các giá trị đã ghi. Chỉ dùng khi mọi bước của lượt đều tạo tệp từ mẫu; các lượt khác vẫn do model trả lời.
10. **App tự tính kết quả công thức** (`sheet_values`) để nêu tổng ngay trong chat. Bộ đọc chỉ hiểu các hàm mà mẫu dùng; gặp hàm khác (hiện chỉ `IRR`) thì không nêu số nào.
11. **Câu hỏi kèm theo** ("còn dư bao nhiêu", "cuối kỳ được bao nhiêu") được CORE trả lời riêng một câu, chỉ từ bảng và các kết quả trên. Câu trả lời có con số không nằm trong đó thì bị bỏ; phần kết quả do app viết vẫn còn.
12. **Dữ kiện phụ có con số** ("phí hồ sơ 2 triệu") không còn làm bỏ mẫu; chỉ thiếu cột, dòng hoặc tỷ lệ phần trăm mới về cách cũ.
13. **Giá cho một và số lượng.** "50 nghìn mỗi ca" với "10 ca" là 500.000 đồng, ghi vào cột tiền của đúng người. Số ca không được nằm ở cột ngày công. Đơn vị mà mẫu tự tính (phòng, số điện) thì không áp dụng.
14. **Đơn vị nói một lần cho cả dãy:** "lần lượt 10, 12, 15 và 20 triệu" là bốn số tiền triệu.
15. **Mã mẫu phải đúng nghĩa,** vì CORE trả lời bằng mã. `bang-luong` nay là bảng lương thường; bản có bảo hiểm và thuế là `bang-luong-bao-hiem-thue`. PostgreSQL tự bỏ mã cũ khi app khởi động.
16. **Sửa mẫu:** gửi tiết kiệm một lần tính lãi trên số gốc, nhận cuối kỳ (trước đây luôn nhập gốc hằng tháng); chia tiền nhóm tính cả người chưa có tên, tách cột nhận lại và đóng thêm; hợp đồng có cột thời hạn và bảo hành; phòng trọ tính được khi không có tiền phòng; công tác phí không ghi số lượng thì tính là một. Dòng có đơn giá mà thiếu số lượng được nêu là chưa có trong tổng.
17. **Vẽ biểu đồ theo yêu cầu cho mẫu chưa có biểu đồ** (`sheet_charts`). Trước đây 140 mẫu không có biểu đồ, người dùng xin thì mất cả mẫu. Nay CORE trả một câu hỏi đóng: loại biểu đồ, cột tên, cột số, phần nào của bảng. Harness vẽ từ ô, chỉ đưa ra các cột đã có dữ liệu, không đưa dòng tổng vào biểu đồ. Không vẽ được thì về cách cũ.
18. **Tỷ lệ có cột riêng không phải là thiếu** ("hoa hồng 5%" vào "Tỷ lệ hoa hồng"). Thương số ("Chi phí một đơn") không còn bị báo là chưa có trong tổng.
19. **Ngân sách gia đình** có dòng riêng cho lương chồng và lương vợ. Tên của một dòng bị cắt khỏi ô tiêu đề ("Đám cưới gia đình chú Tám" còn "Đám cưới").
20. **Câu trả lời kèm** chỉ giữ các câu có số, và không xuất hiện khi điều được "hỏi" thật ra là xin biểu đồ.
21. **In biểu đồ:** biểu đồ sắp bị cắt giữa hai trang thì sang trang mới.
22. **Truyện:** dàn ý ghi thêm chi tiết cố định của đồ vật và mọi cảnh đều thấy; người trong yêu cầu phải có mặt đúng nam nữ, tuổi, nghề. Đoạn bị cắt vì chạm giới hạn được nối lại hoặc lùi về câu trọn; lời đối đáp dồn một dòng được tách.

## 3. Đo

Đo với CORE thật ngày 2026-12-28, trên mã của nhánh.

| Phép đo | Kết quả |
|---|---|
| Chọn mẫu, 123 câu có đáp án | 121 đúng. Trước khi đổi mã mẫu lương: 117. Hai câu sai đều tự nêu các cột và đáng lẽ không dùng mẫu |
| 24 câu cố ý lệch mẫu | cả 24 ra tệp từ mẫu. Lượt đo cuối còn 4 câu sai tiền (hai câu phòng trọ, phí hồ sơ, công tác phí); đã sửa và đo lại 4 câu đó: đúng |
| 14 câu mới chưa dùng để sửa | lần đầu 13 ra tệp từ mẫu, 3 sai hoặc thiếu tiền (chia tiền, phòng trọ, tiết kiệm), 1 báo thiếu nhầm; sau khi sửa: không còn câu nào sai tiền |
| 32 câu dự toán, báo giá và bảng cũ | 19 câu dự toán, báo giá vẫn đi đường của ADR-233; câu đòi "dự phòng 10%", "VAT 8%" không bị ép vào mẫu |
| 8 lượt chat đầy đủ | 7 lượt xin tệp đều có tệp; câu trả lời khớp với tệp |
| Kết quả công thức, 157 mẫu trống và có dữ liệu | 314 tệp: 8.841 ô khớp LibreOffice, 0 ô lệch, 2 ô `IRR` không đọc; không ô nào báo lỗi |
| Truyện ngắn | 1.947 đến 2.252 chữ ở các lượt trước, 1.978 chữ ở lượt cuối (trước khi sửa: 587), 50 đến 69 giây |

Đã thử và không dùng, vì không hơn: chọn mẫu bằng hai câu hỏi (114/116 so với 113/116, chậm gấp gần năm lần, làm hỏng hai câu đang đúng); câu dặn "chọn mẫu đơn giản hơn" (113/116); cách hỏi khác về phần mẫu còn thiếu (bỏ sót các cột người dùng đòi); để model tự soát mâu thuẫn trong truyện (4 đề xuất, không cái nào dùng được: viết lại cả đoạn, đổi chỗ đang đúng).


## 4. Giới hạn

- Mỗi tệp Excel mất thêm một hoặc vài câu hỏi cho CORE. Câu ngắn thường từ 4 đến 30 giây.
- Bước so bảng là phán đoán của model: có thể bỏ sót một dữ kiện sai chỗ mà harness không kiểm được. Ví dụ đã gặp: ngày họp lớp nằm ở ô "Hạn đóng".
- Câu trả lời cho câu hỏi kèm theo do model viết: số được kiểm, còn câu chữ có thể vụng.
- Không dùng macro (VBA). Bảng tổng hợp hai chiều là công thức `SUMIFS`, không phải PivotTable gốc (ADR-237 §3).
- Truyện là bản nháp. Mạch truyện liền hơn trước, nhưng model 9B vẫn có chỗ đổi xưng hô, sai chính tả, tả cảnh sáo và tình tiết chưa khớp.
- Biểu theo Thông tư 99/2025, 152/2025 và khung giáo án tiểu học vẫn chưa đối chiếu với phụ lục gốc.

## 5. Quay lui

Hoàn lại commit của PR và khởi động lại app. Không đổi lược đồ cơ sở dữ liệu; bản chép mẫu trong PostgreSQL tự cập nhật theo tệp JSON khi khởi động.
