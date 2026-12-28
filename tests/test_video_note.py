"""The chat model is told that this host makes clips itself (ADR-227 §17)."""

from types import SimpleNamespace

import pytest

from apps.harness import routes


def asked(monkeypatch, text, available=True):
    monkeypatch.setattr(
        routes, "video_capability", lambda app, jobs: {"available": available}
    )
    state = SimpleNamespace(generation_jobs=object())
    return routes.video_note(SimpleNamespace(app=SimpleNamespace(state=state)), text)


@pytest.mark.parametrize(
    "text",
    ["Biến tấm này thành clip đi", "lam video con meo", "Can you make a video?"],
)
def test_a_message_about_making_a_clip_gets_the_note(monkeypatch, text):
    note = asked(monkeypatch, text)
    assert "/video" in note and "dịch vụ bên ngoài" in note


def test_the_note_names_spoken_clips_only_when_they_can_be_made(monkeypatch):
    state = SimpleNamespace(generation_jobs=object())
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    for ready in (True, False):
        video = {"available": True, "dialogue": {"available": ready}}
        monkeypatch.setattr(routes, "video_capability", lambda *_, v=video: v)
        note = routes.video_note(request, "Tạo video hai người nói chuyện")
        assert ("Có lời thoại" in note) is ready


def test_the_note_names_the_longest_clip_this_host_makes(monkeypatch):
    assert "tối đa vài giây" in asked(monkeypatch, "Tạo video mưa")
    video = {"available": True, "seconds": 5, "long": {"seconds": 30, "minutes": 28}}
    monkeypatch.setattr(routes, "video_capability", lambda *_: video)
    state = SimpleNamespace(generation_jobs=object())
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    note = routes.video_note(request, "Tạo video mưa")
    assert "tối đa 30 giây, từ ảnh thì tối đa 5 giây" in note


@pytest.mark.parametrize("text", ["Tóm tắt video này", "Tạo ảnh con mèo", ""])
def test_other_messages_keep_their_bytes(monkeypatch, text):
    assert asked(monkeypatch, text) == ""


def test_no_note_while_the_host_cannot_make_a_clip(monkeypatch):
    assert asked(monkeypatch, "Tạo video con mèo", available=False) == ""
    assert routes.video_note(None, "Tạo video con mèo") == ""
    bare = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    assert routes.video_note(bare, "Tạo video con mèo") == ""


def test_the_note_names_music_and_sounds_only_when_they_can_be_made(monkeypatch):
    state = SimpleNamespace(generation_jobs=object())
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    for block in ({"music": True}, {"effects": True}, {}):
        video = {"available": True, **block}
        monkeypatch.setattr(routes, "video_capability", lambda *_, v=video: v)
        note = routes.video_note(request, "Tạo video mưa")
        assert ("Có nhạc nền" in note) is ("music" in block)
        assert ("Có tiếng động" in note) is ("effects" in block)
