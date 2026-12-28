"""Bring the sounds of a clip to one level (ADR-241)."""

import math

import numpy as np

from src.application.services.media_audio import PCM, pcm16_wav, samples_of, wav_info

FULL = 32768.0
# The mean level (RMS, full scale is 1) the sounds are brought to, and what no sample goes above.
LEVEL, PEAK = 0.079, 0.6
# A quiet scene stays quiet, and hiss is not made loud: no take is raised more than this (18 dB).
MOST_UP = 8
# Below this mean level (-66 dB) a take has no sound in it.
FLOOR = 0.0005
# How loud the unbroken background is beside what follows the picture.
BACKGROUND = 1.0
# How long the level takes to change from one shot to the next.
GLIDE_SECONDS = 0.25
# Nobody hears what is below this, yet it counts in the level of a take (Hz).
LOWEST = 40


def audible(samples, rate):
    """Return the samples without the rumble below hearing."""
    spectrum = np.fft.rfft(samples, axis=0)
    spectrum[: math.ceil(LOWEST * len(samples) / rate)] = 0
    return np.fft.irfft(spectrum, len(samples), axis=0)


def mean_level(samples):
    """Return the mean level (RMS) of the samples."""
    return float(np.sqrt(np.mean(samples**2)))


def evened(samples, rate, lengths):
    """Return the samples with every shot halfway nearer to the level of the whole.

    What is seen in two shots differs, so the sea may be loud in one and faint in the next. The gain
    glides from one shot to the next.
    """
    whole, start, times, gains = mean_level(samples), 0.0, [], []
    for length in lengths:
        end = start + length
        level = mean_level(samples[round(start * rate) : round(end * rate)])
        gain = min(MOST_UP, math.sqrt(whole / level)) if level > FLOOR else 1.0
        glide = min(GLIDE_SECONDS, length / 2)
        times += [start + glide, end]
        gains += [gain, gain]
        start = end
    places = np.arange(len(samples)) / rate
    return samples * np.interp(places, times, gains)[:, None]


def layered(samples, rate, lengths):
    """Return one channel of [what follows the picture, the background that never saw it].

    The background has no cuts, and it is laid under all shots at one level. What follows the
    picture changes at every cut, which nobody hears once the background goes on under it.
    """
    seen, unseen = samples[:, :1], samples[:, 1:]
    if mean_level(seen) < FLOOR:
        return unseen
    seen, level = evened(seen, rate, lengths), mean_level(unseen)
    if level < FLOOR:
        return seen
    return seen + unseen * min(MOST_UP, BACKGROUND * mean_level(seen) / level)


def leveled(content, lengths=()):
    """Return an s16 WAV at the usual level, or None when nothing can be heard in it.

    A take of two channels has its background apart (``layered``); ``lengths`` are the seconds of
    every shot of the clip.
    """
    info = wav_info(content)
    if (info.format_tag, info.bits) != (PCM, 16):
        raise ValueError("wav_invalid")
    samples = np.asarray(samples_of(content, info), dtype=np.float64) / FULL
    samples = audible(samples.reshape(-1, info.channels), info.sample_rate)
    if info.channels == 2:
        samples = layered(samples, info.sample_rate, lengths)
    level = mean_level(samples)
    if level < FLOOR:
        return None
    # Knocks and cracks stay below the peak; only the last few samples in ten thousand are cut.
    loudest = float(np.quantile(np.abs(samples), 0.9998))
    samples *= min(LEVEL / level, PEAK / loudest, MOST_UP)
    pcm = np.round(np.clip(samples, -PEAK, PEAK) * (FULL - 1)).astype("<i2")
    return pcm16_wav(pcm.tobytes(), info.sample_rate, 1)
