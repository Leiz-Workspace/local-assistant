"""Run one model-written program inside the code.run sandbox and frame its output files (ADR-209 §5.5).

Trusted but not a security boundary: the program runs in this same process and may tamper
with the collector. The host trusts nothing it receives; the namespace, seccomp, rlimits and
the host verifier are the boundary. This module never configures logging, so the only text
on stderr is the program's own output or its traceback.
"""

import json
import os
import runpy
import stat
import sys
import traceback

MAIN = "/work/main.py"
# ADR-222 §10: the host binds the office helper library here in the files layout only.
LIB = "/opt/aevra/lib"
OUT = "/work/out"
WORK = "/work"
IN = "/work/in"
# The name of a chart the program drew but never saved (ADR-230 §18).
CHART = "bieu-do"
MAX_OUT_ENTRIES = 64
MAX_OUTPUT_FILES = 4
MAX_OUTPUT_FILE_BYTES = 50 * 1024 * 1024
CHUNK = 1 << 16


def write_all(descriptor, data):
    """Write every byte or raise OSError."""
    view = memoryview(data)
    while view:
        count = os.write(descriptor, view)
        if count <= 0:
            raise OSError("short write")
        view = view[count:]


def read_regular(name):
    """Return the bytes of one regular file directly in OUT, or None to skip it."""
    path = os.path.join(OUT, name)
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_OUTPUT_FILE_BYTES:
        return None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
            or opened.st_size != info.st_size
        ):
            return None
        chunks, total = [], 0
        while total <= opened.st_size:
            chunk = os.read(descriptor, CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        return data if len(data) == opened.st_size else None
    except OSError:
        return None
    finally:
        os.close(descriptor)


def host_input(name, device):
    """True for an entry of OUT on another device: a host input bound there read-only (ADR-222)."""
    try:
        return os.lstat(os.path.join(OUT, name)).st_dev != device
    except OSError:
        return False


def collect(results, opened=None):
    """Frame at most MAX_OUTPUT_FILES regular files of OUT onto the results descriptor.

    Host inputs bound read-only into OUT (the files layout) are not outputs and not counted.
    ``opened`` (data layout) are the names of the inputs the program opened.
    """
    skipped = 0
    try:
        device = os.lstat(OUT).st_dev
        names = sorted(name for name in os.listdir(OUT) if not host_input(name, device))
    except OSError:
        names = []
    if len(names) > MAX_OUT_ENTRIES:
        skipped += len(names) - MAX_OUT_ENTRIES
        names = names[:MAX_OUT_ENTRIES]
    kept = 0
    for name in names:
        if kept >= MAX_OUTPUT_FILES:
            skipped += 1
            continue
        try:
            name.encode("utf-8")
        except UnicodeEncodeError:
            skipped += 1
            continue
        data = read_regular(name)
        if not data:
            skipped += 1
            continue
        header = json.dumps({"name": name, "size": len(data)})
        write_all(results, header.encode("ascii") + b"\n")
        write_all(results, data)
        kept += 1
    end = {"end": True, "skipped": skipped}
    if opened is not None:
        end["opened"] = sorted(tuple(opened))
    write_all(results, json.dumps(end).encode() + b"\n")


def link_inputs():
    """Let the program open an input by its plain name in the data layout's working directory."""
    for name in os.listdir(IN):
        try:
            os.symlink(os.path.join(IN, name), os.path.join(WORK, name))
        except OSError:
            continue


def watched_inputs():
    """A set that gets the name of every input the program opens, by any path or library."""
    opened, names = set(), frozenset(os.listdir(IN))

    def heard(event, args):
        """Note one ``open`` audit event; it must never stop the program."""
        if event != "open":
            return
        try:
            path = os.fsdecode(args[0])
            if os.path.basename(path) in names:
                folder, name = os.path.split(os.path.realpath(path))
                if folder == IN:
                    opened.add(name)
        except Exception:
            return

    sys.addaudithook(heard)
    return opened


def keep_work_files():
    """Move files the program saved by plain name from its working directory to OUT."""
    device = os.lstat(OUT).st_dev
    for name in sorted(os.listdir(WORK))[:MAX_OUT_ENTRIES]:
        path, target = os.path.join(WORK, name), os.path.join(OUT, name)
        info = os.lstat(path)
        # The program itself is a read-only mount on another device.
        if not stat.S_ISREG(info.st_mode) or info.st_dev != device:
            continue
        if not os.path.lexists(target):
            os.rename(path, target)


def shows_value(text, value):
    """Whether a label ("1.200", "95%", "160 triệu") shows this value, in either notation."""
    digits = "".join(char for char in text if char.isdigit() or char in ".,-")
    for number in (digits.replace(",", ""), digits.replace(".", "").replace(",", ".")):
        try:
            if abs(float(number) - value) <= max(0.51, abs(value) * 0.006):
                return True
        except ValueError:
            continue
    return False


def is_astray(text):
    """A bare number set far from its own anchor: a data value used as an offset in points.

    Seen as extra axis numbers drawn over the title. A label with an arrow is meant to be far.
    """
    if getattr(text, "arrow_patch", None) is not None or not hasattr(text, "xyann"):
        return False
    if text.anncoords not in ("offset points", "offset pixels"):
        return False
    shown = text.get_text().strip()
    return (
        bool(shown)
        and not shown.strip("0123456789.,-")
        and max(abs(float(part)) for part in text.xyann) > 60
    )


def tidy_axes(axes, renderer):
    """Put value labels over their own bars or points and keep them inside the axes.

    Programs often place the labels by row number, so they stand on the wrong bars. Only a
    chart with one series is touched, and only when its labels are exactly that series'
    values in order; the values themselves never change.
    """
    from matplotlib.ticker import AutoLocator, MaxNLocator

    bars = [box for box in axes.containers if getattr(box, "patches", None)]
    sideways = bool(bars) and getattr(bars[0], "orientation", None) == "horizontal"
    points = []
    if len(bars) == 1 and not axes.lines:
        for bar in bars[0].patches:
            middle = (
                bar.get_x() + bar.get_width() / 2,
                bar.get_y() + bar.get_height() / 2,
            )
            points.append(
                (middle[1], bar.get_width())
                if sideways
                else (middle[0], bar.get_height())
            )
    elif len(axes.lines) == 1 and not bars:
        points = [(float(x), float(y)) for x, y in axes.lines[0].get_xydata()]
    if not points:
        return
    for text in list(axes.texts):
        if is_astray(text):
            text.remove()
    labels = [
        text
        for text in axes.texts
        if text.get_transform() == axes.transData and text.get_text().strip()
    ]
    if len(labels) == len(points) and all(
        shows_value(text.get_text(), value) for text, (_, value) in zip(labels, points)
    ):
        for text, (place, _) in zip(labels, points):
            if sideways:
                text.set_y(place)
            else:
                text.set_x(place)
    if axes.lines:
        quietly(lambda: place_line_labels(axes, points, renderer))
    whole = all(place == int(place) for place, _ in points)
    if (
        whole
        and not sideways
        and isinstance(axes.xaxis.get_major_locator(), AutoLocator)
    ):
        axes.xaxis.set_major_locator(MaxNLocator(integer=True))
    # A label that sticks out would cover the title.
    box = axes.get_window_extent(renderer)
    tops = [text.get_window_extent(renderer).y1 for text in axes.texts]
    if tops and box.height and max(tops) > box.y1 and axes.get_yscale() == "linear":
        low, high = axes.get_ylim()
        if not sideways and high > low:
            over = (max(tops) - box.y1) / box.height
            axes.set_ylim(low, high + (high - low) * min(over + 0.08, 0.4))


def place_line_labels(axes, points, renderer):
    """Stand the value labels of a single line clear of its points.

    Above the point, or below it at a low point between two higher ones when there is room.
    A white edge keeps a label readable where the line passes behind it.
    """
    from matplotlib.patheffects import withStroke
    from matplotlib.transforms import ScaledTranslation

    labels = [text for text in axes.texts if text.get_text().strip()]
    if len(labels) != len(points) or not all(
        shows_value(text.get_text(), value) for text, (_, value) in zip(labels, points)
    ):
        return
    if any(getattr(text, "arrow_patch", None) is not None for text in labels):
        return
    values = [value for _, value in points]
    gap = axes.lines[0].get_markersize() / 2 + 4
    floor = axes.get_window_extent(renderer).y0
    pixels = axes.figure.dpi / 72
    for index, (text, (x, y)) in enumerate(zip(labels, points)):
        low = (
            0 < index < len(points) - 1
            and values[index - 1] > y
            and values[index + 1] > y
        )
        height = text.get_window_extent(renderer).height
        spot = axes.transData.transform((x, y))[1]
        low = low and spot - gap * pixels - height > floor
        offset = -gap if low else gap
        text.set_horizontalalignment("center")
        text.set_verticalalignment("top" if low else "bottom")
        text.set_path_effects([withStroke(linewidth=3, foreground="white")])
        if hasattr(text, "xyann"):
            text.xy, text.xycoords = (x, y), "data"
            text.set_anncoords("offset points")
            text.xyann = (0, offset)
        else:
            text.set_position((x, y))
            text.set_transform(
                axes.transData
                + ScaledTranslation(0, offset / 72, axes.figure.dpi_scale_trans)
            )


def tidy_figure(figure):
    """Tidy every axes of a figure; a chart this cannot read stays as the program drew it."""
    renderer = figure.canvas.get_renderer()
    for axes in figure.axes:
        quietly(lambda axes=axes: tidy_axes(axes, renderer))


class ChartHook:
    """Tidies figures as the program saves them; nothing is imported unless it draws."""

    def find_spec(self, name, path=None, target=None):
        """Wrap ``Figure.savefig`` right after matplotlib.figure loads."""
        if name != "matplotlib.figure":
            return None
        sys.meta_path.remove(self)
        import importlib.util

        spec = importlib.util.find_spec(name)
        load = spec.loader.exec_module

        def exec_module(module):
            load(module)
            save = module.Figure.savefig

            def savefig(figure, *args, **options):
                quietly(lambda: tidy_figure(figure))
                return save(figure, *args, **options)

            module.Figure.savefig = savefig

        spec.loader.exec_module = exec_module
        return spec


def keep_figures():
    """Save the figures still open when a program drew charts and saved no file at all."""
    pyplot = sys.modules.get("matplotlib.pyplot")
    if pyplot is None or os.listdir(OUT):
        return
    for position, number in enumerate(pyplot.get_fignums()[:MAX_OUTPUT_FILES], start=1):
        name = CHART if position == 1 else f"{CHART}-{position}"
        pyplot.figure(number).savefig(
            os.path.join(OUT, name + ".png"), dpi=150, bbox_inches="tight"
        )


def quietly(step):
    """Run one convenience step; a failure never changes the program's own result."""
    try:
        step()
    except BaseException:
        pass


def main(argv):
    """Run the program, then collect its output files; return the worker exit code."""
    os.umask(0o077)
    if len(argv) != 3 or argv[1] != "--results-fd":
        return 4
    try:
        results = int(argv[2])
    except ValueError:
        return 4
    try:
        # Line-buffered, so output printed before a timeout or a kill still reaches the host.
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    if os.path.isdir(LIB):
        sys.path.append(LIB)
    # The files layout starts in OUT and already has its inputs and outputs there.
    data_layout = os.getcwd() == WORK
    opened = None
    if data_layout:
        quietly(link_inputs)
        try:
            opened = watched_inputs()
        except OSError:
            pass
        sys.meta_path.insert(0, ChartHook())
    status = 0
    try:
        try:
            runpy.run_path(MAIN, run_name="__main__")
        except SystemExit as error:
            if error.code not in (None, 0):
                status = 1
                if isinstance(error.code, str):
                    print(error.code, file=sys.stderr)
        except MemoryError:
            status = 3
            print("MemoryError", file=sys.stderr)
        except BaseException as error:
            status = 1
            # Start the traceback at the program's own frame, past runpy and this worker.
            frame = error.__traceback__
            while frame is not None and frame.tb_frame.f_code.co_filename != MAIN:
                frame = frame.tb_next
            traceback.print_exception(type(error), error, frame, limit=8)
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except BaseException:
            pass
        if data_layout:
            quietly(keep_work_files)
            if status == 0:
                quietly(keep_figures)
        try:
            collect(results, opened)
        except BaseException:
            pass
    return status


if __name__ == "__main__":
    code = main(sys.argv)
    # Skip interpreter teardown: the program may have left threads or handlers behind.
    os._exit(code)
