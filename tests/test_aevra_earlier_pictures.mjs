import assert from "node:assert/strict";
import test from "node:test";

import "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { EARLIER_PICTURE_TURNS, MAX_EARLIER_PICTURES, MAX_EARLIER_PICTURE_BYTES, chatBody, earlierPictures } = await import(`${AEVRA}/context.js`);

const { classifyOmitted } = await import(`${AEVRA}/limits.js`);

const { waitingText } = await import(`${AEVRA}/tools.js`);

const user = (attachments) => ({ role: "user", content: "x", attachments });
const assistant = { role: "assistant", content: "y" };
const picture = (name, content = `text of ${name}`) => ({ name, content, fileId: "nope", kind: "image" });
const sent = (name) => ({ name, content: `text of ${name}` });

test("a follow-up turn carries the earlier pictures' text, newest first and capped", () => {
  const path = [user([picture("a.JPG"), picture("b.png")]), assistant, user([picture("c.webp")]), assistant, user([])];
  assert.deepEqual(earlierPictures(path), [sent("c.webp"), sent("b.png")]);
  assert.equal(MAX_EARLIER_PICTURES, 2);
  assert.deepEqual(earlierPictures(path.slice(0, 3)), []);
  assert.deepEqual(earlierPictures(path.slice(0, 1)), []);
  assert.deepEqual(earlierPictures(null), []);
});

test("a message without an attachments field still counts as the current turn", () => {
  assert.deepEqual(earlierPictures([user([picture("a.jpg")]), assistant, { role: "user", content: "?" }]), [sent("a.jpg")]);
});

test("the kept file's id travels with the picture, so the server can look at it again", () => {
  const id = "0F8FAD5B-D9CB-469F-A165-70867728950E";
  const path = [user([{ ...picture("a.jpg"), fileId: id }]), assistant, user([])];
  assert.deepEqual(earlierPictures(path), [{ ...sent("a.jpg"), file_id: id.toLowerCase() }]);
});

test("the status line says a picture is being looked at", () => {
  assert.equal(waitingText({ state: "looking" }), "Đang xem lại ảnh…");
  assert.equal(waitingText({ state: "checking" }), "Đang kiểm tra tệp đính kèm…");
  assert.equal(waitingText({ state: "looked" }), "");
});

test("the status line says the model thinks before a Balanced or Deep answer", () => {
  assert.equal(waitingText({ state: "thinking" }), "Đang suy nghĩ để viết câu trả lời…");
  assert.equal(waitingText({ state: "thought" }), "");
});

test("only pictures are carried, once each, and none from an answer", () => {
  const path = [
    user([{ name: "a.pdf", content: "p" }, { name: "b.txt", content: "t" }, { name: "c.jpg" }, picture("d.jpg")]),
    { ...assistant, attachments: [picture("e.jpg")] },
    user([picture("d.jpg")]),
    assistant,
    user([]),
  ];
  assert.deepEqual(earlierPictures(path), [sent("d.jpg")]);
});

test("a picture too many turns back or over the byte bound is left out", () => {
  const plain = Array.from({ length: EARLIER_PICTURE_TURNS - 1 }, () => user([]));
  assert.deepEqual(earlierPictures([user([picture("a.jpg")]), ...plain, user([])]), [sent("a.jpg")]);
  assert.deepEqual(earlierPictures([user([picture("a.jpg")]), ...plain, user([]), user([])]), []);
  const large = picture("big.jpg", "ạ".repeat(MAX_EARLIER_PICTURE_BYTES / 3));
  assert.deepEqual(earlierPictures([user([picture("a.jpg"), large]), user([])]), [sent("a.jpg")]);
});

test("chatBody sends earlier_pictures only when non-empty", () => {
  const request = { messages: [{ role: "user", content: "x" }] };
  const options = { preset: "balanced", strategy: "evidence-first" };
  const plain = chatBody(request, options);
  assert.equal("earlier_pictures" in plain, false);
  assert.deepEqual(chatBody(request, { ...options, earlierPictures: [] }), plain);
  assert.deepEqual(chatBody(request, { ...options, earlierPictures: [sent("a.jpg")] }), { ...plain, earlier_pictures: [sent("a.jpg")] });
});

test("an older tool result left out is never counted as an omitted attachment", () => {
  const context = { omitted_evidence: [{ index: 1, reason: "token_budget" }], included_evidence: [0] };
  assert.deepEqual(classifyOmitted(context, [], { toolSlot: true, olderResults: true }), { omitted: 0, duplicates: 0, names: [] });
});
