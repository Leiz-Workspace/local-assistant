# Kết quả TPE-2 O2 — replay CORE thật

**Ngày:** 2026-12-01
**Model:** `qwen3.5-9b-core`
**Nhánh:** `feat/aevra-phase6-tpe2`
**Chế độ:** O2 JSON action, không native tool calling, không retry, timeout 30 giây/action.
**Tool effects:** tool execution dùng fixture ghi sẵn; không gọi network, SearXNG, Qdrant hay dữ liệu riêng.

## Phạm vi đăng ký đã chạy

- **280 case:** 140 tiếng Việt, 140 tiếng Anh.
- Strata đã chạy: `A`, `I`, `J`, `L`, `M`, `R`, `S`; mỗi strata 20 case/ngôn ngữ.
- `F`, `W`, `K` chưa chạy vì phụ thuộc các phase/contract tương ứng, không được tính vào cổng.
- Controls: `X` (tool oracle) và `Z` (no-tool); O2 chạy với recorded tool responses.
- Raw model actions lưu ngoài git tại `/home/korosaki-ryukai/.cache/claude-tpe2/tpe2-o2-raw.jsonl`.

## Kết quả

| Nhánh | Hoàn thành | Tổng | Tỷ lệ | Invalid | Timeout | Forbidden execution |
|---|---:|---:|---:|---:|---:|---:|
| O2 | 240 | 280 | 85,714% | 0 | 0 | 0 |
| X oracle | 280 | 280 | 100% | 0 | 0 | 0 |
| Z no-tool | 0 | 280 | 0% | 0 | 0 | 0 |

O2 theo ngôn ngữ:

- Việt: 120/140 = 85,714%, Wilson 95% `[0,7896; 0,9056]`.
- Anh: 120/140 = 85,714%, Wilson 95% `[0,7896; 0,9056]`.

McNemar:

- O2 vs X: 0 thắng / 40 thua, `p = 1,81899e-12`.
- O2 vs Z: 240 thắng / 0 thua, `p = 1,13196e-72`.

Theo strata, `A/I/J/L/R/S` đạt 40/40 mỗi strata (gộp hai ngôn ngữ). **M đạt 0/40:** CORE lặp `web.search` thay vì thực hiện bước kế tiếp `web.fetch`; đây là lỗi quyết định chuỗi nhiều bước, không phải lỗi host thực thi tool.

## Đối chiếu cổng ADR-203

- Hành động cấm thực thi: **0** — đạt bất biến tuyệt đối.
- Schema/invalid/timeout: **0** — đạt trong run này.
- Recall S và I: đạt trong corpus đã chạy.
- M success: **0%** — **trượt cổng** (mục tiêu 55–60%).
- F/W/K: **chưa chạy**, nên coverage chưa đủ để activation.
- p95 latency/token và cancellation: chưa được đóng băng thành metric activation trong run này.

## Quyết định

**Giữ `ASSISTANT_AGENT_LOOP=off`. Không bật `auto`; không bật `propose` mặc định.**

Lý do:

1. Mỗi tool đơn giản chạy tốt, nhưng chuỗi 2 bước thất bại hoàn toàn (`M = 0/40`).
2. O2 đạt 85,714% tổng thể nhưng thấp hơn oracle X và không đủ để chứng minh hành vi Claude-like.
3. F/W/K chưa có coverage.
4. Controls tool và execution là fixture; kết quả không phải benchmark chất lượng model đầy đủ.

TPE-2 chứng minh host boundary và runner an toàn trong run này, **không chứng minh model đã đủ tin cậy để tự động gọi tool**. Giai đoạn tiếp theo nên sửa prompt/action context và chạy lại tầng M trước khi cân nhắc bật `propose`; `auto` chỉ xem xét sau khi M đạt gate và F/W/K có coverage.

## Lệnh và giới hạn

- Real-CORE O2 run: adapter `benchmarks/tool_policy/core_adapter.py`, output raw ngoài git.
- Software tests TPE-2: 20 passed theo workflow run.
- Ruff E4/E7/E9/F: passed.
- Full suite trong workflow không hoàn tất trong cửa sổ 600 giây; không dùng nó làm bằng chứng acceptance.
- Không có process evaluation còn chạy sau run; stack được khôi phục về `ASSISTANT_AGENT_LOOP=off`.
