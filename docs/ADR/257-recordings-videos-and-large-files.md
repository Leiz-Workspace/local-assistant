# ADR-257: Nghe bản ghi âm, xem video và nhận tệp lớn

**Ngày:** 2026-12-31

**Trạng thái:** Đang chạy trong app chính từ 13:57 ngày 2027-01-01 (PR #409, #410; bản `46fa3773`). Đã đo và thử trong app riêng trước đó. Thử trên app chính cùng ngày: bản ghi 62 giây nghe xong trong khoảng 25 giây; bản tóm tắt đúng việc và người, nghe nhầm một tên công ty và một hạn "thứ sáu". Đã đo trên bảy bản ghi thật, tới 46 phút (mục 5.1); hai lỗi tìm ra khi đo đã sửa và chạy trong app chính từ 19:53 cùng ngày (PR #415, bản `3220c284`); phần ghi âm chưa thử lại trên app chính sau lần nạp này.

**Liên quan:** dùng cách đọc ở nền của [ADR-254](254-scans-read-in-full-in-the-background.md) và model giọng nói đang phục vụ nút micro, bổ sung [ADR-228](228-proposed-exclusive-gpu-jobs.md) (tác vụ dừng CORE).

## 1. Vấn đề

- Người dùng gửi bản ghi âm cuộc họp hoặc video thì Aevra từ chối. Máy chủ đã có sẵn model nghe tiếng Việt, nhưng chỉ dùng cho nút micro, mỗi lần tối đa 20 giây.
- Tệp gửi lên phải nằm gọn trong một request. Đường link công khai cắt ở 100 MB, và mạng đứt là phải gửi lại từ đầu.
- PDF quét trên 50 MB bị từ chối, dù phần nặng chỉ là ảnh.
- Làm video thì chat phải dừng khoảng 10 đến 17 phút, và chỉ có thể làm ngay lúc bấm đồng ý.

## 2. Quyết định

### 2.1 Gửi tệp thành từng phần

`apps/harness/uploads.py` nhận tệp theo từng phần 8 MiB, có thể gửi tiếp sau khi mất mạng. Tệp đang gửi nằm trong `<thư mục trạng thái>-media/uploads` và bị xóa sau 6 giờ không có phần mới, hoặc khi app khởi động lại.

PDF trên 50 MB được Ghostscript thu nhỏ ảnh trong sandbox rồi mới giữ. Bản được giữ là **bản đã thu nhỏ**.

### 2.2 Một bản ghi âm là một tệp có nhiều trang

- `RecordingJobs.accept` (`apps/harness/recording_jobs.py`) giữ một tệp chữ nhỏ mang tên của bản ghi âm và thêm `.txt`. Bản ghi của tệp đó trong kho trang (`PageStore`) nói phần nào còn phải nghe, nên kho trang chính là hàng đợi.
- `ArtifactStore.open` trả về **bản chép lời tới lúc này** thay cho tệp chữ nhỏ. Vì vậy chat, công cụ tệp, xem trước và tải về đều thấy cùng một nội dung mà không cần sửa từng nơi. Dòng thông tin trả về có kích thước và SHA-256 của bản chép lời. Các tệp khác không bị ảnh hưởng.
- Mỗi mục là 3 phút lời nói. Mỗi khung hình được chọn của video cũng là một mục và do `PageJobs` đọc như đọc ảnh.
- Khung hình của video được chọn khi cảnh đổi và ít nhất 30 giây một lần. Hình giống hình trước thì bỏ. Hai hình được so trên bản xám 32×32 theo **số ô đổi rõ** (từ 8 ô, mỗi ô đổi từ 8/255), không theo mức đổi trung bình: chữ thay đổi trên cùng một nền slide gần như không làm mức trung bình đổi, nên cách cũ chỉ giữ slide đầu tiên.
- Tệp bị đứt (chép từ điện thoại chưa xong) vẫn mang độ dài đầy đủ ở phần đầu tệp. Khi tiếng hết sớm hơn từ 10 giây so với độ dài của chính đường tiếng, phần thiếu là một mục riêng ghi là không chép được, không bị coi là im lặng.
- Tệp gốc bị xóa ngay khi đã lấy xong tiếng và khung hình. Tiếng và khung hình bị xóa khi mọi mục đã xong. Xóa tệp trong Aevra thì tệp làm việc cũng mất, chậm nhất khoảng một phút hoặc khi bước đang chạy kết thúc.
- Gửi lại đúng tệp đó: nếu đã nghe đủ thì dùng lại ngay, nếu có đoạn không nghe được thì nghe lại từ đầu.
- Chỉ khi đã nghe đủ thì bản chép lời mới được đưa vào chỉ mục tìm kiếm. Dòng chỉ mục ghi mã của bản chép lời, nên bản được nghe lại không làm hỏng lần tìm kiếm nào.

### 2.3 Cách nghe

Worker `src/infrastructure/speech_text_worker.py` chạy trong bubblewrap: không có mạng, mọi thư mục chỉ đọc. Nó dùng đúng các tệp model mà manifest giọng nói đã khóa.

1. Silero VAD tìm đoạn có tiếng nói, trong từng cửa sổ 10 phút. Bản sao dành cho VAD được tăng âm lượng theo từng 5 giây. Không làm vậy thì người ngồi xa micro bị bỏ sót (xem §5).
2. Tiếng nói được cắt thành đoạn tối đa 20 giây, ở chỗ yên nhất.
3. Qwen3-ASR-0.6B chép lời. Mỗi lần khởi động làm tối đa 4 mục và ghi lại từng mục ngay khi xong.
4. Model tự nhận ra ngôn ngữ từ ba đoạn dài nhất. Không có đa số thì dùng tiếng Việt.

Model có lúc dừng sau vài chữ ở một đoạn nói liền mạch: 19 giây nói chỉ ra hai chữ "câu chuyện". Đoạn từ 4 giây mà ra dưới 5 ký tự mỗi giây, bị cắt ngang hoặc lặp lại được nghe lại theo hai nửa, cắt ở chỗ yên nhất, và nửa nào vẫn vậy thì cắt thêm một lần. Các phần chỉ được dùng khi có ít nhất gấp đôi số chữ, nên nhạc và tiếng thở vẫn để nguyên.

Câu lặp đi lặp lại hoặc quá dài mà nghe lại vẫn không được thì ghi là "(nghe không rõ)".

### 2.4 Nhường người khác

- Một bước chỉ bắt đầu khi không ai dùng CORE trong 5 giây, không có phép đo và CORE không bị tạm dừng. Khi đã bắt đầu thì chat không dừng nó, vì nó không chiếm chỗ của CORE.
- GPU được mượn cho từng lần khởi động, khi còn trống ít nhất 4,5 GiB VRAM (model dùng tối đa 4.034 MiB, đo ngày 2027-01-01; mức 5,5 GiB trước đó làm nó chuyển sang CPU chỉ vì mở thêm một cửa sổ trình duyệt). Sau đó để trống 20 giây cho nút micro. Chờ 2 phút không mượn được thì dùng CPU (2 luồng), nếu máy còn ít nhất 10 GiB RAM.
- Làm ảnh, nhạc, tiếng động hoặc video thì worker nghe dừng **ngay** (`give_way`). Mục đang dở được nghe lại sau, các mục đã xong vẫn còn.

### 2.5 Khi có lỗi

Lỗi có thể tự hết (hết giờ, thiếu bộ nhớ, đĩa đầy) được thử 8 lần, thưa dần từ 5 giây tới 5 phút. Lỗi khác được thử 2 lần. Sau đó mục được ghi là không nghe được, và bản chép lời nói rõ đoạn nào thiếu. Khởi động lại app chỉ mất bước đang dở. Tệp bị xóa rồi gửi lại giữa lúc đang chuẩn bị được chuẩn bị lại từ đầu, kết quả của lần cũ bị bỏ.

### 2.6 Video chờ lúc không ai dùng

Thẻ duyệt video có thêm lựa chọn `when: "quiet"`. Tác vụ đứng ngoài hàng đợi cho tới khi 15 phút không ai dùng CORE, không có phép đo, không có giọng nói và không có tác vụ khác. Có người nhắn thì tính lại từ đầu. Bấm "Chạy ngay" (`POST /gpu/jobs/{id}/start`) hoặc hủy lúc nào cũng được. Sau 12 giờ không có lúc nào như vậy thì tác vụ dừng với mã `gpu_job_never_quiet`. Khởi động lại app thì tác vụ đang chờ mất, như trước.

Tác vụ chờ lúc yên tĩnh không chiếm chỗ trong hàng đợi của người khác. Mỗi người có tối đa 4 tác vụ chưa xong, và cả máy vẫn tối đa 4 tác vụ đang chạy hoặc chờ chạy ngay.

## 3. Giới hạn

| Giới hạn | Giá trị |
|---|---|
| Một bản ghi âm hoặc video | 1 GiB |
| Độ dài | ghi âm 120 phút, video 30 phút |
| Khung hình được xem của một video | tối đa 60 |
| PDF | nhận tới 500 MB, bản được giữ tối đa 50 MB |
| Tệp Office và tệp khác | 50 MB như trước |
| Một phần khi gửi | 8 MiB |
| Số tệp đang gửi của một người | 3 |
| Tệp gốc đang chờ nghe của một người | 4 GiB |
| Đĩa còn trống để nhận tệp lớn | ít nhất 45 GiB; tài liệu thường vẫn là 2 GiB |

- Máy không biết ai đang nói, và có thể sai tên riêng, con số. Dòng đầu của bản chép lời nói điều đó.
- Trên câu đọc rõ, model 0.6B sai 4,9 % số từ tiếng Việt và 7,6 % số từ tiếng Anh (số đo cũ). Cuộc họp thật có thể tệ hơn nhiều và chưa được đo.
- Thời điểm trong ngoặc là lúc đoạn bắt đầu, không phải của từng từ.
- Loại tệp nhận: m4a, mp3, wav, ogg, oga, opus, aac, flac, amr, wma, aif, aiff, caf; mp4, m4v, mov, mkv, avi, webm, 3gp, mpg, mpeg, mts, m2ts, ogv.
- Video chỉ được xem qua khung hình được chọn. Chuyển động giữa hai khung hình bị mất, và slide hiện dưới 30 giây có thể bị sót. Video có người chuyển động suốt có thể dùng hết 60 khung hình.
- Video MKV hoặc WebM bị đứt có thể không được báo là thiếu tiếng, vì tệp loại này thường không ghi riêng độ dài của đường tiếng.
- Không nghe lại được tệp gốc trong trang, vì nó đã bị xóa.
- Tắt giọng nói (`--no-voice`) thì không nhận bản ghi âm, vì model nằm trong manifest giọng nói.
- Trong lúc một lần nghe chạy trên GPU, nút micro báo bận.

## 4. Quay lui

Dừng app, đặt lại mã cũ, khởi động. Mã cũ không đọc thư mục `-media` và chỉ thấy tệp chữ nhỏ, trong đó dòng cuối giải thích điều này. Bản chép lời vẫn nằm trong kho trang và hiện lại khi có mã mới, miễn là tệp chữ nhỏ còn được giữ. Không có thay đổi nào ở cơ sở dữ liệu.

## 5. Đã đo ngày 2026-12-31

Chạy worker thật trên CPU, 2 luồng, giới hạn 6 GiB RAM, không dùng GPU. Âm thanh là các câu FLEURS có lời đúng, ghép lại với khoảng lặng ở giữa:

| Việc đo | Kết quả |
|---|---|
| 16 câu tiếng Việt, to nhỏ lẫn lộn | sai 20/443 từ (4,5 %), đủ cả 16 câu |
| 4 câu tiếng Anh | sai 6/79 từ, nhận đúng ngôn ngữ |
| Tìm tiếng nói khi không tăng âm lượng | bỏ sót 1/5 câu |
| Tìm tiếng nói khi tăng theo từng 20 giây | bỏ sót 1/16 câu; theo từng 5 giây: không sót câu nào |
| Im lặng, tiếng xì, tiếng ù, tiếng ồn trầm (mỗi loại 1 phút) | không nhận nhầm là tiếng nói |
| Bản ghi 17 phút 40 giây, từ lúc nhận tới lúc xong | 457 giây |
| RAM cao nhất của worker | khoảng 4 GiB |

Đây là câu đọc trong phòng yên tĩnh. Số này không nói gì về cuộc họp thật.

### 5.1 Ghi âm thật, đo ngày 2027-01-01

Bảy bản ghi công khai, 161 phút, khoảng 27.500 từ, có lời chép đi kèm. Lời chép của các tọa đàm thiếu một ít lời nói thật, nên phần "thừa" cao hơn thực tế. Lượt đo này làm trước khi có cách nghe lại theo hai nửa (mục 2.3).

| Bản ghi | Sai tổng cộng | Sai chữ / thiếu / thừa |
|---|---|---|
| Tọa đàm tiếng Việt, 20 phút | 10,6 % | 6,3 / 1,3 / 3,0 |
| Tọa đàm tiếng Việt, 46 phút | 13,3 % | 6,4 / 2,0 / 5,0 |
| Họp tiếng Anh bốn người, 17 phút | 20,9 % | 4,0 / 16,3 / 0,6 |
| Họp tiếng Anh bốn người, 44 phút | 20,8 % | 5,3 / 14,6 / 0,9 |
| Vừa chơi game vừa nói chuyện, micro xa, ba bản | 58,5–62,2 % | |

Nghe lại tọa đàm 46 phút sau khi có cách nghe theo hai nửa: lời thiếu giảm từ 2,0 % xuống 1,2 %, tổng sai 12,7 %, không còn đoạn nào mất từ 12 từ trở lên; xong trong 413 giây dù có ba lượt chat chen vào.

Ở hai cuộc họp, lời nói khi nhiều người nói cùng lúc mất 36 %, còn khi một người nói mất 6–8 %. Bản 44 phút được nghe xong trong 227 giây trên GPU.

Video thật 3 phút (webm, tiếng Anh): chép lời và xem 3 khung hình xong trong 28 giây, câu trả lời đúng nội dung và chữ trên màn hình.

Giới hạn của model nghe, không sửa bằng harness: lời nói chồng nhau; tiếng thu xa; số bị nghe nhầm hoặc bỏ qua ("fifty million" thành "fifteen million", "tám mươi mốt tuổi" mất hẳn dù cắt đoạn theo bảy cách). Vì vậy số trong bản chép cần được nghe lại, và dòng đầu của bản chép vẫn nói điều đó.

## 6. Cần chủ dự án xác nhận

Phần này đã làm theo đề xuất:

1. Xóa tệp gốc sau khi lấy xong tiếng và khung hình.
2. Ghi âm 2 giờ, video 30 phút, 1 GiB.
3. PDF trên 50 MB được giữ ở bản thu nhỏ.
4. Nút micro có thể phải chờ tới khoảng một phút khi đang chép lời.
5. "Chạy ngay" vẫn là lựa chọn mặc định của thẻ video.

## 7. Sẽ đo sau

| Việc đo | Mức đạt |
|---|---|
| Sai từ trên lời nói ghép 10, 30 và 60 phút | ≤ 9 % |
| Sai từ khi có tiếng ồn và tiếng vang | ghi số đo; trên 20 % thì nói rõ ở dòng đầu |
| Chữ bịa ra trong 5 phút im lặng và nhạc | 0 dòng |
| Bản ghi 60 phút | GPU ≤ 10 phút, CPU ≤ 45 phút |
| Chat cạnh lúc đang nghe trên GPU, 10 câu | chậm hơn tối đa 30 %, không lỗi |
| 20 câu hỏi về bản ghi 60 phút | ≥ 17 câu đúng, 0 câu bịa |
| 3 đến 5 bản ghi thật do chủ dự án chọn | chủ dự án nghe và đánh giá |
