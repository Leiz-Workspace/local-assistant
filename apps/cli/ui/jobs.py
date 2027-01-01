"""Work beside the keyboard: one background thread for a turn or a local command."""

import contextlib
import json
import logging
import queue
import socket
import threading

from apps.cli.chat import PREFIX
from apps.cli.client import ClientError
from apps.cli.tools import chat_seconds

LOGGER = logging.getLogger(__name__)


class Job:
    """Run a function in a thread; its events wait in a queue and wake the screen."""

    def __init__(self, work, wake, events=None):
        """``work(job)`` returns the result; ``wake`` is called after every event."""
        self.work, self.wake = work, wake
        self.events = events or queue.SimpleQueue()
        self.stopped, self.connection = False, None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        """Begin."""
        self.thread.start()
        return self

    def post(self, kind, *values):
        """Hand one event to the screen."""
        self.events.put((self, kind, *values))
        self.wake()

    def run(self):
        """The thread: exactly one "result" or "failed" event ends it."""
        try:
            self.post("result", self.work(self))
        except ClientError as error:
            self.post("failed", error.code, error.artifacts)
        except Exception as error:
            # The type only: a message could quote what the user wrote.
            LOGGER.error("cli_job_failed type=%s", type(error).__name__)
            self.post("failed", "invalid_server_response", ())

    def opened(self, response):
        """Keep the socket of the running stream, or break it when the stop came first."""
        stream = response.extensions.get("network_stream")
        if stream is not None:
            self.connection = stream.get_extra_info("socket")
        if self.stopped:
            self.hang_up()

    def stop(self):
        """Stop the turn: the server notices the closed connection and frees the model."""
        self.stopped = True
        self.hang_up()

    def hang_up(self):
        """Shut the socket so that the blocked read returns at once."""
        if self.connection is not None:
            with contextlib.suppress(OSError):
                self.connection.shutdown(socket.SHUT_RDWR)


def stream_turn(client, turn):
    """Work of a normal turn: POST /chat/stream and post every frame; returns the finish reason."""

    def work(job):
        """Read frames until [DONE]; an error frame ends the turn with its code."""
        events = client.stream(
            PREFIX + "/chat/stream",
            turn.body,
            timeout=chat_seconds(turn.text),
            opened=job.opened,
        )
        with contextlib.closing(events):
            for event, data in events:
                if data == "[DONE]":
                    return None
                try:
                    payload = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(payload, dict):
                    continue
                if event == "error" or "error" in payload:
                    raise ClientError(error_code(payload))
                job.post("frame", event, payload)
        raise ClientError("incomplete_completion")

    return work


def error_code(payload):
    """The finite code of an error frame."""
    inner = payload.get("error")
    code = (inner if isinstance(inner, dict) else payload).get("code")
    known = (
        isinstance(code, str) and code.replace("_", "a").isalnum() and len(code) <= 64
    )
    return code if known else "inference_unavailable"


def whole_turn(client, turn):
    """Work of a turn with a history policy: POST /chat, whose reply alone has the policy's receipt."""

    def work(job):
        """Post the reply as the frames a stream would have sent."""
        reply = client.request(
            "POST", PREFIX + "/chat", turn.body, timeout=chat_seconds(turn.text)
        )
        for record in reply.get("tools") or []:
            job.post("frame", "tool", record)
        for step in reply.get("agent_steps") or []:
            if isinstance(step, dict):
                number = str(step.get("index"))
                job.post("frame", "tool_result", dict(step, call_id=number))
        for row in reply.get("artifacts") or []:
            job.post("frame", "artifact", row)
        for event in reply.get("memory_events") or []:
            job.post("frame", "memory", event)
        job.post("frame", "context", reply.get("context") or {})
        choices = reply["result"]["choices"]
        text = choices[0]["message"]["content"]
        job.post("frame", "message", {"choices": [{"delta": {"content": text}}]})
        job.post("frame", "message", {"usage": reply["result"].get("usage")})
        if reply.get("code") == "incomplete_completion":
            raise ClientError("incomplete_completion")
        return None

    return work
