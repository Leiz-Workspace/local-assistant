# ADR-248: Ít công tắc hơn, tính năng xong thì luôn bật

**Ngày:** 2026-12-29

**Trạng thái:** Chủ dự án duyệt danh sách ngày 2026-12-29. Đang chạy trong app từ 00:49 ngày 2026-12-30 (PR #396, `cb97a15a`).

**Liên quan:** thay phần nói về cờ trong ADR-177, 201–204, 207, 209–213, 216–218, 221–224, 226–232, 235, 241, 244, 245. Cách dùng hằng ngày: [runbook](../AEVRA_STACKS_RUNBOOK.md) mục 2.1.

## 1. Vấn đề

App có khoảng 70 công tắc `ASSISTANT_…`. Không ai nhớ nổi cái nào đang bật, cái nào cần cái nào.

- Mỗi tính năng mới thêm một công tắc "tắt cho an toàn", nhưng khi đã chạy tốt thì công tắc vẫn ở lại.
- Quên một dòng là mất một tính năng mà không có lỗi nào hiện ra.
- Nhiều công tắc giữ mã của những thử nghiệm đã thua hoặc chưa từng bật. Mã đó vẫn phải đọc, sửa và test.
- Mỗi tổ hợp là một app khác nhau, còn test chỉ thử được vài tổ hợp.

## 2. Quy tắc

1. **Một bảng duy nhất:** `src/application/services/switches.py`. App và bộ kiểm tra `aevra-stack` cùng đọc bảng này, nên hai bên không thể hiểu khác nhau.
2. **Chỉ có công tắc khi** tính năng tốn tài nguyên (GPU, RAM, ổ đĩa), là lựa chọn về riêng tư hoặc an toàn, hoặc đang dùng thử. Mỗi công tắc ghi lý do ngay trong bảng.
3. **Công tắc dùng thử có ngày hết hạn.** Tới ngày đó phải quyết: thành phần cố định của app, hoặc xóa.
4. **Tính năng xong thì bỏ công tắc và bỏ luôn đường cũ,** trong cùng một thay đổi.
5. **Đường dẫn, địa chỉ, giới hạn không phải công tắc.** Có thứ cần thì tính năng bật; thiếu thì tính năng tắt và nói rõ thiếu gì.

## 3. Còn lại

| Công tắc (`ASSISTANT_…`) | Bật gì | Vì sao còn |
|---|---|---|
| `IMAGE_GENERATION_ENABLED` | vẽ ảnh, sửa ảnh | dùng GPU |
| `VIDEO_GENERATION_ENABLED` | clip, kể cả clip có lời, giọng, khẩu hình, tiếng động | chat dừng khi đang quay |
| `MUSIC_GENERATION_ENABLED` | bài hát, nhạc nền | dùng GPU |
| `IMAGE_MODEL` | chọn FLUX.2 (mặc định) hoặc FLUX 3 | khác nhau về giấy phép và tốc độ |
| `VOICE_ENABLED` | giọng nói; do `aevra-stack` tự đặt | micro, bộ nhớ |
| `CODE_RUN` | chạy chương trình do model viết, trong khung cách ly | chạy mã |
| `CONNECTOR_GOOGLE_ENABLED` | Google: đọc, tạo, sửa; mỗi lần tạo hay sửa vẫn chờ thẻ duyệt | vào tài khoản của chủ dự án |
| `CONNECTOR_DESTRUCTIVE_ENABLED` | Google: gửi, xóa; vẫn chờ thẻ duyệt | không hoàn tác được |
| `TAILNET_ACCESS` | mở từ máy khác của chủ dự án | cho máy khác vào |
| `API_KEYS` | app ngoài dùng khóa `aevra-` | cho app khác vào |
| `API_KEYS_DOCS` | trang `/docs`, và đăng nhập bằng khóa qua tunnel | quyết định ai vào được |
| `WEB_AUTO_SESSION` | giao diện trên chính máy này tự mở phiên | ai mở được giao diện |
| `WORKSPACE_CODING` (mới, mặc định tắt) | giải thích và chẩn đoán mã trong workspace | đưa mã nguồn cho model; phần ghi chưa có trang duyệt |
| `SEARCH_OPEN_SOURCES` | tìm web theo chủ đề (ADR-246) | dùng thử tới **2027-01-15** |
| `RAG_AUTO_INDEX` | tự lập chỉ mục tệp tải lên | dùng thử tới **2027-02-28** |
| `RAG_TOOL_GUARD` | kiểm các đoạn tìm được trước khi đưa cho model | dùng thử tới **2027-02-28** |

`VIDEO_MODEL` (chọn model quay) và `IMAGE_EDIT_PEOPLE` (có cho sửa người trong ảnh không) là thiết lập, không phải công tắc.

**Khác danh sách chủ dự án duyệt:** danh sách đó bỏ `API_KEYS_DOCS`. Khi sửa mới thấy công tắc này không chỉ mở trang tài liệu: nó còn mở trang đăng nhập bằng khóa qua địa chỉ tunnel công khai. Bỏ nó tức là luôn mở lối vào đó, nên nó được giữ. `API_DOCS` bỏ; trang `/docs` trên máy này đi theo `API_KEYS_DOCS`.

## 4. Luôn bật

| Tính năng | Cần gì | Thiếu thì |
|---|---|---|
| Vòng agent (O3), tạo và sửa tệp, mẫu văn bản | hồ sơ core, CORE gọi được công cụ | trả lời thường, một cảnh báo trong log |
| Tìm web, mở trang | SearXNG; chủ dự án cho ra mạng (mục 6) | báo công cụ tìm kiếm không trả lời |
| Đính kèm tệp, giữ tệp tải lên | không | – |
| Lưu tệp, trí nhớ trong database | `DATABASE_URL` | tắt |
| Lập chỉ mục, truy hồi, trả lời có nguồn qua API | thêm `INGESTION_CONFIG_FILE` | tắt |
| Chỉ mục tài liệu trong chat | `INGESTION_CONFIG_FILE`, bản ghi collection, model embedding, Qdrant | tắt, `/status` ghi lý do |
| Workspace chỉ đọc, kế hoạch, phiếu duyệt | `WORKSPACE_CONFIG_FILE` | tắt; clip cũng không quay được vì không có chỗ giữ phiếu duyệt |
| Lớp an toàn, dịch câu tả, luật viết câu tả cho ảnh và clip | CORE viết được kế hoạch, hai bộ lọc | **từ chối làm ảnh và clip**, không làm khi chưa kiểm |
| Công cụ ảnh, sửa ảnh | ảnh đang bật | tắt |
| Clip có lời, giọng nhấn nhá, khẩu hình, tiếng động | video đang bật, có tệp model từng phần | quay không có phần đó |
| Dừng chat để quay clip | video hoặc nhạc đang bật | tắt |
| Sửa tệp bằng kế hoạch và bằng chương trình | `CODE_RUN` | tắt |

Dòng chưa từng ghi trong `common.env` trước đây nghĩa là tắt. Nay tính năng tự bật khi có đủ thứ nó cần.

## 5. Đã xóa cùng mã

| Đã xóa | Vì sao | Còn giữ |
|---|---|---|
| Động cơ O2 và các công tắc chọn động cơ (ADR-203, 212) | O3 đang chạy thay | kết quả đo |
| Truy hồi thụ động (ADR-216–218) | trượt cổng chống tiêm | `passage_guard.py`, hàm S0 cần ở `benchmarks/passive_v3.py` |
| Truy hồi lai `_v2`, reranker, các embedder khác (ADR-221, 224) | không đạt cổng đo hoặc không được chọn | bộ thử D27; điểm `_v2` trong Qdrant chưa xóa |
| Lớp quyết định, router, danh mục skill trong vòng agent, thư mục skill của chương trình khác (ADR-210, 211) | chưa từng bật | thư viện skill, chọn skill bằng tay |
| Trích xuất có cấu trúc D81 (ADR-177) | chưa từng bật trong app | bộ đo D81 |
| Lip sync LatentSync, đọc văn bản thành tệp (ADR-227) | đã bỏ hoặc tắt | khẩu hình theo ADR-245 |
| Nhãn AI trong ảnh và clip (ADR-227 §7) | tắt theo quyết định O5 | xem dưới |
| Đo GPU trên `/status` (ADR-223) | tắt | `scripts/fetch_model.py` |

App không ghi nhãn hay siêu dữ liệu AI nào vào tệp, giống app đang chạy. **Giấy phép FLUX 3 yêu cầu báo ảnh do AI làm ở nơi luật bắt buộc**, nên khi chia sẻ ảnh FLUX 3 phải tự ghi nhãn.

Phần sửa mã trong workspace không còn đường "vá không kèm checkpoint". App và API nay dùng chung một kho phiếu duyệt; trước đây có hai kho, nên phiếu của bản vá không duyệt được từ giao diện.

## 6. Chuyển vào trang Cài đặt

**Cài đặt › Internet và tệp** có hai công tắc, đổi là có hiệu lực ngay, không cần khởi động lại:

- **Cho Aevra ra mạng:** tìm web, mở trang, tra web khi viết tệp. Không ảnh hưởng kết nối Google.
- **Giữ tệp đã tải lên:** tắt thì tệp chỉ dùng cho lượt đó; tệp đã giữ không bị xóa.

Hai công tắc này áp dụng cho cả máy, kể cả app dùng khóa API. Chỉ phiên của chủ máy đổi được, khóa API thì không. Chúng nằm trong một tệp chung cho mọi stack, `<AEVRA_STATE_DIR>/settings.json` (quyền 0600), nên đổi stack không bật lại mạng; app chạy không qua `aevra-stack` thì giữ tệp trong thư mục trạng thái của harness. Mỗi lần đổi chỉ gửi đúng công tắc vừa bấm, nên một cửa sổ mở từ trước không ghi đè công tắc kia. Chưa có tệp thì cả hai bật như trước. Tệp hỏng hoặc sai quyền thì cả hai tắt cho tới khi chủ máy lưu lại.

**Bổ sung 2026-12-30.** Khi công tắc mạng tắt, Aevra từng trả lời là nó "không có khả năng truy cập internet". Nay mỗi lượt chat lúc mạng tắt có thêm một câu của harness (`routes.offline_note`): việc tìm web và mở trang đang tắt trong Cài đặt, bật lại ở đó thì tra được, còn kết nối Google vẫn dùng như thường. Câu này đi riêng (`host_note`), không tính vào AEVRA.md và không được coi là lời của chủ máy. Khi mạng bật, yêu cầu gửi tới model không đổi.

## 7. Dòng cũ trong `common.env`

Dòng cũ được đọc theo nghĩa của nó, không bị bỏ qua âm thầm.

- **Nói đúng điều app đang làm** (ví dụ `AGENT_LOOP=auto`, `MEDIA_SAFETY=1`, `RAG_HYBRID=0`): chấp nhận, và ghi tên một lần vào log (`aevra_stack_switches_without_effect`).
- **Đòi điều khác** (ví dụ `AGENT_LOOP=off`, `WEB_SEARCH_ENABLED=0`, `RAG_HYBRID=1`): `aevra-stack` từ chối với `removed_switch_unsafe` và tên dòng. `preflight` và `switch` từ chối trước khi dừng bất cứ thứ gì; `down` không đọc `common.env`, nên phải chạy `preflight` trước `down` (khi stack đang chạy, các mã về cổng, app và GPU là bình thường). App chạy không qua `aevra-stack` cũng dừng khi khởi động vì cùng lý do.

Không giá trị nào được ghi ra log.

**Bổ sung 2026-12-30.** Đã xóa 31 dòng cũ khỏi `common.env` trên máy đang chạy, sau khi bản mới chạy ổn. Bản sao trước khi dọn nằm cạnh tệp đó (`common.env.bak-before-cleanup-20261230`, chỉ chủ máy đọc được). Quay lui về mã trước ADR-248 thì phải chép lại bản sao này trước khi `up`.

## 8. Nâng cấp và quay lui

**Nâng cấp.** App đang chạy khởi động các chương trình con (bộ lọc an toàn, ghép clip, giọng nói) từ mã trên đĩa. Bản này đổi dạng yêu cầu của hai chương trình trong số đó, nên thay mã khi app cũ còn chạy thì app từ chối mọi ảnh, và clip đang quay mất ở bước cuối. Phải theo đúng thứ tự:

1. Kiểm tra không có clip, ảnh hay bài hát nào đang làm.
2. `aevra-stack down core`.
3. Đưa commit mới vào thư mục mã đang dùng.
4. `aevra-stack preflight core --features`, sửa những gì nó nêu.
5. `aevra-stack up core --features`.

**Quay lui.**

Bản mã trước cần các dòng cũ, vì ở đó thiếu dòng nghĩa là tắt. Trên máy đang chạy, các dòng này đã xóa ngày 2026-12-30: **chép chúng lại từ `common.env.bak-before-cleanup-20261230` trước khi `up`** (mục 7).

1. `aevra-stack down core`.
2. Mã cũ không đọc `<AEVRA_STATE_DIR>/settings.json`. Nếu đã tắt mạng hoặc tắt giữ tệp trong Cài đặt thì ghi lại bằng dòng cũ trong `common.env` (`WEB_SEARCH_ENABLED=0`, `WEB_FETCH_ENABLED=0`, `KEEP_UPLOADS=0`); khi tắt mạng thì ghi thêm `SEARCH_OPEN_SOURCES=0`, nếu không bộ kiểm tra cũ từ chối khởi động.
3. Lấy lại commit trước rồi `up core`.

App chạy không qua `aevra-stack` lưu `settings.json` ngay trong thư mục trạng thái của nó, và mã cũ từ chối thư mục có tệp lạ: chuyển tệp này đi chỗ khác trước. Ngoài ra không có dữ liệu nào phải chuyển đổi.

## 9. Sửa kèm và giới hạn

- **Cố ý đổi hành vi:** qua tunnel công khai, lệnh ghi từ trình duyệt thiếu dấu nguồn gốc (`Origin`, `X-Harness-UI`) nay bị từ chối **trước** khi chạy (`ui_csrf_required`). Trước đây app đã ghi xong rồi mới trả lời từ chối. Giao diện web luôn gửi đủ hai dấu nên không đổi gì.
- Hai lỗi có sẵn trong app, tìm thấy khi làm việc này, **đã sửa ngày 2026-12-30** (ADR-203 §50): bước đối chiếu tên người trong tệp với nguồn không chạy dưới vòng O3, và chữ `</tool_result>` do chương trình in ra không được đổi thành dạng vô hại.
- ADR-221 D2 yêu cầu bật `RAG_TOOL_GUARD` trước `RAG_AUTO_INDEX`. Mã không ép điều này; người vận hành phải tự giữ.
- Ngày hết hạn chỉ là lời nhắc trong bảng. App không tự tắt tính năng khi tới ngày.
- Phần ghi của `WORKSPACE_CODING` vẫn bị `aevra-stack` từ chối (khi chạy với `--features`) tới khi giao diện web có trang duyệt.
- Có `DATABASE_URL` mà phiên bản hoặc quyền của database không đúng thì app dừng khi khởi động. Trước đây chỉ dừng khi bật công tắc tương ứng.
- Mã băm đăng ký của hai bộ đo đổi theo mã: S0 đã đăng ký lại (ADR-221 §8.1.1); bộ đo sửa ảnh cần đăng ký mới trước lần chạy sau (ADR-227).
- Kết quả đo, bằng chứng và phần lịch sử trong các ADR cũ giữ nguyên, nên chúng vẫn nhắc tên công tắc đã xóa.
