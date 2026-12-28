# ADR-241: Tiếng động cho video, khớp với hình

**Ngày:** 2026-12-28

**Trạng thái:** Chủ dự án nghe thử ba model rồi chọn HunyuanVideo-Foley và bỏ Stable Audio (2026-12-28). Mã nằm sau cờ `ASSISTANT_SOUND_EFFECTS_ENABLED`, mặc định tắt; chưa bật trên máy chủ.

**Liên quan:** ADR-227 §17 (tạo video), ADR-235 (clip có lời thoại, nhạc nền), ADR-228 (GPU).

## 1. Vấn đề

Wan2.2 chỉ tạo hình. Clip hoàng hôn 30 giây đầu tiên không có tiếng sóng, trong khi chủ dự án tưởng clip đã có tiếng. Clip nhiều chuyển động (đấm bốc, bước chân) còn cần tiếng rơi đúng lúc hình.

## 2. Quyết định

- **Model:** HunyuanVideo-Foley XXL, mã nguồn ghim ở commit `df7b005`. Model xem từng cảnh của clip đã quay rồi làm tiếng theo chuyển động. Không có model dự phòng.
- **Trước thẻ duyệt:** CORE viết bằng tiếng Anh tiếng chính, tiếng nền liên tục và tiếng phải tránh. Danh sách phải tránh luôn có nhạc, lời nói, tiếng rè; tiếng người và nhạc được bỏ khỏi danh sách khi chúng thuộc về cảnh (chợ đông, người kéo đàn).
- **Sau khi quay xong:** CORE nạp lại rồi model mới làm tiếng, cạnh CORE. Bước này giữ lượt như lúc tạo ảnh, nên tin nhắn gửi trong lúc đó phải chờ thêm một đến hai phút. Bản đầu để chat chạy ngay, nhưng khi ấy tạo ảnh, tạo nhạc hoặc clip kế tiếp sẽ báo lỗi vì GPU bận, và đổi stack có thể làm mất clip vừa quay.
- **Mọi cảnh trong một lượt.** Các cảnh dài bằng nhau được làm cùng lúc, mỗi cảnh thừa 0,25 giây để tan vào cảnh sau.
- **Độ to:** −22 dB. Đỉnh không quá 0,6 và bản quá nhỏ chỉ được nâng tối đa 18 dB, nên cảnh yên vẫn yên. Các cảnh được kéo lại gần nhau một nửa khoảng chênh. Tiếng nhỏ hơn khi clip có nhạc, tự hạ xuống khi có người nói; clip vừa có lời vừa có nhạc thì tiếng nhỏ đều từ đầu tới cuối.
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

Chạy đúng mã của app, cạnh CORE đang phục vụ, trên các clip đã quay sẵn:

| Clip đã quay sẵn | Thời gian làm tiếng | Kết quả |
|---|---|---|
| Đấm bốc, 5 giây | 63 giây | hai cú đấm ở 3,55 và 4,60 giây, đúng lúc găng chạm |
| Đường phố, 5 giây | 63 giây | tiếng xe liền mạch |
| Hoàng hôn, 30 giây, 6 cảnh | 98 giây | sóng liền qua các chỗ nối; khoảng gần như im lặng còn 7% thời lượng |
| Hội thoại có nhạc, 19 giây, 7 cảnh dài ngắn khác nhau | 75 giây | tiếng nằm dưới giọng và nhạc |
| Dài nhất cho phép, 75 giây, 24 cảnh | 108 giây (chỉ riêng model) | VRAM 2.084 MiB |

VRAM cao nhất của model là 2.186 MiB, RAM của tiến trình 12,1 GiB.

Những điều rút ra khi thử:

- **Tiếng đấm bốc ban đầu nghe sai vì có đuôi rè dài 0,3 đến 1,4 giây**, không phải vì lệch hình. Danh sách tiếng phải tránh rút đuôi còn 0,05 đến 0,5 giây tùy lần.
- **Không đưa ví dụ vào câu hỏi cho CORE.** Bản có ví dụ đưa mưa và sấm vào cảnh không có; bản liệt kê tính từ ("khô", "ướt", "sắc") làm mọi câu trả lời lặp lại các từ ấy, tiếng violin thành tiếng cọ khô.

- **Phải nêu một tiếng nền liên tục.** Không có nó, clip biển gần như im lặng 15 đến 66% thời gian ở bốn trong sáu cảnh. Mẫu "over the constant soft …" đưa con số này về 0% trong lượt thử.
- **Clip có lời thoại phải báo CORE rằng giọng đã thu riêng**, nếu không CORE xin tiếng bạn bè trò chuyện và model tạo tiếng rì rầm dưới giọng thật.

CORE viết mô tả cho 26 cảnh khác nhau: 24 câu hợp cảnh; cảnh mưa bị thêm sấm và cảnh đồng lúa bị thêm sáo trúc. Tám clip lời thoại thử thêm đều không nhắc tới giọng nói.

Câu hỏi đóng đọc ý người dùng: 50 câu hỏi riêng về tiếng đều phân biệt đúng clip im lặng và clip có tiếng; 20/20 câu phân biệt đúng nhạc với tiếng động. Khi CORE bận, câu trả lời có thể quá hạn; lúc đó khung mở với tiếng động được chọn sẵn. Câu "có nhạc xuân và tiếng người mua bán" còn bị hiểu là clip có lời thoại.

## 5. Giới hạn

- **Giấy phép** (Tencent Hunyuan Community License) không áp dụng ở Liên minh châu Âu, Anh và Hàn Quốc, nên không được dùng phần này ở đó. Tệp LICENSE và NOTICE đi cùng trọng số và mã nguồn.
- Đám đông có thể nghe như tiếng người nói không rõ chữ.
- Thẻ duyệt không nói trước được là có làm được tiếng hay không, vì tiếng làm sau khi quay.
- Số đo ở mục 4 do máy đo, chủ dự án chưa nghe bản nối vào app; chưa có clip nào được quay và làm tiếng trọn vẹn trong app.

## 6. An toàn

- Model chạy trong bubblewrap: không mạng, không biến môi trường của máy, chỉ đọc mã nguồn, trọng số và thư viện; chỉ ghi được một thư mục tạm.
- Mỗi lần chạy kiểm tra SHA-256 của từng tệp mã nguồn và kích thước từng tệp trọng số. Tệp `.pth` chỉ được đọc như dữ liệu, không chạy mã bên trong.
- Thư viện khóa theo mã băm trong `scripts/foley_worker.py.lock`.
- Mô tả cảnh và mô tả tiếng không vào log và không nằm trong danh sách tiến trình.

## 7. Tắt

Đặt `ASSISTANT_SOUND_EFFECTS_ENABLED=0` rồi khởi động lại app. Mục "Có tiếng động" biến mất và clip trở lại như trước.
