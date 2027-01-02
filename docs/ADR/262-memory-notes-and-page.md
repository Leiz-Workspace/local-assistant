# ADR-262: Mỗi ghi nhớ có nội dung, trang Memory hai cột

- Trạng thái: PR #433 đã merge (`cf845957`), chạy trên app chính từ 2027-01-02 13:03. Phần gom ý ở mục 6 đã làm xong mã, chưa nạp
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
