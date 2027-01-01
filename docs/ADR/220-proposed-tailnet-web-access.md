# ADR-220: Dùng web UI Aevra từ thiết bị khác qua Tailscale (tailnet-only, cờ tắt mặc định)

**Ngày:** 2026-12-17

**Trạng thái (2027-01-01):** Đang chạy trên máy chủ từ 2026-12-17, ở cổng riêng 7443 (phụ lục 1).

**Trạng thái lúc đề xuất:** Đã duyệt (chủ dự án, 2026-12-17). Mã hiện thực sau cờ `ASSISTANT_TAILNET_ACCESS` (tắt mặc định). Duyệt thiết kế không có nghĩa là đã bật: chưa chạy `tailscale serve`, chưa đổi `common.env`, chưa khởi động lại stack; việc bật theo mục 7 vẫn cần chủ dự án cho phép riêng.

**Gốc:** `production` `00ef747`.

**Liên quan:** ADR-201 (stack, `aevra-stack` preflight, `common.env`), ADR-201 S4 (voice trong trình duyệt, Permissions-Policy), ADR-213 (connector Google; callback OAuth dự kiến ở `/api/v1/harness/connectors/google/callback`), ADR-201 §6 và AGENTS.md (audit không chứa prompt/credential).

---

## 1. Bối cảnh và mục tiêu

Một tiến trình Aevra duy nhất nghe ở `127.0.0.1:7090` (uvicorn `host="127.0.0.1"`, `proxy_headers=False`, `apps/cli/main.py`), phục vụ desktop app, web UI và CLI. Biên giới trình duyệt hiện tại là `local_browser` (`apps/api/voice_routes.py`), áp ở middleware `browser_boundary` (`apps/harness/browser.py`):

- Host phải là loopback, peer phải là loopback, không có `forwarded` / `x-forwarded-for` / `x-forwarded-host` / `x-real-ip`.
- `Origin` (nếu có) phải bằng `request.base_url`; mutation cần thêm `X-Harness-UI: 1`.
- Route bearer (`/api/v1/...`) có `require_local_client` riêng: peer loopback, không `Origin`, không header proxy.

Chủ dự án muốn mở web UI từ điện thoại/laptop trong tailnet mà không phải SSH và gõ mật khẩu máy (cách cũ). Tailscale trên máy chủ: 1.106.6, MagicDNS + chứng chỉ HTTPS bật, operator là user (không cần sudo). Đã có một Funnel ở cổng 10000 chỉ cho `/github/webhook` của CI — **không được đụng**.

`tailscale serve` proxy tới `127.0.0.1:7090` với Host `<máy>.<tailnet>.ts.net` và thêm `X-Forwarded-For`, nên hôm nay mọi request qua serve nhận 403 `local_session_required`. Đó là đúng: không được nới biên giới cho ai ngoài tailnet.

**Mục tiêu:** một đường vào duy nhất, hẹp, có thể kiểm chứng, cho **trình duyệt của chủ dự án trong tailnet**, không làm thay đổi một byte hành vi loopback khi cờ tắt.

## 2. Quyết định

### 2.1 Phơi bày: chỉ `tailscale serve`, không bao giờ Funnel

- Lệnh duy nhất được phép: `tailscale serve --bg --https=<cổng> http://127.0.0.1:7090`, trên máy chủ này là cổng **7443** (Phụ lục 1: cổng 443 của IP tailnet đã thuộc Forgejo). Serve chỉ nghe trên địa chỉ tailnet; TLS do tailscaled kết thúc bằng chứng chỉ `*.ts.net`.
- **Không Funnel** cho cổng của Aevra hay 7090. Funnel 10000 (webhook CI) giữ nguyên, không sửa, không thêm path.
- App vẫn bind `127.0.0.1`; không đổi `host`, không bật `proxy_headers` của uvicorn. Vì vậy `request.client` luôn là peer TCP thật (tailscaled ở loopback) và scheme luôn `http`; app không bao giờ tin `X-Forwarded-*` để suy ra địa chỉ hay scheme.

### 2.2 Allowlist origin từ cấu hình, không tin Host

Ba khóa `common.env` (không bị `aevra-stack` khóa, nên đi thẳng vào unit của app):

| Khóa | Giá trị | Ghi chú |
|---|---|---|
| `ASSISTANT_TAILNET_ACCESS` | `1` bật; unset, rỗng, `0` tắt | giá trị khác → app dừng lúc start, preflight từ chối `tailnet_access_flag_invalid` |
| `ASSISTANT_PUBLIC_ORIGINS` | 1–4 origin, phân cách bằng dấu phẩy, ví dụ `https://<máy>.<tailnet>.ts.net` | bắt buộc khi cờ bật; mỗi origin phải đúng `https://<nhãn>.<nhãn>...ts.net[:cổng]`, chữ thường, cổng (nếu có) 1–65535 khác 443 và không có số 0 đầu (Phụ lục 1), không path, không user-info, không dấu chấm cuối, không trùng; sai → `tailnet_origins_invalid` |
| `ASSISTANT_TAILNET_LOGINS` | 1–8 login Tailscale, chữ thường, ví dụ `owner@github` | bắt buộc khi cờ bật; sai → `tailnet_logins_invalid` |

Fail-closed: cờ bật mà thiếu/sai một danh sách thì `register_browser` ném `RuntimeError` và app không start; `scripts/aevra_stack.py` (`tailnet_refusals`, gọi trong `app_value_refusals`) từ chối cùng giá trị ở mọi preflight và kiểm lại ngay trước khi start app. Lời từ chối chỉ nêu tên khóa, không nêu giá trị. Guard không import được mã app (chạy `-I`), nên quy tắc được chép lại và một test chéo (`test_preflight_mirrors_the_app_rules`) bắt hai bản lệch nhau.

Hậu tố `.ts.net` là cố ý: một tên miền khác nghĩa là một proxy khác Tailscale, cần ADR riêng.

### 2.3 Phân loại request: loopback giữ nguyên, mọi thứ khác qua cổng tailnet

Khi cờ bật, middleware phân loại trước mọi xử lý cũ (`tailnet.proxied`): request bị coi là "qua proxy" nếu Host không phải loopback (hoặc không parse được) **hoặc** mang bất kỳ header `forwarded`, `x-forwarded-*`, `x-real-ip`, `tailscale-*`. Request không qua proxy đi đúng nhánh cũ, từng dòng không đổi. Request qua proxy chỉ được xét bởi `tailnet.admit`, kể cả các path trước đây middleware bỏ qua (`/api/` ngoài harness, `/docs`, `/openapi`).

Khi cờ tắt, nhánh mới không bao giờ chạy.

### 2.4 Cổng vận chuyển (áp cho mọi path qua proxy)

Tất cả phải đúng, nếu không trả 403 với mã hữu hạn và không chạy route nào:

1. Đúng một `Host`, và Host nằm trong tập host suy ra từ `ASSISTANT_PUBLIC_ORIGINS` (so khớp chính xác, kể cả cổng; sai cổng, chữ hoa, tên lạ → `tailnet_origin_denied`).
2. Peer TCP là loopback (tailscaled chạy cục bộ). Peer tailnet đi thẳng tới cổng → `tailnet_proxy_required` (trên thực tế app chỉ bind loopback nên điều này là phòng thủ chiều sâu).
3. Đúng một `X-Forwarded-For`, là một địa chỉ trong `100.64.0.0/10` hoặc `fd7a:115c:a1e0::/48`; đúng một `X-Forwarded-Proto` bằng `https`; đúng một `X-Forwarded-Host` bằng Host; không có `Forwarded`, `X-Real-IP` → nếu sai: `tailnet_proxy_required`.
4. Không có `Tailscale-Funnel-Request` → nếu có: `tailnet_funnel_denied`.
5. Đúng một `Tailscale-User-Login`, và giá trị (hạ chữ thường) thuộc `ASSISTANT_TAILNET_LOGINS` → nếu không: `tailnet_identity_denied`.
6. `Origin` (nếu có, tối đa một) bằng đúng `https://<Host>`; `Sec-Fetch-Site` (nếu có) là `none` hoặc `same-origin` → nếu không: `tailnet_origin_denied`.

Sau cổng vận chuyển là allowlist path (mục 2.6). Mọi mutation (khác GET/HEAD) còn phải có `Origin == https://<Host>` (origin đã được allowlist) **và** `X-Harness-UI: 1`, nếu không `ui_csrf_required`. So sánh với origin trong allowlist chứ không với `request.base_url` (vốn là `http://...` vì serve kết thúc TLS).

### 2.5 Header danh tính Tailscale: tin được đến đâu

Theo mã tailscaled (`ipn/ipnlocal/serve.go`): serve **xóa** mọi `Tailscale-User-*`, `Tailscale-Funnel-Request` do client gửi, rồi chỉ đặt `Tailscale-User-Login/Name/Profile-Pic` cho peer tailnet là thiết bị của user (không đặt cho thiết bị gắn tag); traffic Funnel nhận `Tailscale-Funnel-Request: ?1` và không có login; `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto` được ghi đè (set, không append). Vì vậy:

- Header danh tính **chỉ tin khi đến từ tailscaled cục bộ**: điều kiện 2 (peer loopback) + 3 (dạng header serve đặt) + 4 + 5.
- Peer loopback không phân biệt được tailscaled với một tiến trình cục bộ khác. Một tiến trình cục bộ có thể giả mọi header trên. Điều này **không mở thêm quyền**: tiến trình cục bộ đã có thể gọi `/ui/session/bootstrap` từ loopback khi `ASSISTANT_WEB_AUTO_SESSION=1` (mặc định của stack) và nhận đúng phiên đó. Biên giới tin cậy "mọi tiến trình cục bộ của user" không đổi. Xác định chính xác tiến trình peer (map cổng nguồn → inode socket → PID tailscaled qua `/proc`) bị loại vì giòn và không thêm an toàn thật trong mô hình này.
- Một request Funnel lỡ trỏ vào 7090 (cấu hình sai sau này) vẫn bị từ chối hai lần: có `Tailscale-Funnel-Request` và không có login hợp lệ.
- Thiết bị gắn tag, user khác trong tailnet (thiết bị được share vào), và mọi login ngoài allowlist đều bị từ chối, kể cả khi đang cầm cookie hợp lệ: cổng vận chuyển chạy ở **mọi** request, nên cookie bị lộ một mình không đủ.

### 2.6 Những gì tailnet được chạm, những gì chỉ loopback

Được phép qua proxy (sau cổng vận chuyển):

| Loại | Path | Điều kiện thêm |
|---|---|---|
| Trang tĩnh | `/`, `/aevra-app/`, `/pair/`, `/harness-pair.js`, `/healthz`, `/aevra/brand.js`, `/aevra/brand.css`, `/aevra/manifest.webmanifest`, `/aevra/brand/*`, module shell đã liệt kê (`product_assets`) | chỉ GET/HEAD, không query; header bảo mật + CSP như cũ; `Permissions-Policy` luôn chặn microphone |
| Phiên | `POST /ui/session/bootstrap`, `POST /ui/pairings`, `POST /ui/logout` | CSRF same-origin như trên |
| API harness | `/api/v1/harness/*` | chỉ cuộc gọi trình duyệt: có `X-Harness-UI: 1`, **không** `Authorization`, cookie phiên hợp lệ (`BrowserSessions.actor`) |
| Callback Google (dự trữ P8) | `GET/HEAD /api/v1/harness/connectors/google/callback` | qua cổng vận chuyển (gồm login allowlist), được phép cross-site (`Sec-Fetch-Site: cross-site`) và có query; không cần cookie; middleware đặt `request.state.tailnet_origin` |

Chỉ loopback (qua proxy → 403 `tailnet_path_loopback_only` hoặc `ui_csrf_required` với bearer):

- `/docs`, `/openapi.json`, mọi `/api/v1/...` không thuộc harness (route bearer cũ), mọi request mang `Authorization`.
- `/api/v1/harness/stack/switch` (điều khiển cấp host), `/api/v1/harness/ui-pairings` (mint pairing bằng bearer), `/api/v1/harness/voice/*`, `/voice`, `/ui/voice/*`, `/api/v1/voice/*` (microphone và GPU chỉ trên máy chủ).
- Proxy tương thích của UI upstream: `/v1/*`, `/props`, `/models/*`, `/slots`, `/tools`, `/harness-bridge.js`; mọi path khác.

### 2.7 Xác thực trình duyệt không phải loopback

Tái dùng kho phiên có sẵn (`BrowserSessions`, cookie `assistant_harness_session`, HttpOnly, `SameSite=Strict`, 30 phút, chỉ trong RAM tiến trình). Hai đường lấy cookie:

1. **Bootstrap theo danh tính (đường chính, không cần mật khẩu):** `POST /ui/session/bootstrap` qua proxy, khi `ASSISTANT_WEB_AUTO_SESSION=1` và file principals có đúng một principal (đúng điều kiện cũ). Bằng chứng là cổng vận chuyển: tailscaled đã xác thực thiết bị và login nằm trong allowlist. UI hiện có (`api.js` `bootstrapSession`) tự gọi lại khi gặp 401, nên trên điện thoại trải nghiệm giống trên máy chủ. Nếu `ASSISTANT_WEB_AUTO_SESSION` không bật → 403 `auto_session_disabled` như cũ.
2. **Pairing (dự phòng):** `/pair/#<mã>` + `POST /ui/pairings` chạy qua proxy không đổi. Mã vẫn chỉ được mint bằng bearer từ loopback (`POST /api/v1/harness/ui-pairings`), sống 60 giây, dùng một lần. Phù hợp khi chủ dự án tắt auto-session.

Cookie đặt qua proxy có thêm `Secure` (trang được phục vụ qua https); `logout` xóa cookie với cùng thuộc tính. Cookie đặt ở loopback không đổi (không `Secure`), header `Set-Cookie` giữ nguyên từng byte. Host khác nhau nên trình duyệt không bao giờ gửi cookie loopback sang origin tailnet và ngược lại.

## 3. Phương án đã loại

- **Bind `0.0.0.0` / địa chỉ tailnet trực tiếp:** mất TLS (micro, cookie `Secure`, PWA cần secure context), mất header danh tính, phơi bày mọi route bearer cho tailnet. Loại.
- **Tin Host / bật `proxy_headers` của uvicorn:** Host và `X-Forwarded-*` là dữ liệu client điều khiển được nếu đường proxy đổi; allowlist cấu hình + peer loopback mới là căn cứ. Loại.
- **Funnel:** ra Internet công cộng. Loại tuyệt đối.
- **Chỉ pairing, không bootstrap theo danh tính:** buộc chủ dự án vào máy chủ (SSH, mật khẩu) để mint mã mỗi khi tiến trình khởi động lại — đúng điều cần tránh. Giữ làm dự phòng.
- **Mật khẩu riêng cho web UI:** thêm bí mật phải quản lý, trong khi Tailscale đã xác thực thiết bị + user. Loại.

## 4. Rủi ro

| Rủi ro | Giảm thiểu / chấp nhận |
|---|---|
| Thiết bị của chủ dự án trong tailnet bị chiếm → toàn quyền UI như chủ dự án | Chấp nhận (cùng mức với máy chủ); thu hồi bằng gỡ thiết bị khỏi tailnet hoặc bỏ login khỏi allowlist rồi restart; ACL Tailscale nên giới hạn ai tới được cổng serve của máy chủ |
| Tiến trình cục bộ giả header Tailscale | Không thêm quyền so với auto-session loopback hiện có (mục 2.5) |
| Hành vi serve khác mô tả (phiên bản tailscaled đổi) | Mục 7 bắt kiểm thực tế trước khi dùng: request giả `Tailscale-User-Login` từ thiết bị khác phải bị 403; cổng còn yêu cầu peer loopback + dạng XFF tailnet + https nên một sai lệch đơn lẻ không mở cửa |
| Ai đó lỡ bật Funnel cho 443 | Funnel request mang `Tailscale-Funnel-Request` và không có login → 403 ở mọi path; vẫn là cấu hình sai phải gỡ ngay |
| Chạy `tailscale serve` khi cờ **tắt** | UI trả 403 (an toàn); route bearer vốn từ chối `X-Forwarded-For` (`require_local_client`). Runbook dặn chỉ chạy serve sau khi bật cờ |
| CSRF từ trang khác trong tailnet | `SameSite=Strict` + `Origin` phải đúng origin allowlist + `X-Harness-UI` + `Sec-Fetch-Site` |
| Callback Google cần cross-site và không có cookie | Chỉ một path GET cố định; handler P8 **phải** kiểm `state` dùng một lần, gắn với phiên/login khởi tạo, hết hạn ngắn, + PKCE. Google có thể không nhận redirect URI `*.ts.net`; khi đó giữ đường loopback + PKCE của ADR-213 |
| Phiên trong RAM mất khi restart | UI tự bootstrap lại qua danh tính; không ảnh hưởng an toàn |
| Log lộ danh tính | Log chỉ ghi `kind`, `status`, `principal_id` và mã từ chối; không ghi login, IP tailnet, Host hay giá trị header (có test) |

## 5. Hiện thực

- `apps/harness/tailnet.py` (mới): `load` (đọc/kiểm cấu hình, fail-closed), `proxied` (phân loại), `admit` (cổng vận chuyển + allowlist path, trả `page|post|api|callback`).
- `apps/harness/browser.py`: `register_browser` đọc cấu hình một lần; `browser_boundary` gọi `tailnet_boundary` chỉ khi cờ bật và request qua proxy; `bootstrap_session` bỏ `local_browser` chỉ khi middleware đã admit request tailnet (`request.state.tailnet_origin`); `set_session_cookie(secure=...)`; `logout` xóa cookie `Secure` cho tailnet. Không đổi `local_browser`, nên route voice vẫn chỉ loopback.
- `scripts/aevra_stack.py`: `tailnet_refusals` trong `app_value_refusals` (preflight và kiểm muộn trước start).
- `stacks/common.env.example`, `docs/AEVRA_STACKS_RUNBOOK.md` §2.1 và bảng mã từ chối.
- Test: `tests/test_harness_tailnet.py` (cấu hình, byte-identical khi cờ tắt/bật với request loopback thường, header/Host/Origin/peer giả, Funnel, login lạ, path chỉ-loopback, bearer, CSRF, pairing qua proxy, callback), `tests/test_aevra_stack_guard.py` (preflight).

## 6. Ngoài phạm vi / việc để sau

- Voice qua tailnet (micro trên điện thoại): cần duyệt riêng về GPU/RAM và Permissions-Policy.
- Lệnh CLI in link pairing `https://<origin>/pair/#<mã>` cho trường hợp tắt auto-session.
- Handler callback Google thật (P8, ADR-213).
- Gắn phiên với origin đã tạo ra nó (phiên loopback không dùng được ở tailnet và ngược lại) — hiện trình duyệt đã tách theo host; gắn ở server là phòng thủ thêm.

## 7. Bật (chủ dự án làm, sau khi duyệt)

1. `common.env` (0600): thêm
   `ASSISTANT_TAILNET_ACCESS=1`, `ASSISTANT_PUBLIC_ORIGINS=https://<máy>.<tailnet>.ts.net:7443` (cổng của bước 4; đúng tên trong `tailscale status --json` → `Self.DNSName`, bỏ dấu chấm cuối), `ASSISTANT_TAILNET_LOGINS=<login>` (`tailscale whois <IP thiết bị>` → `UserProfile.LoginName`, viết thường).
2. `stacks/bin/aevra-stack preflight core` → không có `tailnet_*`.
3. `aevra-stack down core` rồi `up core` (theo quy trình đổi `common.env` của runbook).
4. `tailscale serve --bg --https=7443 http://127.0.0.1:7090`; `tailscale serve status` phải có thêm đúng `https://<máy>...:7443 (tailnet only)` → `http://127.0.0.1:7090`, và `tailscale funnel status` vẫn chỉ có cổng 10000 như trước.
5. Kiểm từ điện thoại: mở `https://<máy>.<tailnet>.ts.net:7443/` → UI vào thẳng, chat được.
6. Kiểm âm: từ thiết bị khác (hoặc thiết bị gắn tag) `curl -H 'Tailscale-User-Login: <login của chủ dự án>' https://<máy>.<tailnet>.ts.net:7443/` → 403 khi thiết bị đó không phải của login trong allowlist; `curl https://<máy>.<tailnet>.ts.net:7443/docs` từ thiết bị khác của chủ dự án → 403 `tailnet_path_loopback_only`.

Các bước 5–6 phải chạy từ **thiết bị khác**: trên chính máy chủ, request tới tên tailnet đi vào socket của kernel (ở đây là Caddy của Forgejo trên 443), không qua serve, nên không kiểm được gì.

**Rollback:** `tailscale serve --https=7443 off`; đặt `ASSISTANT_TAILNET_ACCESS=0` (hoặc xóa ba dòng) và restart stack. Không có dữ liệu nào được lưu.

---

## Phụ lục 1 (2026-12-17): cổng serve riêng 7443

**Phát hiện khi bật:** sau khi merge (#205) và bật cờ, `tailscale serve --bg --https=443` đã chạy được vài phút rồi bị tắt lại. Container `software-distribution-caddy-1` (Forgejo, dự án `self-software-distribution-platform`) đã publish `100.82.103.124:443` (và 8443–8445, 2222). Serve trên 443 có thể giành cổng đó với các peer tailnet và làm mất Forgejo (git remote, registry, release). Mục 7 ban đầu giả định 443 còn trống: sai.

**Quyết định (chủ dự án, 2026-12-17: "mở cổng riêng"):** giữ Forgejo trên 443; Aevra dùng `tailscale serve --bg --https=7443 http://127.0.0.1:7090`. Cổng 7443 không có socket nào trên IP tailnet.

**Đổi mã:** origin trong allowlist được có `:cổng` (1–65535, không số 0 đầu, khác 443 vì trình duyệt bỏ cổng mặc định khỏi `Origin`/`Host` nên `:443` sẽ không bao giờ khớp). Host, `X-Forwarded-Host` và `Origin` vẫn phải khớp chính xác origin trong allowlist, kể cả cổng. Không có quy tắc nào khác thay đổi. `scripts/aevra_stack.py` sao chép cùng quy tắc; test parity đã có bổ sung ca có cổng.

**Ảnh hưởng còn lại:** redirect URI Google (ADR-213) qua tailnet, nếu có, sẽ là `https://<máy>.<tailnet>.ts.net:7443/api/v1/harness/connectors/google/callback`.
