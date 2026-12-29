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
# Water, wind and rain swell over half a second. What stands this far above the half second around it
# (dB) is a click of the model, which raising a faint take would only bring out.
CLICK_OVER, AROUND_SECONDS = 4, 0.4
CLICK_WINDOW, CLICK_BANDS = 1024, 20
# How long a stretch of a calm scene is that is brought nearer to the level of the whole.
CALM_SECONDS = 1


def audible(samples, rate):
    """Return the samples without the rumble below hearing."""
    spectrum = np.fft.rfft(samples, axis=0)
    spectrum[: math.ceil(LOWEST * len(samples) / rate)] = 0
    return np.fft.irfft(spectrum, len(samples), axis=0)


def without_clicks(samples, rate):
    """Return one channel with every short burst brought down to what surrounds it.

    Each band of each 20 ms may stand ``CLICK_OVER`` above its own median nearby, so a wave that
    comes in keeps its shape.
    """
    size, hop = CLICK_WINDOW, CLICK_WINDOW // 4
    window = np.hanning(size + 1)[:-1]
    # Mirrored ends: beside silence the first and last wave would count as clicks.
    padded = np.pad(samples, (size, size + hop), mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(padded, size)[::hop]
    spectrum = np.fft.rfft(frames * window, axis=1)
    bins = spectrum.shape[1]
    starts = np.unique(np.geomspace(1, bins, CLICK_BANDS).astype(int) - 1)[:-1]
    level = np.sqrt(np.add.reduceat(np.abs(spectrum) ** 2, starts, axis=1)) + 1e-9
    near = round(AROUND_SECONDS * rate / hop)
    around = np.pad(level, ((near, near), (0, 0)), mode="edge")
    usual = np.stack(
        [
            np.median(around[place : place + 2 * near + 1], axis=0)
            for place in range(len(level))
        ]
    )
    gain = np.minimum(1, usual * 10 ** (CLICK_OVER / 20) / level)
    spectrum = spectrum * np.repeat(gain, np.diff([*starts, bins]), axis=1)
    total, weight = np.zeros(len(padded)), np.zeros(len(padded))
    for place, part in enumerate(np.fft.irfft(spectrum, size, axis=1) * window):
        total[place * hop : place * hop + size] += part
        weight[place * hop : place * hop + size] += window**2
    return (total / np.maximum(weight, 1e-3))[size : size + len(samples)]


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


def leveled(content, lengths=(), calm=False):
    """Return an s16 WAV at the usual level, or None when nothing can be heard in it.

    A take of two channels has its background apart (``layered``); ``lengths`` are the seconds of
    every shot of the clip. In a ``calm`` scene nothing makes a short sharp sound, so they go.
    """
    info = wav_info(content)
    if (info.format_tag, info.bits) != (PCM, 16):
        raise ValueError("wav_invalid")
    samples = np.asarray(samples_of(content, info), dtype=np.float64) / FULL
    samples = audible(samples.reshape(-1, info.channels), info.sample_rate)
    if info.channels == 2:
        samples = layered(samples, info.sample_rate, lengths)
    if calm:
        samples = without_clicks(samples[:, 0], info.sample_rate)[:, None]
        # The model falls almost silent between two waves, and nobody stops hearing the sea.
        seconds = len(samples) / info.sample_rate
        parts = max(1, round(seconds / CALM_SECONDS))
        samples = evened(samples, info.sample_rate, [seconds / parts] * parts)
    level = mean_level(samples)
    if level < FLOOR:
        return None
    # Knocks and cracks stay below the peak; only the last few samples in ten thousand are cut.
    loudest = float(np.quantile(np.abs(samples), 0.9998))
    samples *= min(LEVEL / level, PEAK / loudest, MOST_UP)
    pcm = np.round(np.clip(samples, -PEAK, PEAK) * (FULL - 1)).astype("<i2")
    return pcm16_wav(pcm.tobytes(), info.sample_rate, 1)
