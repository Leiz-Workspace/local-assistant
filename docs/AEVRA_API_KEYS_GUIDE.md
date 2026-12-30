# Hướng dẫn dùng khóa `aevra-…` cho app bên ngoài

Tài liệu cho người viết app muốn dùng Aevra như một hệ thống phía sau: chat với agent, giữ trí nhớ, gửi file, lấy tài liệu Aevra tạo ra. App tự lo giao diện; Aevra chỉ là API. Thiết kế và lý do: [ADR-229](ADR/229-proposed-api-keys-for-outside-apps.md).

> **Đường vào hiện nay:** app phải chạy trên chính máy chủ Aevra và gọi `http://127.0.0.1:7090`. Đường vào từ Internet (Cloudflare Tunnel) chưa bật; khi bật, chỉ có địa chỉ gốc đổi, mọi thứ khác trong tài liệu này giữ nguyên.

## 1. Khái niệm

| | |
|---|---|
| Địa chỉ gốc (base URL) | `http://127.0.0.1:7090/api/v1/harness` |
| Khóa | `aevra-<id 12 ký tự>-<bí mật 43 ký tự>`, ví dụ `aevra-3e9c6fca7dea-…` |
| Gửi khóa | `Authorization: Bearer aevra-…` **hoặc** `X-API-Key: aevra-…` (chỉ một trong hai) |
| Định dạng | JSON vào, JSON ra (`Content-Type: application/json`); `/chat/stream` trả Server-Sent Events |
| Danh tính | Mỗi khóa là một người dùng riêng: lịch sử, trí nhớ, file, tài liệu của khóa này không ai khác thấy, và khóa không thấy dữ liệu của chủ máy chủ |

Khóa chỉ dùng từ **server/backend** của app. Request mang `Origin` hoặc `Cookie` (tức là gọi từ trang web trong trình duyệt) bị từ chối, để khóa không bao giờ nằm trong mã chạy ở trình duyệt.

## 2. Chủ máy chủ: tạo, xem, thu hồi khóa

Chạy trên máy chủ, trong thư mục `ai/`:

```bash
uv run --no-sync aevra keys create --name ten-app --expires-days 90
```

Khóa in ra **một lần duy nhất**; Aevra chỉ giữ bản băm. Tùy chọn: `--rate 30` (request/phút, 1–600), `--concurrency 2` (số lượt chat cùng lúc, 1–8). File mặc định: `~/.config/aevra/stacks/api-keys.json` (0600).

```bash
uv run --no-sync aevra keys list
```

```bash
uv run --no-sync aevra keys rotate <id>
```

```bash
uv run --no-sync aevra keys revoke <id>
```

`rotate` cấp khóa mới cho cùng danh tính (giữ dữ liệu) và vô hiệu khóa cũ ngay. Thu hồi và xoay khóa có hiệu lực ở request kế tiếp, không cần khởi động lại.

Bật tính năng (một lần) theo ADR-229 mục 7: thêm `ASSISTANT_API_KEYS=1` và `ASSISTANT_API_KEYS_FILE=<đường dẫn tuyệt đối>` vào `common.env`, chạy preflight rồi khởi động lại stack.

Thêm `ASSISTANT_API_KEYS_DOCS=1` nếu muốn mở hai thứ qua địa chỉ tunnel: trang Swagger của các endpoint dành cho khóa (`/docs`), và trang đăng nhập giao diện web bằng khóa (`/aevra-key-login/`). Trên chính máy chủ, cờ này cũng mở trang `/docs` chỉ đọc của toàn bộ API. Không cần hai thứ đó thì để tắt.

Khóa đi theo hai công tắc của chủ máy chủ ở **Cài đặt › Internet và tệp**: tắt "Cho Aevra ra mạng" thì khóa cũng không tìm web được (`503 internet_off`); tắt "Giữ tệp đã tải lên" thì tệp gửi bằng khóa chỉ dùng cho lượt đó. Khóa không đổi được hai công tắc này.

## 3. Gọi API

Trong các ví dụ: `AEVRA=http://127.0.0.1:7090/api/v1/harness` và `KEY` là khóa.

App ở mạng khác: dùng địa chỉ tunnel thay cho `127.0.0.1:7090`, xem [hướng dẫn cho máy ngoài mạng](AEVRA_API_KEYS_REMOTE_GUIDE.md). LLM thuần dạng OpenAI (`POST /v1/chat/completions`, chỉ stream, không tool) cũng mở cho khóa; cách gọi ở mục 3.9 của hướng dẫn đó.

### 3.1 Kiểm kết nối

```bash
curl -s -H "X-API-Key: $KEY" "$AEVRA/status"
```

Trả về khả năng hiện có của Aevra (model, tool, trí nhớ…).

### 3.2 Chat một lượt

Chat là **không trạng thái** phía server: mỗi lượt gửi toàn bộ hội thoại (`messages`), lượt cũ trước, lượt mới cuối.

```bash
curl -s "$AEVRA/chat" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Tóm tắt giúp tôi ý chính của Luật Đất đai 2024"}]}'
```

Trả về:

```json
{"result": {"choices": [{"message": {"content": "…"}, "finish_reason": "stop"}]}, "context": {"input_tokens": 1234}}
```

Trường tùy chọn của body:

| Trường | Ý nghĩa |
|---|---|
| `preset` | `fast`, `balanced` (mặc định, có suy luận), `deep`, `auto`, `unlimited` |
| `attachments` | tối đa 4 file đã trích ở mục 3.4: `{"name", "content", "file_id"}` |
| `conversation_id`, `turn_id` | UUID của app để đối chiếu log; không vào prompt |

### 3.3 Chat dạng stream (khuyên dùng cho UI)

```bash
curl -N "$AEVRA/chat/stream" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Xin chào"}]}'
```

Mỗi khung là một dòng `data: {...}` cách nhau bằng dòng trống:

- `data: {"choices":[{"delta":{"content":"…"}}]}`: một mẩu câu trả lời, nối lại theo thứ tự.
- `event: status`, `event: tool`, `event: artifact`, `event: context`, `event: notice`: trạng thái chờ hoặc đang suy nghĩ, tool đang chạy, tài liệu vừa tạo, mức dùng ngữ cảnh, thông báo. App có thể bỏ qua những loại không cần.
- `data: [DONE]`: câu trả lời đã hoàn chỉnh. Nếu kết nối đóng mà không có `[DONE]`, coi lượt đó là hỏng.

Dừng lượt đang chạy: đóng kết nối stream.

### 3.4 Gửi file

Gửi nội dung thô của file, tên file (mã hóa phần trăm) trong header `X-Aevra-Filename`:

```bash
curl -s "$AEVRA/attachments/extract" \
  -H "X-API-Key: $KEY" -H "X-Aevra-Filename: hop-dong.pdf" \
  -H "Content-Type: application/pdf" --data-binary @hop-dong.pdf
```

Kết quả có `name`, `content` (văn bản đã trích), `file_id`… Đưa `{"name", "content", "file_id"}` vào `attachments` của lượt chat. Danh sách và xóa: `GET $AEVRA/files`, `DELETE $AEVRA/files/<file_id>`.

### 3.5 Tài liệu Aevra tạo ra

Khi agent tạo tài liệu (stream có `event: artifact`): `GET $AEVRA/artifacts` để liệt kê, `GET $AEVRA/artifacts/<id>/content` để tải, `DELETE $AEVRA/artifacts/<id>` để xóa.

### 3.6 Trí nhớ

Trí nhớ thuộc riêng khóa: `GET $AEVRA/memory`, `POST $AEVRA/memory/entries` với `{"text": "…", "kind": "about_user"}`, `PATCH`/`DELETE $AEVRA/memory/entries/<id>`, `POST $AEVRA/memory/reset` (xóa hết).

### 3.7 Thẻ duyệt

Nếu một lượt cần người duyệt trước khi chạy hành động, stream báo việc đó. App hiển thị cho người dùng rồi gọi `GET $AEVRA/approvals/<id>` và `POST $AEVRA/approvals/<id>/decision`. Khóa chỉ duyệt được phiếu của chính nó.

## 4. Ví dụ mã

### Python (httpx)

```python
import json
import os

import httpx

AEVRA = "http://127.0.0.1:7090/api/v1/harness"
HEADERS = {"X-API-Key": os.environ["AEVRA_API_KEY"]}


def ask(messages):
    """Stream one turn and return the full answer text."""
    parts = []
    with httpx.stream(
        "POST", f"{AEVRA}/chat/stream", headers=HEADERS,
        json={"messages": messages}, timeout=None,
    ) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if line == "data: [DONE]":
                return "".join(parts)
            if line.startswith("data: "):
                frame = json.loads(line[6:])
                for choice in frame.get("choices", []):
                    parts.append(choice.get("delta", {}).get("content") or "")
    raise RuntimeError("turn_incomplete")


history = [{"role": "user", "content": "Xin chào, bạn là ai?"}]
answer = ask(history)
history.append({"role": "assistant", "content": answer})
```

### JavaScript (Node 18+, phía server)

```javascript
const AEVRA = "http://127.0.0.1:7090/api/v1/harness";
const headers = {
  "X-API-Key": process.env.AEVRA_API_KEY,
  "Content-Type": "application/json",
};

export async function ask(messages) {
  const response = await fetch(`${AEVRA}/chat`, {
    method: "POST",
    headers,
    body: JSON.stringify({ messages }),
  });
  if (!response.ok) {
    const body = await response.json();
    throw new Error(body.detail?.code ?? `http_${response.status}`);
  }
  const body = await response.json();
  return body.result.choices[0].message.content;
}
```

## 5. Lỗi

Lỗi có dạng `{"detail": {"code": "…"}}`. App nên xử lý theo `code`:

| HTTP | `code` | Nghĩa và cách xử lý |
|---|---|---|
| 401 | `api_key_invalid` | Khóa sai, đã thu hồi, hết hạn, hoặc gửi hai khóa. Xin khóa mới |
| 403 | `api_key_path_denied` | Endpoint không mở cho khóa (mục 6) |
| 403 | `api_key_browser_denied` | Request có `Origin`/`Cookie`: gọi từ backend, không từ trình duyệt |
| 429 | `api_key_rate_limited` | Quá số request/phút; chờ đúng `Retry-After` giây |
| 429 | `api_key_busy` | Đã đủ số lượt chat cùng lúc của khóa; chờ lượt trước xong |
| 503 | `api_keys_unavailable` | Kho khóa trên máy chủ đang lỗi; báo chủ máy chủ |
| 503 | `internet_off` | Chủ máy chủ đã tắt "Cho Aevra ra mạng"; chat vẫn dùng được, chỉ không tìm web |
| 413 / 415 / 422 | `request_limit`, `json_required`, lỗi kiểm dữ liệu | Body quá lớn, sai kiểu, sai trường |

Aevra chạy một model trên một GPU: lượt chat của mọi người dùng xếp hàng chung. Đặt timeout đủ dài (vài phút cho `deep`), và dùng stream để người dùng thấy tiến trình.

## 6. Những gì khóa không dùng được

Giao diện web, `/docs`, đổi stack, voice/micro, ghép thiết bị, skills, kế hoạch (plans), index RAG, tạo ảnh/video, MCP, connector Google, quản lý ngữ cảnh lưu trữ. Repo, thư mục và tài khoản Google của chủ máy chủ không bao giờ tới được qua khóa.

## 7. Bảo mật cho app

- Lưu khóa trong kho bí mật hoặc biến môi trường của server app; không commit, không gửi xuống trình duyệt hay app di động.
- Mỗi app (hoặc môi trường dev/prod) một khóa riêng để thu hồi riêng.
- Nghi lộ khóa: nhờ chủ máy chủ chạy `aevra keys rotate <id>`; dữ liệu giữ nguyên, khóa cũ hết hiệu lực ngay.
- Aevra ghi log id khóa, method và mã trạng thái; không ghi khóa, prompt hay câu trả lời.
