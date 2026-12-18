# Dùng khóa `aevra-…` từ máy ngoài mạng (Cloudflare Quick Tunnel)

Tài liệu này dành cho app chạy ở mạng khác, không cài được Tailscale. Cách gọi API, dạng request và phản hồi, ví dụ mã và mã lỗi giữ nguyên như trong [hướng dẫn chính](AEVRA_API_KEYS_GUIDE.md). Chỉ khác **địa chỉ gốc** và một vài giới hạn của đường vào (ADR-229, Phụ lục 1).

## 1. Đường đi của một request

```
App (máy ngoài mạng)
  → https://<tên-ngẫu-nhiên>.trycloudflare.com      (Cloudflare, HTTPS)
  → container aevra-quick-tunnel trên máy chủ        (kết nối ra ngoài, không mở cổng router)
  → http://127.0.0.1:7090                            (Aevra)
```

Request đi qua tunnel mà **không có khóa** thì bị chặn hết (403): trang web, `/docs`, `/openapi.json`, mọi API. Có khóa thì chỉ tới được các endpoint trong allowlist của khóa.

## 2. Cho người viết app

### 2.1 Địa chỉ gốc

```
AEVRA=https://<tên-ngẫu-nhiên>.trycloudflare.com/api/v1/harness
```

Chủ máy chủ gửi địa chỉ hiện tại cùng với khóa, qua hai kênh riêng nếu được. **Địa chỉ có thể đổi** (mục 3.3), vì vậy:

- đặt địa chỉ gốc trong cấu hình hoặc biến môi trường, không viết cứng trong code;
- khi gặp lỗi kết nối hoặc DNS (không phân giải được tên, `530`, `1033`), báo chủ máy chủ để lấy địa chỉ mới. Khóa không đổi.

### 2.2 Gọi thử

```bash
curl -s -H "X-API-Key: $KEY" "$AEVRA/status"
curl -s "$AEVRA/chat" -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"preset":"fast","messages":[{"role":"user","content":"Xin chào"}]}'
```

Các lệnh khác (stream, gửi file, tài liệu, trí nhớ, thẻ duyệt) và ví dụ Python, Node: [hướng dẫn chính](AEVRA_API_KEYS_GUIDE.md), mục 3 và 4. Chỉ thay `AEVRA` bằng địa chỉ ở trên.

### 2.3 Giới hạn riêng của đường qua tunnel

| Giới hạn | Nghĩa với app |
|---|---|
| Cloudflare chờ phản hồi đầu tiên tối đa khoảng 100 giây | `/chat` với `deep` hoặc câu hỏi dài có thể bị Cloudflare cắt (lỗi `524`). Dùng `/chat/stream` cho lượt dài |
| Gọi từ backend, không từ trình duyệt | Request có `Origin` hoặc `Cookie` bị 403 `api_key_browser_denied`, như khi gọi trên máy chủ |
| Không có lớp chặn nào trước khóa | Khóa là lớp bảo vệ duy nhất trên Internet. Giữ khóa ở server app, không đưa xuống trình duyệt hay app di động |
| Quick Tunnel là dịch vụ thử nghiệm của Cloudflare | Không cam kết thời gian chạy. Viết app sao cho thử lại được và đọc địa chỉ gốc từ cấu hình |

Lỗi `403 tailnet_proxy_required` hoặc `403 proxy_key_required` nghĩa là request tới máy chủ **không kèm khóa**: kiểm header `X-API-Key` hoặc `Authorization: Bearer aevra-…`.

## 3. Cho chủ máy chủ

### 3.1 Điều kiện

- `common.env` có `ASSISTANT_API_KEYS=1` và `ASSISTANT_API_KEYS_FILE` (ADR-229 §7). App bản `c7a8710` trở lên, để request qua proxy không có khóa bị đóng kể cả khi cổng tailnet tắt.
- Có ít nhất một khóa: `uv run --no-sync aevra keys create --name <app>`.

### 3.2 Bật tunnel

```bash
docker run -d --name aevra-quick-tunnel --restart unless-stopped --network host \
  --log-opt max-size=5m --log-opt max-file=2 \
  cloudflare/cloudflared:2026.11.0 tunnel --no-autoupdate --url http://127.0.0.1:7090
```

Container tự chạy lại khi Docker khởi động lại hoặc máy khởi động lại (`unless-stopped`), nhưng **mỗi lần chạy lại sẽ nhận địa chỉ mới**.

### 3.3 Xem địa chỉ hiện tại

```bash
docker logs aevra-quick-tunnel 2>&1 | grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' | tail -1
```

Địa chỉ đổi khi container chạy lại: máy khởi động lại, Docker khởi động lại, `docker restart`, hoặc container bị lỗi. Restart stack Aevra (`aevra-stack down/up`) **không** làm đổi địa chỉ. Sau khi đổi, gửi địa chỉ mới cho app.

Tên mới có thể mất một lúc mới phân giải được. DNS cục bộ của máy chủ có thể nhớ kết quả "không tồn tại" lâu hơn DNS công khai. Muốn kiểm từ chính máy chủ thì phân giải qua `1.1.1.1`:

```bash
H=<tên>.trycloudflare.com; curl -s --resolve $H:443:$(dig +short $H @1.1.1.1 | head -1) -o /dev/null -w '%{http_code}\n' https://$H/
```

Kết quả `403` là đúng: không có khóa thì bị chặn.

### 3.4 Tắt

```bash
docker rm -f aevra-quick-tunnel
```

App ngoài mạng mất kết nối ngay. Khóa và dữ liệu của khóa giữ nguyên. Thu hồi một khóa (`aevra keys revoke <id>`) không cần tắt tunnel.

### 3.5 Lên đường vào ổn định sau này

Khi có tên miền trên Cloudflare, chuyển sang Cloudflare Tunnel có tên cùng Cloudflare Access service token (ADR-229 §6). Địa chỉ khi đó cố định, và có thêm một lớp chặn trước khóa. App chỉ cần đổi địa chỉ gốc.
