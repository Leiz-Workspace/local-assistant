/** Open state of reasoning blocks and the no-reasoning hint; no DOM access, so Node tests can import it. */

// Presets whose requests disable thinking (apps/api/runtime/presets.py), so no reasoning ever arrives.
const WITHOUT_REASONING = new Set(["fast"]);

export const NO_REASONING_HINT = "Preset Fast không có phần suy nghĩ. Chọn Balanced hoặc Deep để xem model suy nghĩ.";

/** The state a block takes without a manual choice: open while streaming, or always with expandReasoning. */
export function automaticOpen({ streaming = false, expand = false } = {}) {
  return Boolean(streaming || expand);
}

/**
 * Remember manual open/close choices per message so a re-render (including the final one after
 * streaming) keeps what the user picked. A choice that matches the automatic state is dropped, so
 * toggles the page itself causes, such as creating a block already open, never become manual choices.
 */
export function createReasoningState() {
  const manual = new Map();
  return {
    isOpen(id, automatic) {
      return manual.has(id) ? manual.get(id) : Boolean(automatic);
    },
    record(id, open, automatic) {
      if (Boolean(open) === Boolean(automatic)) manual.delete(id);
      else manual.set(id, Boolean(open));
    },
    forget(id) {
      manual.delete(id);
    },
    get size() {
      return manual.size;
    },
  };
}

/** A short note for a finished answer that has no reasoning because its preset disables thinking. */
export function reasoningHint(message, { showReasoning = true, streaming = false } = {}) {
  if (!showReasoning || streaming || !message || message.reasoning || !message.content) return null;
  return WITHOUT_REASONING.has(message.context?.preset_selected) ? NO_REASONING_HINT : null;
}
