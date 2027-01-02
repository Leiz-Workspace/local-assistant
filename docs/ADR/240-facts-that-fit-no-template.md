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

## 6. Mọi cách tạo Excel đều vẽ được biểu đồ (2027-01-02)

**Lỗi.** Thử trên app chính: "có dòng tổng cộng và một biểu đồ cột" ra tệp đúng bảng nhưng không có biểu đồ, còn câu trả lời lại tả một biểu đồ ở "Sheet 2". Một tệp Excel mới có bốn cách được tạo: từ mẫu, bảng chi phí do app viết, bảng số liệu do app viết, và bản model tự viết. Chỉ cách đầu biết hỏi về biểu đồ, và khi hỏi không xong thì biểu đồ mất mà không ai báo.

**Quyết định.**

1. **Ba cách còn lại dùng chung một bước** (`plan_charts`, `chart_files`). App đọc lại các bảng trong bản kế hoạch: cột tên, cột số, các dòng thường; bỏ dòng tổng, tên phần và cột số thứ tự. CORE trả lời một câu hỏi đóng, app vẽ từ ô.
2. **Cùng một câu hỏi cho mẫu và cho bảng tự viết** (`sheet_charts.question`): người dùng có muốn biểu đồ không, và mỗi biểu đồ gồm loại, cột tên, cột số, phần nào. Trả lời được nhiều biểu đồ: "biểu đồ cho từng phần", "một cột và một tròn".
3. **Loại biểu đồ người dùng nêu do app đọc,** không để model chọn lại. Mẫu hoặc model đã vẽ thanh ngang mà người dùng xin cột thì app đổi loại. Loại còn thiếu thì hỏi để vẽ thêm.
4. **Không vẽ số trống.** Cột chỉ cộng từ những ô chưa ai điền (tháng, mặt hàng) không được đưa ra chọn, và biểu đồ có sẵn của mẫu chỉ toàn số đó thì bỏ. Cột tính từ các cột tính khác ("Tồn cuối kỳ") nay chọn được.
5. **Mẫu không hợp thì bỏ mẫu,** để cách sau dựng bảng: không có cột cần vẽ, bảng hai chiều cho danh sách một chiều, ngày công đứng dưới cột "Số giờ", "Tổng chi phí" thành một khoản chi, hoặc không ô tính nào ra số dù người dùng đã cho số. Mẫu lấy ở lần chọn thứ hai cũng phải qua các phép kiểm này.
6. **Chỉ vẽ cột được nêu.** "Biểu đồ tồn cuối" không kèm nhập và xuất. Người dùng chỉ nói "có biểu đồ cột" thì vẽ cột mà mẫu vốn vẽ.
7. **Không vẽ được thì nói.** Người dùng đọc thấy dòng "Tệp chưa có biểu đồ bạn xin…", kể cả khi câu trả lời do model viết. Người dùng nói không cần biểu đồ thì không vẽ và không báo.
8. **Thu và chi của một quỹ** nay thuộc bảng chi phí do app viết: hai phần "Phần thu", "Phần chi", dòng cuối là thu trừ chi.

**Lỗi khác tìm ra khi đo, đã sửa.**

- Vùng của biểu đồ lấy nhầm dòng của trang khác, nên vẽ cả dòng "Tổng cộng".
- Dòng "Tổng" của câu trả lời trước thành một sản phẩm, nên doanh thu bị nhân sai.
- Bảng không có dòng tiêu đề nên công thức tổng bỏ mất dòng đầu.
- Trung bình viết "=B4+C4/2", điều kiện `SUMIF` thiếu dấu nháy, cột "Tổng" lặp lại ô bên cạnh thay cho một dòng tổng, và tổng của cột phần trăm tăng trưởng.
- Biểu đồ nằm đè lên ô hoặc lên nhau, hai biểu đồ giống nhau, và trang chỉ có chữ "Biểu đồ".
- Câu xin biểu đồ bị ghi vào tệp thành "Thông tin khác".
- Công thức viết bằng tên cột trần ("=(Toán+Văn)/2"), và "quý trước" thành cả một vùng ô thay vì ô ngay phía trên; quý đầu trừ vào dòng tiêu đề.
- Doanh thu bị ghi vào bảng chi phí, và ba sản phẩm bị ghi thành "Tháng 1, 2, 3".
- Biểu đồ vẽ từ cột tên nên trống. Biểu đồ viết sai cú pháp làm mất cả tệp; nay giữ bảng và app vẽ lại biểu đồ.
- "350 nghìn 24 ngày" bị đọc thành 350.240 đồng, và lương ngày đứng dưới cột "Lương tháng" hoặc bị bỏ trống.
- Công thức đọc trang có dấu cách mà thiếu dấu nháy ("=Bảng lương!D4") làm mất cả tệp; nay app thêm dấu nháy.
- Sau một bản kế hoạch quá dài, lần thử lại không gửi kèm tệp dữ liệu khi tệp mới chỉ cần câu trả lời trước.

**Đo với unrestricted thật.** 24 câu bằng tiếng Việt, tiếng Anh và không dấu, mỗi câu một lượt: 24/24 ra tệp, 22/22 câu xin biểu đồ có biểu đồ, hai câu không xin thì không có. Một biểu đồ trong số đó trống (bảng lương). Sau khi sửa lỗi đó, bảy câu được đo lại: sáu câu ra tệp có biểu đồ, một câu hỏng vì biểu đồ sai cú pháp, đã sửa. Câu hỏng đó và ba câu khác được chạy lại và đều ra tệp có biểu đồ, nhưng một bảng lương sai số (350 nghìn thành 350.240, xem trên). Câu bảng lương được chạy thêm chín lượt trong lúc sửa: một lượt mất tệp và một lượt bỏ trống cột lương, đều đã sửa. Ba lượt cuối, trên bản mã cuối cùng, đều ra tệp với số tiền và phép tính đúng; chỉ một lượt vẽ riêng cột tổng lương, một lượt vẽ lương ngày, một lượt vẽ cả ba cột kèm dòng tổng. Các câu này cũng được dùng để tìm lỗi, nên kết quả trên câu lạ có thể thấp hơn. Ba tệp được xem bằng hình: bảng và biểu đồ không đè nhau.

**Số tiền và cột của biểu đồ (bổ sung 2027-01-02).** Thử trên app chính sau khi nạp: ba tệp đều có biểu đồ, nhưng chỉ một tệp đúng hẳn. "Giá 45 nghìn" bị ghi là 45 mà không có chữ "nghìn", nên tổng là 12.250 thay vì 12.250.000; biểu đồ lương vẽ lương ngày và số ngày thay cho tiền lương.

1. **Số tiền viết đủ** (`plan_units`). App so từng số trong bảng với lời người dùng và câu trả lời trước. Số bị bỏ chữ "nghìn" hoặc "triệu" được viết đủ, cả bảng hoặc không số nào. Bảng đã ghi đơn vị, tiền nước ngoài, số đếm, và số đọc được theo hai cách thì giữ nguyên.
2. **Ô trống lấy từ câu trả lời trước** khi dòng của đúng món đó có phép tính, và các số khác trong bảng đều khớp dòng của chúng.
3. **Kiểm tra biểu đồ model tự vẽ** (`plan_charts.misses`). Vẽ lại khi biểu đồ trộn đơn giá với số lượng trong lúc đã có cột thành tiền, lấy tên làm số liệu, kéo cả dòng tổng, hoặc không có cột người dùng nêu. Biểu đồ đúng thì giữ nguyên, kể cả khi nó vẽ theo hàng.
4. **Dòng tổng người dùng xin** mà bảng không có thì app thêm. Cột "Tổng" chỉ lặp ô bên cạnh thì thành một dòng tổng.
5. **Công thức:** tổng nằm nhầm ở cột tên; tỷ lệ chia cho phần cuối thay vì cho cả tổng, chỉ sửa khi phần cuối nhỏ hơn một phần khác; "Trung bình mỗi hãng" và "Giá rẻ nhất" không còn là tổng.
6. **Trang làm riêng cho biểu đồ** mà chỉ chép lại bảng, hoặc chỉ còn tiêu đề, thì bỏ. Tên trang, tiêu đề dài được rút gọn thay vì làm mất tệp.

**Soát lại.** Năm lượt soát độc lập. Hai lượt cuối tìm ra 31 trường hợp, phần lớn là luật mới làm sai bảng đang đúng (ví dụ: tờ photo 500 đồng thành 500.000 đồng, sĩ số lớp bị coi là lớp cuối). Các luật đã được thu hẹp, và các trường hợp nặng có test.

**Đo lại với unrestricted thật.** Lượt cuối, trên đúng bản mã này: 20 câu đều ra tệp Excel, mọi câu xin biểu đồ đều có biểu đồ. Tính cả hai lượt ngay trước đó, trên bản mã gần cuối, có 11 bảng lương và cả 11 vẽ đúng tiền lương từng người. Các câu này cũng được dùng để tìm lỗi, nên câu lạ có thể kém hơn. Ảnh của các tệp được xem bằng mắt.

**Còn lại.** Phần này là giới hạn của model:

- Câu thuê xe "650 nghìn một ngày cộng phí 300 nghìn" thường bị tính phí cho cả năm ngày (4.750.000 thay vì 3.550.000). Sai từ câu trả lời, không phải từ tệp.
- Một trong hai bảng thuê xe ở lượt cuối không có dòng tiêu đề cột dù app đã yêu cầu viết lại, và biểu đồ vẽ giá một ngày.
- Model chọn mẫu khác nhau giữa các lượt: bài chia tiền có lúc vào đúng mẫu chia tiền, có lúc thành bảng chi phí. Quỹ lớp có lúc ghi khoản thu vào danh sách học sinh.
- Chi phí mở quán: dòng cuối cộng cả hai phần nhưng mang tên "Tổng hàng tháng".
- Model đôi khi đặt tên tệp vụng hoặc sai chính tả. Dòng báo thiếu biểu đồ luôn bằng tiếng Việt. "Chi phí tháng 12" hỏi vào đầu tháng 1 được ghi là tháng 12 của năm mới.
- Chưa đo trên core.

**Quay lui.** Hoàn lại commit; không có cờ và không đổi dữ liệu.
