# ADR-253: Tệp app đã tạo được sửa và gửi lại thật; văn bản pháp luật trong tệp được tra web

- Trạng thái: đang chạy trong app chính từ 13:53 ngày 2026-12-31 (PR #405, `0b6d1f18`); đã đo với CORE thật và máy vẽ thật trước đó
- Ngày: 2026-12-30
- Liên quan: ADR-222 §14, ADR-230, ADR-233, ADR-243

## 1. Vì sao

Cuộc trò chuyện của chủ dự án ngày 2026-12-30 (app ở `a18bd8f7`):

1. App tạo bộ slide về thuyết tương đối hẹp; ảnh bìa có chữ do model ảnh vẽ, sai chính tả.
2. Chủ dự án gửi ảnh chụp màn hình và viết “sửa lại đúng chữ đi”. App trả lời bằng chữ, không có tệp.
3. Chủ dự án viết “Gửi lại slide cho tôi đi”. App trả lời đã gửi, nhưng không có tệp nào.

Nhật ký cho thấy cả ba đều do harness:

- Tin nhắn có đính kèm bất kỳ, kể cả ảnh, thì tệp app đã tạo không được đưa vào lượt; model không có công cụ sửa tệp.
- `file.edit_plan` chỉ sửa chữ, không thay được ảnh trong tệp.
- Không có đường nào gửi lại một tệp đã lưu.
- Bước chặn câu trả lời nói sai về tệp không nhận ra “slide”, “bảng tính”, và bỏ qua lượt có ảnh đính kèm.

Chủ dự án cũng hỏi văn bản hành chính đã được kiểm chứng bằng tra web chưa. Bài viết và slide đã có (ADR-243); Word theo mẫu và Word thường thì chưa.

## 2. Quyết định

1. **Hỏi CORE một câu hỏi đóng** (`made_files.py`) khi luật theo từ chưa kết luận: người dùng muốn sửa tệp, nhận lại tệp, hỏi về tệp, tạo tệp khác, hay việc khác; và là tệp nào. Chỉ hỏi khi tệp vừa được nhắc ở hai câu trả lời gần nhất, tin nhắn có từ chỉ tệp, hoặc có ảnh đính kèm. Câu hỏi lỗi thì lượt chạy như cũ.
2. **Gửi lại tệp là việc của harness**, không qua model: thẻ tệp đã lưu được đưa vào câu trả lời, nội dung tệp giữ nguyên.
3. **Vẽ lại ảnh trong Word và slide** (`picture_redraw.py`): một câu hỏi đóng chọn ảnh cần đổi; ảnh mới không có chữ, giữ đúng khung, không bị kéo méo; ảnh cũ bị xóa khỏi tệp. Máy vẽ chưa sẵn sàng thì nói rõ và không lưu tệp.
4. **Bước chặn** nhận thêm tên các loại tệp, câu “đã gửi”, “đã đính kèm”, và cả lượt chỉ có ảnh đính kèm.
5. **Tra web văn bản pháp luật được dẫn trong tệp Word** (`law_check.py`): tối đa ba văn bản mỗi tệp, một câu hỏi đóng cho cả ba. Câu trả lời báo văn bản nào đã bị thay, kèm nguồn. Số văn bản mới phải có trong trang đã đọc, nếu không thì báo là chưa xác nhận được. Harness không tự đổi số trong tệp. Văn bản chỉ sửa đổi văn bản khác không được coi là văn bản thay thế; khi trang tìm được chỉ nói đã hết hiệu lực thì tìm thêm một lần văn bản thay thế. Dòng "Căn cứ" do model tự ghi mà văn bản đã hết hiệu lực thì được bỏ khỏi tệp và nói rõ; văn bản do người dùng nêu thì giữ nguyên, kèm cảnh báo. Căn cứ của mẫu đã được người đọc kiểm trong 60 ngày thì không tra lại.
6. **Word thường** được tra web và đối chiếu như slide khi nội dung cần sự thật bên ngoài.
7. **Công thức LaTeX** (`$\rightarrow$`, `$E = \gamma mc^2$`) được đổi thành ký tự thường trên giao diện và trong tệp.

8. **Lượt không lưu tệp không làm mất tệp.** Sau một câu hỏi lại của harness, CORE vẫn được hỏi người dùng muốn gì, nên “Gửi lại slide cho tôi đi” hay “địa chỉ 12 Lê Lợi” vẫn đi đúng đường.
9. **Harness tự gọi công cụ sửa** khi đã biết người dùng muốn sửa mà model không gọi. Lượt xin sửa ngay sau khi app khởi động sẽ chờ bộ chạy cách ly kiểm tra xong.
10. **Sửa được mọi ô chữ trong slide** (nhãn `s<số>`), không chỉ ô có sẵn của bố cục. Trang được đếm từ 1 như người dùng đếm. Bảng Word được sửa theo từng dòng của ô. Bảng Excel có tiêu đề gộp ô đọc được; trước đó mọi lần sửa các bảng này đều hỏng.
11. **Không tự đặt thông tin vào chỗ trống.** Câu hỏi đóng quyết định được viết gì: thông tin người dùng đã đưa, số liệu mẫu, lời giới thiệu, bỏ chỗ trống, hay phải hỏi lại. Khi chỉ được viết lời, giá, giờ, địa chỉ do model đặt ra được thay bằng “……”.
12. **Harness tự kể từng chỗ đã sửa**, đọc từ tệp cũ và tệp mới. Bản sửa không đổi chữ nào thì không được lưu, và harness hỏi lại. Model chỉ trả lời khi tin nhắn có thêm câu hỏi khác.
13. **Hỏi về tệp app đã tạo thì nội dung tệp được đưa vào lượt**; công thức Excel được tính bằng LibreOffice.
14. Xin thêm ảnh vào trang chưa có ảnh: harness nói rõ là chưa làm được.
15. **Xóa dòng Excel** là thao tác mới `delete_row`. Trước đó “xóa dòng thuê loa” ghi đè lên các ô khác vì không có thao tác nào để xóa. Công thức cộng tự bỏ dòng đó, vùng `SUM` tự thu lại, ô gộp và chiều cao dòng dời theo. Dòng đang được dùng trong phép nhân, chia thì harness hỏi lại, không để ô báo `#REF!`.
16. **Thêm dòng Excel**: công thức mới được ghi đúng dòng mà nó nối tiếp, vì số dòng model đếm có thể là trước hoặc sau khi chèn. Khoản mới chưa được ô nào tính thì harness nói rõ.
17. **Chữ mới phải vừa khung slide.** Harness đo chữ bằng đúng bảng đo dùng khi dựng slide.
    - Các thẻ cùng hàng cao thêm cùng nhau vào chỗ trống bên dưới, và dùng chung một cỡ chữ, nhỏ nhất 12 pt. Trước đó mỗi thẻ một cỡ (26, 13 và 12 pt), và chữ của thẻ thứ tư nằm ngoài thẻ.
    - Khung đứng một mình: chữ nhỏ dần tới 16 pt, phần dư sang khoảng trống của trang, rồi mới tới cỡ 12 pt, bỏ bớt dòng do model tự viết (có nói rõ), hay hỏi lại. Dòng người dùng đưa không bao giờ bị bỏ.
    - Đoạn giới thiệu viết dưới tiêu đề trang được đặt ở khoảng trống ngay dưới tiêu đề.
    - Mỗi dòng giữ kiểu chữ của dòng nó thay. “Địa chỉ: 12 Lê Lợi” trên dòng “……” được tách ra: tiêu đề vẫn đậm, câu trả lời xuống dòng dưới. Dòng “……” đã được điền thì bỏ đi.
    - Dàn ý gửi model không còn liệt kê hình trang trí rỗng; model đã viết đoạn giới thiệu vào vòng tròn của biểu tượng.
18. **Công thức model ghi vào ô chữ** (`"=C2*D2"`) được bộ ghi tệp viết thành công thức như cũ, nên không còn bị coi là “không đọc được” và không tốn thêm một lần lập kế hoạch.

19. **Khoản mới vào đúng ô tổng.** Khi thêm dòng, harness tự viết lại ô tổng; model từng cộng nhầm cả dòng tỷ lệ hao hụt. Dòng chèn cạnh các khoản đang được cộng, cùng đơn vị, thì được cộng vào, trừ khi người dùng bảo không tính. Số tiền người dùng nêu (“300 nghìn”) được đặt vào đúng dòng mới.
20. **Cột mới của Excel**: tiêu đề nằm cùng dòng với các tiêu đề cột, kể cả khi bảng có dòng tên ở trên. Giá trị dành cho cột mới không ghi đè cột cũ; model quên ghi giá trị thì harness hỏi lại model.
21. **Thêm và xóa dòng trong bảng Word** là hai thao tác mới, `add_table_row` và `delete_table_row`. Trước đó “thêm vào cuối bảng một dòng” thành một đoạn chữ rời nằm dưới bảng. Dòng mới nằm trên dòng tổng và đánh số tiếp.
22. **Kế hoạch lần hai kém hơn thì dùng lại kế hoạch lần đầu** nếu bản đầu qua được các bước kiểm. Trước đó lượt như vậy kết thúc không có tệp.
23. **Sửa ô của bảng Word** là thao tác mới `set_table_row`. Dàn ý gửi model có đủ mọi dòng của bảng. Xóa dòng theo tên người dùng gọi; không có dòng đó thì harness hỏi lại, không xóa dòng khác hay cả bảng.
24. **Định dạng** là ba thao tác mới: `style_cells` (Excel), `style_block` (Word), `style_shape` (slide). Đặt được in đậm, in nghiêng, gạch chân, cỡ chữ, màu chữ, căn lề, và màu nền ô Excel. Trước đó “tô đậm dòng lợi nhuận” không làm được. Có thể chỉ định dạng một cụm chữ trong đoạn; phần không nêu giữ nguyên. “Tô đậm dòng tiêu đề của bảng” chỉ vào dòng đó, không vào cả bảng. “Cho chữ to lên” luôn to hơn cỡ đang có, và trên slide không vượt khung.
25. **Đổi tên sheet** là thao tác mới `rename_sheet`: công thức, tên vùng, định dạng điều kiện, liên kết và biểu đồ đi theo. Biểu đồ cũng đi theo khi thêm hoặc xóa dòng.
26. **Bố cục slide sau khi sửa:** tiêu đề dài không đè hình trang trí, khoảng cách giữa các ý thu lại trước khi chữ tràn khung, trang mới không giữ chữ của trang làm mẫu. “Chuyển trang cuối lên đầu” là đúng một lần chuyển, tới đúng chỗ người dùng nói.
27. **Ngày âm lịch dịp Tết** được đổi sang ngày dương trước khi lập kế hoạch. Đổi “mùng 5” thành “mùng 6” thì harness đổi luôn ngày dương và thứ đi kèm. Đổi một ngày bất kỳ có ghi thứ ở trước thì thứ cũng được sửa theo lịch.
28. **Số tiền người dùng viết bằng chữ** (“100 nghìn”) được so theo giá trị, nên “100.000 đồng” không còn bị coi là giá tự đặt.
29. **Chưa rõ cần sửa chỗ nào** thì harness hỏi lại, không báo “lỗi chương trình”. Sửa lại đúng bản vừa làm trong cùng lượt mà không còn gì để đổi thì lượt kết thúc bình thường.
30. **Đổi cấu trúc tệp** có thao tác riêng, model không còn phải chép lại nội dung:
    - `add_table_column` thêm cột vào bảng Word; bảng giữ nguyên bề rộng.
    - `sort_rows` sắp xếp dòng Excel; công thức và biểu đồ đi theo dòng. Kế hoạch chèn lại các dòng đã có sẵn bị từ chối.
    - Chuyển một mục Word: harness lấy cả mục theo tiêu đề và đánh số lại các mục. Trước đó model xóa cả mục nhưng chỉ chép tiêu đề, nên mất nội dung.
    - Gộp hai trang slide: harness ghép nội dung trang sau vào trang trước. Trước đó model ghi đè lên một trang khác.
    - Trang slide mới được chép từ trang gần nhất có đủ các khung mà kế hoạch ghi vào.
31. **Đường viền** ô Excel và bảng Word đặt được: mảnh, đậm, rất đậm, bỏ viền.
32. **Thêm và bớt phần của tệp**: `add_table`, `delete_table_column` (Word); `add_sheet`, `delete_column`, `add_chart` (Excel); tách một trang slide thành hai.
    - Bảng mới không chứa ngày hay giá không ai đưa; chỗ đó ghi "……".
    - Cột đang được công thức khác dùng thì không xóa.
    - Biểu đồ và sắp xếp chỉ lấy các dòng cùng đơn vị.
33. **Việc app chưa làm được thì nói thẳng.** Thao tác `unsupported` cho model nói rõ là không có thao tác phù hợp. Trước đó "thêm hiệu ứng chuyển trang" thành in đậm tiêu đề mà câu trả lời vẫn báo đã xong.
    - Kế hoạch chỉ đổi kiểu chữ trong khi lời người dùng không nhắc tới kiểu chữ: harness hỏi CORE một câu đóng xem đó có đúng là điều người dùng xin không.
    - Đã hỏi lại người dùng thì trong lượt đó không sửa tệp nữa.
    - Bước sửa không khớp với tệp: harness hỏi lại, không báo "lỗi chương trình".
34. **Ảnh thêm mới khác với ảnh vẽ lại.** "Chèn logo vào góc mỗi trang" từng làm ảnh bìa bị vẽ lại. Câu hỏi đóng về ảnh có thêm ô `adds`; bộ 19 câu đạt 19/19.
35. **Giữ màu của bộ slide** khi người dùng không nêu màu nào.
36. Chương trình sửa tệp phải ngắn hơn ba phần tư giới hạn của sandbox; có test giữ điều này.

37. **Chữ vừa soạn trong chat ra tệp Word** (`chat_text_file.py`). Harness chép nguyên văn; CORE chỉ trả lời có muốn tệp không và văn bản bắt đầu, kết thúc ở dòng nào.
38. **Tệp mới làm từ tệp cũ** ("từ kế hoạch này làm slide"): nội dung tệp cũ là nguồn cho tệp mới, tệp cũ giữ nguyên.
39. **Câu hỏi lại không dính sang yêu cầu khác.** Sau khi harness hỏi lại, một câu hỏi đóng quyết định tin nhắn kế tiếp là câu trả lời hay là yêu cầu riêng. Trước đó "Tô vàng phòng 3" bị ghép với yêu cầu thêm cột đã hỏng, và "viết lại đoạn mở đầu" bị ghép với việc đổi tên.
40. **Mọi tin nhắn trong cuộc trò chuyện có tệp đều được hỏi ý định**, không chỉ tin nhắn nằm gần câu trả lời có tệp. "Xóa phòng 5 đi" cách tệp ba tin nhắn từng được trả lời "đã xóa" mà không có tệp.
41. **Màu nền trang slide** là thao tác mới `page_color`. Chữ nằm ngay trên nền đổi đậm nhạt theo nền; chữ trên thẻ giữ màu cũ.
42. **Một cột Excel là một cột.** "Thêm cột internet 220k mỗi tháng" ghi số tiền vào từng dòng, cộng vào cột cộng của dòng và ô tổng. Bảng có dòng giá ở phía trên hoặc tiêu đề hai tầng được nhận đúng dòng tiêu đề.
43. **Xin thêm thì giữ chữ đang có**; xin rút gọn mà chỗ đó còn trống thì harness hỏi nội dung, không tự điền.
44. **Cỡ chữ của cả tệp Word** đổi cùng một mức cho mọi dòng, nên tiêu đề vẫn lớn hơn thân bài.
45. **Trang cảm ơn** làm theo trang bìa. Trang mới không giữ lại cột của trang làm mẫu.
46. **Độ dài truyện**: cảnh nào viết dài thì các cảnh sau được ít chữ hơn. Câu hỏi về độ dài nhận số chữ do harness đếm.
47. **Trang slide mới** (`edit_new_page.py`): CORE chỉ viết tiêu đề và các ý; harness chọn trang làm mẫu, chép và đặt đúng chỗ. Bộ slide toàn trang thẻ thì trang mới lấy bố cục "tiêu đề và danh sách" của chính tệp. Trang cuối là các thẻ thì lời cảm ơn thành một trang riêng.
48. **Màu đúng lời người dùng** (`edit_colors.py`): "đậm", "nhạt" là sắc độ thật; "tiêu đề" nghĩa là tiêu đề mọi trang, kể cả bìa; trang nền tối nhận tông sáng của màu đó để còn đọc được. Câu trả lời gọi tên màu theo sắc, không theo khoảng cách RGB.
49. **Viết lại một đoạn văn** (`edit_rewrite.py`): với tệp là văn xuôi, một câu hỏi đóng xác định đoạn cần viết lại, rồi CORE viết riêng đoạn đó. Kế hoạch sửa thường chỉ chép lại chữ cũ hoặc xóa mất cả đoạn.
50. **Ghi số liệu vào bảng có sẵn dòng trống**: dùng dòng trống đầu tiên, không chèn dòng mới. "Ngày 1" thành ngày đầy đủ khi tệp chỉ nói về một tháng; "62.5" và "Đi 8000 bước" được ghi là số.
51. **Số người dùng nêu mà chưa có ô nào nhận** được trả lại cho bước lập kế hoạch một lần; nếu vẫn thiếu thì câu trả lời nói rõ số nào chưa ghi.
52. **Cột người dùng nêu mà mẫu Excel không có** được thêm vào lúc tạo tệp. Cột đã có thì harness báo, không thêm lần hai.
53. **Chỗ ký mới** trong văn bản có bảng chữ ký là một cột của bảng đó.
54. **Văn bản có mẫu riêng ra tệp Word** dù người dùng không nói chữ "Word"; CORE trả lời câu hỏi đóng xem đó là xin tệp, xin chữ trong chat hay chỉ hỏi.
55. **Tên mới của tiêu đề giữ kiểu viết hoa** của tiêu đề cũ. Tên tệp không bị cắt giữa một từ hay một số.

Không thêm cờ cấu hình nào.

## 3. Đo với CORE thật (2026-12-30)

- Ý định: 53/53 câu, trung bình 0,5 giây mỗi câu. Bộ câu mở rộng ngày 31/12: 63/63 câu, 0,6 giây mỗi câu.
- Yêu cầu soạn văn bản không nói chữ "Word" (31/12): 15/16 câu đúng; câu trượt là "thông báo cúp nước tổ 5 ngày 3/1", vì không khớp mẫu nào nên trả lời trong chat.
- Cuộc trò chuyện 8 lượt trên slide có ảnh, máy vẽ thật: cả 8 lượt ra đúng việc và đúng tệp. Lượt vẽ lại ảnh mất khoảng 40–50 giây, lượt sửa chữ 5–16 giây, lượt gửi lại 1 giây.
- Các lỗi tìm thấy trong lúc đo và đã sửa: sửa nhầm trang vì đếm từ 0; tự đặt địa chỉ và giá; xóa cả chỗ trống khi chỉ được bảo “sửa lại đúng chữ”; đổi giờ làm mất ngày; tên tệp trong câu trả lời khác tên tệp đã lưu.

Còn lại là giới hạn của model: đọc sai chữ trong ảnh chụp, và chọn sai chỗ khi lời yêu cầu không nói rõ chỗ nào.

## 4. Quay lại bản cũ

Quay về commit trước. Không có thay đổi dữ liệu hay cấu hình.
