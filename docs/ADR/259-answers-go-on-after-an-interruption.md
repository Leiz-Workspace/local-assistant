# ADR-259: Câu trả lời tự làm tiếp sau khi bị ngắt

- Trạng thái: đang chạy trong app chính từ 19:53 ngày 2027-01-01 (PR #415, bản `3220c284`). Trước đó đã thử trong app riêng với CORE thật, trình duyệt thật và app bị tắt ngang (mục 5.1). Thử trên app chính: tải lại trang khi đang tạo Word, trang nối lại và tệp ra đủ
- Ngày: 2027-01-01
- Liên quan: ADR-201, ADR-213, ADR-250, ADR-255, ADR-258; sổ tay `docs/AEVRA_STACKS_RUNBOOK.md` mục 8.6

## 1. Vì sao

Trước quyết định này, một câu trả lời chỉ sống trong đúng đường truyền của trang đang mở. Tải lại trang, mất mạng hoặc khởi động lại app là mất cả câu, kể cả khi Aevra đã tìm web xong và đang viết tệp. Người dùng phải hỏi lại từ đầu.

## 2. Cách làm

**Không lưu trạng thái của vòng lặp. Lưu những gì lượt đó nhận từ bên ngoài, rồi chạy lại đúng đoạn mã ấy từ dòng đầu.** Mỗi "cửa" ra bên ngoài trả lại ngay kết quả đã lưu; lời gọi đầu tiên chưa có kết quả mới là việc thật. Nhờ vậy danh sách nguồn, các giới hạn và dấu "lượt này đã đọc nội dung bên ngoài" tự có lại, vì đoạn mã quanh cửa vẫn chạy.

| Phần | Việc |
|---|---|
| `src/infrastructure/turn_store.py` | tệp riêng cho từng lượt, từng tài khoản |
| `src/application/services/turn_record.py` | trả lại kết quả cũ; mỗi tệp và mỗi ghi nhớ chỉ tạo một lần |
| `apps/harness/turn_runs.py` | chạy lượt không phụ thuộc trang, cho trang xem lại từ đầu, chạy tiếp |
| `apps/harness/turn_routes.py` | các route `/api/v1/harness/turns…` |
| `apps/harness/static/aevra/turns.js` | trang tự nối lại |

## 3. Quyết định

1. **Lưu ở đâu:** `<thư mục trạng thái>-turns/<tài khoản>/`, quyền 0700/0600, mỗi lượt một tệp `.jsonl` chỉ ghi thêm. Viết xong thì chỉ còn `.done` chứa các khung của câu trả lời. Không dùng cơ sở dữ liệu, không có công tắc.
2. **Lưu bao lâu:** lượt chưa xong 24 giờ, lượt đã xong 6 giờ. Trang báo đã nhận thì 5 phút sau xóa. Bấm dừng hoặc xóa hội thoại thì xóa ngay, kể cả khi lệnh xóa đến từ máy khác; ổ đĩa không cho xóa thì app thử lại sau mỗi phút. Giới hạn 16 MiB một lượt, 64 MiB và 16 lượt một tài khoản, 512 MiB tất cả, chừa 2 GiB ổ đĩa.
3. **Khóa của một lời gọi CORE** là mã băm của nội dung gửi đi cộng số thứ tự. Nếu nội dung đã khác (tệp bị xóa, app được cập nhật) thì hỏi CORE lại. Không bao giờ dùng bước cũ cho nội dung mới.
4. **Việc tạo tệp hoặc ghi nhớ** ghi dòng `begin` trước và `done` sau, đều xuống đĩa rồi mới cho trang thấy. Có `begin` mà không có `done` thì tệp dở bị xóa lúc app khởi động, rồi làm lại; tệp đã được mở hoặc sửa thì giữ. Ghi nhớ hoặc đề xuất đã lưu trước khi bị ngắt được nhận lại đúng như lần đầu, có đủ nút hoàn tác.
5. **Nếu lần chạy tiếp đi đường khác** mà vẫn còn tệp cũ chưa dùng tới, app không tạo thêm gì. Lượt kết thúc bằng `turn_changed` và vẫn đưa các tệp đã tạo.
6. **Lượt chạy tiếp thấy đúng những gì nó thấy lúc đầu:**
   - ngày giờ, kể cả khi chạy tiếp sau nửa đêm;
   - các trang quét và hình đã đọc ở lần nhìn đầu. Trang mà phần đọc nền đọc thêm giữa hai lần chạy không vào lượt đó, cả với tệp dài đọc theo từng phần;
   - các danh sách đã ghi cho tệp dài. Lượt không thấy danh sách do chính nó vừa ghi;
   - phần của tệp dài mà lúc đầu không kịp đọc thì lượt đó không đọc thêm. Người dùng hỏi lại thì Aevra đọc tiếp.

   Riêng bộ nhớ được kiểm tra lại: mục đã xóa hoặc đã sửa thì không được đưa vào lời nhắc nữa. Chữ cũ của nó còn nằm trong bản ghi tới khi lượt xong, tối đa 24 giờ.
7. **CORE mất** (đứt kết nối, hoặc 503 vì đang nạp model): lượt trả chỗ, đợi CORE trở lại, đợi clip hoặc phép đo xong, rồi chạy tiếp. Hết thời gian chờ không tính là mất CORE.
8. **Chạy tiếp lần lượt từng lượt một**, lượt có người đang xem trước. Bị ngắt bất thường hai lần thì thôi, kết thúc bằng `turn_gave_up`; dừng app bình thường không tính.
9. **Không ai xem:** trang hỏi danh sách trong 90 giây gần nhất thì vẫn tính là đang xem, vì trình duyệt cho tab ẩn chạy khoảng một phút một lần. Không ai xem thì sau 2 phút mà có người khác cần chỗ thì lượt nhường chỗ; tối đa 30 phút. Mở lại thì lượt chạy tiếp, kể cả khi trang mở đúng lúc lượt đang nhường chỗ. Mỗi tài khoản giữ tối đa 4 lượt chưa xong.
10. **Thẻ phê duyệt:** lượt dừng ở thẻ thì bản ghi bị xóa khỏi đĩa, nội dung thẻ chỉ còn trong RAM tới khi thẻ hết hạn. Mọi sửa, gửi, xóa trên Google vẫn phải chờ người dùng bấm.
11. **Ai dùng được:** chỉ phiên đăng nhập của trang web. Khóa API, CLI và `/chat` thường chạy như trước. Khóa hoặc tài khoản bị thu hồi thì lượt của nó bị dừng và xóa; tệp khóa không đọc được thì không chạy tiếp và cũng không xóa.
12. **Lượt lỗi trước khi làm được gì** (chưa có chữ, bước hay tệp): lý do được giữ 5 phút trong RAM cho trang chưa kịp nhận. Gửi lại cùng mã lượt thì chạy mới từ đầu.
13. **Nhiều công cụ chạy song song trong một bước:** kết quả được đưa cho model theo thứ tự gọi, không theo thứ tự xong. Danh sách công cụ của bước sau theo lời gọi cuối cùng.
14. **Trang:**
   - Báo "Mất kết nối, đang nối lại…", nối lại sau 1, 2, 4, 8 rồi mỗi 15 giây. Chỉ hội thoại đang mở giữ đường truyền. Hai tab không ghi đè câu trả lời của nhau.
   - Câu đã nhường chỗ ở hội thoại không mở: trang tự gọi nó chạy tiếp.
   - Câu gặp CORE đang tạm dừng trước khi làm được gì: trang tự hỏi lại khi CORE chạy.
   - Bấm dừng khi chữ không về trang này: trang đọc bản trên máy chủ một lần, tối đa 1,5 giây, lưu lại rồi mới dừng. Nếu chỉ kịp đọc phần đầu của chữ đã có thì giữ bản dài hơn. Nút dừng không phải đợi máy chủ đang treo.
   - Câu mà máy chủ không biết thì chỉ hiện là bị ngắt; thiết bị vẫn giữ nó là chưa xong, vì bộ khác có thể còn giữ. Câu của tài khoản khác được bỏ qua, và các câu còn lại của hội thoại vẫn được xem tới.

## 4. Những chỗ khác với bản thiết kế

- Số thứ tự của một lời gọi bên trong một công cụ được đếm riêng trong công cụ đó.
- Số token của lời nhắc do CORE đếm cũng được lưu, vì nó quyết định phần nào được gửi đi.
- Một việc tạo tệp bị lỗi không tính vào quyết định 5: nó chưa tạo gì.
- Trong lúc lượt còn chạy, bản ghi có tham số của công cụ cần phê duyệt; nó bị xóa khi lượt dừng ở thẻ.
- Danh sách model, khuôn lời nhắc và việc tách token được hỏi CORE lại mỗi lần, không lưu.
- Câu trả lời viết dần (mức Kỹ và Sâu, hoặc không dùng công cụ) không được lưu từng chữ: bị ngắt giữa chừng thì phần đó được viết lại, nên có thể khác chữ.
- Xóa "kho hội thoại trên máy chủ" không dừng câu trả lời nào, vì hội thoại vẫn còn trên các máy.
- "Xóa toàn bộ lịch sử" gửi danh sách hội thoại của thiết bị, không xóa lượt của thiết bị khác. Không tới được máy chủ thì danh sách đợi trong trình duyệt (`aevra-turns-forget`) và được gửi lại.
- Các giới hạn còn lại:
  - Tệp chưa được xem xét lần nào lúc đầu, bản nháp của trang quét, và bản ghi âm đang chép lời có thể đổi giữa hai lần chạy. Khi đó CORE được hỏi lại.
  - Lời gọi CORE bị hết giờ không có gì để lưu, nên lần chạy tiếp hỏi lại; câu trả lời có thể khác.
  - Nếu CORE trả lời khác sau khi đã có tệp, lượt có thể kết thúc bằng `turn_changed` (quyết định 5).
  - Ổ đĩa không cho xóa một lượt đã dừng, rồi app khởi động lại trước lần thử sau: lượt đó có thể chạy lại.
  - Đóng trang trong tối đa 1,5 giây sau khi bấm dừng: lệnh dừng chưa được lưu, câu trả lời đi tiếp.

## 5. Đã thử

`tests/test_turn_resume_matrix.py` chạy app thật với CORE giả và dịch vụ giả. Mười bảy kiểu lượt: trả lời thường, tìm web, Word, Excel, hai tệp một lượt, lệnh `/docx`, văn bản trong chat thành Word, chạy chương trình, sửa tệp, ghi nhớ, đọc Gmail, xem trang quét, Word từ trang quét, Word từ hình trong tệp, Word từ tệp chữ dài, Word từ tệp Word dài có hình, mức Sâu. Sau **mỗi** dòng ghi, mỗi tệp và mỗi lần ghi nhớ, test chép nguyên thư mục như một app vừa bị tắt ngang, mở app mới trên bản chép và so:

- cùng câu trả lời, đúng một tệp, đúng một ghi nhớ, không lời gọi nào đã lưu bị gọi lại;
- đọc mail rồi ghi nhớ thì vẫn chỉ là đề xuất;
- chạy tiếp vào ngày hôm sau, lời nhắc không mang ngày mới;
- trang quét hoặc hình được đọc nền giữa hai lần chạy, tệp dài còn phần không kịp đọc: không lời nhắc nào đổi;
- lời nhắc đổi, CORE chọn tệp khác, công cụ bị tắt, bị ngắt hai lần: không có tệp thứ hai, tệp đã xong vẫn được đưa.

Ba lỗi tìm ra khi ghép các phần, đã sửa: ghi nhớ bị ngắt ngay trước dòng `done` mất nút hoàn tác và mất thẻ đề xuất; CORE đang nạp model mà trả 503 cho lời gọi đếm token bị tính là lỗi của lượt; xóa hội thoại từ máy khác không dừng câu đang viết.

Phần trang được thử bằng mã thật của trang với máy chủ giả (`tests/test_aevra_turns.mjs`).

### 5.1 Thử thật, ngày 2027-01-01

App riêng với CORE thật (Qwen3.5-9B). App bị tắt ngang bằng SIGKILL, trừ khi ghi khác.

| Ngắt lúc nào | Kết quả |
|---|---|
| đang trả lời thường; sau khi tìm web xong; đang tạo Word; vừa tạo xong Word; đang tạo Excel; mức Sâu sau khi tính; dừng app bình thường | 7/7 xong, không lỗi; mỗi yêu cầu đúng một tệp |
| mức Sâu, đã hiện 1.910 ký tự | câu trả lời đủ sau khi bật lại |
| tắt hai lần và ba lần liền khi đang tạo Word | 2/2 xong, mỗi yêu cầu đúng một tệp |
| cắt đường tới CORE 12 giây: đang tạo Word, vừa tạo xong Excel, sau khi tìm web | 3/3 tự chờ rồi làm tiếp |
| trang mất hẳn khi đang tạo Word | app vẫn viết xong tệp |

Trên trình duyệt: tải lại trang khi đang tạo Word thì trang nối lại ngay; tắt app khi trang đang mở thì trang ghi "Mất kết nối, đang nối lại…" rồi tự hiện tệp, không phải bấm gì; sang hội thoại khác rồi quay lại thì câu trả lời đã đủ; bấm dừng ở thanh bên thì lượt dừng và bản lưu bị xóa.

**Chưa thử:** mất điện; clip chen giữa một lượt thật; trang qua Tailscale trên mạng chậm; khởi động lại chính llama-server (chỉ cắt đường tới nó).

## 6. Cái giá và cách quay lui

- Câu hỏi, kết quả công cụ và các phản hồi của model nằm trên đĩa tới khi lượt xong, tối đa 24 giờ.
- Mỗi lần tạo tệp đợi thêm hai lần ghi xuống đĩa. Chưa đo trên ổ gốc đang bận.
- App dừng lâu hơn: tối đa khoảng 20 giây cho các đường truyền và 15 giây để cất các lượt; systemd cho 60 giây.
- Quay lui: dừng app, trả lại mã cũ. Mã cũ không đọc thư mục `-turns`; có thể xóa nó khi app đã dừng. Các lượt chưa xong khi đó bị mất, hội thoại và tệp thì không.
