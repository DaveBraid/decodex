"use strict";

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
  // 缓存和待发送的下回合选项都不能点亮闪电。
  if (!row?.tierConfirmed || host?.state !== "online") return "off";
  if (row.turnId && row.onceTurn === row.turnId)
    return row.onceTier === "priority" ? "turn" : "off";
  return row.tier === "priority" ? "thread" : "off";
}

const RECENT_LIMIT = 4;
const PROJECT_LIMIT = 7;
const projectKey = (project) => JSON.stringify([project.host, project.id]);
const threadTime = (row) => Math.max(row.activityAt || 0, row.updatedAt || 0, row.recencyAt || 0, row.createdAt || 0);

function duration(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  if (ms < 1000) return `${Math.max(1, Math.round(ms))} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  const seconds = Math.floor(ms / 1000);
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
