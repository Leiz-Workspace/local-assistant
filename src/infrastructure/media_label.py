"""Paint the visible AI label into raw rgb24 frames before the FFmpeg mux (ADR-227 WP12).

Video and lip-sync backends write ``frames.rgb`` (exactly W*H*3*N bytes) into the private job
directory; this rewrites only the label rows of each frame in place, so a 327 MB clip is patched
with a few hundred KB of reads and writes. The backend then reports ``ai_label: true`` in its
details, which the review hook requires before an MP4 is kept.
"""

import os
import stat

from src.application.services.media_safety import label_rects, label_rows, paint_rgb24


def label_raw_frames(path, width, height, frames):
    """Paint the label into every frame of one host-written rgb24 file; return the frame count.

    The file must be a regular non-symlink file of exactly width*height*3*frames bytes; anything
    else raises ValueError and nothing is written.
    """
    if type(frames) is not int or frames < 1:
        raise ValueError("label_frames")
    rects = label_rects(width, height)
    top, bottom = label_rows(rects)
    frame_bytes = width * height * 3
    row_bytes = width * 3
    descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size != frame_bytes * frames:
            raise ValueError("label_file_size")
        # Rectangles shifted to the band of rows the label covers.
        band = tuple(
            ((x0, y0 - top, x1, y1 - top), color) for (x0, y0, x1, y1), color in rects
        )
        band_bytes = (bottom - top) * row_bytes
        for index in range(frames):
            offset = index * frame_bytes + top * row_bytes
            chunk = bytearray(os.pread(descriptor, band_bytes, offset))
            if len(chunk) != band_bytes:
                raise ValueError("label_short_read")
            paint_rgb24(chunk, width, bottom - top, band)
            if os.pwrite(descriptor, chunk, offset) != band_bytes:
                raise ValueError("label_short_write")
    finally:
        os.close(descriptor)
    return frames
