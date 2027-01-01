# ADR-258: Nhiều người dùng cùng lúc trên một máy

- Trạng thái: đang chạy trong app chính từ 13:57 ngày 2027-01-01 (PR #409, #410; bản `46fa3773`), CORE có 4 chỗ; đã đo với model thật cùng ngày trên app riêng (mục 4 và 5)
- Ngày: 2026-12-31
- Liên quan: ADR-201, ADR-228, ADR-250, ADR-254; sổ tay `docs/AEVRA_STACKS_RUNBOOK.md` mục 8.5

## 1. Vì sao

Trước quyết định này, CORE chỉ viết một câu trả lời mỗi lúc. Người thứ hai phải đợi người thứ nhất nhận xong, kể cả khi chỉ hỏi một câu ngắn. Chủ dự án muốn nhiều người dùng được cùng lúc và hỏi máy này thật sự phục vụ được bao nhiêu người.

## 2. llama.cpp làm gì

Đọc trong mã nguồn đúng bản đang chạy (`5c8854fd8`):

1. `--parallel 4 --kv-unified`: bốn chỗ dùng chung 32.768 token. Một cuộc trò chuyện vẫn dùng được cả 32.768 token khi không có ai khác. Không có `--kv-unified` thì mỗi chỗ chỉ còn 8.192.
2. Khi bộ nhớ chung đầy giữa chừng, server báo `Context size has been exceeded.` cho **tất cả** câu đang viết, không riêng câu gây ra. Server không kiểm tra trước lúc nhận.
3. Chỗ đang rảnh không giữ bộ nhớ chung: nội dung của nó được chuyển sang RAM khi có việc mới.
4. Khi bốn chỗ đều bận, việc mới đợi trong server theo thứ tự đến.
5. Mất kết nối được phát hiện mỗi giây một lần, và server không dừng được giữa lúc đọc một ảnh (đo 2,24 giây).
6. `/v1/chat/completions/input_tokens` đếm đúng số token của một lời gọi, kể cả công cụ và ảnh, bằng cùng đoạn mã với lời gọi thật, và không cần chỗ trống. Đã thử trên CORE lúc còn một chỗ với 7 lời gọi: câu ngắn, nhiều chữ số, có công cụ, có suy nghĩ, có khuôn JSON, ảnh 800×600 và trang 1654×2339. Số đếm bằng đúng số token dùng thật ở cả 7; trang lớn là 3.814 token.

## 3. Quyết định

1. **Bốn chỗ dùng chung 32.768 token**, ở cả hai stack. Kích thước ngữ cảnh giữ nguyên.
2. **App đặt chỗ trước khi gửi** (`apps/harness/core_pool.py`): token đầu vào do CORE đếm, cộng số token tối đa được viết ra, cộng 32. Tổng các phần đã đặt không vượt 32.768, và mỗi lúc không quá bốn lời gọi. Không đếm được thì lời gọi đó đặt hết bộ nhớ và chạy một mình.
3. **Một nơi duy nhất cho mọi lời gọi CORE**: trả lời, câu hỏi đóng, đọc ảnh, tóm tắt, ghi nhớ. Một lời gọi đi vòng là đủ làm hỏng câu của người khác.
4. **Thứ tự**: việc của người dùng trước, việc chạy nền sau, rồi theo thứ tự đến. Lời gọi lớn chừa lại 3.072 token cho câu ngắn khi đang có việc khác chạy. Câu ngắn được vượt lời gọi lớn đang đợi trong 10 giây đầu; sau đó thì không, để lời gọi lớn chắc chắn tới lượt.
5. **Đợi tối đa 240 giây**, rồi báo máy đang bận. Thời gian đợi bộ nhớ chung hoặc đợi card không tính vào giới hạn thời gian của việc đang đợi (`working` và `moving` trong `core_pool.py`): giới hạn 15 giây của một câu hỏi đóng là 15 giây làm việc. Mỗi giới hạn được lùi tối đa 600 giây, nên không ai đợi mãi. Việc đọc ảnh có đồng hồ riêng ở phần mã không sửa, nên app chờ có chỗ trước, và chỗ đó được giữ 5 giây cho đúng lời gọi ấy.
6. **Trả chỗ** khi CORE viết xong. Nếu người dùng bấm dừng thì 4 giây sau mới trả, vì CORE cần tới 3,24 giây để dừng.
7. **Nếu bộ nhớ vẫn đầy** trước khi có chữ đầu tiên, app gửi lại một lần với cả bộ nhớ. Nhật ký ghi `core_room_broken`; đó là lỗi cần xem.
8. **Chia đều**: chỗ trống tiếp theo dành cho người đang chờ mà giữ ít chỗ nhất; một người giữ tối đa 3 trong 4 chỗ. Việc chạy nền nhường chỗ khi có người chờ, và không vào khi lời gọi của một người còn đợi bộ nhớ. Việc nền đợi quá lâu thì được làm lại sau, không tính là lỗi. Tệp gửi lên mà không có chỗ để đọc thì app báo đang bận và trang tự gửi lại. Việc cần cả card một mình (quay video) lấy cả bốn chỗ. Tạo ảnh và nhạc chỉ giữ một chỗ của lượt đó và chạy cạnh các câu trả lời khác; chúng lần lượt dùng card, đợi nhau tối đa 150 giây.
9. **Công cụ MCP bên ngoài** phục vụ một lượt mỗi lúc. Lượt thứ hai đợi tối đa 20 giây rồi trả lời mà không có các công cụ đó.
10. **Giới hạn thời gian**: một lượt dùng công cụ 480 giây (trước là 300), việc cần cả card một mình (quay video) đợi bốn chỗ trống tối đa 240 giây. Số này thấp hơn 300 giây mà một tin nhắn được đợi, vì tin đến sau phải đứng sau việc đó. Việc nghe và xem tệp đợi 300 giây. Khi CORE tạm dừng để quay clip, tin đang đợi được báo ngay và trang tự gửi lại sau clip. Luồng trả lời đang đợi vẫn gửi khung trống để đường truyền không bị cắt.
11. `/status` không còn nêu tên công cụ đang chạy, vì đó có thể là việc của người khác.
12. **Phần chỉ làm được một việc mỗi lúc thì xếp hàng, không từ chối ngay**: tìm web, công cụ đọc kho mã, chạy chương trình (đợi tối đa 35 giây). `/edit-docx` không giữ chỗ bóc tệp trong lúc CORE soạn.
13. **Hai câu hỏi đóng của một tin** (hội thoại cũ, tra cứu) được hỏi cùng lúc.

Chỗ đã đặt chỉ được biết trong một tiến trình app. Vì vậy app chạy thử và các phép đo chỉ dùng CORE khi không ai dùng app thật.

## 4. Cái giá

Đo ngày 2027-01-01, bốn chỗ:

- Bộ nhớ card: dùng 9.737 MiB, còn trống 6.205 MiB lúc rảnh và ít nhất 5.646 MiB trong lúc đo tải. Nghe giọng nói cần 5.632 MiB, nên vẫn đủ nhưng sát.
- RAM: máy còn trống ít nhất 19,2 GiB trong suốt phép đo; app dùng tối đa 170 MiB.
- Tốc độ viết: một câu 78 token mỗi giây; bốn câu cùng lúc thì mỗi câu 60, cộng lại 226.
- Lời gọi ở mức suy nghĩ sâu đặt 16.384 token cho phần viết ra, nên hai lời gọi như vậy không chạy cùng lúc.

## 5. Bao nhiêu người

`benchmarks/load_many_people.py`, người giả, nghỉ 20–40 giây giữa hai tin (dày hơn người thật). Tỉ lệ giả định: 60% câu ngắn, 25% hỏi về một tệp chữ, 10% cần suy nghĩ, 5% gửi bản quét 4 trang dày chữ. Không tin nào lỗi ở mọi mức. Thời gian tới chữ đầu tiên, giây, giữa / 95%:

| Người chat cùng lúc | Tin mỗi phút | Câu ngắn | Hỏi về tệp chữ | Ghi chú |
|---|---|---|---|---|
| 2 | 2,7 | 4,7 / 10,3 | 3,1 / 3,1 | |
| 4 | 5,6 | 2,6 / 8,5 | 3,3 / 5,7 | |
| 8 | 9,2 | 4,9 / 14,3 | 3,3 / 8,7 | |
| 12 | 8,7 | 10,8 / 112 | 10,4 / 115 | 39 trong 57 tin phải xếp hàng |
| 16 | 8,9 | mọi loại: 28,7 / 58 | | 43 trong 49 tin phải xếp hàng |

Mức 2 đến 12 đo 5 phút mỗi mức, mức 16 đo 3 phút.

- **Khoảng 8 người chat liên tục cùng lúc là mức còn thoải mái.** Từ 12 người, máy vẫn trả lời hết nhưng một số người đợi gần hai phút.
- Máy trả lời tối đa khoảng 9 tin mỗi phút với tỉ lệ trên. Nếu mỗi người thật gửi trung bình một tin trong ba phút thì tương ứng khoảng 27 người dùng trong cùng khoảng thời gian. Đây là phép tính, không phải kết quả đo.
- 1.000 người cùng chat thì một card này không phục vụ được.
- Tin cần suy nghĩ (giữa 19–38 giây) và tin hỏi về bản quét chưa đọc (khoảng 90–100 giây) chậm kể cả khi ít người. Vì có hai loại này nên theo mức đặt ra lúc thiết kế, "95% của **mọi** tin có chữ đầu tiên trong 15 giây", chỉ mức 1 người đạt.
- Mỗi mức chỉ có 14 đến 69 tin, nên con số 95% dao động. Lần đo lại mức 8 người cho câu ngắn 7,0 / 20,1 giây.
- Đã thử cho câu thường vượt câu suy nghĩ sâu đang đợi bộ nhớ: không nhanh hơn, nên bỏ.

Bài thử không gồm tìm web (app thử phải tắt mạng để không gửi câu hỏi giả tới máy tìm kiếm), giọng nói, tạo ảnh và tạo tệp. Bài thử dừng ngay khi có người dùng app thật.

## 6. Quay lại

Đặt `PLACES = 1`, `--parallel "1"`, bỏ `--kv-unified`, rồi `down core` và `up core`. App không đặt chỗ nữa, mỗi lúc một câu như trước. Không có dữ liệu nào phải chuyển.

## 7. Chưa làm

- Thời hạn chung của vòng lặp công cụ (`agent_loop.py`) và của việc tóm tắt hội thoại vẫn tính cả thời gian đợi bộ nhớ chung.
- Tăng bộ nhớ chung (nén bộ nhớ ngữ cảnh, 64K) và giảm số token mỗi ảnh: chỉ làm sau khi đo chất lượng và chủ dự án đồng ý.
