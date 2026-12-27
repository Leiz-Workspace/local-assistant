"""Weights on a second drive, with the local copy as fallback (ADR-226 §16)."""

import json
import logging
import shutil

import pytest

from src.infrastructure import image_generation_flux3 as flux3
from src.infrastructure.music_generation import AceMusicBackend
from src.infrastructure.model_store import STORE_ENV, store_root
from tests.test_image_generation_flux import base, flux_for, layout, request  # noqa: F401
from tests.test_video_generation_backend import backend_for as video_backend
from tests.test_video_generation_backend import config_of, make_layout


def environ(store):
    """Return the image environment with a store."""
    return {base.FLAG: "1", "PATH": "/usr/bin", STORE_ENV: str(store)}


@pytest.mark.parametrize("value", [None, "", "Games/models", "/mnt/../etc"])
def test_a_missing_or_relative_store_is_ignored(value):
    assert store_root({} if value is None else {STORE_ENV: value}) is None


def test_image_weights_follow_the_drive_as_it_comes_and_goes(layout, tmp_path, caplog):  # noqa: F811
    """Unmounted: the local copy. Mounted: the store. Unmounted again: the local copy."""
    caplog.set_level(logging.INFO)
    store = tmp_path / "Games" / "Aevra-models"
    copy = store / "image/flux2-klein-4b"
    backend = flux_for(layout, None, environ=environ(store))
    assert backend.readiness().ready and backend.model_dir == layout["model"]
    assert "image_weights_found source=local" in caplog.text
    shutil.copytree(layout["model"], copy)
    assert backend.readiness().ready and backend.model_dir == copy
    assert "image_weights_found source=store" in caplog.text
    assert str(store) not in caplog.text
    shutil.rmtree(tmp_path / "Games")
    assert backend.readiness().ready and backend.model_dir == layout["model"]


def test_a_changed_store_copy_is_never_used(layout, tmp_path):  # noqa: F811
    store = tmp_path / "store"
    copy = store / "image/flux2-klein-4b"
    shutil.copytree(layout["model"], copy)
    (copy / "model_index.json").write_text(json.dumps({"changed": True}))
    backend = flux_for(layout, None, environ=environ(store))
    assert backend.readiness().ready and backend.model_dir == layout["model"]


def test_the_store_alone_is_enough_and_nothing_at_all_is_refused(layout, tmp_path):  # noqa: F811
    store = tmp_path / "store"
    backend = flux_for(layout, None, environ=environ(store))
    shutil.copytree(layout["model"], store / "image/flux2-klein-4b")
    shutil.rmtree(layout["model"])
    assert backend.readiness().ready
    shutil.rmtree(store)
    assert backend.readiness().reason == "image_weights_missing"
    assert backend.model_dir == layout["model"]


def test_flux3_has_its_own_place_in_the_store():
    assert flux3.Flux3ImageBackend.store_subdir == "image/flux3-image-klein-fp8r"


def test_video_files_come_from_the_store_and_fall_back(tmp_path):
    files = make_layout(tmp_path)
    config = config_of(files)
    store = tmp_path / "store"
    backend = video_backend(files, None)
    backend.environ = {**backend.environ, STORE_ENV: str(store)}
    assert files["models"] in backend.find_files(config)["base"].parents
    shutil.copytree(files["models"] / "candidates/video", store / "video")
    assert backend.find_files(config)["base"] == store / "video/fake-base"
    shutil.rmtree(store / "video/fake-base")
    assert files["models"] in backend.find_files(config)["base"].parents


def test_music_weights_come_from_the_store_and_a_changed_copy_is_skipped(tmp_path):
    """ADR-234: store before models/, music/ before the candidate directories."""
    store, models = tmp_path / "store", tmp_path / "models"
    backend = AceMusicBackend(environ={STORE_ENV: str(store)}, models_root=models)
    entry = backend.config.model
    assert backend.find_model() is None

    def copy(root, subdir, size=entry["bytes"]):
        path = root / subdir / entry["dir"] / entry["file"]
        path.parent.mkdir(parents=True)
        with open(path, "wb") as stream:
            stream.truncate(size)
        return path

    local = copy(models, "candidates/tts")
    assert backend.find_model() == local
    copy(store, "music", size=10)
    assert backend.find_model() == local
    candidate = copy(store, "candidates/music")
    assert backend.find_model() == candidate
    candidate.unlink()
    promoted = copy(models, "music")
    assert backend.find_model() == promoted
