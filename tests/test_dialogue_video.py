"""One spoken clip from POST /generations to the store, through the approval card (ADR-235).

The job manager, the exclusive job service, the CORE slot, both video backends and the artifact
store are real; CORE's script, the reading sandbox, the image model, the host worker, the FFmpeg
mux and the safety hooks are fakes. No GPU, model, CORE or network is used.
"""

import asyncio
import io
import json
import threading
import time
import wave
from functools import partial
from types import SimpleNamespace
from uuid import UUID

import pytest
from PIL import Image as Picture
from pydantic import ValidationError

from apps.harness import main, routes
from apps.harness.clip_music import PLAIN_STYLE, VOICELESS, ClipMusic, cut
from apps.harness.dialogue_writer import DialogueWriter
from apps.harness.generation import GenerationJobs, screening
from apps.harness.media_prompt import MediaPromptTranslator, generation_prepare
from apps.harness.voice import HarnessGPUAdmission
from scripts import video_job_run as wrapper
from src.application.ports.inference import InferenceFailure
from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
)
from src.application.services.dialogue_script import SAMPLE_RATE, VOICE_NAMES
from src.application.services.media_audio import pcm16_wav, sounding, wav_info
from src.infrastructure import dialogue_video as module
from src.infrastructure import dialogue_voice_worker, dialogue_voices
from src.infrastructure import video_generation as video_module
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.media_mux import MuxResult
from tests.test_dialogue_script import Core, line, person, plan
from tests.test_gpu_jobs_app import (  # noqa: F401
    OWNER,
    FakeHost,
    broker_dir,
    job_root,
    make_jobs,
)
from tests.test_video_generation_backend import (  # noqa: F401
    HEIGHT,
    MP4,
    WIDTH,
    backend_for,
    layout,
    png_bytes,
    receipt_for,
)

FPS = 16
REQUEST = "Bố và Bà nói chuyện\nvề Tết"
FINAL = ("succeeded", "failed", "cancelled")


def talk(**over):
    """A spoken clip request inside the test envelope."""
    return GenerationRequest(
        **(dict(kind="dialogue", prompt=REQUEST, width=WIDTH, height=HEIGHT) | over)
    )


@pytest.fixture
def filmed(layout):  # noqa: F811
    """The fake model tree with the frame rate and the shot length of the real model."""
    layout["config"]["envelope"].update(fps=FPS, max_seconds=5)
    path = layout["config_dir"] / video_module.MODELS[video_module.DEFAULT_MODEL]
    path.write_text(json.dumps(layout["config"]))
    return layout


class Image:
    """The image backend: one picture per call, edits get the wide picture."""

    kinds = ("image", "image_edit")

    def __init__(self, error=None):
        self.error, self.calls, self.references = error, [], []

    async def generate(self, request, *, inputs=()):
        self.calls.append(request)
        self.references += [item.content for item in inputs]
        if self.error is not None and len(self.calls) == self.error[0]:
            raise GenerationError(self.error[1])
        return GeneratedMedia(
            png_bytes(64, 48, (len(self.calls), 0, 0)), "image/png", "image", "rev", {}
        )


class Mux:
    """The FFmpeg sandbox: keeps what it was given."""

    def __init__(self):
        self.calls = []

    async def mux(self, frames, audio, spec, subtitles=None, music=None):
        with wave.open(str(audio)) as sound:
            length = sound.getnframes() / sound.getframerate()
        self.calls.append(
            SimpleNamespace(spec=spec, length=length, text=subtitles.read_text())
        )
        self.calls[-1].music = None if music is None else music.read_bytes()
        return MuxResult(MP4, dict(bytes=len(MP4)))


class Host(FakeHost):
    """The host worker: checks the request with the real wrapper rules, then writes frames."""

    def __init__(self, directory, root, backend, **options):
        super().__init__(directory, **options)
        self.root, self.backend, self.bodies, self.pictures = root, backend, [], []

    def write(self, state):
        if state == "running":
            job_dir = self.root / self.job["id"]
            raw = (job_dir / video_module.JOB_REQUEST).read_bytes()
            names = wrapper.checked_request(raw, self.backend, self.backend.config())
            body = json.loads(raw)
            self.bodies.append(body)
            self.pictures.append([(job_dir / name).read_bytes() for name in names])
            size = body["width"] * body["height"] * 3 * body["frames"]
            one = size // body["frames"]
            with open(job_dir / video_module.JOB_FRAMES, "wb") as stream:
                for index in range(body["frames"]):
                    stream.write(bytes([index % 251]) * one)
            (job_dir / video_module.JOB_RECEIPT).write_text(
                json.dumps(receipt_for(body)) + "\n"
            )
        super().write(state)


async def voices(lines):
    """One second of sound per line."""
    assert all(voice in VOICE_NAMES for voice, _, _, _ in lines)
    # The way of speaking CORE wrote for each line (ADR-244).
    assert all(note == "warm, (soft) and slow" for _, _, _, note in lines)
    return [b"\x01\x00" * SAMPLE_RATE for _ in lines]


class Rig:
    """The whole path, wired like apps/harness/main.py wires it."""

    def __init__(self, layout, broker_dir, job_root, tmp_path, **options):  # noqa: F811
        self.image, self.mux = options.get("image") or Image(), Mux()
        self.film = backend_for(layout, None, image_backend=self.image, mux=self.mux)
        self.core = options.get("core") or Core(plan())
        self.backend = module.DialogueVideoBackend(
            self.film,
            self.image,
            DialogueWriter(self.core),
            options.get("voices", voices),
            environ={},
            randbelow=lambda _: 5,
        )
        self.host = Host(broker_dir, job_root, self.film)
        self.gpu_jobs, self.admission, *_ = make_jobs(
            broker_dir, job_root, host=self.host
        )
        self.gpu_jobs.poll_seconds = 0.001
        self.screened, self.screen_code = [], options.get("screen_code")
        state = tmp_path / "store"
        state.mkdir(mode=0o700)
        self.store = ArtifactStore(state, free_reserve_bytes=0)
        self.jobs = GenerationJobs(
            self.admission,
            backends={"dialogue": self.backend},
            enabled_kinds={"image", "dialogue"},
            store=self.store,
            prepare=screening(partial(self.prepare)),
            review=self.review,
            exclusive_jobs=self.gpu_jobs,
            screen=self.screen,
            music=options.get("music"),
            effects=options.get("effects"),
        )

    async def prepare(self, owner, request, inputs):
        return request

    async def screen(self, request, inputs, job_id):
        self.screened.append([item.content for item in inputs])
        if self.screen_code:
            raise GenerationError(self.screen_code)

    async def review(self, request, result, inputs):
        assert request.kind == "dialogue" and self.admission.locked()
        self.reviewed = result.details["review_frames"]
        self.clean = result.details["clean_frames"]
        return result

    async def until(self, identifier, *states):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            row = self.jobs.get(OWNER, identifier)
            if row["state"] in states:
                return row
            await asyncio.sleep(0)
        raise AssertionError(row)

    async def run(self, request=None):
        """Start one job and approve its card; return (row at the card or end, last row)."""
        identifier = UUID(self.jobs.start(OWNER, request or talk())["id"])
        waiting = await self.until(identifier, "awaiting_approval", *FINAL)
        if waiting["state"] in FINAL:
            return waiting, waiting
        card = self.gpu_jobs.review(OWNER, waiting["gpu_job_id"])
        self.card = card["artifact"]
        self.gpu_jobs.decide(
            OWNER,
            waiting["gpu_job_id"],
            "approve",
            card["scope_digest"],
            card["review_nonce"],
        )
        return dict(waiting), await self.until(identifier, *FINAL)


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


@pytest.mark.asyncio
async def test_a_described_talk_becomes_one_clip_with_sound_and_subtitles(rig, caplog):
    caplog.set_level("INFO")
    r = rig()
    waiting, row = await r.run()
    assert row["state"] == "succeeded", row
    # The owner reads the whole script before the approval.
    assert [item["name"] for item in waiting["script"]["lines"]] == ["Bố", "Bà", "Bố"]
    # One picture of everyone, then one edit of it per person, all screened together.
    assert [call.kind for call in r.image.calls] == [
        "image",
        "image_edit",
        "image_edit",
    ]
    assert "Exactly 2 people in the picture and nobody else" in r.image.calls[0].prompt
    assert "alone in the frame" in r.image.calls[1].prompt
    # A gesture asked of a still picture gives a person a third arm; only the film moves.
    assert line()["action"] == "smiling"
    assert all("smiling" not in call.prompt for call in r.image.calls)
    assert r.image.references == [r.screened[0][0]] * 2
    assert len(r.screened) == 1 and len(r.screened[0]) == 3
    # Each shot starts from the picture of the person who speaks in it.
    body, (wide, father, grandmother) = r.host.bodies[0], r.screened[0]
    assert r.host.pictures[0] == [wide, father, grandmother, father, wide]
    assert "blue shirt is speaking" in body["shots"][1]["prompt"]
    assert body["frames"] == sum(shot["frames"] for shot in body["shots"])
    assert "Tết" not in json.dumps(body, ensure_ascii=False)
    # Sound and picture have the same length, and every line is written on the picture.
    muxed = r.mux.calls[0]
    assert muxed.spec.audio and muxed.spec.subtitles
    assert muxed.length == pytest.approx(body["frames"] / body["fps"], abs=0.001)
    assert muxed.text.count("Dialogue:") == 3 and "Ừ, bà chờ các con." in muxed.text
    details = row["details"]
    assert (details["lines"], details["people"], details["shots"]) == (3, 2, 5)
    assert details["duration_seconds"] == pytest.approx(muxed.length, abs=0.001)
    # The safety review looks at the middle of every shot; the page never gets that list.
    lengths = [shot["frames"] for shot in body["shots"]]
    places = [sum(lengths[:n]) + size // 2 for n, size in enumerate(lengths)]
    assert r.reviewed == places and "review_frames" not in details
    # The filters get those frames as they were filmed, without the subtitles.
    seen = [Picture.open(io.BytesIO(item)) for item in r.clean]
    assert [item.size for item in seen] == [(body["width"], body["height"])] * len(
        places
    )
    assert [
        item.getpixel((body["width"] - 1, body["height"] - 1)) for item in seen
    ] == [(n % 251,) * 3 for n in places]
    assert "clean_frames" not in details
    assert row["name"].startswith("hoi-thoai") and row["name"].endswith(".mp4")
    # The card names the time this clip needs, not the time of the longest one.
    seconds = module.WORKER_BASE_SECONDS + round(
        module.WORKER_FRAME_SECONDS * body["frames"]
    )
    assert f"tối đa {seconds} giây" in r.card
    assert not r.admission.locked()
    for private in ("Tết", "Bố", "blue shirt", "bà chờ"):
        assert private not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options,code",
    [
        (dict(core=Core(plan(lines=[]), plan(lines=[]))), "dialogue_script_failed"),
        (
            dict(core=Core(plan(refuse=True, category="real_person"))),
            "media_prompt_refused",
        ),
        (dict(image=Image(error=(2, "image_failed"))), "video_first_frame_failed"),
        (dict(image=Image(error=(1, "image_busy"))), "video_busy"),
        (dict(screen_code="media_input_refused"), "media_safety_refused"),
    ],
)
async def test_a_failure_before_the_card_pauses_nothing(rig, options, code):
    r = rig(**options)
    _, row = await r.run()
    assert (row["state"], row["error"]) == ("failed", {"code": code})
    assert r.host.bodies == [] and not r.admission.locked()


@pytest.mark.asyncio
async def test_a_talk_longer_than_one_clip_is_refused_before_any_picture(rig):
    async def slow(lines):
        return [b"\x01\x00" * SAMPLE_RATE * 19 for _ in lines]

    r = rig(
        core=Core(plan(lines=[line(("Bố", "Bà")[index % 2]) for index in range(6)]))
    )
    r.backend.voices = slow
    _, row = await r.run()
    assert row["error"] == {"code": "dialogue_too_long"} and r.image.calls == []


@pytest.mark.asyncio
async def test_the_highest_seed_still_makes_a_clip(rig):
    r = rig()
    _, row = await r.run(talk(seed=2**32 - 1))
    assert row["state"] == "succeeded" and row["details"]["seed"] == 2**31 - 1


@pytest.mark.asyncio
async def test_one_speaker_gets_a_scene_of_their_own(rig):
    r = rig(core=Core(plan(people=[person()], lines=[line(), line()])))
    _, row = await r.run()
    assert row["state"] == "succeeded"
    assert "Exactly one person in the picture" in r.image.calls[0].prompt
    assert "others" not in json.dumps(r.host.bodies[0]).lower()


@pytest.mark.parametrize(
    "over",
    [
        dict(prompt=None),
        dict(seconds=5),
        dict(fps=16),
        dict(consent=True),
        dict(width=500),
        dict(height=None),
        dict(inputs=[dict(artifact_id="0" * 8, role="first_frame")]),
    ],
)
def test_a_spoken_clip_takes_only_words_and_a_size(over):
    with pytest.raises(ValidationError):
        talk(**over)


@pytest.mark.asyncio
async def test_the_prompt_is_screened_but_its_words_and_lines_stay():
    core = SimpleNamespace(asked=[])

    async def answer(messages, **_):
        core.asked.append(messages[-1]["content"])
        return json.dumps(dict(prompt="-", refuse=False, category="none")), {}

    core.plan = answer
    prepare = generation_prepare(
        MediaPromptTranslator(core),
        {"dialogue": SimpleNamespace(prompt_language="any")},
    )
    try:
        result = await prepare(OWNER, talk(), ())
    except GenerationError as error:
        pytest.fail(error.code)
    assert result.prompt == REQUEST and len(core.asked) == 1


def test_the_shot_request_is_bounded_and_the_host_checks_it_again(filmed):
    film = backend_for(filmed, None)
    config = film.config()
    row = dict(prompt="a man talks", frames=17, seed=1)
    raw = json.dumps(film.shots_body(config, WIDTH, HEIGHT, [row, row])).encode()
    assert wrapper.checked_request(raw, film, config) == [
        "first_frame_00",
        "first_frame_01",
    ]
    for change in (
        dict(frames=16),
        dict(frames=4001),
        dict(frames=True),
        dict(prompt=" "),
        dict(prompt="x" * 1201),
        dict(seed=-1),
        dict(extra=1),
    ):
        with pytest.raises(GenerationError):
            film.shots_body(config, WIDTH, HEIGHT, [row | change])
    for shots in ([], [row] * 25, None):
        with pytest.raises(GenerationError):
            film.shots_body(config, WIDTH, HEIGHT, shots)
    for change in (dict(steps=50), dict(frames=34 + 4), dict(prompt="x")):
        with pytest.raises(GenerationError):
            wrapper.checked_request(
                json.dumps(json.loads(raw) | change).encode(), film, config
            )


def test_readiness_names_the_first_thing_missing(layout):  # noqa: F811
    film = backend_for(layout, None)

    def reason(film=film, image=Image(), writer=object(), read=voices):
        return module.create_dialogue_backend(film, image, writer, read, {})[1].reason

    assert reason() == "configured"
    assert reason(film=None) == "video_unavailable"
    assert reason(image=None) == "dialogue_pictures_unavailable"
    assert reason(read=None) == "dialogue_voice_unavailable"


def test_a_clip_loads_its_reader_only_while_no_voice_group_is_there():
    voice = SimpleNamespace(admission=HarnessGPUAdmission(), settings="manifest")
    idle = main.voice_idle(voice)
    assert idle() is True
    voice.admission.residency = object()
    assert idle() is False
    voice.admission.residency = None
    voice.admission.poisoned = True
    assert idle() is False
    assert main.voice_settings(voice)() == "manifest"


def test_status_offers_spoken_clips_only_with_the_video_switch():
    backend = SimpleNamespace(exclusive_seconds=2340)
    app = SimpleNamespace(
        state=SimpleNamespace(
            dialogue_readiness=SimpleNamespace(reason="dialogue_voice_unavailable")
        )
    )

    def block(enabled=("dialogue",), backends=None, ready=True, reason="configured"):
        generation = SimpleNamespace(
            enabled=enabled,
            backends={"dialogue": backend} if backends is None else backends,
            available=lambda kind: ready,
        )
        return routes.dialogue_capability(app, generation, reason).get("dialogue")

    assert block(enabled=()) is None
    assert block()["available"] is True and block()["minutes"] >= 39
    assert block()["lips"] is False
    backend.film = SimpleNamespace(hears=True)
    assert block()["lips"] is True
    assert block(backends={})["reason"] == "dialogue_voice_unavailable"
    assert block(reason="gpu_broker_unavailable")["reason"] == "gpu_broker_unavailable"
    assert block(ready=False)["available"] is False


# -- the reading sandbox ------------------------------------------------------------------------


def wav(seconds=1.0, rate=48000, channels=1):
    """One quiet WAV."""
    output = io.BytesIO()
    with wave.open(output, "wb") as sound:
        sound.setnchannels(channels)
        sound.setsampwidth(2)
        sound.setframerate(rate)
        sound.writeframes(b"\x01\x00" * channels * round(rate * seconds))
    return output.getvalue()


def reader(tmp_path, content=wav(), returncode=0, **options):
    """A reader whose sandbox writes ``content`` for every line."""
    seen = []

    def launch(command, **_):
        binds = {
            command[index + 2]: command[index + 1]
            for index, item in enumerate(command)
            if item in ("--bind", "--ro-bind")
        }
        rows = json.loads(open(f"{binds['/job']}/lines.json").read())
        seen.append((command, rows))
        for index in range(len(rows)):
            with open(f"{binds['/out']}/{index:02d}.wav", "wb") as stream:
                stream.write(content)
        return returncode

    paths = {name: tmp_path / name for name in dialogue_voices.PATHS}
    settings = SimpleNamespace(paths=paths, verify=lambda: None)
    options = (
        dict(work_root=tmp_path / "work", launcher=launch, memory_probe=lambda: 9000)
        | options
    )
    return dialogue_voices.DialogueVoices(lambda: settings, **options), seen


LINES = [("Trúc Ly", 1.12, "Cháu chào bà"), ("Minh Đức", 1, "Bố đây")]


@pytest.mark.asyncio
async def test_every_line_is_read_in_one_sandbox_without_a_network(tmp_path, caplog):
    caplog.set_level("INFO")
    read, seen = reader(tmp_path)
    assert await read(LINES) == [b"\x01\x00" * 48000] * 2
    (command, rows), *more = seen
    assert not more and "--unshare-all" in command and "--share-net" not in command
    assert rows[0] == {"voice": "Trúc Ly", "speed": 1.12, "text": "Cháu chào bà"}
    assert not any("chào" in part for part in command)
    assert list((tmp_path / "work").iterdir()) == []
    assert "chào" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options,code",
    [
        (dict(returncode=2), "dialogue_voice_failed"),
        (dict(content=wav(rate=24000)), "dialogue_voice_invalid"),
        (dict(content=wav(channels=2)), "dialogue_voice_invalid"),
        (dict(content=wav(0.1)), "dialogue_voice_invalid"),
        (dict(content=wav(21)), "dialogue_voice_invalid"),
        (dict(content=b"RIFF"), "dialogue_voice_invalid"),
        (dict(idle=lambda: False), "dialogue_voice_busy"),
        (dict(memory_probe=lambda: 100), "video_memory_insufficient"),
        (dict(memory_probe=lambda: None), "video_memory_insufficient"),
    ],
)
async def test_reading_ends_with_a_finite_code(tmp_path, options, code):
    read, _ = reader(tmp_path, **options)
    with pytest.raises(GenerationError) as caught:
        await read(LINES)
    assert caught.value.code == code


@pytest.mark.asyncio
async def test_only_preset_voices_are_read(tmp_path):
    read, seen = reader(tmp_path)
    for lines in ([], [("/home/owner/voice.wav", 1, "chào")]):
        with pytest.raises(GenerationError, match="dialogue_voice_failed"):
            await read(lines)
    missing = dialogue_voices.DialogueVoices(lambda: None, memory_probe=lambda: 9000)
    with pytest.raises(GenerationError, match="dialogue_voice_unavailable"):
        await missing(LINES)
    assert seen == []


@pytest.mark.asyncio
async def test_cancelling_stops_the_sandbox_first(tmp_path):
    started, stopped = threading.Event(), []

    def launch(command, *, cancel, **_):
        started.set()
        stopped.append(cancel.wait(5))
        raise dialogue_voices.MediaMuxError("media_mux_cancelled")

    read, _ = reader(tmp_path, launcher=launch)
    task = asyncio.create_task(read(LINES))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped == [True] and list((tmp_path / "work").iterdir()) == []


class Songs:
    """The song backend of a clip: a tone that starts after a while, and what it was asked."""

    min_seconds, max_seconds = 15, 300

    def __init__(self, seconds=20, error=None):
        self.seconds, self.error, self.asked = seconds, error, []

    def readiness(self):
        return SimpleNamespace(ready=True)

    async def generate(self, request, *, wav_only=False):
        assert wav_only
        self.asked.append(request)
        if self.error is not None:
            raise self.error
        return GeneratedMedia(
            wav(self.seconds, channels=2), "audio/wav", "songs", "rev", {}
        )


@pytest.mark.asyncio
async def test_a_talk_gets_music_exactly_as_long_as_its_picture(rig, caplog):
    caplog.set_level("INFO")
    songs = Songs()
    asked = Core(json.dumps({"style": "gentle PRIVATE-STYLE piano, 80 BPM."}))
    r = rig(music=ClipMusic(asked, songs))
    waiting, row = await r.run(talk(music="piano nhẹ"))
    assert row["state"] == "succeeded", row
    assert waiting["music"] == "ready"
    request, muxed = songs.asked[0], r.mux.calls[0]
    assert request.style == "gentle PRIVATE-STYLE piano, 80 BPM, " + VOICELESS
    assert (request.lyrics, request.seconds) == ("", 15)
    info = wav_info(muxed.music)
    assert info.duration == pytest.approx(muxed.length, abs=0.001)
    assert muxed.spec.music and muxed.spec.audio
    for private in ("PRIVATE-STYLE", "piano nhẹ", "Tết"):
        assert private not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer", ['{"style": " "}', '{"other": 1}', InferenceFailure("x", code="gateway")]
)
async def test_music_is_still_made_when_core_names_no_style(answer):
    songs = Songs(seconds=38)
    music = await ClipMusic(Core(answer), songs)("cảnh", "", 40.5)
    assert songs.asked[0].style == PLAIN_STYLE and songs.asked[0].seconds == 44
    # A piece that ended a little early is followed by silence, so sound and picture stay together.
    info = wav_info(music)
    assert info.duration == 40.5 and music.endswith(bytes(1000))


@pytest.mark.parametrize(
    "quiet,seconds,skipped",
    [
        # The faint part goes; a take without time to spare keeps its beginning.
        (2.0, 5, 2.0),
        (2.0, 9, 1.0),
        (2.0, 10.5, 0),
        (0, 5, 0),
    ],
)
def test_clip_music_starts_where_it_can_be_heard(quiet, seconds, skipped):
    """Ten seconds of music that begin with noise below a tenth of the loudest sound."""
    rate = 48000
    faint, clear = int(quiet * rate), int((10 - quiet) * rate)
    take = pcm16_wav(b"\x90\x01" * 2 * faint + b"\x00\x20" * 2 * clear, rate, 2)
    music = cut(take, seconds)
    info = wav_info(music)
    assert info.duration == seconds
    heard = sounding(music, info, 1000)[0] / rate
    assert heard == pytest.approx(quiet - skipped, abs=0.1)


@pytest.mark.asyncio
async def test_music_that_ends_much_too_early_is_made_once_more_then_fails():
    songs = Songs(seconds=5)
    assert await ClipMusic(Core('{"style": "calm"}'), songs)("cảnh", "", 40.5) is None
    assert len(songs.asked) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [GenerationError("music_vram_insufficient"), RuntimeError("secret")]
)
async def test_failed_music_is_none_and_cancelling_stays_cancelled(error, caplog):
    core = Core(*[json.dumps({"style": "calm"})] * 2)
    assert await ClipMusic(core, Songs(error=error))("x", "", 5) is None
    assert "secret" not in caplog.text
    with pytest.raises(asyncio.CancelledError):
        await ClipMusic(core, Songs(error=asyncio.CancelledError()))("x", "", 5)


def test_only_clips_take_music_and_sounds():
    with pytest.raises(ValueError):
        GenerationRequest(kind="image", prompt="x", music="")
    with pytest.raises(ValueError):
        GenerationRequest(kind="image", prompt="x", effects="")
    for name in ("music", "effects"):
        with pytest.raises(ValueError):
            talk(**{name: "x" * 201})


@pytest.mark.asyncio
async def test_a_talk_gets_the_sounds_of_every_shot_under_the_voices(rig):
    heard = []

    class Sounds:
        """Stand in for ClipEffects."""

        def ready(self):
            return True

        async def words(self, scene, kind, spoken):
            assert spoken is True
            heard.append((scene, kind))
            return "words"

        async def __call__(self, media, shots, fps, words, beside, place_only):
            heard.append((shots, fps, words, beside, place_only))
            return media

    core = Core(json.dumps({"style": "calm"}))
    r = rig(music=ClipMusic(core, Songs()), effects=Sounds())
    _, row = await r.run(talk(music="", effects="quán cà phê"))
    assert row["state"] == "succeeded", row
    assert (row["music"], row["effects"]) == ("ready", "ready")
    assert heard[0][1] == "quán cà phê"
    shots, *rest = heard[1]
    assert rest == [r.mux.calls[0].spec.fps, "words", "voice_music", False]
    assert sum(shots) == r.mux.calls[0].spec.frames


@pytest.mark.parametrize(
    "line, read",
    [
        ("Thật à?", "tʰat a?"),
        ("Đi thôi nào! ", "tʰat a!"),
        ("Về nhà.", "tʰat a."),
        ("Cả nhà mình đã ăn cơm chưa?", "tʰat a."),
    ],
)
def test_a_short_question_is_read_as_a_question(line, read):
    reader = dialogue_voice_worker.keeping_mark(lambda text: "tʰat a.", line)
    assert reader("thật à.") == read
