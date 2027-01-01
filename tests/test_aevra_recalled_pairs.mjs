// The exact old pairs that go beside a question once the model no longer gets them (ADR-255 §1).
// Run: node --test tests/test_aevra_recalled_pairs.mjs
import assert from "node:assert/strict";
import test from "node:test";

import "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { MAX_RECALLED, MAX_RECALLED_BYTES, buildRequest, byteSize, recalledPairs, sendablePairs } = await import(`${AEVRA}/history.js`);
const { chatBody } = await import(`${AEVRA}/context.js`);

const START = 1798614300000;
/** A path of [question, answer] rows and the current question. */
function pathOf(rows, question) {
  const path = rows.flatMap(([ask, answer = "Đã rõ."], index) => [
    { id: `u${index}`, role: "user", content: ask, createdAt: START + index * 60000 },
    { id: `a${index}`, role: "assistant", content: answer, status: "done" },
  ]);
  return [...path, { id: "now", role: "user", content: question }];
}
const TOPICS = ["nấu phở bò", "lịch sử nhà Trần", "viết hàm Python", "tập chạy bộ", "trồng rau trên sân thượng", "sửa vòi nước", "dịch một câu tiếng Anh", "chọn máy giặt"];
const FACTS = {
  3: ["Ngân sách đi Đà Lạt là 17.500.000 đồng, soạn giúp lịch trình", "Đây là lịch trình ba ngày."],
  11: ["Phòng khách mình chốt sơn xanh rêu nhé", "Đã ghi: xanh rêu."],
  23: ["Mã hợp đồng thuê kho là HD-2207", "Đã rõ, HD-2207."],
  34: ["Con mèo nhà mình dị ứng cá ngừ, gợi ý món khác", "Có thể cho ăn thịt gà."],
  47: ["Họp phụ huynh dời sang 14h30 thứ Sáu, phòng 204; giờ viết giúp câu chúc mừng", "Chúc mừng!"],
};
const LONG = Array.from({ length: 60 }, (_, index) => FACTS[index] || [`Hỏi về ${TOPICS[index % 8]} lần ${index}`, `Trả lời về ${TOPICS[(index + 3) % 8]} cho lần ${index}.`]);
const recall = (rows, question, options) => recalledPairs(sendablePairs(pathOf(rows, question)), question, "", options);
const record = (boundary, pairs) => ({ boundaryId: `a${boundary}`, summary: { version: 3, prompt_sha256: "a".repeat(64), model_id: "m", covered_pairs: pairs, items: [], artifacts: [], pinned: [] } });

test("the pair that holds the answer is among the few that come back, also without accents", () => {
  const asked = [["Ngân sách đi Đà Lạt bao nhiêu?", 3], ["ngan sach da lat bao nhieu", 3], ["Phòng khách sơn màu gì ấy nhỉ?", 11], ["HD-2207 là hợp đồng gì?", 23], ["Con mèo của tôi không ăn được gì?", 34], ["Họp phụ huynh lúc mấy giờ?", 47]];
  for (const [question, fact] of asked) {
    const found = recall(LONG, question);
    assert.ok(found.length <= MAX_RECALLED);
    assert.ok(found.some((row) => row.user === FACTS[fact][0]), question);
    assert.deepEqual(found.map((row) => row.at), found.map((row) => row.at).sort((one, other) => one - other), "oldest first");
  }
  assert.equal(recall(LONG, "Câu đầu tiên tôi hỏi gì?")[0].user, LONG[0][0]);
});

test("a short follow-up is read with the message before it, and a corrected fact comes after the old one", () => {
  const rows = [["Chào bạn"], ["Tiền thuê kho là 17,5 triệu"], ...LONG.slice(12, 22), ["Tiền thuê kho đổi thành 18 triệu"], ...LONG.slice(24, 33)];
  const hidden = sendablePairs(pathOf(rows, "x"));
  const found = recalledPairs(hidden, "Thế còn giá?", "Kho đó thuê thế nào?").map((row) => row.user);
  assert.ok(found.indexOf("Tiền thuê kho là 17,5 triệu") > 0);
  assert.ok(found.indexOf("Tiền thuê kho đổi thành 18 triệu") > found.indexOf("Tiền thuê kho là 17,5 triệu"));
});

test("a correction in the next message comes along, though it shares no word with the question", () => {
  const rows = LONG.slice(24, 54);
  rows.splice(5, 2, ["Tiền thuê kho là 17,5 triệu một tháng"], ["À nhầm, 18 triệu mới đúng"]);
  const question = "Tiền thuê kho là bao nhiêu?";
  const found = recall(rows, question).map((row) => row.user);
  const old = found.indexOf("Tiền thuê kho là 17,5 triệu một tháng");
  assert.ok(old >= 0 && found.length <= MAX_RECALLED);
  assert.equal(found[old + 1], "À nhầm, 18 triệu mới đúng");
  assert.ok(found.includes(rows[0][0]), "the first pair still comes along");
  // The same through the request, and with the fact in the first pair or at the end.
  const request = buildRequest(pathOf(rows, question), "", 1e9, { compact: record(9, 10) });
  assert.ok(request.earlierTurns.some((row) => row.user === "À nhầm, 18 triệu mới đúng"));
  assert.deepEqual(recall(rows.slice(5, 7), question).map((row) => row.user), rows.slice(5, 7).map(([user]) => user));
  assert.deepEqual(recall(rows.slice(5, 6), question).length, 1);
});

test("long texts are cut around the matched words, between characters, inside the byte bound", () => {
  const filler = "🌿 chuyện khác không liên quan gì đến câu hỏi, chỉ để cho dài. ".repeat(60);
  const text = `${filler}Tiền cọc là 12.345.678 đồng. ${filler}`;
  const rows = [["Chào"], ...Array.from({ length: 5 }, (_, index) => [text.replace("678", `67${index}`), text])];
  const found = recall(rows, "Tiền cọc 12.345.672 là của ai?");
  assert.ok(byteSize(found) <= MAX_RECALLED_BYTES);
  assert.ok(found.some((row) => row.user.includes("12.345.672")));
  for (const row of found) {
    assert.ok([...row.user].length <= 1200 && [...row.assistant].length <= 900);
    assert.ok(row.user.isWellFormed() && row.assistant.isWellFormed());
    assert.doesNotMatch(row.user, /(^|\s)[.,]?\d{0,2}\.67\d/, "no part of an amount");
  }
  assert.deepEqual(recall(rows, "Tiền cọc 12.345.672?", { bytes: 100 }), []);
});

test("nothing hidden: the request stays as it was, byte for byte", () => {
  const path = pathOf(LONG.slice(0, 11), "Ngân sách?");
  for (const options of [{}, { compactPath: true }]) {
    const request = buildRequest(path, "", 1e9, options);
    assert.equal("earlierTurns" in request, false);
    assert.equal("earlier_turns" in chatBody(request, { preset: "auto", strategy: "evidence-first" }), false);
  }
  assert.equal("earlierTurns" in buildRequest(pathOf(LONG, "Ngân sách?"), "", 1e9, { compactPath: true }), false);
});

test("pairs behind a summary, outside the server's eleven, or without room come back by their words", () => {
  const question = "Ngân sách đi Đà Lạt bao nhiêu?";
  const has = (request) => request.earlierTurns.some((row) => row.user === FACTS[3][0]);
  const path = pathOf(LONG, question);
  assert.ok(has(buildRequest(path, "", 1e9, { compact: record(39, 40) })));
  // Auto-compact off: twelve pairs are one more than the server reads.
  const twelve = buildRequest(pathOf([FACTS[3], ...LONG.slice(4, 15)], question), "", 1e9);
  assert.equal(twelve.messages.length, 25);
  assert.deepEqual(twelve.earlierTurns.map((row) => row.user), [FACTS[3][0]]);
  assert.equal(chatBody(twelve, { preset: "auto", strategy: "evidence-first" }).earlier_turns.length, 1);
  assert.equal("earlier_turns" in chatBody(twelve, { preset: "auto", strategy: "evidence-first", history: "token-budget" }), false);
  // Dropped for size: the old pairs take their bytes from the messages, so all of it still fits.
  const small = buildRequest(path, "", 4000, { compactPath: true });
  assert.ok(small.droppedPairs > 0 && has(small));
  assert.ok(byteSize(small.messages) + byteSize(small.earlierTurns) + byteSize(small.compact) <= 4000 + 10);
});

test("a question that leaves no room, or a broken old row, costs the old pairs and never the turn", () => {
  const long = "Ngân sách? ".repeat(400);
  const tight = byteSize({ role: "user", content: long }) + 150;
  const full = buildRequest(pathOf(LONG, long), "", tight, { compactPath: true });
  assert.equal(full.messages.at(-1).content, long);
  assert.equal("earlierTurns" in full, false);
  const broken = pathOf(LONG, "Ngân sách?");
  broken[4] = { ...broken[4], content: undefined };
  const request = buildRequest(broken, "", 1e9, { compact: record(39, 40) });
  assert.equal(request.messages.at(-1).content, "Ngân sách?");
});
