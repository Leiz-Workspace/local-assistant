# ADR-255: Aevra không quên hội thoại

**Ngày:** 2026-12-31

**Trạng thái:** Đang chạy trong app chính từ 13:57 ngày 2027-01-01 (PR #409, #410; bản `46fa3773`). Đã đo và thử trong app riêng trước đó. Việc lưu hội thoại trên máy chủ do từng trình duyệt tự bật, mặc định tắt; chủ dự án đã bật trên trình duyệt của mình ngày 2027-01-01, và máy chủ nhận đủ hội thoại.

**Liên quan:** bổ sung [ADR-208](208-proposed-aevra-context-management.md) (tóm tắt hội thoại dài), sửa [ADR-207](207-proposed-aevra-memory-v2-and-instructions.md) §3.3 (lượt có tệp hoặc trang web) và [ADR-220](220-proposed-tailnet-web-access.md) (điện thoại của chủ dự án).

## 1. Vấn đề

- Trong một hội thoại dài, các lượt cũ thành bản tóm tắt; lời nguyên văn không còn tới model.
- Hội thoại chỉ nằm trong trình duyệt. Máy khác không mở được, và hội thoại mới không biết gì về hội thoại cũ.
- Bộ nhớ tự động gần như không lưu gì: 287 lượt chạy trên tài khoản chủ dự án trong tháng 12, 0 điều được ghi.
- Từ khi bật khóa API, điện thoại của chủ dự án phải đăng nhập bằng khóa, tức là một tài khoản khác.

## 2. Quyết định

### 2.1 Trong một hội thoại

Trang web chọn tối đa 4 lượt cũ khớp với câu hỏi (8 KB) và gửi kèm nguyên văn trong `earlier_turns`. Lượt ngay sau lượt khớp nhất luôn đi kèm, vì lời đính chính thường nằm ở đó. Chúng tới model như dữ liệu cạnh câu hỏi, không phải chỉ dẫn, và bị bỏ khi hết chỗ. Phần này không có công tắc và chạy cả khi không lưu trên máy chủ.

### 2.2 Hội thoại trên máy chủ

- `ChatStore` (`src/infrastructure/chat_store.py`) giữ một tệp SQLite cho mỗi tài khoản: `<thư mục trạng thái>-chats/<mã tài khoản>/chats.db`, thư mục 0700, tệp 0600. Không dùng PostgreSQL vì phải quay lui bảng cùng với mã, log câu lệnh chậm có thể chứa nội dung, và khó xóa thật.
- Mỗi trình duyệt có một công tắc, mặc định **tắt**. Không có biến môi trường. Chưa có tệp thì máy chủ không giữ gì, và chỉ `start: true` mới tạo tệp.
- Trang trao đổi với bốn route dưới `/api/v1/harness/chats`: `list`, `merge`, `messages`, `delete`. Khóa `aevra-` gửi trực tiếp không vào được. `list` cho biết tài khoản nào đang đăng nhập; ba route kia phải gửi lại mã đó (`owner`), và máy chủ từ chối (`chat_account_changed`) khi phiên đã là của người khác.
- Chỉ stack core mở kho. Stack khác có thư mục trạng thái riêng nên trả `on: null`: trang giữ nguyên công tắc và các lần xóa chưa gửi, rồi tiếp tục khi core chạy lại.
- Tin nhắn của hai bên được gộp. Cùng một tin nhắn thì bản lưu sau thắng; bằng nhau thì giữ bản của máy chủ. Hội thoại luôn mở ở cuối nhánh đang xem, kể cả khi máy ghim hoặc đổi tên nó chưa có các lượt mới nhất. Tin nhắn đã xóa không bao giờ quay lại. Hai máy ghi cùng lúc không mất gì.
- `merge` trả tin nhắn thành nhiều phần (1,5 MB mỗi phần). Trang gửi lại `have` có cả những tin nhắn vừa nhận, cho tới khi `more` là false.
- Xóa một hội thoại là xóa ở **mọi nơi**: chỉ còn mã và thời điểm xóa. Nếu có người viết tiếp hội thoại đó khi mất mạng thì nó quay lại (`back: true`). Ngược lại cũng vậy: lệnh xóa mang theo số bản mà trình duyệt có lần cuối, và máy chủ giữ hội thoại nếu sau bản đó đã có tin nhắn mới từ máy khác. Đổi tên hoặc ghim thì không giữ lại.
- "Xóa toàn bộ lịch sử" là xóa những hội thoại **trình duyệt này đang có**, không phải mọi thứ trên máy chủ. Hội thoại tạo sau đó ở máy khác vẫn còn.
- Xóa bản trên máy chủ (`{"store": true}`) chỉ xóa tệp. Không máy nào coi đó là lệnh xóa hội thoại, vì tệp mới có tên ngẫu nhiên khác.
- Chữ đã xóa hoặc đã sửa biến mất khỏi tệp, khỏi chỉ mục tìm kiếm và khỏi bản ghi ngắn (`secure_delete`, viết lại chỉ mục sau khi xóa).

#### Hai người dùng chung một trình duyệt

IndexedDB của trình duyệt là chung, nên người đăng nhập sau vẫn thấy hội thoại của người trước. Việc lưu lên máy chủ thì gắn với đúng một tài khoản, và không được lẫn:

- Trước mỗi lần ghi hoặc xóa, trang biết ai đang đăng nhập: nó hỏi `list` một lần khi mở trang và sau mỗi lần đăng nhập, chờ tối đa 3 giây.
- Hội thoại và tin nhắn do người khác tạo có dấu `by` và ở lại trong trình duyệt, kể cả khi họ viết tiếp trong hội thoại của người trước. Dòng dưới công tắc nói có bao nhiêu hội thoại như vậy. Việc họ sửa, đổi tên hoặc xóa hội thoại của người trước cũng chỉ có tác dụng trong trình duyệt này.
- Lúc chưa biết là ai (máy chủ chưa trả lời) thì dòng mới chờ tới khi biết, và lệnh xóa cũng vậy. Đăng nhập lại trước khi biết thì chúng không được gửi. Lệnh xóa bấm sau khi đăng xuất không được gửi.
- Chuyển việc lưu sang tài khoản khác chỉ được khi trình duyệt không còn hội thoại nào. Trang chỉ cách: xuất ra tệp, xóa toàn bộ lịch sử, bật lưu, nhập lại tệp.

### 2.3 Bản ghi ngắn của mỗi hội thoại

`ChatRecords` (`apps/harness/chat_records.py`) viết cho mỗi hội thoại một chủ đề, tối đa 6 ý và 8 từ khác để tìm. Việc này chạy khi hội thoại đã yên 15 phút, có ít nhất 2 câu hỏi, và CORE rảnh. Tin nhắn của người dùng dừng nó ngay. Kho hội thoại chính là hàng đợi nên khởi động lại không mất gì.

- Ý có con số không có trong hội thoại thì host bỏ. Ngày, tên tệp và số câu hỏi do host ghi.
- Đổi tên hoặc ghim hội thoại không gọi model. Tin nhắn bị xóa hoặc sửa thì bản ghi cũ bị bỏ và viết lại từ đầu.
- Lỗi hai lần trên cùng một bản thì để yên cho tới khi hội thoại thay đổi. CORE không trả lời được vì đang tắt thì không tính là lỗi.

### 2.4 Tìm hội thoại cũ và bộ nhớ

- Khi công tắc bật, một câu hỏi đóng cho CORE quyết định tin nhắn có cần hội thoại khác không. Nếu có, host tìm bằng từ (không phân biệt dấu) và đưa tối đa 3 hội thoại vào phần dữ liệu. Mỗi đoạn tìm được đi kèm câu hỏi ngay sau nó, vì câu sửa lại ("À nhầm, 18 triệu mới đúng") thường không có từ nào chung với câu hỏi mới. Câu trả lời khớp nhất được đưa tới 3.000 ký tự để bảng không mất hàng cuối; ở mỗi hội thoại khác là 1.500 ký tự. Hội thoại mà câu trả lời chỉ nhắc lại một hội thoại khác đứng sau hội thoại gốc. Dưới câu trả lời có dòng "Đã xem lại: …".
- Bước ghi nhớ hỏi trước: phần nào của tin nhắn nói về người dùng, rồi chỉ ghi từ những phần đó (tin nhắn không dấu được ghi nguyên văn; khi nó bổ sung một điều đã lưu thì đứng sau điều đó, không thay thế), và ghi thẳng cả ở lượt có tệp hoặc trang web, vì nó chỉ đọc chữ người dùng gõ. Lệnh ghi nhớ do chính model gọi trong lượt đó vẫn là thẻ chờ duyệt.
- Lời nhờ về cách trả lời ("trả lời bằng tiếng Anh nhé", "ngắn thôi") chỉ được nhớ khi chính nó nói là áp dụng lâu dài ("từ giờ", "luôn", "always") hoặc là một sở thích. Khi câu hỏi đầu coi một phần là "từ nay về sau", host hỏi CORE thêm một câu ngắn về riêng phần đó: lời nhờ là gì, chữ nào khiến nó kéo dài, và kết luận. Câu hỏi này lỗi hoặc quá 6 giây thì phần đó không được nhớ. Khi người dùng bảo Aevra nhớ thì không hỏi. Mọi tin nhắn khác không có thêm câu hỏi nào. Đã thử thêm một loại "cách trả lời của riêng câu này" ngay trong câu hỏi đầu: lời trích của người khác lại bị lưu thành lời người dùng, nên bỏ.

### 2.5 Điện thoại của chủ dự án

Khi danh sách chỉ có **đúng một** tài khoản Tailscale, phiên mở từ tài khoản đó là phiên của chủ dự án, kể cả khi khóa API đang bật. Hai tài khoản trở lên, link công khai và khóa đã thu hồi vẫn bị chặn như trước. Không dùng khóa có quyền chủ dự án (ADR-229 §3): lộ khóa là lộ tệp, bộ nhớ và thẻ Google.

## 3. Giới hạn

| Giới hạn | Giá trị |
|---|---|
| Hội thoại đang có, mỗi tài khoản | 5.000 |
| Dung lượng, mỗi tài khoản | 2 GiB; đĩa luôn còn trống ít nhất 2 GiB |
| Một tin nhắn | 1,5 MB; lớn hơn thì ở lại trong trình duyệt |
| Một request | 2 MB |
| Mã các hội thoại đã xóa còn được nhớ | 20.000 |

- Tệp **không mã hóa**, giống bộ nhớ và các tệp đã giữ. Ai đọc được đĩa của máy chủ thì đọc được hội thoại.
- Ai cầm thiết bị đã mở khóa của tài khoản Tailscale đó thì mở được tệp, bộ nhớ và thẻ Google của chủ dự án.
- Tìm theo từ, không theo nghĩa. Bản ghi ngắn bù một phần. Câu sửa lại một giá trị ở nhiều lượt sau có thể không được đưa vào.
- Khi công tắc tắt, trang không hỏi ai đang đăng nhập. Hội thoại người khác viết lúc đó không có dấu, và sẽ được gửi nếu chủ của việc lưu bật lại và đồng ý với câu "Gửi N hội thoại đang có".
- Chuyển trình duyệt đã trống sang tài khoản khác thì các lần xóa chưa gửi của tài khoản trước bị bỏ: bản trên máy chủ của họ vẫn còn.
- Khi hỏi xóa tệp cùng hội thoại, trang chỉ biết hội thoại và dự án trong trình duyệt này. Dự án và tin nhắn chưa gửi ở máy khác không được tính; câu hỏi nói rõ điều đó.
- Chỉ stack core viết bản ghi ngắn. Dự án, cài đặt và bản tóm tắt không đi theo sang máy khác.
- Bốn chỗ của model được mọi người dùng chung (ADR-258): máy đông thì câu trả lời có thể phải đợi.

## 4. Quay lui

- Tắt công tắc: không còn request nào tới `/chats/*`. Nếu chọn giữ bản trên máy chủ thì còn hai việc: hỏi ai đang đăng nhập một lần sau khi mở trang hoặc đăng nhập, và gửi các lần xóa.
- Đặt lại mã cũ: mã cũ không đọc thư mục `-chats`. Trang mới còn mở cần tải lại.
- Tệp hỏng: tài khoản đó nhận `chat_store_unavailable`, tài khoản khác không bị ảnh hưởng, hội thoại vẫn còn trong trình duyệt. Dời tệp đi, trang tự tắt lưu; bật lại thì mỗi trình duyệt gửi lại tất cả.

## 5. Số đo

Đo với CORE thật, trừ dòng cuối:

| Việc đo | Mức đạt |
|---|---|
| Hội thoại 100 lượt có cài sẵn thông tin (`benchmarks/does_not_forget`) | ≥ 36/40, mỗi mốc ≥ 8/10, không trả lời giá trị cũ. Đo 2027-01-01: 36/40, các mốc 8, 10, 8, 10; 0 giá trị cũ; 5 lần rút gọn hội thoại |
| Hỏi lại từ hội thoại khác | ≥ 9/10; 5 câu về điều chưa từng nói: 0 câu bịa. Đo 2027-01-01: 10/10 và 0 câu bịa |
| Câu hỏi đóng "có cần hội thoại cũ không" | ≥ 18/20 câu nhận ra, ≤ 2/40 câu nhầm. Đo 2026-12-31: 19/20 và 0/40 |
| Bộ nhớ trên 40 tin nhắn (`benchmarks/memory_facts`) | ≥ 17/20 ghi được, ≤ 1/20 ghi sai. Đo 2026-12-31: 18/20 và 0/20 (bản cũ 2/20 và 1/20) |
| Tin nhắn đổi hoặc bổ sung điều đã lưu (`benchmarks/memory_facts changes`) | ≥ 10/12. Đo 2026-12-31: 12/12 |
| Lời nhờ về cách trả lời (`benchmarks/memory_facts wishes`) | ≥ 16/18 lời dặn lâu dài được nhớ, ≤ 2/30 lời nhờ cho một câu bị lưu. Đo 2027-01-02 với unrestricted: 18/18 và 1/30 (bản cũ 18/18 và 13/30) |
| Chất lượng và thời gian của bản ghi ngắn | chưa đo |

Đã thử gộp câu hỏi "có cần hội thoại cũ không" với câu hỏi "có cần tra cứu không" thành một (2026-12-31): kém hơn nên bỏ. Trên 40 tin nhắn mới, câu gộp tìm ra 7/10 và nhầm 3/30, hai câu riêng 8/10 và 1/30. App giữ hai câu và hỏi cùng lúc khi CORE có nhiều chỗ (ADR-258).

### Câu đố và câu xin quên, 2027-01-02

- **Dữ kiện của câu đố** ("Lan hơn Minh 4 tuổi") không còn được ghi nhớ: 4/14 câu trước khi sửa, 0/14 sau khi sửa.
- **"Quên con chó đi"** nay xóa đúng mục "Nuôi một con chó tên Lu" dù hai câu không có chữ chung. Khi mục được chọn không chung chữ nào với tin nhắn, hoặc model chỉ chép lại mục đó, CORE phải xác nhận bằng một câu đóng (`build_confirm_messages`); không xác nhận thì không xóa, và phần còn lại của tin nhắn vẫn được lưu. Khi chỉ một phần của mục hết đúng ("không còn ở Nam Định"), mục được viết ngắn lại chứ không bị xóa. "Mình không ăn được hải sản nữa" đổi mục thành "Không ăn được hải sản", không xóa. Một tin nhắn xóa được tối đa tám mục, trước là hai.
- Đo với UNRESTRICTED: 7/7 câu xin quên đúng (trước 2/7). Sáu câu dễ nhầm, mỗi câu ba lần, đều đúng: quên thứ chưa từng lưu, quên một thứ và giữ thứ khác, chuyển chỗ ở.
- `memory_facts changes`: 12/12. `memory_facts facts`: ghi được 20/20, ghi sai 1/20 ("Hỏi thật."), bằng câu hỏi cũ với cùng model.
