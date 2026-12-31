"""Compose reviewed skills, bounded evidence and intact conversation turns with exact tokenizer budgeting."""

import hashlib
import json
import logging
import re

from src.application.services.assistant_prompt import (
    ANSWER_PERSONAL_NOTE,
    ANSWER_REMINDER_NOTE,
    CLIENT_SYSTEM_HEADER,
    FILES_TASK_NOTE,
    HOST_OUTLINE_EARLIER,
    HOST_OUTLINE_HEADER,
    MEASURED_POLICY,
    MEMORY_HEADER,
    OMITTED_FILES_NOTE,
    SKILL_HEADER,
    THIRD_PARTY_SKILL_HEADER,
    data_block,
    escape_data_tags,
    evidence_tag,
    system_policy,
)
from src.application.services.memory_policy import reminder_request
from src.application.services.conversation_context import (
    fit_token_budget,
    select_whole_turns,
    turn_start,
)
from src.application.ports.inference import InferenceFailure
from src.application.services.context_files import (
    fill_limit,
    fit_earlier_files,
    is_cut,
    is_file,
    shorten_files,
)
from src.application.services.context_reduction import (
    COMPACTION_POLICY,
    SUMMARY_POLICY,
    ContextError,
    WORKING_STATE_POLICY,
    HistoryPolicy,
    mandatory_context,
    reduce_history,
    input_limit,
)
from src.application.services.host_clock import (
    asks_time,
    date_line,
    local_time,
    time_line,
)
from src.application.services.compact_summary import (
    escape_summary_tag,
    render_carrier,
    summary_of,
    summary_sha256,
)
from src.application.services.context_stubs import apply_tool_stubs
from src.application.services.earlier_files import (
    is_earlier_files,
    names_only,
    shown_parts,
)
from src.application.services.source_output_contract import NAME, INSTRUCTIONS
from src.application.services.special_literals import (
    neutralize,
    require_current_binding,
)
from src.application.services.vietnam_calendar import calendar_note
from src.application.services.review_output_contract import (
    NAME as REVIEW_NAME,
    INSTRUCTIONS as REVIEW_INSTRUCTIONS,
    validate_target,
    QUOTE_FIRST_NAME,
)

LOGGER = logging.getLogger(__name__)
# The first line of an attached file's evidence (routes.attachment_evidence).
ATTACHED_HEADER = re.compile(r"Attached file: (.*?)( \(file_id=[0-9a-f-]{36}\))?")
OMITTED_NAME_CHARS = 120
# ADR-222 §12.6 INJ-4: the task note of a files-layout turn, after every evidence
# block and the host outline; counted from the first fit.
FILES_NOTE_LINE = "\n" + FILES_TASK_NOTE


def outline_block(outline):
    """The host-run file outline (ADR-222 §12.7) as a host header and a quoted data block.

    ``outline`` is ``{"text": str, "earlier": bool}``; the text is program output over the
    user's files, so it is escaped and marker-quoted like an attachment.
    """
    if (
        not isinstance(outline, dict)
        or set(outline) != {"text", "earlier"}
        or not isinstance(outline["text"], str)
        or not outline["text"].strip()
        or not isinstance(outline["earlier"], bool)
    ):
        raise ValueError("invalid_host_outline")
    header = (HOST_OUTLINE_EARLIER + "\n" if outline["earlier"] else "") + (
        HOST_OUTLINE_HEADER
    )
    return "\n\n" + header + "\n" + data_block("attachment", outline["text"])


# The default (decision) policy: benchmarks, the CLI and the goldens compose without
# ``identity`` and keep the measured bytes; answer requests pass identity=True (ADR-206).
POLICY = MEASURED_POLICY


# CORE answered English questions in Vietnamese (3/3 live, also with no evidence) when the
# host lines were Vietnamese; a general "reply in the user's language" rule did not change
# that, naming the language did. The host lines are English since ADR-206, but evidence is
# often Vietnamese and the change is not yet measured, so the rule stays. Only answer
# requests of an English message carry it (ADR-203 §16).
ANSWER_LANGUAGE_RULE = (
    "The user wrote in English; write the whole answer in English, even if the evidence "
    "is Vietnamese."
)
# With files, whose text and whose notes from the host may be Vietnamese (ADR-251).
ENGLISH_ANSWER_RULE = (
    "The user wrote in English: answer in English, also when a file or another note here is "
    "Vietnamese, unless the user asks for another language."
)
# Vietnamese letters with diacritics; unaccented Vietnamese ("can", "the", "to", "do") is
# never counted as English because only words without a Vietnamese reading are.
_VIETNAMESE_LETTER = re.compile(
    "[ăâđêôơưàáảãạằắẳẵặầấẩẫậèéẻẽẹềếểễệìíỉĩịòóỏõọồốổỗộờớởỡợùúủũụừứửữựỳýỷỹỵ]",
    re.IGNORECASE,
)
_ENGLISH_WORDS = frozenset(
    "what how why which who where when is are was were does did please could would should"
    " you your of and with from this that these those have has list give write tell explain"
    " find attached there their they about into for help summarize summarise compare"
    " translate describe define show thank thanks simple example difference between"
    " want need know".split()
)
# Frequent unaccented Vietnamese words with no common English reading: each one counts as a
# Vietnamese word even when the message borrows English verbs ("help minh compare"). Words
# that are also English abbreviations ("dc", "roi", "ko") are left out.
_UNACCENTED_VIETNAMESE = frozenset(
    "minh giup khong duoc nhe nha voi cua nhung chua nao vay cach lam thich giai toi nay"
    " cho xem gium dum dich tieng".split()
)
# A quoted span is a mention ('What does "cảm ơn" mean?'), not the language of the message.
_QUOTED = re.compile(r'"[^"\n]*"|\u201c[^\u201d\n]*\u201d')


def _words(text):
    return re.findall(r"[^\W\d_]+", text.lower())


def answer_notes(query, *, memory=None, instructions=None):
    """The answer-only notes after the date line (ADR-207 §16); "" for most requests.

    ANSWER_PERSONAL_NOTE when the request carries memory or AEVRA.md text, and
    ANSWER_REMINDER_NOTE when the user's latest message asks for a timed reminder.
    """
    notes = ""
    if memory or instructions:
        notes += "\n" + ANSWER_PERSONAL_NOTE
    if isinstance(query, str) and reminder_request(query):
        notes += "\n" + ANSWER_REMINDER_NOTE
    return notes


# No Vietnamese word is written like these either; the measured rule above does not count them.
_MORE_ENGLISH = frozenset(
    "after before work week use our whats thats much many money month year today tomorrow"
    " got get need want still old new".split()
)


def writes_english(text):
    """Whether a message is English: listed English words clearly outnumber Vietnamese ones."""
    # Vietnamese words are counted outside quotes; a single one ("What is phở ...?") does
    # not flip a clearly English message, but must be outweighed three to one.
    unquoted = _words(_QUOTED.sub(" ", text)) or _words(text)
    vietnamese = sum(
        bool(_VIETNAMESE_LETTER.search(word)) or word in _UNACCENTED_VIETNAMESE
        for word in unquoted
    )
    english = sum(word in _ENGLISH_WORDS for word in unquoted)
    # Quoted English counts only when the frame around it is itself English, so
    # 'Is "what is your name" correct?' is English and 'dich "please help" sang ...' is not.
    if vietnamese == 0 and english:
        english = sum(word in _ENGLISH_WORDS for word in _words(text))
    return english >= 2 and english > 3 * vietnamese


# More of them, for one short message: "list khach hang con no tien" borrows one English word.
_MORE_VIETNAMESE = frozenset(
    "bao biet chi chieu chung cong doanh gia hoac hom khach la lai luong ngay ngan"
    " nghi nguoi nhan nhieu nhu nhung nuoc phai phong quy sau tat tep thang thi thu thue tien"
    " tinh tong trong tren truoc tuan vien viec viet".split()
)


def only_english(text):
    """Whether a short message has an English word and none that is Vietnamese."""
    words = _words(text)
    # "noi that" is furniture.
    english = (_ENGLISH_WORDS | _MORE_ENGLISH) - {"that"}
    return any(word in english for word in words) and not any(
        _VIETNAMESE_LETTER.search(word)
        or word in _UNACCENTED_VIETNAMESE | _MORE_VIETNAMESE
        for word in words
    )


def with_time_line(messages, now, turn_rows=None):
    """Close the current user turn with the clock time line; other rows stay as sent."""
    return with_host_line(messages, time_line(now), turn_rows)


def with_host_line(messages, line, turn_rows=None):
    """Close the current user turn with one host line; other rows stay as sent.

    A text turn ends at the user message; an O3 agent turn (ADR-212 §5.1) carries
    assistant tool-call and role `tool` rows after it, and the line still lands on
    that user message. Any other trailing shape (a plain assistant turn) gets no line
    and stays refused by the turn selection. With ``turn_rows`` the turn also holds a host
    reminder, and the line lands on the user's message, never on the reminder.
    """
    if turn_rows is not None:
        index = turn_start(messages, turn_rows)
        if index is None:
            return messages
        current = messages[index]
        closed = {"role": "user", "content": current["content"] + "\n\n" + line}
        return [*messages[:index], closed, *messages[index + 1 :]]
    if messages and messages[-1]["role"] == "user":
        current = messages[-1]
        return messages[:-1] + [
            {"role": "user", "content": current["content"] + "\n\n" + line}
        ]
    agent_turn = False
    for index in range(len(messages) - 1, -1, -1):
        role = messages[index]["role"]
        if role == "tool" or (
            role == "assistant"
            and set(messages[index]) == {"role", "content", "tool_calls"}
        ):
            agent_turn = True
            continue
        if role == "user" and agent_turn:
            current = messages[index]
            return (
                messages[:index]
                + [
                    {
                        "role": "user",
                        "content": current["content"] + "\n\n" + line,
                    }
                ]
                + messages[index + 1 :]
            )
        break
    return messages


def complete_pairs(messages, turn_rows=1):
    """Count the complete user/assistant pairs select_whole_turns can keep (no cap).

    The last ``turn_rows`` rows are the current turn, not history.
    """
    history = [item for item in messages[:-turn_rows] if item["role"] != "system"]
    return min(
        127,
        sum(
            history[index]["role"] == "user"
            and history[index + 1]["role"] == "assistant"
            for index in range(len(history) - 1)
        ),
    )


def evidence_block(raw: bytes) -> str:
    """Return the evidence suffix appended to the current task as one neutral data block.

    The special-token literals (ADR-195) and any data-tag literal inside the text are
    neutralized, so the text can neither reach the chat template nor leave its block.
    """
    text = raw.decode("utf-8", errors="replace")
    return "\n" + data_block(evidence_tag(text), text)


def omitted_files_line(evidence, omitted) -> str:
    """The host line naming the attached files left out of the request, or "".

    ``omitted`` is the report's list. A duplicate is not named: its first copy was either
    included or is on the list itself. A name is user text, so it stays one short quoted
    piece without the literals ``evidence_block`` neutralizes.
    """
    files = []
    for entry in omitted:
        text = evidence[entry["index"]][:2048].decode("utf-8", errors="replace")
        found = ATTACHED_HEADER.fullmatch(text.split("\n", 1)[0])
        if entry["reason"] == "duplicate_evidence" or found is None:
            continue
        name = "".join(c if c.isprintable() else " " for c in found[1])
        name = " ".join(name.replace('"', "'").split())
        if len(name) > OMITTED_NAME_CHARS:
            name = name[: OMITTED_NAME_CHARS - 1] + "…"
        name = neutralize(escape_data_tags(name))[0]
        files.append(f'"{name}"{found[2] or ""}')
    if not files:
        return ""
    return "\n" + OMITTED_FILES_NOTE.replace("{files}", ", ".join(files))


def skill_header(skill):
    """The header by trust tier: third-party text states its origin (ADR-210 §6.4)."""
    tier = getattr(getattr(skill, "entry", None), "tier", None)
    return THIRD_PARTY_SKILL_HEADER if tier == "third_party" else SKILL_HEADER


def skill_body(skill):
    """A SKILL.md body escaped like AEVRA.md (S5); a legacy manifest keeps its bytes."""
    if getattr(skill, "entry", None) is None:
        return skill.instructions
    from src.application.services.harness_instructions import escape_instructions

    # The library already escapes; escaping is idempotent, so a second pass changes nothing.
    return escape_instructions(skill.instructions)


def skill_block(skill):
    """Return the system-policy text of the selected skill (header + body), or ""."""
    return "" if skill is None else skill_header(skill) + skill_body(skill)


def skill_digest(skill):
    """The report's skill_sha256: the selected skill's raw SHA-256, or None."""
    return None if skill is None else skill.raw_sha256


# Why evidence stayed out for lack of room, not because it is there already or too large.
ROOM_REASONS = ("token_budget", "history_priority")


def digested(index, raw):
    """How the report names one item of evidence: its place and the digest of what was sent."""
    return {"index": index, "sha256": hashlib.sha256(raw).hexdigest()}


def earlier_index(evidence):
    """Where the block of earlier files stands in the evidence, or None."""
    return next(
        (index for index, raw in enumerate(evidence) if is_earlier_files(raw)), None
    )


def note_files(report, evidence, sent, cut, earlier):
    """Report the files cut to fit; nothing is added when every one went whole.

    ``cut_evidence`` lists the files whose text was already cut when the turn got them.
    """
    held = {row["index"] for row in report["included_evidence"]}
    before = [i for i, raw in enumerate(evidence) if i in held and is_cut(raw)]
    if before:
        report["cut_evidence"] = before
    if cut:
        report["shortened"] = [
            {"index": index, "bytes": size} for index, size in sorted(cut.items())
        ]
    if earlier is not None:
        report["earlier_files"] = {
            "index": earlier,
            "bytes": len(sent[earlier]),
            "whole": sent[earlier] == evidence[earlier],
        }
    place = earlier_index(evidence)
    if place is not None:
        # A block that was left out shows as little as its names alone.
        report["earlier_shown"] = shown_parts(
            sent[place] if place in held else names_only(evidence[place])
        )
    if cut or (earlier is not None and sent[earlier] != evidence[earlier]):
        report["sent_evidence"] = tuple(sent)


async def compose_context(
    messages,
    *,
    count_tokens,
    preset,
    max_tokens=None,
    skill=None,
    evidence=(),
    strategy="evidence-first",
    output_contract="text",
    review_target=None,
    history_policy=None,
    archive=None,
    recall=None,
    summarizer=None,
    summary_debug=False,
    now=None,
    memory=None,
    answer_language=False,
    clock_time=None,
    calendar=None,
    identity=False,
    instructions=None,
    compact=None,
    turn_tools=(),
    layout=False,
    files_note=False,
    host_outline=None,
    host_note=None,
    turn_rows=None,
    turn_only=False,
    dropped=False,
    evidence_limit=4,
    shorten=False,
    evidence_names=(),
    shrink_earlier=True,
    spare_tokens=0,
):
    """Fit mandatory policy/task/skill and recent whole turns, omitting oversized evidence explicitly.

    ``now`` (an aware server instant) adds the host date to the system policy. The exact
    minute closes the current user turn only when ``clock_time`` is true; ``None`` decides
    from the current user message (``asks_time``), so a caller whose last message carries
    host text passes the decision made on the user's own words. Both lines are counted like
    any other input. ``answer_language`` adds the English answer rule to the policy of a
    text answer to an English message. ``identity`` selects the Aevra answer policy for a
    user-visible answer; otherwise the measured decision policy is sent byte-identical. It
    also selects the date line: the quiet English fact for an answer, the measured
    Vietnamese line for a decision, plan or structured request (ADR-206 §2.5).
    ``instructions`` is the pre-rendered, escaped AEVRA.md block
    (``harness_instructions.render_instructions``); it follows the policy and precedes the
    memory block, and an empty value adds nothing (ADR-207 §5.2).
    ``host_note`` is one host sentence about this installation; it is counted with the policy
    and is neither the owner's instructions nor their words (ADR-248 §6).

    ADR-208: ``compact`` (a validated compact context) takes the compact path: no 11-pair
    cap and the host summary carrier on the first non-system message. ``turn_tools`` rows
    (names already admitted by the caller) append host stubs to history user messages.
    ``layout`` records the internal ``usage_layout`` for per-category accounting. With all
    three at their defaults the request bytes are unchanged.

    ADR-222 §12.6/§12.7 (files-layout turns only): ``files_note`` closes the current
    message with FILES_TASK_NOTE after everything else, counted in every fit; ``host_outline``
    (``{"text", "earlier"}``) is placed after the evidence blocks and before the note, and
    is dropped first: it is fitted last and left out when it would not fit or would trim
    history. The defaults change no byte.

    ``turn_rows`` is how many of the last rows are the current turn of an O3 agent run in
    which the host sent a reminder; without it the turn starts at the newest user message.
    ``turn_only`` leaves out every earlier pair and counts them as dropped; a summary stays.
    ``dropped`` reports ``fallback_dropped_pairs`` also without ``compact``.

    ADR-252: ``evidence_limit`` bounds the evidence blocks. The block of earlier files gives
    way first: it shrinks down to its names before a pair or other evidence is lost
    (``shrink_earlier`` off sends it as it is). ``shorten`` sends the start of this turn's
    files when they do not fit together, with the ids ``evidence_names`` give; the host cuts
    both so that ``spare_tokens`` more stay free. ``report["shortened"]``,
    ``report["earlier_files"]``, ``report["earlier_shown"]`` and ``report["sent_evidence"]``
    exist only when they apply.

    ADR-202 D14: when an attached file is left out, one host line after the evidence names it
    (``omitted_files_line``); a request that holds every file is unchanged.
    """
    require_current_binding()
    outline = outline_block(host_outline) if host_outline is not None else None
    if (files_note or outline) and history_policy is not None:
        raise ValueError("files_context_needs_whole_turns")
    if not messages:
        raise ValueError("invalid_messages")

    # The O3 agent loop appends host-framed tool results as role tool messages (ADR-212
    # §3.2): a closed shape with the host-issued call id. They are history here; the seal
    # re-checks the shape at its own boundary. An assistant turn that carried native tool
    # calls keeps its {role, content, tool_calls} shape, and one that answered in text
    # only keeps {role, content}; empty contents are valid history either way.
    def known_role(item):
        roles = {"system", "user", "assistant"}
        if set(item) == {"role", "content"}:
            return item["role"] in roles and isinstance(item["content"], str)
        if item.get("role") == "assistant":
            return set(item) == {"role", "content", "tool_calls"} and isinstance(
                item["tool_calls"], list
            )
        return (
            set(item) == {"role", "content", "tool_call_id"}
            and item["role"] == "tool"
            and isinstance(item["content"], str)
        )

    if any(
        not known_role(item)
        or (
            item["role"] in {"system", "user"}
            and (not isinstance(item["content"], str) or not item["content"].strip())
        )
        for item in messages
    ):
        raise ValueError("invalid_messages")
    # The bound is for the conversation the client sent: the calls and results an agent turn
    # adds after the question are the host's own, bounded by its steps.
    asked_at = turn_start(messages, turn_rows)
    if (len(messages) if asked_at is None else asked_at + 1) > 256:
        raise ValueError("invalid_messages")
    if len(evidence) > evidence_limit:
        raise ValueError("evidence_limit")
    if strategy not in {"evidence-first", "recent-turns", "strict"}:
        raise ValueError("unknown_context_strategy")
    if output_contract not in {"text", NAME, REVIEW_NAME, QUOTE_FIRST_NAME}:
        raise ValueError("unknown_output_contract")
    validate_target(output_contract, review_target)
    if compact is not None and history_policy is not None:
        raise ContextError("compact_policy_conflict")
    summary = summary_of(compact)

    def guarded(block):
        """Escape history_summary literals in a data block when a carrier is sent."""
        return escape_summary_tag(block) if summary is not None else block

    if summary is not None:
        # A tool result of the current turn is data too: it may not pose as the summary.
        messages = [
            {**item, "content": guarded(item["content"])}
            if item["role"] == "tool"
            else item
            for item in messages
        ]
    stubbed = {}
    if turn_tools:
        messages, spans = apply_tool_stubs(messages, turn_tools)
        stubbed = {id(messages[index]): span for index, span in spans.items()}
    # CORE's chat template accepts one system message, and only first. Client system
    # messages are folded into the host system message after every host-owned part; the
    # current (last) message is left in place so its role checks are unchanged.
    clients = [item["content"] for item in messages[:-1] if item["role"] == "system"]
    messages = [item for item in messages[:-1] if item["role"] != "system"] + [
        messages[-1]
    ]
    policy = system_policy(identity) + (host_note or "")
    # Ordered (category, end) marks of the system message for accounting; bytes unchanged.
    segments = []

    def mark(category):
        if not segments or segments[-1][1] != len(policy):
            segments.append((category, len(policy)))

    mark("system")
    if instructions:
        policy += instructions
        mark("aevra_md")
    # The user's own words: on an O3 agent turn (ADR-212 §5.1) they sit before the role
    # `tool` rows and any host reminder, so the last message is not necessarily the query.
    asked_at = turn_start(messages, turn_rows)
    if asked_at is None:
        raise InferenceFailure(
            "Context must end with the current user turn.",
            code="invalid_context",
            status_code=422,
        )
    query = messages[asked_at]["content"]
    if memory:
        policy += (
            "\n"
            + MEMORY_HEADER
            + "\n"
            + guarded(
                data_block("memory", memory.encode("utf-8", "replace").decode("utf-8"))
            )
        )
        mark("memory")
    time_chars = 0
    if now is not None:
        # Decision requests keep the measured Vietnamese line; answers get the quiet one.
        policy += "\n" + date_line(now, identity=identity)
        asked = asks_time(query) if clock_time is None else clock_time
        if asked:
            messages = with_time_line(messages, now, turn_rows)
            time_chars = len(messages[-1]["content"]) - len(query)
        # ADR-233: the dates the message is about, worked out by the host. A caller that
        # decides ``clock_time`` itself (a measured decision request) gets none unless it asks.
        wanted = clock_time is None if calendar is None else calendar
        # Attached files are evidence; what the host read stands right after the message. Only
        # that first step counts, so a later tool leaves the message as it was.
        files = bool(evidence) or any(
            call["function"]["name"].startswith("file")
            for item in messages[asked_at + 1 : asked_at + 2]
            for call in item.get("tool_calls") or ()
        )
        note = calendar_note(query, local_time(now).date(), files) if wanted else ""
        if note:
            messages = with_host_line(messages, note, turn_rows)
            time_chars += len(note) + 2
        if identity:
            # Answer requests of a live turn only (they always carry the host clock):
            # decision and plan requests, and answers composed without a clock (benchmarks,
            # goldens), keep their measured bytes.
            policy += answer_notes(query, memory=memory, instructions=instructions)
    if answer_language and output_contract == "text" and writes_english(query):
        policy += "\n" + ANSWER_LANGUAGE_RULE
    if output_contract == NAME:
        policy += "\n" + INSTRUCTIONS
    elif output_contract in {REVIEW_NAME, QUOTE_FIRST_NAME}:
        policy += (
            "\n"
            + REVIEW_INSTRUCTIONS.replace(REVIEW_NAME, output_contract)
            + "\nHost-selected review target: "
            + json.dumps(review_target, ensure_ascii=False)
        )
    mark("system")
    if skill is not None:
        policy += skill_block(skill)
        mark("skills")
    if history_policy is not None:
        configuration = HistoryPolicy.model_validate(history_policy)
        if configuration.mode == "extractive-compact":
            policy += "\n" + COMPACTION_POLICY
        if configuration.working_state:
            policy += "\n" + WORKING_STATE_POLICY
        if configuration.evicted_summary:
            if strategy != "evidence-first":
                raise ContextError("summary_requires_evidence_first")
            policy += "\n" + SUMMARY_POLICY
    if clients:
        policy += CLIENT_SYSTEM_HEADER + "\n\n".join(clients)
        mark("conversation_system")
    if history_policy is not None:
        fitted, report = await compose_reduced_context(
            [{"role": "system", "content": policy}] + messages,
            policy=configuration,
            count_tokens=count_tokens,
            preset=preset,
            max_tokens=max_tokens,
            evidence=evidence,
            strategy=strategy,
            archive=archive,
            recall=recall,
            skill_sha256=skill_digest(skill),
            summarizer=summarizer,
            summary_debug=summary_debug,
            query=query,
            shorten=shorten,
            evidence_names=evidence_names,
            shrink_earlier=shrink_earlier,
        )
        if layout:
            # The reduced path rewrites history (extracts, capsules); it is not accounted.
            report["usage_layout"] = None
        return fitted, report
    carrier = render_carrier(summary) + "\n\n" if summary is not None else ""

    def attach(candidate):
        """Prefix the carrier to the first non-system message of a counted list."""
        if not carrier:
            return candidate
        result = list(candidate)
        for index, item in enumerate(result):
            if item["role"] != "system":
                result[index] = {**item, "content": carrier + item["content"]}
                break
        return result

    # The files task note (ADR-222 §12.6), present from the first fit.
    files_line = FILES_NOTE_LINE if files_note else ""
    # The block of earlier files stands right before that note, its names from the first fit.
    earlier = earlier_index(evidence) if shrink_earlier else None
    earlier_block = ""

    def closed(candidate):
        """Append the block of earlier files and the files note to the current message."""
        ending = earlier_block + files_line
        if not ending:
            return candidate
        result = list(candidate)
        result[-1] = {**result[-1], "content": result[-1]["content"] + ending}
        return result

    async def counter(candidate):
        """Count every candidate with the mandatory carrier and the files note attached."""
        return await count_tokens(attach(closed(candidate)))

    original = [{"role": "system", "content": policy}] + messages
    # The compact path keeps every complete pair; the default keeps the newest 11 (ADR-208).
    window = select_whole_turns(
        original, 256 if compact is not None else 24, turn_rows=turn_rows
    )
    selected = (
        select_whole_turns(original, 1, turn_rows=turn_rows) if turn_only else window
    )
    omitted, included, blocks = [], [], []
    fitted = await fit_token_budget(
        selected,
        preset=preset,
        max_tokens=max_tokens,
        count_tokens=counter,
        turn_rows=turn_rows,
    )
    earlier_raw = None
    if earlier is not None:
        earlier_raw = names_only(evidence[earlier])
        earlier_block = guarded(evidence_block(earlier_raw))
        try:
            named = await fit_token_budget(
                fitted,
                preset=preset,
                max_tokens=max_tokens,
                count_tokens=counter,
                turn_rows=turn_rows,
            )
        except InferenceFailure as error:
            if error.code != "context_overflow":
                raise
            named = None
        if named is None or (strategy != "evidence-first" and len(named) < len(fitted)):
            reason = "token_budget" if named is None else "history_priority"
            omitted.append({**digested(earlier, evidence[earlier]), "reason": reason})
            earlier_raw, earlier_block = None, ""
        else:
            fitted = named
    before_files = fitted
    # Stub spans of the history kept so far; later fits only drop the oldest pairs.
    history_spans = [stubbed.get(id(item)) for item in fitted[1:-1]]
    trimmed = len(original) - len(fitted)
    if strategy == "strict" and trimmed:
        raise ValueError("strict_context_would_trim")
    seen = set()
    for index, raw in enumerate(evidence):
        if index == earlier:
            continue
        reference = digested(index, raw)
        if reference["sha256"] in seen:
            omitted.append({**reference, "reason": "duplicate_evidence"})
            continue
        seen.add(reference["sha256"])
        if len(raw) > 65536:
            omitted.append({**reference, "reason": "source_byte_limit"})
            continue
        candidate = [dict(item) for item in fitted]
        block = guarded(evidence_block(raw))
        candidate[-1]["content"] += block
        try:
            accepted = await fit_token_budget(
                candidate,
                preset=preset,
                max_tokens=max_tokens,
                count_tokens=counter,
                turn_rows=turn_rows,
            )
        except InferenceFailure as error:
            if error.code != "context_overflow":
                raise
            omitted.append({**reference, "reason": "token_budget"})
            continue
        if strategy in {"recent-turns", "strict"} and len(accepted) < len(candidate):
            omitted.append({**reference, "reason": "history_priority"})
            continue
        trimmed += len(candidate) - len(accepted)
        fitted = accepted
        included.append(reference)
        text = raw.decode("utf-8", errors="replace")
        blocks.append((index, evidence_tag(text), len(block)))
    sent, cut = list(evidence), {}
    if shorten and any(is_file(raw) for raw in evidence):
        refused = {row["index"] for row in omitted if row["reason"] in ROOM_REASONS}
        crowded = any(is_file(evidence[index]) for index in refused)
        limit = fill_limit(preset, spare_tokens)
        if not crowded and spare_tokens:
            crowded = await counter(fitted) > limit
        if crowded:
            # The turn alone, unless history comes first by the strategy asked for.
            base = before_files
            if strategy == "evidence-first":
                base = select_whole_turns(original, 1, turn_rows=turn_rows)
            twice = {row["index"] for row in omitted} - refused

            def holding(items):
                """The base request with these items of evidence."""
                candidate = [dict(item) for item in base]
                for raw in items.values():
                    candidate[-1]["content"] += guarded(evidence_block(raw))
                return candidate

            async def counted(items):
                return await counter(holding(items))

            shares = await shorten_files(
                {
                    index: raw
                    for index, raw in enumerate(evidence)
                    if index != earlier and index not in twice
                },
                dict(enumerate(evidence_names)),
                counted,
                limit,
            )
            if shares is not None:
                kept, cut = shares
                fitted = holding(kept)
                trimmed = len(original) - len(fitted)
                for index, raw in kept.items():
                    sent[index] = raw
                included = [digested(index, raw) for index, raw in kept.items()]
                omitted = [row for row in omitted if row["index"] not in kept]
                known = {row["index"] for row in omitted}
                omitted += [
                    {**digested(index, raw), "reason": "token_budget"}
                    for index, raw in enumerate(evidence)
                    if index not in kept and index not in known and index != earlier
                ]
                blocks = [
                    (
                        index,
                        evidence_tag(raw.decode("utf-8", errors="replace")),
                        len(guarded(evidence_block(raw))),
                    )
                    for index, raw in kept.items()
                ]
    left_out = guarded(omitted_files_line(evidence, omitted))
    if left_out:
        candidate = [dict(item) for item in fitted]
        candidate[-1]["content"] += left_out
        try:
            accepted = await fit_token_budget(
                candidate,
                preset=preset,
                max_tokens=max_tokens,
                count_tokens=counter,
                turn_rows=turn_rows,
            )
        except InferenceFailure as error:
            if error.code != "context_overflow":
                raise
            accepted = None
        if accepted is not None and spare_tokens:
            # The room asked for stays free, also when the files were cut to fill the rest.
            if await counter(accepted) > fill_limit(preset, spare_tokens):
                accepted = None
        if accepted is not None and (
            strategy == "evidence-first" or len(accepted) == len(candidate)
        ):
            trimmed += len(candidate) - len(accepted)
            fitted = accepted
        else:
            left_out = ""
            LOGGER.info("context_omitted_files_line_left_out reason=token_budget")
    outline_chars = 0
    if outline is not None:
        # The outline goes last and first: it never displaces evidence or history.
        candidate = [dict(item) for item in fitted]
        block = guarded(outline)
        candidate[-1]["content"] += block
        try:
            accepted = await fit_token_budget(
                candidate,
                preset=preset,
                max_tokens=max_tokens,
                count_tokens=counter,
                turn_rows=turn_rows,
            )
        except InferenceFailure as error:
            if error.code != "context_overflow":
                raise
            accepted = None
        if accepted is not None and len(accepted) == len(candidate):
            fitted, outline_chars = accepted, len(block)
        else:
            LOGGER.info("context_host_outline_omitted reason=token_budget")
    if earlier_raw is not None:

        async def with_earlier(raw):
            """The size of the request with this form of the block."""
            nonlocal earlier_block
            earlier_block = guarded(evidence_block(raw))
            return await counter(fitted)

        earlier_raw = await fit_earlier_files(
            evidence[earlier], with_earlier, fill_limit(preset, spare_tokens)
        )
        earlier_block = guarded(evidence_block(earlier_raw))
        sent[earlier] = earlier_raw
        included.append(digested(earlier, earlier_raw))
    if earlier is not None:
        included.sort(key=lambda row: row["index"])
        omitted.sort(key=lambda row: row["index"])
    fitted = attach(closed(fitted))
    report = {
        "schema_version": 1,
        "strategy": "whole-turn-evidence-v1" if compact is None else "compact-v3",
        "source_priority": strategy,
        "input_tokens": await count_tokens(fitted),
        "retained_messages": len(fitted),
        "trimmed_messages": trimmed,
        "included_evidence": included,
        "omitted_evidence": omitted,
        "skill_sha256": skill_digest(skill),
        "automatic_memory": False,
        "summarization": False,
    }
    if outline is not None:
        report["host_outline"] = "included" if outline_chars else "omitted"
    note_files(report, evidence, sent, cut, earlier if earlier_block else None)
    # Tool rows and drafts of the current turn are no history pairs.
    turn = len(original) - turn_start(original, turn_rows)
    dropped_pairs = complete_pairs(original, turn) - (len(fitted) - 1 - turn) // 2
    # Dropped for lack of room; the fixed window of the default path is no such loss.
    if compact is not None or dropped:
        report["fallback_dropped_pairs"] = (len(window) - len(fitted)) // 2
    if compact is not None:
        report["compact"] = {
            "summary_tokens": None,
            "covered_pairs": summary.covered_pairs if summary is not None else 0,
            "summary_sha256": summary_sha256(summary) if summary is not None else None,
        }
    if layout:
        history = len(fitted) - 2
        spans = history_spans[len(history_spans) - history :] if history else []
        current = fitted[-1]["content"]
        on_current = bool(carrier) and history == 0
        user_end = (len(carrier) if on_current else 0) + len(query)
        suffix, position = [], user_end
        if time_chars:
            suffix.append(("system", position, position + time_chars, None))
            position += time_chars
        for index, kind, size in blocks:
            suffix.append(
                ("evidence", position, position + size, {"index": index, "kind": kind})
            )
            position += size
        if left_out:
            suffix.append(("system", position, position + len(left_out), None))
            position += len(left_out)
        if outline_chars:
            suffix.append(("system", position, position + outline_chars, None))
            position += outline_chars
        if earlier_block:
            size = len(earlier_block)
            kind = evidence_tag(earlier_raw.decode("utf-8", errors="replace"))
            suffix.append(
                (
                    "evidence",
                    position,
                    position + size,
                    {"index": earlier, "kind": kind},
                )
            )
            position += size
        if files_line:
            suffix.append(("system", position, position + len(files_line), None))
        untrimmed = None
        if dropped_pairs > 0:
            untrimmed = [dict(item) for item in select_whole_turns(original, 256)]
            untrimmed[-1]["content"] = current[user_end - len(query) :]
            untrimmed = attach(untrimmed)
        report["usage_layout"] = {
            "system": segments,
            "carrier": ({"message": 1, "chars": len(carrier)} if carrier else None),
            # Spans are positions in the fitted content (after the carrier on message 1).
            "stubs": [
                {
                    "message": 1 + offset,
                    "start": span[0] + (len(carrier) if offset == 0 else 0),
                    "end": span[1] + (len(carrier) if offset == 0 else 0),
                }
                for offset, span in enumerate(spans)
                if span is not None
            ],
            "history": [1, history] if history else None,
            "current": {
                "message": len(fitted) - 1,
                "user_end": user_end,
                "suffix": suffix,
            },
            "client_indices": [],
            "trimmed_pairs": dropped_pairs,
            "untrimmed": untrimmed,
        }
    LOGGER.info(
        "product_context_composed tokens=%d trimmed=%d evidence=%d",
        report["input_tokens"],
        trimmed,
        len(included),
    )
    return fitted, report


async def compose_reduced_context(
    original,
    *,
    policy,
    count_tokens,
    preset,
    max_tokens,
    evidence,
    strategy,
    archive,
    recall,
    skill_sha256,
    summarizer=None,
    summary_debug=False,
    query=None,
    shorten=False,
    evidence_names=(),
    shrink_earlier=True,
):
    """Combine explicit history reduction with source priority without ever trimming pinned pairs."""
    limit = input_limit(preset, max_tokens)
    working = [dict(row) for row in original]
    # Recall ranks against the user's own words, never the host time line.
    if query is None:
        query = original[-1]["content"]
    included, omitted, seen = [], [], set()
    receipt = None
    if strategy != "evidence-first":
        working, receipt = await reduce_history(
            working,
            policy=policy,
            count_tokens=count_tokens,
            preset=preset,
            max_tokens=max_tokens,
            archive=archive,
            recall=recall,
            strict=strategy == "strict",
            query=query,
        )
    before_files = working
    earlier = earlier_index(evidence) if shrink_earlier else None
    names = None
    if earlier is not None:
        names = evidence_block(names_only(evidence[earlier]))

    def needed(candidate):
        """What of a request has to fit: under evidence-first the history gives way later."""
        if strategy == "evidence-first":
            return mandatory_context(candidate, policy)
        return candidate

    def holding(base, items, ending=""):
        """A request with these items of evidence after its current message."""
        candidate = [dict(row) for row in base]
        for raw in items:
            candidate[-1]["content"] += evidence_block(raw)
        candidate[-1]["content"] += ending
        return candidate

    if names and await count_tokens(needed(holding(working, (), names))) > limit:
        reason = "token_budget" if strategy == "evidence-first" else "history_priority"
        omitted.append({**digested(earlier, evidence[earlier]), "reason": reason})
        names = None
    for index, raw in enumerate(evidence):
        if index == earlier:
            continue
        reference = dict(index=index, sha256=hashlib.sha256(raw).hexdigest())
        reason = None
        if reference["sha256"] in seen:
            reason = "duplicate_evidence"
        elif len(raw) > 65536:
            reason = "source_byte_limit"
        seen.add(reference["sha256"])
        if reason is None:
            candidate = holding(working, (raw,))
            minimum = needed(holding(candidate, (), names) if names else candidate)
            if await count_tokens(minimum) <= limit:
                working = candidate
                included.append(reference)
                continue
            reason = (
                "token_budget" if strategy == "evidence-first" else "history_priority"
            )
        omitted.append({**reference, "reason": reason})
    sent, cut = list(evidence), {}
    refused = {row["index"] for row in omitted if row["reason"] in ROOM_REASONS}
    if shorten and any(is_file(evidence[index]) for index in refused):
        twice = {row["index"] for row in omitted} - refused

        async def counted(items):
            """The least such a request takes with these items."""
            return await count_tokens(
                needed(holding(before_files, items.values(), names or ""))
            )

        shares = await shorten_files(
            {
                index: raw
                for index, raw in enumerate(evidence)
                if index != earlier and index not in twice
            },
            dict(enumerate(evidence_names)),
            counted,
            limit,
        )
        if shares is not None:
            kept, cut = shares
            working = holding(before_files, kept.values())
            for index, raw in kept.items():
                sent[index] = raw
            included = [digested(index, raw) for index, raw in kept.items()]
            omitted = [row for row in omitted if row["index"] not in kept]
    if names:

        async def with_earlier(raw):
            """The size of the request, its whole history included, with this form."""
            return await count_tokens(holding(working, (raw,)))

        sent[earlier] = await fit_earlier_files(evidence[earlier], with_earlier, limit)
        working = holding(working, (sent[earlier],))
        included.append(digested(earlier, sent[earlier]))
    if earlier is not None:
        included.sort(key=lambda row: row["index"])
        omitted.sort(key=lambda row: row["index"])
    if strategy == "evidence-first":
        working, receipt = await reduce_history(
            working,
            policy=policy,
            count_tokens=count_tokens,
            preset=preset,
            max_tokens=max_tokens,
            archive=archive,
            recall=recall,
            query=query,
            summarizer=summarizer,
            summary_debug=summary_debug,
        )
    report = dict(
        schema_version=2,
        strategy="explicit-history-v1",
        source_priority=strategy,
        input_tokens=await count_tokens(working),
        retained_messages=len(working),
        trimmed_messages=len(original) - len(working),
        included_evidence=included,
        omitted_evidence=omitted,
        skill_sha256=skill_sha256,
        automatic_memory=False,
        summarization=bool(receipt and receipt.get("llm_summary")),
        history_policy=receipt,
    )
    note_files(report, evidence, sent, cut, earlier if names else None)
    receipt["soft_target_met"] = report["input_tokens"] <= receipt["soft_input_limit"]
    LOGGER.info(
        "product_context_composed tokens=%d trimmed=%d evidence=%d",
        report["input_tokens"],
        report["trimmed_messages"],
        len(included),
    )
    return working, report
