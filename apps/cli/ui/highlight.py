"""Light colours for one line of code: words of the language, strings, numbers and comments."""

import re

HASH = {
    "python", "py", "bash", "sh", "shell", "zsh", "yaml", "yml", "toml", "ruby", "rb", "r", "make",
    "dockerfile", "ini", "conf", "powershell", "perl",
}  # fmt: skip
SLASHES = {
    "js", "javascript", "ts", "typescript", "jsx", "tsx", "c", "cpp", "c++", "cs", "csharp", "java",
    "go", "rust", "rs", "kotlin", "kt", "swift", "php", "scala", "dart", "scss", "json5",
}  # fmt: skip
DASHES = {"sql", "lua", "haskell", "hs"}
KEYWORDS = frozenset(
    "and as assert async await break case catch class const continue def default del do done echo elif "
    "else enum esac except export extends false fi finally fn for from func function global if impl "
    "implements import in interface is lambda let match mod module mut new nil nonlocal not null None "
    "or package pass private protected pub public raise return self static struct super switch then "
    "this throw true True False try type typeof undefined use var void while with yield "
    "int float str bool dict list set tuple string number boolean".split()
)
SQL = frozenset(
    "select from where insert into values update set delete create table alter drop join left right inner "
    "outer on group by order having limit offset as and or not null is in like between distinct union all "
    "primary key foreign references index view default case when then else end".split()
)
PLAIN = frozenset({"", "text", "txt", "plain", "plaintext", "output", "log", "console"})
STRING = r"\"(?:\\.|[^\"\\])*\"?|'(?:\\.|[^'\\])*'?|`(?:\\.|[^`\\])*`?"
NUMBER = r"\b(?:0[xX][0-9a-fA-F]+|\d[\d_]*(?:\.\d+)?)\b"


def pattern(language):
    """The token pattern of a language family."""
    comment = (
        r"(?:^|(?<=\s))\#.*"
        if language in HASH
        else r"//.*|/\*.*?(?:\*/|$)"
        if language in SLASHES
        else r"--.*"
        if language in DASHES
        else r"(?!)"
    )
    return re.compile(
        rf"(?P<comment>{comment})|(?P<string>{STRING})|(?P<number>{NUMBER})"
        r"|(?P<word>[A-Za-z_][\w]*)(?P<call>(?=\())?"
    )


CACHE = {}


def highlight(line, language, style=""):
    """Return the styled spans of one line; ``style`` is added to each of them."""
    language = language.lower()
    if language in PLAIN:
        return [(line, style)]
    tokens = CACHE.setdefault(language, pattern(language))
    spans, last = [], 0
    for match in tokens.finditer(line):
        kind = match.lastgroup
        if kind == "word" or kind == "call":
            word = match["word"]
            known = word.lower() in SQL if language == "sql" else word in KEYWORDS
            kind = "keyword" if known else "name" if match["call"] is not None else None
        if kind is None:
            continue
        spans.append((line[last : match.start()], style))
        token = "muted italic" if kind == "comment" else kind
        spans.append((match[0], f"{token} {style}".strip()))
        last = match.end()
    spans.append((line[last:], style))
    return [span for span in spans if span[0]]
