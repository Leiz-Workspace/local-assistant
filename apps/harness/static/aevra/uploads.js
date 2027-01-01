/**
 * Large files go up in parts (POST /uploads): a lost connection goes on from what the server already has,
 * and a busy server is asked again instead of losing the file. No DOM and no fetch: api.js gives the client.
 */

const RECONNECT_MS = [2000, 5000, 15000];
const ASK_AGAIN_MS = 2000;
const BUSY_MS = 3000;
// The upload is whole on the server; these only say that it cannot be read just now.
const BUSY_CODES = new Set(["attachment_busy", "inference_busy", "core_paused"]);

/** Whether the connection, or a proxy on the way, failed rather than the file. */
export function connectionLost(error) {
  if (["network_unavailable", "request_timeout"].includes(error?.code)) return true;
  return error?.code === "request_failed" && ([502, 503, 504].includes(error.status) || error.status >= 520);
}

function sleep(ms, signal) {
  return new Promise((resolve, reject) => {
    const stop = () => {
      globalThis.clearTimeout(timer);
      reject(new DOMException("Upload aborted", "AbortError"));
    };
    const timer = globalThis.setTimeout(() => {
      signal?.removeEventListener("abort", stop);
      resolve();
    }, ms);
    if (signal?.aborted) stop();
    else signal?.addEventListener("abort", stop, { once: true });
  });
}

/** Refuse a file that was changed, moved or unplugged since it was chosen: asking again would never end. */
async function stillReadable(file, offset) {
  try {
    await file.slice(offset, offset + 1).arrayBuffer();
  } catch {
    throw Object.assign(new Error("upload_file_changed"), { code: "upload_file_changed" });
  }
}

/**
 * Send one file and resolve with what the server read of it. `client` is {start, part, received, finish,
 * cancel}. `onProgress` gets {phase, fraction}: "upload", "reconnect" (the connection is lost), "server" (it
 * is busy) and "extract" (it reads the file). `paused` says whether CORE is paused, so it is not asked then.
 */
export async function sendInParts(file, name, client, { signal, onProgress, paused = () => false, wait = sleep } = {}) {
  const tell = (phase, fraction = 1) => onProgress?.({ phase, fraction });
  let id = null;

  /** Ask until the server is not busy and the connection holds; `busy` lists the codes that mean "later". */
  async function patiently(call, busy) {
    for (let lost = 0; ;) {
      try {
        return await call();
      } catch (error) {
        if (busy.has(error?.code)) {
          tell("server");
          do await wait(BUSY_MS, signal); while (paused());
        } else if (connectionLost(error)) {
          tell("reconnect");
          await wait(RECONNECT_MS[Math.min(lost, RECONNECT_MS.length - 1)], signal);
          lost += 1;
        } else throw error;
      }
    }
  }

  async function sendParts() {
    // A second start after a lost answer leaves an empty upload behind, which the server drops by itself.
    const upload = await patiently(() => client.start({ name, size: file.size }), new Set(["attachment_busy"]));
    id = upload.id;
    let offset = 0;
    let lost = 0;
    while (offset < file.size) {
      const from = offset;
      const part = file.slice(from, from + upload.part_bytes);
      tell("upload", from / file.size);
      try {
        ({ received: offset } = await client.part(id, from, part, (loaded) => tell("upload", Math.min(1, (from + loaded) / file.size))));
        lost = 0;
      } catch (error) {
        if (!connectionLost(error) && error?.code !== "upload_offset_invalid") throw error;
        await stillReadable(file, from);
        tell("reconnect", from / file.size);
        await wait(RECONNECT_MS[Math.min(lost, RECONNECT_MS.length - 1)], signal);
        lost += 1;
        ({ received: offset } = await patiently(() => client.received(id), new Set()));
      }
    }
  }

  async function finish() {
    for (;;) {
      const answer = await patiently(() => {
        tell("extract");
        return client.finish(id);
      }, BUSY_CODES);
      if (answer?.state !== "working") return answer;
      await wait(ASK_AGAIN_MS, signal);
    }
  }

  try {
    for (let again = true; ; again = false) {
      try {
        await sendParts();
        return await finish();
      } catch (error) {
        // The server was restarted or dropped the upload: send the file once more from the start.
        if (error?.code !== "upload_not_found" || !again) throw error;
        id = null;
      }
    }
  } catch (error) {
    if (id && error?.code !== "upload_not_found") client.cancel(id);
    throw error;
  }
}
