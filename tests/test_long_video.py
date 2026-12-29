"""One silent clip of several shots from POST /generations to the store (ADR-227 §17).

The rig of tests/test_video_exclusive_flow.py with the backend that main.py wires when pictures
can be edited, and the host worker of tests/test_dialogue_video.py, which checks the request with
the real host rules. CORE, the image model, the worker and FFmpeg are fakes.
"""

import asyncio
import io
import json

import pytest
from PIL import Image as Picture

from apps.harness import generation as generation_module
from apps.harness.media_review import REVIEW_FRAMES, MediaReview
from apps.harness.routes import video_capability
from apps.harness.shot_writer import ShotWriter
from src.application.ports.media_generation import (
    VIDEO_MAX_SECONDS,
    VIDEO_SHOT_SECONDS,
    GenerationError,
    MediaInput,
    shot_count,
)
from src.infrastructure import long_video as module
from src.infrastructure import video_generation as video_module
from src.infrastructure.media_mux import review_places, review_targets
from tests import test_video_exclusive_flow as flow
from tests.test_dialogue_script import Core
from tests.test_dialogue_video import Host, Image, filmed  # noqa: F401
from tests.test_gpu_jobs_app import OWNER, broker_dir, job_root  # noqa: F401
from tests.test_media_safety import FakeClassifier, FakeSampler, FakeVision
from tests.test_shot_writer import answer
from tests.test_video_generation_backend import (  # noqa: F401
    FIRST_PNG,
    HEIGHT,
    MP4,
    PROMPT,
    WIDTH,
    layout,
    video,
)

FPS = 16
FINAL = flow.FINAL


def clip(seconds=30, **over):
    """A silent clip request with the frame rate of the real model."""
    return video(**dict(seconds=seconds, fps=FPS, seed=7) | over)


class Rig(flow.Rig):
    """The rig of a short clip with the backend that also films several shots."""

    def __init__(self, layout, broker_dir, job_root, tmp_path, **options):  # noqa: F811
        self.core = options.pop("core", None) or Core(answer(6))
        options["image"] = options.get("image") or Image()
        host = Host(broker_dir, job_root, None)
        super().__init__(layout, broker_dir, job_root, tmp_path, host=host, **options)
        host.backend = self.backend
        self.long = module.LongVideoBackend(
            self.backend, self.image, ShotWriter(self.core)
        )
        self.jobs.backends["video"] = self.long

    async def prepare(self, owner, request, inputs):
        """The real hook leaves the words of a long clip alone (test_media_prompt.py)."""
        if request.seconds > VIDEO_SHOT_SECONDS:
            return request
        return await super().prepare(owner, request, inputs)

    async def screen(self, request, inputs, job_id):
        self.screened.append([item.content for item in inputs])
        if self.screen_code is not None:
            raise GenerationError(self.screen_code)

    async def review(self, request, result, inputs):
        self.details = result.details
        # The real review accepts what the backend names for it.
        self.classifier = FakeClassifier()
        real = MediaReview(self.classifier, FakeVision(), sampler=FakeSampler())
        assert await real.review(request, result, inputs) is result
        return await super().review(request, result, inputs)


@pytest.fixture
def rig(filmed, broker_dir, job_root, tmp_path):  # noqa: F811
    """Build rigs and close their stores."""
    made = []

    def build(**options):
        made.append(Rig(filmed, broker_dir, job_root, tmp_path, **options))
        return made[-1]

    yield build
    for value in made:
        value.store.close()


# -- the length ---------------------------------------------------------------------------------


@pytest.mark.parametrize("seconds", range(1, VIDEO_MAX_SECONDS + 1))
def test_every_length_is_cut_into_even_shots(seconds):
    shots = module.split_seconds(seconds)
    assert sum(shots) == seconds and len(shots) == shot_count(seconds)
    assert max(shots) <= VIDEO_SHOT_SECONDS and max(shots) - min(shots) <= 1
    assert list(shots) == sorted(shots, reverse=True)
    if seconds > VIDEO_SHOT_SECONDS:
        assert min(shots) >= 3
    frames = [video_module.frame_count(item, FPS) for item in shots]
    assert all((count - 1) % 4 == 0 for count in frames)
    # Every shot adds one frame; the finished clip must still pass checked_result.
    extra = sum(frames) / FPS - seconds
    assert 0 < extra <= generation_module.DURATION_SLACK_SECONDS


def test_the_pinned_model_films_shots_of_that_length():
    path = video_module.CONFIG_DIR / video_module.MODELS[video_module.DEFAULT_MODEL]
    envelope = json.loads(path.read_text())["envelope"]
    assert envelope["max_seconds"] == VIDEO_SHOT_SECONDS and envelope["fps"] == FPS


def test_the_approved_time_grows_with_the_shots():
    assert module.worker_seconds(shot_count(30)) == 1500
    assert module.worker_seconds(2) >= video_module.EXCLUSIVE_SECONDS


# -- the whole path -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_thirty_seconds_become_six_shots_of_one_place(rig, caplog):
    caplog.set_level("INFO")
    music = flow.Music()
    r = rig(music=music)
    seen = []
    report = r.backend.report
    r.backend.report = lambda sink, *event: (
        seen.append(event),
        report(sink, *event),
    )
    identifier = r.start(clip(music="piano"))
    row = await r.until(identifier, "awaiting_approval")
    # The writer gets the owner's own words.
    assert r.core.calls[0][0][0]["content"].endswith(PROMPT)
    # One drawing, then five edits of it, all screened together before the card.
    assert [call.kind for call in r.image.calls] == ["image"] + ["image_edit"] * 5
    assert [call.seed for call in r.image.calls] == list(range(7, 13))
    first, *others = [call.prompt for call in r.image.calls]
    assert first.startswith("Wide shot: ")
    assert all("Close-up, the camera very close: " in item for item in others)
    assert all("a small blue wooden boat" in item for item in (first, *others))
    ((wide, *_),) = r.screened
    assert len(r.screened[0]) == 6 and r.image.references == [wide] * 5
    assert seen == [("first_frame", step, 6) for step in range(1, 7)]
    # The music fills the clip, and the card says what will be made and for how long.
    assert music.asked == [(PROMPT, "piano", 30.375)]
    card = r.gpu_jobs.review(OWNER, row["gpu_job_id"])["artifact"]
    assert "tối đa 1500 giây" in card and "khoảng 28 phút" in card
    assert card.endswith(
        "\nVideo dài 30 giây, gồm 6 cảnh quay nối nhau; góc máy đổi sau mỗi cảnh."
    )
    r.decide(row)
    row = await r.until(identifier, *FINAL)
    assert row["state"] == "succeeded", row
    (body,) = r.host.bodies
    assert (
        body["frames"] == 486 and [item["frames"] for item in body["shots"]] == [81] * 6
    )
    assert [item["seed"] for item in body["shots"]] == list(range(107, 113))
    assert all("harbour at dawn. Smooth" in item["prompt"] for item in body["shots"])
    assert r.host.pictures[0] == r.screened[0]
    # One file with the music, reviewed with the frames of a short clip in every shot.
    (call,) = r.mux.calls
    assert call["spec"].frames == 486 and call["music"] == b"RIFF music"
    assert r.details["duration_seconds"] == 30.375
    places = r.details["review_frames"]
    assert places[:8] == [0, 11, 23, 34, 46, 57, 69, 80]
    assert places == [81 * shot + place for shot in range(6) for place in places[:8]]
    assert [round["frames"] for round in r.classifier.calls] == [8] * 6
    assert "review_frames" not in row["details"] and row["details"]["seed"] == 7
    assert row["options"]["seconds"] == 30 and len(r.stored()) == 1
    r.assert_clean()
    for private in ("PRIVATE", "harbour", "boat"):
        assert private not in caplog.text


def test_the_shots_of_a_place_keep_its_sun_and_its_horizon():
    image = Picture.new("RGB", (1024, 640), (240, 150, 60))
    image.paste((40, 60, 90), (0, 320, 1024, 640))
    image.paste((255, 255, 200), (487, 270, 537, 320))
    content = io.BytesIO()
    image.save(content, "PNG")
    pictures = module.parts_of(content.getvalue(), 6, 832, 512)
    assert len(set(pictures)) == 6
    for picture in pictures:
        with Picture.open(io.BytesIO(picture)) as part:
            assert part.size == (832, 512)
            colours = {colour for _, colour in part.getcolors(2**20)}
        # Sky, sea and sun are in every one of them.
        assert {(240, 150, 60), (40, 60, 90), (255, 255, 200)} <= colours
    assert len(module.PARTS) == shot_count(VIDEO_MAX_SECONDS) - 2


@pytest.mark.parametrize("total", range(2, shot_count(VIDEO_MAX_SECONDS) + 1))
def test_no_two_neighbours_show_nearly_the_same_part(total):
    boxes = []
    for share, across, down in module.cuts(total):
        left, top = (1 - share) * across, (1 - share) * down
        boxes.append((left, top, left + share, top + share))
    assert len(boxes) == total
    for one, two in zip(boxes, boxes[1:]):
        wide = min(one[2], two[2]) - max(one[0], two[0])
        high = min(one[3], two[3]) - max(one[1], two[1])
        areas = [(box[2] - box[0]) * (box[3] - box[1]) for box in (one, two)]
        # The share of both pictures together that is in both of them.
        assert wide * high / (sum(areas) - wide * high) < 0.6


@pytest.mark.asyncio
async def test_a_place_is_drawn_once_and_cut_into_its_shots(rig):
    r = rig(core=Core(answer(6, about="nature")))
    identifier = r.start(clip())
    row = await r.until(identifier, "awaiting_approval")
    (drawn,) = r.image.calls
    assert drawn.kind == "image" and drawn.prompt.startswith("Wide shot: ")
    assert max(drawn.width, drawn.height) == module.LONGEST_SIDE
    assert module.large_size(832, 512) == (1024, 640)
    assert module.large_size(512, 832) == (640, 1024)
    # The safety check sees every opening picture.
    (screened,) = r.screened
    assert len(screened) == 6
    r.decide(row)
    row = await r.until(identifier, *FINAL)
    assert row["state"] == "succeeded", row
    assert r.host.pictures[0] == screened


@pytest.mark.parametrize("about, alone", [("nature", True), ("person", False)])
@pytest.mark.asyncio
async def test_the_sounds_are_told_when_a_clip_shows_a_place_alone(rig, about, alone):
    sounds = flow.Sounds(flow.MP4 + b"sounds")
    r = rig(core=Core(answer(2, about=about)), effects=sounds)
    sounds.admission = r.admission
    _, row = await r.run(clip(6, effects=""))
    assert (row["state"], row["effects"]) == ("succeeded", "ready")
    assert sounds.asked[1][1] == [49, 49] and sounds.asked[1][-1] is alone


@pytest.mark.asyncio
async def test_six_seconds_are_two_shots(rig):
    r = rig(core=Core(answer(2)))
    _, row = await r.run(clip(6))
    assert row["state"] == "succeeded"
    assert [item["frames"] for item in r.host.bodies[0]["shots"]] == [49, 49]
    assert next(iter(r.gpu_jobs.rows.values()))["eta_seconds"] == 700


@pytest.mark.asyncio
async def test_the_card_names_the_shots_and_the_lost_music(rig):
    r = rig(music=flow.Music(None))
    row = await r.until(r.start(clip(music="")), "awaiting_approval")
    card = r.gpu_jobs.rows[row["gpu_job_id"]]["artifact"].decode().splitlines()
    assert card[-2].startswith("Video dài 30 giây, gồm 6 cảnh")
    assert card[-1] == generation_module.MUSIC_FAILED_NOTE
    await r.jobs.close()


@pytest.mark.asyncio
async def test_the_highest_seed_still_makes_a_long_clip(rig):
    r = rig()
    _, row = await r.run(clip(seed=2**32 - 1))
    assert row["state"] == "succeeded" and row["details"]["seed"] == 2**31 - 1


# -- one shot stays as it was -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [1, 5])
async def test_a_short_clip_is_the_same_with_and_without_the_wrapper(rig, seconds):
    r = rig()
    found = []
    for backend in (r.backend, r.long):
        r.jobs.backends["video"] = backend
        r.image.calls.clear()
        identifier, row = await r.run(clip(seconds, seed=2**32 - 1))
        assert row["state"] == "succeeded", row
        gpu = r.gpu_jobs.rows[row["gpu_job_id"]]
        card = gpu["artifact"].decode().replace(gpu["id"], "ID")
        found.append(
            (
                r.host.bodies.pop(),
                len(r.host.pictures.pop()),
                [call.model_dump() for call in r.image.calls],
                gpu["eta_seconds"],
                card,
                list(r.details),
                row["details"]["seed"],
            )
        )
    assert found[0] == found[1]
    body, pictures, calls, eta, card, details, seed = found[1]
    assert "shots" not in body and body["seed"] == seed == 2**32 - 1
    assert (pictures, len(calls), eta) == (1, 1, 600)
    assert "cảnh quay" not in card and "review_frames" not in details
    assert r.core.calls == []


@pytest.mark.asyncio
async def test_the_owners_picture_still_starts_a_short_clip(rig):
    r = rig()
    upload = r.store.put(OWNER, FIRST_PNG, name="a.png", kind="files", source="upload")
    inputs = [MediaInput(artifact_id=upload["id"], role="first_frame")]
    _, row = await r.run(clip(5, inputs=inputs, consent=True))
    assert row["state"] == "succeeded" and row["details"]["mode"] == "i2v"
    assert r.image.calls == [] and r.host.pictures == [[FIRST_PNG]]


def test_every_named_view_is_one_core_may_choose():
    # Two shots framed alike join as a jump, so the image model is told how much closer to go.
    from apps.harness.shot_writer import FIRST_VIEW, VIEWS

    assert set(module.VIEW_WORDS) < set(VIEWS) - {FIRST_VIEW}
    assert "much closer than in the first image" in module.VIEW_WORDS["medium shot"]


@pytest.mark.asyncio
async def test_without_the_wrapper_a_long_clip_is_refused(rig):
    r = rig()
    r.jobs.backends["video"] = r.backend
    row = await r.until(r.start(clip(6)), *FINAL)
    assert row["error"] == {"code": "video_request_invalid"} and r.image.calls == []
    with pytest.raises(GenerationError):
        await r.long.generate(clip(6))


# -- failures before the card -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options,code,pictures",
    [
        (dict(core=Core("x", "x")), "video_shots_failed", 0),
        (dict(core=Core(answer(6, refuse=True))), "media_prompt_refused", 0),
        (dict(image=Image(error=(1, "image_busy"))), "video_busy", 1),
        (dict(image=Image(error=(4, "image_failed"))), "video_first_frame_failed", 4),
        (dict(screen_code="media_input_refused"), "media_safety_refused", 6),
    ],
)
async def test_a_failure_before_the_card_pauses_nothing(rig, options, code, pictures):
    screen_code = options.pop("screen_code", None)
    r = rig(**options)
    r.screen_code = screen_code
    row = await r.until(r.start(clip()), *FINAL)
    assert (row["state"], row["error"]) == ("failed", {"code": code})
    assert len(r.image.calls) == pictures
    assert r.gpu_jobs.rows == {} and r.host.bodies == [] and r.stored() == []
    r.assert_clean()


@pytest.mark.asyncio
async def test_the_disk_must_hold_the_frames_of_every_shot(rig):
    # Room for a clip of one shot, but not for six.
    short = 2 * WIDTH * HEIGHT * 3 * 81
    free = video_module.DISK_FLOOR_BYTES + short
    r = rig(disk_probe=lambda path: free)
    row = await r.until(r.start(clip()), *FINAL)
    assert row["error"] == {"code": "video_disk_insufficient"}
    assert r.core.calls == [] and r.image.calls == []
    row = await r.until(r.start(clip(5)), "awaiting_approval", *FINAL)
    assert row["state"] == "awaiting_approval"
    await r.jobs.close()


@pytest.mark.asyncio
async def test_a_request_the_host_would_refuse_is_never_drawn(rig):
    r = rig()

    async def writer(request, count):
        scene = json.loads(answer(count))
        return scene | {"setting": "x" * video_module.MAX_SHOT_PROMPT_CHARS}

    r.long.writer = writer
    row = await r.until(r.start(clip()), *FINAL)
    assert row["error"] == {"code": "video_request_invalid"} and r.image.calls == []


@pytest.mark.asyncio
async def test_cancel_between_two_pictures_leaves_nothing(rig):
    r = rig()
    drawing = asyncio.Event()
    draw = r.image.generate

    async def generate(request, **options):
        if len(r.image.calls) == 2:
            drawing.set()
            await asyncio.Event().wait()
        return await draw(request, **options)

    r.image.generate = generate
    identifier = r.start(clip())
    await drawing.wait()
    row = r.jobs.get(OWNER, identifier)
    assert row["progress"] == dict(phase="first_frame", step=3, total=6)
    assert (await r.jobs.cancel(OWNER, identifier))["state"] == "cancelled"
    assert r.gpu_jobs.rows == {} and len(r.image.calls) == 2
    r.assert_clean()


@pytest.mark.asyncio
async def test_cancel_while_the_host_films_keeps_nothing(rig):
    r = rig(core=Core(answer(2)))
    r.host.stall_at = "running"
    identifier, _ = await r.run(clip(6), "running")
    assert (await r.jobs.cancel(OWNER, identifier))["state"] == "cancelled"
    assert r.reviews == [] and r.stored() == []
    r.assert_clean()


@pytest.mark.asyncio
async def test_missing_frames_keep_nothing(rig, monkeypatch):
    r = rig(core=Core(answer(2)))
    monkeypatch.setattr(video_module, "frames_ready", lambda path, size: False)
    _, row = await r.run(clip(6))
    assert row["error"] == {"code": "video_output_invalid"} and r.stored() == []
    r.assert_clean()


# -- /status and the composed app ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_offers_the_long_clip_next_to_the_short_one(rig):
    r = rig()
    r.jobs.backends["video"] = r.backend
    plain = video_capability(None, r.jobs)
    assert "long" not in plain and (plain["seconds"], plain["minutes"]) == (5, 13)
    r.jobs.backends["video"] = r.long
    assert video_capability(None, r.jobs) == plain | {
        "long": {"seconds": 30, "minutes": 28}
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [True, False])
async def test_the_app_films_long_clips_only_when_it_can_edit_pictures(
    tmp_path,
    monkeypatch,
    auth_settings,
    filmed,  # noqa: F811
    edit,
):
    from apps.harness import main
    from test_harness_voice_composition import UI, build, client, pair

    film = flow.backend_for(filmed, flow.no_spawn)
    monkeypatch.setenv("ASSISTANT_VIDEO_GENERATION_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_IMAGE_EDIT", "1" if edit else "0")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ASSISTANT_VOICE_ENABLED", raising=False)
    configured = video_module.VideoReadiness(True, "configured")
    monkeypatch.setattr(
        main, "create_video_backend", lambda **options: (film, configured)
    )
    monkeypatch.setattr(
        main, "create_image_backend", lambda **options: (Image(), configured)
    )
    films = []
    real = main.create_dialogue_backend

    def dialogue(backend, *rest, **options):
        films.append(backend)
        return real(backend, *rest, **options)

    monkeypatch.setattr(main, "create_dialogue_backend", dialogue)
    app, _, _ = build(tmp_path, monkeypatch, voice=False)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        backend = app.state.generation_jobs.backends["video"]
        assert isinstance(backend, module.LongVideoBackend) is edit
        assert (backend.film if edit else backend) is film
        # A spoken clip films its own shots.
        assert films == [film]
        block = (await http.get("/api/v1/harness/status", headers=UI)).json()["video"]
        assert ("long" in block) is edit and block["seconds"] == 5


def test_the_frames_of_the_review_are_those_of_a_short_clip():
    for frames in (49, 65, 81):
        places = review_places(frames, REVIEW_FRAMES)
        assert len(places) == 8 and (places[0], places[-1]) == (0, frames - 1)
        targets = tuple(place * 1000 // FPS for place in places)
        assert targets == review_targets(frames, FPS, REVIEW_FRAMES)
