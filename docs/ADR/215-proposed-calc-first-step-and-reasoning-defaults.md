# ADR-215: The calc rule on the first step, the host's calc proposal, and reasoning defaults

**Date:** 2026-12-08

**Status:** Proposed. Roadmap items 1.3 and 1.4 in `docs/progress/AEVRA_OWNER_TEST_ROADMAP_2026-12-08.md`. Software tests pass. Answer quality has not been measured on CORE: the thinking-budget numbers below come from one prompt, and the TPE-2 action request changed, so TPE-2 has to be re-run (section 5).

**Owner approval:** the 1.4 part (section 3.2: balanced budget rung, thinking sampling, UI default `auto` and the saved-preference migration) is **not approved yet**. The roadmap (§4) lists 1.4 under "Owner duyệt", the `presets.py` ladder comment requires owner approval for a rung change, and 3.2.3 reverses QĐ-1. The approval given on 2026-12-08 covers the P1 prompt changes (1.1, 1.2) only. Section 3.2 must not merge until the owner signs it off here; otherwise split it into its own PR so 1.1 to 1.3 can land alone.

**Number:** first drafted as ADR-207. The roadmap (§4) reserves 207 to 214 for later phases (207 memory v2 and auto-save, 208 context management, 209 `code.run`, 210 skills, 211 projects, 212 O3, 213 connectors, 214 OCR worker), so this ADR takes 215.

**Scope:**
- New `src/application/services/arithmetic_intent.py`: `arithmetic_expression`, which recognises a message that is only an expression.
- `apps/harness/inference.py`: `COMPUTE_FIRST_RULE` and `compute_first_step` in `build_action_request`. The structured path keeps the thinking sampling.
- `src/application/services/agent_loop.py`: `calc_fallback` and `host_fallback`.
- `src/application/services/tool_registry.py`, `apps/harness/routes.py`: `calc_expression` passed per turn.
- `apps/api/runtime/presets.py`: balanced reasoning budget and `THINKING_SAMPLING`.
- `apps/api/services/llama_gateway.py`: `temperature=None` default, so an explicit temperature still wins.
- `src/infrastructure/inference/core_request_seal.py`: `top_p` and `top_k` allowed as plain numbers.
- `apps/harness/static/aevra/preferences.js`: the UI default preset becomes `auto`.

**Relates to:**
- ADR-203 §16 (`memory_fallback`, which the calc proposal copies) and §18 (calc after a read, `COMPUTE_RULE`);
- ADR-195 (the request seal; the new keys are numbers and carry no text);
- ADR-206 (the same P1 batch);
- owner decision QĐ-1 (balanced as the UI default), which this ADR replaces for the UI only.

---

## 1. Context

**Calculation (1.3).** The owner asked "2349242235654 + 6243523642345". Step 0 of the agent loop offered `calc`, but `COMPUTE_RULE` was shown only after a completed read (`compute_step`). The decision call (thinking off) chose `answer`. The reply was then written with balanced (thinking budget 4096), and the model added the numbers digit by digit in its reasoning.

**Reasoning defaults (1.4).** The UI default was balanced (QĐ-1). Nobody had checked whether llama.cpp honours `thinking_budget_tokens`; the code itself said "Verify that the installed build honors it". No sampling was sent for thinking, so the server defaults applied (temperature 0.8, top_k 40, top_p 0.95, min_p 0.05).

## 2. Measurement (read-only, live llama, 2026-12-08)

Build `b11557-5c8854fd8`, Qwen3.5-9B Q6_K, `--reasoning off` at server level and `enable_thinking: true` per request. One word problem with a known answer (56). Same seed, temperature 0.6, top_p 0.95, top_k 20, `max_tokens` 6144. Token counts use the server's `/tokenize`.

| `thinking_budget_tokens` | reasoning tokens | answer tokens | completion tokens | time | answer |
|---|---|---|---|---|---|
| 256 | 256 | 647 | 906 | 12.3 s | 56 (correct) |
| 1024 | 1024 | 522 | 1549 | 20.9 s | 56 (correct) |
| 4096 | 4096 | 603 | 4702 | 63.6 s | 56 (correct) |

- The budget is honoured as a hard cut, exactly at the number sent.
- The model fills whatever budget it gets, even on a short problem.
- After the cut it finishes the work in the visible answer (512 to 650 tokens here).
- An earlier run used an unsolvable version of the problem (a typo of mine). There both budgets ran to `max_tokens` (finish `length`), and with 256 the model kept reasoning inside the answer. A budget limits the hidden part only, not the total.

Classifier check for `auto`: the same gateway router prompt, thinking off, about 0.1 s per call, on six short messages. Results:
- `fast`: "Thủ đô của Pháp là gì?", the big sum, "Bạn tên gì?", and a one-line translation;
- `balanced`: "Giải thích sự khác nhau giữa TCP và UDP";
- `deep`: a microservice architecture task with constraints.

## 3. Decision

### 3.1 Calculation

1. `build_action_request` shows `COMPUTE_FIRST_RULE` when all of these hold:
   - no step has run yet (`last_executed` is None; a rejected step does not count);
   - the step offers `calc`;
   - the user's latest message contains a digit;
   - `compute_intent` is true or the message is only an expression;
   - the step offers no creation tool. On a creation step `CREATE_ACTION_POLICY` (and `SOURCED_FACTS_RULE`) order the reads and the file; calc stays offered, but no rule puts it first (P1 review: "Tạo file Excel tính tổng lương: 10, 20, 30" got both policies).

   Once a read completes, the measured `COMPUTE_RULE` applies as before. The new rule is English-only and names the read-first case before "call calc now": when the message does not hold every number ("Tìm giá vàng hôm nay rồi tính 2 lượng bao nhiêu tiền"), the model reads the missing numbers first. It does not say "then answer".
2. `arithmetic_expression` accepts only these shapes:
   - a short ask phrase in Vietnamese or English ("tính", "cho mình hỏi", "what is", "bằng bao nhiêu", "= ?");
   - around a body of digits, `+ - * / × ÷ − ^ % x`, parentheses, dots, commas and spaces;
   - with at least one binary operator between two operands and balanced parentheses, on one line of at most 256 characters.

   It refuses:
   - dates (`2026-12-08`, `8/12/2026`);
   - numbers with a leading zero (phone numbers);
   - any text with words in the body.
3. The routes pass that expression to `ToolRegistry(calc_expression=...)`. When a decision is an answer, the loop calls `host_fallback`. It also does this when an unfinished decision already began the answer variant. `memory_fallback` runs first; otherwise `calc_fallback` proposes `calc` with the expression if this step offers `calc` and the turn has not tried it. calc is effect R, so it runs in `auto` mode and stops for approval in `propose` mode, like any call. A failed calc is not proposed again. calc has no follow-up tools, so the next step offers none and the model answers from the result.

### 3.2 Reasoning defaults

1. **Balanced reasoning budget.** It drops from 4096 to 1024 at 32768. The other rungs scale with it: 768 at 24576, 512 at 16384. Output budgets are unchanged. Deep (8192) and unlimited (-1) are unchanged, because the owner picks them on purpose. The balanced input ceiling rises from 27904 to 30976 tokens.
2. **Thinking sampling.** `THINKING_SAMPLING = {temperature 0.6, top_p 0.95, top_k 20}`, the Qwen3.5 model card values, is added by `build_generation_params` to every thinking plan. Fast plans send no sampling keys, as before.
   - The gateway's `complete` now defaults `temperature` to None. That means 0.7, or the thinking value for a thinking plan, and an explicit caller temperature still wins.
   - Precedence, as the code does it: an explicit caller temperature always wins over `THINKING_SAMPLING`'s 0.6; `top_p` and `top_k` are always sent for a thinking plan. The API's `/chat` (`ChatInput.temperature`) and the conversation route always send a temperature (default 0.7), so a thinking preset there is sent with temperature 0.7, top_p 0.95 and top_k 20, not the full Qwen set. The Aevra harness sends no temperature for answers (full set) and temperature 0 for structured plans. Making the API default None, so thinking presets there get 0.6, is a separate API change and is not done here.
   - The structured product path keeps the thinking temperature.
   - `min_p` is not sent (server default 0.05; Qwen recommends 0). That would need one more seal key, and nothing has been measured to justify it.
3. **UI default `auto`.** The UI default becomes `auto`. Short simple messages go to fast through the existing classifier; the greeting shortcut is unchanged.
   - Saved device preferences without `presetRevision` that hold `balanced` move to `auto` once: they stored the old default whether or not it was chosen. A `balanced` chosen afterwards is kept.
   - Existing conversations keep their own preset.
   - The server default for a client that sends no preset stays balanced.

## 4. Consequences and risks

- A balanced answer now thinks for at most about 14 s instead of about 55 s, but hard problems move more of their work into the visible answer. Answer quality at 1024 has been measured on one prompt only. The cut is hard: on the unsolvable variant the model kept reasoning inside the answer, and the 520 to 650 answer tokens of the solvable runs were not checked for spilled reasoning. A lower budget may move reasoning into the visible answer instead of removing it, which the owner would see as more recital, not less.
- `auto` adds one classifier call per answer (about 0.1 s measured). With one slot, that call replaces the conversation's prompt cache unless the server's host-memory prompt cache restores it. This has not been measured on long conversations.
- If the classifier fails, the turn falls back to balanced, which is now cheaper.
- The QĐ-1 migration pattern is reused. An owner who had chosen balanced on purpose sees `auto` once and has to pick balanced again.
- The calc proposal adds one tool step (and one decision call) for pure expressions. Prose with numbers is never rewritten into an expression.
- Frozen benchmark drift (CI is red until the owner decides): `benchmarks/tests/test_context_har006_v2.py::test_6_conservation_detects_each_tampering` fails its C2 check because v2 rebuilds the old JSON block (ADR-206 §5). `benchmarks/tests/test_context_har006_v3.py` simulates Window B through the current builders against a frozen key list without `top_p`/`top_k`. Its `auto` probe falls back to balanced, so 3 of its tests fail on `unexpected_key:top_k/top_p` alone. The seal invariants it checks still hold: literal-free bodies, zero excess, and benign identity. ADR-195 is closed. Adding the two keys to v3's list under a recorded amendment, or quarantining the four node ids with a reason citing ADR-206/215 drift from the frozen harness, is the owner's decision. Neither file is in `.github/ci/hosted-runner-exclusions.txt`, so a PR from this branch fails the main CI job until then.

## 5. Validation still needed

- TPE-2 re-run: the step-0 action request now carries `COMPUTE_FIRST_RULE` for computing prompts.
- A fixed prompt set measured before and after for answer quality, latency and reasoning length at balanced 1024 vs 4096. Also the share of `auto` turns routed to each preset.
- Reasoning spill at the cut: on the same set, count answers whose visible text continues the reasoning when `reasoning_tokens` equals the budget. Report it next to the 1.7 recital rate; keep 1024 only if the spill rate is low.
- The step-0 calc rule on creation and search-then-compute prompts in the TPE-2 C stratum rerun.
- A live check that the big-sum case calls calc (decision or host proposal) and answers with 8592765877999.

## 6. Rollback

- Restore `CONTEXT_LADDER` balanced reasoning (4096/3072/2048).
- Remove `params.update(THINKING_SAMPLING)`.
- Set `DEFAULT_PRESET = "balanced"`. Keep `presetRevision`, so the migration does not run again.
- Remove the `elif compute_first_step(...)` branch and the `calc_expression` argument in routes.
- Each change is independent, and none touches stored data.
