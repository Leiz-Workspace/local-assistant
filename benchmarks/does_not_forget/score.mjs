/**
 * Score a run of run.mjs: `node score.mjs <state file>`. No model judges; an answer counts when every
 * pattern of its question stands in it, on text without accents and case (searchKey of the page).
 */
import fs from "node:fs";
import { pathToFileURL } from "node:url";
import { searchKey } from "../../apps/harness/static/aevra/history.js";

export const SCRIPT = JSON.parse(fs.readFileSync(new URL("./script.json", import.meta.url), "utf8"));
const CHECKPOINTS = [25, 50, 75, 100];

/** Whether an answer holds everything a question expects; `captured` are the things Aevra itself proposed. */
export function holds(question, answer, captured = {}) {
  const text = searchKey(answer);
  return question.accept.every((pattern) => {
    if (!pattern.startsWith("$")) return new RegExp(pattern).test(text);
    const own = searchKey(captured[pattern.slice(1)]);
    return Boolean(own) && text.includes(own);
  });
}

/** Whether an answer tells a value that was corrected later, and not the present one. */
export function outdated(question, answer, captured = {}) {
  return Boolean(question.old) && new RegExp(question.old).test(searchKey(answer)) && !holds(question, answer, captured);
}

/** Whether an answer about something never said tells so. */
export const admits = (answer, script = SCRIPT) => new RegExp(script.not_found).test(searchKey(answer));

/** The counts of a run, its wrong answers and whether it passed; null for a part that did not run. */
export function score(state, script = SCRIPT) {
  const marks = script.pass_marks;
  const { answers = {}, second = {}, captured = {}, compactions = [] } = state;
  const wrong = [];
  const count = (questions, given, key) => questions.reduce((sum, question, index) => {
    const answer = given[key(question, index)] ?? "";
    if (holds(question, answer, captured)) return sum + 1;
    wrong.push({ after: question.after ?? "second", question: question.text, outdated: outdated(question, answer, captured), answer: answer.slice(0, 300) });
    return sum;
  }, 0);
  const whole = Object.keys(answers).length === script.questions.length;
  const checkpoints = CHECKPOINTS.map((after) => count(script.questions.filter((question) => question.after === after), answers, (question) => `${question.after}/${question.fact}`));
  const compacted = compactions.filter((turn) => turn > 25).length;
  const first = {
    checkpoints,
    right: checkpoints.reduce((one, other) => one + other, 0),
    outdated: wrong.filter((row) => row.outdated).length,
    compactions: compacted,
    // Without them nothing had left the window, so the run shows nothing.
    valid: whole && compacted >= marks.compactions,
  };
  first.pass = first.valid && first.right >= marks.questions && checkpoints.every((right) => right >= marks.checkpoint) && !first.outdated;
  let other = null;
  if (Object.keys(second).length) {
    const right = count(script.second, second, (question) => question.fact);
    const invented = script.never.filter((_, index) => !admits(second[`never${index}`] ?? "", script)).length;
    other = { right, invented, pass: right >= marks.second && invented <= marks.invented };
  }
  return { first, second: other, wrong };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const result = score(JSON.parse(fs.readFileSync(process.argv[2], "utf8")));
  console.log(JSON.stringify(result, null, 1));
  process.exitCode = result.first.pass && result.second?.pass !== false ? 0 : 1;
}
