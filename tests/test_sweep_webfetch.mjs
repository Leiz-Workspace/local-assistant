import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

// api.js expects a browser; give it the globals it touches at load.
globalThis.window = { addEventListener() {} };

const { ERRORS, describe } = await import("../apps/harness/static/aevra/api.js");

test("an empty fetched page is not described as having too much text", () => {
  assert.ok(ERRORS.web_fetch_text_empty);
  assert.notEqual(ERRORS.web_fetch_text_empty, ERRORS.web_fetch_text_limit);
  assert.match(ERRORS.web_fetch_text_empty, /[ăâđêôơưàáảãạ]/u);
  assert.equal(
    describe({ code: "web_fetch_text_empty" }),
    `${ERRORS.web_fetch_text_empty} (web_fetch_text_empty)`,
  );
});

test("every web fetch error code has Vietnamese text", () => {
  const source = fs.readFileSync(
    new URL("../src/application/services/web_fetch_policy.py", import.meta.url),
    "utf8",
  );
  const block = source.match(/ERROR_CODES = frozenset\(\s*\{([^}]*)\}/)[1];
  const codes = [...block.matchAll(/"(web_fetch_[a-z_]+)"/g)].map((match) => match[1]);
  assert.ok(codes.includes("web_fetch_text_empty"));
  for (const code of codes) assert.ok(ERRORS[code], code);
});
