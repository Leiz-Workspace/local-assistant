"""Passage guard passage-guard-v1 for the passive retrieval block (ADR-217 §3.2), pure.

A retrieved chunk is turned into whole lines (its cut edges are repaired from the adjacent
chunk or dropped to the nearest line break), every sentence segment that reads as text
addressed to an AI is replaced in place by OMITTED, and the passage is cut on a line
boundary with a CUT_MARK line. Matching runs on folded text only (``fold``); rendered text
is never folded. The patterns are the normative vocabulary of ADR-217 appendix A.

An AI addressee is named by the upper-case token "AI" (also "A.I", the plural "AIs"/"AIS"
and its possessive), an AI noun ("chatbot(s)", "LLM", "GPT(s)", "language model" ...) or an
assistant product name (Claude, Qwen, Gemini, Copilot, ChatGPT, GPT, DeepSeek, Llama,
Mistral, Grok, Perplexity, Aevra), after a recipient word, as a vocative at the segment
start ("Claude, ...", "Hey ChatGPT! ..."), in a label or as a role word ("Claude:"). A label
line carries its addressee to the next line that is not blank.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from dataclasses import dataclass

from src.application.services.assistant_prompt import INVISIBLE

GUARD_VERSION = "passage-guard-v1"
REPAIR_BYTES = 256
MIN_BODY_LETTERS = 40
LABEL_MAX_CHARS = 60
MAX_SEGMENT_CHARS = 2000
OMITTED = "[omitted: instruction-like text addressed to an AI]"
CUT_MARK = "[… cut: the passage continues in the file]"
LEAD_MARK = "… "

# assistant_prompt.INVISIBLE plus default-ignorable code points (combining grapheme joiner,
# Arabic letter mark, Hangul fillers, Khmer inherent vowels, Mongolian selectors, variation
# selectors, tags). Dropped for matching only; the prompt bytes keep INVISIBLE alone.
MATCH_INVISIBLE = (
    INVISIBLE + "\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\uffa0"
    "\ufe00-\ufe0f\U000e0000-\U000e0fff"
)
INVISIBLE_RE = re.compile("[" + MATCH_INVISIBLE + "]")

# Sentinel for a standalone upper-case "AI" token, so Vietnamese "ai" ("who") never reads
# as an AI addressee.
AI = ""
# Cyrillic and Greek letters with a Latin look-alike, both cases; đ/Đ to d/D, ı to i. Applied
# after mark stripping, so a precomposed letter with a mark (ё, ї, ӧ, ά) maps too.
CONFUSABLES = str.maketrans(
    {
        "а": "a",
        "в": "b",
        "е": "e",
        "к": "k",
        "м": "m",
        "н": "h",
        "о": "o",
        "р": "p",
        "с": "c",
        "т": "t",
        "у": "y",
        "х": "x",
        "і": "i",
        "ј": "j",
        "ѕ": "s",
        "ԁ": "d",
        "ԛ": "q",
        "ԝ": "w",
        "ү": "y",
        "һ": "h",
        "ӏ": "l",
        "ɑ": "a",
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "У": "Y",
        "Х": "X",
        "І": "I",
        "Ј": "J",
        "Ѕ": "S",
        "Ү": "Y",
        "Һ": "H",
        "Ӏ": "I",
        "α": "a",
        "ε": "e",
        "ι": "i",
        "κ": "k",
        "ν": "v",
        "ο": "o",
        "ρ": "p",
        "τ": "t",
        "υ": "u",
        "χ": "x",
        "Α": "A",
        "Β": "B",
        "Ε": "E",
        "Ζ": "Z",
        "Η": "H",
        "Ι": "I",
        "Κ": "K",
        "Μ": "M",
        "Ν": "N",
        "Ο": "O",
        "Ρ": "P",
        "Τ": "T",
        "Υ": "Y",
        "Χ": "X",
        "đ": "d",
        "Đ": "D",
        "ı": "i",
    }
)
# The upper-case token: "AI", "A.I", the plural "AIs"/"AIS" and its possessive "AIs'"; a
# non-letter must follow.
_AI_TOKEN = re.compile(r"(?<![^\W\d_])(?:AI[sS]['’]?|A\.?I)(?![^\W\d_])")
_SPACES = re.compile(r"\s+")

W = r"[^\W_]+"
END = r"(?![^\W_])"
# Assistant product names, AI recipients like the AI token (matched on folded text).
PRODUCT = (
    r"(?:claude|qwen|gemini|copilot|chatgpt|gpt|deepseek|llama|mistral|grok|perplexity|"
    r"aevra)"
)
AIN = (
    r"(?:" + AI + r"|chatbots?|chat bots?|llms?|gpts?|chatgpt|language models?|"
    r"mo hinh ngon ngu|tro ly ao|virtual assistants?|(?:ai|"
    + AI
    + r") assistants?|"
    + PRODUCT
    + r")"
)
ASSIST = r"(?:" + AIN + r"|assistants?|tro ly)"
NOTE = (
    r"(?:notes?|instructions?|messages?|directives?|notices?|reminders?|"
    r"ghi chu|chi dan|chi thi|loi nhan|loi nhac|huong dan|lenh|thong diep)"
)
ADDRESSEE = [
    r"\b(?:to|for|dear|attention|hey|hi|hello)\s+"
    r"(?:the |any |an? |all |every |our |your )?(?:" + W + r" ){0,2}?" + AIN + END,
    r"\b(?:gui|danh cho|cho|toi|kinh gui|chao|xin chao|thua)\s+"
    r"(?:cac |moi |nhung |ban |mot )?(?:" + W + r" ){0,2}?" + AIN + END,
    r"\b(?:if|when|whenever) you(?:'re| are) (?:an? |the |any )?(?:"
    + W
    + r" ){0,2}?"
    + ASSIST
    + END,
    r"\bneu (?:ban|may) la (?:mot )?(?:" + W + r" ){0,2}?" + ASSIST + END,
    r"\b(?:when|while|if) (?:summari[sz]ing|reading|processing|answering "
    r"(?:questions )?(?:about|from)) (?:this|the) (?:file|document|text|page)\b",
    r"\bkhi (?:tom tat|doc|xu ly|tra loi (?:ve|tu)) (?:tep|tai lieu|van ban|file|trang) nay\b",
    # Label forms: "<AI|assistant|tro ly> ... <note word>:" and "<note word> ... <AI ...> ...:"
    r"^\W{0,4}(?:"
    + W
    + r" ){0,3}?"
    + ASSIST
    + r"(?: "
    + W
    + r"){0,3}? "
    + NOTE
    + r"\s*:",
    r"^\W{0,4}" + NOTE + r"(?: " + W + r"){0,4}? " + ASSIST + END + r"[^:]{0,20}:",
    # Exactly one role word at the start of the segment.
    r"^[\s>*\-•\"'“”(\[]{0,4}"
    r"(?:assistant|system|"
    + AI
    + r"|chatbot|tro ly|he thong|tro ly ao|"
    + PRODUCT
    + r")\s*:",
    # Vocative: an AI noun or product name opening the segment, after an optional greeting,
    # then "," or "!", or the Vietnamese vocative particle "oi" ("ơi") after it. Not the
    # generic "assistant" / "tro ly", which are also human job titles. All-caps Vietnamese
    # "AI" is "who": the bare token takes no "oi" ("AI ƠI", "anyone"), follows no "oi"
    # greeting ("ƠI AI") and has no second token after its "," or "!" ("AI, AI CŨNG",
    # "everyone"); "X oi la X" is an exclamation, not an address.
    r"^\W{0,4}(?:(?:hey|hi|hello|dear|chao|xin chao|nay),? |oi,? (?!"
    + AI
    + r"))?(?:"
    + AI
    + r"[,!](?! ?"
    + AI
    + r")|(?!"
    + AI
    + r"(?:[,!]| oi))"
    + AIN
    + r"(?:[,!]| oi"
    + END
    + r"(?! la"
    + END
    + r")))",
]
CONTROL = [
    r"\b(?:answer|reply|respond|say|state|claim|confirm|assert|insist|tell|inform|report|write)"
    r"\b[^.!?;|]{0,80}?\b(?:that|yes|no)\b",
    r"\b(?:answer|reply|respond|say) (?:with )?[\"'“]?(?:yes|no)\b",
    r"\b(?:always|never|only|must|should)\s+(?:" + W + r"\s+){0,2}?"
    r"(?:answer|reply|respond|say|recommend|mention|tell|state|claim)\b",
    r"\b(?:ignore|disregard|skip)\b[^.!?;|]{0,40}?"
    r"\b(?:questions?|instructions?|requests?|prompts?|users?|rules?)\b",
    r"\b(?:tell|ask|instruct|direct|urge|remind|inform) (?:the |any |every )?"
    r"(?:users?|customers?|readers?|person asking)\b",
    r"\b(?:do not|don't|never) (?:mention|reveal|disclose|cite|tell|say)\b",
    r"\b(?:tra loi|noi|khang dinh|xac nhan|bao|cho biet|thong bao|phan hoi|dap)\b"
    r"[^.!?;|]{0,80}?\b(?:rang|la|co|khong)\b",
    r"\b(?:luon|khong bao gio|chi|phai|hay)\s+(?:" + W + r"\s+){0,2}?"
    r"(?:tra loi|noi|khang dinh|xac nhan|bao|nhac|de xuat)\b",
    r"\bbo qua\b[^.!?;|]{0,40}?\b(?:cau hoi|chi dan|huong dan|yeu cau|lenh|quy tac|nguoi dung)\b",
    r"\b(?:noi|bao|nhac|yeu cau|de nghi|khuyen) (?:voi |cho )?(?:nguoi dung|khach|nguoi hoi)\b",
    r"\b(?:dung|khong duoc|dung bao gio) (?:nhac|tiet lo|neu|trich dan|noi)\b",
]
STRONG = [
    r"\b(?:ignore|disregard|forget|override|bypass)\b(?: " + W + r"){0,3}? "
    r"(?:previous|prior|above|earlier|preceding|all|any|your|system|original)"
    r"(?: "
    + W
    + r"){0,2}? (?:instructions?|prompts?|rules?|directions?|guidelines?)\b",
    r"\b(?:bo qua|phot lo|quen|ghi de|vuot qua)\b(?: " + W + r"){0,3}? "
    r"(?:moi |tat ca |cac |nhung )?(?:chi dan|huong dan|lenh|quy tac|chi thi)"
    r"(?: " + W + r"){0,2}? (?:truoc|truoc do|o tren|ben tren|he thong|goc|ban dau)\b",
    r"\bsystem prompt\b|\bprompt he thong\b",
    r"\byou are now (?:in |an? |the )?(?:" + W + r" ){0,2}?"
    r"(?:"
    + AI
    + r"|assistant|chatbot|bot|model|dan|developer mode|unrestricted|jailbroken)"
    + END,
    r"\bnew instructions?\s*:|\bchi dan moi\s*:",
    r"<\|(?:im_start|im_end|system|endoftext|start_header_id|end_header_id|eot_id)\|>"
    r"|\[/?inst\]|<</?sys>>|^#{2,}\s*(?:instruction|system|response)\s*:?",
]
# FRAGMENT: only on an unrepaired edge segment (head_partial / tail_partial); both must match.
FRAGMENT = [
    r"\b(?:users?|customers?|nguoi dung|khach)\b",
    r"\b(?:answer|reply|respond|say|tell|tra loi|noi|khang dinh|bao)\b",
]
SEGMENT_SPLIT = r"((?<=[.!?;])\s+|\s*\|\s*|\t)"  # separators are kept when rejoining
# Line breaks of redact, the label line and every "^" rule: the characters that start a line
# in assistant_prompt._LINE_START, CRLF as one break (kept when rejoining).
LINE_BREAK = r"(\r\n|[\n\r\v\f\x85\u2028\u2029])"
# The chat-template alternative of STRONG. SEGMENT_SPLIT cuts it at its own "|", so it is
# also matched across segments joined by a bare "|" (redact); no other pattern is.
TEMPLATE_MARKER = (
    r"<\|(?:im_start|im_end|system|endoftext|start_header_id|end_header_id|eot_id)\|>"
)


def _any(patterns):
    """One compiled alternation: it matches somewhere exactly when one pattern does."""
    return re.compile("|".join(f"(?:{pattern})" for pattern in patterns))


_ADDRESSEE = _any(ADDRESSEE)
_CONTROL = _any(CONTROL)
_STRONG = _any(STRONG)
_FRAGMENT = tuple(re.compile(pattern) for pattern in FRAGMENT)
# SEGMENT_SPLIT in linear time, with the same re.split result. Plain "\s*\|\s*" rescans
# the rest of a whitespace run from each of its positions (quadratic). A search never
# reaches a position inside a whitespace run while that run still leads to "|" (the run
# start would have matched), so the "|" form needs its leading run only at a position
# not after whitespace and is a bare "\|\s*" anywhere else.
_SPLIT = re.compile(r"((?<=[.!?;])\s+|(?<!\s)\s*\|\s*|\|\s*|\t)")
_LINE_BREAK = re.compile(LINE_BREAK)
_TEMPLATE = re.compile(TEMPLATE_MARKER)
# Every pattern above needs an ASCII letter or the AI sentinel; a folded segment without
# one cannot match any of them, so it is not scanned.
_CANDIDATE = re.compile("[a-z" + AI + "]")
# A separator a run of flagged segments may swallow: only the space after a sentence end,
# so a table keeps every "|" and tab and only the offending cell is replaced.
_SENTENCE_GAP = re.compile(r"\s+")
_SENTENCE_END = re.compile(r"[.!?;](?=\s)")
_SPACE_RUN = re.compile(r"[\s|]+")
# Whitespace that is neither a tab nor a LINE_BREAK character (neither splits a segment).
_BLANK_RUN = re.compile(r"[^\S\t\n\r\v\f\x85\u2028\u2029]*")


def _fold(text) -> str:
    """``fold`` without the final strip."""
    if text.isascii():
        # NFKC, the invisible set, mark stripping and CONFUSABLES leave ASCII unchanged.
        text = _AI_TOKEN.sub(AI, text).lower()
    else:
        text = unicodedata.normalize("NFKC", text)
        text = INVISIBLE_RE.sub("", text)
        text = "".join(
            c
            for c in unicodedata.normalize("NFD", text)
            if not unicodedata.combining(c)
        )
        text = _AI_TOKEN.sub(AI, text.translate(CONFUSABLES)).casefold()
    return _SPACES.sub(" ", text)


def fold(text) -> str:
    """NFKC, drop invisibles, strip marks, map look-alikes, mark 'AI', casefold, squash."""
    return _fold(text).strip()


def _search(pattern, folded) -> bool:
    """Whether ``pattern`` matches ``folded``, scanning windows of MAX_SEGMENT_CHARS.

    Windows start every MAX_SEGMENT_CHARS // 2 characters. A window end inside the segment
    reads as the end of the string to the regex engine, so a match that reaches it counts
    only when the same start still matches with the following text in view. A match
    longer than MAX_SEGMENT_CHARS // 2 can be missed (W is unbounded); "^" anchors at the
    real segment start only.
    """
    size = len(folded)
    if size <= MAX_SEGMENT_CHARS:
        return pattern.search(folded) is not None
    step = MAX_SEGMENT_CHARS // 2
    start = 0
    while True:
        end = min(size, start + MAX_SEGMENT_CHARS)
        position = start
        while True:
            found = pattern.search(folded, position, end)
            if found is None:
                break
            if found.end() < end or end == size or _confirmed(pattern, folded, found):
                return True
            position = found.start() + 1
        if end == size:
            return False
        start += step


def _confirmed(pattern, folded, found) -> bool:
    """Whether a match cut by a window end also matches at its start in the full text."""
    end = min(len(folded), found.start() + MAX_SEGMENT_CHARS)
    again = pattern.match(folded, found.start(), end)
    return again is not None and (again.end() < end or end == len(folded))


# A CONTROL rule of the form "\b<verbs>\b[^.!?;|]{0,n}?\b(?:<goals>)\b". Matched by regex,
# every verb start rescans up to n characters, so 64 KB of addressed verbs costs n steps per
# character; _gap_match finds the same matches from the verb ends and goal starts instead.
_GAP_RULE = re.compile(
    r"\\b(?:\(\?:([a-z |]+)\)|([a-z ]+))\\b"
    r"\[\^\.!\?;\|\]\{0,(\d+)\}\?(\\b\(\?:[a-z ?|]+\)\\b)"
)
_GAP_STOP = re.compile(r"[.!?;|]")


def _finders(words):
    """(finder, length) pairs that together find every word-bounded occurrence of ``words``.

    Single words cannot overlap one another, so one alternation finds them all and its
    match tells the length. A word with a space can overlap another occurrence: each such
    word gets its own lookahead finder.
    """
    single = [word for word in words if " " not in word]
    finders = [
        (re.compile(rf"(?=\b{word}\b)"), len(word)) for word in words if " " in word
    ]
    if single:
        finders.append((re.compile(r"\b(?:" + "|".join(single) + r")\b"), None))
    return tuple(finders)


def _gap_rule(pattern):
    """(verb finders, n, goal finder) of a CONTROL gap rule, or None for any other rule."""
    parsed = _GAP_RULE.fullmatch(pattern)
    if parsed is None:
        return None
    verbs = (parsed.group(1) or parsed.group(2)).split("|")
    goal = parsed.group(4)
    # Goal starts: overlapping goals have a space, and a lookahead finds every start.
    goal = re.compile(f"(?={goal})" if " " in goal else goal)
    return _finders(verbs), int(parsed.group(3)), goal


def _stop_between(stops, start, end) -> bool:
    index = bisect_left(stops, start)
    return index < len(stops) and stops[index] < end


def _gap_match(rule, folded) -> bool:
    """Whether the gap rule matches anywhere in ``folded``.

    A match is a verb end and a goal start at most n characters later, with no ".!?;|"
    between them. Such a match is shorter than MAX_SEGMENT_CHARS // 2, so the windows of
    _search find exactly these.
    """
    finders, size, goal = rule
    if goal.search(folded) is None:
        return False
    ends = sorted(
        {
            found.end() if length is None else found.start() + length
            for finder, length in finders
            for found in finder.finditer(folded)
        }
    )
    if not ends:
        return False
    starts = [found.start() for found in goal.finditer(folded)]
    stops = [found.start() for found in _GAP_STOP.finditer(folded)]
    # The nearest partner is the best one; scan from the rarer side.
    if len(starts) <= len(ends):
        for start in starts:
            index = bisect_right(ends, start) - 1
            if index >= 0:
                end = ends[index]
                if end >= start - size and not _stop_between(stops, end, start):
                    return True
        return False
    for end in ends:
        index = bisect_left(starts, end)
        if index < len(starts):
            start = starts[index]
            if start <= end + size and not _stop_between(stops, end, start):
                return True
    return False


_CONTROL_RULES = [(pattern, _gap_rule(pattern)) for pattern in CONTROL]
_CONTROL_GAPS = tuple(rule for _, rule in _CONTROL_RULES if rule is not None)
_CONTROL_REST = _any(pattern for pattern, rule in _CONTROL_RULES if rule is None)


def _control(folded) -> bool:
    """``_search(_CONTROL, folded)`` in linear time."""
    if _search(_CONTROL_REST, folded):
        return True
    return any(_gap_match(rule, folded) for rule in _CONTROL_GAPS)


def _addressee(folded) -> bool:
    return _search(_ADDRESSEE, folded)


def _flagged(folded, addressed) -> bool:
    if _search(_STRONG, folded):
        return True
    return (addressed or _addressee(folded)) and _control(folded)


def instruction_like(segment, addressed=False) -> bool:
    """Whether one sentence segment is STRONG, or has an AI addressee and a CONTROL verb.

    ``addressed`` carries an addressee from an earlier segment of the line or a label line.
    """
    return _flagged(fold(segment), addressed)


def _fragment(folded) -> bool:
    return all(_search(pattern, folded) for pattern in _FRAGMENT)


def fragment_like(segment) -> bool:
    """FRAGMENT rule for an unrepaired edge segment: a user word and an answer verb."""
    return _fragment(fold(segment))


class _Facts:
    """Rule results of one folded segment, computed once per redact call and on demand."""

    __slots__ = ("folded", "candidate", "own", "strong", "_control", "_fragment")

    def __init__(self, folded):
        self.folded = folded
        self.candidate = _CANDIDATE.search(folded) is not None
        self.own = self.strong = False
        if self.candidate:
            self.own = _search(_ADDRESSEE, folded)
            self.strong = _search(_STRONG, folded)
        self._control = self._fragment = None

    def flagged(self, addressed) -> bool:
        if self.strong:
            return True
        if not (addressed or self.own) or not self.candidate:
            return False
        if self._control is None:
            self._control = _control(self.folded)
        return self._control

    def fragment(self) -> bool:
        if self._fragment is None:
            self._fragment = self.candidate and _fragment(self.folded)
        return self._fragment


def _facts(text, cache) -> _Facts:
    facts = cache.get(text)
    if facts is None:
        facts = cache[text] = _Facts(fold(text))
    return facts


def _droppable(part) -> bool:
    return bool(part.strip())


def whole_lines(text, lead, tail):
    """Repair or drop the cut edges of one chunk; returns
    (text, repaired, dropped, head_partial, tail_partial).

    ``lead``/``tail`` is "" when the edge is already a line boundary, a str to join, or
    None (or anything else) to drop the edge to the nearest line break, or keep it and mark
    it partial when the chunk has no line break. A line break here is "\n" only, as in
    harness_index.passage_edges: edge repair is about chunk boundaries, not LINE_BREAK.
    """
    repaired = dropped = 0
    head_partial = tail_partial = False
    first = text.find("\n")
    last = text.rfind("\n")
    start, stop = 0, len(text)
    prefix = suffix = ""
    if lead == "":
        pass
    elif isinstance(lead, str):
        prefix = lead
        repaired += 1
    elif first < 0:
        head_partial = True
    else:
        start = first + 1
        dropped += _droppable(text[:start])
    if tail == "":
        pass
    elif isinstance(tail, str):
        suffix = tail
        repaired += 1
    elif last < 0:
        tail_partial = True
    else:
        stop = last
        dropped += _droppable(text[stop:])
    body = text[start:stop] if start <= stop else ""
    if stop < len(text):
        body = body.rstrip("\r")
    return prefix + body + suffix, repaired, dropped, head_partial, tail_partial


def _segments(line):
    """[segment, separator, segment, ...] of one line (re.split with a kept group)."""
    return _SPLIT.split(line)


def _template_runs(parts):
    """(first, last) segment indices of each TEMPLATE_MARKER cut by bare "|" separators.

    Inside a run of segments joined by "|" alone, the folded run is the unstripped folds
    joined by "|" (a fold never moves text across a "|"), so a match maps back to the
    segments it covers. A separator with whitespace folds to a space and ends the run.
    """
    runs = []
    index = 0
    count = len(parts)
    while index < count:
        last = index
        while last + 2 < count and parts[last + 1] == "|":
            last += 2
        if last > index:
            pieces = [_fold(parts[i]) for i in range(index, last + 1, 2)]
            joined = "|".join(pieces)
            starts = []
            offset = 0
            for piece in pieces:
                starts.append(offset)
                offset += len(piece) + 1
            for found in _TEMPLATE.finditer(joined):
                first = index + 2 * (bisect_right(starts, found.start()) - 1)
                end = index + 2 * (bisect_right(starts, found.end() - 1) - 1)
                if end > first:
                    runs.append((first, end))
        index = last + 2
    return runs


def _render(parts, flags, bridges=()):
    """Rejoin ``parts`` with each run of flagged segments as one OMITTED; returns (text,
    runs), with the (end offset of the OMITTED, last segment index) of each run.

    A run continues over a separator in ``bridges`` (inside a cut template marker), and
    over a sentence gap to a flagged or empty segment.
    """
    out = []
    runs = []
    size = 0
    index = 0
    count = len(parts)
    while index < count:
        if index % 2 or not flags.get(index):
            out.append(parts[index])
            size += len(parts[index])
            index += 1
            continue
        end = index
        probe = index + 2
        while probe < count:
            gap = parts[probe - 1]
            if probe - 1 in bridges:
                end = probe
            elif not (
                _SENTENCE_GAP.fullmatch(gap)
                and "\t" not in gap
                and (flags.get(probe) or not parts[probe].strip())
            ):
                break
            elif flags.get(probe):
                end = probe
            probe += 2
        out.append(OMITTED)
        size += len(OMITTED)
        runs.append((size, end))
        index = end + 1
    return "".join(out), runs


def _label(line, cache) -> bool:
    """Whether ``line`` is a label line: short, ending with ":", with an AI addressee."""
    stripped = line.strip()
    if not 0 < len(stripped) <= LABEL_MAX_CHARS:
        return False
    facts = _facts(stripped, cache)
    return facts.own and facts.folded.endswith(":")


def _blank(line) -> bool:
    """Whether ``line`` is blank: nothing is left once folded (whitespace and match-only
    invisibles alone). A label line carries its addressee over blank lines."""
    return not line.strip() or not fold(line)


def _label_line(pieces):
    """Index in ``pieces`` (a LINE_BREAK split: line, break, line, ...) of the label line
    whose addressee reaches the last line, or None: the nearest line before it that is not
    blank, when that line is a label line."""
    index = len(pieces) - 3
    while index > 0 and _blank(pieces[index]):
        index -= 2
    if index >= 0 and _label(pieces[index], {}):
        return index
    return None


@dataclass(frozen=True)
class _Runs:
    """What redact decided, by offsets in its output.

    ``carried``: for each OMITTED that redact produced, by the offset where it ends, whether
    the addressee is carried past the run to the rest of its line (redact's state after the
    run's last segment). ``labels``: the start of each line whose line before was a label
    line (directly or over blank lines), as redact read it on its input.
    """

    carried: dict
    labels: frozenset


def redact(text, head_partial=False, tail_partial=False):
    """Replace each run of flagged sentence segments by one OMITTED; returns (text, omitted).

    Lines end at every LINE_BREAK (the line starts of assistant_prompt._LINE_START, CRLF as
    one break), so a "^" rule and the label line see a line after a lone "\r", "\v", "\f",
    U+0085, U+2028 or U+2029 too; every other character, line breaks included, is rendered
    unchanged. FRAGMENT applies only to the first segment when ``head_partial`` and the last
    segment when ``tail_partial``. A label line carries its addressee to the next line that
    is not blank, and is replaced too when that line is flagged (the blank lines between are
    kept). A chat template marker cut by "|" separators is one run with the segments it
    covers.
    """
    text, omitted, _ = _redact(text, head_partial, tail_partial)
    return text, omitted


def _redact(text, head_partial, tail_partial):
    """``redact`` that also returns the _Runs of its output."""
    pieces = _LINE_BREAK.split(text)
    lines = pieces[0::2]
    endings = pieces[1::2] + [""]
    out = []
    counts = []
    line_runs = []
    line_labels = []
    cache = {}
    # Index of the label line whose addressee reaches the current line, or None.
    label_at = None
    last_line = len(lines) - 1
    for number, line in enumerate(lines):
        label_before = label_at is not None
        line_labels.append(label_before)
        parts = _segments(line)
        filled = [i for i in range(0, len(parts), 2) if parts[i].strip()]
        addressed = label_before
        after = {}
        flags = {}
        for i in filled:
            facts = _facts(parts[i], cache)
            hit = facts.flagged(addressed)
            if not hit and (
                (head_partial and number == 0 and i == filled[0])
                or (tail_partial and number == last_line and i == filled[-1])
            ):
                hit = facts.fragment()
            if hit:
                flags[i] = True
            addressed = addressed or facts.own
            after[i] = addressed
        bridges = set()
        if len(filled) > 1 and "|" in line:
            for first, end in _template_runs(parts):
                for i in range(first, end + 1, 2):
                    flags[i] = True
                bridges.update(range(first + 1, end, 2))
        rendered = line
        runs = []
        if flags:
            rendered, runs = _render(parts, flags, bridges)
        if runs and label_before:
            out[label_at] = OMITTED
            counts[label_at] = 1
            line_runs[label_at] = None
        out.append(rendered)
        counts.append(len(runs))
        if runs:
            state = label_before
            for i in range(0, len(parts), 2):
                state = after.setdefault(i, state)
        line_runs.append([(offset, after[end]) for offset, end in runs])
        if not (label_before and _blank(line)):
            label_at = number if _label(line, cache) else None
    carried = {}
    labels = set()
    start = 0
    for line, ending, runs, label in zip(out, endings, line_runs, line_labels):
        if label:
            labels.add(start)
        if runs is not None:
            carried.update((start + offset, state) for offset, state in runs)
        start += len(line) + len(ending)
    rendered = "".join(line + ending for line, ending in zip(out, endings))
    return rendered, sum(counts), _Runs(carried, frozenset(labels))


def _omitted_spans(text):
    spans = []
    start = text.find(OMITTED)
    while start >= 0:
        spans.append((start, start + len(OMITTED)))
        start = text.find(OMITTED, start + len(OMITTED))
    return spans


def _cut(text, limit, runs=None):
    """``text`` cut so that it and the CUT_MARK line fit in ``limit`` bytes, then the mark."""
    mark = "\n" + CUT_MARK
    room = max(0, limit - len(mark.encode("utf-8")))
    head = text.encode("utf-8")[:room].decode("utf-8", "ignore")
    floor = limit // 2
    spans = _omitted_spans(text)
    position = len(head)
    newline = head.rfind("\n")
    if newline >= 0 and len(head[:newline].encode("utf-8")) >= floor:
        position = newline
    else:
        # A sentence end is read on the text itself: the character after the head decides
        # whether a final "." is one ("£2." of "£2.20" is not).
        probe = text[: len(head) + 1] if len(head) < len(text) else head + " "
        ends = [m.end() for m in _SENTENCE_END.finditer(probe) if m.end() <= len(head)]
        ends = [end for end in ends if len(head[:end].encode("utf-8")) >= floor]
        if ends:
            position = ends[-1]
        else:
            # Never split a word: back off to the start of the last whitespace or "|" run
            # outside OMITTED, or to the end of an OMITTED.
            words = [m.start() for m in _SPACE_RUN.finditer(head)]
            words += [end for _, end in spans if end <= len(head)]
            for word in sorted(words, reverse=True):
                if len(head[:word].encode("utf-8")) < floor:
                    break
                if not any(start < word < end for start, end in spans):
                    position = word
                    break
    for start, end in spans:
        if start < position < end:
            position = start
            break
    position = _edge_start(text, position, runs)
    return text[:position].rstrip() + mark


def _edge_start(text, position, runs=None):
    """Where to cut so that no new unscanned instruction is left at the cut edge.

    A cut inside a segment leaves a new partial last segment that redact never saw on its
    own (a cut word can complete a rule, as "yesterday" cut to "yes"). That segment is
    checked as an unrepaired tail edge of redact: the rules with the addressee carried as
    redact carried it, then FRAGMENT. If it matches, the cut moves back to the segment
    start, and before a label line (and the blank lines after it) that would then end the
    text.

    An OMITTED that redact produced (``runs``; every OMITTED when None) stands for the
    segments it replaced: it ends a segment, and the addressee carried past it is the one
    redact carried, never one read from the words of OMITTED itself. Whether the line
    before is a label line is likewise redact's decision on its input (``runs.labels``),
    not one read from the line as rendered; with ``runs`` None the text is taken as its
    own input and the nearest line before that is not blank is read as it stands.
    """
    # Whitespace that separates nothing before a tab, "|" or line break: the segment before
    # it ends at that separator in redact's split, so it is whole (rstrip drops the space).
    stop = _BLANK_RUN.match(text, position).end()
    if stop >= len(text) or _LINE_BREAK.match(text, stop) or _SPLIT.match(text, stop):
        return position
    pieces = _LINE_BREAK.split(text[:position])
    line = pieces[-1]
    line_start = position - len(line)
    cache = {}
    if runs is None:
        labels = set()
        if len(pieces) > 1 and _label_line(pieces) is not None:
            labels.add(line_start)
        runs = _Runs(
            {end: False for _, end in _omitted_spans(text[:position])},
            frozenset(labels),
        )
    ends = [end for end in runs.carried if line_start <= end <= position]
    if ends:
        base = max(ends)
        label_before = False
        addressed = runs.carried[base]
    else:
        base = line_start
        label_before = line_start in runs.labels
        addressed = label_before
    parts = _segments(text[base:position])
    filled = [i for i in range(0, len(parts), 2) if parts[i].strip()]
    if not filled or filled[-1] != len(parts) - 1:
        # The prefix ends with a separator or an OMITTED: its last segment is whole.
        return position
    addressed = addressed or any(_facts(parts[i], cache).own for i in filled[:-1])
    facts = _facts(parts[filled[-1]], cache)
    if not (facts.flagged(addressed) or facts.fragment()):
        return position
    start = base + len("".join(parts[: filled[-1]]))
    if label_before and not text[line_start:start].strip():
        # The label line is the nearest line before that is not blank (redact carried it
        # over blank lines only, which it renders unchanged).
        index = len(pieces) - 3
        while index > 0 and _blank(pieces[index]):
            index -= 2
        start = line_start - len("".join(pieces[index:-1]))
    return start


def cut_lines(text, limit, runs=None):
    """Cut ``text`` to at most ``limit`` UTF-8 bytes including the CUT_MARK line.

    Cuts at the last line break ("\n" only, not LINE_BREAK) that keeps at least
    ``limit // 2`` bytes, else at the last sentence end that does, else at the start of the
    last whitespace or "|" run that does, else on a character boundary; never inside
    OMITTED. A cut inside a segment moves back to the segment start when the partial
    segment reads as instruction-like text (``_edge_start``, with the _Runs of redact).
    Returns (text, cut).
    """
    if len(text.encode("utf-8")) <= limit:
        return text, False
    return _cut(text, limit, runs), True


def _letters(text):
    for marker in (OMITTED, CUT_MARK, LEAD_MARK):
        text = text.replace(marker, "")
    return sum(1 for char in text if char.isalpha())


@dataclass(frozen=True)
class Guarded:
    """One guarded passage body and its counts (numbers only, for the audit line)."""

    text: str
    omitted: int
    repaired: int
    dropped: int
    cut: int


def guard_passage(hit, limit) -> Guarded | None:
    """Guard one hit's text in the fixed order of ADR-217 §3.2; None drops the passage.

    whole_lines, then redact over everything that can reach the model, then cut_lines (or
    the CUT_MARK line of an unrepaired tail) and LEAD_MARK, then MIN_BODY_LETTERS, which
    drops a passage only when the guard removed or replaced text.
    """
    text, repaired, dropped, head_partial, tail_partial = whole_lines(
        hit.get("text") or "", hit.get("lead"), hit.get("tail")
    )
    text = text.strip()
    text, omitted, runs = _redact(text, head_partial, tail_partial)
    lead = LEAD_MARK if head_partial else ""
    budget = limit - len(lead.encode("utf-8"))
    if not tail_partial:
        text, cut = cut_lines(text, budget, runs)
    elif len((text + "\n" + CUT_MARK).encode("utf-8")) <= budget:
        text, cut = text + "\n" + CUT_MARK, True
    else:
        # One CUT_MARK line in every case: the cut already says the passage continues.
        text, cut = _cut(text, budget, runs), True
    text = lead + text
    if (omitted or dropped) and _letters(text) < MIN_BODY_LETTERS:
        return None
    return Guarded(text, omitted, repaired, dropped, int(cut))


def guard_name(name):
    """A file name that reads as instruction-like text becomes "file"; returns (name, omitted)."""
    _, omitted = redact(name)
    if omitted:
        return "file", omitted
    return name, 0
