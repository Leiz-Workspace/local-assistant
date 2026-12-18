"""ADR-222 §12 r3 review: regressions found in the PR-B..PR-D stack (failing until fixed).

Synthetic programs and names only; no r1/r2 answer strings.
"""

from types import SimpleNamespace

import pytest

from apps.harness.code_tool import program_writes
from src.application.services.file_turn_answer import answer_policy, turn_facts
from src.application.services.output_naming import host_output_name
from src.infrastructure.artifact_store import display_name

# Programs that only READ the user's files. §12.3 counts ``open(..., mode)`` as a write
# only when its mode has w/a/x/+; ``ZipFile.open(member)`` and ``Image.open(path)`` take
# a member or path first, never a mode.
READ_ONLY_PROGRAMS = [
    # Reading a .docx part through zipfile: a common way to read raw Word XML.
    "import zipfile\n"
    "with zipfile.ZipFile('hop dong.docx') as z:\n"
    "    print(z.open('word/document.xml').read()[:200])\n",
    # The same with the member name in a variable.
    "import zipfile\n"
    "z = zipfile.ZipFile('hop dong.docx')\n"
    "for member in z.namelist():\n"
    "    print(member, len(z.open(member).read()))\n",
    # Reading an image size.
    "from PIL import Image\nprint(Image.open('chart.png').size)\n",
]


@pytest.mark.parametrize("code", READ_ONLY_PROGRAMS)
def test_read_only_open_calls_are_not_writes(code):
    assert program_writes(code) is False


def read_only_run(code):
    """A completed code.run that printed an answer and wrote no file."""
    display = {
        "status": "completed",
        "exit_code": 0,
        "stderr": "",
        "files": [],
        "writes": program_writes(code),
    }
    return SimpleNamespace(tool="code.run", state="completed", display=display)


@pytest.mark.parametrize("code", READ_ONLY_PROGRAMS)
def test_question_turn_that_reads_a_part_keeps_the_model_answer(code):
    # A question about the file ("how many clauses?") answered by a read-only program
    # must take the guarded path (model text + "no new file" status line). The host
    # policy would replace the answer with "the edit did not finish" and skip the
    # answer call, so the user never gets the answer.
    facts = turn_facts([read_only_run(code)], file_layout=True, exit="final_text")
    assert answer_policy(facts, True) == "guarded"


def test_to_csv_without_a_path_is_not_a_write():
    # DataFrame.to_csv() without a path returns text; printing it writes no file.
    code = (
        "import pandas as pd\n"
        "df = pd.read_excel('doanh thu.xlsx')\n"
        "print(df.head().to_csv(index=False))\n"
    )
    assert program_writes(code) is False


@pytest.mark.parametrize(
    "program",
    [
        "báo cáo\u200btháng 5.docx",  # a zero-width space between typed words
        "báo cáo: tháng 5.docx",  # a character a download name may not carry
        " báo cáo tháng 5.docx",  # a leading space
    ],
)
def test_host_name_is_always_a_valid_download_name(program):
    # §12.2: the host is the only namer. A program name whose tokens the user typed is
    # kept as it is, so a hidden or unsafe character in it makes keep_output refuse the
    # file (invalid_name) instead of the host naming it.
    name, _ = host_output_name(
        program,
        ["hop dong.docx"],
        ["Lưu bản sửa thành báo cáo tháng 5 giúp tôi"],
        ["hop dong.docx"],
    )
    assert display_name(name)[0] == name


def test_scrub_leaves_an_input_name_that_contains_a_program_name():
    # The program wrote "report.docx" (renamed by the host) and printed the name of the
    # user's input "Q3 report.docx". The exact-substring scrub rewrites the input name
    # into "Q3 <host name>", so the observation names a file that does not exist.
    from apps.harness.code_tool import scrubbed
    from src.infrastructure.code_sandbox import CodeRunResult

    host = "Q3 report - bản sửa.docx"
    result = CodeRunResult(
        status="completed",
        exit_code=0,
        elapsed_ms=1,
        stdout="loaded Q3 report.docx\nwrote report.docx\n".encode(),
        stdout_truncated=False,
        stderr=b"",
        files=(),
    )
    # run_code_tool passes the mounted input names (and the names the conversation
    # holds) as the names that exist; they are never rewritten.
    out = scrubbed(result, [("report.docx", host, b"PK")], keep=["Q3 report.docx"])
    assert out.stdout.decode() == f"loaded Q3 report.docx\nwrote {host}\n"
