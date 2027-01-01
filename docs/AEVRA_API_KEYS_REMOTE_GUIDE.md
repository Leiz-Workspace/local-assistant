# Hướng dẫn kết nối Aevra bằng khóa `aevra-…`

Tài liệu dành cho người viết app gọi Aevra từ máy khác, qua Internet. App tự có giao diện riêng, còn Aevra đóng vai trò bộ não phía sau: chat, đọc file, tạo tài liệu, ghi nhớ.

## 1. Bạn cần hai thứ

Chủ máy chủ Aevra sẽ gửi cho bạn:

| Thứ | Ví dụ | Ghi chú |
|---|---|---|
| Địa chỉ gốc | `https://<tên>.trycloudflare.com/api/v1/harness` | Có thể đổi; đặt trong cấu hình, không viết cứng trong code |
| Khóa | `aevra-1a2b3c4d5e6f-…` | Bí mật như mật khẩu; chỉ lưu ở server của app |

Các ví dụ dưới đây dùng:

```bash
export AEVRA="https://<tên>.trycloudflare.com/api/v1/harness"
export AEVRA_API_KEY="aevra-…"
```

## 2. Kết nối

### 2.1 Gửi khóa

Mỗi request kèm **một** trong hai header:

```
X-API-Key: aevra-…
Authorization: Bearer aevra-…
```

### 2.2 Chỉ gọi từ server của app

Không gọi từ trình duyệt hay app di động. Request có header `Origin` hoặc `Cookie` bị từ chối (`403 api_key_browser_denied`); ngoại lệ duy nhất là nút "Try it out" trên chính trang Swagger (mục 2.4). Luồng đúng:

```
Người dùng → giao diện app → server của app (giữ khóa) → Aevra
```

### 2.3 Kiểm kết nối

```bash
curl -s -H "X-API-Key: $AEVRA_API_KEY" "$AEVRA/status"
```

Nhận `200` kèm JSON mô tả các khả năng hiện có là đã kết nối được.

| Kết quả | Nghĩa |
|---|---|
| `401 api_key_invalid` | Khóa sai, đã thu hồi hoặc hết hạn |
| `403 tailnet_proxy_required` hoặc `403 proxy_key_required` | Request tới nơi nhưng **không kèm khóa**: kiểm lại header |
| Không phân giải được tên miền, lỗi `530` hoặc `1033` | Địa chỉ gốc đã đổi: xin địa chỉ mới từ chủ máy chủ |

### 2.4 Xem API bằng Swagger

Bỏ phần `/api/v1/harness` khỏi địa chỉ gốc rồi mở bằng trình duyệt:

| Địa chỉ | Nội dung |
|---|---|
| `https://<tên>.trycloudflare.com/docs` | Trang Swagger: các endpoint khóa được dùng, kèm request và response |
| `https://<tên>.trycloudflare.com/openapi.json` | Cùng nội dung ở dạng OpenAPI, để nhập vào Postman, Insomnia hoặc sinh code client |

**Gọi thử ngay trên trang:**

1. Bấm **Authorize** ở đầu trang, dán khóa vào ô `AevraKey (apiKey)`, bấm **Authorize** lần nữa rồi **Close**. Ổ khóa cạnh mỗi endpoint chuyển sang khóa đóng.
2. Mở một endpoint, sửa body mẫu nếu cần, rồi bấm **Execute**. Ô nhập đã mở sẵn, không cần bấm Try it out.

Endpoint được chia nhóm theo việc: Bắt đầu, Chat, LLM thuần, Tìm web, Gửi file, Tài liệu Aevra tạo, Trí nhớ, Thẻ duyệt. Mọi endpoint ghi body đều có sẵn body mẫu. Mục `POST /attachments/extract` có nút chọn file và ô `X-Aevra-Filename` để điền tên file. Nếu Execute trả 403 `tailnet_proxy_required`, nghĩa là chưa Authorize.

Khóa chỉ nằm trong tab đang mở: tải lại trang là mất, và không được lưu trên máy. Với `/chat/stream` và `/v1/chat/completions`, Swagger chờ hết stream rồi mới hiện kết quả.

- **Gọi thử bằng công cụ khác:** nhập `/openapi.json` vào Postman hoặc Insomnia, rồi đặt `X-API-Key` một lần ở phần Authorization (kiểu API Key).
- **Xem trang không cần khóa.** Trang chỉ liệt kê những gì tài liệu này mô tả; mọi lời gọi thật vẫn phải có khóa.
- Chỉ dán khóa vào trang Swagger của **đúng** địa chỉ Aevra chủ máy chủ gửi, không dán vào trang nào khác.

## 3. Các chức năng

| Nhóm | Endpoint | Dùng để |
|---|---|---|
| Chat | `POST /chat/stream`, `POST /chat` | Hỏi đáp. Aevra tự dùng tool (tìm web, tính toán, đọc file, tạo tài liệu…) |
| LLM thuần | `POST /v1/chat/completions` (**không** có `/api/v1/harness` phía trước) | Gọi thẳng model, dạng OpenAI: không agent, không tool, không trí nhớ (mục 3.9) |
| Tìm web | `POST /web/search` | Lấy thẳng kết quả tìm trên web (tiêu đề, URL, đoạn trích), không qua model (mục 3.10) |
| File đính kèm | `POST /attachments/extract`, `GET /files`, `GET /files/{id}`, `GET /files/{id}/pages`, `DELETE /files/{id}` | Gửi PDF, ảnh, Word, Excel, PowerPoint, văn bản cho Aevra đọc |
| Tài liệu Aevra tạo | `GET /artifacts`, `GET /artifacts/{id}`, `GET /artifacts/{id}/content`, `DELETE /artifacts/{id}` | Tải về file Aevra làm ra (Markdown, Word, Excel…) |
| Trí nhớ | `GET /memory`, `POST /memory/entries`, `PATCH /memory/entries/{id}`, `DELETE /memory/entries/{id}`, `GET /memory/changes`, `POST /memory/changes/{id}/undo`, `POST /memory/proposals/{id}/accept`, `POST /memory/proposals/{id}/reject`, `POST /memory/reset` | Điều Aevra nhớ về người dùng qua các lượt |
| Thẻ duyệt | `GET /approvals`, `GET /approvals/{id}`, `GET /approvals/{id}/events`, `POST /approvals/{id}/decision` | Duyệt hành động cần người xác nhận |
| Thông tin | `GET /status`, `GET /models` | Khả năng và model hiện có |

**Dữ liệu tách riêng theo khóa.** File, tài liệu, trí nhớ và thẻ duyệt của một khóa chỉ khóa đó thấy. Không khóa nào tới được dữ liệu, thư mục hay tài khoản Google của chủ máy chủ. Mọi endpoint không có trong bảng trả `403 api_key_path_denied`, kể cả `/uploads` (gửi file theo từng phần), `/chats` (hội thoại lưu trên máy chủ) và `/gpu` mà trang web của Aevra dùng.

### 3.1 Chat dạng stream (khuyên dùng)

```bash
curl -N "$AEVRA/chat/stream" \
  -H "X-API-Key: $AEVRA_API_KEY" -H "Content-Type: application/json" \
  -d '{"preset":"balanced","messages":[{"role":"user","content":"Tóm tắt ý chính của Luật Đất đai 2024"}]}'
```

Body:

| Trường | Bắt buộc | Ý nghĩa |
|---|---|---|
| `messages` | có | Toàn bộ hội thoại, cũ trước mới sau, tối đa 256 tin. `role` là `system`, `user` hoặc `assistant` |
| `preset` | không | `fast` (nhanh, không suy luận), `balanced` (mặc định, suy luận trước câu trả lời cuối), `deep` (suy luận sâu, lâu hơn) |
| `stream` | không | `false`: trả một JSON có sẵn cả câu (như mục 3.2); `true`: trả stream. Bỏ trống thì `/chat/stream` trả stream, `/chat` trả JSON |
| `attachments` | không | Tối đa 10 file đã trích theo mục 3.4, tổng 192 KiB |
| `earlier_files` | không | File của các lượt trước, để câu hỏi sau vẫn dùng được (mục 3.4) |
| `conversation_id`, `turn_id` | không | UUID của app để đối chiếu log; không đi vào prompt |

Phản hồi là Server-Sent Events. Mỗi khung gồm một dòng `event:` (có thể không có) và một dòng `data:`; các khung cách nhau bằng một dòng trống.

| Khung | Nghĩa |
|---|---|
| `data: {"choices":[{"delta":{"content":"…"}}]}` (không có `event:`) | Một phần câu trả lời; nối các phần theo thứ tự |
| `event: status` | Aevra đang chờ hoặc đang làm việc gì trước khi trả lời; xem bảng dưới |
| `event: tool_call`, `event: tool_result`, `event: plan.update` | Aevra đang dùng tool, kết quả tool, bước kế hoạch; có thể hiện cho người dùng xem tiến trình |
| `event: artifact` | Aevra vừa tạo một tài liệu: `{"id", "name", "media_type", "size", …}` (xem mục 3.5) |
| `event: context`, `event: notice` | Mức dùng ngữ cảnh, thông báo |
| `event: error` | Lượt bị lỗi |
| `data: [DONE]` | Lượt kết thúc. Kết nối đóng mà chưa có `[DONE]` thì coi lượt đó là hỏng |
| Dòng `: waiting` | Dòng chú thích của SSE, gửi khi stream im khoảng 20 giây để kết nối không bị cắt; bỏ qua |

Trường `state` của `event: status`:

| `state` | Nghĩa |
|---|---|
| `waiting` | Đang chờ. `holder` cho biết chờ gì: `inference` (model bận), `tool` (tool của lượt khác), `media` (ảnh hoặc nhạc của lượt khác) |
| `queued` | Đang xếp hàng; `ahead` là số lượt đứng trước, `0` là đã tới lượt |
| `thinking`, rồi `thought` | Đang suy nghĩ để viết câu trả lời, lặp lại mỗi 20 giây. `thought` có `used: false` khi câu trả lời không qua bước suy nghĩ, `cut: true` khi bước đó chưa xong |
| `checking` | Đang kiểm tra file đính kèm |
| `looking`, rồi `looked` | Đang xem lại một ảnh |
| `reading_page`, rồi `read_page` | Đang đọc trang quét số `page`; đọc nhiều trang thì có `pages`, là hình thì có `"unit":"picture"` |
| `reading_parts` | Đang đọc một file dài theo từng phần: `name`, `unit`, `first`, `last`, `done`, `total`, và `left` (số giây còn lại, có thể thiếu). Chưa có `total` là đang mở file |

App nên bỏ qua những `event:` và `state` không dùng tới, kể cả các loại mới thêm sau này.

- **Dừng một lượt:** đóng kết nối stream; Aevra sẽ hủy lượt đó.
- **Câu trả lời có thể về thành một khối:** khi Aevra dùng tool, câu trả lời thường tới thành một phần lớn ngay trước `[DONE]` thay vì từng chữ.

### 3.2 Chat một lần

`POST /chat` nhận cùng body với mục 3.1 và trả về câu trả lời hoàn chỉnh. Gửi `"stream": false` tới `/chat/stream` cũng được kết quả này; ngược lại, gửi `"stream": true` tới `/chat` thì nhận stream như mục 3.1:

```json
{"result": {"choices": [{"message": {"role": "assistant", "content": "…"}, "finish_reason": "stop"}]}, "context": {}}
```

Đường kết nối qua Cloudflare chỉ chờ khoảng **100 giây** cho tới phản hồi đầu tiên. Khi model đang bận hoặc câu hỏi dài, `/chat` sẽ nhận lỗi `524` dù Aevra vẫn đang xử lý. Ngoài các câu ngắn với `preset: "fast"`, hãy dùng `/chat/stream`: stream gửi phản hồi ngay nên không bị cắt.

**Câu trả lời bị cắt.** Khi câu trả lời chạm giới hạn độ dài, `/chat` vẫn trả `200` với phần đã viết, kèm `"finish_reason": "length"` và `"code": "incomplete_completion"` cạnh `result`. Trên stream, phần đã viết tới trước, rồi `event: error` với cùng mã và không có `[DONE]`. Muốn viết tiếp thì gửi lượt mới có phần đã viết trong `messages`.

**File dài.** Câu hỏi cần đọc hết một file dài thì `/chat/stream` đọc theo từng phần tối đa 10 phút trong một lượt, còn `/chat` chỉ 75 giây. Phần chưa đọc được đọc tiếp ở câu hỏi sau. Cuối câu trả lời có thể có một bảng do máy chủ lập từ file; ô có `(?)` là ô chưa khớp với file.

### 3.3 Hội thoại nhiều lượt

Aevra **không lưu hội thoại** giúp app. Mỗi lượt phải gửi lại toàn bộ `messages`, kể cả các câu trả lời trước của `assistant`. Thứ duy nhất Aevra giữ qua các lượt là trí nhớ (mục 3.6).

### 3.4 Gửi file

Nhận PDF, ảnh, Word, Excel, PowerPoint (cả bản cũ và OpenDocument), RTF, EPUB, email, ZIP, văn bản và mã nguồn. Mỗi file tối đa **50 MB**, một request một file. File có đuôi lạ vẫn gửi được: máy chủ xem nội dung rồi quyết định. Khóa **không** gửi được ghi âm, video hay PDF trên 50 MB; file ghi âm và video trả `415 attachment_type_unsupported`.

Gửi nội dung thô của file. Tên file đặt trong header `X-Aevra-Filename`; tên có dấu thì mã hóa phần trăm.

```bash
curl -s "$AEVRA/attachments/extract" \
  -H "X-API-Key: $AEVRA_API_KEY" \
  -H "X-Aevra-Filename: hop-dong.pdf" -H "Content-Type: application/pdf" \
  --data-binary @hop-dong.pdf
```

Kết quả có `name`, `content` (văn bản đã trích), `file_id`, `page_count`, `truncated`, `note` (việc máy chủ đã làm với file, ví dụ chuyển từ `.doc` sang `.docx`; khi đó `name` có đuôi mới)… Đưa ba trường `name`, `content`, `file_id` vào lượt chat:

```json
{"preset": "balanced",
 "messages": [{"role": "user", "content": "Giá trị hợp đồng là bao nhiêu?"}],
 "attachments": [{"name": "hop-dong.pdf", "content": "<content>", "file_id": "<file_id>"}]}
```

Mỗi file tối đa 65 536 byte UTF-8, tính cả tên; mọi file của một lượt tối đa 196 608 byte. Văn bản dài hơn chỉ được trích phần đầu, kèm `truncated: true`: khi đó thêm `"cut": true` vào file ở lượt chat. Các file cộng lại quá mức thì app tự rút ngắn `content` và cũng thêm `"cut": true`, nếu không lượt chat trả `422 attachment_too_large`. Còn `file_id` thì Aevra vẫn tìm được phần còn lại của file.

**File quét và hình trong file Office.** Trước khi trả lời, Aevra đọc tối đa 4 trang quét đầu của PDF. Các trang quét còn lại, và hình trong file Word, Excel, PowerPoint, được đọc dần khi máy rảnh, tối đa 200 trang hoặc hình mỗi file. Khi gửi lượt chat có `file_id`, Aevra tự dùng thêm phần đã đọc được; không cần gửi lại file.

Thêm header `X-Aevra-Pages: background` thì `/attachments/extract` trả lời ngay sau khi trích chữ có sẵn và không chờ đọc trang quét nào. Nên dùng header này khi gọi qua Cloudflare. Ảnh gửi riêng vẫn được đọc xong rồi mới trả lời.

Kết quả của `/attachments/extract` có `pages`. `GET /files/{id}/pages` trả về cùng dạng này, để biết đã đọc tới đâu:

```json
{"total": 40, "scanned": 40, "read": 12, "unreadable": 0, "over_limit": 0, "state": "reading"}
```

| Trường | Ý nghĩa |
|---|---|
| `total` | PDF: số trang của file. Word, Excel, PowerPoint: số hình trong nội dung, không phải số trang, slide hay trang tính. Tính cả hình có định dạng Aevra không mở được, nên có thể lớn hơn `scanned` + `over_limit` |
| `scanned` | Số trang quét (PDF) hoặc hình (Office) Aevra sẽ đọc |
| `read`, `unreadable` | Số trang hoặc hình đã đọc xong, và số không đọc được |
| `over_limit` | Số trang hoặc hình vượt giới hạn 200 nên không đọc |
| `state` | `reading`: đang đọc dần; `waiting`: tạm chờ máy; `storage_full`: hết chỗ lưu; `done`: không còn gì để đọc tiếp |

`pages` là `null`, và endpoint trả `404`, khi máy chủ không theo dõi trang quét hay hình nào cho file đó. Mọi số bằng 0 kèm `state` là `waiting` nghĩa là file đang chờ được xem lần đầu: hỏi lại sau. Mỗi lần hỏi tính là một request của khóa, nên hỏi cách nhau vài giây rồi thưa dần tới 30 giây.

`attachments` chỉ có tác dụng ở lượt đó. Để hỏi tiếp về file ở các lượt sau, gửi lại nó trong `earlier_files`, mới nhất trước, tối đa 30 file và 32 KiB cộng lại. File dài hơn thì chỉ gửi phần đầu và thêm `"cut": true`; để `content` rỗng nếu chỉ cần nhắc tên:

```json
"earlier_files": [{"name": "hop-dong.pdf", "content": "<phần đầu>", "file_id": "<file_id>", "cut": true}]
```

Quá 32 KiB thì lỗi `earlier_files_too_large`; sai dạng thì lỗi `earlier_files_invalid`. Khi file quá dài để đọc hết, `event: context` có `shortened` với số thứ tự các file chỉ được đọc phần đầu.

Với file của lượt trước, `event: context` có thể có `earlier_unread`, liệt kê các file nên báo cho người dùng:

```json
"earlier_unread": [{"index": 0, "shown": "part", "kept": true, "named": true}]
```

| Trường | Ý nghĩa |
|---|---|
| `index` | Vị trí của file trong `earlier_files` đã gửi |
| `shown` | `none`: câu trả lời không đọc chữ nào của file; `part`: chỉ đọc phần đầu |
| `kept` | Có và bằng `true` khi máy chủ còn giữ file, không cần gửi lại |
| `named` | Có và bằng `true` khi tin nhắn nêu tên file, hoặc câu trả lời dựa vào file |

Trường này không có mặt khi không có gì cần báo. File đã báo cho người dùng rồi thì gửi kèm `"told": true` ở lượt sau, để máy chủ không báo lại khi tin nhắn không nhắc đến file đó.

- `GET /files`: danh sách file đã gửi, kèm `used_bytes` và `quota_bytes`.
- `GET /files/{id}`: thông tin một file.
- `GET /files/{id}/pages`: đã đọc được bao nhiêu trang quét hoặc hình của file.
- `DELETE /files/{id}`: xóa một file.

### 3.5 Tài liệu Aevra tạo

Khi người dùng nhờ "tạo file…", stream có `event: artifact` mang `id` của tài liệu.

```bash
curl -s -H "X-API-Key: $AEVRA_API_KEY" "$AEVRA/artifacts"                     # danh sách: {"items": [...]}
curl -s -H "X-API-Key: $AEVRA_API_KEY" "$AEVRA/artifacts/<id>"                # thông tin
curl -s -H "X-API-Key: $AEVRA_API_KEY" -OJ "$AEVRA/artifacts/<id>/content"    # tải file
curl -s -X DELETE -H "X-API-Key: $AEVRA_API_KEY" "$AEVRA/artifacts/<id>"      # xóa
```

`/content` trả về file với `Content-Type` đúng loại. Header `Content-Disposition` mang tên file, dạng `filename*=UTF-8''…` với tên có dấu.

### 3.6 Trí nhớ

Aevra tự ghi nhớ những điều quan trọng trong các lượt chat. App cũng có thể đọc, thêm, sửa, xóa:

```bash
# Xem: entries, summary, proposals (đề xuất chờ duyệt), limits
curl -s -H "X-API-Key: $AEVRA_API_KEY" "$AEVRA/memory"

# Thêm. kind: about_user | preference | project | fact; mỗi mục tối đa 500 ký tự, tổng 200 mục
curl -s "$AEVRA/memory/entries" -H "X-API-Key: $AEVRA_API_KEY" -H "Content-Type: application/json" \
  -d '{"text":"Người dùng thích câu trả lời ngắn gọn.","kind":"preference"}'

# Sửa: gửi kèm rev hiện tại của mục
curl -s -X PATCH "$AEVRA/memory/entries/<id>" -H "X-API-Key: $AEVRA_API_KEY" -H "Content-Type: application/json" \
  -d '{"text":"Người dùng thích câu trả lời rất ngắn.","rev":1}'

# Xóa một mục
curl -s -X DELETE "$AEVRA/memory/entries/<id>" -H "X-API-Key: $AEVRA_API_KEY"

# Xóa hết (phải gửi đúng chữ "reset")
curl -s "$AEVRA/memory/reset" -H "X-API-Key: $AEVRA_API_KEY" -H "Content-Type: application/json" -d '{"confirm":"reset"}'
```

- `GET /memory/changes`: nhật ký thay đổi.
- `POST /memory/changes/{id}/undo`: hoàn tác một thay đổi.
- `POST /memory/proposals/{id}/accept` hoặc `.../reject`: nhận hoặc bỏ một đề xuất ghi nhớ.

Mỗi khóa có **một** bộ trí nhớ. Nếu app phục vụ nhiều người dùng, tất cả dùng chung bộ trí nhớ đó. Muốn tách riêng, xin chủ máy chủ cấp mỗi người dùng một khóa, hoặc không đưa thông tin riêng tư vào trí nhớ.

### 3.7 Thẻ duyệt

Một số hành động cần người xác nhận trước khi Aevra thực hiện. Hiện những hành động đó chủ yếu là thao tác trên thư mục và tài khoản của chủ máy chủ, vốn không mở cho khóa, nên thẻ duyệt hiếm khi xuất hiện. Khi có thẻ:

1. `GET /approvals` → danh sách thẻ, mỗi thẻ có `request_id`, `kind`, `state`, `expires_at`.
2. `GET /approvals/{id}` → nội dung để hiện cho người dùng, kèm `scope_digest` và `review_nonce`.
3. `POST /approvals/{id}/decision` với body `{"decision":"approve"|"reject","scope_digest":"…","review_nonce":"…"}`.

### 3.8 Thông tin hệ thống

- `GET /status`: các khả năng đang bật (tool, tìm web, tạo tài liệu, trí nhớ…). Trong `busy`, `admission` là `true` khi mọi chỗ trả lời của model đều đang có người dùng. `attachments` cho biết loại file và cỡ file máy chủ nhận; các trường `media`, `part_bytes` và `max_pdf_bytes` chỉ dành cho trang web.
- `GET /models`: model đang chạy.

### 3.9 LLM thuần (dạng OpenAI)

Dùng khi chỉ cần model trả lời, không cần agent, tool hay trí nhớ: dịch, tóm tắt văn bản đã có sẵn, viết lại câu, phân loại. Endpoint nằm ở gốc tunnel, **không** có `/api/v1/harness` phía trước.

"Dạng OpenAI" chỉ là **định dạng** request và response: đó là định dạng chat completions mà phần lớn thư viện và công cụ AI đều hiểu. Model chạy trên máy chủ Aevra; không có gì được gửi tới OpenAI.

Trả một lần (`"stream": false`, hoặc bỏ trống `stream`):

```bash
curl -s "https://<tên>.trycloudflare.com/v1/chat/completions" \
  -H "X-API-Key: $AEVRA_API_KEY" -H "Content-Type: application/json" \
  -d '{"stream":false,"max_tokens":1024,"messages":[{"role":"system","content":"Bạn là trợ lý dịch thuật."},{"role":"user","content":"Dịch sang tiếng Anh: Xin chào"}]}'
```

```json
{"id": "chatcmpl-…", "object": "chat.completion", "created": 1797597423, "model": "qwen3.5-9b-core",
 "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello"}, "finish_reason": "stop"}],
 "usage": {"prompt_tokens": 40, "completion_tokens": 2, "total_tokens": 42}}
```

Stream (`"stream": true`, dùng `curl -N`): các khung `data: {"choices":[{"delta":{"content":"…"}}]}` nối theo thứ tự thành câu trả lời, kết thúc bằng `data: [DONE]`.

| Trường | Bắt buộc | Ý nghĩa |
|---|---|---|
| `messages` | có | 1 đến 256 tin, `role` là `system`, `user` hoặc `assistant`, nội dung chỉ là văn bản |
| `stream` | không | `false` hoặc bỏ trống: một JSON có sẵn cả câu ở `choices[0].message.content`. `true`: stream |
| `preset` | không | `fast` (mặc định, không suy luận), `balanced` (có suy luận, ngân sách 1024), `deep` (suy luận sâu, ngân sách 8192) |
| `max_tokens` | không | 512 đến 16384, mặc định 16384. Tính cả phần suy nghĩ lẫn câu trả lời, nên `balanced` cần tối thiểu **1536**, `deep` cần tối thiểu **8704**, dù stream hay không; thiếu thì trả `422 invalid_output_budget`. Câu trả lời chạm `max_tokens` kết thúc bằng lỗi `incomplete_completion` (`502`, hoặc khung lỗi không có `[DONE]` khi stream) |
| `model` | không | Bỏ trống, hoặc đúng `qwen3.5-9b-core` |

- **Lỗi khi đang stream:** đến dưới dạng `data: {"error":{"code":"…","message":"…"}}`.
- **Lỗi còn lại:** dạng `{"error":{"code":"…"}}`, ví dụ `invalid_stream`, `browser_tools_not_supported`, `invalid_output_budget`. Ở chế độ trả một lần, lượt hỏng trả `502 incomplete_completion`, `503 inference_unavailable` hoặc `504 inference_timeout`. Gặp `invalid_output_budget` với preset có suy luận thì kiểm tra mức tối thiểu `max_tokens` ở bảng trên.
- **Trả một lần qua tunnel:** nếu model đang bận lượt khác và phải chờ quá khoảng 100 giây, Cloudflare cắt kết nối và trả `524`. Câu trả lời dài thì dùng stream.
- **Thời gian:** mỗi lượt có tối đa **120 giây**, tính cả thời gian chờ GPU.
- **Hội thoại:** không lưu; mỗi lượt gửi lại toàn bộ `messages`.
- **Không có:** tool, function calling, ảnh, trí nhớ, file, tài liệu.

**Dùng SDK OpenAI.** Đặt `base_url` là gốc tunnel cộng `/v1`; khóa `aevra-…` đặt vào `api_key` (SDK sẽ gửi nó dạng `Authorization: Bearer`):

```python
from openai import OpenAI

client = OpenAI(base_url="https://<tên>.trycloudflare.com/v1", api_key=os.environ["AEVRA_API_KEY"])
stream = client.chat.completions.create(
    model="qwen3.5-9b-core",
    messages=[{"role": "user", "content": "Tóm tắt trong một câu: ..."}],
    max_tokens=1024,
    stream=True,
)
for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="")
```

```javascript
import OpenAI from "openai";

const client = new OpenAI({ baseURL: "https://<tên>.trycloudflare.com/v1", apiKey: process.env.AEVRA_API_KEY });
const stream = await client.chat.completions.create({
  model: "qwen3.5-9b-core",
  messages: [{ role: "user", content: "Xin chào" }],
  max_tokens: 1024,
  stream: true,
});
for await (const chunk of stream) process.stdout.write(chunk.choices[0]?.delta?.content ?? "");
```

Lượt LLM thuần tính chung vào số lượt chạy cùng lúc của khóa, như `/chat`.

### 3.10 Tìm web

Dùng khi app chỉ cần kết quả tìm kiếm để tự xử lý. Không gọi model, nên không phải chờ GPU. Muốn Aevra tự tìm rồi trả lời thành câu thì dùng `/chat/stream`.

```bash
curl -s "$AEVRA/web/search" \
  -H "X-API-Key: $AEVRA_API_KEY" -H "Content-Type: application/json" \
  -d '{"query":"Luật Đất đai 2024 điểm mới"}'
```

```json
{"query": "Luật Đất đai 2024 điểm mới", "count": 5,
 "results": [{"title": "…", "url": "https://…", "snippet": "…"}]}
```

- **`query`:** bắt buộc, là trường duy nhất. Một dòng, tối đa 512 byte UTF-8 (chữ tiếng Việt có dấu chiếm 2–3 byte). Không từ nào được bắt đầu bằng `!` hoặc `:`.
- **`results`:** tối đa 5 kết quả. Không tìm thấy gì thì vẫn trả `200`, với `count` là 0.
- **`snippet`:** đoạn trích do công cụ tìm kiếm đưa ra; Aevra chưa mở trang đó.
- **Nội dung không đáng tin:** `title` và `snippet` do trang web bên ngoài viết. Nếu đưa vào prompt của một model khác, hãy coi là dữ liệu, không phải chỉ dẫn.
- **Giới hạn:** mỗi khóa **4 lần tìm mỗi phút**, tính cả các lần Aevra tự tìm khi chat bằng khóa đó. Cả máy chủ có tối đa 16 lần mỗi phút. Quá thì trả `429 web_search_rate_limited`; chờ theo `Retry-After`.
- **Thời gian:** thường vài giây, tối đa khoảng 15 giây. Mỗi lúc máy chủ chỉ chạy một lần tìm; nếu phải chờ quá 5 giây thì trả `429 web_search_busy`, gửi lại sau.

## 4. Ví dụ mã

### Python (httpx)

```python
import json
import os
from urllib.parse import quote

import httpx

AEVRA = os.environ["AEVRA"]
HEADERS = {"X-API-Key": os.environ["AEVRA_API_KEY"]}


def ask(messages, preset="balanced", attachments=()):
    """Stream one turn; return (answer text, artifacts created)."""
    parts, artifacts, event = [], [], None
    body = {"preset": preset, "messages": messages, "attachments": list(attachments)}
    with httpx.stream(
        "POST", f"{AEVRA}/chat/stream", headers=HEADERS, json=body,
        timeout=httpx.Timeout(30, read=600),
    ) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if not line:
                event = None
            elif line.startswith("event:"):
                event = line[6:].strip()
            elif line == "data: [DONE]":
                return "".join(parts), artifacts
            elif line.startswith("data:"):
                frame = json.loads(line[5:])
                if event == "artifact":
                    artifacts.append(frame)
                elif event == "error":
                    raise RuntimeError(frame)
                elif event is None:
                    for choice in frame.get("choices", []):
                        parts.append(choice.get("delta", {}).get("content") or "")
    raise RuntimeError("turn_incomplete")


def attach(path, media_type):
    """Send one file for extraction; return the attachment for a chat turn."""
    with open(path, "rb") as handle:
        response = httpx.post(
            f"{AEVRA}/attachments/extract", content=handle.read(), timeout=1020,
            headers={**HEADERS, "Content-Type": media_type,
                     "X-Aevra-Filename": quote(os.path.basename(path))},
        )
    response.raise_for_status()
    item = response.json()
    return {"name": item["name"], "content": item["content"], "file_id": item["file_id"],
            "cut": bool(item["truncated"])}


def download(artifact_id, folder="."):
    """Save one artifact Aevra created; return the local path."""
    meta = httpx.get(f"{AEVRA}/artifacts/{artifact_id}", headers=HEADERS).json()
    target = os.path.join(folder, os.path.basename(meta["name"]))
    with httpx.stream("GET", f"{AEVRA}/artifacts/{artifact_id}/content", headers=HEADERS) as response:
        response.raise_for_status()
        with open(target, "wb") as handle:
            for chunk in response.iter_bytes():
                handle.write(chunk)
    return target


history = [{"role": "user", "content": "Xin chào, bạn giúp được gì?"}]
answer, _ = ask(history)
history.append({"role": "assistant", "content": answer})
```

### JavaScript (Node 18+, phía server)

```javascript
const AEVRA = process.env.AEVRA;
const KEY = process.env.AEVRA_API_KEY;

export async function ask(messages, preset = "balanced") {
  const response = await fetch(`${AEVRA}/chat/stream`, {
    method: "POST",
    headers: { "X-API-Key": KEY, "Content-Type": "application/json" },
    body: JSON.stringify({ preset, messages }),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.detail?.code ?? `http_${response.status}`);
  }
  const decoder = new TextDecoder();
  let buffer = "";
  let answer = "";
  const artifacts = [];
  for await (const chunk of response.body) {
    buffer += decoder.decode(chunk, { stream: true });
    let cut;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      const event = block.match(/^event: *(.*)$/m)?.[1];
      const data = block.match(/^data: *(.*)$/m)?.[1];
      if (data === undefined) continue;
      if (data === "[DONE]") return { answer, artifacts };
      const frame = JSON.parse(data);
      if (event === "artifact") artifacts.push(frame);
      else if (event === "error") throw new Error(JSON.stringify(frame));
      else if (!event) answer += frame.choices?.[0]?.delta?.content ?? "";
    }
  }
  throw new Error("turn_incomplete");
}
```

## 5. Lỗi

Lỗi do Aevra trả có dạng `{"detail": {"code": "…"}}`. Các lỗi `524`, `530` và `1033` do Cloudflare trả về, ở dạng trang HTML.

| HTTP | `code` | Nghĩa và cách xử lý |
|---|---|---|
| 401 | `api_key_invalid` | Khóa sai, đã thu hồi, hết hạn, hoặc gửi hai khóa cùng lúc |
| 403 | `api_key_path_denied` | Endpoint không mở cho khóa (không có trong bảng ở mục 3) |
| 403 | `api_key_browser_denied` | Request có `Origin` hoặc `Cookie`: hãy gọi từ server, không từ trình duyệt |
| 403 | `tailnet_proxy_required`, `proxy_key_required` | Request không kèm khóa |
| 429 | `api_key_rate_limited` | Quá số request mỗi phút; chờ đúng số giây trong header `Retry-After` |
| 429 | `api_key_busy` | Khóa đã dùng hết số lượt chat chạy cùng lúc; chờ lượt trước xong |
| 503 | `inference_busy` | Chờ 5 phút vẫn chưa tới lượt, hoặc model không đủ bộ nhớ trống. Chưa có câu trả lời: gửi lại cả lượt sau ít phút |
| 503 | `core_paused` | Model tạm dừng để máy làm việc khác, có thể hơn 10 phút. Chờ theo `Retry-After` nếu có, rồi gửi lại |
| 429 | `attachment_busy` | Máy đang nhận hoặc đang đọc nhiều file; gửi lại file sau vài giây |
| 200, hoặc `event: error` | `incomplete_completion` | Câu trả lời bị cắt vì quá dài; phần đã viết vẫn dùng được (mục 3.2). Với LLM thuần xem mục 3.9 |
| `event: error`, 504 | `stream_timeout`, `agent_timeout` | Lượt chạy quá thời gian; gửi lại, hoặc chia nhỏ câu hỏi |
| 413 | `attachment_upload_too_large`, `document_too_large` | File trên 50 MB, hoặc quá lớn để đọc |
| 415 | `attachment_type_unsupported`, `file_password_needed`, `file_damaged`, `invalid_file_content` | Loại file không đọc được, file có mật khẩu, hoặc file hỏng |
| 422 | `attachment_empty`, `attachment_pictures_only`, `invalid_filename` | File rỗng, file chỉ có hình không đọc được, hoặc thiếu hay sai `X-Aevra-Filename` |
| 422 | `attachment_too_large`, `earlier_files_too_large`, `earlier_files_invalid` | Chữ của các file trong lượt chat vượt giới hạn, hoặc sai dạng (mục 3.4) |
| 507 | `attachment_spool_full` | Ổ đĩa máy chủ gần đầy; báo chủ máy chủ |
| 429 | `web_search_rate_limited`, `web_search_busy` | Quá số lần tìm web mỗi phút, hoặc đang có lần tìm khác; chờ theo `Retry-After` |
| 422 | `web_search_request_invalid`, `web_search_query_invalid`, `web_search_selector_forbidden` | `query` thiếu, quá dài, có xuống dòng, hoặc có từ bắt đầu bằng `!` hay `:` |
| 503 | `internet_off` | Chủ máy chủ đã tắt "Cho Aevra ra mạng" trong Cài đặt; hỏi chủ máy chủ |
| 503, 504 | `web_search_provider_unavailable`, `web_search_unavailable`, `web_search_timeout` | Công cụ tìm kiếm không trả lời; thử lại sau |
| 503 | `api_keys_unavailable` | Lỗi phía máy chủ; báo chủ máy chủ |
| 413, 415, 422 | `request_limit`, `json_required`, lỗi kiểm dữ liệu | Body quá lớn, sai kiểu nội dung, hoặc sai trường |
| 524 | (Cloudflare) | Hơn khoảng 100 giây chưa có phản hồi. Chat: dùng `/chat/stream`. `/attachments/extract` với PDF quét: thêm header `X-Aevra-Pages: background` để không phải chờ đọc trang |
| 530, 1033 | (Cloudflare) | Địa chỉ gốc không còn hoạt động; xin địa chỉ mới |

## 6. Giới hạn cần biết

- **Một GPU dùng chung.** Máy chủ viết tối đa 4 câu trả lời cùng lúc cho mọi người dùng; nhiều hơn thì xếp hàng, và stream báo `event: status` trong lúc chờ. Một lượt chờ tối đa 5 phút, rồi trả `inference_busy`. Đặt thời gian chờ đọc khoảng 10 phút; đừng gửi lại khi stream còn mở, vì mỗi lần gửi là một lượt mới.
- **Khi máy bận.** Gặp `inference_busy`, `attachment_busy` hoặc `core_paused` thì giữ nguyên yêu cầu và gửi lại, chờ lâu dần giữa các lần (ví dụ 5, 15, 60 giây). `Retry-After` có thì theo đúng số giây đó.
- **Giới hạn theo khóa.** Mặc định 30 request mỗi phút và 2 lượt chat chạy cùng lúc; riêng tìm web là 4 lần mỗi phút. Cần nhiều hơn thì hỏi chủ máy chủ.
- **Địa chỉ gốc có thể đổi** khi máy chủ khởi động lại. Đọc địa chỉ từ cấu hình; khi gặp `530` hoặc `1033` thì thử lại hoặc báo lỗi rõ ràng.
- **Khóa chưa dùng được:** giao diện web, voice, ghi âm và video, PDF trên 50 MB, lưu hội thoại trên máy chủ, tạo ảnh và video, kết nối Google, chạy code trong thư mục dự án, và API dạng Anthropic. Dạng OpenAI chỉ có cho LLM thuần (mục 3.9).

## 7. Bảo mật

- Lưu khóa trong biến môi trường hoặc kho bí mật của server app. Không commit vào git, không gửi xuống trình duyệt hay app di động.
- Trên Internet, khóa là lớp bảo vệ duy nhất. Nghi lộ khóa thì báo ngay chủ máy chủ để đổi khóa; dữ liệu gắn với khóa vẫn được giữ nguyên.
- Mỗi app nên có khóa riêng, và tách khóa cho môi trường dev và prod.
- Aevra chỉ ghi log id khóa, method và mã trạng thái, không ghi khóa, câu hỏi hay câu trả lời.
