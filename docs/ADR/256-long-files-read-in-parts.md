# ADR-256: Tệp dài được đọc hết, từng phần

**Ngày:** 2026-12-31

**Trạng thái:** Đang chạy trong app chính từ 13:57 ngày 2027-01-01 (PR #409, #410; bản `46fa3773`). Đã đo và thử cả lượt trong app riêng với model thật trước đó (mục 5). Thử trên app chính cùng ngày: báo cáo tự tạo 138 trang, đếm đúng 37 hợp đồng và đúng tổng 36.084.000.000 đồng, đọc trong 51 giây.

**Liên quan:** bổ sung [ADR-252](252-files-stay-with-the-chat.md) (tệp ở lại cùng hội thoại), [ADR-254](254-scans-read-in-full-in-the-background.md) (bản quét đọc hết ở nền) và [ADR-251](251-read-selected-files-first.md) (lệnh cài trong tệp).

## 1. Vấn đề

- Một tệp chỉ được đưa cho model tối đa 64 KiB chữ, khoảng 20–25 trang. "Có bao nhiêu công văn quá hạn?" trên tệp 180 trang chỉ được trả lời từ phần đầu.
- Một mã số ở trang 150 của PDF gõ chữ, hay ở cuối tệp Word, chỉ được tìm thấy khi model tự tìm đúng từ.
- So sánh mười báo giá phải dựa vào trí nhớ của model, không có phép đếm hay phép cộng nào của host.

## 2. Quyết định

### 2.1 Cách đọc do một câu hỏi đóng chọn

Câu hỏi về trang của ADR-254 giữ nguyên từng chữ. Khi câu trả lời là "hỏi cả tệp" và có tệp không vừa, CORE nhận thêm các câu hỏi đóng nhỏ, mỗi câu chỉ quyết một điều: người đọc sẽ tìm câu trả lời bằng cách nào (tra một chỗ, đi qua mọi mục, hay đọc hết rồi kể lại); với danh sách thì ghi những cột nào và ở tệp nào; có nhiều tệp thì mỗi tệp có phải chính là một mục hay không; tin nhắn có nhắc tên một chương thì có phải chỉ hỏi chương đó hay không.

Lúc đầu mọi điều nằm trong một câu hỏi. CORE khi đó coi phần lớn tin nhắn là danh sách: đúng 28/47 câu, và "mỗi mảng đạt kết quả gì?" thành một bảng 651 dòng sau 614 giây. Tách ra thì đúng 44/47 câu đó và 34/41 câu mới trên các tệp khác; câu trên còn 20 giây. Đổi chữ trong câu hỏi gộp làm kết quả lên xuống từ 24 tới 44, nên không giữ cách đó.

- `place`: điều được hỏi nằm ở một vài chỗ. Host lấy chữ của cả tệp, tìm mã, số, tên trong tin nhắn và đưa chỗ đó lên đầu. Câu hỏi hỏng thì cũng đi đường này.
- `overview`: cần biết cả tệp nói gì. Chỉ tệp dài được đọc từng phần, tệp vừa thì giữ nguyên văn.
- `list`: cần mọi mục của một loại (công văn, khoản chi, báo giá). CORE nêu tên một mục và tối đa 6 cột; mọi tệp được hỏi đều được đọc.
- `each`: mỗi tệp chính là một mục (mười báo giá, năm hồ sơ ứng tuyển). Mỗi tệp cho đúng một dòng. Trước đây model ghi mỗi trang của báo giá thành một mục. Host luôn hỏi thêm "đơn vị hoặc người gửi": khi cột tên do CORE chọn giống nhau ở nhiều tệp (mười tệp cùng tiêu đề) thì cột này thay chỗ.

Danh sách đã có chỉ được dùng lại khi nó có đủ mọi cột mà câu hỏi cần. CORE kể tên các điều cần và các điều danh sách thiếu; host so tên với các cột. Trước đây câu "liệt kê hợp đồng với đối tác" từng dùng lại danh sách không có cột đối tác.

Không đọc từng phần: bảng tính, CSV, nhật ký, dữ liệu và mã nguồn dài. Host cộng và tìm trên các tệp đó chính xác và nhanh hơn nhiều (ADR-252 §2.6, §2.7).

### 2.2 Đọc từng phần

- Mỗi phần khoảng 20 KiB, có kèm vài dòng trước và sau. CORE ghi chú theo khuôn; host kiểm từng ghi chú với chữ của phần đó: trích dẫn hoặc số không có trong tệp thì bỏ, ô không khớp thì đánh dấu và không tính.
- Phần có quá nhiều mục, hoặc viết không kịp trong 75 giây, được chia đôi.
- Trên trang web, một lượt đọc tối đa 10 phút và hiện tiến độ. Dòng lệnh và `/chat` không stream chỉ có 75 giây, phần còn lại đọc ở câu hỏi sau.
- Giữa hai phần, người khác đang chờ CORE được đi trước. Chờ quá 300 giây hoặc CORE bị dừng để quay clip thì lượt kết thúc với `inference_busy` hoặc `core_paused`; ghi chú đã có vẫn còn.
- Ghi chú lưu cạnh chữ của tệp trong `PageStore`, theo chủ sở hữu và mã băm của tệp, tối đa 8 cách đọc. Câu hỏi sau dùng lại, chỉ đọc phần chưa đọc. Hai lượt cùng đọc một tệp thì giữ phần của cả hai. Xóa tệp thì ghi chú mất theo.

#### Tóm tắt theo chương, mục

- Host tìm đề mục của tệp: dấu `#` của Word và Markdown khi có từ hai dòng, còn lại theo dạng chung của văn bản hành chính, báo cáo và bài báo ("Phần", "Chương", "Mục", "Điều", "Phụ lục", `I.`, `A. CHỮ HOA`, `1.`, `1.1`).
- Khi tóm tắt, mỗi chương, mục trong một phần có một ô bắt buộc của riêng nó, tối đa 10 ô. Chương dài nhường chỗ cho các mục bên dưới khi còn ô; nhiều hơn 10 thì các mục cạnh nhau chung một ô. Ý đầu tiên của ô là kết quả hoặc quyết định của mục đó. Trước đây cả phần chỉ có 6 ý chung, việc thường ngày chiếm chỗ của kết quả.
- Một ý thuộc về mục có trích dẫn của nó, không phải ô mà model viết vào. Trích dẫn được nhận khi từ 5 từ liền nhau đứng trong tệp; phần còn lại bị cắt bỏ.
- Câu dài từ 40 ký tự lặp lại trong tệp chỉ được đọc hai lần đầu. Chỉ áp dụng cho tóm tắt, không cho danh sách.
- Khi ghi chú quá dài, ý chính của từng mục được giữ đến cuối cùng: bỏ trích dẫn trước, rồi các ý phụ.
- Tệp không có đề mục vẫn được hỏi theo khuôn cũ: tối đa 6 ý một phần.
- Dưới ghi chú tóm tắt có dòng dặn model không đếm, không cộng từ ghi chú và mời người dùng hỏi riêng để host đếm.

#### Danh sách biết mục đang đứng ở chương nào

Host tự thêm cột "Chương, phần của tệp" vào mỗi danh sách, lấy từ đề mục lớn nhất đứng trên chỗ có tên của mục. Nhờ vậy "hợp đồng của mảng Dự án" và "mỗi chương có bao nhiêu hợp đồng" được lọc và đếm như mọi cột khác. Tệp không có đề mục thì cột này bị bỏ. Khi CORE tự xin cột cùng tên thì vẫn chỉ có một cột do host điền.

Khi tin nhắn có từ trùng tên chương, host hỏi riêng từng cụm từ: đó là nơi các mục thuộc về, là loại mục, hay chỉ là nội dung. Chỉ "nơi" mới lọc theo chương, và dòng đếm luôn ghi đã lọc theo chương nào trên tổng số bao nhiêu. Cụm từ trùng với chính loại mục ("dự án nào chậm?") thì không hỏi. Đo 2027-01-01: đúng 32/39 câu, trong đó 14/18 câu mới. Các dạng hỏi khác chỉ đúng 7 đến 12 trên 22: khi được chọn nhiều chương trong một câu, model lấy hết hoặc không lấy chương nào.

#### Một mục đứng ở nhiều chỗ, tên gần giống nhau

- Hợp đồng có mã đứng trong bài và đứng lại ở bảng cuối tệp chỉ tính một lần khi các ô không trái nhau; có dòng nói rõ. Trái nhau thì giữ cả hai và báo có thể bị tính hai lần.
- Tên được so có dấu trước: "Hùng" và "Hưng" là hai người, "Hoà" và "Hòa" là một. Giá trị gần giống mà không được tính thì có dòng "Không tính …".
- "36,125" trong cột tính bằng tỷ hoặc triệu không bị đọc thành nghìn; đọc được hai cách thì host không cộng.
- Câu hỏi về điều kiện lọc được hỏi lại một lần khi lỗi; vẫn lỗi thì host không ghi số và không ghi bảng.
- Bảng chỉ bị bỏ khi lượt đó tạo tệp Excel hoặc CSV mới. Dòng của bảng có chữ giống lệnh gửi cho trợ lý AI bị bỏ, và có dòng nói đã bỏ mấy dòng.

Cách thử trước là ghi chương vào dòng trên mỗi trang để model chép. Cách đó bị bỏ: 4 trong 17 phần, model viết một mục giả cho mỗi trang có tên chương tới khi hết chỗ, và cả lần đọc mất 443 giây thay vì 52 giây. Khi tóm tắt thì dòng trên mỗi trang vẫn ghi đường dẫn đề mục, vì không có lỗi này.

#### Tìm mục bị bỏ sót

Trong danh sách dài, model bỏ sót một, hai mục, mỗi lần một mục khác. Khi các mục đã ghi có từ năm mã cùng dạng ("HĐ-101/2026": dãy số thay đổi, phần còn lại giống nhau), host tìm trong chữ của tệp các mã cùng dạng chưa nằm trong mục nào và cho đọc lại riêng đoạn có mã đó, tối đa 12 đoạn một tệp. Mục mới chỉ được nhận khi có đúng mã đang tìm và ít nhất một điều khác ngoài mã; chỗ chỉ nhắc tới mã thì không thành mục. Đọc lại không được thì con số có chữ "ít nhất". Dạng mã lấy từ chính tệp, không có danh sách mẫu nào trong mã nguồn. Danh sách không có mã (khoản chi, tên người) không được kiểm theo cách này.

#### Tệp ngắn đọc chung

Với danh sách, nhiều tệp ngắn được đọc chung trong một lần gọi khi cộng lại không quá 20 KiB; câu trả lời được tách và kiểm riêng với chữ của từng tệp. Lần gọi chung hỏng thì từng tệp được đọc riêng. Phần cuối của tệp ngắn hơn 7 KiB được đọc cùng phần trước nó, nên tệp 21–27 KB chỉ còn một lần gọi.

#### Đọc nhiều phần cùng lúc

Khi CORE có nhiều chỗ và còn chỗ trống, một lượt đọc tối đa ba phần cùng lúc (danh sách: hai, vì câu trả lời dài hơn). Chỗ thêm được trả lại ngay khi có người chờ, khi không còn phần nào cho nó, khi bấm Dừng, hết giờ hoặc CORE lỗi. Kết quả vẫn xếp theo thứ tự trong tệp. Hết giờ khi một phần ở giữa chưa xong thì dòng báo nêu đúng các trang chưa đọc, không nói là thiếu cả phần sau. CORE có một chỗ thì đọc lần lượt như trước.

### 2.3 Con số do host tính

Với `list`, một câu hỏi đóng nữa cho biết điều kiện và phép tính. Host đếm, lọc, cộng, so ngày với hôm nay, rồi ghi dưới câu trả lời: "Aevra đếm trong “cong-van.pdf” (180 trang): 37 công văn, trong đó 7 có Hạn trả lời trước 31/12/2026". Mục thiếu ngày, ô không khớp và đơn vị tiền khác nhau được nêu ra và không được tính. Tệp chưa đọc hết thì câu có chữ "ít nhất" và nói đã đọc đến đâu.

Câu đếm chỉ được ghi khi người dùng hỏi có bao nhiêu, hỏi tổng hoặc trung bình, hay khi không mục nào thỏa điều kiện. Câu "bên nào rẻ nhất" chỉ có câu so sánh. Khi không lọc được theo điều kiện người dùng nêu, host chỉ nói điều đó, không ghi con số và bảng của mọi mục. Khi mỗi tệp là một mục, model nhận thêm số nhỏ nhất và lớn nhất của từng cột số, vì tự dò thì nó tìm nhầm. Cột mà mọi ô là một khoảng thời gian ("30 ngày kể từ ngày đặt cọc", "2 tuần") được so như số, dù CORE đặt loại cột là chữ hay ngày; ngày và tháng không được so với nhau. Tên chỉ thành điều kiện lọc khi người dùng viết tên đó, và "rẻ nhất" không thành điều kiện trên cột giá.

#### Bảng do host ghi

- Khi người dùng xin danh sách, bảng, so sánh, hoặc khi con số được đếm, cộng từ các mục, host ghi bảng ngay dưới câu trả lời. Ô trong bảng là chữ đã kiểm với tệp; ô không khớp có dấu "(?)" kèm một dòng giải thích. Câu hỏi chỉ tìm mục lớn nhất, nhỏ nhất thì không có bảng.
- Bảng chỉ gồm các mục được tính, tối đa 50 dòng và 8 KiB. Còn dòng thì có câu "Bảng còn N dòng không hiện ở đây"; con số ở trên vẫn tính đủ.
- Model nhận đủ mọi mục (trong 28 KiB) và được dặn trả lời vài câu, không chép bảng, không tự cộng. Lời dặn phải nằm cả trong lời hệ thống: chỉ để cạnh ghi chú thì model vẫn chép lại bảng ở 3 trên 4 câu.
- Khi lượt đó tạo ra tệp (Excel, Word), các dòng nằm trong tệp nên bảng không được ghi nữa, chỉ còn các câu kết quả.
- Bảng là một phần của câu trả lời, nên ở lại trong lịch sử gửi về ở lượt sau, như dòng ghi chú trước đây. Dòng nào chứa đoạn đã bị bộ kiểm của ADR-251 bỏ ra thì bị lấy khỏi bảng; không còn dòng nào thì cả bảng bị bỏ.

Những chỗ dễ làm sai con số được xử lý hoặc nói rõ:

- Dòng không có tên của mục (trang cuối của một báo giá thường thành một dòng như vậy) không được đếm, không được cộng, và được nêu kèm số trang. Nếu không dòng nào có tên thì vẫn đếm, kèm lời báo có thể bị tính hai lần.
- Trong tệp chỉ có một mục có tên, dòng không tên và không có chữ nào khác, mọi ô đều đã có ở mục đó, là chỗ nhắc lại (giá ở trang cuối báo giá). Dòng này bị bỏ và không được nêu. Dòng có giá trị riêng thì vẫn được nêu, không dùng để điền ô trống, vì host không chắc nó thuộc mục nào. Tệp có nhiều mục thì giữ cách báo ở trên: số tiền bằng nhau có thể là hai khoản chi thật.
- Trang gõ chữ có hình đã đọc chỉ góp một bản: chữ gõ, cộng những dòng chỉ có trong hình. Dòng khác vài chữ đọc nhầm thì bỏ; dòng có con số riêng thì giữ.
- Trang PDF đã biết là trang trống được nói với model là trang trống và không làm con số thành "ít nhất". Hồ sơ trang được xem lại lúc đọc xong, vì trang có thể được kiểm trong khi đọc.
- Trang không có chữ mà chưa ai xem, hình chưa đọc, và phần PDF chưa kiểm tra có hình hay không đều được nêu dưới con số.
- Tệp chỉ được giữ phần đầu khi gửi lên (tệp nén, thư, sách điện tử dài) hoặc PDF bị hỏng đã sửa không bao giờ được gọi là đã đọc hết.
- Không lấy được chữ, hoặc CORE không trả lời, thì có một dòng nói câu trả lời có thể thiếu.

### 2.4 Phần chữ gửi cho model đổi thế nào

- Tệp đã đọc từng phần: ghi chú thay cho nguyên văn, tối đa 28 KiB cho mọi tệp của lượt, dưới các dòng của host nói rõ đó là ghi chú, đã đọc và chưa đọc trang nào.
- Ghi chú nêu chỗ theo cách tra được: số trang, số dòng mà `file.read_range` hiểu, hoặc mốc thời gian của bản ghi. Số thứ tự đoạn của host không ra ngoài.
- PDF có hình mà chữ trong hồ sơ trang chưa đủ cả tệp cũng được lấy chữ và tìm như PDF không có hình.
- Tệp có chỗ được tìm thấy: chỗ đó, rồi phần đầu của tệp như trước. Dòng của host gọi trang tính theo số thứ tự; tên trang tính là chữ của người dùng nên chỉ nằm ở phần được xét theo ADR-251.
- Lượt mà mọi tệp đều vừa thì không có câu hỏi mới và chữ gửi đi không đổi.
- Bản ghi âm và video (`apps/harness/turn_recordings.py`) đi cùng đường này; khi hỏi, phút thay cho trang.

### 2.5 Lệnh cài trong tệp

Bộ kiểm của ADR-251 chạy sau khi đọc xong nên xét cả ghi chú và chỗ được tìm thấy; các dòng của host ở đầu không bị xét. Thời gian không tăng theo độ dài của tệp, vì ghi chú có giới hạn và cả lần kiểm có tối đa 60 giây. Dòng kết quả chứa đoạn đã bị bỏ cũng không được ghi dưới câu trả lời.

### 2.6 Việc đi kèm

- Hồ sơ trang giữ thêm hai điều chỉ lúc gửi tệp mới biết: dòng host nói về tệp (`note`) và tệp có phải chỉ đọc được phần đầu (`part`). Trước đây tệp Word hoặc Excel rất dài có một hình thì ngay lượt đầu đã mất cả hai, và phần đầu bị coi là cả tệp.
- Hình của tin nhắn trước nằm trong danh sách tệp cũ nay cũng được nhìn lại khi người dùng hỏi, kể cả khi tin nhắn có tệp mới. Danh sách không còn gọi hình là "tài liệu chưa đọc".
- `/chat` không stream trả phần chữ đã viết khi câu trả lời chạm giới hạn độ dài, với `finish_reason: "length"` và `code: "incomplete_completion"`. Trước đây là lỗi 502 và mất chữ. Dòng lệnh in chữ rồi nhắc gõ "viết tiếp". Câu trả lời rỗng vẫn là lỗi. Mức fast lấy chữ từ bước của vòng công cụ; các mức khác cần `ProductInference.complete` trả lại phần chữ của câu bị cắt.

## 3. Giới hạn đã biết

- **Chưa đo**: thời gian khi đọc nhiều phần cùng lúc, bảng dày của bản quét.
- Tóm tắt một tệp dày đặc chi tiết vẫn thiếu: đạt 7/10 điều trong câu trả lời, mốc đặt ra là 8/10 (mục 5).
- Với CORE chỉ có một chỗ, tệp có đề mục mà không có câu lặp đọc lâu hơn trước khoảng 7–17%.
- Cột chương chỉ ghi đề mục lớn nhất có từ hai lần trong tệp. Hỏi "hợp đồng ở mục 7.2" thì host chưa lọc được.
- Đề mục không theo dạng nào ở trên thì không được nhận ra, và một dòng đánh số có thể bị nhận nhầm là đề mục.
- Model có thể bỏ sót mục, nhất là trong bảng dày của bản quét. Host chỉ thấy điều đó khi các mục có mã cùng dạng; mục không có mã bị sót thì không ai biết.
- Cách đọc vẫn có lúc bị chọn sai. Phần lớn chỗ sai là đọc nhiều hơn cần, nên chậm hơn chứ không thiếu.
- Câu "so sánh" đôi khi kèm con số không ai hỏi (tổng, trung bình). Con số đúng nhưng thừa.
- Lời nhận xét của model bên trên bảng có lúc sai dù bảng và con số của host đúng. Trong lần đo có câu nêu "56 ngày", số không có trong tệp nào.
- Cột có/không ("đã trả lời") chỉ dựa vào model.
- Lệnh cài trong tệp vẫn có thể làm lệch một ghi chú hoặc giấu một mục trước khi bộ kiểm thấy nó. Khuôn cố định và phép tính của host làm hẹp chỗ này, không đóng hẳn. Trích dẫn nguyên văn trong ghi chú cũng có thể mang một câu lệnh ngắn mà bộ kiểm không nhận ra.
- Lượt có tệp dài tốn thêm một đến năm câu hỏi đóng, mỗi câu khoảng nửa giây, cộng thời gian lấy chữ.
- Lấy chữ của tệp chỉ chờ chỗ trích chữ 6 giây, vì lượt đang giữ CORE còn người giữ chỗ đó có thể đang chờ CORE. Quá giờ thì người dùng được báo để hỏi lại.
- Mốc thời gian của một ghi chú là lúc đoạn đó bắt đầu, có thể sớm hơn lời được nhắc khoảng một, hai phút (ước tính).
- Người dùng đang đọc một tệp dài không hỏi được câu khác trong cùng hội thoại; bấm Dừng thì phần đã đọc vẫn còn.

## 4. Quay lui

Không có công tắc. Dừng app, đặt lại mã cũ, khởi động. Mã cũ không đọc và không dọn thư mục `harness-pages/`: chữ, bản ghi lời và ghi chú của tệp bị xóa sau khi quay lui vẫn nằm trên đĩa. Chúng được dọn khi mã mới chạy lại. Xóa tay thư mục đó khi app đã dừng thì mất luôn bản chép lời của các bản ghi âm. Không có thay đổi cơ sở dữ liệu.

## 5. Kết quả đo (2026-12-31)

Chạy trực tiếp với model server (Qwen3.5-9B, một chỗ, nhiệt độ 0) bằng `python -m benchmarks.whole_notes_kept`. Máy chủ lúc đó có phiên khác cùng dùng nên thời gian chỉ so được trong cùng một lần chạy. Các điều cần tìm được chọn trước lần chạy đầu và không đổi.

| Tệp | Mốc | Trước | Nay: ghi chú | Nay: câu tóm tắt |
|---|---|---|---|---|
| Báo cáo năm, PDF 138 trang, 10 chương | 9/10 | 5/10 (17 phần, 169 giây) | 10/10 (2 phần, 18 giây) | 10/10 |
| Cùng báo cáo, tệp Word | 9/10 | chưa đo | 10/10 (2 phần, 25 giây) | 10/10 |
| 10 ADR của kho này nối lại, 160 KB, không có câu lặp | 8/10 | ghi chú 5/10, tóm tắt 5/10 | 8/10 | **7/10, chưa đạt** |
| Cùng văn bản, bỏ dấu đề mục | không kém trước | chưa đo riêng | 6/10 | 4/10 |

- Lời dặn và số ô được chỉnh qua 18 lần chạy trên văn bản ADR: ghi chú được 6 đến 10/10, câu tóm tắt 3 đến 7/10. Bản được giữ không phải bản cao nhất về ghi chú (10/10, đọc 108 giây) mà là bản đọc nhanh hơn (91 giây) với câu tóm tắt ngang nhau. Vì chỉnh trên chính văn bản này, kết quả ở tệp khác có thể thấp hơn.
- Các điều thiếu trong câu tóm tắt là "102 mẫu" (tóm tắt ghi số mới hơn là 111), "5 phút" và "thắng 17".
- Đọc từng phần xen kẽ cách cũ và cách mới trên văn bản ADR, một chỗ: 79 và 93 giây (lần khác 84 và 89 giây).
- Danh sách hợp đồng của báo cáo PDF trước khi có bước tìm mục bị sót: 36 trên 37, cả cách cũ và cách mới; cả 36 đúng chương. Năm câu hỏi về chương được host lọc và đếm đúng theo danh sách đó, kể cả câu không dấu.

Đo phần danh sách và bảng, gọi thẳng model server qua đúng mã của app (chưa chạy cả app). Máy chủ ở nhiệt độ 0 nên hai lần chạy cho kết quả giống hệt nhau; lần hai không phải là một phép thử độc lập.

| Phép thử | Trước | Nay |
|---|---|---|
| Báo cáo năm, PDF: hợp đồng tìm được, sai, thừa | 36–37/37 | 37/37, 0, 0 (2 lần; 20 lần gọi, 59 giây CORE) |
| Cùng báo cáo, Word | 36/37 | 37/37, 0, 0 (2 lần; 18 lần gọi, 45 giây CORE) |
| Tệp có 8 gói mua và 5 mã cũ chỉ được nhắc tới | chưa đo | 8/8, không mục thừa (2 câu hỏi, 2 lần) |
| Mười báo giá 21–27 KB, câu so sánh: tên, giá, ngày giao, bảo hành | 2/10 tên đúng | 40/40 ô (12 lần gọi thay vì 22; 27 giây thay vì 37 giây) |
| "Bên nào giao nhanh nhất? Bên nào bảo hành lâu nhất?" | đếm nhầm 11, hai dòng về bộ lọc | đúng cả hai, 2 lần gọi, 5 giây |
| Mười tệp chào giá ngắn (khoảng 1 KB) | chưa đo | 40/40 ô, 3 lần gọi (đọc cả mười tệp trong 1 lần) |
| Danh sách cũ có được dùng lại đúng lúc | 10/14 câu (bản trung gian) | 14/14 câu |
| Model chép lại bảng (5 câu có bảng, mỗi câu 2 lần) | chép ở 3/4 câu | 0/10 |

Lời của các câu hỏi đóng được chỉnh trên chính các câu thử này, nên kết quả ở câu khác có thể thấp hơn.
