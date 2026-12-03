"""Verify private evaluation-only manifests, inventory integrity and worker exclusion without real artifacts."""

import hashlib
import json
import os

import pytest

from src.infrastructure.voice import manifest


def fixture_manifest(tmp_path):
    """Build a disposable non-neural artifact tree and strict private manifest for validation tests."""
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "neutral.txt").write_text("neutral non-neural test data")
    raw = (assets / "neutral.txt").read_bytes()
    value = dict(
        purpose="integration_evaluation",
        production_activation=False,
        pins=manifest.PINS,
        paths={name: str(assets) for name in manifest.PATHS},
        source_sha256={
            "src/infrastructure/voice/__init__.py": manifest.file_sha(
                manifest.PROJECT / "src/infrastructure/voice/__init__.py"
            )
        },
        inventory={
            str(assets): {
                "neutral.txt": {
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
            }
        },
        reading_binding={
            "speaker_sha256": "a" * 64,
            "reference_codes_sha256": "b" * 64,
        },
        core={"model_path": str(tmp_path / "fake-model")},
    )
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return path, value, assets


@pytest.mark.parametrize("mode", [0o644, 0o660, 0o777])
def test_manifest_rejects_nonprivate_permissions(tmp_path, mode):
    """Refuse manifests writable or readable by other identities before any native setup."""
    path, _, _ = fixture_manifest(tmp_path)
    path.chmod(mode)
    with pytest.raises(ValueError):
        manifest.VoiceManifest.load(path)


def test_manifest_single_worker_lock_and_production_scope_denial(tmp_path):
    """Refuse concurrent manifest reuse and unapproved activation or altered model revisions."""
    path, value, _ = fixture_manifest(tmp_path)
    held = manifest.VoiceManifest.load(path)
    with pytest.raises(BlockingIOError):
        manifest.VoiceManifest.load(path)
    held.close()
    held.close()
    for field, bad in [
        ("purpose", "production"),
        ("production_activation", True),
        ("pins", dict(manifest.PINS, ASR="other")),
    ]:
        path.write_text(json.dumps(dict(value, **{field: bad})))
        with pytest.raises(ValueError):
            manifest.VoiceManifest.load(path)


def test_manifest_inventory_and_original_sources_are_exact(tmp_path, monkeypatch):
    """Reject modified bytes, added files and altered capability metadata before neural imports."""
    path, value, assets = fixture_manifest(tmp_path)
    original = manifest.file_sha

    def fake_core_sha(candidate):
        """Avoid real weights while isolating the artifact-inventory checks under test."""
        return (
            manifest.PINS["CORE_GGUF"]
            if str(candidate) == value["core"]["model_path"]
            else original(candidate)
        )

    monkeypatch.setattr(manifest, "file_sha", fake_core_sha)
    settings = manifest.VoiceManifest.load(path)
    try:
        settings.verify()
        (assets / "extra.txt").write_text("unexpected")
        with pytest.raises(ValueError, match="inventory_set"):
            settings.verify()
        (assets / "extra.txt").unlink()
        (assets / "neutral.txt").write_text("changed")
        with pytest.raises(ValueError, match="artifact_changed"):
            settings.verify()
        path.write_text(path.read_text() + " ")
        with pytest.raises(ValueError, match="manifest_changed"):
            settings.verify()
    finally:
        settings.close()


def test_manifest_symlink_is_never_followed_as_authority(tmp_path):
    """Refuse a symbolic-link manifest even if its target contains otherwise admissible metadata."""
    path, _, _ = fixture_manifest(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(OSError):
        manifest.VoiceManifest.load(link)


def product_manifest(tmp_path, *, signatures=True, core=False):
    """Build a product-purpose manifest whose artifact rows carry writer stat signatures."""
    path, value, assets = fixture_manifest(tmp_path)
    value = dict(value, purpose=manifest.PRODUCT, production_activation=True)
    if not core:
        value.pop("core")
    if signatures:
        info = os.lstat(assets / "neutral.txt")
        row = value["inventory"][str(assets)]["neutral.txt"]
        row.update(manifest.stat_signature(info))
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return path, value, assets


@pytest.mark.parametrize(
    ("purpose", "activation", "purposes", "accepted"),
    [
        (manifest.EVALUATION, False, None, True),
        (manifest.EVALUATION, True, None, False),
        (manifest.PRODUCT, True, None, False),
        (manifest.PRODUCT, False, None, False),
        (manifest.PRODUCT, True, (manifest.PRODUCT,), True),
        (manifest.PRODUCT, False, (manifest.PRODUCT,), False),
        (manifest.PRODUCT, "true", (manifest.PRODUCT,), False),
        (manifest.PRODUCT, 1, (manifest.PRODUCT,), False),
        (manifest.EVALUATION, False, (manifest.PRODUCT,), False),
        (manifest.EVALUATION, False, (manifest.PRODUCT, manifest.EVALUATION), True),
        (manifest.PRODUCT, True, (manifest.PRODUCT, manifest.EVALUATION), True),
        ("production", True, (manifest.PRODUCT,), False),
        (["personal_local_product"], True, (manifest.PRODUCT,), False),
    ],
)
def test_manifest_purpose_and_activation_matrix(
    tmp_path, purpose, activation, purposes, accepted
):
    """Pair each purpose with exactly one activation value and admit only caller-listed purposes."""
    path, value, _ = fixture_manifest(tmp_path)
    path.write_text(
        json.dumps(dict(value, purpose=purpose, production_activation=activation))
    )
    kwargs = {} if purposes is None else {"purposes": purposes}
    if not accepted:
        with pytest.raises(ValueError, match="voice_manifest_scope"):
            manifest.VoiceManifest.load(path, **kwargs)
        return
    settings = manifest.VoiceManifest.load(path, **kwargs)
    assert settings.purpose == purpose
    settings.close()


@pytest.mark.parametrize("purposes", [(), ("production",), ("integration",)])
def test_manifest_rejects_unknown_caller_purposes_before_opening(tmp_path, purposes):
    """Refuse an empty or unknown caller purpose list before any file is opened."""
    with pytest.raises(ValueError, match="voice_manifest_caller_scope"):
        manifest.VoiceManifest.load(tmp_path / "missing.json", purposes=purposes)


def test_main_voice_entrypoint_still_rejects_product_purpose(tmp_path, monkeypatch):
    """Keep apps.api.voice evaluation-only for both the purpose variable and the manifest contents."""
    from apps.api import voice

    path, _, _ = product_manifest(tmp_path)
    monkeypatch.setenv("ASSISTANT_VOICE_ENABLED", "1")
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    monkeypatch.setenv("ASSISTANT_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setenv("ASSISTANT_VOICE_MANIFEST", str(path))
    monkeypatch.setenv("ASSISTANT_VOICE_PURPOSE", manifest.PRODUCT)
    with pytest.raises(RuntimeError, match="voice_evaluation_configuration_required"):
        voice.create_app()
    monkeypatch.setenv("ASSISTANT_VOICE_PURPOSE", manifest.EVALUATION)
    with pytest.raises(ValueError, match="voice_manifest_scope"):
        voice.create_app()


def test_core_block_is_optional_only_for_product(tmp_path, monkeypatch):
    """Load and verify a product manifest without CORE, never hashing a model, but require CORE for evaluation."""
    path, value, _ = product_manifest(tmp_path)
    original = manifest.file_sha

    def no_model(candidate):
        """Fail if verification tries to hash anything outside the fixture tree."""
        assert "fake-model" not in str(candidate)
        return original(candidate)

    monkeypatch.setattr(manifest, "file_sha", no_model)
    settings = manifest.VoiceManifest.load(path, purposes=(manifest.PRODUCT,))
    assert not settings.has_core
    settings.verify()
    settings.close()
    evaluation = dict(value, purpose=manifest.EVALUATION, production_activation=False)
    path.write_text(json.dumps(evaluation))
    with pytest.raises(ValueError, match="voice_manifest_scope"):
        manifest.VoiceManifest.load(path)
    for core in ["x", {"model_path": "relative/model.gguf"}, {"model_path": 1}, {}]:
        path.write_text(json.dumps(dict(value, core=core)))
        with pytest.raises(ValueError, match="voice_manifest_scope"):
            manifest.VoiceManifest.load(path, purposes=(manifest.PRODUCT,))


def test_stat_cache_is_refused_for_evaluation(tmp_path):
    """Keep the accepted evaluation lane on full re-hash even if a caller asks for the cache."""
    path, _, _ = fixture_manifest(tmp_path)
    with pytest.raises(ValueError, match="voice_manifest_scope"):
        manifest.VoiceManifest.load(path, stat_cache=True)
    with pytest.raises(ValueError, match="voice_manifest_caller_scope"):
        manifest.VoiceManifest.load(path, stat_cache=1)


def test_stat_cache_skips_rehash_when_signature_matches(tmp_path, monkeypatch):
    """Verify an unchanged product tree without hashing any inventory artifact."""
    path, _, assets = product_manifest(tmp_path)
    original = manifest.file_sha

    def no_artifact_hash(candidate):
        """Allow source hashing only; inventory artifacts must be compared by signature."""
        assert not str(candidate).startswith(str(assets))
        return original(candidate)

    monkeypatch.setattr(manifest, "file_sha", no_artifact_hash)
    settings = manifest.VoiceManifest.load(
        path, purposes=(manifest.PRODUCT,), stat_cache=True
    )
    try:
        settings.verify()
        settings.verify()
    finally:
        settings.close()


@pytest.mark.parametrize("change", ["size", "mtime", "inode", "symlink", "removed"])
def test_stat_cache_detects_size_mtime_and_inode_changes(tmp_path, change):
    """Refuse an artifact whose size, modification time or inode differs from the writer signature."""
    path, _, assets = product_manifest(tmp_path)
    target = assets / "neutral.txt"
    before = os.lstat(target)
    if change == "size":
        target.write_text("neutral non-neural test data plus more")
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif change == "mtime":
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
    elif change == "inode":
        copy = assets / "copy.tmp"
        copy.write_bytes(target.read_bytes())
        os.utime(copy, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(copy, target)
        assert os.lstat(target).st_ino != before.st_ino
    elif change == "symlink":
        real = tmp_path / "real.txt"
        real.write_bytes(target.read_bytes())
        target.unlink()
        target.symlink_to(real)
    else:
        target.unlink()
    settings = manifest.VoiceManifest.load(
        path, purposes=(manifest.PRODUCT,), stat_cache=True
    )
    try:
        with pytest.raises(ValueError, match="artifact_changed|inventory_set"):
            settings.verify()
    finally:
        settings.close()


def test_stat_cache_accepted_weakness_and_full_hash_fallback(tmp_path):
    """Document D4: same-size in-place edits with a restored mtime pass the cache but not the full hash."""
    path, value, assets = product_manifest(tmp_path)
    target = assets / "neutral.txt"
    before = os.lstat(target)
    with target.open("r+b") as stream:
        stream.write(b"N")
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    cached = manifest.VoiceManifest.load(
        path, purposes=(manifest.PRODUCT,), stat_cache=True
    )
    try:
        cached.verify()
    finally:
        cached.close()
    full = manifest.VoiceManifest.load(path, purposes=(manifest.PRODUCT,))
    try:
        with pytest.raises(ValueError, match="artifact_changed"):
            full.verify()
    finally:
        full.close()
    (tmp_path / "unsigned").mkdir()
    unsigned, _, _ = product_manifest(tmp_path / "unsigned", signatures=False)
    (tmp_path / "unsigned" / "assets" / "neutral.txt").write_text(
        "Neutral non-neural test data"
    )
    fallback = manifest.VoiceManifest.load(
        unsigned, purposes=(manifest.PRODUCT,), stat_cache=True
    )
    try:
        with pytest.raises(ValueError, match="artifact_changed"):
            fallback.verify()
    finally:
        fallback.close()
