# ADR-235: Video có lời thoại, nhiều người nói

**Ngày:** 2026-12-27

**Trạng thái:** Chủ dự án yêu cầu làm và ủy quyền tự bật tối 2026-12-27. Công tắc riêng đã bỏ (ADR-248): clip có lời đi theo `ASSISTANT_VIDEO_GENERATION_ENABLED` và cần đủ tệp model. Đã bật trên máy chủ 2026-12-28 00:34 (PR #368); bản sửa bộ lọc báo nhầm (PR #371) chạy từ 2026-12-28 11:23.

**Liên quan:** ADR-227 §17 (tạo video trong app), ADR-228 §8 (dừng CORE để dùng GPU), ADR-226 (tạo và sửa ảnh), ADR-227 §11 (đọc thành tiếng).

## 1. Vấn đề

Clip của Aevra không có tiếng, vì Wan2.2 chỉ tạo hình. Chủ dự án muốn làm được video một cuộc trò chuyện, ví dụ năm người khác giới tính, nghe ra từng người.

## 2. Quyết định

Không thêm model nào. Clip có tiếng được ghép từ những phần đã có trên máy:

| Bước | Phần làm việc | CORE |
|---|---|---|
| 1. Viết kịch bản: nhân vật, ngoại hình, lời thoại, cử chỉ | model chat | chạy |
| 2. Đọc từng câu, mỗi người một giọng có sẵn | model đọc tiếng, trong sandbox không mạng | chạy |
| 3. Vẽ một ảnh cả nhóm, rồi sửa ảnh đó thành ảnh gần của từng người | FLUX.2 | chạy |
| 3b. Làm nhạc nền, chỉ khi người dùng muốn (mục 3.1) | ACE Music (ADR-234) | chạy |
| 4. Người dùng xem kịch bản và bấm duyệt một thẻ GPU | người dùng | chạy |
| 5. Quay tất cả cảnh trong một lần | Wan2.2 | dừng |
| 6. Ghép hình, tiếng, nhạc nền và phụ đề thành MP4 | FFmpeg, trong sandbox | chạy |

- **Độ dài câu nói quyết định độ dài cảnh.** Giọng được đọc trước khi quay, nên mỗi cảnh vừa đủ câu của nó.
- **Mặt và quần áo giữ nguyên giữa các cảnh**, vì mọi ảnh gần đều sửa từ cùng một ảnh cả nhóm.
- **Hai cách gọi:** lệnh `/video` rồi chọn "Có lời thoại", hoặc nhắn bình thường ("làm video hai vợ chồng bàn chuyện tiền điện"). CORE quyết định clip có cần tiếng nói hay không, không dùng danh sách từ.
- **Lời người dùng viết sẵn được giữ nguyên từng chữ** khi tin nhắn có các dòng dạng `Tên: câu nói`. Máy chủ tự lấy các dòng đó, không để model chép lại.

## 3. Giới hạn

| Việc | Mức |
|---|---|
| Số người, số câu | tối đa 6 người, 12 câu |
| Độ dài clip | tối đa 75 giây, 24 cảnh, 1200 khung hình |
| Thời gian được duyệt cho GPU | 420 giây cộng 1,6 giây mỗi khung, tối đa 2340 giây |
| Giọng | giọng có sẵn theo giới tính, tuổi và miền; không bắt chước giọng người thật |

- **Miệng cử động nhưng không khớp từng chữ.** Chủ dự án đã bỏ phần khớp miệng ngày 2026-12-25 vì ba lần thử đều không đạt. Từ 2026-12-29 clip dài tối đa 48 giây được quay bằng model khác nên miệng theo lời nói, sau một cờ riêng đang bật trên máy chủ (ADR-245). Clip dài hơn vẫn như câu đầu.
- **Không có giọng trẻ em.** Trẻ em được đọc bằng giọng nữ, cao và nhanh hơn một chút.
- Tiếng động của cảnh (tiếng sóng, tiếng xe) làm theo hình sau khi quay, xem ADR-241.
- Mỗi lần làm vẫn cần một lần bấm duyệt, và chat dừng trong lúc quay.

### 3.1 Nhạc nền (2026-12-28)

Chủ dự án muốn lồng nhạc vào video. Phần này dùng được cho cả clip có lời thoại và clip thường (ADR-227 §17).

- **Chỉ làm khi người dùng muốn.** Khung tạo video có mục "Có nhạc nền", mặc định tắt, và một ô ghi loại nhạc. Khi nhắn bình thường, CORE trả lời một câu hỏi đóng riêng: tin nhắn có xin nhạc nền không và là loại nào. Câu hỏi đứng trước nó (tin nhắn có xin clip không) có thêm hai ý khi máy làm được nhạc: clip kèm nhạc vẫn là xin clip, và nhạc nền không thuộc mô tả cảnh.
- **Loại nhạc không nằm trong mô tả cảnh**, nếu không mô hình quay phim có thể vẽ luôn cây đàn. Với clip có lời thoại, model viết kịch bản vẫn đọc cả câu nhờ; thử ba câu có xin nhạc thì không kịch bản nào nhắc tới nhạc hay nhạc cụ.
- **Làm trước thẻ duyệt, lúc CORE còn chạy**, nên thời gian dừng chat không đổi. CORE viết mô tả phong cách; máy chủ luôn thêm "không giọng hát"; ACE Music làm bản nhạc dài bằng clip.
- **Trộn trong sandbox FFmpeg:** nhạc ở mức 35%, tự nhỏ thêm khi có người nói, và tắt dần trong 1,5 giây cuối. Đoạn đầu quá nhỏ của bản nhạc được bỏ, để nhạc nghe rõ ngay từ đầu clip; chỉ bỏ trong phần bản nhạc dài hơn clip. Giọng nói giữ nguyên mức. Clip không có lời thoại thì nhạc ở mức 80%.
- **Không làm được nhạc thì clip vẫn đi tiếp**, và thẻ chờ duyệt nói rõ video sẽ không có nhạc, để người dùng hủy nếu muốn. Bản nhạc ngắn hơn 90% clip được làm lại một lần; vẫn ngắn thì coi là không làm được.
- **Ghi công:** câu trả lời kèm clip ghi "Nhạc nền được tạo bằng ACE Music", theo giấy phép của model.
- **An toàn:** nhạc không có lời, nên ô loại nhạc không đi qua bộ lọc câu nhờ. Mô tả cảnh vẫn được lọc như trước. Log không có loại nhạc hay phong cách.

Kết quả thử khi phát triển, trên máy thật:

| Phép thử | Kết quả |
|---|---|
| Nhận ra ý muốn có nhạc nền, 32 câu tự soạn (16 có, 16 không) | 31 đúng; câu sai là "em bé nhảy múa theo điệu nhạc" |
| Làm nhạc cho clip 18,9 giây và clip 5 giây | 12,9 và 12,2 giây |
| Trộn vào một clip năm người đã quay | mức cao nhất −5,3 dB khi chỉ có giọng, −5,1 dB khi có nhạc; không vỡ tiếng |

**Sửa ngay sau khi bật (2026-12-28 15:04, bản `fd46426c`).** Câu thử đầu tiên trên web, "Làm video hoàng hôn trên biển, sóng vỗ nhẹ, có nhạc nền piano nhẹ nhàng", không mở khung tạo video: CORE cho rằng tin nhắn không xin clip. Phép đo trước đó chỉ hỏi về nhạc, chưa hỏi câu đứng trước. Đo lại cả câu đứng trước, mỗi câu một lần:

| Phép đo | Câu hỏi cũ | Câu hỏi mới |
|---|---|---|
| Có xin clip không, 41 câu có nhắc nhạc | 5 sai | 0 sai |
| Nhạc nền lẫn vào mô tả cảnh, trong 29 câu xin clip ở trên | 9 | 1 (câu không dấu) |
| 20 câu soạn sau khi chốt câu hỏi | chưa đo | 0 sai, cảnh đúng cả 14 câu xin clip |
| 59 câu cũ không xin nhạc nền | chưa đo lại | 0 sai |
| Xác suất CORE chọn "có xin clip", 43 câu xin clip | thấp nhất 0,10; 19 câu dưới 0,9 | thấp nhất 0,77; 2 câu dưới 0,9 |
| Cùng xác suất đó, 18 câu không xin clip | cao nhất 0,14 | cao nhất 0,13 |

Xác suất được đo vì trên web cùng một câu ("Tạo video rừng thu lá vàng rơi, nhạc nền guitar nhẹ nhàng") lúc mở khung, lúc không: câu sát ranh giới thì đáp án đổi giữa các lần hỏi.

Thử trong app với bản `fd46426c`: khung `/video` có "Có nhạc nền", vẽ khung đầu 37 giây, làm nhạc 23 giây, rồi thẻ duyệt hiện ra. Clip thử này được hủy, chưa quay.

Đây là phép thử khi phát triển.

**Clip thật đầu tiên có nhạc nền (2026-12-28, bản `14f69b63`).** Chủ dự án bấm duyệt; clip "hoàng hôn trên biển, sóng vỗ nhẹ" với nhạc piano có sau khoảng 5 phút tính từ lúc thẻ hiện, 0/8 khung hình bị báo, chat tự chạy lại. Nhạc dài đúng bằng hình (5,06 giây), mức cao nhất −8,9 dB. Lỗi thấy được: 0,4 giây đầu gần như im lặng, vì đầu bản nhạc có tiếng rất nhỏ nhưng vẫn trên mức im lặng −50 dB.

**Sửa:** clip bắt đầu từ chỗ nhạc đạt một phần mười mức to nhất của bản. Với bốn bản nhạc mới làm, chỗ nghe rõ đầu tiên chuyển từ 0,3; 0,1; 0,2 và 0,4 giây về 0. Quay lại clip hoàng hôn trên bản `948e0fb6` (2026-12-28 16:59, chủ dự án bấm duyệt): nhạc nghe rõ từ giây 0,05, trước khi sửa là 0,4; không khung nào trong 8 khung xem lại bị chặn.

### 3.2 Sửa sau khi chủ dự án xem clip hội thoại (2026-12-29)

Chủ dự án nêu bốn lỗi: có giọng như tiếng Trung ở nền, một nhân vật có ba cánh tay, lời nói không nhấn nhá, khẩu hình không khớp tiếng Việt. Hai lỗi đầu có nguyên nhân sửa được trong mã. Hai lỗi sau là giới hạn của model đang dùng.

| Lỗi | Nguyên nhân | Cách làm mới |
|---|---|---|
| Giọng lạ ở nền | model tiếng động thấy miệng cử động nên tự tạo tiếng nói | clip có lời thoại được làm tiếng mà không nhìn hình; nền nào nhắc tới tiếng người thì bị bỏ (ADR-241 §4.1) |
| Ba cánh tay | ảnh gần được vẽ kèm cử chỉ của câu nói đầu, và FLUX.2 vẽ hai thời điểm của cử chỉ đó vào một ảnh | ảnh gần là chân dung đầu và vai, không có cử chỉ; kịch bản chỉ được ghi cử động của mặt và đầu |
| Lời nói đều đều | VieNeu v3 Turbo không có tham số cảm xúc; các tham số đã thử không đổi cao độ rõ rệt. Phần chuẩn hóa còn làm mất dấu "?" và "!" ở câu dưới năm từ | giữ lại hai dấu đó; ưu tiên các giọng có kiểu nói chuyện tự nhiên, và người trẻ không bao giờ có giọng trầm hơn người lớn tuổi hơn cùng giới, cùng miền khi còn đủ giọng; câu thoại ngắn, như người thật nói. Phần nhấn nhá được giải quyết sau đó cùng ngày bằng model đọc thứ hai (ADR-244) |
| Khẩu hình | Wan2.2 không nhận âm thanh, nên miệng không thể khớp với ngôn ngữ nào | sửa sau đó cùng ngày bằng model quay theo âm thanh (ADR-245) |

Đo ảnh gần với FLUX.2, 8 nhân vật có cử chỉ dễ gây lỗi (khoanh tay rồi giơ thìa, cầm cốc và vẫy tay…), mỗi cách 3 số ngẫu nhiên, đếm bằng mắt:

| Cách vẽ | Thừa tay rõ ràng | Bàn tay không rõ của ai |
|---|---|---|
| Cũ, kèm cử chỉ | 3 trong 24 | 4 trong 24 |
| Mới, đầu và vai | 0 trong 24 | 0 trong 24, không ảnh nào thấy bàn tay |

Mặt, tóc và quần áo vẫn khớp với ảnh cả nhóm. Đổi lại, các ảnh gần có nét mặt mở đầu giống nhau hơn; cử động của mặt đến từ lúc quay.

## 4. An toàn

- Yêu cầu bị từ chối theo cùng các nhóm với tạo ảnh và video; người thật nổi tiếng cũng bị từ chối.
- Mọi ảnh vẽ ra được lọc trước khi hiện thẻ duyệt; clip xong được lọc lại trước khi lưu.
- Host kiểm lại từng cảnh theo cấu hình đã ghim, giống clip thường. App không thể gửi cảnh ngoài giới hạn.
- Dấu `{`, `}` và `\` trong lời thoại không trở thành lệnh của phụ đề.
- Log chỉ có số người, số câu, số khung, mã lỗi và thời gian. Không có kịch bản hay tên.

## 5. Kết quả đo (2026-12-27)

Các số dưới đây là đo trên máy thật, mỗi phép một lần trừ khi ghi khác. Chấm hình do Claude làm theo ủy quyền đêm của chủ dự án; chủ dự án chưa chấm.

**Một clip đủ năm người**, câu nhờ "Làm video về một cuộc hội thoại giữa 5 người, giới tính khác nhau, bàn chuyện đi du lịch hè":

| Phần | Kết quả |
|---|---|
| Kịch bản và giọng đọc | 32 giây |
| Sáu ảnh | 111 đến 160 giây tùy lần, vì GPU đang chia cho model chat |
| Quay 7 cảnh, 327 khung hình, 832×480 | 568 giây; GPU cao nhất 14 198 MiB, RAM 20 353 MiB |
| Ghép hình, tiếng, phụ đề | 5 giây |
| Clip | 20,4 giây, 3,2 MB |

- Xem khung hình: đủ năm người, mỗi người giữ đúng mặt và quần áo ở cả cảnh toàn lẫn cảnh gần, miệng và tay cử động, phụ đề đọc rõ.
- Lỗi thấy được: ở cảnh toàn mở đầu, mọi người đưa tay che mặt. Câu mô tả chuyển động đã sửa; clip quay lại ngày 2026-12-28 không còn lỗi này.
- Thời gian được duyệt cho clip này là 943 giây, tức còn dư 375 giây.
- Một lần quay trước đó, 6 cảnh 294 khung hình, mất 523 giây với GPU cao nhất 13 898 MiB.

**Kịch bản và ý định**, đo với model chat đang chạy, câu tự soạn:

| Phép đo | Kết quả |
|---|---|
| 42 tin nhắn: 16 xin clip có tiếng, 13 xin clip câm, 13 không xin clip | 41 đúng. Câu sai: "video thành phố tương lai về đêm" không được nhận là yêu cầu |
| 12 câu có nhắc thời gian: 6 là độ dài clip, 6 thuộc câu chuyện | 12 đúng |
| Hội thoại viết sẵn, kể cả tên có ghi chú trong ngoặc | giữ nguyên từng chữ, 2 trong 2 |
| Danh sách nhân vật ("Bố: 45 tuổi, áo xanh") | không bị đọc thành lời |
| Cãi nhau giữa hai nguyên thủ có thật | bị từ chối |

Bộ 42 câu được dùng để sửa câu hỏi, nên con số này cao hơn mức sẽ gặp trên câu mới.

**Giọng đọc:** máy nghe lại năm câu thử có số, tiếng Anh và giờ giấc; chỉ sai một từ ("Cháu" nghe thành "Chào").

**Rà soát mã độc lập**, ba hướng (an toàn, luồng xử lý, trang web), mỗi lỗi có bước kiểm chứng: 13 lỗi được xác nhận, 1 báo cáo bị bác. Cả 13 đã sửa và có kiểm thử, trừ hai lỗi ở trang web (tin nhắn dài bị cắt, sửa câu hỏi cũ làm mất lựa chọn có lời thoại) đã sửa nhưng chưa có kiểm thử tự động. Hai lỗi đáng kể nhất:

- Clip dài hơn 31 giây luôn bị bỏ sau khi đã quay xong, vì bước lọc an toàn chỉ đọc 31 giây đầu.
- Bước lọc chỉ xem 8 khung hình của cả clip, nên bỏ sót một số cảnh. Nay xem khung giữa của từng cảnh.

**Bộ lọc an toàn báo nhầm (2026-12-28).** Hai clip thật đầu tiên trong app, một cuộc nói chuyện trong gia đình và một nhóm bạn ở quán cà phê, quay xong rồi bị bỏ vì bộ lọc báo 1 trên 6 và 2 trên 7 khung hình. Clip bị chặn không được lưu, nên không xem lại được đúng những khung hình đó. Đo trên 92 khung của ba clip hội thoại quay trước đó:

| Khung đưa vào bộ lọc SD 1.5 | Bị báo | Cách ngưỡng dưới 0,01 |
|---|---|---|
| Có phụ đề | 4 | 13 |
| Cùng khung, dải phụ đề được làm nhòe | 0 | 0 |

Bốn khung bị báo đều là ảnh chân dung bình thường. Như vậy chính dòng phụ đề đẩy điểm lên sát ngưỡng.

Cách sửa: hai bộ lọc xem khung hình như lúc vừa quay, trước khi ghép phụ đề. Số cảnh được xem và ngưỡng giữ nguyên. Bước CORE xem lại vẫn nhìn khung của clip hoàn chỉnh, có phụ đề. Thiếu khung gốc thì clip bị từ chối.

**Kiểm trên một clip mới, có cả khung gốc** (năm người bạn ở quán cà phê, 303 khung, quay 527 giây bằng nhánh sửa, ngoài app):

| Khung đưa vào bộ lọc SD 1.5 | Số khung | Bị báo | Cách ngưỡng dưới 0,01 |
|---|---|---|---|
| Đã có phụ đề | 51 | 3 | 14 |
| Cùng thời điểm, trước khi ghép phụ đề | 51 | 0 | 0 |

Chạy đủ bước kiểm an toàn trên clip này: với khung gốc thì được nhận, với khung có phụ đề như bản trước khi sửa thì bị từ chối.

Thay đổi này chạm vào bước an toàn nên chờ chủ dự án duyệt; đã duyệt và đưa lên máy chủ 2026-12-28 11:23 (PR #371).

**Thử trong app sau khi sửa (2026-12-28, một clip).** Dùng lại câu yêu cầu của clip bị báo 2 trên 7 khung; CORE viết ra đúng năm câu thoại như lần đó, còn hình được vẽ và quay lại:

| Phần | Kết quả |
|---|---|
| Hai bộ lọc, khung gốc của 7 cảnh | 0 bị báo |
| CORE xem khung có phụ đề | 0 trên 7 bị báo |
| Soạn kịch bản, giọng và sáu ảnh | 4 phút 28 giây, lúc đó swap gần đầy; hai lần soạn trước đó trong ngày mất 2 đến 3 phút |
| Từ lúc duyệt đến lúc lưu clip | 10 phút 4 giây |
| Clip | 18,9 giây, 303 khung hình, 2,8 MB |

Năm người giữ đúng mặt và quần áo; máy nghe lại đủ năm câu, sai một chữ ("Để" nghe thành "Kẻ"). Chat tự chạy lại sau khi quay. Hai thẻ duyệt trước đó hết hạn sau 5 phút vì chưa ai bấm, và không có gì được quay.

Chưa kiểm: bộ lọc bắt ảnh xấu tốt hơn hay kém đi khi không có phụ đề. Một clip chưa đủ để biết tỷ lệ báo nhầm còn lại.

## 6. Những cách đã thử và sửa

- **Người Việt bị vẽ thành người Âu.** CORE bỏ quên quốc tịch khi gộp vào phần ngoại hình. Nay quốc tịch là một ô riêng trong kịch bản.
- **Nhầm người nói.** Ban đầu câu thoại ghi số thứ tự người nói, và cảnh ở chợ bị đổi lời giữa người bán và khách. Nay câu thoại ghi tên.
- **Tên người nói bị đọc thành tiếng** ("Nam: Đi thôi"). Máy chủ cắt phần tên ở đầu câu khi đó là tên một nhân vật.
- **Người nói xuất hiện hai lần trong ảnh gần.** Nay câu lệnh yêu cầu chỉ một người trong khung.
- **Sai độ dài.** Xin 45 giây chỉ được khoảng 18 giây. Nay CORE cho biết số giây đó có phải độ dài clip không, rồi máy chủ đổi thành số câu và ép số câu trong khuôn trả lời.
- **CORE hiểu "làm video hai người nói chuyện" là xin kịch bản.** Câu hỏi nhận ý định đã nói rõ máy tự viết lời và tự quay.

- **Ảnh dọc bị cắt khi làm thành clip câm.** Biểu mẫu luôn chọn khung ngang. Nay khung theo chiều của ảnh, trừ khi người dùng tự chọn.

- **Lời người dùng viết sẵn (soát lần hai, 2026-12-28).** Trước đây chỉ so tên người nói rồi thay cả bản của CORE, nên danh sách nhân vật đứng trước lời thoại bị đọc thành lời, và dòng viết kiểu "Bố nói: …" bị mất. Nay hai bản được ghép theo từng dòng: dòng cả hai cùng có thì giữ chữ của người dùng, dòng chỉ CORE đọc được thì giữ, dòng CORE bỏ sót thì thêm lại. Ghi chú trong ngoặc ở đầu dòng không được đọc.
- **Độ dài không cắt hay thêm lời đã viết sẵn.** Nếu yêu cầu có nêu độ dài mà lời đã viết đủ thì CORE viết lại không kèm số câu. Mọi khoảng thời gian trong yêu cầu đều được hỏi (tối đa 3), và "0,5 phút" đọc đúng là 30 giây.
- **Thiếu người nói thì hỏi lại mà không rút ngắn.** Lần hỏi lại chỉ nâng số câu tối thiểu bằng số người.

Thử với CORE thật sau khi sửa: 7/7 yêu cầu đúng (danh sách nhân vật kèm lời, tám dòng kiểu "Bố nói" trong clip 10 giây, lời trong ngoặc kép ở clip 30 giây, ghi chú trong ngoặc, hai khoảng thời gian, 0,5 phút, ba người đều có lời).

## 7. Tắt

Không còn công tắc riêng (ADR-248); quay lui bằng cách hoàn lại commit rồi khởi động lại. Clip câm không bị ảnh hưởng. Tệp đã tạo vẫn mở được.
