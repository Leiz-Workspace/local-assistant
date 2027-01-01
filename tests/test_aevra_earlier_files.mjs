// Files attached on earlier turns stay with the conversation: ChatInput.earlier_files.
// Run: node --test tests/test_aevra_earlier_files.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { deviceWith, open, sleep, stream } from "./aevra_page.mjs";
import { byClass, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { MAX_EARLIER_FILES, MAX_EARLIER_FILES_BYTES, MESSAGES_RESERVE, MIN_EARLIER_FILE_BYTES, chatBody, conversationArtifactIds, conversationFileIds, createContextController, earlierFiles, earlierPictures } = await import(`${AEVRA}/context.js`);
const { MAX_ATTACHMENTS, MAX_ATTACHMENTS_TOTAL, MAX_ATTACHMENT_BYTES, classifyOmitted, evidenceBytes, requestAttachment, shortenedFiles, shortenedFilesText, unreadEarlierFiles, unreadEarlierText } = await import(`${AEVRA}/limits.js`);
const { MAX_BYTES, buildRequest, byteSize } = await import(`${AEVRA}/history.js`);
const { ERRORS } = await import(`${AEVRA}/api.js`);
const { addNode, pathTo } = await import(`${AEVRA}/tree.js`);

const ID = (n) => `0f8fad5b-d9cb-469f-a165-${String(n).padStart(12, "0")}`;
const user = (attachments, content = "x") => ({ role: "user", content, ...(attachments ? { attachments } : {}) });
const assistant = { role: "assistant", content: "y", status: "done" };
const file = (name, content = `chữ của ${name}`, fileId) => ({ name, content, ...(fileId ? { fileId } : {}) });
const names = (items) => items.map((item) => item.name);
const blocks = (items) => items.reduce((sum, item) => sum + evidenceBytes(item.name, item.content), 0);
/** A Vietnamese text of about `bytes` bytes in numbered lines. */
function lines(bytes) {
  const rows = [];
  for (let size = 0; size < bytes; size += evidenceBytes("", rows.at(-1)) - 14) rows.push(`${rows.length + 1}. Khoản chi thường xuyên của tổ dân phố, đã được duyệt ở kỳ họp trước.`);
  return rows.join("\n");
}

test("files of every earlier turn are carried, newest first, also beside new attachments", () => {
  const path = [user([file("a.txt"), file("b.pdf", "trang 1", ID(1))]), assistant];
  for (let turn = 0; turn < 12; turn += 1) path.push(user([]), assistant);
  path.push(user([file("c.docx")]), assistant);
  const expected = [{ name: "c.docx", content: "chữ của c.docx" }, { name: "b.pdf", content: "trang 1", file_id: ID(1) }, { name: "a.txt", content: "chữ của a.txt" }];
  assert.deepEqual(earlierFiles([...path, user([])]), expected);
  assert.deepEqual(earlierFiles([...path, user([file("d.txt")])]), expected);
  assert.deepEqual(earlierFiles([...path, user()]), expected);
});

test("a chat without an earlier file sends today's request byte for byte", () => {
  const request = { messages: [{ role: "user", content: "x" }] };
  const options = { preset: "balanced", strategy: "evidence-first", attachments: [file("a.txt")] };
  for (const path of [null, [], [user([file("a.txt")])], [user([]), assistant, user([file("a.txt")])], [user([file("a.jpg")]), assistant, user([])]]) {
    assert.deepEqual(earlierFiles(path), []);
    assert.equal(JSON.stringify(chatBody(request, { ...options, earlierFiles: earlierFiles(path) })), JSON.stringify(chatBody(request, options)));
  }
  assert.equal("earlier_files" in chatBody(request, options), false);
  const body = chatBody(request, { ...options, earlierFiles: [file("b.txt")] });
  assert.deepEqual(body.earlier_files, [file("b.txt")]);
});

test("the files of an answer are not earlier files, nor is a picture that travels in its own field", () => {
  const path = [user([file("a.HEIC"), file("b.txt")]), { ...assistant, attachments: [file("c.txt")] }, user([])];
  assert.deepEqual(names(earlierPictures(path)), ["a.HEIC"]);
  assert.deepEqual(names(earlierFiles(path)), ["b.txt"]);
});

test("a picture stays with the chat after its own field lets go of it, by name, kept file and what was read", () => {
  const photo = file("hóa đơn.jpg", "Tổng cộng 1.250.000 đồng", ID(1));
  const stays = { name: "hóa đơn.jpg", content: "Tổng cộng 1.250.000 đồng", file_id: ID(1) };
  const turns = (count) => Array.from({ length: count }, () => [user([]), assistant]).flat();
  // On turn seven, and beside a new attachment: nothing else carries it.
  for (const path of [[user([photo]), assistant, ...turns(5), user([])], [user([photo]), assistant, user([file("mới.png")])]]) {
    assert.deepEqual([earlierPictures(path), earlierFiles(path)], [[], [stays]]);
  }
  // Every picture of the chat goes once: two in their own field, the others here.
  const many = Array.from({ length: 6 }, (_, index) => file(`ảnh ${index}.png`, `mô tả ${index}`, ID(index)));
  const path = [user(many), assistant, user([])];
  assert.deepEqual([...names(earlierPictures(path)), ...names(earlierFiles(path))].sort(), names(many));
  // Without room for all texts every name still goes.
  const wide = Array.from({ length: 12 }, (_, index) => file(`rộng ${index}.png`, lines(8000), ID(index)));
  const sent = earlierFiles([user(wide.slice(0, 6)), assistant, user(wide.slice(6)), assistant, ...turns(5), user([])]);
  assert.equal(sent.length, 12);
  assert.ok(blocks(sent) <= MAX_EARLIER_FILES_BYTES);
  assert.ok(sent.some((item) => item.content) && sent.every((item) => item.content || (item.cut && item.file_id)));
});

test("the same file is sent once, the newest, and not at all when it is attached again now", () => {
  const twice = [user([file("a.txt", "một", ID(1)), file("b.txt", "hai")]), assistant, user([file("đổi tên.txt", "một", ID(1)), file("b.txt", "hai")]), assistant];
  assert.deepEqual(earlierFiles([...twice, user([])]), [file("b.txt", "hai"), { name: "đổi tên.txt", content: "một", file_id: ID(1) }]);
  assert.deepEqual(names(earlierFiles([...twice, user([file("b.txt", "hai")])])), ["đổi tên.txt"]);
  // A file kept only the second time is still the same one; the same name with other text is not.
  assert.equal(earlierFiles([user([file("a.txt", "một")]), assistant, user([file("a.txt", "một", ID(2))]), assistant, user([])]).length, 1);
  assert.equal(earlierFiles([user([file("a.txt", "một")]), assistant, user([file("a.txt", "mới")]), assistant, user([])]).length, 2);
});

test("a file attached again under a new kept id is the same file; without its text only the id tells", () => {
  const old = [user([file("a.docx", "một", ID(1))]), assistant];
  const again = user([file("a.docx", "một", ID(2))]);
  assert.deepEqual(earlierFiles([...old, again]), []);
  assert.deepEqual(earlierFiles([...old, again, assistant, user([])]), [{ name: "a.docx", content: "một", file_id: ID(2) }]);
  assert.equal(earlierFiles([...old, user([file("b.docx", "một", ID(2))]), assistant, user([])]).length, 2);
  assert.equal(earlierFiles([user([file("a.pdf", "", ID(1))]), assistant, user([file("a.pdf", "", ID(2))]), assistant, user([])]).length, 2);
});

test("at most thirty files are carried, the newest ones", () => {
  const many = Array.from({ length: 33 }, (_, index) => file(`${index}.txt`));
  const sent = earlierFiles([user(many.slice(0, 10)), assistant, user(many.slice(10)), assistant, user([])]);
  assert.equal(MAX_EARLIER_FILES, 30);
  assert.deepEqual(names(sent), Array.from({ length: 30 }, (_, index) => `${32 - index}.txt`));
});

test("a file the message names takes its place before newer ones", () => {
  const many = Array.from({ length: 33 }, (_, index) => file(`${index}.txt`, "chữ", ID(index)));
  const path = [user([file("Báo giá.xlsx", "giá", ID(90)), file("tinh_luong.py", "x = 1", ID(91))]), assistant, user(many), assistant];
  const ask = (text) => [...path, user([], text)];
  assert.deepEqual(names(earlierFiles(ask("So sánh với bao gia.xlsx"))).at(-1), "Báo giá.xlsx");
  assert.equal(earlierFiles(ask("So sánh với bao gia.xlsx")).length, MAX_EARLIER_FILES);
  assert.ok(conversationFileIds(ask("Tổng trong báo giá là bao nhiêu?")).includes(ID(90)));
  assert.ok(conversationFileIds(ask("Sửa tinh_luong.py")).includes(ID(91)));
  assert.ok(!conversationFileIds(ask("Báo giáp")).includes(ID(90)));
  const made = [user([]), { ...assistant, artifacts: [{ name: "Báo giá.xlsx", id: ID(90) }] }, user([]), { ...assistant, artifacts: many.map(({ name, fileId }) => ({ name, id: fileId })) }];
  assert.ok(conversationArtifactIds([...made, user([], "Thêm cột vào báo giá")]).includes(ID(90)));
});

test("a file is cut at a line or a word only in its second half, as the server cuts it", () => {
  const start = (content) => earlierFiles([user([file("a.txt", content)]), assistant, user([])])[0].content;
  assert.ok(start(`${lines(3000)}\n${"chữ dài ".repeat(20000)}`).length > 18000);
  assert.match(start("chữ dài ".repeat(20000)), /(chữ|dài)$/);
  assert.match(start(`đầu\n${"chữ dài ".repeat(20000)}`), /(chữ|dài)$/);
});

test("a long file is cut on a line with whole Vietnamese letters, and an older long one keeps its name", () => {
  const long = lines(60000);
  const sent = earlierFiles([user([file("cũ.txt", lines(50000), ID(3))]), assistant, user([file("dài.txt", long, ID(4)), file("ngắn.txt", "đủ")]), assistant, user([])]);
  assert.deepEqual(sent.map((item) => [item.name, item.cut === true]), [["ngắn.txt", false], ["dài.txt", true], ["cũ.txt", true]]);
  const [, cut, old] = sent;
  assert.ok(long.startsWith(`${cut.content}\n`), "whole lines from the start");
  assert.ok(evidenceBytes("", cut.content) > 25000);
  assert.deepEqual(old, { name: "cũ.txt", content: "", file_id: ID(3), cut: true });
  assert.ok(blocks(sent) <= MAX_EARLIER_FILES_BYTES);
  assert.ok(blocks(sent) > MAX_EARLIER_FILES_BYTES - 700, "the room is used");
});

test("small files go whole before a long one takes the rest, in the order of the list", () => {
  const small = [1, 2, 3, 4, 5, 6].map((index) => file(`nhỏ ${index}.txt`, lines(2000), ID(index)));
  const log = file("may-chu.log", lines(64000), ID(9));
  const sent = earlierFiles([user([...small, log]), assistant, user([])]);
  assert.deepEqual(names(sent), ["may-chu.log", ...small.map((item) => item.name).reverse()]);
  assert.deepEqual(sent.map((item) => item.cut === true), [true, false, false, false, false, false, false]);
  assert.deepEqual(sent.slice(1).map((item) => item.content), small.map((item) => item.content).reverse());
  assert.ok(evidenceBytes("", sent[0].content) > 15000, "the long one gets what is left");
  assert.ok(blocks(sent) <= MAX_EARLIER_FILES_BYTES);
  // Too many middle ones: the newest keep their text.
  const middle = [1, 2, 3, 4, 5].map((index) => file(`vừa ${index}.txt`, lines(9000)));
  assert.deepEqual(earlierFiles([user(middle), assistant, user([])]).map((item) => item.content.length > 0), [true, true, true, true, false]);
});

test("a file whose text the extraction cut is sent as its start, now and on later turns", () => {
  const log = { ...file("may-chu.log", "dòng 1", ID(9)), truncated: true };
  const expected = { name: "may-chu.log", content: "dòng 1", file_id: ID(9), cut: true };
  assert.deepEqual(requestAttachment(log), expected);
  assert.deepEqual(earlierFiles([user([log]), assistant, user([])]), [expected]);
  assert.deepEqual(requestAttachment(file("a.txt", "đủ", ID(1))), { name: "a.txt", content: "đủ", file_id: ID(1) });
});

test("the note asks to send a file again only when the server does not keep it", () => {
  const kept = { name: "a.log", shown: "part", kept: true };
  const gone = { name: "b.txt", shown: "none" };
  assert.deepEqual(unreadEarlierFiles({ earlier_unread: [{ index: 0, shown: "part", named: true, kept: true }] }, [{ name: "a.log" }]), [kept]);
  assert.match(unreadEarlierText([kept]), /chỉ đọc phần đầu của a\.log\. .*tìm trong cả tệp\.$/);
  assert.doesNotMatch(unreadEarlierText([kept]), /đính kèm/);
  assert.match(unreadEarlierText([gone]), /chưa đọc b\.txt\. Muốn hỏi về tệp nào, hãy đính kèm lại tệp đó\.$/);
  assert.match(unreadEarlierText([kept, gone]), /tìm trong cả tệp\. Riêng b\.txt thì cần đính kèm lại\.$/);
});

test("a file that is one long line is cut between letters", () => {
  // Decomposed letters: a base letter and its marks are one letter to the reader.
  for (const letter of ["ộ", "ộ".normalize("NFD"), "😀"]) {
    const [sent] = earlierFiles([user([file("a.csv", letter.repeat(20000))]), assistant, user([])]);
    assert.equal(sent.cut, true);
    assert.equal(sent.content, letter.repeat(sent.content.length / letter.length));
    assert.ok(evidenceBytes("", sent.content) > 25000);
  }
  // A short first line does not make the cut lose everything after it.
  const [sent] = earlierFiles([user([file("a.csv", `đầu\n${"x".repeat(60000)}`)]), assistant, user([])]);
  assert.ok(sent.content.length > 25000);
});

test("the files share the request with full attachments, the pictures and the messages", () => {
  const attachments = [1, 2, 3].map((index) => file(`mới ${index}.txt`, "x".repeat(MAX_ATTACHMENT_BYTES - 30)));
  assert.ok(blocks(attachments) <= MAX_ATTACHMENTS_TOTAL);
  const room = MAX_BYTES - 2048 - byteSize(attachments);
  const path = [user([file("a.txt", lines(9000), ID(1)), file("b.txt", "ngắn")]), assistant, user(attachments)];
  const sent = earlierFiles(path, room);
  assert.deepEqual(names(sent), ["b.txt", "a.txt"]);
  assert.ok(sent.reduce((sum, item) => sum + byteSize(item), 0) <= room - MESSAGES_RESERVE);
  assert.deepEqual(sent[1], { name: "a.txt", content: "", file_id: ID(1), cut: true });
  // Without room for text the names still go; only a request that is full without them has none.
  assert.deepEqual(earlierFiles(path, MESSAGES_RESERVE).map((item) => [item.name, item.content, item.cut]), [["b.txt", "", true], ["a.txt", "", true]]);
  assert.deepEqual(earlierFiles(path, 2000), []);
  // A start shorter than about 2 KB is not worth sending: the name alone goes.
  const tight = earlierFiles([user([file("a.txt", lines(9000))]), assistant, user([])], MESSAGES_RESERVE + MIN_EARLIER_FILE_BYTES);
  assert.deepEqual(tight, [{ name: "a.txt", content: "", cut: true }]);
});

test("text that grows in JSON still fits the request", () => {
  const sent = earlierFiles([user([file("a.csv", '"\t"\n'.repeat(12000))]), assistant, user([])], MESSAGES_RESERVE + 20000);
  assert.ok(byteSize(sent) <= 20000 + 2);
});

test("earlier files never make a long question too large for the request", () => {
  const attachments = [1, 2].map((index) => file(`mới ${index}.txt`, "x".repeat(60000)));
  const path = [user([file("a.txt", lines(60000))]), assistant, user(attachments, "y".repeat(112000))];
  const room = MAX_BYTES - 2048 - byteSize(attachments);
  assert.ok(buildRequest(path, "", room));
  const sent = earlierFiles(path, room);
  assert.ok(buildRequest(path, "", room - (sent.length ? byteSize(sent) : 0)));
});

test("the commands that make a picture or music carry no earlier file", () => {
  const path = [user([file("a.txt")]), assistant];
  for (const text of ["/image mèo", " /music bài hát", "/IMAGE"]) assert.equal(earlierFiles([...path, user([], text)]).length, text === "/IMAGE" ? 1 : 0, text);
  for (const text of ["/docx báo cáo", "tạo ảnh /image", "/images"]) assert.equal(earlierFiles([...path, user([], text)]).length, 1, text);
});

test("old records without text, without a name or of an unknown kind do no harm", () => {
  const old = [{ name: "a.pdf" }, { name: "b.pdf", fileId: ID(1) }, { content: "?" }, null, { name: "c.xyz", content: "chữ", kind: "hologram" }, { name: "d.txt", content: 5 }];
  assert.deepEqual(earlierFiles([user(old), assistant, { role: "user" }]), [{ name: "c.xyz", content: "chữ" }, { name: "b.pdf", content: "", file_id: ID(1), cut: true }]);
  assert.deepEqual(earlierFiles([user(null), assistant, user(null)]), []);
});

test("only the files of the active branch are carried", () => {
  const nodes = new Map();
  const add = (id, parent, item) => addNode(nodes, { ...item, id, parent, children: [], createdAt: 1 });
  add("q1", null, user([file("nhánh một.txt")]));
  add("a1", "q1", assistant);
  add("q2", "a1", user([]));
  add("q1b", null, user([file("nhánh hai.txt")]));
  add("a1b", "q1b", assistant);
  add("q2b", "a1b", user([]));
  // The question edited on the first branch no longer has its file.
  add("q1c", null, user([]));
  add("a1c", "q1c", assistant);
  add("q2c", "a1c", user([]));
  assert.deepEqual(["q2", "q2b", "q2c"].map((id) => names(earlierFiles(pathTo(nodes, id)))), [["nhánh một.txt"], ["nhánh hai.txt"], []]);
});

test("a file of an earlier message is never counted as an attachment left out", () => {
  const context = { included_evidence: [0], omitted_evidence: [{ index: 1, reason: "token_budget" }] };
  assert.deepEqual(classifyOmitted(context, [file("a.txt")], { earlierFiles: true }), { omitted: 0, duplicates: 0, names: [] });
  assert.deepEqual(classifyOmitted({ omitted_evidence: [{ index: 0, reason: "token_budget" }] }, [file("a.txt")], { earlierFiles: true }), { omitted: 1, duplicates: 0, names: ["a.txt"] });
});

test("files the server shortened are named once each; an older server names none", () => {
  const attachments = Array.from({ length: MAX_ATTACHMENTS }, (_, index) => file(`${index + 1}.pdf`));
  const rows = (...indices) => ({ shortened: indices.map((index) => ({ index, reason: "token_budget" })) });
  assert.deepEqual(shortenedFiles(rows(0, 9, 0, 12), attachments), ["1.pdf", "10.pdf"]);
  assert.deepEqual(shortenedFiles(rows(0, 1), attachments, { toolSlot: true }), ["1.pdf"]);
  for (const context of [null, {}, { shortened: null }, { shortened: [null, {}] }]) assert.deepEqual(shortenedFiles(context, attachments), []);
  assert.equal(shortenedFilesText(["a.pdf"]), "Tệp dài nên model chỉ đọc phần đầu của a.pdf.");
  assert.equal(shortenedFilesText(["a.pdf", "b.docx"]), "Tệp dài nên model chỉ đọc phần đầu của 2 tệp: a.pdf, b.docx.");
});

test("the server's refusals of these files have a text", () => {
  for (const code of ["earlier_files_too_large", "earlier_files_invalid"]) assert.ok(ERRORS[code], code);
});

test("the text of a full file store names the limits the store has", () => {
  const store = fs.readFileSync(new URL("../src/infrastructure/artifact_store.py", import.meta.url), "utf8");
  const gib = Number(store.match(/^QUOTA_BYTES = (\d+) \* 1024 \* MIB$/m)[1]);
  const items = Number(store.match(/^MAX_OWNER_ITEMS = (\d+)$/m)[1]);
  assert.ok(ERRORS.artifact_quota_exceeded.includes(`(${gib} GiB hoặc ${items.toLocaleString("vi-VN")} tệp)`), ERRORS.artifact_quota_exceeded);
});

test("the files of a sent message stay as wide as the message", () => {
  // The chips are at most 100% of a row that is itself sized by its content, so the row needs the limit.
  const css = fs.readFileSync(new URL(`${AEVRA}/app.css`, import.meta.url), "utf8");
  assert.match(css, /^\.message-files \{[^}]*max-width: 100%;/m);
});

/* The page itself. */
const textFile = (name, content) => ({ name, type: "text/plain", size: content.length, text: async () => content });
const labelled = (page, label) => find(page.host, (node) => node.attrs["aria-label"] === label);
const earlier = (body) => body.earlier_files;
/** A stored chat whose first question had these files. */
function chatWithFiles(files) {
  const device = deviceWith("a", ["q1", "q2"]);
  device.stores.messages.get("a-q1").attachments = files;
  return device;
}
const answering = async (page, act) => { const before = page.chats.length; await act(); await page.settle(150); assert.equal(page.chats.length, before + 1); return page.chats.at(-1); };

test("every way to ask carries the files of the earlier turns, and the measurement carries the same", async () => {
  const page = await open({ device: chatWithFiles([file("chi.csv", "gạo,120", ID(1)), file("anh.png", "biển hiệu")]), hash: "#/chat/a" });
  const expected = [{ name: "chi.csv", content: "gạo,120", file_id: ID(1) }];
  const first = await answering(page, () => page.send("tổng bao nhiêu?"));
  assert.deepEqual(earlier(first), expected);
  const measured = page.calls.filter(([url]) => url === "/context/usage");
  assert.ok(measured.length);
  for (const [, body] of measured) assert.deepEqual(earlier(body), expected);
  // Regenerated: the same request again.
  assert.deepEqual(earlier(await answering(page, () => labelled(page, "Tạo lại câu trả lời").at(-1).click())), expected);
  // With a new file of its own, both travel, each in its place.
  page.attach(textFile("thu.txt", "góp 200"));
  const both = await answering(page, () => page.send("so sánh với tệp trước"));
  assert.deepEqual([names(both.attachments), names(both.earlier_files)], [["thu.txt"], ["anh.png", "chi.csv"]]);
  // The first question is asked again: nothing is earlier than it, and its request has no new field.
  const again = await answering(page, () => labelled(page, "Tạo lại câu trả lời")[0].click());
  assert.equal("earlier_files" in again, false);
  assert.deepEqual(names(again.attachments), ["chi.csv", "anh.png"]);
});

test("an edited question and Viết tiếp carry the files too, and a plain chat keeps today's fields", async () => {
  const page = await open({ device: chatWithFiles([file("chi.csv", "gạo")]), hash: "#/chat/a" });
  const edited = await answering(page, () => {
    page.messages()[2].querySelectorAll('[data-act="edit"]')[0].click();
    page.act("editor").value = "q2 sửa";
    byClass(page.host, "message-editor")[0].dispatch("submit");
  });
  assert.deepEqual([edited.messages.at(-1).content, earlier(edited)], ["q2 sửa", [file("chi.csv", "gạo")]]);
  page.reply = () => stream("mới viết được", { cut: true });
  await page.send("viết dài");
  page.reply = () => stream("phần còn lại");
  assert.deepEqual(earlier(await answering(page, () => page.button(/Viết tiếp/)[0].click())), [file("chi.csv", "gạo")]);
  const plain = await open({ device: deviceWith("b", ["q1"]), hash: "#/chat/b" });
  plain.attach(textFile("a.txt", "một"));
  await plain.settle();
  const body = await answering(plain, () => plain.send("câu hỏi"));
  assert.deepEqual(Object.keys(body), ["messages", "preset", "context_strategy", "compact", "auto_compact", "attachments", "turn_id"]);
  assert.deepEqual(body.attachments, [{ name: "a.txt", content: "một" }]);
});

test("/image and /music of the page carry no earlier file", async () => {
  const page = await open({ device: chatWithFiles([file("chi.csv", "gạo")]), hash: "#/chat/a" });
  for (const text of ["/image con mèo", "/music bài hát vui"]) assert.equal("earlier_files" in await answering(page, () => page.send(text)), false, text);
});

test("a message that waited goes with the earlier files", async () => {
  const page = await open({ device: chatWithFiles([file("chi.csv", "gạo")]), hash: "#/chat/a" });
  await page.pause(true);
  await page.send("câu chờ");
  assert.equal(page.chats.length, 0);
  await page.pause(false);
  await page.settle();
  assert.deepEqual(page.chats.map(earlier), [[file("chi.csv", "gạo")]]);
});

test("ten files go in one message, and the answer names the ones read only in part", async () => {
  const context = { included_evidence: [0, 1, 2, 3, 4, 5, 6, 7, 8], omitted_evidence: [{ index: 9, reason: "token_budget" }], shortened: [{ index: 0, reason: "token_budget" }, { index: 4, reason: "token_budget" }] };
  const reply = () => {
    const encoder = new TextEncoder();
    return new Response(new ReadableStream({ start(controller) {
      for (const part of [`event: context\ndata: ${JSON.stringify(context)}\n\n`, `data: ${JSON.stringify({ choices: [{ delta: { content: "xong" } }] })}\n\n`, "data: [DONE]\n\n"]) controller.enqueue(encoder.encode(part));
      controller.close();
    } }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
  };
  const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a", reply });
  page.attach(...Array.from({ length: 11 }, (_, index) => textFile(`tệp ${index + 1}.txt`, `chữ ${index + 1}`)));
  await page.settle(100);
  assert.equal(page.chips().length, 10);
  assert.match(page.toasts().join(), /tối đa 10 tệp mỗi lượt/);
  await page.send("tóm tắt từng tệp", 150);
  assert.equal(page.chats[0].attachments.length, 10);
  const notes = byClass(page.messages().at(-1), "note").map((node) => node.textContent);
  assert.ok(notes.includes("Tệp dài nên model chỉ đọc phần đầu của 2 tệp: tệp 1.txt, tệp 5.txt."), notes.join());
  assert.ok(notes.some((text) => /không nhận được 1 tệp đính kèm/.test(text)), notes.join());
  const stored = page.rows().messages.at(-1);
  assert.deepEqual([stored.omitted, stored.shortened], [1, ["tệp 1.txt", "tệp 5.txt"]]);
});

/** Counts what a request holds, about 3 bytes a token, with the trigger of Deep. */
const counted = (body) => {
  const tokens = Math.round(byteSize([body.messages, body.attachments || [], body.earlier_files || []]) / 3);
  return Response.json({ input_tokens: tokens, untrimmed_tokens: tokens, input_limit: 23808, trimmed_pairs: 0, auto_compact: { ratio: 0.85, trigger_tokens: 20236 } });
};
const posted = (page, path) => page.calls.filter(([url]) => url === path).map(([, body]) => body);

test("a short chat is not summarized because of its earlier files, and a long one still is", async () => {
  const chat = (answer) => {
    const device = deviceWith("a", ["q1", "q2", "q3", "q4", "q5"]);
    device.stores.messages.get("a-q1").attachments = [file("cũ.txt", lines(30000), ID(1))];
    device.stores.messages.get("a-a2").content = answer;
    return device;
  };
  const refused = () => new Response(`event: error\ndata: ${JSON.stringify({ code: "compact_nothing" })}\n\n`, { status: 200, headers: { "Content-Type": "text/event-stream" } });
  for (const [answer, compactions] of [["đáp", 0], ["đáp dài ".repeat(4000), 1]]) {
    const page = await open({ device: chat(answer), hash: "#/chat/a", routes: { "/context/usage": counted, "/context/compact": refused } });
    page.attach(textFile("mới.txt", lines(35000)));
    await page.settle();
    const body = await answering(page, () => page.send("so sánh với tệp trước"));
    assert.equal(posted(page, "/context/compact").length, compactions);
    // The turn itself still carries the whole text, and the whole request was measured first.
    assert.equal(body.earlier_files[0].content, lines(30000));
    const measured = posted(page, "/context/usage").filter((item) => item.attachments);
    assert.deepEqual(measured.map((item) => item.earlier_files), [body.earlier_files, [{ name: "cũ.txt", content: "", file_id: ID(1), cut: true }]]);
  }
});

test("the measurements carry the edited copies like the message, and the one with names alone carries none", async () => {
  const device = chatWithFiles([file("chi.csv", "gạo,120", ID(1))]);
  device.stores.messages.get("a-a1").artifacts = [{ id: ID(2), name: "chi - bản sửa.csv", size: 9 }];
  // The server puts the text of the copy, far over the trigger, in the place of the short original.
  const reading = (body) => counted({ ...body, earlier_files: body.conversation_artifact_ids ? [lines(80000)] : body.earlier_files });
  const page = await open({ device, hash: "#/chat/a", routes: { "/context/usage": reading } });
  await page.settle();
  const before = posted(page, "/context/usage").length;
  const body = await answering(page, () => page.send("tổng bao nhiêu?"));
  assert.deepEqual(body.conversation_artifact_ids, [ID(2)]);
  const [whole, names] = posted(page, "/context/usage").slice(before);
  assert.deepEqual([whole.conversation_artifact_ids, whole.earlier_files], [[ID(2)], body.earlier_files]);
  assert.equal("conversation_artifact_ids" in names, false);
  assert.equal(names.earlier_files[0].content, "");
  // A chat is not summarized because of the text of a file.
  assert.equal(posted(page, "/context/compact").length, 0);
});

test("the Context panel counts the edited copy", async () => {
  const controller = createContextController();
  const bodies = [];
  const path = [user([file("chi.csv", "gạo", ID(1))]), { ...assistant, artifacts: [{ id: ID(2), name: "chi - bản sửa.csv" }] }];
  controller.bind({ getState: () => ({ conversation: { id: "a" }, path }), profileCore: () => true, settings: { preset: "deep", strategy: "evidence-first" }, listCompacts: async () => [], usage: async (body) => { bodies.push(body); return {}; }, system: () => "", maxBytes: () => 200000, getDraft: () => ({ text: "tổng?" }), now: () => 0, setTimer: (run) => run(), clearTimer: () => {} });
  await controller.refreshUsage();
  assert.deepEqual(bodies[0].conversation_artifact_ids, [ID(2)]);
});

test("the earlier files to name come from the server, once in a chat unless the message names them", () => {
  const files = [file("a.txt"), file("b.pdf"), file("c.docx")];
  const context = { earlier_unread: [{ index: 1, shown: "part", named: true }, { index: 2, shown: "none" }, { index: 9, shown: "none" }, { index: 0, shown: "all" }, null] };
  const rows = [{ name: "b.pdf", shown: "part" }, { name: "c.docx", shown: "none" }];
  assert.deepEqual(unreadEarlierFiles(context, files), rows);
  // What a note above already named goes with the request, so the server does not say it again.
  const sent = earlierFiles([user(files), { ...assistant, earlierUnread: rows }, user([])]);
  assert.deepEqual(sent.map((item) => [item.name, item.told === true]), [["c.docx", true], ["b.pdf", true], ["a.txt", false]]);
  for (const none of [null, {}, { earlier_unread: "x" }]) assert.deepEqual(unreadEarlierFiles(none, files), []);
  assert.equal(unreadEarlierText(rows), "Trong các tệp gửi ở tin nhắn trước, lượt này chưa đọc c.docx; chỉ đọc phần đầu của b.pdf. Muốn hỏi về tệp nào, hãy đính kèm lại tệp đó.");
});

test("an answer that did not read an earlier file says so in one muted note, and the next request says it was told", async () => {
  const reply = () => {
    const encoder = new TextEncoder();
    return new Response(new ReadableStream({ start(controller) {
      for (const part of [`event: context\ndata: ${JSON.stringify({ included_evidence: [0], omitted_evidence: [], earlier_unread: [{ index: 0, shown: "none" }] })}\n\n`, `data: ${JSON.stringify({ choices: [{ delta: { content: "xong" } }] })}\n\n`, "data: [DONE]\n\n"]) controller.enqueue(encoder.encode(part));
      controller.close();
    } }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
  };
  const page = await open({ device: chatWithFiles([file("chi.csv", "gạo")]), hash: "#/chat/a", reply });
  const notes = () => byClass(page.messages().at(-1), "note").filter((node) => /tin nhắn trước/.test(node.textContent));
  await page.send("câu hỏi", 150);
  assert.equal(notes().length, 1);
  assert.match(notes()[0].textContent, /chưa đọc chi\.csv\./);
  assert.ok(notes()[0].classes().includes("muted"));
  assert.deepEqual(page.rows().messages.at(-1).earlierUnread, [{ name: "chi.csv", shown: "none" }]);
  await page.send("câu nữa", 150);
  assert.deepEqual(posted(page, "/chat/stream").map((body) => body.earlier_files[0].told), [undefined, true]);
});
