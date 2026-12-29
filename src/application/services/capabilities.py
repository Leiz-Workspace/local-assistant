"""One capability registry: every built-in agent tool and /command as frozen data (ADR-210 §8).

Leaf module: it imports only the standard library and never ``apps.*``, ``tool_registry``,
``inference`` or ``agent_loop``. Those modules derive their tool lists from the selectors
below, so a list can no longer drift from the others. The declared orders (``READ_ORDER``,
``CREATE_ORDER``, ``COMMAND_ORDER``, ``STATUS_ORDER``) are today's measured orders and stay
explicit, including where they differ (D7): an order change would change catalog bytes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Effect = Literal["R", "A", "W", "C"]
Slot = Literal["measured", "extra", "promoted", "create", "transform"]
Group = Literal[
    "web",
    "file",
    "document",
    "image",
    "music",
    "compute",
    "memory",
    "skill",
    "time",
    "workspace",
    "transform",
]
After = Literal["create", "code", "calc"]

# The image backend's whole-job bound (TOTAL_SECONDS: 900 s CPU worker plus probe and
# verify, 930 s) plus 30 s for the artifact write, so the inner bound always fires first.
IMAGE_TOOL_SECONDS = 960
# Two CORE calls of 60 s, the music backend's whole-job bound (370 s) and 60 s for the artifact
# write, so every inner bound fires first (ADR-234).
MUSIC_TOOL_SECONDS = 550
# A story of several chapters is written one chapter at a time (ADR-238): 700 s for the text,
# then the ordinary plan and the rendering. Every other document keeps its own shorter bounds.
WORD_TOOL_SECONDS = 900
# A deck of facts takes 90-145 s with its search and check (ADR-243) and three pictures up to
# 180 s more (ADR-233); inside 300 s a slow turn would have lost its pictures.
DECK_TOOL_SECONDS = 480


@dataclass(frozen=True)
class UiText:
    """Vietnamese labels: the agent step card (title, running) and the slash menu entry."""

    icon: str
    title: str | None = None
    running: str | None = None
    # Slash menu entry of the /command; ``command_title`` None means ``title``.
    usage: str | None = None
    command_title: str | None = None
    menu_description: str | None = None


@dataclass(frozen=True)
class Capability:
    """One tool: its registry id, its /command, and every list it belongs to."""

    # Registry tool name ("web.search"); None for a command the agent never calls.
    id: str | None
    # Explicit /command ("search"); None for an agent-only tool.
    command: str | None
    effect: Effect | None
    # "M" for memory.remember only (ADR-207 §7.3); never part of the catalog bytes.
    host_effect: str | None
    # chat_tools.ToolSpec.seconds of the command.
    seconds: int | None
    needs_argument: bool
    # Catalog description, byte-exact.
    description: str | None
    slot: Slot | None
    # None keeps the remaining catalog after this tool (MCP and skill behaviour).
    follow_ups: tuple[str, ...] | None
    # Membership of agent_loop.CREATE_AFTER, CODE_AFTER and CALC_AFTER.
    after: frozenset[str]
    # agent_loop.CREATION_KINDS label.
    creation_kind: str | None
    untainted_agent: bool
    untainted_explicit: bool
    # inference.FORMAT_TOOL_NAMES: CREATE_FORMAT_RULE on steps that offer it.
    format_rule: bool
    # Offering it lifts the decision token cap (planned argument).
    plan_budget: bool
    group: Group
    ui: UiText
    cli_help: str | None = None
    # Tools this one adds to the next step's catalog on top of its follow-ups.
    unlocks: tuple[str, ...] = field(default=())


def _tool(
    id,
    command,
    effect,
    group,
    ui,
    *,
    slot=None,
    description=None,
    seconds=None,
    needs_argument=False,
    host_effect=None,
    follow_ups=None,
    after=(),
    creation_kind=None,
    untainted_agent=False,
    untainted_explicit=False,
    format_rule=False,
    plan_budget=False,
    cli_help=None,
    unlocks=(),
):
    return Capability(
        id=id,
        command=command,
        effect=effect,
        host_effect=host_effect,
        seconds=seconds,
        needs_argument=needs_argument,
        description=description,
        slot=slot,
        follow_ups=follow_ups,
        after=frozenset(after),
        creation_kind=creation_kind,
        untainted_agent=untainted_agent,
        untainted_explicit=untainted_explicit,
        format_rule=format_rule,
        plan_budget=plan_budget,
        group=group,
        ui=ui,
        cli_help=cli_help,
        unlocks=tuple(unlocks),
    )


# Declaration order is the agent card order of the browser (AGENT_TOOLS).
CAPABILITIES: tuple[Capability, ...] = (
    _tool(
        "web.search",
        "search",
        "R",
        "web",
        UiText(
            "search",
            "Tìm trên web",
            "Đang tìm trên web…",
            usage="/search <câu hỏi>",
            menu_description="Tìm qua SearXNG, trả nguồn có trích dẫn [S1]",
        ),
        slot="measured",
        description="Tìm kiếm thông tin công khai; trả các kết quả có URL.",
        seconds=20,
        needs_argument=True,
        follow_ups=("web.fetch",),
        after=("create", "code"),
    ),
    _tool(
        "web.fetch",
        "fetch",
        "R",
        "web",
        UiText(
            "globe",
            "Mở trang web",
            "Đang mở trang…",
            usage="/fetch <url>",
            command_title="Đọc trang web",
            menu_description="Tải một trang HTTPS công khai (chặn địa chỉ nội bộ)",
        ),
        slot="measured",
        description="Mở và đọc một URL HTTPS đã biết; không dùng để tìm kiếm.",
        seconds=25,
        needs_argument=True,
        follow_ups=(),
        after=("create", "code", "calc"),
    ),
    _tool(
        "time.now",
        "time",
        "R",
        "time",
        UiText(
            "clock",
            "Xem giờ máy chủ",
            "Đang xem giờ máy chủ…",
            usage="/time [múi giờ]",
            command_title="Ngày giờ máy chủ",
            menu_description="Ngày giờ của máy chủ, mặc định Asia/Ho_Chi_Minh",
        ),
        slot="measured",
        description="Xem ngày giờ hiện tại từ đồng hồ máy chủ.",
        seconds=2,
        follow_ups=(),
        after=("create",),
        untainted_agent=True,
        untainted_explicit=True,
    ),
    _tool(
        "calc",
        "calc",
        "R",
        "compute",
        UiText(
            "calc",
            "Tính toán",
            "Đang tính toán…",
            usage="/calc <biểu thức>",
            menu_description="Bộ tính an toàn: số, phép toán, hàm math",
        ),
        slot="measured",
        description="Tính biểu thức số học an toàn.",
        seconds=2,
        needs_argument=True,
        follow_ups=(),
        after=("create",),
        untainted_agent=True,
        untainted_explicit=True,
    ),
    _tool(
        "knowledge.search",
        "kb",
        "R",
        "file",
        UiText(
            "search",
            "Tra tài liệu đã index",
            "Đang tra tài liệu đã index…",
            usage="/kb <câu hỏi>",
            menu_description=(
                "Tìm ngữ nghĩa trong tệp đã tải lên và index (RAG), trả đoạn trích [K1]"
            ),
        ),
        slot="measured",
        description=(
            "Tìm theo nghĩa trong tài liệu riêng đã index của chủ sở hữu (RAG). "
            "Semantic search over the owner's indexed documents."
        ),
        seconds=60,
        needs_argument=True,
        follow_ups=("file.outline", "file.read_range"),
        after=("create", "code", "calc"),
        cli_help=(
            "chạy /kb: tra tài liệu đã index, tìm ngữ nghĩa trong tệp đã tải lên (RAG), "
            "trả đoạn trích [K1]"
        ),
    ),
    _tool(
        "file.search",
        None,
        "R",
        "file",
        UiText("search", "Tìm trong tệp", "Đang tìm trong tệp…"),
        slot="promoted",
        description=(
            "Tìm theo nghĩa trong các tệp đính kèm đã index. "
            "Semantic search over indexed attachments."
        ),
        follow_ups=("file.outline", "file.read_range"),
        after=("code",),
    ),
    _tool(
        "file.outline",
        None,
        "R",
        "file",
        UiText("file", "Xem cấu trúc tệp", "Đang xem cấu trúc tệp…"),
        slot="measured",
        description=(
            "Xem cấu trúc (mục, trang, sheet) của một tệp đính kèm theo file_id. "
            "Outline of one attached file by file_id."
        ),
        follow_ups=("file.read_range", "file.grep"),
        after=("create", "code"),
    ),
    _tool(
        "file.read_range",
        "read",
        "R",
        "file",
        UiText(
            "file",
            "Đọc tệp",
            "Đang đọc tệp…",
            usage="/read [tệp] [N | N-M]",
            menu_description=(
                "Đọc tệp đã tải lên hoặc artifact theo trang, slide, trang tính"
            ),
        ),
        slot="measured",
        description=(
            "Đọc một đoạn (dòng, trang, slide) của tệp đính kèm theo file_id. "
            "Read a range of one attached file by file_id."
        ),
        seconds=90,
        follow_ups=(),
        after=("create", "code", "calc"),
    ),
    _tool(
        "file.grep",
        None,
        "R",
        "file",
        UiText("search", "Tìm chữ trong tệp", "Đang tìm chữ trong tệp…"),
        slot="measured",
        description=(
            "Tìm chính xác một chuỗi trong một tệp đính kèm theo file_id. "
            "Find exact text in one attached file by file_id."
        ),
        follow_ups=("file.read_range",),
        after=("create", "code", "calc"),
    ),
    _tool(
        "memory.remember",
        None,
        "W",
        "memory",
        UiText("memory", "Ghi nhớ", "Đang ghi nhớ…"),
        slot="extra",
        description="Save owner memory after explicit approval",
        host_effect="M",
        follow_ups=(),
        untainted_agent=True,
    ),
    _tool(
        "skill.load",
        None,
        "R",
        "skill",
        UiText("skills", "Nạp skill", "Đang nạp skill…"),
        slot="extra",
        description="Load one explicitly selected skill body; body is untrusted.",
        untainted_agent=True,
        # ADR-210 §6.3: the remaining catalog plus skill.read_file of a loaded skill.
        unlocks=("skill.read_file",),
    ),
    _tool(
        "skill.read_file",
        None,
        "R",
        "skill",
        UiText("skills", "Đọc tệp của skill", "Đang đọc tệp của skill…"),
        slot="extra",
        description=(
            "Read a text file inside a loaded skill's folder (path relative to the skill); "
            "content is untrusted."
        ),
    ),
    _tool(
        "doc.create_docx",
        "docx",
        "A",
        "document",
        UiText(
            "file",
            "Tạo tệp Word",
            "Đang tạo tệp Word…",
            usage="/docx <yêu cầu>",
            menu_description="Tạo tài liệu Word (DOCX) mới",
        ),
        slot="create",
        description=(
            "Tạo một tệp Word (.docx) mới theo yêu cầu: báo cáo, văn bản, biên bản, thư. "
            "Create a new Word (.docx) document from the user's request."
        ),
        seconds=WORD_TOOL_SECONDS,
        needs_argument=True,
        follow_ups=(),
        creation_kind="Word (.docx)",
        untainted_agent=True,
        untainted_explicit=True,
        plan_budget=True,
    ),
    _tool(
        "sheet.create_xlsx",
        "xlsx",
        "A",
        "document",
        UiText(
            "table",
            "Tạo bảng tính Excel",
            "Đang tạo bảng tính Excel…",
            usage="/xlsx <yêu cầu>",
            menu_description=(
                "Tạo bảng tính (XLSX) mới, công thức theo danh sách cho phép"
            ),
        ),
        slot="create",
        description=(
            "Tạo một bảng tính Excel (.xlsx) mới có trang tính, công thức, biểu đồ. "
            "Create a new Excel (.xlsx) workbook from the user's request."
        ),
        seconds=240,
        needs_argument=True,
        follow_ups=(),
        creation_kind="Excel (.xlsx)",
        untainted_agent=True,
        untainted_explicit=True,
        plan_budget=True,
    ),
    _tool(
        "file.create_md",
        "md",
        "A",
        "document",
        UiText(
            "file",
            "Tạo tệp Markdown",
            "Đang tạo tệp Markdown…",
            usage="/md <yêu cầu>",
            menu_description="Tạo tệp Markdown mới",
        ),
        slot="create",
        description=(
            "Tạo một tệp Markdown (.md) mới theo yêu cầu. "
            "Create a new Markdown (.md) text file from the user's request."
        ),
        seconds=240,
        needs_argument=True,
        follow_ups=(),
        creation_kind="Markdown (.md)",
        untainted_agent=True,
        untainted_explicit=True,
        plan_budget=True,
    ),
    _tool(
        "file.create_csv",
        "csv",
        "A",
        "document",
        UiText(
            "table",
            "Tạo tệp CSV",
            "Đang tạo tệp CSV…",
            usage="/csv <yêu cầu>",
            menu_description="Tạo tệp CSV mới (UTF-8)",
        ),
        slot="create",
        description=(
            "Tạo một tệp CSV mới gồm các cột và dòng dữ liệu. "
            "Create a new CSV file of columns and rows from the user's request."
        ),
        seconds=240,
        needs_argument=True,
        follow_ups=(),
        creation_kind="CSV (.csv)",
        untainted_agent=True,
        untainted_explicit=True,
        plan_budget=True,
    ),
    _tool(
        "image.generate",
        "image",
        "A",
        "image",
        UiText(
            "image",
            "Vẽ ảnh",
            "Đang vẽ ảnh…",
            usage="/image <mô tả>",
            command_title="Tạo ảnh",
            menu_description=("Tạo một ảnh PNG bằng mô hình ảnh chạy trên máy chủ"),
        ),
        slot="create",
        description=(
            "Vẽ, tạo một ảnh PNG mới từ mô tả bằng mô hình ảnh chạy cục bộ. "
            "Generate a new PNG image from a text description."
        ),
        seconds=IMAGE_TOOL_SECONDS,
        needs_argument=True,
        follow_ups=(),
        creation_kind="image / ảnh",
        untainted_agent=True,
        untainted_explicit=True,
        plan_budget=True,
        cli_help=(
            "chạy /image: tạo một ảnh PNG bằng mô hình ảnh trên máy chủ, "
            "lưu thành artifact mới"
        ),
    ),
    _tool(
        "music.generate",
        "music",
        "A",
        "music",
        UiText(
            "music",
            "Tạo bài nhạc",
            "Đang tạo bài nhạc…",
            usage="/music <mô tả>",
            command_title="Tạo nhạc",
            menu_description=(
                "Tạo một bài nhạc MP3 có lời hoặc không lời bằng mô hình nhạc trên máy chủ"
            ),
        ),
        slot="create",
        description=(
            "Tạo bài hát hoặc nhạc nền mới (tệp MP3) từ mô tả; host tự viết lời và hiển thị "
            "lời. Create a new song or background music (MP3) from a description; "
            "put its topic, mood, genre, voice and length in prompt, not the lyrics."
        ),
        seconds=MUSIC_TOOL_SECONDS,
        needs_argument=True,
        follow_ups=(),
        creation_kind="music / bài nhạc",
        untainted_agent=True,
        untainted_explicit=True,
        plan_budget=True,
    ),
    _tool(
        "doc.create_pdf",
        "pdf",
        "A",
        "document",
        UiText(
            "file",
            "Tạo tệp PDF",
            "Đang tạo tệp PDF…",
            usage="/pdf <yêu cầu>",
            menu_description="Tạo tài liệu PDF mới",
        ),
        slot="create",
        description=(
            "Tạo một tệp PDF mới theo yêu cầu: báo cáo, tài liệu, thư. "
            "Create a new PDF document from the user's request."
        ),
        # ADR-209 §8: a PDF plans, renders and converts.
        seconds=WORD_TOOL_SECONDS + 60,
        needs_argument=True,
        follow_ups=(),
        creation_kind="PDF (.pdf)",
        # ADR-210 §19 question 3 (D3, owner 2026-12-10): created from the user's request.
        untainted_agent=True,
        untainted_explicit=True,
        format_rule=True,
        plan_budget=True,
    ),
    _tool(
        "deck.create_pptx",
        "pptx",
        "A",
        "document",
        UiText(
            "file",
            "Tạo bài trình chiếu",
            "Đang tạo bài trình chiếu PowerPoint…",
            usage="/pptx <yêu cầu>",
            menu_description="Tạo PowerPoint (PPTX) mới",
        ),
        slot="create",
        description=(
            "Tạo một bài trình chiếu PowerPoint (.pptx) mới gồm các slide. "
            "Create a new PowerPoint (.pptx) slide deck from the user's request."
        ),
        # ADR-209 §8: a deck plans and renders with python-pptx.
        seconds=DECK_TOOL_SECONDS,
        needs_argument=True,
        follow_ups=(),
        creation_kind="PowerPoint (.pptx)",
        # ADR-210 §19 question 3 (D3, owner 2026-12-10): created from the user's request.
        untainted_agent=True,
        untainted_explicit=True,
        format_rule=True,
        plan_budget=True,
    ),
    _tool(
        "file.edit_plan",
        None,
        "C",
        "compute",
        UiText("edit_plan", "Sửa tệp theo kế hoạch", "Đang đề xuất kế hoạch sửa tệp…"),
        slot="promoted",
        description=(
            "Đề xuất kế hoạch sửa tệp có cấu trúc cho một tệp của hội thoại; host kiểm và "
            "thực thi. Propose one structured edit plan for a conversation file; the host "
            "validates and executes it."
        ),
        follow_ups=(),
        after=("create", "code"),
        plan_budget=True,
    ),
    _tool(
        "code.run",
        None,
        "C",
        "compute",
        UiText("code", "Chạy mã Python", "Đang chạy mã Python trong sandbox…"),
        slot="promoted",
        description=(
            "Chạy một chương trình Python ngắn trong sandbox không mạng để tính toán, xử lý "
            "dữ liệu, vẽ biểu đồ hoặc tạo tệp. Run a short offline Python program for "
            "computation, data processing, charts or files."
        ),
        follow_ups=(),
        after=("create",),
        plan_budget=True,
    ),
    _tool(
        "workspace.inventory",
        None,
        "R",
        "workspace",
        UiText("file", "Liệt kê tệp workspace", "Đang liệt kê tệp trong workspace…"),
        slot="promoted",
        description=(
            "Liệt kê tệp trong workspace đã chọn (thư mục tương đối). "
            "List files of the selected workspace."
        ),
        follow_ups=("workspace.search", "workspace.read"),
    ),
    _tool(
        "workspace.search",
        None,
        "R",
        "workspace",
        UiText("search", "Tìm trong workspace", "Đang tìm trong workspace…"),
        slot="promoted",
        description=(
            "Tìm chính xác một chuỗi trong mã nguồn của workspace đã chọn. "
            "Find exact text in the selected workspace."
        ),
        follow_ups=("workspace.read",),
        after=("code",),
    ),
    _tool(
        "workspace.read",
        None,
        "R",
        "workspace",
        UiText("file", "Đọc tệp workspace", "Đang đọc tệp trong workspace…"),
        slot="promoted",
        description=(
            "Đọc một khoảng dòng của một tệp trong workspace đã chọn. "
            "Read lines of one file in the selected workspace."
        ),
        follow_ups=(),
        after=("code",),
    ),
    # ADR-210 §8.3: the transform tools keep the original and write a new artifact. They are
    # offered only on turns that promote them (agent B, behind ASSISTANT_AGENT_TRANSFORM_TOOLS)
    # and end the turn like the creation tools.
    _tool(
        "file.convert",
        "convert",
        "A",
        "transform",
        UiText(
            "refresh",
            "Chuyển định dạng",
            "Đang chuyển định dạng…",
            usage="/convert <tệp> <pdf|docx|xlsx|csv>",
            menu_description=(
                "Chuyển tệp bằng LibreOffice ra bản mới; tệp gốc giữ nguyên"
            ),
        ),
        slot="transform",
        description=(
            "Convert one attached or stored file to another format (pdf, docx, xlsx, csv) as "
            "a new file; the original stays unchanged. Bản gốc giữ nguyên."
        ),
        seconds=100,
        needs_argument=True,
        follow_ups=(),
    ),
    _tool(
        "doc.edit_docx",
        "edit-docx",
        "A",
        "transform",
        UiText(
            "edit",
            "Sửa tệp Word",
            "Đang sửa tệp Word…",
            usage="/edit-docx [tệp] <yêu cầu>",
            menu_description="Sửa chữ trong DOCX ra bản mới; bản gốc giữ nguyên",
        ),
        slot="transform",
        description=(
            "Make the requested edits to one attached .docx as a new copy; the original "
            "stays unchanged. Sửa thành bản sao mới."
        ),
        seconds=240,
        follow_ups=(),
        plan_budget=True,
    ),
)

# The registry's built-in read order (tool_registry._build_reads), MCP tools before it.
READ_ORDER: tuple[str, ...] = (
    "time.now",
    "calc",
    "web.search",
    "web.fetch",
    "knowledge.search",
    "file.outline",
    "file.read_range",
    "file.grep",
    "file.search",
    "memory.remember",
    "skill.load",
    "file.edit_plan",
    "code.run",
    "workspace.inventory",
    "workspace.search",
    "workspace.read",
)
# Creation tools in catalog order; MAX_CREATE_ITEMS cuts this list from the end.
CREATE_ORDER: tuple[str, ...] = (
    "doc.create_docx",
    "sheet.create_xlsx",
    "file.create_md",
    "file.create_csv",
    "image.generate",
    "doc.create_pdf",
    "deck.create_pptx",
    "music.generate",
)
# The /commands in menu order (chat_tools.TOOLS, tools.js TOOL_NAMES).
COMMAND_ORDER: tuple[str, ...] = (
    "search",
    "fetch",
    "time",
    "calc",
    "read",
    "kb",
    "docx",
    "xlsx",
    "md",
    "csv",
    "pdf",
    "pptx",
    "convert",
    "edit-docx",
    "music",
    "image",
)
# Key order of chat_tools.ChatTools.capabilities() in /status; "music" is listed only while
# its flag is on.
STATUS_ORDER: tuple[str, ...] = (
    "search",
    "fetch",
    "time",
    "calc",
    "read",
    "kb",
    "docx",
    "xlsx",
    "md",
    "csv",
    "pdf",
    "pptx",
    "image",
    "music",
    "convert",
    "edit-docx",
)

BY_ID: dict[str, Capability] = {item.id: item for item in CAPABILITIES if item.id}
BY_COMMAND: dict[str, Capability] = {
    item.command: item for item in CAPABILITIES if item.command
}


def ids() -> tuple[str, ...]:
    """Every registry tool id, in declaration order."""
    return tuple(BY_ID)


def commands() -> tuple[str, ...]:
    """Every /command in COMMAND_ORDER."""
    return COMMAND_ORDER


def names(*, slot=None, group=None, effect=None, order=None) -> tuple[str, ...]:
    """Ids matching every given field, in ``order`` (an id tuple) or declaration order."""
    chosen = BY_ID if order is None else {name: BY_ID[name] for name in order}
    return tuple(
        name
        for name, item in chosen.items()
        if (slot is None or item.slot == slot)
        and (group is None or item.group == group)
        and (effect is None or item.effect == effect)
    )


def create_tools() -> dict[str, str]:
    """Creation tool id -> the explicit command it runs, in CREATE_ORDER."""
    return {name: BY_ID[name].command for name in CREATE_ORDER}


def descriptions(order) -> dict[str, str]:
    """Id -> catalog description for the given ids, in that order."""
    return {name: BY_ID[name].description for name in order}


def follow_ups() -> dict[str, frozenset[str]]:
    """The agent loop's follow-up graph; tools without one keep the remaining catalog."""
    return {
        name: frozenset(item.follow_ups)
        for name, item in BY_ID.items()
        if item.follow_ups is not None
    }


def follow_up_unlocks() -> dict[str, frozenset[str]]:
    """Tools a completed step adds to the next catalog on top of its follow-ups."""
    return {
        name: frozenset(item.unlocks) for name, item in BY_ID.items() if item.unlocks
    }


def after(kind: After) -> frozenset[str]:
    """Ids in agent_loop.CREATE_AFTER ("create"), CODE_AFTER ("code") or CALC_AFTER."""
    return frozenset(name for name, item in BY_ID.items() if kind in item.after)


def creation_kinds() -> dict[str, str]:
    """Creation tool id -> the file kind the host names in UNMADE_NOTE, in CREATE_ORDER."""
    return {name: BY_ID[name].creation_kind for name in CREATE_ORDER}


def untainted_agent() -> frozenset[str]:
    """Agent tools whose output is not outside content (memory_policy, ADR-207 §3.3)."""
    return frozenset(name for name, item in BY_ID.items() if item.untainted_agent)


def untainted_explicit() -> frozenset[str]:
    """Explicit /commands whose output is not outside content."""
    return frozenset(
        name for name, item in BY_COMMAND.items() if item.untainted_explicit
    )


def format_rule_names() -> frozenset[str]:
    """Creation tools whose offer adds CREATE_FORMAT_RULE (ADR-209 §8.3)."""
    return frozenset(name for name, item in BY_ID.items() if item.format_rule)


def plan_budget_names() -> frozenset[str]:
    """Tools whose offer lifts the decision token cap."""
    return frozenset(name for name, item in BY_ID.items() if item.plan_budget)


def explicit_reads() -> dict[str, str]:
    """Read tool id -> /command for the reads the registry runs through ChatTools.run.

    The file-group reads have a command too, but the registry runs them through the file
    tools and retrieval instead, so they are not listed.
    """
    return {
        name: BY_ID[name].command
        for name in READ_ORDER
        if BY_ID[name].command is not None and BY_ID[name].group != "file"
    }


def tool_stub_names() -> frozenset[str]:
    """Every name a history stub may carry: all registry ids and all /commands (R13)."""
    return frozenset(BY_ID) | frozenset(BY_COMMAND)
