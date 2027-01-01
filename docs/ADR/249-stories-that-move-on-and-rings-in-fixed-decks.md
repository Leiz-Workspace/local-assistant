# ADR-249 — Truyện bớt lặp, vòng tròn khi đã định số trang, lời tả ảnh rõ hơn

- **Trạng thái:** đã merge và chạy trong app: PR #397 từ 01:28, PR #400 từ 13:25 ngày 2026-12-30; các mục từ 11 ở phần 7 chạy từ 13:53 ngày 2026-12-31 (PR #405)
- **Ngày:** 2026-12-29
- **Liên quan:** ADR-243 (truyện, đối chiếu), ADR-247 (vòng tròn, ảnh), ADR-233 (ảnh minh họa)

## 1. Vấn đề

Chủ dự án hỏi giới hạn còn lại do model hay do app, rồi yêu cầu sửa phần thuộc về app. Có bốn phần: truyện lặp, ảnh vẽ sai chi tiết, bộ slide đã định số trang không có vòng tròn, số liệu và ngày tháng sai. Mỗi cách sửa được đo trước, không có lợi thì bỏ.

## 2. Quyết định

1. **Dàn ý lặp thì lập lại một lần.** App so cặp từ trong việc xảy ra của từng cảnh; hai cảnh chung hơn 40% thì CORE được cho biết cảnh nào trùng cảnh nào và lập lại dàn ý. Chỉ nhận bản mới khi nó ít trùng hơn và vẫn đủ người mà yêu cầu nhắc tới.
2. **Mỗi cảnh biết điều đã xảy ra.** Lời giao việc liệt kê các cảnh trước ("việc → điều đã đổi"). Cảnh ở cùng một nơi với cảnh trước thì không cho nhân vật bước vào lần nữa, không tả lại căn phòng.
3. **Đồ vật chỉ tả một lần.** Đã có trong phần viết rồi thì cảnh sau gọi ngắn gọn.
4. **Cảnh lặp quá 6% lời kể được viết lại**, tối đa hai cảnh mỗi truyện; giữ bản đủ dài và ít lặp hơn (`src/application/services/story_echo.py`).
5. **Tệp không lẫn chữ Nga, Ả Rập, Thái...** Luật chặn chữ Đông Á khi tạo tệp nay chặn thêm các bộ chữ này, trừ khi người dùng viết hoặc xin chúng. Chữ Hy Lạp vẫn được dùng cho công thức. Sửa tệp có sẵn và chat giữ luật cũ.
6. **Bộ slide đã định số trang vẫn có vòng tròn.** CORE chọn một trang gạch đầu dòng mà bộ slide ít cần nhất; vòng tròn thay trang đó, nội dung cũ chuyển vào ghi chú người nói. Không bao giờ thay bìa, trang cuối, trang có ảnh, trang câu hỏi, đáp án, bài tập.
7. **Lời tả ảnh rõ hơn:** con vật, cây cối ở đúng nơi chúng sống; vật rất nhỏ là một cụm chấm trên vật lớn; cảnh lịch sử nêu thế kỷ và dùng cờ trơn.

## 3. Đo với CORE thật

Tỉ lệ lặp là phần lời kể dùng lại cụm năm từ đã có trước đó trong cùng truyện.

| Truyện | Trước | Sau |
|---|---:|---:|
| u1 | 11,9% | 5,9% |
| u3 | 3,9–5,2% | 2,8% |
| u4 | 4,4% | 3,8% |
| u6 | 7,4% | 4,8% |
| Trung bình | khoảng 7,1% | 4,3% |

Hai truyện khác chỉ đo sau khi sửa: 3,6% và 4,7%. Sáu truyện mất 76–110 giây (trước: 58–85 giây trên bộ truyện khác). Trong nhóm trước, vài truyện viết lúc 20:47–20:52 khi test của một phiên khác cũng gọi CORE, nên thời gian đó có thể dài hơn thật; tỉ lệ lặp không bị ảnh hưởng. Mỗi truyện viết một lần, nên số đo có phần may rủi.

Vòng tròn khi đã định số trang: sáu bộ đã lưu về chu trình (một bộ đã có sẵn trang liệt kê đủ giai đoạn) đều có vòng, trước đó chỉ bộ đó có; năm bộ không phải chu trình không bị thêm nhầm. Ba bộ làm mới: hai bộ có vòng và đúng số trang, bộ vòng nước 7 trang không có vì CORE gộp bốn giai đoạn thành hai.

Ảnh, vẽ thật bằng FLUX: trứng bướm từ một quả như trứng gà thành cụm chấm trên lá, nhộng đúng hình, cờ thời Hai Bà Trưng không còn sao vàng. Nòng nọc mọc chân vẫn sai ở cả các lần thử. Một trong tám ảnh lần cuối không vẽ được (`media_prompt_failed`).

## 4. Đã thử rồi bỏ

- **CORE nhìn lại ảnh vừa vẽ:** hỏi một bước bắt được sáu trên sáu ảnh lệch rõ nhưng bỏ sót trứng và nòng nọc; hỏi kỹ hơn thì báo nhầm tới bảy trên mười lăm ảnh đúng. Trên mười ảnh vẽ thật, nó không bắt được lỗi nào.
- **Lượt đối chiếu riêng cho số và ngày:** bước đối chiếu của ADR-243 đã sửa 12 trên 15 câu sai cài sẵn; lượt riêng không sửa thêm câu nào.
- **Tìm web thêm cho câu mà bài nguồn không nói tới:** bảy câu, bốn câu app không kiểm được vẫn không kiểm được. Chỉ một câu đổi kết quả: năm phát hiện hang Sửng Sốt, bài nguồn ghi cuối thế kỷ XIX, sau khi tìm thêm thì năm 1901 được giữ; chưa xác định năm nào đúng. Mỗi bài thêm tới 12 giây.
- **Danh sách cụm từ cấm cho truyện:** lặp nhiều hơn. **Viết lại từng câu lặp:** hỏng tình tiết.

## 5. Giới hạn

- Truyện vẫn là bản nháp: còn vài câu thoại lẫn vai, đôi khi có từ tiếng Anh lạc vào.
- "Cùng nơi" chỉ nhận ra khi dàn ý gọi nơi đó bằng cùng một tên.
- Số liệu, ngày tháng không tốt hơn trước; câu app không kiểm được vẫn được báo cho người dùng.
- Ảnh về giai đoạn chuyển tiếp của con vật có thể vẫn sai hình.

## 6. Quay lui

Không có cờ mới, không đổi dữ liệu. Quay lui bằng cách hoàn lại commit rồi nạp lại CORE.

## 7. Thử trên app thật và phần sửa thêm

Ngày 2026-12-30, một truyện và một bộ slide làm trên giao diện web:

- Truyện kể bằng lời Minh: 85 giây, lời kể lặp 3,4%, không cảnh nào dựng lại từ đầu. Lỗi: cậu Hải và bà Tư, hai mẹ con, xưng "bà – cháu"; có một câu tiếng Anh; chưa có cái kết (app đã báo).
- Slide vòng đời của bướm, đúng 8 trang: 308 giây, vòng tròn thay một trang như thiết kế. Lỗi: sáu trang thành vòng tròn; "[Outline]" ở bốn ý; ảnh bìa có chữ vẽ sai; chỉ vẽ được hai trên bốn ảnh vì một ảnh mất 142 giây.

Các lỗi này có từ trước quyết định ở phần 2. Sửa lần một, đo lại với CORE lúc 04:22–04:33 cùng ngày bằng hai truyện và ba bộ slide:

1. Mỗi bộ slide nhiều nhất một vòng tròn, ưu tiên trang mà app đã tìm ra. Đo: cả ba bộ có đúng một vòng tròn.
2. Tên mục trong lời giao việc ("Outline", "dàn ý") bị ghi như một nguồn thì được gỡ khỏi tệp. Đo: không còn trong cả ba bộ.
3. Lời vẽ ảnh cho tệp không còn dấu ngoặc kép, vì chữ trong ngoặc được vẽ vào ảnh. Đo: chưa đủ, ảnh vẫn có chữ (xem dưới).
4. Hai người thân của người kể cũng là người thân của nhau: ông bà ngoại với cậu, dì là "bố, mẹ – con"; bên nội với thím cũng vậy. Đo: đúng ở cả hai truyện.

Bộ thứ ba vẽ đủ 3/3 ảnh, mỗi ảnh 31–56 giây. Hai bộ đầu không có ảnh vì bản thử thiếu đường dẫn tới bộ lọc an toàn, không phải lỗi của app. Lời kể lặp 8,1% và 5,5%: truyện của Minh vẫn trên mức 6%.

Lần đo này lộ ba lỗi nữa. Sửa rồi đo lại lúc 05:03–05:11 bằng một bộ slide và hai truyện, trên mã đã ghép PR #398:

5. Lời vẽ nói ảnh dùng để làm gì ("suitable for a Grade 4 cover") làm model vẽ chữ của bìa sách. CORE giờ chỉ tả một cảnh, không chia khung; kiểu ảnh là lựa chọn "photo" hoặc "drawing", harness ghi thành câu. Đo: 3/3 ảnh không có chữ.
6. Biểu đồ chỉ đếm thứ tự (1, 2, 3, 4) thành danh sách, trừ khi người dùng đưa các số đó. Đo: bộ mới không có biểu đồ loại này; trang thứ tự là trang vòng tròn.
7. Từ không viết được bằng âm tiết tiếng Việt và không có trong yêu cầu hay dàn ý ("Bà Six", "tiệm Bakery") làm cảnh được viết lại, nhiều nhất hai cảnh mỗi truyện. Từ mượn như "nilon" cũng có thể làm viết lại một lần, không làm mất từ đó. Đo: không còn từ tiếng Anh ở cả hai truyện, chỉ có "nilon"; mỗi truyện 103–110 giây (lần trước 85–87 giây).

Lời kể lặp ở lần đo này: 3,2% và 1,0%.

Còn hai lỗi truyện, sửa tiếp trên mã đã ghép PR #399 và đo bằng bốn truyện (12:49–13:05):

8. Đoạn kết là lời kể. Trong 162 truyện đã lưu, 49 truyện dừng ở một câu thoại ("Anh hứa sao?") và 11 truyện mất đoạn kết. Ô kết giờ chỉ nhận lời kể, và cảnh cuối thiếu kết thì được viết lại. Đo: cả bốn truyện của lượt cuối có đoạn kết là lời kể, nói rõ chuyện thành ra thế nào.
9. Cậu, dì, mợ, thím, dượng của người kể giữ một cách gọi cả trong lời thoại: "chú Hải" thành "cậu Hải". "Con Hải", "anh Hải" giữ nguyên. Đo: không còn trong bốn truyện có người cậu.
10. Cảnh cuối có lượt viết lại riêng, nhiều nhất hai lần. Trước đó truyện dùng hết lượt ở các cảnh đầu, nên cảnh cuối lặp 12–16% ở năm trên tám truyện vẫn được giữ. Đo cùng bốn yêu cầu, trước và sau: 8,5; 7,1; 8,5; 6,0% thành 6,5; 2,7; 1,9; 6,4%. Mỗi truyện 106–135 giây (trước 83–128 giây).

Chưa sửa: lời thoại đôi khi nhầm người nói; ảnh đôi khi sai tỉ lệ (con sâu to bằng cánh tay trẻ em); mỗi yêu cầu chỉ đo một lượt nên con số còn dao động.

Thử trên app sau khi nạp PR #400 (13:28–13:37):

- Truyện của Minh: 125 giây, lời kể lặp 4,3%, kết bằng lời kể, mẹ con xưng đúng, không có từ tiếng Anh. Cốt truyện có đoạn khó hiểu.
- Slide bướm: 352 giây, đúng 8 trang, một vòng tròn, không có "[Outline]", 3/4 ảnh. Ảnh bìa vẫn có chữ sai.

11. Khi CORE không chọn trang bìa, app dùng lời vẽ dự phòng có tên bài, và tên đó bị vẽ thành chữ. Các lần đo trước CORE đều tự chọn trang bìa nên không thấy. Giờ CORE luôn được hỏi riêng một cảnh cho bìa, không còn lời dự phòng; tên trong ngoặc ("a coffee shop named 'Mộc'") được gỡ khỏi lời vẽ. Đo ba bìa: hai bìa không có chữ; bìa quán cà phê có một biển hiệu nhỏ, và việc gỡ tên trong ngoặc là để sửa chỗ này. Đã vẽ lại: ba ảnh của bộ slide đó không có chữ (321,6 giây cho cả tệp).
12. Hạn vẽ ảnh của một tệp là 300 giây cho slide và 160 giây cho Word (trước là 220 và 120). Mỗi ảnh giờ mất 55–65 giây, gồm bước kiểm duyệt, nên ảnh thứ tư bị cắt. Hạn chung của cả lượt (480 giây cho slide) giữ nguyên và vẫn được xét trước. Đo: 3/3 ảnh ở cả hai bộ slide.
13. Lời giao việc vẽ ảnh không còn ví dụ hay luật cho một loại ảnh. Với "as the eggs of an insect" (từ PR #397), slide quán cà phê có ảnh trứng côn trùng; với "plain banners", bài phòng cháy có một băng chữ; khi chỉ giữ luật "vật nhỏ là chấm nhỏ", xe trong bãi thành chấm. Cảnh ở bìa phải có chính chủ đề của tệp ở giữa, vì có lần bìa quán cà phê là một ngôi nhà. Đo phần tả ảnh trên 11 chủ đề: bìa nào cũng đúng chủ đề, không chép ví dụ, bài lịch sử vẫn ghi thời kỳ. Vẽ thật bốn ảnh (hai bìa, bãi xe, trứng bướm): không ảnh nào có chữ, đều đúng chủ đề.
14. Mệnh đề tả một vật để đọc (biển hiệu, bảng menu, áp phích, logo) được gỡ khỏi lời vẽ. Yêu cầu "không ảnh" hay "dùng ảnh tôi gửi" được đọc bằng chữ có dấu.
15. Bài bách khoa không nhắc tên riêng của chủ đề thì không được dùng làm nguồn cho tệp.
16. **Dòng thời gian được hỏi riêng.** Hỏi chung với biểu tượng, CORE coi năm trang rời nhau của một bộ slide là các bước nối tiếp ("Nguyên nhân thường gặp", "Vì sao cần quan tâm"). Giờ các trang được gọi là "steps" được hỏi lại một câu: đưa ý cuối lên đầu thì trang có sai không. Thêm 1–3 giây, có lần 8 giây; câu này lỗi thì giữ câu trả lời đầu. Đo:

    | Bộ thử | Câu cũ | Câu riêng |
    |---|---|---|
    | 19 trang tự viết, đã dùng để soạn câu hỏi | 16 đúng | 18 đúng |
    | 20 trang tự viết, chưa dùng | 20 đúng | 19 đúng |
    | Slide bếp gas thật, 5 trang | 1 đúng | 5 đúng |
    | 16 bộ slide thật, chỉ xét trang bị gọi là "steps" (gộp trang trùng) | 6 trên 11 đúng | 11 trên 11 đúng |

    Trên trang tự viết hai cách gần như ngang nhau; khác biệt nằm ở slide thật, có ý dài hơn.
17. Trang các bước và trang nhánh có chữ to hơn: cột tiêu đề rộng theo chữ, lề trên dưới của ô thấp mỏng hơn. Đo sáu bước dài trên 30 mẫu: trước có 11 mẫu ra 14–15 pt, nay mẫu nào cũng từ 16 pt.
