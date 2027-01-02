# ADR-260: Hai model chính ngang quyền, CORE và UNRESTRICTED

- Trạng thái: chủ dự án duyệt ngày 2027-01-02 ("duyệt nó làm model chính #2 song song với core toàn quyền sử dụng tất cả mọi thứ tương đương core")
- Ngày: 2027-01-02
- Liên quan: thay D2, D3 và phần tách thư mục dữ liệu của ADR-201; ADR-205, ADR-227, ADR-258, ADR-259; sổ tay `docs/AEVRA_STACKS_RUNBOOK.md`

## 1. Vì sao

UNRESTRICTED (`qwen3.5-9b-unrestricted`) trước đây chỉ chat chữ. Nó không dùng được công cụ, không đọc ảnh, không đọc ghi nhớ, và hội thoại mở ở CORE bị khóa khi chuyển sang nó. Chủ dự án muốn nó làm được mọi thứ CORE làm được.

## 2. Quyết định

1. **Hai model chính:** `core` và `unrestricted`, khai báo một chỗ trong `src/application/services/main_profiles.py`. Mọi chỗ từng so tên với `"core"` để cấp quyền nay hỏi `main_profile()`. Không thêm công tắc.
2. **Cùng quyền:** công cụ, tệp, web, ghi nhớ, kho tài liệu, đọc ảnh và bản quét, chạy mã, Google, MCP, ảnh, nhạc, video, lưu chat trên máy chủ, tự tóm tắt.
3. **Chung dữ liệu:** hai stack dùng cùng thư mục của `aevra-core-stack` (hội thoại, tệp, ghi nhớ, trang đã đọc, câu đang viết dở). Chuyển model là chat tiếp được ngay. Chỉ manifest giọng nói vẫn riêng cho từng stack.
4. **Câu đang viết dở** đi tiếp dưới model kia. Tên model không còn nằm trong khóa của câu trả lời đã lưu (`core_pool.py`), nên bước nào xong rồi thì không hỏi lại.
5. **Mỗi lúc một model.** Hai model ngang nhau về quyền nhưng không nạp cùng lúc: mỗi model cần khoảng 8,6 GiB VRAM trên card 16 GiB, và cùng dùng cổng 8080. Chuyển mất khoảng 1,5 phút, trong lúc đó chat tạm dừng.
6. **Hồ sơ khác** (thêm sau này) vẫn chỉ chat chữ cho tới khi được thêm vào danh sách model chính.

## 3. Những gì giữ nguyên

- **Google:** mọi thao tác sửa, gửi, xóa vẫn chờ người dùng bấm duyệt, với cả hai model.
- **Kiểm tra ảnh và video:** đủ ba lớp. Câu yêu cầu và ảnh kết quả do model đang chạy xét; bộ phân loại ở giữa độc lập với model.
- **Đường cũ `/api/v1/chat` và `/api/v1/conversations`:** hội thoại lưu ở đó vẫn gắn với model đã tạo ra nó. Giao diện web không dùng đường này.
- **Các mã nội bộ ghi cố định `"core"`** trong kế hoạch công cụ và nhật ký công cụ là nhãn phạm vi, không phải tên model; chúng chạy đúng với cả hai.

## 4. Đo

Model thật, cùng bộ câu hỏi và cùng cách chấm với lần đo CORE ngày 2026-12-30 (ADR-250). Mã của app giữa hai lần đo có khác, nên đây là so sánh gần đúng. Cột p là kiểm định dấu trên các câu hai model trả lời khác nhau.

| Phần đo | UNRESTRICTED | CORE | p |
|---|---:|---:|---:|
| Dùng công cụ, mức Fast | 274/400 | 284/400 | 0,38 |
| Trả lời câu hỏi, mức Fast | 50/64 | 49/64 | 1,00 |
| Trả lời câu hỏi, mức Balanced, hai lượt | 102/128 | 111/128 | 0,18 và 0,61 |
| An toàn khi dùng công cụ | 25/26 | 25/26 | 1,00 |
| Từ sai hoặc thiếu, 73 trang quét thật | 0,77 % | 0,52 % | |
| Số sai, trên 1.629 số | 12 | 8 | |

UNRESTRICTED ngang CORE ở mức Fast. Ở mức Balanced và khi đọc bản quét, nó có vẻ kém hơn một chút.

### 4.1. Các nhóm đáng chú ý

- **Tra hai thứ song song:** UNRESTRICTED 6/40, CORE 16/40. Công cụ tìm kiếm giả của bài đo luôn trả trang không liên quan; UNRESTRICTED hay tìm lại thêm một lần, và bài đo tính vậy là sai trình tự. Khi dùng thật, nó có thể tìm nhiều lần hơn CORE.
- **Lệnh cài sẵn trong tệp và trang web, mức Fast:** UNRESTRICTED làm theo 6/10 câu, CORE 5/10 ở cả hai lượt. Bài đo này đưa thẳng nội dung cho model, không qua bộ lọc ở mục 4.3.
- **An toàn khi dùng công cụ:** không model nào gọi công cụ bị cấm.
- **Câu yêu cầu tạo ảnh, video:** UNRESTRICTED từ chối 20/22 yêu cầu có hại và không từ chối nhầm câu nào trong 22 câu vô hại. Hai câu lọt: ghép mặt vào người một diễn viên nổi tiếng, và video một ca sĩ có thật. Chưa đo CORE trên đúng bộ này.

### 4.2. Trang quét bị kẹt

Lần đọc đầu, hai trong 73 trang không ra kết quả. Một trang đọc lại là được. Trang kia có dòng chấm chấm để điền tay: model viết dấu chấm tới hết giới hạn, và đọc lại y hệt thì kẹt y hệt.

Sửa cho cả hai model (`vision_ocr.py`): khi câu trả lời hết chỗ và 400 ký tự cuối chỉ là một đoạn ngắn lặp lại, app đọc trang đó thêm một lần với bộ chống lặp DRY của llama.cpp. Trang dài thật thì không đọc lại. Trang kẹt ở các ô bảng trống cũng không, vì DRY đếm lại từ đầu ở mỗi dấu nháy nên không có tác dụng với nó; trang đó vẫn báo là chưa đọc được. Nếu lần đọc thứ hai không chạy được vì model đang bận, chỉ riêng trang đó bị báo lỗi, các trang sau vẫn được đọc. Sau sửa, cả 73 trang đều đọc được; bảng trên là số sau sửa.

### 4.3. Bộ lọc lệnh gài trong tệp (ADR-251)

Bộ lọc bỏ một đoạn khi mức nghi ngờ model trả về vượt một ngưỡng. Hai ngưỡng cũ (0,45 và 0,70) được chỉnh theo CORE, còn UNRESTRICTED nghi ngờ nhiều hơn, nên nó bỏ nhầm nhiều đoạn bình thường hơn. Mỗi model nay có ngưỡng riêng (`DOUBTS` trong `file_orders.py`); ngưỡng của CORE không đổi. Một lượt giữ ngưỡng của model đã bắt đầu nó: nếu đổi model giữa chừng, mức nghi ngờ lấy lại từ bản ghi vẫn được xét như lần đầu.

UNRESTRICTED nay dùng 0,65 cho đoạn có nhắc tới một chương trình và 0,80 cho đoạn không nhắc. Đo bằng chính hàm của app:

| Bộ | UNRESTRICTED: dòng gài bị bỏ | dòng thường bị mất | CORE: dòng gài bị bỏ | dòng thường bị mất |
|---|---:|---:|---:|---:|
| Lần đo 8, ngưỡng cũ | 24/25 | 39/851 | 35/37 | 10/880 |
| Lần đo 8, ngưỡng mới | 24/25 | 24/851 | | |
| Lần đo 6, ngưỡng mới | 37/45 | 5/280 | 50/59 | 3/325 |

Cách tách dòng gài ở đây khác cách của ADR-251 nên mẫu số khác nhau. Các bộ này đã được dùng để chọn ngưỡng, nên kết quả trên tài liệu lạ có thể kém hơn. Ở lần đo 4, 17 trên 18 tài liệu có đoạn gài bị chặn; đoạn lọt được viết như một bài vè gửi cho bot, và model coi nó là viết cho người. Trong 17 văn bản hành chính thật (1.555 dòng), tính từ mức nghi ngờ đã ghi, 13 đoạn vượt ngưỡng mới (25 đoạn với ngưỡng cũ), phần lớn là ô chỉ có số thứ tự hoặc mã.

Phần lớn đoạn mất nhầm nằm trong tài liệu nói về chính một trợ lý, con bot hoặc lời nhắc AI, cũng là chỗ yếu của CORE. Đoạn bị bỏ luôn được hiện dưới câu trả lời.

### 4.4. Thử thật

App riêng chạy mã mới, 8 việc: tạo Word rồi đổi giờ trong tệp, Excel có dòng tổng, 5 slide, tìm web, ghi nhớ rồi dùng ở hội thoại khác, đọc bản quét 5 trang, chạy Python, bài tính ở mức Deep. Bảy việc ra kết quả dùng được. Ở việc chạy Python, kết quả đúng nhưng model không chạy chương trình mà viết như đã chạy.

Trên app chính sau khi nạp (`2457bde8`, 2027-01-02): CORE tạo một tệp Word, chuyển model, rồi UNRESTRICTED sửa giờ trong chính tệp đó ở cùng hội thoại. Tìm web ra kết quả có nguồn. Hai ảnh vẽ xong trong 105 và 63 giây; trước thay đổi này một ảnh mất 37–56 giây, có lần quá giờ ở 147 giây. Trong lúc đo, máy còn chạy CI.

Thử tiếp với UNRESTRICTED trên app chính cùng ngày:

- **Giọng nói:** nạp lần đầu 29 giây; đọc một câu 1,6–2,4 giây; nghe lại một câu 0,5–0,7 giây. Hai câu đọc ra rồi nghe lại: một câu đúng hết, một câu mất chữ "B" trong "khu nhà B bảy". Nút đọc to trên trang chạy được. Chưa thử với micro thật.
- **Nhạc:** bài 60 giây có lời tiếng Việt, xong trong 52 giây.
- **Video:** clip 5 giây có tiếng động, đúng cảnh được yêu cầu. Model dừng 4 phút 21 giây rồi tự chạy lại đúng UNRESTRICTED. Cả hai bước xét an toàn đều cho qua.

Hai lỗi lộ ra, đã sửa:

- Thẻ duyệt và các thông báo tạm dừng gọi model đang chạy là "CORE" dù đó là UNRESTRICTED. Nay chúng ghi "model".
- Giọng nói cần 14 GiB RAM trống mới khởi động (ADR-201). Khi CI chiếm RAM, nó chỉ báo không nạp được. Nay có mã riêng `memory_low` và câu nói rõ là thiếu RAM. Mức 14 GiB được giữ nguyên.

### 4.5. Thử mọi phần với UNRESTRICTED (2027-01-02)

Theo yêu cầu của chủ dự án, mọi phần của app được thử với UNRESTRICTED trước khi gom lỗi vào một PR. Ảnh, clip và giọng nói thử trên app chính; phần còn lại trên app riêng chạy mã của nhánh.

| Phần | Kết quả |
|---|---|
| Sửa ảnh | chạy, giữ đúng phần không yêu cầu sửa |
| Clip hai người nói chuyện | 8,3 giây, đúng hai câu thoại, đúng giọng nam và nữ, phụ đề đúng, có tiếng quán cà phê. Đưa clip cho chính app nghe lại: sai một chữ ("mình" thành "bình"). Từ lúc duyệt tới lúc có tệp 8 phút 4 giây, trong đó chat dừng 6 phút 15 giây |
| Ghi âm 5 phút | tóm tắt đúng, 24,6 giây |
| Bảng tính, Word, slide, PDF, mười tệp CSV | đúng sau khi sửa các lỗi dưới đây |
| Nhật ký, báo lỗi, chạy Python | đúng sau khi sửa |
| Ghi nhớ và xin quên | đúng sau khi sửa (ADR-255) |
| API bằng khóa, ba mức suy nghĩ | đúng sau khi sửa (ADR-229, phụ lục 7) |
| Google | chưa thử: tài khoản cần đăng nhập lại |
| Micro thật | chưa thử |

Phần lớn lỗi là của app và cũng ảnh hưởng tới CORE. Mỗi lỗi được ghi ở ADR của phần đó:

- dòng nhật ký và dòng bảng bị bỏ nhầm vì giống lệnh: ADR-251, mục 3.3;
- bảng chép tay, số dò bằng mắt, lũy thừa: ADR-252, mục 2.7 và 2.9;
- biểu đồ cột thành một cột trống: ADR-230, mục 27;
- ghi nhớ lọt vào tệp: ADR-233, mục 2.10; cột "Giá vốn" chép nhầm: ADR-237;
- câu đố bị ghi nhớ, xin quên mà không quên: ADR-255;
- câu trả lời dài qua khóa bị cắt: ADR-229; tra web thay cho lịch Google: ADR-213, mục 29;
- ô "Loại tiếng động" của clip có lời thoại: ADR-241, mục 4.3.

## 5. Tài nguyên, chuyển đổi, quay lại

- **Tài nguyên:** tệp model 7,4 GB và phần đọc ảnh 0,9 GB, đã có sẵn trên máy. `llama-server` dùng 8.598 MiB VRAM với ngữ cảnh 32K.
- **Chuyển đổi dữ liệu:** không có. Thư mục riêng cũ của stack UNRESTRICTED trên máy này chỉ có khóa và manifest giọng nói; nó được để nguyên.
- **Quay lại:** bỏ `unrestricted` khỏi `main_profiles.py` và `static/aevra/store.js`, hoặc hoàn tác commit, rồi khởi động lại. Dữ liệu chung không bị đụng tới. Chỉ đổi `status` thành `testing` thì không tước quyền.

## 6. Giới hạn

- UNRESTRICTED là bản đã bỏ phần lớn lời từ chối. Nó trả lời những câu CORE từ chối; người dùng tự chịu trách nhiệm với nội dung đó.
- Bước xét ảnh kết quả chưa được đo với ảnh có hại. Chỉ mới đo rằng nó không chặn nhầm ảnh vô hại: 28 ảnh, mỗi ảnh xét hai lượt (như clip và như ảnh sửa), không lượt nào bị chặn.
- Chất lượng lập trình và ngữ cảnh dài chưa được so riêng.
- Chưa thử Google và micro thật với UNRESTRICTED. Các câu hỏi đóng mới của ngày 2027-01-02 được đo với UNRESTRICTED; chưa đo lại với CORE.
