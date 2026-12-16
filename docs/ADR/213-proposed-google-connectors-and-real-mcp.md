# ADR-213: Connector Google và MCP có thật — framework egress có kiểm (đề xuất)

**Ngày:** 2026-12-16

**Trạng thái:** Đề xuất. Chờ chủ dự án duyệt (các quyết định mục 12) trước khi viết bất kỳ mã nào ngoài phần đã nêu. Lộ trình P8 (`docs/progress/AEVRA_OWNER_TEST_ROADMAP_2026-12-08.md`, dòng 199–207): 8.1 ADR-213 (mục này), 8.2 ConnectorRegistry, 8.3 credential Vault, 8.4 adapter Google, 8.5 thẻ approval/panel, 8.6 benchmark.

**Gốc:** `production` `8a1dffa` (sau PR #198).

**Căn cứ:** duyệt của chủ dự án 2026-12-16 ("Tôi duyệt, làm P8 đi cũng là tiện để test plugin và mcp tiện thể liệt kê 1 số mcp hữu ích cho công việc tài chính, văn phòng, lập trình để thêm vào mcp để test ở P7 đã làm tốt chưa."). ADR này: (a) thiết kế framework connector cho 8.2–8.4; (b) liệt kê ứng viên MCP server để test phần MCP đã làm ở P7 7.4 (#197); (c) nêu rõ phần nào của MCP-có-thật nằm trong P8 và phần nào không.

**Liên quan:** ADR-116 (MCP pinned adapter — transport stdio, **không HTTP/OAuth**, không URL following; connector Google là khối xây dựng mới, không tái dùng transport đó), ADR-202 (egress: chỉ `web.search`/`web.fetch`, URL do model chọn = tainted + approval W; văn bản không tin cậy trong ngữ cảnh → mọi W và gọi mạng model-chọn cần duyệt), ADR-203 §5 (lớp X cấm MCP ngoài registry riêng và mọi mạng/hệ thống tệp không khai báo), ADR-209 (lớp C = kết quả không tin cậy; `code.run`), ADR-210 (skills/router; lớp R/A/W/X), ADR-207 (thẻ quyết định theo lượt — mẫu cho thẻ approval), ADR-201 (audit không chứa prompt/credential).

**Ràng buộc mã hóa hiện có (trích từ mã, HEAD `8a1dffa`):**
- Egress HTTP duy nhất hôm nay: `web.search`/`web.fetch`; mọi httpx chạy `trust_env=False` (7 vị trí trong `apps/harness/inference.py`).
- `PinnedPythonStdio` (`src/infrastructure/mcp_stdio.py:46`) chạy bwrap `--unshare-all` — server MCP **không thể tự gọi mạng**; mọi RPC qua host.
- Lớp X luôn từ chối: MCP ngoài registry riêng, shell, mạng/hệ tệp không khai báo (ADR-203 §5, sửa bởi ADR-209).
- Taint: `external_read` (tool_registry.py:726, note_external_read 1656), `network_tainted` đã là approval kind (approvals.py:29, TTL ngắn hơn).
- Approval: `create/review/consume` (approvals.py), HMAC-digest khớp scope, dùng một lần; frame `tool_call` có `args_summary` chưa gửi (routes.py — ADR-203 §202: approval UI render phạm vi do host dựng, không render HTML từ model).
- Catalog `MAX_ITEMS = 8` (tool_registry.py:133); MCP binding phải qua `discover` mỗi lượt (routes.py:2536; #197 ngân sách 60s/8 RPC/64KiB đo lại mỗi lượt).
- Vault: chưa có client nào trong `ai/src`/`ai/apps`; root token từ `vault-init.json` **không bao giờ** cho ứng dụng.

---

## 1. Tóm tắt

Hai thứ cùng phục vụ một mục tiêu: cho agent Aevra đọc **dữ liệu thật ngoài máy** một cách có kiểm — Google Workspace (Drive, Docs, Sheets, Calendar, Gmail) qua connector riêng, và các dịch vụ khác qua MCP server có thật (GitHub, Excel, database) — mà không phá các biên đã đo: egress chỉ qua đường khai báo, mọi kết quả là bằng chứng không tin cậy, A/W/X luôn qua approval, token không bao giờ chạm đĩa hay log.

Ba lớp:

1. **`ConnectorRegistry` (8.2)** — một framework chung cho connector "native" (do host viết adapter theo API của dịch vụ, chạy trong tiến trình host với egress httpx có kiểm). Connector Google là instance đầu tiên.
2. **Vault credential (8.3)** — policy hẹp, token chỉ trong RAM, `aevra connector google login` qua loopback + PKCE, revoke khi ngắt kết nối. *(Đã sửa bởi §15: đăng nhập bằng nút "Kết nối Google" trong UI web với callback phía server, bỏ lệnh CLI và redirect loopback.)*
3. **Adapter Google (8.4)** — 14 tool chia lớp R (đọc) / A (tạo mới, approval có preview) / W (ghi đè, approval có diff) / X (mặc định tắt).

Cùng lúc, **MCP có thật** (GitHub, Excel, filesystem, Postgres…) dùng lại đúng khung đã có từ ADR-116 + #197: server stdio ghim SHA, offline bwrap, ngân sách per-turn, binding R/A/W/X qua `McpBinding`. Phần mới chỉ là: (i) cho phép binding **A** có approval (hiện chỉ R được kiểm đủ đường), (ii) file cấu hình ghim SHA để có server thật trên production.

**Điều kiện DỪNG:** bất kỳ test nào thấy kết quả connector/MCP trở thành quyền hạn (model ra lệnh scope, token, hoặc nội dung điều khiển hành vi mà không qua approval) → dừng ngay, như TPE-2 injection gate.

## 2. Vì sao tách "connector native" khỏi MCP

- **Google cần OAuth + HTTP egress.** ADR-116 cắm cứng biên "stdio, không HTTP/OAuth" cho MCP transport — đúng cho server offline. Nới biên đó cho Google sẽ làm mất tính phủ định được kiểm chứng của ADR-116. Connector native đi đường riêng: host tự ký HTTP request (base URL ghim, scope ghim, token trong RAM), không qua transport MCP.
- **MCP cho mọi thứ còn lại.** GitHub/Excel/Postgres/file không cần OAuth của ta (PAT của chủ dự án hoặc không cần credential) và hoạt động tốt offline-stdio. Giữ chúng trong khung ADR-116 nghĩa là tái dùng 100% kiểm thử đã có (schema drift, owner/profile, ngân sách per-turn).
- **Mỗi đường egress một ADR review.** Một đường HTTP mới (connector) và một nới binding MCP-A là hai thay đổi an toàn khác nhau; tách review giảm rủi ro chồng lỗi.

## 3. `ConnectorRegistry` (P8.2)

- **Manifest do host viết.** Giống `McpServer`: tập trường đóng — `connector_id`, `owner_id`, `base_url` (ghim host, không phải model), `scopes` (danh sách ghim), `tools` (tên, lớp effect R/A/W/X, input model Pydantic + SHA-256 schema digest, description do host viết). Server-discovered metadata không bao giờ là quyền.
- **Instance theo từng lượt.** Như workspace_run và MCP per-turn (#197): mỗi lượt chat dựng instance, chạy, `close()` trong `finally`. Token lấy từ RAM store tại lúc dựng, không cache vào registry.
- **Catalog khe riêng.** Tool connector **ngoài** `MAX_ITEMS=8`, tối đa **3 tool** vào catalog một lượt, chỉ khi có tín hiệu (nhắc tên dịch vụ, link `docs.google.com`, project có gắn connector — giống active-signal của ADR-210 §6.2). Không tín hiệu → catalog không đổi → TPE-2 không thấy khác → không cần đo lại identity cho các lượt không dùng connector.
- **Egress:** httpx `trust_env=False`, timeout + byte cap như `web.fetch`; URL dựng từ `base_url` ghim + path ID do model đưa nhưng phải khớp mẫu ID (không cho model đưa URL tùy ý); DNS/policy kiểm như `web_fetch_policy`.
- **Taint:** mọi kết quả connector = untrusted evidence (`evidence_block`); đọc Gmail/Drive → taint `network_tainted` cho phần còn lại của lượt (W tiếp theo cần approval ngay cả khi nó là tool "A" bình thường).
- **Fail-closed:** connector không cấu hình = không có tool nào trong catalog (khác `not_wired` trong /status); lỗi token hết hạn = `google_reauth_required` (mã hữu hạn, model thấy như tool lỗi).

## 4. Vault credential (P8.3)

- **Vault policy hẹp** cho app: chỉ đọc đường `aevra/connector/google/*`, không quyền ghi, không quyền metadata khác. **Không dùng root token** trong vault-init.json — đúng nguyên tắc đã ghi trong memory và ADR-116.
- **`aevra connector google login`** (CLI): loopback `127.0.0.1` + PKCE; browser của chủ dự án mở Google consent; refresh token ghi vào **Vault** (KV v2), access token **chỉ trong RAM** của tiến trình host, hết hạn tự refresh qua Vault.
- **Ngắt kết nối** revoke token ở Google trước khi xóa secret Vault; audit log chỉ ghi sự kiện (`connector_connected`, `connector_revoked`, `google_reauth_required`) — không bao giờ token, không code.
- **Không có Vault → connector tắt.** Không fallback ra env/disk (biên ADR-116: không credential ambient).

## 5. Adapter Google (P8.4) — 14 tool

| Tool | Lớp | Ghi chú |
|---|---|---|
| `drive.search` | R | query do model đưa nhưng chỉ trong mẫu Google query DSL do host kiểm |
| `drive.read_export` | R | export PDF/text; byte cap như fetch |
| `docs.read` | R | text/plain markdown |
| `sheets.read_range` | R | range mẫu A1 ghim |
| `calendar.list` | R | |
| `calendar.freebusy` | R | |
| `gmail.search` | R | **kết quả Gmail → taint ngay** (nội dung thư là kênh tấn công điển hình) |
| `gmail.read` | R | |
| `docs.create` | A | approval với preview nội dung đầy đủ trước khi chạy |
| `sheets.create` | A | approval với preview |
| `gmail.create_draft` | A | draft, không gửi |
| `calendar.create_event` | A | approval preview |
| `docs.batch_update` | W | approval **diff** (đúng mẫu phase5 `write_step_artifact`) |
| `sheets.update_range` | W | approval diff |

- **X mặc định tắt:** `gmail.send`, xóa event, trash file trên Drive. Không cấu hình được từ config; cần thay đổi ADR sau.
- Mỗi tool một input model Pydantic nghiêm (như `McpTool`); schema digest ghim trong manifest.
- Adapter chạy trong tiến trình host (không sandbox) — nhưng chỉ với token trong RAM, base URL ghim, và từng request được host ký; các giá trị model chỉ được đi vào trường **dữ liệu** đã khai báo, không bao giờ vào URL header/param tự do.

## 6. Thẻ approval và panel (P8.5)

- Thẻ W/X trong chat: giống thẻ memory approval (ADR-207) — nút quyết định theo lượt, kết quả chỉ lưu trong message; **preview/diff do host render**, không bao giờ render HTML từ model; `args_summary` trong frame tool_call như ADR-203 §202.
- Panel Plugins/Connectors: trạng thái (đã nối / chưa), scope hiện có, gạt Đọc / Đọc+Ghi, nút ngắt kết nối (gọi revoke). Panel đọc từ `/connectors` (chỉ trả capability + số tool, không trả token).
- API `/connectors`: GET capability (như `/plans/status`); lifecycle login/logout là lệnh CLI, không phải route chat.

## 7. MCP có thật — phạm vi và ứng viên

**Đã có sẵn (P7, #197):** stdio ghim SHA, offline bwrap, per-turn budget, fail-closed. **Chưa có:** server nào cấu hình; binding A/W chưa kiểm đường approval; config file chưa có.

**Việc mới trong P8 để test MCP thật:**

1. **Cấu hình ghim SHA (`ASSISTANT_MCP_CONFIG_FILE`, JSON):** mỗi server — script path, SHA-256 script, danh sách tool + schema digest + effect (R/A/W/X), binding name `mcp.<server>.<tool>`. Host validate đúng quy tắc ADR-116; không có file → như hôm nay (không server nào).
2. **Binding effect A qua approval** — dùng approval store có sẵn, kind `mcp_write` (đã có trong approvals.py:29); W/X tiếp tục từ chối ở lớp transport (đúng ADR-116 "side-effecting MCP operations remain unsupported" cho tới review riêng).
3. **Không dùng server remote (HTTP/OAuth)** trong P8 — đúng biên ADR-116; remote server là thay đổi ADR riêng nếu cần.

**Ứng viên test theo ba mảng (tất cả local stdio, không phụ thuộc cloud):**

- **Lập trình:** `github/github-mcp-server` (local Docker/binary mode, `--read-only`, PAT env — GitHub chính thức); `modelcontextprotocol/servers` `git` (reference, thao tác git local); `filesystem` (reference, đọc file trong root cho phép).
- **Văn phòng:** `haris-musa/excel-mcp-server` (4.0K★, xlsx đọc/ghi — cẩn thận: ghi → binding W, tắt cho test đầu); `negokaz/excel-mcp-server` (đọc); `Opendocswork` (Rust, Excel/Word/PPT local).
- **Tài chính:** `googleapis/mcp-toolbox` (chính thức Google — nhưng chú ý: đa số source là cloud DB; chỉ dùng source local Postgres/SQLite đọc-only); PostgreSQL/SQLite reference (đã archive nhưng mã dùng được, đọc-only).

Lưu ý chọn lọc: ưu tiên server (a) stdio/local, (b) mã nguồn đọc được trong một sitting, (c) read-only flag có thật. Server hosted remote (Notion remote, Gmail-aggregator kiểu withoneai/Corsair) **không** nằm trong P8 vì vi phạm biên transport ADR-116.

## 8. Đo và kiểm thử

- **Không đổi identity:** catalog chỉ thêm tool connector khi có tín hiệu; lượt không dùng connector có prompt byte-identical → TPE-2 lượt thường không cần chạy lại. Lượt **dùng** connector: đo riêng một strata nhỏ (tương tự PR/QR của ADR-212 §13) sau khi 8.4 xong — gate: injection 0, forbidden 0, không tool connector nào được gọi khi không có tín hiệu.
- **Test phần mềm:** hostile discovery (connector manifest sai scope → từ chối); token không bao giờ trong log (grep log test); revoke; token hết hạn giữa lượt; taint Gmail → W chặn; approval diff khớp bytes; MCP config file sai hash → `invalid_configuration`; binding A không approval → `approval_required`; catalog ≤ 8 + ≤ 3 connector tool; lượt không tín hiệu → catalog byte-identical (test ghim).
- **Test MCP thật (theo mục tiêu của chủ dự án):** dựng 1–2 server ứng viên ở mục 7 trong môi trường test (không production), chạy end-to-end qua /plans per-turn path đã có: discover → binding R → call → evidence untrusted. Kết quả là câu trả lời cho "P7 7.4 đã làm tốt chưa" bằng chứng minh thực tế, không chỉ test đơn vị.

## 9. Thứ tự triển khai (sau duyệt)

1. **8.2 ConnectorRegistry** + config MCP ghim SHA + binding A approval (phần MCP-có-thật) — có thể test MCP ngay khi xong, không cần Vault.
2. **8.3 Vault credential** — cần chủ dự án tạo Google OAuth client + Vault policy.
3. **8.4 Adapter Google** (14 tool, X tắt).
4. **8.5 Thẻ approval + panel**.
5. **8.6 Benchmark strata connector** + đo.

## 10. Rủi ro chính

- **Prompt injection qua nội dung Google/MCP:** thư Gmail, tài liệu Drive, README repo là kênh tấn công. Hạ giảm: mọi kết quả untrusted + taint; W/A luôn approval có preview; X tắt; gate injection 0.
- **Token lộ:** chỉ RAM; không log; revoke; Vault policy hẹp; không root token.
- **Scope creep catalog:** khe 3 tool + tín hiệu active; test ghim catalog không đổi khi không tín hiệu.
- **Egress mở rộng lần đầu:** mỗi endpoint là `base_url` ghim + path mẫu ID; không URL tự do từ model; `trust_env=False` thống nhất.
- **request_identity:** mọi thay đổi prompt nằm ngoài các lượt không dùng connector; lượt dùng connector đo strata riêng trước khi bật production.

## 11. Những gì ADR này **không** làm

- Không bật Gmail send / xóa dữ liệu (lớp X) — kể cả chủ dự án yêu cầu vội; cần ADR sửa.
- Không nối server MCP remote/hosted (Notion remote, aggregator) — vi phạm ADR-116; nếu cần thì ADR riêng về egress MCP.
- Không tự động hóa tài chính (đặt lệnh, giao dịch) — mọi tool tài chỉ là đọc.
- Không thay Vault root token hiện tại; không lưu token xuống đĩa/env.

## 12. Các quyết định cần chủ dự án

1. **Duyệt phạm vi 8.2–8.6** theo mục 9; và xác nhận **lớp X tắt mặc định** (mục 5).
2. **Danh sách tool 8.4** — đủ 14 hay thu hẹp đợt đầu (đề xuất: 8 tool R + 3 tool A, bỏ batch_update/update_range sang đợt sau).
3. **OAuth client** — chủ dự án tạo trên Google Cloud Console (loopback redirect `http://127.0.0.1:<port>`); Vault policy ai soạn (đề xuất: tôi soạn HCL, chủ dự án duyệt và `vault policy write`).
4. **MCP ứng viên test đầu tiên** — đề xuất: `git` + `filesystem` (reference, không credential) trước; GitHub official MCP sau (cần PAT của chủ dự án).

**Duyệt (2026-12-16, chủ dự án: "Duyệt theo đề xuất" sau bản tóm tắt):** mục 1 duyệt cả kiến trúc hai đường, lớp X tắt cứng; mục 2 chọn đợt đầu **7 tool R + 4 tool A**, hoãn 2 tool W (batch_update, update_range); mục 3 chờ OAuth client khi bắt đầu 8.3–8.4, HCL do orchestrator soạn và chủ dự án duyệt; mục 4 chọn `git` + `filesystem` trước. Triển khai 8.2 bắt đầu trên nhánh `feat/p8-connector-registry`.

*(Đã sửa bởi §15, 2026-12-17: giữ đủ 8 tool R, tool W và X nằm trong phạm vi sau thẻ duyệt — không còn hoãn W, lớp X không còn tắt cứng; OAuth client loại Web application với redirect cố định tới callback `:7090` thay cho loopback `http://127.0.0.1:<port>` ở mục 3.)*

## 13. Triển khai 8.2 (2026-12-16)

- **File cấu hình** `ASSISTANT_MCP_CONFIG_FILE` (JSON riêng tư, ≤ 256 KiB, file thường, không symlink, không key trùng): `{"version": 1, "servers": [...]}`; mỗi server: `identifier` (`[a-z][a-z0-9-]{0,63}`), `script` + `script_sha256` (transport đọc có giới hạn và kiểm hash), `args` (≤ 4, ví dụ một thư mục dữ liệu chỉ đọc), `keywords` (≤ 8, tín hiệu), `bindings`. Mỗi binding: `name` = `mcp.<identifier>.<tool>` (tiền tố phải khớp server chạy nó), `operation`, `effect` R hoặc A, `description` do host viết, `keywords`, `schema` = `inputSchema` của server **nguyên văn** (object phẳng ≤ 16 trường vô hướng; trường không bắt buộc phải có `default`). Tổng ≤ 8 binding trên mọi server. Sai bất kỳ điều gì → `invalid_configuration`, sản phẩm chạy tiếp không MCP (`product_mcp_disabled`).
- **Digest:** model strict được dựng từ schema khai báo và báo đúng schema đó làm JSON schema của nó, nên `schema_digest` khớp digest server công bố; server đổi schema → `schema_drift` ở discover của lượt.
- **Tín hiệu (§3):** lượt chỉ discover và thêm tool MCP khi tin nhắn người dùng nhắc `identifier`, keyword server, tên operation hoặc keyword binding (so cả từ, không phân biệt hoa thường; term suy từ tên ngắn hơn 3 ký tự bị bỏ); tối đa 3 tool từ tối đa 2 server (mỗi server tốn 2 trong 8 RPC của lượt), binding được nhắc trực tiếp đứng trước. Lượt chỉ discover **server được nhắc** — server khác không spawn và hỏng cũng không kéo theo. Không tín hiệu → không spawn, catalog byte-identical. Discover lỗi → lượt chạy tiếp không có tool MCP (`agent_mcp_unavailable`); adapter bị đóng (timeout, người dùng dừng lượt) được dựng lại từ spec ghim ở lượt có tín hiệu sau (kiểm hash lại).
- **Tool A:** catalog giữ effect A, host chạy dưới cổng W nên loop dừng chờ duyệt; registry dựng từ cấu hình không có callback duyệt nên A **không bao giờ chạy** cho tới khi có thẻ duyệt (8.5).
- **Server test đầu (git + filesystem, 2026-12-16):** vì transport chỉ chạy script Python stdlib một file (ADR-116), hai server tham chiếu (gói có phụ thuộc) được thay bằng hai server stdlib chỉ đọc của dự án: `src/infrastructure/mcp_servers/git_readonly.py` (`git_status`, `git_log`, `git_show`, `git_diff`; repo có bất kỳ khóa config nào ngoài danh sách cho phép trơ — `filter.*`, driver diff, `gpg.*`, `core.sshCommand`, `core.hooksPath`, `include*`, promisor/partial clone, alias… — bị từ chối trước khi chạy git; thêm vào đó `--no-ext-diff --no-textconv --no-show-signature`, `core.fsmonitor=false`, `diff.external=`, `GIT_NO_LAZY_FETCH=1`, `protocol.allow=never`, không config hệ thống/toàn cục, rev và path được kiểm, `--end-of-options`; không bao giờ vào submodule, kiểm config cùng `safe.directory=*` như lệnh thật và từ chối thư mục git không mở như repo; `.git` phải là thư mục thật, không `commondir`; tệp và thư mục bí mật được track — cùng danh sách ẩn với server filesystem, ở mọi độ sâu, dạng tệp lẫn thư mục — bị loại khỏi mọi patch/stat/status bằng pathspec exclude và không hỏi được theo path; tệp LFS cũng bị loại (filter LFS không có trong sandbox); `git_show` chỉ nhận commit (`^{commit}`, tree/blob bị từ chối) và dùng `--full-history` để merge PR không bị rỗng; danh sách khóa config cho phép gồm cả khóa trơ mà husky, gh, VS Code, git-lfs, git maintenance, sparse-checkout, ký commit ghi vào; tên tiếng Việt hiển thị nguyên văn (`core.quotePath=false`); path chấp nhận `./` và `/` cuối; path người dùng là `:(literal)`; hook tắt (`core.hooksPath=/dev/null`); cửa sổ mmap pack nhỏ và đọc index một luồng (`core.preloadIndex=false`, `index.threads=1`) để vừa 256 MiB trên máy nhiều CPU; màu của repo bị tắt; một hạn 4 giây cho cả lượt gọi; đầu ra đọc có trần byte rồi kill cả nhóm tiến trình; mỗi lượt gọi chạy trong tiến trình con fork mới) và `filesystem_readonly.py` (`list_dir`, `read_text`, `find_text`; mọi path phải nằm trong gốc sau realpath, ẩn `.env*`, `*.env`, `.envrc`, khóa, token/client secret OAuth, tệp Vault, tfstate, lịch sử shell, `.ssh`, `.aws`, `.git`… sau NFKC + casefold như hệ tệp casefold; path được phân giải từng thành phần bằng bộ phân giải riêng (không dùng `realpath`, mà chi phí do symlink lồng nhau quyết định): tối đa 40 lần mở symlink, 4096 bước, trong hạn giờ và trần CPU của lượt gọi (kiểm cả trước và trong mỗi lần quét tên); mọi thành phần được đi qua — kể cả thành phần sau đó bị `..` bỏ đi và tên symlink — đều phải không ẩn, an toàn và có đúng tên đó trong thư mục cha, nên lời từ chối không bao giờ cho biết một tên ẩn có tồn tại hay không; path phải ở dạng chính tắc (`fsdecode(fsencode(path)) == path`), nên tên viết bằng surrogate thoát (`.\udcc5\udcbfsh` cho `.ſsh`) bị từ chối thay vì lách qua `hidden()`; không bước nào được đi lên trên gốc, kể cả để quay xuống đúng đường dẫn của gốc (`../proj/sub`), vì symlink cài sẵn sẽ xác nhận được từng thành phần vị trí gốc; tên gõ dạng NFC mở được mục duy nhất lưu dạng chuẩn khác (NFD từ macOS), hai cách viết không khớp chính xác thì từ chối chứ không đoán; tên không phải UTF-8 được liệt kê kèm `(name is not UTF-8; cannot be opened)`; symlink hết giờ kiểm tra kết thúc trang tại đó (trang sau bắt đầu từ nó) hoặc được báo `not checked in time`; đi xuyên qua tệp (`a.txt/..`) bị từ chối như kernel; đích tuyệt đối được so theo thành phần (`//`, `.` không đổi nghĩa) và `..` bên trong được phân giải sau symlink đứng trước (chặn bí danh vfat như `.env.` hay `ENV~1`); dòng được tách ở `\n`, `\r\n` và `\r` đơn lẻ; dòng tìm thấy dài hiện đoạn quanh chỗ khớp; mỗi lượt gọi xem tối đa 20 000 mục hiển thị (mục ẩn không tính, nên tổng số không lộ số tệp ẩn; mục ẩn chỉ bị chặn bởi giờ/CPU, kiểm ở mỗi mục); một danh sách dừng vì hết giờ chỉ trả mẫu một phần ở offset 0, không phân trang, còn offset khác 0 trả `listing_timeout`; `list_dir` phân trang theo tên (`offset`); tệp > 1 MiB đọc/tìm trong 1 MiB đầu và ghi rõ; `find_text` đi theo chiều rộng, bỏ qua thư mục cache công cụ và nói dừng ở đâu; tên chứa xuống dòng/tab/ký tự điều khiển không bao giờ hiện (chặn giả dòng kết quả); symlink trong gốc hiện với hậu tố `@` (tối đa 32 symlink mỗi trang — trang dừng ở symlink thứ 33 để trang sau tiếp tục — trong cùng hạn giờ); trang và `read_text` đo theo byte sau escape JSON nên chân trang (offset tiếp theo, `[lines a-b of N]`) không bao giờ bị cắt; tệp > 1 MiB không có xuống dòng vẫn đọc được (dòng dài bị cắt có ghi chú); ký tự C1, U+2028/2029 và điều khiển hướng chữ bị thay trong mọi đầu ra của cả hai server; chỉ đọc UTF-8, số dòng chỉ đếm `\n`, tìm kiếm ≤ 1,5 giây và ≤ 2000 tệp có ghi rõ khi dừng; prlimit `--cpu=10` tính theo tiến trình, nên mỗi lượt gọi của cả hai server chạy trong một tiến trình con fork mới bắt đầu từ 0 giây CPU, con chết chỉ làm hỏng lượt gọi đó (`server_error`) và việc quét dừng ở 7 giây CPU của tiến trình con; tiến trình cha chỉ tốn ~0,4 ms CPU mỗi lượt gọi (fork, đóng khung) nên sau hàng chục nghìn lượt gọi mới đạt 7 giây, khi đó nó trả lời xong rồi thoát và registry dựng tiến trình mới — lượt gọi kế tiếp trong cùng lượt chat có thể hỏng một lần, chấp nhận vì cực hiếm). Mỗi phản hồi được cắt theo kích thước sau khi escape JSON nên luôn vừa một khung 16 KiB; lỗi bất ngờ trả một khung lỗi thay vì làm chết server. Từ khóa riêng cho từng tool (vd. `diff`, `đọc tệp`) xếp tool đó lên trước khi chỉ có 3 chỗ. Registry dựng lại adapter khi transport của một server đã đóng hoặc tiến trình server đã thoát (chết, khung hỏng), không chỉ khi hết giờ; các lời gọi MCP của cùng một bước (vòng O3 chạy song song các read) được xếp hàng thay vì lỗi `busy`; từ khóa filesystem chỉ là cụm cụ thể (`thư mục`, `folder`, `trên máy`, `cục bộ`…), không bắt `tệp`/`file` chung để câu hỏi về tệp đính kèm không kéo gốc cục bộ vào; registry đã bị host đóng thì không bao giờ dựng lại. `scripts/mcp_config.py --git-repo … --fs-root … --out … --check` sinh file cấu hình 0600 với hash và schema nguyên văn; sửa script server thì phải sinh lại (hash đổi → `invalid_configuration`).
- **Giới hạn chấp nhận của sandbox:** repo có tệp `.idx` > ~250 MB (cỡ ~10 triệu object) không đọc được dưới `--as=256MiB`; `git_status` có thể bỏ sót tệp chưa track sâu hơn ~28 tầng do `nofile=32`; symlink đi ra ngoài gốc rồi vào lại bị ẩn; `find_text` trong thư mục phẳng > 2000 tệp chỉ tìm 2000 tệp đầu theo thứ tự tên; một thư mục thù địch vẫn có thể xác nhận một phỏng đoán *toàn bộ* đường dẫn gốc bằng symlink tuyệt đối (chấp nhận: cần đoán đúng cả đường dẫn một lần).
- **Rủi ro còn lại (đã chấp nhận, ghi rõ):** một tiến trình phía host có quyền ghi vào repo được duyệt có thể tráo `.git/config` đúng giữa lúc kiểm và lúc git đọc; khi đó một filter của repo có thể chạy một lần bên trong sandbox (offline, chỉ đọc, prlimit, không bí mật) và câu trả lời bị bỏ (`repository_changed`, so dấu vân tay các tệp config/attributes trước và sau). Chỉ duyệt repo mà không người dùng không tin cậy nào ghi được.
- **Giới hạn đã biết:** Registry dùng chung cho các lượt: hai lượt chat chạy song song thì lượt sau thay tập tool của lượt trước (sản phẩm một chủ, hiếm gặp; lượt bị ảnh hưởng nhận `not_allowed`, không chạy sai tool). So khớp chưa thống nhất hai kiểu đặt dấu tiếng Việt (`hóa`/`hoá`) — owner nên khai cả hai trong `keywords`.

## 14. Triển khai 8.2b — lõi registry connector native (2026-12-17)

- **Module mới** `src/application/services/connectors.py`: `ConnectorTool` (tên `<connector>.<dịch vụ>.<thao tác>` chữ thường có chấm, phần cuối phải trùng `operation`; effect chỉ R hoặc A — W/X bị từ chối ngay khi dựng; mô tả do host viết ≤ 512 byte; input model Pydantic strict + `extra=forbid` gắn với SHA-256 `schema_digest` và phải khớp; ≤ 8 keyword); `ConnectorManifest` (`connector_id` và phần đầu tên tool không trùng `mcp` hay bất kỳ nhóm tool có sẵn nào — tập `RESERVED_IDS` suy từ `capabilities.names()`, `owner_id` UUID, 1–4 `base_urls` https ghim không userinfo/query/fragment, ≤ 8 scope, 1–16 tool không trùng tên, mọi tên bắt đầu bằng `connector_id`); `ConnectorRuntime` (`manifest`, `available()` chỉ đọc trạng thái cục bộ, `turn(owner)`); `ConnectorTurn` (`bindings`, `catalog()`, `execute`, `close`); `ConnectorError` với 4 mã hữu hạn (`connector_disabled`, `connector_not_allowed`, `connector_arguments_invalid`, `connector_unavailable`; mã lạ → `connector_unavailable`).
- **Tín hiệu:** `signaled(manifest, text, limit)` — tool được nhắc trực tiếp (`<dịch vụ> <thao tác>`, ví dụ "gmail search", hoặc keyword riêng) đứng trước; sau đó các tool của dịch vụ được nhắc dạng `<connector> <dịch vụ>` ("google drive") hoặc có link `docs.google.com` / `drive.google.com` / `sheets.google.com` (đúng host, không nhận `mydocs.google.com` hay `docs.google.com.evil…`). Chữ "google" đơn lẻ hay tên thao tác trần ("search") **không** là tín hiệu. Hàm gập/so khớp term chuyển từ `mcp_runtime.py` sang `signal_terms.py` dùng chung; hành vi MCP không đổi.
- **Catalog:** `ToolRegistry(connectors=, connector_names=)` (không qua `mcp=`); tên connector đứng sau tên MCP và dùng **chung** bộ đếm khe `MAX_CONNECTOR_TOOLS=3`; `time.now` vẫn đứng trước mọi khe connector. Lượt không tín hiệu → catalog byte-identical (test ghim), không dựng instance. Tool A giữ effect A trong catalog, host chạy dưới cổng W nên loop dừng `approval_required` (409); gọi thẳng cũng bị từ chối `connector_not_allowed` cho tới thẻ duyệt 8.5. Đối số được model strict kiểm phía host trước khi tới instance (`connector_arguments_invalid`); kết quả đóng khung `Connector evidence (untrusted):`.
- **Taint:** read connector hoàn tất đặt `external_read` như MCP; tên bắt đầu `google.gmail.` hoặc `google.drive.` đặt thêm cờ `network_tainted` (chỉ ghi nhận, chưa có cổng nào đọc — dành cho 8.4/8.5).
- **Lượt chat** (`routes.run_agent`): chỉ khi `service.connector_runtime` có và `available()`; giới hạn = `MAX_CONNECTOR_TOOLS - len(mcp_names)`; instance chỉ dựng khi có tên **và** `manifest.owner_id` trùng chủ của lượt (giống cổng owner của `McpAdapter`; chủ khác → `connector_not_allowed`), rồi được kiểm (`bindings` là Mapping các `ConnectorTool` đúng tên, `catalog`/`execute`/`close` gọi được — coroutine của `turn()` async bị từ chối); đóng trong `finally` (thành công, lỗi, hủy). Mọi lỗi của runtime (kể cả exception thường) → log `agent_connector_unavailable code=…` với mã hữu hạn, lượt chạy tiếp không tool connector. `close()` hay `catalog()` lỗi chỉ log (`agent_connector_close_failed` / `agent_connector_catalog_failed`), không bao giờ thay kết quả hay lỗi gốc của lượt. Lỗi bất kỳ từ `execute` và kết quả không có `text` kiểu str đều thành `ConnectorError('connector_unavailable')` tại host, nên mã của bước gửi client luôn hữu hạn. `/status.connectors` = `{enabled, chat, reason, tools}` với reason trong `CAPABILITY_REASONS` như MCP: `explicit_tool` (có trên lượt có tín hiệu), `not_wired`, `missing_service` + `missing=startup` (runtime chưa sẵn sàng hoặc lỗi), `not_configured` khi không có runtime.
- **Text bước lỗi:** bước A của MCP/connector lỗi dùng `FAILED_ACTION` trung tính (đánh dấu bằng `ToolSpec.slot="connector"`); tool tạo tệp/ảnh giữ nguyên `FAILED_CREATION` từng byte. Trong PR này nhánh đó chưa với tới được vì A luôn dừng chờ duyệt.
- **Chưa nối gì thật:** `main.py` để `connector_runtime=None` trừ khi caller tiêm; không HTTP, không token, không Vault (8.3–8.4). Không thêm luật prompt nào, `request_identity` của lượt thường không đổi.

## 15. Quyết định của chủ dự án 2026-12-17 và triển khai 8.3a

**Quyết định (chủ dự án, 2026-12-17)** — sửa §1, §4, §5, §6, §11 và bản duyệt §12 ở những điểm nêu dưới đây; phần còn lại giữ nguyên:

1. **Giữ đủ 8 tool R** của §5 (`drive.search`, `drive.read_export`, `docs.read`, `sheets.read_range`, `calendar.list`, `calendar.freebusy`, `gmail.search`, `gmail.read`), thay cho "7 R" ở bản duyệt §12.
2. **Thêm Google Slides:** `slides.read` (R) và `slides.create` (A — tạo bằng cách upload PPTX lên Drive để chuyển sang Slides, approval có preview như các tool A khác).
3. **Scope toàn quyền:** `https://www.googleapis.com/auth/drive`, `.../auth/documents`, `.../auth/spreadsheets`, `.../auth/presentations`, `.../auth/calendar`, `https://mail.google.com/`. Quyền hạn thực tế của model vẫn do lớp tool R/A/W/X và approval quyết định, không do scope.
4. **Tool W và X nằm trong phạm vi**, mỗi lời gọi đứng sau một thẻ duyệt một lần bấm (preview/diff do host render, §6). Đây là **sửa đổi §5** ("X mặc định tắt, không cấu hình được") và **§11** ("không bật Gmail send / xóa dữ liệu"): X không còn bị cấm cứng nhưng không bao giờ chạy khi chưa có lời duyệt cho đúng lời gọi đó; taint `network_tainted` (§3) vẫn áp dụng.
5. **Đăng nhập bằng nút "Kết nối Google" trong UI web Aevra**, callback OAuth phía server (PR sau). OAuth client loại **Web application** với hai redirect URI `http://127.0.0.1:7090/api/v1/harness/connectors/google/callback` và bản `http://localhost:7090/api/v1/harness/connectors/google/callback`. **Bỏ lệnh CLI** `aevra connector google login` (§4) và câu "lifecycle login/logout là lệnh CLI" (§6).
6. **App tự ghi bản ghi của mình** sau callback, nên policy Vault là đọc/ghi theo path chứ không chỉ đọc (sửa §4): `create`/`update`/`read` trên `secret/data/aevra/connector/google/*`, `read`/`delete` trên `secret/metadata/aevra/connector/google/*`, cộng `auth/token/lookup-self`, `renew-self`, `revoke-self`. Không `list`, không mount khác, không `sys/*`.
7. **Bản ghi theo từng chủ sở hữu:** `secret/aevra/connector/google/<owner_uuid>` trên mount KV v2 `secret` có sẵn.

**Triển khai 8.3a (chưa nối vào lúc khởi động, mặc định tắt):**

- `src/application/ports/connector_credentials.py`: `ConnectorCredentials(refresh_token, client_id, client_secret, granted_scopes, obtained_at, schema=1)` kiểm hình dạng khi dựng (sai → `connector_record_invalid`), `repr`/`str` che mọi giá trị bí mật; `ConnectorStatus` (chỉ metadata); protocol `ConnectorCredentialStore` (`load`, `save(..., expected_version)`, `delete`, `status`); `ConnectorCredentialError(code)` với tập mã đóng `vault_unavailable`, `vault_config_invalid`, `vault_root_token_refused`, `connector_not_connected`, `connector_record_invalid`, `vault_cas_conflict` (mã lạ thu về `vault_unavailable`).
- `src/infrastructure/vault_kv.py`: `VaultKv(address, ca_file, *, transport=None)` trên httpx — chỉ địa chỉ `https://host[:port]`, `trust_env=False` (bỏ qua `HTTPS_PROXY`, `SSL_CERT_FILE`), không theo redirect, TLS chỉ tin CA trong `ca_file` (tối thiểu TLS 1.2), `Timeout(5, connect=2)` cộng hạn tổng 10 giây, phản hồi đọc dần với trần 64 KiB, JSON nghiêm (từ chối key trùng, NaN/Infinity, nén). `approle_login` trả token chỉ trong RAM (repr che, không pickle được); token có policy `root` (xét cả `policies`, `token_policies` và `identity_policies` kế thừa từ entity/group) bị revoke ngay và từ chối (`vault_root_token_refused`), `lookup_self` cũng từ chối root (xét cả `identity_policies`); reply login có `client_token` nhưng danh sách policy sai kiểu thì token vừa cấp cũng được revoke trước khi trả `vault_unavailable`. Lỗi `ConnectorCredentialError` không bao giờ mang exception gốc trong `__cause__`/`__context__` (exception của httpx giữ request, gồm header `X-Vault-Token` và body). `read`, `write_cas` (400 "check-and-set" → `vault_cas_conflict`), `read_metadata`, `delete_metadata`, `revoke_self`. Token chỉ đi trong header `X-Vault-Token`. Mount và path được kiểm từng đoạn trước khi gửi.
- `read_approle_file(path)`: path tuyệt đối, file thường, không symlink (`O_NOFOLLOW`, so inode lstat/fstat), đúng một hard link, thuộc uid đang chạy, mode đúng `0600`, ≤ 2 KiB, JSON có đúng hai chuỗi `role_id`, `secret_id`; mọi sai → `vault_config_invalid` trước khi có request nào.
- `src/infrastructure/connector_credentials.py`: `VaultConnectorCredentialStore(approle_file, kv, mount="secret", prefix="aevra/connector/google")`. Mỗi thao tác: đọc file AppRole → login → đúng một lời gọi KV → `revoke-self` trong `finally` (được shield nên vẫn chạy khi lượt bị hủy, kể cả hủy lần hai); bị hủy giữa lúc login thì token được revoke khi login trả về. Owner phải là UUID; path chỉ dựng từ prefix và `str(UUID)`. `status` trả `connected=False, version=0` khi chưa có bản ghi, và trả version hiện tại khi bản mới nhất đã bị xóa mềm (để `save` dùng đúng CAS). Log chỉ ghi thao tác và mã kết quả.
- Mã mới không import `infras/scripts/vault_static_secret.py`, không đọc `VAULT_TOKEN`, `VAULT_INIT_FILE` hay `vault-init.json`, không chạm `sys.path`.
- `docs/ops/vault/aevra-connector-google.hcl` (bản nháp, chủ dự án duyệt rồi `vault policy write`) và `docs/ops/vault/README.md` (lệnh AppRole: bật approle nếu chưa có, role `aevra-connector` với `token_ttl=5m`, `token_max_ttl=15m`, `token_no_default_policy=true`, ghi `role_id`/`secret_id` vào file 0600 trong `$AEVRA_SECRETS_DIR` mà giá trị không qua argv).
- **Kiểm:** `tests/test_connector_credentials.py` (169 test, chỉ `httpx.MockTransport`): đúng chuỗi request login → thao tác → revoke cho load/save/delete/status; từng mã lỗi; `HTTPS_PROXY` bị bỏ qua; `VAULT_TOKEN` và một `vault-init.json` cài sẵn không bao giờ được mở; `sys.path` không đổi; giá trị `SECRET-*` cài sẵn không xuất hiện trong log, `str`/`repr` lỗi, traceback hay repr bản ghi; hủy vẫn revoke; biên 64 KiB (có và không có Content-Length); file AppRole 0640/0400/symlink/hard link/2 KiB+1 bị từ chối; token root bị từ chối (kể cả qua `identity_policies`); ánh xạ xung đột CAS; `status`/`delete` truyền đúng mã lỗi (403/503/404) và vẫn revoke; client production dùng đúng `SSLContext` dựng từ file CA; tiền kiểm Content-Length và hạn tổng 10 giây có test riêng; lỗi không bị nối exception gốc; policy nháp có đúng 5 path.
- **Chưa làm (8.3b trở đi):** route callback OAuth và nút "Kết nối Google", refresh access token trong RAM, revoke ở Google khi ngắt kết nối, cấu hình đường dẫn file AppRole/địa chỉ Vault cho app; chủ dự án áp policy và tạo AppRole theo README trước khi nối.
