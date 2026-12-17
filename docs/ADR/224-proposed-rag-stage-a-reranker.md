# ADR-224: Reranker Stage A cho RAG (RAG-1): worker CPU Qwen3-Reranker-0.6B

**Ngày:** 2026-12-17 (hoàn thiện 2026-12-18)

**Trạng thái:** Đề xuất. Mã nằm sau cờ `ASSISTANT_RAG_RERANK` (tắt mặc định, `0`). Chưa bật live. Muốn bật cần ba bước: lần đo offline ở §5 chạy xong, gate §5.3 đạt, và chủ dự án duyệt D5 (ADR-221 §10).

**Sửa đổi:** ADR-221 PR 6 và D5. ADR này là bản thực hiện PR 6.

**Gốc:** `production` `d193eb0`, nhánh `feat/rag-stage-a-reranker`.

**Liên quan:** ADR-038/039/041 và D27 (lần đánh giá Qwen3-Reranker-0.6B trước đây, không áp dụng), ADR-209 (RAG thụ động), ADR-216 (sàn và tín hiệu có/không có câu trả lời), ADR-221 §4.6 (truy hồi lai và rerank).

---

## 1. Bối cảnh

### 1.1 Vì sao cần rerank

- Hit@5 v2 trượt hiệu chuẩn (ADR-216). Câu hỏi lạc đề gần chủ đề tiếng Việt cho cosine 0,78 và 0,75, cao hơn mọi hit đúng (cao nhất 0,746). Cosine của Qwen3-Embedding-0.6B một mình không tách được "có câu trả lời" với "gần đúng nhưng không có".
- Trong cùng lần đo, tài liệu đúng nằm trong top 5 ở 80/80 câu hỏi. Vì vậy rerank chủ yếu giúp thứ tự trong top-k và tín hiệu có/không có câu trả lời, còn recall gần như đã đủ.
- ADR-221 §4.6 dự kiến một reranker CPU thường trú, chấm một lô 10–12 ứng viên đã gộp cho mỗi truy vấn.

### 1.2 Lịch sử của model này

D27 (ADR-038..041, 2026-10-19) đã đánh giá chính Qwen3-Reranker-0.6B ở revision `e61197ed45024b0ed8a2d74b80b4d909f1255473`, CPU BF16, batch 4. Lần chẩn đoán đầu cho nDCG@10 +0,038 trên 36 câu hỏi tổng hợp; bản v2 không tăng gì. Chi phí đo được: p50 2,12 s cho 10 cặp tài liệu 256 byte, RSS khoảng 1,6 GiB. Quyết định lúc đó là giữ dense và hoãn reranker. Độ trễ ở chunk thật (tới 2048 byte) chưa từng được đo.

### 1.3 Quyết định của chủ dự án ngày 2026-12-17

Model cho RAG chỉ lấy từ họ Qwen hoặc họ retriever NVIDIA Nemotron. Các ứng viên bge, harrier và F2LLM bị loại và tệp của chúng bị xóa.

Lần thử trước trong worktree này (bị ngắt vì lỗi mạng TLS) đã dựng một worker bge-reranker-v2-m3. Bản này giữ lại phần không phụ thuộc model: vòng đời worker, giao thức, hook sau bước kiểm nguồn, ngắt mạch và benchmark. Mọi mã, cấu hình và test riêng cho bge đã bị bỏ: `configs/reranker-bge-v2-m3.json`, cách chấm sigmoid một logit và cách ghép cặp XLM-R. Không có tệp trọng số bge nào trong `models/`.

## 2. Quyết định

### 2.1 Worker

- Tệp: `scripts/rag_reranker_worker.py` (script uv cách ly, khóa `scripts/rag_reranker_worker.py.lock`). Bộ gói giống hệt worker D27 và worker truy vấn Qwen: torch 2.10.0+cpu, transformers 4.57.6, numpy 2.5.4. Môi trường app chính không đổi.
- Runtime: `scripts/rag_reranker_runtime.py`. Host: `src/infrastructure/rag_rerank.py` (`RerankWorker`).
- Vòng đời giống `QwenQueryWorker`:
  - chỉ khởi động khi có lời gọi đầu tiên, nên khi cờ tắt thì không có tiến trình nào;
  - lock asyncio xếp hàng các yêu cầu;
  - giết cả nhóm tiến trình và thu hồi (reap) khi hết giờ, bị hủy, trả lời sai, hết thời gian rảnh hoặc tắt;
  - khởi động lỗi thì 60 s sau mới thử lại;
  - chỉ khởi động khi `MemAvailable` ≥ trần của worker + 512 MiB.
- Giới hạn:
  - `CUDA_VISIBLE_DEVICES=''`; worker tự kiểm lại và từ chối nếu biến này không rỗng;
  - `RLIMIT_AS` 5 GiB (bằng `WORKER_MEMORY_BYTES` phía host; có test giữ hai số bằng nhau), `RLIMIT_CPU` 3600 s;
  - canh tiến trình cha qua pidfd (`supervise_parent`);
  - tự tắt sau 1800 s rảnh (`ASSISTANT_RAG_RERANK_IDLE_SECONDS`);
  - offline: `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, không token, không proxy, môi trường không mang secret;
  - `MALLOC_ARENA_MAX=2`, `OMP_NUM_THREADS` bằng `threads` của profile.
- Trọng số:
  - Chỉ đọc safetensors. Profile chứa tệp pickle (`.bin`, `.pt`, `.pth`, `.pkl`) thì bị từ chối.
  - Không dùng remote code, không mmap. Tệp được đọc tuần tự một lần, vừa đọc vừa băm SHA-256, rồi so với giá trị đã ghim.
  - Layout bị kiểm chặt: chỉ F32/BF16, các vùng dữ liệu phải lát kín, tên tensor phải khớp đúng state dict trừ `lm_head.weight` (buộc chung với `embed_tokens`; sau khi nạp có kiểm hai tensor chung bộ nhớ).
- Giao thức `rag-rerank-v1`, mỗi dòng một JSON:
  - Vào: `{"id", "query", "documents"}`.
  - Ra: `{"id", "scores", "tokens"}`, mỗi điểm là xác suất trong [0, 1].
  - Dòng sẵn sàng có `profile_sha256`, `kind`, `fingerprint` và `max_tokens`. Host từ chối nếu `profile_sha256` hay `kind` khác với profile nó đã ghim.

### 2.2 Profile và loại model

Profile mặc định `configs/reranker-stage-a-qwen3-0.6b.json` (SHA-256 `968f685df63252413f808ca12e44196b8911edd9a969e734687ca34aba69b614`):

- `Qwen/Qwen3-Reranker-0.6B` @ `e61197ed45024b0ed8a2d74b80b4d909f1255473`, Apache-2.0.
- Thư mục `models/embedding/qwen3-reranker-0.6b-bf16-cpu-eval` đã có trên đĩa từ D27. Bốn tệp ghim kích thước và SHA-256 giống hệt `configs/reranker-qwen-batch4-evaluation.json`; có test so chéo hai tệp.
- BF16, CPU, SDPA, `threads` 2 (theo điều kiện đo của ADR-221 PR 6), `micro_batch` 4, `max_candidates` 12, `max_pair_tokens` 1536.
- Token lớp `no` = 2152, `yes` = 9693; worker kiểm lại lúc nạp.

Trường `kind` chọn cài đặt:

| kind | Trạng thái | Ghi chú |
|---|---|---|
| `qwen3_yes_no` | Có, mặc định | Cách chấm chính thức của Qwen3-Reranker (§2.3) |
| `nemotron_rerank` | Để chỗ | Cross-encoder họ NVIDIA llama-nemotron-rerank. Checkpoint công bố kèm mã mô hình remote, runtime này từ chối, nên đợt sau phải viết lớp cho trọng số đã ghim, không dùng `trust_remote_code`. |
| `llama_cpp_rerank` | Để chỗ | Qwen3-Reranker-4B GGUF qua llama-server loopback trên GPU (theo bộ lập lịch GPU của ADR-223). Đã có báo cáo một số bản GGUF Qwen3-Reranker cho điểm gần 0 (ADR-221 §4.6), nên arm này **bắt buộc** có test parity với tham chiếu torch trước khi đo. |

Kind để chỗ vẫn qua được kiểm tra profile nhưng từ chối nạp với `reranker_kind_unavailable`. Như vậy profile có thể commit trước mà vẫn đóng an toàn. Đợt sau chỉ cần thêm lớp vào `KINDS` trong runtime, giữ nguyên giao thức: điểm trong [0, 1], số token chính xác, từ chối thay vì cắt.

#### 2.2.1 Ứng viên cho đợt sau (đã có trên đĩa, chưa có profile, chưa nạp)

Orchestrator đã tải ngày 2026-12-18 vào `models/candidates/rag/`, mỗi thư mục có `MANIFEST.json` ghim revision đầy đủ và SHA-256 từng tệp. ADR này không nạp và không đo các model này.

| Thư mục | Repository @ revision | Giấy phép | Dung lượng | Kiến trúc | Kind dự kiến |
|---|---|---|---|---|---|
| `llama-nemotron-rerank-1b-v2` | `nvidia/llama-nemotron-rerank-1b-v2` @ `828765652b05bd439c9789d2a6d093db1caa1443` | OpenMDW-1.1 | 2,48 GB | `LlamaBidirectionalForSequenceClassification`, attention hai chiều, pooling trung bình, một logit | `nemotron_rerank` |
| `nemotron-3.5-rerank-1b-bf16` | `nvidia/Nemotron-3.5-Rerank-1B-BF16` @ `d92998e5f2759b9668c592dc1a7bd41fc8448ef6` | OpenMDW-1.1 | 3,13 GB | `Mistral3ForSequenceClassification` (`model.py` remote), pooling trung bình | `nemotron_rerank` (biến thể) |
| `qwen3-vl-reranker-2b` | `Qwen/Qwen3-VL-Reranker-2B` @ `4bd860ac4f15ad1897a214615cccc700f8f71818` | Apache-2.0 | 4,27 GB | Qwen3-VL, đầu `1_LogitScore` | kind mới (họ Qwen) |

Cả hai checkpoint Nemotron đều kèm mã mô hình remote (`llama_bidirectional_model.py`, `model.py`). Runtime này không chạy `trust_remote_code`, nên lớp `nemotron_rerank` phải tự dựng mô hình từ lớp có sẵn của transformers (ví dụ Llama với mask hai chiều), nạp trọng số bằng `load_weights` đã ghim, rồi qua test parity với tham chiếu chạy riêng trong sandbox trước khi đo. Điểm vẫn là sigmoid của một logit (`SCORING["nemotron_rerank"]`).

Bằng chứng bên ngoài, chỉ để chọn thứ tự thử, không thay cho lần đo của ADR này: một benchmark tiếng Việt công khai (mẫu 3.370 truy vấn, độ sâu 50, tháng 12/2026) cho native-4 nDCG@10 khi rerank: llama-nemotron-rerank-1b-v2 78,5 (+6,6 so với không rerank), Nemotron-3.5-Rerank-1B 77,1 (+5,3), Qwen3-VL-Reranker-2B 76,9 (+5,1), Qwen3-Reranker-4B 75,6 (+3,8), Qwen3-Reranker-0.6B 73,2 (+1,4). Nghĩa là 0.6B, ứng viên mặc định theo quyết định chủ dự án, là ứng viên yếu nhất trong họ được phép. Đề xuất cho đợt sau: thêm arm `nemotron_rerank` với llama-nemotron-rerank-1b-v2 trước (1,24B tham số, bộ nhớ đỉnh khoảng 3,3 GiB theo benchmark đó, vẫn vừa trần CPU nếu nâng lên 6 GiB), rồi Qwen3-Reranker-4B trên GPU.

### 2.3 Cách chấm (Qwen3-Reranker, theo model card ở revision đã ghim)

- Mỗi cặp gồm ba đoạn, mỗi đoạn tokenize riêng với `add_special_tokens=False`:
  - tiền tố hệ thống chính thức ("Judge whether the Document meets the requirements…");
  - lượt người dùng `<Instruct>: {instruction}\n<Query>: {query}\n<Document>: {document}`, với instruction mặc định "Given a web search query, retrieve relevant passages that answer the query";
  - hậu tố `<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n`.
- Padding bên trái. Các cặp được xếp theo độ dài thành micro batch 4.
- Điểm = softmax([logit_no, logit_yes])[yes] ở vị trí cuối (`logits_to_keep=1`), tính bằng float32 ổn định.
- **Không cắt im lặng.** Chỉ cần một cặp vượt `max_pair_tokens` là cả yêu cầu bị từ chối (`rerank_token_limit`) trước khi chạy forward, và host giữ nguyên thứ tự dense. Mức 1536 đủ cho chunk 2048 byte (≤ 512 token, theo thang chunk của ADR-209) cộng truy vấn dài. Chỉ truy vấn rất dài (gần 4096 byte tiếng Việt) mới chạm trần.

### 2.4 Điểm cắm vào truy hồi

- `HarnessRetrievalService.operation` (`src/application/services/harness_index.py`): rerank chạy **sau** khi mọi ứng viên đã qua rào owner/namespace (filter Qdrant), journal (`state`, `source_sha256`, `generation`) và đối chiếu chunk với nguồn. Ứng viên trượt rào không bao giờ tới reranker; có test cho việc này.
- Qdrant trả tối đa `max(20, top_k·5)` ứng viên. Mười hai hit đầu sau bước kiểm được chấm trong **một lô mỗi truy vấn**, phần còn lại giữ chỗ phía sau.
- Mỗi hit được rerank mang thêm `rerank_score`. `score` (cosine) không đổi, nên `score=` mà model thấy ở đường tool vẫn là cosine.
- Payload có thêm `"reranked": true|false` **chỉ khi cờ bật**. Khi cờ tắt, payload giữ đúng hai khóa `hits` và `content_trust` như trước.
- Đường thụ động (`apps/harness/routes.py`):
  - chỉ khi retrieval khai báo `reranking` và payload báo `reranked: true` thì `floor_hits(..., ranked=True)` mới giữ thứ tự rerank;
  - quyết định S1/S2 (sàn 0,5 và cắt tương đối) vẫn tính trên cosine, nên tập hit được giữ không đổi, chỉ thứ tự, phần cắt `MAX_HITS` và số `[Rn]` theo rerank;
  - ngân sách thời gian chỉ dài thêm `RERANK_SECONDS` khi đang rerank.
- Đường tool `knowledge.search` / `file.search` nhận thứ tự đã rerank khi cờ bật. Byte kết quả tool đổi, nên muốn bật cần TPE-2-O3 + RG (ADR-221 D3).
- Fail open:
  - mọi lỗi giữ thứ tự gốc và chỉ ghi log mã hữu hạn: không khởi động được, hết giờ (`RERANK_SECONDS` = 10 s, tạm), bị từ chối, trả lời sai;
  - bị hủy thì lan truyền hủy và nhả admission;
  - log không chứa truy vấn hay văn bản đoạn.
- Ngắt mạch (`RerankBreaker`):
  - sau 3 lỗi liên tiếp (hết giờ, worker lỗi, trả lời sai; không tính lời từ chối như vượt trần token), rerank bị bỏ qua 300 s;
  - lý do: hết giờ thì worker bị giết, nên nếu reranker chậm hơn ngân sách thì mỗi truy vấn sẽ khởi động lại worker rồi lại hết giờ;
  - đóng lại sau thời gian chờ, và một lần thành công đặt lại bộ đếm.

### 2.5 Khi cờ tắt

- `HarnessIndexService.reranker()` trả `None` và không tạo đối tượng nào; không có tiến trình con.
- Payload, thứ tự hit, ngân sách thời gian và byte của khối bằng chứng thụ động giữ nguyên.
- Kiểm bằng `tests/test_retrieval_rerank.py`, test golden thụ động (`test_passive_guard_golden.py`, `test_context_baseline_golden.py`, `test_passive_decision_identity.py`) và bộ test đầy đủ (§6).

## 3. Tài nguyên

| | VRAM | RAM | Độ trễ |
|---|---|---|---|
| Qwen3-Reranker-0.6B CPU | 0 | VmHWM khoảng 1,6 GiB, VmPeak khoảng 2,3 GiB (chỉ báo, §5.4); trần 5 GiB | xem §5.4; ADR-221 PR 6 chốt ngân sách sau lần đo |

Đĩa: 1,19 GB, đã có từ D27, không tải thêm.

## 4. Rollback

`ASSISTANT_RAG_RERANK=0` (mặc định). Không có migration, collection hay dữ liệu nào bị đổi.

## 5. Đo offline (chưa chạy; để orchestrator chạy)

### 5.1 Thiết kế

`benchmarks/rag_rerank_offline.py`:

- Dùng ba corpus đã commit: `rag_hit5` (5 tài liệu, 40 câu hỏi, 20 lạc đề), `rag_hit5_v2` (8, 80, 60) và `rag_hit5_v3` (12, 120, 200). Tổng 240 câu có câu trả lời và 280 câu lạc đề.
- Mỗi corpus được index đúng như harness làm (cùng thang chunk, bộ đọc sandbox và encoder Qwen3-Embedding-0.6B) vào kho vector trong bộ nhớ. Không ghi Qdrant, không đụng dịch vụ chung.
- Mỗi câu chạy `operation` **một lần**. Mọi arm rerank đúng cùng danh sách hit đã kiểm nguồn bằng hook production `rerank_hits`.
- Mỗi arm là một profile (`--profile`, lặp lại được), ví dụ cùng model ở 2 và 4 luồng, hoặc Nemotron / 4B sau này.
- Chỉ số, theo arm × corpus × split × nhóm (lang, cross_lingual, style), dense so với rerank:
  - hit@1/3/4/5/10, MRR@10, nDCG@10, số câu thắng/thua theo MRR;
  - độ trễ rerank p50/p95/max, số token mỗi cặp, đếm kết quả;
  - VmHWM/VmPeak của worker.
- Báo cáo thêm, không dùng làm gate: AUROC có câu trả lời so với lạc đề của cosine top-1, rerank top-1 và **biên rerank top-1 trừ top-2**; khoảng tin cậy bootstrap phân tầng 95% (2000 vòng, seed 224) cho hiệu AUROC rerank − cosine; tách theo loại lạc đề.
- Đầu ra thô chỉ có id, khóa tài liệu, điểm và số token, không có văn bản. Tệp phải nằm ngoài git. Script từ chối chạy nếu `ASSISTANT_RAG_RERANK=1`.

### 5.2 Lệnh (khi máy rảnh: S0 `aevra-rag-s0` đã xong, không có lần đo nào khác)

```bash
cd /home/korosaki-ryukai/Workspace/Server/ai-rag1   # hoặc checkout production sau khi merge
mkdir -p ~/.cache/aevra-rag-rerank-offline
jq '.threads = 4' configs/reranker-stage-a-qwen3-0.6b.json \
  > ~/.cache/aevra-rag-rerank-offline/qwen3-0.6b-t4.json
PYTHONPATH=. CUDA_VISIBLE_DEVICES= nice -n 10 \
  /home/korosaki-ryukai/Workspace/Server/ai/.venv/bin/python benchmarks/rag_rerank_offline.py --live \
  --profile configs/reranker-stage-a-qwen3-0.6b.json \
  --profile ~/.cache/aevra-rag-rerank-offline/qwen3-0.6b-t4.json \
  --output ~/.cache/aevra-rag-rerank-offline/adr224-r1.json
```

- Kiểm worker thật trước (một lần nạp, khoảng 1,6 GiB RSS, CPU):
  `LOCAL_ASSISTANT_RERANK_LIVE=1 PYTHONPATH=.:tests nice -n 10 /home/korosaki-ryukai/Workspace/Server/ai/.venv/bin/python -m pytest -p no:cacheprovider --basetemp=$HOME/.cache/pt-rag1-live -q tests/test_rag_rerank_live.py` (xóa basetemp sau khi đọc).
- Chạy thử nhanh: thêm `--limit 3`.
- Worktree cần symlink `models -> /home/korosaki-ryukai/Workspace/Server/ai/models`, hoặc dùng `--model-dir` cho reranker. Encoder embedding luôn đọc `ROOT/models/embedding`.
- Ước lượng: khoảng 520 lượt rerank mỗi arm, khoảng 9–17 s mỗi lượt theo §5.4, tức 1,5–2,5 giờ mỗi arm, cộng thời gian index.
- Chỉ dùng CPU. Encoder ingestion (trần 8 GiB) và worker truy vấn (4 GiB) chạy cùng lúc.

### 5.3 Gate (theo plan RAG-1; báo cáo trong `gates_report_only`, quyết định do chủ dự án)

1. p95 rerank < 4 s cho 10–12 cặp.
2. RSS nằm trong trần.
3. Không nhóm nào mất hit@10.
4. Khoảng tin cậy của mức tăng AUROC không chứa 0.

Không chọn ngưỡng và không bật cờ nào từ kết quả này.

### 5.4 Số chỉ báo ngày 2026-12-17 (không phải lần đo đã đăng ký)

Lần thử trước trong worktree này đo bằng một script thăm dò riêng (không commit). Lần hoàn thiện ngày 2026-12-18 không chạy lại vì không được dùng CPU nặng khi S0 đang chạy, nên các số dưới đây chưa được kiểm chứng lại. Đo trên máy đang bận: S0 đang chạy trên CORE, load average 7–11, `nice -n 15`. Lô gồm 12 đoạn tổng hợp tiếng Việt khoảng 1969 byte, 569–580 token mỗi cặp, qua `RerankWorker` thật:

- 2 luồng: lượt đầu 31,2 s, lượt nóng 16,5 s và 16,7 s.
- 4 luồng: lượt đầu 46,2 s, lượt nóng 8,9 s.
- VmHWM 1,66 GiB, VmPeak 2,34 GiB.
- Nạp worker mất 16,8 s.

Lượt đầu chậm là chi phí khởi động lần đầu của kernel CPU. Nếu số này lặp lại trên máy rảnh thì **gate 1 (p95 < 4 s) sẽ trượt** với 0.6B trên CPU ở chunk 2048 byte. Khi đó có ba hướng, đều cần chủ dự án quyết:

- (a) arm Qwen3-Reranker-4B trên GPU qua bộ lập lịch (ADR-223);
- (b) rerank ít ứng viên hơn (ví dụ 6);
- (c) chỉ dùng rerank cho đường tool, nơi được phép chờ lâu hơn.

## 6. Kiểm tra phần mềm

Xem `dev_log/dev_log.md`, mục 2026-12-18 ADR-224. Tóm tắt:

- 5 tệp test riêng của ADR-224: 200 passed, 1 skipped (test live `tests/test_rag_rerank_live.py`, chỉ chạy khi `LOCAL_ASSISTANT_RERANK_LIVE=1`).
- TPE-2 (`benchmarks/tests/test_tpe2_*.py`, `test_tool_policy_tpe2.py`) cùng test golden và identity của đường thụ động, `test_passive_retrieval.py`, `test_harness_index_*.py`, `test_retrieval_startup.py`: 519 passed, 1 skipped. Không tạo lại golden nào.
- Bộ đầy đủ `tests benchmarks/tests`: 20659 passed, 403 skipped, 126 failed. Cả 126 lỗi thuộc tệp không import module nào bị sửa (trình duyệt, oracle coding, TTS, voice, integration live). Nguyên nhân là môi trường worktree: thiếu `data/backups` (gitignore), runtime trình duyệt không có, cờ live chưa bật.
- Toàn bộ là kiểm phần mềm bằng fake. Chưa có số chất lượng model.

## 7. Việc còn lại và quyết định của chủ dự án

1. Orchestrator chạy lệnh §5.2 khi máy rảnh rồi ghi kết quả vào mục §5.5 mới.
2. D5 (ADR-221): bật hay không, tùy kết quả §5.3.
3. Đợt sau: lớp `nemotron_rerank` (không remote code; ứng viên và thứ tự đề xuất ở §2.2.1) và `llama_cpp_rerank` (Qwen3-Reranker-4B GGUF, parity với torch, cần bộ lập lịch GPU của ADR-223), cùng profile ghim của chúng.
4. Ngân sách `RERANK_SECONDS` (tạm 10 s) và trần pipeline của ADR-221 §4.7 chỉ chốt sau lần đo.
