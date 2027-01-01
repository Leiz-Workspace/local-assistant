"""Measure how many people one machine serves at once (ADR-258).

Made people chat with an Aevra app for some minutes per step: a message, the whole answer, a
pause to think, the next message. Without ``--app`` the script starts its own app from this
checkout, on its own port, with its own state folder and people, and removes them at the end;
with ``--app`` it uses a trial app that runs already. Never point it at the live app.

    uv run --no-sync python -m benchmarks.load_many_people --stop-file FILE --out report.json
    uv run --no-sync python -m benchmarks.load_many_people --stop-file FILE --out report.json \
        --app http://127.0.0.1:7199 --tokens TOKENS --app-log APP.log
    uv run --no-sync python -m benchmarks.load_many_people --dry --people 1,4 --minutes 0.1

The live app and the measured app share one CORE but not one booking of its memory
(apps/harness/core_pool.py), so a real message beside the run could be broken. Therefore the run
takes the measurement lock, begins only when CORE is idle, and ends at once when the stop file
appears or the live app calls the model. ``--dry`` answers with a made CORE and needs no card.
The app must have "Cho Aevra ra mạng" off: the search engines are not part of this test.
The report holds counts, times and codes, never a message or an answer.
"""

import argparse
import asyncio
import contextlib
import hashlib
import io
import json
import math
import os
import random
import re
import secrets
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path
from urllib.parse import quote

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from PIL import Image, ImageDraw, ImageFont

from apps.api.runtime.presets import CONTEXT_SIZE
from benchmarks.gpu_measurement_lock import MeasurementLock, MeasurementLockRefused

ROOT = Path(__file__).resolve().parents[1]
API = "/api/v1/harness"
CORE = "http://127.0.0.1:8080"
LIVE_PORT = 7090
LIVE_LOG = ["journalctl", "--user", "--quiet", "--unit", "aevra-app-*"]
LIVE_LOG += ["--output", "cat", "--grep", "core_request_sealed"]
# So long the live app must have been left alone before the run begins.
QUIET_SECONDS = 300
WATCH_SECONDS = 5
# An agent turn may take 480 s, after 300 s in the line.
MESSAGE_SECONDS = 800
FIRST_WORD_SECONDS = 15
SCAN_PAGES = 4
KINDS = {"short": 0.60, "file": 0.25, "thinking": 0.10, "scan": 0.05}
SHORT = (
    "Viết giúp mình lời nhắn mời cả tổ đi ăn trưa thứ Sáu.",
    "Giải thích ngắn gọn lạm phát là gì.",
    "Dịch sang tiếng Anh: Cuộc họp dời sang chiều mai.",
    "Gợi ý ba món canh dễ nấu cho mùa hè.",
    "Sửa lỗi chính tả: Hôm lay trời lắng đẹp.",
    "Vì sao lá cây đổi màu vào mùa thu?",
    "Đặt năm tên cho một quán cà phê nhỏ gần trường học.",
    "Viết một câu cảm ơn khách hàng đã mua hàng lần đầu.",
    "Nêu ba cách để ngủ ngon hơn.",
    "Khác nhau giữa bảo hành và bảo trì là gì?",
)
THINKING = (
    "Có 3 máy, mỗi máy làm 40 sản phẩm một giờ, một máy hỏng nửa buổi sáng 4 giờ. "
    "Cả ngày 8 giờ làm được bao nhiêu sản phẩm?",
    "Lan, Minh, Hà trực ba ngày thứ Hai, thứ Ba, thứ Tư. Lan không trực thứ Hai, Hà trực sau "
    "Minh. Ai trực ngày nào?",
    "So sánh trả góp 12 tháng mỗi tháng 1.150.000 đồng với trả ngay 12.900.000 đồng.",
)
EVENTS = ("core_room_waited", "core_room_short", "core_room_broken")
EVENTS += ("core_room_uncounted", "request_intent_failed")


class Stopped(Exception):
    """Somebody else needs the model; the message is the reason."""


def price_list(chance):
    """(name, text, question) of a made text file; no two are alike."""
    rows = [
        f"Mặt hàng {n:03d}\t{chance.randrange(5, 900)}.000 đồng\tcòn {chance.randrange(99)}"
        for n in range(1, 81)
    ]
    question = f"Mặt hàng {chance.randrange(1, 81):03d} giá bao nhiêu và còn mấy cái?"
    return f"bang-gia-{chance.randrange(10**6)}.txt", "\n".join(rows), question


def scan(chance, pages=SCAN_PAGES):
    """A PDF that holds only pictures of typed pages, as a scanner makes it."""
    font = ImageFont.load_default(size=26)
    pictures = []
    for page in range(1, pages + 1):
        picture = Image.new("L", (1240, 1754), 255)
        draw = ImageDraw.Draw(picture)
        for line in range(36):
            text = f"{page}.{line + 1} Hoa don {chance.randrange(10**6):06d}: "
            text += (
                f"{chance.randrange(10, 9999)}.000 dong, giao ngay {line % 28 + 1}/11"
            )
            draw.text((110, 110 + line * 42), text, font=font, fill=20)
        pictures.append(picture)
    data = io.BytesIO()
    pictures[0].save(data, "PDF", save_all=True, append_images=pictures[1:])
    return data.getvalue()


async def frames(response):
    """(event, data) of each frame of a chat stream."""
    event = None
    async for line in response.aiter_lines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            yield event, line[5:].strip()
            event = None


async def answer(client, body):
    """Send one message; its times, its place in the line, and the code when it failed."""
    started = time.monotonic()
    row = dict(first=None, whole=None, ahead=0, code=None)
    text, done = "", False
    try:
        async with asyncio.timeout(MESSAGE_SECONDS):
            async with client.stream("POST", API + "/chat/stream", json=body) as reply:
                if reply.status_code != 200:
                    row["code"] = code_of(await reply.aread(), reply.status_code)
                    return row, ""
                async for event, data in frames(reply):
                    if data == "[DONE]":
                        done = True
                        break
                    value = json.loads(data)
                    if event == "error":
                        row["code"] = str(value.get("code"))[:64]
                        return row, ""
                    if event == "status" and value.get("state") == "queued":
                        row["ahead"] = row["ahead"] or value.get("ahead", 0)
                    for choice in value.get("choices") or () if event is None else ():
                        if piece := (choice.get("delta") or {}).get("content"):
                            text += piece
                            if row["first"] is None:
                                row["first"] = time.monotonic() - started
    except TimeoutError:
        row["code"] = "no_answer_in_time"
    except (httpx.HTTPError, ValueError) as error:
        row["code"] = type(error).__name__
    else:
        if not done or not text.strip():
            row["code"] = "stream_ended_early"
    row["whole"] = time.monotonic() - started
    return row, text


def code_of(content, status):
    """The app's own code of a refused request."""
    try:
        return str(json.loads(content)["detail"]["code"])[:64]
    except (ValueError, KeyError, TypeError):
        return f"http_{status}"


async def send_scan(client, chance):
    """Upload a made scan; (the attachment of the message, None) or (None, the code)."""
    name = f"ban-quet-{chance.randrange(10**6)}.pdf"
    # Drawing the pages must not hold up the clocks of the others.
    data = await asyncio.to_thread(scan, random.Random(chance.random()))
    # As the page sends it: the reply does not wait until the scanned pages are read.
    headers = {
        "content-type": "application/pdf",
        "x-aevra-filename": quote(name),
        "x-aevra-pages": "background",
    }
    try:
        reply = await client.post(
            API + "/attachments/extract",
            content=data,
            headers=headers,
            timeout=MESSAGE_SECONDS,
        )
        if reply.status_code != 200:
            return None, code_of(reply.content, reply.status_code)
        kept = reply.json()
        file = dict(name=name, content=kept["content"][:60000] or "(trống)")
        return {**file, "file_id": kept.get("file_id")}, None
    except (httpx.HTTPError, ValueError, KeyError) as error:
        return None, type(error).__name__


async def person(client, chance, ends, think, guard, rows):
    """One made person: message, answer, pause, again until the step is over."""
    history = []
    # Not everybody writes in the same second.
    await asyncio.sleep(chance.uniform(0, think[0]))
    while time.monotonic() < ends:
        guard.check()
        kind = chance.choices(list(KINDS), list(KINDS.values()))[0]
        body, text = {"preset": "fast"}, chance.choice(SHORT)
        upload = None
        if kind == "file":
            name, content, text = price_list(chance)
            body["attachments"] = [{"name": name, "content": content}]
        elif kind == "thinking":
            text = chance.choice(THINKING)
            body["preset"] = chance.choice(["balanced", "deep"])
        elif kind == "scan":
            text = "Tổng số hóa đơn trong bản quét này là bao nhiêu?"
            started = time.monotonic()
            file, code = await send_scan(client, chance)
            upload = time.monotonic() - started
            if file is None:
                rows.append(dict(kind=kind, code=code, upload=upload))
                continue
            body["attachments"] = [file]
        guard.check()
        body["messages"] = [*history[-6:], {"role": "user", "content": text}]
        row, reply = await answer(client, body)
        rows.append({**row, "kind": kind, "upload": upload})
        if row["code"] is None:
            history += [body["messages"][-1], {"role": "assistant", "content": reply}]
        await asyncio.sleep(chance.uniform(*think))


def spread(values):
    """The middle and the 95th percentile, in seconds."""
    values = sorted(value for value in values if value is not None)
    if not values:
        return None
    last = values[math.ceil(0.95 * len(values)) - 1]
    return dict(p50=round(statistics.median(values), 2), p95=round(last, 2))


def log_counts(text, seconds):
    """What the log of the app says about a step: output of all model calls, waits, alarms."""
    output = sum(int(n) for n in re.findall(r"_timings .*?predicted_n=(\d+)", text))
    waits = [int(n) / 1000 for n in re.findall(r"core_room_waited ms=(\d+)", text)]
    return dict(
        output_tokens_per_second=round(output / seconds, 1),
        room_wait_seconds=spread(waits),
        **{event: len(re.findall(rf"\b{event}\b", text)) for event in EVENTS},
    )


def summary(people, seconds, rows):
    """One step of the report; "serves" is the bar of ADR-258."""
    done = [row for row in rows if row["code"] is None]
    first = spread(row["first"] for row in done)
    return dict(
        people=people,
        seconds=round(seconds, 1),
        messages=len(rows),
        messages_per_minute=round(len(done) / seconds * 60, 2),
        failed=dict(Counter(row["code"] for row in rows if row["code"] is not None)),
        kinds=dict(Counter(row["kind"] for row in rows)),
        first_word_seconds=first,
        first_word_by_kind={
            kind: spread(row["first"] for row in done if row["kind"] == kind)
            for kind in sorted({row["kind"] for row in done})
        },
        whole_answer_seconds=spread(row["whole"] for row in done),
        upload_seconds=spread(row.get("upload") for row in rows),
        waited_in_line=sum(row["ahead"] > 0 for row in done),
        most_ahead=max((row["ahead"] for row in done), default=0),
        serves=bool(done)
        and len(done) == len(rows)
        and first["p95"] <= FIRST_WORD_SECONDS,
    )


class Guard:
    """End the run for whoever needs the model: the stop file, or a person in the live app."""

    def __init__(self, stop_file=None, live_log=None):
        self.stop_file, self.live_log = stop_file, live_log

    def check(self):
        """Look at the stop file; called before every request."""
        if self.stop_file is not None and self.stop_file.exists():
            raise Stopped("stop_file")

    async def begin(self):
        """Refuse to start beside a person or another program."""
        self.check()
        if self.live_log is None:
            return
        found = await asyncio.to_thread(
            subprocess.run,
            [*self.live_log, "--since", f"@{int(time.time()) - QUIET_SECONDS}"],
            capture_output=True,
            text=True,
        )
        # journalctl answers 1 when it found nothing.
        if found.stdout.strip():
            raise Stopped("live_app_in_use")
        if found.returncode not in (0, 1) or found.stderr.strip():
            raise Stopped("live_app_unknown")

    async def watch(self):
        """Raise Stopped as soon as the live app calls the model or the stop file is there."""
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._stop_file())
            if self.live_log is not None:
                tasks.create_task(self._live_app())

    async def _stop_file(self):
        while True:
            self.check()
            await asyncio.sleep(1)

    async def _live_app(self):
        process = await asyncio.create_subprocess_exec(
            *self.live_log,
            "--follow",
            "--lines=0",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            line = await process.stdout.readline()
            raise Stopped("live_app_in_use" if line else "live_app_unknown")
        finally:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def core_is_idle():
    """Raise Stopped when some place of CORE is busy before the run."""
    async with httpx.AsyncClient(base_url=CORE, timeout=5, trust_env=False) as client:
        try:
            slots = (await client.get("/slots")).raise_for_status().json()
        except (httpx.HTTPError, ValueError):
            raise Stopped("core_unavailable") from None
    if any(slot["is_processing"] for slot in slots):
        raise Stopped("core_in_use")
    return len(slots)


def machine(pid):
    """Free video memory, free RAM, and the memory and CPU seconds of the app; None is unknown."""
    values = dict(vram_free_mib=None, ram_free_mib=None, app_mib=None, app_cpu=None)
    with contextlib.suppress(OSError, ValueError, IndexError):
        command = ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader"]
        shown = subprocess.run([*command, "-i", "0"], capture_output=True, text=True)
        values["vram_free_mib"] = int(shown.stdout.split()[0])
    with contextlib.suppress(OSError, AttributeError):
        text = Path("/proc/meminfo").read_text()
        found = re.search(r"MemAvailable:\s+(\d+)", text)
        values["ram_free_mib"] = int(found[1]) // 1024
    if pid is not None:
        with contextlib.suppress(OSError, AttributeError, IndexError):
            text = Path(f"/proc/{pid}/status").read_text()
            values["app_mib"] = int(re.search(r"VmRSS:\s+(\d+)", text)[1]) // 1024
            times = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            values["app_cpu"] = sum(map(int, times[11:13])) / os.sysconf("SC_CLK_TCK")
    return values


async def internet(app, off=False):
    """Turn the web search of the app off, or refuse an app that has it on.

    The questions of made people must not reach the search engines that real people need.
    """
    headers = {"authorization": "Bearer " + app["tokens"][0]}
    address = app["url"].rstrip("/") + API + "/settings"
    async with httpx.AsyncClient(headers=headers, trust_env=False) as client:
        try:
            if off:
                await client.put(address, json={"internet": False})
            reply = await client.get(address)
            if reply.raise_for_status().json()["internet"] is not False:
                raise Stopped("the_app_must_have_internet_off")
        except (httpx.HTTPError, ValueError, KeyError):
            raise Stopped("app_unavailable") from None


async def step(app, people, args, guard, chance):
    """Let ``people`` made people chat for the time of one step; its part of the report."""
    rows, seen = [], []
    log_start = app["log"].stat().st_size if app["log"] else 0
    started = time.monotonic()
    think = args.think

    async def look():
        while True:
            seen.append(await asyncio.to_thread(machine, app["pid"]))
            await asyncio.sleep(WATCH_SECONDS)

    async with contextlib.AsyncExitStack() as stack, asyncio.TaskGroup() as tasks:
        watching = [tasks.create_task(guard.watch()), tasks.create_task(look())]
        chatting = []
        for number in range(people):
            client = await stack.enter_async_context(
                httpx.AsyncClient(
                    base_url=app["url"],
                    headers={"authorization": "Bearer " + app["tokens"][number]},
                    timeout=httpx.Timeout(MESSAGE_SECONDS, connect=5),
                    trust_env=False,
                )
            )
            own = random.Random(chance.random())
            ends = started + args.minutes * 60
            chatting.append(
                tasks.create_task(person(client, own, ends, think, guard, rows))
            )
        await asyncio.wait(chatting)
        for task in watching:
            task.cancel()
    seconds = time.monotonic() - started
    result = summary(people, seconds, rows)
    if app["log"]:
        with app["log"].open("rb") as file:
            file.seek(log_start)
            text = file.read().decode("utf-8", "replace")
        result["app_log"] = log_counts(text, seconds)
    for name, least in (
        ("vram_free_mib", min),
        ("ram_free_mib", min),
        ("app_mib", max),
    ):
        known = [row[name] for row in seen if row[name] is not None]
        result[f"{'most' if least is max else 'least'}_{name}"] = (
            least(known) if known else None
        )
    used = [row["app_cpu"] for row in seen if row["app_cpu"] is not None]
    result["app_cpu_share"] = (
        round((used[-1] - used[0]) / seconds, 2) if len(used) > 1 else None
    )
    return result


def free_port():
    """A loopback port nobody uses now."""
    with socket.socket() as found:
        found.bind(("127.0.0.1", 0))
        return found.getsockname()[1]


@contextlib.asynccontextmanager
async def own_app(folder, people, core):
    """Start the app of this checkout with made people and an empty state; stop it at the end."""
    tokens = [secrets.token_urlsafe(48) for _ in range(people)]
    rows = [
        dict(id=str(uuid.uuid4()), token_sha256=hashlib.sha256(t.encode()).hexdigest())
        for t in tokens
    ]
    auth, log = folder / "principals.json", folder / "app.log"
    auth.touch(0o600)
    auth.write_text(json.dumps({"principals": rows}))
    for name in ("state", "spool"):
        (folder / name).mkdir(0o700)
    port = free_port()
    environ = dict(
        HOME=str(Path.home()),
        PATH="/usr/bin:/bin",
        LANG="C.UTF-8",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH=str(ROOT),
        AEVRA_PROFILE="core",
        AEVRA_MODEL_BASE_URL=core,
        ASSISTANT_AUTH_FILE=str(auth),
        ASSISTANT_HARNESS_STATE_DIR=str(folder / "state"),
        ASSISTANT_ATTACHMENTS_SPOOL_DIR=str(folder / "spool"),
        WEB_CONCURRENCY="1",
    )
    with log.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "apps.cli.main", "serve", "--port", str(port)],
            cwd=ROOT,
            env=environ,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
            for _ in range(240):
                with contextlib.suppress(httpx.HTTPError):
                    if (await client.get("/healthz")).status_code == 200:
                        break
                if process.poll() is not None:
                    raise Stopped("app_did_not_start")
                await asyncio.sleep(0.5)
            else:
                raise Stopped("app_did_not_start")
        app = dict(url=url, tokens=tokens, log=log, pid=process.pid)
        await internet(app, off=True)
        yield app
    finally:
        process.terminate()
        try:
            await asyncio.to_thread(process.wait, 60)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def example(schema):
    """The smallest value a schema allows, for the made CORE."""
    if "enum" in schema:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    for word in ("anyOf", "oneOf"):
        if word in schema:
            return example(schema[word][0])
    kind = schema.get("type")
    kind = kind[0] if isinstance(kind, list) else kind
    if kind == "object":
        return {
            name: example(part) for name, part in schema.get("properties", {}).items()
        }
    if kind == "array":
        least = schema.get("minItems", 0)
        return [example(schema["items"])] * least if least else []
    if kind == "string":
        return "x" * max(1, schema.get("minLength", 1))
    if kind in ("integer", "number"):
        return schema.get("minimum", 0)
    return False if kind == "boolean" else None


class MadeCore:
    """A made CORE for ``--dry``: no model, but the places and the one memory of the real one."""

    def __init__(self, places=4, memory=CONTEXT_SIZE, speed=4000):
        self.places, self.memory, self.speed = places, memory, speed
        self.running, self.full = {}, 0
        self.most_tokens = self.most_calls = 0
        self.api = FastAPI()
        self.api.get("/v1/models")(self.models)
        self.api.get("/slots")(self.slots)
        self.api.post("/apply-template")(self.template)
        self.api.post("/tokenize")(self.tokenize)
        self.api.post("/v1/chat/completions/input_tokens")(self.count)
        self.api.post("/v1/chat/completions")(self.chat)

    async def models(self):
        """The one model, which sees pictures."""
        looks = dict(input_modalities=["text", "image"], output_modalities=["text"])
        return {"data": [{"id": "qwen3.5-9b-core", "architecture": looks}]}

    async def slots(self):
        """Which places are busy."""
        busy = len(self.running)
        return [{"id": n, "is_processing": n < busy} for n in range(self.places)]

    @staticmethod
    def tokens(body):
        """About as many tokens as the real one would count; 2,750 for a picture."""
        pictures = 0

        def text(value):
            nonlocal pictures
            if isinstance(value, dict):
                if value.get("type") == "image_url":
                    pictures += 1
                    return ""
                return "".join(text(item) for item in value.values())
            if isinstance(value, list):
                return "".join(text(item) for item in value)
            return str(value)

        length = len(text([body.get("messages"), body.get("tools")]))
        return length // 3 + 2750 * pictures

    async def template(self, request: Request):
        """The messages as one text."""
        body = await request.json()
        return {"prompt": json.dumps(body["messages"], ensure_ascii=False)}

    async def tokenize(self, request: Request):
        """A list as long as the text has tokens."""
        return {"tokens": [0] * (len((await request.json())["content"]) // 3)}

    async def count(self, request: Request):
        """The tokens of a chat request."""
        return {"input_tokens": self.tokens(await request.json())}

    async def chat(self, request: Request):
        """Answer after a while; when the memory is full, end every running call as the real one."""
        body = await request.json()
        prompt, most = self.tokens(body), body.get("max_tokens", self.memory)
        call, ended = object(), asyncio.Event()
        self.running[call] = (min(self.memory, prompt + most), ended)
        held = sum(tokens for tokens, _ in self.running.values())
        self.most_tokens = max(self.most_tokens, held)
        self.most_calls = max(self.most_calls, len(self.running))
        if held > self.memory:
            self.full += 1
            for _, other in self.running.values():
                other.set()
        shape = body.get("response_format", {}).get("json_schema", {}).get("schema")
        text = "Đây là câu trả lời mẫu, đủ dài để giống một câu trả lời thật. " * 5
        if shape is not None:
            text = json.dumps(example(shape), ensure_ascii=False)
        output = min(most, 200)
        usage = dict(prompt_tokens=prompt, completion_tokens=output)
        usage["total_tokens"] = prompt + output
        try:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout((prompt / 10 + output) / self.speed):
                    await ended.wait()
        finally:
            del self.running[call]
        if ended.is_set():
            error = dict(code=500, message="Context size has been exceeded.")
            return JSONResponse({"error": error}, 500)
        timings = dict(prompt_n=prompt, cache_n=0, prompt_ms=1.0, predicted_n=output)
        if not body.get("stream"):
            message = dict(role="assistant", content=text)
            choice = dict(index=0, finish_reason="stop", message=message)
            return dict(
                model=body["model"], choices=[choice], usage=usage, timings=timings
            )
        parts = [
            dict(choices=[dict(index=0, delta=dict(content=text), finish_reason=None)]),
            dict(choices=[dict(index=0, delta={}, finish_reason="stop")]),
            dict(choices=[], usage=usage, timings=timings),
        ]
        lines = [f"data: {json.dumps(part)}\n\n" for part in parts]
        return StreamingResponse(
            iter([*lines, "data: [DONE]\n\n"]), media_type="text/event-stream"
        )

    @contextlib.asynccontextmanager
    async def served(self):
        """Its address, while it runs in this process."""
        port = free_port()
        server = uvicorn.Server(
            uvicorn.Config(
                self.api,
                host="127.0.0.1",
                port=port,
                log_level="error",
                access_log=False,
            )
        )
        # The signals stay with the script.
        server.capture_signals = contextlib.nullcontext
        running = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            await running


def arguments(argv):
    """Read the command line."""
    numbers = lambda text: [float(part) for part in text.split(",")]  # noqa: E731
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument(
        "--people",
        type=lambda text: [int(n) for n in text.split(",")],
        default="1,2,4,8,16",
    )
    parser.add_argument("--minutes", type=float, default=3, help="for each step")
    parser.add_argument(
        "--think", type=numbers, default="20,40", help="seconds, from,to"
    )
    parser.add_argument("--seed", type=int, default=9)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--stop-file", type=Path, help="end when this file exists")
    parser.add_argument("--app", help="the address of a trial app that runs already")
    parser.add_argument("--tokens", type=Path, help="its tokens, one person a line")
    parser.add_argument("--app-log", type=Path)
    parser.add_argument("--dry", action="store_true", help="a made CORE, no card")
    args = parser.parse_args(argv)
    if len(args.think) != 2 or not 0 <= args.think[0] <= args.think[1]:
        parser.error("--think wants two numbers, the smaller first")
    if min(args.people) < 1 or args.minutes <= 0:
        parser.error("--people and --minutes must be positive")
    if not args.dry and args.stop_file is None:
        parser.error("--stop-file is needed with the real model")
    if args.app is not None:
        address = httpx.URL(args.app)
        if address.host not in ("127.0.0.1", "localhost") or address.port in (
            None,
            LIVE_PORT,
        ):
            parser.error(
                "--app must be a trial app on this machine, never the live one"
            )
        if args.tokens is None or args.dry:
            parser.error("--app wants --tokens and the real model")
    return args


async def measure(args, guard, report):
    """Run all steps against the chosen app; the report grows as they end."""
    async with contextlib.AsyncExitStack() as stack:
        core = CORE
        if args.dry:
            made = MadeCore()
            core = await stack.enter_async_context(made.served())
        if args.app is not None:
            tokens = args.tokens.read_text(encoding="utf-8").split()
            if len(tokens) < max(args.people):
                # One token is one person to the app, which gives him at most three places.
                raise Stopped("a_token_for_each_person_is_needed")
            app = dict(url=args.app, tokens=tokens, log=args.app_log, pid=None)
            await internet(app)
        else:
            folder = stack.enter_context(
                tempfile.TemporaryDirectory(prefix="aevra-load-")
            )
            app = await stack.enter_async_context(
                own_app(Path(folder), max(args.people), core)
            )
        chance = random.Random(args.seed)
        for people in args.people:
            report["steps"].append(await step(app, people, args, guard, chance))
            print(json.dumps(report["steps"][-1], ensure_ascii=False), flush=True)
        if args.dry:
            report["made_core"] = dict(
                most_tokens=made.most_tokens, most_calls=made.most_calls, full=made.full
            )


def reason(error):
    """Why a run stopped, out of the groups the tasks wrapped it in; None for another error."""
    if isinstance(error, BaseExceptionGroup):
        return next(filter(None, map(reason, error.exceptions)), None)
    if isinstance(error, MeasurementLockRefused):
        return error.code
    return str(error) if isinstance(error, Stopped) else None


async def main(argv=None):
    """0 when all steps ran, 3 when somebody else needed the model."""
    args = arguments(argv)
    report = dict(dry=args.dry, seed=args.seed, minutes=args.minutes, steps=[])
    report["think_seconds"], report["mix"] = args.think, KINDS
    guard = Guard(args.stop_file, None if args.dry else LIVE_LOG)
    lock = contextlib.nullcontext()
    if not args.dry:
        lock = MeasurementLock(
            "core",
            owner="load-many-people",
            purpose="ADR-258 load test with made people",
            expected_seconds=len(args.people) * (args.minutes * 60 + MESSAGE_SECONDS),
        )
    try:
        guard.check()
        with lock:
            await guard.begin()
            if not args.dry:
                report["places"] = await core_is_idle()
            await measure(args, guard, report)
    except (Stopped, MeasurementLockRefused, BaseExceptionGroup) as error:
        report["stopped"] = reason(error)
        if report["stopped"] is None:
            raise
        print("STOPPED", report["stopped"], flush=True)
    serving = [row["people"] for row in report["steps"] if row["serves"]]
    report["serves_people"] = max(serving, default=0)
    if args.out is not None:
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n")
    print("SERVES", report["serves_people"], flush=True)
    return 3 if "stopped" in report else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
