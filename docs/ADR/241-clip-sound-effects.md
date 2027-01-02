# ADR-241: Tiếng động cho video, khớp với hình

**Ngày:** 2026-12-28

**Trạng thái:** Chủ dự án nghe thử ba model rồi chọn HunyuanVideo-Foley và bỏ Stable Audio (2026-12-28). Đã bật trên máy chủ từ 2026-12-29 02:33 (PR #388) nhưng chỉ thật sự chạy được từ 12:18 (mục 4.2). Clip phong cảnh dùng một lớp tiếng liền từ 14:18 cùng ngày (PR #391). Công tắc riêng đã bỏ (ADR-248): tiếng động đi theo `ASSISTANT_VIDEO_GENERATION_ENABLED` và cần đủ tệp model.

**Liên quan:** ADR-227 §17 (tạo video), ADR-235 (clip có lời thoại, nhạc nền), ADR-228 (GPU).

## 1. Vấn đề

Wan2.2 chỉ tạo hình. Clip hoàng hôn 30 giây đầu tiên không có tiếng sóng, trong khi chủ dự án tưởng clip đã có tiếng. Clip nhiều chuyển động (đấm bốc, bước chân) còn cần tiếng rơi đúng lúc hình.

## 2. Quyết định

- **Model:** HunyuanVideo-Foley XXL, mã nguồn ghim ở commit `df7b005`. Model xem clip đã quay rồi làm tiếng theo chuyển động. Không có model dự phòng.
- **Trước thẻ duyệt:** CORE viết bằng tiếng Anh tiếng chính, tiếng nền liên tục và tiếng phải tránh. Danh sách phải tránh luôn có nhạc, lời nói, tiếng rè; tiếng người và nhạc được bỏ khỏi danh sách khi chúng thuộc về cảnh (chợ đông, người kéo đàn).
- **Sau khi quay xong:** CORE nạp lại rồi model mới làm tiếng, cạnh CORE. Bước này giữ lượt như lúc tạo ảnh, nên tin nhắn gửi trong lúc đó phải chờ thêm một đến hai phút. Bản đầu để chat chạy ngay, nhưng khi ấy tạo ảnh, tạo nhạc hoặc clip kế tiếp sẽ báo lỗi vì GPU bận, và đổi stack có thể làm mất clip vừa quay.
- **Một bản tiếng liền cho cả clip.** Clip dài được nghe qua các cửa sổ 8 giây, hai cửa sổ cạnh nhau chung 3 giây. Ở mỗi bước, phần chung được hòa lại, nên không có chỗ nối.
- **Clip nhiều cảnh có thêm một lớp nền không nhìn hình.** Lớp này chỉ theo mô tả chữ nên không đổi khi hình chuyển cảnh, và to bằng lớp theo hình.
- **Clip chỉ quay phong cảnh cũng chỉ có lớp không nhìn hình** (mục 4.2). Không có gì phải rơi đúng lúc hình, còn tiếng theo hình thì đổi ở mỗi chỗ cắt. Áp dụng cho clip từ 6 giây trở lên mà CORE xếp vào nơi chốn, thiên nhiên hoặc thời tiết; clip 5 giây vẫn theo hình.
- **Clip có lời thoại chỉ có lớp không nhìn hình.** Thấy miệng cử động là model tự tạo thêm giọng nói (mục 4.1).
- **Độ to:** −22 dB. Đỉnh không quá 0,6 và bản quá nhỏ chỉ được nâng tối đa 18 dB, nên cảnh yên vẫn yên. Ở lớp theo hình, các cảnh được kéo lại gần nhau một nửa khoảng chênh. Tiếng nhỏ hơn khi clip có nhạc, tự hạ xuống khi có người nói; clip vừa có lời vừa có nhạc thì tiếng nhỏ đều từ đầu tới cuối.
- **Hình không mã hóa lại:** bước ghép chỉ chép hình và trộn tiếng.
- **Mặc định có tiếng.** Khung tạo video có mục "Có tiếng động" được chọn sẵn và một ô ghi loại tiếng. Khi nhắn bình thường, CORE trả lời một câu hỏi đóng xem người dùng có muốn clip im lặng không.
- **Không làm được thì clip vẫn được giữ**, và câu trả lời nói rõ là không có tiếng động.

### So sánh ba model trên cùng ba cảnh

| Model | Thời gian mỗi bản 5 giây | GPU | Nhận xét |
|---|---|---|---|
| HunyuanVideo-Foley | khoảng 70 giây, tính cả nạp | 2.186 MiB sau khi nạp từng khối (trước đó 3.918 MiB) | khớp chuyển động; được chọn |
| Stable Audio 3 Medium | 1,4 đến 8 giây | 3.456 MiB | không nhìn hình; chủ dự án bỏ |
| MOSS-SoundEffect v2 | 17 đến 22 giây | 5.386 MiB | không nhìn hình, chậm hơn |

## 3. Cách chạy trên GPU đang có CORE

- Hai model nhìn hình và model đọc chữ được nạp lần lượt, xong thì gỡ ra.
- Các khối của model chính nằm trong tệp trọng số ánh xạ vào RAM; mỗi khối chỉ lên GPU trong lượt của nó. Vì vậy cần nhiều bộ nhớ đệm: tiến trình lên tới 12 GiB, phần lớn là đệm của tệp trọng số.
- 25 bước thay vì 50: thời gian lấy mẫu giảm một nửa, nghe không khác trong các bản thử.
- Chỉ bắt đầu khi còn trống 2.900 MiB VRAM và 12 GiB RAM.

## 4. Kết quả đo khi phát triển (2026-12-28)

Bản đầu, làm tiếng riêng cho từng cảnh, chạy cạnh CORE đang phục vụ trên các clip đã quay sẵn:

| Clip đã quay sẵn | Thời gian làm tiếng | Kết quả |
|---|---|---|
| Đấm bốc, 5 giây | 63 giây | hai cú đấm ở 3,55 và 4,60 giây, đúng lúc găng chạm |
| Đường phố, 5 giây | 63 giây | tiếng xe liền mạch |
| Hoàng hôn, 30 giây, 6 cảnh | 98 giây | khoảng gần như im lặng còn 7% thời lượng; chỗ nối nghe thấy rõ (mục 4.1) |
| Hội thoại có nhạc, 19 giây, 7 cảnh dài ngắn khác nhau | 75 giây | có giọng nói lạ ở nền (mục 4.1) |
| Dài nhất cho phép, 75 giây, 24 cảnh | 108 giây (chỉ riêng model) | VRAM 2.084 MiB |

VRAM cao nhất của model là 2.186 MiB, RAM của tiến trình 12,1 GiB.

Những điều rút ra khi thử:

- **Tiếng đấm bốc ban đầu nghe sai vì có đuôi rè dài 0,3 đến 1,4 giây**, không phải vì lệch hình. Danh sách tiếng phải tránh rút đuôi còn 0,05 đến 0,5 giây tùy lần.
- **Không đưa ví dụ vào câu hỏi cho CORE.** Bản có ví dụ đưa mưa và sấm vào cảnh không có; bản liệt kê tính từ ("khô", "ướt", "sắc") làm mọi câu trả lời lặp lại các từ ấy, tiếng violin thành tiếng cọ khô.

- **Phải nêu một tiếng nền liên tục.** Không có nó, clip biển gần như im lặng 15 đến 66% thời gian ở bốn trong sáu cảnh. Mẫu "over the constant soft …" đưa con số này về 0% trong lượt thử.
- **Clip có lời thoại phải báo CORE rằng giọng đã thu riêng**, nếu không CORE xin tiếng bạn bè trò chuyện và model tạo tiếng rì rầm dưới giọng thật.

CORE viết mô tả cho 26 cảnh khác nhau: 24 câu hợp cảnh; cảnh mưa bị thêm sấm và cảnh đồng lúa bị thêm sáo trúc. Tám clip lời thoại thử thêm đều không nhắc tới giọng nói.

Câu hỏi đóng đọc ý người dùng: 50 câu hỏi riêng về tiếng đều phân biệt đúng clip im lặng và clip có tiếng; 20/20 câu phân biệt đúng nhạc với tiếng động. Khi CORE bận, câu trả lời có thể quá hạn; lúc đó khung mở với tiếng động được chọn sẵn. Câu "có nhạc xuân và tiếng người mua bán" còn bị hiểu là clip có lời thoại.

### 4.1 Chủ dự án nghe bản đầu (2026-12-29)

Đấm bốc và đường phố đạt. Hai lỗi còn lại đều đo lại được, mỗi clip hai lần chạy với hai số ngẫu nhiên khác nhau trừ khi ghi khác:

| Lỗi | Bản đầu | Bản sửa |
|---|---|---|
| Hoàng hôn: tiếng nền đứt mỗi khi chuyển cảnh. Âm sắc đổi ở chỗ chuyển cảnh, so với những chỗ khác trong cùng clip | 20,6 và 14,6 dB, so với 7,1 và 5,9 | 5,7 và 7,6 dB, so với 4,5 và 5,9 |
| Hội thoại: có giọng như tiếng Trung ở nền. Số giây Silero nhận là tiếng nói, trong 18,9 giây | 11,7 và 11,3 | 0 và 0 |

- **Giọng lạ đến từ việc nhìn miệng.** Cùng cách làm mới nhưng vẫn cho model nhìn hình thì còn 11,6 và 12,5 giây tiếng nói, dù "speech, voices" luôn nằm trong danh sách phải tránh.
- Chạy trọn đường đi của app một lần nữa với mô tả do CORE viết: hoàng hôn 6,6 dB ở chỗ cắt so với 5,6 dB ở chỗ khác; hội thoại còn 0,1 giây bị nhận là tiếng nói (đo trên phần chênh lệch với clip gốc).
- **Chỉ dùng cửa sổ chung thì chưa đủ** cho clip hoàng hôn: 8,1 và 11,5 dB. Lớp nền không nhìn hình đưa con số về gần mức bình thường của clip.
- **Trọng số các cửa sổ cộng lại đúng bằng 1 ở mọi độ dài.** Bản nháp đầu của cách này cộng thành tới 1,5 ở clip 13, 14, 15, 18, 19 và 23 giây; lượt rà soát mã tìm ra và đã sửa, có test cho mọi độ dài từ 1 tới 75 giây.
- **Lớp nền cũng chỉ được nâng tối đa 18 dB**, như mọi bản tiếng khác.
- **CORE vẫn có lúc xin tiếng người** cho clip hội thoại ("murmur of coffee shop chatter", 1 trong 8 cảnh thử). Máy chủ bỏ phần đó và chỉ giữ tiếng nền đều.
- **Clip một cảnh không đổi:** với cùng số ngẫu nhiên và cùng mô tả, bản mới khác bản đầu dưới −52 dB. Trong app, số ngẫu nhiên khác nhau ở mỗi lần làm, nên cùng một clip làm lại sẽ ra một bản tiếng khác.
- Clip 30 giây mất 124 tới 151 giây (bản đầu 97 và 136 giây khi đo cùng lúc); clip hội thoại 77 và 87 giây. VRAM cao nhất 2.264 MiB. Clip 75 giây lên tới 2.488 MiB, sát mức được phép 2.500 MiB, nên model nay chỉ tính tối đa 24 dòng một lượt: còn 2.266 MiB, lâu hơn 18 giây.

### 4.2 Clip hoàng hôn thật đầu tiên trong app (2026-12-29)

Tiếng động chưa từng chạy được trong app cho tới 12:18 hôm đó. Thư viện của `foley_worker.py` chỉ được cài cho một bản mã ở thư mục khác, mà `uv python find` lại trả về môi trường của chính dự án, nên app báo "sẵn sàng" sai và clip hội thoại đầu tiên ra không có tiếng. Nay app hỏi `uv sync --check` trước, dùng chung với phần khẩu hình.

Clip hoàng hôn 30 giây quay lúc 12:36 có tiếng. Chủ dự án nghe hai bản cùng hình: bản của app (có lớp theo hình) và bản chỉ có lớp không nhìn hình. Chủ dự án chọn bản thứ hai, nhưng nghe thấy tiếng lục bục ở mấy giây đầu.

| | Bản của app | Bản được chọn |
|---|---|---|
| Âm sắc đổi ở năm chỗ cắt, so với chỗ khác | 12,9; 15,7; 2,3; 6,2; 3,3 dB, so với 4,8 | 3,2; 6,6; 5,4; 7,9; 3,1 dB, so với 5,9 |

- **Tiếng lục bục là do model tự thêm:** 122 tiếng rất ngắn trong 30 giây, cao hơn xung quanh tới 43 dB. Lớp nền vốn nhỏ nên được nâng 18 dB, và chúng nổi lên theo.
- **Câu mô tả là một phần nguyên nhân.** CORE viết tiếng nền là "gió biển xào xạc"; hai lượt thử với mô tả ấy còn 75 và 166 tiếng dù đã dặn model tránh. Hai lượt với tiếng nền là chính tiếng nước thì không có tiếng nào. Vì vậy câu hỏi cho CORE nay nói: khi tiếng chính là nước, gió, mưa hoặc lửa thì tiếng nền cũng là thứ ấy, nghe liền một dòng.
- **Máy chủ lọc phần còn sót:** mỗi dải âm không được cao hơn mức quen thuộc quanh nó quá 4 dB. Sóng dâng chậm nên giữ nguyên. Từng giây cũng được kéo lại gần nhau một nửa khoảng chênh, vì giữa hai con sóng model gần như im.
- **Chỉ lọc khi cảnh chỉ có nước, gió, mưa hoặc tuyết chảy liền.** CORE trả lời bằng một câu hỏi đóng: đúng 16 trên 18 cảnh thử, trong đó chim hót, ếch kêu, bước chân, chuông, lửa trại và nước nhỏ giọt đều được giữ. Hai cảnh lệch là cánh đồng quạt gió và giông có sấm. Bản nháp hỏi ngược lại ("có tiếng ngắn không") và lượt đọc soát chỉ ra tiếng chim, hải âu sẽ bị lọc mất; thử lại với CORE thì tiếng bước chân cũng vậy. Không hỏi được CORE thì không lọc, và clip lại làm tiếng theo hình.

| Làm lại tiếng của chính clip ấy bằng mã mới, mô tả do CORE viết | Lần 1 | Lần 2 |
|---|---|---|
| Tiếng rất ngắn trong 30 giây | 0 | 0 |
| Mức của từng nửa giây | −27 đến −14 dB | −25 đến −20 dB |
| Âm sắc đổi nhiều nhất ở chỗ cắt, so với chỗ khác | 1,3 so với 1,3 dB | 1,6 so với 0,9 dB |
| Thời gian | 105 giây | 105 giây |

### 4.3 Ô "Loại tiếng động" ở clip có lời thoại (2027-01-02)

Với clip hai người nói chuyện, UNRESTRICTED điền "tiếng nói của hai người bạn" vào ô này. Phần làm tiếng đã chặn tiếng người (mục 4), nên clip không hỏng, nhưng ô ghi sai. Câu hỏi nay có thêm `only_speech`; khi chỉ là lời nói thì ô để trống.

## 5. Giới hạn

- **Giấy phép** (Tencent Hunyuan Community License) không áp dụng ở Liên minh châu Âu, Anh và Hàn Quốc, nên không được dùng phần này ở đó. Tệp LICENSE và NOTICE đi cùng trọng số và mã nguồn.
- Tiếng nước của clip phong cảnh không rơi đúng lúc con sóng trong hình. Cảnh giông có thể bị bớt tiếng sấm gắt, vì CORE từng cho là chỉ có mưa gió.
- Đám đông có thể nghe như tiếng người nói không rõ chữ.
- Thẻ duyệt không nói trước được là có làm được tiếng hay không, vì tiếng làm sau khi quay.
- Trong clip có lời thoại, tiếng động không khớp với cử chỉ, vì model không nhìn hình.

## 6. An toàn

- Model chạy trong bubblewrap: không mạng, không biến môi trường của máy, chỉ đọc mã nguồn, trọng số và thư viện; chỉ ghi được một thư mục tạm.
- Mỗi lần chạy kiểm tra SHA-256 của từng tệp mã nguồn và kích thước từng tệp trọng số. Tệp `.pth` chỉ được đọc như dữ liệu, không chạy mã bên trong.
- Thư viện khóa theo mã băm trong `scripts/foley_worker.py.lock`.
- Mô tả cảnh và mô tả tiếng không vào log và không nằm trong danh sách tiến trình.

## 7. Tắt

Không còn công tắc riêng (ADR-248). Muốn một clip không có tiếng thì bỏ chọn "Có tiếng động" khi tạo; muốn bỏ hẳn thì hoàn lại commit.
