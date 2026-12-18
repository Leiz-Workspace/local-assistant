"""ADR-223 DL-1: scripts/fetch_model.py with a fake hub client and fake files (no network)."""

import copy
import hashlib
import json
import logging
import types
from pathlib import Path

import pytest

from scripts import fetch_model
from scripts.fetch_model import (
    FLOOR_BYTES,
    MANIFEST_DIR,
    Refused,
    allowlist,
    cache_environment,
    fetch,
    load_item,
    main,
    parse_manifest,
    verify,
)

REPO = "example-org/example-model"
SHA = "0123456789abcdef0123456789abcdef01234567"
FILES = {
    "config.json": b'{"a": 1}',
    "model.safetensors": b"\x00" * 4096,
    "tokenizer/vocab.json": b'{"x": 0}',
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def manifest(**overrides):
    """A valid manifest of the fake repository with every file pinned."""
    data = dict(
        schema=1,
        name="example-model",
        download_id="D1",
        subsystem="rag",
        repository=REPO,
        revision=SHA,
        revision_note=None,
        license="apache-2.0",
        gated=False,
        include=["config.json", "model.safetensors", "tokenizer/*"],
        target="candidates/rag/example-model",
        expected_bytes=sum(len(v) for v in FILES.values()),
        convert_once=False,
        convert_once_files=[],
        files=[
            dict(file=name, bytes=len(data), sha256=digest(data))
            for name, data in sorted(FILES.items())
        ],
    )
    data.update(overrides)
    return data


def unpinned(**overrides):
    data = manifest(revision=SHA[:12], revision_note="short sha", expected_bytes=None)
    data["files"] = []
    data.update(overrides)
    return data


class FakeApi:
    """HfApi double: one repository at SHA with LFS sha256 for the large file."""

    def __init__(self, files=None, sha=SHA, lfs=None, extra=()):
        self.files = dict(FILES if files is None else files)
        self.sha = sha
        self.lfs = dict(lfs or {})
        self.extra = list(extra)
        self.calls = []

    def model_info(self, repo_id, revision=None, files_metadata=False):
        self.calls.append((repo_id, revision, files_metadata))
        siblings = []
        for name, data in sorted(self.files.items()):
            lfs = None
            if name.endswith(".safetensors"):
                lfs = {"sha256": self.lfs.get(name, digest(data)), "size": len(data)}
            siblings.append(
                types.SimpleNamespace(rfilename=name, size=len(data), lfs=lfs)
            )
        for name, size in self.extra:
            siblings.append(types.SimpleNamespace(rfilename=name, size=size, lfs=None))
        return types.SimpleNamespace(
            sha=self.sha, siblings=siblings, card_data={"license": "apache-2.0"}
        )


class FakeDownload:
    """hf_hub_download double writing the fake bytes (optionally corrupted) into local_dir."""

    def __init__(self, files=None, fail_on=None, corrupt=None):
        self.files = dict(FILES if files is None else files)
        self.fail_on, self.corrupt = fail_on, corrupt
        self.calls = []

    def __call__(self, repo_id, filename, revision, local_dir):
        self.calls.append((repo_id, filename, revision))
        if filename == self.fail_on:
            raise ConnectionError("network down with https://example.invalid?token=x")
        path = Path(local_dir) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        data = self.files[filename]
        if filename == self.corrupt:
            data = data[:-1] + b"\x01"
        path.write_bytes(data)
        (Path(local_dir) / ".cache" / "huggingface").mkdir(parents=True, exist_ok=True)
        return str(path)


def plenty(path):
    return types.SimpleNamespace(free=10**15)


@pytest.fixture
def root(tmp_path):
    models = tmp_path / "models"
    (models / ".dl-cache" / "hub").mkdir(parents=True)
    (models / ".dl-cache" / "xet").mkdir()
    return models


def item_of(data=None):
    return parse_manifest(data or manifest(), "example-model")


def test_every_shipped_manifest_is_valid_and_matches_its_file_name():
    names = allowlist()
    assert len(names) == 10
    targets = set()
    for name in names:
        item = load_item(name)
        assert item.target == f"candidates/{item.subsystem}/{name}"
        targets.add(item.target)
        if item.pinned:
            assert (
                item.pins
                and sum(s for s, _ in item.pins.values()) == item.expected_bytes
            )
        else:
            assert not item.pins
        assert not any(fetch_model.is_pickle(p) for p in item.include)
    assert len(targets) == len(names)


def test_shipped_manifests_pin_full_revisions_where_a_download_exists():
    pinned = {name for name in allowlist() if load_item(name).pinned}
    assert pinned == {
        "bge-m3-onnx",
        "bge-reranker-v2-m3",
        "f2llm-v2-0.6b",
        "flux2-klein-4b",
        "gemma-4-12b-it-gguf",
        "harrier-oss-v1-0.6b",
        "ovisocr3",
        "ovisocr3-gguf",
        "qwen3-asr-1.7b",
        "qwen3.6-35b-a3b-gguf",
    }
    for name in pinned:
        raw = json.loads((MANIFEST_DIR / f"{name}.json").read_text())
        assert raw["revision_note"] is None and raw["files"]
        assert raw["expected_bytes"] == sum(pin["bytes"] for pin in raw["files"])
    for name in set(allowlist()) - pinned:
        raw = json.loads((MANIFEST_DIR / f"{name}.json").read_text())
        assert raw["revision_note"] and len(raw["revision"]) == 12


@pytest.mark.parametrize("name", ["not-listed", "../configs/models", "", "UPPER"])
def test_names_outside_the_allowlist_are_refused(name):
    with pytest.raises(Refused) as error:
        load_item(name)
    assert error.value.code == "not_allowlisted"


def test_the_allowlist_is_the_manifest_directory(tmp_path):
    (tmp_path / "example-model.json").write_text(json.dumps(manifest()))
    assert allowlist(tmp_path) == ["example-model"]
    assert load_item("example-model", tmp_path).repository == REPO
    (tmp_path / "other.json").write_text("{not json")
    with pytest.raises(Refused, match="manifest_invalid"):
        load_item("other", tmp_path)


@pytest.mark.parametrize(
    "overrides, code",
    [
        (dict(extra_key=1), "manifest_keys"),
        (dict(name="other"), "manifest_name"),
        (dict(subsystem="weights"), "manifest_subsystem"),
        (dict(download_id="X1"), "manifest_download_id"),
        (dict(repository="no-slash"), "manifest_repository"),
        (dict(repository="a/b/c"), "manifest_repository"),
        (dict(revision="main"), "manifest_revision"),
        (dict(revision_note="why"), "manifest_revision_note"),
        (dict(license=""), "manifest_license"),
        (dict(gated="no"), "manifest_flags"),
        (dict(include=[]), "manifest_include"),
        (dict(include=["../x"]), "manifest_include"),
        (dict(include=["/etc/passwd"]), "manifest_include"),
        (dict(target="candidates/rag/../../x"), "manifest_target"),
        (dict(target="candidates/ocr/example-model"), "manifest_target"),
        (dict(expected_bytes=5), "manifest_expected_bytes"),
        (dict(expected_bytes=0), "manifest_expected_bytes"),
        (dict(convert_once_files=["a.pt"]), "manifest_convert_once"),
    ],
)
def test_malformed_manifests_are_refused(overrides, code):
    with pytest.raises(Refused) as error:
        item_of(manifest(**overrides))
    assert error.value.code == code


def test_a_short_revision_needs_a_note_and_cannot_carry_pins():
    item = item_of(unpinned())
    assert not item.pinned
    with pytest.raises(Refused, match="manifest_revision_note"):
        item_of(unpinned(revision_note=None))
    pins = manifest()["files"]
    with pytest.raises(Refused, match="manifest_"):
        item_of(unpinned(files=pins, expected_bytes=manifest()["expected_bytes"]))


@pytest.mark.parametrize(
    "pattern", ["pytorch_model.bin", "x.pt", "x.PTH", "a.pkl", "b.pickle", "c.ckpt"]
)
def test_pickle_patterns_are_refused_in_the_manifest(pattern):
    data = unpinned(include=["config.json", pattern])
    with pytest.raises(Refused) as error:
        item_of(data)
    assert error.value.code == "pickle_refused"


def test_a_wildcard_that_selects_a_pickle_file_is_refused(root):
    item = item_of(
        unpinned(include=["config.json", "model.safetensors", "tokenizer/*"])
    )
    api = FakeApi(extra=[("tokenizer/sparse_linear.pt", 3500)])
    with pytest.raises(Refused) as error:
        fetch(
            item,
            root,
            api=api,
            download=FakeDownload(),
            allow_short=True,
            disk_usage=plenty,
        )
    assert error.value.code == "pickle_refused"
    assert not (root / item.target).exists()


def test_convert_once_allows_only_the_named_pickle_file(root):
    files = {**FILES, "sparse_linear.pt": b"pickle-bytes"}
    data = unpinned(
        include=[*manifest()["include"], "sparse_linear.pt"],
        convert_once=True,
        convert_once_files=["sparse_linear.pt"],
    )
    item = item_of(data)
    result = fetch(
        item,
        root,
        api=FakeApi(files=files),
        download=FakeDownload(files=files),
        allow_short=True,
        disk_usage=plenty,
    )
    assert result["status"] == "fetched"
    with pytest.raises(Refused, match="manifest_convert_once"):
        item_of(
            unpinned(
                include=["config.json", "a.pt"],
                convert_once=True,
                convert_once_files=["b.pt"],
            )
        )


def test_round_trip_writes_a_verified_manifest_and_purges_the_cache(root):
    item = item_of()
    api, download = FakeApi(), FakeDownload()
    result = fetch(item, root, api=api, download=download, disk_usage=plenty)
    assert result == dict(
        status="fetched",
        item="example-model",
        revision=SHA,
        total_bytes=item.expected_bytes,
    )
    assert api.calls == [(REPO, SHA, True)]
    assert {call[2] for call in download.calls} == {SHA}
    target = root / item.target
    record = json.loads((target / "MANIFEST.json").read_text())
    assert record["repository"] == REPO and record["revision"] == SHA
    assert record["license"] == "apache-2.0"
    assert record["files"] == manifest()["files"]
    assert record["total_bytes"] == item.expected_bytes
    assert record["manifest"] == "configs/candidates/example-model.json"
    assert not (target / ".cache").exists()
    assert not (root / "candidates/rag/example-model.partial").exists()
    assert (
        not (root / ".dl-cache/hub").exists() and not (root / ".dl-cache/xet").exists()
    )
    assert (root / ".dl-cache/tmp").is_dir() and not any(
        (root / ".dl-cache/tmp").iterdir()
    )
    assert verify(item, root) == 3
    again = fetch(item, root, api=api, download=download, disk_usage=plenty)
    assert again["status"] == "present" and len(api.calls) == 1


def test_verify_detects_a_changed_file(root):
    item = item_of()
    fetch(item, root, api=FakeApi(), download=FakeDownload(), disk_usage=plenty)
    path = root / item.target / "model.safetensors"
    path.write_bytes(b"\x00" * 4095 + b"\x01")
    with pytest.raises(Refused, match="sha256_mismatch"):
        verify(item, root)
    path.write_bytes(b"\x00")
    with pytest.raises(Refused, match="size_mismatch"):
        verify(item, root)
    path.unlink()
    with pytest.raises(Refused, match="verify_missing_file"):
        verify(item, root)


def test_disk_floor_needs_40_gb_plus_twice_the_size(root):
    item = item_of()
    size = item.expected_bytes
    short = lambda path: types.SimpleNamespace(free=FLOOR_BYTES + 2 * size - 1)  # noqa: E731
    exact = lambda path: types.SimpleNamespace(free=FLOOR_BYTES + 2 * size)  # noqa: E731
    download = FakeDownload()
    with pytest.raises(Refused) as error:
        fetch(item, root, api=FakeApi(), download=download, disk_usage=short)
    assert error.value.code == "disk_floor" and download.calls == []
    assert not (root / "candidates").exists()
    assert (
        fetch(item, root, api=FakeApi(), download=download, disk_usage=exact)["status"]
        == "fetched"
    )


def test_a_pinned_revision_must_match_the_hub(root):
    with pytest.raises(Refused, match="revision_mismatch"):
        fetch(
            item_of(),
            root,
            api=FakeApi(sha="f" * 40),
            download=FakeDownload(),
            disk_usage=plenty,
        )


def test_a_short_revision_is_refused_unless_allowed_then_must_prefix_the_head(root):
    item = item_of(unpinned())
    with pytest.raises(Refused, match="revision_not_pinned"):
        fetch(item, root, api=FakeApi(), download=FakeDownload(), disk_usage=plenty)
    with pytest.raises(Refused, match="revision_moved"):
        fetch(
            item,
            root,
            api=FakeApi(sha="e" * 40),
            download=FakeDownload(),
            allow_short=True,
            disk_usage=plenty,
        )
    api = FakeApi()
    result = fetch(
        item,
        root,
        api=api,
        download=FakeDownload(),
        allow_short=True,
        disk_usage=plenty,
    )
    assert result["revision"] == SHA and api.calls[-1] == (REPO, None, True)


def test_an_include_pattern_that_matches_nothing_is_refused(root):
    item = item_of(unpinned(include=["config.json", "missing.safetensors"]))
    with pytest.raises(Refused) as error:
        fetch(
            item,
            root,
            api=FakeApi(),
            download=FakeDownload(),
            allow_short=True,
            disk_usage=plenty,
        )
    assert error.value.code == "include_missing"
    assert error.value.details["pattern"] == "missing.safetensors"


def test_hub_metadata_that_differs_from_the_pins_is_refused(root):
    files = {**FILES, "model.safetensors": b"\x00" * 4097}
    with pytest.raises(Refused, match="pin_mismatch"):
        fetch(
            item_of(),
            root,
            api=FakeApi(files=files),
            download=FakeDownload(files=files),
            disk_usage=plenty,
        )
    extra = {**FILES, "tokenizer/new.json": b"{}"}
    with pytest.raises(Refused, match="pin_mismatch"):
        fetch(
            item_of(),
            root,
            api=FakeApi(files=extra),
            download=FakeDownload(files=extra),
            disk_usage=plenty,
        )


def test_a_corrupted_download_fails_the_sha256_check_and_leaves_no_manifest(root):
    item = item_of(unpinned())
    with pytest.raises(Refused) as error:
        fetch(
            item,
            root,
            api=FakeApi(),
            download=FakeDownload(corrupt="model.safetensors"),
            allow_short=True,
            disk_usage=plenty,
        )
    assert error.value.code == "sha256_mismatch"
    staging = root / "candidates/rag/example-model.partial"
    assert not (staging / "model.safetensors").exists()
    assert not (staging / "MANIFEST.json").exists()
    assert not (root / item.target).exists()


def test_a_pinned_small_file_with_other_bytes_fails_the_sha256_check(root):
    files = {**FILES, "config.json": b'{"a": 2}'}
    with pytest.raises(Refused, match="sha256_mismatch"):
        fetch(
            item_of(),
            root,
            api=FakeApi(),
            download=FakeDownload(files=files),
            disk_usage=plenty,
        )


def test_a_short_download_fails_the_size_check(root):
    files = {**FILES, "config.json": b"{}"}
    with pytest.raises(Refused, match="size_mismatch"):
        fetch(
            item_of(),
            root,
            api=FakeApi(),
            download=FakeDownload(files=files),
            disk_usage=plenty,
        )


@pytest.mark.parametrize(
    "extra, code",
    [
        ("pytorch_model.bin", "pickle_refused"),
        ("sub/weights.PT", "pickle_refused"),
        ("notes.txt", "unexpected_file"),
        (".cache/huggingface/download/x.metadata", "unexpected_file"),
    ],
)
def test_verify_refuses_an_extra_file_in_the_target(root, extra, code):
    item = item_of()
    fetch(item, root, api=FakeApi(), download=FakeDownload(), disk_usage=plenty)
    path = root / item.target / extra
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"left over")
    with pytest.raises(Refused, match=code):
        verify(item, root)
    path.unlink()
    assert verify(item, root) == 3


def test_verify_refuses_an_extra_symlink_and_does_not_follow_it(root, tmp_path):
    item = item_of()
    fetch(item, root, api=FakeApi(), download=FakeDownload(), disk_usage=plenty)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "model.bin").write_bytes(b"pickle")
    link = root / item.target / "linked"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(Refused, match="unexpected_file") as error:
        verify(item, root)
    assert error.value.details["file"] == "linked"
    link.unlink()
    assert verify(item, root) == 3


def test_verify_refuses_a_listed_pickle_in_an_unpinned_target(root):
    item = item_of(unpinned())
    fetch(
        item,
        root,
        api=FakeApi(),
        download=FakeDownload(),
        disk_usage=plenty,
        allow_short=True,
    )
    target = root / item.target
    record = json.loads((target / "MANIFEST.json").read_text())
    (target / "model.bin").write_bytes(b"x")
    record["files"].append(dict(file="model.bin", bytes=1, sha256=digest(b"x")))
    (target / "MANIFEST.json").write_text(json.dumps(record))
    with pytest.raises(Refused, match="pickle_refused"):
        verify(item, root)


def test_verify_refuses_a_manifest_whose_files_are_not_objects(root):
    item = item_of()
    fetch(item, root, api=FakeApi(), download=FakeDownload(), disk_usage=plenty)
    path = root / item.target / "MANIFEST.json"
    record = json.loads(path.read_text())
    record["files"].append("config.json")
    path.write_text(json.dumps(record))
    with pytest.raises(Refused, match="verify_manifest_missing"):
        verify(item, root)


@pytest.mark.parametrize(
    "extra, code",
    [
        ("pytorch_model.bin", "pickle_refused"),
        ("old-revision/model.safetensors", "staging_unexpected_file"),
    ],
)
def test_a_leftover_in_a_reused_partial_dir_is_refused_and_kept(root, extra, code):
    item = item_of()
    staging = root / "candidates/rag/example-model.partial"
    (staging / extra).parent.mkdir(parents=True, exist_ok=True)
    (staging / extra).write_bytes(b"left over")
    with pytest.raises(Refused, match=code):
        fetch(item, root, api=FakeApi(), download=FakeDownload(), disk_usage=plenty)
    assert not (root / item.target).exists()
    assert not (staging / "MANIFEST.json").exists()
    assert (staging / extra).read_bytes() == b"left over"
    assert not (root / ".dl-cache/hub").exists()
    (staging / extra).unlink()
    result = fetch(
        item, root, api=FakeApi(), download=FakeDownload(), disk_usage=plenty
    )
    assert result["status"] == "fetched" and verify(item, root) == 3


def test_an_interrupted_download_keeps_the_partial_dir_and_resumes(root):
    item = item_of()
    with pytest.raises(KeyboardInterrupt):

        def interrupt(repo_id, filename, revision, local_dir):
            if filename == "model.safetensors":
                raise KeyboardInterrupt
            return FakeDownload()(repo_id, filename, revision, local_dir)

        fetch(item, root, api=FakeApi(), download=interrupt, disk_usage=plenty)
    staging = root / "candidates/rag/example-model.partial"
    assert (staging / "config.json").exists()
    assert not (root / item.target).exists()
    assert not (root / ".dl-cache/hub").exists()
    result = fetch(
        item, root, api=FakeApi(), download=FakeDownload(), disk_usage=plenty
    )
    assert result["status"] == "fetched" and verify(item, root) == 3


def test_a_target_without_manifest_is_never_overwritten(root):
    item = item_of()
    (root / item.target).mkdir(parents=True)
    (root / item.target / "model.safetensors").write_bytes(b"orchestrator")
    download = FakeDownload()
    with pytest.raises(Refused, match="target_exists_incomplete"):
        fetch(item, root, api=FakeApi(), download=download, disk_usage=plenty)
    assert download.calls == []
    assert (root / item.target / "model.safetensors").read_bytes() == b"orchestrator"


@pytest.mark.parametrize(
    "change, code",
    [
        (dict(revision="f" * 40), "target_revision_mismatch"),
        (dict(revision=SHA[:12]), "target_revision_mismatch"),
        (dict(revision=None), "target_revision_mismatch"),
        (dict(repository="other-org/example-model"), "target_revision_mismatch"),
        (None, "target_manifest_invalid"),
    ],
)
def test_a_present_target_at_another_revision_is_refused_and_kept(root, change, code):
    item = item_of()
    fetch(item, root, api=FakeApi(), download=FakeDownload(), disk_usage=plenty)
    path = root / item.target / "MANIFEST.json"
    record = json.loads(path.read_text())
    if change is None:
        path.write_text("[1, 2")
    else:
        record.update(change)
        path.write_text(json.dumps(record))
    before = path.read_bytes()
    api, download = FakeApi(), FakeDownload()
    with pytest.raises(Refused) as error:
        fetch(item, root, api=api, download=download, disk_usage=plenty)
    assert error.value.code == code
    assert api.calls == [] and download.calls == []
    assert path.read_bytes() == before
    assert (root / item.target / "model.safetensors").read_bytes() == FILES[
        "model.safetensors"
    ]


def test_a_present_target_matches_a_short_revision_by_prefix(root):
    fetch(item_of(), root, api=FakeApi(), download=FakeDownload(), disk_usage=plenty)
    api = FakeApi()
    result = fetch(
        item_of(unpinned()), root, api=api, download=FakeDownload(), disk_usage=plenty
    )
    assert result["status"] == "present" and api.calls == []


def fetch_args(root, manifests, *names):
    return ["--models-root", str(root), "--manifests", str(manifests), "fetch", *names]


@pytest.fixture
def manifests(tmp_path):
    directory = tmp_path / "manifests"
    directory.mkdir()
    (directory / "example-model.json").write_text(json.dumps(manifest()))
    return directory


def test_a_second_fetch_run_is_refused_while_one_holds_the_lock(
    root, manifests, caplog
):
    (root / ".dl-cache" / "xet" / "chunk").write_bytes(b"in use")
    opened = []
    caplog.set_level(logging.INFO, logger="fetch_model")
    with fetch_model.fetch_lock(root):
        code = main(
            fetch_args(root, manifests, "example-model"),
            environ={},
            clients=lambda: opened.append(1) or (FakeApi(), FakeDownload()),
        )
    assert code == 2 and opened == []
    assert "code=fetch_busy" in caplog.text
    assert (root / ".dl-cache" / "xet" / "chunk").read_bytes() == b"in use"
    assert not (root / "candidates/rag/example-model").exists()


def test_the_fetch_lock_is_released_after_a_run_and_after_a_failure(root, manifests):
    failing = FakeDownload(fail_on="model.safetensors")
    assert (
        main(
            fetch_args(root, manifests, "example-model"),
            environ={},
            clients=lambda: (FakeApi(), failing),
        )
        == 2
    )
    for _ in range(2):
        assert (
            main(
                fetch_args(root, manifests, "example-model"),
                environ={},
                clients=lambda: (FakeApi(), FakeDownload()),
            )
            == 0
        )
    verify_args = ["--models-root", str(root), "--manifests", str(manifests)]
    with fetch_model.fetch_lock(root):
        # verify and check never take the lock, so they run beside a fetch.
        assert main([*verify_args, "verify", "example-model"], environ={}) == 0


def test_a_symlinked_fetch_lock_is_refused(root, manifests, tmp_path, caplog):
    elsewhere = tmp_path / "elsewhere.lock"
    elsewhere.write_text("")
    (root / ".dl-cache" / "fetch.lock").symlink_to(elsewhere)
    caplog.set_level(logging.INFO, logger="fetch_model")
    code = main(
        fetch_args(root, manifests, "example-model"),
        environ={},
        clients=lambda: (FakeApi(), FakeDownload()),
    )
    assert code == 2 and "code=fetch_lock_unavailable" in caplog.text


def test_a_missing_models_root_is_refused(tmp_path):
    with pytest.raises(Refused, match="models_root_missing"):
        fetch(
            item_of(),
            tmp_path / "absent",
            api=FakeApi(),
            download=FakeDownload(),
            disk_usage=plenty,
        )


def test_cache_environment_stays_on_the_models_disk_and_keeps_the_token_path(tmp_path):
    environ = {"HF_TOKEN": "hf_owner_secret", "HOME": str(tmp_path)}
    updates = cache_environment(tmp_path / "models", environ)
    cache = tmp_path / "models" / ".dl-cache"
    assert updates["HF_HOME"] == str(cache)
    assert updates["HF_HUB_CACHE"] == str(cache / "hub")
    assert updates["HF_XET_CACHE"] == str(cache / "xet")
    assert updates["TMPDIR"] == str(cache / "tmp")
    assert "HF_TOKEN" not in updates
    assert "hf_owner_secret" not in json.dumps(updates)
    assert updates["HF_TOKEN_PATH"].endswith("huggingface/token")
    kept = cache_environment(
        tmp_path / "models", {"HF_TOKEN_PATH": "/owner/token", "HF_HOME": "/h"}
    )
    assert kept["HF_TOKEN_PATH"] == "/owner/token"
    assert (
        cache_environment(tmp_path / "models", {"HF_HOME": "/h"})["HF_TOKEN_PATH"]
        == "/h/token"
    )


@pytest.mark.parametrize("base", ["/tmp", "/dev/shm"])
def test_a_cache_on_tmpfs_is_refused(base):
    with pytest.raises(Refused, match="cache_on_tmpfs"):
        cache_environment(Path(base) / "models", {})


def test_main_fetches_with_injected_clients_and_logs_no_secret(
    tmp_path, root, monkeypatch, caplog
):
    manifests = tmp_path / "manifests"
    manifests.mkdir()
    (manifests / "example-model.json").write_text(json.dumps(manifest()))
    environ = {"HF_TOKEN": "hf_owner_secret"}
    caplog.set_level(logging.INFO, logger="fetch_model")
    code = main(
        [
            "--models-root",
            str(root),
            "--manifests",
            str(manifests),
            "fetch",
            "example-model",
        ],
        environ=environ,
        clients=lambda: (FakeApi(), FakeDownload()),
    )
    assert code == 0
    assert environ["TMPDIR"] == str(root / ".dl-cache" / "tmp")
    assert environ["HF_TOKEN"] == "hf_owner_secret"
    assert "hf_owner_secret" not in caplog.text
    assert "fetch_model_done item=example-model" in caplog.text
    assert (
        main(
            [
                "--models-root",
                str(root),
                "--manifests",
                str(manifests),
                "verify",
                "example-model",
            ],
            environ={},
        )
        == 0
    )


def test_main_reports_refusals_and_failures_with_codes_only(tmp_path, root, caplog):
    manifests = tmp_path / "manifests"
    manifests.mkdir()
    (manifests / "example-model.json").write_text(json.dumps(manifest()))
    caplog.set_level(logging.INFO, logger="fetch_model")
    code = main(
        [
            "--models-root",
            str(root),
            "--manifests",
            str(manifests),
            "fetch",
            "example-model",
            "not-listed",
        ],
        environ={},
        clients=lambda: (FakeApi(), FakeDownload(fail_on="config.json")),
    )
    assert code == 2
    assert "fetch_model_failed item=example-model error=ConnectionError" in caplog.text
    assert "code=not_allowlisted item=not-listed" in caplog.text
    assert "token=x" not in caplog.text and "example.invalid" not in caplog.text


def test_main_check_validates_every_shipped_manifest_offline(caplog):
    caplog.set_level(logging.INFO, logger="fetch_model")

    def no_network():
        raise AssertionError("check must not build hub clients")

    assert main(["check"], environ={}, clients=no_network) == 0
    assert caplog.text.count("fetch_model_checked") == 10


def test_main_fetch_refuses_a_models_root_on_tmpfs(caplog):
    caplog.set_level(logging.INFO, logger="fetch_model")
    environ = {}
    assert (
        main(
            ["--models-root", "/dev/shm/models", "fetch", "bge-reranker-v2-m3"],
            environ=environ,
            clients=lambda: (_ for _ in ()).throw(AssertionError("no clients")),
        )
        == 2
    )
    assert "code=cache_on_tmpfs" in caplog.text and environ == {}


def test_manifest_round_trip_through_json_is_stable():
    data = manifest()
    item = item_of(copy.deepcopy(data))
    again = item_of(json.loads(json.dumps(data)))
    assert item == again
