"""Verify the voice manifest writer: private output, unchanged pins, template refusal and no artifact writes."""

import hashlib
import json
import logging
import os
import stat

import pytest

from scripts import voice_manifest as writer
from src.infrastructure.voice import manifest


def tree(root):
    """Snapshot names, bytes, modes and modification times of every entry under root."""
    result = {}
    for path in sorted(root.rglob("*")):
        info = os.lstat(path)
        content = (
            os.readlink(path)
            if path.is_symlink()
            else path.read_bytes()
            if path.is_file()
            else None
        )
        result[str(path.relative_to(root))] = (
            content,
            info.st_mode,
            info.st_mtime_ns,
            info.st_ino,
        )
    return result


def fixture(tmp_path):
    """Build a disposable artifact tree, a fake project and a template shaped like the B3 template."""
    assets = tmp_path / "artifacts" / "root"
    (assets / "sub").mkdir(parents=True)
    (assets / "weights.bin").write_bytes(b"neutral weights" * 10)
    (assets / "sub" / "config.json").write_text("{}")
    (assets / "link").symlink_to("weights.bin")
    project = tmp_path / "project"
    voice = project / "src/infrastructure/voice"
    voice.mkdir(parents=True)
    (voice / "native.py").write_text("NATIVE = 1\n")
    (project / "apps").mkdir()
    (project / "apps/kept.py").write_text("KEPT = 1\n")
    (project / "tests").mkdir()
    (project / "tests/test_x.py").write_text("X = 1\n")

    def row(path):
        """Describe one regular artifact as the template does."""
        raw = path.read_bytes()
        return {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}

    template = dict(
        description="fixture",
        purpose="integration_evaluation",
        production_activation=False,
        pins=manifest.PINS,
        paths={name: str(assets) for name in manifest.PATHS},
        inventory={
            str(assets): {
                "weights.bin": row(assets / "weights.bin"),
                "sub/config.json": row(assets / "sub" / "config.json"),
                "link": {"target": "weights.bin"},
            }
        },
        source_sha256={
            "apps/kept.py": "0" * 64,
            "apps/removed.py": "0" * 64,
            "tests/test_x.py": "0" * 64,
        },
        reading_binding={
            "speaker_sha256": "a" * 64,
            "reference_codes_sha256": "b" * 64,
        },
    )
    path = tmp_path / "artifacts" / "manifest-template.json"
    path.write_text(json.dumps(template))
    path.chmod(0o600)
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    output = tmp_path / "state"
    output.mkdir(mode=0o700)
    return dict(
        assets=assets,
        project=project,
        template=path,
        sha=sha,
        value=template,
        output=output / "voice-manifest.json",
    )


def build(case, **kwargs):
    """Build from the fixture template with its own expected digest and project."""
    options = dict(template=case["template"], expected_sha=case["sha"])
    options.update(project=case["project"], **kwargs)
    return writer.build_manifest("product", **options)


def test_writer_output_is_private_and_copies_pins_unchanged(tmp_path):
    """Write mode 0600, copy pins/paths/reading binding byte-for-byte and load as the product purpose."""
    case = fixture(tmp_path)
    before = tree(tmp_path / "artifacts")
    value = build(case)
    sha = writer.write_manifest(case["output"], value, template=case["template"])
    info = os.lstat(case["output"])
    assert stat.S_IMODE(info.st_mode) == 0o600 and stat.S_ISREG(info.st_mode)
    assert sha == hashlib.sha256(case["output"].read_bytes()).hexdigest()
    written = json.loads(case["output"].read_text())
    for key in ("pins", "paths", "reading_binding"):
        assert written[key] == case["value"][key]
    assert written["pins"] is not manifest.PINS and written["pins"] == manifest.PINS
    assert written["purpose"] == manifest.PRODUCT
    assert written["production_activation"] is True and "core" not in written
    assert written["template_sha256"] == case["sha"]
    assert tree(tmp_path / "artifacts") == before
    settings = manifest.VoiceManifest.load(
        case["output"], purposes=(manifest.PRODUCT,), stat_cache=True
    )
    settings.close()
    with pytest.raises(ValueError, match="voice_manifest_scope"):
        manifest.VoiceManifest.load(case["output"])


def test_writer_hashes_inventory_and_records_stat_signatures(tmp_path):
    """Keep template digests, add size/mtime/inode, keep links and bind present runtime sources only."""
    case = fixture(tmp_path)
    value = build(case)
    rows = value["inventory"][str(case["assets"])]
    weights = os.lstat(case["assets"] / "weights.bin")
    assert rows["weights.bin"] == dict(
        sha256=case["value"]["inventory"][str(case["assets"])]["weights.bin"]["sha256"],
        bytes=weights.st_size,
        mtime_ns=weights.st_mtime_ns,
        inode=weights.st_ino,
    )
    assert rows["link"] == {"target": "weights.bin"}
    assert set(value["source_sha256"]) == {
        "apps/kept.py",
        "src/infrastructure/voice/native.py",
    }
    assert value["source_sha256"]["apps/kept.py"] == manifest.file_sha(
        case["project"] / "apps/kept.py"
    )


def test_writer_refuses_changed_template_sha(tmp_path):
    """Refuse a template whose bytes differ from the pinned digest, including the real constant."""
    case = fixture(tmp_path)
    with pytest.raises(writer.ManifestRefused, match="voice_template_changed"):
        writer.build_manifest("product", template=case["template"])
    case["template"].write_text(case["template"].read_text() + " ")
    with pytest.raises(writer.ManifestRefused, match="voice_template_changed"):
        build(case)
    assert writer.TEMPLATE_SHA256.startswith("0d3f371b")


def test_writer_refuses_template_symlink_and_unknown_purpose(tmp_path):
    """Never follow a linked template and accept only the product purpose argument."""
    case = fixture(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(case["template"])
    with pytest.raises(writer.ManifestRefused, match="voice_template_unreadable"):
        build(case, template=link)
    with pytest.raises(writer.ManifestRefused, match="voice_manifest_purpose"):
        writer.build_manifest("evaluation", template=case["template"])


@pytest.mark.parametrize("change", ["content", "size", "extra", "missing", "link"])
def test_writer_refuses_drifted_artifacts(tmp_path, change):
    """Refuse any artifact that no longer matches the template, without writing output."""
    case = fixture(tmp_path)
    target = case["assets"] / "weights.bin"
    if change == "content":
        raw = bytearray(target.read_bytes())
        raw[0] ^= 1
        target.write_bytes(bytes(raw))
    elif change == "size":
        target.write_bytes(b"short")
    elif change == "extra":
        (case["assets"] / "extra.bin").write_bytes(b"x")
    elif change == "missing":
        (case["assets"] / "sub" / "config.json").unlink()
    else:
        (case["assets"] / "link").unlink()
        (case["assets"] / "link").symlink_to("sub/config.json")
    with pytest.raises(writer.ManifestRefused):
        build(case)
    assert not case["output"].exists()


@pytest.mark.parametrize(
    "name", ["/etc/passwd", "../outside.py", "", 7], ids=["abs", "up", "empty", "int"]
)
def test_writer_refuses_unsafe_template_source_names(tmp_path, name):
    """Reject absolute, escaping, empty or non-string source names before hashing."""
    case = fixture(tmp_path)
    value = dict(case["value"])
    value["source_sha256"] = {name: "0" * 64} if type(name) is str else {}
    if type(name) is not str:
        with pytest.raises(writer.ManifestRefused, match="voice_template_path"):
            writer.source_set([name], case["project"])
        return
    case["template"].write_text(json.dumps(value))
    sha = hashlib.sha256(case["template"].read_bytes()).hexdigest()
    with pytest.raises(writer.ManifestRefused, match="voice_template_path"):
        build(case, expected_sha=sha)


def test_writer_refuses_protected_or_shared_output_locations(tmp_path, monkeypatch):
    """Never write inside data/backups, the template folder or an artifact root, or a group-writable folder."""
    case = fixture(tmp_path)
    value = build(case)
    for target in (
        case["assets"] / "voice.json",
        case["template"].parent / "voice.json",
        writer.PROTECTED / "never-written.json",
    ):
        with pytest.raises(writer.ManifestRefused, match="voice_output_protected"):
            writer.write_manifest(target, value, template=case["template"])
        assert not target.exists()
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    with pytest.raises(writer.ManifestRefused, match="voice_output_directory"):
        writer.write_manifest(shared / "m.json", value, template=case["template"])
    case["output"].symlink_to(tmp_path / "elsewhere.json")
    with pytest.raises(writer.ManifestRefused, match="voice_output_directory"):
        writer.write_manifest(case["output"], value, template=case["template"])


def test_writer_replaces_existing_output_atomically(tmp_path):
    """Overwrite an earlier manifest at each stack start and leave no temporary files."""
    case = fixture(tmp_path)
    case["output"].write_text("old")
    case["output"].chmod(0o644)
    writer.write_manifest(case["output"], build(case), template=case["template"])
    assert stat.S_IMODE(os.lstat(case["output"]).st_mode) == 0o600
    assert sorted(p.name for p in case["output"].parent.iterdir()) == [
        case["output"].name
    ]


def test_writer_main_logs_counts_only_and_refusal_codes(tmp_path, monkeypatch, caplog):
    """Print finite counts and digest on success, and only a finite code on refusal."""
    case = fixture(tmp_path)
    monkeypatch.setattr(writer, "TEMPLATE_SHA256", case["sha"])
    real_build = writer.build_manifest

    def fixture_build(purpose, template):
        """Route the CLI to the fixture project instead of the repository."""
        return real_build(
            purpose,
            template=template,
            expected_sha=case["sha"],
            project=case["project"],
        )

    monkeypatch.setattr(writer, "build_manifest", fixture_build)
    monkeypatch.setattr(writer, "self_check", lambda path: None)
    caplog.set_level(logging.INFO)
    argv = ["--purpose", "product", "--output", str(case["output"])]
    assert writer.main(argv + ["--template", str(case["template"])]) == 0
    text = caplog.text
    assert "voice_manifest_written purpose=personal_local_product" in text
    assert "artifacts=3" in text and "sources=2" in text
    assert str(case["assets"]) not in text and "weights" not in text
    caplog.clear()
    (case["assets"] / "extra.bin").write_bytes(b"x")
    assert writer.main(argv + ["--template", str(case["template"])]) == 2
    assert "voice_manifest_refused code=voice_inventory_set_changed" in caplog.text


def test_writer_main_removes_output_when_self_check_fails(tmp_path, monkeypatch):
    """Leave no manifest behind when the written file does not load and verify."""
    case = fixture(tmp_path)
    real_build = writer.build_manifest
    monkeypatch.setattr(
        writer,
        "build_manifest",
        lambda purpose, template: real_build(
            purpose,
            template=template,
            expected_sha=case["sha"],
            project=case["project"],
        ),
    )

    def failing_check(path):
        """Simulate a source that changed between writing and loading."""
        raise ValueError("voice_source_changed")

    monkeypatch.setattr(writer, "self_check", failing_check)
    argv = ["--purpose", "product", "--output", str(case["output"])]
    assert writer.main(argv + ["--template", str(case["template"])]) == 2
    assert not case["output"].exists()


def test_writer_self_check_uses_product_stat_cache(tmp_path, monkeypatch):
    """Self-check loads with the product purpose and stat cache, so drift after writing is refused."""
    case = fixture(tmp_path)
    value = build(case)
    value["source_sha256"] = {}
    value["source_sha256"]["src/infrastructure/voice/__init__.py"] = manifest.file_sha(
        manifest.PROJECT / "src/infrastructure/voice/__init__.py"
    )
    writer.write_manifest(case["output"], value, template=case["template"])
    writer.self_check(case["output"])
    target = case["assets"] / "weights.bin"
    before = os.lstat(target)
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns + 1))
    with pytest.raises(ValueError, match="voice_artifact_changed"):
        writer.self_check(case["output"])
