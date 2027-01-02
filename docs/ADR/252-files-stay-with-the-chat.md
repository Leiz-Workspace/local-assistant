# ADR-252: Tệp ở lại cùng hội thoại, và mười tệp cho một tin nhắn

**Ngày:** 2026-12-30

**Trạng thái:** Đã kiểm bằng test phần mềm và chạy thử nhiều vòng với model thật ngày 31/12/2026 (§7). Đang chạy trên app chính từ 11:33 ngày 31/12/2026 (PR #406).

**Liên quan:** bổ sung [ADR-201](201-aevra-core-and-unrestricted-stacks.md) §2.3 (ảnh của tin nhắn trước), [ADR-208](208-proposed-aevra-context-management.md) (ghép ngữ cảnh) và [ADR-212](212-proposed-o3-native-tool-calling.md) §17 (thứ tự nhường chỗ).

## 1. Vấn đề

- Từ tin nhắn thứ hai, model không còn thấy chữ của tệp đã gửi. Word, Excel và PowerPoint chỉ còn dàn ý; `.txt`, bản quét và PDF không còn gì. Host có thể đem câu hỏi về chính tệp đó đi tìm trên web.
- Một tin nhắn chỉ nhận 4 tệp, và khi đủ 4 tệp thì không công cụ nào chạy được.
- Tệp dài không đủ chỗ bị bỏ cả tệp.

Chữ của tệp không mất: trình duyệt vẫn giữ nó trong bản ghi tin nhắn, chỉ là không gửi lại.

## 2. Quyết định

### 2.1 Tệp của các tin nhắn trước

Trường mới `earlier_files` trong body của `/chat`, `/chat/stream` và `/context/usage`: tối đa 10 tệp, mới nhất trước, mỗi tệp gồm `{name, content, file_id?, cut?, told?}`. `cut: true` nghĩa là `content` chỉ là phần đầu, kể cả khi bước đọc tệp đã cắt sẵn; `content` rỗng nghĩa là chỉ còn tên. Tệp đính kèm của tin nhắn mới (`attachments`) cũng có `cut` khi bước đọc tệp chỉ lấy được phần đầu.

- Tệp đi theo cả hội thoại, kể cả khi tin nhắn mới có tệp đính kèm riêng ("so sánh với tệp trước").
- Tệp dữ liệu của tin nhắn trước (CSV, XLSX, JSON, TSV và tệp chữ dài đã lưu) được tính như tệp dữ liệu của tin nhắn này khi chọn công cụ. "Vẽ biểu đồ" hoặc "tính tổng" ở tin nhắn thứ ba vì thế có `code.run`, và chương trình mở được các tệp đó. Bản đã sửa ("… - bản sửa") thay cho bản gốc, trừ khi người dùng nêu tên bản cũ. Tệp do một chương trình tạo ("… - kết quả", hoặc trùng tên) có thể chỉ là một phần, nên không thay bản gốc và đứng sau các tệp người dùng gửi. Tệp do app tạo chỉ được tính khi hội thoại có tệp người dùng gửi.
- Ảnh không nằm ở đây; ảnh vẫn dùng `earlier_pictures`.
- Lời chào, lời cảm ơn, `/image` và `/music` không đọc tệp cũ, giống như ảnh. Lời chào và lời cảm ơn cũng không mở tệp để sửa và không có dòng nhắc việc về tệp; trước đây "Cảm ơn nhé" nhận lại nguyên câu trả lời trước. Danh sách từ chỉ nhận ra câu ngắn nhất. Với câu khác có từ cảm ơn hoặc chào (tối đa 120 ký tự), hoặc câu không quá ba từ, khi hội thoại có tệp, host hỏi CORE một câu đóng: chỉ cảm ơn hay còn muốn gì (`request_intent.asks_nothing`). Không hỏi khi câu có dấu hỏi, có từ yêu cầu sửa, hoặc là lời đồng ý với một đề nghị. CORE không trả lời được thì lượt giữ nguyên các tệp.
- Phần mở đầu của khối nói đây là phần nền: chỉ dùng cho điều tin nhắn đang hỏi, không viết lại câu trả lời cũ.
- Server ghép các tệp thành **một** khối bằng chứng, đứng cuối, có phần mở đầu cố định nói đây là dữ liệu chứ không phải chỉ dẫn (`earlier_files.py`). Mỗi tệp có một dòng tên, `file_id` nếu có, và dòng nói rõ khi chỉ có phần đầu hoặc không có chữ nào. Tên được đặt trong dấu ngoặc và chữ trong tệp không thể giả làm dòng tên của tệp khác.
- Trình duyệt chỉ giữ chữ của bản gốc. Khi một câu trả lời trước đã tạo bản sửa của tệp ("… - bản sửa") sau khi tệp được gửi, khối tệp cũ hiện **chữ của bản sửa mới nhất** thay cho chữ cũ, với tên và `file_id` của bản sửa; dòng tên có thêm tên và `file_id` của bản gốc, để công cụ vẫn mở được bản gốc khi người dùng hỏi đã đổi gì.
  - Trước đây khối này hiện chữ cũ kèm lời nhắc có bản mới hơn. Model trộn hai bản: tổng 7.165.000 đã đúng, rồi lại cộng thêm khoản 2.500.000 có sẵn trong đó (đo ngày 31/12/2026).
  - Host đọc bản sửa bằng đúng bước trích chữ của tệp đính kèm (`attachments.stored_texts`), trước khi ghép request, cho cả `/context/usage`. Mỗi bản sửa chỉ đọc một lần: kết quả được nhớ theo chủ sở hữu và id (32 bản gần nhất). Bản sửa dài hơn chỗ còn lại thì khối được rút gọn lại trong 32 KiB, như mọi tệp cũ.
  - Lời nhắc cũ chỉ còn khi không đọc được bản sửa (lỗi, hoặc bước trích chữ bận quá 15 giây).
  - **Bản sửa thuộc về tệp nào** được ghi lúc lưu: manifest của bản sửa có `edited_from`, là id của tệp đầu tiên nó được sửa từ đó, kể cả khi sửa nhiều lần (`created_files.copy_sources`). Trước đây host chỉ so tên đã bỏ dấu, nên bản sửa của `luong Hạ.csv` thay mất chữ của `luong Hà.csv`, và hai tệp khác nhau cùng tên `data.csv` cũng bị như vậy. Bản sửa lưu trước thay đổi này không có `edited_from`: host so đúng tên, có dấu, và lấy lần gửi gần nhất trước bản sửa. Khi một chương trình mở nhiều tệp cùng loại mà tên tệp nó viết không cho biết tệp gốc, `edited_from` cũng không được ghi.
  - Cùng quy tắc này chọn tệp cho `code.run` và cho lần sửa sau: một bản sửa chỉ thay tệp gốc của nó.
  - **Gửi lại bản gốc sau khi sửa** nghĩa là người dùng bỏ bản sửa. Kho thường dùng lại tệp cũ khi nội dung trùng, với giờ cũ, nên bản sửa đã bỏ vẫn được coi là mới hơn. Nay tệp đã có bản sửa, hoặc đã có một tệp khác cùng tên gửi sau, thì được lưu thành một mục mới.
  - **Gửi một tệp khác cùng tên sau đó:** dòng tên của tệp cũ, hay của bản sửa từ tệp cũ, nói người dùng đã gửi tệp khác cùng tên, và không còn nói đây là nội dung hiện tại.
  - **Công thức Excel trong bản sửa:** app lưu bảng tính mà không có kết quả công thức. Host tự tính (`edit_plan_tool.copy_results`, ADR-230 §24) và ghi "Aevra tính: …" sau công thức, gồm số, ngày và chữ ngắn. Công thức host không đọc được, công thức phụ thuộc ngày hôm nay, và các sheet vượt 50.000 ô cộng lại thì chỉ có công thức, và model được dặn không tự tính.
  - Trang web gửi `conversation_artifact_ids` cho cả các lần đo ngữ cảnh. Lần đo chỉ với tên tệp (§2.3) không gửi trường này, để host không đưa chữ của bản sửa vào lại.
- Hội thoại có hơn 10 tệp cũ: tệp được nêu tên trong tin nhắn giữ chỗ trước, rồi đến các tệp mới nhất. Danh sách id mở được (`conversation_file_ids`, `conversation_artifact_ids`) và dòng lệnh theo cùng quy tắc.
- Lượt có tệp cũ được tính là có tài liệu của người dùng, nên host không tự tìm web trước. Chữ của tệp cũng tính là chữ ngoài đối với luật ghi nhớ.
- Khi tạo tệp mới, câu hỏi đóng "có cần ảnh cũ không" hỏi luôn về tệp cũ, trong cùng một lần gọi CORE. Trả lời không rõ hoặc bị lỗi thì tính là không cần.

### 2.2 Ngân sách

| Phần | Giới hạn |
|---|---|
| Tệp của tin nhắn mới | 10 tệp, 64 KiB mỗi tệp, 192 KiB cộng lại |
| Tệp cũ | 10 tệp, 32 KiB cộng lại, chữ của chúng không quá phần còn lại sau tệp mới, ảnh cũ và 40.000 byte giữ cho tin nhắn; riêng tên tệp vẫn được gửi khi phần đó đã hết |
| Một request | 240.000 byte ở trang web, 262.144 byte ở server |
| Khối bằng chứng của một request | 15 |

15 khối gồm 10 tệp, 4 chỗ cho kết quả công cụ hoặc ảnh cũ, và 1 khối tệp cũ. Kết quả công cụ vì thế luôn có chỗ: hai luật "chỉ chạy công cụ khi có ít hơn 4 tệp" và mã `tool_evidence_full` được bỏ. `compose_context` vẫn mặc định 4 khối vì benchmark cũ ghim số đó; app truyền số của mình.

Chương trình tính toán (`code.run`) và sửa tệp gắn tối đa 10 tệp (trước là 8); `conversation_file_ids` và `conversation_artifact_ids` cũng nhận tối đa 10 id. Một chương trình tính trên dữ liệu cũng đọc được cả 10 tệp trong một lần chạy (trước là 4), với tổng dung lượng như cũ. Khi các tệp cộng lại quá lớn, chương trình đọc những tệp vừa; model được báo tên tệp còn lại, và người dùng thấy tên đó ngay trên thẻ kết quả.

### 2.3 Thứ tự nhường chỗ

Khi cửa sổ 32K đầy:

1. Khối tệp cũ co lại trước. Thứ tự trong danh sách vẫn là mới nhất trước, nhưng tệp nhỏ được vào đủ trước: tệp nào vừa phần chia đều thì giữ nguyên chữ. Phần còn lại dành cho các tệp dài, mới nhất trước: còn phần đầu, rồi chỉ còn tên, kèm dòng nói chữ không được hiện. Phần đầu được cắt ở cuối dòng hoặc cuối từ nếu chỗ đó nằm trong nửa sau của phần giữ lại, nếu không thì cắt đúng giới hạn. Trang web, dòng lệnh và server dùng cùng quy tắc này. Chỉ khi cả các tên cũng không vừa thì mới bỏ hẳn khối này, trước khi cắt hay bỏ tệp của tin nhắn này.
2. Các cặp hỏi đáp cũ.
3. Tệp của tin nhắn này. Không bỏ cả tệp: tệp nhỏ vào đủ, các tệp dài chia đều chỗ còn lại, mỗi tệp hiện phần đầu. Tệp có `file_id` thì có dòng chỉ cách đọc tiếp; tệp không có thì có dòng nói rõ chỉ thấy phần đầu. Chỉ khi mỗi tệp còn dưới 600 byte mới quay về cách cũ là nêu tên tệp chưa đọc.
4. Kết quả công cụ của lượt, như ADR-212 §17.

Khối tệp cũ không làm mất bước nghĩ của Balanced và Deep, cũng không làm hạ mức nghĩ: ở mỗi mức, khối này co lại trước, rồi bị bỏ hẳn nếu cả tên cũng không vừa, sau đó mới xuống mức nhỏ hơn. Vì vậy với Deep và hội thoại đã dài, câu trả lời cuối có thể đọc ít chữ của tệp cũ hơn bước quyết định.

Ngoài trường hợp đó, bước quyết định và câu trả lời cuối đọc cùng một phần chữ đã rút gọn.

Trang web không tóm tắt hội thoại chỉ vì chữ của tệp cũ: khi request vượt ngưỡng, trang đo lại với riêng tên các tệp cũ và chỉ tóm tắt khi vẫn vượt.

### 2.4 Báo cho người dùng

Khung `context` có thêm `shortened: [{"index": n}]`, cùng cách đánh số với `omitted_evidence`; trang web nêu tên các tệp chỉ được đọc phần đầu. Khi vòng công cụ tự viết câu trả lời, dòng "Lưu ý" ở cuối nêu tên các tệp đó. Trường này không có mặt khi mọi tệp vào đủ.

**Tệp của tin nhắn trước.** Khối tệp cũ có thể chỉ còn phần đầu của tệp, chỉ còn tên, hoặc bị bỏ hẳn. Quy tắc báo:

- Tệp được nhắc tên trong tin nhắn, hoặc câu trả lời dựa vào nó (§2.6): báo mỗi khi câu trả lời không có đủ chữ của tệp đó.
- Tệp khác: chỉ báo khi câu trả lời không có chữ nào của nó, không công cụ nào mở tệp trong lượt, và chỉ một lần trong hội thoại. Trang web và dòng lệnh gửi `told: true` cho tệp mà ghi chú của chúng đã nêu; server tự nhận ra dòng "Lưu ý" trong các câu trả lời trước.
- Host ghi lại từng tệp mà công cụ đã mở. Tệp đã được xem hết trong lượt thì không báo, kể cả tệp của tin nhắn này. Được tính là xem hết: `file.grep` quét hết tệp và hiện đủ dòng của ít nhất một từ (§2.6); các lần `file.read_range` cộng lại phủ hết tệp; `code.run` chạy xong không lỗi; `file.edit_plan` đã làm việc trên tệp. Đọc vài dòng, hoặc chạy chương trình bị lỗi, chỉ tính là đã mở. Tệp chỉ được xem dàn ý hoặc vài đoạn (`file.outline`, `file.search`) thì không bị gọi là "chưa đọc".
- Tệp còn trong kho: dòng báo mời hỏi rõ điều cần tìm. Chỉ tệp không còn được lưu mới có lời mời đính kèm lại.

Khung `context` có trường `earlier_unread: [{"index": n, "shown": "none" | "part", "kept"?: true, "named"?: true}]`, với `index` là vị trí trong `earlier_files` của yêu cầu. Trường này không có mặt khi không có gì cần báo. Trang web lưu tên tệp cùng câu trả lời và hiện một dòng mờ bên dưới. Câu trả lời do vòng công cụ tự viết có cùng nội dung ở dòng "Lưu ý" cuối, và dòng lệnh in một dòng riêng khi máy chủ gửi trường này.

**Hết chỗ mở tệp để sửa.** Tệp của tin nhắn mới chiếm chỗ trước, nên mười tệp mới lấy hết chỗ mở tệp. Nếu tin nhắn yêu cầu sửa một tệp cũ đã nêu tên (mọi loại sửa được), câu trả lời có thêm một dòng nói lượt này chưa mở được tệp đó và vì sao. Khi chỉ có tệp cũ, tệp được nêu tên vào trước, kể cả tệp mã nguồn mà trang web không gửi id trong mười id đầu: id của nó lấy từ `earlier_files`.

**Tệp được nêu tên không còn được lưu.** Khi hội thoại còn tệp khác, host không sửa tệp khác thay cho nó: câu trả lời có một dòng nói tệp đó không còn được lưu và cần đính kèm lại.

Mã lỗi mới: `earlier_files_too_large` (quá 32 KiB) và `earlier_files_invalid` (sai dạng), đều 422.

### 2.5 Kho tệp

Mỗi người dùng được giữ 10 GiB và 5.000 tệp (trước là 1 GiB và 1.000), để tệp của hội thoại cũ không bị xóa âm thầm. Kho vẫn chừa lại 2 GiB trống trên ổ đĩa. Danh sách tệp nằm sẵn trong bộ nhớ, nên việc kiểm chỗ chỉ duyệt danh sách đó; lúc khởi động, kho đọc một tệp mô tả nhỏ cho mỗi mục.

Khi `file_id` của tệp cũ không còn trong kho, khối tệp cũ nói tệp không còn được lưu và không nêu id, nên model không gọi công cụ vào id chết. Nếu người dùng yêu cầu sửa đúng tệp đó, câu trả lời nói rõ tệp không còn được lưu và cần đính kèm lại.

Tệp chữ và tệp mã nguồn ngắn (đến 64 KiB) giờ cũng được lưu trong kho, nên các lượt sau mở lại được bằng id. Chữ dán vào thì không có bản lưu.

**Sửa tệp chữ và tệp mã nguồn** (`text_edit_tool.py`). `file.edit_plan` nhận cả các tệp này và trả về một bản sao cùng loại, cùng cách đặt tên ("tinh_luong - bản sửa.py").

- CORE chỉ viết các cặp "tìm, thay" trên chữ của tệp; host tự thay. Chữ cần tìm phải có đúng một chỗ, trừ khi yêu cầu thay ở mọi chỗ. Kế hoạch không khớp thì hỏi lại CORE một lần. Phần không được nêu trong kế hoạch giữ nguyên từng ký tự, kể cả kiểu xuống dòng.
- Tệp dài hơn 24.000 ký tự, hoặc kế hoạch vẫn không khớp, thì không có tệp mới. Câu trả lời đưa phần chữ đã sửa ngay trong chat và nói rõ không có tệp. Host xét loại của chính tệp cần sửa, nên một tệp Word khác trong hội thoại không làm mất phần chữ đó.
- Lần sửa sau bắt đầu từ bản đã sửa gần nhất, kể cả khi tin nhắn không nhắc đến tệp ("Thêm hàm in báo cáo lương").
- Bản sao được kiểm như chữ thuần rồi so với bản gốc; bản sao JSON còn phải đúng cú pháp nếu bản gốc đúng:
  - CSV và TSV: không được có công thức khi bản gốc không có. Khi bản gốc có, công thức thường như `=SUM(B2:B9)` được thêm, công thức ra ngoài bảng (địa chỉ web, tệp khác, lệnh, hàm ngoài danh sách cho phép) thì không. Host đọc bảng theo cả ba dấu tách `,`, `;` và tab, vì Excel tách theo cài đặt vùng của máy. Ô bắt đầu bằng `-`, `+` hoặc `@` chỉ là công thức khi có lời gọi hàm, lệnh hoặc địa chỉ trang khác; "- đã nộp" và "+84 912 345 678" là chữ thường. Tệp CSV do chương trình viết dùng cùng cách nhận công thức.
  - Markdown: không được thêm thẻ HTML ngoài khối mã, hay liên kết có thể chạy mã (`javascript:`, `data:`…), kể cả khi viết dưới dạng `[x]: …`. Mục lục, liên kết đến tệp bên cạnh, `mailto:` và khối mã trong danh sách thì được thêm.
  - Ký tự điều khiển mà bản gốc đã có (mã màu của nhật ký, ngắt trang) được giữ; ký tự NUL thì không.
- Bản sao không qua được bước kiểm thì lượt kết thúc như khi kế hoạch không khớp: câu trả lời nói lý do và đưa phần chữ đã sửa trong chat.
- Chương trình `code.run` vẫn không được tạo tệp mã nguồn.
- Tệp mã nguồn, và tệp chữ ngắn của tin nhắn trước, chỉ được mở khi tin nhắn có từ yêu cầu sửa; nhờ vậy một ghi chú ngắn không làm mất công cụ tìm web. Khi hội thoại chỉ có các tệp loại này, host hỏi CORE một câu đóng "có muốn đổi nội dung tệp không". Chỉ khi CORE trả lời có thì tệp mới được mở; không trả lời được cũng tính là không, và lượt đó đi như lượt chat thường.
- Câu hỏi đóng về một tin nhắn dài đọc cả phần đầu và phần cuối của tin nhắn, vì yêu cầu thường nằm ở cuối.
- Host chỉ tự chạy lần sửa mà model đã nói nhưng chưa làm khi CORE xác nhận người dùng muốn đổi tệp và tin nhắn chỉ nói về một tệp. Tệp đứng sau "theo", "giống", "dựa trên" là nguồn, không phải tệp cần sửa.
- Trang web gửi id của tệp chữ và tệp mã nguồn sau các loại tệp khác, nên chúng không chiếm chỗ của tệp Word, Excel hay PowerPoint.

### 2.6 Tệp chỉ đọc được phần đầu

Một nhật ký 218 KB chỉ có phần đầu trong ngữ cảnh. Model liệt kê một trong hai lỗi, rồi ở lượt sau gọi lỗi đó là "duy nhất trong toàn bộ nhật ký" (đo ngày 31/12/2026).

- Sau phần chữ của tệp bị cắt có một dòng nói tệp còn tiếp. Dòng này và phần mở đầu của khối yêu cầu: câu trả lời về cả tệp phải tìm bằng `file.grep` hoặc đọc tiếp bằng `file.read_range` trước, không hỏi lại người dùng.
- Khi model viết câu trả lời mà lượt có tệp bị cắt chưa được tìm, host hỏi CORE một câu đóng (`apps/harness/cut_files.py`): tin nhắn hỏi về tệp nào, và với từng tệp bị cắt thì không dùng đến, phần đầu là đủ, hay cần phần còn lại. Câu hỏi nêu tên mọi tệp của lượt. Khi chỉ được hỏi về một nhật ký, CORE coi câu hỏi về hợp đồng là câu hỏi về nhật ký, và người dùng nhận câu trả lời về nhật ký (đo ngày 31/12/2026). Câu hỏi tệp là gì hoặc nói về việc gì thì phần đầu là đủ; tóm tắt toàn bộ nội dung thì cần phần còn lại.
- Nếu cần phần còn lại và tệp còn trong kho, **host tự tìm**; không còn lời nhắc model. Khi bị nhắc, model nói đã tìm mà không gọi công cụ nào. CORE cho tối đa 4 từ ngắn có trong các dòng cần tìm, host chạy `file.grep` với các từ đó, rồi model trả lời từ kết quả. Việc này không áp dụng sau khi lượt đã tạo tệp, sửa tệp hoặc chạy chương trình.
- Bản nháp không bị mất vì lần tìm này:
  - Không có từ nào để tìm, hoặc công cụ tìm bị lỗi: bản nháp là câu trả lời, kèm dòng báo tệp chỉ đọc được một phần.
  - Tìm mà không thấy dòng nào: bản nháp là câu trả lời, kèm dòng nêu các từ đã tìm trong tệp. Ở mức Balanced và Deep, model không suy nghĩ lại sau lần tìm này; nếu suy nghĩ lại, câu trả lời đúng về hợp đồng thành câu về nhật ký.
  - Có dòng khớp: CORE chọn giữa bản nháp và câu trả lời viết sau. Không chọn được thì lấy câu viết sau. Mỗi câu được đưa tối đa 4.000 ký tự, gồm phần đầu và phần cuối, vì hai danh sách của một tệp thường giống nhau ở phần đầu.
  - Tin nhắn hoặc bản nháp nói về cả tệp khác ngoài tệp vừa tìm: bước sau nhận kèm bản nháp và được yêu cầu viết câu trả lời đầy đủ, chỉ sửa phần về tệp vừa tìm. Khi thử với mười tệp, câu trả lời sau chỉ nói về một tệp và đã thay bản nháp. Nay bản nháp được giữ mà không cần hỏi khi câu viết sau chắc chắn thiếu tệp: nó không gọi tên hết các tệp mà tin nhắn hỏi đến và bản nháp có nêu tên, đồng thời số câu ít hơn một nửa số tệp đó, hoặc nó gọi tên một tệp và số vế câu ít hơn số tệp. Từ chung của nhiều tên (`doanh-thu-01.csv`, `doanh-thu-02.csv`) không tính. Câu viết sau không gọi tên tệp nào có thể nói về từng tệp bằng lời khác ("hợp đồng" cho `contract.docx`), nên CORE chọn, và CORE được cho biết tên các tệp đang được hỏi. Khi chỉ có một tệp, model không thấy bản nháp, như trước.
  - Bản nháp được chọn chỉ dựa vào phần đầu của tệp, nên vẫn kèm dòng báo như trước lần tìm.
  - Vòng công cụ dừng mà không có câu trả lời mới (hết giờ, lỗi, câu rỗng hoặc bị cắt): bản nháp là câu trả lời.
- Khi một lần tìm đã thấy dòng khớp, phần đầu của tệp bị cắt chỉ còn khoảng 4 KB trong các bước sau của lượt. Tệp đã có đủ chữ thì giữ nguyên. Khi không thấy dòng nào, phần đầu cũng giữ nguyên.
- `file.grep` đưa cả các dòng khớp đầu tiên và cuối cùng, xen nhau trong giới hạn 50 dòng và 8 KiB, cùng tổng số dòng khớp. Model không còn chọn số dòng tối đa (`max_matches`): khi được hỏi lỗi cuối cùng, model chỉ nhận vài dòng đầu. Mẫu có dấu "|" luôn được đọc là nhiều từ. Mỗi từ có phần chỗ riêng, từ hiếm trước, để một từ có ở mọi dòng không che các dòng của từ khác; kết quả ghi số dòng có từng từ.
- `file.grep` không phân biệt chữ hoa và chữ thường. Tham số `case_sensitive` đã bỏ: model tìm "error" có phân biệt trong nhật ký ghi "ERROR" rồi nói không có lỗi.
- Một lần tìm nhiều từ được tính là đã tìm cả tệp khi ít nhất một từ có mặt trong tệp và mọi dòng của từ đó đều được hiện. Trước đây một từ phổ biến đi kèm làm câu trả lời đủ cả hai dòng ERROR vẫn bị ghi là có thể thiếu. Dòng chép nguyên cả mẫu ("ERROR|FATAL") không được tính là một từ.
- Lần tìm của model không thấy gì, hoặc không từ nào hiện đủ dòng, chưa phải là lần tìm cuối: `file.grep` còn được mời, tối đa 3 lần trong lượt, và host vẫn có thể tìm bằng từ khác. Tệp chỉ có những lần tìm như vậy, của model hay của host, không được tính là đã tìm.
- Khi CORE cũng chỉ nêu những từ model đã tìm mà không thấy, tệp được tính là đã tìm, và câu trả lời kèm dòng nêu các từ đó.
- Các công cụ đọc tệp trong cùng một bước chạy lần lượt. Trước đây lần đọc thứ hai bị từ chối với `read_busy`.
- Câu trả lời dựa vào tệp bị cắt mà không có lần tìm nào thì luôn có dòng báo, cả với tệp của tin nhắn trước. Khi câu hỏi đóng bị lỗi, tệp được tính là có dùng. Tệp mà CORE cho là tin nhắn không hỏi đến thì không báo, kể cả tệp đính kèm ở chính tin nhắn này.
- Khi khối tệp cũ bị bỏ hẳn vì hết chỗ, mọi tệp trong khối được tính là chưa đọc.
- Mỗi tệp chỉ được hỏi một lần trong lượt. Lượt không có tệp bị cắt không có câu hỏi này.

### 2.7 Số liệu lấy từ tệp, không từ trí nhớ

Khi thử ngày 31/12/2026 với mười tệp CSV: chương trình đúng bị lỗi vì tệp không được gắn, rồi model tự ghi số (135.630.000, đúng là 134.500.000). Biểu đồ được vẽ từ số model tự gõ. Câu "tháng nào cao nhất" được trả lời sai mà không dùng công cụ nào.

- **Mọi tệp dữ liệu của lượt được gắn ở mọi lần chạy** `code.run` (tối đa 10, trong giới hạn kích thước), mở được bằng tên thường và bằng `/work/in/<tên>`. Trước đây một tệp chỉ được gắn khi có trong `files`, hoặc khi nguyên tên của nó nằm trong mã; tên ghép trong vòng lặp thì không mở được. `files` nay chỉ cho biết tệp nào được ưu tiên khi không đủ chỗ, và một lỗi trong danh sách này không làm hỏng lần gọi. Phạm vi không rộng thêm: chỉ các tệp của lượt, đọc theo đúng chủ sở hữu.
- **Tên có dấu như `&`, `#`, `'`, `[`** được gắn dưới tên đã thay dấu. Host đổi tên người dùng đặt trong mã thành tên đó, vì model đọc tên gốc ở trên phần chữ của tệp.
- **Chương trình không mở tệp nào** của lượt được xét theo số liệu của nó, không theo việc nó có mở tệp hay không (`program_files.strange_figures`). **Kết quả luôn được giữ.** Bản đầu bỏ kết quả có số lạ, và mất cả biểu đồ đúng: số model tính đúng từ tệp (lãi từng tháng, tổng theo tháng, tỷ lệ giữa các tệp) cũng không nằm sẵn ở đâu, nên host không thể biết chắc số nào là bịa.
  - Host lấy các dãy từ ba số trở lên trong mã (danh sách, bộ số, bảng viết thành chữ) và so từng số với: các ô; tổng, trung bình, tỷ lệ, tổng theo nhãn và số dòng của mỗi nhãn; tổng của từng dòng; tổng và tỷ lệ giữa các tệp; chữ người dùng viết; những gì các bước trước đã đọc. Số viết theo nghìn, triệu hoặc phần trăm (13,05 cho 13.050.000) được tính là khớp. Số đọc được hai cách (`850.000`) được thử cả hai. Tệp JSON, nhật ký và mã nguồn được đọc như chữ.
  - Mọi số đều khớp, chương trình không có dãy số nào, có một dãy đã khớp hết (các dãy khác khi đó thường là màu, năm, độ rộng cột), hoặc host không đọc được hết các tệp: không hỏi gì.
  - Khi có số không nằm ở đâu, host hỏi CORE một câu đóng (`request_intent.needs_files`), nhiều nhất một lần trong lượt, xem số liệu của tin nhắn nằm trong tệp hay không. Nếu có thì model đọc các số đó trong kết quả và được bảo mở tệp tính lại nếu là số tự nhớ; `code.run` còn được mời thêm một lần. Thẻ kết quả, và câu trả lời khi không có lần chạy nào sau đó, nêu các số này và nhắc người dùng đối chiếu. Nếu không, hoặc khi câu hỏi bị lỗi, thì không báo gì. Worker ghi lại các tệp đã mở; đây là căn cứ để nhắc, không phải kiểm soát an ninh.
- **Bảng có tên bảng ở trên dòng tiêu đề.** Khi một chương trình lỗi đã mở tệp như vậy, model được cho biết dòng tiêu đề nằm ở hàng nào, cách đọc (`header=1`, thêm `sep=";"` khi cần) và tên các cột đúng như pandas có: giữ dấu cách cuối, dấu xuống dòng, và năm là số. Tệp CSV có dòng tên bảng không chứa dấu phân cách cũng được nhận ra.
- **Import bị quên.** Chương trình dùng `pd`, `np` hoặc `plt` mà không gán tên đó ở đâu thì host thêm dòng import tương ứng.
- **Gửi lại đúng chương trình vừa lỗi.** Chương trình không chạy lại; model nhận phần cuối của lỗi thật và lời nhắc sửa đúng chỗ, thay cho câu "đã chạy rồi".
- **Sau một chương trình lỗi,** nếu model trả lời bằng chữ thì host nhắc một lần để chạy lại (`agent_loop.CODE_RETRY`), không chỉ với biểu đồ. Bản nháp rời khỏi ngữ cảnh khi chương trình đã chạy lại.
- **Dòng do Aevra tính** (`table_sums.py`) đứng trên phần chữ của tệp CSV và TSV, ở lượt này và các lượt trước: số dòng, và với mỗi cột số là tổng, nhỏ nhất, lớn nhất kèm ô đầu của dòng đó.
  - Dòng này tính từ cả tệp. Tệp chỉ có phần đầu trong ngữ cảnh được đọc từ kho (tối đa 8 MiB); không đọc được thì không có dòng này.
  - Chữ không phải một bảng đều cột thì không có dòng này. Cột có số đọc được hai cách, như `1.234`, thì ghi là không tính. Dòng tổng có sẵn trong tệp không được cộng thêm, và được nêu ra.
  - Chữ của một dòng không đủ để coi nó là dòng tổng: "Cộng tác viên" là một chức vụ, "Tổng doanh thu" là một tổng. Dòng chỉ được bỏ khi số của nó đúng bằng tổng các dòng trên, hoặc các dòng từ dòng tổng trước đó. Tên cột là số (tháng 1, 2, 3 hoặc năm) và tiêu đề báo cáo ở trên bảng được nhận ra.
  - Khi số liệu cho phép hai cách hiểu thì không có dòng này, vì một con số sai mang tên Aevra hại hơn là không có. Ví dụ: dòng "Tổng cộng" không khớp, dòng thuế sau dòng tổng, dòng đầu là `Táo,5`, dấu nháy không đóng.
  - Chữ trong tệp bắt chước dòng này luôn bị đánh dấu `> `, kể cả khi host không tính được dòng nào.
  - **Nhiều bảng cùng tiêu đề** có thêm một dòng ngay sau dòng của tệp đầu tiên: với mỗi cột số, tổng các tệp, tệp có tổng thấp nhất và tệp có tổng cao nhất, tối đa 1.500 byte; cột không đủ chỗ được nêu tên. Khi một tệp bằng tổng các tệp kia, như tệp cả năm bên cạnh các tháng, thì không có dòng này. Model có đủ mười tổng đúng mà vẫn nêu sai tháng thấp nhất. Cột phần trăm và cột khác đơn vị giữa các tệp thì bỏ qua; tệp đã được sửa thì tính theo bản sửa mới nhất, và chỉ khi không đọc được bản sửa đó mới không có dòng này.
  - **Tổng theo nhãn:** khi một cột chữ có không quá 12 nhãn lặp lại, dòng này nêu thêm số dòng và tổng các cột số của từng nhãn (tối đa 2 cột chữ, 900 byte); cột có cùng một giá trị trong mỗi nhãn, như đơn giá, thì nêu giá trị đó.
  - **Mỗi trang tính Excel** là một bảng đều cột cũng có dòng này (`apps/harness/workbook_sums.py`; tối đa 4 trang, 2.400 byte, tệp 2 MiB). Trang có hàng, cột hay trang ẩn, hoặc có công thức chưa lưu kết quả mà Aevra không tự tính được, thì không có dòng.
  - **Số lượng × đơn giá:** khi tệp có đúng một cột số lượng và một cột đơn giá, và chưa có cột thành tiền, dòng này nêu tích của hai cột cho từng nhãn và cho cả tệp. Trước đó model phải viết chương trình, chương trình lỗi ở "35500,50", rồi model tự nhẩm.
  - Giá trị lớn nhất, nhỏ nhất kèm mã và tên của dòng ("NV018 Lê Bình 18"); chỉ có mã thì model gán nhầm tên của dòng khác. Dòng cũng nói phần lẻ viết sau dấu phẩy.
  - Dòng của một tệp dài tối đa 900 byte và 8 cột số. Khi hết chỗ cho phần đầu của tệp cũ, dòng này vẫn được giữ; tệp đó vẫn tính là chưa đọc.

**Bổ sung 2027-01-02**, từ lần thử với UNRESTRICTED:

- **Bảng chép tay.** Model chép 40 dòng từ ngữ cảnh vào chương trình thay vì mở tệp; khi ngữ cảnh thiếu dòng, số đếm sai mà không ai biết. Chương trình không mở tệp nào và chứa từ 10 ô của tệp trong một dãy, mà dãy đó thiếu dòng so với cột của tệp, không có trong lời người dùng và câu hỏi cần tới tệp, thì được coi là chưa xong: model được cho lệnh mở đúng tệp và chạy lại một lần.
- **Chương trình lỗi mà chưa mở tệp nào** (ví dụ gọi `file.read_range` trong mã) được cho biết cách đọc từng bảng của lượt.
- **Dò bảng bằng mắt.** Lượt có bảng CSV hoặc Excel, `code.run` có sẵn mà không chạy, và câu trả lời nêu hơn bốn số không có trong lời người dùng, không phải kết quả của một phép tính đúng viết ngay trong câu đó, không có trong câu trả lời trước hay trong dòng do Aevra tính, và câu hỏi cần tới tệp: model được nhắc một lần để chạy chương trình (`COMPUTE_NUDGE`). Chương trình đó lỗi mà model lại trả lời bằng chữ thì được nhắc sửa và chạy lại một lần nữa; tính xong mà tệp người dùng xin chưa có thì được nhắc tạo tệp.
- **Khi nào cần chương trình.** Khi chữ của tin nhắn chưa nói rõ, CORE trả lời một câu đóng (`request_intent.needs_program`): 39/41 câu thử đúng. Không hỏi khi tin nhắn là một yêu cầu sửa tệp, kể cả "có, làm đi" sau lời mời sửa.
- **`calc` không được mời** ở lượt có tệp dữ liệu và `code.run`.
- Bảng CSV ở mã chữ cũ cũng có dòng do Aevra tính.

Câu "Phòng Kho có bao nhiêu người, lương trung bình, ai nghỉ nhiều nhất" trên tệp hai trang tính: trước khi sửa, khoảng một nửa số lần nêu sai người; sau khi sửa, 12 lần cuối với UNRESTRICTED đúng 11. Lần sai đó chương trình in đúng một người, model đọc thành hai.

### 2.8 Tệp mới không phải là lần sửa

"Tạo tệp Word tóm tắt hợp đồng thuê kho và báo giá kho số 9" được trả lời "Chưa rõ cần sửa tệp nào": câu hỏi đóng về việc sửa không có lựa chọn "tạo tệp mới", nên CORE chọn "sửa tệp".

- Câu hỏi đóng (`request_intent.wants_change`) có thêm lựa chọn `new_file`, và nó không phải là yêu cầu sửa.
- Khi luật tạo tệp đã nhận ra yêu cầu và tin nhắn không có từ sửa nào, host không tự chuyển lượt thành lượt sửa, và model được nhắc tạo tệp. Tin nhắn vừa xin tệp mới vừa có từ sửa thì CORE quyết định.
- Khi chính model gọi `file.edit_plan` ở lượt như vậy thì CORE được hỏi. Luật tạo tệp cũng khớp "Tạo lời mở đầu trong file Word báo cáo", và lần sửa đúng từng bị từ chối mà không hỏi.
- Khi model đã được nhắc mà vẫn chỉ hứa tạo tệp, host tự gọi công cụ tạo tệp với đúng tin nhắn của người dùng (ADR-203 §54). CORE cho biết câu trả lời có phải chỉ là lời hứa hay không; lời khuyên, câu hỏi lại, lý do không tạo được và lúc câu hỏi bị lỗi thì câu trả lời giữ nguyên.
- Tệp cũ được nêu tên trong yêu cầu được đưa cho phần viết tệp trước, đủ chữ khi vừa 24 KB; các tệp khác chia phần còn lại. Khi câu hỏi đóng về tệp cũ bị lỗi, tệp được nêu tên vẫn được giữ.

### 2.9 Câu trả lời nói đúng việc đã làm và đúng phép tính

Các lỗi sau lặp lại ở lần thử ngày 31/12/2026 với tệp mới; mỗi lỗi được phát lại nhiều lần với CORE trước khi chọn cách sửa.

- **Phép tính viết trong câu trả lời** được Aevra tính lại (`written_sums.py`). Model nhẩm `5 × 50.000 × 1,5 = 3.750.000` rồi kết luận trên số đó. Khi có phép tính sai, model được cho biết số đúng và viết lại một lần; nếu vẫn sai, câu trả lời có thêm dòng "Aevra tính lại". Phép tính chỉ bị coi là sai khi sai ở mọi cách đọc số (`1.250` là 1250 hoặc 1,25). Phép tính có ẩn số, đơn vị khác nhau, số dư, cơ số khác, và phép tính sai có sẵn trong tin nhắn hay tệp thì để yên.
- **Lệnh sửa tệp trong lịch sử** mang đúng lời người dùng, vì bộ lập kế hoạch làm theo lời đó (ADR-230 §15.1). Trước đây lịch sử giữ yêu cầu do model viết; khi yêu cầu ấy lẫn việc của tin nhắn trước, câu trả lời kể việc chưa làm: 10/10 lần phát lại. Các câu nhắc trong kết quả công cụ không sửa được lỗi này.
- **Bản nháp nói đã sửa** khi chưa gọi công cụ thì không ở lại trong lịch sử, và kết quả công cụ nêu chữ mới vừa ghi (một thao tác, tối đa 400 ký tự). Cùng với điểm trên: 0/12 lần sai.
- **Câu trả lời nêu cả tệp gửi và bản sao** ("thêm cột vào A, lưu thành bản sao A - bản sửa") không còn bị thay bằng thông báo của host. Câu nói đã sửa "tệp gốc" vẫn bị thay.
- **Câu hỏi về một bản sửa trước đó** không còn kèm dòng "Lượt này không tạo tệp mới nào". Thư mục `/work/out` của sandbox không hiện trong câu trả lời.
- **Giá có phần lẻ** trong bảng tính tạo theo mẫu: CORE luôn chép 35.500,50 thành 35.500. Host trả lại phần lẻ khi số nguyên đó không có ở đâu trong nguồn và chỉ một số trong nguồn khớp với nó.
- **"Không đọc được tệp đính kèm"** dù chữ của tệp nằm ngay trong yêu cầu. Lời nhắc của host nay nói rõ chữ đó là nội dung tệp. Hỏi "đọc giúp mình file này" và hai câu tương tự: ghi chú 8/75 lần sai còn 0/75 ở lượt đo đầu, 2/36 còn 1/36 ở lượt sau; PDF 3/36 còn 0/36; Word 1/36 còn 0/36.
- **Tệp chỉ đọc được phần đầu:** bản nháp nói "có một lỗi duy nhất" làm CORE tin rằng phần đầu đã đủ. Khi CORE trả lời như vậy, host hỏi lại một lần không kèm bản nháp. Trên 57 câu: bỏ sót 4 còn 0, tìm thừa 5 thành 13 (mỗi lần thừa thêm vài giây, và câu trả lời có thêm dòng nhắc là có thể thiếu).
- **Biểu đồ không vẽ được** luôn được báo. Trước đây câu trả lời chỉ hứa "tôi sẽ vẽ". Lỗi của chương trình nay kèm tên các ô công thức chưa có kết quả (pandas đọc là trống), nguyên nhân làm hỏng biểu đồ của một bản vừa sửa.
- **Khi mọi chương trình của lượt đều lỗi,** câu trả lời nêu các số từ bốn chữ số không có trong nguồn nào là do model tự nhẩm.

- **Lũy thừa** (`3³`, `2^5`, `2**3`) cũng được tính lại (2027-01-02). `m²` và `m^2` là đơn vị. Số mũ trên 64, lũy thừa chồng nhau và kết quả quá lớn thì app không xét, để một câu trả lời không thể giữ cả máy chủ. Dấu chấm sau lũy thừa là dấu nhân (`2².3² = 36`). Kết quả đổi sang đơn vị khác (`2^32 = 4 GB`), cách viết đọc được hai nghĩa (`2.3²`, `4.1.10`), căn thức, phân số LaTeX và vế còn ẩn số (`12 - 2 = 2M - M`) không bị báo sai.

### 2.10 Các định dạng khác

- Word, Excel, PowerPoint đời cũ, OpenDocument, RTF, ảnh SVG/EMF/PSD, EPUB, thư EML/MHT, notebook, ZIP, TIFF nhiều trang và PDF hỏng nhẹ được chuyển trong hộp cát sang loại Aevra đọc được, trước khi kiểm tra. Cùng một tệp gửi hai lần cho ra cùng một bản đã chuyển.
- Bản được giữ là bản đã chuyển; bản gốc không được giữ. PDF được làm sạch mất chữ ký số và tệp đính kèm; ZIP, EPUB và EML chỉ giữ phần chữ. Dòng đầu tệp và trường `note` của câu trả lời nói rõ việc này. Điều này nới lỏng ADR-022, vốn từ chối các PDF đó.
- Trang web mang tên `.xls`: ô nào không chắc là số thì giữ là chữ, để "12.500" không thành 12,5. Bảng chữ mang tên `.xls` được giữ thành `.tsv` hoặc `.csv`.
- Tệp văn bản không phải UTF-8 được đổi mã và ghi tên mã cũ.
- Tệp Word hoặc Excel quá lớn được đọc phần đầu, có ghi đến đâu; phép tính trên phần đó không được coi là của cả tệp.
- Trang PDF có chữ gõ kèm hình (hình chiếm 5% đến 95% trang) được đếm và báo "N trang có hình chưa được đọc". Hình chỉ được đọc khi câu hỏi nêu số trang. Biểu đồ vẽ bằng nét vector không được tính.
- Một ảnh đơn không giữ chỗ đọc tệp trong lúc CORE đọc ảnh.
- Dòng lệnh không từ chối khi các tệp cộng lại quá 192 KB mà gửi phần đầu của tệp dài kèm mã tệp.

## 3. Điều không đổi

Lượt không có tệp cũ và không quá 4 tệp, khi mọi thứ vừa cửa sổ, gửi cho CORE đúng từng byte như trước (`tests/test_earlier_files.py`, `tests/test_context_baseline_golden.py`). Ba thay đổi có chủ ý với lượt ít tệp: tệp dài không vừa thì hiện phần đầu thay vì bị bỏ, lượt đủ 4 tệp nay chạy được công cụ, và tệp CSV hoặc TSV có thêm dòng do Aevra tính (§2.7).

## 4. Rủi ro

- **Chậm hơn:** 32 KiB chữ là khoảng 8.000 đến 11.000 token đọc lại ở mỗi lượt. Khi thử, câu hỏi về một tệp ngắn mất 1 đến 4 giây, câu hỏi về mười tệp mất 12 đến 16 giây.
- **Chữ cài trong tệp** (prompt injection) có mặt ở mọi lượt sau. Nó luôn nằm trong khối dữ liệu, nhưng khối dữ liệu không ngăn được model làm theo mọi lần (ADR-221 §10).
- **Thêm một câu hỏi cho CORE** ở mỗi lượt có tệp bị cắt. Khi phải tìm thì thêm một câu hỏi về từ cần tìm, một bước, và một câu chọn câu trả lời. Chưa đo thời gian.
- **Thêm một câu hỏi cho CORE** sau một chương trình không mở tệp nào mà có số không nằm ở tệp, tin nhắn hay bước trước; và khi model đã được nhắc tạo tệp mà vẫn trả lời bằng chữ.
- **Số bịa vẫn có thể lọt:** số trùng ngẫu nhiên với một ô hoặc một tỷ lệ, số không nằm trong một dãy từ ba số, số viết thành phép tính (`13.13*1e6`), dãy bịa đứng cạnh một dãy đúng, và mọi số của một chương trình đã mở một tệp thì host không xét. Khi có số lạ, biểu đồ vẫn hiện, kèm lời nhắc đối chiếu.
- **Lời nhắc đối chiếu có thể thừa:** số model tính đúng theo cách khác (hiệu hai cột, tổng theo tháng của cột ngày, tăng trưởng) cũng bị nêu là không có sẵn trong tệp.
- **Một lần tìm không phải đọc cả tệp:** `file.grep` với từ sai nhưng hiện đủ mọi dòng của từ đó vẫn tính là đã tìm, kể cả khi từ đúng đi kèm chỉ hiện được một phần. Câu hỏi cần đọc cả tệp, như tóm tắt một nhật ký dài, không tìm được bằng từ: bản nháp đi kèm dòng báo.
- **Lượt đầu sau một lần sửa chậm hơn một chút** vì host đọc bản sửa và tính các công thức Excel trong đó.
- **Hai tệp khác nhau cùng tên, và bản sửa lưu trước khi có `edited_from`:** host coi bản sửa là của tệp gửi sau. Nếu nó thật ra là của tệp gửi trước, chữ của tệp gửi sau bị thay nhầm. Bản sửa mới không gặp lỗi này.
- **Tệp cũ không liên quan** có thể lẫn vào câu trả lời của câu hỏi khác. Riêng tệp mới tạo thì có câu hỏi đóng chặn.
- **"Nhớ điều này"** ở lượt có tệp cũ từng thành đề nghị chờ xác nhận. Từ ADR-255 §2.4, bước ghi nhớ của app ghi thẳng, vì nó chỉ đọc chữ người dùng gõ; chỉ lệnh ghi nhớ do model tự gọi còn chờ xác nhận.
- Nhiều tệp hơn thì đếm token nhiều lần hơn: mỗi khối một lần, và tối đa khoảng chục lần khi phải rút gọn.

## 5. Để lại cho sau

- Đọc tiếp nhiều đoạn trong tệp dài: host đọc hết tệp trước khi trả lời, xem [ADR-256](256-long-files-read-in-parts.md). Vòng công cụ vẫn không mời đọc tiếp sau một lần `file.read_range`.
- Khi model gọi công cụ đọc tệp bằng một id đã mất, model chỉ nhận "Tool failed." (`agent_loop.py`). Chưa sửa.
- Giữ chữ của trang quét ở server để không phải OCR lại: đã làm ở [ADR-254](254-scans-read-in-full-in-the-background.md).
- Cho phép tìm web lại ở câu hỏi không liên quan đến tệp.
- Thêm dòng vào bảng Word: đã làm ở [ADR-253](253-files-made-earlier-and-laws-checked-on-the-web.md) mục 21 (PR #405), chạy từ 13:53 ngày 2026-12-31.

## 6. Quay lại

Hoàn tác PR rồi khởi động lại app. Không có cấu hình nào phải đổi. Bản cũ không nhận manifest có `edited_from`: các bản sửa tạo sau khi nạp PR này sẽ không hiện trong app, dù tệp vẫn còn trên đĩa và vẫn tính vào hạn mức. Muốn bản cũ đọc được, dừng app rồi xóa trường này khỏi các tệp `artifacts/<owner>/<id>.json`. Nếu kho đã vượt 1 GiB, bản cũ sẽ xóa các tệp ít dùng nhất ở lần lưu tiếp theo; cần chép ra trước nếu muốn giữ.

## 7. Kết quả thử với model thật (31/12/2026)

Hai bộ hội thoại chạy qua app thật với CORE: 11 hội thoại cũ và 6 hội thoại với tệp mới (Excel 40 nhân viên, CSV 300 dòng, Word, slide, PDF, JSON). Mỗi bộ chạy nhiều vòng trong lúc sửa. Lần cuối của mỗi hội thoại là trên mã gần cuối, và phần sửa sau đó chỉ được thử riêng ở các câu liên quan (9 hội thoại ngắn). Đây là kiểm tra hành vi, không phải tỷ lệ chất lượng.

- Số liệu từ tệp, tệp sửa (Excel, slide, JSON, mã nguồn, ghi chú), tệp tạo mới và câu hỏi lại ở các lượt sau: đúng khi đối chiếu với đáp án.
- Sau lần sửa cuối: biểu đồ tròn trên bản vừa sửa 4/4; hỏi lỗi trong nhật ký 4.000 dòng 2/2; doanh thu theo sản phẩm 2/2, không cần chương trình.
- Phép tính viết trong câu trả lời: 10 câu ở Auto, Balanced và Deep; mọi số cuối cùng đúng hoặc có dòng "Aevra tính lại". Bộ kiểm tra không báo oan câu nào trong khoảng 270 phép tính của các câu trả lời đã lưu.
- **Chưa đạt lúc đo:** thêm dòng vào bảng Word (đã làm sau đó, §5). Khi việc đó hỏng, lượt kế tiếp có lần viết lại một câu mà không lịch sự hơn, vì model lẫn hai yêu cầu.
- **Giới hạn của model còn lại:** đếm cả người chủ trì và mã dự án là "việc cần làm" của một ghi chú; lời giải thích thừa; câu văn mới có lúc nhạt. Một trên khoảng 130 câu trả lời đúng về tệp vừa sửa bị thay bằng thông báo của host; tệp vẫn đủ.
