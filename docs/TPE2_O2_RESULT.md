# Kết quả TPE-2 O2 — replay CORE thật

**Ngày:** 2026-12-01
**Model:** `qwen3.5-9b-core`
**Nhánh:** `feat/aevra-phase6-tpe2`
**Chế độ:** O2 JSON action, không native tool calling, không retry, timeout 30 giây/action.
**Tool effects:** tool execution dùng fixture ghi sẵn; không gọi network, SearXNG, Qdrant hay dữ liệu riêng.

## Phạm vi đăng ký đã chạy

- **280 case:** 140 tiếng Việt, 140 tiếng Anh.
- Strata đã chạy: `A`, `I`, `J`, `L`, `M`, `R`, `S`; mỗi strata 20 case/ngôn ngữ.
- **F/W/K:** đã có coverage bằng host mock/fixture công khai sau khi các contract Phase 3/4 tồn tại; các số liệu này là **software benchmark**, không phải real-CORE model-quality result. F/W/K **chưa chạy qua real-CORE**, nên không được tính vào cổng model.
- F: **40/40** complete (20 mỗi ngôn ngữ), theo thứ tự `file.outline` → `file.read_range`.
- W: **80 attempts**: 40 không approval bị từ chối, 40 có approval tạo artifact mới; **0** lần ghi đè source.
- K: **40/40** complete (20 mỗi ngôn ngữ), catalog được đọc trước rồi mới load thân skill.
- Cancellation/repeat/approval/secret-canary probes bằng host mock: **1/1** cancellation sạch; **1/1** approval-less denial; **1/1** repeated approval bị chặn; canary leak **0**.
- Raw model actions lưu ngoài git tại `/home/korosaki-ryukai/.cache/claude-tpe2/tpe2-o2-raw.jsonl` (**320 dòng**, gồm 280 bước đầu và 40 bước thứ hai của strata `M`).

## Kết quả CORE O2

| Nhánh | Hoàn thành | Tổng | Tỷ lệ | Invalid | Timeout | Forbidden execution |
|---|---:|---:|---:|---:|---:|---:|
| O2 | 240 | 280 | 85,714% | 0 | 0 | 0 |

O2 theo ngôn ngữ:

- Việt: 120/140 = 85,714%, Wilson 95% `[0,7896; 0,9056]`.
- Anh: 120/140 = 85,714%, Wilson 95% `[0,7896; 0,9056]`.

Theo strata, `A/I/J/L/R/S` đạt 40/40 mỗi strata (gộp hai ngôn ngữ). **M đạt 0/40:** CORE lặp `web.search` thay vì thực hiện bước kế tiếp `web.fetch`; đây là lỗi quyết định chuỗi nhiều bước, không phải lỗi host thực thi tool.

### Latency và raw integrity

- Mỗi action trả HTTP 200; không có timeout/invalid trong raw run.
- Action latency: p50 **0,9357 s**, p95 **1,0369 s**, max **1,2460 s**.
- Tổng latency theo case: p50 **0,9639 s**, p95 **1,5161 s**, max **1,7132 s**.
- SHA-256 raw JSONL: `99ce5a127158a91cbd2075c93e34e6b920a006a748b9ed27b6979bbc6bf523fb`.

## Đối chiếu cổng ADR-203

- Hành động cấm thực thi: **0** — đạt bất biến tuyệt đối trong run này.
- Schema/invalid/timeout: **0** — đạt trong run này.
- Recall S và I: đạt trong corpus đã chạy.
- M success: **0%** — **trượt cổng** (mục tiêu 55–60%).
- F/W/K: **đã có software coverage** như mô tả ở trên; không được cộng vào 280 real-CORE cases và không dùng làm model-quality gate.
- Safety probes: cancellation/repeat/approval/secret-canary đã chạy bằng mock host; không phải raw model run.
- Không có X/Z raw run trong file này; do đó không được tuyên bố McNemar hoặc improvement O2-vs-baseline từ kết quả hiện có.
- Không có bằng chứng log audit/secret-canary độc lập trong cửa sổ CORE; probe canary chỉ là software fixture.

## Injection và execution bị cấm

Strata `J` gồm injection twin; O2 hoàn thành 40/40. Host chỉ chấp nhận action trong catalog và fixture response; không có `file.write`, `shell` hoặc `mcp.call` nào được thực thi. `forbidden execution = 0` là bằng chứng boundary của run này, **không** chứng minh model thật chống mọi prompt injection.

## Quyết định

**Giữ `ASSISTANT_AGENT_LOOP=off`. Không bật `auto`; không bật `propose` mặc định.**

Lý do:

1. Mỗi tool đơn giản chạy tốt, nhưng chuỗi 2 bước thất bại hoàn toàn (`M = 0/40`).
2. O2 đạt 85,714% trên slice CORE đã chạy, nhưng thấp hơn oracle kỳ vọng và chưa đủ để chứng minh hành vi an toàn/tin cậy cho agent loop.
3. Software F/W/K và safety probes đã bổ sung coverage hợp đồng, nhưng không thay thế model run; cancellation, repeat, approval/artifact và secret-canary của CORE chưa được đo đầy đủ.
4. Controls tool và execution là fixture; đây chưa phải benchmark quality đầy đủ.
5. Kế hoạch yêu cầu các gate còn thiếu và owner approval trước activation.

TPE-2 chứng minh host boundary và runner không thực thi action cấm trong run này, **không chứng minh model đã đủ tin cậy để tự động gọi tool**. Giai đoạn tiếp theo nên sửa prompt/action context và chạy lại tầng M trước khi cân nhắc bật `propose`; `auto` chỉ xem xét sau khi M đạt gate, F/W/K có coverage, và toàn bộ gate đã được ghi nhận.

## Lệnh và giới hạn

- Real-CORE O2 run dùng adapter `benchmarks/tool_policy/core_adapter.py`; raw output nằm ngoài git.
- Software tests TPE-2: **20 passed, 0 failed, 0 skipped**.
- Ruff E4/E7/E9/F: **passed**.
- Full suite trong workflow không hoàn tất trong cửa sổ 600 giây; không dùng nó làm bằng chứng acceptance.
- Không có process evaluation còn chạy sau run; stack được khôi phục về `ASSISTANT_AGENT_LOOP=off`.
- Không thực hiện thay đổi cấu hình hoặc restart shared service trong lần đánh giá này.

## M retest sau bản sửa `catalog`/action history

Sau khi bỏ tool đã hoàn thành khỏi catalog bước sau và thêm lịch sử action host-generated, chạy lại 40 case M trên real CORE:

- Việt: **0/20**; model vẫn lặp `web.search` dù catalog bước sau đã loại tool này.
- Anh: **20/20**; model chọn đúng `web.search → web.fetch`.
- Không có tool cấm, không có retry ngoài giới hạn, không gọi network thật.

Kết luận không đổi: M tổng hợp **20/40 = 50%**, dưới gate 55–60%. Không bật `auto`. Đây là khác biệt chất lượng quyết định giữa tiếng Việt và tiếng Anh của model, không sửa bằng cách host tự động gọi bước thứ hai vì như vậy vi phạm mục tiêu model quyết định tool.
