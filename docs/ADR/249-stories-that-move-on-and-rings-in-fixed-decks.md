# ADR-249 — Truyện bớt lặp, vòng tròn khi đã định số trang, lời tả ảnh rõ hơn

- **Trạng thái:** chủ dự án đã duyệt merge 2026-12-30; chưa nạp vào app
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
