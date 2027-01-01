# ADR-254: Bản quét được đọc hết, ở nền

**Ngày:** 2026-12-31

**Trạng thái:** Đang chạy trong app chính từ 13:57 ngày 2027-01-01 (PR #409, #410; bản `46fa3773`). Đã đo và thử trong app riêng trước đó. Thử trên app chính cùng ngày: bản quét tự tạo 12 trang, trả lời đúng số tiền và hạn nộp sau 65 giây, có dòng "mới đọc 4/12 trang quét". Đã đo trên bản quét thật (mục 5.1); ba lỗi tìm ra khi đo đã sửa và chạy trong app chính từ 19:53 cùng ngày (PR #415, bản `3220c284`). Thử lại trên app chính: một quyết định quét thật 2 trang, trả lời đúng số, ngày và người ký sau 24 giây.

**Liên quan:** bổ sung [ADR-225](225-proposed-document-ocr-model-eval-006.md) §10 (số trang quét đọc bằng CORE), [ADR-252](252-files-stay-with-the-chat.md) (tệp ở lại cùng hội thoại) và [ADR-222](222-proposed-agentic-file-work.md) §12.6 (chữ ẩn).

## 1. Vấn đề

- Một tệp chỉ được đọc tối đa 4 trang quét, trong lúc người dùng chờ. Các trang sau không bao giờ được đọc.
- Trang quét có vài chữ gõ đè lên ("Trang 1", tên app quét) bị coi là trang chữ, nên phần quét bị bỏ qua.
- Hình trong Word, Excel và PowerPoint không được đọc.
- Cùng một tệp gửi lại thì đọc lại từ đầu.

## 2. Quyết định

### 2.1 Đọc ở nền, một trang mỗi lần

- Trang web gửi tệp với header `X-Aevra-Pages: background`. Tệp được giữ ngay, câu trả lời của bước tải lên chỉ có phần chữ gõ và các trang đã đọc từ trước.
- `PageJobs` (`apps/harness/page_jobs.py`) đọc tiếp tối đa 200 trang quét của mỗi tệp khi CORE rảnh 5 giây. Tin nhắn của người dùng dừng ngay trang đang đọc; trang đó được đọc lại sau và không tính là một lần lỗi.
- Trang kế tiếp được dựng ảnh trong lúc model đọc trang hiện tại, vì dựng một trang mất 2,3–4 giây.
- Thứ tự dùng CORE: người dùng, rồi việc ghi nhớ, rồi đọc trang và lập chỉ mục luân phiên (`PreemptibleAdmission.wait_turn`). Nhiều chủ sở hữu thì lần lượt từng người.
- Lỗi tạm thời (sandbox không chạy được, hết giờ, đĩa tạm đầy) được thử lại tối đa 8 lần, mỗi lần chờ lâu hơn (5 giây đến 5 phút), và chỉ trang hoặc tệp đó phải chờ. Lỗi khác thử 2 lần. Khi có người hỏi tới thì thử thêm một lần; gửi lại tệp thì thử lại từ đầu.
- Khi có khóa đo hoặc CORE dừng để quay clip, việc đọc chờ và trang web ghi "đang chờ".
- Dòng lệnh và ứng dụng dùng khóa `aevra-` không gửi header thì vẫn nhận tối đa 4 trang đã đọc như trước, và các trang sau vẫn được đọc ở nền.

Bản quét còn hơn 4 trang chưa đọc được Tesseract đọc nháp trên CPU trước. Bản nháp chỉ dùng để chọn trang cho CORE đọc trước: không hiện ra, không trích, không vào tìm kiếm, không tới model. Đo 2026-12-31 trên bản quét tự tạo: 100 trang trong 53 giây, đúng trang cho 40/40 mã, số tiền và tên (39/40 khi trang mờ như fax). Quay lại: bỏ `draft_pages=` trong `main.py`.

### 2.2 Chữ của trang được lưu cùng tệp

- `PageStore` nằm cạnh thư mục trạng thái: `<thư mục trạng thái>-pages`, quyền 0700, khóa theo chủ sở hữu và SHA-256 của tệp đã giữ. Hai người gửi cùng một tệp có hai bản riêng.
- Hủy lúc đang tải lên thì tệp không được giữ.
- Một trang đã đọc không bị đọc lại. Xóa tệp thì chữ của nó mất theo. Mỗi chủ sở hữu có 256 MiB; khi đầy, việc đọc dừng và báo "hết chỗ lưu" chứ không xóa trang cũ.
- Không có bảng mới trong cơ sở dữ liệu và không có công tắc mới. Hàng đợi chính là các trang chưa có chữ trên đĩa, nên khởi động lại thì đọc tiếp.

### 2.3 Lượt chat

- `turn_pages.refresh` thay chữ mà trình duyệt gửi bằng chữ hiện có trong kho, cho tệp của tin nhắn này và của tin nhắn trước, trong đúng các giới hạn của ADR-252.
- CORE trả lời một câu hỏi đóng: tin nhắn hỏi trang nào, hỏi cả tệp, hay không hỏi về tệp. CORE phải chép lại những chữ chỉ trang trước khi chọn, và trả khoảng trang (đầu, cuối); không chép được chữ nào, hoặc nêu mọi trang của một tệp dài, thì host coi là hỏi cả tệp. Câu hỏi không nói trang nào chưa đọc, vì khi biết điều đó CORE chọn luôn các trang chưa đọc. Trang được nêu mà chưa đọc thì được đọc ngay trong lượt, tối đa 4 trang và 75 giây; phần còn lại lên đầu hàng đợi. Trang web ghi "Đang đọc trang N…".
- Trang được nêu đứng đầu phần chữ gửi cho model, vì chỗ thiếu luôn bị cắt từ cuối.
- Tin nhắn có số hiệu, con số hoặc tên riêng ("Quyết định 968/QĐ-UBND ký ngày nào?") thì host tìm chúng trong chữ của mọi trang đã đọc và đưa tối đa 4 trang chứa chúng lên đầu. Dưới câu trả lời có dòng "Aevra tìm thấy mã hoặc số bạn nêu ở trang 177 của “…”". Tên riêng và con số trần ("khoảng 500 chữ") chỉ dùng để xếp thứ tự trang, vì tên có thể là của người khác. Tin nhắn không nêu gì thì tìm theo tin nhắn trước.
- Lệnh ghi tệp (`/docx`, `/xlsx`…) cũng đọc các trang cần thiết trước khi viết tệp.
- Khi câu trả lời dựa trên tệp chưa đọc xong, **host** ghi dòng "Khi trả lời, Aevra mới đọc 1/12 trang quét của “…”" dưới câu trả lời. Phần chữ cho model cũng nói điều đó, nhưng khi thử, model vẫn trả lời về một trang như thể đó là cả tệp. Tệp gửi lại và tệp vừa sửa xong không có dòng này, trừ khi việc sửa lấy nội dung từ một bản quét khác chưa đọc xong.

### 2.4 Nhận ra trang quét

Trang có dưới 150 chữ (sau khi bỏ các dòng lặp ở nhiều trang) được đo phần diện tích ảnh che, trong sandbox. Từ 35% trở lên thì tính là trang quét, và chữ gõ đè được giữ lại cạnh chữ đọc từ ảnh. Trang không có ảnh và không có chữ là trang trống.

### 2.5 Hình trong tệp Office

Hình trong Word, Excel và PowerPoint đi qua cùng kho và cùng hàng đợi. Chữ của hình đứng cuối slide, cuối trang tính, hoặc cuối tài liệu Word, để số dòng và số khối mà công cụ sửa tệp dùng không đổi. Hình ẩn được đánh dấu là chữ ẩn, như chữ gõ ẩn. Bản sửa của tệp nhận lại chữ của các hình không đổi, so theo mã băm của hình, từ bản tải lên và tối đa 3 bản sửa trước đó. Hỏi một hình chưa đọc của bản sửa thì hình đó được đọc ngay trong lượt.

### 2.6 Công cụ và tìm kiếm

`file.read_range`, `file.grep`, `file.outline` và chỉ mục dùng chữ đã lưu. Chỉ mục chỉ dùng chữ của bản quét khi mọi trang đã xong; dòng chỉ mục ghi số trang và mã băm của chữ, nên bản cũ của app bỏ qua dòng đó thay vì làm hỏng cả lần tìm.

## 3. Giới hạn đã biết

- Đọc trang xong không tự lập lại chỉ mục, vì việc tự lập chỉ mục đang tắt. Tệp đã lập chỉ mục trước đó hiện "Index cũ" và vẫn tìm được phần chữ cũ cho tới khi bấm lập lại.
- Hình nằm trong một trang nhiều chữ gõ của PDF không được đọc.
- Hình trong ô của WPS (DISPIMG) và hình EMF, WMF, SVG không được đọc.
- Phần chữ gửi cho model tối đa 64 KiB mỗi tệp, khoảng 20–25 trang. Câu hỏi về cả một tệp dài hơn: xem [ADR-256](256-long-files-read-in-parts.md).
- Một số cách giấu hình không nhận ra được: hình VML cũ, hình trong suốt, hình bị hình khác che.
- Chữ đọc từ ảnh có thể sai; số liệu quan trọng cần đối chiếu với bản gốc.

- Trang quét từ thứ 201 trở đi chỉ được đọc khi người dùng nêu số trang.

## 4. Quay lui

Dừng app, đặt lại mã cũ, khởi động. Mã cũ không đọc thư mục `-pages`. Dòng chỉ mục lập từ bản quét bị bỏ qua cho tới khi lập lại; bản quét gửi lúc chưa đọc trang nào thì phải đính kèm lại.

## 5. Kết quả đo

Đo ngày 31/12/2026 trên app riêng với CORE thật. Các bản quét là tệp tự tạo (công văn, phiếu nhập kho, hóa đơn, hợp đồng dày chữ; bản sạch, bản lệch, bản mờ, trang trống), nên bảng này không nói gì về bản quét thật; phần đó ở mục 5.1. CORE dùng chung với phiên khác trong phần lớn thời gian.

| Việc đo | Kết quả |
|---|---|
| Chữ đọc đúng, 15 trang | 1.533/1.535 từ; trang trống không bị bịa chữ |
| Một trang | 2,7–10,6 giây, thường khoảng 8 giây |
| Tải lên 12, 40 và 210 trang | 0,5, 0,6 và 0,9 giây |
| Hỏi một trang ngay khi vừa gửi (trang 9/12, 40/40, 205/210) | 3/3 đúng, chờ 26, 32 và 14,5 giây |
| Đọc hết 12 và 40 trang, có phiên khác dùng CORE | khoảng 2 và 9 phút |
| Câu hỏi sau khi đọc xong (6 câu trên tệp 12 và 40 trang) | 6/6 đúng; một câu thiếu số tiền |
| Chat việc khác trong lúc đọc, 6 câu | 4,2–9,5 giây |
| Dừng một trang để nhường tin nhắn, 7 thời điểm | 0,22–2,24 giây |
| Hình trong Word, PowerPoint, Excel | 3/3 đúng; sửa Excel sau đó đúng; sửa Word rồi hỏi lại hình vẫn đúng |
| Trên trang web: hỏi "Tệp này gồm những giấy tờ gì?" ngay khi gửi 18 trang | trả lời từ 4 trang đầu, nói rõ phần chưa đọc, có dòng "mới đọc 4/18 trang quét" của host |
| Trên trang web: hỏi trang 12 khi mới đọc 4/18 trang | đúng loại giấy, số và số tiền, 18,4 giây |
| CORE dừng giữa lúc đọc | trang web ghi "đang chờ"; đọc tiếp khi CORE chạy lại |
| Khởi động lại app giữa chừng | đọc tiếp từ trang đang dở, không đọc lại trang cũ |
| Tệp 210 trang: 200 trang đầu và trang 205 (được hỏi tới) đọc xong ở nền | số hiệu 199/199, số tiền 165/165, 27.358/27.377 từ; hai trang trống không bị bịa nội dung |
| Hỏi theo số hiệu trên tệp 210 trang đó, 3 câu từng sai hoặc cần tìm | 3/3 đúng, 7,8–11,6 giây. Trước khi host tìm trang, model tìm nhầm từ và trả lời "không tìm thấy" |
| Hiểu trang được nêu, 84 câu lạ | 76 đúng (35/40, 23/24, 18/20). Chỗ sai còn lại: CORE lẫn số ("mười bảy" thành 10), hoặc đọc thừa trang |
| Câu hỏi về tệp đã gửi, sau một câu trả lời dài (44 câu) | trước khi sửa 25/44: "Trang 12 của tệp là giấy gì?" ra một tệp Word của câu trả lời trước. Sau khi sửa 43/44, và 26/26 trên câu mới |

| Tin nhắn trong chat có cả tệp người dùng gửi và tệp do app tạo (43 câu) | về tệp của người dùng: 10/21 → 21/21 không động vào tệp do app tạo; về tệp do app tạo: 22/22; 16/16 trên câu mới |

Dòng "44 câu" là lỗi khi ghép với ADR-253 mục 37: câu hỏi đóng không biết trong cuộc trò chuyện có tệp người dùng gửi. Nay nó nhận tên các tệp đó, và CORE phải trích lời xin tệp trước khi chọn. Dòng cuối là cùng một lỗi ở câu hỏi về tệp do app tạo: "Trang 5 bạn đọc sai số tiền rồi, xem lại đi" từng bị coi là yêu cầu sửa tệp Word.

### 5.1 Bản quét thật, đo ngày 2027-01-01

17 văn bản công khai của cơ quan nhà nước, 73 trang đã đóng dấu và ký: thông tư, quyết định, công văn, công điện, tờ trình, một quyết định viết tay năm 1975. 13 văn bản có bản chữ gốc để đối chiếu (20.037 từ, 1.629 số). Cột "trước" là lời nhắc và cách ghép trang cũ trên cùng các trang đó.

| Việc đo | Trước | Sau |
|---|---|---|
| Từ thiếu hoặc sai | 184 (0,92 %) | 104 (0,52 %) |
| Số thiếu hoặc sai | 12/1.629 | 8/1.629 |
| Trang không đọc được | 1 | 0 |
| Văn bản giữ được chức danh và tên người ký (15 văn bản được xem) | 10 | 15 |
| Bảng dự toán 63 tỉnh, cộng lại so với dòng "Cộng" | khớp | khớp |
| Quyết định viết tay (215 từ) | sai 14,4 % | sai 13,5 % |

Ba lỗi của harness lộ ra khi đo và đã sửa:

1. **Mất người ký.** Ở trang cuối, CORE viết xong cột "Nơi nhận" bên trái rồi dừng. Lời nhắc nay nói rõ: viết phần bên trái rồi phần bên phải, tới dòng cuối trang; chức danh và tên người ký nằm trong phần chữ.
2. **Trang nhiều bảng bị cắt.** CORE viết mỗi bảng hai lần, từng ô trong phần chữ rồi lại thành bảng, nên vượt 4.096 token và cả trang bị bỏ. Lời nhắc nay chỉ cho viết ô trong bảng.
3. **Bảng hiện hai lần trước model.** Với trang đã đọc từ trước, `without_repeats` bỏ phần chữ lặp lại nguyên văn các ô và đặt bảng vào đúng chỗ. Kiểm trên 17 văn bản: không mất chữ nào.

Lời nhắc này nhạy: nhiều cách viết sửa được lỗi này thì làm hiện lại lỗi kia. Đổi một câu thì phải đọc lại tất cả các trang.

Giới hạn của model, không sửa bằng harness: chữ viết tay; số viết tay trong dấu "công văn đến"; "THỨ TRƯỞNG" đọc thành "THỦ TRƯỞNG" hoặc "THƯ TRƯỞNG"; ngày viết tay 07 đọc thành 01 ở một trang phụ lục.

Hỏi trong chat trên sáu bản quét này sau khi sửa (Auto): người ký đúng 5/5 văn bản, mã HS và tổng theo vùng đúng. Chức danh sai một chỗ do đọc nhầm "THỨ TRƯỞNG". Câu "ba tỉnh nhận nhiều nhất" trên bảng 63 dòng thì Auto trả lời sai dù bảng tới CORE đầy đủ; Balanced và Deep nhận ra nhiều tỉnh cùng nhận 19.200 triệu đồng, nhưng vẫn kèm một dòng thừa. App chỉ tính sẵn tổng, lớn nhất và nhỏ nhất cho CSV và Excel ([ADR-252](252-files-stay-with-the-chat.md) mục 2.7), chưa làm cho bảng trong bản quét.
