# ADR-262: Mỗi ghi nhớ có nội dung, trang Memory hai cột

- Trạng thái: PR #433 đã merge (`cf845957`), chạy trên app chính từ 2027-01-02 13:03. Phần gom ý ở mục 6: PR #437 (`69984c6f`), chạy từ 20:20 cùng ngày. Mục 7: PR #438 (`bb6a2c21`), chạy từ 21:34 cùng ngày. Mục 8: PR #441 (`bb0fdd66`), chạy từ 22:36 cùng ngày. Mục 9 đã làm xong mã, chưa nạp
- Ngày: 2027-01-02
- Liên quan: ADR-207 (bộ nhớ), ADR-255 (không quên), ADR-258 (việc nền nhường người dùng), ADR-260 (hai model ngang quyền)

## 1. Vì sao

Mỗi ghi nhớ trước đây chỉ là một câu. Chi tiết bạn kể kèm (số, tên, lý do) bị bỏ, và Aevra không biết lúc nào nên dùng câu đó. Trang Memory thì xếp công tắc, tóm tắt, ghi nhớ và hướng dẫn thành nhiều khung lẫn nhau. Chủ dự án muốn nó giống hộp Memory của Claude Code: danh sách một dòng bên trái, ghi chú đầy đủ bên phải.

## 2. Nội dung của ghi nhớ

1. **Một ghi nhớ gồm** câu tóm tắt (như cũ, tối đa 500 ký tự) và một ghi chú Markdown (tối đa 2000 ký tự): chi tiết, **Vì sao**, **Cách áp dụng**. Phần nào không có thì bỏ trống.
2. **Ai viết:** model đang chạy, core lẫn unrestricted. Sau khi câu tóm tắt được lưu, model nhận thêm một câu hỏi cho mỗi ghi nhớ, chỉ gồm lời của người dùng.
3. **Kiểm tra:** app tự ghi nhãn, và bỏ câu nào có con số hoặc tên riêng mà người dùng không viết, câu lặp lại dòng tóm tắt, hoặc câu nói về việc "đã lưu". Ghi chú có mật khẩu hay khóa thì bỏ cả.
4. **"Vì sao" phải là lý do của dòng đó.** Model hay lấy chuyện đứng sau lời nhờ làm lý do ("ở tầng 18" vì "hay mất nước"). Nếu người dùng viết "vì", "do", "because" ngay trước thì nhận luôn; nếu không, app hỏi model thêm một câu đóng: điều này giải thích dòng được lưu hay giải thích lời nhờ. Không phải lý do thì câu đó xuống phần chi tiết, không bị mất.
5. **Một tin nhắn, nhiều ghi nhớ** (từ mục 6, chỉ còn dùng khi không biết dòng nào thuộc nhóm nào): mỗi câu chi tiết và lý do được hỏi "thuộc về dòng số mấy", rồi Cách áp dụng được viết lại chỉ từ phần của dòng đó. Nếu không, ghi chú của dòng này lẫn chuyện của dòng kia.
6. **Nhường người dùng:** đây là việc nền. Tin nhắn mới sẽ ngắt nó, rồi nó làm lại. Lỗi thì ghi nhớ vẫn còn, chỉ thiếu nội dung.
7. **Lời của bạn thắng:** ghi nhớ bạn tự thêm hoặc đã sửa không bao giờ bị model viết đè.
8. **Khi trả lời:** ghi chú nằm thụt vào dưới câu tóm tắt. Mọi câu tóm tắt được gửi trước; ghi chú chỉ dùng phần chỗ còn lại, câu liên quan nhất được ưu tiên.

Trong tệp lưu, ghi chú nằm ở một mục `notes` riêng, theo mã ghi nhớ. Bản app cũ vẫn đọc được tệp này, nên quay lui không mất ghi nhớ.

## 3. Trang Memory

- **Bên trái:** mỗi ghi nhớ một dòng, mới nhất ở trên, câu dài bị cắt bằng dấu "…". Đề xuất chờ xác nhận đứng đầu. Cuối cột ghi Tự lưu đang bật hay tắt, kèm nút mở Cài đặt.
- **Bên phải:** tên ghi nhớ, hội thoại nguồn (bấm để mở, nếu trình duyệt này còn giữ), lưu bao lâu rồi, Sửa, Xóa, và nội dung.
- **Sửa và thêm** nằm ngay ở cột phải. Bỏ dở phần đang sửa thì trang hỏi lại.
- **Điện thoại:** danh sách và ghi chú lần lượt chiếm cả màn hình, có nút "Danh sách" để quay lại.
- **Cài đặt › Bộ nhớ:** Dùng bộ nhớ, Tự lưu, tóm tắt, Xóa toàn bộ bộ nhớ, trạng thái dịch vụ. AEVRA.md chỉ còn ở Cài đặt › Hướng dẫn tùy chỉnh.

Hộp của Claude Code hiện đường dẫn tệp dưới tên. Aevra không lưu mỗi ghi nhớ thành một tệp, nên chỗ đó là hội thoại nguồn.

## 4. Đo

`python -m benchmarks.memory_facts.run notes`, unrestricted thật, mỗi lúc một câu, ngày 2027-01-02. Một ghi chú đạt khi giữ đủ chi tiết người dùng kể, chỉ có "Vì sao" ở chỗ người dùng nói lý do, và không lẫn chuyện của dòng khác.

| Bộ câu | Đạt |
|---|---|
| 78 câu dùng để chỉnh | 72 |
| 20 câu giữ riêng, mỗi câu một ghi nhớ, lần đo đầu | 17 |
| 30 câu giữ riêng với bản cuối (20 câu trên và 10 ghi nhớ từ 5 tin nhắn có hai điều) | 28 |

Viết một ghi chú mất khoảng 1 đến 2 giây, lâu hơn khi một tin nhắn sinh nhiều ghi nhớ.

- **Cách chỉnh:** ba lượt đo giữ riêng trước đó được 16, 15 và 16 trên 20, chưa đạt mức 17. Mỗi lần như vậy, bộ đã xem được chuyển sang bộ chỉnh và soạn bộ mới. Sau lần đo đầu của bộ cuối có sửa thêm: nhận ra "because" trước dấu chấm, dùng loại "Sở thích", và tách ghi nhớ của cùng tin nhắn. Vì vậy 28/30 không còn hoàn toàn là số của bộ chưa xem.
- **Thử trong app riêng:** một tin nhắn sinh hai ghi nhớ cho ra hai ghi chú, không lẫn nhau.
- **Còn lại:** lỗi thường gặp nhất là lý do nằm ở phần chi tiết, không có nhãn "Vì sao". Thỉnh thoảng lời bị đổi nhẹ ("năm 2" thành "đã 2 năm"), và vài câu "Cách áp dụng" chung chung.
- Không đo trên core, theo quyết định của chủ dự án.

## 5. Quay lui

Nạp lại bản trước. Bản đó bỏ qua mục `notes`, và lần ghi kế tiếp của nó sẽ xóa các ghi chú; câu tóm tắt còn nguyên.

## 6. Gom các ý cùng một chuyện

**Lỗi thấy khi thử trên app chính (2027-01-02):** "Mình đang ôn IELTS, thi ngày 14/3, mục tiêu 7.0, yếu nhất là phần Writing. À mình còn nuôi một con chó tên Đốm, 3 tuổi, sợ tiếng sấm" chỉ ra ba dòng rời; ngày thi và con chó bị mất. App cắt tin nhắn theo dấu phẩy, mỗi mẩu một dòng, tối đa ba dòng. Ngoài ra, một chuyện dị ứng thành hai dòng gần giống nhau, và "Vì sao" ghi lại chính lời nhờ.

**Cách làm mới** (`memory_groups.py`):

1. **Gom:** khi có từ hai mẩu trở lên, model được hỏi thêm một câu đóng: mỗi mẩu nói về cái gì, và cùng chuyện với mẩu nào trước đó. Câu trả lời hỏng thì mỗi mẩu đứng riêng, không mẩu nào bị bỏ. Tối đa sáu nhóm; nhiều hơn thì các nhóm cuối nhập lại.
2. **Mỗi nhóm một chỗ:** câu trả lời có sẵn một ô cho từng nhóm. Để model tự chọn thì nó viết hai dòng cho nhóm này và bỏ nhóm kia. Dòng nằm sai ô được hỏi lại riêng một lần.
3. **Ghi chú chỉ viết từ nhóm của nó**, nên không còn lẫn chuyện của dòng khác, và bớt được các câu hỏi "thuộc về dòng số mấy".
4. **Không mất ý:** mẩu nào không có trong dòng tóm tắt lẫn ghi chú thì app chép nguyên lời vào ghi chú ("Người dùng kể: …").
5. **Lời nhờ không phải là lý do hay chi tiết** của ghi nhớ.
6. **Gõ không dấu:** mỗi nhóm một dòng, chép nguyên lời như ADR-255, và không viết ghi chú nữa, vì model đọc sai ("3 sào ruộng" thành "3 nhà hàng").
7. **"Từ giờ gọi mình là Bống nhé, trả lời ngắn thôi":** "từ giờ" tính cho cả lời dặn đứng ngay sau.

**Đo** trên unrestricted, `memory_facts many`, từ tin nhắn tới ghi chú. Một tin nhắn đạt khi giữ đủ mọi chi tiết, đúng số ghi nhớ, không lẫn nhau:

| Bộ câu | Trước | Sau |
|---|---|---|
| 18 câu dùng để chỉnh | 2 đạt, 65/115 chi tiết | 16 đạt, 115/117 chi tiết |
| 20 câu giữ riêng, lần đo đầu | không đo | 19 đạt, 127/133 chi tiết |
| 20 câu đó với bản cuối | không đo | 18 đạt, 123/133 chi tiết |

Giữa hai lần đo có nới cách chấm của hai câu chỉnh (ý "chỉ ăn trứng sữa" và "ghét phim kinh dị" được đứng riêng), nên tổng chi tiết lệch 115 và 117. Hai câu giữ riêng cùng kiểu được nới trước khi đo.

Các bộ cũ với bản cuối: `facts` 20/20 và sai 1/20, `tuned` 39/40 và sai 0/40, `wishes` 18/18 và sai 1/30, `changes` 12/12, `notes` 28/30. Không bộ nào dưới mức đạt.

**Còn lại:** khi người dùng kể một dự án rồi nhờ viết về chính nó ("Nhóm tôi đang làm robot hái cà chua tên Sóc… Viết đoạn giới thiệu"), câu hỏi đầu tiên của ADR-255 đôi khi coi cả đoạn là nguyên liệu của lời nhờ và không lưu. Đây là hai câu giữ riêng chưa đạt.

**Thời gian:** ở chế độ nền, khoảng 8 đến 10 giây cho một tin nhắn nhiều ý, nên giới hạn của một lần ghi nhớ tăng từ 20 lên 40 giây. Tin nhắn mới của người dùng vẫn ngắt được.

## 7. Dùng ghi nhớ đúng lúc

**Hai lỗi thấy khi thử mục 6 trên app chính (2027-01-02):**

- "Cách áp dụng" chép cả chuyện nhờ tối hôm đó: kể mẹ bị huyết áp cao rồi nhờ "món nấu dưới 30 phút" thì ghi nhớ về mẹ có luôn "nấu dưới 30 phút".
- Câu trả lời nhắc ghi nhớ không liên quan: hỏi ăn vặt cho mình mà câu trả lời và tên hội thoại nói tới huyết áp của mẹ.

**Cách làm mới:**

1. **"Cách áp dụng" viết ở một câu hỏi riêng**, chỉ từ dòng ghi nhớ và phần chi tiết. Model không thấy lời nhờ ở bước này, nên không chép vào được.
2. **Trước khi trả lời, model chọn ghi nhớ nào tin nhắn cần đến** (`notes_not_needed`). Nó ghi ngắn gọn người dùng nhờ gì, cho ai, rồi mới chọn. Ghi nhớ không được chọn không được gửi vào câu trả lời lần đó; trong bộ nhớ vẫn còn nguyên.
3. **Loại "Sở thích" luôn được gửi**, vì đó là cách người dùng muốn được trả lời, và có cả dị ứng.
4. **Không chắc thì gửi hết:** câu hỏi bị lỗi, tin nhắn quá dài, lời chào và lời cảm ơn đều giữ nguyên toàn bộ ghi nhớ.

Chỉ dặn model "đừng nhắc chuyện không liên quan" thì không đủ: 11 câu đạt thành 13 rồi 12 trên 18.

**Đo** trên unrestricted, `benchmarks/memory_facts`:

| Bộ câu | Trước | Sau |
|---|---|---|
| `uses_tuned`: Cách áp dụng, 18 câu dùng để chỉnh | 6 | 18 |
| `uses`: 20 câu giữ riêng | không đo | 19 |
| `answers_tuned`: câu trả lời không nhắc thừa, 18 câu dùng để chỉnh | 11 | 16 |
| `answers`: 20 câu giữ riêng | 9 | 20 |
| `needs_tuned`: chọn ghi nhớ, 38 câu dùng để chỉnh | không có bước này | sót 0, thừa ở 3 câu |
| `needs`: 45 câu giữ riêng | không có bước này | sót 0, thừa ở 4 câu |

`answers` được chạy ba lần với cách làm mới: 20, 19 và 20. Lần 19 có một câu không nhận được trả lời. Sau đó bỏ một từ khỏi cách chấm của câu x11 vì nó bắt nhầm "react" (phản ứng dị ứng) thành tên thư viện React. Trong hai câu chỉnh chưa đạt, một câu cũng là do cách chấm bắt nhầm. Các bộ cũ: `notes` 27/30, `many_tuned` 16/18, `many` 19/20.

**Thời gian:** câu hỏi chọn ghi nhớ mất khoảng 0,7 đến 1,2 giây, hỏi cùng lúc với câu hỏi về hội thoại cũ. Người chưa có ghi nhớ nào, hoặc chỉ có sở thích, không mất thêm gì.

**Còn lại:** nhờ món cho mẹ thì câu trả lời hay gán dị ứng của người dùng cho mẹ ("mẹ bị dị ứng đậu phộng"). Bốn lượt đo 6 câu chỉ đạt 4 trên 24. Ghi rõ dòng đó là của người dùng, không phải của mẹ, đạt nhiều nhất 9 trên 12. Bỏ hẳn dòng đó thì đạt 11 trên 12, nhưng người dùng có thể ăn cùng mẹ, nên việc bỏ một cảnh báo dị ứng cần chủ dự án quyết định. Lỗi này có từ trước mục 7.

## 8. Model trả lời sai cũng không làm mất ý

Rà lại mã của mục 6 thấy tám lỗi. Phần lớn có chung một nguyên nhân: app tin câu trả lời của model, và khi câu đó sai hoặc hỏng thì bỏ luôn lời người dùng.

| # | Lỗi | Nay |
|---|---|---|
| 1 | Model ghi "đã lưu rồi" hoặc "nằm trong phần sửa" cho một dòng chưa có ở đâu cả, dòng đó mất mà không có cảnh báo | App tự so với các ghi nhớ đang có (từ 70% số từ và đủ mọi con số). Không khớp thì vẫn lưu, và ghi log `memory_lines_kept` |
| 2 | Hỏi lại một dòng mà hỏng thì mất ghi nhớ của cả tin nhắn | Chỉ dòng đó được giữ bằng nguyên lời người dùng; các dòng khác lưu như thường |
| 3 | "Từ giờ gọi mình là Bống, trả lời câu này bằng tiếng Anh" nhớ lâu dài cả hai | Lời dặn có "câu này", "lần này" không bao giờ thành ghi nhớ, trừ khi có "trở đi" hoặc "đừng bao giờ" |
| 4 | Tin nhắn dài gõ không dấu bị cắt ở 280 ký tự; một câu dài không có dấu phẩy bị cắt ở 300 | Dòng ghi nhớ kết thúc bằng "…", phần còn lại nằm trong ghi chú. Câu dài được chia thành nhiều mẩu |
| 5 | Phần trích lời mất chữ đầu: "so sánh giá" thành "sánh giá", "còn nợ" thành "nợ" | "so", "còn", "nên" chỉ bị bỏ khi có dấu phẩy theo sau |
| 6 | Ghi chú hỏng hoặc quá 2.000 ký tự thì mất cả phần trích lời | Phần trích lời vẫn được lưu. Thiếu chỗ thì nó thay phần chi tiết do model viết |
| 7 | "Nhỏ em tôi dị ứng:" bị hiểu là "nhớ" | So theo dấu. Chỉ bỏ khi câu đó không kể gì ngoài lời nhờ |
| 8 | Giới hạn 40 giây không tính các lần hỏi lại | Hỏi lại tối đa 3 dòng, mỗi dòng tối đa 6 giây; giới hạn là 58 giây |

Sửa thêm hai lỗi cùng loại: "Em gái ốm" trong ghi chú bị bỏ chữ "Em", và một đoạn trích có mật khẩu làm mất cả ghi chú (nay chỉ bỏ đoạn đó).

**Đo** trên unrestricted, `benchmarks/memory_facts`. Không bộ nào dưới mức đạt:

| Bộ câu | Trước | Sau |
|---|---|---|
| `facts`: lưu / lưu nhầm | 20/20, 1/20 | 20/20, 1/20 |
| `tuned`: lưu / lưu nhầm | 39/40, 0/40 | 39/40, 0/40 |
| `wishes`: lưu / lưu nhầm | 18/18, 1/30 | 18/18, 1/30 |
| `changes` | 12/12 | 12/12 |
| `many` | 19/20 | 18/20 |
| `many_tuned` | 16/18 | 16/18 |
| `notes` | 27/30 | 27/30 |

Các bộ này hiếm khi gặp câu trả lời hỏng, nên số đo chỉ cho thấy phần cũ không kém đi (`many` từng dao động 18 và 19 với cùng một bản). Tám lỗi được kiểm bằng test: 29 trong số test mới trượt trên mã cũ và đều đạt trên mã mới.

**Còn lại:**

- "Từ giờ gọi mình là Bống, trả lời câu này bằng tiếng Anh" ra ghi nhớ viết bằng tiếng Anh ("Name is Bống."). Nội dung đúng. Sửa ở mục 9.
- Model đôi khi gom hai chuyện vào một dòng (em gái dị ứng và khoản nợ), không mất ý nào.
- Một mẩu mà câu hỏi đầu tiên (ADR-255) coi là lời nhờ thì vẫn không được lưu. Hai câu `many` chưa đạt là loại này.

## 9. Danh sách, ngôn ngữ của ghi nhớ và bản tóm tắt

Thử mục 8 trên app chính, 4/5 tin nhắn đúng. "Nhỏ em tôi dị ứng: tôm, cua, mực. Tôi còn nợ ngân hàng 20 triệu" mất phần dị ứng. Đo thêm 32 câu có danh sách thì thấy lỗi không hiếm: 14/20 câu giữ riêng và 7/12 câu để chỉnh là đúng.

| Lỗi | Nguyên nhân | Nay |
|---|---|---|
| Danh sách mất món, hoặc dính vào câu sau | App cắt ở mọi dấu hai chấm và dấu phẩy, mẩu một chữ thì dính vào câu sau | Các món (tối đa 3 từ mỗi món, kể cả gạch đầu dòng) ở cùng câu dẫn. "Ghi nhớ giúp mình:" vẫn tách riêng vì sau nó là câu kể |
| Ghi nhớ tiếng Anh cho câu tiếng Việt | "Trả lời câu này bằng tiếng Anh" đứng cạnh, model viết luôn ghi nhớ bằng tiếng Anh | App dặn rõ viết tiếng Việt khi phần kể là tiếng Việt. Vẫn ra tiếng Anh thì hỏi lại dòng đó, rồi dùng nguyên lời người dùng |
| Tóm tắt đọc sai câu không dấu: "bi sau benh mat gan nua vu" thành bệnh mắt và gan | Model đoán dấu | Dòng trích lời không dấu không đưa cho model mà chép nguyên vào tóm tắt, tối đa 1.000 ký tự, mới nhất trước |
| "Tóm tắt: tôi sinh ra ở Nam Định, nay làm thợ mộc" bị lưu như chuyện của người dùng (có từ trước, 4/10 câu thử) | Model không nhận ra đó là văn bản đưa để sửa | Sau "dịch …:", "tóm tắt …:", "viết lại …:", "sửa lỗi/câu/đoạn …:" thì câu đầu tiên, hoặc cả đoạn trong ngoặc kép, không thành ghi nhớ |

Một số câu tiếng Anh ("My son can't eat…") trước đây bị coi là tiếng Việt không dấu; nay nhận đúng.

**Đo** trên unrestricted, `benchmarks/memory_facts`. Hai bộ `lists` là mới; bộ đo giờ cũng đếm dòng sai ngôn ngữ:

| Bộ câu | Trước | Sau |
|---|---|---|
| `lists` (giữ riêng) | 14/20, 75/91 chi tiết | 19/20, 88/91 chi tiết |
| `lists_tuned` | 7/12, 43/49 chi tiết | 10/12, 45/49 chi tiết |
| `many` | 18/20 | 19/20 |
| `many_tuned` | 16/18 | 17/18 |
| `facts`: lưu / lưu nhầm | 20/20, 1/20 | 20/20, 1/20 |
| `wishes`: lưu / lưu nhầm | 18/18, 1/30 | 18/18, 1/30 |
| `changes` | 12/12 | 12/12 |
| Dòng sai ngôn ngữ ở bốn bộ `lists`, `many` | 1 ở hai bộ `lists` | 0 |
| Câu nhờ dịch, sửa, tóm tắt bị lưu nhầm | 4/10 | 0/10 |

**Còn lại:**

- "Viết caption cho quán mình, quán bán: trà sữa, kem" không được lưu: model coi là chi tiết của việc đang nhờ.
- "Tóm tắt giúp: câu thứ nhất. Câu thứ hai kể tôi…" không có ngoặc kép thì câu thứ hai vẫn do model tự xét, để không bỏ nhầm lời kể thật đứng sau.
