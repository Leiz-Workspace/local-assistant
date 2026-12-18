"""Check the image-model manifest writer on small fake snapshots; nothing is downloaded."""

import hashlib
import json

import pytest

from scripts import image_model_manifest as tool
from src.infrastructure import image_generation as base


def snapshot(
    tmp_path, names=("model_index.json", "vae/diffusion_pytorch_model.safetensors")
):
    """Write fake files and a download manifest listing them."""
    root = tmp_path / "snap"
    entries = []
    for number, name in enumerate(names):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = f"{name}-{number}".encode()
        path.write_bytes(data)
        entries.append(
            dict(file=name, bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        )
    manifest = tmp_path / "MANIFEST.json"
    manifest.write_text(
        json.dumps(dict(repository="org/model", revision="a" * 40, files=entries))
    )
    return root, manifest


def argv(root, manifest, output, *extra):
    return [
        f"--download-manifest={manifest}",
        f"--snapshot={root}",
        "--model-id=fake-model",
        "--local-dir=models/image/fake-model",
        "--license=Apache-2.0",
        "--status=test",
        "--safety-checker=post-filter",
        f"--output={output}",
        *extra,
    ]


def test_writes_a_manifest_the_backend_reads(tmp_path, capsys):
    root, manifest = snapshot(tmp_path)
    output = tmp_path / "out.json"
    assert tool.main(argv(root, manifest, output, "--verify-hashes")) == 0
    document = json.loads(output.read_text())
    assert document["source"] == "https://huggingface.co/org/model"
    files = base.load_manifest(
        output,
        model_id="fake-model",
        revision="a" * 40,
        required=("model_index.json",),
        suffixes=(".json", ".safetensors"),
    )
    assert set(files) == {"model_index.json", "vae/diffusion_pytorch_model.safetensors"}
    assert tool.main(argv(root, manifest, output)) == 2
    assert "output_exists" in capsys.readouterr().out


@pytest.mark.parametrize(
    "damage, code",
    [
        ("pickle", "file_type_refused"),
        ("size", "snapshot_size_mismatch"),
        ("hash", "snapshot_hash_mismatch"),
        ("missing", "snapshot_file_missing"),
        ("symlink", "snapshot_symlink"),
        ("revision", "revision_invalid"),
        ("traversal", "file_path_invalid"),
    ],
)
def test_refuses_unsafe_or_mismatched_snapshots(tmp_path, capsys, damage, code):
    names = ("model_index.json", "vae/diffusion_pytorch_model.safetensors")
    if damage == "pickle":
        names = names + ("unet/diffusion_pytorch_model.bin",)
    root, manifest = snapshot(tmp_path, names)
    document = json.loads(manifest.read_text())
    target = root / "vae/diffusion_pytorch_model.safetensors"
    if damage == "size":
        target.write_bytes(b"longer content than pinned")
    elif damage == "hash":
        target.write_bytes(bytes(len(target.read_bytes())))
    elif damage == "missing":
        target.unlink()
    elif damage == "symlink":
        real = tmp_path / "real.safetensors"
        real.write_bytes(target.read_bytes())
        target.unlink()
        target.symlink_to(real)
    elif damage == "revision":
        document["revision"] = "main"
    elif damage == "traversal":
        document["files"][0]["file"] = "../model_index.json"
    manifest.write_text(json.dumps(document))
    output = tmp_path / "out.json"
    assert tool.main(argv(root, manifest, output, "--verify-hashes")) == 2
    assert json.loads(capsys.readouterr().out)["code"] == code
    assert not output.exists()


def test_only_and_skip_pin_a_subset_and_ignore_documentation(tmp_path, capsys):
    """The reference filter download carries a README; it is skipped, never pinned."""
    names = ("config.json", "labels.json", "model.safetensors", "README.md")
    root, manifest = snapshot(tmp_path, names)
    output = tmp_path / "out.json"
    extra = (
        "--skip=README.md",
        "--only=config.json",
        "--only=model.safetensors",
        "--variant=fp32 safetensors only (no pickle checkpoints)",
        "--verify-hashes",
    )
    assert tool.main(argv(root, manifest, output, *extra)) == 0
    document = json.loads(output.read_text())
    assert set(document["files"]) == {"config.json", "model.safetensors"}
    assert document["variant"].startswith("fp32")
    # Without --skip the README is refused, never silently pinned.
    assert tool.main(argv(root, manifest, tmp_path / "b.json")) == 2
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["code"] == (
        "file_type_refused"
    )


@pytest.mark.parametrize(
    "only", [("weights.safetensors",), ("config.json", "config.json")]
)
def test_only_must_name_distinct_downloaded_files(tmp_path, capsys, only):
    root, manifest = snapshot(tmp_path, ("config.json", "model.safetensors"))
    output = tmp_path / "out.json"
    extra = tuple(f"--only={name}" for name in only)
    assert tool.main(argv(root, manifest, output, *extra)) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "only_file_invalid"
    assert not output.exists()
