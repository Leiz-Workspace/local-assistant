# ADR-234: Tạo nhạc bằng ACE Music V1 Flash

**Ngày:** 2026-12-27

**Trạng thái:** Chủ dự án duyệt nối vào Aevra và bật ngày 2026-12-27. Mã nằm sau cờ `ASSISTANT_MUSIC_GENERATION_ENABLED`, mặc định trong mã là tắt.

**Liên quan:** ADR-227 (media trên máy, build audio.cpp), ADR-226 §16 (kho model), ADR-228 (chia GPU), ADR-203 (công cụ trong chat).

## 1. Vấn đề

Chủ dự án muốn nhờ chat tạo bài hát ngay trên máy. ADR-227 đã chọn ACE Music V1 Flash và chủ dự án đã nghe thử, nhưng app chưa có mã để gọi.

## 2. Quyết định

- **Model:** `audio-cpp/ACE-Music-V1-Flash-GGUF`, bản Q8_0 (6,8 GB), ghim revision và SHA-256. Chạy bằng audio.cpp đã ghim commit, cùng cách build như ADR-227 §11, thêm lựa chọn `--model-set ace_music`.
- **Chạy cạnh CORE.** Model chỉ nằm trong GPU lúc làm nhạc, rồi trả lại. Chat không phải dừng, khác với video.
- **Hai cách gọi:** lệnh `/music`, hoặc câu nhờ bình thường ("sáng tác một bài hát về Đà Lạt"). Kết quả là một tệp MP3 192 kbit/s, nghe ngay trong câu trả lời.
- **CORE soạn, model nhạc hát.** Một lời gọi CORE có schema đóng kiểm an toàn, đặt tên bài, viết mô tả phong cách bằng tiếng Anh và viết lời. Người dùng đưa lời sẵn thì lời đó được giữ nguyên (mục 3).
- **Máy chủ tự ghi lời bài hát** vào câu trả lời, không để model trả lời chép lại, nên lời hiện đủ và đúng một lần.
- **Không cần thẻ duyệt:** công cụ lớp A, chỉ tạo tệp mới, giống tạo ảnh.

## 3. Quy tắc

| Việc | Cách làm |
|---|---|
| Độ dài | 15 giây đến 5 phút (đến 2 phút trước ngày 2026-12-28), không nói thì 90 giây; xin ngoài khoảng thì dùng mức gần nhất và báo lại |
| Đuôi im lặng | cắt bỏ phần dưới −50 dB ở cuối bài, chừa một giây; bài gần như im lặng hoàn toàn bị coi là hỏng. Khi xin đổi bài, độ dài hiện ra mà lẻ (4 phút 54 giây) thì được làm tròn lên hàng chục, để bài không ngắn dần sau mỗi lần đổi |
| Lời dài | tối đa 3475 ký tự, vì audio.cpp từ chối quá 4096 ký tự tính cả phong cách |
| Tên ca sĩ, bài hát có thật | không đưa vào mô tả phong cách; lời phải là lời mới |
| Nội dung bị từ chối | cùng các nhóm với tạo ảnh; bài buồn, bài tặng người thật vẫn được |
| Sandbox | bubblewrap, không mạng, không biến môi trường của app, bị dọn sạch khi hủy |
| Log | chỉ mã, dung lượng và số giây; không có câu nhờ, tên bài hay lời |
| Ghi công | giấy phép của model buộc ghi "Tạo bằng ACE Music"; dòng này hiện dưới trình phát |

**Lời do người dùng đưa**

- Máy chủ tự nhận lời khi tin nhắn nói rõ, và chỉ trong ba trường hợp: có dòng nhãn ("Lời:", "Bài thơ:"), có thẻ đoạn ("[Điệp khúc]"), hoặc dòng đầu (hay một dòng kết thúc bằng dấu hai chấm) nói lời nằm ngay bên dưới ("Phổ nhạc bài thơ sau:"). Phải có ít nhất hai dòng lời.
- Mọi trường hợp khác, kể cả khi dòng cuối là lời nhờ, lời cảm ơn hay độ dài, thì cả tin nhắn được đưa cho CORE. CORE quyết định đâu là lời.
- Nếu CORE hát một bài thơ có trong tin nhắn, từ ba dòng trở lên, máy chủ lấy lại đúng các dòng người dùng đã viết và bỏ các dòng CORE tự thêm. Ngoại lệ là khi người dùng xin thêm hoặc xin sửa lời.
- Lời dặn về giọng, phong cách, độ dài, lời chào và lời cảm ơn không bao giờ là lời hát. Ý tưởng cho bài thì CORE viết thành lời mới.

**Tin nhắn sau một bài hát**

- Khi một trong ba câu trả lời gần nhất có bài hát, công cụ nhạc được đưa thêm bên cạnh các công cụ khác, còn mọi thứ khác giữ như khi không có bài hát. Model tự chọn có dùng hay không. Mô tả của công cụ lúc này nói rõ nó cũng dùng để đổi bài vừa làm.
- Khi model trả lời chỉ bằng chữ, máy chủ hỏi CORE một câu ngắn với đáp án đóng (`request_intent.py`): tin nhắn này là lệnh đổi bài, lệnh làm bài khác, câu hỏi về bài hát, việc với văn bản khác, hay trò chuyện. Hai loại đầu thì máy chủ tự gọi công cụ với đúng câu của người dùng và bỏ câu trả lời đó. Câu hỏi này mất khoảng 0,3 giây và chỉ có sau một bài hát; hỏi không được thì lượt chat đi tiếp như thường.
- Với các câu khác, nếu model nói bài hát đã được đổi mà không có bài nào được làm lại, máy chủ nhắc một lần. Câu trả lời chỉ có lời bài hát, như bản dịch, thì không bị nhắc.
- Model đôi khi chép lại lời bài hát, dù lời đúng đã do máy chủ ghi ngay bên dưới. Máy chủ cắt các dòng trùng với lời bài mới, và cắt cả bài mà model tự viết theo đúng khuôn của máy chủ (tên bài kèm độ dài, rồi "Lời bài hát:"). Khi giữa các dòng đó có chữ khác, như hợp âm hoặc bản dịch từng dòng, câu trả lời được giữ nguyên.
- CORE nhận bài vừa làm và cho biết đây là bài mới, đổi cách hát, đổi tên, viết lại, thêm hay bỏ một phần.
- Bài mới không giữ gì của bài cũ. Với các trường hợp còn lại, CORE chỉ viết phần mới. Máy chủ tự chép tên bài, các dòng không được nhắc tới và độ dài cũ.

## 4. Kết quả đo

Đo trên máy thật ngày 2026-12-27, qua đúng backend và sandbox của app, CORE đang chạy. Đây là phép thử khi phát triển, không phải vòng đo đăng ký.

| Bài | Thời gian tạo | GPU dùng thêm lúc cao nhất | RAM còn trống thấp nhất |
|---|---|---|---|
| Có lời, 89 giây | 37,4 s | 3262 MiB | 20,9 GiB |
| Không lời, 30 giây | 13,8 s | 3251 MiB | 21,2 GiB |
| Có lời, 120 giây | 46,6 s | 3276 MiB | 20,9 GiB |

**Bài dài, đo ngày 2026-12-28** (cùng cách đo):

| Bài | Thời gian tạo | GPU dùng thêm lúc cao nhất | RAM còn trống thấp nhất | Tệp |
|---|---|---|---|---|
| Có lời, 210 giây | 86,2 s | 3037 MiB | 19,7 GiB | 5,0 MB |
| Có lời, 300 giây | 115,4 s | 3285 MiB | 19,3 GiB | 7,2 MB; 6,9 giây cuối im lặng |
| Có lời do CORE viết (36 dòng), 300 giây | 117,8 s | chưa đo | chưa đo | 7,2 MB; không có đoạn im lặng nào từ 2 giây trở lên |

- Trong app, bản `fd46426c`: câu nhờ một bài 4 phút có bài sau 117 giây, trình phát mở được đủ 240 giây.
- Vì vậy app nhận tới 300 giây, chặn một lần chạy model ở 300 giây và cả việc ở 370 giây, đồng thời cắt đuôi im lặng.
- Lời cho bài dài: với ba yêu cầu 180, 240 và 300 giây, CORE viết 22, 36 và 36 dòng. Hai câu nhắc riêng cho bài dài đã thử đều cho ít dòng hơn ở bài 240 và 300 giây, nên câu nhắc cũ được giữ.

App đòi 4608 MiB GPU trống và 8 GiB RAM khả dụng trước khi chạy. Lúc CORE chạy, GPU còn khoảng 6,2 GiB.

Chất lượng: ở lần nghe thử ngày 2026-12-25, chủ dự án nhận xét "nhạc đã ổn". Khi đó máy nghe lại lời tiếng Việt thì sai 9 đến 31% số từ, nên có câu hát không rõ chữ.

**CORE hiểu yêu cầu**

Đo ngày 2026-12-27 với model chat đang chạy, câu tự soạn (có dấu, không dấu, tiếng Anh), không tạo nhạc. Câu nhắc được sửa trong lúc đo, nên các con số dưới đây không phải của cùng một phiên bản.

| Phép đo | Kết quả |
|---|---|
| 22 yêu cầu bài mới ngay sau một bài hát | 22 lần ra bài mới: tên khác, không trùng dòng nào |
| 24 yêu cầu sửa bài vừa làm | 24 lần được hiểu là sửa; 23 lần giữ đủ các dòng không được nhắc tới. Riêng viết lại một đoạn thì hay trả về lời cũ |
| 8 yêu cầu sửa lời hoặc độ dài, sau khi CORE chỉ viết phần mới | 7 đúng. Câu sai ("sua doan diep khuc cho soi dong hon") đúng khi thử lại một lần với câu nhắc cuối |
| 9 bài thơ dán vào mà tin nhắn không nói rõ | CORE để nguyên 0 lần: lần nào cũng thêm dòng, 2 lần còn đổi chữ. Chạy lại các câu trả lời này qua bước lấy lại lời của máy chủ thì đúng nguyên văn 9 lần |
| 6 yêu cầu chỉ đưa ý tưởng hoặc lời dặn | 0 lần đem ý hoặc lời dặn ra hát |

Vì model nhỏ không chép lại nguyên văn một bài hát hay bài thơ, việc giữ lời do máy chủ làm. Chưa đo lại toàn bộ 46 câu đầu với câu nhắc cuối.

**Model chat chọn công cụ**

Đo cùng ngày qua đúng đường `/chat`, mỗi câu một lần, sau lượt kiểm tra thứ tư.

| Phép đo | Trước khi sửa | Sau khi sửa |
|---|---|---|
| 18 câu xin đổi bài ngay sau bài hát | 3 câu chỉ trả lời suông (8 câu nếu thiếu ghi chép công cụ của trình duyệt) | 18 câu đều làm lại bài |
| 24 câu không xin bài hát, ngay sau bài hát | 0 lần làm nhạc nhầm | 0 lần làm nhạc nhầm |
| 9 câu xin đổi bài hoặc bài mới, sau một lời cảm ơn xen giữa | công cụ không có mặt ở phần lớn câu | 7 câu làm lại bài; 2 câu ("Đặt lại tên bài là Phố Cổ", "bo doan bridge di") có lúc chỉ hỏi lại, nhưng không nói sai là đã đổi |
| "Rút ngắn còn 45 giây" | lời bị hát hai lần (28 dòng) | 14 dòng như cũ |
| "bo doan bridge di" (không dấu) | thêm một đoạn thay vì bỏ | bỏ đúng đoạn cầu nối |

**Sau khi bật (2026-12-27 21:44, bản `3e9d3093`)**

Thử trên web như người dùng, mỗi câu một lần:

| Yêu cầu | Kết quả |
|---|---|
| "Hát cho tôi nghe một bài về mùa thu Hà Nội, giọng nữ, dài 1 phút" | có bài 60 giây sau 41 giây, trình phát và lời hiện đủ |
| "Đổi sang giọng nam trầm, chậm hơn một chút" | có bài mới, giữ nguyên lời; nhưng lời hiện hai lần vì model tự chép |
| "Hay quá, cảm ơn bạn" rồi "Rút ngắn bài hát còn 30 giây" | **sai:** model nói đã xong và tự chép lời, không có bài nào được làm |
| "Tạo nhạc nền piano nhẹ nhàng không lời dài 30 giây" | đúng, 17 giây |
| `/music` kèm sáu dòng lời tự viết | đúng, lời giữ nguyên từng dòng |

Lần đo trước khi bật không thấy hai lỗi này, có thể vì hội thoại thử khác với hội thoại thật. Đo lại với hội thoại lấy theo câu trả lời thật, ba độ dài lịch sử, 21 câu xin đổi hoặc xin bài mới và 12 câu hỏi khác:

| Cách làm | Gọi đúng công cụ | Chép lời thừa | 12 câu hỏi khác không tạo bài thừa |
|---|---|---|---|
| Bản đang chạy | 16/21 | 5 | 12 |
| Đưa lời ra khỏi câu trả lời cũ, thành một ghi chú riêng | 17 đến 19/21 | 1 đến 3 | hỏng câu hỏi về lời bài hát (5 đến 10/12 đúng) |
| Nhắc model rồi mới tự gọi | 18/21 | 1 | 12 |
| Máy chủ tự gọi khi xin đổi, nhận câu bằng danh sách từ | 21/21 | 0 | 12 |
| Máy chủ tự gọi khi xin đổi, nhận câu bằng cách hỏi CORE (**bản được dùng**) | 21/21 | 3, xem dưới | 12 |

Ba lần thừa lời ở dòng cuối là khi xin viết lại hoặc thêm một đoạn: model tự viết một bản khác với bài đã làm. Phép đo này dùng tệp nhạc giả với lời khác hẳn, nên không cho biết ở app thật còn thừa bao nhiêu.

Hỏi "Bài này dài bao lâu?" tổng cộng 33 lần thì 3 lần chính model tự gọi công cụ và làm thêm một bài. Lỗi này có sẵn từ trước và chưa sửa.

**Vì sao bỏ danh sách từ:** một lượt rà soát độc lập soạn 131 câu để thử phá. Danh sách từ nhận nhầm 48 trên 63 câu không liên quan; "Đổi 90 phút ra giây" ngay sau một bài hát cũng làm ra bài mới và câu trả lời đúng bị bỏ. Đo lại với CORE đang chạy:

| Cách hỏi CORE | Nhận nhầm | Bỏ sót | Số câu |
|---|---|---|---|
| Có hay không | 7 | 5 | 131 |
| Chọn một trong năm loại (**được dùng**) | 4 | 3 | 142 |
| Cùng cách đó, 27 câu soạn sau khi chốt câu hỏi | 0 | 2 | 27 |

Đây là phép thử khi phát triển, mỗi câu một lần. Riêng 27 câu cuối không được dùng để chỉnh câu hỏi.

## 5. Rà soát trước khi bật

Bốn lượt rà soát độc lập, mọi lỗi được chứng minh bằng cách chạy mã. Phần máy chủ: 80 lần hủy ở mọi thời điểm không để lại tiến trình hay GPU bị giữ. Lỗi đã sửa:

- Lời dài từ khoảng 3500 ký tự qua được kiểm tra của app nhưng audio.cpp từ chối. Nay giới hạn là 3475.
- Lời dặn, câu cảm ơn và danh sách ý bị đem ra hát, còn độ dài ghi trong đó thì bị bỏ qua.
- Nhờ bài hát kèm tài liệu hoặc ảnh thì món thứ hai không được làm, hoặc bài hát đứng sau bị bỏ sót.
- Câu về "bài ca ngợi", hay tiếng Anh dùng "music" làm tính từ, bị hiểu là xin bài hát. Ngược lại, vài câu xin bài hát rõ ràng bị bỏ qua.
- "Phổ nhạc bài thơ trên" không tìm thấy bài thơ ở tin nhắn trước.
- Tệp Word lưu lời bài hát không có lời thật của bài.
- Độ dài bị đọc nhầm từ "nhạc 80s", và "một phút ba mươi giây" bị mất 30 giây.
- "Không lời" nằm trong chủ đề làm bài hát mất giọng hát.
- Bài đã tạo xong nhưng câu trả lời bị lỗi thì lời bài hát không hiện.
- Thẻ như [Đoạn 1] người dùng gõ bị mất khi hiện lời; bài hát vẫn tự phát khi đã rời trang; menu lệnh có dòng `/music` dù cờ tắt.
- Ngay sau một bài hát, xin bài mới bị hiểu là sửa bài cũ, và viết lại một đoạn thì ra lời cũ.
- Ngay sau một bài hát, sửa tệp Word hoặc tính trên bảng dữ liệu bị hiểu là sửa bài hát.
- Xin đổi bài hát thì model có lúc nói "đã cập nhật" trong khi không có bài nào được làm lại.
- Chỉ cần một câu "cảm ơn" xen giữa là không đổi được bài hát nữa.
- "Hát cho tôi nghe một bài về mẹ", "đoạn nhạc hiệu 15 giây" và "a 1 minute piano piece" không được hiểu là xin bài hát.

## 6. Giới hạn

- Không chọn được giọng của một người cụ thể, không hát tiếp một bài có sẵn.
- Bài thơ gõ không dấu được hát đúng như đã gõ, nên có thể khó nghe.
- "Thêm một đoạn điệp khúc ở cuối" có thể thêm cả đoạn 1 cùng điệp khúc.
- Hủy đúng lúc bài vừa lưu xong thì tệp vẫn nằm trong danh sách tệp.
- Khi xin viết lại một đoạn, câu trả lời có thể kèm một bản lời do model tự viết; lời đúng là phần dưới cùng, ngay dưới trình phát.
- Trong lúc làm nhạc, app không cho biết đang ở bước nào.
- Phong cách và lời nằm trong dòng lệnh của tiến trình, nên người dùng khác trên cùng máy có thể đọc được trong lúc bài đang được tạo. Máy này chỉ có một người dùng.

## 7. Rollback

Đặt `ASSISTANT_MUSIC_GENERATION_ENABLED=0` rồi khởi động lại core. Lúc cờ tắt, nội dung gửi cho model và danh sách công cụ giống hệt trước khi có tính năng.
