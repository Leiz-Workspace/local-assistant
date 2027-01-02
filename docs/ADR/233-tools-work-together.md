# ADR-233: Các công cụ của Aevra phối hợp trong một lượt

**Ngày:** 2026-12-27

**Trạng thái:** Merge ngày 2026-12-28 qua PR #367 (`cb45108a`), chạy thật từ 00:34 cùng ngày. Không có cờ riêng. Mục 2.1 là các sửa đổi sau lần thử web đầu tiên, mục 2.2 là việc kiểm tra dòng tổng của bảng tính. PR #370 và #372 chạy thật từ 02:04 và 11:23 ngày 2026-12-28. Mục 2.3 là hai sửa đổi trong câu trả lời (PR #373, chạy thật từ 12:35 cùng ngày). Mục 2.4 là các ô chờ người dùng điền, mục 2.5 là bảng dự toán do harness viết công thức (PR #376, `5e4d50d1`, chạy thật từ 16:40 cùng ngày). Mục 2.6 là bố cục in và cột ghi chú. Chủ dự án duyệt hướng làm ngày 2026-12-27.

**Liên quan:** ADR-203 (tạo tệp Office), ADR-212 (vòng lặp O3), ADR-227 (FLUX.2), ADR-232 (kho mẫu).

## 1. Vấn đề

Đo 24 câu cần nhiều công cụ và 50 câu tạo Word trên `2124d604`, model thật, ảnh giả:

- Slide có ảnh 0/4, Word có ảnh 0/2, hai tệp trong một câu 0/2, câu hỏi ngày 0/2.
- Hai câu kết thúc bằng lỗi `agent_repeat`, không có câu trả lời.
- 27/50 tệp Word có lỗi nặng.

Phần lớn nguyên nhân ở harness, không ở model:

| Nguyên nhân | Hậu quả |
|---|---|
| Công cụ vẽ ảnh không được đưa ra khi làm tệp | Tệp không bao giờ có ảnh mới |
| Lệnh tạo tệp thứ hai trong cùng bước bị bỏ mà không báo | Câu trả lời nói đã tạo đủ hai tệp |
| Lệnh bị từ chối không vào hội thoại | Model gọi lại đúng lệnh đó, lượt chết |
| Sau khi tìm web chỉ còn `web.fetch` | Không tính được, không tìm lại được |
| Model tự cộng ngày | Sai thứ, sai năm, sai ngày lễ |
| Câu model viết lại được coi là lời người dùng | Chi tiết bịa thành dữ kiện của yêu cầu |

## 2. Quyết định

**Ngày.** `vietnam_calendar.py` tự tính tuần, thứ, ngày lễ và âm lịch, rồi ghi vào lượt có nhắc tới ngày. Trong tệp, ngày cạnh thứ người dùng nêu được dời về đúng ngày; khoảng ngày qua năm mới được đổi năm; thứ được chữa sau cùng. Trong thông báo, ngày đã qua mà không ai nêu thành dòng chấm.

**Ảnh trong tệp.** Harness hỏi model một lần xem phần nào nên có ảnh, tự vẽ và tự đặt (`file_pictures.py`). Slide có tối đa 3 ảnh trừ khi người dùng từ chối; khi model xếp mọi trang thành hai cột, trang ngắn được gộp thành một cột để có chỗ cho ảnh, còn trang so sánh thì giữ hai cột. Word tối đa 2, chỉ khi được yêu cầu. Ảnh lỗi không làm mất tệp, và câu trả lời được báo có bao nhiêu ảnh.

**Nhiều lệnh trong một bước.** Lệnh đọc chạy trước; các lệnh tạo tệp chạy lần lượt; lệnh bị hoãn hoặc bị từ chối đều có lý do trong hội thoại. Tệp còn thiếu được nhắc một lần, sau đó câu trả lời có dòng nói rõ thiếu tệp nào.

**Web.**

- Sau mỗi lần tìm, harness mở tối đa 2 trang (9 giây cho cả hai) và ghi tuổi của từng nguồn ngay cạnh mã nguồn.
- Câu hỏi về hiện tại không bị tìm bằng năm cũ do model tự thêm.
- `web.search`, `web.fetch`, `calc`, `time.now` dùng tiếp được sau nhau, có giới hạn số lần. Lượt đã đọc dữ liệu riêng của người dùng, hoặc có tệp đính kèm, thì không có truy vấn web mới sau khi đọc trang, để trang web không khiến model gửi dữ liệu ra ngoài.
- Địa chỉ trang chép sai chút ít được đổi về kết quả gần nhất cùng tên miền mà lượt đã tin.
- Khi mọi lần tìm đều lỗi, câu trả lời có dòng nói rõ.

**Lời người dùng là yêu cầu.** Mọi tệp Word và Markdown lập từ một câu đủ ý đều lấy câu gốc làm yêu cầu. Câu model viết lại chỉ còn là dàn ý. Điều này thay cho đoạn cuối của ADR-203 §39.

**Biểu mẫu.** Chi tiết người dùng nêu mà trang không có thì điền lại một lần, có nêu tên chi tiết; giữ bản ít thiếu hơn. Số lượng trong bảng lấy từ câu gốc. "Biên bản kiểm kê" và "đơn xin chuyển lớp" không còn dùng mẫu họp và mẫu chuyển trường. Khoản, điểm và tên chương được đánh số một lần.

**Hình thức Word.** Khối code chứa văn thường thành đoạn văn, đề mục rỗng và ngắt trang thừa bị bỏ, `[Họ và tên]` thành dòng chấm, cột bảng rộng theo chữ.

**Bước đối chiếu chung.** Sau khi soạn xong tệp Word, Markdown hoặc slide, model đọc lại chữ của tệp một lần và nêu những chi tiết người dùng không cho (`detail_check.py`). Harness chỉ giữ chi tiết có thật trong tệp, có số hoặc tên riêng, và không có trong lời người dùng hay lịch đã tính. Kết quả được báo trong câu trả lời, không xóa khỏi tệp, vì một phần điều model nêu là đúng. Lượt có đọc nguồn thì đã có `check_sources`, nên không chạy bước này. Bước này lỗi thì tệp vẫn được giao.

Đo trên 50 tệp của lần đo gốc:

| Cách hỏi | Tệp có chi tiết bịa được bắt | Ghi chú |
|---|---|---|
| Cho phép trả danh sách rỗng | Bỏ sót nhiều (câu 06, 10, 13, 20) | Model trả rỗng ngay trong 0,5 giây |
| Luôn nêu ít nhất 5 chỗ, harness lọc | 11/13 | 3 đến 8 giây mỗi tệp |

Hai tệp bỏ sót là câu 24 và 28, cả hai dùng biểu mẫu. Vài mục bị báo thừa, ví dụ tên trò chơi trong một kế hoạch.

**Yêu cầu dài vẫn được giao công cụ.** Harness chỉ tìm tên loại tệp trong 60 ký tự sau động từ, nên "Tạo giấy mời sinh nhật con gái 5 tuổi lúc 5 giờ chiều chủ nhật tuần sau, file word" không được giao công cụ tạo tệp, và model trả lời là nó không tạo được Word. Nay động từ mở đầu câu và loại tệp nói ở cuối ("…, file word", "… ra file word") là một yêu cầu tạo tệp, dù phần nội dung ở giữa dài bao nhiêu. Câu hỏi lập trình, câu phủ định và câu nói về một tệp đang có vẫn không được giao công cụ (`creation_intent.py`).

**Quy tắc theo dạng, không theo từng cụm từ.** Bộ 20 câu mới lần đầu cho 12/20 tệp lỗi nặng trong khi bộ 50 câu cũ đã giảm nhiều: các sửa đổi trước bám vào câu chữ của bộ cũ. Các quy tắc sau thay cho cách đó:

- Ngoặc vuông, mã viết hoa có gạch dưới, và ô hoặc nhãn chỉ nói "cần kiểm tra, điền, xác định" một dữ kiện thành dòng chấm. Câu nói về chính tệp với người soạn bị bỏ (`author_words.py`, `plan_wording.py`). Câu trả lời được báo chỗ nào còn trống.
- Ô thứ lấy theo ngày của cùng hàng. Bảng thiếu ngày hoặc thiếu ca so với yêu cầu thì lập lại một lần (`plan_days.py`).
- Mẫu có danh sách trường hợp không dùng (`not_for`): giấy mời hành chính không dùng cho đám cưới, sinh nhật; đơn miễn giảm học phí đại học không dùng cho con đang học phổ thông.
- Câu trả lời không giữ mục nêu ngày đủ năm hoặc số tiền mà cả tệp lẫn người dùng đều không có. Chỉ áp dụng khi câu trả lời đã được đọc trọn chữ của tệp.

**Dữ liệu vừa đọc tới được bước soạn tệp.** Trước đây bước lập kế hoạch chỉ nhận câu yêu cầu. Khi model không tự chép số vào yêu cầu, slide giá xăng có sáu dòng "cần kiểm tra giá", và một tệp Excel lãi suất ra bảng trống dù lượt đó đã đọc trang có số liệu. Nay tối đa 9.000 ký tự kết quả đọc của lượt đi kèm làm bằng chứng, chia đều cho các nguồn, có ghi rõ là không làm theo chỉ dẫn nằm trong đó (`read_data`). Bảng tính chỉ có tiêu đề và tên hàng sau khi đã đọc dữ liệu thì được lập lại một lần. Bản sửa đầu tiên lấy nhầm trường `sources`, luôn rỗng trong vòng lặp O3; test hiện nay đi qua đúng vòng lặp đó.

**Số bịa trong câu model viết lại.** Khi từ 4 số trở lên, và ít nhất một nửa số trong câu model viết lại, không có ở lời người dùng hay trang đã đọc, các số đó bị bỏ trước khi soạn tệp (`read_figures.py`). Số trong tệp không có ở nguồn được báo trong câu trả lời. Mã nguồn như `[S3]` không được ghi vào tệp.

**Tệp hỏng thì nói là hỏng.** Kế hoạch sai dạng được lập lại một lần. Nếu vẫn không có tệp, câu trả lời có dòng nói rõ. Khi lệnh tìm web bị từ chối mà tệp còn thiếu, lượt chạy tiếp một lần thay vì dừng.

**Công thức Excel theo tên cột.** Model đếm cột sai khi bảng có cột STT, nên bảng lương và bảng điểm lấy cả cột họ tên vào phép tính. Cách viết `[@Tên cột]` trước đây chỉ được nhắc sau khi công thức đã hỏng; nay được nhắc từ đầu, và harness đổi tên thành ô (`plan_formulas.py`). Các dạng được sửa:

- Tên thiếu đơn vị, `[@Q1]:[@Q4]`, cột tên Q1 trùng tên ô Q1, tên hàng, `Sheet1!` khi trang có tên khác.
- Dòng tổng cộng cột kế bên, tổng gõ tay, khoản trừ bị trừ hai lần, tỷ trọng chia cho tổng của cột khác, ô trống cạnh ô duy nhất có số.
- Hàng số liệu thiếu ô, cột kết quả bỏ trống, số gõ sẵn ở ô phải tính: lập lại một lần, còn thì câu trả lời cảnh báo.
- Tên cột vẫn không tìm thấy ở lần thứ hai: ô ghi "Chưa tính được", tệp vẫn được giao. Liên kết tệp khác và hàm bị cấm vẫn làm hỏng cả kế hoạch như trước.
- Biểu đồ không vẽ được bị bỏ, không làm mất tệp.
- `[^Tên cột]` là ô của hàng trên (hàng đầu tiên tính là 0), cho số dư cộng dồn. Trước đó model không có cách viết ô này, nên tự chế công thức và người dùng không có tệp.
- Tỷ lệ người dùng nêu ("lãi 0,4%", "trả trước 30%") mà không ô hay công thức nào dùng: lập lại một lần, còn thì câu trả lời cảnh báo.
- Công thức không đọc được ở lần thứ hai chỉ làm ô đó ghi "Chưa tính được". Liên kết tệp khác và hàm bị cấm vẫn bị từ chối.

**Hình thức Excel.** Hàng đầu là tên cột thì in đậm, có nền và được giữ khi cuộn, kể cả khi kế hoạch không ghi. Bảng có viền, cột đủ rộng cho số và công thức, cả bảng một font (Times New Roman, từ 2026-12-31). Số từ 10.000 và các cột tiền đồng có dấu phân cách.

**Công thức Excel đọc đúng cột mà nhãn nêu.** Khi các cột cùng họ, ví dụ "Kỳ hạn 12 tháng" và "Kỳ hạn 24 tháng", và nhãn của hàng nêu đúng một cột, công thức đọc nhầm cột khác được đổi. Tổng nhiều cột, hiệu hai cột và nhãn nêu nhiều kỳ hạn được giữ nguyên (`mend_named_columns`).

**Chữ nghiêng.** Đoạn dài hơn 15 từ không in đậm hoặc nghiêng cả đoạn.

**Chỉ sửa khi chắc chắn.** Nhiều lượt đọc mã độc lập cho thấy bản đầu của các quy tắc trên cũng đổi nhầm nội dung đúng: tổng sau khi trừ bảo hiểm bị thay bằng phép cộng, "Chưa xác nhận" trong cột tình trạng thành dấu chấm, ngày đã qua bị dời năm. Nguyên tắc từ đó là quy tắc phải nhận ra đúng dạng lỗi đã biết, còn lại giữ nguyên; không chữa bằng cách kéo dài danh sách ngoại lệ:

- Tổng gõ tay chỉ được thay khi không có khoản trừ, khoản còn lại hay phép cộng trừ nào của các hàng ra đúng số đó.
- Ô "chưa/cần + động từ" chỉ thành dòng chấm ở cột dữ kiện (ngày, địa điểm, chi phí…), khi nói "cần điền", hoặc khi nêu tên dữ liệu còn thiếu. Câu và gạch đầu dòng có nội dung riêng được giữ.
- Ngày đã qua chỉ bị để trống cạnh một thời hạn trong thông báo. Căn cứ, lần trước và việc đã xảy ra được giữ.
- Thứ trong bảng chỉ đổi khi không khớp năm nào mà ngày đó có thể thuộc về.
- Ngoặc vuông chỉ thành dòng chấm khi cả ngoặc là tên một trường; lời dẫn kịch bản và tên nút trên màn hình được giữ.

Test của phần này ở `tests/test_only_sure_corrections.py`.

**Model viết cách tính trước khi viết bảng.** CORE lập kế hoạch không có bước suy nghĩ. Kế hoạch bảng tính nay bắt đầu bằng trường `working`: model nói mỗi cột tính có nghĩa gì và thử một ví dụ. Trường này bị bỏ trước khi kiểm tra kế hoạch, không vào tệp.

**Ngày trong giấy mời và câu hỏi ngày.** "8 giờ sáng, chủ nhật tuần sau" trong thông báo và mẫu được ghi thêm ngày cụ thể khi người dùng nêu đúng một ngày chưa qua; giờ mở cửa và lịch hằng tuần được giữ nguyên. Lịch đưa cho model có dòng giao thừa riêng, vì model từng trả lời số ngày tới mùng 1. Trang tiếng Anh ghi ngày kiểu "Dec. 8, 2026" được đọc đúng ngày (`vietnam_calendar.py`, `search_pages.py`).

**Tên tệp mất dấu.** Tên bảng tính như "Bao cao khau hao thi bi" được lấy lại từ câu yêu cầu. Tên tiếng Anh và tên người dùng tự gõ không dấu được giữ (`readable_title`).

**Thời gian.** Các bước phụ (đối chiếu chi tiết, điền mẫu lần hai, vẽ ảnh) chỉ chạy khi còn đủ thời gian để dựng tệp (`tool_time.py`).

### 2.1. Sửa sau khi thử trên web, 2026-12-28

Ba câu thử trên app thật: slide có hai ảnh FLUX.2 (206 giây) và bảng tăng trưởng đúng công thức; câu thứ ba chỉ ra một trong hai tệp. Các lỗi tìm được:

- **Thiếu tệp thứ hai.** "Tạo file Word giấy mời … và file Excel danh sách 10 hộ" chỉ ra tệp Word: loại tệp thứ hai nằm quá 60 ký tự sau động từ và không có chữ "một". Nay "và file Excel" theo sau bởi nội dung cần làm là một yêu cầu; tệp đang có ("và file Excel mình gửi") và mục cuối của một danh sách ("bàn giao gồm máy tính, hồ sơ và file Excel theo dõi kho") thì không (`creation_intent.py`).
- **Tệp nọ chép tệp kia.** Trang đầu của tệp Excel là cả giấy mời. Lời dặn cho model không đủ (đo lại vẫn còn 1/2), nên harness bỏ trang chỉ có lời văn của thư khi người dùng xin thêm tệp văn bản và còn trang bảng khác (`without_letter_sheets`). Trên 86 kế hoạch bảng tính đã lưu, luật này chỉ bỏ đúng 3 trang chép.
- **Liên kết giả** `sandbox:/mnt/data/…` trong câu trả lời về tệp vừa tạo: bộ lọc có sẵn trước đây chỉ chạy cho lượt chạy mã và lượt sửa tệp.
- **Ngày đã qua bị dời năm.** Ngày thành lập 15/01/2017 thành 15/01/2027, và quỹ tháng 11 vừa thu thành tháng 11/2027. Nay chỉ dời ngày bị ghi lùi đúng một năm, và báo cáo về việc vừa qua thì giữ nguyên cả nhóm ngày.
- Tên tệp kết thúc bằng "với các cột sau", ngoặc "[Link đăng ký/Website]", và câu nhắc về "dữ liệu cung cấp trong yêu cầu".

Đo lại bằng model thật, bảy lượt: bốn lượt xin hai tệp (ba câu khác nhau) đều đủ tệp; ngày thành lập và tháng 11 được giữ. Việc bỏ trang chép chỉ kiểm bằng cách dựng lại kế hoạch đã lưu. Bộ lọc liên kết, ngoặc liên kết và câu nhắc chỉ có test. Bảng dự toán của câu tờ trình có dòng "dự phòng 10%" ghi `=SUM(D2:D9)*10%`, tức cộng cột số lượng: 18,2 triệu đồng chi phí mà dự phòng ra 8 đồng. PR #370 sửa riêng dạng này; mục 2.2 thay luật đó.

Thử web sau khi có các sửa đổi trên (01:14): giấy mời kèm danh sách ra đủ hai tệp; thư mời kỷ niệm giữ ngày thành lập 15/01/2017 và ghi ngày lễ 15/01/2027. Còn thấy: bảng ký tên có thêm hai cột "Ngày họp" và "Địa điểm" chỉ điền ở dòng đầu. Lỗi này chưa sửa; trong 101 trang tính đã lưu không trang nào có dạng đó.

Còn sót: câu tả chủ đề kết thúc bằng "và file Excel công nợ" mà không có dấu hiệu liệt kê vẫn được hiểu là xin thêm tệp; ngược lại, dấu phẩy đứng trước một chi tiết không phải giờ, ngày hay nơi chốn có thể che mất tệp thứ hai.

### 2.2. Dòng tổng và dòng phần trăm của bảng tính, 2026-12-28

Thử web sau PR #370 (02:05): tờ trình kèm dự toán đủ hai tệp, nhưng dòng "Dự phòng 10%" chỉ tính trên khoản cuối (`=E8*10%`). Đo 8 bảng mới có dòng phần trăm: 6 bảng sai số tiền, mỗi bảng một kiểu. Hai nguyên nhân:

- **Harness đổi tên sai.** `[^Tổng chi phí 7 khoản]` thành ô ngay phía trên, `[@VAT 10%]` thành 0, tên dòng ở cột thứ hai không tìm ra, `SUMIF` theo tên cột đọc một ô.
- **Model viết sai.** Cộng cột số lượng, bỏ sót khoản cuối, lấy một dòng hai lần, quên nhân tỉ lệ.

Quyết định:

- **Tính xem công thức lấy mỗi khoản bao nhiêu lần** (`plan_totals.py`), thay cho so mẫu chữ. Luật `mend_money_sums` của PR #370 bị bỏ.
- **Chỉ sửa lỗi chắc chắn.** Bản đầu coi "không lấy đủ mọi khoản" là sai. Người đọc mã độc lập cho thấy nó làm hỏng bảng đúng: bảng lãi lỗ, tiền cọc, phí giao hàng, tỉ giá. Nay chỉ sửa khi cộng số lượng, đơn giá hoặc tỉ lệ thành tiền, cộng cột toàn chữ, bỏ sót khoản cuối, lấy hai lần, cộng chiết khấu thay vì trừ, quên tỉ lệ; và nhãn dòng phải nói rõ là tổng hoặc phần trăm của mọi khoản.
- **Dòng khác đã tự bù thì giữ nguyên.** Tổng chưa trừ giảm giá là đúng khi dòng "Còn phải trả" trừ sau.
- **Số 0 dễ thấy tốt hơn số sai trông hợp lý.** Không rõ thì để nguyên.
- **Tên dòng và tên cột** (`plan_formulas.py`): tên dòng tổng tìm được ở mọi cột chữ; tên trùng hai dòng thì không đoán; cột "Bảo hiểm (10,5%)" quên nhân tỉ lệ thì được nhân; công thức lệch một hàng vì quên dòng tiêu đề thì được dời, chỉ khi mọi công thức của trang cho thấy điều đó.
- **Dấu tiếng Việt.** Bỏ dấu thì "thuê" giống "thuế", "vật tư" chứa "VAT", "công nợ" giống "cộng"; các luật này nay tính đến điều đó.
- Dòng tổng bỏ trống được báo trong câu trả lời.

| Đo với model thật, mỗi câu một lần, tự chấm | Số câu | Phép tính đúng |
|---|---|---|
| Trên mã PR #370 | 8 | 2 |
| Bản đầu của mục này | 8 | 5 |
| Sau khi viết lại | 8 | 3 |
| Câu mới khác | 8 | 2 |
| Câu mới, bản gần cuối | 8 | 6 |

Năm bộ câu khác nhau nên không so trực tiếp được; nhiều câu ở hai lượt 3/8 và 2/8 là dạng chia phần, trả góp, lãi lỗ và hóa đơn. Sau lượt cuối chỉ thêm các điều kiện chặn và test, kiểm bằng cách dựng lại kế hoạch đã lưu, chưa đo lại với model.

Kiểm chứng khác: dựng lại 135 kế hoạch bảng tính đã lưu, 4 kế hoạch bị từ chối và được lập lại; ba lượt đọc mã độc lập, các ca bảng đúng của họ giữ nguyên. Lượt cuối kết luận chưa đủ điều kiện merge vì năm lỗi; cả năm đã sửa đúng theo góp ý và chạy lại bộ ca của lượt đó, không có lượt đọc thứ tư.

Còn sót, do model: bảng chia nhiều phần có cộng riêng, bảng trả góp, báo cáo lãi lỗ và hóa đơn có khối tổng nằm rời hay sai địa chỉ ô; danh sách khoản có lúc bị xoay thành cột. Harness không sửa được các dạng này một cách chắc chắn.

### 2.3. Thời gian tự đặt và chữ "Host" trong câu trả lời, 2026-12-28

Thử web sau khi PR #372 chạy thật (11:24): tờ trình kèm dự toán có dòng "Dự phòng (10%)" ghi `=SUM(E2:E9)*10%` và tổng cộng `=SUM(E2:E10)`; bảng báo giá bốn hạng mục có dòng cộng, VAT 8% và tổng thanh toán đúng. Còn hai điểm trong câu trả lời:

- **Thời gian tự đặt không được báo.** Tờ trình ghi "Thời gian dự kiến: Tháng 12/2026" dù người dùng không nêu thời gian. Bước soát chi tiết (`detail_check.py`) luôn bỏ qua tháng hiện tại, vì đó thường là ngày ký. Nay dòng nói về thời gian ("Thời gian…:", "Thời hạn…:", "Ngày tổ chức…:") được đọc riêng, không chờ model chỉ ra: ngày, tháng ở đó được báo khi lời người dùng không có mốc thời gian nào. Báo cáo, biên bản và tệp có nguồn không áp dụng.
- **"Host đã tạo thành công 2 tệp".** Model chép chữ trong ghi chú của công cụ. Câu trả lời về tệp vừa tạo nay gọi là "Aevra"; nếu người dùng có nhắc "host" thì giữ nguyên. Ghi chú của công cụ không đổi, vì các bộ đo cũ dựa vào chữ đó.

Kiểm bằng cách đọc lại 188 tệp Word đã lưu: luật thời gian báo hai chỗ, cả hai đúng là model tự đặt. Chưa đo lại với model.

Còn sót: khi người dùng có nêu một mốc thời gian bất kỳ, luật này nhường cho các bước soát khác, nên tháng hiện tại tự đặt ở một dòng thời gian khác vẫn có thể không được báo.

### 2.4. Ô chờ người dùng điền, 2026-12-28

Cùng câu tờ trình kèm dự toán, lúc 11:25 ra bảng đúng, lúc 12:36 ra bảng sai: khoản 2 ghi `=C2`, khoản 3 ghi `=C3`… nên điền khoản đầu thì cả tám khoản bằng nhau; dòng dự phòng ghi `=SUM(D2:D9)*10%` trong khi bảng chỉ có đến cột C.

- **Ô chỉ gọi tên cột của chính nó** (`[@Số tiền]` trong cột "Số tiền") là cách model để trống cho người dùng. Harness đọc thành ô ngay phía trên, vì một ô không thể đọc chính nó. Hai trong 138 kế hoạch đã lưu cũng bị như vậy. Nay ô đó ghi 0 (`with_open_inputs`). Giữ như cũ: cột số dư, lũy kế; công thức có thêm phép tính; và khi dòng trên đã có số thật ("giá giống dòng trên").
- **Tổng hoặc phần trăm cộng một cột nằm ngoài bảng, hay cột "Ghi chú", "Đơn vị" trống** thì cộng cột của chính nó. Cột trống có tên riêng khác thì để nguyên vì người dùng có thể điền sau.
- **Câu trả lời nêu các cột đang để 0 hoặc trống** để người dùng biết phải điền.

### 2.5. Bảng dự toán và báo giá do harness viết công thức, 2026-12-28

Sau mục 2.4, đo lại 8 câu: hai lỗi cũ không còn, nhưng chỉ 3/8 bảng đúng. Mỗi bảng sai một kiểu, ví dụ dự phòng cộng cột đơn giá, mỗi khoản ghi tổng của cả bảng, bảng xoay ngang. Sửa từng kiểu không có điểm dừng, vì model vừa đặt bố cục vừa viết công thức.

Với một danh sách khoản có số tiền kèm các dòng tổng, model nay chỉ khai: các khoản, và những dòng cần có ở dưới (cộng, dự phòng, chiết khấu, thuế, tạm ứng, chia đầu người). Harness dựng bảng và viết mọi công thức (`cost_sheet.py`, `cost_plan`).

- **Model tự nói yêu cầu có thuộc dạng này không** (`fits`). Bảng lương, thu chi, trả góp, theo tháng, so sánh… đi đường cũ. Câu trả lời "không" mất khoảng 1 giây.
- **Mỗi tỷ lệ tính trên số tiền đã có tới dòng đó**, theo thứ tự người dùng nêu: chiết khấu trước rồi VAT trên phần còn lại.
- **Số khoản được khóa trong khuôn trả lời.** Khi chỉ nhắc bằng lời, "6 khoản" ra sáu phần, mỗi phần sáu khoản. Câu chia phần thì bớt khoản thừa ở phần dài nhất, không bớt khoản đã có số.
- **Chỉ giữ số người dùng đã nêu.** Đơn giá, số lượng, tỷ lệ do model tự đặt đều để trống. Dòng thuế, phí người dùng không nhắc tới thì bỏ; dòng có nhắc nhưng thiếu tỷ lệ thì ghi "chờ điền số tiền".
- **Danh sách sai được hỏi lại một lần** (thiếu khoản, khoản chỉ đánh số, thiếu tỷ lệ). Vẫn sai, hoặc CORE lỗi, thì dùng đường cũ.

### 2.6. Bố cục in và cột ghi chú, 2026-12-28

Thử web PR #376 với câu tờ trình kèm dự toán: công thức đúng, còn hai lỗi nhỏ.

- **In tràn trang.** Cột "Ghi chú" bị in sang trang thứ hai. Mọi tệp Excel mới nay dùng khổ A4 và vừa một trang theo bề ngang; bảng rộng, hoặc có biểu đồ đặt cạnh, thì xoay ngang trang. Bảng rộng hơn khoảng hai trang ngang thì giữ cỡ chữ và chia nhiều trang, vì thu nhỏ nữa sẽ không đọc được (`set_print_layout`). Chữ dài hơn cột rộng nhất của bảng thì xuống dòng trong ô, trước đây chạy ra ngoài khung.
- **Ghi chú không ai xin.** Model tự viết một cột ghi chú, có chữ vô nghĩa ("trầu" trong đồ uống của ban tổ chức). Nay ở bảng đi đường mới, ghi chú chỉ được giữ khi mọi chữ của nó có trong lời người dùng hoặc nguồn đã đọc. Khi người dùng xin ghi chú thì model được tự viết (`without_own_notes`).

Hỏi riêng bước lập danh sách, model thật, 10 câu, tự chấm: 10/10 bảng đúng công thức. 8 câu không xin ghi chú không có cột này; 2 câu có xin thì ghi chú đọc hiểu được. Trong 8 câu đó model tự để trống ghi chú, nên phần harness bỏ ghi chú chỉ được kiểm bằng test.

### 2.7. Điều tự đặt về nơi của người dùng, 2026-12-30

Người dùng chỉ cho tên quán cà phê và thành phố. Slide ghi như thật "Có chỗ đỗ xe", "Có menu riêng cho trẻ em", và câu trả lời không nói gì. Có hai nguyên nhân, đều ở harness:

- Bước dò (`detail_check`) chỉ giữ chi tiết có con số hoặc tên riêng.
- `names_made_up_people` bỏ dấu rồi mới so từ. "Ảnh minh họa" thành ví dụ minh họa, "truyền thông" và "tuyên truyền" thành truyện, "gia sư" thành "giả sử". Khi đó mọi bước soát điều tự đặt đều bị bỏ qua.

Quyết định:

- `own_claims`: CORE trả lời một câu hỏi đóng cho từng dòng của tệp: người dùng đã nói, chung cho bất kỳ ai, tự đặt, hay chỉ là lời khen. Mỗi lần hỏi 10 dòng, vì trong một loạt dài CORE trả lời giống nhau cho mọi dòng.
- Trước đó CORE cho biết tệp có nói về chuyện thật của người dùng không. Bài hướng dẫn, quy định, kế hoạch, bài học dừng ở nhóm dòng đầu. Báo cáo và bài giới thiệu không cần hỏi, vì chính yêu cầu đã cho biết.
- Các dòng tự đặt chỉ được nêu trong câu trả lời (tối đa 10 dòng, kèm số dòng còn lại), không bị xóa khỏi tệp.
- Yêu cầu được đọc bằng chữ có dấu. Yêu cầu gõ không dấu có quy tắc riêng. Ảnh, hình, tranh, biểu đồ minh họa không phải ví dụ.

Đo trên các tệp cũ của bộ 50 yêu cầu: thêm 1,4–4,2 giây mỗi tệp. Báo cáo rò nước có 15 dòng tự đặt được báo; thư cảm ơn có "giảm giá 20%", "miễn phí vận chuyển" được báo. Bài học, quy trình, kế hoạch: không báo dòng nào. Lỗi báo nhầm nhãn chưa điền ("Tổng doanh thu tháng 12") được sửa ở phần dưới.

Soát thêm 10 yêu cầu khác nhau (7 Word, 3 slide) trên CORE thật, các lỗi harness tìm được và cách sửa:

- Tiêu đề, đầu bảng và hàng còn trống không còn bị báo là điều tự đặt. CORE vẫn đọc chúng: thử bỏ hẳn khỏi câu hỏi thì tệp giới thiệu công ty mất cả ba câu tự đặt đã báo đúng.
- Tên người dùng đã cho ("Đội ngũ nhân viên của Hoa Mai") không bị báo.
- Hợp đồng gia sư thiếu "2 buổi một tuần" mà app không biết: "lớp 5, 2 buổi" bị đọc thành "5 2", và "lớp 5." đứng trước khoản "2." khớp với nó. Dấu phẩy giờ tách hai số.
- Lời dặn người soạn ("Lưu ý: Tất cả các con số … cần được điền") được gỡ khỏi tệp.
- "[Năm Hiện Tại]" được thay bằng năm của máy chủ.
- Tiêu đề "Giới thiệu chung về công ty" bị app sửa thành "Giới thiệu công về công ty" ở cả bốn lần làm. Một từ trong tiêu đề giờ chỉ bị thay khi cả hai từ bên cạnh đều khớp với câu của người dùng.
- Ngày không ghi năm và mới qua trong 45 ngày là ngày của lần vừa rồi. Trước đó, ngày 30/12/2026, "28/12" bị đọc thành 28/12/2027.
- Biên bản không còn mất ngày người dùng nêu khi model tự thêm giờ. Nếu người dùng nêu nhiều giờ thì ô vẫn để trống và được báo.
- Trang slide chỉ người dùng mới biết nội dung không còn trơ một nhãn ("Đồ ăn nhẹ: ……"); các nhãn khác của trang được thêm vào.
- Ngày người dùng đã nêu ("Thứ Ba, ngày 5 tháng 1 năm 2027" cho "5/1") không bị báo là tự đặt.
- "Tháng 1" và "quý I" trong yêu cầu ngày 30/12/2026 là của năm 2027. Bảng Excel từng ghi "Tháng 1 năm 2026". Báo cáo về tháng đã qua giữ nguyên năm; tháng vừa qua (tháng 11) cũng vậy.
- "Quý I" viết số La Mã mà không kèm năm từng bị bỏ khỏi đầu bảng, còn "quý 1" từng được coi là có trong "quý II". Cả hai đã sửa.
- Bảng "quý I" từng có đủ 12 tháng. Năm bảng của bốn mẫu có một dòng cho mỗi tháng giờ chỉ giữ các tháng của quý hoặc nửa năm người dùng nêu; nêu thêm tháng ở ngoài thì giữ cả năm.
- Tiền viết bằng chữ ("hai triệu rưỡi") không còn bị bỏ khỏi hợp đồng thuê; số tiền nào không tìm được chỗ thì luôn được báo.
- Thư, bài phát biểu, điếu văn, kịch bản dẫn chương trình ghi ngày cụ thể ("tuần tới" thành ngày) và có báo chi tiết tự đặt, như các tệp khác.
- Báo cáo có dòng tự đặt luôn kèm câu nhắc về phần việc đã làm và kết quả mà người dùng không nêu.
- "Năm [Năm]" thành "Năm ……". Tiêu đề slide đếm sai số ý được đếm lại. Thứ trong tuần ở mẫu văn bản được sửa theo lịch, giữ kiểu viết hoa.
- Bảng lương không còn báo thiếu "10,5%" và "3 người" khi bảng đã có cột tỷ lệ và đủ ba dòng.
- Slide tour Đà Lạt từng chép tên công ty, giá và lịch trình của nơi khác từ trang web. Lời dặn cấm việc đó, giá người dùng cho không bị đối chiếu với web, và dòng mượn từ web được báo riêng.
- Slide về nơi ai cũng biết (phố cổ Hội An, chợ Bến Thành) từng dùng khung "Giới thiệu bản thân" hay "Giới thiệu sản phẩm", nên có dòng "Quê quán: ……". Khi khung được chọn có hơn một phần năm số trang cần thông tin riêng, app hỏi thêm một câu đóng: chủ đề là của chung hay của người dùng. Của chung thì chọn lại trong các khung còn lại.
- Bảng tiết kiệm "mỗi tháng 5 triệu" từng cộng 5 triệu hai lần (gửi ban đầu và gửi thêm). Số tiền chỉ nêu một lần giờ chỉ vào ô có tên gần lời người dùng nhất.
- Danh sách khách mời từng bị làm ngoài mẫu, với 14 khách tự đặt mà câu trả lời không nhắc. Cột mẫu đã có không còn bị coi là thiếu; bảng ngoài mẫu có từ hai dòng tự đặt trở lên thì được báo là dữ liệu mẫu.
- "Triệu", "nghìn" không còn là đơn vị tính của một khoản chi.
- Đo cách chọn khung trên 26 yêu cầu (12 của chung, 14 của người dùng): câu hỏi thêm không xếp nhầm yêu cầu nào; mỗi yêu cầu mất chưa tới 2 giây cho cả hai câu hỏi. Với chủ đề của chung, dữ kiện lấy từ trang web chỉ được nêu nguồn, không bị báo là "của nơi khác".
- Bảng so sánh ba nhà cung cấp từng xếp giá của cả ba gói cước internet vào một nhà cung cấp. Khi chỉ một bên có giá, app bỏ mẫu này.
- Góc bo của ô trên slide lấn vào chỗ của chữ nên một dòng vừa khít bị tràn khỏi ô. Lề của ô giờ trừ phần góc bo.
- Tài liệu Word dài nhiều chương (giáo trình, sổ tay, cẩm nang) từng được lập trong một lần, chạm giới hạn 4.096 token cả hai lần và không ra tệp sau hơn bốn phút. Giờ có mẫu `tai-lieu-dai` viết từng chương; tệp Word nào khác bị cắt hai lần cũng chuyển sang cách viết này (`long_file`). Đo: giáo trình 12 chương ra đủ 12 chương, 10.564 chữ, 372 giây; sổ tay 4 chương 3.107 chữ, 176 giây. Trên 20 yêu cầu, mẫu mới nhận đúng cả 5 yêu cầu của nó và không giành yêu cầu nào của mẫu khác.
- Phân số "1/2" trong giáo án không bị coi là ngày; tiêu đề Viết Hoa Từng Chữ không bị coi là tên riêng thiếu nguồn.
- Ba gói cước internet từng được xếp vào mẫu so sánh hai kỳ, giá hai kỳ giống nhau, tăng giảm 0% ở mọi dòng. Khi mọi dòng của bảng so sánh có hai bên bằng nhau, app bỏ mẫu này và CORE tự lập bảng, có cột cả năm.
- Bảng đó từng có thêm cột "Tổng 14 người": số 14 đến từ ví dụ trong lời dặn của harness. Ví dụ trong lời dặn không còn chứa số.
- Bảng chia tiền nhóm có ô cho tổng số tiền. Trước đó, "tổng 1,2 triệu" cho năm người mà chưa ai trả thì mọi ô là 0.

### 2.8. Bảng tính từ vài con số, khung cho bảng ngoài mẫu, 2026-12-30

Soát từng tệp của 24 yêu cầu Excel mới cho thấy phần sai còn lại nằm ở bảng do model tự dựng cả ô lẫn công thức. Sửa theo hướng giao thêm việc này cho harness:

- **Bảng tính ra kết quả từ vài con số** (`figure_sheet.py`, `figure_files.py`): lãi nuôi gà, tiền xăng chia đầu người, lãi trồng rau. CORE chỉ kể các con số (g1, g2…) và các bước tính trên mã đó; harness kiểm mọi số đã nêu đều có mặt, mọi bước đọc được, phần trăm được chia cho 100, rồi viết công thức và cột "Cách tính" bằng chữ. Câu trả lời nhận sẵn kết quả đã tính. Đường này chạy sau mẫu Excel và bảng dự toán; bảng dự toán bỏ sót từ hai con số trở lên thì cũng chuyển sang đây.
- **Mẫu mới:** thu chi và lãi lỗ, kế hoạch tăng đều từng kỳ, so sánh chi phí mua và sử dụng, khấu hao một tài sản theo năm, lương có hoa hồng doanh số, điểm danh theo buổi và học phí. Mẫu chia tiền nhóm nhận tỷ lệ riêng của từng người và người đã trả toàn bộ.
- **Chọn mẫu hai lượt:** lượt hai biết mẫu đầu thiếu gì. Danh sách số tiền, tên của tệp, câu hỏi kết quả ("được bao nhiêu", "cái nào rẻ hơn") không còn bị coi là phần mẫu thiếu.
- **Khung chung cho bảng ngoài mẫu** (`sheet_frame.py`): tên bảng ở trên, lưới, số tiền tách hàng nghìn; công thức và biểu đồ được dời theo. Tên sheet và tên cột kiểu `LichChayBo`, `Khoảng_cách_km` được viết lại thành chữ có dấu (`sheet_names.py`).
- **Lỗi được chặn:** khoản của cả tháng ghi vào từng tuần; số tiền người dùng nêu mà bảng không có; số gõ thành chữ ("0,1") trong ô được công thức đọc; hai biểu đồ đặt cùng một ô; tích đã có công thức lại bị ghi thêm vào cột chi phí khác; "hao hụt 8%" của riêng một khoản bị tính trên cả tổng.

Đo với CORE thật, một lần mỗi câu; các câu này đã dùng để sửa nên không phải phép thử độc lập. Nuôi gà, trồng rau, tiền xăng: 3/3 đúng, 17 đến 19 giây mỗi tệp; trước đó 49 và 83 giây với hai câu đầu, và kết quả lúc đúng lúc sai.

### Số đo

Model thật, một lần chạy mỗi câu, người soạn PR tự chấm nên không thay cho đánh giá độc lập. "Lỗi nặng" là tệp không dùng được nếu không sửa nội dung, hoặc không có tệp.

| Bộ câu tạo Word | Số câu | Lỗi nặng | Ghi chú |
|---|---|---|---|
| Gốc, trên `2124d604` | 50 | 27 | |
| Cùng 50 câu, sau đợt sửa đầu | 50 | 18 | Câu đã dùng để sửa |
| 20 câu mới, sau đợt sửa đầu | 20 | 12 | Cho thấy sửa theo cụm từ không đủ |
| 20 câu mới khác, sau quy tắc theo dạng | 20 | 4 | 2 câu không ra tệp vì giới hạn 60 ký tự |
| 7 câu mới và 3 câu đo lại | 10 | 1 | Lịch một tuần tính thành 14 ngày, đã thêm luật |
| Đo lại 3 câu lỗi | 3 | 0 | Câu đã dùng để sửa |

Các bộ câu khác nhau, nên các tỷ lệ không so được trực tiếp với nhau.

| Phối hợp công cụ | Gốc | Nay |
|---|---|---|
| Slide có ảnh | 0/4 | 4/4 |
| Word có ảnh khi được yêu cầu | 0/2 | 2/2 |
| Hai tệp trong một câu | 0/2 | 2/2 |
| Câu hỏi ngày | 0/2 | 2/2 |

- Ảnh FLUX.2 thật: 3/3 tệp (hai slide, một Word) đủ ảnh, 8 ảnh, người và cảnh đúng Việt Nam khi xem bản dựng. Mỗi tệp mất 142 đến 201 giây.
- Thời gian khi GPU rảnh: 18 đến 76 giây mỗi tệp cho 4 câu đo; trước khi sửa là 26 đến 70 giây.

| Câu cần tìm web rồi tạo tệp | Kết quả |
|---|---|
| Đợt 1, 10 lượt | 9 lượt ra tệp; trong 7 tệp có số, 6 tệp có mọi số khớp trang đã đọc, 1 tệp tự thêm phép tính sai; 2 tệp để trống và nói rõ vì tìm web quá giờ |
| Đợt 2, 7 lượt sau khi sửa | 6 lượt ra tệp; 3 tệp lấy số từ web khớp hết (11/11, 9/9, 12/12) |

| Excel có phép tính | Số câu | Ra tệp | Công thức đúng, dùng được |
|---|---|---|---|
| Trước đợt sửa cuối, gồm 4 câu mới | 7 | 5 | 2 |
| Sau khi sửa, gồm 6 câu mới và 2 câu đo lại | 8 | 7 | 6 |

Hai bộ câu khác nhau nên không so trực tiếp được. Trong 6 câu mới của lượt sau: 4 tệp dùng được, 1 tệp có dòng "Giá thành bán" vô nghĩa, 1 câu không ra tệp. Sau lượt đo này còn sửa thêm, và chỉ kiểm tra bằng cách dựng lại từ kế hoạch đã lưu, chưa đo lại riêng với model: cách viết `@[Tên]` làm câu không ra tệp, cột quá hẹp hiện "###", tiền thuế hiện thành phần trăm, viền và font của bảng.

| Lượt đo cuối, tối 2026-12-27 | Số câu | Dùng được | Ghi chú |
|---|---|---|---|
| Bảng tính, không có trường `working` | 10 | 4 | So sánh A/B trên cùng 10 câu |
| Bảng tính, có trường `working` | 10 | 6 | Giữ trường này |
| Bộ 14 câu cuối: bảng tính | 6 | 4 | Khấu hao hỏng công thức; tiết kiệm không dùng lãi 0,4% |
| Bộ 14 câu cuối: slide, Word, ngày, liên kết | 8 | 4 | Slide Huế thiếu ảnh, giao thừa lệch một ngày, giấy mời thiếu ngày cụ thể, đọc sai ngày của trang tiếng Anh |
| Đo lại bốn lỗi ở dòng trên | 4 | 4 | Câu đã dùng để sửa |
| Bốn câu có số dư chạy hoặc so với hàng trên | 4 | 3 | Bảng tăng trưởng hỏng vì công thức `=(=…`; đã sửa, chỉ kiểm bằng cách dựng lại kế hoạch đã lưu |

Các sửa đổi cuối cùng (dấu `=` thừa, tên tệp mất dấu, định dạng cột tiền, không gộp hai cột đối lập) có test nhưng chưa đo lại với model.

| Bảng dự toán, báo giá, 2026-12-28 (cả câu chat) | Số câu | Đúng | Ghi chú |
|---|---|---|---|
| Model viết công thức (mục 2.4) | 8 | 3 | Câu tờ trình kèm dự toán: 1/4 |
| Harness viết công thức, cùng 8 câu | 8 | 7 | Câu tờ trình: 3/4. Lượt sai rơi về đường cũ vì khoản thứ 8 lại là "Dự phòng"; đã sửa |
| 6 câu mới | 6 | 6 | 5 câu đi đường mới, bảng lương đi đường cũ và thừa một cột; một nhãn VAT ghi 10% cạnh ô trống, đã sửa |
| Sau hai sửa đổi đó, gồm 3 lượt câu tờ trình, 1 câu đo lại, 2 câu mới | 6 | 6 | Một bảng có ghi chú chứa số tự đặt ("Nhất: 5tr"), đã sửa, chỉ kiểm bằng test |

"Đúng" là mọi công thức đúng và đủ số khoản. Hỏi riêng bước lập danh sách với 32 câu (chưa qua lượt chat): 18/21 câu dự toán, báo giá đi đường mới và đúng công thức; 11/11 câu dạng khác đều đi đường cũ. Các câu này đã dùng để chỉnh lời dặn, nên không phải phép thử độc lập.

### Giới hạn còn lại

- Biên bản sự cố khi người dùng chỉ nêu một dòng: model vẫn tự kể việc đã làm. Câu trả lời có báo đây là phần tự đặt.
- Số liệu web chỉ đúng bằng trang tìm được. Model có thể chép sai đơn vị của trang, ví dụ giá vàng nhẫn theo lượng bị ghi là theo chỉ.
- Model có lúc không tìm web khi cần: câu "lịch nghỉ Tết 2027" ra bảng ngày tự đặt.
- Bảng chấm công cả tháng cho nhiều người dài hơn giới hạn một kế hoạch, nên không ra tệp.
- Khi người dùng xin ghi chú, ghi chú vẫn do model viết và có thể có chữ lạ.
- Tên khoản do model gợi ý, có lúc lạ ("Xào nhão" trong dự toán làm đường) hoặc gần trùng nhau.
- Excel có nhiều phép tính ngoài dạng dự toán, báo giá là phần yếu nhất. Harness sửa được chỗ trỏ nhầm ô, không sửa được công thức sai về ý. Ví dụ: câu chia tiền thuê sân bóng ghi mỗi người trả cả 3.200.000 đồng, và bảng khấu hao trừ tiếp thành số âm sau khi máy đã hết thời hạn.
- Slide về một chủ đề phổ thông mà không tìm web có thể có dữ kiện sai, ví dụ slide Hạ Long ghi UNESCO công nhận lần ba năm 2004.

### 2.9. Dòng nói lại lời người dùng bị báo là tự đặt, 2027-01-01

Trên app chính, dưới một thông báo nghỉ Tết có dòng "Lưu ý: tôi tự đặt các chi tiết … nhân viên sẽ quay trở lại làm việc vào ngày thứ Hai, ngày 04 tháng 01 năm 2027", dù người dùng đã viết "đi làm lại ngày 04/01/2027". Tệp đúng, chỉ lời báo sai. Ở câu hỏi của mục 2.7, CORE xếp dòng viết lại dài hơn vào nhóm tự đặt; máy chủ chỉ gỡ được dòng không có gì ngoài ngày, hoặc dòng mà mọi từ đều có trong yêu cầu.

Quyết định: dòng bị báo được xét thêm một lần, theo hai bước.

1. **Máy chủ** (`own_claims.may_say_again`) chỉ cho xét lại khi mọi số tiền, con số, ngày, giờ, tên riêng và lý do trong dòng đều là của người dùng, cho cùng một thứ: "88 Lê Lợi" không thành "88 nhân viên", "600 nghìn" không thành "600 triệu". Câu không có ngày giờ còn phải có ít nhất 60% số từ nằm trong yêu cầu.
2. **CORE** trả lời một câu hỏi đóng, nói lại hay thêm mới, hai lần: dòng đó nằm giữa các dòng khác của tệp, rồi đứng một mình. Dòng chỉ được gỡ khi cả hai lần đều là nói lại. "Nhãn: giá trị" mà giá trị là của người dùng thì hỏi một lần. Mỗi tệp xét lại tối đa 10 dòng.

Câu hỏi lỗi hoặc hết giờ thì dòng vẫn được báo như trước. Tệp không bị sửa.

Vì sao hỏi hai lần: trên 19 câu bẫy (đúng ngày, đúng tên nhưng thêm việc mới), hỏi chung cả tệp bỏ sót 6 câu, hỏi riêng bỏ sót 5 câu, chỉ 2 câu trùng nhau. Hỏi cả hai, thêm bước xét lý do và số viết bằng chữ, thì không sót câu nào khi các câu nằm chung một tệp.

Đo trên CORE thật, 104 yêu cầu Word và slide, nhãn do người soát gán tay:

| Bộ câu | Dòng bị báo | Báo nhầm, trước → sau | Báo đúng bị mất |
|---|---|---|---|
| 1 (40 câu, dùng để chỉnh) | 40 | 11 → 7 | 0 / 16 |
| 2 (40 câu, dùng để chỉnh) | 47 | 11 → 4 | 0 / 25 |
| 3 (24 câu mới) | 33 | 5 → 3 | 0 / 18 |

Các dòng còn lại không rõ thuộc bên nào. Bộ 3 là bộ duy nhất không dùng để chỉnh trước khi đo; lần đo đầu trên bộ này là 5 → 4, dòng thứ hai được gỡ sau khi sửa cách xét "nhãn: giá trị". Thêm tối đa khoảng 5 giây cho tệp có dòng cần xét lại khi máy đang chạy nhiều việc; tệp không có dòng nào như vậy không mất thêm thời gian.

Còn lại:

- 14 trong 27 dòng báo nhầm vẫn còn, chủ yếu là câu viết lại dài, ít từ của người dùng. Nới thêm thì điều tự đặt bắt đầu lọt qua, nên giữ mức này.
- Nhãn sai đặt trước một giá trị đúng ("Doanh thu tháng trước: 120 triệu" khi 120 triệu là của tháng này) có thể không được báo. Khi tệp chỉ có một dòng, hai lần hỏi là một, nên chặn kém hơn.

### 2.10. Ghi nhớ không phải dữ liệu đã đọc, 2027-01-02

Một thông báo về dự án nhắc tới việc người dùng dị ứng với tôm. Ở lượt có đọc tệp, app đưa cả phần ghi nhớ cho bước lập tệp như thể vừa đọc được. Nay chỉ kết quả đọc được đưa vào; ghi nhớ vẫn dùng để biết một chi tiết là của người dùng. Các bước xét số tự đặt vẫn chạy khi lượt có tra cứu mà không ra gì.

Khi bảng lấy số từ câu trả lời trước mà mẫu không có chỗ cho quá nửa số tiền trong đó, hoặc lặp lại chúng cho đủ 12 tháng, app bỏ mẫu và để model tự lập bảng. Dòng "Tổng cộng" chép theo cũng không thành một mặt hàng.

Bảng tính theo mẫu vẫn nhận phần ghi nhớ cần dùng ("các phòng trọ của tôi") qua lời tóm tắt yêu cầu của model.

Dòng "Lưu ý" cũng không còn báo nhầm số ngày tính từ hai ngày đã cho ("03 ngày"), hay ngày cuối của "3 ngày đầu" kể từ ngày đã cho. Chỗ trống cho số điện thoại, địa chỉ chỉ có ở loại văn bản cần chúng.

## 3. Cách quay lại

Hoàn tác commit. Không có cờ mới, không có migration, không đổi dịch vụ.
