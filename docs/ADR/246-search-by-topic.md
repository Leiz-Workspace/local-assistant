# ADR-246: Tìm web theo chủ đề, hỏi trang chuyên trước, máy tìm kiếm sau

**Ngày:** 2026-12-29

**Trạng thái:** Đang chạy trong app từ 19:51 ngày 2026-12-29 (PR #393); việc chỉ hỏi Mwmbl khi Yandex hỏng chạy từ 00:49 ngày 2026-12-30 (PR #394). Công tắc dùng thử `ASSISTANT_SEARCH_OPEN_SOURCES` bật. Bộ 32 câu: thắng 17, thua 9, hòa 6 so với cách cũ (mục 4.3). Mục 9 (tra trước câu về luật và nghiên cứu) đã đo và chạy trong app từ 12:46 ngày 2026-12-30 (PR #399).

**Liên quan:** ADR-203 (vòng agent, công cụ `web.search`), ADR-229 (khóa API và `/web/search`), PR #360 (Yandex chính, Mwmbl dự phòng).

## 1. Vấn đề

- App tìm web chỉ qua hai máy tìm kiếm, Yandex và Mwmbl. Nếu một ngày cả hai chặn hoặc đóng thì app không còn đường nào.
- Google chặn SearXNG bằng CAPTCHA, còn API trả tiền trái quy định "không dùng dịch vụ tính tiền theo lượt". App không vượt lớp chống bot.
- Yandex đọc tiếng Việt tốt nhưng ít ưu tiên trang đáng tin: trong 6 câu về luật, y tế, ngày nghỉ chỉ có 1 trên 60 kết quả là trang nhà nước.

Tự thu thập cả web không làm được trên máy này: một lần quét của Common Crawl đã khoảng 97 TiB.

## 2. Quyết định

### 2.1 Thứ tự hỏi nguồn

1. CORE trả lời một câu hỏi đóng: câu này thuộc chủ đề nào, đối tượng là gì, từ khóa tiếng Anh, có cần tin mới không, có hỏi về nghiên cứu không. Quá 2,5 giây hoặc lỗi thì coi như không rõ chủ đề và sang bước 3.
2. Hỏi thẳng các trang chuyên của chủ đề đó, cùng lúc, tối đa 2,5 giây.
3. Chưa đủ thì hỏi Yandex.
4. Chỉ khi Yandex hỏng hoặc không có kết quả nào thì mới hỏi Mwmbl (sửa ngày 2026-12-29, lý do ở mục 4.4).

"Đủ" là có ít nhất ba trang vừa đúng câu hỏi vừa đáng tin, mỗi trang web tính tối đa hai.

| Chủ đề | Hỏi trước | Hỏi sau |
|---|---|---|
| Kiến thức chung | Wikipedia tiếng Việt, tiếng Anh | Yandex, Mwmbl |
| Tin tức | VnExpress, Tuổi Trẻ, Thanh Niên, Dân Trí, VietNamNet, VTV (RSS) | Yandex, Mwmbl |
| Sức khỏe | Wikipedia, PubMed, Sức khỏe & Đời sống (RSS) | Yandex, Mwmbl |
| Khoa học | PubMed, arXiv, OpenAlex, Wikipedia | Yandex, Mwmbl |
| Lập trình | Stack Overflow | Yandex, Mwmbl |
| Địa điểm | OpenStreetMap | Yandex, Mwmbl |
| Luật, thủ tục | Yandex trong trang nhà nước và Thư Viện Pháp Luật, Yandex trong LuatVietnam (mục 9) | Yandex, Mwmbl |
| Game, mua sắm, nấu ăn, còn lại | không có | Yandex, Mwmbl |

### 2.2 Xếp hạng chung

Mọi kết quả vào một danh sách: điểm = độ đúng câu hỏi × (1 + uy tín + độ mới).

- **Độ đúng** so cả từ lẫn cặp từ liền nhau, vì tiếng Việt viết rời từng âm tiết: "sản" trong "thai sản" cũng có trong "sản phẩm".
- **Uy tín** lấy từ danh sách trong `configs/search-sources.json`: trang nhà nước, trang tra cứu, bệnh viện và viện y tế, trang luật, báo lớn, trường học. Trang khác lấy theo thứ hạng PageRank do Common Crawl công bố. Diễn đàn, rao vặt nằm dưới một trang uy tín được ghi riêng ở mức thấp. Trang mạng xã hội luôn xếp cuối.
- **Bài nghiên cứu:** khi CORE cho biết câu hỏi hỏi về nghiên cứu hay bằng chứng, giữ tối đa 3 trong 5 chỗ (trước 2026-12-30 là 2) cho bài từ PubMed, arXiv, OpenAlex có ít nhất 60% từ khóa. Cùng một bài ở nhiều nơi chỉ tính một lần.
- **Độ mới** chỉ tính với câu hỏi về hiện tại, và luôn tính nặng hơn với câu hỏi về luật (mục 9.3).
- Nhân chứ không cộng: khi cộng, trang nhà nước nói về một nghị định khác vượt lên trên trang trả lời đúng mức phạt.
- Tối đa hai kết quả mỗi trang web và hai bài tiếng nước ngoài. Ba chỗ giữ cho bài nghiên cứu không theo hai giới hạn này, vì các bài trong một thư viện là của nhiều nhóm khác nhau.

### 2.3 Bảng uy tín

`scripts/build_source_ranks.py` đọc một lần tệp thứ hạng 2,3 GB của Common Crawl và giữ một triệu tên miền đầu cùng mọi tên miền `.vn`, còn 38 MB tại `~/.cache/aevra/source-ranks/ranks.sqlite`. Dữ liệu này không đưa vào kho mã. Thiếu bảng thì trang lạ nhận chung một mức thấp.

## 3. Riêng tư và an toàn

- Địa chỉ các trang là cố định; câu hỏi chỉ điền vào một tham số. Không dùng khóa, cookie, tài khoản. Trang chuyên chỉ nhận đối tượng hoặc từ khóa tiếng Anh, và chỉ khi câu thuộc chủ đề của nó. Với câu ngắn, CORE có thể chép gần cả câu vào phần đối tượng.
- Nguồn RSS được đọc cả tệp rồi so trên máy nhà, nên báo không biết câu hỏi.
- Wikipedia yêu cầu chương trình ghi cách liên hệ. Chủ dự án tự điền `ASSISTANT_SEARCH_CONTACT`; để trống thì app không hỏi Wikipedia. Dòng này chỉ gửi cho Wikipedia. **Ngày 2026-12-29 chủ dự án chọn không gửi**, nên Wikipedia không được hỏi.
- Không theo chuyển hướng; giải nén đúng một lớp và tối đa 4 MB; XML có khai báo thực thể bị từ chối; giãn cách theo yêu cầu của từng trang (arXiv 3 giây, OpenStreetMap 1 giây).
- Trang từ chối thì nghỉ 5 phút; trang chậm, mất kết nối hoặc máy tìm kiếm lỗi thì nghỉ 1 phút. Chờ tới lượt, hoặc câu trả lời không dùng được do chính câu hỏi, thì không bị nghỉ. Log chỉ ghi chủ đề, số kết quả và tên trang, không ghi câu hỏi.

## 4. Đo

### 4.1 Bộ 24 câu dùng khi viết mã

Mỗi câu 5 kết quả, chủ đề ghi tay. Cách xếp hạng đã được chỉnh theo chính bộ này, nên số dưới đây không phải kết quả nghiệm thu.

| | Cách cũ | Theo chủ đề |
|---|---|---|
| Kết quả từ trang đáng tin (mức từ 0,5) | 32/120 | 58/120 |
| Kết quả từ trang lạ hoặc mạng xã hội (mức tới 0,2) | 48/120 | 21/120 |
| Câu có trang đáng tin đứng đầu | 6/24 | 16/24 |
| Thời gian trung bình, chưa tính CORE | 0,6 giây | 1,1 giây |

### 4.2 Bộ 32 câu mới

Câu và chủ đề đúng được viết trước khi CORE hay cách tìm nào thấy chúng.

**CORE chọn chủ đề:** lần hỏi đầu đúng 31/32, trung bình 0,62 giây, lâu nhất 1,01 giây. Sau đó lời hỏi được sửa hai lần, vì CORE dịch hoặc trả lời luôn phần "đối tượng", rồi vì nhầm vài câu. Bản cuối đúng 31/32 trên chính bộ này và 18/24 trên bộ ở 4.1, nơi mỗi câu chỉ ghi một chủ đề; đa số câu lệch nằm giữa hai chủ đề.

**Kết quả tìm** của bản đầu, dùng chủ đề CORE chọn, chưa có Wikipedia:

| | Cách cũ | Theo chủ đề |
|---|---|---|
| Kết quả từ trang đáng tin | 45/160 | 71/160 |
| Kết quả từ trang lạ hoặc mạng xã hội | 60/160 | 39/160 |
| Câu có trang đáng tin đứng đầu | 10/32 | 18/32 |
| Thời gian trung bình, chưa tính CORE | 0,7 giây | 1,3 giây (lâu nhất 2,8) |
| Người đọc chọn (64 phiếu, 14 phiếu hòa) | 25 | 25 |
| Phiếu "có kết quả đủ để trả lời" | 54/64 | 56/64 |

Hai người đọc là hai agent, xem hai danh sách đã giấu tên và đảo thứ tự. **Kết luận: bản này chưa trả lời tốt hơn cách cũ khi Yandex còn chạy.** Số trang đáng tin tăng là do chính danh sách của app chấm.

Đọc các câu bị thua:

- Sức khỏe và luật: trang bệnh viện và trang luật không có trong danh sách uy tín, nên nhà thuốc, trang bán hàng có thứ hạng cao hơn vượt lên.
- Kiến thức chung: thiếu Wikipedia.
- Khoa học: PubMed, arXiv, OpenAlex có trả bài nhưng bài tiếng Anh thường xếp dưới báo tiếng Việt và không vào năm kết quả cuối.

Số ở mục này thuộc bản trước khi có ba thay đổi: danh sách bệnh viện, viện y tế và trang luật; chỗ giữ cho bài nghiên cứu; và 15 lỗi do rà soát mã tìm ra. Bản hiện tại được đo ở 4.3.

### 4.3 Bộ 32 câu thứ hai, bản hiện tại

Câu mới, viết trước khi chạy và chỉ đo một lần. Chưa có Wikipedia. Ba người đọc (agent) chấm mù mỗi câu; cách tính theo đa số được chốt trước khi chấm.

| | Cách cũ | Theo chủ đề |
|---|---|---|
| Câu thắng (6 câu hòa) | 9 | **17** |
| Phiếu (96 phiếu, 18 phiếu hòa) | 27 | 51 |
| Phiếu "có kết quả đủ để trả lời" | 84/96 | 85/96 |
| Câu có trang đáng tin đứng đầu | 8/32 | 21/32 |
| Thời gian trung bình, chưa tính CORE | 0,7 giây | 1,5 giây (lâu nhất 2,8) |

CORE chọn đúng chủ đề 30/32, trung bình 0,65 giây.

| Chủ đề CORE chọn | Thắng | Thua | Hòa |
|---|---|---|---|
| Sức khỏe | 4 | 1 | 1 |
| Luật | 3 | 1 | 0 |
| Địa điểm | 3 | 0 | 0 |
| Khoa học | 4 | 3 | 0 |
| Kiến thức chung | 1 | 2 | 1 |
| Lập trình | 0 | 0 | 1 |
| Còn lại | 2 | 2 | 3 |

**Kết luận:** cách mới tốt hơn ở bộ này, nhưng 17 so với 9 trên 32 câu chưa đủ để loại trừ may rủi (kiểm định dấu, p khoảng 0,17). Số câu "có kết quả đủ để trả lời" gần như bằng nhau, nên phần hơn nằm ở độ đáng tin của nguồn.

Lỗi thiết kế lộ ra: "vì sao nước biển mặn", "động đất xảy ra như thế nào" được xếp vào khoa học và bị giữ hai chỗ cho bài nghiên cứu tiếng Anh, trong khi người hỏi cần bài giải thích. Sau lần đo, CORE có thêm một ô riêng cho biết câu có hỏi về nghiên cứu hay không, và chỉ khi có thì mới giữ chỗ. Thử với 50 câu mới, nhãn đặt trước khi chạy, chạy một lần: nhận đúng 20/20 câu hỏi về nghiên cứu và 28/30 câu không hỏi. Hai câu nhầm là "cách viết đề cương nghiên cứu khoa học cho sinh viên" và "vì sao trời nồm ẩm ở miền Bắc"; hai câu này vẫn bị giữ chỗ cho bài nghiên cứu. Số đo ở bảng trên là của bản trước khi có ô này và chưa được đo lại.

### 4.4 Năm câu đầu tiên trong app, và lý do đổi bước 4

Bật trong app ngày 2026-12-29 lúc 19:51 rồi hỏi năm câu: cả năm đều có 5 kết quả. Lỗi thấy được:

- **Chậm vì Mwmbl.** Bản đầu hỏi Mwmbl cả khi Yandex đã có kết quả nhưng chưa đủ trang đáng tin. Tối đó Mwmbl lỗi cả năm lần được gọi, và khi hết giờ thì mỗi lần mất khoảng 5 giây. Nay Yandex đã có kết quả thì không hỏi Mwmbl nữa.
- **Đo lại 11 câu của mục 4.3 với chủ đề đã lưu:** câu gặp lúc Mwmbl hết giờ giảm từ 6,1 xuống 0,6 giây và ra đúng năm trang cũ; các câu khác không đổi đáng kể, vì khi đó Mwmbl đang bị tạm bỏ qua. Câu lâu nhất còn 2,2 giây.
- **Chưa biết:** trong lần đo ở mục 4.3, Mwmbl có trả kết quả ở 10 trong 32 câu. Chưa đo lại xem bỏ chúng thì tỉ số 17, 9, 6 đổi thế nào.
- **Đã sửa ở mục 9:** câu về nghiên cứu có hai bài nghiên cứu trong kết quả nhưng câu trả lời chỉ dẫn báo; câu về luật nêu sai phần phạt thêm theo một trang không chuyên về luật.

## 5. Giới hạn

- OpenAlex không cần khóa nhưng hay từ chối người dùng không có khóa khi hệ thống của họ bận.
- RSS chỉ có tin vài ngày gần nhất. Câu hỏi về tin cũ hơn vẫn dựa vào Yandex.
- Khi cả Yandex lẫn Mwmbl hỏng, app chỉ còn trả lời được chủ đề có trang chuyên. Thử tắt cả hai với 24 câu ở mục 4.1, khi chưa có Wikipedia: 12 câu còn kết quả. Game, mua sắm, nấu ăn thì không còn gì.
- Uy tín của trang không chứng minh nội dung đúng hay còn hiệu lực.

## 6. Tắt

Đặt `ASSISTANT_SEARCH_OPEN_SOURCES=0` rồi dừng và chạy lại core. App quay về đúng đường cũ: Yandex rồi Mwmbl.

Phần app tự tra trước (mục 9.2) không có công tắc riêng: nó thuộc về cách trả lời, và tắt theo công tắc mạng trong Cài đặt. Khi `ASSISTANT_SEARCH_OPEN_SOURCES=0`, app vẫn tra trước nhưng chỉ hỏi Yandex rồi Mwmbl, không có phần chọn trang ở mục 9.3.

## 9. Câu về luật và về nghiên cứu: tra trước, trả lời sau (2026-12-30)

### 9.1 Nguyên nhân

Mục 4.4 ghi hai lỗi: câu trả lời bỏ qua bài nghiên cứu, và câu về luật theo trang không chuyên. Khi đọc 22 câu thử thì nguyên nhân lớn hơn nằm trước bước tìm: **model không tìm gì cả**. 7 trong 10 câu về luật được trả lời theo trí nhớ, với nghị định đã bị thay và mức tiền cũ. Sửa cách xếp hạng không giúp được những câu đó.

### 9.2 App tự tra trước

- Trước bước đầu tiên, CORE trả lời một câu hỏi đóng (khoảng 0,5 giây): tin nhắn hỏi về luật, về nghiên cứu, về kiến thức, hay việc khác; và từ khóa để tìm.
- Luật hoặc nghiên cứu thì app tự gọi `web.search` làm bước 0, qua đúng các kiểm tra như khi model tự gọi. Model đọc kết quả rồi mới trả lời.
- **Từ khóa viết theo cách trang luật đặt tên bài,** gồm hai ô: muốn biết gì (chọn trong danh sách: mức phạt, thủ tục, quy định…) và về việc gì. Khi chỉ có một ô, từ khóa giữ cả câu chuyện của người hỏi và không ra trang luật nào.
- Tin nhắn gõ không dấu thì CORE viết lại có dấu trước.
- **Không tra trước** khi: có tệp, ảnh, project, connector hay MCP; tin nhắn chỉ là chào hỏi hoặc nhờ ghi nhớ; có địa chỉ web trong tin nhắn; lượt có công cụ tạo tệp, ảnh, nhạc; hoặc không có `web.search` (tắt mạng, khóa API không có quyền).
- Tin nhắn dài hơn 2.000 ký tự thì không hỏi câu hỏi đóng: lời dặn có thể nằm ở cuối, và chữ trong văn bản dán vào không được gửi ra trang tìm kiếm. Tin nhắn trước đó mà dài như vậy thì cũng không được đọc kèm.
- Tra xong, bước đầu của model vẫn có đủ công cụ, vì model không tự chọn lần tra này. Lần tra hỏng thì cũng vậy, và câu trả lời nói rõ là chưa tra được.
- Loại câu hỏi chỉ áp cho lần tra của app. Trong cùng lượt, model tra tiếp về việc khác thì chủ đề được đọc lại từ đầu.
- Câu hỏi đóng hỏng hoặc hết giờ thì mọi việc như trước.

### 9.3 Chọn trang

- **Luật:**
  - hai lời hỏi hẹp tới Yandex: trang nhà nước cùng Thư Viện Pháp Luật, và riêng LuatVietnam;
  - thêm năm hiện tại vào lời hỏi nếu câu chưa có năm: trong 6 câu thử, số kết quả nói về năm 2026 tăng từ 15 lên 34 trên 60;
  - tuổi của trang là năm mới nhất mà trang nhắc tới, vì các trang này ít khi ghi ngày. Năm cách đây quá 15 năm không tính: đó thường là năm sinh, năm mua hay số tổng đài. Năm trong tên một luật (Bộ luật Dân sự 2015) không tính, vì luật đó có thể vẫn còn hiệu lực;
  - câu hỏi về quy định của một năm đã qua ("lương tối thiểu vùng năm 2022") thì xếp hạng theo năm đó. Câu có một năm cũ thì CORE trả lời thêm một câu hỏi đóng, vì "người sinh năm 1966" hay "đất mua năm 2015" vẫn hỏi quy định hôm nay. CORE chậm hoặc lỗi thì theo hôm nay;
  - giữ ba chỗ cho trang nhà nước và trang luật, nhưng không giữ cho trang chỉ nói về quy định cũ hơn hai năm.
- **Nghiên cứu:**
  - từ khóa tiếng Anh gồm hai ô: thứ được nghiên cứu và kết quả đo. Khi để tự do, CORE thêm các chữ như "scientific studies conclusion" và PubMed trả bài về chuyện khác;
  - giữ ba chỗ cho bài nghiên cứu, chỗ đầu cho bài tổng quan hệ thống nếu có.
- **Khi đọc:** mỗi nguồn ghi rõ là bài nghiên cứu, cơ quan nhà nước, trang luật, báo hay trang khác. Các trang luật nay là một nhóm riêng trong `configs/search-sources.json`, để bệnh viện hay Wikipedia không được coi là nguồn về luật. Model được chỉ rõ các nguồn phải dựa vào; trang luật cũ quá 24 tháng (theo ngày mới nhất trang ghi, hoặc năm trong tiêu đề khi trang không ghi ngày) không nằm trong số đó, trừ khi trang có nói về năm nay. Hỏi về quy định của một năm đã qua thì model được dặn lấy mức của năm đó, không lấy mức mới hơn. Không có nguồn nào như vậy thì phải nói với người hỏi là nên kiểm tra lại.
- Mở trang nói về năm nay trước. Trang từ chối (401, 403, 429) hai lần liền thì một giờ sau mới thử lại; đoạn trích của trang vẫn dùng.
- Bỏ RSS của Thư Viện Pháp Luật: nó chỉ có văn bản vừa đăng, thường không liên quan tới câu hỏi.

### 9.4 Đo (2026-12-30)

Luật đạt được chốt trước khi chạy. Bản cũ là commit `8f475030`. Mỗi bản trả lời mỗi câu một lần, bằng CORE thật và web thật. Hai người chấm độc lập không biết bản nào cũ, bản nào mới, người thứ ba phân xử chỗ lệch.

**Câu về luật** (hai bộ 24 câu, đáp án có nguồn và đã kiểm; bộ hai viết sau khi mã đóng băng, để kiểm chứng lại vì bộ một chỉ vừa đạt ngưỡng +5):

| | Đúng | Thiếu | Sai | Không trả lời |
|---|---|---|---|---|
| Bộ một, bản cũ | 4 | 5 | 15 | 0 |
| Bộ một, bản mới | 9 | 5 | 10 | 0 |
| Bộ hai, bản cũ | 3 | 2 | 18 | 1 |
| Bộ hai, bản mới | 9 | 4 | 11 | 0 |

- Cả hai bộ **đạt**. Gộp 48 câu: đúng từ 7 lên 18, sai từ 33 xuống 21. Bản mới kém hơn bản cũ ở 7 câu (bộ một 2, bộ hai 5): hoặc gặp trang còn ghi mức cũ, hoặc nêu tên nghị định đã bị thay dù con số đúng.
- App tra web ở 48/48 câu; bản cũ 12/48. Trung vị thời gian: bộ một 10,4 lên 11,0 giây, bộ hai 10,6 lên 12,7 giây.

**Câu về nghiên cứu** (20 câu): đúng từ 4 lên 10, thiếu từ 15 xuống 10, sai từ 1 xuống 0; dẫn một nghiên cứu thật từ 8 lên 18 câu. **Đạt.** Trung vị thời gian 12,7 lên 18,2 giây.

**Câu đối chứng** (12 câu không cần tra): nhãn giống nhau, nhưng **trượt** hai điều kiện đã chốt: model tra web ở 3/12 câu (bản cũ 1/12, ngưỡng 1) và trung vị 4,9 lên 9,5 giây (ngưỡng thêm 1,5 giây). Log cho thấy không lần nào là app tự tra: model tự chọn, và thời gian đi theo độ dài câu trả lời, vì hai bản không dùng chung số ngẫu nhiên.
Để tách hai nguyên nhân đó, một phép đo ghép cặp được chốt riêng rồi mới chạy: 30 câu mới, cùng số ngẫu nhiên cho hai bản. App không tự tra câu nào; lời gửi đầu tiên tới model giống từng byte ở 30/30 câu; trung vị chênh lệch 0,63 giây; 4 câu có lời gửi sau đó khác nhau được chấm mù, bản mới không câu nào kém hơn. Kết quả này giải thích, không xóa, lần trượt ở trên.

**Sai lệch so với bản đăng ký:**

- Bản cũ chạy xong bộ một thì một lượt rà soát tìm ra 15 lỗi trong bản mới; mã được sửa và đóng băng lại trước khi bản mới trả lời câu nào.
- Sau khi đo xong cả hai bộ, một lượt rà soát nữa tìm ra lỗi đọc năm (mục 9.3: "sinh năm 1966" bị hiểu là hỏi quy định năm 1966). Phần sửa chỉ đổi lời tìm của 1 trong 48 câu, và làm app bỏ thêm các trang chỉ ghi năm cũ. Lượt rà soát thứ ba tìm thêm sáu điểm quanh phần này và đã sửa. Vì mã đổi sau khi đo, bản cuối được so lại với bản đã đo, dưới đây.

**Bản cuối so với bản đã đo** (luật chốt trước khi chạy; cả 48 câu luật, mỗi bản hai lượt, cùng số ngẫu nhiên, chạy xen kẽ, chấm mù; các câu đã biết nên đây chỉ là phép kiểm bản cuối có kém đi không):

| | Đúng | Thiếu | Sai | Không trả lời |
|---|---|---|---|---|
| Bản đã đo | 29/96 | 23 | 44 | 0 |
| Bản cuối | 26/96 | 22 | 46 | 2 |

- **Không kém theo luật** (được phép kém nhiều nhất 5 câu đúng và 5 câu sai). Ba lượt của bản cuối không tra được web vì mọi máy tìm kiếm cùng quá giờ; chúng vẫn được tính. Bỏ ba cặp đó: đúng 28 và 26, sai 42 và 44 trên 93.
- 14 câu kém đi, 9 câu khá lên. Web tự thay đổi là nguồn dao động lớn nhất: cùng một bản mã, hai lượt chạy nhận trang khác nhau ở 33/48 câu. Khi hai bản nhận cùng một văn bản, nhãn giống nhau ở 50/52 cặp.
- Phép này được làm vì một lượt thử nhỏ trước đó (18 câu từng đúng, một người chấm) chỉ còn 9 câu đúng. Lượt đó chỉ chọn câu từng đúng nên không so được.
- Chạy lặp lại cho tỉ lệ đúng khoảng 30%, thấp hơn 38% (18/48) của lần đo chính. Bản cũ không được chạy lặp; lần đo chính của nó là 15% (7/48).

**Đã thử rồi bỏ:** cho CORE viết lại câu hỏi đầy đủ để tìm thay cho kiểu tên bài. Trên 16 câu đã dùng, số đúng tới được tay model ở 5 đến 10 câu tùy cách ghép, còn cách hiện tại 9 câu.

### 9.5 Giới hạn

- Khoảng một nửa câu về luật vẫn sai, và cùng một câu có thể lúc đúng lúc sai tùy trang tìm được. Phần lớn là vì trang tìm được không có con số cần thiết hoặc còn ghi mức cũ; Thư Viện Pháp Luật không cho chương trình mở trang, chỉ đọc được đoạn trích.
- Model đôi khi vẫn gọi tên nghị định đã bị thay dù con số đúng.
- Câu hỏi về năm cũ: CORE hiểu đúng 36/42 câu thử. Năm trong sáu câu sai là coi như hỏi quy định hôm nay.
- Đây vẫn là thông tin tham khảo, không thay tư vấn pháp lý.
