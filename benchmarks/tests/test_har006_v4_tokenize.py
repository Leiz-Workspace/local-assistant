from benchmarks.context_har006_v4_tokenize import check_at, tokenizer_files


def test_tokenizer_files_missing(tmp_path):
    try:
        tokenizer_files(tmp_path)
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("missing tokenizer must fail closed")


def test_check_at_with_stub(tmp_path):
    binary = tmp_path / "tok"
    binary.write_text("#!/bin/sh\ncat >/dev/null\necho '1 2 3'\n")
    binary.chmod(0o755)
    assert check_at("hello", binary=binary, limit=3)
    assert not check_at("hello", binary=binary, limit=2)
