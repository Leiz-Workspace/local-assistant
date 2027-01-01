# ADR-245: Khẩu hình khớp lời nói trong clip hội thoại

**Ngày:** 2026-12-29

**Trạng thái:** Chủ dự án duyệt nối ngày 2026-12-29. Đã bật trên máy chủ ngày 2026-12-29 11:46 (PR #390). Công tắc riêng đã bỏ (ADR-248): khẩu hình đi theo `ASSISTANT_VIDEO_GENERATION_ENABLED` và cần đủ tệp model.

**Liên quan:** ADR-235 (clip có lời thoại), ADR-244 (giọng có nhấn nhá), ADR-227 §16 (bỏ lip sync cũ) và O7 (cho phép ComfyUI), ADR-228 §5 (việc GPU cần duyệt).

## 1. Vấn đề

Wan2.2 chỉ tạo hình câm, nên miệng cử động mà không theo lời. Chủ dự án nhận xét khẩu hình giống tiếng Trung hơn tiếng Việt. Ba lần thử LatentSync trước đây sửa miệng trên clip đã quay đều không đạt.

## 2. Quyết định

- **Model:** LongCat-Video-Avatar 1.6 bản int8, quay thẳng từ một ảnh và một đoạn tiếng. Model này thay Wan2.2 ở bước quay của clip hội thoại; clip không lời vẫn do Wan2.2 quay.
- **Mọi phần khác giữ nguyên:** kịch bản, giọng đọc, ảnh, thẻ duyệt, bộ lọc an toàn, phụ đề, nhạc, tiếng động.
- **Mỗi cảnh nghe phần tiếng của chính nó.** Cảnh không có ai nói thì nghe im lặng, nên miệng khép.
- **Cảnh dài** quá 93 khung hình được quay thành hai đoạn chung 13 khung, tối đa 173 khung (6,9 giây).
- **Độ mạnh của tiếng là 0,45.** Ở mức mặc định 1, miệng há to và chu hẳn ra ở âm "u"; chủ dự án thấy phô trương. Chủ dự án xem ba mức 0,5, 0,35 và 0,2 rồi chọn 0,35 (mục 4); sau khi xem clip thật đầu tiên quay ở mức ấy, chủ dự án nâng lên 0,45 cùng ngày 2026-12-29.
- **Bốn bước lấy mẫu** với adapter DMD, thay vì tám: nhanh gấp đôi, hình không khác thấy được.
- **Clip quá dài thì quay như cũ.** Phim khớp miệng dài tối đa 1200 khung (48 giây). Dài hơn thì trước hết thử bản đọc thường, vốn hay ngắn hơn, rồi mới dùng Wan2.2 (tối đa 75 giây), và thẻ duyệt nói rõ miệng sẽ không khớp lời.
- **Thiếu gì thì quay như cũ.** Khi khởi động, thiếu trọng số, chương trình hoặc môi trường thì app dùng Wan2.2; log ghi `talking_film_readiness ready=… reason=…`.
- **ComfyUI là chương trình riêng** (GPL-3.0). Mã của Aevra không nhập mã của nó, chỉ khởi chạy và hỏi qua HTTP bên trong hộp cách ly.

## 3. Cách ly và ghim

- Trọng số ghim trong `configs/video-model-longcat-avatar-1.6.json` (kích thước kiểm mỗi lần chạy, SHA-256 ghi kèm). ComfyUI ghim theo commit và một mã băm chung của toàn bộ tệp Python: thêm hay sửa một tệp là không chạy.
- Gói Python khóa trong `scripts/talk_video_worker.py.lock`; môi trường cài dở bị coi là chưa sẵn sàng.
- Hộp cách ly không có mạng, không thấy thư mục cá nhân, chỉ ghi được thư mục của lần quay. Giới hạn RAM 20 GiB đặt ở ngoài hộp, và chương trình dựa vào đúng giới hạn ấy để quyết định giữ bao nhiêu trọng số trong RAM.
- Máy chủ kiểm lại yêu cầu trước khi quay: kích thước, số khung, số bước, độ mạnh đều phải khớp cấu hình ghim.

## 4. Kết quả thử khi phát triển (2026-12-29)

Cùng một ảnh, một câu 3,7 giây, một hạt giống ngẫu nhiên; so các khung ở đoạn môi tròn:

| Độ mạnh của tiếng | Há miệng | Môi ở âm "u" |
|---|---|---|
| 1 (lời nhắc cũ hoặc mới) | to | chu tròn rõ, giữ hơn nửa giây |
| 0,75 và 0,5 (tám bước) | nhỏ dần | vẫn chu tròn |
| 0,5 (bốn bước, lời nhắc hơi cười) | nhỏ | còn chu nhẹ |
| **0,35** | nhỏ | chỉ hơi tròn; vẫn theo tiếng |
| 0,2 | gần như không đổi | không tròn; mất khớp |

Lời nhắc hầu như không đổi được khẩu hình: mức 1 với lời nhắc nhỏ nhẹ vẫn chu môi, và ở 0,35 bản "hơi cười" giống bản thường.

| Phép đo | Kết quả |
|---|---|
| 93 khung, 832×480, tám bước | 266 đến 294 giây |
| 93 khung, bốn bước | 146 giây |
| Mã của Aevra chạy trọn: hai cảnh, 146 khung, có một cảnh hai đoạn | 285 giây, tính cả khởi động |
| VRAM cao nhất, tính cả các chương trình khác | 15.831 MiB trên 16.376 |
| RAM của chương trình | 11,2 GiB; máy còn trống thấp nhất 12,1 GiB |
| Chỗ nối hai đoạn | thay đổi giữa hai khung là 1,66, mức thường 1,44 |
| Cảnh năm người im lặng | miệng khép, đủ năm người, không thừa tay |

Thời gian được duyệt là 420 giây cộng 1,7 giây mỗi khung, tối đa 2460 giây.

Clip thật đầu tiên trong app (2026-12-29, mức 0,35): năm người, năm câu, 17 giây; từ lúc duyệt tới lúc xong 12 phút rưỡi; đủ người, không thừa tay.

**Giới hạn:** các mức độ mạnh mới so trên một nhân vật và một câu. Mức 0,45 nằm giữa hai mức đã xem nhưng chưa quay clip nào ở đúng mức ấy; chủ dự án không yêu cầu quay lại.

## 5. Gỡ bỏ

Không còn công tắc riêng (ADR-248); quay lui bằng cách hoàn lại commit rồi khởi động lại stack, khi đó clip hội thoại quay bằng Wan2.2 như trước. Không có dữ liệu nào phải chuyển đổi.
