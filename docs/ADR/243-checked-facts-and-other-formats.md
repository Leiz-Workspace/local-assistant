# ADR-243: Tra web khi soạn tệp, soát xưng hô, tải nhiều định dạng, PivotTable

**Ngày:** 2026-12-29

**Trạng thái:** Đang chạy trong app từ 19:51 ngày 2026-12-29 (PR #389); phần sửa thêm từ 00:49 ngày 2026-12-30 (PR #395).

**Liên quan:** ADR-203 (tạo tệp), ADR-233 (phối hợp công cụ), ADR-237 (mẫu Excel), ADR-238 (bài viết, truyện), ADR-242 (khung slide)

## 1. Vấn đề

Chủ dự án hỏi bốn việc sau khi có kho mẫu:

1. Truyện sai xưng hô: anh 17 tuổi gọi em gái 9 tuổi là "chị Na".
2. Bài viết sai kiến thức dù app có sẵn công cụ tra web: Hoàng Hoa Thám thành người của phong trào Cần Vương, Lão Hạc "từng giàu có".
3. Tệp chỉ tải được một định dạng; bảng tổng hợp chỉ là công thức, không phải PivotTable.
4. Mức Balanced, Deep trên giao diện có làm tệp đúng hơn Fast không.

## 2. Quyết định

1. **Tệp vẫn soạn ở mức Fast, dù giao diện chọn mức nào.** Đã nối thử cả ba mức vào bước soạn tệp rồi đo (mục 3): suy luận lâu hơn không làm tệp đáng tin hơn mà chậm hơn nhiều lần. Mã nối thử không vào bản này. Trang cài đặt nói rõ điều đó.
2. **Tra trước khi viết.** Một câu hỏi đóng cho CORE: tệp này có nêu sự thật mà người dùng chưa cho không, thuộc bài Wikipedia tiếng Việt nào, cần tìm thêm gì. Có thì app mở nhiều nhất hai bài và tìm nhiều nhất hai lượt, đưa cho bước viết. Đơn, hợp đồng, biên bản, truyện, thơ không tra. Áp dụng cho bài viết và slide.
3. **Đối chiếu từng câu sau khi viết.** Bài được tách thành câu và ô bảng có số hoặc tên riêng (ô nào cũng kèm tên hàng, tên cột; ý của slide hai cột kèm tên cột), mỗi lượt nhiều nhất 20 câu. Với từng câu, CORE chép lại chỗ trang web nói về nó rồi chọn một trong năm: giống, trang không nói, câu không nêu sự thật nào, sai, chưa rõ. App tự dò lại mọi câu: tên riêng, con số, ngày tháng không có ở trang nào đã đọc và không có trong yêu cầu. Các câu đó (nhiều nhất 20) được hỏi CORE thêm một lần, có nêu rõ chỗ lạ, vì câu "Đợt 2 (30/4 – 16/5)" từng được chấm là giống trang. Chỗ nào trang có số khác thì sửa, còn lại được liệt kê cho người dùng (tối đa 6 câu, kèm số câu còn lại), không bị xóa. Câu giao việc trong giáo án không có tên hay số nào để tra nên không bị báo. Dấu nguồn như "[S1]", "[Wikipedia]" bị bỏ trước khi ghi tệp. App chỉ nhận một chỗ sửa khi lời làm bằng chứng có nguyên văn trong trang, số mới và tên riêng mới lấy từ bằng chứng, và câu sửa giữ ít nhất 60% số chữ. Câu bị coi là sai mà không có chỗ sửa hợp lệ, hoặc chính nguồn nói khác nhau, thì giữ nguyên và **báo người dùng xem lại**. Cách đầu tiên (CORE tự liệt kê chỗ sai, tối đa 12 chỗ) đã bỏ: nó dùng hết 12 chỗ cho sửa vặt.
4. **Câu trả lời nêu nguồn** kèm liên kết, số chỗ đã sửa, và phần chưa đối chiếu được.
5. **Riêng tư:** câu tìm không được chứa số điện thoại, email, liên kết; CORE được dặn không đưa tên riêng, địa chỉ, số tiền của người dùng vào câu tìm.
6. **Xưng hô được định ở dàn ý, và mỗi câu thoại có người nói.** Dàn ý có giới tính, tuổi, tên người kể. App lập sẵn mọi cặp nhân vật, CORE chỉ chọn cho mỗi người một từ trong các từ hợp giới tính và khoảng cách tuổi, nên hai chiều luôn khớp. Quan hệ mẹ chồng, bố mẹ, ông bà do chính CORE nêu thì app định từ. Các cặp được nhắc lại ở cuối câu lệnh của từng cảnh. App còn giữ đúng danh xưng người dùng viết ("ông Bảy"), đòi đủ người được nêu tên, tách hai người bị gộp làm một, và không cho đàn ông mang danh xưng "cô". Bước soát từng câu thoại sau khi viết đã làm thử rồi bỏ: CORE đoán sai người nói, trong khoảng 24 chỗ sửa ở năm truyện chỉ chừng 4 chỗ đúng hơn, hơn 10 chỗ làm hỏng câu đúng. Khi viết, mỗi quãng của cảnh có ô kể và ô thoại riêng; mỗi câu thoại chọn trước ai nói với ai, kèm hai từ xưng hô của cặp đó. App bỏ nhãn, thêm gạch đầu dòng, và đổi "em", "cháu", "con" lạc về đúng từ của cặp. Khi nhãn không khớp từ trong câu thì từ trong câu quyết định cặp; câu của người không có trong dàn ý được giữ nguyên. Truyện kể bằng "tôi" thì lời kể không đổi sang "mình" giữa chừng. Người có danh xưng thì tự xưng theo danh xưng đó (cô giáo xưng "cô", ông Bảy xưng "ông") khi khoảng cách tuổi cho phép; trẻ dưới 13 tuổi không mang danh xưng "chị", "anh" trong lời kể. "Em ấy", "con bé ấy" là người thứ ba nên không bị đổi. Hành động trong ngoặc ở ô thoại được chuyển về lời kể. Bạn bè cùng lứa không phải họ hàng thì xưng tớ – cậu, không thành "chị – em"; học sinh dưới 18 tuổi không mang danh xưng "cô", "chú" trong lời kể. Người đã xưng "anh" với người nghe thì không xen "tôi". Danh xưng chỉ người kể dùng ("bà Hiên", "cô") không thành lời con gọi mẹ hay lời vợ chồng gọi nhau. Cha có danh xưng khác trong yêu cầu ("người cha là bác Lâm") vẫn xưng "bố" với con. Mảnh ký hiệu JSON lọt vào câu thoại bị cắt.
7. **Tải về định dạng khác:** Excel ra CSV (nhiều trang thì một tệp ZIP) và PDF; Word, slide ra PDF; các cặp khác theo danh sách có sẵn. Tệp đổi lúc bấm tải, trong khung cách ly có sẵn, không lưu thêm.
8. **PivotTable gốc của Excel** trong mẫu "Bảng tổng hợp hai chiều". App tự cộng và ghi sẵn số vào ô, nên bản xem trước và bản in vẫn có số; Excel dựng lại bảng khi mở, người dùng kéo thả được. Không dùng VBA.
9. **Một người trả nhiều khoản:** ô "Đã trả trước" nhận nhiều số, app cộng.
10. **Nhiều khoản gửi tiết kiệm:** thêm mẫu có lãi suất, kỳ hạn riêng cho từng khoản. Thêm mẫu lương theo ngày công, vì khi chưa có mẫu, CORE tự lập bảng và trừ tiền ứng hai lần. Kho Excel còn 167 mẫu.
11. **Số 0 cho kỳ chưa biết** không vào biểu đồ slide. Tổng tính được từ số người dùng cho không bị gọi là "tự đặt".

12. **Số lượng không lấy từ số tiền.** "30 nghìn một ly" không còn thành 30 ly; "bán 120 triệu" không còn thành 120.000.000 sản phẩm. Khi hai khoản tiền trở lên không có ô, app thử mẫu thứ hai.
13. **Số điện thoại trên slide chỉ lấy từ lời người dùng**, nếu không thì để "……". Khi cho lấy từ trang web, slide của một khu phố có số máy của bệnh viện ở tỉnh khác.
14. **Bảng trên trang web giữ được cột.** Khi thành chữ, các ô trong một hàng ngăn bằng dấu |, và ở bảng đối chiếu hai bên thì mỗi ô mang tên bên của nó. Trước đó quân số và thương vong của trang Chiến dịch Điện Biên Phủ mất cột, nên slide ghép nhầm phe.
15. **Biểu đồ slide nhận số đọc từ trang web của lượt đó**, không chỉ số người dùng cho. Trước đó bảng thương vong đã đọc đúng bị xóa thành "……".

16. **Mỗi con số của biểu đồ mang đủ hai tên.** CORE điền từng số kèm tên mục và tên đại lượng; app tự xếp thành hàng, cột và bỏ dòng tổng. Trước đó tên cột và số nằm ở hai danh sách rời: khi thử trên giao diện, slide doanh thu bốn quý chỉ còn quý 4 và dòng "Tổng ……".
17. **Phần trăm tăng giảm tính được từ số người dùng cho** không còn bị gọi là "tự đặt".
18. **Slide hai cột có tên cho mỗi cột** ("Pháp", "Việt Nam").
19. **Hợp đồng, đơn không nhắc điều khoản không có trong văn bản** ("theo quy định tại Điều 10" khi chỉ có 6 điều). Điều luật có tên bộ luật thì giữ.
20. **Bản xem trước Excel** giữ bề rộng tự nhiên của cột, dòng tiêu đề trải ngang như trong Excel; nút gửi không còn tràn khỏi ô soạn tin khi mở bản xem trước.

21. **Yêu cầu nêu loại tệp mà không có động từ vẫn được hiểu.** "Excel tổng hợp doanh thu…", "slide về…" trước đây bị trả lời là không tạo được tệp, vì công cụ tạo tệp chỉ được đưa ra khi câu có "làm", "tạo". Khi quy tắc cũ không thấy yêu cầu mà câu có nhắc loại tệp, app hỏi CORE một câu hỏi đóng: tệp mới, tệp đã có, hỏi cách dùng, trả lời trong chat, hay chỉ kể chuyện. Chỉ "tệp mới" mới mở công cụ, và chỉ cho loại tệp được nhắc. CORE không trả lời được thì như trước.

22. **PivotTable chia cột theo tháng** khi dữ liệu có từ hai tháng trở lên và chỉ có một mặt hàng. Trước đó cột duy nhất là "Doanh thu", không trả lời câu "theo khu vực và tháng".
23. **Khung slide: tiêu đề gần nhất quyết định dòng của khung.** CORE đánh số "Kế hoạch năm 2027" vào dòng "Thực hiện so với kế hoạch", là dòng người dùng không cho số liệu, nên cả bốn ý bị xóa thành "……".
24. **Chữ hoa tiếng Việt có một bảng dùng chung.** Khoảng "À-Ỹ" trong mẫu tìm chứa cả chữ thường, và khoảng "à-ỹ" chứa cả "Đ", nên tên bắt đầu bằng "Đ" bị bỏ qua khi đối chiếu và khi nhận số nhà.
25. **App giữ trọn bài Wikipedia và chọn đoạn nói về từng nhóm câu.** Trước đó CORE chỉ thấy 14.000 byte đầu của bài, không có phần Đợt 1, Đợt 2, nên ngày bịa vẫn được chấm là giống trang. Đoạn được chọn theo từ hiếm và cặp từ, không cần CORE.
26. **Tiêu đề slide và khoảng ngày cũng được đối chiếu.** Hai ngày của một khoảng phải đứng cùng nhau trong trang. Mỗi ý kèm tên slide chứa nó; đáp án đi cùng câu hỏi của nó, đáp án không ghép được với câu hỏi nào thì không đối chiếu ("Năm 43" đứng một mình từng bị sửa thành năm của sự kiện khác).
27. **Câu bị chấm sai mà bản sửa không dùng được thì hỏi lại một lần**, kèm đoạn gần nhất của bài. Vẫn không được thì giữ câu và báo người dùng, có trích lời trang. Trước đó câu sai không có số bị bỏ qua im lặng.
28. **Bằng chứng của một chỗ sửa gồm cả câu đứng cạnh nó.** Năm bắt đầu ở câu này, năm hoàn thành ở câu sau thì chỗ sửa vẫn được nhận; năm ở đoạn khác thì không. Nhãn "[tên slide]" không lọt vào tệp.
29. **Số tổng đài ngắn không có nguồn** ("1900 124") cũng thành "……", và bảng trên slide không lặp lại cùng một dòng.
30. **Bạn cùng lứa trong truyện:** câu có "tôi" với "cô", "anh" giữa hai người xưng tớ – cậu được đổi về đúng cặp. "Em nó", "cháu nó" là người thứ ba nên giữ nguyên.
31. **Tên bài Wikipedia được tìm bằng chính ô tìm kiếm của Wikipedia.** CORE từng đoán một tên bài không tồn tại cho trận Bạch Đằng 938, app bỏ qua, và slide viết theo trí nhớ: cọc gỗ được rút ra rồi cắm lại theo thủy triều. Nay chủ đề của tệp được tìm trước, tên không mở được thì tìm lại; chỉ nhận bài có ít nhất 60% số chữ của tên nằm trong lời tìm.
32. **Mở bài trước, tìm web sau.** Hai việc dùng chung một bộ đọc trang chỉ đọc được một trang mỗi lúc; chạy song song thì cả tám trang của lượt tìm bị bỏ.
33. **Ngày, số của một giai đoạn phải lấy từ câu nói về đúng giai đoạn đó.** "Đợt 1" từng bị sửa thành ngày kết thúc cả chiến dịch.
34. **App tự thêm nguồn và các câu cần xem lại vào câu trả lời** khi model kể về slide mà bỏ sót. Bài viết và Excel vốn đã do app tự viết câu trả lời.
35. **Thời gian làm slide tăng từ 300 lên 480 giây**, vì tra web, đối chiếu và ba ảnh minh họa cộng lại có thể vượt 300 giây, khi đó ảnh bị bỏ.
36. **Câu thoại được xếp về đúng người nghe.** "Anh ấy", "em Na" là nhắc tới người khác, không phải gọi người nghe; câu mở đầu bằng "Em không cần…" chưa chắc là gọi em. Trước đó bước sửa xưng hô chọn nhầm cặp và đổi "con" thành "em" khi con nói với mẹ.
37. **Mẹ chồng, bố chồng giữ một từ tự xưng.** Lời kể gọi "bà Mùi" nên câu thoại lúc xưng "mẹ" lúc xưng "bà"; nay câu nói với con luôn là "mẹ".
38. **Một nhân vật chỉ được liệt kê một lần.** "Cô Vy" và "Vy" từng là hai người trong bảng nhân vật.
39. **Không sửa ngược lời khuyên.** Dưới cột "Không nên", ý "Không ngủ mùng" từng bị bước đối chiếu sửa thành "Ngủ mùng". Nay ý của slide hai cột không có số, không có tên riêng thì không đối chiếu, và một chỗ sửa chỉ đảo chữ "không" trong slide thì không nhận.
40. **Ý sai không vá được thì viết lại từ trang nguồn.** Năm ý của "Đợt 2" ở slide Điện Biên Phủ kể chuyện của Đợt 1; hỏi bản sửa hai lần, CORE trả lại nguyên câu cũ, nên ý sai vẫn nằm trong slide kèm một lời cảnh báo. Nay CORE viết câu mới, app chỉ nhận khi câu trích có trong trang, câu mới không có tên, số, ngày lạ, đúng đợt, giữ đầu mục, rồi đối chiếu thêm một lần. Chỉ áp dụng cho ý của slide và tiêu đề có ngày của một đợt. Không áp dụng cho bài văn (câu dựa vào câu bên cạnh) và ô bảng (thử thì ô của Việt Nam nhận số xe tăng của Pháp).
41. **Số điện thoại bị chặn cả sau bước đối chiếu**, vì một chỗ sửa từng đưa số của bệnh viện ở tỉnh khác trở lại slide.
42. **Quan hệ vợ chồng, cha mẹ – con quyết định luôn cặp từ.** Ở một trong hai lượt đo, vợ chồng thành "chú – chị" và cha con thành "bác – cháu". Nay sau khi chọn từ, CORE trả lời thêm một ô đóng: vợ chồng, cha mẹ con, hay không phải cả hai; lời người dùng ("người cha là bác Lâm và con gái Ngân") được đọc trước. Hai cách khác đã thử rồi bỏ: danh sách đủ mọi quan hệ đặt trước phần chọn từ làm cô giáo, cậu, hàng xóm thành cha mẹ, và làm các từ sau đó tệ đi.
43. **"Mày", "tao" đổi về cặp từ của hai người**; câu chỉ nhắc "bố con" không còn bị hiểu là đang gọi bố.
44. **Hai anh chị em nói về mẹ chung thì gọi "mẹ"**, không gọi "bà" như lời kể; truyện có người bà thật thì để nguyên. **Bạn cùng lớp giữ "tớ – cậu"** khi model xen "anh", "em": đứng cạnh "cậu" là người nói, đứng cạnh "tớ" là người nghe, không phân biệt được thì để nguyên.
45. **Chữ "tranh", "ảnh", "hình" còn mơ hồ thì hỏi CORE một câu đóng.** Thử trên giao diện, câu "ba bạn tranh nhau một suất học bổng" bị hiểu là xin bức tranh, nên truyện được soạn như văn bản thường, có bảng và danh sách. Câu nói rõ ("kèm ảnh", "minh họa") không phải hỏi. CORE không trả lời được thì theo cách cũ.
46. **Truyện kể bằng lời một nhân vật thì lời kể gọi người khác đúng như nhân vật đó gọi.** Thử trên app thật, người chị kể truyện, thoại giữ đúng "chị – em", nhưng lời kể gọi người em là "chị Hân" suốt truyện. Nguyên nhân: tên gọi trong lời kể được chọn theo tuổi, tách rời cặp xưng hô. Nay khi người kể là nhân vật, app lấy cặp xưng hô của người kể để đặt cách gọi: em thì gọi tên hoặc "em", người trên thì "chị Thư", "bà Sáu", cha mẹ thì "mẹ", "bố". Danh xưng sai đứng trước tên trong lời kể được sửa lại; lời thoại không đụng tới.
   - Cách gọi và tên người kể được nhắc lại ở cuối lời dặn của mỗi cảnh. Chỉ ghi ở danh sách nhân vật thì em ruột vẫn bị gọi "cô ấy", và một truyện do người chồng kể có đoạn cuối trôi sang lời người vợ.
   - Tên người kể trong lời kể ("anh Khoa", "mà Lan tìm thấy") đổi thành "tôi".
   - Từ chỉ họ hàng người dùng viết ("bà ngoại Sáu", "cậu Phong", "dì Hoa") thắng lựa chọn của CORE với người kể; trước đó chúng thành "mẹ" và "chú". Từ ai cũng gọi được ("chị Mai", "bà Hiên") thì không, vì có thể là vợ hay mẹ của người kể.
47. **"Truyện ngắn kể bằng lời của..." luôn vào mẫu truyện ngắn.** Mô tả của mẫu "Bài văn kể chuyện" có cụm "bằng lời nhân vật" nên câu này từng thành bài văn ở trường dài 850 chữ. Đã sửa mô tả hai mẫu.

### Tờ rơi, áp phích, thực đơn (2027-01-02)

Yêu cầu làm tờ quảng cáo từng được viết như một bài báo. Tờ rơi, áp phích, thực đơn, bảng giá và thiệp mời nay là loại riêng ("khac"), không theo khuôn bài viết.

## 3. Đo

Đo ngày 2026-12-29 trên máy này, CORE Qwen3.5-9B, từ bản sao cố định của mã, không giới hạn thời gian ở lượt so mức. Mỗi yêu cầu chạy một lần, người đọc chấm, nên đây là so sánh nhỏ, không phải tỷ lệ lỗi. "Bản cũ" là bản đang chạy (PR #387).

| Yêu cầu | Bản cũ Fast | Bản cũ Balanced | Bản cũ Deep | Bản này |
| --- | --- | --- | --- | --- |
| Bài viết (3) | 14–34 giây, sai kiến thức | 20–42 giây, sai kiến thức | 80–117 giây, sai nặng nhất | 29–60 giây, phần lớn đúng |
| Slide (4) | 23–39 giây | 34–46 giây | 105–138 giây | 37–64 giây |
| Biểu mẫu Word (4) | 7–34 giây | 20–55 giây, bỏ sót tiền cọc, tự đặt thời hạn | 99–148 giây, điều khoản sơ sài | 7–34 giây |
| Excel (5) | 9–22 giây, 2 bảng đúng, 2 sai hoặc thiếu, 1 không có mẫu hợp | 20–94 giây, 1 bảng đúng, 4 sai hoặc trống | 59–135 giây, 2 bảng đúng, 2 sai hoặc thiếu, 1 không có mẫu hợp | 9–28 giây, cả 5 bảng đúng số |
| Truyện | 55–61 giây | 112–126 giây, ngắn, lặp | mới thử một truyện: quá 400 giây, không ra tệp, chưa rõ nguyên nhân | 46–78 giây |

- **Vì sao nghĩ lâu hơn không giúp** (đo thêm trên ba câu Excel, đổi riêng từng yếu tố):
  - Balanced có 1.024 token để nghĩ; 18/20 lượt chạm trần và bị cắt, phần lớn dùng để chép lại đề.
  - Model làm thay phép tính của app. Câu công nợ "mua 15 triệu, trả 9 triệu": Fast chép 15 và 9, đúng 4/4; Balanced tự trừ còn 6 rồi công thức trừ thêm lần nữa, đúng 1/4.
  - Độ ngẫu nhiên không giải thích được: Fast ở nhiệt độ 0,6 vẫn đúng câu công nợ 3/3, Balanced ở nhiệt độ 0 vẫn sai.
  - Có chỗ Balanced hơn: cộng đúng hai khoản của một người 4/4 (Fast 1/4), nhưng lại bỏ mất số người chia, nên cả hai mức đều chia sai. Bản này để app cộng.
  - Phép đo này không nói gì về câu trả lời trong chat.
- Bản này đo thêm: 9/9 bảng Excel đúng số (thêm lương công nhật, dự toán liên hoan, trả góp, bảng tổng hợp hai chiều).
- **Truyện, lượt cuối (11 truyện, 400 câu thoại, một người đọc và đếm):** cả 38 cặp xưng hô đều đúng, gồm vợ chồng, cha con và mẹ chồng – con dâu. Khoảng 40 câu còn lẫn từ khi đo; áp quyết định 44 lên chính các lời thoại đó còn khoảng 21 câu (5%). Bảy truyện không có câu nào hoặc chỉ một câu lẫn; truyện ba bạn học nhiều nhất, khoảng 8 trên 40. Mỗi truyện 62–157 giây (chuyện dài nhất chạy lúc máy bận việc đo khác).
- **Đối chiếu kiến thức, 12 bộ slide:** cả 12 đều ra tệp, 76–148 giây, chưa tính vẽ ảnh. Trong 480 ý được đối chiếu, app thấy 16 ý sai: sửa 8, để ngỏ và báo người dùng 5, ba ý còn lại đọc lại thì đúng. Hai trong tám chỗ sửa là sửa hỏng (ô số xe tăng, số điện thoại bệnh viện); đã chặn nguyên nhân ở quyết định 40 và 41. Vẫn có lỗi lọt: một bảng diễn biến Điện Biên Phủ có ba dòng sai, app chỉ thấy một.
- **Chữ "tranh", "ảnh", "hình":** 32 câu mới, chạy hai lượt, đúng 29/32 cả hai lượt. Ba câu còn sai đều theo hướng cũ là thêm ảnh.
- **Trên giao diện thật của bản chạy riêng (cổng 7091):** truyện ba bạn học 101 giây, khoảng 55 câu thoại đều giữ "tớ – cậu"; slide vòng tuần hoàn của nước 271 giây, kèm bốn ảnh vẽ.
- Câu hỏi "có cần tra web không": 20/20 yêu cầu thử (18/20 trước khi hỏi chủ đề trước).
- **Truyện kể bằng lời nhân vật (quyết định 46), đo sau khi PR #389 chạy:** năm truyện do em gái, chồng, anh trai, cháu gái, cháu trai kể; danh xưng của mọi nhân vật trong lời kể đều đúng, không truyện nào đổi người kể. Còn 10 chỗ gọi người thân là "cô ấy", "anh ta" ở ba truyện. Câu "truyện ngắn" hay "bài văn kể chuyện": 14/14 vào đúng mẫu (trước 13/14).

## 4. Giới hạn

- App chỉ đúng tới mức của trang đã đọc. Bảng nhiều cột trên web khi thành chữ dễ bị model ghép nhầm hàng: bảng so sánh lực lượng ở slide Điện Biên Phủ sai như vậy.
- Bước đối chiếu là phán đoán của model 9B, vẫn bỏ sót lỗi. Cần người đọc lại bài trước khi nộp.
- Ô bảng sai mà không vá được thì để nguyên và báo người dùng, app không tự viết lại.
- Truyện vẫn là bản nháp: còn lặp ý, lặp đồ vật giữa các cảnh (ADR-249 giảm bớt); vài câu vẫn lẫn "con" với "cháu", "chị" với "em", và người không có trong dàn ý thì không được giữ xưng hô.
- Khi không tra được web, bài viết từ trí nhớ như trước.
- PivotTable đã mở bằng LibreOffice, nhận đúng là bảng tổng hợp gốc và cộng đúng; chưa mở bằng Microsoft Excel.

## 5. Quay lui

Tắt "Cho Aevra ra mạng" trong Cài đặt › Internet và tệp (ADR-248 mục 6) thì bước tra và đối chiếu tự tắt. Các phần còn lại: hoàn lại commit rồi khởi động lại app.
