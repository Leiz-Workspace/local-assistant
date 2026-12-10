"""ADR-210 §5.3 and S3: the SKILL.md frontmatter grammar and the alias-free YAML loader."""

import time

import pytest

from src.infrastructure.skill_library import (
    MAX_FRONTMATTER_BYTES,
    FrontmatterError,
    parse_frontmatter,
    skill_template,
)


def doc(head, body="# Body\n"):
    return f"---\n{head}---\n{body}".encode()


def refused(raw):
    with pytest.raises(FrontmatterError) as caught:
        parse_frontmatter(raw)
    assert caught.value.state == "invalid_frontmatter"


def test_minimal_skill_parses_with_its_body():
    parsed = parse_frontmatter(doc("name: viet-email\ndescription: Viết email\n"))
    assert parsed.name == "viet-email"
    assert parsed.description == "Viết email"
    assert parsed.body == "# Body\n"
    assert parsed.ignored_keys == () and parsed.license is None


def test_optional_and_ignored_keys():
    parsed = parse_frontmatter(
        doc(
            "name: a\ndescription: ' d '\nlicense: MIT\n"
            "metadata:\n  version: 1.2\n  author: Leiz\n"
            "allowed-tools: Bash, Read\nversion: 3\nextra:\n  k: v\n"
        )
    )
    assert parsed.description == "d"
    assert parsed.license == "MIT"
    assert parsed.version == "1.2"
    # allowed-tools and the other keys are recorded and never granted (S8).
    assert parsed.ignored_keys == ("allowed-tools", "version", "extra")


def test_closing_fence_at_end_of_file_and_empty_body():
    parsed = parse_frontmatter(b"---\nname: a\ndescription: d\n---")
    assert parsed.body == ""
    assert parse_frontmatter(b"---\nname: a\ndescription: d\n---\n").body == ""


def test_template_parses():
    parsed = parse_frontmatter(skill_template("viet-email").encode())
    assert parsed.name == "viet-email"


@pytest.mark.parametrize(
    "head",
    [
        "name: &x a\ndescription: d\n",  # anchor
        "base: &b {k: v}\nname: a\ndescription: d\nother: *b\n",  # alias
        "name: a\ndescription: d\n<<: *missing\n",  # merge through an alias
        "name: !!python/name:os.system a\ndescription: d\n",  # non-core tag
        "name: a\ndescription: !!binary aGk=\n",
        "name: a\ndescription: d\nset: !!set {a, b}\n",
        "name: !custom a\ndescription: d\n",
    ],
)
def test_frontmatter_alias_anchor_and_tag_are_refused(head):
    refused(doc(head))


def test_explicit_core_tags_are_accepted():
    parsed = parse_frontmatter(doc("name: !!str a\ndescription: !!str d\n"))
    assert parsed.name == "a"


def test_frontmatter_yaml_bomb_is_refused_quickly():
    lines = ["a0: &a0 [x, x, x, x, x, x, x, x, x]"]
    for level in range(1, 9):
        lines.append(f"a{level}: &a{level} [{', '.join([f'*a{level - 1}'] * 9)}]")
    head = "\n".join(lines) + "\nname: a\ndescription: d\n"
    started = time.monotonic()
    refused(doc(head))
    assert time.monotonic() - started < 1


def test_frontmatter_oversize_is_refused():
    pad = "#" * (MAX_FRONTMATTER_BYTES)
    refused(doc(f"name: a\ndescription: d\n{pad}\n"))
    # The closing fence may end exactly at the bound.
    head = "name: a\ndescription: d\n"
    fill = MAX_FRONTMATTER_BYTES - len(f"---\n{head}---\n".encode()) - 1
    assert parse_frontmatter(doc(head + "#" * fill + "\n")).name == "a"


@pytest.mark.parametrize(
    "raw",
    [
        b"- a\n- b\n",
        b"---\n- name\n---\n",
        b"---\n42\n---\n",
        b"---\n---\n",
        b"---\n1: a\nname: a\ndescription: d\n---\n",
    ],
)
def test_frontmatter_not_mapping_is_refused(raw):
    refused(raw)


@pytest.mark.parametrize(
    "head",
    [
        "name: a\ndescription: d\nmetadata:\n  inner:\n    deep: 1\n",
        "name: a\ndescription: d\nlist: [1, 2]\n",
        "name: a\ndescription: d\nother:\n  k: [1]\n",
        "name: [a]\ndescription: d\n",
    ],
)
def test_frontmatter_nested_values_are_refused(head):
    refused(doc(head))


@pytest.mark.parametrize(
    "raw",
    [
        b"\xef\xbb\xbf---\nname: a\ndescription: d\n---\n",  # BOM
        b"---\nname: a\ndescription: d\n---\nbody\x00",  # NUL
        b"name: a\ndescription: d\n",  # no fence
        b"---\r\nname: a\r\ndescription: d\r\n---\r\n",  # CRLF fence
        b"---\nname: a\ndescription: d\n",  # never closed
        b"---\nname: a\ndescription: \xff\n---\n",  # not UTF-8
        b"---\nname: a\n---\n",  # no description
        b"---\ndescription: d\n---\n",  # no name
        b"---\nname: a\ndescription: '   '\n---\n",  # empty description
        b"---\nname: a\ndescription: d\nlicense: 3\n---\n",  # license not a string
        b"---\nname: a\ndescription: d\nmetadata: x\n---\n",  # metadata not a mapping
        b"---\nname: 7\ndescription: d\n---\n",  # name not a string
    ],
)
def test_frontmatter_grammar_faults(raw):
    refused(raw)


def test_description_is_bounded_in_bytes():
    assert parse_frontmatter(doc(f"name: a\ndescription: {'ă' * 512}\n"))
    refused(doc(f"name: a\ndescription: {'ă' * 513}\n"))


def test_name_is_returned_as_written_for_the_directory_check():
    # The library compares it with the directory name (name_mismatch), not the parser.
    assert parse_frontmatter(doc("name: Other_Name\ndescription: d\n")).name == (
        "Other_Name"
    )


def test_non_bytes_are_refused():
    refused("---\nname: a\ndescription: d\n---\n")
