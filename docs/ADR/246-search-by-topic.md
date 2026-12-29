# ADR-246: Tìm web theo chủ đề, hỏi trang chuyên trước, máy tìm kiếm sau

**Ngày:** 2026-12-29

**Trạng thái:** Đã viết mã trên nhánh `feat/open-sources-search`, sau cờ `ASSISTANT_SEARCH_OPEN_SOURCES`, mặc định tắt. Bộ 32 câu mới nhất: thắng 17, thua 9, hòa 6 so với cách cũ (mục 4.3).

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
| Luật, thủ tục | Thư Viện Pháp Luật (RSS) và Yandex trong `gov.vn` | Yandex, Mwmbl |
| Game, mua sắm, nấu ăn, còn lại | không có | Yandex, Mwmbl |

### 2.2 Xếp hạng chung

Mọi kết quả vào một danh sách: điểm = độ đúng câu hỏi × (1 + uy tín + độ mới).

- **Độ đúng** so cả từ lẫn cặp từ liền nhau, vì tiếng Việt viết rời từng âm tiết: "sản" trong "thai sản" cũng có trong "sản phẩm".
- **Uy tín** lấy từ danh sách trong `configs/search-sources.json`: trang nhà nước, trang tra cứu, bệnh viện và viện y tế, trang luật, báo lớn, trường học. Trang khác lấy theo thứ hạng PageRank do Common Crawl công bố. Diễn đàn, rao vặt nằm dưới một trang uy tín được ghi riêng ở mức thấp. Trang mạng xã hội luôn xếp cuối.
- **Bài nghiên cứu:** khi CORE cho biết câu hỏi hỏi về nghiên cứu hay bằng chứng, giữ tối đa 2 trong 5 chỗ cho bài từ PubMed, arXiv, OpenAlex có ít nhất 60% từ khóa. Cùng một bài ở nhiều nơi chỉ tính một lần.
- **Độ mới** chỉ tính với câu hỏi về hiện tại.
- Nhân chứ không cộng: khi cộng, trang nhà nước nói về một nghị định khác vượt lên trên trang trả lời đúng mức phạt.
- Tối đa hai kết quả mỗi trang web và hai bài tiếng nước ngoài.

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
- **Chưa sửa:** câu về nghiên cứu có hai bài nghiên cứu trong kết quả nhưng câu trả lời chỉ dẫn báo; câu về luật nêu sai phần phạt thêm theo một trang không chuyên về luật.

## 5. Giới hạn

- OpenAlex không cần khóa nhưng hay từ chối người dùng không có khóa khi hệ thống của họ bận.
- RSS chỉ có tin vài ngày gần nhất. Câu hỏi về tin cũ hơn vẫn dựa vào Yandex.
- Khi cả Yandex lẫn Mwmbl hỏng, app chỉ còn trả lời được chủ đề có trang chuyên. Thử tắt cả hai với 24 câu ở mục 4.1, khi chưa có Wikipedia: 12 câu còn kết quả. Game, mua sắm, nấu ăn thì không còn gì.
- Uy tín của trang không chứng minh nội dung đúng hay còn hiệu lực.

## 6. Tắt

Đặt `ASSISTANT_SEARCH_OPEN_SOURCES=0` rồi dừng và chạy lại core. App quay về đúng đường cũ: Yandex rồi Mwmbl.
