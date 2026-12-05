import assert from "node:assert/strict";
import test from "node:test";
import { renderMarkdown } from "../apps/harness/static/aevra/markdown.js";

// The exact /md text tests/test_sweep_office_create.py asserts render_markdown writes
// (PREVIEW_FENCE_TEXT) for prose lines that would open a fence.
const PREVIEW_FENCE_TEXT = "Ví dụ:\n\\```python\nprint(1)\n\n\\~\\~\\~\n\n- Bước 1\n  \\```\n";

test("an escaped prose fence shows as typed in Aevra's preview", () => {
  const html = renderMarkdown(PREVIEW_FENCE_TEXT);
  assert.match(html, /<p>Ví dụ:<br>```python<br>print\(1\)<\/p>/);
  assert.match(html, /<p>~~~<\/p>/);
  assert.match(html, /<li>Bước 1<br>```<\/li>/);
  assert.doesNotMatch(html, /<code>|<pre>|\\/);
});
