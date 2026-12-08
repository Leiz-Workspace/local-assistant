"""Validate Tesseract language detection, fallback, override allowlist and worker propagation."""

import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import ocr_languages, ocr_worker
from src.infrastructure import page_ocr as module

ROOT = Path(__file__).parent / "fixtures/ocr"
HEADER = b'List of available languages in "/usr/share/tesseract-ocr/5/tessdata/" (3):\n'
INJECTIONS = [
    "",
    " eng",
    "eng ",
    "eng\n",
    "eng\nvie",
    "eng;id",
    "eng && id",
    "$(id)",
    "`id`",
    "eng|vie",
    "eng --tessdata-dir /tmp",
    "-l",
    "--list-langs",
    "../eng",
    "/usr/share/eng",
    "eng+",
    "+eng",
    "eng++vie",
    "eng\x00vie",
    "việt",
    "ｅng",
    "eng,vie",
    "a" * 65,
]


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch):
    """Reset per-process detection caches so each test controls the subprocess result."""
    monkeypatch.delenv(ocr_languages.ENV_NAME, raising=False)
    ocr_languages.installed_languages.cache_clear()
    ocr_languages.default_languages.cache_clear()
    ocr_languages._warned_missing.clear()
    yield
    ocr_languages.installed_languages.cache_clear()
    ocr_languages.default_languages.cache_clear()
    ocr_languages._warned_missing.clear()


def fake_tesseract(monkeypatch, stdout=b"", stderr=b"", returncode=0, error=None):
    """Replace the detection subprocess and count how often it runs."""
    calls = []

    def run(command, **kwargs):
        """Return the scripted --list-langs result without starting a process."""
        calls.append(command)
        assert command == ["/usr/bin/tesseract", "--list-langs"]
        assert kwargs["timeout"] and kwargs["check"] is False
        assert set(kwargs["env"]) == {"PATH", "LANG"}
        if error is not None:
            raise error
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(ocr_languages.subprocess, "run", run)
    return calls


def test_detects_vietnamese_and_prefers_vie_eng(monkeypatch, caplog):
    """Installed vie traineddata selects vie+eng, detected only once per process."""
    calls = fake_tesseract(monkeypatch, stdout=HEADER + b"eng\nosd\nvie\n")
    with caplog.at_level(logging.INFO):
        assert ocr_languages.resolve_languages({}) == "vie+eng"
        assert ocr_languages.resolve_languages({}) == "vie+eng"
    assert len(calls) == 1
    assert "ocr_languages_fallback" not in caplog.text


def test_missing_vietnamese_falls_back_to_eng_with_one_warning(monkeypatch, caplog):
    """Without vie the default is eng and the structured warning is logged once."""
    calls = fake_tesseract(monkeypatch, stdout=HEADER + b"eng\nosd\n")
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            assert ocr_languages.resolve_languages({}) == "eng"
    assert len(calls) == 1
    warnings = [r for r in caplog.records if "ocr_languages_fallback" in r.message]
    assert len(warnings) == 1
    assert "reason=vie_traineddata_missing" in warnings[0].getMessage()


def test_older_tesseract_listing_on_stderr_is_read(monkeypatch):
    """Tesseract 3 prints the language list to stderr."""
    fake_tesseract(monkeypatch, stderr=HEADER + b"eng\nvie\n")
    assert ocr_languages.installed_languages() == {"eng", "vie"}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"error": OSError("missing")},
        {"error": subprocess.TimeoutExpired(["tesseract"], 5)},
        {"returncode": 1, "stdout": HEADER + b"vie\n"},
    ],
)
def test_detection_failure_falls_back_to_eng(monkeypatch, kwargs):
    """An absent, hung or failing tesseract never selects an unverified language."""
    fake_tesseract(monkeypatch, **kwargs)
    assert ocr_languages.installed_languages() == frozenset()
    assert ocr_languages.resolve_languages({}) == "eng"


def test_detection_ignores_malformed_listing_lines(monkeypatch):
    """Only allowlisted names from the listing are trusted."""
    fake_tesseract(monkeypatch, stdout=HEADER + b"eng\nvie;id\n\xff\xfe\n../x\n")
    assert ocr_languages.installed_languages() == {"eng"}


@pytest.mark.parametrize("value", ["eng", "vie", "vie+eng", "chi_sim+eng", "a" * 64])
def test_valid_override_is_used(monkeypatch, value):
    """A well-formed override wins over detection."""
    fake_tesseract(monkeypatch, stdout=HEADER + b"eng\nvie\nchi_sim\n" + b"a" * 64)
    assert ocr_languages.resolve_languages({"ASSISTANT_OCR_LANGS": value}) == value


def test_empty_override_uses_detected_default(monkeypatch):
    """An empty variable behaves like an unset one."""
    fake_tesseract(monkeypatch, stdout=HEADER + b"eng\nvie\n")
    assert ocr_languages.resolve_languages({"ASSISTANT_OCR_LANGS": ""}) == "vie+eng"


def test_override_read_from_process_environment(monkeypatch):
    """resolve_languages reads os.environ when no mapping is given."""
    fake_tesseract(monkeypatch, stdout=HEADER + b"eng\n")
    monkeypatch.setenv("ASSISTANT_OCR_LANGS", "eng")
    assert ocr_languages.resolve_languages() == "eng"


@pytest.mark.parametrize("value", [v for v in INJECTIONS if v])
def test_override_injection_is_rejected_without_echo(monkeypatch, caplog, value):
    """Shell, option, path, unicode and separator tricks are refused with a clear error."""
    calls = fake_tesseract(monkeypatch, stdout=HEADER + b"eng\nvie\n")
    with caplog.at_level(logging.WARNING):
        with pytest.raises(ocr_languages.OcrLanguageError) as error:
            ocr_languages.resolve_languages({"ASSISTANT_OCR_LANGS": value})
    assert error.value.code == "ocr_languages_invalid"
    assert isinstance(error.value, StoragePolicyError)
    assert "ASSISTANT_OCR_LANGS" in error.value.detail
    # Short values such as "+eng" legitimately occur in the fixed example text.
    if len(value) > 5:
        assert value not in error.value.detail and value not in caplog.text
    assert "ocr_languages_rejected" in caplog.text
    assert calls == []


@pytest.mark.parametrize("value", INJECTIONS + [None, 3, b"eng"])
def test_is_valid_refuses_everything_outside_the_allowlist(value):
    """The shared predicate the worker reuses rejects all malformed values."""
    assert not ocr_languages.is_valid(value)


def test_uninstalled_override_warns_once(monkeypatch, caplog):
    """An override naming absent traineddata is kept but reported once."""
    fake_tesseract(monkeypatch, stdout=HEADER + b"eng\n")
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            assert (
                ocr_languages.resolve_languages({"ASSISTANT_OCR_LANGS": "vie+eng"})
                == "vie+eng"
            )
    warnings = [r for r in caplog.records if "override_not_installed" in r.message]
    assert len(warnings) == 1 and "missing=vie" in warnings[0].getMessage()


def capture_sandbox(monkeypatch):
    """Record the worker argv instead of starting a namespace."""
    seen = []

    def run(command, **kwargs):
        """Return a worker error so prepare_page stops after argv capture."""
        seen.append(command)
        kwargs["stdout"].write(b'{"error":"ocr_page_not_found"}')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module, "run_sandbox", run)
    monkeypatch.setattr(module, "sandbox_command", lambda arguments: arguments)
    return seen


def test_prepare_page_passes_resolved_languages_to_worker(monkeypatch):
    """The resolved set is a single trusted argv element after the mode."""
    fake_tesseract(monkeypatch, stdout=HEADER + b"eng\nvie\n")
    seen = capture_sandbox(monkeypatch)
    with (ROOT / "clean.png").open("rb") as source:
        with pytest.raises(StoragePolicyError, match="ocr_page_not_found"):
            module.prepare_page(source, "png", 1, "ocr", 64 * 1024)
    assert seen[0][-3:] == ["ocr", "vie+eng", str(64 * 1024)]


def test_prepare_page_rejects_bad_override_before_sandbox(monkeypatch):
    """An invalid override never reaches the worker for tesseract modes."""
    fake_tesseract(monkeypatch, stdout=HEADER + b"eng\n")
    seen = capture_sandbox(monkeypatch)
    monkeypatch.setenv("ASSISTANT_OCR_LANGS", "eng --tessdata-dir /tmp")
    for mode in ("auto", "ocr"):
        with (ROOT / "clean.png").open("rb") as source:
            with pytest.raises(ocr_languages.OcrLanguageError):
                module.prepare_page(source, "png", 1, mode)
            assert source.tell() == 0
    assert seen == []


def test_vlm_mode_ignores_bad_override(monkeypatch):
    """The VLM path does not run tesseract, so a bad override cannot block it."""
    calls = fake_tesseract(monkeypatch, stdout=HEADER + b"eng\n")
    seen = capture_sandbox(monkeypatch)
    monkeypatch.setenv("ASSISTANT_OCR_LANGS", "$(id)")
    with (ROOT / "clean.png").open("rb") as source:
        with pytest.raises(StoragePolicyError, match="ocr_page_not_found"):
            module.prepare_page(source, "png", 1, "vlm")
    assert seen[0][-2:] == ["vlm", "eng"] and calls == []


TSV = (
    b"level\tblock_num\tpar_num\tline_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    b"5\t1\t1\t1\t0\t0\t1\t1\t90\txin\n"
)


def scripted_child(commands):
    """Return a child_output double that records tesseract argv."""

    def output(command, **kwargs):
        """Answer --version and TSV recognition calls."""
        commands.append(command)
        if "--version" in command:
            return b"tesseract synthetic\n"
        return TSV

    return output


@pytest.mark.parametrize(
    "languages,english_only", [("eng", True), ("vie+eng", False), ("vie", False)]
)
def test_worker_uses_languages_in_command_and_provenance(
    monkeypatch, languages, english_only
):
    """The worker forwards the set to -l, records it in engine and drops english_only."""
    commands = []
    monkeypatch.setattr(ocr_worker, "child_output", scripted_child(commands))
    page = ocr_worker.recognize(b"png", {}, languages)
    command = commands[-1]
    assert command[command.index("-l") + 1] == languages
    assert page["engine"] == "tesseract synthetic:" + languages
    assert ("english_only" in page["uncertainties"]) is english_only


@pytest.mark.parametrize("value", INJECTIONS)
def test_worker_recognize_rejects_injected_languages(monkeypatch, value):
    """The worker re-validates instead of trusting its argv."""
    commands = []
    monkeypatch.setattr(ocr_worker, "child_output", scripted_child(commands))
    with pytest.raises(StoragePolicyError, match="invalid_ocr_request"):
        ocr_worker.recognize(b"png", {}, value)
    assert commands == []


@pytest.mark.parametrize("value", ["eng;id", "--psm", "", "../eng"])
def test_real_worker_refuses_forged_language_argument(monkeypatch, value):
    """The sandboxed worker entrypoint answers invalid_ocr_request for a forged set."""
    sandbox = module.sandbox_command

    def command(arguments):
        """Keep production mounts but replace the language argument."""
        index = arguments.index("ocr") + 1
        return sandbox([*arguments[:index], value, *arguments[index + 1 :]])

    monkeypatch.setattr(module, "sandbox_command", command)
    with (ROOT / "clean.png").open("rb") as source:
        with pytest.raises(StoragePolicyError, match="invalid_ocr_request"):
            module.prepare_page(source, "png", 1, "ocr")
