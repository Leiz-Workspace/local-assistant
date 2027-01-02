# ADR-261: Model tự đặt tên hội thoại, nhánh nằm dưới hội thoại gốc

- Trạng thái: chạy trên app chính từ 2027-01-02 03:44 (PR #419); đã đo trên core và unrestricted. Phần tên tiếng Anh (§4.1): chạy trên app chính từ 06:25 cùng ngày (PR #426). Phần §4.2: chạy từ 07:40 (PR #427). Phần §4.3: chạy từ 08:11 (PR #428). Phần §4.4: chạy từ 08:39 (PR #429). Phần §4.5: chưa nạp. Từ §4.2 đến §4.4 chưa đo trên core
- Ngày: 2027-01-02
- Liên quan: ADR-203, ADR-255, ADR-258, ADR-260; `docs/AEVRA_WEB_UI_SPEC.md`

## 1. Vì sao

Tên hội thoại là 60 ký tự đầu của câu hỏi đầu tiên. Câu mở đầu bằng lời chào thành hội thoại tên "chào bạn", và tên dài bị cắt giữa từ. Nhánh tách ra tên "Nhánh của …" và nằm lẫn trong danh sách, không thấy nó thuộc hội thoại nào.

## 2. Đặt tên

1. **Lúc nào:** ngay sau câu trả lời đầu tiên. Trước đó, và khi không đặt được, hội thoại vẫn mang mấy chữ đầu như cũ; câu trả lời sau sẽ thử lại. Hội thoại mới chỉ có lời chào, cảm ơn, gọi thử hoặc hỏi "bạn là ai" thì chưa có gì để đặt tên, nên cũng chờ câu sau. Không có thông báo lỗi.
2. **Ai đặt:** model đang chạy, **cả core lẫn unrestricted**. Đây là một lượt gọi chỉ trả về chữ, không cần quyền công cụ, nên không có điều kiện nào theo profile.
3. **Model đọc gì:** cặp hỏi đáp đầu tiên và cặp mới nhất, mỗi tin chỉ lấy hai đầu, cùng tên tệp. Với nhánh: chỉ những gì nói từ lúc tách, kèm tên hội thoại gốc để không lặp lại.
4. **Model trả lời ba ô, theo thứ tự:** loại tin nhắn, yêu cầu viết lại một dòng cho đủ dấu, rồi mới tới tên. Viết lại trước giúp câu gõ không dấu ra tên có dấu.
5. **Câu tiếng Anh ra tên tiếng Anh:** trước khi đặt tên, model trả lời một câu hỏi ngắn có ba ô: lời nhờ (chép lại mấy chữ đầu), tiếng muốn nhận câu trả lời, và tiếng của lời nhờ. Tên theo ô cuối. Câu hỏi này chỉ đưa lời của người dùng, vì câu trả lời, tệp hoặc tên hội thoại gốc bằng tiếng Việt kéo tên sang tiếng Việt. Nếu là tiếng Anh, lời dặn ghi rõ "viết bằng tiếng Anh", và với nhánh thì nhắc thêm một lần. Khi họ nhờ trả lời bằng thứ tiếng khác, lời dặn nói thêm rằng lời nhờ đó chỉ nói về câu trả lời, không phải về tên. Câu tiếng Việt nhờ trả lời bằng thứ tiếng khác cũng có lời dặn như vậy, với tên bằng tiếng Việt. Mọi câu còn lại giữ nguyên lời dặn từng chữ như trước.
6. **Kiểm tra tên:** một dòng, dưới 70 ký tự, không có số lạ. Tên không đạt thì lấy dòng yêu cầu đã viết lại, nếu dòng đó đạt. Chữ Hán, Nga… chỉ được dùng khi người dùng đã viết hoặc đã hỏi về thứ tiếng đó.
7. **Người luôn đi trước:** đặt tên là việc nền (ADR-258). Tin nhắn mới của bất kỳ ai sẽ ngắt nó, rồi nó tự làm lại. Trang chờ tối đa 60 giây. CORE đang nhường GPU hoặc đang có phép đo thì không hỏi.
8. **Tên bạn tự đặt không bao giờ bị thay.** Trang nhận ra tên tạm bằng cách so với câu hỏi đầu, không lưu thêm dấu nào. Nhờ vậy hội thoại cũ cũng được đặt tên khi bạn chat tiếp trong đó. Việc ghi tên kiểm tra lại tên cũ trong cùng một giao dịch.
9. **Riêng tư:** `POST /api/v1/harness/titles` không lưu gì. Log chỉ có mã và số đếm. Khóa API không gọi được route này.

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

Bảng trên là của bản đầu (PR #419), trước khi sửa phần tiếng Anh. Người viết chấm bằng mắt. Câu trả lời trong bộ đo là câu soạn sẵn, không phải của model. Câu lệnh được chỉnh trên unrestricted. Lượt đo unrestricted chạy khi phiên khác cũng dùng model, nên không so được thời gian giữa hai model.

### 4.1 Sửa tên của câu tiếng Anh

Đo trên hai model thật, cùng ngày, mã cũ và mã mới trên cùng các câu. Nhiều câu cố ý có câu trả lời, tệp hoặc hội thoại gốc bằng tiếng Việt. Mỗi ô ghi mã cũ → mã mới:

| Bộ câu | core | unrestricted |
|---|---|---|
| 12 câu tiếng Anh dùng để chỉnh (trên unrestricted): ra tên đúng thứ tiếng | 3 → 11 | 8 → 12 |
| 12 câu tiếng Anh giữ riêng, chỉ đo khi đã chốt: ra tên đúng thứ tiếng | 3 → 11 | 7 → 12 |
| 12 câu tiếng Việt lẫn từ tiếng Anh, sáu câu mỗi bộ: ra tên đúng thứ tiếng | 11 → 11 | 11 → 11 |
| 60 hội thoại của bảng trên: 10 câu chỉ chào để chưa đặt tên | 10 → 10 | 10 → 10 |
| 60 hội thoại của bảng trên: 50 câu có nội dung đạt | 45 → 48 | 45 → 47 |
| Thời gian đặt một tên, 60 hội thoại, thường / lâu nhất | 0,7 / 1,1 → 1,3 / 1,7 giây | 0,6 / 1,1 → 1,2 / 1,5 giây |

- **Còn sai trên core:** "what is the capital of Australia" bị coi là chưa có nội dung nên chưa ra tên (mã cũ cũng vậy), và một nhánh "now do the same in Java" của hội thoại gốc tiếng Việt vẫn ra tên tiếng Việt.
- **Câu tiếng Việt chưa đạt**, ở cả hai model và cả hai bản: tên có số lạ nên bị từ chối. Câu trả lời sau sẽ thử lại.
- **Tên chưa đạt còn lại trong 60 hội thoại** đều là sót dấu. Lượt mới trên core còn viết thường "hà nội" ở một tên.
- Mã mới trên core được đo lúc CI chạy cùng máy, nên thời gian có thể cao hơn bình thường.

Các cách đã thử trên unrestricted và bỏ: thêm ô "tiếng gì" vào cùng một lượt (còn sai 2/12), bắt model chép lại lời người dùng trước (sai 4/12), nhắc lại lời người dùng ở cuối (model chép luôn chữ thường và chữ thiếu dấu), và dặn "viết tiếng Anh" ở cuối (câu "hi" cũng bị đặt tên).

### 4.2 Câu tiếng Anh nhờ trả lời bằng tiếng Việt, và câu tiếng Anh trong nhánh

Thử trên app chính sau PR #426 thấy câu "who won the 2022 world cup? please answer in Vietnamese" ra tên tiếng Việt. Model chỉ có một ô để điền nên điền thứ tiếng được nhắc tới. Khi đo lại, hai câu trong nhánh ở bảng §4.1 cũng ra tên tiếng Việt trên chính bản PR #426: chúng nằm sát ranh giới, nên số 12/12 của unrestricted ở bảng đó có phần may.

Đo trên unrestricted thật, cùng ngày, bản PR #426 và bản mới:

| Bộ câu | PR #426 | Bản mới |
|---|---|---|
| Nhận biết tiếng, 26 câu giữ riêng | 18/26 | 24/26 |
| Tên của câu tiếng Anh nhờ trả lời hoặc viết bằng tiếng Việt, 6 câu, đúng thứ tiếng | 0/6 | 5/6 |
| Tên của câu tiếng Anh trong nhánh của hội thoại tiếng Việt, 6 câu giữ riêng, đo hai lượt như nhau | 3/6 | 6/6 |
| 24 câu tiếng Anh của §4.1, đo lại | chưa đo lại cả bộ | 24/24 |
| 60 hội thoại: câu chỉ chào để chưa đặt tên | 10/10 | 10/10 |

Trong 60 hội thoại, không tên nào đổi từ đạt sang chưa đạt. Một tên mất khoảng 1,7 giây, lâu nhất 3,3 giây, đo lúc model còn phục vụ việc khác.

Còn sai: câu tiếng Anh nhờ sửa một đoạn tiếng Việt ("polish this: toi muon gap anh…") vẫn bị coi là tiếng Việt, và "give me three tips for better sleep, in Vietnamese" vẫn ra tên tiếng Việt.

### 4.3 Bước đặt tên cũng nghe theo lời nhờ trả lời bằng tiếng Việt

Thử trên app chính sau PR #427, câu "who won the 2022 world cup? please answer in Vietnamese" vẫn ra tên tiếng Việt. Bước nhận biết tiếng trả lời đúng "English", nhưng bước đặt tên lại làm theo chữ "answer in Vietnamese". Số 5/6 ở §4.2 quá lạc quan: các câu đó có câu trả lời soạn sẵn rất ngắn.

Lần này câu trả lời trong bộ đo do chính model unrestricted viết. Số câu tiếng Anh nhờ trả lời bằng tiếng Việt có tên đúng thứ tiếng:

| Bộ câu | PR #427 | Bản mới |
|---|---|---|
| 10 câu dùng để chỉnh | 6/10 | 10/10 |
| 12 câu giữ riêng, hai lượt | 12/12 | 12/12 |
| 24 câu mới thuộc kiểu hay sai (hỏi sự kiện, xin mẹo, tóm tắt, so sánh), soạn sau khi đã chốt | 7/24 | 24/24 |

Bộ giữ riêng không phân biệt được hai bản, nên mới có thêm bộ 24 câu. Bộ này cố ý chọn kiểu câu hay sai, nên 7/24 không phải tỉ lệ của câu hỏi thường ngày.

Lời dặn thêm chỉ dùng khi người dùng nhờ trả lời bằng thứ tiếng khác. Thêm cho mọi câu tiếng Anh thì vài tên trong nhánh dính tên hội thoại gốc. Với mọi câu khác, lời dặn gửi cho model giống hệt PR #427 từng chữ.

Một số tên còn thừa chữ, ví dụ "Remove coffee stain reply in Vietnamese".

### 4.4 Chiều ngược lại: câu tiếng Việt nhờ trả lời bằng tiếng Anh

Thử trên app chính sau PR #428, hai câu kiểu §4.3 đều đúng, nhưng "vì sao lá cây màu xanh, trả lời bằng tiếng Anh" ra tên "Why leaves are green answer in English". Lỗi có từ trước PR #428: bước nhận biết tiếng trả lời đúng "Vietnamese", bước đặt tên lại làm theo lời nhờ. Cách sửa giống §4.3, và dặn thêm là bỏ lời nhờ đó ra khỏi tên.

Câu trả lời trong bộ đo do model unrestricted viết. Số câu có tên bằng tiếng Việt:

| Bộ câu | PR #428 | Bản mới |
|---|---|---|
| 12 câu dùng để chỉnh | 10/12 | 12/12 |
| 24 câu soạn trước khi sửa | 16/24 (7 tên tiếng nước ngoài, 1 câu chưa có tên) | 24/24 |
| 8 câu trong số đó, đặt trong nhánh của hội thoại có tên tiếng Anh | 5/8 | 8/8 |
| 16 câu mới, soạn sau khi đã chốt lời dặn | 15/16 | 16/16 |

Chiều tiếng Anh (24 câu của §4.3) đo lại vẫn 24/24. 60 hội thoại thường ngày vẫn đúng thứ tiếng, 10 lời chào vẫn không bị đặt tên.

Bảng trên chỉ tính thứ tiếng. Về nội dung, trong 16 câu mới có 3 tên chưa đạt: hỏi ai viết Romeo và Juliet mà ra "Tóm tắt Romeo và Juliet bằng tiếng Anh" (bản trước cũng sai như vậy), một câu gõ không dấu bị hiểu sai ở cả hai bản, và "Thời điểm đi Nhật và ngôn ngữ trả lời" (bản trước đúng). Trong nhánh, tên thường còn kéo theo "trả lời tiếng Anh".

### 4.5 Phép tính không có chữ lấy luôn làm tên

Trên app chính, "126481294792 + 714234710924 = ?" ra tên "Sum two phone numbers". Hỏi lại model unrestricted thì thấy hai lỗi: model đoán dãy số dài là số điện thoại, và coi câu không có chữ nào là tiếng Anh. Thêm lời dặn "không được đoán con số là gì" chỉ sửa được câu này; "0912345678 + 0987654321" vẫn thành số điện thoại, "20271231 - 20270102" vẫn thành ngày.

Chủ dự án chọn lấy phép tính làm tên. Khi lời người dùng chỉ có số và dấu tính, không có chữ và không kèm tệp, app dùng nguyên văn dòng đầu (tối đa 60 ký tự) và không hỏi model. Chữ "x" đứng riêng được tính là dấu nhân hoặc ẩn số. Một con số đứng riêng ("2", "0912345678") vẫn để model đặt tên, vì đó có thể là lựa chọn trong một danh sách. Khi người dùng viết câu có chữ ở lượt sau, model đặt tên lại như thường; trong nhánh thì tên phép tính được giữ.

## 5. Giới hạn

- Phép tính có kèm chữ vẫn do model đặt tên, nên vẫn có thể bị đoán sai: "126481294792 + 714234710924 bằng bao nhiêu" ra "Tính tổng hai số điện thoại".
- Từ §4.2 đến §4.4 chưa đo trên core.
- Câu tiếng Anh đôi khi vẫn ra tên tiếng Việt hoặc chưa ra tên trên core (2 trên 24 câu).
- Hỏi bằng tiếng Anh về một tệp có tên tiếng Việt thì tên hội thoại có thể chép tên tệp thay vì nói nội dung tệp.
- Hội thoại chỉ có clip (`/video`) giữ mấy chữ đầu cho tới câu trả lời bằng chữ đầu tiên.
- Trang của dự án vẫn liệt kê phẳng.
- CLI không lưu hội thoại nên không có tên.

## 6. Quay lui

Gỡ bản mã là đủ. Tên đã đặt vẫn là tên bình thường; `forkedFrom` có từ trước và bản cũ bỏ qua nó.
