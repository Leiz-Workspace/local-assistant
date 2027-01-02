# ADR-229: Khóa `aevra-…` cho app bên ngoài dùng hệ thống Aevra qua API (cờ tắt mặc định)

**Ngày:** 2026-12-18

**Trạng thái (2027-01-01):** Đang chạy trên máy chủ từ 2026-12-18 (PR #263, #264). App ngoài vào qua Quick Tunnel (phụ lục 1).

**Trạng thái lúc đề xuất:** Đề xuất, mã đã hiện thực sau cờ `ASSISTANT_API_KEYS` (tắt mặc định). Chủ dự án yêu cầu làm ngay ("Cứ làm key và hướng dẫn sử dụng đi, tách ra thì sửa sau"). Chưa bật trên máy chủ, chưa có đường vào từ Internet.

**Gốc:** `production` `388b717`.

**Liên quan:** ADR-220 (truy cập qua tailnet, Phụ lục 1 cổng 7443), ADR-213 (connector Google, MCP gắn một chủ), ADR-207 (trí nhớ theo owner), AGENTS.md (audit không chứa prompt/credential).

---

## 1. Bối cảnh

Một app khác đã có UI riêng muốn dùng Aevra như một hệ thống (agent, trí nhớ, file, tài liệu), xác thực bằng một khóa giống `sk-ant-…` của Claude, ở đây là `aevra-…`. Máy chạy app không cùng mạng và không được cài Tailscale. Sau P9 chủ dự án sẽ tách Aevra thành bản public (đổi tên) và bản private chỉ mình dùng; khóa là lõi của bản public, nên làm trước rồi chỉnh khi tách.

Hiện trạng: route harness chỉ nhận bearer từ loopback (`require_local_client`) và mỗi bearer trong `ASSISTANT_AUTH_FILE` là một principal; chế độ tự vào UI (`ASSISTANT_WEB_AUTO_SESSION=1`) đòi đúng một principal, nên không thể thêm token cho app vào file đó.

## 2. Quyết định

### 2.1 Khóa và kho khóa

- Dạng khóa: `aevra-<id 12 hex>-<43 ký tự base64url>` (32 byte ngẫu nhiên từ CSPRNG). Phần id dùng cho log, liệt kê, thu hồi.
- Kho: file JSON riêng `ASSISTANT_API_KEYS_FILE` (đường dẫn tuyệt đối, mode đúng 0600, một link, không symlink, ≤ 256 KiB), `{"version": 1, "keys": [...]}`, tối đa 100 khóa. Mỗi bản ghi: `id`, `name`, `principal_id`, `token_sha256`, `created`, `expires` (hoặc null), `revoked`, `rate_per_minute` (1–600, mặc định 30), `concurrency` (1–8, mặc định 2). **Chỉ lưu bản băm**; khóa chỉ in ra một lần khi tạo.
- File được đọc lại khi đổi (inode, mtime, size), nên thu hồi có hiệu lực ở request kế tiếp, không cần restart. File hỏng lúc chạy → mọi request có khóa nhận 503 `api_keys_unavailable` (fail closed); file hỏng lúc khởi động → app dừng.
- Lệnh trên máy chủ: `aevra keys create --name <app> [--expires-days N] [--rate R] [--concurrency C]`, `aevra keys list [--json]`, `aevra keys revoke <id>`, `aevra keys rotate <id>` (khóa mới cùng principal và giới hạn, khóa cũ bị thu hồi ngay). Ghi file nguyên tử (file tạm 0600 + fsync + rename) trong thư mục 0700.

### 2.2 Danh tính và tách dữ liệu

- Mỗi khóa có **principal riêng** (UUID mới khi `create`; `rotate` giữ principal). Principal của khóa được đặt vào `request.state.ui_owner`, tức đúng đường mà UI dùng, nên mọi route chọn owner qua `owner_service` chỉ đọc/ghi dữ liệu của khóa đó: lịch sử chạy, trí nhớ, file, artifact, phiếu duyệt.
- Không đụng `ASSISTANT_AUTH_FILE`: chế độ tự vào UI của chủ dự án giữ nguyên.
- Tài nguyên gắn với chủ dự án không bao giờ tới khóa: MCP git/filesystem (registry gắn một owner; lượt của principal khác không gọi `begin_turn`, để không reset trạng thái lượt của chủ), workspace/AEVRA.md và planner (catalog theo owner), RAG namespace và Google connector (theo owner, khóa không có).

### 2.3 Allowlist endpoint (theo method)

Được phép, tất cả dưới `/api/v1/harness`: `GET /status`, `GET /models`, `POST /chat`, `POST /chat/stream`, `GET /approvals`, `GET /approvals/{id}`, `GET /approvals/{id}/events`, `POST /approvals/{id}/decision`, `GET /memory`, `GET /memory/changes`, `POST /memory/entries`, `PATCH|DELETE /memory/entries/{id}`, `POST /memory/reset`, `POST /memory/changes/{id}/undo`, `POST /memory/proposals/{id}/accept|reject`, `POST /attachments/extract`, `GET /files`, `GET|DELETE /files/{id}`, `GET /artifacts`, `GET|DELETE /artifacts/{id}`, `GET /artifacts/{id}/content`.

Mọi thứ khác → 403 `api_key_path_denied`, kể cả trang UI, `/docs`, `/openapi.json`, `/ui/*`, `/api/v1/*` ngoài harness, và trong harness: `stack/*`, `ui-pairings`, `voice/*`, `mcp/*`, `connectors/*`, `skills*`, `plans*`, `index*`, `generations*`, `context/*`, `instructions/migrate`, `prepare`, `release`, `route-hints`.

### 2.4 Cổng kiểm (middleware `browser_boundary`, chạy trước nhánh tailnet)

Chỉ khi cờ bật **và** request có `Authorization: Bearer aevra-…` hoặc `X-API-Key`:

1. Đúng một credential (một trong hai header, một lần) và đúng dạng → nếu không, 401 `api_key_invalid` (`WWW-Authenticate: Bearer`).
2. Có `Origin` hoặc `Cookie` → 403 `api_key_browser_denied`: khóa chỉ dùng từ server/backend của app, không từ trang web.
3. Tra id rồi so bản băm bằng `hmac.compare_digest`; không có, đã thu hồi hoặc hết hạn → 401 `api_key_invalid` (cùng một mã, không lộ khóa nào tồn tại).
4. Method + path ngoài allowlist → 403 `api_key_path_denied`.
5. Giới hạn tốc độ (cửa sổ trượt 60 giây theo khóa) → 429 `api_key_rate_limited` + `Retry-After`. Lượt dùng model (`/chat`, `/chat/stream`) chiếm một slot theo khóa tới khi phản hồi stream xong hoặc bị hủy → quá `concurrency` thì 429 `api_key_busy`.
6. Đặt `ui_owner` = principal của khóa, `api_key_id`; `HarnessRoute` bỏ kiểm loopback/bearer vì owner đã có (giống phiên UI). Giới hạn body, media JSON và audit của route giữ nguyên.

Khi cờ bật, request đi qua proxy (Host không phải loopback hoặc có header proxy/Tailscale) mà **không có khóa** và không được cổng tailnet (ADR-220) nhận thì bị 403 `proxy_key_required` ngay ở middleware, kể cả `/docs`, `/openapi.json`, trang UI và route bearer. Nhờ vậy một tunnel công khai đặt trước app chỉ mở đường cho khóa, dù cờ tailnet bật hay tắt (thêm ngày 2026-12-18, trước khi bật Quick Tunnel).

Cổng này không phụ thuộc đường vào (loopback trực tiếp, hay một connector tunnel trên chính máy mang header proxy và Host công khai): khóa là yếu tố xác thực. Request không có khóa đi đường cũ, không đổi từng byte (test).

Log: `harness_api_key_request key_id=… method=… status=…`, `harness_api_key_denied code=…`, `harness_api_keys_enabled keys=… active=…`. Không bao giờ ghi khóa, bản băm, prompt hay câu trả lời.

### 2.5 Preflight

`aevra-stack` kiểm: `api_keys_flag_invalid`; khi cờ là 1: `api_keys_file_missing|relative|permissions` (đúng 0600) và `api_keys_file_invalid` (khung ngoài sai). Mỗi refusal chỉ nêu tên khóa cấu hình. Test parity so bản sao này với app.

## 3. Phương án đã loại

- **Thêm token vào `ASSISTANT_AUTH_FILE`:** phá chế độ tự vào UI (đòi một principal) và không có tên, hạn, thu hồi, giới hạn.
- **Khóa dùng chung principal của chủ dự án:** app ngoài sẽ đọc được trí nhớ, file, lịch sử của chủ dự án; trái mục tiêu bản public.
- **Mở thêm API riêng kiểu OpenAI (`/v1/chat/completions`):** route stateless hiện có không đúng dạng OpenAI; để sau nếu app cần SDK OpenAI.
- **Funnel/mở cổng router:** xem mục 6.

## 4. Rủi ro

| Rủi ro | Giảm thiểu |
|---|---|
| Lộ khóa | Chỉ lưu băm; `rotate`/`revoke` có hiệu lực ngay; hạn dùng tùy chọn; principal riêng nên khóa lộ không chạm dữ liệu chủ dự án |
| App chiếm GPU (một slot, `--parallel 1`) | Giới hạn tốc độ và slot theo khóa; vẫn dùng chung hàng đợi CORE với chủ dự án |
| Prompt injection qua tool | Khóa không có MCP/workspace/Google; tool ghi vẫn cần thẻ duyệt (app tự duyệt qua `/approvals/{id}/decision` cho chính principal của nó) |
| Một route trong allowlist hóa ra không theo owner | Allowlist liệt kê từng route đã đọc mã (`owner_service`); test tách dữ liệu bằng trí nhớ; route mới không tự vào allowlist |
| Giới hạn chỉ trong một tiến trình | Đúng với một app process hiện nay; bản public nhiều tiến trình phải chuyển sang kho chung |

## 5. Hiện thực

- `apps/harness/api_keys.py` (mới): dạng khóa, kho, giới hạn, allowlist, `KeyAccess.admit`, `load`.
- `apps/harness/browser.py`: `key_boundary` trước nhánh tailnet, chỉ khi cờ bật và có khóa.
- `apps/harness/routes.py`: lượt của principal khác chủ MCP không chạm registry MCP.
- `apps/cli/keys.py` (mới) + `apps/cli/main.py`: `aevra keys …`.
- `scripts/aevra_stack.py`: `api_key_refusals`.
- `tests/test_harness_api_keys.py` (mới), hướng dẫn `docs/AEVRA_API_KEYS_GUIDE.md`, runbook, `stacks/common.env.example`, dev log.

## 6. Ngoài phạm vi / việc sau

- **Đường vào từ Internet:** đề xuất Cloudflare Tunnel (connector chạy trên máy, không mở cổng router) + Cloudflare Access service token làm lớp thứ hai trước khóa; cần chủ dự án có tên miền trên Cloudflare. Không dùng Funnel (không có lớp danh tính; 443/8443/10000 đã có chủ). Tới lúc đó app chỉ gọi được khi chạy trên chính máy chủ.
- Endpoint kiểu OpenAI, khóa có quyền chọn lọc (scope), quota theo ngày, tạo/thu hồi khóa từ UI.
- Khi tách public/private: kho khóa, giới hạn và allowlist chuyển sang bản public; bản private tắt cờ.

## 7. Bật (chủ dự án làm, sau khi duyệt)

1. `aevra keys create --name <app>` (mặc định ghi `~/.config/aevra/stacks/api-keys.json`, 0600); lưu khóa in ra vào kho bí mật của app.
2. `common.env`: `ASSISTANT_API_KEYS=1`, `ASSISTANT_API_KEYS_FILE=/home/<user>/.config/aevra/stacks/api-keys.json`.
3. `stacks/bin/aevra-stack preflight core --features` → không có `api_keys_*`; rồi `down core` và `up core --features`.
4. Kiểm: `curl -H "X-API-Key: $KEY" http://127.0.0.1:7090/api/v1/harness/status` → 200; không khóa → như cũ; `/api/v1/harness/stack/switch` với khóa → 403.

**Rollback:** `ASSISTANT_API_KEYS=0` (hoặc xóa hai dòng) rồi restart stack; hoặc chỉ `aevra keys revoke <id>` cho một khóa. Dữ liệu của principal khóa nằm trong kho harness như dữ liệu UI và không bị xóa khi tắt cờ.

## Phụ lục 1: đường vào tạm bằng Cloudflare Quick Tunnel (2026-12-18)

- **Quyết định:** chưa có tên miền, chủ dự án chọn Quick Tunnel (`*.trycloudflare.com`) cho app ở mạng khác. Đây là đường vào tạm, thay cho phương án Tunnel có tên cùng Access ở §6 cho tới khi có tên miền.
- **Cách chạy:** container `aevra-quick-tunnel` (`cloudflare/cloudflared:2026.11.0`, `--network host`, `--restart unless-stopped`) trỏ tới `http://127.0.0.1:7090`. Không nằm trong `aevra-stack`, nên restart stack không đổi địa chỉ.
- **Điều kiện an toàn:** bản vá #264, `proxy_key_required`. Khi khóa bật, request qua proxy không có khóa bị đóng ở middleware dù cổng tailnet bật hay tắt. Trên live cổng tailnet đang bật nên các request đó nhận `tailnet_proxy_required`.
- **Rủi ro chấp nhận:**
  - khóa là lớp bảo vệ duy nhất trên Internet, không có Access;
  - địa chỉ ngẫu nhiên, đổi khi container chạy lại;
  - Quick Tunnel không cam kết thời gian chạy;
  - Cloudflare chờ phản hồi đầu tiên khoảng 100 giây.
- **Đã kiểm qua tunnel thật (2026-12-18), với khóa tạm đã thu hồi và xóa:**
  - không khóa: `/`, `/docs`, `/openapi.json`, `status`, bearer giả đều 403;
  - có khóa: `status` và `chat` 200; stream nhận đủ khung tới `[DONE]`, giống hệt khi gọi thẳng vào máy;
  - `stack/switch` 403 `api_key_path_denied`; có `Origin` thì 403 `api_key_browser_denied`; khóa đã thu hồi thì 401.
- **Hướng dẫn:** `docs/AEVRA_API_KEYS_REMOTE_GUIDE.md`. **Rollback:** `docker rm -f aevra-quick-tunnel`.

## Phụ lục 2: thu hẹp allowlist (2026-12-18)

Khi viết hướng dẫn cho app ngoài mạng, mỗi endpoint đã được gọi thật qua tunnel. Bảy mục bị bỏ khỏi allowlist; giờ chúng trả 403 `api_key_path_denied`:

- **`POST /cancel`:** không có route chat nào ở đường này; `/cancel` thuộc voice (`/voice/cancel`). Đã trả 403 `unsupported_capability`. Dừng một lượt bằng cách đóng kết nối stream.
- **`GET|POST /runs`, `GET|DELETE /runs/{id}`:** run nền cần `workspace_id` của chủ, nên khóa không tạo được run nào, và danh sách luôn rỗng.
- **`GET /instructions`:** khóa không ghi được, nên kết quả luôn rỗng, mà phản hồi lại chứa đường dẫn tệp trên máy chủ (tên user, id principal).
- **`POST /memory/remember`:** đã ngừng dùng (410).

## Phụ lục 3: Swagger của bề mặt khóa qua proxy (2026-12-18, tạm thời)

- **Yêu cầu:** chủ dự án muốn xem `/docs` qua tunnel: "Giờ tạm thời cho phép đi, tách app ra thì điều chỉnh sau". Trước đó `/docs` chỉ mở trên loopback, và qua proxy bị đóng.
- **Quyết định:** cờ `ASSISTANT_API_KEYS_DOCS`, mặc định tắt, chỉ có tác dụng khi `ASSISTANT_API_KEYS=1`. Giá trị khác `1`, `0` hoặc rỗng làm app dừng khi khởi động; preflight báo `api_keys_docs_flag_invalid`. Khi cờ bật:
  - `GET /docs` và `GET /openapi.json` **đi qua proxy** (tunnel hoặc tailnet) được trả từ middleware, trước cổng tailnet và trước luật `proxy_key_required`;
  - nội dung là bản sao spec lọc xuống đúng allowlist của khóa (`api_keys.key_schema`): chỉ giữ các schema component được tham chiếu tới, và khai báo `X-API-Key` là cách xác thực duy nhất (`AevraKey`).
- **Giữ nguyên:**
  - Trang dùng lại Swagger chỉ đọc có sẵn: sandbox, `connect-src 'none'`, không có "Try it out". Luật từ chối `Origin` của khóa không đổi.
  - Mọi method và path khác qua proxy vẫn bị đóng.
  - `/docs` trên loopback (`ASSISTANT_API_DOCS`) vẫn hiện spec đầy đủ.
- **Rủi ro chấp nhận:** ai có địa chỉ tunnel đều đọc được danh sách endpoint của khóa, không cần khóa. Đó cũng chính là nội dung hướng dẫn mô tả; không lộ endpoint nào khác.
- **Kiểm:**
  - Test: spec qua proxy khớp đúng 25 quy tắc của allowlist, với cờ tailnet bật hoặc tắt; các path ẩn không xuất hiện; header CSP sandbox có mặt; cờ tắt thì vẫn đóng; method khác bị 403; cờ không có tác dụng khi khóa tắt; preflight khớp với app.
  - Kiểm đột biến: bỏ lọc, bỏ điều kiện "khóa phải bật", hoặc nới method đều làm test fail.
- **Rollback:** `ASSISTANT_API_KEYS_DOCS=0`, rồi restart stack.
- **Khi tách bản public:** chuyển trang này sang bản public, hoặc bỏ đi.

## Phụ lục 4: LLM thuần cho khóa và "Try it out" trên Swagger của tunnel (2026-12-18)

- **Yêu cầu:** chủ dự án chọn "Làm cả hai" sau hai câu hỏi: vì sao Swagger không có "Try it out", và dùng LLM thuần thì vào endpoint nào.
- **LLM thuần:**
  - `POST /v1/chat/completions` được mở cho khóa. Đây là route dạng OpenAI có sẵn của web UI:
    - chỉ stream, văn bản, không tool, `max_tokens` 512–16384 (nâng từ 4096 ngày 2026-12-23 để `deep` dùng được; `deep` cần tối thiểu 8704, `balanced` 1536, thiếu thì `422 invalid_output_budget`; từ 2026-12-24 áp dụng cho cả stream);
    - xếp hàng chung (admission), 120 giây mỗi lượt;
    - không agent, không trí nhớ.
  - Route này giữ một slot model của khóa cho tới khi stream kết thúc (`MODEL_PATHS`).
  - Nếu chế độ proxy llama đầy đủ (`Aevra_WEB_FULL_CORE`) bật, khóa bị 403 `api_key_path_denied`, vì chế độ đó chuyển tiếp tool và mọi trường.
  - SDK OpenAI dùng được: `base_url=<tunnel>/v1`, khóa đặt vào `api_key`.
- **Try it out:**
  - Khi `ASSISTANT_API_KEYS_DOCS=1`, trang Swagger qua proxy là trang riêng (`api_docs.key_docs_page`):
    - bật Try it out;
    - CSP `connect-src 'self'`, không framing;
    - hai file Swagger trên CDN bị ghim bằng SRI sha384, tính từ bản 5.17.14 trên jsDelivr.
  - Luật khóa từ chối trình duyệt có đúng một ngoại lệ, chỉ khi cờ docs bật: `Origin` phải bằng đúng `https://<Host>` mà proxy chuyển tới, và request không mang cookie phiên của Aevra. Cookie khác của trang, như `__cf_bm` của Cloudflare, được bỏ qua.
  - Đã kiểm: Quick Tunnel giữ nguyên `Host` công khai.
  - Mọi `Origin` khác vẫn bị 403 `api_key_browser_denied`: trang khác, `http://`, khác cổng, `null`, có cookie Aevra, hoặc có cookie mà không có `Origin`.
- **Rủi ro chấp nhận:**
  - Khóa được dán vào trang trong trình duyệt. Nếu CDN bị chiếm, SRI chặn file bị sửa; mất khóa thì đổi khóa (`rotate`).
  - Trang khác không gửi được `Origin` của tunnel, nên không lợi dụng được ngoại lệ này.
- **Kiểm:**
  - Test: LLM qua loopback và tunnel; lỗi `stream_required`, `browser_tools_not_supported`, `invalid_output_budget`; method khác 403; không có khóa thì `proxy_key_required`; full-core 403; ma trận `Origin` và cookie khi cờ docs tắt và bật.
  - Kiểm đột biến 5 trường hợp, đều bị test bắt: nhận mọi `Origin`, bỏ kiểm cookie Aevra, ngoại lệ không cần cờ docs, bỏ chặn full-core, LLM không giữ slot.
- **Rollback:** `ASSISTANT_API_KEYS_DOCS=0` tắt cả trang lẫn ngoại lệ `Origin`. Muốn đóng LLM thuần thì cần sửa allowlist.
- **Bổ sung sau khi owner dùng thử (cùng ngày):** trang Swagger được sửa để thử được ngay.
  - Endpoint chia 7 nhóm theo việc, theo thứ tự trong `DOCS_TAGS`.
  - Mọi body JSON có mẫu. `POST /attachments/extract` có body `application/octet-stream` (nút chọn file) và header bắt buộc `X-Aevra-Filename`.
  - Mỗi endpoint ghi rõ lỗi 401, 403 và 429.
  - Try it out mở sẵn. Ô chọn server lặp ở từng endpoint bị ẩn bằng CSS, vì mọi lời gọi đều tới chính địa chỉ của trang.
  - Chỉ đổi phần mô tả. Allowlist, middleware và CSP giữ nguyên.
- **`stream: false` (owner yêu cầu, cùng ngày):**
  - `POST /v1/chat/completions`: bỏ trống `stream`, hoặc `null`/`false`, thì trả một JSON `chat.completion` như OpenAI. Server gom các khung stream của model trong cùng admission và cùng hạn 120 giây. `stream` không phải boolean thì 422 `invalid_stream`; mã `stream_required` không còn.
  - Lượt hỏng ở chế độ này trả một lỗi duy nhất, không kèm phần câu dở: 502 `incomplete_completion`, 503 `inference_unavailable` hoặc mã binding, 504 `inference_timeout`. Lỗi 5xx có `type: server_error`.
  - Chat agent: `ChatInput` thêm `stream` (StrictBool, tùy chọn). `/chat/stream` nhận `false` thì trả JSON của `/chat`; `/chat` nhận `true` thì trả stream. Bỏ trống thì mỗi route giữ dạng của mình.
  - Web UI không đổi, vì UI luôn gửi `stream: true`.

## Phụ lục 5: phiên web khi bật khóa (2026-12-21, sửa 2026-12-25)

- Trình duyệt đi qua proxy (tailnet hoặc tunnel) đăng nhập bằng khóa ở `POST /ui/session/key`. Phiên gắn với digest của khóa, nên thu hồi hoặc đổi khóa là phiên đó hết hiệu lực.
- Web mở trên chính máy này (loopback) dùng phiên riêng, gắn với digest trong `ASSISTANT_AUTH_FILE`.
- **Lỗi đã sửa:** từ #284, khi bật khóa thì mọi phiên đều bị đối chiếu với kho khóa. Phiên loopback không có trong kho khóa nên bị 401 `ui_session_required`: tạo phiên trả 200 nhưng web vẫn báo "Chưa có phiên". Nay chỉ request qua proxy mới đối chiếu với kho khóa; request loopback đối chiếu với tệp xác thực như trước #284.
- Cookie loopback mang qua proxy vẫn bị từ chối. Test: `test_the_loopback_ui_keeps_its_session_with_keys_on`.
- **Lỗi đã sửa (2026-12-30):** phiên đăng nhập bằng khóa qua tunnel không bị kiểm tra đường dẫn, nên gọi được các chức năng chỉ dành cho chính máy chủ (đổi stack, tác vụ GPU, giọng nói) và proxy model đầy đủ. Nay tunnel dùng cùng luật đường dẫn với tailnet (`tailnet.remote_path`), từ chối bằng `tailnet_path_loopback_only`.
- **Lỗi đã sửa (2026-12-30):** sau khi app khởi động lại, trình duyệt còn cookie cũ bị 401 cả ở trang đăng nhập. Nay trang đăng nhập luôn mở được.

## Phụ lục 6: tìm web cho khóa (2026-12-28)

- **Yêu cầu:** chủ dự án muốn có endpoint tìm web để người khác nối vào.
- **Quyết định:** `POST /api/v1/harness/web/search`, body `{"query"}`, trả `{"query", "count", "results": [{"title", "url", "snippet"}]}`, tối đa 5 kết quả. Dùng lại đúng dịch vụ tìm web của chat (SearXNG: Yandex trước, Mwmbl dự phòng); không gọi model, không mở trang.
- **Không mở `POST /api/v1/web/search` có sẵn:** route đó gọi CORE để viết câu trả lời và chỉ nhận bearer của chủ từ loopback.
- **Giữ nguyên giới hạn của dịch vụ:** 4 lần mỗi phút cho mỗi principal, 16 lần cho cả máy chủ, mỗi lúc một lần tìm. Nới ra thì IP của máy chủ dễ bị Yandex chặn, và chat của chủ cũng mất tìm web.
- **Chờ lượt:** trước đây có lần tìm khác đang chạy là bị từ chối ngay. Nay route này và `/search` trong chat chờ tối đa 5 giây, để app ngoài không làm hỏng lần tìm của chủ. Route cũ vẫn từ chối ngay.
- **Rủi ro chấp nhận:** bốn principal cùng dùng hết 4 lần mỗi phút thì hết 16 lần chung, chủ phải chờ tới phút sau. Khi cấp nhiều khóa thì cần dành riêng một phần cho chủ.
- **Riêng tư:** log không ghi câu tìm; lỗi kiểm dữ liệu không trả lại nội dung đã gửi. Câu tìm được gửi tới Yandex hoặc Mwmbl, như khi chat tìm web.
- **Rollback:** bỏ dòng `/web/search` khỏi `ALLOWED`.

## Phụ lục 7: câu trả lời dài và mức suy nghĩ qua khóa (2027-01-02)

`/v1/chat/completions` giữ trần 256 KiB cho cả luồng, tức khoảng 1.000 token kể cả phần suy nghĩ. Câu trả lời dài hơn, và hầu hết câu ở mức `balanced` và `deep`, kết thúc bằng `inference_unavailable`. Trần nay tính theo số token được cấp, như đường của trang web; giới hạn 120 giây giữ nguyên. Thử trên app riêng với UNRESTRICTED: `fast` 4 giây, `balanced` 13 giây, `deep` 105 giây, bài viết 2.226 token 29 giây, cả bốn đều trọn vẹn.
