"""Take recordings, videos and PDFs apart in the real sandbox, from files FFmpeg makes here."""

import asyncio
import os
import subprocess
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from src.infrastructure import media_prepare, media_prepare_worker

FIXTURES = Path(__file__).parent / "fixtures"
pytestmark = pytest.mark.skipif(
    not media_prepare.tools_ready(media_prepare.MEDIA_TOOLS),
    reason="needs bwrap, ffmpeg and ffprobe",
)
needs_gs = pytest.mark.skipif(
    not media_prepare.tools_ready(media_prepare.PDF_TOOLS),
    reason="needs bwrap, Ghostscript and pdfinfo",
)
TONE = ["-f", "lavfi", "-i"]


def made(path, *arguments):
    """Make one file with FFmpeg; skip when this build cannot write the format."""
    command = ["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-y", *arguments]
    result = subprocess.run([*command, str(path)], capture_output=True)
    if result.returncode:
        pytest.skip("FFmpeg cannot make this file: " + result.stderr.decode()[:200])
    return path


def refused(path):
    """The code a file is refused with at the first look."""
    with pytest.raises(media_prepare.MediaError) as error:
        asyncio.run(media_prepare.probe(path))
    return error.value.code


def prepared(path, out):
    """(first look, what was taken out, seconds of sound) of one file."""
    out.mkdir(exist_ok=True)
    found = asyncio.run(media_prepare.probe(path))
    result = asyncio.run(media_prepare.prepare(path, out, found["kind"]))
    sound = out / "audio.pcm"
    assert sound.exists() is result["sound"]
    folder = out / "frames"
    names = sorted(os.listdir(folder)) if folder.exists() else []
    assert names == sorted(f"{at}.jpg" for at in result["frames"])
    assert not (out / "preparing").exists()
    return found, result, sound.stat().st_size / 32000 if sound.exists() else 0


def test_a_phone_video_gives_its_sound_and_the_pictures_that_differ(tmp_path):
    """HEVC in .mov: red, then blue, then the same blue for long; the sound begins late."""
    path = made(
        tmp_path / "a.mov",
        *[*TONE, "color=red:s=640x360:r=10:d=6"],
        *[*TONE, "color=blue:s=640x360:r=10:d=40"],
        *["-itsoffset", "3", *TONE, "sine=440:d=10"],
        *["-filter_complex", "[0][1]concat=n=2[v]", "-map", "[v]", "-map", "2:a"],
        *["-c:v", "libx265", "-x265-params", "log-level=none:keyint=20"],
        *["-tag:v", "hvc1", "-c:a", "aac"],
    )
    found, result, seconds = prepared(path, tmp_path / "out")
    assert found == dict(kind="video", seconds=46.0, sound=True, picture=True)
    assert result["frames"][0] == 0 and len(result["frames"]) == 2
    assert abs(result["frames"][1] - 6000) <= 2000
    # Its times are those of the video: three seconds of silence come first.
    assert abs(seconds - 13) < 0.2
    assert not any((tmp_path / "out/audio.pcm").read_bytes()[: 2 * 32000])


def test_a_video_without_sound_and_with_one_key_frame_is_seen_whole(tmp_path):
    """Hardly any key frame: the pictures come from all of it, one every 30 seconds."""
    path = made(
        tmp_path / "a.mp4",
        *[*TONE, "testsrc2=s=320x240:r=5:d=100"],
        *["-c:v", "libx264", "-preset", "ultrafast", "-g", "9999"],
        *["-sc_threshold", "0"],
    )
    found, result, _ = prepared(path, tmp_path / "out")
    assert found["sound"] is False and result["sound"] is False
    assert result["frames"] == [0, 30000, 60000, 90000]


def test_every_slide_of_a_lecture_is_kept(tmp_path):
    """Slides on one background differ only in their words."""
    listed = []
    for number, words in enumerate(
        ("Doanh thu: 4,2 tỷ", "Chi phí nhân sự: 1,8 tỷ", "Hạn: 15/11/2026")
    ):
        slide = Image.new("RGB", (1280, 720), "white")
        draw = ImageDraw.Draw(slide)
        font = ImageFont.load_default(40)
        draw.text((80, 60), f"{number + 1}. {words}", "black", font)
        for line in range(number + 1):
            draw.text((110, 200 + 70 * line), f"- {words}", "black", font)
        slide.save(tmp_path / f"{number}.png")
        listed += [f"file '{number}.png'", "duration 40"]
    (tmp_path / "list.txt").write_text("\n".join([*listed, "file '2.png'"]))
    path = made(
        tmp_path / "bai-giang.mp4",
        *["-f", "concat", "-i", tmp_path / "list.txt", "-r", "5"],
        *["-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast"],
    )
    _, result, _ = prepared(path, tmp_path / "out")
    assert [at // 40000 for at in result["frames"]] == [0, 1, 2]


def test_a_recording_that_was_cut_off_says_where_its_sound_ends(tmp_path):
    """Its header still claims the whole length."""
    whole = made(
        tmp_path / "a.m4a",
        *[*TONE, "sine=300:d=60", "-c:a", "aac", "-movflags", "faststart"],
    )
    _, result, _ = prepared(whole, tmp_path / "whole")
    assert result["broken_at"] is None
    content = whole.read_bytes()
    cut = tmp_path / "cut.m4a"
    cut.write_bytes(content[: len(content) // 2])
    found, result, seconds = prepared(cut, tmp_path / "cut")
    assert abs(found["seconds"] - 60) < 0.2
    assert result["broken_at"] == seconds and 20 < seconds < 40
    # A video whose sound track is shorter than its picture has lost nothing.
    short = made(
        tmp_path / "short.mp4",
        *[*TONE, "color=red:s=64x64:r=5:d=40", *TONE, "sine=300:d=10"],
        *["-c:v", "libx264", "-c:a", "aac"],
    )
    _, result, seconds = prepared(short, tmp_path / "short")
    assert result["broken_at"] is None and abs(seconds - 10) < 0.2


@pytest.mark.parametrize("suffix", ["mpg", "mts", "ogv", "aiff", "caf"])
def test_less_common_kinds_are_taken_too(tmp_path, suffix):
    """What cameras, older programs and Macs write."""
    assert suffix in media_prepare.MEDIA_SUFFIXES
    sound = [*TONE, "sine=440:d=3"]
    if suffix in ("aiff", "caf"):
        path = made(tmp_path / f"a.{suffix}", *sound)
    else:
        path = made(
            tmp_path / f"a.{suffix}", *TONE, "testsrc2=s=320x240:r=25:d=3", *sound
        )
    found, result, seconds = prepared(path, tmp_path / "out")
    assert found["picture"] is (suffix not in ("aiff", "caf")) is bool(result["frames"])
    assert abs(seconds - 3) < 0.2


def test_recordings_are_known_by_their_content(tmp_path):
    """A cover is no video, and a length nobody wrote down is found by listening."""
    cover = made(tmp_path / "cover.jpg", *TONE, "color=red:s=64x64", "-frames:v", "1")
    song = made(
        tmp_path / "a.m4a",
        *[*TONE, "sine=440:d=4", "-i", cover, "-map", "0:a", "-map", "1:v"],
        *["-c:a", "aac", "-c:v", "mjpeg", "-disposition:v:0", "attached_pic"],
    )
    found, result, seconds = prepared(song, tmp_path / "song")
    assert found["kind"] == "audio" and result["frames"] == []
    assert abs(seconds - 4) < 0.2
    # A browser writes such a file: the header came before the end was known.
    piped = subprocess.run(
        ["/usr/bin/ffmpeg", "-v", "error", *TONE, "sine=440:d=5"]
        + ["-c:a", "libopus", "-f", "webm", "-"],
        capture_output=True,
        check=True,
    )
    browser = tmp_path / "a.webm"
    browser.write_bytes(piped.stdout)
    found, _, seconds = prepared(browser, tmp_path / "browser")
    assert found["kind"] == "audio"
    assert abs(found["seconds"] - 5) < 0.2 and abs(seconds - 5) < 0.2


def test_what_is_no_recording_is_refused(tmp_path, monkeypatch):
    """Text or a photo under a recording's name, an empty shell and a file that is too long."""
    text = tmp_path / "a.mp3"
    text.write_text("Đây là chữ, không phải nhạc.\n" * 200, encoding="utf-8")
    assert refused(text) == "media_unreadable"
    photo = made(tmp_path / "a.avif", *TONE, "color=red:s=64x64", "-frames:v", "1")
    assert refused(photo.rename(tmp_path / "photo.mov")) == "media_unreadable"
    long = made(
        tmp_path / "long.wav",
        *[*TONE, "anullsrc=r=8000:cl=mono", "-t", "7260", "-c:a", "pcm_u8"],
    )
    assert refused(long) == "media_too_long"
    link = tmp_path / "link.wav"
    link.symlink_to(long)
    assert refused(link) == "media_unreadable"
    assert [name for name in os.listdir(tmp_path) if name.startswith("probe-")] == []


def test_a_second_try_replaces_the_first_and_a_cancelled_one_leaves_nothing(tmp_path):
    """Files of an earlier run go first; a cancellation ends the sandbox and cleans up."""
    out = tmp_path / "out"
    (out / "frames").mkdir(parents=True)
    (out / "frames/99.jpg").write_bytes(b"old")
    (out / "preparing").mkdir()
    (out / "audio.pcm").write_bytes(b"old")
    path = made(tmp_path / "a.wav", *TONE, "sine=440:d=600:r=48000")
    _, result, seconds = prepared(path, out)
    assert result == dict(frames=[], sound=True, broken_at=None)
    assert abs(seconds - 600) < 0.1

    async def cancelled():
        """Cancel while the sandbox works."""
        task = asyncio.create_task(media_prepare.prepare(path, out, "audio"))
        while not (out / "preparing").exists():
            await asyncio.sleep(0.002)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancelled())
    assert os.listdir(out) == []


def test_pictures_are_thinned_where_they_are_dense():
    """The first one stays, and what goes is what has a neighbour close by."""
    # Noise all over, a moving pointer, then a line of text.
    grey = [
        bytes([10] * 1024),
        bytes([14] * 1024),
        bytes([90] * 3 + [10] * 1021),
        bytes([90] * 12 + [10] * 1012),
    ]
    assert media_prepare_worker.unlike(list(enumerate(grey))) == [0, 3]
    times = [0, 1000, 1100, 50000, 50200, 90000]
    assert media_prepare_worker.thinned(times, 4) == [0, 1000, 50000, 90000]


def picture_pdf(path, pages, dpi):
    """A PDF of A5 pages, each one large noisy picture."""
    from PIL import Image

    size = (int(5.8 * dpi), int(8.3 * dpi))
    noise = [
        Image.effect_noise((size[0] // 3, size[1] // 3), 60 + n).resize(size)
        for n in range(pages)
    ]
    noise[0].save(
        path, "PDF", save_all=True, append_images=noise[1:], resolution=dpi, quality=95
    )
    return path


@needs_gs
def test_a_large_pdf_is_made_smaller_with_all_its_pages(tmp_path):
    """The pictures shrink, the pages stay; one that stays too large is refused."""
    from pypdf import PdfReader

    source = picture_pdf(tmp_path / "in.pdf", 3, 400)
    before, target = source.stat().st_size, tmp_path / "small.pdf"
    size = asyncio.run(media_prepare.shrink_pdf(source, target))
    assert size == target.stat().st_size < before / 2
    pages = PdfReader(target).pages
    assert [page.mediabox.width for page in pages] == [
        page.mediabox.width for page in PdfReader(source).pages
    ]
    # The same path for both, as the upload routes use it, and typed text stays text.
    typed = tmp_path / "typed.pdf"
    typed.write_bytes((FIXTURES / "pdf/native-pages.pdf").read_bytes())
    asyncio.run(media_prepare.shrink_pdf(typed, typed))
    assert PdfReader(typed).pages[0].extract_text().strip()
    with pytest.raises(media_prepare.MediaError) as error:
        asyncio.run(media_prepare.shrink_pdf(source, target, 1000))
    assert error.value.code == "pdf_too_large"
    source.write_bytes(b"%PDF-1.4\n" + b"x" * 5000)
    with pytest.raises(media_prepare.MediaError) as error:
        asyncio.run(media_prepare.shrink_pdf(source, target))
    assert error.value.code == "invalid_file_content"
    assert sorted(os.listdir(tmp_path)) == ["in.pdf", "small.pdf", "typed.pdf"]


@needs_gs
def test_a_pdf_that_lost_pages_is_refused(tmp_path, monkeypatch):
    """Ghostscript may leave out what it cannot read and still end well."""
    source = picture_pdf(tmp_path / "in.pdf", 2, 100)
    command = media_prepare.ghostscript
    monkeypatch.setattr(
        media_prepare,
        "ghostscript",
        lambda dpi: [command(dpi)[0], "-dLastPage=1", *command(dpi)[1:]],
    )
    with pytest.raises(media_prepare.MediaError) as error:
        asyncio.run(media_prepare.shrink_pdf(source, tmp_path / "out.pdf"))
    assert error.value.code == "invalid_file_content"
    assert os.listdir(tmp_path) == ["in.pdf"]
