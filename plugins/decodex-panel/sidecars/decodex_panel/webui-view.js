"use strict";

const markupAttributes = new WeakMap();
const streamRuns = new WeakMap();

function streamOffsets(desired, previous) {
  /*
   * Markdown 仍作为完整内容解析。只标记能确认是渲染正文后缀的文本，语法改写直接显示。
   */
  const offsets = new WeakMap();
  const prefix = previous.trimEnd(); // Markdown 会补块尾换行。
  if (!desired.textContent.startsWith(prefix)) return offsets;
  const walker = document.createTreeWalker(desired, NodeFilter.SHOW_TEXT);
  let length = 0;
  while (walker.nextNode()) {
    const text = walker.currentNode;
    if (length + text.length > prefix.length) offsets.set(text, Math.max(0, prefix.length - length));
    length += text.length;
  }
  return offsets;
}

function patchStreamText(node, value, offsets, desired) {
  /*
   * 普通文本保留为稳定前缀。每段增量独立渐显，结束后按顺序并回原文本节点。
   * 返回当前占据同一位置的节点，供归并器继续定位。
   */
  let run = streamRuns.get(node);
  const previous = run?.value ?? node.data;
  if (offsets && run && value === previous) return node;
  const start = Math.max(previous.length, offsets?.get(desired) ?? value.length);
  if (value.startsWith(previous) && value.slice(start).trim()) {
    if (!run) {
      const wrapper = document.createElement("span");
      wrapper.className = "stream-run";
      node.replaceWith(wrapper);
      wrapper.append(node);
      run = { prefix: node, value: previous, pending: [] };
      streamRuns.set(wrapper, run);
      node = wrapper;
    }
    const plain = value.slice(previous.length, start);
    if (plain) node.append(document.createTextNode(plain));
    const chunk = document.createElement("span");
    chunk.className = "stream-fragment";
    chunk.textContent = value.slice(start);
    node.append(chunk);
    const entry = { node: chunk, animation: chunk.animate([{ opacity: 0 }, { opacity: 1 }],
      { id: "stream-fade", duration: 280, easing: "ease-out", fill: "backwards" }) };
    run.pending.push(entry);
    run.value = value;
    const settle = () => {
      if (streamRuns.get(node) !== run) return;
      entry.done = true;
      while (run.pending[0]?.done) {
        const finished = run.pending.shift().node;
        // 两段之间的普通空白也按原顺序合并。
        while (run.prefix.nextSibling !== finished) {
          const text = run.prefix.nextSibling;
          run.prefix.appendData(text.data);
          text.remove();
        }
        run.prefix.appendData(finished.textContent);
        finished.remove();
      }
      if (!run.pending.length) {
        streamRuns.delete(node);
        while (run.prefix.nextSibling) {
          const text = run.prefix.nextSibling;
          run.prefix.appendData(text.data);
          text.remove();
        }
        node.replaceWith(run.prefix);
      }
    };
    entry.animation.finished.then(settle, settle);
  } else if (run && offsets && value.startsWith(previous)) {
    // 单独到达的空白无需渐显，也不能终止前一段动画。
    node.append(document.createTextNode(value.slice(previous.length)));
    run.value = value;
  } else {
    if (run) {
      streamRuns.delete(node);
      for (const part of run.pending) part.animation.cancel();
      node.replaceWith(run.prefix);
      node = run.prefix;
    }
    if (node.data !== value) node.data = value;
  }
  return node;
}

function markupKey(node) {
  /*
   * 读取渲染身份。媒体以所在消息和资源为键，重复引用按出现顺序匹配。
   */
  const data = node.dataset;
  if (!data) return "";
  if (data.media !== undefined) {
    const owner = node.closest("[data-render-key],[data-expand]")?.dataset;
    return "media:" + JSON.stringify([owner?.renderKey || owner?.expand, data.media, data.kind, data.label]);
  }
  if (data.renderKey !== undefined) return "item:" + data.renderKey;
  if (data.nav !== undefined) return "nav:" + data.nav;
  if (data.expand !== undefined) return "expand:" + data.expand;
  return node.id ? "id:" + node.id : "";
}

function reconcileMarkup(root, fragment, enter, remove, streamMotion = false) {
  /*
   * 将模板补入已挂载的 DOM。按键保留节点，只同步模板管理的属性，保留媒体等控件的运行时状态。
   * enter 接收首次挂载的节点，remove 处理离场节点；相同键允许在活动组内移动。
   */
  const byKey = new Map();
  for (const node of root.querySelectorAll("[data-render-key],[data-nav],[data-expand],[data-media],[id]")) {
    const key = markupKey(node);
    if (!byKey.has(key)) byKey.set(key, []);
    byKey.get(key).push(node);
  }
  const stale = new Set(), used = new Set(), mounted = [];
  function patchChildren(parent, source, offsets) {
    /*
     * 按模板顺序更新同层节点，完成整棵子树后才清理未被认领的节点。
     */
    const previous = Array.from(parent.childNodes);
    const unkeyed = previous.filter((node) => !markupKey(node));
    const intended = new Set(Array.from(source.children, markupKey));
    let index = 0, cursor = parent.firstChild;
    for (const desired of source.childNodes) {
      const key = markupKey(desired);
      const candidate = key ? byKey.get(key)?.shift() : unkeyed[index++];
      const text = desired.nodeType === 3;
      const kept = candidate && ((text && streamRuns.has(candidate)) ||
        (candidate.nodeName === desired.nodeName && candidate.namespaceURI === desired.namespaceURI));
      let node = kept ? candidate : document.importNode(desired, false);
      used.add(node);
      // 已离场的带键节点暂留原处，后续兄弟无需先跳过来再收拢。
      while (cursor) {
        const cursorKey = markupKey(cursor);
        if (!cursorKey || intended.has(cursorKey)) break;
        cursor = cursor.nextSibling;
      }
      if (node !== cursor) {
        // 原地移动可保留播放、焦点和进行中的动画。
        if (kept && parent.moveBefore) parent.moveBefore(node, cursor);
        else parent.insertBefore(node, cursor);
      }
      if (text && (offsets || streamRuns.has(node))) {
        // 新文本节点从空串起步；已挂载节点交给后缀归并。
        if (!kept) node.data = "";
        node = patchStreamText(node, desired.data, offsets, desired);
      } else if (!node.attributes) {
        if (node.nodeValue !== desired.nodeValue) node.nodeValue = desired.nodeValue;
      } else if (!kept || (node.dataset?.media === undefined && !node.isEqualNode(desired))) {
        if (!kept) mounted.push(node);
        const streaming = streamMotion && desired.hasAttribute("data-stream-text");
        // 第一批工具输出替换等候提示，提示文本不计入稳定前缀。
        if (streaming && node.hasAttribute("data-stream-placeholder")) node.replaceChildren();
        const textOffsets = streaming ? streamOffsets(desired, node.textContent) : offsets;
        for (const name of markupAttributes.get(node) || []) {
          if (!desired.hasAttribute(name)) node.removeAttribute(name);
        }
        for (const { name, value } of desired.attributes) {
          if (node.getAttribute(name) !== value) node.setAttribute(name, value);
        }
        patchChildren(node, desired, textOffsets);
        if (node.tagName === "SELECT" && node.value !== desired.value) node.value = desired.value;
        markupAttributes.set(node, desired.getAttributeNames());
      }
      // 子树归并可能移走相邻节点，结束后再取下一个插入位置。
      cursor = node.nextSibling;
    }
    for (const node of previous) if (!used.has(node)) stale.add(node);
  }
  patchChildren(root, fragment);
  for (const node of stale) if (!used.has(node)) remove(node);
  enter(mounted);
  return used;
}

// 统一 Diff 解析改编自 Codex WebUI 的 public/codex-surfaces.js，许可见插件目录。
function cleanDiffPath(value = "") {
  return value.replace(/\t.*$/, "").replace(/^"|"$/g, "").replace(/^[ab]\//, "");
}

function parseUnifiedDiff(diff = "", fallbackPath = "") {
  const files = [];
  let file = null;
  let hunk = null;
  let oldLine = 0;
  let newLine = 0;
  const startFile = (path, oldPath = "") => {
    file = { path, oldPath, added: 0, removed: 0, hunks: [] };
    files.push(file);
    hunk = null;
    oldLine = newLine = 0;
  };
  for (const raw of String(diff).split(/\r?\n/)) {
    const git = raw.match(/^diff --git ("?a\/.+) ("?b\/.+)$/);
    if (git) {
      startFile(cleanDiffPath(git[2]), cleanDiffPath(git[1]));
      continue;
    }
    if (!file && !raw.trim()) continue;
    if (!file) startFile(fallbackPath || "回合补丁");
    if (!hunk && raw.startsWith("--- ")) { file.oldPath = cleanDiffPath(raw.slice(4)); continue; }
    if (!hunk && raw.startsWith("+++ ")) { file.path = cleanDiffPath(raw.slice(4)); continue; }
    const range = raw.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
    if (range) {
      oldLine = Number(range[1]);
      newLine = Number(range[2]);
      hunk = { heading: raw, lines: [] };
      file.hunks.push(hunk);
      continue;
    }
    if (!/^[+\- ]|^\\ No newline/.test(raw)) continue;
    if (!hunk) {
      hunk = { heading: "", lines: [] };
      file.hunks.push(hunk);
    }
    const sign = raw[0];
    if (sign === "+") file.added++;
    if (sign === "-") file.removed++;
    const kind = { "+": "add", "-": "delete", " ": "context" }[sign] || "meta";
    hunk.lines.push({
      kind, sign: kind === "meta" ? "" : sign,
      text: kind === "meta" ? raw : raw.slice(1),
      old: (sign === "-" || sign === " ") && oldLine ? oldLine++ : "",
      next: (sign === "+" || sign === " ") && newLine ? newLine++ : "",
    });
  }
  if (!files.length && fallbackPath) startFile(fallbackPath);
  for (const entry of files) if (entry.path === "/dev/null") entry.path = entry.oldPath || fallbackPath;
  return files;
}

function fastMode(row, host) {
  if (!row?.tierConfirmed || host?.state !== "online") return "off";
  // 按钮控制线程默认，常驻开启时优先显示该档位。
  if (row.tier === "priority") return "thread";
  return row.turnId && row.onceTurn === row.turnId && row.onceTier === "priority" ? "turn" : "off";
}

const RECENT_LIMIT = 4;
const PROJECT_LIMIT = 7;
const projectKey = (project) => JSON.stringify([project.host, project.id]);
const threadTime = (row) => Math.max(row.activityAt || 0, row.updatedAt || 0, row.recencyAt || 0, row.createdAt || 0);

function duration(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  if (ms < 1000) return `${Math.max(1, Math.round(ms))} ms`;
  // 先取整再拆分分钟，保证进位后仍显示一致的格式。
  const seconds = Math.round(ms / 1000);
  if (seconds < 60) return `${seconds} s`;
  return `${Math.floor(seconds / 60)}m ${String(seconds % 60).padStart(2, "0")}s`;
}

function reasoningText(item) {
  const readable = (parts) => Array.isArray(parts)
    ? parts.filter((part) => typeof part === "string" && part.trim()).join("\n\n") : "";
  return readable(item.summary) || readable(item.content);
}

function sidebarRunning(row) {
  return !row.archived && Boolean(row.turnId || row.status?.type === "active");
}

function sortSidebarThreads(rows) {
  return [...rows].sort((a, b) => {
    const running = sidebarRunning(a);
    const otherRunning = sidebarRunning(b);
    if (running !== otherRunning) return Number(otherRunning) - Number(running);
    if (running) return (a.startedAt || threadTime(a)) - (b.startedAt || threadTime(b));
    return threadTime(b) - threadTime(a);
  });
}

function threadPage(rows, idleLimit) {
  const running = rows.filter(sidebarRunning).length;
  return { visible: rows.slice(0, running + idleLimit), running, remaining: Math.max(0, rows.length - running - idleLimit) };
}

function sidebarPath(value) {
  if (typeof value !== "string" || !value.startsWith("/")) return "";
  const parts = [];
  for (const part of value.split("/")) {
    if (part === "..") parts.pop();
    else if (part && part !== ".") parts.push(part);
  }
  return "/" + parts.join("/");
}

function projectAssignments(projects, rows) {
  // 同主机的根目录按长度优先，路径边界必须落在斜杠处。
  const roots = new Map();
  for (const project of projects) {
    if (!roots.has(project.host)) roots.set(project.host, []);
    for (const raw of project.roots) {
      const path = sidebarPath(raw);
      if (path) roots.get(project.host).push({ path, project });
    }
  }
  for (const list of roots.values()) list.sort((a, b) => b.path.length - a.path.length || a.project.order - b.project.order);
  return new Map(rows.map((row) => {
    const cwd = sidebarPath(row.cwd);
    const match = cwd && roots.get(row.host)?.find(({ path }) => path === "/" || cwd === path || cwd.startsWith(path + "/"));
    return [row, match?.project || null];
  }));
}

function rankSidebarProjects(entries) {
  return [...entries].sort((a, b) => {
    const activity = ({ project, rows }) => Math.max((project.updatedAt || 0) / 1000,
      rows.reduce((latest, row) => Math.max(latest, threadTime(row)), 0));
    return Number(b.rows.some(sidebarRunning)) - Number(a.rows.some(sidebarRunning))
      || activity(b) - activity(a) || a.project.order - b.project.order;
  });
}

function sidebarDefaults() {
  return { recentCollapsed: false, recentLimit: RECENT_LIMIT, projectLimit: PROJECT_LIMIT,
    projectOpen: new Set(), projectPages: new Map() };
}

function changeSidebarList(sidebar, action, scope) {
  if (action === "fold-recent") sidebar.recentCollapsed = !sidebar.recentCollapsed;
  if (action === "toggle-project") {
    if (sidebar.projectOpen.has(scope)) sidebar.projectOpen.delete(scope);
    else sidebar.projectOpen.add(scope);
  }
  if (action === "more" || action === "less") {
    const more = action === "more";
    if (scope === "recent") sidebar.recentLimit = more ? sidebar.recentLimit + 32 : RECENT_LIMIT;
    else if (scope === "projects") sidebar.projectLimit = more ? sidebar.projectLimit + 12 : PROJECT_LIMIT;
    else sidebar.projectPages.set(scope, more ? (sidebar.projectPages.get(scope) || RECENT_LIMIT) + 32 : RECENT_LIMIT);
  }
}
