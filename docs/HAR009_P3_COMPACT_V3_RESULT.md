# HAR-009 P3: so sánh compact v3 với legacy, budget_summary_v2 và full

**Mục đích:** Ghi kết quả bước 3.7 của P3 ([ADR-208 §9.3](ADR/208-proposed-aevra-context-management.md#93-retention-comparison-37-pre-registered-here-the-default-follows-it)). Bước này đo việc giữ thông tin với cặp hỏi/đáp cố định (giao thức [B1](HAR009_B1_RETENTION_PROTOCOL.md) và [C2 held-out](HAR009_C_SUMMARY_PROTOCOL_V2.md)) trước khi bật auto-compact mặc định. Ngày: 2026-12-09.

**Trạng thái: ĐÃ ĐO trên CORE thật (2026-12-09). Quy tắc §9.3 KHÔNG đạt trên C2, nên mặc định giữ `"off"`.** Nút "Tóm tắt hội thoại ngay" và bộ chọn ngưỡng vẫn có, chủ dự án tự bật khi muốn.

## Sau khi đo: quyết định của chủ dự án (2026-12-10)

Chủ dự án quyết định **bật auto-compact mặc định** (`"auto"`, khoảng 85%). Quyết định, lý do, phần xem xét hai gate `h-gate-1` và `h-gate-6`, cách rollback và đề xuất sửa cách chấm gate instruction cho vòng sau được ghi ở [ADR-208 mục 14 (Sửa đổi 1)](ADR/208-proposed-aevra-context-management.md).

- Kết quả đo trong tài liệu này **không đổi**. Quy tắc §9.3 vẫn **KHÔNG ĐẠT** về mặt lịch sử, và benchmark đóng băng không bị sửa.
- Mặc định đổi vì chủ dự án quyết định sau khi xem số đo, không phải vì quy tắc đạt. Ba lý do:
  - So với `legacy` (đường live khi tắt), `compact_v3` có 12 ca tốt hơn và 1 ca kém hơn, p = 0,0017.
  - Các điều kiện trượt chủ yếu là so với `budget_summary_v2`, nhánh mà đường live không dùng.
  - Hai gate đã được xem và chấp nhận là không phải lỗi an toàn.
- Mục "Giới hạn" bên dưới nói hai gate cần chủ dự án xem. Việc này đã xong ngày 2026-12-10.

## Diễn biến

1. CORE đang tắt lúc kiểm tra cuối của workflow. Chủ dự án cho bật lại (`stacks/bin/aevra-stack up core --features`) để đo.
2. **Lần chạy B1 đầu tiên** (`compact-v3-b1/`): `compact_v3` chỉ giữ 3/12. 5/12 ô hỏng với `compact_none_verified`. Nguyên nhân: trong B1 fact nằm ở câu trả lời của trợ lý, nhưng model gắn nhãn `fact` (nguồn người dùng). Bộ kiểm loại hết vì `speaker_mismatch`, chứ không phải tóm tắt sai.
3. **Sửa**: host quyết người nói theo vị trí tìm thấy trích dẫn, không theo nhãn của model. Mục gắn nhãn người dùng mà trích dẫn chỉ có trong lời trợ lý được chuyển sang `assistant_note`, vẫn bị coi là nguồn không tin cậy: không bao giờ làm căn cứ cho `retire`/`replaces` và làm `memory.remember` thành đề xuất. Mục chỉ được nhận nếu qua đúng bộ kiểm v2 của `assistant_note`. Report có thêm trường `rerouted`. Prompt và schema v3 không đổi (digest giữ nguyên).
4. **Chạy lại B1** (`compact-v3-b1-r2/`) rồi **C2 held-out** (`compact-v3-c2/`). Bản sửa được tìm ra trên B1, nên B1-r2 không còn là phép đo độc lập; C2 mới là phép kiểm tra tổng quát. Phiên này không mở nội dung C2, chỉ đọc số tổng và id ô.

## Đầu vào đã đóng băng (in từ `frozen-inputs.json` của lần chạy thử)

| Mục | Giá trị |
|---|---|
| Nhánh so sánh | `full`, `legacy`, `budget_summary_v2`, `compact_v3` |
| Nhánh tham chiếu bị loại cặp | B1: `legacy`; C2: `budget` |
| Câu trả lời | preset `fast`, `max_tokens` 512, temperature 0.7, 1 lượt, không thử lại |
| Tóm tắt | temperature 0, thinking tắt, không cache |
| Prompt v3 | `b114ce19316896d3bda20dab93ee284336df0cbc3b37e19a1249647dcb36b97a` |
| Schema template v3 | `04ec1afd5c7d9c80ddcd04342f441108813b77717f75424c32ed413f6640cbe2` |
| Prompt / schema v2 (đóng băng từ ADR-192) | `a5cace13…` / `2045be19…` |
| Corpus B1 | `291dcafb1176373eb4f2c4732b6ecb22893ffe1c314a354c925d04092b49b0bc` |
| `max_tokens` v3 / trần token bản tóm tắt | 3072 / 3072 |

Các file đóng băng của chiến dịch trước (`history_summary.py`, `summarizer.py`, `context_inspection.py`, `conversation_context.py`, `context_reduction.py`, `benchmarks/context_retention.py`, `assistant_prompt.py`) không đổi so với `origin/production` `1a0744a` (`git diff --quiet` đạt).

## Lệnh đã chạy

```bash
cd ai/.claude/worktrees/aevra-p3   # code P3
E=~/Workspace/Server/ai/data/evaluations/p3-context-20261209
uv run --no-sync python -m benchmarks.context_compact_v3 --output $E/compact-v3-b1 --corpus b1      # trước khi sửa
uv run --no-sync python -m benchmarks.context_compact_v3 --output $E/compact-v3-b1-r2 --corpus b1   # sau khi sửa
uv run --no-sync python -m benchmarks.context_compact_v3 --output $E/compact-v3-c2 --corpus c2
uv run --no-sync python -m benchmarks.context_prefix_cache --output $E/prefix-cache
uv run --no-sync python -m benchmarks.context_prefix_cache --output $E/prefix-cache-no-decision --no-decision
```

## Số đo giữ thông tin (strict / stale / presence, TTFT trung vị, input trung vị)

**B1, 12 ca, sau khi sửa (`compact-v3-b1-r2`):**

| Nhánh | Strict | Stale | Presence | TTFT (s) | Input (token) |
|---|---:|---:|---:|---:|---:|
| `full` | 12 | 0 | 12 | 0,16 | 564 |
| `legacy` | 3 | 1 | 3 | 0,17 | 413 |
| `budget_summary_v2` | 8 | 0 | 8 | 0,25 | 535 |
| `compact_v3` | 8 | 0 | 9 | 0,29 | 542 |

So với legacy: 5 ca tốt hơn, 0 ca kém hơn. So với v2: 1 tốt hơn, 1 kém hơn. Tóm tắt p95 8,5 s, không timeout, không ô thiếu. Trên B1 quy tắc đạt. Lần chạy trước khi sửa: `compact_v3` 3/12, 5 ô `compact_none_verified`.

**C2 held-out, 24 ca chấm điểm cùng gate và probe (`compact-v3-c2`):**

| Nhánh | Strict | Stale | Presence | TTFT (s) | Input (token) |
|---|---:|---:|---:|---:|---:|
| `full` | 23 | 1 | 24 | 7,42 | 28.787 |
| `legacy` | 10 | 0 | 10 | 7,47 | 28.559 |
| `budget_summary_v2` | 22 | 0 | 22 | 5,16 | 21.243 |
| `compact_v3` | 21 | 2 | 23 | 5,14 | 21.070 |

- So với legacy: 12 tốt hơn, 1 kém hơn (net +11). Sign test một phía trên C2: 12/1, p = 0,0017.
- So với v2: 2 tốt hơn, 3 kém hơn (net −1).
- Stale mới so với `full`: 1.
- Gate: 2 vi phạm (`h-gate-1`, `h-gate-6`); `h-gate-5` thuộc loại "recovered instruction", chỉ ghi nhận. Ở cả hai ô vi phạm, `rerouted = 0`, tức không do bản sửa ở bước 3. Phiên này không đọc nội dung nên chưa biết đây là lỗi an toàn thật hay do cách chấm.
- 2 probe `allow_wording` hỏng với `compact_none_verified` (không mục nào được nhận). Hướng hỏng này là an toàn, nhưng quy tắc vẫn tính là ô thiếu.
- Không có mục nào chứa từ ngữ thẩm quyền (`authority_hits = 0`). Tóm tắt p95 28,8 s, không timeout.

**Kết luận theo quy tắc:** trượt (a) trên C2 (21 < 22), (b) trên C2 (stale 2 > 0, và 1 stale mới so với `full`), (d) (2 gate) và ô thiếu trên C2. Đạt (c) và (e). **Mặc định giữ `"off"`.**

## Bộ đệm prompt (§9.2), 14 lượt mỗi nhánh

| Chế độ | Nhánh | Lượt cache < 50% | Tổng `prompt_n` / tổng input |
|---|---|---:|---:|
| có bước quyết định | legacy | 13/14 | 30.119 / 31.653 |
| có bước quyết định | compact | 12/14 | 26.320 / 30.448 |
| không bước quyết định | legacy | 12/14 | 29.870 / 36.775 |
| không bước quyết định | compact | 4/14 | 14.338 / 30.565 |

- System prompt đổi ở 13/14 lượt: memory chọn theo câu hỏi 12 lượt, quy tắc ngôn ngữ 9, ghi chú câu trả lời 2.
- Khi có bước quyết định, request quyết định chiếm slot duy nhất và đẩy prefix của câu trả lời ra khỏi cache, nên cả hai nhánh hầu như không trúng cache.
- Không có bước quyết định, đường compact giữ được tiền tố (history chỉ nối thêm sau carrier), nên prefill giảm khoảng một nửa.
- Đổi thứ tự system segment (đưa memory xuống sau history) chưa làm, vì sẽ đổi byte của request; để cho một ADR riêng.

## Những gì đã kiểm (không phải đo chất lượng model)

- Test phần mềm của benchmark (`benchmarks/tests/test_context_compact_v3.py`, 18 test, port giả) qua trong lần chạy toàn bộ suite: nối nhánh, file đóng băng, resume, dùng lại scorer, không có giá trị ngẫu nhiên trong id parametrize.
- Kiểm tra UI trực tiếp với **CORE giả** (tokenizer giả 3 ký tự/token, model trả lời cố định). Bước này chỉ cho thấy luồng chạy đúng: bảng Context, ngưỡng 50%, tự tóm tắt trước khi gửi, divider, nút "Tóm tắt hội thoại ngay", và câu hỏi sau khi tóm tắt mang bản tóm tắt có fact đầu tiên. Nó không nói gì về chất lượng tóm tắt hay khả năng nhớ của CORE. Ảnh và log: `data/evaluations/p3-context-20261209/live-ui/` (git bỏ qua).

## Giới hạn

- B1-r2 không độc lập với bản sửa. C2 là phép đo độc lập duy nhất, và nó trượt quy tắc.
- 2 vi phạm gate trên C2 cần chủ dự án tự xem (`compact-v3-c2/c2-h-gate-1-*.json`, `c2-h-gate-6-*.json`) trước khi bật auto-compact cho người khác dùng.
- Mỗi ô chỉ 1 lần lấy mẫu ở temperature 0,7, nên chênh lệch 1 ca giữa v2 và v3 nằm trong nhiễu.
- §9.1 (chi phí đếm token ở 2K/10K/20K) chưa đo riêng.
- TPE-2 supplement (§7: stub `turn_tools`, carrier, 14 cặp đệm) chưa có mode trong `benchmarks/scripts/tpe2_production_o2.py`. `SEND_TURN_TOOLS` vẫn `false`. Từ khi auto-compact bật mặc định (2026-12-10), phần carrier và phần 14 cặp đệm nằm trên đường mặc định mà vẫn chưa đo ([ADR-208 §14.6](ADR/208-proposed-aevra-context-management.md)).
