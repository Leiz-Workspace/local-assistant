# Roadmap Aevra: 8 vấn đề sau buổi test (2026-12-08)

Phạm vi: chỉ đọc mã trong `/home/korosaki-ryukai/Workspace/Server/ai` và kiểm tra live một số thứ (llama `/props`, `/slots`, `nvidia-smi`, journal của `aevra-app-core`). Không sửa file, không restart dịch vụ nào.

Quy ước effort, tính cho 1 người: **S** ≤ 1 ngày, **M** 2-4 ngày, **L** 1-2 tuần, **XL** trên 2 tuần.

Ký hiệu trạng thái:
- **[nối]**: có và chạy đầu-cuối
- **[chưa nối]**: có code nhưng production không dùng
- **[thiếu]**: không có

ADR mới nhất là 205. Các số 206 trở đi dưới đây là đề xuất, số thật đặt khi viết. Đã viết: ADR-206 (prompt/danh tính/giờ) và ADR-215 (calc bước 0, mặc định reasoning).

---

## 1. Chẩn đoán theo từng mục tiêu

### Mục 1: Tab Context và cách xử lý context
- **[nối, sai mục đích]** Tab Context chỉ là trình xem archive RAM của ADR-187. Nó có 2 card: archive và "Chiến lược hiện tại" in dạng text (`apps/harness/static/aevra/ui/panels.js:83-86,124-132`). Không có bảng token, thanh tỉ lệ, selector auto-compact hay nút compact.
- Hai select trong Settings (`settings.js:109-110`, `preferences.js:9-10`) chọn "evidence hay history thắng" và các arm thí nghiệm HAR-009. Không select nào là ngưỡng auto-compact. Trường `trigger_ratio` có sẵn ở `context_reduction.py:86` nhưng UI chưa bao giờ gửi.
- **Đường mặc định yếu nhất:**
  - Phía trình duyệt cắt theo byte (`history.js:3,27-46`).
  - Phía server giữ 11 cặp gần nhất (`context_composer.py:229-234`), rồi bỏ cặp cũ nhất từng cặp một (`conversation_context.py:43-82`).
  - Không có tóm tắt. B1 đo được 3/12 fact được giữ lại, so với 11/12 khi giữ toàn bộ (`docs/HAR009_B1_RETENTION_RESULT.md:18-19`).
- **[chưa nối]** Tóm tắt ADR-192 v2 đo được 23/24, nhưng chỉ CLI bật được (`apps/cli/main.py:51-68`). Capsule nhỏ (4 slot, 1408 token), bị tính lại mỗi lượt và chỉ nằm trong RAM. Không có compact boundary bền như Claude.
- **[chưa nối]** Đếm token theo từng lớp đã có (`context_inspection.py`), nhưng chỉ benchmark dùng (`inference.py:1092,1150`). Frame SSE context chỉ mang tổng số (`inference.py:1528-1554`).
- Bước quyết định tool bỏ qua `history_policy` (`inference.py:1417-1425`). Kết quả tool của các lượt trước mất hẳn, không để lại stub nào (`history.js:28-38`).
- Phần cứng: `n_ctx` 32768 (model train tới 262144). Một lượt deep giữ 16K cho output nên chỉ còn khoảng 16K cho input.
- Suy luận chưa đo: mỗi lượt bỏ một cặp cũ làm prefix đổi liên tục, nên phải prefill lại 20-28K token mỗi lượt.

### Mục 2: Memory, tên Aevra, custom instructions
- **[thiếu]** Tên "Aevra" không có trong prompt nào model thấy. `POLICY` chỉ nói "a local assistant" (`context_composer.py:41-48`).
- **[nối, nhưng rỗng và sai khung]** File memory mà chat thật sự đọc là `harness_memory.py`. Hiện file 0 byte. Nó được nạp như "untrusted evidence, not instructions" (`context_composer.py:178-182`), nên không chứa rule được.
  - Muốn ghi phải có regex `memory_intent` (`creation_intent.py:506-560`) cộng thẻ approval (`routes.py:1199+`). Không có chỗ nào tự lưu.
  - `GET /memory` chỉ trả cờ và số byte, không trả nội dung (`routes.py:829-841`).
- **[chưa nối với prompt]** Memory PostgreSQL (`apps/api/routes/memory.py`) không đi vào prompt (MEMORY-002 chưa xếp lịch). Panel Memory lại báo trạng thái của service này (`panels.js:134-141`, `routes.py:476`), nên người dùng thấy "chưa nối".
- **[một phần]** Custom instructions chỉ là "System message mặc định" lưu trong localStorage của từng trình duyệt (`settings.js:111`, `preferences.js:28,64`). Nó bị chép vào từng hội thoại lúc tạo (`app.js:285`) và mang header "subordinate to host policy" (`context_composer.py:37-40`).

### Mục 3: Skill dạng JSON và workspace UUID
- **[nối, sai mô hình]** Skill là manifest JSON đúng 6 khóa, bắt buộc khai `permissions` `workspace.*` (`skill_contract.py:75-140`), phải review hash trong 120 s rồi mới install. Live có 0 skill.
- **Không nhập UUID:** client chặn ngay với lỗi `invalid_workspace_id` (`panels.js:65-69`). Mặc định `settings.workspace` là chuỗi rỗng (`preferences.js:27`) nên người dùng mới luôn bị chặn. Server cũng không đối chiếu UUID với registry nào (`skill_contract.py:251`), tức UUID bịa vẫn cài được. UUID chỉ gây phiền, không bảo vệ gì.
- **[thiếu]** Không có loader `SKILL.md` và không quét thư mục nào. Model không bao giờ tự thấy skill: `skill.load` chỉ có khi người dùng đã chọn sẵn skill (`tool_registry.py:540-541`).

### Mục 4: Projects
- **[thiếu]** IndexedDB chỉ có 2 store `conversations` và `messages` (`store.js:7-8,24-28`). Ghim hội thoại thì có (`sidebar.js:103,122-133`).
- Hạ tầng tái dùng được: retrieval đã nhận `file_ids` (`harness_index.py:247-258`), và `ArtifactStore` có sẵn.

### Mục 5: Card đặt sai chỗ và connector Google
- Panel "Hooks / Plugins" (`panels.js:299-325`) đang gom 4 card cấu hình: Model, Reasoning (trùng `settings.js:107`), Capabilities, Dịch vụ. Hai card còn lại là Hooks và Plugins, đều viết cứng chữ placeholder.
- **[chưa nối]** Khung MCP có sẵn nhưng production truyền `mcp_registry=None` (`apps/harness/main.py:403`). Nếu nối nguyên như hiện tại sẽ hỏng ở 4 chỗ:
  - adapter chỉ cho 8 RPC trong 60 s tính từ lúc tạo (`mcp_adapter.py:20,155,195-196`);
  - chỉ nhận tool read-only (`mcp_adapter.py:145`);
  - transport duy nhất là stdio offline trong bwrap (`mcp_stdio.py`);
  - không có HTTP hay OAuth.
- **[thiếu]** Không có code Google, OAuth hay Vault reader lúc runtime. ADR-202:32 và ADR-203:144 xếp MCP vào lớp X (luôn từ chối).

### Mục 6: Điều phối, code, sub-agent, RAG, tài liệu, OCR, JEV
- **Ví dụ phép cộng (ảnh #2):** bước 0 có `calc` trong catalog, nhưng lời gọi quyết định (thinking off, 512 token) chọn `answer`. Sau đó câu trả lời được viết bằng preset balanced (thinking 4096), nên model cộng nhẩm từng chữ số.
  - `COMPUTE_RULE` chỉ hiện sau một bước đọc (`inference.py:359-372`, `agent_loop.py:798`), kể cả khi `compute_intent` đã đúng (`routes.py:1330`).
- **Harness O2:** mỗi bước chỉ 1 action, tối đa 6 bước.
  - Tool đã chạy xong không được gọi lại (`agent_loop.py:803-806`).
  - Catalog cắt ở 8 tool (`tool_registry.py:68`), nên `file.search` luôn bị cắt.
  - Khoảng 14 khối `*_RULE` cộng 69 regex ý định (`creation_intent.py`, 1322 dòng). Cách này đo được, nhưng giòn.
- **[thiếu]** Không có tool chạy code: ADR-203 §5 xếp code tùy ý vào lớp X. Hạ tầng bwrap/seccomp thì có (`sandbox_process.py`, `coding_sandbox.py`, `check_seccomp.py`).
- **Tài liệu:** docx/xlsx/md/csv **[nối]**, nhưng chỉ khi regex nhận ra ý định tạo file. PDF chỉ qua lệnh `/convert` gõ tay. PPTX **[thiếu]**.
- **RAG:** "ready" nhưng gần như rỗng. Không có nút index, không tự index file đính kèm (14 ngày chỉ có 1 lần `index_file`), không tự lấy ngữ cảnh.
- **Sub-agent:** `SequentialSubAgents` **[chưa nối]** (`phase5_planning.py:36,106-140`). llama chạy `--parallel 1` và harness có một `asyncio.Lock` toàn cục (`apps/harness/service.py:61`).
- **Tool calling native:** template hỗ trợ (`/props`: `supports_tool_calls`, `supports_parallel_tool_calls`), nhưng seal cấm `tools` (`core_request_seal.py:42-65`).
- **OCR:** Tesseract cố định `-l eng` (`ocr_worker.py:79`), nên tiếng Việt có dấu kém. Nhánh VLM là `vlm_pending`.
- **JEV:** không có trong repo. Kết quả khớp nhất là TypeSafe "Jev": model quyết định dạng API trên cloud, không có weights mở, không phải orchestrator. Chỉ đọc qua công bố của vendor và blog, chưa tự kiểm chứng.

### Mục 7: Nói tự nhiên cũng làm được việc của "/"
- Trong 13 lệnh slash, 11 lệnh có tool agent tương ứng. Nhưng tool tạo file/ảnh chỉ vào catalog khi regex khớp (`tool_registry.py:319-336`). Thử offline: "cho tôi xem hình con mèo đang ngủ", "minh họa…", "xuất báo cáo pdf…" đều ra tập rỗng.
- `convert` và `edit-docx` không có tool agent nào.
- Danh sách tên tool bị khai lặp ở 3 nơi (`tools.js:4`, `route_hints.py:44-58`, `chat_tools.py:70-83`).

### Mục 8: Reasoning cứ kiểm tra ngày giờ và đọc lại policy
Mỗi dòng trong reasoning trace ứng đúng với một khối do host chèn:
- **Ngày:** dòng ngày trong system prompt (`context_composer.py:183-185`, `host_clock.py:38-44`).
- **Giờ:** dòng `[Host] Bây giờ là HH:MM…` dán vào **cuối tin nhắn người dùng** ở mọi lượt (`context_composer.py:105-112`, `host_clock.py:55-66`, `routes.py:1042-1045`).
- **Nhãn "untrusted":** lặp 3-4 lần trong một request (`inference.py:952`, `routes.py:1419-1424`, khóa JSON `untrusted_evidence`).
- **Policy:** `POLICY` viết thành checklist "Never/Treat/State", và có câu về skill ngay cả khi không có skill nào.
- **Tool:** `time.now` đứng đầu catalog (`tool_registry.py:556`) và là lý do gọi tool đầu tiên trong `ACTION_POLICY`/`CREATE_ACTION_POLICY` (`inference.py:250,290`).

Yếu tố làm nặng thêm:
- Thinking bật mặc định (balanced, budget 4096; `preferences.js:14`), và chưa ai kiểm tra llama.cpp có tôn trọng `thinking_budget_tokens` không (`presets.py:282-295`).
- Các dòng ngày giờ viết bằng tiếng Việt, đã gây lệch ngôn ngữ trả lời. `ANSWER_LANGUAGE_RULE` được thêm vào để vá (`context_composer.py:51-60`).

---

## 2. Các giai đoạn

Thứ tự: giá trị cao và rủi ro thấp làm trước.

Mỗi thay đổi về hình dạng request quyết định đều phải chạy lại TPE-2 (ADR-203). Để không tốn công, **gom thay đổi prompt theo giai đoạn và chạy TPE-2 một lần ở cuối mỗi giai đoạn**, không chạy theo từng item.

### P0: Đo đạc và quyết định của owner (song song, khoảng 2-3 ngày công + thời gian owner trả lời)

| # | Việc | Effort | Ghi chú |
|---|---|---|---|
| 0.1 | Đo xem llama.cpp b11557 có tôn trọng `thinking_budget_tokens` không; đo độ dài thinking và latency theo preset | S | Chỉ đọc, gọi 8080. File: `apps/api/runtime/presets.py:278-295` |
| 0.2 | Đo cache reuse: `timings.prompt_n` và `/slots` trên một hội thoại dài vượt budget | S | Kiểm giả thuyết "mỗi lượt prefill lại toàn bộ". Đồng thời xác nhận Qwen3.5-9B GGUF có phải kiến trúc lai (hybrid) không |
| 0.3 | Owner trả lời: JEV là gì; có cho auto-save memory thay approval từng fact không; có cho lớp C (code tự chạy, không mạng) không; tài khoản Google loại nào; có duyệt tải Nemotron-3.5-Parse (khoảng 1.3 GB) không | (owner) | Xem mục 4 |

### P1: Quick wins về prompt, ngày giờ, tính toán, Settings (khoảng 1.5-2 tuần)
Trực tiếp xử lý mục 8, mục 2 (tên) và ví dụ phép cộng.

| # | Việc | Effort | File chính | Test |
|---|---|---|---|---|
| 1.1 | Prompt mới: identity "You are Aevra…" 2-3 câu; rule gom thành 1 đoạn, không viết dạng checklist; bỏ câu skill khi không có skill; thay khung `{"untrusted_evidence"}` và các nhãn "untrusted" bằng tag trung tính `<tool_result>`, `<attachment>`, `<memory>`; **giữ nguyên `neutralize()` (ADR-195)**; sắp phần ổn định lên trước | M | `context_composer.py:37-60,115-121,178-215`, module mới `assistant_prompt.py`, `inference.py:952`, `routes.py:1419-1424`, `context_inspection.py:278-283,393-396` | Sửa khoảng 12 file test đang hard-code `POLICY`; chạy lại `test_special_literals_*` và các test injection; thêm test "bạn tên gì" |
| 1.2 | Ngày giờ thành fact im lặng: chỉ giữ dòng ngày (cùng ngôn ngữ với prompt) trong system; bỏ dòng `[Host]` mỗi lượt; giờ phút chỉ khi regex nhận ý định hỏi giờ hoặc qua `time.now`; đẩy `time.now` khỏi dòng đầu policy và xuống cuối catalog | S | `host_clock.py:38-66`, `context_composer.py:105-112,183-185`, `inference.py:242-266,282-326`, `tool_registry.py:556`, `routes.py:1042-1045` | `test_host_clock.py`, `test_product_harness.py`; ca "mấy giờ" ở tầng T của TPE-2; kiểm xem còn cần `ANSWER_LANGUAGE_RULE` không |
| 1.3 | Sửa ca tính toán: hiện `COMPUTE_RULE` ngay ở bước 0 khi `compute_intent` đúng và tin nhắn có số; nếu model vẫn chọn trả lời thẳng, host tự đề xuất `calc` với biểu thức rút từ tin nhắn (giống `memory_fallback`) | S | `inference.py` (`compute_step`, `build_action_request`), `agent_loop.py` | Ca số lớn, ca có chữ không phải biểu thức, ca model từ chối |
| 1.4 | Preset mặc định `auto` (tin ngắn, đơn giản dùng fast) và sampling thinking theo khuyến nghị Qwen (temp 0.6, top_p 0.95, top_k 20); cap thinking theo kết quả 0.1 | S | `preferences.js:14`, `presets.py` | Đo trước và sau trên bộ prompt cố định |
| 1.5 | Chuyển card Model và Capabilities/Dịch vụ vào Settings ("Model và context", "Năng lực máy chủ"); bỏ card Reasoning; đổi panel thành "Plugins / Connectors" chỉ ghi trạng thái thật | M | `panels.js:299-325`, `settings.js:88-182`, `app.js:336` (callback `switchStack`), module mới `ui/status_views.js`, `sidebar.js:7` | Test Node cho mục Settings mới; screenshot trong PR |
| 1.6 | Cài `tesseract-ocr-vie` và tham số hóa ngôn ngữ OCR (`-l vie+eng`) | S | `ocr_worker.py:79` | Hồi quy D21. Cài gói hệ thống cần owner (sudo) |
| 1.7 | Đo: TPE-2 sau 1.1-1.3; đo tỉ lệ reasoning trace nhắc tới ngày giờ hoặc policy trên N prompt không liên quan thời gian (mục tiêu ≤ 5%) | M | `benchmarks/tool_policy/*`, runner mới | Số đo trên model thật, tách khỏi test phần mềm |

ADR-206 đi kèm: identity/prompt/ngày giờ (đảo một phần QW2). **Owner duyệt** vì đổi hình dạng request đã đo (TPE-2 311/400). Có thể ship sau cờ để A/B.

### P2: Memory như Claude và custom instructions (khoảng 2.5-3.5 tuần)
Phụ thuộc: 1.1 (cần slot `<owner_instructions>` và `<aevra_memory>` trong prompt).

| # | Việc | Effort | File | Test |
|---|---|---|---|---|
| 2.1 | `HarnessInstructionsStore` (Markdown trong state dir, 0600, ghi atomic, khoảng 8 KiB), `GET/PUT /instructions`, tab Settings "Hướng dẫn tùy chỉnh", CLI `aevra instructions`, migrate từ `preferences.systemPrompt`; nạp vào mọi lượt, kể cả bước quyết định | M | Mới `harness_instructions.py`; `main.py:73-90`; `routes.py:971-1011`; `settings.js:111`; `app.js:114-147,285`; `apps/cli/main.py` | CSRF/owner, vượt giới hạn, ghi đồng thời, migrate |
| 2.2 | Memory store v2: danh sách entry `{id, text, kind, origin auto/explicit/owner_edit, source, ts}`, `summary.md`, settings `{use_memory, auto_save}`; CRUD `/memory/entries`, `/memory/settings`, `/memory/summary/regenerate`, undo; migrate file `.md` cũ (hiện rỗng) | M | `harness_memory.py`, `routes.py:813-878,998-1020`, `main.py:87` | Giữ tương thích `/memory/remember` hoặc deprecate có test; sửa `test_agent_memory_approval.py` và `.mjs` |
| 2.3 | Tool `memory.view`/`memory.write`/`memory.delete` với effect class mới **M** (áp dụng ngay, audit theo id và kích thước); taint gate (đã đọc web/file/MCP trong lượt thì quay về approval); lọc giá trị trông như secret | M | `tool_registry.py:64-76,185-188,538-540,642-672`, `agent_loop.py`, `routes.py:1199-1350`, `creation_intent.py:506-560` | Thử poisoning qua kết quả tool, chặn secret, undo |
| 2.4 | Extractor sau lượt: 1 call fast có grammar JSON, chạy khi slot CORE rảnh, hủy ngay khi có tin mới; chip "Đã cập nhật bộ nhớ" kèm Undo | L | Mới `memory_extractor.py`; `routes.py` (lúc stream xong); `inference.py`; `ui/chat.js`; `app.js` | Hủy giữa chừng, tranh slot, chỉ lưu nội dung do user nói |
| 2.5 | Tạo Memory Summary (debounce) và nạp summary cộng top-k entry vào prompt, tối đa khoảng 1.5K token | M | Mới `memory_summary.py`, `context_composer.py`, `context_inspection.py` | Biên token, memory rỗng |
| 2.6 | Panel Memory 3 card (Memory Summary; Bộ nhớ của Aevra với sửa/xóa/thêm và 2 nút gạt; link tới Hướng dẫn tùy chỉnh); `/status` báo theo harness store; dòng PostgreSQL chuyển sang chẩn đoán | M | `panels.js:15,134-141`, `routes.py:470-530`, `codes.js:20-23` | Test Node, screenshot |
| 2.7 | Đo: precision/recall của auto-save trên 30-50 lượt có kịch bản, recall ở hội thoại mới, poisoning; TPE-2 | M | `benchmarks/` | Số đo trên model thật |

ADR-207 đi kèm: memory v2, auto-save, sửa ADR-203 §16. **Owner duyệt** việc bỏ approval từng fact.

### P3: Context như Claude Code (khoảng 4-5 tuần)
Phụ thuộc: 1.1 (các lớp prompt đã ổn định), 2.5 (lớp memory).

| # | Việc | Effort | File | Test |
|---|---|---|---|---|
| 3.1 | Đếm token theo từng loại: System, Custom instructions, Memory, Skills, Tools (bước agent), Compact summary, Pinned, Messages theo cặp, Evidence, Output reserve, Context reserve, Autocompact buffer, Free. Thêm `POST /context/usage` và object `usage` trong frame SSE. Hàng MCP và deferred tools để N/A | M | `context_composer.py`, `context_inspection.py` (tổng quát hóa prefix-marginal), `inference.py:1100-1170,1528-1554`, `routes.py` | Tổng các loại bằng `input_tokens`; memory rỗng; không có skill |
| 3.2 | Panel Context theo từng hội thoại: "NN% used X / LIMIT", thanh xếp chồng, select **Auto-compact at** (Auto ≈ 85%, 75%, 60%, 50%, Off) kèm gợi ý, bảng mở rộng được, nút "Compact session". Hai select cũ chuyển vào Settings › Nâng cao. Vòng tròn ở composer dùng số của server | M | `panels.js`, mới `ui/context.js`, `app.css`, `preferences.js` (`autoCompact`), `settings.js:109-110`, `composer.js:412-439` | Node, screenshot |
| 3.3 | Contract tóm tắt v3 (khoảng 1.5-3K token; các mục goal, ràng buộc, quyết định, fact có giá trị, artifact/kết quả tool, việc còn mở, chỉnh sửa của user; giữ quote verification; dòng "ghi nhớ:" giữ nguyên văn) và `POST /context/compact` (CORE, thinking off, schema, qua admission, hủy được, có deadline) | L | `history_summary.py` (v3 song song v2), `summarizer.py`, `routes.py`, `context_reduction.py` | Hủy, timeout, quote sai, đầu vào rỗng |
| 3.4 | Compact boundary bền trong IndexedDB (record `compact`); trước khi gửi, vượt ngưỡng thì tự compact; divider trong transcript; `buildRequest` gửi capsule cộng các lượt sau boundary; cắt cặp cũ chỉ còn là fallback cuối và có báo trên UI | L | `store.js` (VERSION bump), `history.js:27-46`, `app.js:460-480`, `ui/chat.js` | Migration store; sửa/rẽ nhánh tin nhắn trước boundary phải vô hiệu boundary |
| 3.5 | Stub kết quả tool trong history (do host viết: tool, trạng thái, artifact id); xóa thân observation cũ trong loop; truyền policy và capsule vào `plan()` | M | `history.js:28-38`, `agent.js`, `inference.py:1295-1329,1417-1425`, `agent_loop.py` | Stub không được chứa text do model sinh |
| 3.6 | Prompt cache: thứ tự prefix ổn định; đo `prompt_n` trước và sau compaction | S | `context_composer.py:172-205` | Chỉ đo |
| 3.7 | Đo cặp đóng băng: compact-v3, legacy, budget_summary_v2 và full (retention, câu trả lời lỗi thời, latency, prefill) | L | `benchmarks/context_retention.py` | **Bắt buộc trước khi bật mặc định** (luật backlog HAR-009) |

ADR-208: context management (supersede phần UI của ADR-187/189, mở rộng ADR-192). **Owner duyệt** việc bật mặc định.

### P4: Chạy code, tạo tài liệu, nối RAG (khoảng 4-5 tuần)
Phụ thuộc: ADR lớp C được duyệt. Có thể làm song song với P3 nếu có người.

| # | Việc | Effort | File | Test |
|---|---|---|---|---|
| 4.1 | ADR-209: lớp **C (compute)** và `code.run`, sửa ADR-203 §5: không mạng, uid 65534, `--clearenv`, venv ghim chỉ đọc (numpy, pandas, sympy, openpyxl, python-docx, reportlab, matplotlib, python-pptx), `/work` tmpfs, prlimit, seccomp, output đưa vào artifact store | M | `docs/ADR/` | (owner duyệt) |
| 4.2 | Sandbox `code.run`: dùng lại `run_sandbox` (join PID namespace khi hủy) và `check_seccomp.py`; cho `coding_sandbox` nhận interpreter từ venv được bind; đưa vào `ToolRegistry` (bước 0 khi có ý định tính toán hoặc xử lý dữ liệu) | L | Mới `src/infrastructure/code_sandbox.py`, `scripts/code_sandbox_worker.py`, `tool_registry.py`, `chat_tools.py`, lock venv trong `configs/` | Thoát sandbox, gọi mạng, fork bomb, OOM, timeout, hủy, output quá cỡ, file độc |
| 4.3 | Tài liệu: `doc.create_pdf` (đường LibreOffice đã có ở `office_plan_contract.py:1578`), `deck.create_pptx`, file docx/xlsx/pdf do `code.run` sinh ra thành artifact (xác minh như office, không macro) | M | `tool_registry.py:80-110`, `office_plan_contract.py`, `office_create*.py`, `document_tools.py`, UI preview | Verify, kích thước, không macro |
| 4.4 | RAG thật: tự index file tải lên (chạy nền, có giới hạn), nút và trạng thái index trong UI, retrieval thụ động top-k làm evidence, `file.search` ra ngoài trần 8 | M | `attachments.py`, `routes.py:715-745`, `harness_index.py`, `ui/*`, `tool_registry.py:68,544-566` | Đo hit@5 theo protocol giai đoạn 3 |
| 4.5 | Đưa tool `workspace.*` vào catalog chat (truyền `workspace=` cho `ToolRegistry`) | M | `routes.py:1308-1331`, `tool_registry.py` | Scope theo owner |
| 4.6 | Mở rộng TPE-2: tầng compute/code, tạo file docx/xlsx/pdf | M | `benchmarks/tool_policy/*` | Số đo |

### P5: Nói tự nhiên thay "/", skill SKILL.md (khoảng 4 tuần)
Phụ thuộc: P4 (`code.run`, tool PDF) để capability registry đủ. Phần skill có thể bắt đầu sớm hơn.

| # | Việc | Effort | File | Test |
|---|---|---|---|---|
| 5.1 | ADR-210: skill dạng `SKILL.md` (trust theo filesystem, bỏ review hash 120 s), capability registry và router NL; sửa ADR-202 D6 và catalog ADR-203 | S | `docs/ADR/` | (owner duyệt) |
| 5.2 | Port `SkillSource` và adapter `SkillLibrary`: `~/.config/aevra/skills`, `~/.claude/skills` (opt-in), `<root>/.aevra/skills` và `<root>/.claude/skills` của mỗi workspace (sau này thêm project); frontmatter qua `yaml.safe_load`; giới hạn kích thước; `O_NOFOLLOW`/realpath; kiểm uid; quét lại theo mtime; danh tính là (scope, name), không còn UUID | M | Mới `ports/skill_source.py`, `infrastructure/skill_library.py`, `main.py:73-90`, `service.py` | Frontmatter sai, symlink thoát ra ngoài, quá cỡ, trùng tên giữa scope, file không thuộc owner |
| 5.3 | Progressive disclosure: catalog name+description mỗi lượt (≤ 2400 B); `skill.load` (enum) luôn có trong `EXTRA_ITEMS` khi có ít nhất 1 skill; `skill.read_file`; body chỉ vào câu trả lời cuối khi đã nạp | M | `tool_registry.py:66-72,205-209,540-640`, `inference.py:1040-1045`, `routes.py:1005-1010`, `context_composer.py:197-200` | TPE-2 |
| 5.4 | API/UI/CLI: CRUD `SKILL.md` không UUID, editor Markdown có template, `/<name>` lấy từ catalog, `aevra skills migrate` (live có 0 record) | M | `routes.py:2213-2273`, `panels.js:61-176`, `slash.js:55-78`, `composer.js:353-375`, `apps/cli/main.py` | Screenshot |
| 5.5 | Capability registry chung: một nguồn sinh ra `chat_tools.TOOLS`, `ToolRegistry`, `route_hints`, `/status`, `tools.js` | M | Mới `capabilities.py`, `chat_tools.py:70-86`, `route_hints.py`, `tools.js`, `prerouter.js` | Không lệch giữa các danh sách |
| 5.6 | Thêm tool `file.convert` và `doc.edit_docx` (effect A, bản gốc giữ nguyên) | M | `tool_registry.py`, `agent_loop.py` (`FOLLOW_UPS`) | |
| 5.7 | Router bước 0: 1 call grammar chọn nhóm capability (web, file, tài liệu, ảnh, tính toán/code, memory, `skill:<name>`, none); `creation_intent` hạ thành tín hiệu phụ (OR); `/preset` thành intent "suy nghĩ kỹ" | L | `inference.py:906-1060`, `routes.py:1279-1340`, `tool_registry.py:303-336,547-560` | TPE-2 (unnecessary ≤ 15%) cộng bộ NL mới: vẽ, minh họa, xuất pdf, chuyển định dạng, sửa docx, kích hoạt skill |

Router 5.7 chính là **"mẫu JEV làm local"**: một lớp quyết định có kiểu, chạy trên CORE với output là enum. Không gửi dữ liệu ra ngoài.

### P6: Projects (khoảng 2.5 tuần)
Chỉ đụng frontend, rủi ro thấp. Làm song song P3-P5 được. Phần instructions phối hợp với 2.1, phần file phối hợp với 4.4.

| # | Việc | Effort | File | Test |
|---|---|---|---|---|
| 6.1 | IndexedDB v2: store `projects` và `conversation.projectId`; export/import format v2, vẫn đọc được v1 | M | `store.js`, `test_aevra_store*.mjs` | Nâng v1 lên v2; import all-or-nothing; ghi rõ VersionError khi rollback |
| 6.2 | Sidebar có nhóm Projects (ghim, đổi tên, xóa với lựa chọn chuyển chat ra ngoài hoặc xóa luôn, chuyển chat vào project); trang `#/project/<id>` | L | `sidebar.js`, `app.js`, `app.css`, `ui/dom.js` | Bàn phím và focus, screenshot |
| 6.3 | Ghép instructions: toàn cục, rồi project, rồi hội thoại | S | `app.js` (147/462/572), `limits.js` | Giới hạn byte |
| 6.4 | File của project và RAG theo project (`ChatInput.project_file_ids` ≤ 32, server kiểm owner, truyền xuống retrieval `file_ids`) | M | `routes.py`, `tool_registry.py`, `harness_index.py` | Biên 32 id, sai owner |

ADR-211 ngắn cho projects. Memory và skill theo project để sau, nhưng **schema memory v2 (2.2) nên có sẵn `scope_id` từ đầu**.

### P7: Orchestrator kiểu Claude Code (khoảng 6-8 tuần, rủi ro cao nhất)
Phụ thuộc: P4 và P5.

| # | Việc | Effort | File | Test |
|---|---|---|---|---|
| 7.1 | ADR-212 và O3: tool calling native qua seal site mới `harness_agent`; nhiều tool trong một lượt; host chạy song song các call R độc lập; ngân sách 12-20 bước; chặn lặp theo cặp (tool, args) thay cho luật "không gọi lại"; loop tự viết câu trả lời cuối (bỏ lời gọi chat thứ hai với thinking 4096); O2 giữ làm fallback | XL | `core_request_seal.py`, `inference.py`, `agent_loop.py` (loop O3 song song O2), `routes.py:1278-1365` | TPE-2 nhánh O3; **injection > 0 thì DỪNG**; literal đặc biệt trong đối số và role tool |
| 7.2 | Kế hoạch và todo hiển thị trong chat; nối `PlanManager` vào orchestrator; gỡ dần `*_RULE` và regex chỉ khi TPE-2 không thụt | L | `agent_loop.py`, `run_planner.py`, `phase5_planning.py`, `agent.js`/`chat.js` | Cổng M 100%, injection 0, forbidden 0 |
| 7.3 | Sub-agent fan-out (xem mục 3 về điều kiện VRAM): `--parallel 3` cộng `--kv-unified`, **giữ** `--ctx-size 32768`; bộ điều phối slot thay Lock (slot 0 ghim cho lượt chính); tool `agent.spawn(tasks[])` chỉ R; tóm tắt có giới hạn byte; hủy lan truyền; thẻ sub-agent trên UI | L | args của `aevra-llama` (`scripts/aevra_stack.py`, `compose.yaml:34-35`), `service.py:61`, `inference.py` (`id_slot`), `phase5_planning.py`, `routes.py`, UI | Đo VRAM; hủy; join; mất prefix cache |
| 7.4 | Sửa MCP chung: adapter theo từng lượt (bỏ khóa 60 s/8 RPC tính từ lúc tạo), truyền `mcp_registry` trong `compose` từ config ghim SHA | M | `mcp_adapter.py:155,195-196`, `mcp_registry.py`, `main.py:403` | Hồi quy: catalog 8 tool đã đo không đổi khi không có server nào |

Ghi chú về 7.3: phần lớn lợi ích "song song" trong thực tế đến từ **chạy song song các call R** của 7.1 (web, fetch, đọc file chủ yếu chờ I/O), không cần slot LLM thêm. Chỉ làm 7.3 nếu 7.1 vẫn chưa đủ.

**Trạng thái 7.2 + 7.4 (2026-12-15):** 7.2 xong — thẻ tiến độ kế hoạch (#193), `/plan` đọc và tạm dừng (#194), `/plan start` (#195); gỡ `*_RULE` và regex hoãn, vì O3 không dùng chúng và O2 còn là fallback; chỉ làm khi O3 ổn định và TPE-2 nhánh O2 không thụt. 7.4 phần 1 xong (#197): ngân sách MCP 60s/8 RPC đo lại mỗi lượt chat; phần nối config server ghim SHA để sau khi không có server MCP cấu hình. 7.3 hoãn theo ghi chú dưới bảng (lợi ích song song đã có từ call R của 7.1).

### P8: Connector Google (khoảng 5-7 tuần; phụ thuộc owner tạo OAuth client)
Phụ thuộc: ADR egress, owner setup, Vault reader. Phần lõi connector có thể làm sau P5.

| # | Việc | Effort | File | Test |
|---|---|---|---|---|
| 8.1 | ADR-213: framework connector, egress sang Google, sửa ADR-116/202/203 (MCP và external đang là X), danh sách scope, taint, UX approval, từ vựng audit | M | `docs/ADR/` | (owner duyệt) |
| 8.2 | Lõi `ConnectorRegistry`: manifest do host viết; instance theo từng lượt; gate R/A/W/X; taint `network_tainted`; khe catalog riêng tối đa khoảng 3 tool, ngoài `MAX_ITEMS`, chỉ vào khi có tín hiệu (nhắc tên dịch vụ, link docs.google.com, project có gắn connector) | L | Mới `connectors.py`, `tool_registry.py`, `agent_loop.py`, `routes.py`, `main.py` | Catalog không đổi khi tắt hết connector |
| 8.3 | Credential: Vault policy và token hẹp cho app (**không** dùng root token trong `vault-init.json`); `aevra connector google login` (loopback 127.0.0.1 với PKCE); access token chỉ trong RAM; ngắt kết nối thì revoke | L | Mới `connector_credentials.py`, `apps/cli/*`, Vault policy | `vault_unavailable`, `google_reauth_required`, không có token trong log |
| 8.4 | Adapter Google (httpx thuần hoặc `google-api-python-client`), khoảng 14 tool. **R**: drive.search/read_export, docs.read, sheets.read_range, calendar.list/freebusy, gmail.search/read. **A**: docs/sheets.create, gmail.create_draft, calendar.create_event. **W** (luôn approval có preview hoặc diff): docs.batch_update, sheets.update_range, calendar.update. **X** mặc định tắt: gmail.send, xóa event, trash file trên Drive | XL | Mới `src/infrastructure/google_connectors/*` | Fake transport; từ chối approval; taint sau khi đọc email; token hết hạn; hủy; giới hạn output |
| 8.5 | Thẻ approval W/X trong chat và panel; panel Plugins/Connectors (trạng thái, scope, nút gạt Đọc / Đọc+Ghi, ngắt kết nối); API `/connectors` | M | `approvals.py`, `routes.py`, `agent.js`, `panels.js`, `api.js` | Screenshot |
| 8.6 | Benchmark chọn tool khi khe connector bật | M | `benchmarks/` | Số đo |

### P9: OCR Nemotron và các model Nemotron khác (benchmark trước; khoảng 1 tuần đo cộng 1-2 tuần nếu triển khai)

| # | Việc | Effort | Ghi chú |
|---|---|---|---|
| 9.1 | Benchmark OCR tiếng Việt: Tesseract eng, Tesseract vie, CORE VLM, Nemotron-3.5-Parse (GPU và CPU). Đo CER/dấu, ô bảng, VRAM đỉnh, RAM, latency mỗi trang. Chạy khi voice tắt | M | **Owner duyệt** tải weights. Card không nhắc tiếng Việt, VRAM chưa được công bố |
| 9.2 | Nếu Parse thắng: worker cô lập (theo mẫu `voice/asr_runtime.py`), load khi cần và unload sau, lock loại trừ với voice ASR, fallback CPU/Tesseract, ghim revision và hash (vì `trust_remote_code`), map bbox/class vào `ocr_contract.py` | L | ADR-214, owner duyệt, có rollback |
| 9.3 | Thêm Nemotron 3.5 ASR Streaming 0.6B (có vi-VN, WER FLEURS khoảng 11-13%) làm ứng viên thứ ba của MODEL-EVAL-003. Thay thế, không cộng thêm VRAM | M | Dependency mới (NeMo hoặc transformers ≥ 5.13), owner duyệt |
| 9.4 | Ghi Nemotron Embed 1B và Rerank 1B làm ứng viên trong MODEL-EVAL-001/002 (chỉ tài liệu) | S | Đổi embedding thì phải re-index Qdrant |

**Trạng thái P9 (2026-12-23): ĐÃ XONG phần benchmark — không triển khai model nào, mọi arm giữ `EVALUATION_ONLY_NOT_SELECTED`, chọn/thay model chờ duyệt riêng.**

| # | Trạng thái | Kết quả |
|---|---|---|
| 9.1 | **Xong** (r1b 2026-12-19, ADR-225 §9, PR #278) | Cả 3 ứng viên OCR `fail`: `ovisocr3_q8` (G1 1157/1185, G2 0,893, G3 bịa 1 trang trắng), `ovisocr3_q6` (G1 1155/1185, G2 0,893, G3 bịa 2 trang trắng), `nemotron_full` (G1 đạt, G2 0,860/0,865, G3 bịa 2 trang trắng, G6 CER 0,0077 > 0,0072). Giữ A2 CORE VLM (CER 0,0022, dấu 1175/1185, TEDS SP 0,926, p95 4,26 s); `ASSISTANT_OCR_ENGINE=core_vlm`, khung OCR-2 chưa nối |
| 9.2 | **N/A** | Điều kiện "nếu Parse thắng" không xảy ra — Parse trượt 9.1, không dựng worker |
| 9.3 | **Xong** (r2 2026-12-23, ADR-094 §r2, một lần duy nhất) | Lệch phải khai: arm thứ ba thực hiện là **Qwen3-ASR-1.7B** (trọng số chủ dự án đã tải), không phải Nemotron ASR 0.6B như dòng gốc. Kết quả: 44/44 ok; vi WER **3,279%** (0.6B 4,918), vi CER 2,349% (3,862), en WER 4,439% (4,907), en CER 3,727% (3,549 — lùi); no-speech **4/4 nonempty** (0.6B 3/4); đỉnh RSS 12,18 GiB (trần AS 16 GiB); RTF có trọng số **1,132** (0.6B 0,445) — không còn realtime trên CPU 2 luồng. Vòng ghi STOP vì freeze bị phá giữa run (khai trong ADR-094); quan sát nguyên trạng. Không arm nào thắng cả 3 chiều; 0.6B vẫn là lựa chọn realtime-CPU duy nhất |
| 9.4 | **Xong** (MODEL-EVAL-002 r1 2026-12-19, ADR-224 §11.7) | Nemotron Embed 1B + Rerank 1B đã ghi arm trong MODEL-EVAL-002; chỉ tài liệu như phạm vi dòng gốc, không re-index. Đính chính 2026-12-27: hai arm này lỗi phần mềm khi chạy nên **chưa có số đo** (lỗi đã sửa ở PR #282) |

**Phần nối model vào app (2026-12-28): ĐÃ XONG.** Chủ dự án mở rộng P9 sau benchmark: chốt danh sách model rồi nối vào Aevra. Đang chạy: tạo và sửa ảnh (FLUX.2 klein 4B, ADR-226, ADR-227), video và video có lời thoại (Wan2.2, ADR-227 §17, ADR-235), nhạc (ACE Music V1 Flash, ADR-234), tìm web với nguồn dự phòng và đọc PDF trên web (ADR-067, ADR-083). Đã bỏ: khớp miệng (LatentSync), SenOCR, Trafilatura. FLUX 3 giữ lại nhưng tắt.

**P9 ĐÓNG (2026-12-29).** Bổ sung sau khi chủ dự án xem các clip thật: tiếng động cho video (HunyuanVideo-Foley, ADR-241), giọng có nhấn nhá (VoxCPM2, ADR-244), khẩu hình theo lời nói (LongCat-Video-Avatar 1.6, ADR-245, mức 0,45). Tất cả đang chạy trên máy chủ (PR #388, #390, #391). Hai clip thật đã quay trong app: hội thoại năm người 17 giây và hoàng hôn 30 giây. Đã thử rồi bỏ: Stable Audio 3 Medium, MOSS-SoundEffect v2. Chưa có clip nào quay ở đúng mức khẩu hình 0,45; chủ dự án không yêu cầu quay lại.

### Ước tính tổng
Khoảng **28-38 tuần công cho 1 người**: P1-P2 khoảng 5 tuần, P3 khoảng 5, P4 khoảng 5, P5 khoảng 4, P6 khoảng 2.5, P7 khoảng 7, P8 khoảng 6. Con số này **chưa tính** thời gian chờ owner và các lần chạy lại TPE-2 khi có thụt. Nếu cần kết quả sớm: P1, rồi P2, rồi 4.1-4.2, rồi 3.1-3.4 sẽ giải quyết phần lớn trải nghiệm "tệ" trong khoảng 10-12 tuần.

---

## 3. Ngân sách VRAM và RAM

Số đo live ngày 2026-12-08. Máy: RTX 4070 Ti SUPER 16376 MiB, RAM 30 GiB (còn trống 19 GiB), Ryzen 7 7700 16 luồng.

| Thành phần | VRAM | RAM | Trạng thái |
|---|---|---|---|
| CORE Qwen3.5-9B Q6_K cộng mmproj, ctx 32768, KV f16, `--parallel 1` | 8804 MiB (đo) | thấp | Đang chạy |
| Desktop (gnome, rustdesk, chrome…) | khoảng 1 GiB (đo) | | Đang chạy |
| **Còn trống** | **khoảng 6471 MiB** | 19 GiB | |
| Cổng voice: phải còn ≥ 6144 MiB trống; ASR torch ≤ 4 GiB | | | **Chỉ dư khoảng 330 MiB**. Ngày 2026-12-07 đã từng bị `vram_low` (còn 6034 MiB) |
| Memory extractor, summary, compaction, router bước 0 | 0 (dùng chung slot CORE) | 0 | Làm được; tốn thời gian slot |
| `code.run` sandbox | 0 | 1-2 GB mỗi lần chạy (prlimit) | Làm được |
| Chạy song song call R (O3) | 0 | thấp | Làm được |
| `--parallel 3 --kv-unified`, ctx 32768 | Tổng KV gần như không đổi; cộng recurrent state theo slot và compute buffer: **chưa đo** | | **Gate:** chỉ bật nếu VRAM tăng ≤ khoảng 150 MiB **và** voice vẫn còn ≥ 6144 trống; nếu không thì bỏ |
| `--parallel N` không có kv-unified | ctx bị chia theo slot | | Không dùng |
| llama-server thứ hai chỉ chạy CPU cho sub-agent | 0 | khoảng 8 GB | Khả thi về RAM nhưng chậm (CORE đang dùng `--threads 2`) |
| Nemotron-3.5-Parse GPU bf16 | ước tính 2.5-4 GB, **chưa đo** | | Chỉ load khi cần, **không chạy cùng lúc với voice** |
| Nemotron-3.5-Parse CPU fp32 | 0 | khoảng 2.5-3 GB | Tốc độ chưa biết |
| Nemotron ASR 0.6B | trong ngân sách ASR 4 GiB | | Thay ứng viên ASR, không cộng thêm |
| Rung ctx 49152/65536 với KV q8_0 | chưa đo | | Cần đo S8, chạy lại D14/TPE-2, owner duyệt; tranh chỗ với voice |
| Nemotron Nano Omni hoặc 3.5 Lightning 30B-A3B Q4 | | khoảng 25 GB | Không chạy cùng CORE được |

---

## 4. Việc cần ADR, owner duyệt hoặc owner tự làm

**ADR mới:** 206 prompt/identity/ngày giờ · 207 memory v2/auto-save/instructions · 208 context management · 209 lớp C và `code.run` · 210 skills `SKILL.md` và router · 211 projects · 212 O3/orchestrator/sub-agent · 213 connector và egress Google · 214 OCR Nemotron (nếu triển khai).

**Owner duyệt:**
- Đổi prompt đã đo (1.1, 1.2, 1.4, 5.3, 5.7, 7.1).
- Bỏ approval từng fact, thay bằng auto-save có taint gate và undo (2.3, 2.4).
- Bật auto-compact mặc định, chỉ sau 3.7.
- Lớp C: code tự chạy và danh sách thư viện.
- Đổi trust model của skill; có đọc `~/.claude/skills` không.
- Đổi cờ llama (`--parallel`, `--kv-unified`, rung ctx) và restart `aevra-llama`.
- Egress sang Google và danh sách scope; có cho `gmail.send` và delete không.
- Tải weights Nemotron Parse và Nemotron ASR; mọi việc thay hoặc thêm model (AGENTS.md).
- Cài gói hệ thống `tesseract-ocr-vie`.
- Vault policy hoặc token mới cho connector.

**Owner tự làm:**
- Tạo Google Cloud project, bật các API, cấu hình consent screen, tạo OAuth client loại Desktop, đưa client JSON vào Vault.
- Cho biết tài khoản là gmail.com hay Workspace domain. Nếu app ở trạng thái External/Testing, refresh token hết hạn sau 7 ngày.
- Đăng nhập lần đầu qua `aevra connector google login`.

**Owner cần làm rõ:**
1. **"JEV"** có phải TypeSafe Jev không? Nếu đúng, có chấp nhận gửi trạng thái hội thoại lên API bên thứ ba không? Khuyến nghị mặc định là **làm mẫu đó ngay trên máy** (5.7).
2. ID chính xác "nvidia/Nemotron-3.5-Parse": đã xác nhận có trên HF, 630.8M tham số, license OpenMDW-1.1.
3. Projects chỉ lưu trong trình duyệt, hay phải đồng bộ giữa Electron và trình duyệt qua server?
4. Memory và instructions dùng chung toàn cục, hay theo từng project?
5. Có chấp nhận thêm khoảng 0.3-1 s mỗi lượt cho router bước 0 không?

---

## 5. Không khả thi hoặc hoãn, và lý do

- **Context 1M như Claude:** không làm được. Máy chạy 32K. Lên 48-64K là có thể, nhưng phải đo VRAM và có owner duyệt. Compaction (P3) là cách chính; tăng ctx chỉ bổ sung.
- **"Thông minh như Claude":** cấu trúc harness không biến model 9B thành Claude. Mỗi bước phải được TPE-2 chứng minh. Con số 413/540 hiện có không chuyển thẳng sang thiết kế O3.
- **Sub-agent cần thêm VRAM:** loại theo điều kiện của owner. `--parallel` chỉ làm nếu phép đo qua gate trong mục 3. Fan-out còn bị giới hạn bởi 1 GPU: tổng throughput tăng ít, mỗi agent chậm hơn và có ít context hơn.
- **Model Nemotron lớn** (Nano Omni và 3.5 Lightning 30B-A3B khoảng 25 GB RAM; Super 120B; Ultra 550B): không chạy cạnh CORE được. 30B-A3B chỉ có thể là ứng viên **thay** CORE (MODEL-EVAL-008).
- **Nemotron Safety-Guard 8B:** không có tiếng Việt và quá lớn. **Nemotron Nano 4B:** card ghi chỉ tiếng Anh, tool calling không được tài liệu hóa; ưu tiên thấp, chỉ có thể làm worker CPU cho tác vụ tiếng Anh/code.
- **Parse qua llama.cpp/GGUF:** NVIDIA không hỗ trợ; bản GGUF/ONNX cộng đồng chưa kiểm chứng. Parse GPU và voice không chạy cùng lúc được.
- **Dùng TypeSafe Jev bản cloud:** hoãn cho tới khi owner đồng ý, vì xung đột với nguyên tắc local-first. Jev chỉ là lớp quyết định, không phải orchestrator.
- **Chạy `scripts/` trong skill:** hoãn tới khi có sandbox `code.run` (P4).
- **Bật auto-compact mặc định trước khi đo cặp 3.7:** không, theo luật backlog HAR-009.
- **`gmail.send`, xóa event, trash file:** mặc định tắt, mỗi loại bật riêng và vẫn đi qua approval.
- **Google remote MCP chính thức hoặc workspace-mcp:** hoãn. Adapter đang ghim protocol 2026-07-28, từ chối `initialize`, chưa có HTTP; workspace-mcp có khoảng 90 tool, quá nhiều cho model 9B.
- **Đồng bộ Projects và hội thoại giữa các máy hoặc trình duyệt:** hoãn sang giai đoạn sau (cần store phía server, khoảng L-XL).
- **Hooks D77 trong chat:** chưa nối. Panel sẽ ghi đúng như vậy, không để nút giả.
- **Chưa kiểm chứng:**
  - mỗi lượt có prefill lại toàn bộ không (P0.2);
  - llama.cpp có tôn trọng `thinking_budget_tokens` không (P0.1);
  - VRAM thật của Parse, ASR 0.6B và `--parallel`+`--kv-unified`;
  - Nemotron 3.5 Rerank 1B đã có trên HF chưa;
  - Google remote MCP dùng protocol version nào.