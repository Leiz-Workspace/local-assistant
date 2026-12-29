"""Verify the sounds of a clip (ADR-241) with a stand-in CORE, model and sandbox."""

import ast
import asyncio
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from apps.harness import clip_effects
from apps.harness.clip_effects import ClipEffects, SoundWords
from src.application.ports.media_generation import GeneratedMedia, GenerationError
from src.application.services import sound_mix
from src.application.services.media_audio import pcm16_wav, samples_of, wav_info
from src.infrastructure import sound_effects as module
from src.infrastructure import video_generation
from src.infrastructure.media_mux import MediaMuxError

FILM = GeneratedMedia(b"film", "video/mp4", "wan", "rev", {"mp4_bytes": 4, "fps": 16})
WAVES = dict(
    sounds="gentle waves",
    background="",
    avoid="thunder",
    voices=False,
    music=False,
    flowing=True,
)


def noise(seconds, level=0.02, rate=48000):
    """Return steady noise as an s16 mono WAV."""
    return wav(np.random.default_rng(1).normal(0, level, round(seconds * rate)), rate)


def wav(samples, rate=48000):
    """Return samples, one column per channel, as an s16 WAV."""
    pcm = np.round(np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
    return pcm16_wav(pcm, rate, samples.shape[1] if samples.ndim == 2 else 1)


def layers(seen, unseen):
    """Return a take whose background is in a channel of its own."""
    return wav(np.stack([seen, unseen], axis=1))


def read(content):
    """Return the samples of a WAV; full scale is 1."""
    return np.asarray(samples_of(content, wav_info(content)), float) / 32768


def loudness(samples):
    """Return the RMS level of samples in decibels."""
    return 20 * math.log10(sound_mix.mean_level(samples))


class Core:
    """Answer the caption question once per reply."""

    def __init__(self, *replies):
        self.replies, self.asked = list(replies), []

    async def plan(self, messages, *, schema, **_):
        self.asked.append(messages[0]["content"])
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply), {}


class Sounds:
    """Stand in for the backend: one take or error after another."""

    def __init__(self, *takes):
        self.takes, self.asked = list(takes), []

    def readiness(self):
        return SimpleNamespace(ready=True)

    async def generate(self, request):
        self.asked.append(request)
        take = self.takes.pop(0)
        if isinstance(take, BaseException):
            raise take
        return take


class Mux:
    """Stand in for the mux sandbox."""

    def __init__(self, error=None):
        self.error, self.calls = error, []

    async def add_sounds(self, content, sounds, beside):
        self.calls.append((content, sounds, beside))
        if self.error:
            raise self.error
        return SimpleNamespace(content=b"film with sounds")


def effects(*takes, core=None, mux=None):
    """Return ClipEffects around stand-ins."""
    return ClipEffects(core or Core(WAVES), Sounds(*takes), mux or Mux())


# -- the words ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_core_names_the_sounds_and_what_to_avoid(caplog):
    caplog.set_level("INFO")
    core = Core(
        WAVES | dict(sounds=" gentle  waves", avoid="thunder, Engine., thunder")
    )
    words = await effects(core=core).words("PRIVATE cảnh", "tiếng sóng")
    # A steady background keeps the clip from falling silent between two waves.
    more = Core(WAVES | dict(sounds="Waves.", background="Soft quiet Wash of surf."))
    whole = await effects(core=more).words("x", "")
    assert whole.sounds == "Waves, over the constant soft wash of surf"
    assert words.sounds == "gentle waves"
    assert words.avoid.startswith("music, speech, voices")
    assert words.avoid.endswith("long echo, thunder, Engine")
    assert "tiếng sóng" in core.asked[0] and "PRIVATE cảnh" in core.asked[0]
    assert "PRIVATE" not in caplog.text and "waves" not in caplog.text + repr(words)


@pytest.mark.asyncio
async def test_a_crowd_and_a_violin_are_not_avoided_where_they_belong():
    core = Core(WAVES | dict(voices=True), WAVES | dict(music=True))
    market = (await effects(core=core).words("chợ", "")).avoid.split(", ")
    stage = (await effects(core=core).words("violin", "")).avoid.split(", ")
    assert "voices" not in market and {"music", "speech"} <= set(market)
    assert "music" not in stage and "voices" in stage


@pytest.mark.asyncio
async def test_a_talk_has_its_voices_already():
    core = Core(WAVES | dict(voices=True))
    clip = effects(core=core)
    words = await clip.words("quán cà phê", "", spoken=True)
    assert "voices" in words.avoid.split(", ") and "recorded apart" in core.asked[0]


@pytest.mark.parametrize(
    "sounds, background, expected",
    [
        ("patrons chatting over cups", "a fridge", "fridge"),
        ("murmur of cafe chatter", "soft hum of a fridge", "hum of a fridge"),
        ("cups on a table", "distant voices", "cups on a table"),
        # Nobody left to hear: ask again, then use the plain words.
        ("people talking", "a crowd", SoundWords().sounds),
        ("cups on a table", "hum", "cups on a table, over the constant soft hum"),
    ],
)
@pytest.mark.asyncio
async def test_no_human_sound_is_made_under_a_talk(sounds, background, expected):
    said = WAVES | dict(sounds=sounds, background=background)
    words = await effects(core=Core(said, said)).words("quán cà phê", "", spoken=True)
    assert words.sounds == expected


@pytest.mark.parametrize(
    "bad", [RuntimeError("secret"), WAVES | dict(sounds="tiếng sóng"), {"sounds": 1}]
)
@pytest.mark.asyncio
async def test_words_that_cannot_be_used_are_asked_for_once_more(bad, caplog):
    assert (
        await effects(core=Core(bad, WAVES)).words("x", "")
    ).sounds == "gentle waves"
    assert await effects(core=Core(bad, bad)).words("x", "") == SoundWords()
    assert "secret" not in caplog.text


# -- the sounds of the finished film ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_finished_clip_gets_its_sounds():
    mux = Mux()
    clip = effects(noise(5), mux=mux)
    media = await clip(FILM, [81], 16, SoundWords("waves", "rain"), "music")
    asked = clip.backend.asked[0]
    assert (asked.video, asked.shots, asked.fps) == (b"film", (81,), 16)
    assert (asked.sounds, asked.avoid) == ("waves", "rain")
    assert media.content == b"film with sounds" and media.model_id == "wan"
    assert media.details == {"mp4_bytes": 16, "fps": 16}
    (film, sounds, beside), *more = mux.calls
    assert (film, beside, more) == (b"film", "music", [])
    assert loudness(read(sounds)) == pytest.approx(-22, abs=0.3)
    assert asked.watched and asked.layers == ("seen",)


@pytest.mark.parametrize("beside", ["voice", "voice_music"])
@pytest.mark.asyncio
async def test_the_model_never_sees_people_talk(beside):
    # It gave every mouth that moved a voice of its own, under the real voices.
    clip = effects(noise(5))
    assert await clip(FILM, [40, 41], 16, SoundWords(), beside) is not None
    asked = clip.backend.asked[0]
    assert asked.watched is False and asked.layers == ("unseen",)


@pytest.mark.asyncio
async def test_a_place_alone_gets_one_take_without_clicks():
    core = Core(WAVES, WAVES | dict(flowing=False))
    words = effects(core=core).words
    sea, fire = await words("biển", ""), await words("lửa trại", "")
    assert (sea.flowing, fire.flowing, SoundWords().flowing) == (True, False, False)
    samples = read(noise(6))
    samples[48000:48240] += 0.4 * (-1) ** np.arange(240)
    peaks = []
    for words in (sea, fire):
        clip = effects(wav(samples))
        assert await clip(FILM, [48, 48], 16, words, "alone", True) is not None
        asked = clip.backend.asked[0]
        assert asked.watched is False and asked.layers == ("unseen",)
        assert ("crackling" in asked.avoid) is words.flowing
        assert asked.avoid.endswith("thunder")
        track = read(clip.mux.calls[0][1])
        peaks.append(loudness(track[48000:48240]) - loudness(track[:47000]))
    # When CORE could name nothing, only the picture says what the place is.
    clip = effects(layers(samples, samples))
    assert await clip(FILM, [48, 48], 16, SoundWords(), "alone", True) is not None
    assert clip.backend.asked[0].watched
    # The fire keeps its crack; the sea loses it.
    assert peaks[0] < peaks[1] - 10


@pytest.mark.asyncio
async def test_the_sounds_wait_for_the_gpu_but_not_for_ever(monkeypatch):
    monkeypatch.setattr(clip_effects, "RETRY_SECONDS", 0.001)
    busy = [
        GenerationError("effects_busy"),
        GenerationError("effects_vram_insufficient"),
    ]
    clip = effects(*busy, noise(5))
    assert await clip(FILM, [81], 16, SoundWords(), "alone") is not None
    assert len(clip.backend.asked) == 3
    monkeypatch.setattr(clip_effects, "WAIT_SECONDS", -1)
    assert await effects(*busy)(FILM, [81], 16, SoundWords(), "alone") is None


@pytest.mark.parametrize(
    "take, mux",
    [
        (GenerationError("effects_worker_failed"), None),
        (RuntimeError("PRIVATE"), None),
        (noise(5, 0.0001), None),
        (b"not a wav", None),
        (noise(5), Mux(MediaMuxError("media_encode_failed"))),
    ],
)
@pytest.mark.asyncio
async def test_a_failure_leaves_the_clip_without_sounds(take, mux, caplog):
    assert await effects(take, mux=mux)(FILM, [81], 16, SoundWords(), "alone") is None
    assert "clip_effects_failed" in caplog.text and "PRIVATE" not in caplog.text


@pytest.mark.asyncio
async def test_cancelling_stays_cancelled():
    with pytest.raises(asyncio.CancelledError):
        await effects(asyncio.CancelledError())(FILM, [81], 16, SoundWords(), "alone")


# -- the level ----------------------------------------------------------------------------------


def test_knocks_stay_knocks_and_never_clip():
    samples = np.random.default_rng(1).normal(0, 0.001, 48000 * 5)
    samples[::4000], samples[1::4000] = 0.5, 0.4
    track = read(sound_mix.leveled(wav(samples)))
    assert np.abs(track).max() <= sound_mix.PEAK + 0.001
    assert track[4000] / track[4001] == pytest.approx(1.25, abs=0.02)


def test_a_faint_take_is_not_raised_without_end_and_silence_is_none():
    faint = read(sound_mix.leveled(noise(5, 0.001)))
    assert loudness(faint) == pytest.approx(-60 + 18, abs=0.5)
    assert sound_mix.leveled(noise(5, 0.0002)) is None
    rumble = 0.5 * np.sin(2 * np.pi * 12 * np.arange(48000 * 5) / 48000)
    assert sound_mix.leveled(wav(rumble)) is None


def test_shots_come_nearer_to_each_other_without_a_jump():
    loud, faint = read(noise(5, 0.08)), read(noise(5, 0.008))
    samples = np.concatenate([loud, faint])[:, None]
    track = sound_mix.evened(samples, 48000, [5, 5])[:, 0]
    halves = [loudness(track[:240000]), loudness(track[252000:])]
    assert halves[0] - halves[1] == pytest.approx(10, abs=0.5)
    # A shot without a sound stays silent.
    silent = np.concatenate([loud, 0 * faint])[:, None]
    track = sound_mix.evened(silent, 48000, [5, 5])[:, 0]
    assert not track[260000:].any()


def test_the_background_goes_on_when_the_picture_changes():
    loud, faint = read(noise(5, 0.08)), 0 * read(noise(5))
    calm = np.random.default_rng(2).normal(0, 0.01, 480000)
    take = layers(np.concatenate([loud, faint]), calm)
    content = sound_mix.leveled(take, [5, 5])
    info, track = wav_info(content), read(content)
    assert (info.channels, len(track)) == (1, 480000)
    halves = [loudness(track[:240000]), loudness(track[260000:])]
    # The first shot is loud and the second makes no sound, yet it is never quiet.
    assert halves[0] - halves[1] < 6
    assert loudness(track[235000:240000]) - loudness(track[240000:245000]) < 6


def test_taking_out_clicks_leaves_a_wave_as_it_is():
    rate, seconds = 48000, 8
    swell = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(rate * seconds) / rate / 4)
    wave = read(noise(seconds, 0.05)) * (0.1 + swell)
    clean = sound_mix.without_clicks(wave, rate)
    assert len(clean) == len(wave)
    assert loudness(clean[:4800]) == pytest.approx(loudness(wave[:4800]), abs=2)
    for start in range(seconds * 2):
        half = slice(start * rate // 2, (start + 1) * rate // 2)
        assert loudness(clean[half]) == pytest.approx(loudness(wave[half]), abs=1)
    clicks = wave.copy()
    for at in (1.4, 2.0, 5.1):
        clicks[round(at * rate) : round(at * rate) + 300] += 0.3 * (-1) ** np.arange(
            300
        )
    left = sound_mix.without_clicks(clicks, rate) - clean
    assert loudness(left) < loudness(clicks - wave) - 10
    assert not sound_mix.without_clicks(np.zeros(rate), rate).any()


def worker_maths():
    """Return windows() and shares() of the worker, whose libraries are not installed here."""
    source = Path(__file__).parents[1] / "scripts/foley_worker.py"
    tree = ast.parse(source.read_text())
    wanted = [
        node
        for node in tree.body
        if getattr(node, "name", "") in ("windows", "shares")
        or (isinstance(node, ast.Assign) and "SHARED_SECONDS" in ast.dump(node))
    ]
    assert len(wanted) == 3
    torch = SimpleNamespace(
        ones=lambda shape, device: np.ones(shape),
        zeros=lambda size, device: np.zeros(size),
        linspace=lambda first, last, count, device: np.linspace(first, last, count),
    )
    names = dict(math=math, torch=torch)
    exec(compile(ast.Module(wanted, []), str(source), "exec"), names)
    return names["windows"], names["shares"]


def test_the_windows_add_up_to_one_take_at_every_length():
    windows, shares = worker_maths()
    for quarter in range(4, 4 * 76):
        whole = quarter / 4 + 0.25
        seconds, starts = windows(whole)
        size, length = int(seconds * 50), int(whole * 50)
        spots = [min(round(start * 50), length - size) for start in starts]
        total = np.zeros(length)
        for spot, weight in zip(spots, shares(spots, size, None)):
            total[spot : spot + size] += weight
        # 13 and 15 seconds got up to half as much again where three windows meet.
        assert np.allclose(total, 1), whole


def test_a_faint_background_is_not_made_into_hiss():
    loud, hiss = read(noise(5, 0.08)), read(noise(5, 0.0008))
    mixed = sound_mix.layered(np.stack([loud, hiss], axis=1), 48000, [5])[:, 0]
    assert loudness(mixed - loud) - loudness(hiss) == pytest.approx(18, abs=0.5)


def test_one_silent_layer_leaves_the_other():
    calm = read(noise(5))
    for take in (layers(calm, 0 * calm), layers(0 * calm, calm)):
        track = read(sound_mix.leveled(take, [2.5, 2.5]))
        assert loudness(track) == pytest.approx(-22, abs=0.3)
    assert sound_mix.leveled(layers(0 * calm, 0 * calm), [2.5, 2.5]) is None


# -- the model ----------------------------------------------------------------------------------


def test_the_committed_config_pins_the_tried_model():
    config = module.load_config(module.CONFIG_PATH)
    files = config["model"]["files"]
    assert files["hunyuan-foley/hunyuanvideo_foley.pth"]["bytes"] == 10301204679
    assert all(len(item["sha256"]) == 64 for item in files.values())
    assert "LICENSE" in config["code"]["files"]
    envelope = config["envelope"]
    assert envelope["max_vram_mib"] < envelope["min_free_vram_mib"]
    assert "hunyuanvideo_foley/utils/model_utils.py" in config["code"]["files"]
    assert module.WORKER.is_file() and Path(f"{module.WORKER}.lock").is_file()


class Lease:
    """Stand in for the GPU coordinator."""

    def __init__(self, free=True):
        self.free, self.held, self.released = free, False, 0

    def try_image_lease(self):
        self.held = self.free
        return object() if self.free else None

    def release_image_lease(self, _):
        self.held, self.released = False, self.released + 1


@pytest.fixture
def place(tmp_path):
    """Lay out small stand-ins for the weights, the program and the environment."""
    config = json.loads(module.CONFIG_PATH.read_text("utf-8"))
    config["model"]["files"] = {"hunyuan-foley/a.pth": {"bytes": 3, "sha256": "0" * 64}}
    digest = hashlib.sha256(b"pass").hexdigest()
    config["code"]["files"] = {"hunyuanvideo_foley/a.py": {"sha256": digest}}
    (tmp_path / "config.json").write_text(json.dumps(config), "utf-8")
    for name, content in (
        ("models/audio/hunyuan-foley/a.pth", b"abc"),
        ("code/hunyuanvideo_foley/a.py", b"pass"),
        ("env/pyvenv.cfg", b""),
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
    (tmp_path / "work").mkdir(mode=0o700)
    return tmp_path


def backend(place, launcher=None, **options):
    """Return a backend on the stand-ins."""

    async def gpus():
        return [(0, 4000)]

    return module.FoleyBackend(
        **dict(
            environ={module.EFFECTS_FLAG: "1"},
            config_path=place / "config.json",
            models_root=place / "models",
            code_dir=place / "code",
            environment=place / "env",
            gpu_probe=gpus,
            memory_probe=lambda: 20000,
            disk_probe=lambda _: 2**40,
            work_root=place / "work",
            devices=lambda _: ["/dev/nvidia0"],
            launcher=launcher,
            tools=lambda: True,
        )
        | options
    )


def worker(seen, output=noise(5), code=0):
    """Return a launcher that writes ``output`` where the sandbox would."""

    def run(command, **options):
        out = Path(command[command.index("--bind") + 1])
        words = Path(command[command.index("/in/request.json") - 1])
        seen.append((command, options, json.loads(words.read_text("utf-8"))))
        if output is not None:
            (out / "sounds.wav").write_bytes(output)
        return code

    return run


ASK = module.SoundRequest(b"film", (40, 40), 16, "PRIVATE waves", "rain", 7)
TAKE = layers(read(noise(5)), read(noise(5)))


@pytest.mark.asyncio
async def test_the_model_runs_once_in_a_closed_sandbox(place, caplog):
    caplog.set_level("INFO")
    seen, lease = [], Lease()
    launcher = worker(seen, TAKE)
    made = await backend(place, launcher, gpu_coordinator=lease).generate(ASK)
    assert made == TAKE
    [(command, options, words)] = seen
    assert words["frames"] == 80 and words["layers"] == ["seen", "unseen"]
    assert words["sounds"] == "PRIVATE waves"
    assert (words["steps"], words["guidance"], words["seed"]) == (25, 4.5, 7)
    line = " ".join(command)
    assert "--unshare-all" in line and "--clearenv" in line and options["env"] == {}
    assert line.count("--bind ") == 1 and "PRIVATE" not in line + caplog.text
    assert lease.released == 1 and not lease.held
    assert list((place / "work").iterdir()) == []


@pytest.mark.parametrize(
    "options, output, code, reason",
    [
        (dict(gpu_coordinator=Lease(False)), noise(5), 0, "effects_busy"),
        (dict(memory_probe=lambda: 900), noise(5), 0, "effects_memory_insufficient"),
        (dict(devices=lambda _: None), noise(5), 0, "effects_gpu_unavailable"),
        (dict(disk_probe=lambda _: 1), noise(5), 0, "effects_disk_insufficient"),
        (dict(), noise(5), 1, "effects_worker_failed"),
        (dict(), None, 0, "effects_output_invalid"),
        (dict(), noise(5), 0, "effects_output_invalid"),
        (dict(), TAKE[:-4000], 0, "effects_output_invalid"),
        (dict(), noise(5, rate=44100), 0, "effects_output_invalid"),
    ],
)
@pytest.mark.asyncio
async def test_a_run_that_fails_has_one_plain_reason(
    place, options, output, code, reason
):
    lease = options.setdefault("gpu_coordinator", Lease())
    with pytest.raises(GenerationError) as caught:
        await backend(place, worker([], output, code), **options).generate(ASK)
    assert caught.value.code == reason and not lease.held
    assert list((place / "work").iterdir()) == []


@pytest.mark.parametrize(
    "ask",
    [
        module.SoundRequest(b"", (81,), 16, "a", "b"),
        module.SoundRequest(b"f", (), 16, "a", "b"),
        module.SoundRequest(b"f", (0,), 16, "a", "b"),
        module.SoundRequest(b"f", (1300,), 16, "a", "b"),
        module.SoundRequest(b"f", (81,), 16, "", "b"),
        module.SoundRequest(b"f", (81,), 16, "a" * 501, "b"),
        module.SoundRequest(b"f", (81,), 16, "a", "b", watched=None),
    ],
)
@pytest.mark.asyncio
async def test_a_request_out_of_bounds_never_runs(place, ask):
    seen = []
    with pytest.raises(GenerationError, match="effects_request_invalid"):
        await backend(place, worker(seen)).generate(ask)
    assert seen == []


def test_every_clip_that_can_be_filmed_can_get_sounds():
    assert module.MAX_SHOTS == video_generation.MAX_SHOTS
    assert module.MAX_FRAMES == video_generation.MAX_SHOT_FRAMES_TOTAL


def test_readiness_names_the_first_thing_missing(place):
    assert backend(place).readiness().ready
    assert backend(place, environ={}).readiness().reason == "effects_disabled"
    assert not backend(place, tools=lambda: False).readiness().ready
    # A changed or an added file of the program is not the pinned program.
    extra = place / "code/hunyuanvideo_foley/b.py"
    extra.write_text("pass")
    assert backend(place).readiness().reason == "effects_code_missing"
    extra.unlink()
    (place / "code/hunyuanvideo_foley/a.py").write_text("evil")
    assert backend(place).readiness().reason == "effects_code_missing"
    (place / "models/audio/hunyuan-foley/a.pth").write_bytes(b"ab")
    assert backend(place).readiness().reason == "effects_weights_missing"
