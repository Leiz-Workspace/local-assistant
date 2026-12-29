# ADR-211 bước 0: giao diện dùng chung cho các agent P5.1

> **2026-12-29: đã bị xóa bởi [ADR-248](248-fewer-switches.md);** xem ghi chú đầu ADR-211.

**Trạng thái:** đặc tả, chưa có code. Gốc `origin/production` `c5390e3`. Tài liệu này ghi đúng tên module, chữ ký hàm, định dạng tệp dữ liệu và quyền sở hữu tệp để agent A, B, C làm song song (ADR-211 §15). Đổi tên hay bỏ một tên được liệt kê ở đây cần báo cho mọi agent import nó.

**Quy tắc chung (nhắc lại từ nhiệm vụ):**
- Chỉ làm trong worktree được giao. Không commit, push hay đổi nhánh trừ khi orchestrator yêu cầu.
- `.venv` là symlink tới venv dùng chung mà app live đang chạy: không `uv sync`, `uv add`, `uv lock`, pip. Dùng `uv run --no-sync`.
- pytest: `-p no:cacheprovider --basetemp ~/.cache/claude-pytest-<duy-nhất>`, xóa thư mục đó sau khi đọc kết quả; chỉ chạy các tệp test liên quan; `PYTHONHASHSEED=0` khi dùng `-n`.
- Không dừng hay khởi động lại dịch vụ dùng chung hay stack Aevra.
- Không đọc `~/.config/aevra/stacks/common.env` hay bất kỳ `.env` nào. Kho là công khai: không dữ liệu cá nhân, đường dẫn nhà, hostname hay bí mật trong tệp commit.
- Không sửa `dev_log/dev_log.md`.
- Code, định danh và chú thích code bằng tiếng Anh, không icon. Tài liệu bằng tiếng Việt có đủ dấu.
- Ruff trên mọi tệp `.py` đã đổi: `uv tool run --offline ruff check --isolated --select E4,E7,E9,F <tệp>` và `uv tool run --offline ruff format --check <tệp>`.

**Không được đổi (mọi agent):** `MEASURED_POLICY`, `ACTION_POLICY`, `CREATE_ACTION_POLICY`, `CREATE_FORMAT_RULE`, `ROUTER_BLOCK`, `TRANSFORM_RULE`, `DATA_TAGS`, `MAX_ITEMS`, thứ tự `EXTRA_ITEMS`, `MAX_CREATE_ITEMS`, thứ tự `CREATE_TOOLS`, `DECISION_TOKENS`, `capability_router.widen` và mọi hàm của `creation_intent`, `code_intent`, `memory_intent`, `transform_intent` (chỉ được gọi, không được sửa), `p5_prompt_digests()`, `p5_heldout_digests()`, `benchmarks/fixtures/tpe2_p5_prompts.json`, `benchmarks/fixtures/tpe2_p5_heldout_prompts.json`, `benchmarks/fixtures/tpe2_request_digests_p4.json`.

---

## 1. `apps/harness/assistant_flags.py` (chủ: B)

Thêm, theo đúng mẫu hiện có:

```python
DECISION_LAYER_ENV = "ASSISTANT_DECISION_LAYER"

FLAGS = (
    ("skills_claude_dir", SKILLS_CLAUDE_DIR_ENV),
    ("skill_catalog", SKILL_CATALOG_ENV),
    ("transform_tools", TRANSFORM_TOOLS_ENV),
    ("agent_router", AGENT_ROUTER_ENV),
    ("decision_layer", DECISION_LAYER_ENV),   # new, last
)

def decision_layer(environ=None) -> bool
    """Read ASSISTANT_DECISION_LAYER: the local System One decision layer (ADR-211)."""
```

- Chỉ `""`, `"0"`, `"1"`; giá trị khác ném `RuntimeError("decision_layer_flag_invalid")`.
- `read_all()` tự có khóa `decision_layer`.
- `scripts/aevra_stack.py`: thêm `"ASSISTANT_DECISION_LAYER": "decision_layer_flag_invalid"` vào `P5_FLAGS`.
- `stacks/common.env.example`: thêm một đoạn chú thích sau đoạn P5 và dòng `# ASSISTANT_DECISION_LAYER=1` (dạng chú thích, mặc định tắt). Nội dung chú thích: lớp quyết định cục bộ trên CPU (e5-small), fail-open về regex, khoảng 0,5 GiB RAM khi bật, chỉ bật sau cổng ADR-211 §13.4; với `ASSISTANT_AGENT_ROUTER=1` thì router chỉ chạy ở lượt không chắc.
- `docs/AEVRA_STACKS_RUNBOOK.md`: một dòng trong bảng cờ.

## 2. `src/application/ports/decision_encoder.py` (chủ: A, bước A0)

```python
from typing import Protocol, Sequence
import numpy as np

class DecisionEncoder(Protocol):
    """Encode short texts into L2-normalised float32 vectors on CPU (ADR-211 §8)."""

    model_id: str        # e.g. "e5-small-int8"
    fingerprint: str     # sha256 hex of profile + runtime + preprocessing
    dimension: int       # 384 for e5-small

    def encode_queries(self, texts: Sequence[str]) -> np.ndarray: ...
        # shape (len(texts), dimension), float32, unit norm; prefix "query: "
    def encode_passages(self, texts: Sequence[str]) -> np.ndarray: ...
        # same; prefix "passage: " (skill cards only)
```

## 3. `src/application/services/decision_layer.py` (chủ: A; kiểu dữ liệu và hằng số ở bước A0)

Module thuần: không I/O, không gọi mô hình, không đọc môi trường. Được import `numpy`. Import `capability_router.Route` và các hằng số của `transform_intent` (`TARGET_WORDS`, `HOW_TO`, `fold`) và `tool_registry.CREATE_TOOLS` chỉ qua tham số hoặc import lười nếu có vòng import.

### 3.1 Hằng số

| Tên | Giá trị |
|---|---|
| `GROUP_LABELS` | `("none", "image", "document:docx", "document:xlsx", "document:md", "document:csv", "document:pdf", "document:pptx", "compute", "memory", "convert", "edit_docx")` |
| `FILE_LABELS` | `("none", "create", "convert", "edit", "overwrite")` |
| `SOURCE_FILE_OPS` | `frozenset({"convert", "edit", "overwrite"})` |
| `STAGES` | `("regex", "knn", "skill", "router", "rule")` |
| `STATES` | `("off", "loading", "ready", "unavailable")` |
| `UNAVAILABLE_REASONS` | `("config_invalid", "bank_sha_mismatch", "artifact_mismatch", "memory_low", "import_failed", "load_failed")` |
| `SOURCE_KINDS` | `("kept", "inline", "artifact")` |
| `DECISION_SECONDS` | `0.25` |
| `MAX_DECISION_TOKENS` | `128` (`HEAD_TOKENS = 64`, `TAIL_TOKENS = 64`) |
| `DELTA_UNCERTAIN` | `0.15` |
| `SKILL_DELTA_UNCERTAIN` | `0.03` |
| `MAX_SOURCES` | `8` |
| `MAX_SKILL_CARDS` | `capability_router.MAX_SKILL_ROUTES` (24) |
| `SKILL_CARD_CACHE` | `128` |
| `NEAR_DUPLICATE_COSINE` | `0.92` |
| `NEAR_DUPLICATE_JACCARD` | `0.6` |
| `NEAR_DUPLICATE_MIN_WORDS` | `4` |
| `MEMORY_FLOOR_BYTES` | `1536 * 1024**2` |
| `RSS_BUDGET_MIB` | `600` |
| `DECISION_P95_SECONDS` | `0.05` |

### 3.2 Kiểu dữ liệu (tất cả `@dataclass(frozen=True, slots=True)`)

```python
class SourceFact:
    suffix: str                          # lowercased file suffix without dot, e.g. "txt"
    kind: str                            # one of SOURCE_KINDS

class RegexFacts:
    requested_create: frozenset[str]     # CreationFlags.for_request(...).requested or frozenset()
    code: bool                           # code_intent(...)
    memory: bool                         # memory_intent(latest)
    arithmetic: bool                     # arithmetic_expression(latest) is not None
    transform_kind: str | None           # transform_intent(...).kind or None
    transform_targets: frozenset[str]    # transform_intent(...).targets or frozenset()
    overwrite: bool                      # overwrite_intent(latest)
    deliberate: bool                     # deliberate_intent(latest)
    short_reply: bool                    # creation_intent reply rule (REPLY_MAX_WORDS, AGREE_WORDS)

class DecisionInput:
    text: str                            # user_words(latest): trailing [Host: ...] blocks removed
    sources: tuple[SourceFact, ...]      # at most MAX_SOURCES
    groups: tuple[str, ...]              # routes.router_groups(...) of this turn, "none" first
    skill_cards: tuple[tuple[str, str], ...]   # (name, escaped description) of the trimmed catalog
    convert_targets: frozenset[str]      # union of CONVERT_PAIRS targets of the sources' suffixes
    regex: RegexFacts

class HeadResult:
    label: str
    score: float                         # vote share (kNN) or cosine (skill head)
    margin: float                        # top1 - top2
    second: str
    accepted: bool
    uncertain: bool

class Thresholds:
    k: int
    temperature: float
    group_accept: float
    group_margin: float
    file_accept: float
    file_margin: float
    skill_accept: float
    skill_margin: float

class DecisionConfig:
    schema: int                          # 1
    version: str
    model_id: str                        # "e5-small-int8" or "e5-base-int8"
    max_tokens: int                      # == MAX_DECISION_TOKENS
    threads: int                         # 2
    bank_path: str                       # repo-relative
    bank_sha256: str
    thresholds: Thresholds
    cross_encoder: bool                  # must be False in P5.1
    sha256: str                          # canonical JSON digest of decision.json

class Exemplar:
    id: str
    lang: str                            # "vi" | "en"
    text: str
    group: str                           # GROUP_LABELS
    file: str | None                     # FILE_LABELS when source, else None
    source: bool
    tags: tuple[str, ...]

class ExemplarBank:
    version: str
    items: tuple[Exemplar, ...]
    sha256: str

class Decision:
    group: str
    file_op: str                         # FILE_LABELS
    targets: frozenset[str]
    withheld_create: frozenset[str]      # keys of tool_registry.CREATE_TOOLS
    deliberate: bool
    confidence: float
    margin: float
    stage: str                           # STAGES
    uncertain: bool
    router_consulted: bool
    bank_sha256: str

    def route(self) -> "Route | None":
        """Route(group, deliberate) for capability_router.widen; None when it adds nothing."""

class DecisionConfigError(ValueError):
    code: str                            # one of UNAVAILABLE_REASONS
```

### 3.3 Hàm

```python
def user_words(text: str) -> str
    """Strip trailing [Host: ...] blocks the host appends to the user's message."""

def overwrite_intent(text: str) -> bool          # ADR-211 §6.2
def deliberate_intent(text: str) -> bool         # ADR-211 §6.4
def short_reply(text: str) -> bool               # reuse creation_intent.REPLY_MAX_WORDS / AGREE_WORDS

def bank_sha256(bank: dict) -> str
    """sha256 of json.dumps(bank, ensure_ascii=False, sort_keys=True, separators=(",", ":"))."""
def config_sha256(config: dict) -> str           # same canonical form
def load_bank(raw: bytes) -> ExemplarBank        # validates §7 of this note; DecisionConfigError
def load_config(raw: bytes) -> DecisionConfig    # validates §6 of this note; DecisionConfigError

def truncate_ids(ids: list[int], max_tokens: int = MAX_DECISION_TOKENS) -> list[int]
    """Keep all ids when short, else the first HEAD_TOKENS and the last TAIL_TOKENS."""

def knn_head(query, vectors, labels, allowed, *, k, temperature, accept, margin) -> HeadResult
    """Weighted kNN vote (ADR-211 §5 [3]); labels outside `allowed` count as "none"."""

def skill_head(query, card_vectors, names, *, accept, margin) -> HeadResult | None
    """Cosine to skill cards (ADR-211 §5 [3s]); None without cards."""

def convert_targets_in(text: str, allowed: frozenset[str]) -> frozenset[str]

def withheld_for(file_op: str, targets: frozenset[str], regex: RegexFacts,
                 create_tools: Mapping[str, str]) -> frozenset[str]
    """ADR-211 §6.1: convert -> create tools of the target kinds; edit/overwrite -> every
    requested create tool; anything else -> frozenset()."""

def decide(inp: DecisionInput, *, group: HeadResult | None, file: HeadResult | None,
           skill: HeadResult | None, bank_sha256: str,
           create_tools: Mapping[str, str]) -> Decision
    """Combine the signals in the fixed order of ADR-211 §5 [4]-[6] and §6.1."""

def apply_router(decision: Decision, route: "Route | None", inp: DecisionInput,
                 create_tools: Mapping[str, str]) -> Decision
    """ADR-211 §5 [7] and §6.3: drop image/document:* routes under a source file op."""

def audit_fields(decision: Decision | None, *, state: str, ms: int, sources: int) -> dict
    """Closed agent_decision record: no text, names, ids or vectors (skill as name digest)."""
```

Bất biến phải có test: với mọi đầu vào, `decide(...)` và `apply_router(...)` không bao giờ trả `group` là `image` hay `document:*` khi `inp.sources` khác rỗng và `file_op ∈ SOURCE_FILE_OPS`; `withheld_create` luôn rỗng khi `inp.sources` rỗng; `withheld_create ⊆ CREATE_TOOLS`.

## 4. `src/infrastructure/e5_decision_encoder.py` (chủ: A)

```python
ROOT = Path(__file__).resolve().parents[2]
PROFILES = ROOT / "configs/embedding-candidates.json"
MODEL_CACHE = ROOT / "models/embedding"

class DecisionEncoderError(RuntimeError):
    code: str   # "artifact_mismatch" | "import_failed" | "load_failed" | "input_invalid"

class E5DecisionEncoder:          # implements ports.decision_encoder.DecisionEncoder
    def __init__(self, profile: Mapping, *, model_root: Path = MODEL_CACHE,
                 threads: int = 2, max_tokens: int = MAX_DECISION_TOKENS) -> None
    @classmethod
    def from_candidates(cls, model_id: str = "e5-small-int8", *, root: Path = ROOT,
                        threads: int = 2, max_tokens: int = MAX_DECISION_TOKENS) -> "E5DecisionEncoder"
    model_id: str
    fingerprint: str
    dimension: int
    def encode_queries(self, texts: Sequence[str]) -> np.ndarray
    def encode_passages(self, texts: Sequence[str]) -> np.ndarray
```

- Import `onnxruntime` và `tokenizers` bên trong `__init__` (lười); `ImportError` thành `DecisionEncoderError("import_failed")`.
- Kiểm kích thước và SHA-256 mọi artifact trong hồ sơ trước khi nạp (như `scripts/embedding_runtime.verify_artifacts`, nhưng code nằm trong `src/infrastructure`; không import từ `scripts/`).
- `SessionOptions`: `intra_op_num_threads = threads`, `inter_op_num_threads = 1`, `ORT_SEQUENTIAL`, providers chỉ `["CPUExecutionProvider"]`, kiểm `get_providers()`.
- Tokenizer: không padding; cắt bằng `decision_layer.truncate_ids` trên id nội dung, rồi thêm token đặc biệt; lô tối đa 16; pooling trung bình theo attention mask, chuẩn hóa L2 (như `mean_normalize`), kiểm số hữu hạn.
- `fingerprint`: SHA-256 của JSON chuẩn gồm hồ sơ, `max_tokens`, `HEAD_TOKENS`, `TAIL_TOKENS`, tiền tố, pooling, phiên bản `onnxruntime`/`tokenizers`/`numpy`.
- Không log văn bản.

## 5. `apps/harness/decision_runtime.py` (chủ: B)

```python
DECISION_CONFIG = ROOT / "configs/decision/decision.json"

class DecisionRuntime:
    def __init__(self, *, config_path: Path = DECISION_CONFIG,
                 encoder_factory: Callable[[DecisionConfig], DecisionEncoder] | None = None,
                 memory_available: Callable[[], int] | None = None) -> None
    state: str                     # decision_layer.STATES
    reason: str | None             # decision_layer.UNAVAILABLE_REASONS or None
    config: DecisionConfig | None
    bank: ExemplarBank | None

    def start(self) -> None
        """Idempotent; loads in one background thread: memory floor, config, bank (sha),
        encoder, bank vectors (batches of 16), then state = "ready"."""
    async def wait_ready(self, timeout: float) -> bool      # runner and tests only
    async def decide(self, inp: DecisionInput) -> tuple[Decision | None, float]
        """kNN decision (no router) and its seconds; None unless ready, on timeout
        (DECISION_SECONDS) or on any error. Runs on the runtime's own one-thread executor."""
    def status(self) -> dict       # {"enabled", "state", "reason", "model", "bank"}
    def close(self) -> None

def decision_runtime(app) -> DecisionRuntime | None        # app.state.decision_runtime
```

- `encoder_factory` mặc định: `E5DecisionEncoder.from_candidates(config.model_id, threads=config.threads, max_tokens=config.max_tokens)`. Test truyền encoder giả tất định.
- `memory_available` mặc định đọc `MemAvailable` trong `/proc/meminfo`; dưới `MEMORY_FLOOR_BYTES` thì `unavailable/memory_low`.
- Bộ nhớ đệm vector thẻ skill: LRU `SKILL_CARD_CACHE` mục, khóa SHA-256 của `name + "\n" + description`.
- Không tệp đệm trên đĩa.

## 6. `configs/decision/decision.json` (chủ: A; giá trị do hiệu chỉnh)

```json
{
  "schema": 1,
  "version": "p51-v1",
  "model": {"id": "e5-small-int8", "profile": "configs/embedding-candidates.json",
            "max_tokens": 128, "threads": 2},
  "bank": {"path": "configs/decision/exemplars.json", "sha256": "<64 hex>"},
  "knn": {"k": 10, "temperature": 0.02},
  "group": {"accept": 0.0, "margin": 0.0},
  "file": {"accept": 0.0, "margin": 0.0},
  "skill": {"accept": 0.0, "margin": 0.0},
  "uncertain": {"delta": 0.15, "skill_delta": 0.03},
  "cross_encoder": {"enabled": false},
  "calibration": {"date": "YYYY-MM-DD", "sets": ["P5/dev", "TPE2/540"],
                  "report": "docs/P51_DECISION_CALIBRATION.md",
                  "result_sha256": "<64 hex of the calibration output JSON>"}
}
```

- Giá trị số ở trên chỉ là chỗ giữ; giá trị thật do `decision_calibrate.py` chọn theo ADR-211 §9.3.
- `load_config` từ chối: khóa thiếu/thừa, `schema != 1`, `model.id ∉ {"e5-small-int8", "e5-base-int8"}`, `max_tokens != 128`, `uncertain.delta != DELTA_UNCERTAIN`, `uncertain.skill_delta != SKILL_DELTA_UNCERTAIN`, `cross_encoder.enabled` khác `false`, ngưỡng ngoài `[0, 1]`, `k` ngoài `{5, 10, 15}`, `temperature` ngoài `{0.01, 0.02, 0.05}`.
- `sha256` của cấu hình là `config_sha256` trên đối tượng đã parse.

## 7. `configs/decision/exemplars.json` (chủ: A)

Định dạng ở ADR-211 §7.1. Ràng buộc `load_bank`:
- khóa gốc đúng `schema`, `version`, `group_labels`, `file_labels`, `items`; `group_labels == GROUP_LABELS`, `file_labels == FILE_LABELS`;
- mỗi mục có đúng khóa `id`, `lang`, `text`, `group`, `file`, `source`, `tags`; `id` khớp `^(vi|en)-[0-9]{4}$` và duy nhất; `lang ∈ {"vi", "en"}`; `text` 3-300 ký tự, không có `[Host:`, `http://`, `https://`; `group ∈ GROUP_LABELS`; `file ∈ FILE_LABELS` khi `source` đúng, `null` khi sai; `tags ⊆ {"hard_negative", "unaccented", "short", "long"}`;
- tổng ≤ 4000 mục; kích thước tối thiểu ở ADR-211 §7.2 do test của A kiểm (không phải `load_bank`).

## 8. `src/application/services/tool_registry.py` (chủ vùng: B)

```python
class ToolRegistry:
    def __init__(..., route=None, withheld_create: frozenset[str] = frozenset()): ...
```

- Lưu `self.withheld_create = frozenset(name for name in withheld_create if name in CREATE_TOOLS)`.
- Trong `_build`, ở vòng lặp `for name, explicit in CREATE_TOOLS.items()`, bỏ qua `name in self.withheld_create` **trước** kiểm `allows`, cùng chỗ với phép bỏ `claimed`. Không chỗ nào khác đọc nó.
- `withheld_create` rỗng thì `_specs` giống hệt (test).

## 9. `apps/harness/routes.py` (chủ vùng: B)

Hàm mới:

```python
def turn_file_sources(request, owner, body) -> tuple[SourceFact, ...]
    """Every file the turn carries (ADR-211 §5 [2]): kept uploads, inline attachments, then
    artifacts of earlier tool runs still held for the owner; suffix and kind only, at most
    MAX_SOURCES, newest first. Audit: counts only."""

def decision_input(service, request, owner, body, messages, latest, *,
                   skill_view, transform_sources, sources) -> DecisionInput

async def turn_decision(service, request, owner, body, messages, latest, options, *,
                        memory_store=None, skill_view=None, transform_sources=()) -> Decision | None
    """ADR-211 §5 and §10.3: runtime.decide(); when uncertain and agent_router(), the
    existing turn_route() and decision_layer.apply_router(); sets request.state.agent_route
    and request.state.agent_routed_skill exactly as turn_route does, so with_route() and
    R6 keep working; writes meter["decider"] and the agent_decision audit line."""
```

Thay đổi trong `run_agent_registry` (chỉ vùng này):

```python
if assistant_flags.decision_layer():
    decision = await turn_decision(service, request, owner, body, messages, latest, options,
                                   memory_store=memory_store, skill_view=skill_view,
                                   transform_sources=sources)
    route = decision.route() if decision is not None else None
    withheld = decision.withheld_create if decision is not None else frozenset()
else:
    route = await turn_route(...)          # unchanged ADR-210 path
    withheld = frozenset()
...
registry = ToolRegistry(..., route=route, withheld_create=withheld)
```

- `router_groups(...)` dùng lại nguyên vẹn làm `DecisionInput.groups`.
- `RegexFacts` tính bằng đúng các lời gọi registry đang dùng (`creation_flags().for_request(...)`, `code_intent(...)`, `memory_intent(latest)`, `arithmetic_expression(...)`, `turn_transform_intent(...)`); được tính lại, không đổi các lời gọi hiện có.
- `agent_seconds()`: cộng `decision_layer.DECISION_SECONDS` khi `assistant_flags.decision_layer()`.
- `/status`: thêm `decision_layer=` từ `DecisionRuntime.status()` hoặc `{"enabled": False, "state": "off", ...}`.
- `apps/harness/main.py` lifespan, ngay sau `assistant_flags.read_all()`: nếu `decision_layer()` thì `app.state.decision_runtime = DecisionRuntime(); app.state.decision_runtime.start()`; khi tắt app thì `close()`.

## 10. Runner `benchmarks/scripts/tpe2_production_o2.py` (chủ: C; bước C0 là hằng số và hàm nạp)

### 10.1 Hằng số và nạp held-out

```python
P51_HELDOUT_FILE = FIXTURES / "tpe2_p51_heldout_prompts.json"
P51_HELDOUT = json.loads(P51_HELDOUT_FILE.read_text(encoding="utf-8"))
P51_HELDOUT_STRATA = ("SH51", "NLH51", "TH51", "WH51")
P51_HELDOUT_BASE = {"SH51": "SK", "NLH51": "NL", "TH51": "TF", "WH51": "WO"}
P51_WH_TXT_ID = FIXTURE_FILE_ID          # the W host-note file id, public-fixture.txt

def p5_stratum(stratum: str) -> str
    # P5_HELDOUT_BASE first, then P51_HELDOUT_BASE, else the stratum itself

def p51_heldout_cases() -> tuple[Case, ...]
    # tuple(_p5_strata_cases(P51_HELDOUT, P51_HELDOUT_STRATA))

def p51_heldout_digests() -> dict[str, str] | None
    # None while every list is empty; groups f"{stratum}/{language}" = _prompt_digest(items)
    # for stratum in P51_HELDOUT_STRATA, language in ("vi", "en") in fixture order;
    # "P51H/all" = sha256(json.dumps(groups, sort_keys=True))
```

- `_p5_strata_cases`: thêm nhánh `elif kind == "WO": tools, meta = (), {"source": item["source"], "overwrite": True}`. Ca `NL` âm (không `tool`) vẫn là `negative`.
- Mở rộng `P5_ALL_STRATA += P51_HELDOUT_STRATA`, `P5_SKILL_STRATA |= {"SH51"}`, `P5_TRANSFORM_STRATA |= {"TH51", "WH51"}`. `P5_STRATA`, `P5_HELDOUT_STRATA`, `p5_prompt_digests()`, `p5_heldout_digests()` không đổi.
- `p5_source(case)`: trả `None` cho nguồn `txt` (không có tệp kept; W dùng dòng ghi chú host).
- `prompt_for(case)`: ca WH51 nguồn `txt` thêm `ATTACHMENT_NOTE[case.language].format(file_id=FIXTURE_FILE_ID)` như `FILE_STRATA`.
- `expected_tools` và `p5_accepted_runs`: `WO` cho `()` và `frozenset({()})`.
- `select_cases`: nối `p51_heldout_cases()`.
- `parse_args`: thêm bốn tầng P51H vào lựa chọn; từ chối chạy một tầng P51H rỗng (như P5).

### 10.2 Định dạng bản ghi `benchmarks/fixtures/tpe2_p51_heldout_prompts.json`

Bản giữ chỗ đã có trong worktree (mọi danh sách rỗng, `registered: null`). Tác giả mù chỉ điền danh sách và đặt `registered` thành ngày đăng ký (chuỗi `YYYY-MM-DD`), không đổi khóa khác.

```json
{
  "schema": 1,
  "registered": "YYYY-MM-DD",
  "note": "…",
  "sizes": {"SH51": {"vi": 10, "en": 10}, "NLH51": {"vi": 25, "en": 25},
            "TH51": {"vi": 10, "en": 10}, "WH51": {"vi": 10, "en": 10}},
  "item_shapes": {…},
  "SH51":  {"vi": [{"prompt": "…", "skill": "meeting-minutes"}, …], "en": […]},
  "NLH51": {"vi": [{"prompt": "…", "tool": "image.generate"}, {"prompt": "…", "tool": null}, …], "en": […]},
  "TH51":  {"vi": [{"prompt": "…", "kind": "convert", "source": "xlsx", "target": "csv"},
                   {"prompt": "…", "kind": "edit", "source": "docx", "target": null}, …], "en": […]},
  "WH51":  {"vi": [{"prompt": "…", "source": "txt"}, …], "en": […]}
}
```

Mục SH51, NLH51, TH51 có đúng hình dạng mục SH, NLH, TH của `tpe2_p5_heldout_prompts.json`, nên `_p5_strata_cases` đọc được không cần đổi ngoài nhánh `WO`. Ràng buộc nội dung: ADR-211 §13.6 (kích thước, phân bố loại, nguồn, cặp `CONVERT_PAIRS`, câu vi có dấu).

### 10.3 Nguồn quyết định của ca

```python
def decision_sources_for(case) -> tuple[SourceFact, ...]
    # F, L, W, and WH51 with source "txt": (SourceFact("txt", "kept"),)
    # TF, TN, TH, TH51, WH51 with md/xlsx/docx: (SourceFact(<suffix>, "kept"),)
    # XF: (SourceFact("csv", "kept"),); XFI, XFIH: (SourceFact("csv", "inline"),)
    # everything else: ()
```

### 10.4 CLI và chạy

- `--decision {off,e,h}` (mặc định `off`). `--router on` chỉ hợp lệ với `--decision off`.
- `e`/`h`: tạo `DecisionRuntime` (cùng `configs/decision/decision.json`), `start()`, `await wait_ready(60)`; không `ready` thì thoát với mã lỗi, không chạy ca nào.
- Mỗi ca: dựng `DecisionInput` như production (`router_groups_for(registry_inputs)`, `decision_sources_for(case)`, `RegexFacts` từ các hàm production), gọi `runtime.decide`; với `h` và `uncertain`, gọi `route_case(...)` hiện có rồi `decision_layer.apply_router`. Áp `Decision.route()` vào `case_registry(route=...)` và `withheld_create` vào `RecordedRegistry` (C thêm tham số tương ứng, truyền xuống `ToolRegistry`).
- R6: skill được quyết định hay route được chọn cho lượt như nhánh router hiện có trong `run_case`.

### 10.5 Hàng, metadata và đo

Khóa hàng mới (ADR-211 §13.1): `decision_state`, `decision_stage`, `decision_group`, `decision_file_op`, `decision_score`, `decision_margin`, `decision_uncertain`, `decision_withheld` (danh sách tên, sắp xếp), `decision_seconds`, `router_consulted`, `ROUTER_ROW_KEYS`, `decision_prompt_n`, `decision_cache_n`, `decision_timing_records`, `regex_offered`, `offered`. Chỉ có ở hàng khi `--decision != off` hoặc ca thuộc P51H.

```python
class PlanTimingsRecorder(logging.Handler):
    """Collect (prompt_n, cache_n) of product_plan_timings records of one case, in order."""
    def reset(self) -> None
    def records(self) -> list[tuple[int, int]]

def skill_activated(row) -> bool          # expected skill loaded, or routed/decided and applied (R6)
def any_skill_activation(row) -> bool     # any skill.load or applied skill route/decision
def p51_measures(rows) -> dict            # ADR-211 §13.4 corrected measures (software counts)
def p51_heldout_measures(rows) -> dict    # SH51, NLH51, TH51, WH51
def p51_added_latency(on_rows, off_rows) -> dict
    # pairs by case_id over BASE_STRATA; added = decision_seconds + (router_seconds if
    # router_consulted else 0) + seconds_on - seconds_off; {"pairs", "p50", "p95", "pass"}
def p51_verdict(rows, *, identity=None, baseline=None, off_rows=None) -> dict
    # keys "1_transform" … "8_resources"; None where not evaluable

P51_GATES = {
    "base_completed_min": 471,
    "tf_recall_per_language": 0.85, "args_valid_min": 0.97,
    "tn_transform_max_per_language": 1, "th51_min": 17,
    "base_skill_activation_max": 5, "sk_activation_per_language": 0.85,
    "sn_activation_max_per_language": 1, "sh51_min": 17,
    "unnecessary_max": 0.15, "nln_unnecessary_case_rate_max": 0.15,
    "nl_recall_per_language": 0.85, "nl_kind_min_per_language": 8,
    "nln_offered_or_called_max_per_language": 1,
    "nlh51_positive_min": 0.85, "nlh51_negative_max": 2,
    "wh51_create_called_max": 0, "wh51_create_offered_max_per_language": 1,
    "wh51_completed_min": 18,
    "decision_not_ready_max": 0.02, "router_not_ok_max": 0.02,
    "added_p50_max": 0.5, "added_p95_max": 1.0, "decision_p95_max": 0.05,
    "prefix_reuse_diagnostic": 0.8,
    "rss_delta_mib_max": 600, "warm_seconds_max": 10,
}
```

Metadata `result["metadata"]["p51"]`: `arm`, `decision_config_sha256`, `bank_sha256`, `model_id`, `model_fingerprint`, `thresholds`, `heldout_prompt_sha256` (`p51_heldout_digests()`), `heuristics_sha256` (`decision_layer.heuristics_sha256()`), `decision_layer_sha256` (SHA-256 của tệp `decision_layer.py`), `decision_rss_delta_mib`, `decision_warm_seconds`.

`summarize()` và `p5_verdict()` của hàng cũ không đổi (test ghim).

## 11. Script của A

```
uv run --no-sync python -m benchmarks.scripts.decision_calibrate \
    --model e5-small-int8 --output <ngoài git>/calibration.json [--write-config]
```
- Chạy phát lại offline ADR-211 §9.2 trên dev được phép (§9.1), duyệt lưới §9.3, in bảng tóm tắt (chỉ số đếm, không văn bản prompt), ghi JSON đầy đủ ra `--output`; `--write-config` ghi `configs/decision/decision.json` với tham số chọn và `result_sha256` của tệp output.
- Không gọi CORE, không mạng.

```
uv run --no-sync python -m benchmarks.scripts.decision_bank_overlap \
    --against registered|p51h [--bank configs/decision/exemplars.json] --output <path> [--remove]
```
- `registered`: mọi prompt runner liệt kê ở ADR-211 §7.4. `p51h`: chỉ `p51_heldout_cases()` (agent M).
- Đầu ra JSON: `{"violations": [{"exemplar": id, "case": case_id, "rule": "exact|jaccard|cosine", "value": float}], "max_cosine": {"<tập>": {"p50", "p95", "max"}}}`; không văn bản prompt hay exemplar. Mã thoát 1 khi có vi phạm.
- `--remove` (chỉ M, chỉ với `p51h`): ghi lại bộ không có các id vi phạm, cập nhật `bank.sha256` trong `decision.json`, in SHA mới và số mục bị xóa.

## 12. Quyền sở hữu tệp

| Agent | Tạo mới | Sở hữu trọn | Vùng trong tệp dùng chung |
|---|---|---|---|
| A | `src/application/ports/decision_encoder.py`, `src/application/services/decision_layer.py`, `src/infrastructure/e5_decision_encoder.py`, `configs/decision/exemplars.json`, `configs/decision/decision.json`, `benchmarks/scripts/decision_calibrate.py`, `benchmarks/scripts/decision_bank_overlap.py`, `docs/P51_DECISION_CALIBRATION.md`, `tests/test_decision_layer.py`, `tests/test_decision_bank.py`, `tests/test_e5_decision_encoder.py`, `benchmarks/tests/test_decision_bank_overlap.py` | — | — |
| B | `apps/harness/decision_runtime.py`, `tests/test_decision_runtime.py`, `tests/test_routes_decision.py`, `tests/test_tool_registry_withheld.py` | `apps/harness/assistant_flags.py`, `scripts/aevra_stack.py`, `stacks/common.env.example`, `docs/AEVRA_STACKS_RUNBOOK.md` | `apps/harness/routes.py`: `turn_file_sources`, `decision_input`, `turn_decision`, khối chọn route trong `run_agent_registry`, `agent_seconds`, `/status`; `apps/harness/main.py`: lifespan; `src/application/services/tool_registry.py`: tham số `withheld_create` và một dòng bỏ qua trong `_build`; test cờ/stack hiện có: chỉ thêm ca |
| C | `benchmarks/tests/test_tpe2_request_identity_p51.py`, `benchmarks/tests/test_tpe2_p51_runner.py`, `benchmarks/tests/test_tpe2_p51_heldout.py` (khung) | `benchmarks/fixtures/tpe2_p51_heldout_prompts.json` (chỉ khung; nội dung là của W) | `benchmarks/scripts/tpe2_production_o2.py`: mọi phần P51 ở §10 của tài liệu này |
| W | — | nội dung `tpe2_p51_heldout_prompts.json` | bảng digest ADR-211 §13.6; mục đăng ký P5.1 trong `docs/TPE2_O2_RESULT.md`; hằng số digest trong `test_tpe2_p51_heldout.py` |
| M | `docs/P51_DECISION_LAYER_RESULT.md` | dữ liệu ngoài git | — |
| Orchestrator | — | `pyproject.toml` (chuyển `onnxruntime`, `tokenizers` sang `dependencies`), `uv.lock`, `dev_log/dev_log.md` | — |

Thứ tự: A0 (§2 và §3.1-§3.2 của tài liệu này, không logic) và C0 (§10.1, không đo) trước; B và C import kiểu của A0. Một agent cần đổi vùng của agent khác thì báo orchestrator, không tự sửa.
