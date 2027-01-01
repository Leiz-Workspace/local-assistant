/** Pure helpers for the branching message tree of one conversation, and for the chats branched off others. */

export function addNode(nodes, node) {
  nodes.set(node.id, { ...node, children: [...(node.children || [])] });
  if (node.parent) {
    const parent = nodes.get(node.parent);
    if (parent && !parent.children.includes(node.id)) parent.children = [...parent.children, node.id];
  }
  return nodes;
}

export function roots(nodes) {
  return [...nodes.values()].filter((node) => !node.parent).sort((a, b) => a.createdAt - b.createdAt).map((node) => node.id);
}

export function siblings(nodes, id) {
  const node = nodes.get(id);
  if (!node) return [];
  return node.parent ? [...(nodes.get(node.parent)?.children || [])] : roots(nodes);
}

export function latestLeaf(nodes, id) {
  const seen = new Set();
  let current = nodes.get(id);
  while (current && current.children.length && !seen.has(current.id)) {
    seen.add(current.id);
    current = nodes.get(current.children[current.children.length - 1]) || current;
    if (seen.has(current.id)) break;
  }
  return current ? current.id : null;
}

export function pathTo(nodes, leafId) {
  const path = [];
  const seen = new Set();
  let current = leafId ? nodes.get(leafId) : null;
  while (current && !seen.has(current.id)) {
    seen.add(current.id);
    path.unshift(current);
    current = current.parent ? nodes.get(current.parent) : null;
  }
  return path;
}

export function subtree(nodes, id) {
  const ids = [];
  const stack = [id];
  const seen = new Set();
  while (stack.length) {
    const current = nodes.get(stack.pop());
    if (!current || seen.has(current.id)) continue;
    seen.add(current.id);
    ids.push(current.id);
    stack.push(...current.children);
  }
  return ids;
}

/** Remove a node and its descendants; return the removed ids and the node to show next. */
export function removeSubtree(nodes, id) {
  const node = nodes.get(id);
  if (!node) return { removed: [], next: null };
  const removed = subtree(nodes, id);
  const parentId = node.parent;
  removed.forEach((key) => nodes.delete(key));
  if (parentId && nodes.has(parentId)) {
    const parent = nodes.get(parentId);
    parent.children = parent.children.filter((key) => key !== id);
    const next = parent.children.length ? latestLeaf(nodes, parent.children[parent.children.length - 1]) : parentId;
    return { removed, next };
  }
  const remaining = roots(nodes);
  return { removed, next: remaining.length ? latestLeaf(nodes, remaining[remaining.length - 1]) : null };
}

/**
 * The list of chats, newest first, as trees: a chat branched off another stands below it, unless it is pinned
 * or the other is gone. A tree stands where its newest chat would.
 */
export function chatTrees(conversations) {
  const trees = new Map(conversations.map((conversation) => [conversation.id, { conversation, branches: [] }]));
  const above = ({ pinned, forkedFrom }) => (pinned ? undefined : trees.get(forkedFrom)?.conversation);
  /** The chats above one, nearest first; null when they lead back to it, which only a damaged file can do. */
  const line = (conversation) => {
    const found = [];
    for (let next = above(conversation); next && !found.includes(next); next = above(next)) {
      if (next === conversation) return null;
      found.push(next);
    }
    return found;
  };
  const lines = new Map(conversations.map((conversation) => [conversation.id, line(conversation)]));
  const roots = new Set();
  for (const conversation of conversations) {
    const chats = lines.get(conversation.id);
    if (chats?.length) trees.get(chats[0].id).branches.push(trees.get(conversation.id));
    // The line of a chat ends at its root, or at the first one that leads back to itself.
    const root = chats ? chats.find((chat) => !lines.get(chat.id)?.length) ?? conversation : conversation;
    roots.add(trees.get(root.id));
  }
  return [...roots];
}
